"""Публикация видео в VK и вспомогательные вызовы VK API.

Логика перенесена из ручного бота: video.save → загрузка файла → wall.post,
с откатом видео при ошибке публикации записи. VKError несёт код и этап, чтобы
отличать временные сбои (ретраить) от фатальных.
"""

import itertools
import logging
import os
import random
import threading

import requests

logger = logging.getLogger(__name__)

VK_API_VERSION = "5.199"


# ─── Прокси-ротатор ───────────────────────────────────────────────────────────

def _build_proxy_dict(url: str) -> dict:
    return {"http": url, "https": url}


def _parse_proxy_list(env_val: str) -> list[dict]:
    result = []
    for part in env_val.split(","):
        part = part.strip()
        if part:
            result.append(_build_proxy_dict(part))
    return result


class _ProxyRotator:
    """Возвращает прокси для следующей загрузки с заданной вероятностью.

    VK_PROXIES — список прокси через запятую (http://user:pass@host:port).
    VK_PROXY_RATIO — доля загрузок через прокси (0.0–1.0, по умолчанию 1.0).
    """

    def __init__(self, proxies: list[dict], ratio: float):
        self._proxies = proxies
        self._ratio = max(0.0, min(1.0, ratio))
        self._cycle = itertools.cycle(proxies) if proxies else None
        self._lock = threading.Lock()

    def next(self) -> dict | None:
        """None — прямое соединение; dict — {'http': ..., 'https': ...}."""
        if not self._cycle or random.random() > self._ratio:
            return None
        with self._lock:
            return next(self._cycle)


_raw_proxies = os.getenv("VK_PROXIES", "").strip()
_proxy_ratio = float(os.getenv("VK_PROXY_RATIO", "1.0"))
_PROXY_ROTATOR = _ProxyRotator(_parse_proxy_list(_raw_proxies), _proxy_ratio)

# Коды ошибок VK, при которых имеет смысл повторить запрос.
VK_RETRYABLE_ERROR_CODES = {1, 6, 9, 10}  # неизвестная / too many / flood / internal


class VKError(RuntimeError):
    """Ошибка публикации в VK с кодом и этапом.

    network=True помечает сетевой сбой (а не ответ VK с error_code) — такие
    ошибки тоже имеет смысл повторять.
    """

    def __init__(self, code: int | None, message: str, *, stage: str | None = None,
                 network: bool = False, no_retry: bool = False):
        self.code = code
        self.stage = stage
        self.network = network
        # no_retry=True: повтор небезопасен, даже если ошибка выглядит временной
        # (например, ответ wall.post потерян — запись могла уже создаться).
        self.no_retry = no_retry
        super().__init__(message)


# ─── Резолв группы по ссылке/имени ────────────────────────────────────────────

def resolve_screen_name(vk_token: str, screen_name: str) -> dict | None:
    """utils.resolveScreenName: короткое имя -> {type, object_id}. None при сбое."""
    try:
        resp = requests.get(
            "https://api.vk.com/method/utils.resolveScreenName",
            params={"access_token": vk_token, "v": VK_API_VERSION, "screen_name": screen_name},
            timeout=15,
        ).json()
    except Exception:
        logger.exception("Ошибка resolveScreenName")
        return None
    if "error" in resp:
        logger.info("resolveScreenName error: %s", resp["error"])
        return None
    return resp.get("response") or None


def fetch_group_name(vk_token: str, group_id: int) -> str | None:
    """Название группы через groups.getById. None — если не удалось."""
    try:
        resp = requests.get(
            "https://api.vk.com/method/groups.getById",
            params={"access_token": vk_token, "v": VK_API_VERSION, "group_id": group_id},
            timeout=15,
        ).json()
    except Exception:
        logger.exception("Ошибка groups.getById")
        return None
    if "error" in resp:
        logger.info("groups.getById error: %s", resp["error"])
        return None
    response = resp.get("response")
    try:
        if isinstance(response, list):
            return response[0]["name"]
        if isinstance(response, dict):
            return response["groups"][0]["name"]
    except (KeyError, IndexError, TypeError):
        pass
    return None


