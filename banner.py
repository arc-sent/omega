"""Анимированная плашка «Подписаться» поверх ролика.

Повторяет прототип overlays/subscribe_banner.html, но рисуется Pillow, а не браузером:
на сервере нет Chromium, а тащить его в образ ради плашки — сотни мегабайт.

Как работает:
  1. Настройки плашки — JSON в rules.banner (parse_config / dump_config).
  2. Название и аватарка группы берутся из VK (vk.fetch_group_brand) один раз и
     хранятся на диске; обновляются только вручную (group_brand(..., refresh=True)).
  3. render_clip рисует один цикл анимации (CLIP_SECONDS) в полосу шириной с ролик и
     кодирует её в .mov с прозрачностью (qtrle). Клип кешируется по хэшу всего, что
     влияет на картинку, — повторные публикации в ту же группу его не перерисовывают.
  4. plan() возвращает OverlayPlan: где положить полосу и в какие секунды ролика
     показать клип. Наложение делает video_processor (тот же проход ffmpeg, что и
     обработка, — второй раз видео не перекодируется).

Модуль синхронный — вызывать из executor'а.
"""

from __future__ import annotations

import glob
import hashlib
import importlib.util
import io
import json
import logging
import os
import subprocess
import time
import unicodedata
from dataclasses import dataclass, field

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

logger = logging.getLogger(__name__)

DATA_DIR = os.getenv("DATA_DIR", os.path.join(os.path.dirname(os.path.abspath(__file__)), "data"))
CACHE_DIR = os.path.join(DATA_DIR, "banners")
CLIP_CACHE_DAYS = 7

# Ролики длиннее лимита идут без плашки: перекод минут 1080p на одном ядре — это часы.
MAX_DURATION = int(os.getenv("BANNER_MAX_DURATION", "180"))
# Пресет x264, если плашка нужна, а общая «Обработка» выключена.
X264_PRESET = os.getenv("BANNER_X264_PRESET", "superfast")
X264_CRF = 23
# Пауза между повторами в режиме «весь ролик».
REPEAT_GAP = float(os.getenv("BANNER_REPEAT_GAP", "8"))

FPS = 30
CLIP_SECONDS = 4.5      # один цикл — как --loop в прототипе
START_AT = 1.0          # первая плашка — через секунду после начала
END_MARGIN = 0.5        # последняя плашка уходит за полсекунды до конца
SS = 3                  # суперсэмплинг спрайтов: рисуем в 3×, уменьшаем — сглаживание

# ─── Настройки ────────────────────────────────────────────────────────────────

POSITIONS = {"top": "сверху", "center": "по центру", "bottom": "снизу"}
WHEN = {
    "start": "в начале",
    "end": "в конце",
    "both": "в начале и в конце",
    "loop": "весь ролик (повтор)",
}
COLORS = {
    "vk":     ("синий VK",    (0, 119, 255)),
    "red":    ("красный",     (255, 45, 45)),
    "green":  ("зелёный",     (29, 185, 84)),
    "orange": ("оранжевый",   (255, 138, 0)),
    "purple": ("фиолетовый",  (138, 63, 252)),
}
SIZES = {"s": ("маленькая", 0.85), "m": ("средняя", 1.0), "l": ("большая", 1.18)}

DEFAULTS = {
    "enabled": False,
    "position": "top",
    "when": "start",
    "color": "vk",
    "size": "m",
    "click": True,                         # курсор нажимает → «Вы подписаны»
    "title": None,                         # None — название группы из VK
    "hint": "Новые видео каждый день",     # "" — без подписи
    "button": "Подписаться",
}
DONE_LABEL = "Вы подписаны"
MAX_TEXT = 40


def parse_config(raw: str | None) -> dict:
    """Настройки из rules.banner; битый/пустой JSON — настройки по умолчанию."""
    cfg = dict(DEFAULTS)
    if raw:
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            data = {}
        if isinstance(data, dict):
            for key in DEFAULTS:
                if key in data:
                    cfg[key] = data[key]
    # Значения вне допустимых — к умолчанию, а не падение при публикации.
    for key, allowed in (("position", POSITIONS), ("when", WHEN), ("color", COLORS), ("size", SIZES)):
        if cfg[key] not in allowed:
            cfg[key] = DEFAULTS[key]
    cfg["enabled"] = bool(cfg["enabled"])
    cfg["click"] = bool(cfg["click"])
    for key in ("title", "hint", "button"):
        if cfg[key] is not None:
            cfg[key] = str(cfg[key])[:MAX_TEXT]
    if not (cfg["button"] or "").strip():
        cfg["button"] = DEFAULTS["button"]
    return cfg


