# Проект: Автопостер VK

Telegram-бот, который автоматически публикует видео из базы парсера в VK-группы
по расписанию. Пользователь только настраивает; руками ничего не выкладывает.
Родственные проекты на десктопе: «парсер» (наполняет базы) и «бот для парсинга
вк» (ручная публикация — отсюда переиспользован downloader.py и логика VK).

## Стек
- Python 3.11+ (в образе 3.12), python-telegram-bot[job-queue]==21.6, yt-dlp, requests, pytz, python-dotenv.
- ffmpeg обязателен (перекодирование в H.264).

## Архитектура (модель данных)
Связь источник↔группа — многие-ко-многим через «правила» (rules).
- `sources` — источник = путь к SQLite базе парсера + опц. фильтр по нику.
- `vk_groups` — целевые группы.
- `rules` — пара (source_id, group_id) + настройки публикации (videos_per_day,
  slots, description, min/max_duration, order_dir, enabled). UNIQUE(source_id, group_id).
- `published` — дедуп НА ПРАВИЛО: UNIQUE(rule_id, tt_video_id).
- `scheduled_posts` — очередь публикаций, переживает рестарт (публикуем по url,
  видео качается в момент слота, а не заранее).

## Ключевые инварианты (НЕ сломать)
- **Дневная квота**: `plan_rule` планирует не N за вызов, а N в день. Остаток =
  videos_per_day − (запланировано сегодня + опубликовано сегодня). Иначе
  старт + ежедневный job задваивают. См. count_scheduled_between/count_published_between.
- **Дедуп на правило**, а не глобально: одно видео может уйти в разные группы.
- Источник читается **только на чтение** (`source_reader._connect_ro`, mode=ro) —
  файл базы парсера бот не меняет.
- Видео с неизвестной длительностью фильтр по секундам НЕ отбрасывает.
- **Недоступные ролики**: упавший пост в `published` не попадает, и правило брало бы его
  каждый день (а при order «old» — первым). Если ошибка скачивания означает «насовсем»
  (`downloader.unavailable_reason`: удалён/приватный; TikTok «IP blocked» = статус 10204 —
  только если DOWNLOAD_PROXY задан, т.е. прокси уже пробовали), `_publish_job` пишет id в
  `unavailable_videos` (общая на все правила), а plan_rule/schedule_test_now его исключают.
  Сетевые сбои и «слишком длинное» сюда не попадают. Сразу после пометки
  `schedule_replacement` ставит следующий ролик того же правила через
  REPLACEMENT_DELAY_SECONDS (60 с): слот дня не теряется, квота не превышается (упавший
  пост не засчитан). **Не больше MAX_REPLACEMENTS_IN_ROW (2) замен подряд** на правило
  (`_dead_streak`, в памяти, сброс удачной публикацией): TikTok отвечает 10204 подряд на
  ВСЕ ролики аккаунта, закрытого для региона/IP, — без лимита цепочка выжгла аккаунт и
  засыпала ошибками (было на живом). Поэтому 10204 (`TIKTOK_BLOCKED_REASON`) — пометка
  временная, `expires_at` = +UNAVAILABLE_RETRY_DAYS (7); удалён/приватный — навсегда (NULL).
- Токены маскируются в логах ошибок (db._sanitize): access_token=*** / vk1.a.***.

## Планировщик (scheduler.py)
- `restore_and_schedule` (post_init): вернуть очередь из БД + догнать план на сегодня.
- `register_jobs`: run_daily(daily_plan_job) в DAILY_PLAN_HOUR:MINUTE МСК.
- `_publish_job`: скачать → _publish_to_vk (семафор на юзера + ретраи) → mark_published
  → удалить scheduled_post. Успех/ошибка — уведомление владельцу; ошибка ещё в /errors.
- `compute_publish_times`: равномерная раскладка N по окну `PUBLISH_WINDOW_START_HOUR..
  PUBLISH_WINDOW_END_HOUR` МСК (по умолчанию 9..22) — окно делится на videos_per_day
  интервалов, повторный прогон продолжает с индекса `already`, а не начинает заново.
  Настройка «слоты» на правиле в раскладке больше не участвует (осталась в БД/UI,
  но декоративна) — сделано по просьбе пользователя, чтобы избежать резких скачков
  нагрузки на VK (см. flood control, код ошибки 9) и распределить поток ровно.
