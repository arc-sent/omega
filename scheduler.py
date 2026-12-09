"""Планировщик автопубликации.

Раз в сутки (DAILY_PLAN_HOUR:MINUTE МСК) и при старте бот раскладывает план:
для каждого включённого правила берёт N самых подходящих неопубликованных видео
из базы источника и ставит их на слоты времени (с джиттером). В момент слота
видео скачивается по ссылке и публикуется в VK; после успеха помечается
опубликованным (дедуп). Расписание хранится в БД и переживает рестарт.
"""

import asyncio
import logging
import os
import random
import traceback as tb_module
from datetime import datetime, time as dtime, timedelta

import pytz

import banner
import db
import video_processor
from downloader import (
    detect_platform, download_tiktok, download_likee, download_youtube, download_vk,
    unavailable_reason, TIKTOK_BLOCKED_REASON,
)
from vk import VKError, VK_RETRYABLE_ERROR_CODES, upload_to_vk

logger = logging.getLogger(__name__)
MOSCOW_TZ = pytz.timezone("Europe/Moscow")

# ─── Настройки из окружения ───────────────────────────────────────────────────
VK_PUBLISH_CONCURRENCY = int(os.getenv("VK_PUBLISH_CONCURRENCY", "1"))
VK_PUBLISH_RETRIES = int(os.getenv("VK_PUBLISH_RETRIES", "3"))
VK_RETRY_BASE_DELAY = float(os.getenv("VK_RETRY_BASE_DELAY", "3"))
# Публикации равномерно раскладываются внутри этого окна (не постим ночью).
PUBLISH_WINDOW_START_HOUR = int(os.getenv("PUBLISH_WINDOW_START_HOUR", "9"))
PUBLISH_WINDOW_END_HOUR = int(os.getenv("PUBLISH_WINDOW_END_HOUR", "22"))
DAILY_PLAN_HOUR = int(os.getenv("DAILY_PLAN_HOUR", "0"))
DAILY_PLAN_MINUTE = int(os.getenv("DAILY_PLAN_MINUTE", "5"))
# Пока публикация на паузе (/stop), _publish_job не публикует, а переставляет
# сам себя на повторную проверку через этот интервал — пост не теряется из очереди.
PUBLISH_PAUSE_RECHECK_SECONDS = int(os.getenv("PUBLISH_PAUSE_RECHECK_SECONDS", "60"))
# Ролик оказался недоступен насовсем — через столько секунд пробуем следующий того же правила.
REPLACEMENT_DELAY_SECONDS = 60
# Больше стольких замен подряд по одному правилу не ставим: если не скачиваются все ролики
# подряд, дело не в роликах (аккаунт закрыт для региона, TikTok режет IP), и цепочка
# только выжигала бы источник и сыпала ошибками. Сбрасывается первой удачной публикацией.
MAX_REPLACEMENTS_IN_ROW = 2
# «TikTok не отдаёт пост» бывает и временным — такой ролик вернётся в план через N дней.
UNAVAILABLE_RETRY_DAYS = 7
_dead_streak: dict[int, int] = {}
# Автодопарсинг истории: держим запас невыложенных кандидатов на столько дневных
# норм вперёд; если меньше — углубляемся в историю (не больше N проходов за раз).
BACKLOG_DAYS = int(os.getenv("BACKLOG_DAYS", "3"))
DEEPEN_MAX_PASSES = int(os.getenv("DEEPEN_MAX_PASSES", "3"))

PLATFORM_LABELS = {"tiktok": "TikTok", "likee": "Likee", "youtube": "YouTube Shorts", "vk": "VK"}

# ─── Глобальная пауза публикации (/stop, /startBot) ───────────────────────────
# Хранится в db.settings — переживает рестарт, читается планировщиком в _publish_job.
_PUBLISHING_PAUSED_KEY = "publishing_paused"


def is_publishing_paused() -> bool:
    return db.get_setting(_PUBLISHING_PAUSED_KEY, "0") == "1"


def set_publishing_paused(paused: bool) -> None:
    db.set_setting(_PUBLISHING_PAUSED_KEY, "1" if paused else "0")

# Сколько роликов перекодируется одновременно. На VPS с 1 ядром это 1: два
# параллельных ffmpeg не ускоряют работу, а только съедают память и CPU у бота.
VIDEO_PROCESS_CONCURRENCY = int(os.getenv("VIDEO_PROCESS_CONCURRENCY", "1"))