def dump_config(cfg: dict) -> str:
    return json.dumps({k: cfg.get(k, v) for k, v in DEFAULTS.items()}, ensure_ascii=False)


def cycle(options: dict, current: str) -> str:
    """Следующее значение по кругу — для кнопок-переключателей в боте."""
    keys = list(options)
    return keys[(keys.index(current) + 1) % len(keys)] if current in keys else keys[0]


def describe(cfg: dict) -> str:
    """Короткая строка для карточки правила."""
    if not cfg["enabled"]:
        return "выкл"
    return f"вкл · {POSITIONS[cfg['position']]} · {WHEN[cfg['when']]}"


# ─── Расписание показов в ролике ──────────────────────────────────────────────

def show_times(when: str, duration: float | None) -> list[float]:
    """Секунды ролика, в которые стартует клип плашки."""
    L = CLIP_SECONDS
    if not duration or duration <= 0:
        return [START_AT]                     # длительность неизвестна — хотя бы в начале
    if duration < L + START_AT:
        return [0.0]
    start = START_AT
    end = max(0.0, duration - L - END_MARGIN)
    if when == "end":
        return [round(end, 2)]
    if when == "both":
        return [start, round(end, 2)] if end >= start + L + 1 else [start]
    if when == "loop":
        out, t = [], start
        while t + L <= duration + 0.01:
            out.append(round(t, 2))
            t += L + REPEAT_GAP
        return out or [start]
    return [start]


# ─── Шрифты и текст ───────────────────────────────────────────────────────────

def _font_dirs() -> list[str]:
    dirs = []
    spec = importlib.util.find_spec("matplotlib")   # DejaVu идёт с matplotlib (уже в образе)
    if spec and spec.submodule_search_locations:
        dirs.append(os.path.join(list(spec.submodule_search_locations)[0], "mpl-data", "fonts", "ttf"))
    dirs += ["/usr/share/fonts/truetype/dejavu", "/usr/share/fonts/dejavu"]
    return dirs


def _font(bold: bool, size: int) -> ImageFont.FreeTypeFont:
    name = "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf"
    for d in _font_dirs():
        path = os.path.join(d, name)
        if os.path.exists(path):
            return ImageFont.truetype(path, size)
    raise RuntimeError("Не найден шрифт DejaVu Sans (ставится вместе с matplotlib)")


def clean_text(text: str | None) -> str:
    """Убрать эмодзи и служебные символы: DejaVu рисует их пустыми квадратами."""
    out = []
    for ch in text or "":
        cat = unicodedata.category(ch)
        if cat in ("So", "Cs", "Co", "Cn", "Cc", "Cf") or cat.startswith("M") and ord(ch) >= 0xFE00:
            continue
        out.append(ch)
    return " ".join("".join(out).split())


def _fit(draw: ImageDraw.ImageDraw, text: str, font, max_w: int) -> str:
    if draw.textlength(text, font=font) <= max_w:
        return text
    while text and draw.textlength(text + "…", font=font) > max_w:
        text = text[:-1]
    return (text.rstrip() + "…") if text else ""


# ─── Спрайты ──────────────────────────────────────────────────────────────────

def _rgba(rgb, a=255):
    return (*rgb, a)


def _down(img: Image.Image) -> Image.Image:
    return img.resize((max(1, round(img.width / SS)), max(1, round(img.height / SS))), Image.LANCZOS)