- **Глобальная пауза публикации** (`/stop`, `/startBot`, только ADMIN_IDS):
  `scheduler.is_publishing_paused()/set_publishing_paused()` — флаг в `db.settings`
  (ключ `publishing_paused`), переживает рестарт. `_publish_job` проверяет его ПЕРВЫМ
  делом (до чтения поста из БД) и, если пауза активна, не публикует и не теряет пост —
  переставляет сам себя на повтор через PUBLISH_PAUSE_RECHECK_SECONDS (60 с). Раскладка
  плана (daily_plan_job/restore_and_schedule) паузой НЕ блокируется — копится очередь,
  публикация просто не уходит в VK, пока не пришлют /startBot.

## Переиспользованный код
- `downloader.py` — копия из «бота для парсинга вк» (TikTok/Likee/YouTube/VK + H.264,
  MAX_VIDEO_DURATION=180, ослабленный SSL для VK CDN — осознанный компромисс).
- `vk.upload_to_vk` и резолв групп — портированы оттуда же.

## Деплой (Docker)
- На сервере бот работает в Docker (`docker-compose.yml`, код в /app, данные — volume
  ./data → /app/data). **`Dockerfile` копирует модули поимённо**: новый .py-модуль
  обязательно добавить в `COPY`, иначе контейнер падает с ModuleNotFoundError.
- В контейнер попадают только переменные, перечисленные в `environment` compose-файла
  (env_file нет) — новую переменную окружения добавлять туда же.
- **YouTube требует JS-рантайм**: без Deno yt-dlp получает неполный список форматов
  («Requested format is not available»). Deno копируется в образ из `denoland/deno:bin`,
  скрипты решения проверок (`yt-dlp-ejs`) приходят с `yt-dlp[default]` в requirements.
- yt-dlp ставится при сборке образа; обновить его — пересобрать без кэша
  (`docker compose build --no-cache`), `pip install` на хосте контейнер не видит.
- **Базовый образ — python:3.12-slim, не ниже 3.11**: yt-dlp и yt-dlp-ejs с конца 2026
  требуют >=3.11. На 3.10 pip молча ставил старые версии (yt-dlp 2026.10.21, ejs 0.8.0),
  решатель n-challenge падал (`addOnDisposeCallback is not a function`) — весь YouTube
  «Requested format is not available». Проверка версий в контейнере: `ytdiag.sh`
  на сервере (`sudo docker compose exec -T bot sh -s < ytdiag.sh`).

## Прокси для скачивания (TikTok, VLESS)
- `DOWNLOAD_PROXY` (env, **передаётся в контейнер через compose**): TikTok сначала
  качается напрямую (`proxy=""`), при сбое — повтор через него. `proxy=None` в
  `_download_ytdlp_sync` означает «по умолчанию» (DOWNLOAD_PROXY), `""` — «без прокси»;
  YouTube при None берёт YOUTUBE_PROXY, иначе DOWNLOAD_PROXY.
- yt-dlp не знает VLESS: ключ подключается через контейнер Xray (compose-профиль `vless`,
  `COMPOSE_PROFILES=vless`), который даёт SOCKS5 `xray:1080` — `DOWNLOAD_PROXY=socks5h://xray:1080`
  (`h` — DNS на стороне прокси). Конфиг собирает `vless_config.py` из `VLESS_URL` в
  `xray/config.json` (в .gitignore: там ключ). Порт 1080 наружу не публикуется.
  Поддержаны tcp/ws/grpc и none/tls/reality; прочее скрипт отвергает, а не гадает.