def fetch_group_brand(vk_token: str, group_id: int) -> tuple[str | None, str | None]:
    """(название, ссылка на аватарку 200px) группы — для плашки «Подписаться»."""
    try:
        resp = requests.post(
            "https://api.vk.com/method/groups.getById",
            data={"access_token": vk_token, "v": VK_API_VERSION, "group_id": group_id,
                  "fields": "photo_200"},
            timeout=15,
        ).json()
    except Exception as exc:
        raise VKError(None, f"groups.getById: {exc}", stage="плашка", network=True) from exc
    if "error" in resp:
        err = resp["error"]
        raise VKError(err.get("error_code"), err.get("error_msg", "groups.getById"), stage="плашка")
    response = resp.get("response")
    items = response if isinstance(response, list) else (response or {}).get("groups") or []
    if not items:
        return None, None
    g = items[0]
    photo = g.get("photo_200") or g.get("photo_100")
    # Заглушка VK «нет аватарки» (camera_200.png) нам не нужна — нарисуем букву.
    if photo and "/images/camera" in photo:
        photo = None
    return g.get("name"), photo


def fetch_image(url: str, max_bytes: int = 2_000_000) -> bytes:
    """Скачать картинку (аватарку группы) с CDN VK."""
    resp = requests.get(url, timeout=20)
    resp.raise_for_status()
    if len(resp.content) > max_bytes:
        raise ValueError("картинка слишком большая")
    return resp.content


# groups.getById принимает до 500 id за вызов.
_GROUPS_BATCH = 500


def fetch_groups_members(vk_token: str, group_ids: list[int]) -> dict[int, tuple[int | None, str]]:
    """Число подписчиков групп: {group_id: (members_count, name)}.

    members_count = None, если VK его не отдал (закрытая/заблокированная группа).
    Группы, которых нет в ответе, в результат не попадают. Бросает VKError при
    ошибке API — вызывающий решает, пробовать ли другой токен.
    """
    result: dict[int, tuple[int | None, str]] = {}
    ids = [abs(int(g)) for g in group_ids]
    for i in range(0, len(ids), _GROUPS_BATCH):
        chunk = ids[i:i + _GROUPS_BATCH]
        try:
            # POST с телом, а не GET с params: при сетевой ошибке requests кладёт
            # URL с query-строкой в текст исключения, и токен утёк бы в логи.
            resp = requests.post(
                "https://api.vk.com/method/groups.getById",
                data={"access_token": vk_token, "v": VK_API_VERSION,
                      "group_ids": ",".join(map(str, chunk)), "fields": "members_count"},
                timeout=20,
            ).json()
        except Exception as exc:
            raise VKError(None, f"groups.getById: {exc}", stage="метрика", network=True) from exc
        if "error" in resp:
            err = resp["error"]
            raise VKError(err.get("error_code"), err.get("error_msg", "groups.getById"),
                          stage="метрика")
        response = resp.get("response")
        groups = response.get("groups", []) if isinstance(response, dict) else (response or [])
        for g in groups:
            try:
                result[int(g["id"])] = (g.get("members_count"), g.get("name") or "")
            except (KeyError, TypeError, ValueError):
                continue
    return result


# groups.get отдаёт до 1000 групп за вызов; дальше — по offset.
_MANAGED_BATCH = 1000


def fetch_managed_groups(vk_token: str) -> dict[int, tuple[int | None, str]]:
    """Все сообщества, где владелец токена админ, редактор или модератор:
    {group_id: (members_count, name)}.

    groups.get filter=admin,editor,moder — нужен пользовательский токен с правом
    groups. Бросает VKError при ошибке API (например, нет прав — код 15/7).
    """
    result: dict[int, tuple[int | None, str]] = {}
    offset = 0
    while True:
        try:
            # POST с телом, а не GET: токен не попадёт в текст сетевой ошибки.
            resp = requests.post(
                "https://api.vk.com/method/groups.get",
                data={"access_token": vk_token, "v": VK_API_VERSION, "extended": 1,
                      "filter": "admin,editor,moder", "fields": "members_count",
                      "count": _MANAGED_BATCH, "offset": offset},
                timeout=20,
            ).json()
        except Exception as exc:
            raise VKError(None, f"groups.get: {exc}", stage="метрика", network=True) from exc
        if "error" in resp:
            err = resp["error"]
            raise VKError(err.get("error_code"), err.get("error_msg", "groups.get"),
                          stage="метрика")
        response = resp.get("response") or {}
        items = response.get("items") or []
        for g in items:
            try:
                result[int(g["id"])] = (g.get("members_count"), g.get("name") or "")
            except (KeyError, TypeError, ValueError):
                continue
        offset += len(items)
        if not items or offset >= int(response.get("count") or 0):
            return result