# Семафор публикации на аккаунт: лимиты VK считаются по токену, поэтому
# запросы одного аккаунта не идут лавиной, а разные аккаунты не блокируют друг друга.
_vk_account_semaphores: dict[int, asyncio.Semaphore] = {}

# Семафор обработки видео — общий на весь бот (ядро одно на всех).
_video_semaphore: asyncio.Semaphore | None = None


def _process_semaphore() -> asyncio.Semaphore:
    global _video_semaphore
    if _video_semaphore is None:
        _video_semaphore = asyncio.Semaphore(VIDEO_PROCESS_CONCURRENCY)
    return _video_semaphore


def _account_semaphore(account_id: int) -> asyncio.Semaphore:
    sem = _vk_account_semaphores.get(account_id)
    if sem is None:
        sem = asyncio.Semaphore(VK_PUBLISH_CONCURRENCY)
        _vk_account_semaphores[account_id] = sem
    return sem


# ─── Скачивание видео по ссылке ───────────────────────────────────────────────

async def _download(url: str, vk_token: str | None) -> tuple[str, str]:
    platform = detect_platform(url)
    if platform == "tiktok":
        return await download_tiktok(url, None)
    if platform == "likee":
        return await download_likee(url)
    if platform == "youtube":
        return await download_youtube(url, None)
    if platform == "vk":
        return await download_vk(url, vk_token)
    raise ValueError(f"Не удалось определить платформу по ссылке: {url}")


# ─── Обработка видео перед публикацией ────────────────────────────────────────

async def _process(file_path: str, telegram_id: int, *, url: str | None = None,
                   platform: str | None = None, vk_group_id: int | None = None,
                   vk_group_name: str | None = None, banner_job=None) -> tuple[str, str]:
    """Прогнать скачанный ролик через video_processor согласно настройке.

    Возвращает (путь для публикации, пометка для уведомления владельцу).
    Перекодирование блокирующее (ffmpeg), поэтому уходит в executor: бот
    продолжает отвечать на сообщения. Семафор не даёт двум роликам грузить
    единственное ядро одновременно. Любой сбой обработки НЕ срывает публикацию —
    уходит оригинал, а ошибка попадает в /errors.
    """
    mode = db.get_setting(video_processor.SETTING_MODE, video_processor.OFF)
    if not video_processor.is_enabled(mode) and banner_job is None:
        return file_path, ""
    downscale = db.get_setting(video_processor.SETTING_DOWNSCALE, "0") == "1"

    loop = asyncio.get_running_loop()
    try:
        async with _process_semaphore():
            new_path, status, detail, warnings = await loop.run_in_executor(
                None, video_processor.render_video, file_path, mode, downscale, banner_job
            )
    except Exception as exc:  # сам вызов не должен ронять публикацию
        logger.exception("Обработка видео: непредвиденный сбой")
        _record_error(telegram_id, exc, stage="обработка видео", platform=platform,
                      url=url, vk_group_id=vk_group_id, vk_group_name=vk_group_name)
        return file_path, "⚠️ обработка не удалась — оригинал (см. /errors)"

    # Плашка не удалась — ролик всё равно уходит (без неё), а причина — в /errors.
    for warning in warnings:
        _record_error(telegram_id, RuntimeError(warning), stage="плашка", platform=platform,
                      url=url, vk_group_id=vk_group_id, vk_group_name=vk_group_name)
    warn_note = "\n⚠️ плашка не наложена (см. /errors)" if warnings else ""

    if status == "done":
        video_processor.cleanup(file_path)  # исходник больше не нужен
        return new_path, f"🎬 {detail}{warn_note}"
    if status == "skipped":
        if not video_processor.is_enabled(mode):  # обработка выключена, не вышла только плашка
            return file_path, f"🎬 {detail}{warn_note}"
        return file_path, f"🎬 без обработки ({detail}){warn_note}"
    if status == "failed":
        _record_error(telegram_id, RuntimeError(detail), stage="обработка видео",
                      platform=platform, url=url, vk_group_id=vk_group_id,
                      vk_group_name=vk_group_name)
        return file_path, "⚠️ обработка не удалась — оригинал (см. /errors)"
    return file_path, ""