- `VLESS_URL` может быть адресом подписки (https://…, base64 или строки): берутся все vless,
  заглушки 0.0.0.0 отбрасываются, отбор по имени — `VLESS_PICK`/`VLESS_SKIP` (части имён через
  запятую). Несколько серверов → выходы `proxy-N` за балансировщиком leastPing + observatory
  (проверка `PROBE_URL` = tiktok.com раз в `PROBE_INTERVAL` = 10m). Чаще не ставить: у всех
  серверов подписки один ключ, на живом тесте поток подключений провайдер начал резать.
  Пока observatory не дал результатов, трафик идёт в proxy-0 (fallbackTag).
- VLESS — только для скачивания; загрузку в VK через зарубежный прокси не пускаем
  (для VK есть `VK_PROXIES`).

## Кнопки Telegram (bot.py)
- В сообщении **не больше 100 inline-кнопок**: иначе отправка/правка клавиатуры падает и
  список «не переключается». Все длинные списки листаются (`_paginate` + `_nav_row`,
  размеры — ACCOUNTS/SOURCES/RULES/GROUPS_PAGE_SIZE); новый список добавлять сразу со
  страницами.
- **Каждый `callback_data` обязан попадать в `pattern` какого-нибудь CallbackQueryHandler**
  в `main()`, иначе кнопка молча не работает (так было с `rule_gpg_`). Новую кнопку —
  сразу в шаблон; `tests/test_bot_keyboards.py::test_pager_callbacks_are_registered`.

## Проверка после изменений
```bash
python -m py_compile bot.py db.py vk.py scheduler.py source_reader.py downloader.py account_source.py parser_youtube.py banner.py video_processor.py
python -m pytest -q
# логика без сети: DATA_DIR=$(mktemp -d), init_db, plan_rule с фейковым job_queue
```
Реальную публикацию/Telegram локально не гоняем (нужны токены). bot.py импортируется
без запуска polling — этого достаточно для smoke-теста хендлеров.

## Источники-аккаунты (парсер встроен — Фаза 3 сделана)
- `sources.kind` = 'db' (внешний путь) | 'account' (бот парсит сам).
- `sources.platform` = 'tiktok' (по умолчанию, все старые источники) | 'youtube'
  (шортсы канала) | 'youtube_videos' (полноценные ролики канала, вкладка «Видео») —
  какой парсер ведёт account-источник. Платформа прокидывается в
  refresh_account/deepen_account из scheduler и bot (`_source_platform`).
- Для account: `sources.account` = ник, `db_path` = data/sources/<id>.db (ведёт бот).
- `parser_tiktok.py` — копия парсера из проекта «парсер» (не редактировать по мелочи,
  синхронизировать с оригиналом при изменениях). `account_source.py` — обёртка:
  refresh_account(account, db_path) прогоняет yt-dlp→embed и пишет в базу источника.
- До-парсинг: `scheduler.refresh_account_sources` вызывается в daily_plan_job (раз в
  сутки перед раскладкой) и в restore_and_schedule (при старте). Плюс кнопка
  «🔄 Обновить» в источнике (bot._refresh_source). Прогон парсера — в executor (блокирующий).
- `/reparse` (только ADMIN_IDS) — перепарсинг всех источников-аккаунтов всех юзеров в фоне
  (`application.create_task`), прогресс правкой одного сообщения через `on_result`
  у `refresh_account_sources`. `scheduler._refresh_lock`: ежедневный прогон и /reparse не
  накладываются (`is_refreshing_sources`).
- PARSE_LIMIT (env, передаётся через compose) — сколько последних видео проверять за
  прогон; не задан/пуст/0 (по умолчанию) — все ролики аккаунта (`account_source.UNLIMITED`,
  большое окно: parser_tiktok не правим). Длительности YouTube тогда ищутся не меньше
  чем по числу собранных роликов (а не только YOUTUBE_DURATION_SCAN).
- `parser_youtube.py` — шортсы YouTube (из тестового скрипта проекта «adrian»). Пишет
  в базу того же формата через `parser_tiktok.init_db/save_videos` (в `tt_video_id` —
  id шортса, url = youtube.com/shorts/<id>). Вкладка Shorts длительность не отдаёт, а
  запрос по каждому ролику ловит «Sign in to confirm you're not a bot» — длительность
  берётся из плейлиста загрузок канала (UU…) в плоском режиме (`fill_durations`).
  Её сбой парсинг не срывает: видео пишутся без длительности.
- Из России YouTube заблокирован: `YOUTUBE_PROXY` (иначе `DOWNLOAD_PROXY`) — прокси для
  парсинга и скачивания YouTube; `YOUTUBE_COOKIES` — путь к cookies.txt (скачивание
  по одному ролику без кук часто упирается в проверку «не бот»). Без переменной куки
  берутся из `data/youtube_cookies.txt` (`parser_youtube.cookies_path`), если файл есть;
  `*cookies*.txt` и `data/` — в .gitignore;
  `YOUTUBE_DURATION_SCAN` (1000) — сколько роликов плейлиста загрузок просматривать.
- **Полноценные ролики YouTube** (`youtube_videos`, «попробовать»): пишутся ссылками
  `watch?v=<id>`, шортсы — `shorts/<id>`; по форме ссылки `downloader.is_youtube_long_video`
  выбирает режим. Длинный ролик: лимит длительности только из env —
  `YOUTUBE_VIDEO_MAX_DURATION` (сек; не задан/пуст/0 — без лимита) вместо 180, формат — сразу H.264 не выше `YOUTUBE_VIDEO_MAX_HEIGHT` (1080), `_ensure_h264`
  НЕ вызывается (H.264 нужен только «Клипам», а перекод минут 1080p на 1 ядре — часы).
  Публикуется обычным видео (`upload_to_vk`). Обработка видео их пропускает (>60 с).
- **Язык звука YouTube**: у роликов бывает несколько дорожек (оригинал, автодубляж).
  `YOUTUBE_AUDIO_LANG` (по умолчанию `ru`, пусто — не вмешиваться) добавляет в селектор
  формата первую альтернативу со звуком `language^=ru` (`downloader._prefer_audio_lang`);
  нет такой дорожки — обычный выбор yt-dlp. Только для YouTube, TikTok не трогает.
- Если лимит задан, ролики длиннее него **не пишутся в базу источника** (`account_source._drop_too_long`):
  упавший на скачивании пост не попадает в published, и правило брало бы его каждый
  день. Поднимут лимит — до-парсинг их добавит. В deepen `exhausted` считается по
  полученным, а не сохранённым роликам.

## Обработка видео (video_processor.py)
- Режим хранится в `db.settings` (kv-таблица): `video_process_mode` (off/ultrafast/
  superfast/veryfast/faster) и `video_downscale` (0/1). Читает планировщик, поэтому
  БД, а не PicklePersistence. Меню «⚙️ Обработка» / `/process` — только ADMIN_IDS.
- Встроено в `scheduler._process`, вызывается в `_publish_job` между `_download` и
  `_publish_to_vk`. Executor + общий семафор VIDEO_PROCESS_CONCURRENCY (на 1 ядре — 1)
  + `nice`, чтобы бот отвечал во время перекода.
- **Инвариант**: обработка НИКОГДА не срывает публикацию. `process_video` не бросает
  исключений, возвращает (путь, статус, деталь); при `failed` публикуется оригинал,
  ошибка идёт в /errors, в «✅ Опубликовано» добавляется пометка.
- Ролики длиннее VIDEO_PROCESS_MAX_DURATION (60 с) не обрабатываются (статус
  `skipped`); неизвестная длительность обработку не отменяет.
- Метаданные не стираются в пустоту: `-map_metadata -1` + правдоподобный набор
  «снято на телефон» (creation_time, make/model/com.android.*, аппаратный encoder).
  `-fflags/-flags +bitexact` глушит Lavf/Lavc; тег encoder потока перекрывается явно.

## Плашка «Подписаться» (banner.py)
- Анимированная плашка поверх ролика **на правило**: `rules.banner` — JSON (`banner.parse_config`
  чинит мусор к умолчаниям, `dump_config`). Меню в боте: карточка правила → «🏷 Плашка»
  (`bn_*` → `banner_button`; тексты «Название/Подпись/Кнопка» — через rule_edit_conv,
  поля `btitle/bhint/bbtn`). «👁 Предпросмотр» присылает MP4-анимацию (`banner.preview`).
- Дизайн — прототип `overlays/subscribe_banner.html`; на сервере браузера нет, поэтому
  `banner.py` повторяет его таймлайн (@keyframes) на Pillow. Шрифт DejaVu берётся из
  matplotlib (эмодзи из названий выкидываются — `clean_text`, DejaVu их не рисует).
  Меняешь анимацию — меняй обе стороны.
- Название и аватарка — из VK (`vk.fetch_group_brand`, groups.getById fields=photo_200)
  **один раз**, дальше кеш `data/banners/group_<id>.*` без срока: обновляются только вручную
  кнопкой «🔄 Название и аватарка» (`group_brand(..., refresh=True)`, ошибка видна юзеру) —
  так захотел пользователь. Сбой VK при публикации → кеш / имя из бота и буква.
- Клип одного цикла (4,5 с, полоса шириной с ролик, qtrle с альфой) кешируется по хэшу
  настроек+названия+аватарки+размера (`data/banners/clip_*.mov`, чистка старше 7 дней).
- Наложение — в `video_processor.render_video` **тем же проходом ffmpeg**, что и «Обработка»
  (filter_complex: split клипа → setpts на секунды показа → overlay eof_action=pass).
  Обработка выключена → пресет `BANNER_X264_PRESET` (superfast), метаданные не трогаются.
  Ролики длиннее `BANNER_MAX_DURATION` (180 с) — без плашки.
- **Инвариант**: плашка, как и обработка, публикацию не срывает — `render_video` отдаёт
  предупреждения, scheduler пишет их в /errors (stage «плашка») и публикует ролик без неё.

## Метрика групп (metrics.py, только ADMIN_IDS; владелец — 968500846)
- `/metrics` или кнопка «📊 Метрика»: свежий снимок подписчиков всех групп всех юзеров
  (`vk.fetch_groups_members` → groups.getById fields=members_count, по 500 id) + отчёт
  **PDF-файлом** (`metrics.build_pdf`, matplotlib PdfPages, A4 альбом): титул со сводкой и
  общим графиком, «Сводка по аккаунтам», затем **по каждому VK-аккаунту** (`metrics._accounts`,
  подпись «имя · tg владельца») — таблица его групп (подписчики, Δ 1/7/30 дн, постов за 7 дн;
  по 22 на страницу) и мини-графики (3×3). Общая группа двух аккаунтов есть в обоих разделах,
  но в общий итог входит один раз. Текстовый отчёт тоже разбит по аккаунтам. В подписи к файлу — сводка. Кнопки:
  «📈 График 7/30/90 дн», «🔄 Обновить (PDF)», «📝 Текстом» (build_report).
- **Два режима (scope)**: `/metrics` (и кнопка) сначала спрашивает — «📋 Группы из бота»
  (`bot`, только vk_groups) или «🌐 Все группы аккаунтов» (`all`: плюс сообщества, где
  VK-аккаунт админ/редактор/модератор). `/metrics bot|all` — сразу PDF. Под отчётом кнопки
  несут scope (`met_chart_30_all`, `met_refresh_bot`, `met_text_all`, переключатель
  `met_scope_<other>`); старые кнопки без суффикса = `bot`. В `all` в PDF столбец «В боте»,
  в тексте пометка «· вне бота».
- Сообщества под управлением: `vk.fetch_managed_groups` → groups.get filter=admin,editor,moder
  extended=1 fields=members_count (по 1000, offset). Список — таблица `account_managed_groups`
  (account_id, vk_group_id), перезаписывается при КАЖДОМ снимке (`collect_snapshot` шаг 1;
  он же даёт подписчиков, getById для них не повторяется). Ошибка groups.get у аккаунта
  (нет права groups, код 15/7) снимок не срывает: список аккаунта остаётся прежним,
  id — в `accounts_failed`, в подписи к PDF пометка. Снимки копятся для обоих режимов всегда.
- В PDF без эмодзи (шрифт DejaVu Sans их не рисует) — кириллица работает.
- Прирост за день на графиках (`daily_series`) — только по группам, у которых есть
  значения за оба дня: новая группа поднимает линию суммы, но не столбец прироста.
  `/metrics <vk_group_id> [дней]` — график одной группы.
- Снимки — таблица `group_metrics`, ключ `vk_group_id` (не строка vk_groups): история
  переживает удаление группы, общая группа у двух юзеров запрашивается один раз, а
  токен второго — запасной, если первый упал.
- Ежедневный снимок: джоб `metrics_snapshot` в METRICS_HOUR:METRICS_MINUTE МСК (23:50);
  при старте — снимок через 2 мин, если последнему больше 20 ч.
- Δ без снимка на начало периода считается от первого снимка и помечается «*».

Telegram-бот, который автоматически публикует видео из базы парсера в VK-группы
по расписанию. Пользователь только настраивает; руками ничего не выкладывает.
Родственные проекты на десктопе: «парсер» (наполняет базы) и «бот для парсинга
вк» (ручная публикация — отсюда переиспользован downloader.py и логика VK).

## Не сделано
- Лимит длительности в .env (сейчас захардкожен в downloader.py, как в исходном боте).
- Instagram как источник (без входа почти ничего не отдаёт, риск бана аккаунта).
- Публикация в «Клипы» через shortVideo.* (проверена в «adrian», в бота не перенесена).
