"""Exercise actual HTTP edits, durable acknowledgements, and a fresh boot."""
import base64
import concurrent.futures
from io import BytesIO
import json
from pathlib import Path
import socket
import subprocess
import sys
import threading
import urllib.error
import urllib.request

import pytest
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import spotify_matrix as sm


def media(animated=False):
    image = Image.new("RGB", (64, 64), (210, 20, 70))
    output = BytesIO()
    if animated:
        image.save(output, format="GIF", save_all=True,
                   append_images=[Image.new("RGB", (64, 64), (20, 60, 220))],
                   duration=150, loop=0)
    else:
        image.save(output, format="PNG")
    return base64.b64encode(output.getvalue()).decode()


@pytest.fixture
def panel(tmp_path):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    args = sm.build_parser().parse_args(["--settings", str(tmp_path / "settings.json")])
    state = sm.SharedPlaybackState()
    class Display:
        def set_brightness(self, value):
            pass
    server = sm.start_control_server(port, state, threading.Lock(), Display(), args)
    assert server is not None
    def request(endpoint, body=None, method=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(f"http://127.0.0.1:{port}{endpoint}", data=data,
                                     headers={"Content-Type": "application/json"},
                                     method=method or ("POST" if body is not None else "GET"))
        try:
            response = urllib.request.urlopen(req, timeout=8)
        except urllib.error.HTTPError as exc:
            response = exc
        with response:
            return response.status, json.loads(response.read())
    yield request, args.settings, state, args
    server.shutdown()
    server.server_close()


def test_every_panel_setting_is_durable_before_success_and_restored_in_new_process(panel):
    request, path, state, args = panel
    edits = {
        "mode": ({"mode": "art"}, "display_mode", "art"),
        "idle-mode": ({"value": "fire"}, "idle_mode", "fire"),
        "brightness": ({"value": 42}, "brightness", 42),
        "spin-speed": ({"value": 27}, "spin_speed", 27),
        "text-speed": ({"value": 31}, "text_scroll_speed", 31),
        "lyrics-style": ({"value": "karaoke"}, "lyrics_style", "karaoke"),
        "smart-scroll": ({"value": False}, "smart_scroll", False),
        "scroll-font-size": ({"value": 12}, "scroll_font_size", 12),
        "pop-font-size": ({"value": 11}, "pop_font_size", 11),
        "lyrics-lead": ({"value": 250}, "lyrics_lead_ms", 250),
        "cd-duration": ({"value": 35}, "cd_duration", 35),
        "progress-ring": ({"value": False}, "progress_ring", False),
        "art-pan": ({"value": True}, "art_pan", True),
        "line-width": ({"value": 3}, "line_width", 3),
        "sleep": ({"value": True}, "sleeping", True),
        "accent-color": ({"value": "custom", "r": 12, "g": 90, "b": 230}, "accent_color", [12, 90, 230]),
    }
    for endpoint, (body, key, expected) in edits.items():
        status, result = request("/api/" + endpoint, body)
        assert status == 200 and result["saved"] is True, (endpoint, result)
        # No sleep/debounce: unplugging after the acknowledgement must not
        # depend on a background thread getting another time slice.
        assert json.loads(path.read_text())[key] == expected, endpoint
    prefs = {"preview_on": False, "advanced_open": True, "lyrics_open": True,
             "slate_text": "Hello matrix", "slate_color": "#ab12ef"}
    status, result = request("/api/panel-preferences", {**prefs, "image_base64": media()})
    assert status == 200 and result["saved"]
    assert request("/api/save-settings", {}, "POST")[1]["saved"]
    script = """
import json,sys
from pathlib import Path
import spotify_matrix as sm
args=sm.build_parser().parse_args(['--settings',sys.argv[1], '--brightness','65','--prefer-saved-settings'])
state=sm.create_playback_state(args)
print(json.dumps({k:getattr(state,k) for k in sm.PERSISTED_FIELDS}))
"""
    result = subprocess.run([sys.executable, "-c", script, str(path)],
                            cwd=Path(sm.__file__).parent, text=True, capture_output=True, check=True)
    restored = json.loads(result.stdout.splitlines()[-1])
    for _, key, value in edits.values():
        assert restored[key] == value
    assert restored["panel_preferences"] == prefs
    assert restored["slate_draft_media"]
    assert restored["display_mode"] == "art"


@pytest.mark.parametrize("animated", [False, True])
def test_custom_media_survives_restart_with_separate_editor_draft(panel, animated):
    request, path, _, _ = panel
    assert request("/api/custom-media", {"image_base64": media(animated)})[1]["saved"]
    assert request("/api/panel-preferences", {"image_base64": "", "slate_text": "next draft"})[1]["saved"]
    restored = sm.SharedPlaybackState()
    assert sm.apply_saved_settings(path, restored)
    assert restored.display_mode == "custom"
    assert len(restored.custom_slate_frames) == (2 if animated else 1)
    assert restored.custom_slate_frames[0].getpixel((0, 0)) == (210, 20, 70)
    if animated:
        assert restored.custom_slate_frame_delay == pytest.approx(0.15)
    assert restored.slate_draft_media == ""
    assert restored.panel_preferences["slate_text"] == "next draft"


def test_failed_disk_save_is_reported_and_can_be_retried(panel, monkeypatch):
    request, path, _, _ = panel
    original = sm._atomic_write_json
    def failed(*args):
        raise OSError("disk full")
    monkeypatch.setattr(sm, "_atomic_write_json", failed)
    status, data = request("/api/brightness", {"value": 43})
    assert status == 503 and not data["saved"]
    assert not path.exists()
    monkeypatch.setattr(sm, "_atomic_write_json", original)
    assert request("/api/save-settings", {})[1]["saved"]
    assert json.loads(path.read_text())["brightness"] == 43


def test_concurrent_changes_and_reset_are_saved_consistently(panel):
    request, path, _, _ = panel
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as workers:
        results = list(workers.map(lambda value: request("/api/brightness", {"value": value}), range(30, 42)))
    assert all(status == 200 and result["saved"] for status, result in results)
    state = request("/api/state")[1]
    assert json.loads(path.read_text())["brightness"] == state["brightness"]
    request("/api/custom-media", {"image_base64": media()})
    request("/api/panel-preferences", {"advanced_open": True, "slate_text": "draft"})
    assert request("/api/reset", {})[1]["saved"]
    restored = sm.SharedPlaybackState()
    sm.apply_saved_settings(path, restored)
    assert restored.display_mode == "default"
    assert restored.brightness == 65
    assert restored.panel_preferences == sm.SharedPlaybackState().panel_preferences
    assert not restored.custom_slate_media


def test_invalid_requests_do_not_overwrite_saved_settings(panel):
    request, path, _, _ = panel
    request("/api/brightness", {"value": 49})
    original = path.read_bytes()
    for endpoint, body in [
        ("/api/mode", {"mode": "invalid"}),
        ("/api/panel-preferences", {"preview_on": "false"}),
        ("/api/panel-preferences", {"slate_color": "oops"}),
        ("/api/custom-media", {"image_base64": "invalid"}),
    ]:
        assert request(endpoint, body)[0] == 400
        assert path.read_bytes() == original


@pytest.mark.parametrize("endpoint,key,values", [
    ("mode", "display_mode", ["default", "cd", "lyrics", "art", "clock"]),
    ("idle-mode", "idle_mode", sm.IDLE_MODES),
    ("lyrics-style", "lyrics_style", ["scroll", "pop", "karaoke"]),
    ("accent-color", "accent_name", [*sm.COLOR_THEMES, "auto", "contrast"]),
])
def test_each_mode_style_and_color_choice_restores(panel, endpoint, key, values):
    request, path, _, _ = panel
    for value in values:
        body = {"mode" if endpoint == "mode" else "value": value}
        assert request("/api/" + endpoint, body)[1]["saved"]
        restored = sm.SharedPlaybackState()
        sm.apply_saved_settings(path, restored)
        assert getattr(restored, key) == value


def test_no_settings_run_never_claims_a_durable_save(panel):
    request, path, _, args = panel
    args.no_settings = True
    assert request("/api/brightness", {"value": 44})[1]["saved"] is False
    assert not path.exists()


def test_interactive_cli_override_and_service_saved_precedence(tmp_path, monkeypatch):
    path = tmp_path / "settings.json"
    state = sm.SharedPlaybackState(brightness=42)
    sm.save_settings(path, state, threading.Lock())
    argv = ["--settings", str(path), "--brightness", "65"]
    monkeypatch.setattr(sys, "argv", ["spotify_matrix.py", *argv])
    assert sm.create_playback_state(sm.build_parser().parse_args(argv)).brightness == 65
    argv.append("--prefer-saved-settings")
    assert sm.create_playback_state(sm.build_parser().parse_args(argv)).brightness == 42


def test_night_dim_validation_persistence_and_reset(panel):
    request, path, state, _ = panel
    assert request("/api/night-dim", {"start": "25:99"})[0] == 400
    assert request("/api/night-dim", {"enabled": "yes"})[0] == 400
    assert request("/api/night-dim", {"brightness": "bad"})[0] == 400
    clamped_status, clamped_data = request("/api/night-dim", {"brightness": 0})
    assert clamped_status == 200 and clamped_data["brightness"] == 1

    status, data = request("/api/night-dim", {
        "enabled": True, "start": "23:15", "end": "06:30", "brightness": 12,
    })
    assert status == 200 and data["saved"] is True
    assert data["enabled"] is True and data["brightness"] == 12

    restored = sm.SharedPlaybackState()
    assert sm.apply_saved_settings(path, restored)
    assert restored.night_dim_enabled is True
    assert restored.night_dim_start == "23:15"
    assert restored.night_dim_end == "06:30"
    assert restored.night_dim_brightness == 12

    assert request("/api/reset", {})[1]["saved"] is True
    after_reset = request("/api/state")[1]
    assert after_reset["accent_name"] == "contrast"
    assert after_reset["night_dim_enabled"] is False


def test_custom_slate_updates_contrast_accent(panel):
    request, path, state, _ = panel
    status, data = request("/api/custom-media", {"image_base64": media()})
    assert status == 200 and data["saved"] is True
    st = request("/api/state")[1]
    assert st["accent_name"] == "contrast"
    r, g, b = st["accent_rgb"]
    assert max(g, b) > r, "contrast accent for red slate should shift away from red"


def test_optional_web_pin_gating(tmp_path):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    args = sm.build_parser().parse_args([
        "--settings", str(tmp_path / "settings.json"), "--web-pin", "4321",
    ])
    class Display:
        def set_brightness(self, value):
            pass
    server = sm.start_control_server(port, sm.SharedPlaybackState(), threading.Lock(), Display(), args)
    assert server is not None
    base = f"http://127.0.0.1:{port}"
    try:
        # Unauthenticated API returns 401
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(f"{base}/api/state", timeout=5)
        assert exc.value.code == 401

        # Unauthenticated HTML returns unlock page with Android bridge hook
        with urllib.request.urlopen(f"{base}/", timeout=5) as resp:
            body = resp.read()
            assert b"Enter PIN" in body and b"MatrixAndroid" in body

        # Wrong PIN fails with 401
        bad_req = urllib.request.Request(
            f"{base}/api/login", data=json.dumps({"pin": "0000"}).encode(),
            headers={"Content-Type": "application/json"}, method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(bad_req, timeout=5)
        assert exc.value.code == 401

        # Correct PIN returns persistent 30-day Set-Cookie and unlocks API
        ok_req = urllib.request.Request(
            f"{base}/api/login", data=json.dumps({"pin": "4321"}).encode(),
            headers={"Content-Type": "application/json"}, method="POST",
        )
        with urllib.request.urlopen(ok_req, timeout=5) as resp:
            assert resp.status == 200
            full_cookie = resp.headers.get("Set-Cookie", "")
            cookie = full_cookie.split(";", 1)[0]
        assert cookie.startswith("matrix_pin=")
        assert "Max-Age=2592000" in full_cookie

        authed_req = urllib.request.Request(f"{base}/api/state", headers={"Cookie": cookie})
        with urllib.request.urlopen(authed_req, timeout=5) as resp:
            assert resp.status == 200
            assert json.loads(resp.read())["accent_name"] == "contrast"

        # Header X-Matrix-Pin also works
        hdr_req = urllib.request.Request(f"{base}/api/state", headers={"X-Matrix-Pin": "4321"})
        with urllib.request.urlopen(hdr_req, timeout=5) as resp:
            assert resp.status == 200
    finally:
        server.shutdown()
        server.server_close()


def test_web_pin_reads_env_fallback(tmp_path, monkeypatch):
    monkeypatch.setenv("WEB_PIN", "9876")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    args = sm.build_parser().parse_args(["--settings", str(tmp_path / "settings.json"), "--web-pin", ""])
    class Display:
        def set_brightness(self, value):
            pass
    server = sm.start_control_server(port, sm.SharedPlaybackState(), threading.Lock(), Display(), args)
    assert server is not None
    try:
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/api/state", timeout=5)
        assert exc.value.code == 401
        hdr_req = urllib.request.Request(f"http://127.0.0.1:{port}/api/state", headers={"X-Matrix-Pin": "9876"})
        with urllib.request.urlopen(hdr_req, timeout=5) as resp:
            assert resp.status == 200
    finally:
        server.shutdown()
        server.server_close()


def test_clock_weather_validation_persistence_and_reset(panel):
    request, path, _, _ = panel
    assert request("/api/state")[1]["clock_weather_layout"] == 3
    assert request("/api/clock-weather", {"enabled": "yes"})[0] == 400
    assert request("/api/clock-weather", {"unit": "K"})[0] == 400
    assert request("/api/clock-weather", {"city": "x" * 100})[0] == 400
    assert request("/api/clock-weather", {"layout": 0})[0] == 400
    assert request("/api/clock-weather", {"layout": 8})[0] == 400
    assert request("/api/clock-weather", {"layout": "3"})[0] == 400
    assert request("/api/clock-weather", {"layout": True})[0] == 400

    status, data = request("/api/clock-weather", {
        "enabled": True, "city": "Toronto", "unit": "C", "layout": 6,
    })
    assert status == 200 and data["saved"] is True
    assert data["enabled"] is True and data["city"] == "Toronto" and data["unit"] == "C" and data["layout"] == 6

    # Changing only layout leaves city/unit/enabled untouched.
    status2, data2 = request("/api/clock-weather", {"layout": 7})
    assert status2 == 200 and data2["layout"] == 7 and data2["city"] == "Toronto" and data2["enabled"] is True

    restored = sm.SharedPlaybackState()
    assert sm.apply_saved_settings(path, restored)
    assert restored.clock_weather_enabled is True
    assert restored.clock_weather_city == "Toronto"
    assert restored.clock_weather_unit == "C"
    assert restored.clock_weather_layout == 7

    assert request("/api/reset", {})[1]["saved"] is True
    st = request("/api/state")[1]
    assert st["clock_weather_enabled"] is False
    assert st["clock_weather_city"] == ""
    assert st["clock_weather_layout"] == 3


def test_pwa_assets_and_widget_endpoints(panel):
    request, path, state, _ = panel
    # Find the live base URL via request's closure port isn't exposed, so hit via panel fixture's helper.
    st_code, w_data = request("/api/widget")
    assert st_code == 200
    assert {
        "display_mode", "brightness", "sleeping", "accent_name",
        "is_playing", "night_dim_enabled", "night_dim_brightness",
        "night_dim_active", "clock_weather_enabled",
        "weather_temp", "clock_weather_unit", "lyrics_style",
        "album_accent_rgb", "contrast_accent_rgb", "image_url",
    } <= set(w_data.keys())

    # GET /night-dim?set=
    assert request("/night-dim?set=on")[1]["enabled"] is True
    assert json.loads(path.read_text())["night_dim_enabled"] is True
    assert request("/night-dim?set=toggle")[1]["enabled"] is False
    assert request("/night-dim?set=off")[1]["enabled"] is False
    assert request("/night-dim?set=maybe")[0] == 400

    # GET /lyrics-style?set=
    assert request("/lyrics-style?set=karaoke")[1]["lyrics_style"] == "karaoke"
    assert json.loads(path.read_text())["lyrics_style"] == "karaoke"
    assert request("/lyrics-style?set=pop")[1]["lyrics_style"] == "pop"
    assert request("/lyrics-style?set=scroll")[1]["lyrics_style"] == "scroll"
    assert request("/lyrics-style?set=nope")[0] == 400

    # GET /clock-weather-toggle?set=
    assert request("/clock-weather-toggle?set=on")[1]["enabled"] is True
    assert json.loads(path.read_text())["clock_weather_enabled"] is True
    assert request("/clock-weather-toggle?set=toggle")[1]["enabled"] is False
    assert request("/clock-weather-toggle?set=off")[1]["enabled"] is False
    assert request("/clock-weather-toggle?set=invalid")[0] == 400

    # GET /brightness?set= and ?step=
    assert request("/brightness?set=30")[1]["brightness"] == 30
    assert request("/brightness?step=-10")[1]["brightness"] == 20
    assert request("/brightness?set=999")[1]["brightness"] == 100
    assert request("/brightness?set=bad")[0] == 400
    assert json.loads(path.read_text())["brightness"] == 100

    # GET /sleep?set=
    assert request("/sleep?set=on")[1]["sleeping"] is True
    assert request("/sleep?set=toggle")[1]["sleeping"] is False
    assert request("/sleep?set=nope")[0] == 400

    # GET /accent?set=
    assert request("/accent?set=gold")[1]["accent_name"] == "gold"
    assert request("/accent?set=contrast")[1]["accent_name"] == "contrast"
    assert request("/accent?set=invalid")[0] == 400

    # PWA manifest & icon
    manifest_status, manifest_body = request("/manifest.json")
    assert manifest_status == 200 and manifest_body["display"] == "standalone"
    assert manifest_body["name"] == "SpotifyMatrix"


def test_icon_png_and_widget_html(tmp_path):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    args = sm.build_parser().parse_args(["--settings", str(tmp_path / "settings.json")])
    class Display:
        def set_brightness(self, value):
            pass
    server = sm.start_control_server(port, sm.SharedPlaybackState(), threading.Lock(), Display(), args)
    assert server is not None
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/icon.png", timeout=5) as r:
            body = r.read()
            assert r.status == 200 and body.startswith(b"\x89PNG\r\n\x1a\n")
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/widget", timeout=5) as r:
            html = r.read().decode("utf-8")
            assert r.status == 200 and "Display Mode" in html and "Brightness" in html and "Accent Color" in html
            for b in ("20%", "40%", "65%", "90%"):
                assert b in html, f"missing brightness preset {b} in /widget"
            for a in ("contrast", "auto", "neon", "spotify"):
                assert f"/accent?set={a}" in html, f"missing accent preset {a} in /widget"
            assert "/night-dim?set=toggle" in html
            # Ensure NO playback controls on the widget page.
            assert "/api/playback" not in html
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as r:
            main_html = r.read().decode("utf-8")
            for b in ('data-bright="20"', 'data-bright="40"', 'data-bright="65"', 'data-bright="90"'):
                assert b in main_html, f"missing {b} in main panel"
            assert "/widget.apk" in main_html
        # Test /widget.apk and /api/widget-version if built APK + version.json exist.
        apk_file = Path(sm.__file__).resolve().parent / "android_widget" / "SpotifyMatrixWidget.apk"
        if apk_file.is_file():
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/widget-version", timeout=5) as r:
                ver = json.loads(r.read().decode("utf-8"))
                assert r.status == 200
                assert ver["available"] is True
                assert ver["versionCode"] >= 5
                assert ver["apkUrl"] == "/widget.apk"
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/widget.apk", timeout=5) as r:
                apk_bytes = r.read()
                assert r.status == 200
                assert r.headers.get("Content-Type") == "application/vnd.android.package-archive"
                assert apk_bytes.startswith(b"PK") and len(apk_bytes) == apk_file.stat().st_size
    finally:
        server.shutdown()
        server.server_close()


def test_clock_text_style_validation_persistence_and_reset(panel):
    request, path, _, _ = panel
    assert request("/api/state")[1]["crisp_clock_text"] is False
    assert request("/api/clock-text-style", {"value": "vintage"})[0] == 400

    status, data = request("/api/clock-text-style", {"value": "crisp"})
    assert status == 200 and data["saved"] is True
    assert data["crisp_clock_text"] is True and data["style"] == "crisp"

    restored = sm.SharedPlaybackState()
    assert sm.apply_saved_settings(path, restored)
    assert restored.crisp_clock_text is True

    status, data = request("/api/clock-text-style", {"value": "original"})
    assert status == 200 and data["crisp_clock_text"] is False

    request("/api/clock-text-style", {"value": "crisp"})
    assert request("/api/reset", {})[1]["saved"] is True
    assert request("/api/state")[1]["crisp_clock_text"] is False
