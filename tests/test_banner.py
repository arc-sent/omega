"""Плашка «Подписаться»: настройки, расписание показов, отрисовка и наложение ffmpeg.

Тесты с настоящим ffmpeg пропускаются, если его нет в PATH. В сеть не ходим:
название и аватарка группы подменяются.
"""

import json
import os
import shutil
import subprocess

import pytest

import banner
import db
import video_processor as vp

HAS_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))
needs_ffmpeg = pytest.mark.skipif(not HAS_FFMPEG, reason="нет ffmpeg")


@pytest.fixture(autouse=True)
def _cache(tmp_path, monkeypatch):
    monkeypatch.setattr(banner, "CACHE_DIR", str(tmp_path / "banners"))
    monkeypatch.setattr(banner, "group_brand", lambda tok, gid, name: ("Тестовая группа 🌍", None))


def _cfg(**kw) -> dict:
    return banner.parse_config(json.dumps({"enabled": True, **kw}))


# ─── Настройки ────────────────────────────────────────────────────────────────

def test_parse_config_defaults_and_bad_values():
    assert banner.parse_config(None) == banner.DEFAULTS
    assert banner.parse_config("не json")["enabled"] is False
    cfg = banner.parse_config(json.dumps({"enabled": 1, "position": "left", "color": "pink",
                                          "button": "  ", "title": "x" * 99}))
    assert cfg["enabled"] is True
    assert cfg["position"] == "top" and cfg["color"] == "vk"     # мусор → умолчание
    assert cfg["button"] == banner.DEFAULTS["button"]
    assert len(cfg["title"]) == banner.MAX_TEXT


def test_dump_parse_roundtrip():
    cfg = _cfg(position="bottom", when="loop", color="red", size="l", click=False,
               title="Своё", hint="", button="Жми")
    assert banner.parse_config(banner.dump_config(cfg)) == cfg


def test_cycle_and_describe():
    assert banner.cycle(banner.POSITIONS, "top") == "center"
    assert banner.cycle(banner.POSITIONS, "bottom") == "top"
    assert banner.cycle(banner.POSITIONS, "мусор") == "top"
    assert banner.describe(banner.parse_config(None)) == "выкл"
    assert "снизу" in banner.describe(_cfg(position="bottom"))


def test_clean_text_drops_emoji():
    assert banner.clean_text("🔥 ГЛОБУС | ФАН ❤️") == "ГЛОБУС | ФАН"
    assert banner.clean_text(None) == ""


# ─── Когда показывать ─────────────────────────────────────────────────────────

def test_show_times():
    L = banner.CLIP_SECONDS
    assert banner.show_times("start", 30) == [banner.START_AT]
    assert banner.show_times("end", 30) == [round(30 - L - banner.END_MARGIN, 2)]
    assert banner.show_times("both", 30) == [banner.START_AT, round(30 - L - banner.END_MARGIN, 2)]
    assert banner.show_times("both", 8) == [banner.START_AT]       # не влезают две — одна
    assert banner.show_times("start", 3) == [0.0]                  # ролик короче цикла
    assert banner.show_times("end", None) == [banner.START_AT]     # длительность неизвестна
    loop = banner.show_times("loop", 60)
    assert len(loop) > 2 and all(t + L <= 60 for t in loop)
    assert loop[1] - loop[0] == pytest.approx(L + banner.REPEAT_GAP)


# ─── Отрисовка ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("position", list(banner.POSITIONS))
def test_frames_visible_only_inside_cycle(position):
    cfg = _cfg(position=position)
    sp = banner._build_sprites(cfg, "Тестовая группа", None, 540)
    geo = banner._geometry(sp, cfg, 540, 960)
    assert geo.strip_h % 2 == 0 and 0 <= geo.strip_y < 960
    assert geo.strip_y + geo.strip_h <= 960
    shown = banner.render_frame(sp, geo, cfg, 1.5)
    hidden = banner.render_frame(sp, geo, cfg, banner.CLIP_SECONDS - 0.05)
    assert shown.size == (540, geo.strip_h)
    assert shown.getchannel("A").getbbox() is not None       # плашка видна
    assert hidden.getchannel("A").getbbox() is None          # в конце цикла — пусто


def test_banner_fits_frame_width_even_with_long_title():
    cfg = _cfg(size="l")
    sp = banner._build_sprites(cfg, "Очень длинное название группы, которое не влезет никак", None, 360)
    assert sp.pill_w <= round(360 * 0.94)


# ─── ffmpeg ───────────────────────────────────────────────────────────────────

def test_filter_graph_single_and_multi():
    one = banner.filter_graph(banner.OverlayPlan("c.mov", 10, [1.0]), None)
    assert "setpts=PTS-STARTPTS+1.0/TB" in one and "split" not in one and "[vout]" in one
    many = banner.filter_graph(banner.OverlayPlan("c.mov", 0, [1.0, 9.0, 17.0]), (720, 1280))
    assert "split=3" in many and "scale=720:1280" in many
    assert many.count("overlay=") == 3 and many.endswith("[vout]")


def test_build_command_with_overlay_without_processing():
    plan = banner.OverlayPlan("clip.mov", 0, [1.0])
    cmd = vp.build_command("in.mp4", "out.mp4", None, overlay=plan)
    assert cmd[cmd.index("-preset") + 1] == banner.X264_PRESET
    assert "-filter_complex" in cmd and "0:a?" in cmd and "clip.mov" in cmd
    assert "-map_metadata" not in cmd          # обработка выключена — метаданные не трогаем
    assert not any(a.startswith("com.android") for a in cmd)


