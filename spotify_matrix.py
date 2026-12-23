#!/usr/bin/env python3
from __future__ import annotations

import argparse
import base64
import collections
import colorsys
import datetime
import functools
import hashlib
import hmac
from io import BytesIO
import json
import math
import os
import random
import re
import secrets
import signal
import socket
import sys
import threading
import time
import urllib.parse
import urllib.request
from email.message import Message
from urllib.error import HTTPError, URLError
import webbrowser
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageEnhance, ImageFont, ImageOps

try:
    from dotenv import load_dotenv
except ImportError:
    def load_dotenv() -> None:
        return None


AUTH_URL = "https://accounts.spotify.com/authorize"
TOKEN_URL = "https://accounts.spotify.com/api/token"
CURRENTLY_PLAYING_URL = "https://api.spotify.com/v1/me/player/currently-playing"
PLAYER_API_URL = "https://api.spotify.com/v1/me/player"
QUEUE_API_URL = "https://api.spotify.com/v1/me/player/queue"

# Playback control and queue peek need scopes beyond reading the current track.
# They are requested unconditionally so a fresh authorization picks them up;
# an existing token simply lacks them until the next `--auth-only`, and the
# features that need them report that rather than failing silently.
SCOPE = " ".join((
    "user-read-currently-playing",
    "user-read-playback-state",
    "user-modify-playback-state",
))

LRCLIB_API_URL = "https://lrclib.net/api/get"
LRCLIB_SEARCH_URL = "https://lrclib.net/api/search"
LRCLIB_USER_AGENT = "SpotifyMatrix/1.0 (https://github.com/Adi-Shinde/SpotifyMatrix)"

# Free keyless LyricsPlus / KPOE mirrors for real word-by-word karaoke timings.
# Per-host 15-minute cooldown on HTTP 429 / 5xx / timeout avoids hammering any host.
LYRICSPLUS_MIRRORS: tuple[str, ...] = (
    "https://lyricsplus.binimum.org",
    "https://lyricsplus.atomix.one",
    "https://lyricsplus-seven.vercel.app",
    "https://lyricsplus.prjktla.workers.dev",
)
LYRICSPLUS_COOLDOWN_S = 900.0
_lyricsplus_cooldown: dict[str, float] = {}
_lyricsplus_lock = threading.Lock()

SPOTIFY_GREEN = (30, 215, 96)
LYRIC_DIM_COLOR = (80, 80, 80)

COLOR_THEMES: dict[str, tuple[int, int, int]] = {
    "spotify":  (30, 215, 96),
    "sunset":   (255, 107, 53),
    "neon":     (180, 60, 255),
    "rose":     (255, 90, 150),
    "arctic":   (0, 220, 220),
    "gold":     (245, 180, 40),
    "crimson":  (220, 40, 60)
}

# What the panel can be pinned to. "default" is the original appliance
# behaviour — idle screen when stopped, disc for the first seconds of a track,
# then lyrics — and stays the default so an upgrade changes nothing on its own.
DISPLAY_MODES = ("default", "cd", "lyrics", "art", "clock", "custom")

# What fills the screen when nothing is playing. "clock" is the original.
# "cycle" rotates through the animated ones every IDLE_CYCLE_SECONDS.
IDLE_MODES = ("clock", "plasma", "rain", "stars", "life", "fire", "cycle")
IDLE_ANIMATED = ("plasma", "rain", "stars", "life", "fire")
IDLE_CYCLE_SECONDS = 120.0

# Average ms per spoken word — used to cap scroll speed during instrumental gaps
AVG_MS_PER_WORD = 350

# Alpha cutoff when stripping font anti-aliasing. See draw_text_batch — this is
# measured, not guessed: 60 keeps every stroke of the stock font at size 7,
# 110 eats thin stems, 140 destroys the glyphs.
CRISP_THRESHOLD = 60

# Web panel request limits. The panel is unauthenticated on the LAN, so an
# accidental or hostile oversized upload must not be able to OOM the Pi.
MAX_REQUEST_BYTES = 8 * 1024 * 1024
# Upper bound on how much of an oversized body we will read and throw away in
# order to answer 413 cleanly. Past this we let the connection drop.
MAX_DRAIN_BYTES = 64 * 1024 * 1024
MAX_SLATE_FRAMES = 120

# Spotify poll cadence (seconds). Module-level so the exception handlers in
# poll_spotify cannot reference it before assignment.
POLL_ACTIVE_SECONDS = 5.0
POLL_IDLE_SECONDS = 30.0

# Brightness units per second when easing toward a new target.
BRIGHTNESS_RAMP_PER_SEC = 120.0

# Preferred album-art download size. Above the 64px panel so rotation has
# resampling headroom, but far below Spotify's 640px original — which cost a
# slow download and a full-size decode for detail the panel cannot show.
# Spotify serves 640/300/64, so this selects the 300px variant.
ART_TARGET_PX = 160


# ═══════════════════════════════════════════════════════════════════
#  LOGGING — In-memory ring buffer + console output
# ═══════════════════════════════════════════════════════════════════

class LogBuffer:
    """Thread-safe in-memory ring buffer for log messages."""

    def __init__(self, maxlen: int = 200) -> None:
        self._buffer: collections.deque[dict[str, str]] = collections.deque(maxlen=maxlen)
        self._lock = threading.Lock()

    def add(self, msg: str, level: str = "info") -> None:
        now = datetime.datetime.now().strftime("%H:%M:%S")
        entry = {"time": now, "msg": msg, "level": level}
        with self._lock:
            self._buffer.append(entry)

    def get_all(self) -> list[dict[str, str]]:
        with self._lock:
            return list(self._buffer)

    def clear(self) -> None:
        with self._lock:
            self._buffer.clear()


# Global log buffer instance
_log_buffer = LogBuffer(maxlen=200)
_is_interactive = sys.stdout.isatty()


def log(msg: str, level: str = "info", *, console: bool = True, verbose: bool = False) -> None:
    """
    Log a message to the ring buffer and optionally to console.

    Args:
        msg: The log message.
        level: "info", "warn", or "error".
        console: If True, also print to stdout (always True for important events).
        verbose: If True, this is a verbose/tick message. Only printed in interactive mode.
    """
    _log_buffer.add(msg, level)
    if console:
        if verbose and not _is_interactive:
            # In auto/systemd mode, skip verbose tick messages
            return
        print(msg, flush=True)


# ═══════════════════════════════════════════════════════════════════
#  DATA MODELS
# ═══════════════════════════════════════════════════════════════════

@dataclass
class PlaybackArt:
    key: str
    image_url: str
    is_playing: bool
    title: str = ""
    artist: str = ""
    album_name: str = ""
    progress_ms: int = 0
    duration_ms: int = 0


@dataclass
class SharedPlaybackState:
    art_key: str | None = None
    image_url: str | None = None
    image: Image.Image | None = None
    is_playing: bool = False
    title: str = ""
    artist: str = ""
    album_name: str = ""
    is_connected: bool = True
    # Why the panel is not showing music, in words, for the on-matrix status
    # screen. Empty means "nothing to explain" — the normal case.
    status_message: str = "Connecting"
    status_detail: str = ""
    # Time sync fields
    progress_ms: int = 0
    duration_ms: int = 0
    fetch_time: float = 0.0  # time.monotonic() when Spotify data was fetched
    # Smoothed correction for systematic lag in Spotify's reported progress,
    # measured by comparing each poll against what we extrapolated. Keeps drift
    # from accumulating so lyrics_lead_ms can be a taste control, not a patch.
    progress_offset_ms: float = 0.0
    # Lyrics
    lyrics: list[tuple[int, str]] | None = None  # [(timestamp_ms, text), ...]
    # Per-line [(word, start_ms), ...] when the source is enhanced LRC; empty
    # lists otherwise, in which case karaoke mode interpolates word timing.
    lyrics_words: list[list[tuple[str, int]]] = field(default_factory=list)
    lyrics_track_key: str | None = None
    is_instrumental: bool = False  # True when LRCLIB says track is instrumental
    lyrics_lead_ms: int = 180  # ms to shift lyrics ahead for read-along
    # Accent color (default: automatically contrast against active media)
    accent_color: tuple[int, int, int] = (0, 220, 220)
    accent_name: str = "contrast"
    # Contrast color derived from artwork or custom slate media
    contrast_accent_color: tuple[int, int, int] = (0, 220, 220)
    # Album's own vivid accent color (non-persisted; used for dual-tone karaoke)
    album_accent_color: tuple[int, int, int] = (120, 120, 120)
    # Optional weather readout on clock face (OFF by default)
    clock_weather_enabled: bool = False
    clock_weather_city: str = ""
    clock_weather_unit: str = "F"
    clock_weather_layout: int = 3  # 1-7 switchable clock+weather spacing/size layouts
    crisp_clock_text: bool = False  # False = original vintage anti-aliased clock & CD ticker text
    weather_temp: int | None = None
    weather_code: int | None = None
    weather_is_day: bool = True
    weather_city_resolved: str = ""
    # Optional scheduled night dimming (local time)
    night_dim_enabled: bool = False
    night_dim_start: str = "22:00"
    night_dim_end: str = "07:00"
    night_dim_brightness: int = 20
    # Custom Slate mode
    custom_slate_frames: list[Image.Image] = field(default_factory=list)
    custom_slate_frame_delay: float = 0.1
    # Up-next track title, filled in during the last seconds of the current one.
    queue_next: str = ""
    # Last frame handed to the panel, for the web preview. Rebound wholesale by
    # the render loop (atomic under the GIL), so readers need no lock.
    last_frame: Image.Image | None = None
    # Runtime-adjustable settings
    display_mode: str = "default"  # see DISPLAY_MODES
    effective_mode: str = "cd"  # what is actually rendering right now
    # What replaces the clock when nothing is playing. "clock" reproduces the
    # original appliance behaviour exactly; the rest are ambient animations.
    idle_mode: str = "clock"  # see IDLE_MODES
    lyrics_style: str = "scroll"  # "scroll", "pop" or "karaoke"
    smart_scroll: bool = True  # time-proportional horizontal scrolling
    scroll_font_size: int = 9  # font size for scroll mode
    pop_font_size: int = 9  # font size for pop mode
    spin_speed: float = 10.0  # RPM
    text_scroll_speed: float = 20.0  # px/s
    brightness: int = 65  # 1-100
    # Seconds the auto-cycling "default" mode shows the disc before lyrics.
    cd_duration: float = 10.0
    progress_ring: bool = True  # thin arc around the disc showing track position
    art_pan: bool = False  # Ken Burns drift in full-bleed art mode (disabled by default)
    line_width: int = 1  # 1-5 px border/progress line width for CD and full art
    sleeping: bool = False  # panel blanked on request
    # The editor draft and the last cast are separate: editing must not change
    # what is currently displayed until the user presses Cast to Matrix.
    custom_slate_media: str = ""
    slate_draft_media: str = ""
    panel_preferences: dict[str, Any] = field(default_factory=lambda: {
        "preview_on": True, "advanced_open": False, "lyrics_open": False,
        "slate_text": "", "slate_color": "#ffffff",
    })
    # Boot defaults (for reset)
    _default_brightness: int = 65
    _default_spin_speed: float = 10.0
    _default_text_scroll_speed: float = 20.0
    _default_lyrics_style: str = "scroll"
    _default_scroll_font_size: int = 9
    _default_pop_font_size: int = 9
    _default_line_width: int = 1


# ═══════════════════════════════════════════════════════════════════
#  SETTINGS PERSISTENCE
# ═══════════════════════════════════════════════════════════════════

# Fields written to disk and restored at boot. Everything here is something a
# person can change from the panel; derived and per-track state is excluded on
# purpose so a stale settings file can never pin the display to an old song.
PERSISTED_FIELDS: tuple[str, ...] = (
    "display_mode",
    "idle_mode",
    "clock_weather_enabled",
    "clock_weather_city",
    "clock_weather_unit",
    "clock_weather_layout",
    "crisp_clock_text",
    "lyrics_style",
    "smart_scroll",
    "scroll_font_size",
    "pop_font_size",
    "spin_speed",
    "text_scroll_speed",
    "brightness",
    "night_dim_enabled",
    "night_dim_start",
    "night_dim_end",
    "night_dim_brightness",
    "lyrics_lead_ms",
    "accent_name",
    "accent_color",
    "contrast_accent_color",
    "line_width",
    "cd_duration",
    "progress_ring",
    "art_pan",
    "sleeping",
    "custom_slate_media",
    "slate_draft_media",
    "panel_preferences",
)

# Bumped whenever the meaning of a saved field changes. A file from a
# different schema is ignored wholesale rather than half-applied: keys that
# happen to overlap would otherwise restore a display state the rest of the
# file no longer describes, and the panel comes up looking wrong for reasons
# nothing explains.
SETTINGS_VERSION = 1

# POST endpoints whose successful response confirms a durable settings write.
# Playback commands and log clears remain actions, rather than boot settings.
PERSISTING_ENDPOINTS: frozenset[str] = frozenset({
    "/api/mode",
    "/api/idle-mode",
    "/api/clock-weather",
    "/api/clock-text-style",
    "/api/brightness",
    "/api/night-dim",
    "/api/spin-speed",
    "/api/text-speed",
    "/api/lyrics-style",
    "/api/smart-scroll",
    "/api/scroll-font-size",
    "/api/pop-font-size",
    "/api/accent-color",
    "/api/lyrics-lead",
    "/api/cd-duration",
    "/api/progress-ring",
    "/api/art-pan",
    "/api/line-width",
    "/api/border-width",
    "/api/reset",
    "/api/sleep",
    "/api/custom-media",
    "/api/panel-preferences",
    "/api/save-settings",
    "/brightness",
    "/sleep",
    "/night-dim",
    "/lyrics-style",
    "/clock-weather-toggle",
    "/accent",
})

_settings_write_lock = threading.Lock()

_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


def _parse_hhmm(value: Any) -> int | None:
    """Parse 'HH:MM' (24h) into minutes since midnight (0..1439), or None."""
    if not isinstance(value, str):
        return None
    match = _HHMM_RE.fullmatch(value.strip())
    if not match:
        return None
    return int(match.group(1)) * 60 + int(match.group(2))


def is_in_time_window(now_minutes: int, start_hhmm: str, end_hhmm: str) -> bool:
    """Return True if now_minutes lies inside [start_hhmm, end_hhmm)."""
    start = _parse_hhmm(start_hhmm)
    end = _parse_hhmm(end_hhmm)
    if start is None or end is None or start == end:
        return False
    if start < end:
        return start <= now_minutes < end
    # Overnight window (e.g. 22:00 -> 07:00)
    return now_minutes >= start or now_minutes < end


def effective_target_brightness(
    state: SharedPlaybackState, now: datetime.datetime | None = None
) -> int:
    """Return the brightness target, honoring scheduled night dimming."""
    if not state.night_dim_enabled:
        return int(state.brightness)
    current = now if now is not None else datetime.datetime.now()
    now_minutes = current.hour * 60 + current.minute
    if is_in_time_window(now_minutes, state.night_dim_start, state.night_dim_end):
        return int(state.night_dim_brightness)
    return int(state.brightness)


def _apply_media_accent(
    state: SharedPlaybackState,
    image: Image.Image | None,
    art_key: str | None = None,
) -> None:
    """Refresh contrast/auto/album accent colors from the currently active image."""
    if image is None:
        return
    state.contrast_accent_color = extract_contrast_accent_color(image, art_key)
    state.album_accent_color = extract_accent_color(image, art_key)
    if state.accent_name == "contrast":
        state.accent_color = state.contrast_accent_color
    elif state.accent_name == "auto":
        state.accent_color = state.album_accent_color


def _step_color(
    current: tuple[float, float, float],
    target: tuple[int, int, int],
    delta: float,
    duration: float = 0.6,
) -> tuple[tuple[float, float, float], tuple[int, int, int]]:
    """Smoothly ease an RGB triple toward target, snapping when settled."""
    step = (255.0 / max(0.05, duration)) * max(0.0, delta)
    nxt: list[float] = []
    out: list[int] = []
    for cur, tgt in zip(current, target):
        gap = float(tgt) - cur
        if abs(gap) <= max(0.6, step):
            nxt.append(float(tgt))
            out.append(int(tgt))
        else:
            val = cur + step if gap > 0 else cur - step
            val = max(0.0, min(255.0, val))
            nxt.append(val)
            out.append(int(round(val)))
    return (nxt[0], nxt[1], nxt[2]), (out[0], out[1], out[2])