def _banner_job(rule_id: int, vk_token: str | None, vk_group_id: int, group_name: str):
    """BannerJob, если у правила включена плашка, иначе None."""
    try:  # настройки плашки не должны срывать публикацию
        rule = db.get_rule(rule_id)
        cfg = banner.parse_config(rule["banner"]) if rule else None
    except Exception:
        logger.exception("Плашка: не удалось прочитать настройки правила %s", rule_id)
        return None
    if not cfg:
        return None
    if not cfg["enabled"]:
        return None
    return banner.BannerJob(cfg=cfg, vk_token=vk_token, vk_group_id=vk_group_id,
                            group_name=group_name)


# ─── Публикация с семафором и ретраями ────────────────────────────────────────

async def _publish_to_vk(account_id, vk_token, vk_group_id, file_path, title, description) -> None:
    loop = asyncio.get_running_loop()
    semaphore = _account_semaphore(account_id)
    for attempt in range(1, VK_PUBLISH_RETRIES + 1):
        async with semaphore:
            try:
                await loop.run_in_executor(
                    None,
                    lambda: upload_to_vk(vk_token, vk_group_id, file_path, title, description),
                )
                return
            except VKError as exc:
                retryable = (exc.network or exc.code in VK_RETRYABLE_ERROR_CODES) and not exc.no_retry
                if not retryable or attempt == VK_PUBLISH_RETRIES:
                    raise
                last_exc = exc
        # Пауза вне семафора — другие ролики этого юзера могут публиковаться.
        delay = VK_RETRY_BASE_DELAY * (2 ** (attempt - 1)) + random.uniform(0, 2)
        logger.warning("Публикация не удалась (попытка %s/%s): %s. Повтор через %.1f c",
                       attempt, VK_PUBLISH_RETRIES, last_exc, delay)
        await asyncio.sleep(delay)


def _record_error(telegram_id, exc, *, stage=None, platform=None, url=None,
                  vk_group_id=None, vk_group_name=None) -> None:
    code = exc.code if isinstance(exc, VKError) else None
    eff_stage = stage or (exc.stage if isinstance(exc, VKError) else None)
    db.log_error(
        telegram_id, stage=eff_stage, platform=platform, url=url,
        vk_group_id=vk_group_id, vk_group_name=vk_group_name, error_code=code,
        message=str(exc),
        traceback="".join(tb_module.format_exception(type(exc), exc, exc.__traceback__)),
    )


# ─── Раскладка времени по слотам ──────────────────────────────────────────────

def parse_slots(slots_csv: str) -> list[int]:
    """'9,15,20' -> [9, 15, 20]. Отбрасывает мусор и часы вне 0..23."""
    hours = []
    for part in (slots_csv or "").split(","):
        part = part.strip()
        if part.isdigit():
            h = int(part)
            if 0 <= h <= 23 and h not in hours:
                hours.append(h)
    return sorted(hours)


def _publish_window(now: datetime) -> tuple[datetime, datetime]:
    """Окно равномерной раскладки: сегодняшнее (PUBLISH_WINDOW_START_HOUR..END_HOUR),
    если в нём ещё есть будущее время, иначе — окно завтрашнего дня целиком."""
    def window_for(date):
        start = MOSCOW_TZ.localize(datetime(date.year, date.month, date.day, PUBLISH_WINDOW_START_HOUR))
        end = MOSCOW_TZ.localize(datetime(date.year, date.month, date.day, PUBLISH_WINDOW_END_HOUR))
        return start, end

    today = now.date()
    start, end = window_for(today)
    floor = now + timedelta(minutes=2)
    if floor < end:
        return max(start, floor), end
    return window_for(today + timedelta(days=1))


def compute_publish_times(total: int, already: int, count: int, now: datetime) -> list[datetime]:
    """Вернуть count моментов публикации, равномерно раскиданных по окну публикации.

    Окно делится на `total` (дневная квота правила) равных интервалов; этот вызов
    забирает интервалы [already, already+count). Так несколько прогонов планирования
    за один день (рестарт + ежедневный job) не садятся в одну точку, а продолжают
    тот же ровный график — вместо кучкования вокруг нескольких фиксированных часов
    поток публикаций размазан по всему дню без резких скачков.
    """
    if count <= 0 or total <= 0:
        return []
    start, end = _publish_window(now)
    step = (end - start).total_seconds() / total
    times = []
    for i in range(already, already + count):
        offset = random.uniform(i * step, (i + 1) * step)
        times.append(start + timedelta(seconds=offset))
    return times