# ─── Публикация ───────────────────────────────────────────────────────────────

def upload_to_vk(
    vk_token: str,
    vk_group_id: int,
    file_path: str,
    title: str,
    description: str,
) -> None:
    """Загружает видео в VK и сразу публикует запись на стене группы.

    Публикует немедленно — планирование времени делается на стороне бота, а не
    через publish_date, чтобы видео не появилось в разделе «Видео» раньше времени.
    """
    group_id = abs(int(vk_group_id))
    proxies = _PROXY_ROTATOR.next()
    logger.info("upload_to_vk: group_id=%s via_proxy=%s description=%r",
                group_id, proxies is not None, description)

    # ── Этап 1: video.save ────────────────────────────────────────────────
    stage = "VK video.save"
    save_data = {
        "access_token": vk_token,
        "v": VK_API_VERSION,
        "group_id": group_id,
        "name": title,
        "wallpost": 0,
    }
    if description:
        save_data["description"] = description
    try:
        save_resp = requests.post(
            "https://api.vk.com/method/video.save", data=save_data, timeout=30,
            proxies=proxies,
        ).json()
    except requests.exceptions.RequestException as exc:
        raise VKError(None, f"сетевая ошибка: {exc}", stage=stage, network=True) from exc
    logger.info("video.save response: %s", save_resp)

    if "error" in save_resp:
        e = save_resp["error"]
        raise VKError(e.get("error_code"), f"VK {e.get('error_code')}: {e.get('error_msg')}", stage=stage)

    video_id = save_resp["response"]["video_id"]
    owner_id = save_resp["response"]["owner_id"]
    upload_url = save_resp["response"]["upload_url"]

    # ── Этап 2: загрузка файла на upload-сервер ───────────────────────────
    stage = "загрузка файла в VK"
    try:
        with open(file_path, "rb") as f:
            upload_resp = requests.post(upload_url, files={"video_file": f}, timeout=300,
                                        proxies=proxies)
            upload_resp.raise_for_status()
            logger.info("video upload response: %s", upload_resp.text[:500])
    except requests.exceptions.RequestException as exc:
        raise VKError(None, f"сетевая ошибка: {exc}", stage=stage, network=True) from exc

    # ── Этап 3: wall.post ─────────────────────────────────────────────────
    stage = "VK wall.post"
    wall_params = {
        "access_token": vk_token,
        "v": VK_API_VERSION,
        "owner_id": f"-{group_id}",
        "message": description,
        "attachments": f"video{owner_id}_{video_id}",
        "from_group": 1,
    }
    try:
        wall_resp = requests.post(
            "https://api.vk.com/method/wall.post", data=wall_params, timeout=30,
            proxies=proxies,
        ).json()
    except requests.exceptions.RequestException as exc:
        # Видео уже залито, запрос ушёл — ответ мог потеряться уже ПОСЛЕ создания
        # записи. Повторять весь upload_to_vk нельзя: получим второй пост в том же
        # слоте. Помечаем no_retry и НЕ откатываем видео (запись могла пройти).
        raise VKError(None, f"сетевая ошибка (запись могла быть создана): {exc}",
                      stage=stage, network=True, no_retry=True) from exc
    logger.info("wall.post response: %s", wall_resp)

    if "error" in wall_resp:
        e = wall_resp["error"]
        # Откатываем залитое видео, чтобы оно не висело без записи.
        try:
            requests.post(
                "https://api.vk.com/method/video.delete",
                data={"access_token": vk_token, "v": VK_API_VERSION,
                      "owner_id": owner_id, "video_id": video_id},
                timeout=30, proxies=proxies,
            )
        except Exception:
            logger.exception("Не удалось откатить видео")
        raise VKError(e.get("error_code"), f"VK {e.get('error_code')}: {e.get('error_msg')}", stage=stage)