def _circle_avatar(avatar: Image.Image | None, d: int, letter: str, accent) -> Image.Image:
    D = d * SS
    if avatar is not None:
        src = avatar.convert("RGB")
        side = min(src.size)
        src = src.crop(((src.width - side) // 2, (src.height - side) // 2,
                        (src.width + side) // 2, (src.height + side) // 2)).resize((D, D), Image.LANCZOS)
    else:
        src = Image.new("RGB", (D, D))
        dr = ImageDraw.Draw(src)
        for y in range(D):  # диагональный градиент accent → фиолетовый, как в прототипе
            k = y / max(1, D - 1)
            c = tuple(round(accent[i] * (1 - k) + (138, 63, 252)[i] * k) for i in range(3))
            dr.line([(0, y), (D, y)], fill=c)
        f = _font(True, int(D * 0.42))
        dr.text((D / 2, D / 2), letter, font=f, fill="white", anchor="mm")
    mask = Image.new("L", (D, D), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, D - 1, D - 1), fill=255)
    out = Image.new("RGBA", (D, D), (0, 0, 0, 0))
    out.paste(src, (0, 0), mask)
    ImageDraw.Draw(out).ellipse((0, 0, D - 1, D - 1), outline=(255, 255, 255, 60), width=2 * SS)
    return _down(out)


def _bell(size: int) -> Image.Image:
    S = size * SS
    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    w = (255, 255, 255, 255)
    d.ellipse((S * .40, S * .04, S * .60, S * .22), fill=w)                       # ушко
    d.pieslice((S * .20, S * .14, S * .80, S * .74), 180, 360, fill=w)            # купол
    d.polygon([(S * .20, S * .44), (S * .80, S * .44), (S * .90, S * .76), (S * .10, S * .76)], fill=w)
    d.rounded_rectangle((S * .04, S * .70, S * .96, S * .80), radius=S * .05, fill=w)
    d.ellipse((S * .38, S * .78, S * .62, S * .96), fill=w)                       # язычок
    return _down(img)


def _check(size: int) -> Image.Image:
    S = size * SS
    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    ImageDraw.Draw(img).line([(S * .2, S * .52), (S * .42, S * .72), (S * .8, S * .3)],
                             fill="white", width=max(2, int(S * .13)), joint="curve")
    return _down(img)


def _cursor(size: int) -> Image.Image:
    S = size * SS
    k = S / 24
    pts = [(4, 2), (19, 11), (12.5, 12.6), (16, 20), (13.4, 21.3), (9.8, 14), (4, 18)]
    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    ImageDraw.Draw(img).polygon([(x * k, y * k) for x, y in pts], fill="white",
                                outline="black", width=max(1, int(1.2 * k)))
    return _down(img)


def _pill(w: int, h: int, fill, outline=None) -> Image.Image:
    img = Image.new("RGBA", (w * SS, h * SS), (0, 0, 0, 0))
    ImageDraw.Draw(img).rounded_rectangle((0, 0, w * SS - 1, h * SS - 1), radius=h * SS // 2,
                                          fill=fill, outline=outline, width=SS if outline else 0)
    return _down(img)


@dataclass
class _Sprites:
    body: Image.Image             # подложка с аватаркой и текстом, с тенью
    body_off: tuple[int, int]     # где лежит сама «таблетка» внутри body (отступ тени)
    pill_w: int
    pill_h: int
    btn_box: tuple[int, int, int, int]   # кнопка относительно таблетки
    btn_idle: Image.Image
    btn_done: Image.Image
    btn_mask: Image.Image
    bell: Image.Image
    bell_pos: tuple[int, int]     # относительно кнопки
    cursor: Image.Image
    u: float                      # 1 «пиксель» прототипа в пикселях ролика


def _build_sprites(cfg: dict, title: str, avatar: Image.Image | None, width: int) -> _Sprites:
    u = width / 360 * SIZES[cfg["size"]][1]
    accent = COLORS[cfg["color"]][1]
    U = lambda v: max(1, round(v * u))  # noqa: E731

    pad, av, gap = U(8), U(38), U(9)
    btn_h, btn_pad, icon, icon_gap = U(36), U(12), U(15), U(5)
    f_name, f_hint, f_btn = (_font(True, U(14) * SS), _font(False, U(11) * SS), _font(True, U(13) * SS))
    probe = ImageDraw.Draw(Image.new("RGBA", (1, 1)))

    button = clean_text(cfg["button"]) or DEFAULTS["button"]
    labels = [button, DONE_LABEL] if cfg["click"] else [button]
    label_w = max(probe.textlength(t, font=f_btn) for t in labels) / SS
    btn_w = round(2 * btn_pad + icon + icon_gap + label_w)

    title = clean_text(title) or "Группа"
    hint = clean_text(cfg["hint"])
    max_pill = round(width * 0.94)
    text_max = max_pill - (2 * pad + av + 2 * gap + btn_w)
    # Длинное название сначала уменьшаем (до 11 px прототипа), и только потом режем «…».
    for size in (14, 13, 12, 11):
        f_name = _font(True, U(size) * SS)
        if probe.textlength(title, font=f_name) / SS <= text_max:
            break
    want = max(probe.textlength(title, font=f_name), probe.textlength(hint, font=f_hint) if hint else 0) / SS
    text_w = max(U(40), min(round(want) + 2, text_max))
    title = _fit(probe, title, f_name, text_w * SS)
    hint = _fit(probe, hint, f_hint, text_w * SS) if hint else ""

    pill_h = 2 * pad + max(av, btn_h)
    pill_w = 2 * pad + av + gap + text_w + gap + btn_w

    # таблетка + тень
    shadow_m = U(16)
    body = Image.new("RGBA", (pill_w + 2 * shadow_m, pill_h + 2 * shadow_m), (0, 0, 0, 0))
    sh = Image.new("RGBA", body.size, (0, 0, 0, 0))
    ImageDraw.Draw(sh).rounded_rectangle(
        (shadow_m, shadow_m + U(5), shadow_m + pill_w, shadow_m + pill_h + U(5)),
        radius=pill_h // 2, fill=(0, 0, 0, 120))
    body.alpha_composite(sh.filter(ImageFilter.GaussianBlur(U(8))))
    body.alpha_composite(_pill(pill_w, pill_h, (18, 18, 22, 205), (255, 255, 255, 28)), (shadow_m, shadow_m))

    ox, oy = shadow_m, shadow_m
    letter = (title[:1] or "?").upper()
    body.alpha_composite(_circle_avatar(avatar, av, letter, accent), (ox + pad, oy + (pill_h - av) // 2))

    # текст: рисуем в 3× на отдельном слое и уменьшаем — так он сглажен
    tx = pad + av + gap
    layer = Image.new("RGBA", (text_w * SS, pill_h * SS), (0, 0, 0, 0))
    dl = ImageDraw.Draw(layer)
    if hint:
        dl.text((0, pill_h * SS / 2 - U(1) * SS), title, font=f_name, fill="white", anchor="ls")
        dl.text((0, pill_h * SS / 2 + U(2) * SS), hint, font=f_hint, fill=(255, 255, 255, 165), anchor="lt")
    else:
        dl.text((0, pill_h * SS / 2), title, font=f_name, fill="white", anchor="lm")
    body.alpha_composite(_down(layer), (ox + tx, oy))

    # кнопка в двух состояниях
    bx = pill_w - pad - btn_w
    by = (pill_h - btn_h) // 2

    def make_btn(color, text) -> Image.Image:
        img = _pill(btn_w, btn_h, _rgba(color))
        lay = Image.new("RGBA", (btn_w * SS, btn_h * SS), (0, 0, 0, 0))
        cx = (btn_pad + icon + icon_gap + label_w / 2) * SS
        ImageDraw.Draw(lay).text((cx, btn_h * SS / 2), text, font=f_btn, fill="white", anchor="mm")
        img.alpha_composite(_down(lay))
        return img

    btn_idle = make_btn(accent, button)
    btn_done = make_btn((58, 58, 60), DONE_LABEL)
    btn_done.alpha_composite(_check(icon), (btn_pad, (btn_h - icon) // 2))
    mask = _pill(btn_w, btn_h, (255, 255, 255, 255)).getchannel("A")

    return _Sprites(
        body=body, body_off=(ox, oy), pill_w=pill_w, pill_h=pill_h,
        btn_box=(bx, by, btn_w, btn_h), btn_idle=btn_idle, btn_done=btn_done, btn_mask=mask,
        bell=_bell(icon), bell_pos=(btn_pad, (btn_h - icon) // 2),
        cursor=_cursor(U(26)), u=u,
    )


# ─── Таймлайн (повторяет @keyframes прототипа) ────────────────────────────────

def _bezier(x1, y1, x2, y2):
    def bez(t, a, b):
        return 3 * a * (1 - t) ** 2 * t + 3 * b * (1 - t) * t ** 2 + t ** 3

    def ease(x):
        lo, hi = 0.0, 1.0
        for _ in range(30):
            mid = (lo + hi) / 2
            if bez(mid, x1, x2) < x:
                lo = mid
            else:
                hi = mid
        return bez((lo + hi) / 2, y1, y2)
    return ease


_DROP = _bezier(.2, .9, .25, 1.15)    # выезд с лёгким перелётом
_INOUT = _bezier(.42, 0, .58, 1)


def _keys(p: float, frames: list[tuple[float, float]]) -> float:
    """Линейная интерполяция по ключам [(доля цикла, значение)]."""
    if p <= frames[0][0]:
        return frames[0][1]
    for (p0, v0), (p1, v1) in zip(frames, frames[1:]):
        if p <= p1:
            return v0 + (v1 - v0) * ((p - p0) / (p1 - p0) if p1 > p0 else 1)
    return frames[-1][1]


def _enter(p: float) -> float:
    """1 — плашка на месте, 0 — за краем (с перелётом на въезде)."""
    if p < .10:
        return _DROP(p / .10)
    if p < .84:
        return 1.0
    if p < .96:
        return 1 - _DROP((p - .84) / .12)
    return 0.0


# ─── Кадры ────────────────────────────────────────────────────────────────────

@dataclass
class _Geometry:
    width: int
    strip_h: int
    strip_y: int        # где полоса лежит в кадре ролика
    rest_x: int         # левый верх body в полосе, когда плашка на месте
    rest_y: int


def _geometry(sp: _Sprites, cfg: dict, width: int, height: int) -> _Geometry:
    bw, bh = sp.body.size
    ox, oy = sp.body_off
    margin = round(30 * sp.u)                      # курсор и волна свисают под плашку
    x = (width - bw) // 2
    if cfg["position"] == "top":
        pill_top = round(height * 0.07)
        strip_h = pill_top - oy + bh + margin
        return _Geometry(width, _even(strip_h), 0, x, pill_top - oy)
    if cfg["position"] == "bottom":
        pill_top = round(height * 0.88) - sp.pill_h
        strip_y = max(0, pill_top - oy - margin)
        strip_y -= (height - strip_y) % 2          # высота полосы чётная и не за краем кадра
        return _Geometry(width, height - strip_y, strip_y, x, pill_top - oy - strip_y)
    pill_top = round(height * 0.46)
    strip_h = min(_even(bh + 2 * margin), height - height % 2)
    strip_y = min(max(0, pill_top - oy - margin), height - strip_h)
    return _Geometry(width, strip_h, strip_y, x, pill_top - oy - strip_y)


def _even(v: int) -> int:
    return v + (v % 2)


def _with_opacity(img: Image.Image, k: float) -> Image.Image:
    if k >= 0.999:
        return img
    out = img.copy()
    out.putalpha(img.getchannel("A").point(lambda a: int(a * max(0.0, k))))
    return out


def render_frame(sp: _Sprites, geo: _Geometry, cfg: dict, t: float) -> Image.Image:
    """Один кадр полосы с плашкой в момент t (секунды от начала цикла)."""
    p = (t % CLIP_SECONDS) / CLIP_SECONDS
    frame = Image.new("RGBA", (geo.width, geo.strip_h), (0, 0, 0, 0))
    e = _enter(p)
    if e <= 0.001 and not (0 < p < .10):
        return frame

    ox, oy = sp.body_off
    bx, by, bw, bh = sp.btn_box
    click = cfg["click"]

    # ── кнопка ──
    done = click and p >= .52
    if click:
        scale = _keys(p, [(.50, 1), (.52, .9), (.55, 1.05), (.58, 1)])
    else:  # без клика кнопка просто «дышит», чтобы притянуть взгляд
        scale = _keys(p, [(.45, 1), (.52, 1.07), (.60, 1)])
    btn = (sp.btn_done if done else sp.btn_idle).copy()  # смена мгновенная, её прячет «нажатие»
    if not done:
        angle = _keys(p, [(.10, 0), (.12, 22), (.14, -20), (.16, 16), (.18, -12), (.20, 6), (.22, 0)])
        bell = sp.bell.rotate(-angle, resample=Image.BICUBIC, center=(sp.bell.width / 2, sp.bell.height * .1))
        btn.alpha_composite(bell, sp.bell_pos)
        if .22 <= p <= .34:  # блик
            k = _INOUT((p - .22) / .12)
            sw = int(bw * .4)
            sx = int(-bw * .6 + (bw * 1.9) * k)
            shine = Image.new("RGBA", btn.size, (0, 0, 0, 0))
            grad = Image.linear_gradient("L").rotate(90, expand=True).resize((sw, bh))
            tri = grad.point(lambda v: int(130 * (1 - abs(v - 128) / 128)))
            shine.paste((255, 255, 255, 255), (sx, 0), tri)
            shine.putalpha(ImageChops.multiply(shine.getchannel("A"), sp.btn_mask))
            btn.alpha_composite(shine)
    if abs(scale - 1) > 0.002:
        nw, nh = max(1, round(bw * scale)), max(1, round(bh * scale))
        btn = btn.resize((nw, nh), Image.BICUBIC)
    else:
        nw, nh = bw, bh

    layer = sp.body.copy()
    layer.alpha_composite(btn, (ox + bx + (bw - nw) // 2, oy + by + (bh - nh) // 2))

    # ── курсор и волна (рисуем в слой с запасом под свисание) ──
    extra = round(40 * sp.u)
    canvas = Image.new("RGBA", (layer.width + extra, layer.height + extra), (0, 0, 0, 0))
    canvas.alpha_composite(layer)
    if click:
        tip_x, tip_y = ox + bx + int(bw * .72), oy + by + int(bh * .55)
        off = _keys(p, [(.36, 1), (.46, 0), (.70, 0), (.78, 1)])
        alpha = _keys(p, [(.36, 0), (.46, 1), (.70, 1), (.78, 0)])
        cs = _keys(p, [(.50, 1), (.52, .82), (.55, 1)])
        if alpha > 0.01:
            cur = sp.cursor
            if abs(cs - 1) > 0.01:
                cur = cur.resize((max(1, round(cur.width * cs)), max(1, round(cur.height * cs))), Image.BICUBIC)
            cx = int(tip_x - cur.width * 4 / 24 + off * 60 * sp.u)
            cy = int(tip_y - cur.height * 2 / 24 + off * 46 * sp.u)
            if .52 <= p <= .62:
                k = (p - .52) / .10
                r = 5 * sp.u * (0.5 + 3 * k)
                ring = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
                ImageDraw.Draw(ring).ellipse((tip_x - r, tip_y - r, tip_x + r, tip_y + r),
                                             outline=(255, 255, 255, int(255 * (1 - k))),
                                             width=max(1, round(2 * sp.u)))
                canvas.alpha_composite(ring)
            canvas.alpha_composite(_with_opacity(cur, alpha), (max(0, cx), max(0, cy)))

    # ── положение плашки ──
    opacity = min(1.0, max(0.0, e if e < 1 else 1.0))
    x, y = geo.rest_x, geo.rest_y
    pos = cfg["position"]
    if pos == "center":
        s = max(0.05, 0.3 + 0.7 * e)
        if abs(s - 1) > 0.002:
            w2, h2 = max(1, round(canvas.width * s)), max(1, round(canvas.height * s))
            # масштаб вокруг центра таблетки
            cxp, cyp = ox + sp.pill_w / 2, oy + sp.pill_h / 2
            canvas = canvas.resize((w2, h2), Image.BICUBIC)
            x = round(geo.rest_x + cxp - cxp * s)
            y = round(geo.rest_y + cyp - cyp * s)
    else:
        dist = 2.6 * sp.pill_h * (1 - e)
        y = round(geo.rest_y - dist if pos == "top" else geo.rest_y + dist)
    _paste_clipped(frame, _with_opacity(canvas, opacity), x, y)
    return frame


def _paste_clipped(dst: Image.Image, src: Image.Image, x: int, y: int) -> None:
    """alpha_composite с обрезкой по краям (Pillow не принимает отрицательный dest)."""
    sx, sy = max(0, -x), max(0, -y)
    dx, dy = max(0, x), max(0, y)
    w = min(src.width - sx, dst.width - dx)
    h = min(src.height - sy, dst.height - dy)
    if w > 0 and h > 0:
        dst.alpha_composite(src, (dx, dy), (sx, sy, sx + w, sy + h))


# ─── Клип и кеш ───────────────────────────────────────────────────────────────

@dataclass
class OverlayPlan:
    clip: str              # .mov с прозрачностью, ширина = ширине ролика
    y: int                 # где положить полосу
    starts: list[float] = field(default_factory=list)


def _cleanup_cache() -> None:
    cutoff = time.time() - CLIP_CACHE_DAYS * 86400
    for path in glob.glob(os.path.join(CACHE_DIR, "clip_*.mov")):
        try:
            if os.path.getmtime(path) < cutoff:
                os.remove(path)
        except OSError:
            pass


def render_clip(cfg: dict, title: str, avatar_bytes: bytes | None, width: int, height: int) -> tuple[str, int]:
    """Отрисовать цикл анимации в .mov (кеш по содержимому). Возвращает (путь, y полосы)."""
    avatar = None
    if avatar_bytes:
        try:
            avatar = Image.open(io.BytesIO(avatar_bytes))
            avatar.load()
        except Exception:
            logger.warning("Плашка: аватарка не читается — рисую букву")
            avatar = None
    sp = _build_sprites(cfg, title, avatar, width)
    geo = _geometry(sp, cfg, width, height)

    key = hashlib.sha1(json.dumps(
        [dump_config(cfg), title, width, height, hashlib.sha1(avatar_bytes or b"").hexdigest(), 3],
        ensure_ascii=False).encode()).hexdigest()[:16]
    os.makedirs(CACHE_DIR, exist_ok=True)
    path = os.path.join(CACHE_DIR, f"clip_{key}.mov")
    if os.path.exists(path) and os.path.getsize(path) > 0:
        os.utime(path)
        return path, geo.strip_y

    _cleanup_cache()
    tmp = path + ".part.mov"
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
           "-f", "rawvideo", "-pix_fmt", "rgba", "-s", f"{geo.width}x{geo.strip_h}", "-r", str(FPS),
           "-i", "-", "-c:v", "qtrle", "-pix_fmt", "argb", tmp]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        for i in range(round(CLIP_SECONDS * FPS)):
            proc.stdin.write(render_frame(sp, geo, cfg, i / FPS).tobytes())
        proc.stdin.close()
        err = proc.stderr.read().decode(errors="replace")
        if proc.wait(timeout=120) != 0:
            raise RuntimeError(f"ffmpeg (клип плашки): {err.strip()[-300:]}")
    except Exception:
        proc.kill()
        if os.path.exists(tmp):
            os.remove(tmp)
        raise
    os.replace(tmp, path)
    logger.info("Плашка: отрисован клип %s (%sx%s)", os.path.basename(path), geo.width, geo.strip_h)
    return path, geo.strip_y


# ─── Название и аватарка группы ───────────────────────────────────────────────

def group_brand(vk_token: str | None, vk_group_id: int, fallback_name: str,
                *, refresh: bool = False) -> tuple[str, bytes | None]:
    """(название, байты аватарки) группы для плашки.

    Из VK берутся один раз — при первой плашке группы — и дальше живут в кеше на диске,
    пока их не обновят вручную (кнопка «🔄 Название и аватарка» → refresh=True).
    Без refresh ошибка VK плашке не мешает: название из бота и буква вместо аватарки.
    С refresh ошибка пробрасывается — пусть кнопка покажет, что не вышло.
    """
    os.makedirs(CACHE_DIR, exist_ok=True)
    meta_path = os.path.join(CACHE_DIR, f"group_{abs(vk_group_id)}.json")
    img_path = os.path.join(CACHE_DIR, f"group_{abs(vk_group_id)}.img")
    cached = None
    try:
        with open(meta_path, encoding="utf-8") as f:
            cached = json.load(f)
    except (OSError, ValueError):
        pass

    def from_cache():
        name = (cached or {}).get("name") or fallback_name
        data = None
        if os.path.exists(img_path):
            with open(img_path, "rb") as f:
                data = f.read()
        return name, data

    if cached and not refresh:
        return from_cache()
    if not vk_token:
        if refresh:
            raise RuntimeError("у группы нет привязанного VK-аккаунта с токеном")
        return from_cache()

    import vk  # здесь, а не наверху: тестам banner не нужен requests
    try:
        name, photo_url = vk.fetch_group_brand(vk_token, abs(vk_group_id))
        data = vk.fetch_image(photo_url) if photo_url else None
    except Exception as exc:
        if refresh:
            raise
        logger.warning("Плашка: не удалось получить группу %s из VK: %s", vk_group_id, exc)
        return from_cache()
    if data:
        with open(img_path, "wb") as f:
            f.write(data)
    elif os.path.exists(img_path):
        os.remove(img_path)  # аватарку в группе убрали — рисуем букву
    with open(meta_path, "w", encoding="utf-8") as f:
        json.dump({"name": name or fallback_name, "at": time.time()}, f, ensure_ascii=False)
    return name or fallback_name, data


@dataclass
class BannerJob:
    """Всё, что нужно video_processor'у, чтобы наложить плашку на конкретный ролик."""
    cfg: dict
    vk_token: str | None
    vk_group_id: int
    group_name: str

    def plan(self, width: int, height: int, duration: float | None) -> OverlayPlan:
        title = self.cfg["title"] or None
        brand_name, avatar = group_brand(self.vk_token, self.vk_group_id, self.group_name)
        clip, y = render_clip(self.cfg, title or brand_name, avatar, width, height)
        return OverlayPlan(clip=clip, y=y, starts=show_times(self.cfg["when"], duration))


def filter_graph(plan: OverlayPlan, scale: tuple[int, int] | None) -> str:
    """filter_complex: [0:v] (+даунскейл) и копии клипа [1:v] в нужные секунды."""
    n = len(plan.starts)
    parts = [f"[0:v]{'scale=%d:%d,' % scale if scale else ''}format=yuv420p[b0]"]
    if n == 1:
        parts.append("[1:v]format=argb,setpts=PTS-STARTPTS+%s/TB[o0]" % plan.starts[0])
    else:
        parts.append("[1:v]format=argb,split=%d%s" % (n, "".join(f"[s{i}]" for i in range(n))))
        for i, s in enumerate(plan.starts):
            parts.append(f"[s{i}]setpts=PTS-STARTPTS+{s}/TB[o{i}]")
    for i in range(n):
        out = "vout" if i == n - 1 else f"b{i + 1}"
        parts.append(f"[b{i}][o{i}]overlay=x=0:y={plan.y}:eof_action=pass:format=auto[{out}]")
    return ";".join(parts)


def preview(cfg: dict, vk_token: str | None, vk_group_id: int, group_name: str, out_path: str,
            width: int = 540, height: int = 960) -> str:
    """Короткое MP4 для предпросмотра в Telegram: плашка на тёмном фоне 9:16."""
    title = cfg["title"] or None
    brand_name, avatar = group_brand(vk_token, vk_group_id, group_name)
    clip, y = render_clip(cfg, title or brand_name, avatar, width, height)
    p = OverlayPlan(clip=clip, y=y, starts=[0.3])
    graph = filter_graph(p, None)
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
           "-f", "lavfi", "-i", f"gradients=s={width}x{height}:c0=0x3b4a6b:c1=0x402a3a:d={CLIP_SECONDS + 0.6}:speed=0.01",
           "-i", clip, "-filter_complex", graph, "-map", "[vout]",
           "-c:v", "libx264", "-preset", "veryfast", "-crf", "26", "-pix_fmt", "yuv420p",
           "-t", str(CLIP_SECONDS + 0.6), "-movflags", "+faststart", out_path]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    if res.returncode != 0:
        # старый ffmpeg без фильтра gradients — однотонный фон
        cmd[cmd.index("-i") + 1] = f"color=c=0x2c3550:s={width}x{height}:d={CLIP_SECONDS + 0.6}"
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        if res.returncode != 0:
            raise RuntimeError(f"ffmpeg (предпросмотр): {res.stderr.strip()[-300:]}")
    return out_path