# ─── Планирование правила ─────────────────────────────────────────────────────

def _schedule_post_job(job_queue, post_row) -> None:
    """Поставить одну запланированную публикацию в job_queue."""
    when = datetime.fromtimestamp(post_row["publish_at"], tz=MOSCOW_TZ)
    now = datetime.now(MOSCOW_TZ)
    if when < now:
        when = now + timedelta(seconds=5)
    job_queue.run_once(
        _publish_job,
        when=when,
        data={"scheduled_post_id": post_row["id"]},
        name=f"post_{post_row['id']}",
    )


def plan_rule(job_queue, rule) -> int:
    """Разложить план по одному правилу. Вернуть кол-во поставленных публикаций."""
    from source_reader import fetch_candidates, SourceError

    rule_id = rule["id"]
    now = datetime.now(MOSCOW_TZ)

    # Дневная квота: N видео В ДЕНЬ, а не за вызов. Считаем, сколько по этому
    # правилу уже опубликовано и уже стоит в очереди на СЕГОДНЯ, и добираем
    # только остаток. Иначе повторный прогон (старт + ежедневный job) задвоил бы.
    day_start = MOSCOW_TZ.localize(datetime(now.year, now.month, now.day))
    day_end = day_start + timedelta(days=1)
    start_ts, end_ts = int(day_start.timestamp()), int(day_end.timestamp())
    already = (db.count_scheduled_between(rule_id, start_ts, end_ts)
               + db.count_published_between(rule_id, start_ts, end_ts))
    remaining = rule["videos_per_day"] - already
    if remaining <= 0:
        return 0

    # Равномерная раскладка: окно делится на videos_per_day интервалов, этот
    # прогон забирает следующие `remaining` (продолжая с индекса `already`) —
    # повторные прогоны/рестарты в пределах дня не задваивают и не кучкуются.
    times = compute_publish_times(rule["videos_per_day"], already, remaining, now)
    if not times:
        return 0

    # Исключаем уже опубликованные И уже стоящие в очереди — чтобы не задвоить, —
    # и ролики, которые площадка насовсем не отдаёт.
    unavailable = db.get_unavailable_ids()
    exclude = db.get_published_ids(rule_id) | db.get_scheduled_ids(rule_id) | unavailable

    try:
        candidates = fetch_candidates(
            rule["db_path"],
            username=rule["username"],
            min_duration=rule["min_duration"],
            max_duration=rule["max_duration"],
            order_dir=rule["order_dir"],
            exclude_ids=exclude,
            limit=remaining,
        )
    except SourceError as e:
        logger.warning("Правило %s: источник недоступен: %s", rule_id, e)
        _record_error(rule["telegram_id"], e, stage="чтение источника",
                      vk_group_id=rule["vk_group_id"], vk_group_name=rule["group_name"])
        return 0

    if not candidates:
        if not rule["allow_repost"]:
            return 0
        # Источник исчерпан + включена перезаливка: сбрасываем историю и начинаем круг заново.
        # scheduled_ids оставляем — не дублируем то, что уже стоит в очереди.
        db.clear_published(rule_id)
        logger.info("Правило %s (%s → %s): источник исчерпан, сброс для перезаливки",
                    rule_id, rule["source_name"], rule["group_name"])
        try:
            candidates = fetch_candidates(
                rule["db_path"],
                username=rule["username"],
                min_duration=rule["min_duration"],
                max_duration=rule["max_duration"],
                order_dir=rule["order_dir"],
                exclude_ids=db.get_scheduled_ids(rule_id) | unavailable,
                limit=remaining,
            )
        except SourceError as e:
            logger.warning("Правило %s: источник недоступен (перезаливка): %s", rule_id, e)
            _record_error(rule["telegram_id"], e, stage="чтение источника (перезаливка)",
                          vk_group_id=rule["vk_group_id"], vk_group_name=rule["group_name"])
            return 0
        if not candidates:
            return 0

    times = times[:len(candidates)]

    scheduled = 0
    for video, publish_time in zip(candidates, times):
        publish_at = int(publish_time.timestamp())
        post_id = db.add_scheduled_post(
            telegram_id=rule["telegram_id"],
            rule_id=rule_id,
            tt_video_id=video["tt_video_id"],
            url=video["url"],
            title=video["title"],
            description=rule["description"],
            vk_group_id=rule["vk_group_id"],
            vk_group_name=rule["group_name"],
            publish_at=publish_at,
            account_id=rule["account_id"],
        )
        if post_id is None:
            continue  # видео уже в очереди (гонка/второй экземпляр) — не задваиваем
        _schedule_post_job(job_queue, {"id": post_id, "publish_at": publish_at})
        scheduled += 1
    logger.info("Правило %s (%s → %s): запланировано %s видео",
                rule_id, rule["source_name"], rule["group_name"], scheduled)
    return scheduled