def _color_distance(a: tuple[int, int, int], b: tuple[int, int, int]) -> float:
    return math.sqrt((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2 + (a[2] - b[2]) ** 2)


def compute_karaoke_palette(
    accent_color: tuple[int, int, int],
    album_color: tuple[int, int, int] | None,
    accent_name: str,
) -> tuple[tuple[int, int, int], tuple[int, int, int]]:
    """Return (unsung_color, next_line_color) for dual-tone karaoke lyrics.

    In 'contrast' mode, tints unsung words with a dimmed version of the album's
    own vivid color so sung words (high-contrast complement) pop crisply
    against them. Falls back to neutral greys whenever the album color is too
    close to the active accent or when not using 'contrast'.
    """
    if accent_name != "contrast" or album_color is None:
        return LYRIC_UNSUNG_COLOR, LYRIC_NEXT_COLOR
    peak = max(album_color)
    if peak < 20 or _color_distance(accent_color, album_color) < 95.0:
        return LYRIC_UNSUNG_COLOR, LYRIC_NEXT_COLOR
    # Blend slightly toward neutral grey and enforce minimum perceptual luminance
    # so low-luma hues (especially pure blue & deep red) remain crisp on black LEDs.
    def _lift_tint(col: tuple[int, int, int], target_peak: float, neutral: float, min_luma: float) -> tuple[int, int, int]:
        pk = max(1, max(col))
        base = [c * (target_peak / pk) for c in col]
        blended = [b * 0.65 + neutral * 0.35 for b in base]
        luma = 0.299 * blended[0] + 0.587 * blended[1] + 0.114 * blended[2]
        if luma < min_luma and luma > 0.1:
            scale = min_luma / luma
            blended = [min(210.0, c * scale) for c in blended]
        return (
            max(0, min(255, int(round(blended[0])))),
            max(0, min(255, int(round(blended[1])))),
            max(0, min(255, int(round(blended[2])))),
        )

    unsung = _lift_tint(album_color, 155.0, 115.0, 92.0)
    nxt = _lift_tint(album_color, 82.0, 62.0, 52.0)
    return unsung, nxt


WEATHER_POLL_SECONDS = 1200.0  # 20 min


def fetch_weather(city: str = "", unit: str = "F") -> tuple[int, int, bool, str] | None:
    """Fetch (temp_int, wmo_code, is_day, resolved_city) from Open-Meteo (free, no key)."""
    temp_unit = "celsius" if unit == "C" else "fahrenheit"
    lat: float | None = None
    lon: float | None = None
    resolved_city = city.strip()

    try:
        if resolved_city:
            geo_url = (
                "https://geocoding-api.open-meteo.com/v1/search?"
                + urllib.parse.urlencode({"name": resolved_city, "count": 1, "format": "json"})
            )
            geo = http_request("GET", geo_url, headers={"User-Agent": LRCLIB_USER_AGENT}, timeout=8)
            if geo.status == 200:
                results = geo.json().get("results") or []
                if results:
                    lat = float(results[0]["latitude"])
                    lon = float(results[0]["longitude"])
                    resolved_city = str(results[0].get("name") or resolved_city)
        else:
            for url in ("https://ipwho.is/", "http://ip-api.com/json/?fields=status,lat,lon,city"):
                try:
                    resp = http_request("GET", url, headers={"User-Agent": LRCLIB_USER_AGENT}, timeout=6)
                    if resp.status != 200:
                        continue
                    data = resp.json()
                    if "latitude" in data and data.get("success", True):
                        lat = float(data["latitude"])
                        lon = float(data["longitude"])
                        resolved_city = str(data.get("city") or "")
                        break
                    if data.get("status") == "success" and "lat" in data:
                        lat = float(data["lat"])
                        lon = float(data["lon"])
                        resolved_city = str(data.get("city") or "")
                        break
                except Exception:
                    continue

        if lat is None or lon is None:
            return None

        wx_url = (
            "https://api.open-meteo.com/v1/forecast?"
            + urllib.parse.urlencode({
                "latitude": f"{lat:.4f}",
                "longitude": f"{lon:.4f}",
                "current": "temperature_2m,weather_code,is_day",
                "temperature_unit": temp_unit,
            })
        )
        resp = http_request("GET", wx_url, headers={"User-Agent": LRCLIB_USER_AGENT}, timeout=8)
        if resp.status != 200:
            return None
        current = resp.json().get("current") or {}
        if "temperature_2m" not in current or "weather_code" not in current:
            return None
        is_day = bool(int(current.get("is_day", 1)))
        return int(round(float(current["temperature_2m"]))), int(current["weather_code"]), is_day, resolved_city
    except Exception as exc:
        log(f"Weather: fetch failed: {exc}", verbose=True)
        return None


def poll_weather(
    state: SharedPlaybackState,
    state_lock: threading.Lock,
    stop_event: threading.Event,
    wake_event: threading.Event,
) -> None:
    """Background daemon that updates clock weather only when enabled."""
    last_cfg: tuple[str, str] | None = None
    last_fetch = 0.0
    while not stop_event.is_set():
        with state_lock:
            enabled = state.clock_weather_enabled
            city = state.clock_weather_city
            unit = state.clock_weather_unit
        if not enabled:
            wake_event.wait(timeout=30.0)
            wake_event.clear()
            continue

        cfg = (city, unit)
        now = time.monotonic()
        if cfg != last_cfg or last_fetch == 0.0 or (now - last_fetch) >= WEATHER_POLL_SECONDS:
            result = fetch_weather(city, unit)
            if result is not None:
                temp, code, is_day, resolved = result
                with state_lock:
                    # Only apply if settings didn't change mid-flight.
                    if state.clock_weather_enabled and (state.clock_weather_city, state.clock_weather_unit) == cfg:
                        state.weather_temp = temp
                        state.weather_code = code
                        state.weather_is_day = is_day
                        state.weather_city_resolved = resolved
                last_cfg = cfg
                last_fetch = time.monotonic()
                day_tag = "day" if is_day else "night"
                log(f"Weather: {temp}°{unit} (WMO {code}, {day_tag}) {resolved}".strip())
            else:
                # Retry in 2 minutes on transient failure.
                wake_event.wait(timeout=120.0)
                wake_event.clear()
                continue

        wake_event.wait(timeout=60.0)
        wake_event.clear()


def prepare_slate_media(value: Any) -> tuple[str, list[Image.Image], float]:
    """Validate media, cap its frames, and persist only matrix-sized images."""
    if not isinstance(value, str) or len(value) > MAX_REQUEST_BYTES:
        raise ValueError("Slate image is missing or too large")
    encoded = value.split(",", 1)[1] if value.startswith("data:image/") else value
    decoded = base64.b64decode(encoded, validate=True)
    frames: list[Image.Image] = []
    with Image.open(BytesIO(decoded)) as img:
        delay = max(0.02, min(60.0, float(img.info.get("duration", 100)) / 1000.0))
        for index in range(min(getattr(img, "n_frames", 1), MAX_SLATE_FRAMES)):
            img.seek(index)
            frames.append(img.convert("RGB").resize((64, 64), Image.Resampling.LANCZOS))
    buffer = BytesIO()
    if len(frames) > 1:
        frames[0].save(buffer, format="GIF", save_all=True, append_images=frames[1:],
                       duration=round(delay * 1000), loop=0)
        mime = "gif"
    else:
        frames[0].save(buffer, format="PNG")
        mime = "png"
    media = f"data:image/{mime};base64," + base64.b64encode(buffer.getvalue()).decode("ascii")
    return media, frames, delay


def validate_panel_preferences(values: Any) -> dict[str, Any]:
    if not isinstance(values, dict):
        raise ValueError("Panel preferences must be an object")
    result: dict[str, Any] = {}
    for name in ("preview_on", "advanced_open", "lyrics_open"):
        if name in values:
            if not isinstance(values[name], bool):
                raise ValueError(f"{name} must be true or false")
            result[name] = values[name]
    if "slate_text" in values:
        if not isinstance(values["slate_text"], str) or len(values["slate_text"]) > 500:
            raise ValueError("Slate text must be at most 500 characters")
        result["slate_text"] = values["slate_text"]
    if "slate_color" in values:
        if not isinstance(values["slate_color"], str) or not re.fullmatch(r"#[0-9a-fA-F]{6}", values["slate_color"]):
            raise ValueError("Slate color must be a six-digit hex color")
        result["slate_color"] = values["slate_color"]
    return result


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    """Write JSON so a power cut cannot leave a truncated file behind.

    Same reasoning as the token cache: this device is designed to be unplugged,
    so every write it makes must be all-or-nothing.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)
    # Persist the directory entry as well as the file before acknowledging a
    # save. Windows does not support opening directories this way.
    if os.name == "posix":
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)


def save_settings(path: Path, state: SharedPlaybackState, lock: threading.Lock) -> bool:
    # Serialize snapshot + replace, so concurrent HTTP requests cannot overwrite
    # a newer save with an older snapshot or share a temporary file.
    with _settings_write_lock:
        return _save_settings(path, state, lock)


def _save_settings(path: Path, state: SharedPlaybackState, lock: threading.Lock) -> bool:
    with lock:
        payload: dict[str, Any] = {name: getattr(state, name) for name in PERSISTED_FIELDS}
        payload["panel_preferences"] = dict(state.panel_preferences)
    payload["version"] = SETTINGS_VERSION
    # Tuples survive a round-trip as lists; normalise now so the loader does not
    # have to care which it is reading.
    accent = payload.get("accent_color")
    if isinstance(accent, tuple):
        payload["accent_color"] = list(accent)
    contrast = payload.get("contrast_accent_color")
    if isinstance(contrast, tuple):
        payload["contrast_accent_color"] = list(contrast)
    try:
        _atomic_write_json(path, payload)
        return True
    except OSError as exc:
        log(f"Settings: could not save to {path}: {exc}", "warn")
        return False


def apply_saved_settings(path: Path, state: SharedPlaybackState) -> bool:
    """Load saved settings over `state`. Returns True if anything was applied.

    Every value is validated against the same bounds the web API enforces — a
    hand-edited or partially-written file must not be able to put the renderer
    into a state the UI cannot reach.
    """
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return False
    except (OSError, json.JSONDecodeError) as exc:
        log(f"Settings: ignoring unreadable {path}: {exc}", "warn")
        return False

    if not isinstance(data, dict):
        return False

    if data.get("version") != SETTINGS_VERSION:
        log(
            f"Settings: {path} is from a different format "
            f"(version {data.get('version')!r}) — starting from defaults. "
            "It will be overwritten on the next change.",
            "warn",
        )
        return False

    def _clamp(value: Any, lo: float, hi: float, cast: Any) -> Any | None:
        # OverflowError matters more here than anywhere else: this runs during
        # startup, so a settings file containing 1e400 (which JSON parses as
        # float inf, and int(inf) rejects) would take the whole appliance down
        # before the web panel exists to fix it from.
        try:
            out = cast(value)
        except (TypeError, ValueError, OverflowError):
            return None
        if out != out or out in (float("inf"), float("-inf")):  # NaN or inf
            return None
        return max(lo, min(hi, out))

    applied = False

    for name in ("custom_slate_media", "slate_draft_media"):
        if data.get(name):
            try:
                media, frames, delay = prepare_slate_media(data[name])
                setattr(state, name, media)
                if name == "custom_slate_media":
                    state.custom_slate_frames = frames
                    state.custom_slate_frame_delay = delay
                applied = True
            except (ValueError, OSError, OverflowError, Image.DecompressionBombError):
                log(f"Settings: ignoring invalid {name}", "warn")
    if isinstance(data.get("panel_preferences"), dict):
        # Validate each independently so one bad editor field cannot discard
        # otherwise usable display settings.
        for name, value in data["panel_preferences"].items():
            try:
                validated = validate_panel_preferences({name: value})
                state.panel_preferences.update(validated)
                applied = applied or bool(validated)
            except ValueError:
                pass
    if isinstance(data.get("sleeping"), bool):
        state.sleeping = data["sleeping"]
        applied = True
    if data.get("display_mode") in DISPLAY_MODES and (
        data["display_mode"] != "custom" or state.custom_slate_frames
    ):
        # Older settings without saved media still fall back from empty Custom.
        state.display_mode = data["display_mode"]
        applied = True
    if data.get("idle_mode") in IDLE_MODES:
        state.idle_mode = data["idle_mode"]
        applied = True
    if isinstance(data.get("clock_weather_enabled"), bool):
        state.clock_weather_enabled = data["clock_weather_enabled"]
        applied = True
    if isinstance(data.get("clock_weather_city"), str) and len(data["clock_weather_city"]) <= 80:
        state.clock_weather_city = data["clock_weather_city"].strip()
        applied = True
    if data.get("clock_weather_unit") in ("F", "C"):
        state.clock_weather_unit = data["clock_weather_unit"]
        applied = True
    raw_wx_layout = data.get("clock_weather_layout")
    if isinstance(raw_wx_layout, int) and not isinstance(raw_wx_layout, bool) and 1 <= raw_wx_layout <= 7:
        state.clock_weather_layout = raw_wx_layout
        applied = True
    if isinstance(data.get("crisp_clock_text"), bool):
        state.crisp_clock_text = data["crisp_clock_text"]
        applied = True
    if data.get("lyrics_style") in ("scroll", "pop", "karaoke"):
        state.lyrics_style = data["lyrics_style"]
        applied = True
    if isinstance(data.get("smart_scroll"), bool):
        state.smart_scroll = data["smart_scroll"]
        applied = True
    if isinstance(data.get("progress_ring"), bool):
        state.progress_ring = data["progress_ring"]
        applied = True
    if isinstance(data.get("art_pan"), bool):
        state.art_pan = data["art_pan"]
        applied = True

    for name, lo, hi, cast in (
        ("scroll_font_size", 6, 14, int),
        ("pop_font_size", 6, 14, int),
        ("spin_speed", 1.0, 120.0, float),
        ("text_scroll_speed", 1.0, 100.0, float),
        ("brightness", 1, 100, int),
        ("night_dim_brightness", 1, 100, int),
        ("lyrics_lead_ms", 0, 500, int),
        ("cd_duration", 2.0, 120.0, float),
        ("line_width", 1, 5, int),
    ):
        if name in data:
            value = _clamp(data[name], lo, hi, cast)
            if value is not None:
                setattr(state, name, value)
                applied = True

    if isinstance(data.get("night_dim_enabled"), bool):
        state.night_dim_enabled = data["night_dim_enabled"]
        applied = True
    for name in ("night_dim_start", "night_dim_end"):
        if name in data and _parse_hhmm(data[name]) is not None:
            setattr(state, name, data[name].strip())
            applied = True

    raw_contrast = data.get("contrast_accent_color")
    if isinstance(raw_contrast, (list, tuple)) and len(raw_contrast) == 3:
        channels = [_clamp(c, 0, 255, int) for c in raw_contrast]
        if all(c is not None for c in channels):
            state.contrast_accent_color = (channels[0], channels[1], channels[2])
            applied = True

    accent_name = data.get("accent_name")
    if accent_name in COLOR_THEMES:
        state.accent_name = accent_name
        state.accent_color = COLOR_THEMES[accent_name]
        applied = True
    elif accent_name in ("custom", "auto"):
        raw = data.get("accent_color")
        if isinstance(raw, (list, tuple)) and len(raw) == 3:
            channels = [_clamp(c, 0, 255, int) for c in raw]
            if all(c is not None for c in channels):
                state.accent_name = accent_name
                state.accent_color = (channels[0], channels[1], channels[2])
                applied = True
    elif accent_name == "contrast":
        state.accent_name = "contrast"
        state.accent_color = state.contrast_accent_color
        applied = True

    if state.display_mode == "custom" and state.custom_slate_frames:
        _apply_media_accent(state, state.custom_slate_frames[0], None)

    return applied


@dataclass
class HttpResponse:
    status: int
    headers: Message
    body: bytes

    def json(self) -> dict[str, Any]:
        return json.loads(self.body.decode("utf-8"))


# ═══════════════════════════════════════════════════════════════════
#  HTTP UTILITIES
# ═══════════════════════════════════════════════════════════════════

def http_request(
    method: str,
    url: str,
    *,
    params: dict[str, str] | None = None,
    data: dict[str, str] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 10,
) -> HttpResponse:
    if params:
        separator = "&" if urllib.parse.urlparse(url).query else "?"
        url = f"{url}{separator}{urllib.parse.urlencode(params)}"

    encoded_data = urllib.parse.urlencode(data).encode("utf-8") if data else None
    request = urllib.request.Request(
        url,
        data=encoded_data,
        headers=headers or {},
        method=method,
    )

    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return HttpResponse(response.status, response.headers, response.read())
    except HTTPError as exc:
        return HttpResponse(exc.code, exc.headers, exc.read())


def raise_http_error(response: HttpResponse, context: str) -> None:
    body = response.body.decode("utf-8", errors="replace")
    raise RuntimeError(f"{context} failed with HTTP {response.status}: {body}")


class RateLimitException(Exception):
    def __init__(self, retry_after: int) -> None:
        super().__init__(f"Spotify API rate limited. Retry after {retry_after}s.")
        self.retry_after = retry_after


# ═══════════════════════════════════════════════════════════════════
#  SPOTIFY CLIENT
# ═══════════════════════════════════════════════════════════════════

class SpotifyClient:
    def __init__(
        self,
        client_id: str,
        client_secret: str,
        redirect_uri: str,
        token_cache: Path,
        open_browser: bool,
    ) -> None:
        self.client_id = client_id
        self.client_secret = client_secret
        self.redirect_uri = redirect_uri
        self.token_cache = token_cache
        self.open_browser = open_browser
        self.token = self._load_token()
        if self.token:
            log(f"Spotify: Token loaded from {token_cache}")
        else:
            log("Spotify: No token found in cache")

    def get_currently_playing(self, *, _retried: bool = False) -> dict[str, Any] | None:
        token = self._valid_access_token()
        response = http_request(
            "GET",
            CURRENTLY_PLAYING_URL,
            params={"additional_types": "track,episode"},
            headers={"Authorization": f"Bearer {token}"},
            timeout=5,
        )
        if _is_interactive or response.status != 200:
            log(f"Spotify API: HTTP {response.status}", verbose=True)

        if response.status == 204:
            return None
        if response.status == 401:
            # Refresh and retry exactly once. Recursing unconditionally here
            # spins forever when the refreshed token is still rejected
            # (revoked app authorization, changed scopes, disabled account).
            if _retried:
                raise RuntimeError(
                    "Spotify rejected the refreshed access token (401). "
                    "The authorization was likely revoked — re-run with --auth-only."
                )
            log("Spotify API: Token expired (401), refreshing...", "warn")
            self._refresh_access_token()
            return self.get_currently_playing(_retried=True)
        if response.status == 429:
            retry_after = int(response.headers.get("Retry-After", "0"))
            log(f"Spotify API: Rate limited (429)! Wait {retry_after}s.", "error")
            raise RateLimitException(retry_after)
        if response.status != 200:
            raise_http_error(response, "Spotify currently-playing request")

        return response.json()

    def playback_command(self, action: str) -> tuple[bool, str]:
        """Send a transport command. Returns (ok, human-readable message).

        Errors are returned rather than raised: this is driven by a button on
        a phone, and "no active device" is a normal thing to report, not a
        failure worth breaking the poll loop over.
        """
        endpoints = {
            "play": ("PUT", f"{PLAYER_API_URL}/play"),
            "pause": ("PUT", f"{PLAYER_API_URL}/pause"),
            "next": ("POST", f"{PLAYER_API_URL}/next"),
            "previous": ("POST", f"{PLAYER_API_URL}/previous"),
        }
        if action not in endpoints:
            return False, f"Unknown action '{action}'"

        method, url = endpoints[action]
        token = self._valid_access_token()
        response = http_request(
            method, url, headers={"Authorization": f"Bearer {token}"}, timeout=5
        )
        if response.status == 401:
            self._refresh_access_token()
            token = self._valid_access_token()
            response = http_request(
                method, url, headers={"Authorization": f"Bearer {token}"}, timeout=5
            )

        # 204 is the documented success; 202 shows up when the device is still
        # waking. Both mean the command was accepted.
        if response.status in (200, 202, 204):
            return True, action
        if response.status == 403:
            return False, "Not authorized — re-run --auth-only to grant playback control"
        if response.status == 404:
            return False, "No active Spotify device — start playback somewhere first"
        if response.status == 429:
            return False, "Rate limited by Spotify, try again shortly"
        return False, f"Spotify returned HTTP {response.status}"

    def get_queue(self) -> list[dict[str, Any]]:
        """Upcoming tracks, or [] if the scope is missing or nothing is queued."""
        token = self._valid_access_token()
        response = http_request(
            "GET", QUEUE_API_URL,
            headers={"Authorization": f"Bearer {token}"},
            timeout=5,
        )
        if response.status != 200:
            return []
        try:
            payload = response.json()
        except (ValueError, json.JSONDecodeError):
            return []
        queue = payload.get("queue")
        return queue if isinstance(queue, list) else []

    def authorize(self) -> None:
        self._valid_access_token()

    def _valid_access_token(self) -> str:
        if not self.token:
            self.token = self._authorize()

        if time.time() >= float(self.token.get("expires_at", 0)):
            self._refresh_access_token()

        return str(self.token["access_token"])

    def _load_token(self) -> dict[str, Any] | None:
        if not self.token_cache.exists():
            return None

        # A truncated or corrupt cache must not be fatal. This file is written
        # on a Pi that gets unplugged without shutting down, so a zero-byte or
        # half-written token is a realistic state. Crashing here happens before
        # the web panel starts, so systemd would restart into the same crash
        # forever with no way to see why.
        try:
            with self.token_cache.open("r", encoding="utf-8") as token_file:
                token = json.load(token_file)
        except (OSError, ValueError) as exc:
            log(f"Spotify: Token cache unreadable ({exc}) — re-authorization needed.", "error")
            return None

        if not isinstance(token, dict) or "access_token" not in token:
            log("Spotify: Token cache malformed — re-authorization needed.", "error")
            return None
        return token

    def _save_token(self, token: dict[str, Any]) -> None:
        self.token_cache.parent.mkdir(parents=True, exist_ok=True)
        token["expires_at"] = time.time() + int(token.get("expires_in", 3600)) - 60

        previous_refresh_token = self.token.get("refresh_token") if self.token else None
        if previous_refresh_token and "refresh_token" not in token:
            token["refresh_token"] = previous_refresh_token

        # Atomic write: truncating the real file first means a power cut mid-write
        # leaves an empty token and forces a full re-auth. Write a temp file,
        # fsync it, then rename — os.replace is atomic on POSIX.
        tmp_path = self.token_cache.with_suffix(self.token_cache.suffix + ".tmp")
        with tmp_path.open("w", encoding="utf-8") as token_file:
            json.dump(token, token_file, indent=2)
            token_file.flush()
            os.fsync(token_file.fileno())
        os.replace(tmp_path, self.token_cache)

        # Keep credentials private (0700/0600). When running as root (systemd),
        # preserve ownership of the project directory so the login user can
        # still run --auth-only without loosening permissions to world-writable.
        try:
            if os.name == "posix":
                if hasattr(os, "geteuid") and os.geteuid() == 0:
                    owner_stat = self.token_cache.parent.parent.stat()
                    os.chown(self.token_cache.parent, owner_stat.st_uid, owner_stat.st_gid)
                    os.chown(self.token_cache, owner_stat.st_uid, owner_stat.st_gid)
                os.chmod(self.token_cache.parent, 0o700)
                os.chmod(self.token_cache, 0o600)
        except OSError:
            pass

        self.token = token

    def _authorize(self) -> dict[str, Any]:
        state = secrets.token_urlsafe(18)
        parsed_redirect = urllib.parse.urlparse(self.redirect_uri)
        if parsed_redirect.hostname not in {"127.0.0.1", "localhost"}:
            raise RuntimeError("This script expects a localhost Spotify redirect URI.")

        callback = LocalCallbackServer(
            host=parsed_redirect.hostname or "127.0.0.1",
            port=parsed_redirect.port or 80,
            path=parsed_redirect.path or "/callback",
            expected_state=state,
        )

        query = urllib.parse.urlencode(
            {
                "client_id": self.client_id,
                "response_type": "code",
                "redirect_uri": self.redirect_uri,
                "scope": SCOPE,
                "state": state,
            }
        )
        auth_url = f"{AUTH_URL}?{query}"

        print("Authorize Spotify in your browser:")
        print(auth_url)
        if self.open_browser:
            webbrowser.open(auth_url)

        code = callback.wait_for_code()
        token = self._post_token(
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": self.redirect_uri,
            }
        )
        self._save_token(token)
        return token

    def _refresh_access_token(self) -> None:
        log("Spotify: Refreshing access token...")
        refresh_token = self.token.get("refresh_token") if self.token else None
        if not refresh_token:
            self.token = self._authorize()
            return

        token = self._post_token(
            {
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
            }
        )
        self._save_token(token)

    def _post_token(self, data: dict[str, str]) -> dict[str, Any]:
        credentials = f"{self.client_id}:{self.client_secret}".encode("utf-8")
        basic_auth = base64.b64encode(credentials).decode("ascii")
        response = http_request(
            "POST",
            TOKEN_URL,
            data=data,
            headers={
                "Authorization": f"Basic {basic_auth}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            timeout=10,
        )
        if response.status != 200:
            raise_http_error(response, "Spotify token request")
        return response.json()


class LocalCallbackServer:
    def __init__(self, host: str, port: int, path: str, expected_state: str) -> None:
        self.code: str | None = None
        self.error: str | None = None
        self.state_error: str | None = None
        self.path = path
        self.expected_state = expected_state

        parent = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                parsed = urllib.parse.urlparse(self.path)
                params = urllib.parse.parse_qs(parsed.query)

                if parsed.path != parent.path:
                    self.send_response(404)
                    self.end_headers()
                    self.wfile.write(b"Wrong callback path.")
                    return

                returned_state = params.get("state", [""])[0]
                if returned_state != parent.expected_state:
                    parent.state_error = "Spotify callback state did not match."
                    self.send_response(400)
                    self.end_headers()
                    self.wfile.write(b"State mismatch.")
                    return

                if "error" in params:
                    parent.error = params["error"][0]
                    self.send_response(400)
                    self.end_headers()
                    self.wfile.write(b"Spotify authorization failed.")
                    return

                code = params.get("code", [None])[0]
                if not code:
                    self.send_response(400)
                    self.end_headers()
                    self.wfile.write(b"Missing authorization code.")
                    return

                parent.code = code
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"Spotify authorization complete. You can close this tab.")

            def log_message(self, format: str, *args: Any) -> None:
                return

        self.server = HTTPServer((host, port), Handler)

    def wait_for_code(self) -> str:
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        try:
            while not self.code and not self.error and not self.state_error:
                time.sleep(0.1)
        finally:
            self.server.shutdown()
            self.server.server_close()

        if self.state_error:
            raise RuntimeError(self.state_error)
        if self.error:
            raise RuntimeError(f"Spotify authorization failed: {self.error}")
        if not self.code:
            raise RuntimeError("Spotify authorization did not return a code.")
        return self.code


# ═══════════════════════════════════════════════════════════════════
#  DISPLAY BACKENDS
# ═══════════════════════════════════════════════════════════════════

@functools.lru_cache(maxsize=8)
def _gamma_table(gamma: float) -> tuple[int, ...]:
    """256*3 lookup table for Image.point(), or empty for a no-op gamma.

    LED PWM output is linear but sRGB pixel values are perceptually encoded, so
    sending them straight to the panel makes midtones read too bright and
    crushes shadows. Decoding to linear with an exponent fixes it.

    Note: recent versions of the hzeller library apply their own CIE1931
    luminance curve. Stacking both double-corrects and destroys shadow detail,
    which is why the default is 1.0 (off) — measure on your panel, then pick a
    value (1.6-2.2 is the useful range) with --gamma.
    """
    if abs(gamma - 1.0) < 0.01:
        return ()
    ramp = [min(255, int(((i / 255.0) ** gamma) * 255.0 + 0.5)) for i in range(256)]
    return tuple(ramp * 3)


def apply_gamma(image: Image.Image, gamma: float) -> Image.Image:
    table = _gamma_table(gamma)
    if not table:
        return image
    return image.point(list(table))


def enhance_album_art(
    image: Image.Image, saturation: float, contrast: float
) -> Image.Image:
    """Boost art once at download time — never per frame.

    A 64x64 crop of a subtle album cover loses most of its separation. A mild
    saturation and contrast lift restores it, and because this runs once per
    track it is effectively free.
    """
    if abs(saturation - 1.0) > 0.01:
        image = ImageEnhance.Color(image).enhance(saturation)
    if abs(contrast - 1.0) > 0.01:
        image = ImageEnhance.Contrast(image).enhance(contrast)
    return image


class MatrixDisplay:
    def __init__(self, args: argparse.Namespace) -> None:
        try:
            from rgbmatrix import RGBMatrix, RGBMatrixOptions
        except ImportError as exc:
            raise RuntimeError(
                "The rgbmatrix Python bindings are not installed. "
                "Install hzeller/rpi-rgb-led-matrix on the Pi, or run with --mock-output."
            ) from exc

        options = RGBMatrixOptions()
        options.rows = args.rows
        options.cols = args.cols
        options.chain_length = args.chain_length
        options.parallel = args.parallel
        options.brightness = args.brightness
        options.gpio_slowdown = args.gpio_slowdown
        options.hardware_mapping = args.hardware_mapping
        options.pwm_bits = args.pwm_bits
        options.limit_refresh_rate_hz = args.limit_refresh_rate_hz
        options.disable_hardware_pulsing = args.no_hardware_pulse
        options.drop_privileges = False

        self.matrix = RGBMatrix(options=options)
        self.canvas = self.matrix.CreateFrameCanvas()
        self.gamma = float(getattr(args, "gamma", 1.0))

    def show(self, image: Image.Image) -> None:
        self.canvas.SetImage(apply_gamma(image.convert("RGB"), self.gamma))
        self.canvas = self.matrix.SwapOnVSync(self.canvas)

    def clear(self) -> None:
        self.matrix.Clear()

    def set_brightness(self, value: int) -> None:
        self.matrix.brightness = max(1, min(100, value))


class MockDisplay:
    def __init__(self, output: Path, gamma: float = 1.0) -> None:
        self.output = output
        self.output.parent.mkdir(parents=True, exist_ok=True)
        self.gamma = gamma

    def show(self, image: Image.Image) -> None:
        # Same gamma path as hardware so preview frames match the panel.
        apply_gamma(image.convert("RGB"), self.gamma).save(self.output)

    def clear(self) -> None:
        return

    def set_brightness(self, value: int) -> None:
        pass


# ═══════════════════════════════════════════════════════════════════
#  IMAGE / FONT HELPERS
# ═══════════════════════════════════════════════════════════════════

def demo_album_art(size: int) -> Image.Image:
    image = Image.new("RGB", (size, size), (18, 18, 18))
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, size // 2, size // 2), fill=(238, 70, 60))
    draw.rectangle((size // 2, 0, size, size // 2), fill=(245, 180, 40))
    draw.rectangle((0, size // 2, size // 2, size), fill=(35, 150, 235))
    draw.rectangle((size // 2, size // 2, size, size), fill=(65, 185, 95))
    draw.line((0, 0, size, size), fill=(255, 255, 255), width=max(2, size // 18))
    draw.line((size, 0, 0, size), fill=(0, 0, 0), width=max(2, size // 22))
    return image


# Optional pixel-font path, set once from --lyrics-font. A bitmap/pixel font
# lands every stroke on the pixel grid; the stock PIL default is a proportional
# anti-aliased TTF, which on a 64x64 panel smears each glyph across half-lit
# LEDs. That blur is most of why small sizes read as mush.
_PIXEL_FONT_PATH: str | None = None
_CRISP_THRESHOLD: int = CRISP_THRESHOLD


def set_text_threshold(value: int) -> None:
    """Update the global glyph anti-aliasing cutoff (0..255)."""
    global _CRISP_THRESHOLD
    _CRISP_THRESHOLD = max(0, min(255, int(value)))


def set_pixel_font(path: str | None) -> None:
    global _PIXEL_FONT_PATH
    if not path:
        return
    if not Path(path).exists():
        log(f"Font: '{path}' not found — falling back to the default font.", "warn")
        return
    try:
        ImageFont.truetype(path, 9)
    except OSError as exc:
        log(f"Font: '{path}' could not be loaded ({exc}) — using the default.", "warn")
        return
    _PIXEL_FONT_PATH = path
    get_font.cache_clear()
    get_text_height.cache_clear()
    log(f"Font: using pixel font {path}")


@functools.lru_cache(maxsize=32)
def get_font(size: int = 9) -> ImageFont.ImageFont | ImageFont.FreeTypeFont:
    if _PIXEL_FONT_PATH:
        try:
            return ImageFont.truetype(_PIXEL_FONT_PATH, size)
        except OSError:
            pass
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        try:
            return ImageFont.truetype("arial.ttf", size)
        except OSError:
            return ImageFont.load_default()


def draw_text_batch(
    frame: Image.Image,
    items: list[tuple[tuple[int, int], str]],
    font: Any,
    color: tuple[int, int, int],
    crisp: bool = True,
    threshold: int | None = None,
) -> None:
    """Draw several same-coloured strings, optionally with anti-aliasing removed.

    PIL always anti-aliases TrueType glyphs. Those partial-coverage pixels
    become half-lit LEDs, which is what makes small text look blurry rather
    than small. Rendering into a mask and thresholding snaps every glyph back
    onto the pixel grid.

    Batched by colour so a wrapped karaoke line costs two masks per frame
    rather than one per word.

    The threshold matters more than it looks: measured against the stock font
    at size 7, 60 keeps every stroke while removing all 74 half-lit pixels,
    whereas 110 already starts eating thin stems ("for" renders as "lor") and
    140 destroys the text. Tune with --text-threshold if you load a different
    font.
    """
    if not items:
        return
    if not crisp:
        draw = ImageDraw.Draw(frame)
        for xy, text in items:
            draw.text(xy, text, fill=color, font=font)
        return

    cutoff = _CRISP_THRESHOLD if threshold is None else threshold
    mask = Image.new("L", frame.size, 0)
    mask_draw = ImageDraw.Draw(mask)
    for xy, text in items:
        mask_draw.text(xy, text, fill=255, font=font)
    frame.paste(color, (0, 0), mask.point(lambda p: 255 if p >= cutoff else 0))


@functools.lru_cache(maxsize=16)
def get_text_height(font_size: int = 9) -> int:
    font = get_font(font_size)
    draw = ImageDraw.Draw(Image.new("RGB", (1, 1)))
    bbox = draw.textbbox((0, 0), "Ag - Mj", font=font)
    return max(1, bbox[3] - bbox[1])


# ═══════════════════════════════════════════════════════════════════
#  PLAYBACK ART EXTRACTION
# ═══════════════════════════════════════════════════════════════════

def playback_art_from_response(playback: dict[str, Any] | None) -> PlaybackArt | None:
    if not playback:
        return None

    item = playback.get("item")
    if not item:
        return None

    item_type = item.get("type")
    if item_type == "track":
        images = item.get("album", {}).get("images", [])
        title = item.get("name") or ""
        artists = item.get("artists", [])
        artist_name = ", ".join(a.get("name") for a in artists if a.get("name"))
        album_name = item.get("album", {}).get("name", "")
    else:
        images = item.get("images", [])
        title = item.get("name") or ""
        show = item.get("show") or {}
        artist_name = show.get("name") or ""
        album_name = show.get("name") or ""

    if not images:
        return None

    image = pick_art_variant(images, ART_TARGET_PX)
    item_id = item.get("id") or item.get("uri") or image["url"]

    progress_ms = int(playback.get("progress_ms", 0))
    duration_ms = int(item.get("duration_ms", 0))

    return PlaybackArt(
        key=str(item_id),
        image_url=image["url"],
        is_playing=bool(playback.get("is_playing")),
        title=title,
        artist=artist_name,
        album_name=album_name,
        progress_ms=progress_ms,
        duration_ms=duration_ms,
    )


def pick_art_variant(images: list[dict[str, Any]], target: int) -> dict[str, Any]:
    """Smallest artwork at least `target` px wide, falling back to the largest.

    Spotify offers 640/300/64 variants. This used to always take the 640 and
    then downscale it to 64 — paying the download, the decode and the resize
    for detail that cannot survive a 64x64 panel. Note we deliberately do not
    pick an exact 64px source: the disc is rotated, and resampling a
    already-minimal image every frame visibly degrades it.
    """
    usable = [img for img in images if (img.get("width") or 0) >= target]
    if usable:
        return min(usable, key=lambda candidate: candidate.get("width") or 0)
    return max(images, key=lambda candidate: candidate.get("width") or 0)


def download_image(
    url: str, *, saturation: float = 1.0, contrast: float = 1.0
) -> Image.Image:
    request = urllib.request.Request(url)
    with urllib.request.urlopen(request, timeout=15) as response:
        image = Image.open(BytesIO(response.read())).convert("RGB")
    return enhance_album_art(image, saturation, contrast)


# ═══════════════════════════════════════════════════════════════════
#  RENDERING — RECORD / IDLE / CLOCK
# ═══════════════════════════════════════════════════════════════════

_disc_mask_cache: dict[int, Image.Image] = {}


def _get_disc_mask(size: int) -> Image.Image:
    if size not in _disc_mask_cache:
        mask = Image.new("L", (size, size), 0)
        ImageDraw.Draw(mask).ellipse((0, 0, size - 1, size - 1), fill=255)
        _disc_mask_cache[size] = mask
    return _disc_mask_cache[size]


# Only the current track's fitted art is ever needed, so this holds one entry
# per (track, disc size) and is cleared on change.
_fitted_art_cache: dict[tuple[str, int], Image.Image] = {}


def _get_fitted_art(art: Image.Image, art_key: str | None, size: int) -> Image.Image:
    """Square-crop and downscale the artwork once per track, not once per frame.

    ImageOps.fit with LANCZOS was previously running on every frame against the
    full-resolution Spotify image — 20 identical resamples a second, all thrown
    away. The result depends only on the artwork and the disc size; only the
    rotation is per-frame.
    """
    if art_key is None:
        # No stable identity to key on — don't risk serving another track's art.
        return ImageOps.fit(art, (size, size), method=Image.Resampling.LANCZOS)

    cache_key = (art_key, size)
    cached = _fitted_art_cache.get(cache_key)
    if cached is not None:
        return cached

    # Keep a few entries: during a track transition the old and new discs are
    # both rendered every frame, and a single-entry cache would thrash between
    # them and refit both on every frame.
    if len(_fitted_art_cache) >= 4:
        _fitted_art_cache.clear()
    fitted = ImageOps.fit(art, (size, size), method=Image.Resampling.LANCZOS)
    _fitted_art_cache[cache_key] = fitted
    return fitted


_contained_art_cache: dict[tuple[str, int], Image.Image] = {}


def _get_contained_art(art: Image.Image, art_key: str | None, size: int) -> Image.Image:
    """Fit the album art cleanly into (size, size) preserving aspect ratio without crop or stretch.

    If the artwork is non-square, letterbox or pillarbox black bars are added so the entire
    artwork fits as much as it can within the matrix display, perfectly steady without bouncing.
    """
    if art_key is None:
        w, h = art.size
        scale = min(size / max(1, w), size / max(1, h))
        nw = max(1, min(size, int(round(w * scale))))
        nh = max(1, min(size, int(round(h * scale))))
        resized = art.resize((nw, nh), Image.Resampling.LANCZOS).convert("RGB")
        frame = Image.new("RGB", (size, size), (0, 0, 0))
        frame.paste(resized, ((size - nw) // 2, (size - nh) // 2))
        return frame

    cache_key = (art_key, size)
    cached = _contained_art_cache.get(cache_key)
    if cached is not None:
        return cached

    if len(_contained_art_cache) >= 4:
        _contained_art_cache.clear()

    w, h = art.size
    scale = min(size / max(1, w), size / max(1, h))
    nw = max(1, min(size, int(round(w * scale))))
    nh = max(1, min(size, int(round(h * scale))))
    resized = art.resize((nw, nh), Image.Resampling.LANCZOS).convert("RGB")
    frame = Image.new("RGB", (size, size), (0, 0, 0))
    frame.paste(resized, ((size - nw) // 2, (size - nh) // 2))
    _contained_art_cache[cache_key] = frame
    return frame


def render_record(
    art: Image.Image | None,
    angle: float,
    size: int,
    art_key: str | None = None,
    progress: float | None = None,
    accent_color: tuple[int, int, int] = SPOTIFY_GREEN,
    border_color: tuple[int, int, int] | None = None,
    line_width: int = 1,
) -> Image.Image:
    frame = Image.new("RGBA", (size, size), (0, 0, 0, 255))
    if art is None:
        return frame.convert("RGB")

    disc_size = size
    art_square = _get_fitted_art(art, art_key, disc_size)
    rotated = art_square.rotate(angle, resample=Image.Resampling.BICUBIC)

    disc_mask = _get_disc_mask(disc_size)
    frame.paste(rotated.convert("RGBA"), (0, 0), disc_mask)

    draw = ImageDraw.Draw(frame, "RGBA")
    rim_color = border_color if border_color is not None else accent_color
    lw = max(1, min(line_width, max(1, size // 8)))
    # Subtle bezel ring in dimmed contrast color so the border is cleanly defined against the artwork
    dim_rim = tuple(int(c * 0.5) for c in rim_color) + (180,)
    draw.ellipse((0, 0, size - 1, size - 1), outline=dim_rim, width=lw)

    # Track position as an arc on the bezel. The disc already has a rim, so
    # this costs no space — the played portion simply lights up in the accent/contrast
    # colour, which reads at a glance without adding another element.
    if progress is not None and 0.0 <= progress <= 1.0:
        arc_w = max(lw, lw + 1 if lw == 1 else lw)
        draw.arc(
            (0, 0, size - 1, size - 1),
            start=-90, end=-90 + 360 * progress,
            fill=rim_color + (255,), width=arc_w,
        )

    center = size // 2
    label_radius = max(3, size // 16)
    hole_radius = max(1, size // 40)

    draw.ellipse(
        (center - label_radius, center - label_radius,
         center + label_radius, center + label_radius),
        fill=(16, 16, 16, 210), outline=(220, 220, 220, 90),
    )
    draw.ellipse(
        (center - hole_radius, center - hole_radius,
         center + hole_radius, center + hole_radius),
        fill=(0, 0, 0, 255),
    )
    return frame.convert("RGB")


_accent_extract_cache: dict[str, tuple[int, int, int]] = {}


def extract_accent_color(
    art: Image.Image, art_key: str | None = None
) -> tuple[int, int, int]:
    """Pick a vivid, panel-legible accent colour out of the artwork.

    Downscales hard first — at 16x16 the image is already a colour summary, and
    picking from 256 pixels costs nothing once per track. Scores by saturation
    times value so a large dull background loses to a small vivid element,
    which is what the eye picks out of the cover anyway. Value is then floored,
    because a colour that is legible on a screen can be invisible on LEDs.
    """
    if art_key is not None:
        cached = _accent_extract_cache.get(art_key)
        if cached is not None:
            return cached

    thumb = art.convert("RGB").resize((16, 16), Image.Resampling.BILINEAR)
    buckets: dict[int, list[float]] = {}

    # tobytes() rather than getdata(): getdata is deprecated for removal in
    # Pillow 14, and raw bytes avoid building 256 tuples we immediately unpack.
    raw = thumb.tobytes()
    pixels = [(raw[i], raw[i + 1], raw[i + 2]) for i in range(0, len(raw), 3)]

    for r, g, b in pixels:
        h, s, v = colorsys.rgb_to_hsv(r / 255.0, g / 255.0, b / 255.0)
        if v < 0.15:
            continue  # near-black tells us nothing about the cover's colour
        # Group by hue so many similar pixels reinforce each other instead of
        # each competing as an individual candidate.
        bucket = int(h * 24) % 24
        weight = s * v
        entry = buckets.setdefault(bucket, [0.0, 0.0, 0.0, 0.0])
        entry[0] += weight
        entry[1] += h * weight
        entry[2] += s * weight
        entry[3] += v * weight

    if not buckets:
        return SPOTIFY_GREEN

    best = max(buckets.values(), key=lambda entry: entry[0])
    total = best[0] or 1.0
    hue, sat, val = best[1] / total, best[2] / total, best[3] / total

    # Push toward something the panel can actually show: weak colours read as
    # grey once they are 64 dim LEDs.
    sat = max(0.55, min(1.0, sat * 1.25))
    val = max(0.75, min(1.0, val * 1.3))
    r, g, b = colorsys.hsv_to_rgb(hue, sat, val)
    colour = (int(r * 255), int(g * 255), int(b * 255))

    if art_key is not None:
        if len(_accent_extract_cache) > 32:
            _accent_extract_cache.clear()
        _accent_extract_cache[art_key] = colour
    return colour


_contrast_extract_cache: dict[str, tuple[int, int, int]] = {}


def extract_contrast_accent_color(
    art: Image.Image, art_key: str | None = None
) -> tuple[int, int, int]:
    """Pick an aesthetically harmonious, high-contrast accent colour against the artwork.

    Designed for the CD border, the song length line, and the full album hairline
    progress bar (or globally when the 'contrast' accent theme is chosen).

    Unlike naive RGB inversion which yields muddy or washed out tones, this uses
    color harmony in HSV space:
    1. Analyzes the dominant hue and saturation of the artwork.
    2. Calculates the perceptual average luminance (Luma).
    3. Shifts the dominant hue by 180° (complementary) for maximum chromatic contrast.
    4. Enforces clean, vibrant saturation so it never looks washed out.
    5. Sets value / brightness based on the artwork's luma to guarantee sharp contrast
       (e.g. bright vivid aqua on deep red; radiant gold on dark cobalt; rich indigo
       on pale/white covers).
    6. For monochrome or grayscale covers, falls back to a crisp electric cyan or
       bright gold rather than a dull gray.
    """
    if art_key is not None:
        cached = _contrast_extract_cache.get(art_key)
        if cached is not None:
            return cached

    thumb = art.convert("RGB").resize((16, 16), Image.Resampling.BILINEAR)
    raw = thumb.tobytes()
    pixels = [(raw[i], raw[i + 1], raw[i + 2]) for i in range(0, len(raw), 3)]

    if not pixels:
        return (0, 220, 220)

    # Average perceptual luminance (0.0 to 255.0)
    avg_luma = sum(0.299 * r + 0.587 * g + 0.114 * b for r, g, b in pixels) / len(pixels)

    buckets: dict[int, list[float]] = {}
    total_sat = 0.0

    for r, g, b in pixels:
        h, s, v = colorsys.rgb_to_hsv(r / 255.0, g / 255.0, b / 255.0)
        total_sat += s
        # colorsys reports hue 0.0 for anything achromatic, so grey and white
        # pixels would otherwise vote as "red" and drag the complement to cyan.
        # They still count toward total_sat and avg_luma, just not toward hue.
        if v < 0.15 or s < 0.10:
            continue
        bucket = int(h * 24) % 24
        weight = s * v
        entry = buckets.setdefault(bucket, [0.0, 0.0, 0.0, 0.0])
        entry[0] += weight
        entry[1] += h * weight
        entry[2] += s * weight
        entry[3] += v * weight

    mean_sat = total_sat / len(pixels)

    # Only a cover with nothing lit enough to carry a hue at all falls back to a
    # constant. The old code also took this path whenever mean_sat < 0.12, which
    # swallowed every moody or desaturated cover — a large slice of a real
    # library — and returned one hardcoded cyan for all of them. Near-grey art
    # still has a colour cast (sepia versus cool grey), and that cast is enough
    # to harmonise against; the saturation boost below makes it legible.
    if not buckets:
        if avg_luma < 128:
            colour = (0, 225, 235)  # Electric Cyan on a near-black cover
        else:
            colour = (35, 75, 220)  # Deep Cobalt Indigo on a near-white cover
    else:
        ranked = sorted(buckets.values(), key=lambda entry: entry[0], reverse=True)
        best = ranked[0]
        total = best[0] or 1.0
        dom_hue = best[1] / total

        # Split-complementary, not a hard 180° flip snapped to fixed hues.
        #
        # The previous version mapped whole input ranges onto four exact output
        # hues (0.50, 0.12, 0.90, 0.27). Most album art is warm, and every warm
        # cover therefore returned the *same* cyan — measured at 73% cyan/blue
        # across 59 real covers, with two exact values accounting for a third of
        # them.
        #
        # Leaning off the true complement restores per-cover variation, and
        # choosing the side further from the artwork's second-most-dominant hue
        # keeps that choice grounded in the art rather than arbitrary: a cover
        # whose secondary is teal leans violet, and vice versa.
        opposite = (dom_hue + 0.5) % 1.0
        second_hue: float | None = None
        if len(ranked) > 1:
            second_total = ranked[1][0] or 1.0
            second_hue = ranked[1][1] / second_total

        if second_hue is None:
            contrast_hue = opposite
        else:
            def _hue_gap(a: float, b: float) -> float:
                d = abs(a - b) % 1.0
                return min(d, 1.0 - d)

            contrast_hue = max(
                ((opposite - 0.07) % 1.0, (opposite + 0.07) % 1.0),
                key=lambda cand: _hue_gap(cand, second_hue),
            )

        # Keep contrast accents luminous and harmonious on dark LED panels &
        # dark phone widgets (avoid dark muddy blue/violet on bright orange art).
        if avg_luma < 100:
            sat, val = 0.80, 1.00
        elif avg_luma < 170:
            sat, val = 0.78, 0.96
        else:
            sat, val = 0.74, 0.92

        # A near-grey cover only has a faint cast to derive a hue from, so the
        # answer has to be forced vivid or it reads as another grey on the panel.
        if mean_sat < 0.12:
            sat = min(1.0, sat + 0.12)

        r, g, b = colorsys.hsv_to_rgb(contrast_hue, sat, val)
        c_r, c_g, c_b = int(r * 255), int(g * 255), int(b * 255)

        # Perceptual luminance floor so blue/violet complements glow cleanly as
        # electric sky-blue / soft periwinkle instead of murky dark blue.
        luma = 0.2126 * c_r + 0.7152 * c_g + 0.0722 * c_b
        if luma < 135.0:
            t = min(0.55, (145.0 - luma) / max(1.0, 255.0 - luma))
            c_r = int(round(c_r + (255 - c_r) * t))
            c_g = int(round(c_g + (255 - c_g) * t))
            c_b = int(round(c_b + (255 - c_b) * t))

        colour = (c_r, c_g, c_b)

    if art_key is not None:
        if len(_contrast_extract_cache) > 32:
            _contrast_extract_cache.clear()
        _contrast_extract_cache[art_key] = colour

    return colour


def render_full_art(
    art: Image.Image | None,
    size: int,
    art_key: str | None = None,
    progress: float | None = None,
    accent_color: tuple[int, int, int] = SPOTIFY_GREEN,
    pan: bool = False,
    pan_phase: float = 0.0,
    progress_color: tuple[int, int, int] | None = None,
    line_width: int = 1,
) -> Image.Image:
    """Artwork cleanly fitted into the panel with aspect ratio preserved, and a progress bar.

    Never stretches, crops or forces zoom. Non-square covers have black bars.
    """
    if art is None:
        return render_idle(size)

    if pan:
        # Gentle Ken Burns zoom + sinusoidal drift across the cover art.
        src = art.convert("RGB")
        w, h = src.size
        base = max(1, min(w, h))
        zoom = 1.12
        crop_side = max(1.0, base / zoom)
        max_x = max(0.0, w - crop_side)
        max_y = max(0.0, h - crop_side)
        x0 = max_x * (0.5 + 0.5 * math.sin(pan_phase * 0.25))
        y0 = max_y * (0.5 + 0.5 * math.cos(pan_phase * 0.19))
        frame = src.crop((x0, y0, x0 + crop_side, y0 + crop_side)).resize(
            (size, size), Image.Resampling.BILINEAR
        )
    else:
        # Cleanly fit the artwork into (size, size) preserving aspect ratio
        frame = _get_contained_art(art, art_key, size).copy()

    if progress is not None and 0.0 <= progress <= 1.0 and line_width > 0:
        draw = ImageDraw.Draw(frame)
        lw = max(1, min(line_width, size // 4))
        y0 = size - lw
        y1 = size - 1
        # Dim the untravelled part rather than leaving it bare, so the bar is
        # readable over a light-coloured cover.
        draw.rectangle((0, y0, size - 1, y1), fill=(28, 28, 28))
        filled = int((size - 1) * progress)
        bar_color = progress_color if progress_color is not None else accent_color
        if filled > 0:
            draw.rectangle((0, y0, filled, y1), fill=bar_color)
    return frame


# How long the new-track border pulse lasts.
TRACK_FLASH_SECONDS = 0.9


def apply_track_flash(
    image: Image.Image, strength: float, accent: tuple[int, int, int]
) -> Image.Image:
    """Pulse a 1px accent border — a peripheral "the song changed" cue.

    Drawn on the frame the panel is about to show rather than as a mode of its
    own, so it works the same whichever view is up. Mutates a copy: the caller
    may still be holding the original for a transition blend.
    """
    if strength <= 0.0:
        return image
    # Ease out, so it reads as a flash decaying rather than a border that
    # switches off.
    k = max(0.0, min(1.0, strength)) ** 0.6
    out = image.copy()
    draw = ImageDraw.Draw(out)
    colour = tuple(int(c * k) for c in accent)
    draw.rectangle((0, 0, out.width - 1, out.height - 1), outline=colour, width=1)
    return out


def render_idle(size: int) -> Image.Image:
    frame = Image.new("RGB", (size, size), (0, 0, 0))
    draw = ImageDraw.Draw(frame)
    draw.ellipse((0, 0, size - 1, size - 1), outline=(220, 220, 220), width=1)
    center = size // 2
    radius = max(2, size // 25)
    draw.ellipse((center - radius, center - radius, center + radius, center + radius), fill=(18, 18, 18))
    return frame


def render_status(
    size: int,
    headline: str,
    detail: str = "",
    accent_color: tuple[int, int, int] = SPOTIFY_GREEN,
    crisp: bool = True,
) -> Image.Image:
    """A readable on-panel explanation of why nothing else is showing.

    On a headless appliance a failure is otherwise indistinguishable from a
    dead panel: the process exits, the matrix goes black, and there is nothing
    to diagnose from. Saying "Spotify auth needed" turns that into an
    instruction.
    """
    frame = Image.new("RGB", (size, size), (0, 0, 0))
    draw = ImageDraw.Draw(frame)
    font = get_font(8)

    # Breathing dot at the top, so a stalled screen still reads as alive.
    pulse = (math.sin(time.time() * 2.5) + 1.0) / 2.0
    dot_color = tuple(int(c * (0.35 + 0.65 * pulse)) for c in accent_color)
    cx = size / 2.0
    draw.ellipse((cx - 2, 7, cx + 2, 11), fill=dot_color)

    words = headline.split()
    lines: list[str] = []
    current = ""
    for word in words:
        candidate = f"{current} {word}".strip()
        if draw.textlength(candidate, font=font) <= size - 4 or not current:
            current = candidate
        else:
            lines.append(current)
            current = word
    if current:
        lines.append(current)

    line_h = 10
    block_h = len(lines) * line_h + (line_h if detail else 0)
    y = int((size - block_h) / 2) + 4

    items = []
    for line in lines:
        width = draw.textlength(line, font=font)
        items.append(((int((size - width) / 2), y), line))
        y += line_h
    draw_text_batch(frame, items, font, (235, 235, 235), crisp=crisp)

    if detail:
        small = get_font(7)
        width = draw.textlength(detail, font=small)
        draw_text_batch(
            frame,
            [((int((size - width) / 2), y + 2), detail)],
            small,
            LYRIC_DIM_COLOR,
            crisp=crisp,
        )

    return frame


_clock_face_cache: dict[tuple, Image.Image] = {}

CLOCK_WEATHER_LAYOUTS: dict[int, str] = {
    1: "Classic Small",
    2: "Large Temp",
    3: "Balanced Vintage",
    4: "High-Time Bedside",
    5: "Equal Rhythm",
    6: "Hero Time + Paired",
    7: "Wide Air",
}


def _draw_weather_icon_small(
    draw: ImageDraw.ImageDraw,
    x: int,
    y: int,
    code: int,
    accent: tuple[int, int, int],
    is_day: bool = True,
) -> None:
    """Original 7x7 pixel weather icon (Layout 1), with night moon, fog, and dual bolts."""
    if code in (0, 1):
        if is_day:
            draw.rectangle((x + 2, y + 2, x + 4, y + 4), fill=(255, 212, 60))
            for px, py in ((x + 3, y), (x + 3, y + 6), (x, y + 3), (x + 6, y + 3),
                           (x + 1, y + 1), (x + 5, y + 1), (x + 1, y + 5), (x + 5, y + 5)):
                draw.point((px, py), fill=(255, 180, 35))
        else:
            moon_color = (250, 228, 130)
            for px, py in ((x + 2, y + 1), (x + 3, y + 1), (x + 1, y + 2), (x + 1, y + 3),
                           (x + 1, y + 4), (x + 2, y + 5), (x + 3, y + 5), (x + 4, y + 4)):
                draw.point((px, py), fill=moon_color)
            draw.point((x + 5, y + 1), fill=(220, 230, 255))
    elif code == 2:
        if is_day:
            draw.rectangle((x + 3, y + 1, x + 5, y + 3), fill=(255, 210, 60))
        else:
            for px, py in ((x + 4, y), (x + 3, y + 1), (x + 3, y + 2), (x + 4, y + 2), (x + 5, y + 1)):
                draw.point((px, py), fill=(250, 228, 130))
        draw.rectangle((x + 1, y + 3, x + 5, y + 5), fill=(195, 205, 215))
        draw.point((x + 2, y + 2), fill=(210, 218, 228))
        draw.point((x + 3, y + 2), fill=(210, 218, 228))
    elif code in (45, 48):
        draw.rectangle((x + 1, y + 1, x + 5, y + 1), fill=(195, 205, 218))
        draw.rectangle((x, y + 3, x + 4, y + 3), fill=(165, 178, 195))
        draw.rectangle((x + 2, y + 5, x + 6, y + 5), fill=(140, 154, 172))
    elif code in (51, 53, 55, 56, 57, 61, 63, 65, 66, 67, 80, 81, 82):
        draw.rectangle((x + 1, y + 1, x + 5, y + 3), fill=(155, 175, 205))
        for px, py in ((x + 1, y + 5), (x + 3, y + 5), (x + 5, y + 5), (x + 2, y + 6), (x + 4, y + 6)):
            draw.point((px, py), fill=(70, 165, 255))
    elif code in (71, 73, 75, 77, 85, 86):
        draw.rectangle((x + 1, y + 1, x + 5, y + 3), fill=(190, 208, 228))
        for px, py in ((x + 1, y + 5), (x + 3, y + 6), (x + 5, y + 5)):
            draw.point((px, py), fill=(240, 248, 255))
    elif code in (95, 96, 99):
        draw.rectangle((x + 1, y + 1, x + 5, y + 3), fill=(120, 130, 155))
        # Dual compact yellow bolts side-by-side
        for px, py in ((x + 2, y + 4), (x + 1, y + 5), (x + 1, y + 6),
                       (x + 5, y + 4), (x + 4, y + 5), (x + 4, y + 6)):
            draw.point((px, py), fill=(255, 222, 60))
    else:
        draw.rectangle((x + 1, y + 3, x + 5, y + 5), fill=(165, 176, 192))
        draw.rectangle((x + 2, y + 2, x + 4, y + 3), fill=(190, 200, 214))
        draw.point((x, y + 4), fill=(150, 162, 178))
        draw.point((x + 6, y + 4), fill=(150, 162, 178))


def _draw_weather_icon(
    draw: ImageDraw.ImageDraw,
    x: int,
    y: int,
    code: int,
    accent: tuple[int, int, int],
    is_day: bool = True,
) -> None:
    """Crisp 9x9 pixel weather icon — no Unicode emojis that render as tofu."""
    if code in (0, 1):
        if is_day:
            # Sunny (clear day) — warm glowing sun with 8 rays
            draw.rectangle((x + 3, y + 3, x + 5, y + 5), fill=(255, 212, 60))
            for px, py in (
                (x + 4, y + 2), (x + 4, y + 6), (x + 2, y + 4), (x + 6, y + 4),
            ):
                draw.point((px, py), fill=(255, 224, 95))
            for px, py in (
                (x + 4, y), (x + 4, y + 8), (x, y + 4), (x + 8, y + 4),
                (x + 1, y + 1), (x + 7, y + 1), (x + 1, y + 7), (x + 7, y + 7),
            ):
                draw.point((px, py), fill=(255, 180, 35))
        else:
            # Clear night — pale gold crescent moon + subtle star twinkles
            moon_rows = (
                "  ###    ",
                " ####    ",
                "###      ",
                "###      ",
                "###      ",
                "####     ",
                " #####   ",
                "  ####   ",
                "         ",
            )
            moon_color = (250, 228, 130)
            for ry, row in enumerate(moon_rows):
                for rx, ch in enumerate(row):
                    if ch == "#":
                        draw.point((x + rx, y + ry), fill=moon_color)
            draw.point((x + 7, y + 1), fill=(220, 230, 255))
            draw.point((x + 6, y + 4), fill=(170, 185, 220))
    elif code == 2:
        # Partly cloudy — sun (day) or crescent moon (night) behind a cloud
        if is_day:
            draw.rectangle((x + 4, y + 1, x + 7, y + 4), fill=(255, 210, 60))
            for px, py in ((x + 6, y), (x + 8, y + 2)):
                draw.point((px, py), fill=(255, 180, 35))
        else:
            moon_color = (250, 228, 130)
            for px, py in (
                (x + 5, y), (x + 6, y), (x + 4, y + 1), (x + 4, y + 2),
                (x + 5, y + 3), (x + 6, y + 3), (x + 7, y + 2),
            ):
                draw.point((px, py), fill=moon_color)
        draw.rectangle((x + 1, y + 4, x + 7, y + 7), fill=(190, 200, 212))
        draw.rectangle((x + 2, y + 3, x + 5, y + 4), fill=(210, 218, 228))
        draw.point((x, y + 5), fill=(175, 186, 200))
        draw.point((x, y + 6), fill=(175, 186, 200))
    elif code in (45, 48):
        # Dedicated fog icon (WMO 45 / 48 ONLY) — 3 staggered mist bars
        draw.rectangle((x + 1, y + 2, x + 7, y + 2), fill=(195, 205, 218))
        draw.rectangle((x + 0, y + 4, x + 6, y + 4), fill=(165, 178, 195))
        draw.rectangle((x + 2, y + 6, x + 8, y + 6), fill=(140, 154, 172))
    elif code in (51, 53, 55, 56, 57, 61, 63, 65, 66, 67, 80, 81, 82):
        # Rain / drizzle — cloud + 3 blue raindrops
        draw.rectangle((x + 1, y + 2, x + 7, y + 4), fill=(150, 170, 200))
        draw.rectangle((x + 2, y + 1, x + 5, y + 2), fill=(170, 188, 214))
        for px, py in ((x + 2, y + 6), (x + 1, y + 7), (x + 4, y + 6), (x + 6, y + 6), (x + 5, y + 7)):
            draw.point((px, py), fill=(70, 165, 255))
    elif code in (71, 73, 75, 77, 85, 86):
        # Snow — pale icy cloud + 3 crisp snowflakes
        draw.rectangle((x + 1, y + 2, x + 7, y + 4), fill=(185, 202, 222))
        draw.rectangle((x + 2, y + 1, x + 5, y + 2), fill=(210, 224, 240))
        for px, py in ((x + 1, y + 6), (x + 4, y + 7), (x + 7, y + 6)):
            draw.point((px, py), fill=(240, 248, 255))
    elif code in (95, 96, 99):
        # Thunderstorm — dark storm cloud + two smaller side-by-side yellow lightning bolts
        draw.rectangle((x + 1, y + 1, x + 7, y + 3), fill=(120, 130, 155))
        draw.rectangle((x + 2, y + 0, x + 5, y + 1), fill=(140, 150, 175))
        for px, py in (
            (x + 2, y + 4), (x + 1, y + 5), (x + 2, y + 5), (x + 1, y + 6),
            (x + 6, y + 4), (x + 5, y + 5), (x + 6, y + 5), (x + 5, y + 6),
        ):
            draw.point((px, py), fill=(255, 222, 60))
    else:
        # Cloudy (WMO 3 / other) — fluffy layered cloud
        draw.rectangle((x + 1, y + 4, x + 7, y + 6), fill=(165, 176, 192))
        draw.rectangle((x + 2, y + 2, x + 6, y + 4), fill=(190, 200, 214))
        draw.rectangle((x + 0, y + 5, x + 8, y + 6), fill=(150, 162, 178))
        draw.point((x + 3, y + 1), fill=(205, 214, 226))
        draw.point((x + 4, y + 1), fill=(205, 214, 226))


def render_clock(
    size: int,
    is_connected: bool = True,
    accent_color: tuple[int, int, int] = SPOTIFY_GREEN,
    *,
    crisp: bool = True,
    weather: tuple[Any, ...] | None = None,
) -> Image.Image:
    """Clock frame. The static face is cached; only the discrete 1s dot and
    connection pulse are drawn per frame.
    """
    now = datetime.datetime.now()
    face_key = (size, accent_color, now.hour, now.minute, now.day, crisp, weather)

    face = _clock_face_cache.get(face_key)
    if face is None:
        _clock_face_cache.clear()
        face = _render_clock_face(size, accent_color, now, crisp=crisp, weather=weather)
        _clock_face_cache[face_key] = face

    frame = face.copy()
    draw = ImageDraw.Draw(frame)

    margin = 1
    cx = cy = size / 2.0
    outer_r = (size - margin * 2) / 2.0

    # Discrete snapping 1-second dot (intentional so each second tick reads clearly).
    second_angle = (now.second / 60.0) * 360 - 90
    rad = math.radians(second_angle)
    dot_r = outer_r - 1
    sx = cx + math.cos(rad) * dot_r
    sy = cy + math.sin(rad) * dot_r
    draw.ellipse((sx - 1.5, sy - 1.5, sx + 1.5, sy + 1.5), fill=accent_color)

    pulse = (math.sin(time.time() * 2.0) + 1.0) / 2.0
    pulse_brightness = int(50 + pulse * 150)
    if is_connected:
        pulse_color = tuple(int(c * pulse_brightness / 200) for c in accent_color)
    else:
        pulse_color = (pulse_brightness, 0, 0)

    pulse_margin = max(4, size // 12)
    pulse_x = size - pulse_margin
    pulse_y = size - pulse_margin
    pulse_r = 2
    draw.ellipse(
        (pulse_x - pulse_r, pulse_y - pulse_r, pulse_x + pulse_r, pulse_y + pulse_r),
        fill=pulse_color,
    )

    return frame


def _render_clock_face(
    size: int,
    accent_color: tuple[int, int, int],
    now: datetime.datetime,
    *,
    crisp: bool = True,
    weather: tuple[Any, ...] | None = None,
) -> Image.Image:
    frame = Image.new("RGB", (size, size), (0, 0, 0))
    draw = ImageDraw.Draw(frame)

    day_str = now.strftime("%a").upper()
    time_str = now.strftime("%I:%M %p").lstrip("0")
    date_str = now.strftime("%b %d").upper()

    small_font = get_font(max(8, size // 8))
    time_font = get_font(max(10, size // 5))

    day_bbox = draw.textbbox((0, 0), day_str, font=small_font)
    time_bbox = draw.textbbox((0, 0), time_str, font=time_font)
    date_bbox = draw.textbbox((0, 0), date_str, font=small_font)

    day_h = day_bbox[3] - day_bbox[1]
    time_h = time_bbox[3] - time_bbox[1]
    date_h = date_bbox[3] - date_bbox[1]

    if weather is not None:
        raw_layout = weather[4] if len(weather) >= 5 else 3
        layout = int(raw_layout) if isinstance(raw_layout, int) and not isinstance(raw_layout, bool) and 1 <= raw_layout <= 7 else 3
        # Per-layout vertical rhythm, icon size, temp font size, and color.
        if layout == 1:
            # Classic Small (1st version): 7x7 icon + size-8 temp font
            day_to_time, time_to_date = 2, 2
            total_h = day_h + day_to_time + time_h + time_to_date + date_h
            start_y = max(7, (size - total_h - 10) // 2)
            icon_size, icon_gap, date_to_wx = 7, 2, 3
            wx_font = small_font
            temp_color = (225, 225, 225)
        elif layout == 2:
            # Large Temp (2nd version, c72b017): 9x9 icon + size-9 temp font
            day_to_time, time_to_date = 2, 2
            total_h = day_h + day_to_time + time_h + time_to_date + date_h
            start_y = max(7, (size - total_h - 13) // 2)
            icon_size, icon_gap, date_to_wx = 9, 3, 6
            wx_font = get_font(max(9, size // 7))
            temp_color = (225, 225, 225)
        elif layout == 4:
            # High-Time Bedside: time sits high in the safe wide band, weather low
            day_to_time, time_to_date = 3, 5
            start_y = 10
            icon_size, icon_gap, date_to_wx = 9, 3, 7
            wx_font = small_font
            temp_color = (225, 225, 225)
        elif layout == 5:
            # Equal Rhythm: strictly equal 4px gaps between all 4 rows
            day_to_time, time_to_date = 4, 4
            start_y = 12
            icon_size, icon_gap, date_to_wx = 9, 4, 4
            wx_font = small_font
            temp_color = (225, 225, 225)
        elif layout == 6:
            # Hero Time + Grouped Bottom: 6px halo around time, date+weather paired
            day_to_time, time_to_date = 6, 6
            start_y = 9
            icon_size, icon_gap, date_to_wx = 9, 3, 4
            wx_font = small_font
            temp_color = (225, 225, 225)
        elif layout == 7:
            # Wide Air: maximum vertical breathing room across the full dial, softer temp
            day_to_time, time_to_date = 6, 6
            start_y = 8
            icon_size, icon_gap, date_to_wx = 9, 4, 7
            wx_font = small_font
            temp_color = (205, 205, 205)
        else:
            # Layout 3 — Balanced Vintage (default): 9x9 icon + size-8 temp font
            day_to_time, time_to_date = 4, 4
            start_y = 11
            icon_size, icon_gap, date_to_wx = 9, 3, 5
            wx_font = small_font
            temp_color = (225, 225, 225)
    else:
        day_to_time = time_to_date = 2
        total_h = day_h + day_to_time + time_h + time_to_date + date_h
        start_y = (size - total_h) // 2

    day_x = (size - (day_bbox[2] - day_bbox[0])) // 2
    time_y = start_y + day_h + day_to_time
    time_x = (size - (time_bbox[2] - time_bbox[0])) // 2
    date_y = time_y + time_h + time_to_date
    date_x = (size - (date_bbox[2] - date_bbox[0])) // 2

    draw_text_batch(frame, [((day_x, start_y - day_bbox[1]), day_str)], small_font, accent_color, crisp=crisp)
    draw_text_batch(frame, [((time_x, time_y - time_bbox[1]), time_str)], time_font, (255, 255, 255), crisp=crisp)
    draw_text_batch(frame, [((date_x, date_y - date_bbox[1]), date_str)], small_font, (180, 180, 180), crisp=crisp)

    if weather is not None:
        temp_val = weather[0]
        wmo_code = weather[1]
        is_day = bool(weather[3]) if len(weather) >= 4 else True
        temp_str = f"{temp_val}"
        tbbox = draw.textbbox((0, 0), temp_str, font=wx_font)
        tw = tbbox[2] - tbbox[0]
        th = tbbox[3] - tbbox[1]
        deg_w = 4  # 1px gap + 3px ring
        row_w = icon_size + icon_gap + tw + deg_w
        row_x = (size - row_w) // 2
        wx_y = min(size - max(th, icon_size) - 6, date_y + date_h + date_to_wx)
        icon_fn = _draw_weather_icon_small if icon_size == 7 else _draw_weather_icon
        icon_fn(
            draw,
            row_x,
            wx_y + (max(th, icon_size) - icon_size) // 2,
            wmo_code,
            accent_color,
            is_day=is_day,
        )
        tx = row_x + icon_size + icon_gap
        ty = wx_y + (max(th, icon_size) - th) // 2
        draw_text_batch(
            frame,
            [((tx, ty - tbbox[1]), temp_str)],
            wx_font, temp_color, crisp=crisp,
        )
        # Crisp hollow 3x3 pixel degree ring aligned with top of digits
        dx = tx + tw + 1
        dy = ty
        draw.rectangle((dx, dy, dx + 2, dy + 2), outline=temp_color)

    margin = 1
    draw.ellipse((margin, margin, size - margin - 1, size - margin - 1), outline=(50, 50, 70), width=1)

    cx = size / 2.0
    cy = size / 2.0
    outer_r = (size - margin * 2) / 2.0
    inner_r = outer_r - max(2, size // 20)
    for hour in range(12):
        tick_angle = math.radians(hour * 30 - 90)
        x1 = cx + math.cos(tick_angle) * outer_r
        y1 = cy + math.sin(tick_angle) * outer_r
        x2 = cx + math.cos(tick_angle) * inner_r
        y2 = cy + math.sin(tick_angle) * inner_r
        tick_color = (100, 100, 120) if hour % 3 != 0 else (160, 160, 180)
        draw.line((x1, y1, x2, y2), fill=tick_color, width=1)

    return frame


# ═══════════════════════════════════════════════════════════════════
#  RENDERING — SCROLLING TEXT / FULL FRAME / TRANSITIONS
# ═══════════════════════════════════════════════════════════════════

# ═══════════════════════════════════════════════════════════════════
#  AMBIENT IDLE SCREENS
# ═══════════════════════════════════════════════════════════════════
#
# These replace the clock while nothing is playing. They exist because the
# panel is idle most of the day and a static clock wastes it — but "clock" is
# still the default, so an upgrade changes nothing until you pick otherwise.
#
# All of them render on a coarse grid and scale up. At 64x64 a per-pixel Python
# loop is 4096 round-trips into PIL per frame, which the Pi cannot afford; at
# 32x32 it is 1024, and everything here is smooth enough that the upscale is
# invisible.

IDLE_COARSE = 32  # working grid for the pixel-loop animations


def _accent_palette(accent: tuple[int, int, int]) -> list[tuple[int, int, int]]:
    """256-entry cyclic palette centred on the accent hue.

    A straight black→accent→white ramp washes out: plasma values cluster near
    the middle, so most of the screen lands in the blown-out top half. Rotating
    hue instead keeps every value fully saturated, which is what makes the
    classic effect read as colour flow rather than a moving highlight. The
    rotation is deliberately partial (±60°) so the result still looks like the
    accent colour rather than a rainbow.
    """
    h, _, _ = colorsys.rgb_to_hsv(*(c / 255.0 for c in accent))
    palette: list[tuple[int, int, int]] = []
    for i in range(256):
        phase = i / 255.0 * 2.0 * math.pi
        hue = (h + math.sin(phase) * 0.17) % 1.0
        # Keep the darkest point well above black so the panel never looks off.
        value = 0.35 + 0.65 * (0.5 - 0.5 * math.cos(phase))
        r, g, b = colorsys.hsv_to_rgb(hue, 0.85, value)
        palette.append((int(r * 255), int(g * 255), int(b * 255)))
    return palette


_FIRE_PALETTE: list[tuple[int, int, int]] = []


def _fire_palette() -> list[tuple[int, int, int]]:
    """Black → red → orange → yellow → white, the classic heat ramp."""
    global _FIRE_PALETTE
    if _FIRE_PALETTE:
        return _FIRE_PALETTE
    palette = []
    for i in range(256):
        t = i / 255.0
        if t < 0.33:
            k = t / 0.33
            palette.append((int(140 * k), 0, 0))
        elif t < 0.66:
            k = (t - 0.33) / 0.33
            palette.append((140 + int(115 * k), int(130 * k), 0))
        else:
            k = (t - 0.66) / 0.34
            palette.append((255, 130 + int(125 * k), int(200 * k)))
    _FIRE_PALETTE = palette
    return palette


class IdleScreen:
    """Renders whichever idle visual is selected, holding its animation state.

    One object owns all of them so switching modes cannot leak state between
    animations, and so `cycle` can rotate without re-seeding on every frame.
    """

    def __init__(self) -> None:
        self._plasma_t = 0.0
        self._accent_cache: tuple[tuple[int, int, int], list[tuple[int, int, int]]] | None = None
        self._rain: list[dict[str, Any]] = []
        self._rain_size = 0
        self._stars: list[list[float]] = []
        self._life: list[bytearray] = []
        self._life_ghost: list[bytearray] = []
        self._life_next_step = 0.0
        self._life_history: collections.deque[int] = collections.deque(maxlen=12)
        self._fire: list[bytearray] = []
        self._cycle_index = 0
        self._cycle_started = 0.0

    # ── palette helper ────────────────────────────────────────────
    def _palette(self, accent: tuple[int, int, int]) -> list[tuple[int, int, int]]:
        if self._accent_cache is None or self._accent_cache[0] != accent:
            self._accent_cache = (accent, _accent_palette(accent))
        return self._accent_cache[1]

    # ── dispatch ──────────────────────────────────────────────────
    def render(
        self,
        size: int,
        mode: str,
        is_connected: bool,
        accent: tuple[int, int, int],
        delta: float,
        now: float,
        *,
        crisp: bool = True,
        weather: tuple[int, int, str] | None = None,
    ) -> Image.Image:
        if mode == "cycle":
            if self._cycle_started == 0.0:
                self._cycle_started = now
            if now - self._cycle_started >= IDLE_CYCLE_SECONDS:
                self._cycle_started = now
                self._cycle_index = (self._cycle_index + 1) % len(IDLE_ANIMATED)
            mode = IDLE_ANIMATED[self._cycle_index]

        if mode == "plasma":
            frame = self._plasma(size, accent, delta)
        elif mode == "rain":
            frame = self._rain_frame(size, accent, delta)
        elif mode == "stars":
            frame = self._starfield(size, accent, delta)
        elif mode == "life":
            frame = self._life_frame(size, accent, now)
        elif mode == "fire":
            frame = self._fire_frame(size)
        else:
            # "clock" and anything unrecognised fall back to the original face,
            # which already draws its own connection pulse.
            return render_clock(size, is_connected, accent, crisp=crisp, weather=weather)

        if not is_connected:
            # The clock signals this with a pulsing red dot; the animations get
            # a quieter version so a dropped connection is still visible.
            draw = ImageDraw.Draw(frame)
            pulse = int(80 + 120 * ((math.sin(now * 2.0) + 1.0) / 2.0))
            draw.ellipse((size - 4, size - 4, size - 2, size - 2), fill=(pulse, 0, 0))
        return frame

    # ── plasma ────────────────────────────────────────────────────
    def _plasma(self, size: int, accent: tuple[int, int, int], delta: float) -> Image.Image:
        self._plasma_t += delta * 0.6
        t = self._plasma_t
        n = IDLE_COARSE
        palette = self._palette(accent)
        buf = bytearray(n * n * 3)
        sin = math.sin

        # Three interfering waves — the classic demoscene plasma. Row terms are
        # hoisted out of the inner loop; that alone roughly halves the work.
        for y in range(n):
            sy = sin(y * 0.20 + t * 1.1)
            sy2 = y * 0.14
            base = y * n * 3
            for x in range(n):
                v = sin(x * 0.18 + t) + sy + sin((x * 0.11 + sy2) + t * 0.7)
                idx = int((v + 3.0) * 42.5)
                r, g, b = palette[0 if idx < 0 else 255 if idx > 255 else idx]
                off = base + x * 3
                buf[off] = r
                buf[off + 1] = g
                buf[off + 2] = b

        small = Image.frombytes("RGB", (n, n), bytes(buf))
        return small.resize((size, size), Image.Resampling.BILINEAR)

    # ── matrix rain ───────────────────────────────────────────────
    def _rain_frame(self, size: int, accent: tuple[int, int, int], delta: float) -> Image.Image:
        col_w = 6
        columns = max(1, size // col_w)
        if not self._rain or self._rain_size != size:
            self._rain_size = size
            # Seed across the whole height, not above the top edge: starting
            # every column off-screen leaves the panel nearly empty for the
            # first few seconds, which is exactly when you are looking at it.
            self._rain = [
                {
                    "y": random.uniform(0.0, float(size)),
                    "speed": random.uniform(14.0, 40.0),
                    "length": random.randint(6, 13),
                    "chars": [random.choice("01ABCDEFXYZ#*+=<>") for _ in range(12)],
                }
                for _ in range(columns)
            ]

        frame = Image.new("RGB", (size, size), (0, 0, 0))
        font = get_font(7)
        r, g, b = accent
        # Bucket the trail into four brightness levels so the whole screen is
        # four batched text draws instead of one per glyph.
        buckets: list[list[tuple[tuple[int, int], str]]] = [[], [], [], []]
        head: list[tuple[tuple[int, int], str]] = []

        for col, stream in enumerate(self._rain):
            stream["y"] += stream["speed"] * delta
            if stream["y"] - stream["length"] * 7 > size:
                stream["y"] = random.uniform(-24.0, -6.0)
                stream["speed"] = random.uniform(14.0, 40.0)
                stream["length"] = random.randint(6, 13)

            x = col * col_w
            for i in range(stream["length"]):
                y = int(stream["y"]) - i * 7
                if y < -7 or y > size:
                    continue
                glyph = stream["chars"][(i + int(stream["y"]) // 7) % len(stream["chars"])]
                if i == 0:
                    head.append(((x, y), glyph))
                else:
                    level = min(3, (i * 4) // max(1, stream["length"]))
                    buckets[level].append(((x, y), glyph))

        for level, items in enumerate(buckets):
            if not items:
                continue
            k = (0.75, 0.5, 0.3, 0.15)[level]
            draw_text_batch(
                frame, items, font,
                (int(r * k), int(g * k), int(b * k)), crisp=True,
            )
        if head:
            draw_text_batch(frame, head, font, (230, 255, 230), crisp=True)
        return frame

    # ── starfield ─────────────────────────────────────────────────
    def _starfield(self, size: int, accent: tuple[int, int, int], delta: float) -> Image.Image:
        if not self._stars:
            self._stars = [
                [random.uniform(-1.0, 1.0), random.uniform(-1.0, 1.0), random.uniform(0.05, 1.0)]
                for _ in range(70)
            ]

        frame = Image.new("RGB", (size, size), (0, 0, 0))
        draw = ImageDraw.Draw(frame)
        half = size / 2.0
        r, g, b = accent

        for star in self._stars:
            star[2] -= delta * 0.35
            if star[2] <= 0.02:
                star[0] = random.uniform(-1.0, 1.0)
                star[1] = random.uniform(-1.0, 1.0)
                star[2] = 1.0
            k = 1.0 / star[2]
            x = half + star[0] * k * half * 0.6
            y = half + star[1] * k * half * 0.6
            if not (0 <= x < size and 0 <= y < size):
                continue
            # Near stars are brighter and bigger — the only depth cue available.
            depth = min(1.0, (1.0 - star[2]) ** 1.5)
            colour = (
                int(r + (255 - r) * depth),
                int(g + (255 - g) * depth),
                int(b + (255 - b) * depth),
            )
            if depth > 0.75:
                draw.rectangle((x, y, x + 1, y + 1), fill=colour)
            else:
                draw.point((x, y), fill=colour)
        return frame

    # ── Conway's Game of Life ─────────────────────────────────────
    def _seed_life(self, n: int) -> None:
        self._life = [
            bytearray(1 if random.random() < 0.32 else 0 for _ in range(n))
            for _ in range(n)
        ]
        self._life_ghost = [bytearray(n) for _ in range(n)]
        self._life_history.clear()

    def _life_frame(self, size: int, accent: tuple[int, int, int], now: float) -> Image.Image:
        n = IDLE_COARSE
        if not self._life:
            self._seed_life(n)

        # Step on a timer, not per frame: Life at 10 FPS is unreadable, and the
        # step is the expensive part.
        if now >= self._life_next_step:
            self._life_next_step = now + 0.18
            grid = self._life
            nxt = [bytearray(n) for _ in range(n)]
            for y in range(n):
                up = grid[y - 1]
                mid = grid[y]
                down = grid[(y + 1) % n]
                row = nxt[y]
                for x in range(n):
                    xl = x - 1
                    xr = (x + 1) % n
                    count = (
                        up[xl] + up[x] + up[xr]
                        + mid[xl] + mid[xr]
                        + down[xl] + down[x] + down[xr]
                    )
                    row[x] = 1 if (count == 3 or (count == 2 and mid[x])) else 0

            # Decay the ghost layer, then stamp cells that died this step.
            if not self._life_ghost:
                self._life_ghost = [bytearray(n) for _ in range(n)]
            for y in range(n):
                ghost = self._life_ghost[y]
                was = grid[y]
                now_row = nxt[y]
                for x in range(n):
                    if was[x] and not now_row[x]:
                        ghost[x] = 150
                    elif ghost[x]:
                        ghost[x] = ghost[x] - 30 if ghost[x] > 30 else 0
            self._life = nxt

            # Reseed when the board dies out or locks into a short cycle,
            # otherwise it settles into still lifes and stops being ambient.
            population = sum(sum(row) for row in nxt)
            self._life_history.append(population)
            if population == 0 or (
                len(self._life_history) == self._life_history.maxlen
                and len(set(self._life_history)) <= 2
            ):
                self._seed_life(n)

        # Live cells at full accent, cells that died recently as a fading
        # ghost. The trail is what makes gliders legible at 32x32 — without it
        # the board reads as unrelated blinking dots between steps.
        live = accent
        buf = bytearray(n * n * 3)
        for y in range(n):
            row = self._life[y]
            ghost_row = self._life_ghost[y] if self._life_ghost else None
            base = y * n * 3
            for x in range(n):
                if row[x]:
                    r, g, b = live
                elif ghost_row is not None and ghost_row[x]:
                    k = ghost_row[x] / 255.0
                    r, g, b = (int(live[0] * k), int(live[1] * k), int(live[2] * k))
                else:
                    r = g = b = 0
                off = base + x * 3
                buf[off] = r
                buf[off + 1] = g
                buf[off + 2] = b
        small = Image.frombytes("RGB", (n, n), bytes(buf))
        return small.resize((size, size), Image.Resampling.NEAREST)

    # ── fireplace ─────────────────────────────────────────────────
    def _fire_frame(self, size: int) -> Image.Image:
        n = IDLE_COARSE
        if not self._fire:
            self._fire = [bytearray(n) for _ in range(n)]

        grid = self._fire
        # Fresh heat along the bottom row, then diffuse upward. Keeping the
        # source noisy is what makes the flame flicker rather than pulse.
        bottom = grid[n - 1]
        for x in range(n):
            bottom[x] = random.randint(160, 255) if random.random() < 0.8 else random.randint(0, 90)

        palette = _fire_palette()
        for y in range(n - 2, -1, -1):
            row = grid[y]
            below = grid[y + 1]
            for x in range(n):
                left = below[x - 1] if x > 0 else below[x]
                right = below[x + 1] if x < n - 1 else below[x]
                value = (left + below[x] * 2 + right) // 4
                decay = 6 if value > 40 else 2
                row[x] = max(0, value - decay)

        buf = bytearray(n * n * 3)
        for y in range(n):
            row = grid[y]
            base = y * n * 3
            for x in range(n):
                r, g, b = palette[row[x]]
                off = base + x * 3
                buf[off] = r
                buf[off + 1] = g
                buf[off + 2] = b
        small = Image.frombytes("RGB", (n, n), bytes(buf))
        return small.resize((size, size), Image.Resampling.BILINEAR)


def draw_scrolling_text(
    image: Image.Image,
    text: str,
    scroll_x: float,
    position: str = "bottom",
    banner_height: int = 0,
    text_color: tuple[int, int, int] = (255, 255, 255),
    bg_color: tuple[int, int, int] = (0, 0, 0),
    font_size: int = 9,
    crisp: bool = True,
) -> Image.Image:
    if not text.strip():
        return image

    size_x, size_y = image.size
    draw = ImageDraw.Draw(image)
    font = get_font(font_size)

    bbox = draw.textbbox((0, 0), text, font=font)
    text_h = bbox[3] - bbox[1]
    y_offset = bbox[1]

    actual_banner_h = banner_height if banner_height > 0 else text_h

    if position == "top":
        banner_y0 = 0
        banner_y1 = actual_banner_h - 1
        y_pos = banner_y0 + max(0, (actual_banner_h - text_h) // 2) - y_offset
    else:
        banner_y0 = size_y - actual_banner_h
        banner_y1 = size_y - 1
        y_pos = banner_y0 + (actual_banner_h - text_h) - y_offset

    draw.rectangle((0, banner_y0, size_x - 1, banner_y1), fill=bg_color)

    separator = "   - - -   "
    full_unit = text + separator
    unit_bbox = draw.textbbox((0, 0), full_unit, font=font)
    unit_w = unit_bbox[2] - unit_bbox[0]

    if unit_w <= 0:
        return image

    # Snap to whole pixels. Drawing at fractional x let PIL round inconsistently
    # between frames, which on an LED panel reads as a permanent shimmer.
    offset_x = -int(scroll_x % unit_w)
    cur_x = offset_x

    items: list[tuple[tuple[int, int], str]] = []
    while cur_x < size_x:
        if cur_x + unit_w > 0:
            items.append(((cur_x, y_pos), full_unit))
        cur_x += unit_w
    draw_text_batch(image, items, font, text_color, crisp=crisp)

    _apply_edge_fade(image, banner_y0, banner_y1)
    return image


@functools.lru_cache(maxsize=8)
def _edge_fade_mask(size_x: int, height: int) -> Image.Image:
    """Horizontal edge-fade mask, built once per banner geometry.

    Replaces a getpixel/putpixel loop that crossed the Python/C boundary about
    130 times a frame. Image.composite does the same work in one C call.
    """
    fade_width = min(10, max(1, size_x // 6))
    mask = Image.new("L", (size_x, 1), 255)
    for i in range(fade_width):
        level = int(255 * ((i / fade_width) ** 1.6)) if fade_width else 255
        mask.putpixel((i, 0), level)
        mask.putpixel((size_x - 1 - i, 0), level)
    return mask.resize((size_x, height), Image.Resampling.NEAREST)


def _apply_edge_fade(image: Image.Image, banner_y0: int, banner_y1: int) -> None:
    height = banner_y1 - banner_y0 + 1
    if height <= 0:
        return
    size_x = image.size[0]
    band = image.crop((0, banner_y0, size_x, banner_y1 + 1))
    faded = Image.composite(
        band, Image.new("RGB", band.size, (0, 0, 0)), _edge_fade_mask(size_x, height)
    )
    image.paste(faded, (0, banner_y0))


@functools.lru_cache(maxsize=4)
def _clock_overlay(
    size_x: int, size_y: int, hour_str: str, minute_str: str,
    font_size: int, text_position: str,
) -> Image.Image:
    """Transparent HH / MM corner overlay for the CD view.

    This is 20 draw.text calls (an 8-direction shadow pass plus two
    foregrounds) for a string that changes once a minute, so it is cached by
    the time it displays rather than rebuilt every frame.
    """
    overlay = Image.new("RGBA", (size_x, size_y), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    clock_font = get_font(font_size)

    hour_bbox = draw.textbbox((0, 0), hour_str, font=clock_font)
    minute_bbox = draw.textbbox((0, 0), minute_str, font=clock_font)

    hour_h = hour_bbox[3] - hour_bbox[1]
    minute_w = minute_bbox[2] - minute_bbox[0]
    minute_h = minute_bbox[3] - minute_bbox[1]

    if text_position == "top":
        clock_y = size_y - max(hour_h, minute_h) - 1
    else:
        clock_y = 1

    hour_x = 1
    minute_x = size_x - minute_w - 1

    for dx in (-1, 0, 1):
        for dy in (-1, 0, 1):
            if dx or dy:
                draw.text((hour_x + dx, clock_y - hour_bbox[1] + dy),
                          hour_str, fill=(0, 0, 0, 255), font=clock_font)
                draw.text((minute_x + dx, clock_y - minute_bbox[1] + dy),
                          minute_str, fill=(0, 0, 0, 255), font=clock_font)

    draw.text((hour_x, clock_y - hour_bbox[1]),
              hour_str, fill=(200, 200, 200, 255), font=clock_font)
    draw.text((minute_x, clock_y - minute_bbox[1]),
              minute_str, fill=(200, 200, 200, 255), font=clock_font)

    return overlay


def create_full_frame(
    art_image: Image.Image | None,
    angle: float,
    scroll_x: float,
    display_text: str,
    size_x: int,
    size_y: int,
    args: argparse.Namespace,
    art_key: str | None = None,
    progress: float | None = None,
    accent_color: tuple[int, int, int] = SPOTIFY_GREEN,
    border_color: tuple[int, int, int] | None = None,
    line_width: int = 1,
    crisp_text: bool = False,
) -> Image.Image:
    has_text = bool(display_text) and not args.no_text
    if has_text:
        text_h = get_text_height(args.text_font_size)
        banner_h = args.text_banner_height if args.text_banner_height > 0 else text_h
        gap = 1
        cd_size = max(1, min(size_x, size_y - banner_h - gap))
    else:
        banner_h = 0
        gap = 0
        cd_size = min(size_x, size_y)

    cd_img = (
        render_record(
            art_image, angle, cd_size, art_key, progress,
            accent_color, border_color=border_color,
            line_width=line_width,
        )
        if art_image
        else render_idle(cd_size)
    )

    frame = Image.new("RGB", (size_x, size_y), (0, 0, 0))
    cd_x = (size_x - cd_size) // 2
    cd_y = (banner_h + gap) if (has_text and args.text_position == "top") else 0
    frame.paste(cd_img, (cd_x, cd_y))

    now = datetime.datetime.now()
    overlay = _clock_overlay(
        size_x, size_y,
        now.strftime("%I").lstrip("0"), now.strftime("%M"),
        max(9, args.text_font_size + 1), args.text_position,
    )
    frame.paste(overlay, (0, 0), overlay)

    if has_text:
        frame = draw_scrolling_text(
            frame, text=display_text, scroll_x=scroll_x,
            position=args.text_position, banner_height=banner_h,
            font_size=args.text_font_size,
            crisp=crisp_text,
        )

    return frame


def blend_frames(
    old_frame: Image.Image,
    new_frame: Image.Image,
    progress: float,
    mode: str = "slide",
) -> Image.Image:
    size_x, size_y = new_frame.size
    p = max(0.0, min(1.0, progress))
    eased_p = 1.0 - (1.0 - p) ** 3

    if mode == "slide":
        offset = int(eased_p * size_x)
        out_frame = Image.new("RGB", (size_x, size_y), (0, 0, 0))
        out_frame.paste(old_frame, (-offset, 0))
        out_frame.paste(new_frame, (size_x - offset, 0))
        return out_frame
    elif mode == "slide-right":
        offset = int(eased_p * size_x)
        out_frame = Image.new("RGB", (size_x, size_y), (0, 0, 0))
        out_frame.paste(old_frame, (offset, 0))
        out_frame.paste(new_frame, (-size_x + offset, 0))
        return out_frame
    elif mode == "slide-up":
        offset = int(eased_p * size_y)
        out_frame = Image.new("RGB", (size_x, size_y), (0, 0, 0))
        out_frame.paste(old_frame, (0, -offset))
        out_frame.paste(new_frame, (0, size_y - offset))
        return out_frame
    elif mode == "slide-down":
        offset = int(eased_p * size_y)
        out_frame = Image.new("RGB", (size_x, size_y), (0, 0, 0))
        out_frame.paste(old_frame, (0, offset))
        out_frame.paste(new_frame, (0, -size_y + offset))
        return out_frame
    elif mode == "fade":
        return Image.blend(old_frame, new_frame, eased_p)
    else:
        return new_frame


def render_test_pattern(size: int, offset: int) -> Image.Image:
    frame = Image.new("RGB", (size, size), (0, 0, 0))
    draw = ImageDraw.Draw(frame)
    colors = (
        (255, 0, 0), (255, 160, 0), (255, 255, 0), (0, 255, 0),
        (0, 120, 255), (80, 0, 255), (255, 255, 255), (0, 0, 0),
    )
    stripe_width = max(1, size // len(colors))
    for index, color in enumerate(colors):
        x0 = (index * stripe_width + offset) % size
        draw.rectangle((x0, 0, min(size - 1, x0 + stripe_width - 1), size - 1), fill=color)
        if x0 + stripe_width > size:
            draw.rectangle((0, 0, (x0 + stripe_width) % size, size - 1), fill=color)
    draw.rectangle((0, 0, size - 1, size - 1), outline=(255, 255, 255))
    return frame


# ═══════════════════════════════════════════════════════════════════
#  LRCLIB LYRICS FETCHING
# ═══════════════════════════════════════════════════════════════════

_LRC_LINE_RE = re.compile(r"\[(\d+):(\d+(?:\.\d+)?)\]\s*(.*)")
# Enhanced-LRC per-word timestamps, e.g. "<00:12.34>Hello <00:12.90>world".
_LRC_WORD_RE = re.compile(r"<(\d+):(\d+(?:\.\d+)?)>")


def _parse_word_tags(text: str) -> tuple[str, list[tuple[str, int]]]:
    """Split an enhanced-LRC line into clean text plus (word, start_ms) pairs.

    These tags were previously left in the line body and drawn on the matrix as
    literal '<00:12.34>' garbage. Parsing them instead gives exact per-word
    karaoke timing for free on tracks that carry it.
    """
    matches = list(_LRC_WORD_RE.finditer(text))
    clean = re.sub(r"\s+", " ", _LRC_WORD_RE.sub("", text)).strip()
    if not matches:
        return clean, []

    words: list[tuple[str, int]] = []
    for index, match in enumerate(matches):
        start_ms = int((int(match.group(1)) * 60 + float(match.group(2))) * 1000)
        end_pos = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        chunk = text[match.end():end_pos].strip()
        if chunk:
            words.append((chunk, start_ms))
    return clean, words


def parse_lrc(synced_lyrics: str) -> tuple[list[tuple[int, str]], list[list[tuple[str, int]]]]:
    """Parse LRC into (lines, per_line_word_timings).

    word_timings[i] is empty for plain LRC and populated for enhanced LRC.
    """
    rows: list[tuple[int, str, list[tuple[str, int]]]] = []
    for line in synced_lyrics.splitlines():
        match = _LRC_LINE_RE.match(line.strip())
        if not match:
            continue
        minutes = int(match.group(1))
        seconds = float(match.group(2))
        text, word_times = _parse_word_tags(match.group(3))
        rows.append((int((minutes * 60 + seconds) * 1000), text, word_times))

    rows.sort(key=lambda row: row[0])
    return [(ts, text) for ts, text, _ in rows], [words for _, _, words in rows]


# Suffixes Spotify adds that LRCLIB's exact-match endpoint will not forgive.
_TITLE_NOISE_RE = re.compile(
    r"""\s*(?:
          -\s*(?:\d{4}\s*)?(?:remaster(?:ed)?|re-?recorded|radio\s*edit|single\s*version
              |album\s*version|mono|stereo|live|demo|edit|deluxe)\b.*$
        | \((?:feat|ft|with|featuring)\.?[^)]*\)
        | \[(?:feat|ft|with|featuring)\.?[^\]]*\]
        | \((?:remaster(?:ed)?|live|mono|stereo|deluxe|bonus)[^)]*\)
    )""",
    re.IGNORECASE | re.VERBOSE,
)


def normalize_track_title(title: str) -> str:
    """Strip decorations that break LRCLIB's exact-match lookup.

    'Song (feat. X) - Remastered 2011' misses /api/get every time, even though
    the plain title is in the database.
    """
    cleaned = _TITLE_NOISE_RE.sub("", title)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" -–—")
    return cleaned or title


def _lyrics_cache_path(cache_dir: Path, artist: str, track: str, duration_s: int) -> Path:
    import hashlib
    key = f"{artist.lower()}|{track.lower()}|{duration_s // 5}"
    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:20]
    return cache_dir / f"{digest}.json"


def _lrclib_get(params: dict[str, str], url: str = LRCLIB_API_URL) -> dict[str, Any] | None:
    req = urllib.request.Request(
        f"{url}?{urllib.parse.urlencode(params)}",
        headers={"User-Agent": LRCLIB_USER_AGENT},
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _lyrics_from_payload(
    data: dict[str, Any]
) -> tuple[list[tuple[int, str]] | None, list[list[tuple[str, int]]], bool]:
    is_instrumental = bool(data.get("instrumental", False))
    if not is_instrumental:
        plain = data.get("plainLyrics") or ""
        synced_raw = data.get("syncedLyrics") or ""
        if not plain.strip() and not synced_raw.strip():
            is_instrumental = True

    synced = data.get("syncedLyrics")
    if not synced:
        return None, [], is_instrumental
    lines, words = parse_lrc(synced)
    return (lines if lines else None), words, is_instrumental


def _parse_lyricsplus_payload(
    data: dict[str, Any], duration_s: int = 0
) -> tuple[list[tuple[int, str]] | None, list[list[tuple[str, int]]]]:
    """Parse a LyricsPlus/KPOE v2 word-synced payload into (lines, words).

    Groups syllable chunks into whole words keyed to each word's first-syllable
    start_ms so len(words[i]) == len(lines[i][1].split()) holds for karaoke rendering.
    Handles both trailing-space ('Mil','lion ') and leading-space (' world') chunks.
    """
    if not isinstance(data, dict):
        return None, []
    if str(data.get("type", "")).lower() != "word":
        return None, []
    raw_lines = data.get("lyrics")
    if not isinstance(raw_lines, list) or not raw_lines:
        return None, []

    parsed: list[tuple[int, str, list[tuple[str, int]]]] = []
    for item in raw_lines:
        if not isinstance(item, dict):
            continue
        syllabus = item.get("syllabus")
        if not isinstance(syllabus, list) or not syllabus:
            continue

        word_pairs: list[tuple[str, int]] = []
        buf = ""
        word_start: int | None = None

        for chunk in syllabus:
            if not isinstance(chunk, dict):
                continue
            raw_text = str(chunk.get("text", ""))
            if not raw_text:
                continue
            try:
                chunk_ms = int(chunk.get("time", 0))
            except (TypeError, ValueError):
                continue

            starts_with_space = raw_text[0].isspace()
            ends_with_space = raw_text[-1].isspace()
            stripped = raw_text.strip()

            if starts_with_space and buf:
                word_pairs.append((buf, word_start if word_start is not None else chunk_ms))
                buf = ""
                word_start = None

            if stripped:
                if word_start is None:
                    word_start = chunk_ms
                buf += stripped

            if ends_with_space and buf:
                word_pairs.append((buf, word_start if word_start is not None else chunk_ms))
                buf = ""
                word_start = None

        if buf:
            fallback_ms = word_start if word_start is not None else int(item.get("time", 0) or 0)
            word_pairs.append((buf, fallback_ms))

        # Flatten any accidental internal whitespace inside a single token so
        # word_spans' len(word_times) == len(text.split()) always matches.
        normalized_pairs: list[tuple[str, int]] = []
        for tok, ts in word_pairs:
            parts = tok.split()
            for p in parts:
                normalized_pairs.append((p, max(0, int(ts))))

        if not normalized_pairs:
            continue
        line_text = " ".join(w for w, _ in normalized_pairs)
        line_ms = normalized_pairs[0][1]
        parsed.append((line_ms, line_text, normalized_pairs))

    if len(parsed) < 3:
        return None, []

    parsed.sort(key=lambda entry: entry[0])
    # Duration guard: reject extended/remix mismatches vs the playing Spotify track.
    if duration_s > 0 and parsed[-1][0] > (duration_s + 15) * 1000:
        log("LyricsPlus: Word-synced timestamps exceed track duration — ignoring.", verbose=True)
        return None, []

    lines = [(t, s) for t, s, _ in parsed]
    words = [wp for _, _, wp in parsed]
    return lines, words


def _mark_lyricsplus_cooldown(host: str) -> None:
    with _lyricsplus_lock:
        _lyricsplus_cooldown[host] = time.monotonic() + LYRICSPLUS_COOLDOWN_S


def _lyricsplus_is_cooled_down(host: str) -> bool:
    with _lyricsplus_lock:
        until = _lyricsplus_cooldown.get(host, 0.0)
        return time.monotonic() < until


def _fetch_lyricsplus_words(
    artist: str, track: str, album: str, duration_s: int
) -> tuple[list[tuple[int, str]] | None, list[list[tuple[str, int]]]]:
    """Fetch true word-by-word synced lyrics from LyricsPlus mirrors.

    Applies a 15-minute per-host cooldown on HTTP 429, 5xx, or network errors.
    """
    clean_title = normalize_track_title(track)
    titles = [track] if clean_title == track else [track, clean_title]

    for mirror in LYRICSPLUS_MIRRORS:
        if _lyricsplus_is_cooled_down(mirror):
            continue
        for title_try in titles:
            params: dict[str, str] = {
                "title": title_try,
                "artist": artist,
                "source": "lyricsplus,apple,musixmatch-word,musixmatch",
            }
            if album:
                params["album"] = album
            if duration_s > 0:
                params["duration"] = str(duration_s)
            url = f"{mirror}/v2/lyrics/get?{urllib.parse.urlencode(params)}"
            req = urllib.request.Request(
                url, headers={"User-Agent": LRCLIB_USER_AGENT}, method="GET"
            )
            try:
                with urllib.request.urlopen(req, timeout=6) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
            except HTTPError as exc:
                if exc.code == 404:
                    # Clean track miss — try normalized title if any, otherwise stop.
                    if title_try == titles[-1]:
                        return None, []
                    continue
                if exc.code == 429 or exc.code >= 500:
                    _mark_lyricsplus_cooldown(mirror)
                    log(f"LyricsPlus: HTTP {exc.code} from {mirror} — cooling down 15m.", verbose=True)
                    break
                return None, []
            except (URLError, TimeoutError, OSError, ValueError) as exc:
                _mark_lyricsplus_cooldown(mirror)
                log(f"LyricsPlus: {mirror} unavailable ({exc}) — cooling down 15m.", verbose=True)
                break

            lines, words = _parse_lyricsplus_payload(data, duration_s)
            if lines and words:
                src = ""
                if isinstance(data.get("metadata"), dict):
                    src = str(data["metadata"].get("source") or "")
                log(f"LyricsPlus: Found {len(lines)} word-synced lines (source={src or 'unknown'}).")
                return lines, words
            if title_try == titles[-1]:
                return None, []

    return None, []


def fetch_lyrics(
    artist: str, track: str, album: str, duration_s: int,
    cache_dir: Path | None = None,
) -> tuple[list[tuple[int, str]] | None, list[list[tuple[str, int]]], bool]:
    """Fetch synced lyrics: word-by-word LyricsPlus first, LRCLIB fallback.

    Returns (lines_or_None, per_line_word_timings, is_instrumental).
    Results are cached permanently on disk (with word_checked=True) so repeat
    plays never re-hit external lyrics APIs.
    """
    cache_path = (
        _lyrics_cache_path(cache_dir, artist, track, duration_s) if cache_dir else None
    )
    if cache_path and cache_path.exists():
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            lines = [(int(t), s) for t, s in cached.get("lines") or []]
            words = [[(w, int(t)) for w, t in wl] for wl in cached.get("words") or []]
            instrumental = bool(cached.get("instrumental"))
            word_checked = bool(cached.get("word_checked"))
            # Already has word timings, already checked, or instrumental -> 0 network calls.
            if word_checked or any(words) or instrumental:
                log("Lyrics: Loaded from cache.", verbose=True)
                return (lines or None), words, instrumental
            # Upgrade legacy LRCLIB-only cache entry ONCE.
            wp_lines, wp_words = _fetch_lyricsplus_words(artist, track, album, duration_s)
            if wp_lines and wp_words:
                lines, words = wp_lines, wp_words
            try:
                _atomic_write_json(
                    cache_path,
                    {"lines": lines or [], "words": words, "instrumental": instrumental, "word_checked": True},
                )
            except OSError:
                pass
            return (lines or None), words, instrumental
        except (OSError, ValueError, TypeError):
            pass  # fall through and refetch

    # Try true word-by-word timestamps first (cached permanently once found).
    wp_lines, wp_words = _fetch_lyricsplus_words(artist, track, album, duration_s)
    if wp_lines and wp_words:
        if cache_path:
            try:
                _atomic_write_json(
                    cache_path,
                    {"lines": wp_lines, "words": wp_words, "instrumental": False, "word_checked": True},
                )
            except OSError:
                pass
        return wp_lines, wp_words, False

    clean_title = normalize_track_title(track)
    attempts: list[tuple[str, dict[str, str], str]] = [
        ("exact", {
            "artist_name": artist, "track_name": track,
            "album_name": album, "duration": str(duration_s),
        }, LRCLIB_API_URL),
    ]
    if clean_title != track:
        attempts.append(("normalized title", {
            "artist_name": artist, "track_name": clean_title,
            "album_name": album, "duration": str(duration_s),
        }, LRCLIB_API_URL))

    result: tuple[list[tuple[int, str]] | None, list[list[tuple[str, int]]], bool] | None = None

    for label, params, url in attempts:
        try:
            data = _lrclib_get(params, url)
        except HTTPError as exc:
            if exc.code == 404:
                log(f"LRCLIB: No {label} match.", verbose=True)
                continue
            log(f"LRCLIB: HTTP {exc.code} on {label} lookup.", "warn")
            return None, [], False
        except (URLError, TimeoutError, OSError) as exc:
            log(f"LRCLIB: Network error: {exc}", "warn")
            return None, [], False
        except ValueError as exc:
            log(f"LRCLIB: Bad response: {exc}", "warn")
            return None, [], False
        if data:
            result = _lyrics_from_payload(data)
            break

    if result is None:
        result = _lrclib_search(artist, clean_title, duration_s)

    if result is None:
        return None, [], False

    lines, words, instrumental = result
    if cache_path and (lines or instrumental):
        try:
            _atomic_write_json(
                cache_path,
                {
                    "lines": lines or [],
                    "words": words,
                    "instrumental": instrumental,
                    "word_checked": True,
                },
            )
        except OSError:
            pass  # cache is an optimization, never fatal

    return lines, words, instrumental


def _lrclib_search(
    artist: str, track: str, duration_s: int
) -> tuple[list[tuple[int, str]] | None, list[list[tuple[str, int]]], bool] | None:
    """Last-resort fuzzy lookup, picking the closest result by duration."""
    try:
        results = _lrclib_get(
            {"artist_name": artist, "track_name": track}, LRCLIB_SEARCH_URL
        )
    except (HTTPError, URLError, TimeoutError, OSError, ValueError) as exc:
        log(f"LRCLIB: Search failed: {exc}", verbose=True)
        return None

    if not isinstance(results, list) or not results:
        log("LRCLIB: Search returned nothing.", verbose=True)
        return None

    synced = [r for r in results if r.get("syncedLyrics")]
    if not synced:
        return None

    # Duration is the strongest signal that we matched the right recording.
    best = min(synced, key=lambda r: abs((r.get("duration") or 0) - duration_s))
    if abs((best.get("duration") or 0) - duration_s) > 8:
        log("LRCLIB: Search hits were all the wrong length — ignoring.", verbose=True)
        return None

    log("LRCLIB: Matched via search fallback.")
    return _lyrics_from_payload(best)


def fetch_lyrics_async(
    artist: str, track: str, album: str, duration_s: int,
    state: SharedPlaybackState, lock: threading.Lock, track_key: str,
    cache_dir: Path | None = None,
) -> None:
    log(f"LRCLIB: Fetching lyrics for '{track}' by '{artist}'...")
    lyrics, words, is_instrumental = fetch_lyrics(
        artist, track, album, duration_s, cache_dir
    )
    with lock:
        if state.art_key == track_key:
            state.lyrics = lyrics
            state.lyrics_words = words
            state.lyrics_track_key = track_key
            state.is_instrumental = is_instrumental
    if lyrics:
        log(f"LRCLIB: Found {len(lyrics)} synced lyric lines.")
    elif is_instrumental:
        log("LRCLIB: Track is instrumental — no lyrics expected.")
    else:
        log("LRCLIB: No synced lyrics available for this track.")


# ═══════════════════════════════════════════════════════════════════
#  LYRICS RENDERER — Smooth vertical scroll
# ═══════════════════════════════════════════════════════════════════

def get_current_lyric_index(lyrics: list[tuple[int, str]], progress_ms: int) -> int:
    if not lyrics:
        return -1
    lo, hi = 0, len(lyrics) - 1
    result = -1
    while lo <= hi:
        mid = (lo + hi) // 2
        if lyrics[mid][0] <= progress_ms:
            result = mid
            lo = mid + 1
        else:
            hi = mid - 1
    return result


LYRICS_SCROLL_DURATION = 0.4  # seconds for smooth scroll animation
KARAOKE_MAX_ROWS = 4          # wrapped rows allowed for the active line


class _LyricsScroll:
    """Vertical scroll animation state for lyrics 'scroll' mode.

    Replaces a module-level dict that had two defects:

    1. The animation start position was the last *completed* target rather than
       where the text actually was on screen. Lines arriving closer together
       than LYRICS_SCROLL_DURATION (i.e. rap and fast verses) therefore snapped
       backwards before animating forward again.
    2. Nothing reset between tracks, so finishing a song on line 40 and starting
       the next on line 0 smoothly scrolled through 40 lines of nothing.
    """

    def __init__(self) -> None:
        self.track_key: str | None = None
        self.last_idx: int = -1
        self.from_y: float = 0.0
        self.target_y: float = 0.0
        self.current_y: float = 0.0
        self.transition_start: float = 0.0

    def sync_track(self, track_key: str | None) -> None:
        if track_key == self.track_key:
            return
        self.track_key = track_key
        self.last_idx = -1
        self.from_y = self.target_y = self.current_y = 0.0
        self.transition_start = 0.0

    def position(self, idx: int, line_height: int, now: float) -> float:
        if idx != self.last_idx:
            self.from_y = self.current_y  # animate from the visible position
            self.last_idx = idx
            self.target_y = float(idx * line_height)
            self.transition_start = now

        elapsed = now - self.transition_start
        if elapsed < LYRICS_SCROLL_DURATION:
            t = elapsed / LYRICS_SCROLL_DURATION
            eased = 1.0 - (1.0 - t) ** 3
            self.current_y = self.from_y + (self.target_y - self.from_y) * eased
        else:
            self.current_y = self.target_y
        return self.current_y


_lyrics_scroll = _LyricsScroll()


def _get_line_duration_ms(lyrics: list[tuple[int, str]], idx: int, total_duration_ms: int) -> int:
    """How long a lyric line is displayed before the next one starts."""
    if idx < 0 or idx >= len(lyrics):
        return 3000  # fallback
    start = lyrics[idx][0]
    if idx + 1 < len(lyrics):
        end = lyrics[idx + 1][0]
    else:
        end = total_duration_ms if total_duration_ms > 0 else start + 5000
    return max(200, end - start)  # at least 200ms


def _smart_h_scroll_x(
    text_w: int, size: int, time_on_screen_ms: int, line_duration_ms: int,
    text: str = "",
) -> int:
    """Calculate x offset for smart time-proportional horizontal scroll.

    Always starts at x=2 (first word visible).  Scrolls left proportionally
    so the end of the text is reached right as the line finishes.
    Uses ease-in-out for natural feel.

    Word-rate cap: if the line duration far exceeds the expected reading time,
    cap the scroll window so text scrolls at a natural reading pace instead
    of stretching across a long instrumental gap.
    """
    overflow = text_w - size + 4  # 4px right padding
    if overflow <= 0:
        return (size - text_w) // 2  # centered

    # Word-rate cap: estimate how long this text should take to read
    effective_duration = line_duration_ms
    if text:
        word_count = max(1, len(text.split()))
        expected_read_ms = word_count * AVG_MS_PER_WORD + 1000  # buffer
        if line_duration_ms > expected_read_ms * 2:
            # Cap scroll to natural reading speed, don't stretch across gap
            effective_duration = expected_read_ms

    # Leave a small margin at start and end of the line duration
    margin_ms = min(300, effective_duration // 6)
    scroll_window = max(1, effective_duration - margin_ms * 2)
    t_in_scroll = time_on_screen_ms - margin_ms

    if t_in_scroll <= 0:
        return 2  # first word visible
    if t_in_scroll >= scroll_window:
        return 2 - overflow  # last word visible

    # Ease-in-out cubic
    frac = t_in_scroll / scroll_window
    if frac < 0.5:
        eased = 4.0 * frac * frac * frac
    else:
        eased = 1.0 - (-2.0 * frac + 2.0) ** 3 / 2.0

    return 2 - int(eased * overflow)


def _legacy_h_scroll_x(
    text_w: int, size: int, is_active: bool, time_on_screen_ms: int,
) -> int:
    """Legacy horizontal scroll (non-smart): ping-pong for active, static for inactive."""
    overflow = text_w - size + 4
    if overflow <= 0:
        return (size - text_w) // 2

    if not is_active:
        return 2  # non-active lines: show start, no scroll

    # Active line: ping-pong scroll
    scroll_speed = 15.0  # px/s
    cycle_duration = overflow / scroll_speed
    pause = 1.0
    total_cycle = pause + cycle_duration + pause + cycle_duration
    t = (time_on_screen_ms / 1000.0) % total_cycle
    if t < pause:
        return 2
    elif t < pause + cycle_duration:
        frac = (t - pause) / cycle_duration
        return 2 - int(frac * overflow)
    elif t < pause * 2 + cycle_duration:
        return 2 - overflow
    else:
        frac = (t - pause * 2 - cycle_duration) / cycle_duration
        return 2 - overflow + int(frac * overflow)


LYRIC_NEXT_COLOR = (55, 55, 55)
LYRIC_UNSUNG_COLOR = (120, 120, 120)


def word_spans(
    text: str,
    line_start_ms: int,
    line_end_ms: int,
    word_times: list[tuple[str, int]] | None = None,
) -> list[tuple[str, int]]:
    """[(word, start_ms), ...] for a lyric line.

    Uses real enhanced-LRC timings when the source has them, otherwise spreads
    the line's duration across the words weighted by length — longer words take
    proportionally longer to sing, which tracks reality closely enough to read
    along by.
    """
    words = text.split()
    if not words:
        return []
    if word_times and len(word_times) == len(words):
        return list(word_times)

    weights = [len(w) + 1 for w in words]
    total = sum(weights) or 1
    duration = max(1, line_end_ms - line_start_ms)
    spans: list[tuple[str, int]] = []
    accumulated = 0
    for word, weight in zip(words, weights):
        spans.append((word, line_start_ms + int(duration * accumulated / total)))
        accumulated += weight
    return spans


def wrap_to_width(words: list[str], font: Any, max_width: int, draw: ImageDraw.ImageDraw) -> list[list[str]]:
    """Greedy word wrap into rows no wider than max_width."""
    rows: list[list[str]] = []
    current: list[str] = []
    for word in words:
        candidate = " ".join(current + [word])
        if current and draw.textlength(candidate, font=font) > max_width:
            rows.append(current)
            current = [word]
        else:
            current.append(word)
    if current:
        rows.append(current)
    return rows


def _fit_lyric_block(
    words: list[str], size: int, max_font: int, max_rows: int,
    draw: ImageDraw.ImageDraw,
) -> tuple[Any, int, list[list[str]]]:
    """Largest font (down to 6) whose wrapped block fits in max_rows.

    A fixed size forces one compromise across every genre; a dense rap bar and
    a three-word hook want different sizes. The slider becomes a maximum.
    """
    for font_size in range(max_font, 5, -1):
        font = get_font(font_size)
        rows = wrap_to_width(words, font, size - 4, draw)
        if len(rows) <= max_rows:
            return font, font_size, rows
    font = get_font(6)
    return font, 6, wrap_to_width(words, font, size - 4, draw)[:max_rows]


def _render_karaoke(
    frame: Image.Image,
    draw: ImageDraw.ImageDraw,
    size: int,
    lyrics: list[tuple[int, str]],
    lyrics_words: list[list[tuple[str, int]]],
    idx: int,
    display_progress: int,
    duration_ms: int,
    max_font: int,
    accent_color: tuple[int, int, int],
    crisp: bool,
    unsung_color: tuple[int, int, int] | None = None,
    next_color: tuple[int, int, int] | None = None,
) -> None:
    """Karaoke layout: the whole line, wrapped, with words lit as they are sung.

    Horizontal scrolling could only ever show a 64px window that *follows* the
    vocal, so the words visible were the ones already sung and the next word was
    off-screen until it slid in. No amount of lead time fixes that, because the
    constraint is space, not time. Wrapping shows the entire line at once and
    lets the highlight carry position instead of content.
    """
    # Before the first line: count down to it rather than showing nothing.
    if idx < 0:
        first_start = lyrics[0][0]
        remaining = first_start - display_progress
        if 0 < remaining <= 5000:
            _draw_countdown(frame, draw, size, remaining, accent_color, crisp)
        return

    line_text = lyrics[idx][1]
    line_end = lyrics[idx + 1][0] if idx + 1 < len(lyrics) else (
        duration_ms if duration_ms > 0 else lyrics[idx][0] + 5000
    )

    # Empty active line means an instrumental gap — show how long until the
    # next line instead of a static row of dots.
    if not line_text.strip():
        remaining = line_end - display_progress
        if remaining > 0:
            _draw_countdown(frame, draw, size, remaining, accent_color, crisp)
        return

    word_times = lyrics_words[idx] if idx < len(lyrics_words) else []
    spans = word_spans(line_text, lyrics[idx][0], line_end, word_times)

    font, font_size, rows = _fit_lyric_block(
        [w for w, _ in spans], size, max_font, KARAOKE_MAX_ROWS, draw
    )
    line_height = font_size + 3

    # Next-line preview in whatever vertical space is left.
    next_rows: list[list[str]] = []
    next_font = get_font(max(6, font_size - 1))
    if idx + 1 < len(lyrics) and lyrics[idx + 1][1].strip():
        available = (size - 4) // line_height - len(rows)
        if available >= 1:
            next_rows = wrap_to_width(
                lyrics[idx + 1][1].split(), next_font, size - 4, draw
            )[: min(2, available)]

    next_height = len(next_rows) * (max(6, font_size - 1) + 3)
    total_height = len(rows) * line_height + (next_height + 3 if next_rows else 0)
    y = max(1, (size - 1 - total_height) // 2)

    sung: list[tuple[tuple[int, int], str]] = []
    unsung: list[tuple[tuple[int, int], str]] = []

    word_index = 0
    for row in rows:
        row_text = " ".join(row)
        row_x = (size - draw.textlength(row_text, font=font)) / 2.0
        # Position each word by measuring the row prefix, not by summing
        # per-word advances: the widths of "word " measured separately do not
        # add up to the width of the joined row, so words creep and overlap.
        prefix = ""
        for word in row:
            x = row_x + draw.textlength(prefix, font=font)
            start_ms = spans[word_index][1] if word_index < len(spans) else 0
            target = sung if display_progress >= start_ms else unsung
            target.append(((int(round(x)), y), word))
            prefix += word + " "
            word_index += 1
        y += line_height

    draw_text_batch(frame, unsung, font, unsung_color or LYRIC_UNSUNG_COLOR, crisp)
    draw_text_batch(frame, sung, font, accent_color, crisp)

    if next_rows:
        y += 3
        preview: list[tuple[tuple[int, int], str]] = []
        for row in next_rows:
            row_text = " ".join(row)
            row_width = draw.textlength(row_text, font=next_font)
            preview.append((((size - int(row_width)) // 2, y), row_text))
            y += max(6, font_size - 1) + 3
        draw_text_batch(frame, preview, next_font, next_color or LYRIC_NEXT_COLOR, crisp)


def _draw_countdown(
    frame: Image.Image,
    draw: ImageDraw.ImageDraw,
    size: int,
    remaining_ms: int,
    accent_color: tuple[int, int, int],
    crisp: bool,
) -> None:
    """Shrinking bar plus dots showing when the next line lands."""
    total = 5000.0
    fraction = max(0.0, min(1.0, remaining_ms / total))
    bar_w = int((size - 16) * fraction)
    y = size // 2

    if bar_w > 0:
        draw.rectangle((8, y - 1, 8 + bar_w, y + 1), fill=accent_color)

    # Drawn, not typed: U+2022 is absent from the default PIL font and renders
    # as a tofu box.
    dots = max(1, min(3, int(remaining_ms / 1000) + 1))
    spacing = 7
    start_x = size // 2 - ((dots - 1) * spacing) // 2
    for i in range(dots):
        cx = start_x + i * spacing
        draw.rectangle((cx - 1, y + 7, cx, y + 8), fill=LYRIC_UNSUNG_COLOR)


def render_lyrics(
    size: int,
    lyrics: list[tuple[int, str]] | None,
    duration_ms: int,
    is_playing: bool,
    fetch_time: float,
    stored_progress_ms: int,
    style: str = "scroll",
    smart_scroll: bool = True,
    font_size: int = 9,
    is_instrumental: bool = False,
    lyrics_lead_ms: int = 150,
    accent_color: tuple[int, int, int] = SPOTIFY_GREEN,
    track_key: str | None = None,
    lyrics_words: list[list[tuple[str, int]]] | None = None,
    crisp: bool = True,
    progress_offset_ms: float = 0.0,
    unsung_color: tuple[int, int, int] | None = None,
    next_color: tuple[int, int, int] | None = None,
) -> Image.Image:
    """Render lyrics with smooth scrolling or 3-line pop, with optional smart scroll.

    Enhancements:
    - Instrumental visualizer (pulsing bars) when track is instrumental.
    - Empty active lines show subtle '· · ·' dots.
    - lyrics_lead_ms shifts estimated progress forward for read-ahead.
    - accent_color replaces hardcoded SPOTIFY_GREEN.
    """
    frame = Image.new("RGB", (size, size), (0, 0, 0))
    draw = ImageDraw.Draw(frame)
    font = get_font(font_size)

    _lyrics_scroll.sync_track(track_key)

    # Calculate estimated progress
    if is_playing and fetch_time > 0:
        elapsed_since_fetch = (time.monotonic() - fetch_time) * 1000
        estimated_progress = stored_progress_ms + int(elapsed_since_fetch)
    else:
        estimated_progress = stored_progress_ms

    if duration_ms > 0:
        estimated_progress = min(estimated_progress, duration_ms)

    # Lead is the user's read-ahead preference; the offset is the measured
    # correction for Spotify's reporting lag. They serve different purposes.
    display_progress = estimated_progress + lyrics_lead_ms + int(progress_offset_ms)

    if not lyrics:
        if is_instrumental:
            # ── Instrumental Visualizer: pulsing bars ──
            now_t = time.monotonic()
            num_bars = 8
            bar_gap = 2
            total_bar_w = size - (num_bars + 1) * bar_gap
            bar_w = max(2, total_bar_w // num_bars)
            max_bar_h = size // 2 - 8
            min_bar_h = 4

            for i in range(num_bars):
                # Each bar pulses at a different phase
                phase = i * (math.pi / num_bars * 2)
                pulse = (math.sin(now_t * 3.0 + phase) + 1.0) / 2.0
                bar_h = int(min_bar_h + pulse * (max_bar_h - min_bar_h))

                bx = bar_gap + i * (bar_w + bar_gap)
                by = size // 2 - bar_h // 2 - 4

                # Gradient the color intensity per bar
                intensity = 0.4 + 0.6 * pulse
                bar_color = tuple(int(c * intensity) for c in accent_color)
                draw.rectangle((bx, by, bx + bar_w - 1, by + bar_h - 1), fill=bar_color)

            # "Instrumental" label below bars
            label = "Instrumental"
            lbbox = draw.textbbox((0, 0), label, font=font)
            lw = lbbox[2] - lbbox[0]
            lx = (size - lw) // 2
            ly = size // 2 + max_bar_h // 2
            draw.text((lx, ly - lbbox[1]), label, fill=LYRIC_DIM_COLOR, font=font)
        else:
            # No lyrics placeholder
            no_lyrics_text = "No Lyrics"
            bbox = draw.textbbox((0, 0), no_lyrics_text, font=font)
            tw = bbox[2] - bbox[0]
            x = (size - tw) // 2
            y = (size - (bbox[3] - bbox[1])) // 2
            draw.text((x, y - bbox[1]), no_lyrics_text, fill=LYRIC_DIM_COLOR, font=font)
            # Drawn rather than the U+266A character, which the default PIL
            # font does not contain and renders as a tofu box on the panel.
            note_y = y + 2
            for note_x in (x - 7, x + tw + 4):
                draw.ellipse(
                    (note_x, note_y + 3, note_x + 3, note_y + 6), fill=accent_color
                )
                draw.line(
                    (note_x + 3, note_y + 4, note_x + 3, note_y - 2), fill=accent_color
                )
                draw.line(
                    (note_x + 3, note_y - 2, note_x + 5, note_y - 1), fill=accent_color
                )
    else:
        idx = get_current_lyric_index(lyrics, display_progress)
        now_mono = time.monotonic()

        # Common: time the current line has been on screen
        if idx >= 0:
            time_on_screen_ms = max(0, display_progress - lyrics[idx][0])
            line_dur_ms = _get_line_duration_ms(lyrics, idx, duration_ms)
        else:
            time_on_screen_ms = 0
            line_dur_ms = 3000

        # Dots pattern for empty active lines (instrumental gaps)
        dots_text = "· · ·"

        if style == "karaoke":
            _render_karaoke(
                frame, draw, size, lyrics, lyrics_words or [], idx,
                display_progress, duration_ms, font_size, accent_color, crisp,
                unsung_color=unsung_color, next_color=next_color,
            )
        elif style == "scroll":
            # Smooth vertical scroll animation
            line_height = max(10, font_size + 4)
            center_y = size // 2 - font_size // 2

            current_y = _lyrics_scroll.position(idx, line_height, now_mono)

            visible_range = max(3, (size // line_height) // 2 + 1)
            fade_zone = 12

            for offset in range(-visible_range, visible_range + 1):
                li = idx + offset
                if li < 0 or li >= len(lyrics):
                    continue

                text = lyrics[li][1]
                is_active_line = (li == idx)

                # Handle empty lines
                if not text.strip():
                    if is_active_line:
                        # Show dots for instrumental gap at active position
                        text = dots_text
                    else:
                        continue

                line_target_y = li * line_height
                y_pixel = center_y + (line_target_y - current_y)

                if y_pixel < -12 or y_pixel > size + 12:
                    continue

                base_color = accent_color if is_active_line else LYRIC_DIM_COLOR

                # Vertical edge fade
                fade_factor = 1.0
                if y_pixel < fade_zone:
                    fade_factor = max(0.0, y_pixel / fade_zone)
                elif y_pixel > size - fade_zone - line_height:
                    fade_factor = max(0.0, (size - y_pixel - line_height) / fade_zone)
                fade_factor = max(0.0, min(1.0, fade_factor))
                color = tuple(int(c * fade_factor) for c in base_color)

                bbox = draw.textbbox((0, 0), text, font=font)
                text_w = bbox[2] - bbox[0]
                y_draw = int(y_pixel) - bbox[1]

                if text_w <= size:
                    x = (size - text_w) // 2
                elif not is_active_line:
                    # Non-active lines: show start, no scroll
                    x = 2
                elif smart_scroll:
                    x = _smart_h_scroll_x(text_w, size, time_on_screen_ms, line_dur_ms, text)
                else:
                    x = _legacy_h_scroll_x(text_w, size, True, time_on_screen_ms)

                draw_text_batch(frame, [((x, y_draw), text)], font, color, crisp=crisp)
        else:
            # Pop mode — 3 lines, spaced from the font size. The old fixed
            # [10, 28, 46] collided once the size slider went past ~11.
            spacing = max(12, font_size + 6)
            centre = size // 2 - font_size // 2
            y_positions = [centre - spacing, centre, centre + spacing]
            line_indices = [idx - 1, idx, idx + 1]
            colors = [LYRIC_DIM_COLOR, accent_color, LYRIC_DIM_COLOR]

            for line_i, (li, y_pos, color) in enumerate(zip(line_indices, y_positions, colors)):
                if li < 0 or li >= len(lyrics):
                    continue

                text = lyrics[li][1]
                is_active_line = (line_i == 1)

                # Handle empty lines
                if not text.strip():
                    if is_active_line:
                        text = dots_text
                    else:
                        continue

                bbox = draw.textbbox((0, 0), text, font=font)
                text_w = bbox[2] - bbox[0]
                y_draw = y_pos - bbox[1]

                if text_w <= size:
                    x = (size - text_w) // 2
                elif not is_active_line:
                    # Non-active lines: show start, no scroll
                    x = 2
                elif smart_scroll:
                    li_dur = _get_line_duration_ms(lyrics, li, duration_ms)
                    li_time = max(0, display_progress - lyrics[li][0])
                    x = _smart_h_scroll_x(text_w, size, li_time, li_dur, text)
                else:
                    x = _legacy_h_scroll_x(text_w, size, True, time_on_screen_ms)

                draw_text_batch(frame, [((x, y_draw), text)], font, color, crisp=crisp)

    # Progress bar at bottom (1px height)
    if duration_ms > 0:
        progress_frac = max(0.0, min(1.0, estimated_progress / duration_ms))
        bar_w = int(progress_frac * size)
        if bar_w > 0:
            draw.rectangle((0, size - 1, bar_w - 1, size - 1), fill=accent_color)
        if bar_w < size:
            draw.rectangle((bar_w, size - 1, size - 1, size - 1), fill=(30, 30, 30))

    return frame


def render_custom_slate(size: int, frames: list[Image.Image], delay: float) -> Image.Image:
    if not frames:
        return Image.new("RGB", (size, size), (0, 0, 0))
    if len(frames) == 1:
        return frames[0].copy()
    idx = int(time.time() / delay) % len(frames)
    return frames[idx].copy()


# ═══════════════════════════════════════════════════════════════════
#  WEB CONTROL PANEL — HTML
# ═══════════════════════════════════════════════════════════════════

CONTROL_PANEL_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0, user-scalable=no">
<meta name="theme-color" content="#0a0a0a">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<meta name="apple-mobile-web-app-title" content="Matrix">
<link rel="manifest" href="/manifest.json">
<link rel="apple-touch-icon" href="/icon.png">
<link rel="icon" type="image/png" href="/icon.png">
<title>SpotifyMatrix Control</title>
<style>
  /* No web-font import: this panel is a LAN appliance UI and must render
     correctly with no internet. The stack below resolves to the platform UI
     font everywhere, which is what Inter was approximating anyway. */

  * { margin: 0; padding: 0; box-sizing: border-box; }

  :root {
    --bg: #0a0a0a;
    --card: rgba(20, 20, 20, 0.6);
    --card-border: rgba(255, 255, 255, 0.1);
    --text: #e4e4e7;
    --text-dim: #71717a;
    --accent: #1ed760;
    --accent-dim: rgba(30, 215, 96, 0.15);
    --accent-glow: rgba(30, 215, 96, 0.3);
    --gold: #f59e0b;
  }

  body {
    background-color: var(--bg);
    color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto,
                 'Helvetica Neue', Arial, sans-serif;
    -webkit-font-smoothing: antialiased;
    padding: 20px;
    padding-bottom: 60px;
  }

  /* Dynamic Background */
  #appBackground {
    position: fixed;
    top: -20px; left: -20px; right: -20px; bottom: -20px;
    background-size: cover;
    background-position: center;
    filter: blur(40px) brightness(0.4);
    z-index: -1;
    transition: background-image 1s ease;
  }

  .container { max-width: 480px; margin: 0 auto; display: flex; flex-direction: column; gap: 16px; position: relative; z-index: 1; }
  .header { text-align: center; margin-bottom: 10px; text-shadow: 0 2px 10px rgba(0,0,0,0.5); }
  .header h1 { font-size: 24px; font-weight: 700; letter-spacing: -0.5px; }
  .header p { font-size: 13px; color: #a1a1aa; margin-top: 4px; }

  /* Glassmorphism Cards */
  .card {
    background: var(--card);
    backdrop-filter: blur(16px);
    -webkit-backdrop-filter: blur(16px);
    border: 1px solid var(--card-border);
    border-radius: 16px;
    padding: 20px;
    box-shadow: 0 8px 32px rgba(0, 0, 0, 0.3);
  }
  .card-title { font-size: 13px; text-transform: uppercase; letter-spacing: 1px; color: #a1a1aa; font-weight: 600; margin-bottom: 16px; text-shadow: 0 1px 4px rgba(0,0,0,0.8);
    display: flex; align-items: center; justify-content: space-between; gap: 10px; }

  .now-playing { display: flex; gap: 16px; align-items: center; position: relative; overflow: hidden; }
  .album-art { width: 72px; height: 72px; border-radius: 8px; background: #27272a; flex-shrink: 0; box-shadow: 0 4px 12px rgba(0,0,0,0.4); }
  .album-art img { width: 100%; height: 100%; border-radius: 8px; object-fit: cover; }
  .track-info { flex: 1; min-width: 0; }
  .track-title { font-size: 16px; font-weight: 600; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; text-shadow: 0 1px 4px rgba(0,0,0,0.8); }
  .track-artist { font-size: 14px; color: #a1a1aa; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; margin-top: 4px; text-shadow: 0 1px 4px rgba(0,0,0,0.8); }
  .instrumental-badge { display: inline-block; font-size: 10px; font-weight: 600; background: var(--accent-dim); color: var(--accent); padding: 2px 6px; border-radius: 4px; margin-top: 6px; border: 1px solid var(--accent-glow); }

  /* Modes */
  .modes { display: grid; grid-template-columns: repeat(2, 1fr); gap: 8px; }
  .mode-btn {
    background: rgba(255,255,255,0.05); border: 1px solid var(--card-border); color: var(--text);
    padding: 12px; border-radius: 12px; font-size: 14px; font-weight: 500; cursor: pointer; transition: all 0.2s;
  }
  .mode-btn.active { background: var(--accent-dim); border-color: var(--accent); color: var(--accent); }
  .mode-btn:active { transform: scale(0.98); }

  /* Sliders */
  .slider-group { margin-bottom: 16px; }
  .slider-group:last-child { margin-bottom: 0; }
  .slider-label { display: flex; justify-content: space-between; margin-bottom: 8px; font-size: 13px; font-weight: 500; text-shadow: 0 1px 4px rgba(0,0,0,0.8); }
  .slider-label .value { color: var(--accent); font-variant-numeric: tabular-nums; }
  input[type=range] {
    width: 100%; -webkit-appearance: none; background: transparent; height: 24px; cursor: pointer;
  }
  input[type=range]::-webkit-slider-runnable-track {
    width: 100%; height: 6px; background: rgba(255,255,255,0.1); border-radius: 3px;
  }
  input[type=range]::-webkit-slider-thumb {
    height: 18px; width: 18px; border-radius: 50%; background: var(--text);
    -webkit-appearance: none; margin-top: -6px; box-shadow: 0 2px 6px rgba(0,0,0,0.5); transition: transform 0.1s;
  }
  input[type=range]:active::-webkit-slider-thumb { transform: scale(1.2); background: var(--accent); }

  /* Lyric Styles */
  .segmented { display: flex; background: rgba(0,0,0,0.4); border-radius: 8px; padding: 4px; margin-bottom: 16px; border: 1px solid var(--card-border); }
  .seg-btn {
    flex: 1; text-align: center; padding: 6px 0; font-size: 13px; font-weight: 500;
    color: var(--text-dim); cursor: pointer; border-radius: 6px; transition: all 0.2s;
  }
  .seg-btn.active { background: rgba(255,255,255,0.1); color: var(--text); box-shadow: 0 2px 8px rgba(0,0,0,0.2); }

  /* Custom Slate */
  #customSlateCard { display: none; } /* Hidden by default */
  .msg-input-row { display: flex; gap: 8px; }
  .msg-input {
    flex: 1; background: rgba(0,0,0,0.4); border: 1px solid var(--card-border);
    color: white; padding: 10px 12px; border-radius: 8px; font-family: inherit; font-size: 14px; outline: none;
  }
  .msg-input:focus { border-color: var(--accent); }
  .msg-btn {
    background: var(--accent); color: #000; border: none; font-weight: 600;
    padding: 0 16px; border-radius: 8px; cursor: pointer; font-size: 14px;
  }
  .msg-btn.clear { background: rgba(255,255,255,0.1); color: var(--text); }
  
  /* Expander for Advanced Settings */
  .adv-toggle {
    width: 100%; text-align: center; background: transparent; border: 1px solid var(--card-border);
    color: var(--text-dim); padding: 10px; border-radius: 12px; cursor: pointer; font-size: 13px; font-weight: 500; margin-bottom: 16px;
  }
  #advSettings { display: none; }

  /* ── Added controls ──────────────────────────────────────────── */
  .banner {
    background: rgba(200,40,50,0.18); border: 1px solid rgba(220,60,70,0.5);
    color: #ffb4b4; padding: 10px 14px; border-radius: 10px; margin-bottom: 14px;
    font-size: 13px; font-weight: 500; text-align: center;
  }
  .banner.warn {
    background: rgba(220,160,40,0.16); border-color: rgba(240,180,60,0.5);
    color: #ffd89b;
  }
  .now-label {
    font-size: 11px; font-weight: 500; color: var(--accent);
    text-transform: uppercase; letter-spacing: 0.04em;
  }
  .mode-hint {
    color: #a1a1aa; font-size: 11.5px; line-height: 1.45; margin-top: 10px;
  }
  .select {
    width: 100%; background: rgba(0,0,0,0.45); color: white; font-family: inherit;
    font-size: 14px; padding: 10px 12px; border-radius: 8px;
    border: 1px solid var(--card-border); outline: none; margin-top: 10px;
  }
  .select:focus-visible { border-color: var(--accent); }

  .preview-wrap { display: flex; justify-content: center; padding: 6px 0 2px; }
  /* Nearest-neighbour and a fixed box: the whole point is to see the pixels. */
  #matrixPreview {
    width: 192px; height: 192px; image-rendering: pixelated;
    border-radius: 10px; border: 1px solid var(--card-border);
    background: #000; box-shadow: 0 6px 18px rgba(0,0,0,0.55);
  }
  .mini-toggle { font-size: 11px; color: #a1a1aa; font-weight: 500; }
  .mini-toggle input { vertical-align: middle; margin-right: 3px; }

  .progress-track {
    height: 5px; background: rgba(255,255,255,0.14); border-radius: 3px;
    overflow: hidden;
  }
  .progress-fill {
    height: 100%; width: 0%; background: var(--accent); border-radius: 3px;
    transition: width 0.35s linear;
  }
  .progress-times {
    display: flex; justify-content: space-between; margin-top: 7px;
    font-size: 11.5px; color: #a1a1aa; font-variant-numeric: tabular-nums;
  }
  .transport {
    display: flex; justify-content: center; align-items: center; gap: 18px;
    margin-top: 14px;
  }
  .tp-btn {
    background: rgba(255,255,255,0.08); border: 1px solid var(--card-border);
    color: white; width: 42px; height: 42px; border-radius: 50%;
    font-size: 17px; cursor: pointer; line-height: 1;
    display: flex; align-items: center; justify-content: center;
  }
  .tp-btn:active { transform: scale(0.92); }
  .tp-btn.tp-main {
    width: 52px; height: 52px; font-size: 21px;
    background: var(--accent); border-color: transparent; color: #04140a;
  }
  .up-next {
    font-size: 11px; color: #a1a1aa; margin-top: 5px;
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  }
  .toggle-row { display: flex; flex-direction: column; gap: 12px; margin-top: 18px; }
  .toggle { display: flex; align-items: flex-start; gap: 9px; cursor: pointer; font-size: 13px; }
  .toggle input { margin-top: 2px; width: 16px; height: 16px; accent-color: var(--accent); }
  .toggle em { display: block; font-style: normal; font-size: 11px; color: #8b8b93; margin-top: 1px; }
  .btn-sleep { background: rgba(80,90,160,0.28); }

  /* Color Grid */
  .color-grid { display: grid; grid-template-columns: repeat(5, 1fr); gap: 14px 10px; }
  .color-option { display: flex; flex-direction: column; align-items: center; gap: 6px; min-width: 0; }
  .color-swatch {
    width: 100%; aspect-ratio: 1; border-radius: 50%; cursor: pointer; position: relative;
    border: 2px solid transparent; transition: transform 0.2s; box-shadow: 0 4px 12px rgba(0,0,0,0.4);
  }
  .color-swatch:active { transform: scale(0.9); }
  .color-swatch .check {
    position: absolute; inset: 0; display: flex; align-items: center; justify-content: center;
    color: white; font-size: 16px; font-weight: bold; opacity: 0; text-shadow: 0 1px 4px rgba(0,0,0,0.5);
  }
  .color-swatch.active { border-color: white; transform: scale(1.1); }
  .color-swatch.active .check { opacity: 1; }
  /* The swatch scales up when active; the label must not shift with it, so the
     transform stays on the circle and only the text colour tracks selection. */
  .color-label {
    font-size: 10px; line-height: 1.2; color: #8b8b93; text-align: center;
    max-width: 100%; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
  }
  .color-option.active .color-label { color: var(--text); font-weight: 600; }

  .btn-row { display: flex; gap: 12px; }
  .preset-row { display: grid; grid-template-columns: repeat(4, 1fr); gap: 8px; margin: 8px 0 16px; }
  .wx-layout-row { display: grid; grid-template-columns: repeat(7, 1fr); gap: 6px; margin-top: 8px; }
  .preset-btn {
    background: rgba(255,255,255,0.06); border: 1px solid var(--card-border);
    color: var(--text); padding: 8px 4px; border-radius: 10px; font-size: 12px;
    font-weight: 500; cursor: pointer; transition: all 0.2s;
  }
  .preset-btn.active { background: var(--accent-dim); border-color: var(--accent); color: var(--accent); }
  .preset-btn:active { transform: scale(0.96); }
  .night-dim-box { border-top: 1px solid var(--card-border); padding-top: 14px; margin-top: 8px; }
  .night-times { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; margin: 10px 0 12px; }
  .night-times label { font-size: 11px; color: #a1a1aa; display: flex; flex-direction: column; gap: 4px; }
  .night-times input[type=time] {
    background: rgba(0,0,0,0.45); border: 1px solid var(--card-border); color: var(--text);
    padding: 8px; border-radius: 8px; font-family: inherit; font-size: 13px; color-scheme: dark;
  }
  .btn {
    flex: 1; padding: 12px; border-radius: 12px; border: none; font-weight: 600; font-size: 14px; cursor: pointer;
  }
  .btn-reset { background: rgba(255,255,255,0.05); color: #ef4444; border: 1px solid rgba(239, 68, 68, 0.2); }
  .btn-logs { background: rgba(255,255,255,0.05); color: var(--text); border: 1px solid var(--card-border); }

  .footer { text-align: center; font-size: 12px; color: #52525b; margin-top: 24px; text-shadow: 0 1px 4px rgba(0,0,0,0.8); }
</style>
</head>
<body>

<div id="appBackground"></div>

<div class="container">
  <div class="header">
    <h1>SpotifyMatrix</h1>
  </div>

  <!-- Connection / status banner. Hidden until something is actually wrong,
       so the normal case costs no vertical space. -->
  <div id="connBanner" class="banner" style="display:none"></div>

  <div class="card" style="display:flex;align-items:center;gap:12px;flex-wrap:wrap">
    <span id="saveStatus" role="status" aria-live="polite" style="flex:1;font-size:13px">Changes save automatically on the Pi.</span>
    <button class="btn btn-logs" style="flex:0 0 auto" onclick="saveAllSettings()">Save now</button>
  </div>

  <!-- Now Playing -->
  <div class="card now-playing" onclick="toggleLiveLyrics()" style="cursor: pointer;" title="Tap for Live Lyrics">
    <div class="album-art">
      <img id="npImg" src="" style="display:none">
    </div>
    <div class="track-info">
      <div id="npTitle" class="track-title" style="color:var(--text-dim)">Not Playing</div>
      <div id="npArtist" class="track-artist">--</div>
      <div id="npInstr" class="instrumental-badge" style="display:none">&#127929; Instrumental</div>
      <div id="npNext" class="up-next" style="display:none"></div>
    </div>
  </div>

  <!-- Progress -->
  <div class="card" id="progressCard" style="display:none">
    <div class="progress-track"><div class="progress-fill" id="progFill"></div></div>
    <div class="progress-times">
      <span id="progElapsed">0:00</span>
      <span id="progTotal">0:00</span>
    </div>
    <div class="transport" id="transport" style="display:none">
      <button class="tp-btn" onclick="playback('previous')" title="Previous">&#9198;</button>
      <button class="tp-btn tp-main" id="tpPlay" onclick="togglePlay()" title="Play/Pause">&#9199;</button>
      <button class="tp-btn" onclick="playback('next')" title="Next">&#9197;</button>
    </div>
  </div>

  <!-- Live matrix preview -->
  <div class="card">
    <div class="card-title">
      <span>&#128250; Live Preview</span>
      <label class="mini-toggle"><input type="checkbox" id="previewOn" checked onchange="togglePreview()"> on</label>
    </div>
    <div class="preview-wrap">
      <img id="matrixPreview" alt="Live view of the LED matrix" width="64" height="64">
      <span id="previewOff" style="display:none;color:var(--text-dim)">Preview is off</span>
    </div>
  </div>

  <!-- Live Lyrics Drawer -->
  <div class="card" id="liveLyricsCard" style="display:none;">
    <div class="card-title">&#127908; Live Lyrics</div>
    <div id="liveLyricsBox" style="height:200px; overflow-y:auto; font-size:14px; line-height:1.6; color:var(--text-dim); text-align:center; padding-right:10px; position:relative;">
      <!-- Lyrics injected here -->
    </div>
  </div>

  <!-- Display Mode -->
  <div class="card">
    <div class="card-title">
      <span>&#128242; Display Mode</span>
      <span class="now-label" id="effectiveLabel"></span>
    </div>
    <div class="modes">
      <button class="mode-btn" id="mode-default" onclick="setMode('default')">Original</button>
      <button class="mode-btn" id="mode-cd" onclick="setMode('cd')">CD View</button>
      <button class="mode-btn" id="mode-lyrics" onclick="setMode('lyrics')">Lyrics</button>
      <button class="mode-btn" id="mode-art" onclick="setMode('art')">Album Art</button>
      <button class="mode-btn" id="mode-clock" onclick="setMode('clock')">Idle Screen</button>
      <button class="mode-btn" id="mode-custom" onclick="setMode('custom')">Custom Slate</button>
    </div>
    <p class="mode-hint" id="modeHint">Original: idle screen when stopped, disc when a track starts, then lyrics.</p>
  </div>

  <!-- Idle screen -->
  <div class="card">
    <div class="card-title">&#127756; Idle Screen</div>
    <p class="mode-hint">Shown whenever nothing is playing &mdash; and permanently in Idle Screen mode.</p>
    <select id="idleMode" class="select" onchange="setSetting('idle-mode', this.value)">
      <option value="clock">Clock (original)</option>
      <option value="plasma">Plasma</option>
      <option value="rain">Matrix Rain</option>
      <option value="stars">Starfield</option>
      <option value="life">Game of Life</option>
      <option value="fire">Fireplace</option>
      <option value="cycle">Cycle through all</option>
    </select>
    <div class="night-dim-box">
      <div class="slider-label" style="margin-bottom:6px;">
        <span class="name">Clock &amp; CD Text</span>
      </div>
      <div class="segmented" style="margin-bottom:0;">
        <div class="seg-btn" id="clockText-original" onclick="setSetting('clock-text-style', 'original')">Original</div>
        <div class="seg-btn" id="clockText-crisp" onclick="setSetting('clock-text-style', 'crisp')">Crisp</div>
      </div>
    </div>
    <div class="night-dim-box">
      <div class="slider-label" style="align-items:center;">
        <label class="toggle" style="margin:0;">
          <input type="checkbox" id="clockWeatherEnabled" onchange="saveClockWeather()">
          <span>&#9925; Show Weather on Clock</span>
        </label>
        <span class="now-label" id="clockWeatherBadge"></span>
      </div>
      <div class="msg-input-row" style="margin-top:8px;">
        <input type="text" class="msg-input" id="clockWeatherCity" maxlength="80" placeholder="City (blank = auto)" onchange="saveClockWeather()">
        <select id="clockWeatherUnit" class="select" style="width:74px;margin-top:0;" onchange="saveClockWeather()">
          <option value="F">&deg;F</option>
          <option value="C">&deg;C</option>
        </select>
      </div>
      <div style="margin-top:10px;">
        <div class="slider-label" style="margin-bottom:4px;">
          <span class="name" style="font-size:12px;">Weather Layout</span>
          <span class="value" id="clockWeatherLayoutLabel" style="font-size:11px;">3: Balanced Vintage</span>
        </div>
        <div class="wx-layout-row">
          <button class="preset-btn" data-wx-layout="1" onclick="setClockWeatherLayout(1)">1</button>
          <button class="preset-btn" data-wx-layout="2" onclick="setClockWeatherLayout(2)">2</button>
          <button class="preset-btn" data-wx-layout="3" onclick="setClockWeatherLayout(3)">3</button>
          <button class="preset-btn" data-wx-layout="4" onclick="setClockWeatherLayout(4)">4</button>
          <button class="preset-btn" data-wx-layout="5" onclick="setClockWeatherLayout(5)">5</button>
          <button class="preset-btn" data-wx-layout="6" onclick="setClockWeatherLayout(6)">6</button>
          <button class="preset-btn" data-wx-layout="7" onclick="setClockWeatherLayout(7)">7</button>
        </div>
      </div>
    </div>
  </div>

  <!-- Main Settings (Brightness & Lyric Style) -->
  <div class="card" id="mainSettingsCard">
    <div class="card-title">&#9881; Main Settings</div>
    
    <div class="segmented">
      <div class="seg-btn" id="style-karaoke" onclick="setSetting('lyrics-style', 'karaoke')">Karaoke</div>
      <div class="seg-btn" id="style-scroll" onclick="setSetting('lyrics-style', 'scroll')">Scroll</div>
      <div class="seg-btn" id="style-pop" onclick="setSetting('lyrics-style', 'pop')">Pop</div>
    </div>

    <div class="slider-group">
      <div class="slider-label">
        <span class="name">&#9728; Brightness</span>
        <span class="value" id="brightnessVal">65</span>
      </div>
      <input type="range" id="brightness" min="1" max="100" value="65"
             oninput="document.getElementById('brightnessVal').textContent=this.value"
             onchange="setSetting('brightness', this.value)">
      <div class="preset-row">
        <button class="preset-btn" data-bright="20" onclick="setBrightnessPreset(20)">20% Night</button>
        <button class="preset-btn" data-bright="40" onclick="setBrightnessPreset(40)">40% Low</button>
        <button class="preset-btn" data-bright="65" onclick="setBrightnessPreset(65)">65% Med</button>
        <button class="preset-btn" data-bright="90" onclick="setBrightnessPreset(90)">90% High</button>
      </div>
    </div>

    <div class="night-dim-box">
      <div class="slider-label" style="align-items:center;">
        <label class="toggle" style="margin:0;">
          <input type="checkbox" id="nightDimEnabled" onchange="saveNightDim()">
          <span>&#127769; Auto Night Dimming</span>
        </label>
        <span class="now-label" id="nightDimBadge"></span>
      </div>
      <div class="night-times">
        <label>Start
          <input type="time" id="nightDimStart" value="22:00" onchange="saveNightDim()">
        </label>
        <label>End
          <input type="time" id="nightDimEnd" value="07:00" onchange="saveNightDim()">
        </label>
      </div>
      <div class="slider-group">
        <div class="slider-label">
          <span class="name">Night Brightness</span>
          <span class="value" id="nightDimBrightVal">20</span>
        </div>
        <input type="range" id="nightDimBrightness" min="1" max="100" value="20"
               oninput="document.getElementById('nightDimBrightVal').textContent=this.value"
               onchange="saveNightDim()">
      </div>
    </div>
  </div>

  <!-- Custom Slate Editor -->
  <div class="card" id="customSlateCard">
    <div class="card-title">&#127912; Custom Slate (Canvas)</div>
    <p style="color:#a1a1aa; font-size:12px; margin-bottom:10px; text-shadow: 0 1px 4px rgba(0,0,0,0.8);">Upload an image or GIF to cast it to the Matrix!</p>
    <input type="file" id="slateUpload" accept="image/*" style="margin-bottom:10px; width:100%; color: white; background: rgba(0,0,0,0.4); padding: 5px; border-radius:4px; border: 1px solid var(--card-border);">
    
    <div class="msg-input-row" style="margin-bottom:10px;">
      <input type="text" class="msg-input" id="slateText" maxlength="500" placeholder="Add text...">
      <input type="color" id="slateColor" value="#ffffff" style="width:30px; border:none; padding:0; background:none;">
      <button class="msg-btn" onclick="addSlateText()">Add</button>
    </div>
    
    <div style="display: flex; justify-content: center; margin-bottom: 10px;">
      <canvas id="slateCanvas" width="64" height="64" style="width: 128px; height: 128px; border: 1px solid var(--card-border); image-rendering: pixelated; border-radius: 8px; box-shadow: 0 4px 12px rgba(0,0,0,0.5);"></canvas>
    </div>
    <div class="msg-input-row" style="justify-content:center;">
      <button class="msg-btn clear" onclick="clearSlate()">Clear</button>
      <button class="msg-btn" onclick="sendCustomSlate()">Cast to Matrix</button>
    </div>
  </div>

  <!-- Advanced Settings -->
  <button class="adv-toggle" id="advToggleBtn" onclick="toggleAdv()">Show Advanced Settings &#9662;</button>
  <div id="advSettings">
    <div class="card">
      <div class="card-title">&#9881; Advanced Tweaks</div>

      <div class="slider-group">
        <div class="slider-label">
          <span class="name">Scroll Font Size</span>
          <span class="value" id="scrollFontVal">9</span>
        </div>
        <input type="range" id="scrollFont" min="6" max="14" value="9"
               oninput="document.getElementById('scrollFontVal').textContent=this.value"
               onchange="setSetting('scroll-font-size', this.value)">
      </div>
      <div class="slider-group">
        <div class="slider-label">
          <span class="name">Pop Font Size</span>
          <span class="value" id="popFontVal">9</span>
        </div>
        <input type="range" id="popFont" min="6" max="14" value="9"
               oninput="document.getElementById('popFontVal').textContent=this.value"
               onchange="setSetting('pop-font-size', this.value)">
      </div>
      <div class="slider-group">
        <div class="slider-label">
          <span class="name">Lyrics Lead (ms)</span>
          <span class="value" id="leadVal">180</span>
        </div>
        <input type="range" id="leadTime" min="0" max="500" step="10" value="180"
               oninput="document.getElementById('leadVal').textContent=this.value"
               onchange="setSetting('lyrics-lead', this.value)">
      </div>

      <div class="slider-group" style="margin-top:16px;">
        <div class="slider-label">
          <span class="name">&#128171; Spin Speed (RPM)</span>
          <span class="value" id="spinVal">10</span>
        </div>
        <input type="range" id="spinSpeed" min="1" max="120" value="10"
               oninput="document.getElementById('spinVal').textContent=this.value"
               onchange="setSetting('spin-speed', this.value)">
      </div>
      <div class="slider-group">
        <div class="slider-label">
          <span class="name">&#128220; Text Scroll Speed</span>
          <span class="value" id="textVal">20</span>
        </div>
        <input type="range" id="textSpeed" min="1" max="100" value="20"
               oninput="document.getElementById('textVal').textContent=this.value"
               onchange="setSetting('text-speed', this.value)">
      </div>

      <div class="slider-group">
        <div class="slider-label">
          <span class="name">&#128337; Disc Before Lyrics (s)</span>
          <span class="value" id="cdDurVal">10</span>
        </div>
        <input type="range" id="cdDuration" min="2" max="60" value="10"
               oninput="document.getElementById('cdDurVal').textContent=this.value"
               onchange="setSetting('cd-duration', this.value)">
      </div>

      <div class="slider-group">
        <div class="slider-label">
          <span class="name">&#9899; Line Width (CD &amp; Art)</span>
          <span class="value" id="lineWidthVal">1</span>
        </div>
        <input type="range" id="lineWidth" min="1" max="5" value="1"
               oninput="document.getElementById('lineWidthVal').textContent=this.value"
               onchange="setSetting('line-width', this.value)">
      </div>

      <div class="toggle-row">
        <label class="toggle">
          <input type="checkbox" id="smartScroll" onchange="setSetting('smart-scroll', this.checked)">
          <span>Smart scroll <em>time-proportional lyric scrolling</em></span>
        </label>
        <label class="toggle">
          <input type="checkbox" id="progressRing" onchange="setSetting('progress-ring', this.checked)">
          <span>Progress ring <em>arc around the disc</em></span>
        </label>
        <label class="toggle">
          <input type="checkbox" id="artPan" onchange="setSetting('art-pan', this.checked)">
          <span>Ken Burns pan <em>slow drift in Album Art mode</em></span>
        </label>
      </div>

    </div>
  </div>

  <!-- Accent Color -->
  <div class="card" id="colorCard">
    <div class="card-title">&#127912; Accent Color</div>
    <div class="color-grid" id="colorGrid"></div>
  </div>

  <!-- Actions -->
  <div class="card">
    <div class="btn-row">
      <button class="btn btn-sleep" id="sleepBtn" onclick="toggleSleep()">&#127769; Sleep</button>
      <button class="btn btn-reset" onclick="resetAll()">&#8635; Reset All</button>
      <button class="btn btn-logs" onclick="window.location='/logs'">&#128196; Logs</button>
    </div>
  </div>

  <div class="footer">
    <div id="footerHost">SpotifyMatrix</div>
    <div style="margin-top:6px;"><a href="/widget.apk" style="color:var(--accent);text-decoration:none;">Download Android Widget (.apk)</a></div>
  </div>
</div>

<script>
let currentState = {};
let lyricsOpen = false;
let lyricsData = null;
let lyricsInterval = null;
let lastArtKey = undefined;

const COLOR_THEMES = {
  spotify:  {r:30,g:215,b:96},
  sunset:   {r:255,g:107,b:53},
  neon:     {r:180,g:60,b:255},
  rose:     {r:255,g:90,b:150},
  arctic:   {r:0,g:220,b:220},
  gold:     {r:245,g:180,b:40},
  crimson:  {r:220,g:40,b:60}
};

// Every swatch is a colour with no inherent meaning, so each one carries a
// visible label. Only 'auto' and 'contrast' used to hint at what they did, and
// they did it through a hover title, which does not exist on a phone — where
// this panel is mostly used.
const ACCENT_LABELS = {
  spotify: 'Spotify', sunset: 'Sunset', neon: 'Neon', rose: 'Rose',
  arctic: 'Arctic', gold: 'Gold', crimson: 'Crimson',
  auto: 'Album Art', contrast: 'Contrast', custom: 'Custom'
};

(function buildSwatches() {
  const grid = document.getElementById('colorGrid');

  // The circle keeps .color-swatch and data-theme: the state sync selects on
  // both, so wrapping it in a labelled container must not move either.
  function addOption(theme, background, title) {
    const wrap = document.createElement('div');
    wrap.className = 'color-option';

    const sw = document.createElement('div');
    sw.className = 'color-swatch';
    sw.dataset.theme = theme;
    sw.style.background = background;
    sw.innerHTML = '<span class="check">&#10003;</span>';
    if (title) { sw.title = title; wrap.title = title; }

    const label = document.createElement('div');
    label.className = 'color-label';
    label.textContent = ACCENT_LABELS[theme] || theme;

    wrap.appendChild(sw);
    wrap.appendChild(label);
    grid.appendChild(wrap);
    return sw;
  }

  for (const [name, c] of Object.entries(COLOR_THEMES)) {
    addOption(name, `rgb(${c.r},${c.g},${c.b})`).onclick = () => setAccentColor(name);
  }

  // "Auto" — follow the album art. Its swatch shows whatever colour the
  // device most recently derived, so it doubles as a readout.
  addOption(
    'auto',
    'linear-gradient(135deg,#ff6b35,#b43cff,#00dcdc)',
    'Match the album art'
  ).onclick = () => setAccentColor('auto');

  // "Contrast" — aesthetically complement the album art.
  addOption(
    'contrast',
    'linear-gradient(135deg,#00f2fe,#4facfe,#fa709a)',
    'Contrast against album art (clean complementary)'
  ).onclick = () => setAccentColor('contrast');

  // Custom Color Picker
  const customEl = addOption(
    'custom',
    'conic-gradient(red, yellow, lime, aqua, blue, magenta, red)',
    'Pick any colour'
  );
  customEl.style.overflow = 'hidden';

  const pickerInput = document.createElement('input');
  pickerInput.type = 'color';
  pickerInput.style.position = 'absolute';
  pickerInput.style.opacity = '0';
  pickerInput.style.width = '100%';
  pickerInput.style.height = '100%';
  pickerInput.style.cursor = 'pointer';
  pickerInput.style.zIndex = '10';
  pickerInput.style.left = '0';
  pickerInput.style.top = '0';
  pickerInput.value = '#00dcdd';
  
  customEl.onclick = () => pickerInput.click();
  
  pickerInput.addEventListener('input', async (e) => {
    const hex = e.target.value;
    customEl.style.background = hex;
  });
  
  pickerInput.addEventListener('change', async (e) => {
    const hex = e.target.value;
    const r = parseInt(hex.substr(1,2), 16);
    const g = parseInt(hex.substr(3,2), 16);
    const b = parseInt(hex.substr(5,2), 16);
    try {
      await apiFetch('/api/accent-color', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({value: 'custom', r: r, g: g, b: b})
      });
      setTimeout(fetchState, 100);
    } catch(err) {}
  });
  
  // addOption already built the check mark and placed the swatch in the grid;
  // only the hidden colour input still needs to go inside the circle.
  customEl.appendChild(pickerInput);
})();

/* Track the intended state explicitly. Reading style.display broke when
   Custom Slate mode hid the panel behind our back: the button still said
   "Hide", so the next click set display:none on an already-hidden panel. */
let advOpen = false;

function applyAdvVisibility(visible) {
  const adv = document.getElementById('advSettings');
  const btn = document.querySelector('.adv-toggle');
  if (adv) adv.style.display = visible ? 'block' : 'none';
  if (btn) btn.innerHTML = visible
    ? 'Hide Advanced Settings &#9652;'
    : 'Show Advanced Settings &#9662;';
}

function toggleAdv() {
  advOpen = !advOpen;
  applyAdvVisibility(advOpen);
  savePanelPreferences({advanced_open: advOpen});
}

function escapeHtml(s) {
  return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
}

/* Every request goes through here so one hung fetch cannot stall the polling
   loop. Without the abort a phone that suspends mid-request leaves the panel
   frozen until TCP eventually gives up. */
let settingQueue = Promise.resolve();
let pendingSaves = 0;
let saveError = '';

function showSaveStatus(text, failed) {
  const el = document.getElementById('saveStatus');
  el.textContent = text;
  el.style.color = failed ? '#f87171' : '';
}

async function timedFetch(url, options, timeoutMs) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs || 15000);
  try {
    return await fetch(url, Object.assign({}, options || {}, {signal: controller.signal}));
  } finally { clearTimeout(timer); }
}

function apiFetch(url, options, timeoutMs) {
  const persists = options && options.method === 'POST'
    && url !== '/api/playback' && url !== '/api/logs/clear';
  if (!persists) return timedFetch(url, options, timeoutMs);
  pendingSaves++;
  showSaveStatus('Saving on Pi…', false);
  const request = settingQueue.then(async () => {
    try {
      const res = await timedFetch(url, options, timeoutMs);
      const result = await res.clone().json();
      if (!res.ok || !result.saved) throw new Error(result.error || 'Saving is disabled for this run.');
      saveError = '';
      return res;
    } catch(e) {
      saveError = e.message || 'Could not save changes. Retry Save now.';
      throw e;
    } finally {
      pendingSaves--;
      showSaveStatus(saveError || (pendingSaves ? 'Saving on Pi…' : 'Saved on Pi'), Boolean(saveError));
    }
  });
  settingQueue = request.catch(() => {});
  return request;
}

function savePanelPreferences(values) {
  return apiFetch('/api/panel-preferences', {
    method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(values)
  }).catch(() => {});
}

async function saveAllSettings() {
  clearTimeout(slateDraftTimer);
  do { if (!await saveSlateDraft()) return; } while (slateEditorDirty);
  try { await apiFetch('/api/save-settings', {method: 'POST'}); } catch(e) {}
}

let consecutiveFailures = 0;

function showBanner(text, kind) {
  const el = document.getElementById('connBanner');
  if (!el) return;
  if (!text) { el.style.display = 'none'; return; }
  el.textContent = text;
  el.className = 'banner' + (kind ? ' ' + kind : '');
  el.style.display = 'block';
}

async function fetchState() {
  try {
    const res = await apiFetch('/api/state');
    const s = await res.json();
    currentState = s;
    consecutiveFailures = 0;
    updateUI(s);
  } catch(e) {
    // One miss is normal on a phone waking up; say so only if it persists.
    if (++consecutiveFailures >= 3) {
      showBanner('Cannot reach the matrix — check that it is powered on.');
    }
  }
}

function fmtTime(ms) {
  if (!ms || ms < 0) ms = 0;
  const total = Math.floor(ms / 1000);
  const m = Math.floor(total / 60);
  const s = total % 60;
  return m + ':' + String(s).padStart(2, '0');
}

function updateUI(s) {
  const prefs = s.panel_preferences || {};
  const preview = document.getElementById('previewOn');
  preview.checked = prefs.preview_on !== false;
  document.getElementById('matrixPreview').style.display = preview.checked ? '' : 'none';
  document.getElementById('previewOff').style.display = preview.checked ? 'none' : 'block';
  if (!preview.checked) document.getElementById('matrixPreview').removeAttribute('src');
  advOpen = Boolean(prefs.advanced_open);
  setLiveLyricsOpen(Boolean(prefs.lyrics_open));
  if (!slateEditorDirty) {
    for (const [id, key] of [['slateText', 'slate_text'], ['slateColor', 'slate_color']]) {
      const el = document.getElementById(id);
      if (document.activeElement !== el && prefs[key] !== undefined) el.value = prefs[key];
    }
  }
  // Update Background Image
  const appBg = document.getElementById('appBackground');
  if (s.image_url) {
    appBg.style.backgroundImage = `url('${s.image_url}')`;
    document.getElementById('npImg').src = s.image_url;
    document.getElementById('npImg').style.display = 'block';
  } else {
    appBg.style.backgroundImage = 'none';
    document.getElementById('npImg').style.display = 'none';
  }
  
  if (s.is_playing) {
    document.getElementById('npTitle').textContent = s.title;
    document.getElementById('npTitle').style.color = 'var(--text)';
    document.getElementById('npArtist').textContent = s.artist;
  } else {
    document.getElementById('npTitle').textContent = s.is_connected ? "Paused" : "Not Playing";
    document.getElementById('npTitle').style.color = 'var(--text-dim)';
    document.getElementById('npArtist').textContent = "--";
  }

  // Banner: the device's own words about why nothing is playing beat any
  // guess the browser could make.
  if (s.status_message) {
    showBanner(s.status_message + (s.status_detail ? ' — ' + s.status_detail : ''));
  } else if (!s.is_connected) {
    showBanner('Matrix is online but Spotify is unreachable.', 'warn');
  } else if (s.sleeping) {
    showBanner('Panel is asleep.', 'warn');
  } else {
    showBanner('');
  }

  // Up next
  const nextEl = document.getElementById('npNext');
  if (nextEl) {
    if (s.queue_next) {
      nextEl.textContent = '\\u23ED Next: ' + s.queue_next;
      nextEl.style.display = 'block';
    } else {
      nextEl.style.display = 'none';
    }
  }

  updateProgress(s);

  // Update modes visibility
  document.querySelectorAll('.mode-btn').forEach(el => el.classList.remove('active'));
  const mBtn = document.getElementById('mode-' + s.display_mode);
  if (mBtn) mBtn.classList.add('active');

  // What is actually on the panel right now. In Auto/Original the chosen mode
  // does not tell you that, which made the button misleading.
  const effLabel = document.getElementById('effectiveLabel');
  if (effLabel) {
    const names = {
      cd: 'CD view', lyrics: 'Lyrics', art: 'Album art', clock: 'Clock',
      custom: 'Custom slate', plasma: 'Plasma', rain: 'Matrix rain',
      stars: 'Starfield', life: 'Game of Life', fire: 'Fireplace'
    };
    const eff = names[s.effective_mode] || s.effective_mode || '';
    effLabel.textContent = (s.display_mode === 'default' && eff) ? 'now: ' + eff : '';
  }

  const hint = document.getElementById('modeHint');
  if (hint) {
    const hints = {
      default: 'Original: idle screen when stopped, disc when a track starts, then lyrics.',
      cd: 'Always the spinning disc.',
      lyrics: 'Always lyrics.',
      art: 'Cover art filling the panel, with a progress bar.',
      clock: 'Always the idle screen selected below.',
      custom: 'Your uploaded image or GIF.'
    };
    hint.textContent = hints[s.display_mode] || '';
  }

  const idleSel = document.getElementById('idleMode');
  if (idleSel && document.activeElement !== idleSel && s.idle_mode) {
    idleSel.value = s.idle_mode;
  }

  function setChk(id, val) {
    const el = document.getElementById(id);
    if (el && document.activeElement !== el) el.checked = !!val;
  }
  const ctOrig = document.getElementById('clockText-original');
  const ctCrisp = document.getElementById('clockText-crisp');
  if (ctOrig && ctCrisp) {
    ctOrig.classList.toggle('active', !s.crisp_clock_text);
    ctCrisp.classList.toggle('active', !!s.crisp_clock_text);
  }
  setChk('clockWeatherEnabled', s.clock_weather_enabled);
  const cwCity = document.getElementById('clockWeatherCity');
  if (cwCity && document.activeElement !== cwCity && s.clock_weather_city !== undefined) cwCity.value = s.clock_weather_city;
  const cwUnit = document.getElementById('clockWeatherUnit');
  if (cwUnit && document.activeElement !== cwUnit && s.clock_weather_unit) cwUnit.value = s.clock_weather_unit;
  const cwBadge = document.getElementById('clockWeatherBadge');
  if (cwBadge) {
    cwBadge.textContent = (s.clock_weather_enabled && s.weather_temp !== null && s.weather_temp !== undefined)
      ? `${s.weather_temp}°${s.clock_weather_unit || 'F'}` : '';
  }
  const wxLayoutNames = {
    1: 'Classic Small', 2: 'Large Temp', 3: 'Balanced Vintage',
    4: 'High-Time Bedside', 5: 'Equal Rhythm', 6: 'Hero Time + Paired', 7: 'Wide Air'
  };
  const cwLayout = Number(s.clock_weather_layout) || 3;
  document.querySelectorAll('[data-wx-layout]').forEach(btn => {
    btn.classList.toggle('active', Number(btn.dataset.wxLayout) === cwLayout);
  });
  const cwLayoutLbl = document.getElementById('clockWeatherLayoutLabel');
  if (cwLayoutLbl) cwLayoutLbl.textContent = `${cwLayout}: ${wxLayoutNames[cwLayout] || 'Balanced Vintage'}`;
  setChk('smartScroll', s.smart_scroll);
  setChk('progressRing', s.progress_ring);
  setChk('artPan', s.art_pan);

  const sleepBtn = document.getElementById('sleepBtn');
  if (sleepBtn) sleepBtn.innerHTML = s.sleeping ? '\\u2600 Wake' : '\\u{1F319} Sleep';

  const transport = document.getElementById('transport');
  if (transport) transport.style.display = s.can_control ? 'flex' : 'none';
  const tpPlay = document.getElementById('tpPlay');
  if (tpPlay) tpPlay.innerHTML = s.is_playing ? '\\u23F8' : '\\u25B6';

  const customCard = document.getElementById('customSlateCard');
  const mainSettings = document.getElementById('mainSettingsCard');
  const advBtn = document.getElementById('advToggleBtn');
  const advCard = document.getElementById('advSettings');
  const colorCard = document.getElementById('colorCard');
  
  if (s.display_mode === 'custom') {
    customCard.style.display = 'block';
    if(mainSettings) mainSettings.style.display = 'none';
    if(advBtn) advBtn.style.display = 'none';
    if(advCard) advCard.style.display = 'none';
    if(colorCard) colorCard.style.display = 'none';
  } else {
    customCard.style.display = 'none';
    if(mainSettings) mainSettings.style.display = 'block';
    if(advBtn) advBtn.style.display = 'block';
    if(colorCard) colorCard.style.display = 'block';
    applyAdvVisibility(advOpen);   // restore whatever the user had chosen
  }

  // Segmented lyrics style (only target style-* buttons so Clock & CD Text keeps its highlight)
  document.querySelectorAll('[id^="style-"]').forEach(el => el.classList.remove('active'));
  const sBtn = document.getElementById('style-' + s.lyrics_style);
  if (sBtn) sBtn.classList.add('active');

  // Sliders
  function setSld(id, lblId, val) {
    const el = document.getElementById(id);
    if(el && document.activeElement !== el) {
      el.value = val;
      const lbl = document.getElementById(lblId);
      if(lbl) lbl.textContent = val;
    }
  }
  setSld('brightness', 'brightnessVal', s.brightness);
  document.querySelectorAll('.preset-btn[data-bright]').forEach(btn => {
    btn.classList.toggle('active', Number(btn.dataset.bright) === Number(s.brightness));
  });
  setChk('nightDimEnabled', s.night_dim_enabled);
  const ndStart = document.getElementById('nightDimStart');
  if (ndStart && document.activeElement !== ndStart && s.night_dim_start) ndStart.value = s.night_dim_start;
  const ndEnd = document.getElementById('nightDimEnd');
  if (ndEnd && document.activeElement !== ndEnd && s.night_dim_end) ndEnd.value = s.night_dim_end;
  setSld('nightDimBrightness', 'nightDimBrightVal', s.night_dim_brightness ?? 20);
  const ndBadge = document.getElementById('nightDimBadge');
  if (ndBadge) ndBadge.textContent = s.night_dim_active ? `active (${s.effective_brightness}%)` : '';
  setSld('spinSpeed', 'spinVal', s.spin_speed);
  setSld('textSpeed', 'textVal', s.text_scroll_speed);
  setSld('scrollFont', 'scrollFontVal', s.scroll_font_size);
  setSld('popFont', 'popFontVal', s.pop_font_size);
  setSld('leadTime', 'leadVal', s.lyrics_lead_ms);
  setSld('cdDuration', 'cdDurVal', Math.round(s.cd_duration));
  setSld('lineWidth', 'lineWidthVal', s.line_width || 1);

  // Colors. Prefer the exact RGB the device reports — a named theme lookup
  // cannot express 'custom' or the art-derived 'auto'.
  const rgb = s.accent_rgb || [];
  const t = (rgb.length === 3)
    ? {r: rgb[0], g: rgb[1], b: rgb[2]}
    : (COLOR_THEMES[s.accent_name] || COLOR_THEMES.spotify);
  document.documentElement.style.setProperty('--accent', `rgb(${t.r},${t.g},${t.b})`);
  document.documentElement.style.setProperty('--accent-dim', `rgba(${t.r},${t.g},${t.b},0.15)`);
  document.documentElement.style.setProperty('--accent-glow', `rgba(${t.r},${t.g},${t.b},0.3)`);
  const autoSw = document.querySelector('.color-swatch[data-theme="auto"]');
  if (autoSw && s.accent_name === 'auto') autoSw.style.background = `rgb(${t.r},${t.g},${t.b})`;
  const contrastSw = document.querySelector('.color-swatch[data-theme="contrast"]');
  const cRgb = s.contrast_accent_rgb || [];
  if (contrastSw && cRgb.length === 3) {
    contrastSw.style.background = `rgb(${cRgb[0]},${cRgb[1]},${cRgb[2]})`;
  }
  // Same readout treatment as auto/contrast: a reloaded page was showing the
  // rainbow placeholder even when a custom colour was the active accent.
  const customSw = document.querySelector('.color-swatch[data-theme="custom"]');
  if (customSw && s.accent_name === 'custom') {
    customSw.style.background = `rgb(${t.r},${t.g},${t.b})`;
  }

  document.querySelectorAll('.color-swatch').forEach(el => {
    const on = el.dataset.theme === s.accent_name;
    el.classList.toggle('active', on);
    // The label lives on the wrapper, not the circle, so it needs the flag too.
    if (el.parentElement) el.parentElement.classList.toggle('active', on);
  });
  
  // Badges
  const instr = document.getElementById('npInstr');
  if (s.is_instrumental) { instr.style.display = 'inline-block'; }
  else { instr.style.display = 'none'; }

  // has_lyrics was being sent and never read. Mark the Lyrics button when
  // there is nothing to show, so picking it is not a silent no-op.
  const lyricsBtn = document.getElementById('mode-lyrics');
  if (lyricsBtn) {
    const none = s.is_playing && !s.has_lyrics && !s.is_instrumental;
    lyricsBtn.textContent = none ? 'Lyrics (none)' : 'Lyrics';
    lyricsBtn.style.opacity = none ? '0.55' : '1';
  }

  // Refetch lyrics when the track changes, otherwise an open drawer keeps
  // showing the previous song's words against the new song's timestamps.
  if (s.art_key !== lastArtKey) {
    lastArtKey = s.art_key;
    if (lyricsOpen) fetchLyricsData();
  }
}

/* ── Progress bar ───────────────────────────────────────────────── */
/* progress_ms is only as fresh as the last Spotify poll, so add its reported
   age plus our own round-trip rather than treating it as current. */
function updateProgress(s) {
  const card = document.getElementById('progressCard');
  if (!card) return;
  if (!s.duration_ms) { card.style.display = 'none'; return; }
  card.style.display = 'block';

  let elapsed = s.progress_ms + (s.progress_age_ms || 0);
  if (s.is_playing) elapsed += (Date.now() - (window.lastStateFetchTime || Date.now()));
  elapsed = Math.max(0, Math.min(s.duration_ms, elapsed));

  document.getElementById('progFill').style.width =
    (elapsed / s.duration_ms * 100).toFixed(2) + '%';
  document.getElementById('progElapsed').textContent = fmtTime(elapsed);
  document.getElementById('progTotal').textContent = fmtTime(s.duration_ms);
}

/* ── Live matrix preview ────────────────────────────────────────── */
/* Reloaded on a timer with a cache-busting query. A 64x64 PNG is 1-3 KB, so
   2 FPS over the LAN is nothing; it pauses when the tab is hidden. */
let previewTimer = null;

function refreshPreview() {
  const img = document.getElementById('matrixPreview');
  const on = document.getElementById('previewOn');
  if (!img || !on || !on.checked || document.hidden || currentState.sleeping) return;
  img.src = '/api/frame.png?t=' + Date.now();
}

function togglePreview() {
  savePanelPreferences({preview_on: document.getElementById('previewOn').checked});
  const on = document.getElementById('previewOn');
  const img = document.getElementById('matrixPreview');
  if (img && on) img.style.display = on.checked ? '' : 'none';
  document.getElementById('previewOff').style.display = on && on.checked ? 'none' : 'block';
  if (on && on.checked) {
    refreshPreview();
  } else if (img) {
    img.removeAttribute('src');
  }
}

/* ── Transport ──────────────────────────────────────────────────── */
async function playback(action) {
  try {
    const res = await apiFetch('/api/playback', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({action: action})
    });
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      showBanner(err.error || 'Playback command failed.', 'warn');
    }
    setTimeout(fetchState, 350);
  } catch(e) {
    showBanner('Playback command did not reach the matrix.', 'warn');
  }
}

function togglePlay() {
  playback(currentState.is_playing ? 'pause' : 'play');
}

async function toggleSleep() {
  const next = !currentState.sleeping;
  try {
    await apiFetch('/api/sleep', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({value: next})
    });
    setTimeout(fetchState, 150);
  } catch(e) {}
}

async function setMode(m) {
  try {
    await apiFetch('/api/mode', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({mode: m})
    });
    setTimeout(fetchState, 100);
  } catch(e) {}
}

async function setSetting(key, value) {
  try {
    await apiFetch('/api/' + key, {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({value: value})
    });
    setTimeout(fetchState, 100);
  } catch(e) {}
}

async function setBrightnessPreset(val) {
  const el = document.getElementById('brightness');
  const lbl = document.getElementById('brightnessVal');
  if (el) el.value = val;
  if (lbl) lbl.textContent = val;
  await setSetting('brightness', val);
}

async function saveClockWeather() {
  const payload = {
    enabled: document.getElementById('clockWeatherEnabled').checked,
    city: document.getElementById('clockWeatherCity').value.trim(),
    unit: document.getElementById('clockWeatherUnit').value
  };
  try {
    await apiFetch('/api/clock-weather', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(payload)
    });
    setTimeout(fetchState, 150);
  } catch(e) {}
}

async function setClockWeatherLayout(layout) {
  try {
    await apiFetch('/api/clock-weather', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ layout })
    });
    fetchState();
  } catch(e) {}
}

async function saveNightDim() {
  const payload = {
    enabled: document.getElementById('nightDimEnabled').checked,
    start: document.getElementById('nightDimStart').value,
    end: document.getElementById('nightDimEnd').value,
    brightness: Number(document.getElementById('nightDimBrightness').value)
  };
  try {
    await apiFetch('/api/night-dim', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(payload)
    });
    setTimeout(fetchState, 100);
  } catch(e) {}
}

async function setAccentColor(name) {
  try {
    await apiFetch('/api/accent-color', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({value: name})
    });
    setTimeout(fetchState, 100);
  } catch(e) {}
}

async function resetAll() {
  if (!confirm('Reset all settings to defaults?')) return;
  try {
    await apiFetch('/api/reset', { method: 'POST' });
    slateEditorDirty = false;
    await loadSlateDraft();
    setTimeout(fetchState, 300);
  } catch(e) {}
}

/* Custom Slate Logic */
const slateInput = document.getElementById('slateUpload');
const slateCanvas = document.getElementById('slateCanvas');
const slateCtx = slateCanvas.getContext('2d', { willReadFrequently: true });
let customImageBase64 = null;
let slateDraftTimer = null;
let slateEditorDirty = false;

async function saveSlateDraft() {
  if (!slateEditorDirty) return true;
  const values = {
    slate_text: document.getElementById('slateText').value,
    slate_color: document.getElementById('slateColor').value,
    image_base64: customImageBase64 || ''
  };
  try {
    await apiFetch('/api/panel-preferences', {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(values)
    });
    // A newer edit made while this save was running must remain dirty.
    if (values.slate_text === document.getElementById('slateText').value
        && values.slate_color === document.getElementById('slateColor').value
        && values.image_base64 === (customImageBase64 || '')) slateEditorDirty = false;
    if (!pendingSaves && !saveError) showSaveStatus(slateEditorDirty ? 'Unsaved editor changes…' : 'Saved on Pi', false);
    return true;
  } catch(e) { return false; /* Keep the draft dirty so Save now can retry. */ }
}

function scheduleSlateSave() {
  slateEditorDirty = true;
  showSaveStatus('Unsaved editor changes…', false);
  clearTimeout(slateDraftTimer);
  slateDraftTimer = setTimeout(saveSlateDraft, 500);
}

async function loadSlateDraft() {
  try {
    const res = await apiFetch('/api/slate-draft');
    const data = await res.json();
    if (slateEditorDirty) return;
    customImageBase64 = data.image_base64 || null;
    slateCtx.clearRect(0, 0, 64, 64);
    if (customImageBase64) {
      const img = new Image();
      img.onload = () => { if (!slateEditorDirty) slateCtx.drawImage(img, 0, 0, 64, 64); };
      img.src = customImageBase64;
    }
  } catch(e) { showSaveStatus('Could not load saved slate. Refresh to retry.', true); }
}

document.getElementById('slateText').addEventListener('input', scheduleSlateSave);
document.getElementById('slateColor').addEventListener('input', scheduleSlateSave);


slateInput.addEventListener('change', function(e) {
  const file = e.target.files[0];
  if (!file) return;
  const reader = new FileReader();
  reader.onload = function(event) {
    customImageBase64 = event.target.result;
    const img = new Image();
    img.onload = function() {
      slateCtx.clearRect(0,0,64,64);
      let w = img.width;
      let h = img.height;
      if (w > h) { h = Math.round(64 * (h/w)); w = 64; } else { w = Math.round(64 * (w/h)); h = 64; }
      slateCtx.drawImage(img, (64-w)/2, (64-h)/2, w, h);
      if (file.type !== 'image/gif') customImageBase64 = slateCanvas.toDataURL('image/png');
      scheduleSlateSave();
    };
    img.src = customImageBase64;
  };
  reader.readAsDataURL(file);
});

function addSlateText() {
  const text = document.getElementById('slateText').value;
  const color = document.getElementById('slateColor').value;
  if (!text) return;
  slateCtx.fillStyle = color;
  slateCtx.font = "10px sans-serif";
  slateCtx.textAlign = "center";
  slateCtx.textBaseline = "middle";
  slateCtx.fillText(text, 32, 32);
  customImageBase64 = slateCanvas.toDataURL("image/png");
  scheduleSlateSave();
}

function clearSlate() {
  slateCtx.clearRect(0, 0, 64, 64);
  customImageBase64 = null;
  slateInput.value = '';
  scheduleSlateSave();
}

async function sendCustomSlate() {
  if (!customImageBase64) return;
  try {
    const res = await apiFetch('/api/custom-media', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ image_base64: customImageBase64 })
    });
    if (res.ok) setMode('custom');
  } catch(e) {}
}

// Live Lyrics
function toggleLiveLyrics() {
  setLiveLyricsOpen(!lyricsOpen);
  savePanelPreferences({lyrics_open: lyricsOpen});
}

function setLiveLyricsOpen(open) {
  if (open === lyricsOpen) return;
  lyricsOpen = open;
  document.getElementById('liveLyricsCard').style.display = lyricsOpen ? 'block' : 'none';
  clearInterval(lyricsInterval);
  if (lyricsOpen) {
    fetchLyricsData();
    lyricsInterval = setInterval(updateLiveLyricsScroll, 500);
  }
}

async function fetchLyricsData() {
  try {
    const res = await fetch('/api/lyrics');
    const data = await res.json();
    lyricsData = data.lyrics;
    renderLyricsHTML();
  } catch(e) {}
}

function renderLyricsHTML() {
  const box = document.getElementById('liveLyricsBox');
  if (!lyricsData || lyricsData.length === 0) {
    box.innerHTML = '<div style="margin-top:80px;font-style:italic;">No synced lyrics available.</div>';
    return;
  }
  let html = '<div style="height:80px;"></div>';
  lyricsData.forEach((line, i) => {
    const text = line[1] ? escapeHtml(line[1]) : '· · ·';
    html += `<div id="line-${i}" style="transition:all 0.3s; padding:4px 0;">${text}</div>`;
  });
  html += '<div style="height:100px;"></div>';
  box.innerHTML = html;
}

function updateLiveLyricsScroll() {
  if (!lyricsData || !currentState.is_playing) return;
  /* progress_ms is only as fresh as the last Spotify poll, so compensating for
     the HTTP round-trip alone left the phone up to 5s behind the matrix.
     progress_age_ms closes that gap; the lead offset keeps both in step. */
  const currentMs = currentState.progress_ms
    + (currentState.progress_age_ms || 0)
    + (Date.now() - window.lastStateFetchTime)
    + (currentState.lyrics_lead_ms || 0);
  let activeIdx = -1;
  for (let i = lyricsData.length - 1; i >= 0; i--) {
    if (currentMs >= lyricsData[i][0]) {
      activeIdx = i;
      break;
    }
  }
  const box = document.getElementById('liveLyricsBox');
  for (let i=0; i<lyricsData.length; i++) {
    const el = document.getElementById('line-'+i);
    if (!el) continue;
    if (i === activeIdx) {
      el.style.color = 'var(--accent)';
      el.style.textShadow = '0 0 12px var(--accent-glow)';
      el.style.fontWeight = '600';
      el.style.fontSize = '16px';
    } else {
      el.style.color = 'var(--text-dim)';
      el.style.textShadow = '';
      el.style.fontWeight = '400';
      el.style.fontSize = '14px';
    }
  }
  if (activeIdx !== -1) {
    const activeEl = document.getElementById('line-'+activeIdx);
    if (activeEl) {
      box.scrollTop = activeEl.offsetTop - box.offsetTop - 80;
    }
  }
}

// Fetch loop
const footerEl = document.getElementById('footerHost');
if (footerEl) footerEl.textContent = 'SpotifyMatrix · ' + window.location.host;
window.lastStateFetchTime = Date.now();
loadSlateDraft();
fetchState();
setInterval(() => {
  window.lastStateFetchTime = Date.now();
  fetchState();
}, 2000);

// Advance the progress bar between state fetches so it moves smoothly rather
// than stepping once every two seconds.
setInterval(() => {
  if (currentState && currentState.is_playing) updateProgress(currentState);
}, 500);

// Live preview, paused while the tab is hidden so a backgrounded phone is not
// pulling frames it cannot show.
previewTimer = setInterval(refreshPreview, 500);
document.addEventListener('visibilitychange', () => {
  if (!document.hidden) { refreshPreview(); fetchState(); }
});
refreshPreview();
</script>
</body>
</html>
"""