def test_build_command_with_overlay_and_processing():
    plan = banner.OverlayPlan("clip.mov", 0, [1.0])
    cmd = vp.build_command("in.mp4", "out.mp4", "ultrafast", overlay=plan, metadata=[])
    assert cmd[cmd.index("-preset") + 1] == "ultrafast"
    assert "-map_metadata" in cmd and "-vf" not in cmd


def _make_video(path, seconds=7, size="360x640"):
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=s={size}:d={seconds}:r=30",
         "-f", "lavfi", "-i", f"sine=d={seconds}", "-c:v", "libx264", "-preset", "ultrafast",
         "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(path)], check=True)


@needs_ffmpeg
def test_render_clip_is_cached(tmp_path):
    cfg = _cfg()
    path, y = banner.render_clip(cfg, "Группа", None, 360, 640)
    assert os.path.getsize(path) > 0 and y == 0
    mtime = os.path.getmtime(path)
    again, _ = banner.render_clip(cfg, "Группа", None, 360, 640)
    assert again == path
    other, _ = banner.render_clip(_cfg(color="red"), "Группа", None, 360, 640)
    assert other != path
    assert os.path.getmtime(path) >= mtime


@needs_ffmpeg
def test_render_video_overlays_banner(tmp_path):
    src = tmp_path / "v.mp4"
    _make_video(src)
    job = banner.BannerJob(cfg=_cfg(when="both"), vk_token=None, vk_group_id=1, group_name="g")
    path, status, detail, warnings = vp.render_video(str(src), vp.OFF, False, job)
    assert status == "done" and "плашка" in detail and warnings == []
    assert path != str(src) and os.path.getsize(path) > 0
    probe = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type",
                            "-of", "csv=p=0", path], capture_output=True, text=True).stdout
    assert "video" in probe and "audio" in probe              # звук не потерян


@needs_ffmpeg
def test_banner_failure_does_not_block_publication(tmp_path):
    src = tmp_path / "v.mp4"
    _make_video(src, seconds=3)

    class Broken:
        def plan(self, *a):
            raise RuntimeError("сломалось")

    path, status, detail, warnings = vp.render_video(str(src), vp.OFF, False, Broken())
    assert path == str(src) and status == "skipped"
    assert warnings and "сломалось" in warnings[0]
    # с включённой обработкой ролик всё равно перекодируется — просто без плашки
    path, status, detail, warnings = vp.render_video(str(src), "ultrafast", False, Broken())
    assert status == "done" and "плашка" not in detail and warnings


def test_too_long_video_goes_without_banner(tmp_path, monkeypatch):
    monkeypatch.setattr(vp, "_probe", lambda p: {"duration": banner.MAX_DURATION + 5.0,
                                                 "width": 1080, "height": 1920})

    class Job:
        def plan(self, *a):
            raise AssertionError("для длинного ролика плашка не рисуется")

    path, status, detail, warnings = vp.render_video("x.mp4", vp.OFF, False, Job())
    assert status == "skipped" and str(banner.MAX_DURATION) in detail and not warnings


# ─── Название и аватарка: один раз из VK, дальше — только вручную ────────────

def test_group_brand_cached_until_manual_refresh(tmp_path, monkeypatch):
    import vk
    monkeypatch.undo()  # снять подмену group_brand из автофикстуры
    monkeypatch.setattr(banner, "CACHE_DIR", str(tmp_path / "brand"))
    calls = []
    state = {"name": "Старое имя", "photo": "http://img/1"}

    def fake_brand(tok, gid):
        calls.append(gid)
        return state["name"], state["photo"]

    monkeypatch.setattr(vk, "fetch_group_brand", fake_brand)
    monkeypatch.setattr(vk, "fetch_image", lambda url: b"IMG" + url.encode())

    assert banner.group_brand("tok", -42, "из бота") == ("Старое имя", b"IMGhttp://img/1")
    state.update(name="Новое имя", photo=None)
    assert banner.group_brand("tok", -42, "из бота")[0] == "Старое имя"    # сам не обновляется
    assert len(calls) == 1
    assert banner.group_brand("tok", -42, "из бота", refresh=True) == ("Новое имя", None)
    assert banner.group_brand("tok", -42, "из бота") == ("Новое имя", None)  # аватарку убрали

    def boom(tok, gid):
        raise RuntimeError("VK лежит")

    monkeypatch.setattr(vk, "fetch_group_brand", boom)
    with pytest.raises(RuntimeError):
        banner.group_brand("tok", -42, "из бота", refresh=True)          # кнопка увидит ошибку
    assert banner.group_brand("tok", -7, "из бота") == ("из бота", None)  # публикация — нет
    with pytest.raises(RuntimeError):
        banner.group_brand(None, -42, "из бота", refresh=True)           # нет токена


# ─── БД и планировщик ─────────────────────────────────────────────────────────

def test_rule_banner_column(user_group_source):
    u = user_group_source
    rid = db.add_rule(u["telegram_id"], u["source_id"], u["group_id"])
    assert db.get_rule(rid)["banner"] is None
    db.update_rule(rid, banner=banner.dump_config(_cfg()))
    assert banner.parse_config(db.get_rule(rid)["banner"])["enabled"] is True


def test_scheduler_banner_job(user_group_source):
    import scheduler
    u = user_group_source
    rid = db.add_rule(u["telegram_id"], u["source_id"], u["group_id"])
    assert scheduler._banner_job(rid, "tok", 555, "g") is None          # выключена
    db.update_rule(rid, banner=banner.dump_config(_cfg(position="center")))
    job = scheduler._banner_job(rid, "tok", 555, "g")
    assert job and job.cfg["position"] == "center" and job.vk_group_id == 555
    assert scheduler._banner_job(999999, "tok", 555, "g") is None       # правила нет