def schedule_test_now(job_queue, rule_id: int) -> tuple[bool, str]:
    """Поставить ОДНО новое видео правила на публикацию прямо сейчас (тест).

    Игнорирует дневную квоту (это ручная проверка настроек), но соблюдает дедуп.
    """
    from source_reader import fetch_candidates, SourceError

    rule = db.get_rule(rule_id)
    if not rule:
        return False, "Правило не найдено."
    if not rule["account_id"] or not db.get_vk_token_by_account(rule["account_id"]):
        return False, "Сначала задай VK токен для аккаунта этой группы."

    try:
        v, post_id = _schedule_next_video(job_queue, rule, delay_seconds=5)
    except SourceError as e:
        return False, f"Источник недоступен: {e}"
    if not v:
        return False, "Нет новых видео (все уже опубликованы или в очереди)."
    if post_id is None:
        return False, "Это видео уже стоит в очереди на публикацию."
    return True, f"▶️ Публикую тестовое видео (~через 5 сек):\n{v['url']}"


def _schedule_next_video(job_queue, rule, delay_seconds: int):
    """Поставить следующее по порядку правила видео на публикацию через delay_seconds.

    Соблюдает дедуп (опубликованные, очередь, недоступные), квоту не смотрит.
    Возвращает (видео | None, post_id | None). Бросает SourceError."""
    from source_reader import fetch_candidates

    rule_id = rule["id"]
    exclude = (db.get_published_ids(rule_id) | db.get_scheduled_ids(rule_id)
               | db.get_unavailable_ids())
    cands = fetch_candidates(
        rule["db_path"], username=rule["username"],
        min_duration=rule["min_duration"], max_duration=rule["max_duration"],
        order_dir=rule["order_dir"], exclude_ids=exclude, limit=1,
    )
    if not cands:
        return None, None
    v = cands[0]
    publish_at = int(datetime.now(MOSCOW_TZ).timestamp()) + delay_seconds
    post_id = db.add_scheduled_post(
        telegram_id=rule["telegram_id"], rule_id=rule_id,
        tt_video_id=v["tt_video_id"], url=v["url"], title=v["title"],
        description=rule["description"], vk_group_id=rule["vk_group_id"],
        vk_group_name=rule["group_name"], publish_at=publish_at,
        account_id=rule["account_id"],
    )
    if post_id is not None:
        _schedule_post_job(job_queue, {"id": post_id, "publish_at": publish_at})
    return v, post_id


def schedule_replacement(job_queue, rule_id: int) -> str | None:
    """Вместо недоступного ролика — следующий того же правила через REPLACEMENT_DELAY_SECONDS.

    Слот дня не пропадает: упавший пост не засчитан ни в очередь, ни в опубликованные,
    так что замена укладывается в дневную квоту. Если и замена окажется мёртвой, она
    тоже пометится и потянет следующую — цепочка конечна, ведь каждый мёртвый ролик
    выбывает навсегда. Возвращает url замены или None (правило выключено/нечего ставить).
    """
    from source_reader import SourceError

    rule = db.get_rule(rule_id)
    if not rule or not rule["enabled"]:
        return None
    try:
        v, post_id = _schedule_next_video(job_queue, rule, REPLACEMENT_DELAY_SECONDS)
    except SourceError as e:
        logger.warning("Правило %s: замену не поставить, источник недоступен: %s", rule_id, e)
        return None
    if not v or post_id is None:
        return None
    logger.info("Правило %s: вместо недоступного ролика ставлю %s", rule_id, v["url"])
    return v["url"]


# ─── Джобы ────────────────────────────────────────────────────────────────────

def _source_platform(source) -> str:
    """Платформа источника-аккаунта; у баз до миграции колонки нет — это TikTok."""
    return (source["platform"] if "platform" in source.keys() else None) or "tiktok"