# ═══════════════════════════════════════════════════════════════════
#  WEB LOGS PAGE — HTML
# ═══════════════════════════════════════════════════════════════════

LOGS_PAGE_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>SpotifyMatrix Logs</title>
<style>
  /* Self-contained for the same reason as the control panel. */

  * { margin: 0; padding: 0; box-sizing: border-box; }

  body {
    font-family: ui-monospace, SFMono-Regular, 'SF Mono', Menlo, Consolas,
                 'Liberation Mono', monospace;
    background: #0a0a0a;
    color: #a1a1aa;
    min-height: 100vh;
    display: flex;
    flex-direction: column;
  }

  .toolbar {
    display: flex;
    justify-content: space-between;
    align-items: center;
    padding: 12px 16px;
    background: #141414;
    border-bottom: 1px solid #1e1e1e;
    position: sticky;
    top: 0;
    z-index: 10;
  }
  .toolbar a {
    color: #1ed760;
    text-decoration: none;
    font-size: 12px;
    font-weight: 500;
  }
  .toolbar .title {
    font-size: 13px;
    font-weight: 600;
    color: #e4e4e7;
  }
  .toolbar button {
    background: #1e1e1e;
    border: 1px solid #333;
    color: #a1a1aa;
    padding: 6px 12px;
    border-radius: 6px;
    font-family: inherit;
    font-size: 11px;
    cursor: pointer;
  }
  .toolbar button:hover { background: #2a2a2a; color: #e4e4e7; }

  .log-container {
    flex: 1;
    padding: 8px 12px;
    overflow-y: auto;
    font-size: 11px;
    line-height: 1.6;
  }

  .log-line { white-space: pre-wrap; word-break: break-all; }
  .log-line .ts { color: #555; }
  .log-line.info .msg { color: #a1a1aa; }
  .log-line.warn .msg { color: #f59e0b; }
  .log-line.error .msg { color: #ef4444; }
</style>
</head>
<body>
<div class="toolbar">
  <a href="/">&larr; Control Panel</a>
  <span class="title">Logs</span>
  <button onclick="clearLogs()">Clear</button>
</div>
<div class="log-container" id="logContainer"></div>
<script>
const container = document.getElementById('logContainer');
let autoScroll = true;

container.addEventListener('scroll', () => {
  const atBottom = container.scrollHeight - container.scrollTop - container.clientHeight < 40;
  autoScroll = atBottom;
});

async function fetchLogs() {
  try {
    const res = await fetch('/api/logs');
    if (!res.ok) return;
    const logs = await res.json();
    container.innerHTML = logs.map(l =>
      '<div class="log-line ' + l.level + '">' +
      '<span class="ts">[' + l.time + ']</span> ' +
      '<span class="msg">' + escapeHtml(l.msg) + '</span></div>'
    ).join('');
    if (autoScroll) container.scrollTop = container.scrollHeight;
  } catch(e) {}
}

function escapeHtml(s) {
  return s.replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
}

async function clearLogs() {
  try { await fetch('/api/logs/clear', { method: 'POST' }); } catch(e) {}
  container.innerHTML = '';
}

fetchLogs();
setInterval(fetchLogs, 2000);
</script>
</body>
</html>"""


# ═══════════════════════════════════════════════════════════════════
#  WEB CONTROL PANEL — OPTIONAL PIN GATE
# ═══════════════════════════════════════════════════════════════════

PIN_PAGE_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>SpotifyMatrix Unlock</title>
<style>
  * { margin: 0; padding: 0; box-sizing: border-box; }
  body {
    background: #0a0a0a; color: #e4e4e7; min-height: 100vh;
    display: flex; align-items: center; justify-content: center; padding: 20px;
    font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
  }
  .card {
    width: 100%; max-width: 340px; background: #141414; border: 1px solid #27272a;
    border-radius: 16px; padding: 24px; text-align: center;
  }
  h1 { font-size: 20px; margin-bottom: 6px; }
  p { font-size: 13px; color: #a1a1aa; margin-bottom: 16px; }
  input {
    width: 100%; padding: 12px; border-radius: 10px; border: 1px solid #3f3f46;
    background: #09090b; color: #fff; font-size: 16px; text-align: center; margin-bottom: 12px;
  }
  button {
    width: 100%; padding: 12px; border-radius: 10px; border: none;
    background: #00dcdc; color: #041414; font-weight: 700; font-size: 14px; cursor: pointer;
  }
  .err { color: #f87171; font-size: 12px; margin-top: 10px; min-height: 16px; }
</style>
</head>
<body>
<div class="card">
  <h1>SpotifyMatrix</h1>
  <p>Enter PIN to unlock the control panel</p>
  <form onsubmit="unlock(event)">
    <input id="pin" type="password" inputmode="numeric" autocomplete="current-password" placeholder="PIN" autofocus required>
    <button type="submit">Unlock</button>
  </form>
  <div class="err" id="err"></div>
</div>
<script>
async function unlock(e) {
  e.preventDefault();
  const res = await fetch('/api/login', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({pin: document.getElementById('pin').value})
  });
  if (res.ok) {
    try {
      if (window.MatrixAndroid && typeof window.MatrixAndroid.savePin === 'function') {
        window.MatrixAndroid.savePin(document.getElementById('pin').value);
      }
    } catch (err) {}
    location.reload();
  }
  else { document.getElementById('err').textContent = 'Incorrect PIN'; }
}
</script>
</body>
</html>"""


# ═══════════════════════════════════════════════════════════════════
#  WEB CONTROL PANEL — COMPACT WIDGET PAGE & PWA ASSETS
# ═══════════════════════════════════════════════════════════════════

WIDGET_PAGE_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0, user-scalable=no">
<meta name="theme-color" content="#0a0a0a">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<meta name="apple-mobile-web-app-title" content="Matrix">
<link rel="manifest" href="/manifest.json">
<link rel="apple-touch-icon" href="/icon.png">
<link rel="icon" type="image/png" href="/icon.png">
<title>SpotifyMatrix Widget</title>
<style>
  * { margin: 0; padding: 0; box-sizing: border-box; }
  :root { --accent: #00dcdc; --accent-dim: rgba(0,220,220,0.16); --border: rgba(255,255,255,0.1); }
  body {
    background: #09090b; color: #f4f4f5; padding: 14px;
    font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
  }
  .widget {
    position: relative; overflow: hidden;
    max-width: 380px; margin: 0 auto; background: #141418;
    border: 1.5px solid transparent; border-radius: 22px; padding: 16px;
    display: flex; flex-direction: column; gap: 14px;
    box-shadow: 0 14px 40px rgba(0,0,0,0.5);
  }
  .widget::before {
    content: ""; position: absolute; inset: 0;
    background-image: var(--art-url, none);
    background-size: cover; background-position: center;
    filter: blur(24px) saturate(1.4) brightness(0.38);
    transform: scale(1.18); z-index: 0; pointer-events: none;
  }
  .widget::after {
    content: ""; position: absolute; inset: 0;
    background: linear-gradient(135deg, var(--album-wash, rgba(30,215,96,0.12)), rgba(10,10,14,0.72) 55%, var(--contrast-wash, rgba(0,220,220,0.18)));
    z-index: 0; pointer-events: none;
  }
  .widget > * { position: relative; z-index: 1; }
  .top { display: flex; justify-content: space-between; align-items: center; gap: 8px; }
  .top-right { display: flex; align-items: center; gap: 8px; }
  .night-chip {
    background: rgba(255,255,255,0.08); border: 1px solid var(--border); color: #e4e4e7;
    padding: 4px 10px; border-radius: 999px; font-size: 11px; font-weight: 600; cursor: pointer;
  }
  .night-chip.active { background: rgba(129,140,248,0.24); border-color: #818cf8; color: #c7d2fe; }
  .brand { font-size: 13px; font-weight: 700; letter-spacing: 0.3px; }
  .full-link { font-size: 11px; color: #a1a1aa; text-decoration: none; }
  .row-label { font-size: 10px; text-transform: uppercase; letter-spacing: 0.9px; color: #8b8b93; margin-bottom: 6px; display: flex; justify-content: space-between; }
  .grid4 { display: grid; grid-template-columns: repeat(4, 1fr); gap: 6px; }
  .grid5 { display: grid; grid-template-columns: repeat(5, 1fr); gap: 6px; }
  .pill {
    background: rgba(255,255,255,0.06); border: 1px solid var(--border); color: #e4e4e7;
    padding: 9px 4px; border-radius: 10px; font-size: 12px; font-weight: 600; cursor: pointer;
  }
  .pill.active { background: var(--accent-dim); border-color: var(--accent); color: var(--accent); }
  .bright-bar { display: flex; gap: 8px; align-items: center; margin-top: 8px; }
  .bright-bar input { flex: 1; accent-color: var(--accent); }
  .dots { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
  .dot {
    width: 28px; height: 28px; border-radius: 50%; border: 2px solid transparent; cursor: pointer;
  }
  .dot.active { border-color: #fff; transform: scale(1.1); }
  .chip {
    background: rgba(255,255,255,0.06); border: 1px solid var(--border); color: #e4e4e7;
    padding: 6px 10px; border-radius: 999px; font-size: 11px; font-weight: 600; cursor: pointer;
  }
  .chip.active { background: var(--accent-dim); border-color: var(--accent); color: var(--accent); }
</style>
</head>
<body>
<div class="widget" id="wCard">
  <div class="top">
    <span class="brand">SpotifyMatrix</span>
    <div class="top-right">
      <button class="night-chip" id="wNight" onclick="hit('/night-dim?set=toggle')">&#9790; Night</button>
      <a class="full-link" href="/">Full panel &rarr;</a>
    </div>
  </div>
  <div>
    <div class="row-label"><span>Display Mode</span><span id="wEff"></span></div>
    <div class="grid4">
      <button class="pill" data-mode="default" onclick="hit('/mode?set=default')">Original</button>
      <button class="pill" data-mode="cd" onclick="hit('/mode?set=cd')">CD</button>
      <button class="pill" data-mode="lyrics" onclick="hit('/mode?set=lyrics')">Lyrics</button>
      <button class="pill" data-mode="clock" onclick="hit('/mode?set=clock')">Clock</button>
    </div>
  </div>
  <div>
    <div class="row-label"><span>Brightness</span><span id="wBrightVal">65%</span></div>
    <div class="grid5">
      <button class="pill" id="wOff" onclick="hit('/sleep?set=toggle')">Off</button>
      <button class="pill" data-b="20" onclick="hit('/brightness?set=20')">20%</button>
      <button class="pill" data-b="40" onclick="hit('/brightness?set=40')">40%</button>
      <button class="pill" data-b="65" onclick="hit('/brightness?set=65')">65%</button>
      <button class="pill" data-b="90" onclick="hit('/brightness?set=90')">90%</button>
    </div>
    <div class="bright-bar">
      <input type="range" id="wSlider" min="1" max="100" value="65"
             oninput="document.getElementById('wBrightVal').textContent=this.value+'%'"
             onchange="hit('/brightness?set='+this.value)">
    </div>
  </div>
  <div>
    <div class="row-label"><span>Accent Color</span><span id="wAccentName">contrast</span></div>
    <div class="grid4">
      <button class="pill" data-a="contrast" onclick="hit('/accent?set=contrast')">Contrast</button>
      <button class="pill" data-a="auto" onclick="hit('/accent?set=auto')">Album</button>
      <button class="pill" data-a="neon" style="border-color:rgba(180,60,255,0.45)" onclick="hit('/accent?set=neon')">Purple</button>
      <button class="pill" data-a="spotify" style="border-color:rgba(30,215,96,0.45)" onclick="hit('/accent?set=spotify')">Green</button>
    </div>
  </div>
</div>
<script>
async function sync() {
  try {
    const r = await fetch('/api/widget');
    if (!r.ok) return;
    const s = await r.json();
    const [cr,cg,cb] = s.contrast_accent_rgb || s.accent_rgb || [0,220,220];
    const [ar,ag,ab] = s.album_accent_rgb || [30,215,96];
    const [accr,accg,accb] = s.accent_rgb || [cr,cg,cb];
    document.documentElement.style.setProperty('--accent', `rgb(${accr},${accg},${accb})`);
    document.documentElement.style.setProperty('--accent-dim', `rgba(${accr},${accg},${accb},0.20)`);
    document.documentElement.style.setProperty('--contrast-wash', `rgba(${cr},${cg},${cb},0.22)`);
    document.documentElement.style.setProperty('--album-wash', `rgba(${ar},${ag},${ab},0.22)`);
    document.documentElement.style.setProperty('--art-url', s.image_url ? `url("${s.image_url}")` : 'none');
    const card = document.getElementById('wCard');
    if (card) {
      card.style.background = `linear-gradient(#121216, #121216) padding-box, linear-gradient(135deg, rgba(${cr},${cg},${cb},0.85), rgba(${ar},${ag},${ab},0.85)) border-box`;
    }
    const night = document.getElementById('wNight');
    if (night) {
      night.classList.toggle('active', !!s.night_dim_enabled);
      night.innerHTML = (s.night_dim_enabled && s.night_dim_active)
        ? '&#9790; Dim'
        : (s.night_dim_enabled ? '&#9790; Auto' : '&#9790; Off');
    }
    document.querySelectorAll('[data-mode]').forEach(b => b.classList.toggle('active', b.dataset.mode === s.display_mode));
    document.getElementById('wEff').textContent = s.effective_mode || '';
    const off = document.getElementById('wOff');
    off.textContent = s.sleeping ? 'Wake' : 'Off';
    off.classList.toggle('active', !!s.sleeping);
    document.querySelectorAll('[data-b]').forEach(b => b.classList.toggle('active', !s.sleeping && Number(b.dataset.b) === Number(s.brightness)));
    const sl = document.getElementById('wSlider');
    if (document.activeElement !== sl) { sl.value = s.brightness; document.getElementById('wBrightVal').textContent = s.effective_brightness + '%'; }
    document.getElementById('wAccentName').textContent = s.accent_name || '';
    document.querySelectorAll('[data-a]').forEach(b => b.classList.toggle('active', b.dataset.a === s.accent_name));
  } catch(e) {}
}
async function hit(url) { try { await fetch(url); } finally { setTimeout(sync, 80); } }
sync();
setInterval(sync, 3000);
</script>
</body>
</html>"""


@functools.lru_cache(maxsize=1)
def _build_app_icon_png() -> bytes:
    """Crisp 192x192 PNG app icon for PWA Add to Home Screen."""
    size = 192
    img = Image.new("RGB", (size, size), (10, 10, 12))
    draw = ImageDraw.Draw(img)
    draw.ellipse((14, 14, size - 14, size - 14), fill=(18, 22, 26), outline=(0, 220, 220), width=10)
    draw.arc((14, 14, size - 14, size - 14), start=-90, end=140, fill=(30, 215, 96), width=10)
    # Minimal vinyl grooves + center hole
    draw.ellipse((46, 46, size - 46, size - 46), outline=(55, 65, 75), width=3)
    draw.ellipse((74, 74, size - 74, size - 74), fill=(0, 220, 220))
    draw.ellipse((88, 88, size - 88, size - 88), fill=(10, 10, 12))
    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


PWA_MANIFEST_JSON = json.dumps({
    "name": "SpotifyMatrix",
    "short_name": "Matrix",
    "start_url": "/",
    "display": "standalone",
    "background_color": "#0a0a0a",
    "theme_color": "#0a0a0a",
    "icons": [{"src": "/icon.png", "sizes": "192x192", "type": "image/png"}],
})


# ═══════════════════════════════════════════════════════════════════
#  WEB CONTROL PANEL — SERVER
# ═══════════════════════════════════════════════════════════════════

def start_control_server(
    port: int,
    state: SharedPlaybackState,
    lock: threading.Lock,
    display: MatrixDisplay | MockDisplay,
    args: argparse.Namespace,
    spotify: SpotifyClient | None = None,
    weather_wake: threading.Event | None = None,
) -> HTTPServer | None:
    if port <= 0:
        return None

    outer_state = state
    outer_lock = lock
    outer_display = display
    outer_args = args
    outer_spotify = spotify
    web_pin = str(getattr(args, "web_pin", "") or os.environ.get("WEB_PIN", "") or "").strip()
    session_token = (
        hmac.new(web_pin.encode("utf-8"), b"spotifymatrix-pin-session-v1", hashlib.sha256).hexdigest()[:32]
        if web_pin
        else ""
    )

    class ControlPanelHandler(BaseHTTPRequestHandler):
        def _is_authenticated(self) -> bool:
            if not web_pin:
                return True
            hdr_pin = self.headers.get("X-Matrix-Pin", "")
            if hdr_pin and secrets.compare_digest(hdr_pin, web_pin):
                return True
            cookie_hdr = self.headers.get("Cookie", "")
            for part in cookie_hdr.split(";"):
                k, sep, v = part.strip().partition("=")
                if sep and k == "matrix_pin" and secrets.compare_digest(v, session_token):
                    return True
            return False

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)

            if parsed.path in ("/manifest.json", "/icon.png"):
                if parsed.path == "/manifest.json":
                    payload = PWA_MANIFEST_JSON.encode("utf-8")
                    ctype = "application/manifest+json; charset=utf-8"
                else:
                    payload = _build_app_icon_png()
                    ctype = "image/png"
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Cache-Control", "public, max-age=86400")
                self.end_headers()
                self.wfile.write(payload)
                return

            if not self._is_authenticated():
                if parsed.path in ("/", "", "/logs", "/widget"):
                    self._send_html(PIN_PAGE_HTML)
                else:
                    self._send_json({"error": "PIN required"}, 401)
                return

            if parsed.path == "/" or parsed.path == "":
                self._send_html(CONTROL_PANEL_HTML)
            elif parsed.path == "/api/widget-version":
                wdir = Path(__file__).resolve().parent / "android_widget"
                apk_path = wdir / "SpotifyMatrixWidget.apk"
                ver_path = wdir / "version.json"
                if apk_path.is_file() and ver_path.is_file():
                    try:
                        meta = json.loads(ver_path.read_text(encoding="utf-8"))
                        self._send_json({
                            "available": True,
                            "versionCode": int(meta.get("versionCode", 0)),
                            "versionName": str(meta.get("versionName", "")),
                            "apkUrl": "/widget.apk",
                        })
                    except (OSError, ValueError, TypeError):
                        self._send_json({"available": False})
                else:
                    self._send_json({"available": False})
            elif parsed.path == "/widget.apk":
                apk_path = Path(__file__).resolve().parent / "android_widget" / "SpotifyMatrixWidget.apk"
                if not apk_path.is_file():
                    self._send_json({"error": "Android widget APK not available"}, 404)
                    return
                payload = apk_path.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "application/vnd.android.package-archive")
                self.send_header("Content-Disposition", 'attachment; filename="SpotifyMatrixWidget.apk"')
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(payload)
            elif parsed.path == "/widget":
                self._send_html(WIDGET_PAGE_HTML)
            elif parsed.path == "/logs":
                self._send_html(LOGS_PAGE_HTML)
            elif parsed.path == "/api/state":
                self._send_state()
            elif parsed.path == "/api/widget":
                with outer_lock:
                    data = {
                        "display_mode": outer_state.display_mode,
                        "effective_mode": outer_state.effective_mode,
                        "brightness": outer_state.brightness,
                        "effective_brightness": effective_target_brightness(outer_state),
                        "night_dim_enabled": outer_state.night_dim_enabled,
                        "night_dim_brightness": outer_state.night_dim_brightness,
                        "night_dim_active": (
                            outer_state.night_dim_enabled
                            and is_in_time_window(
                                datetime.datetime.now().hour * 60 + datetime.datetime.now().minute,
                                outer_state.night_dim_start,
                                outer_state.night_dim_end,
                            )
                        ),
                        "sleeping": outer_state.sleeping,
                        "is_playing": outer_state.is_playing,
                        "lyrics_style": outer_state.lyrics_style,
                        "clock_weather_enabled": outer_state.clock_weather_enabled,
                        "weather_temp": outer_state.weather_temp,
                        "clock_weather_unit": outer_state.clock_weather_unit,
                        "accent_name": outer_state.accent_name,
                        "accent_rgb": list(outer_state.accent_color),
                        "contrast_accent_rgb": list(outer_state.contrast_accent_color),
                        "album_accent_rgb": list(outer_state.album_accent_color),
                        "image_url": outer_state.image_url,
                        "title": outer_state.title,
                        "artist": outer_state.artist,
                    }
                self._send_json(data)
            elif parsed.path == "/brightness":
                params = urllib.parse.parse_qs(parsed.query)
                if "step" in params:
                    try:
                        delta_b = int(params["step"][0])
                    except (TypeError, ValueError):
                        self._send_json({"error": "step must be an integer"}, 400)
                        return
                    with outer_lock:
                        new_b = max(1, min(100, outer_state.brightness + delta_b))
                        outer_state.brightness = new_b
                    log(f"Brightness stepped to {new_b}")
                    self._send_json({"ok": True, "brightness": new_b})
                elif "set" in params:
                    try:
                        raw_b = int(params["set"][0])
                    except (TypeError, ValueError):
                        self._send_json({"error": "set must be an integer 1-100"}, 400)
                        return
                    new_b = max(1, min(100, raw_b))
                    with outer_lock:
                        outer_state.brightness = new_b
                    log(f"Brightness set to {new_b} via URL")
                    self._send_json({"ok": True, "brightness": new_b})
                else:
                    self._send_json({"error": "Use ?set=<1-100> or ?step=<delta>"}, 400)
            elif parsed.path == "/sleep":
                params = urllib.parse.parse_qs(parsed.query)
                val_s = params.get("set", [""])[0].strip().lower()
                with outer_lock:
                    if val_s == "toggle":
                        outer_state.sleeping = not outer_state.sleeping
                    elif val_s in ("on", "true", "1"):
                        outer_state.sleeping = True
                    elif val_s in ("off", "false", "0"):
                        outer_state.sleeping = False
                    else:
                        self._send_json({"error": "Use ?set=on|off|toggle"}, 400)
                        return
                    sleeping_now = outer_state.sleeping
                log(f"Sleep set to {sleeping_now} via URL")
                self._send_json({"ok": True, "sleeping": sleeping_now})
            elif parsed.path == "/night-dim":
                params = urllib.parse.parse_qs(parsed.query)
                val_n = params.get("set", [""])[0].strip().lower()
                with outer_lock:
                    if val_n == "toggle":
                        outer_state.night_dim_enabled = not outer_state.night_dim_enabled
                    elif val_n in ("on", "true", "1"):
                        outer_state.night_dim_enabled = True
                    elif val_n in ("off", "false", "0"):
                        outer_state.night_dim_enabled = False
                    else:
                        self._send_json({"error": "Use ?set=on|off|toggle"}, 400)
                        return
                    enabled_now = outer_state.night_dim_enabled
                    active_now = enabled_now and is_in_time_window(
                        datetime.datetime.now().hour * 60 + datetime.datetime.now().minute,
                        outer_state.night_dim_start,
                        outer_state.night_dim_end,
                    )
                    eff = effective_target_brightness(outer_state)
                    sleeping_now = outer_state.sleeping
                if not sleeping_now:
                    try:
                        outer_display.set_brightness(eff)
                    except Exception:
                        pass
                log(f"Night dim set to {enabled_now} via URL (active={active_now}, eff={eff}%)")
                self._send_json({
                    "ok": True,
                    "enabled": enabled_now,
                    "night_dim_active": active_now,
                    "effective_brightness": eff,
                })
            elif parsed.path == "/lyrics-style":
                params = urllib.parse.parse_qs(parsed.query)
                val_ls = params.get("set", [""])[0].strip().lower()
                if val_ls not in ("karaoke", "scroll", "pop"):
                    self._send_json({"error": "Use ?set=karaoke|scroll|pop"}, 400)
                    return
                with outer_lock:
                    outer_state.lyrics_style = val_ls
                log(f"Lyrics style set to '{val_ls}' via URL")
                self._send_json({"ok": True, "lyrics_style": val_ls})
            elif parsed.path == "/clock-weather-toggle":
                params = urllib.parse.parse_qs(parsed.query)
                val_cw = params.get("set", [""])[0].strip().lower()
                with outer_lock:
                    if val_cw == "toggle":
                        outer_state.clock_weather_enabled = not outer_state.clock_weather_enabled
                    elif val_cw in ("on", "true", "1"):
                        outer_state.clock_weather_enabled = True
                    elif val_cw in ("off", "false", "0"):
                        outer_state.clock_weather_enabled = False
                    else:
                        self._send_json({"error": "Use ?set=on|off|toggle"}, 400)
                        return
                    enabled_now = outer_state.clock_weather_enabled
                    if not enabled_now:
                        outer_state.weather_temp = None
                        outer_state.weather_code = None
                        outer_state.weather_is_day = True
                if weather_wake is not None and enabled_now:
                    weather_wake.set()
                log(f"Clock weather toggled to {enabled_now} via URL")
                self._send_json({"ok": True, "enabled": enabled_now})
            elif parsed.path == "/accent":
                params = urllib.parse.parse_qs(parsed.query)
                val = params.get("set", [""])[0].strip().lower()
                with outer_lock:
                    if val == "contrast":
                        outer_state.accent_name = "contrast"
                        active_img = (
                            outer_state.custom_slate_frames[0]
                            if outer_state.display_mode == "custom" and outer_state.custom_slate_frames
                            else outer_state.image
                        )
                        active_key = None if outer_state.display_mode == "custom" else outer_state.art_key
                        if active_img is not None:
                            _apply_media_accent(outer_state, active_img, active_key)
                        else:
                            outer_state.accent_color = outer_state.contrast_accent_color
                    elif val == "auto":
                        outer_state.accent_name = "auto"
                        active_img = (
                            outer_state.custom_slate_frames[0]
                            if outer_state.display_mode == "custom" and outer_state.custom_slate_frames
                            else outer_state.image
                        )
                        active_key = None if outer_state.display_mode == "custom" else outer_state.art_key
                        if active_img is not None:
                            _apply_media_accent(outer_state, active_img, active_key)
                    elif val in COLOR_THEMES:
                        outer_state.accent_name = val
                        outer_state.accent_color = COLOR_THEMES[val]
                    else:
                        valid = ", ".join([*COLOR_THEMES, "auto", "contrast"])
                        self._send_json({"error": f"Invalid accent. Use: {valid}"}, 400)
                        return
                log(f"Accent set to '{val}' via URL")
                self._send_json({"ok": True, "accent_name": val})
            elif parsed.path == "/api/slate-draft":
                with outer_lock:
                    data = {"image_base64": outer_state.slate_draft_media}
                self._send_json(data)
            elif parsed.path == "/api/logs":
                self._send_json(_log_buffer.get_all())
            elif parsed.path == "/api/frame.png":
                self._send_frame_png()
            elif parsed.path == "/api/lyrics":
                with outer_lock:
                    data = {
                        "lyrics": outer_state.lyrics,
                        "progress_ms": outer_state.progress_ms,
                        "duration_ms": outer_state.duration_ms,
                        "is_playing": outer_state.is_playing,
                        "is_instrumental": outer_state.is_instrumental,
                        "server_time": time.time(),
                        "lyrics_lead_ms": outer_state.lyrics_lead_ms,
                    }
                self._send_json(data)
            elif parsed.path == "/mode":
                params = urllib.parse.parse_qs(parsed.query)
                mode = params.get("set", [""])[0]
                # Same vocabulary as POST /api/mode — these used to disagree,
                # so a mode you could set from the panel 400'd from a URL.
                if mode in DISPLAY_MODES:
                    with outer_lock:
                        outer_state.display_mode = mode
                        outer_state.sleeping = False
                        if mode == "custom" and outer_state.custom_slate_frames:
                            _apply_media_accent(outer_state, outer_state.custom_slate_frames[0], None)
                        elif mode != "custom" and outer_state.image is not None:
                            _apply_media_accent(outer_state, outer_state.image, outer_state.art_key)
                    log(f"Mode changed to '{mode}' via URL")
                    self._send_json({"ok": True, "mode": mode})
                else:
                    self._send_json(
                        {"error": f"Invalid mode. Use: {', '.join(DISPLAY_MODES)}"}, 400
                    )
            else:
                self.send_response(404)
                self.end_headers()
                self.wfile.write(b"Not Found")

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            self._body_too_large = False
            body = self._read_body()

            if self._body_too_large:
                self._send_json({"error": "Request body too large"}, 413)
                return

            if parsed.path == "/api/login":
                if not web_pin:
                    self._send_json({"ok": True})
                    return
                candidate = str(body.get("pin", ""))
                if secrets.compare_digest(candidate, web_pin):
                    payload = json.dumps({"ok": True}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.send_header("Cache-Control", "no-store")
                    self.send_header(
                        "Set-Cookie",
                        f"matrix_pin={session_token}; Max-Age=2592000; Path=/; HttpOnly; SameSite=Lax",
                    )
                    self.end_headers()
                    self.wfile.write(payload)
                else:
                    self._send_json({"error": "Invalid PIN"}, 401)
                return

            if not self._is_authenticated():
                self._send_json({"error": "PIN required"}, 401)
                return

            if parsed.path == "/api/mode":
                mode = body.get("mode", "")
                if mode in DISPLAY_MODES:
                    with outer_lock:
                        outer_state.display_mode = mode
                        # Picking a mode is an explicit "show me something",
                        # so it also wakes a sleeping panel.
                        outer_state.sleeping = False
                        if mode == "custom" and outer_state.custom_slate_frames:
                            _apply_media_accent(outer_state, outer_state.custom_slate_frames[0], None)
                        elif mode != "custom" and outer_state.image is not None:
                            _apply_media_accent(outer_state, outer_state.image, outer_state.art_key)
                    log(f"Mode changed to '{mode}' via web panel")
                    self._send_json({"ok": True, "mode": mode})
                else:
                    self._send_json(
                        {"error": f"Invalid mode. Use: {', '.join(DISPLAY_MODES)}"}, 400
                    )

            elif parsed.path == "/api/brightness":
                val = self._num(body, outer_state._default_brightness, 1, 100)
                if val is None:
                    self._send_json({"error": "brightness must be a number 1-100"}, 400)
                    return
                with outer_lock:
                    outer_state.brightness = val
                # Brightness is applied by the render loop so it can ease; setting
                # it here too would defeat the ramp.
                log(f"Brightness set to {val}")
                self._send_json({"ok": True, "brightness": val})

            elif parsed.path == "/api/night-dim":
                updates: dict[str, Any] = {}
                if "enabled" in body:
                    if not isinstance(body["enabled"], bool):
                        self._send_json({"error": "enabled must be true or false"}, 400)
                        return
                    updates["night_dim_enabled"] = body["enabled"]
                for body_key, field_name in (("start", "night_dim_start"), ("end", "night_dim_end")):
                    if body_key in body:
                        raw = body[body_key]
                        if _parse_hhmm(raw) is None:
                            self._send_json({"error": f"{body_key} must be HH:MM (24-hour)"}, 400)
                            return
                        updates[field_name] = raw.strip()
                if "brightness" in body:
                    val = self._num(body, 20, 1, 100, int, "brightness")
                    if val is None:
                        self._send_json({"error": "brightness must be a number 1-100"}, 400)
                        return
                    updates["night_dim_brightness"] = val
                with outer_lock:
                    for k, v in updates.items():
                        setattr(outer_state, k, v)
                    resp = {
                        "ok": True,
                        "enabled": outer_state.night_dim_enabled,
                        "start": outer_state.night_dim_start,
                        "end": outer_state.night_dim_end,
                        "brightness": outer_state.night_dim_brightness,
                    }
                log(
                    f"Night dim: enabled={resp['enabled']} "
                    f"{resp['start']}-{resp['end']} brightness={resp['brightness']}"
                )
                self._send_json(resp)

            elif parsed.path == "/api/spin-speed":
                val = self._num(body, outer_state._default_spin_speed, 1.0, 120.0, float)
                if val is None:
                    self._send_json({"error": "spin-speed must be a number 1-120"}, 400)
                    return
                with outer_lock:
                    outer_state.spin_speed = val
                self._send_json({"ok": True, "spin_speed": val})

            elif parsed.path == "/api/text-speed":
                val = self._num(body, outer_state._default_text_scroll_speed, 1.0, 100.0, float)
                if val is None:
                    self._send_json({"error": "text-speed must be a number 1-100"}, 400)
                    return
                with outer_lock:
                    outer_state.text_scroll_speed = val
                self._send_json({"ok": True, "text_scroll_speed": val})

            elif parsed.path == "/api/lyrics-style":
                style = body.get("value", "scroll")
                if style in ("scroll", "pop", "karaoke"):
                    with outer_lock:
                        outer_state.lyrics_style = style
                    self._send_json({"ok": True, "lyrics_style": style})
                else:
                    self._send_json({"error": "Invalid style"}, 400)

            elif parsed.path == "/api/smart-scroll":
                val = bool(body.get("value", True))
                with outer_lock:
                    outer_state.smart_scroll = val
                self._send_json({"ok": True, "smart_scroll": val})

            elif parsed.path == "/api/idle-mode":
                val = body.get("value", "clock")
                if val in IDLE_MODES:
                    with outer_lock:
                        outer_state.idle_mode = val
                    log(f"Idle screen set to '{val}'")
                    self._send_json({"ok": True, "idle_mode": val})
                else:
                    self._send_json(
                        {"error": f"Invalid idle mode. Use: {', '.join(IDLE_MODES)}"}, 400
                    )

            elif parsed.path == "/api/clock-weather":
                updates: dict[str, Any] = {}
                if "enabled" in body:
                    if not isinstance(body["enabled"], bool):
                        self._send_json({"error": "enabled must be true or false"}, 400)
                        return
                    updates["clock_weather_enabled"] = body["enabled"]
                if "city" in body:
                    city = body["city"]
                    if not isinstance(city, str) or len(city) > 80:
                        self._send_json({"error": "city must be text (max 80 chars)"}, 400)
                        return
                    updates["clock_weather_city"] = city.strip()
                if "unit" in body:
                    unit = str(body["unit"]).upper()
                    if unit not in ("F", "C"):
                        self._send_json({"error": "unit must be F or C"}, 400)
                        return
                    updates["clock_weather_unit"] = unit
                if "layout" in body:
                    layout = body["layout"]
                    if not isinstance(layout, int) or isinstance(layout, bool) or not (1 <= layout <= 7):
                        self._send_json({"error": "layout must be an integer 1..7"}, 400)
                        return
                    updates["clock_weather_layout"] = layout
                with outer_lock:
                    source_changed = (
                        ("clock_weather_enabled" in updates and updates["clock_weather_enabled"] != outer_state.clock_weather_enabled)
                        or ("clock_weather_city" in updates and updates["clock_weather_city"] != outer_state.clock_weather_city)
                        or ("clock_weather_unit" in updates and updates["clock_weather_unit"] != outer_state.clock_weather_unit)
                    )
                    clear_cache = (
                        ("clock_weather_city" in updates and updates["clock_weather_city"] != outer_state.clock_weather_city)
                        or ("clock_weather_unit" in updates and updates["clock_weather_unit"] != outer_state.clock_weather_unit)
                    )
                    for k, v in updates.items():
                        setattr(outer_state, k, v)
                    if clear_cache or not outer_state.clock_weather_enabled:
                        outer_state.weather_temp = None
                        outer_state.weather_code = None
                        outer_state.weather_is_day = True
                    resp = {
                        "ok": True,
                        "enabled": outer_state.clock_weather_enabled,
                        "city": outer_state.clock_weather_city,
                        "unit": outer_state.clock_weather_unit,
                        "layout": outer_state.clock_weather_layout,
                    }
                if weather_wake is not None and source_changed:
                    weather_wake.set()
                log(
                    f"Clock weather: enabled={resp['enabled']} city={resp['city']!r} "
                    f"unit={resp['unit']} layout={resp['layout']}"
                )
                self._send_json(resp)

            elif parsed.path == "/api/clock-text-style":
                raw = body.get("value")
                if isinstance(raw, bool):
                    val = raw
                elif isinstance(raw, str) and raw.strip().lower() in ("original", "crisp"):
                    val = raw.strip().lower() == "crisp"
                else:
                    self._send_json({"error": "value must be 'original' or 'crisp'"}, 400)
                    return
                with outer_lock:
                    outer_state.crisp_clock_text = val
                style = "crisp" if val else "original"
                log(f"Clock & CD text style set to '{style}'")
                self._send_json({"ok": True, "crisp_clock_text": val, "style": style})

            elif parsed.path == "/api/cd-duration":
                val = self._num(body, 10.0, 2.0, 120.0, float)
                if val is None:
                    self._send_json({"error": "cd-duration must be a number 2-120"}, 400)
                    return
                with outer_lock:
                    outer_state.cd_duration = val
                self._send_json({"ok": True, "cd_duration": val})

            elif parsed.path == "/api/progress-ring":
                val = bool(body.get("value", True))
                with outer_lock:
                    outer_state.progress_ring = val
                self._send_json({"ok": True, "progress_ring": val})

            elif parsed.path == "/api/art-pan":
                val = bool(body.get("value", True))
                with outer_lock:
                    outer_state.art_pan = val
                self._send_json({"ok": True, "art_pan": val})

            elif parsed.path in ("/api/line-width", "/api/border-width"):
                val = self._num(body, 1, 1, 5, int, "value")
                if val is None:
                    self._send_json({"error": "line-width must be an integer 1-5"}, 400)
                    return
                with outer_lock:
                    outer_state.line_width = val
                log(f"Line width set to {val}px")
                self._send_json({"ok": True, "line_width": val})

            elif parsed.path == "/api/sleep":
                val = bool(body.get("value", False))
                with outer_lock:
                    outer_state.sleeping = val
                self._send_json({"ok": True, "sleeping": val})

            elif parsed.path == "/api/save-settings":
                self._send_json({"ok": True})

            elif parsed.path == "/api/panel-preferences":
                try:
                    preferences = validate_panel_preferences(body)
                    media = None
                    if "image_base64" in body:
                        media = prepare_slate_media(body["image_base64"])[0] if body["image_base64"] else ""
                except (ValueError, OSError, OverflowError, Image.DecompressionBombError) as exc:
                    self._send_json({"error": str(exc)}, 400)
                    return
                with outer_lock:
                    outer_state.panel_preferences.update(preferences)
                    if media is not None:
                        outer_state.slate_draft_media = media
                self._send_json({"ok": True})

            elif parsed.path == "/api/scroll-font-size":
                val = self._num(body, outer_state._default_scroll_font_size, 6, 14)
                if val is None:
                    self._send_json({"error": "font size must be a number 6-14"}, 400)
                    return
                with outer_lock:
                    outer_state.scroll_font_size = val
                self._send_json({"ok": True, "scroll_font_size": val})

            elif parsed.path == "/api/pop-font-size":
                val = self._num(body, outer_state._default_pop_font_size, 6, 14)
                if val is None:
                    self._send_json({"error": "font size must be a number 6-14"}, 400)
                    return
                with outer_lock:
                    outer_state.pop_font_size = val
                self._send_json({"ok": True, "pop_font_size": val})

            elif parsed.path == "/api/reset":
                with outer_lock:
                    outer_state.display_mode = "default"
                    outer_state.lyrics_style = outer_state._default_lyrics_style
                    outer_state.smart_scroll = True
                    outer_state.scroll_font_size = outer_state._default_scroll_font_size
                    outer_state.pop_font_size = outer_state._default_pop_font_size
                    outer_state.brightness = outer_state._default_brightness
                    outer_state.night_dim_enabled = False
                    outer_state.night_dim_start = "22:00"
                    outer_state.night_dim_end = "07:00"
                    outer_state.night_dim_brightness = 20
                    outer_state.spin_speed = outer_state._default_spin_speed
                    outer_state.text_scroll_speed = outer_state._default_text_scroll_speed
                    outer_state.accent_name = "contrast"
                    if outer_state.image is not None:
                        outer_state.contrast_accent_color = extract_contrast_accent_color(
                            outer_state.image, outer_state.art_key
                        )
                    else:
                        outer_state.contrast_accent_color = (0, 220, 220)
                    outer_state.accent_color = outer_state.contrast_accent_color
                    outer_state.line_width = outer_state._default_line_width
                    outer_state.lyrics_lead_ms = 180
                    outer_state.idle_mode = "clock"
                    outer_state.clock_weather_enabled = False
                    outer_state.clock_weather_city = ""
                    outer_state.clock_weather_unit = "F"
                    outer_state.clock_weather_layout = 3
                    outer_state.crisp_clock_text = False
                    outer_state.weather_temp = None
                    outer_state.weather_code = None
                    outer_state.weather_is_day = True
                    outer_state.cd_duration = 10.0
                    outer_state.progress_ring = True
                    outer_state.art_pan = False
                    outer_state.sleeping = False
                    defaults = SharedPlaybackState()
                    outer_state.panel_preferences = defaults.panel_preferences
                    outer_state.custom_slate_media = ""
                    outer_state.slate_draft_media = ""
                    outer_state.custom_slate_frames = []
                    outer_state.custom_slate_frame_delay = 0.1
                try:
                    outer_display.set_brightness(outer_state._default_brightness)
                except Exception:
                    pass
                log("Settings reset to defaults")
                self._send_json({"ok": True})

            elif parsed.path == "/api/accent-color":
                val = body.get("value", "spotify")
                if val == "custom":
                    r = self._num(body, 255, 0, 255, int, "r")
                    g = self._num(body, 255, 0, 255, int, "g")
                    b = self._num(body, 255, 0, 255, int, "b")
                    if r is None or g is None or b is None:
                        self._send_json({"error": "r/g/b must be numbers 0-255"}, 400)
                        return
                    with outer_lock:
                        outer_state.accent_name = "custom"
                        outer_state.accent_color = (r, g, b)
                    log(f"Accent color set to custom ({r},{g},{b})")
                    self._send_json({"ok": True, "accent_name": "custom"})
                elif val == "auto":
                    # Follow the active media (Custom Slate or album art).
                    with outer_lock:
                        outer_state.accent_name = "auto"
                        active_img = (
                            outer_state.custom_slate_frames[0]
                            if outer_state.display_mode == "custom" and outer_state.custom_slate_frames
                            else outer_state.image
                        )
                        active_key = None if outer_state.display_mode == "custom" else outer_state.art_key
                        if active_img is not None:
                            outer_state.accent_color = extract_accent_color(active_img, active_key)
                    log("Accent color following active media")
                    self._send_json({"ok": True, "accent_name": "auto"})
                elif val == "contrast":
                    # Contrast against the active media (Custom Slate or album art).
                    with outer_lock:
                        outer_state.accent_name = "contrast"
                        active_img = (
                            outer_state.custom_slate_frames[0]
                            if outer_state.display_mode == "custom" and outer_state.custom_slate_frames
                            else outer_state.image
                        )
                        active_key = None if outer_state.display_mode == "custom" else outer_state.art_key
                        if active_img is not None:
                            outer_state.contrast_accent_color = extract_contrast_accent_color(
                                active_img, active_key
                            )
                        outer_state.accent_color = outer_state.contrast_accent_color
                    log("Accent color set to contrast against active media")
                    self._send_json({"ok": True, "accent_name": "contrast"})
                elif val in COLOR_THEMES:
                    with outer_lock:
                        outer_state.accent_name = val
                        outer_state.accent_color = COLOR_THEMES[val]
                    self._send_json({"ok": True, "accent_name": val})
                else:
                    self._send_json({"error": "Invalid theme"}, 400)

            elif parsed.path == "/api/lyrics-lead":
                val = self._num(body, 180, 0, 500)
                if val is None:
                    self._send_json({"error": "lyrics-lead must be a number 0-500"}, 400)
                    return
                with outer_lock:
                    outer_state.lyrics_lead_ms = val
                self._send_json({"ok": True, "lyrics_lead_ms": val})

            elif parsed.path == "/api/playback":
                if outer_spotify is None or not outer_args.enable_playback_control:
                    self._send_json({"error": "Playback control is disabled"}, 403)
                    return
                action = body.get("action", "")
                try:
                    ok, message = outer_spotify.playback_command(action)
                except Exception as exc:
                    ok, message = False, str(exc)
                if ok:
                    log(f"Playback: {message}")
                    self._send_json({"ok": True, "action": action})
                else:
                    log(f"Playback: {message}", "warn")
                    self._send_json({"error": message}, 400)

            elif parsed.path == "/api/logs/clear":
                _log_buffer.clear()
                self._send_json({"ok": True})

            elif parsed.path == "/api/custom-media":
                try:
                    media, frames, delay = prepare_slate_media(body.get("image_base64", ""))
                    with outer_lock:
                        outer_state.custom_slate_media = media
                        outer_state.custom_slate_frames = frames
                        outer_state.custom_slate_frame_delay = delay
                        outer_state.display_mode = "custom"
                        outer_state.sleeping = False
                        if frames:
                            _apply_media_accent(outer_state, frames[0], None)
                    self._send_json({"ok": True})
                except (ValueError, OSError, OverflowError, Image.DecompressionBombError) as exc:
                    self._send_json({"error": str(exc)}, 400)
            else:
                self.send_response(404)
                self.end_headers()
                self.wfile.write(b"Not Found")
                return

        def _read_body(self) -> dict:
            """Read and parse a JSON request body, refusing oversized payloads.

            Reading Content-Length bytes unconditionally lets anything on the LAN
            exhaust the Pi's memory with a single POST.
            """
            try:
                length = int(self.headers.get("Content-Length", 0))
            except (TypeError, ValueError):
                return {}
            if length <= 0:
                return {}
            if length > MAX_REQUEST_BYTES:
                # Drain in fixed-size chunks before answering. Replying without
                # consuming the body resets the connection mid-send, so the
                # client never gets to read the 413 — it just sees a dropped
                # socket. Discarding as we go keeps memory flat regardless of
                # how much was announced.
                self._body_too_large = True
                remaining = min(length, MAX_DRAIN_BYTES)
                while remaining > 0:
                    chunk = self.rfile.read(min(65536, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)
                return {}
            try:
                raw = self.rfile.read(length)
                parsed = json.loads(raw.decode("utf-8"))
            except Exception:
                return {}
            return parsed if isinstance(parsed, dict) else {}

        def _num(
            self,
            body: dict,
            default: float,
            lo: float,
            hi: float,
            cast: Any = int,
            key: str = "value",
        ) -> Any:
            """Coerce and clamp a numeric field, or None if it is not a number.

            Without this, a non-numeric value raises inside the handler and the
            client just sees a dropped connection.
            """
            raw = body.get(key, default)
            # OverflowError is not a ValueError: JSON parses 1e400 as float
            # inf, and int(inf) raises OverflowError, which escaped this
            # handler mid-response and dropped the client's connection.
            try:
                value = cast(raw)
            except (TypeError, ValueError, OverflowError):
                return None
            if value != value or value in (float("inf"), float("-inf")):
                return None
            return max(lo, min(hi, value))

        def _send_html(self, html: str) -> None:
            payload = html.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(payload)

        def _send_json(self, data: Any, status: int = 200) -> None:
            path = urllib.parse.urlparse(self.path).path
            if status == 200 and isinstance(data, dict) and data.get("ok") and (
                path in PERSISTING_ENDPOINTS or path == "/mode"
            ):
                if getattr(outer_args, "no_settings", False):
                    data = {**data, "saved": False}
                elif save_settings(outer_args.settings, outer_state, outer_lock):
                    data = {**data, "saved": True}
                else:
                    status = 503
                    data = {"error": "Changes applied but could not be saved on the Pi. Retry Save now.", "saved": False}
            payload = json.dumps(data).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(payload)

        def _send_frame_png(self) -> None:
            """Serve the last frame the matrix was given, as a PNG.

            Lets the panel show exactly what the LEDs show, which makes every
            other setting tunable without standing over the device. Read
            without the lock on purpose: the attribute holds an immutable
            finished frame and rebinding it is atomic, so a reader gets either
            the previous frame or the next one — never a half-drawn image.
            """
            frame = outer_state.last_frame
            if frame is None:
                self._send_json({"error": "no frame rendered yet"}, 404)
                return
            buffer = BytesIO()
            frame.save(buffer, format="PNG", optimize=False, compress_level=1)
            payload = buffer.getvalue()
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(payload)

        def _send_state(self) -> None:
            with outer_lock:
                # progress_ms is only as fresh as the last Spotify poll (up to
                # 5s while playing, 30s when idle). Send its age so the client
                # can extrapolate properly instead of assuming it is current.
                fetch_time = outer_state.fetch_time
                progress_age_ms = (
                    int((time.monotonic() - fetch_time) * 1000) if fetch_time > 0 else 0
                )
                data = {
                    "art_key": outer_state.art_key,
                    "is_instrumental": outer_state.is_instrumental,
                    "progress_age_ms": progress_age_ms,
                    "display_mode": outer_state.display_mode,
                    "effective_mode": outer_state.effective_mode,
                    "brightness": outer_state.brightness,
                    "night_dim_enabled": outer_state.night_dim_enabled,
                    "night_dim_start": outer_state.night_dim_start,
                    "night_dim_end": outer_state.night_dim_end,
                    "night_dim_brightness": outer_state.night_dim_brightness,
                    "night_dim_active": (
                        outer_state.night_dim_enabled
                        and is_in_time_window(
                            datetime.datetime.now().hour * 60 + datetime.datetime.now().minute,
                            outer_state.night_dim_start,
                            outer_state.night_dim_end,
                        )
                    ),
                    "effective_brightness": effective_target_brightness(outer_state),
                    "spin_speed": outer_state.spin_speed,
                    "text_scroll_speed": outer_state.text_scroll_speed,
                    "title": outer_state.title,
                    "artist": outer_state.artist,
                    "album_name": outer_state.album_name,
                    "is_playing": outer_state.is_playing,
                    "is_connected": outer_state.is_connected,
                    "image_url": outer_state.image_url,
                    "lyrics_style": outer_state.lyrics_style,
                    "smart_scroll": outer_state.smart_scroll,
                    "scroll_font_size": outer_state.scroll_font_size,
                    "pop_font_size": outer_state.pop_font_size,
                    "has_lyrics": outer_state.lyrics is not None and len(outer_state.lyrics or []) > 0,
                    "progress_ms": outer_state.progress_ms,
                    "duration_ms": outer_state.duration_ms,
                    "accent_name": outer_state.accent_name,
                    "accent_rgb": list(outer_state.accent_color),
                    "contrast_accent_rgb": list(outer_state.contrast_accent_color),
                    "lyrics_lead_ms": outer_state.lyrics_lead_ms,
                    "idle_mode": outer_state.idle_mode,
                    "clock_weather_enabled": outer_state.clock_weather_enabled,
                    "clock_weather_city": outer_state.clock_weather_city,
                    "clock_weather_unit": outer_state.clock_weather_unit,
                    "clock_weather_layout": outer_state.clock_weather_layout,
                    "crisp_clock_text": outer_state.crisp_clock_text,
                    "weather_temp": outer_state.weather_temp,
                    "weather_code": outer_state.weather_code,
                    "weather_is_day": outer_state.weather_is_day,
                    "weather_city_resolved": outer_state.weather_city_resolved,
                    "cd_duration": outer_state.cd_duration,
                    "progress_ring": outer_state.progress_ring,
                    "art_pan": outer_state.art_pan,
                    "line_width": outer_state.line_width,
                    "sleeping": outer_state.sleeping,
                    "panel_preferences": dict(outer_state.panel_preferences),
                    "status_message": outer_state.status_message,
                    "status_detail": outer_state.status_detail,
                    "queue_next": outer_state.queue_next,
                    "can_control": outer_args.enable_playback_control,
                }
            self._send_json(data)

        def log_message(self, format: str, *args: Any) -> None:
            return

    try:
        # Threaded: the single-threaded HTTPServer serialized every request, so a
        # slate upload or a stalled phone would block the whole panel.
        server = ThreadingHTTPServer(("0.0.0.0", port), ControlPanelHandler)
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        log(f"Web Control Panel: http://0.0.0.0:{port}/")
        return server
    except OSError as exc:
        log(f"Web Control Panel: Failed to start on port {port}: {exc}", "error")
        return None


# ═══════════════════════════════════════════════════════════════════
#  SPOTIFY POLLING THREAD
# ═══════════════════════════════════════════════════════════════════

def _classify_poll_failure(exc: Exception) -> tuple[str, str]:
    """Turn a poll exception into (headline, detail) for the status screen.

    The detail string doubles as a tag: anything containing "auth" is treated
    as permanent and shown immediately rather than after repeated failures.
    """
    text = str(exc).lower()

    if isinstance(exc, HTTPError) and exc.code in (401, 403):
        return "Spotify auth needed", "run --auth-only"
    if isinstance(exc, (socket.gaierror, socket.timeout, TimeoutError)):
        return "No Wi-Fi", "check network"
    if isinstance(exc, URLError):
        return "No Wi-Fi", "check network"
    if "re-run with --auth-only" in text or "invalid_grant" in text or "refresh" in text:
        return "Spotify auth needed", "run --auth-only"
    if any(token in text for token in ("name or service", "unreachable", "timed out", "connection")):
        return "No Wi-Fi", "check network"
    return "Spotify error", "see /logs"


def poll_spotify(
    spotify: SpotifyClient,
    state: SharedPlaybackState,
    state_lock: threading.Lock,
    stop_event: threading.Event,
    args: argparse.Namespace,
) -> None:
    first_poll = True
    log("Spotify: Background polling thread started.")

    active_seconds = POLL_ACTIVE_SECONDS
    idle_seconds = POLL_IDLE_SECONDS
    last_playing_time = time.time()
    backoff_multiplier = 1
    last_track_key: str | None = None
    last_poll_progress = 0
    last_poll_mono = 0.0
    progress_offset = 0.0
    consecutive_failures = 0
    # One entry, keyed by track: "have we already looked up what follows this".
    queue_fetched_for: dict[str, bool] = {}

    while not stop_event.is_set():
        try:
            current_wait = active_seconds

            if first_poll:
                log("Spotify: Making initial API connection...")
                first_poll = False

            playback = spotify.get_currently_playing()
            art = playback_art_from_response(playback)

            fetch_time = time.monotonic()

            backoff_multiplier = 1
            consecutive_failures = 0
            with state_lock:
                state.is_connected = True
                state.status_message = ""
                state.status_detail = ""

            if art and art.is_playing:
                last_playing_time = time.time()
                current_wait = active_seconds

                remaining_ms = art.duration_ms - art.progress_ms
                if remaining_ms < 10000:
                    current_wait = max(1.5, remaining_ms / 5000.0)
                    log(f"Spotify: Near track end. Accelerated poll rate: {current_wait:.1f}s", verbose=True)
                    # Piggyback the queue lookup on the poll we are already
                    # accelerating, so "up next" costs one extra request per
                    # track rather than one per poll.
                    if args.enable_queue_peek and not queue_fetched_for.get(art.key):
                        queue_fetched_for.clear()
                        queue_fetched_for[art.key] = True
                        try:
                            queue = spotify.get_queue()
                        except Exception as exc:
                            queue = []
                            log(f"Queue peek unavailable: {exc}", verbose=True)
                        upcoming = ""
                        if queue:
                            nxt = queue[0] or {}
                            name = nxt.get("name") or ""
                            artists = nxt.get("artists") or []
                            who = artists[0].get("name", "") if artists else ""
                            upcoming = f"{name} · {who}".strip(" ·") if name else ""
                        with state_lock:
                            state.queue_next = upcoming
                elif art.progress_ms < 30000 and art.duration_ms > 120000:
                    current_wait = min(10.0, active_seconds * 1.5)
                    log(f"Spotify: Track just started. Backed off poll rate: {current_wait:.1f}s", verbose=True)

            time_since_played = time.time() - last_playing_time
            if time_since_played > 60.0:
                current_wait = idle_seconds

            if art:
                # Measure how far our extrapolation drifted from what Spotify
                # actually reports, and fold it into a smoothed offset. A large
                # error means a seek or a track change, not drift — reset there.
                if (
                    art.is_playing
                    and art.key == last_track_key
                    and last_poll_mono > 0.0
                ):
                    predicted = last_poll_progress + (fetch_time - last_poll_mono) * 1000.0
                    error = art.progress_ms - predicted
                    if abs(error) < 2000:
                        progress_offset = 0.85 * progress_offset + 0.15 * error
                    else:
                        progress_offset = 0.0
                    with state_lock:
                        state.progress_offset_ms = max(-1000.0, min(1000.0, progress_offset))
                last_poll_progress = art.progress_ms
                last_poll_mono = fetch_time

                with state_lock:
                    needs_download = art.key != state.art_key or art.image_url != state.image_url
                    is_new_track = art.key != last_track_key

                image = (
                    download_image(
                        art.image_url,
                        saturation=args.art_saturation,
                        contrast=args.art_contrast,
                    )
                    if needs_download
                    else None
                )

                with state_lock:
                    state.art_key = art.key
                    state.image_url = art.image_url
                    state.is_playing = art.is_playing
                    state.title = art.title
                    state.artist = art.artist
                    state.album_name = art.album_name
                    state.progress_ms = art.progress_ms
                    state.duration_ms = art.duration_ms
                    state.fetch_time = fetch_time
                    if image is not None:
                        state.image = image
                    if state.image is not None and state.display_mode != "custom":
                        _apply_media_accent(state, state.image, state.art_key)

                if is_new_track and art.key:
                    last_track_key = art.key
                    log(f"Track: {art.title} — {art.artist}")
                    with state_lock:
                        state.lyrics = None
                        state.lyrics_words = []
                        state.lyrics_track_key = None
                        # Must reset too, or an instrumental followed by a vocal
                        # track shows the visualizer until LRCLIB answers.
                        state.is_instrumental = False
                        # Belongs to the track that just ended.
                        state.queue_next = ""
                    duration_s = max(1, art.duration_ms // 1000)
                    lyrics_thread = threading.Thread(
                        target=fetch_lyrics_async,
                        args=(art.artist, art.title, art.album_name, duration_s,
                              state, state_lock, art.key, args.lyrics_cache),
                        daemon=True,
                    )
                    lyrics_thread.start()

                status = f"is_playing={art.is_playing}, title={art.title!r}"
            else:
                with state_lock:
                    state.art_key = None
                    state.image_url = None
                    state.image = None
                    state.is_playing = False
                    state.title = ""
                    state.artist = ""
                    state.album_name = ""
                    state.progress_ms = 0
                    state.duration_ms = 0
                    state.fetch_time = 0.0
                last_track_key = None
                status = "no currently playing item"

            # Verbose logging (interactive only — skipped in auto/systemd)
            if current_wait == active_seconds:
                time_until_idle = max(0, int(60.0 - (time.time() - last_playing_time)))
                prefix = f"[Active | {time_until_idle}s to idle]"
            else:
                prefix = "[Idle]"

            if _is_interactive:
                for _ in range(int(current_wait)):
                    if stop_event.is_set():
                        break
                    if current_wait == active_seconds:
                        time_until_idle = max(0, int(60.0 - (time.time() - last_playing_time)))
                        prefix = f"[Active | {time_until_idle}s to idle]"
                    else:
                        prefix = "[Idle]"
                    log(f"Spotify: {prefix} {status}", verbose=True)
                    stop_event.wait(1.0)
            else:
                stop_event.wait(current_wait)

        except RateLimitException as exc:
            wait_time = exc.retry_after
            if wait_time <= 0:
                wait_time = active_seconds * backoff_multiplier
                log(f"Spotify API: Rate limited. Backoff: {wait_time}s", "warn")
                backoff_multiplier = min(backoff_multiplier * 2, 64)
            else:
                log(f"Spotify API: Rate limited. Retry after {wait_time}s", "warn")

            with state_lock:
                state.is_connected = False
            stop_event.wait(wait_time)

        except Exception as exc:
            log(f"Spotify poll failed: {exc}", "error")
            wait_time = active_seconds * backoff_multiplier
            log(f"Spotify API: Backoff: {wait_time}s", "warn")
            backoff_multiplier = min(backoff_multiplier * 2, 64)
            consecutive_failures += 1

            # Say what is wrong on the panel itself, but only once the failure
            # looks persistent — a single dropped request should not replace the
            # clock, which already shows a red pulse while disconnected.
            message, detail = _classify_poll_failure(exc)
            with state_lock:
                state.is_connected = False
                if message and (consecutive_failures >= 3 or "auth" in detail):
                    state.status_message = message
                    state.status_detail = detail
            stop_event.wait(wait_time)


# ═══════════════════════════════════════════════════════════════════
#  MAIN RUN LOOP
# ═══════════════════════════════════════════════════════════════════

def _install_signal_handlers() -> None:
    """Turn SIGTERM/SIGINT into KeyboardInterrupt so cleanup actually runs.

    systemd stops the service with SIGTERM, whose default action kills the
    process outright — the `finally` block that calls display.clear() never
    runs, so the panel stays frozen on its last frame after `systemctl stop`.
    """
    def _raise_interrupt(signum: int, frame: Any) -> None:
        raise KeyboardInterrupt

    for sig_name in ("SIGTERM", "SIGINT", "SIGHUP"):
        sig = getattr(signal, sig_name, None)
        if sig is None:
            continue  # SIGHUP does not exist on Windows
        try:
            signal.signal(sig, _raise_interrupt)
        except (OSError, ValueError):
            pass


# CLI flag → the SharedPlaybackState field it seeds. Used to let an explicit
# flag win over a value restored from settings.json.
_CLI_STATE_OVERRIDES: tuple[tuple[str, str], ...] = (
    ("--brightness", "brightness"),
    ("--rpm", "spin_speed"),
    ("--text-speed", "text_scroll_speed"),
    ("--lyrics-style", "lyrics_style"),
    ("--idle-mode", "idle_mode"),
    ("--cd-duration", "cd_duration"),
    ("--line-width", "line_width"),
)


def _explicit_cli_overrides(args: argparse.Namespace) -> list[tuple[str, Any]]:
    """Fields the user set on the command line this run, so they beat settings.

    argparse cannot tell a passed value from a default, so this checks argv
    directly — the flag being present at all is what makes it an override.
    """
    out: list[tuple[str, Any]] = []
    for flag, dest in _CLI_STATE_OVERRIDES:
        if any(arg == flag or arg.startswith(f"{flag}=") for arg in sys.argv[1:]):
            out.append((dest, getattr(args, flag.lstrip("-").replace("-", "_"))))
    return out


def create_playback_state(args: argparse.Namespace) -> SharedPlaybackState:
    """Restore panel choices, with CLI precedence for interactive runs only."""
    playback_state = SharedPlaybackState(
        display_mode="default",
        spin_speed=args.rpm,
        text_scroll_speed=args.text_speed,
        brightness=args.brightness,
        lyrics_style=args.lyrics_style,
        line_width=getattr(args, "line_width", 1),
        _default_brightness=args.brightness,
        _default_spin_speed=args.rpm,
        _default_text_scroll_speed=args.text_speed,
        _default_lyrics_style=args.lyrics_style,
        _default_line_width=getattr(args, "line_width", 1),
    )
    # Service flags are boot defaults; saved web choices take priority there.
    # Interactive CLI runs can still explicitly override a saved setting.
    playback_state.idle_mode = args.idle_mode
    playback_state.cd_duration = args.cd_duration
    if not args.no_settings:
        if apply_saved_settings(args.settings, playback_state):
            log(f"Settings: restored from {args.settings}")
        if not args.prefer_saved_settings:
            for dest, value in _explicit_cli_overrides(args):
                setattr(playback_state, dest, value)

    return playback_state


def run(args: argparse.Namespace) -> None:
    _install_signal_handlers()

    try:
        os.nice(-5)
        log("Process priority elevated (nice=-5)")
    except (OSError, PermissionError, AttributeError):
        log("Could not elevate process priority (not root, or Windows?)", "warn")

    set_pixel_font(args.lyrics_font)
    set_text_threshold(args.text_threshold)

    if args.preview_frames:
        render_preview_frames(args.preview_frames)
        return

    load_dotenv()

    if not args.web_pin:
        args.web_pin = os.environ.get("WEB_PIN", "").strip()

    client_id = os.environ.get("SPOTIFY_CLIENT_ID")
    client_secret = os.environ.get("SPOTIFY_CLIENT_SECRET")
    redirect_uri = os.environ.get("SPOTIFY_REDIRECT_URI", "http://127.0.0.1:8888/callback")

    missing = [
        name for name, value in (
            ("SPOTIFY_CLIENT_ID", client_id),
            ("SPOTIFY_CLIENT_SECRET", client_secret),
            ("SPOTIFY_REDIRECT_URI", redirect_uri),
        ) if not value
    ]
    if missing:
        raise SystemExit(f"Missing required environment values: {', '.join(missing)}")

    spotify = SpotifyClient(
        client_id=client_id or "",
        client_secret=client_secret or "",
        redirect_uri=redirect_uri,
        token_cache=args.token_cache,
        open_browser=not args.no_browser,
    )

    if args.auth_only:
        spotify.authorize()
        print(f"Spotify token cached at {args.token_cache}")
        return

    playback_state = create_playback_state(args)
    initial_brightness = effective_target_brightness(playback_state)
    display_args = argparse.Namespace(**vars(args))
    display_args.brightness = initial_brightness

    display: MatrixDisplay | MockDisplay
    if args.mock_output:
        log("Matrix: Initializing Mock Display...")
        display = MockDisplay(args.mock_output, gamma=args.gamma)
    else:
        log("Matrix: Initializing hardware RGB Matrix...")
        display = MatrixDisplay(display_args)

    log("=" * 48)
    log("  Spotify Matrix — Ready")
    log("=" * 48)
    log(f"  Display:    {args.cols}x{args.rows}  brightness={initial_brightness}  accent={playback_state.accent_name}")
    log(f"  Hardware:   {args.hardware_mapping}  gpio-slowdown={args.gpio_slowdown}")
    log(f"  Animation:  {args.fps} FPS  {args.rpm} RPM  transition={args.transition}")
    log(f"  Polling:    5s active / 30s idle (dynamic)")
    if args.web_port > 0:
        log(f"  Web Panel:  http://0.0.0.0:{args.web_port}/")
    log("=" * 48)

    size_x = args.cols
    size_y = args.rows
    size = min(size_x, size_y)

    if args.test_pattern:
        try:
            offset = 0
            while True:
                display.show(render_test_pattern(size, offset))
                offset = (offset + 1) % size
                time.sleep(1.0 / args.fps)
        except KeyboardInterrupt:
            pass
        finally:
            display.clear()
        return

    playback_lock = threading.Lock()
    stop_event = threading.Event()
    weather_wake = threading.Event()

    control_server = start_control_server(
        args.web_port, playback_state, playback_lock, display, args, spotify,
        weather_wake=weather_wake,
    )

    poll_thread = threading.Thread(
        target=poll_spotify,
        args=(spotify, playback_state, playback_lock, stop_event, args),
        daemon=True,
    )
    poll_thread.start()

    weather_thread = threading.Thread(
        target=poll_weather,
        args=(playback_state, playback_lock, stop_event, weather_wake),
        daemon=True,
    )
    weather_thread.start()

    flash_until: float = 0.0
    flash_last_key: str | None = None
    eased_accent_f: tuple[float, float, float] = tuple(float(c) for c in playback_state.accent_color)
    eased_contrast_f: tuple[float, float, float] = tuple(float(c) for c in playback_state.contrast_accent_color)
    eased_album_f: tuple[float, float, float] = tuple(float(c) for c in playback_state.album_accent_color)
    draw_accent: tuple[int, int, int] = playback_state.accent_color
    draw_contrast: tuple[int, int, int] = playback_state.contrast_accent_color
    draw_album: tuple[int, int, int] = playback_state.album_accent_color

    def present(image: Image.Image) -> None:
        """Push a frame to the panel and keep it for the web preview.

        Also where the new-track flash is applied, so every mode gets it
        without each render path having to know about it.
        """
        if flash_until > 0.0:
            remaining = flash_until - time.monotonic()
            if remaining > 0.0:
                image = apply_track_flash(
                    image, remaining / TRACK_FLASH_SECONDS, draw_accent,
                )
        display.show(image)
        playback_state.last_frame = image

    angle = 0.0
    scroll_x = 0.0
    last_frame = time.monotonic()
    idle_fps = min(args.fps, args.idle_fps)

    prev_art_key: str | None = None
    last_art_image: Image.Image | None = None
    last_art_key: str | None = None
    last_display_text: str = ""
    old_art_image: Image.Image | None = None
    old_art_key: str | None = None
    old_angle: float = 0.0
    old_scroll_x: float = 0.0
    old_display_text: str = ""
    old_is_idle: bool = False

    is_idle_state: bool = False
    idle_since: float | None = None
    current_transition_mode = args.transition

    transition_active: bool = False
    transition_start: float = 0.0

    SPIN_EASE_DURATION = 1.0
    current_rpm: float = 0.0
    was_playing: bool = False
    spin_transition_start: float = 0.0
    spin_from_rpm: float = 0.0

    last_brightness: int = initial_brightness
    eased_brightness: float = float(initial_brightness)

    # Default mode auto-cycle state
    default_cd_start: float = 0.0  # when the CD phase started
    default_last_track_key: str | None = None  # to detect new songs in default mode

    was_sleeping: bool = False
    idle_screen = IdleScreen()

    try:
        while True:
            frame_start = time.monotonic()
            with playback_lock:
                current_art_image = playback_state.image
                current_art_key = playback_state.art_key
                is_playing = playback_state.is_playing
                title = playback_state.title
                artist = playback_state.artist
                display_mode = playback_state.display_mode
                runtime_rpm = playback_state.spin_speed
                runtime_text_speed = playback_state.text_scroll_speed
                runtime_brightness = effective_target_brightness(playback_state)
                stored_progress_ms = playback_state.progress_ms
                stored_duration_ms = playback_state.duration_ms
                fetch_time = playback_state.fetch_time
                current_lyrics = playback_state.lyrics
                is_connected = playback_state.is_connected
                is_instrumental = playback_state.is_instrumental
                lyrics_lead_ms = playback_state.lyrics_lead_ms
                accent_color = playback_state.accent_color
                accent_name = playback_state.accent_name
                contrast_accent_color = playback_state.contrast_accent_color
                album_accent_color = playback_state.album_accent_color
                crisp_clock_text = playback_state.crisp_clock_text
                clock_weather = (
                    (
                        playback_state.weather_temp,
                        playback_state.weather_code,
                        playback_state.clock_weather_unit,
                        playback_state.weather_is_day,
                        playback_state.clock_weather_layout,
                    )
                    if (
                        playback_state.clock_weather_enabled
                        and playback_state.weather_temp is not None
                        and playback_state.weather_code is not None
                    )
                    else None
                )
                # These were previously read outside the lock at the render call
                # sites, inconsistently with every other field here.
                lyrics_style = playback_state.lyrics_style
                smart_scroll = playback_state.smart_scroll
                current_lyrics_words = playback_state.lyrics_words
                progress_offset_ms = playback_state.progress_offset_ms
                idle_mode = playback_state.idle_mode
                cd_duration = playback_state.cd_duration
                show_progress_ring = playback_state.progress_ring
                art_pan = playback_state.art_pan
                line_width = playback_state.line_width
                is_sleeping = playback_state.sleeping
                status_message = playback_state.status_message
                status_detail = playback_state.status_detail
                queue_next = playback_state.queue_next
                lyrics_font_size = (
                    playback_state.scroll_font_size
                    if playback_state.lyrics_style in ("scroll", "karaoke")
                    else playback_state.pop_font_size
                )

            now = time.monotonic()
            delta = now - last_frame
            last_frame = now

            # Smooth 0.6s crossfade on accent / contrast / album colors so track
            # changes glide gracefully instead of snapping.
            eased_accent_f, draw_accent = _step_color(eased_accent_f, accent_color, delta)
            eased_contrast_f, draw_contrast = _step_color(eased_contrast_f, contrast_accent_color, delta)
            eased_album_f, draw_album = _step_color(eased_album_f, album_accent_color, delta)
            karaoke_unsung, karaoke_next = compute_karaoke_palette(draw_accent, draw_album, accent_name)

            # Live track position, extrapolated from the last poll so the ring
            # and bar advance smoothly instead of stepping once per poll.
            if stored_duration_ms > 0 and fetch_time > 0:
                elapsed_ms = (now - fetch_time) * 1000.0 if is_playing else 0.0
                track_progress: float | None = max(0.0, min(
                    1.0, (stored_progress_ms + elapsed_ms) / stored_duration_ms
                ))
            else:
                track_progress = None
            ring_progress = track_progress if show_progress_ring else None

            # Track change, detected once for every mode. The CD path has its
            # own transition bookkeeping further down; this is only the flash.
            if current_art_key != flash_last_key:
                if flash_last_key is not None and current_art_key is not None:
                    flash_until = now + TRACK_FLASH_SECONDS
                flash_last_key = current_art_key

            # Ease brightness toward the target instead of snapping. Also lets
            # scheduled dimming fade in rather than visibly stepping.
            if abs(eased_brightness - runtime_brightness) > 0.01:
                step = BRIGHTNESS_RAMP_PER_SEC * delta
                gap = runtime_brightness - eased_brightness
                eased_brightness += max(-step, min(step, gap))
                if abs(runtime_brightness - eased_brightness) < 0.5:
                    eased_brightness = float(runtime_brightness)
                applied = int(round(eased_brightness))
                if applied != last_brightness:
                    try:
                        display.set_brightness(applied)
                    except Exception:
                        pass
                    last_brightness = applied

            # ══════════════════════════════════════════════════
            #  MODE ROUTING
            # ══════════════════════════════════════════════════

            # --- OVERRIDE: panel asleep ---
            # Blank and idle down hard. Nothing below this needs to run, and the
            # point of the switch is that the device stops drawing power.
            if is_sleeping:
                if not was_sleeping:
                    display.clear()
                    # Keep the web preview honest: the panel is dark, so the
                    # preview must be too rather than serving the last frame
                    # from before the switch.
                    playback_state.last_frame = Image.new("RGB", (size_x, size_y), (0, 0, 0))
                    was_sleeping = True
                    log("Panel asleep")
                if args.once:
                    break
                time.sleep(0.25)
                continue
            if was_sleeping:
                was_sleeping = False
                log("Panel awake")

            # --- OVERRIDE: something is wrong and nothing is playing ---
            # Only when idle: a status screen must never interrupt a track that
            # is still rendering fine from cached state.
            if status_message and not is_playing and display_mode != "custom":
                frame = render_status(
                    size, status_message, status_detail, draw_accent,
                    crisp=not args.no_crisp_text,
                )
                present(frame)
                if args.once:
                    break
                sleep_for = max(0.0, (1.0 / idle_fps) - (time.monotonic() - frame_start))
                time.sleep(sleep_for)
                continue

            # --- STICKY: Custom Slate mode ---
            if display_mode == "custom":
                with playback_lock:
                    playback_state.effective_mode = "custom"
                    frames = playback_state.custom_slate_frames
                    delay = playback_state.custom_slate_frame_delay
                frame = render_custom_slate(size, frames, delay)
                present(frame)
                if args.once:
                    break
                # A single still image does not need to be re-sent 20x/second.
                slate_fps = args.fps if len(frames) > 1 else args.static_fps
                sleep_for = max(0.0, (1.0 / slate_fps) - (time.monotonic() - frame_start))
                time.sleep(sleep_for)
                continue

            # --- STICKY: Idle screen (clock, or the chosen ambient visual) ---
            if display_mode == "clock":
                with playback_lock:
                    playback_state.effective_mode = idle_mode
                frame = idle_screen.render(
                    size, idle_mode, is_connected, draw_accent, delta, now,
                    crisp=crisp_clock_text, weather=clock_weather,
                )
                present(frame)
                if args.once:
                    break
                # The animations are motion, not a ticking dot — give them the
                # full frame budget rather than the clock's reduced one.
                pinned_fps = args.fps if idle_mode != "clock" else idle_fps
                sleep_for = max(0.0, (1.0 / pinned_fps) - (time.monotonic() - frame_start))
                time.sleep(sleep_for)
                continue

            # --- STICKY: Lyrics mode ---
            if display_mode == "lyrics":
                with playback_lock:
                    playback_state.effective_mode = "lyrics"
                frame = render_lyrics(
                    size, current_lyrics, stored_duration_ms,
                    is_playing, fetch_time, stored_progress_ms,
                    lyrics_style, smart_scroll, lyrics_font_size,
                    is_instrumental=is_instrumental,
                    lyrics_lead_ms=lyrics_lead_ms,
                    accent_color=draw_accent,
                    track_key=current_art_key,
                    lyrics_words=current_lyrics_words,
                    crisp=not args.no_crisp_text,
                    progress_offset_ms=progress_offset_ms,
                    unsung_color=karaoke_unsung,
                    next_color=karaoke_next,
                )
                present(frame)
                if args.once:
                    break
                sleep_for = max(0.0, (1.0 / args.fps) - (time.monotonic() - frame_start))
                time.sleep(sleep_for)
                continue

            # --- STICKY: Full-bleed album art ---
            if display_mode == "art":
                with playback_lock:
                    playback_state.effective_mode = "art"
                if current_art_image is None:
                    frame = idle_screen.render(
                        size, idle_mode, is_connected, draw_accent, delta, now,
                        crisp=crisp_clock_text, weather=clock_weather,
                    )
                else:
                    frame = render_full_art(
                        current_art_image, size, current_art_key,
                        progress=track_progress,
                        accent_color=draw_accent,
                        pan=art_pan and is_playing,
                        pan_phase=now,
                        progress_color=draw_contrast,
                        line_width=line_width,
                    )
                present(frame)
                if args.once:
                    break
                # A still cover needs no frame budget; a panning one does.
                art_fps = args.fps if (art_pan and is_playing) else args.static_fps
                sleep_for = max(0.0, (1.0 / art_fps) - (time.monotonic() - frame_start))
                time.sleep(sleep_for)
                continue

            # --- DEFAULT mode (auto-cycling) ---
            if display_mode == "default":
                # Detect new track → reset CD timer
                if current_art_key != default_last_track_key and current_art_key is not None:
                    default_last_track_key = current_art_key
                    default_cd_start = now

                if not is_playing or current_art_key is None:
                    # Paused or nothing playing → the idle screen
                    effective = "idle"
                elif now - default_cd_start < cd_duration:
                    # Within the disc window of track start → CD
                    effective = "cd"
                elif not current_lyrics and not is_instrumental:
                    # No synced lyrics available (and not instrumental): stay on
                    # spinning CD instead of a static "No Lyrics" screen.
                    effective = "cd"
                else:
                    # After it → lyrics
                    effective = "lyrics"

                with playback_lock:
                    playback_state.effective_mode = (
                        idle_mode if effective == "idle" else effective
                    )

                if effective == "idle":
                    frame = idle_screen.render(
                        size, idle_mode, is_connected, draw_accent, delta, now,
                        crisp=crisp_clock_text, weather=clock_weather,
                    )
                    present(frame)
                    if args.once:
                        break
                    idle_budget = args.fps if idle_mode != "clock" else idle_fps
                    sleep_for = max(0.0, (1.0 / idle_budget) - (time.monotonic() - frame_start))
                    time.sleep(sleep_for)
                    continue
                elif effective == "lyrics":
                    frame = render_lyrics(
                        size, current_lyrics, stored_duration_ms,
                        is_playing, fetch_time, stored_progress_ms,
                        lyrics_style, smart_scroll, lyrics_font_size,
                        is_instrumental=is_instrumental,
                        lyrics_lead_ms=lyrics_lead_ms,
                        accent_color=draw_accent,
                        track_key=current_art_key,
                        lyrics_words=current_lyrics_words,
                        crisp=not args.no_crisp_text,
                        progress_offset_ms=progress_offset_ms,
                        unsung_color=karaoke_unsung,
                        next_color=karaoke_next,
                    )
                    present(frame)
                    if args.once:
                        break
                    sleep_for = max(0.0, (1.0 / args.fps) - (time.monotonic() - frame_start))
                    time.sleep(sleep_for)
                    continue
                # else effective == "cd" → fall through to CD rendering below

            # ── CD mode (sticky or default-cd phase) ──────────────

            if display_mode == "cd":
                with playback_lock:
                    playback_state.effective_mode = "cd"

            display_text = ""
            if not args.no_text:
                if title and artist:
                    display_text = f"{title} · {artist}"
                elif title or artist:
                    display_text = title or artist

            # Detect track change
            if prev_art_key is not None and current_art_key != prev_art_key and args.transition != "none":
                old_art_image = last_art_image
                old_art_key = last_art_key
                old_angle = angle
                old_scroll_x = scroll_x
                old_display_text = last_display_text
                old_is_idle = is_idle_state
                scroll_x = 0.0
                transition_active = True
                transition_start = now
                current_transition_mode = args.transition

            # Detect idle state (CD mode only — in default mode, clock is handled above)
            if display_mode == "cd":
                if not is_playing or current_art_key is None:
                    if idle_since is None:
                        idle_since = now
                    elif now - idle_since >= 5.0 and not is_idle_state:
                        old_art_image = last_art_image
                        old_art_key = last_art_key
                        old_angle = angle
                        old_scroll_x = scroll_x
                        old_display_text = last_display_text
                        old_is_idle = is_idle_state
                        is_idle_state = True
                        transition_active = True
                        transition_start = now
                        current_transition_mode = "slide-down"
                else:
                    idle_since = None
                    if is_idle_state:
                        old_art_image = last_art_image
                        old_art_key = last_art_key
                        old_angle = angle
                        old_scroll_x = scroll_x
                        old_display_text = last_display_text
                        old_is_idle = is_idle_state
                        is_idle_state = False
                        transition_active = True
                        transition_start = now
                        current_transition_mode = "slide-up"
                        scroll_x = 0.0

            prev_art_key = current_art_key
            last_art_image = current_art_image
            last_art_key = current_art_key
            last_display_text = display_text

            # Spin easing
            target_rpm = runtime_rpm if (not is_idle_state and is_playing and current_art_image is not None) else 0.0
            if (is_playing and not was_playing) or (not is_playing and was_playing):
                spin_from_rpm = current_rpm
                spin_transition_start = now
            was_playing = is_playing

            spin_elapsed = now - spin_transition_start
            if spin_elapsed < SPIN_EASE_DURATION:
                t = spin_elapsed / SPIN_EASE_DURATION
                eased_t = t * t * (3.0 - 2.0 * t)
                current_rpm = spin_from_rpm + (target_rpm - spin_from_rpm) * eased_t
            else:
                current_rpm = target_rpm

            if current_rpm > 0.01:
                angle = (angle - 360.0 * (current_rpm / 60.0) * delta) % 360.0

            if not is_idle_state:
                scroll_x += runtime_text_speed * delta

            if is_idle_state:
                new_frame = idle_screen.render(
                    size, idle_mode, is_connected, draw_accent, delta, now,
                    crisp=crisp_clock_text, weather=clock_weather,
                )
            else:
                new_frame = create_full_frame(
                    current_art_image, angle, scroll_x, display_text,
                    size_x, size_y, args, art_key=current_art_key,
                    progress=ring_progress, accent_color=draw_accent,
                    border_color=draw_contrast,
                    line_width=line_width,
                    crisp_text=crisp_clock_text,
                )

            if transition_active and current_transition_mode != "none":
                elapsed = now - transition_start
                duration = max(0.1, args.transition_duration)
                progress = elapsed / duration

                if progress >= 1.0:
                    transition_active = False
                    frame = new_frame
                else:
                    if old_is_idle:
                        # Re-rendering the live animation here would advance it
                        # twice per frame; a still clock face is the honest
                        # "what we were showing" for the blend.
                        old_frame = render_clock(
                            size, is_connected, draw_accent,
                            crisp=crisp_clock_text, weather=clock_weather,
                        )
                    else:
                        if is_playing and not is_idle_state:
                            old_angle = (old_angle - 360.0 * (runtime_rpm / 60.0) * delta) % 360.0
                        old_scroll_x += runtime_text_speed * delta
                        old_frame = create_full_frame(
                            old_art_image, old_angle, old_scroll_x, old_display_text,
                            size_x, size_y, args, art_key=old_art_key,
                            progress=ring_progress, accent_color=draw_accent,
                            border_color=draw_contrast,
                            line_width=line_width,
                            crisp_text=crisp_clock_text,
                        )
                    frame = blend_frames(old_frame, new_frame, progress, mode=current_transition_mode)
            else:
                frame = new_frame

            present(frame)

            if args.once:
                break

            # CD mode settled into its idle clock is as static as clock mode —
            # but an animated idle screen still needs the full frame budget.
            frame_fps = (
                idle_fps
                if (is_idle_state and not transition_active and idle_mode == "clock")
                else args.fps
            )
            sleep_for = max(0.0, (1.0 / frame_fps) - (time.monotonic() - frame_start))
            time.sleep(sleep_for)

    except KeyboardInterrupt:
        log("Shutting down...")
    finally:
        # Best-effort: every step here must run even if an earlier one fails,
        # otherwise a partial shutdown leaves the panel lit.
        stop_event.set()
        if control_server:
            try:
                control_server.shutdown()
                control_server.server_close()
            except Exception:
                pass
        if not args.no_settings:
            save_settings(args.settings, playback_state, playback_lock)
        try:
            poll_thread.join(timeout=1)
        except Exception:
            pass
        try:
            display.clear()
        except Exception:
            pass


# ═══════════════════════════════════════════════════════════════════
#  CLI & ENTRY POINT
# ═══════════════════════════════════════════════════════════════════

def positive_float(value: str) -> float:
    parsed = float(value)
    if parsed <= 0:
        raise argparse.ArgumentTypeError("must be greater than zero")
    return parsed


def render_preview_frames(directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    art = demo_album_art(96)
    title = "Blinding Lights"
    artist = "The Weeknd"
    text_str = f"{title} · {artist}"
    size_x, size_y = 64, 64
    font_size = 9
    text_h = get_text_height(font_size)
    banner_h = text_h
    gap = 1
    cd_size = max(1, min(size_x, size_y - banner_h - gap))
    cd_x = (size_x - cd_size) // 2
    for index, angle in enumerate((0, 45, 90, 135)):
        cd_img = render_record(art, angle, cd_size)
        frame = Image.new("RGB", (size_x, size_y), (0, 0, 0))
        frame.paste(cd_img, (cd_x, 0))
        frame = draw_scrolling_text(frame, text_str, scroll_x=index * 15.0, banner_height=banner_h, font_size=font_size)
        frame.save(directory / f"album-disk-{index:02d}.png")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Spin Spotify album art on a 64x64 RGB matrix.")
    parser.add_argument("--rows", type=int, default=64)
    parser.add_argument("--cols", type=int, default=64)
    parser.add_argument("--chain-length", type=int, default=1)
    parser.add_argument("--parallel", type=int, default=1)
    parser.add_argument("--brightness", type=int, default=65)
    parser.add_argument("--gpio-slowdown", type=int, default=2)
    parser.add_argument("--hardware-mapping", default="regular")
    parser.add_argument("--pwm-bits", type=int, default=11)
    parser.add_argument("--limit-refresh-rate-hz", type=int, default=120)
    parser.add_argument("--no-hardware-pulse", action="store_true",
                        help="Avoid Pi onboard sound conflict.")
    parser.add_argument("--fps", type=positive_float, default=20.0)
    parser.add_argument("--rpm", type=positive_float, default=33.333,
                        help="Disc rotation speed. 33.333 is a real LP.")
    parser.add_argument("--idle-fps", type=positive_float, default=10.0,
                        help="Frame rate for the clock/idle screen. Only the second "
                             "dot and pulse animate, so full FPS is wasted CPU.")
    parser.add_argument("--static-fps", type=positive_float, default=2.0,
                        help="Frame rate for a non-animated Custom Slate image.")
    parser.add_argument("--gamma", type=float, default=1.0,
                        help="Gamma correction for the panel (1.0 = off). LEDs are "
                             "linear but sRGB is not; try 1.8. Leave at 1.0 if your "
                             "rgbmatrix build already applies CIE1931 correction.")
    parser.add_argument("--art-saturation", type=float, default=1.15,
                        help="Saturation multiplier applied to album art at download "
                             "time (1.0 = off).")
    parser.add_argument("--art-contrast", type=float, default=1.08,
                        help="Contrast multiplier applied to album art at download "
                             "time (1.0 = off).")
    parser.add_argument("--token-cache", type=Path, default=Path(".cache/spotify_token.json"))
    parser.add_argument("--lyrics-cache", type=Path, default=Path(".cache/lyrics"),
                        help="Directory for cached LRCLIB responses. Replays become "
                             "instant and LRCLIB stops being re-queried.")
    parser.add_argument("--lyrics-font", default=None,
                        help="Path to a pixel/bitmap TTF (e.g. PixelOperator8.ttf, or "
                             "a converted 5x7.bdf from rpi-rgb-led-matrix/fonts/). "
                             "Renders far crisper than the anti-aliased default.")
    parser.add_argument("--text-threshold", type=int, default=CRISP_THRESHOLD,
                        help="Alpha cutoff (0-255) when removing font anti-aliasing. "
                             "Lower keeps more of each stroke; raise it only if your "
                             "font renders too heavy.")
    parser.add_argument("--no-crisp-text", action="store_true",
                        help="Keep font anti-aliasing in lyrics. AA puts glyph edges "
                             "on half-lit LEDs, so it is thresholded off by default.")
    parser.add_argument("--lyrics-style", choices=["karaoke", "scroll", "pop"],
                        default="karaoke",
                        help="Startup lyrics style. 'karaoke' word-wraps the whole "
                             "line and lights words as they are sung.")
    parser.add_argument("--mock-output", type=Path,
                        help="Write the current frame PNG instead of using RGB matrix hardware.")
    parser.add_argument("--preview-frames", type=Path,
                        help="Render sample spinning-album-art disk frames and exit.")
    parser.add_argument("--auth-only", action="store_true",
                        help="Authorize Spotify, cache the token, and exit without using the matrix.")
    parser.add_argument("--test-pattern", action="store_true",
                        help="Show a bright moving color test pattern without using Spotify.")
    parser.add_argument("--once", action="store_true", help="Render one frame and exit.")
    parser.add_argument("--no-browser", action="store_true",
                        help="Print the Spotify auth URL without trying to open a browser.")
    parser.add_argument("--no-text", action="store_true",
                        help="Disable scrolling song title and artist text overlay.")
    parser.add_argument("--text-speed", type=positive_float, default=20.0,
                        help="Text scroll speed in pixels per second.")
    parser.add_argument("--text-position", choices=["bottom", "top"], default="bottom",
                        help="Text banner position on matrix.")
    parser.add_argument("--text-banner-height", type=int, default=0,
                        help="Height in pixels of text banner overlay (0 for auto-fit to text).")
    parser.add_argument("--text-font-size", type=int, default=9,
                        help="Font size in points for scrolling text.")
    # blend_frames also implements slide-up/slide-down, which the render loop
    # uses for the idle transition; they are offered here too rather than being
    # reachable only from inside the code.
    parser.add_argument("--transition",
                        choices=["slide", "slide-right", "slide-up", "slide-down",
                                 "fade", "none"],
                        default="slide",
                        help="Transition animation style when changing tracks.")
    parser.add_argument("--transition-duration", type=positive_float, default=1.5,
                        help="Duration in seconds for track change transition animation.")
    parser.add_argument("--web-port", type=int, default=5000,
                        help="Port for the web control panel (0 to disable).")
    parser.add_argument("--web-pin", default=os.environ.get("WEB_PIN", ""),
                        help="Optional PIN to protect the web control panel "
                             "(or set WEB_PIN in .env). Empty disables auth.")
    parser.add_argument("--settings", type=Path, default=Path(".cache/settings.json"),
                        help="Where panel settings are persisted so brightness, "
                             "colour and mode survive a restart.")
    parser.add_argument("--prefer-saved-settings", action="store_true",
                        help="Use saved panel choices over CLI defaults (for the startup service).")
    parser.add_argument("--no-settings", action="store_true",
                        help="Do not load or save settings — start from CLI "
                             "defaults every time.")
    parser.add_argument("--idle-mode", choices=list(IDLE_MODES), default="clock",
                        help="What fills the screen when nothing is playing. "
                             "'clock' is the original behaviour; 'cycle' rotates "
                             "through the ambient animations.")
    parser.add_argument("--no-playback-control", dest="enable_playback_control",
                        action="store_false",
                        help="Hide the play/pause/skip buttons in the web panel. "
                             "They need a token authorized for playback control; "
                             "re-run --auth-only once after upgrading.")
    parser.add_argument("--no-queue-peek", dest="enable_queue_peek",
                        action="store_false",
                        help="Do not show the next track during the last seconds "
                             "of the current one.")
    parser.add_argument("--cd-duration", type=positive_float, default=10.0,
                        help="Seconds the auto-cycling default mode shows the "
                             "spinning disc before switching to lyrics.")
    parser.add_argument("--line-width", type=int, default=1, choices=range(1, 6),
                        help="Line width in pixels for CD border and album art progress bar (1-5, default: 1).")
    return parser


if __name__ == "__main__":
    run(build_parser().parse_args())