# Один прогон по всем источникам за раз: ежедневный джоб и /reparse не накладываются.
_refresh_lock = asyncio.Lock()


def is_refreshing_sources() -> bool:
    return _refresh_lock.locked()


async def refresh_account_sources(context_or_app, on_result=None) -> int:
    """До-парсить все источники-аккаунты (собрать свежие ссылки в их базы).

    Каждый прогон парсера — блокирующий (сеть/yt-dlp), поэтому уводим в executor.
    Ошибка одного аккаунта не мешает остальным и логируется в /errors владельца.
    on_result(source, index, total, res | None, exc | None) — async-колбэк после
    каждого источника (прогресс для /reparse).
    """
    import account_source

    async with _refresh_lock:
        sources = db.get_account_sources()
        if not sources:
            return 0
        loop = asyncio.get_running_loop()
        refreshed = 0
        for i, s in enumerate(sources, 1):
            db_path = s["db_path"] or account_source.source_db_path(s["id"])
            start = s["parse_start"] if "parse_start" in s.keys() else 1
            platform = _source_platform(s)
            res, error = None, None
            try:
                res = await loop.run_in_executor(
                    None, account_source.refresh_account, s["account"], db_path,
                    account_source.PARSE_LIMIT, start, platform,
                )
                refreshed += 1
                logger.info("Источник %s (%s @%s): +%s новых",
                            s["id"], platform, res["username"], res["added"])
            except Exception as exc:
                error = exc
                logger.exception("Не удалось спарсить источник %s (%s)", s["id"], s["account"])
                _record_error(s["telegram_id"], exc, stage="парсинг аккаунта", platform=platform)
            if on_result:
                try:
                    await on_result(s, i, len(sources), res, error)
                except Exception:
                    logger.exception("Колбэк прогресса перепарсинга упал")
        return refreshed


def _min_remaining(src_rules, cap: int) -> int:
    """Минимальный запас невыложенных кандидатов среди правил источника.

    Считает по каждому правилу число видео в базе источника, не попавших ни в
    published, ни в очередь (с учётом фильтров правила), и берёт минимум —
    «слабое звено». cap ограничивает подсчёт: выше порога точное число не важно.
    """
    from source_reader import fetch_candidates

    worst = cap
    for r in src_rules:
        exclude = db.get_published_ids(r["id"]) | db.get_scheduled_ids(r["id"])
        cands = fetch_candidates(
            r["db_path"], username=r["username"],
            min_duration=r["min_duration"], max_duration=r["max_duration"],
            order_dir=r["order_dir"], exclude_ids=exclude, limit=cap,
        )
        worst = min(worst, len(cands))
        if worst == 0:
            break
    return worst


async def ensure_backlog(context_or_app) -> int:
    """Догрузить историю аккаунтов, у чьих правил кандидаты на исходе.

    Для каждого источника-аккаунта с активными правилами: если запас
    невыложенных кандидатов (минимум по его правилам) меньше BACKLOG_DAYS
    дневных норм — углубляемся в историю, пока запас не наберётся или пока не
    упрёмся в дно аккаунта (тогда ставим backfill_done, чтобы не долбить зря).
    Возвращает число выполненных проходов углубления.
    """
    import account_source
    from source_reader import SourceError

    account_sources = db.get_account_sources()
    if not account_sources:
        return 0
    rules = db.get_enabled_rules()
    rules_by_source: dict[int, list] = {}
    for r in rules:
        rules_by_source.setdefault(r["source_id"], []).append(r)

    loop = asyncio.get_running_loop()
    deepened = 0
    for src in account_sources:
        if src["backfill_done"]:
            continue  # вся история собрана — новые ролики ловит обычный до-парсинг
        src_rules = rules_by_source.get(src["id"])
        if not src_rules:
            continue  # нет активных правил — нечему заканчиваться
        db_path = src["db_path"] or account_source.source_db_path(src["id"])
        # запас на столько дней по самому «прожорливому» правилу источника
        need = max(r["videos_per_day"] for r in src_rules) * BACKLOG_DAYS

        for _ in range(DEEPEN_MAX_PASSES):
            try:
                remaining = _min_remaining(src_rules, need)
            except SourceError:
                break  # базы источника ещё нет — обычный до-парсинг её создаст
            if remaining >= need:
                break  # запаса хватает
            try:
                res = await loop.run_in_executor(
                    None, account_source.deepen_account, src["account"], db_path,
                    account_source.PARSE_STEP, _source_platform(src),
                )
            except Exception as exc:
                logger.exception("Не удалось углубить источник %s (%s)",
                                 src["id"], src["account"])
                _record_error(src["telegram_id"], exc,
                              stage="допарсинг истории", platform=_source_platform(src))
                break
            deepened += 1
            logger.info("Источник %s (@%s): углубление +%s новых (запас был %s/%s)",
                        src["id"], res["username"], res["added"], remaining, need)
            if res["exhausted"]:
                db.set_backfill_done(src["id"])
                break  # дошли до самого старого ролика аккаунта
            if not res["can_deepen"] or res["added"] == 0:
                break  # embed не умеет глубже / новых не пришло — на этот прогон всё
    return deepened


async def daily_plan_job(context) -> None:
    """Ежедневно: до-парсить аккаунты, докачать историю при нехватке, разложить план."""
    await refresh_account_sources(context)
    await ensure_backlog(context)

    rules = db.get_enabled_rules()
    loop = asyncio.get_running_loop()
    total = 0
    for rule in rules:
        try:
            n = await loop.run_in_executor(None, plan_rule, context.job_queue, rule)
            total += n
        except Exception:
            logger.exception("Необработанная ошибка при планировании правила %s", rule["id"])
    if total:
        logger.info("Ежедневный план: поставлено публикаций: %s (правил: %s)", total, len(rules))


async def _publish_job(context) -> None:
    """Публикация одного запланированного видео в момент слота."""
    post_id = context.job.data["scheduled_post_id"]

    # Публикация остановлена командой /stop: пост не публикуем и не теряем —
    # переставляем job на повторную проверку через PUBLISH_PAUSE_RECHECK_SECONDS.
    if is_publishing_paused():
        context.job_queue.run_once(
            _publish_job,
            when=timedelta(seconds=PUBLISH_PAUSE_RECHECK_SECONDS),
            data={"scheduled_post_id": post_id},
            name=f"post_{post_id}",
        )
        return

    # Актуальная строка из БД (правило могли удалить/выключить, токен сменить).
    posts = {p["id"]: p for p in db.get_scheduled_posts()}
    post = posts.get(post_id)
    if not post:
        return  # уже удалена (например, правило снесли)

    telegram_id = post["telegram_id"]
    rule_id = post["rule_id"]
    url = post["url"]
    account_id = post["account_id"]

    # Страховка от повторной публикации: если по этому правилу видео уже отмечено
    # опубликованным (задвоенный job, гонка, повторный запуск) — ничего не постим,
    # только убираем строку из очереди.
    if post["tt_video_id"] in db.get_published_ids(rule_id):
        logger.info("Пропуск публикации rule=%s video=%s: уже опубликовано",
                    rule_id, post["tt_video_id"])
        db.delete_scheduled_post(post_id)
        return
    group_name = post["vk_group_name"]
    vk_group_id = post["vk_group_id"]
    platform = detect_platform(url)
    file_path = None
    proc_note = ""

    try:
        if not account_id:
            raise VKError(None, "Аккаунт VK не привязан к группе", stage="проверка аккаунта")
        vk_token = db.get_vk_token_by_account(account_id)
        if not vk_token:
            raise VKError(None, "VK токен не задан для этого аккаунта", stage="проверка токена")

        file_path, title = await _download(url, vk_token)
        title = post["title"] or title
        sent_description = post["description"] or ""
        file_path, proc_note = await _process(
            file_path, telegram_id, url=url, platform=platform,
            vk_group_id=vk_group_id, vk_group_name=group_name,
            banner_job=_banner_job(rule_id, vk_token, vk_group_id, group_name),
        )
        await _publish_to_vk(account_id, vk_token, vk_group_id, file_path,
                             title, sent_description)

        db.mark_published(rule_id, post["tt_video_id"])
        _dead_streak.pop(rule_id, None)
        # Диагностика описания: показываем владельцу, что реально ушло в VK как
        # описание для КАЖДОГО ролика (чтобы отличить потерю на нашей стороне от
        # того, что VK не показал текст). Можно убрать после разбора.
        desc_note = f"📝 {sent_description[:60]}" if sent_description else "📝 (пусто)"
        try:
            text = f"✅ Опубликовано в «{group_name}»: {url}\n{desc_note}"
            if proc_note:
                text += f"\n{proc_note}"
            await context.bot.send_message(telegram_id, text)
        except Exception:
            pass
        logger.info("Опубликовано rule=%s video=%s в «%s»", rule_id, post["tt_video_id"], group_name)

    except Exception as exc:
        logger.exception("Ошибка автопубликации url=%s", url)
        stage = exc.stage if isinstance(exc, VKError) else "публикация"
        _record_error(telegram_id, exc, stage=stage, platform=platform, url=url,
                      vk_group_id=vk_group_id, vk_group_name=group_name)
        # Ролик удалён/скрыт — иначе правило брало бы его каждый день заново.
        reason = unavailable_reason(exc)
        skip_note = ""
        if reason:
            if reason == TIKTOK_BLOCKED_REASON:
                db.mark_unavailable(post["tt_video_id"], reason,
                                    ttl_seconds=UNAVAILABLE_RETRY_DAYS * 86400)
                skip_note = (f"\n⏭ Ролик недоступен — отложил его на "
                             f"{UNAVAILABLE_RETRY_DAYS} дн.")
            else:
                db.mark_unavailable(post["tt_video_id"], reason)
                skip_note = "\n⏭ Ролик недоступен — больше не ставлю его в план."
            streak = _dead_streak.get(rule_id, 0) + 1
            _dead_streak[rule_id] = streak
            replacement = None
            if streak <= MAX_REPLACEMENTS_IN_ROW:
                replacement = schedule_replacement(context.job_queue, rule_id)
            elif streak == MAX_REPLACEMENTS_IN_ROW + 1:
                skip_note += (f"\n🛑 Уже {streak} ролика подряд не скачиваются — похоже, "
                              f"TikTok закрыл аккаунт или блокирует IP. Замены остановил, "
                              f"дальше — только по расписанию.")
            if replacement:
                skip_note += (f"\n🔁 Вместо него через {REPLACEMENT_DELAY_SECONDS} с "
                              f"выложу следующий: {replacement}")
        try:
            await context.bot.send_message(
                telegram_id,
                f"❌ Не удалось опубликовать в «{group_name}»:\n{exc}\n\n"
                f"🔗 {url}\nℹ️ Подробности — в /errors{skip_note}",
            )
        except Exception:
            pass
    finally:
        # Публикация завершена (успех или финальная ошибка) — убираем из очереди.
        db.delete_scheduled_post(post_id)
        if file_path and os.path.exists(file_path):
            try:
                os.remove(file_path)
            except OSError:
                pass


# ─── Регистрация и восстановление ─────────────────────────────────────────────

async def restore_and_schedule(app) -> None:
    """post_init: восстановить очередь из БД и разложить план на сегодня.

    Сначала возвращаем в job_queue уже запланированные публикации (пережившие
    рестарт), затем догоняем план на сегодня для правил, у которых на сегодня
    ещё ничего не стоит.
    """
    restored = 0
    for post in db.get_scheduled_posts():
        _schedule_post_job(app.job_queue, post)
        restored += 1
    if restored:
        logger.info("Восстановлено запланированных публикаций: %s", restored)

    # Свежий старт: до-парсим аккаунты, чтобы в базах были актуальные ссылки,
    # и докачиваем историю, если запас невыложенных кандидатов уже на исходе.
    try:
        await refresh_account_sources(app)
        await ensure_backlog(app)
    except Exception:
        logger.exception("Ошибка стартового до-парсинга аккаунтов")

    # Догоняем сегодняшний план (plan_rule сам исключит уже стоящие в очереди).
    loop = asyncio.get_running_loop()
    total = 0
    for rule in db.get_enabled_rules():
        try:
            n = await loop.run_in_executor(None, plan_rule, app.job_queue, rule)
            total += n
        except Exception:
            logger.exception("Необработанная ошибка при планировании правила %s", rule["id"])
    if total:
        logger.info("Стартовый план: поставлено публикаций: %s", total)


def register_jobs(app) -> None:
    """Зарегистрировать ежедневную раскладку плана."""
    app.job_queue.run_daily(
        daily_plan_job,
        time=dtime(hour=DAILY_PLAN_HOUR, minute=DAILY_PLAN_MINUTE, tzinfo=MOSCOW_TZ),
        name="daily_plan",
    )
