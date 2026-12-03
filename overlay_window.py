import argparse
import ctypes
import json
import math
import os
import re
import sys
import threading
import time
import tkinter as tk
from tkinter import messagebox
import urllib.error
import urllib.request
import webbrowser
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

OVERLAY_MUTEX_NAME = "Local\\AntigravityQuotaOverlaySingleInstance"
_ERROR_ALREADY_EXISTS = 183


def acquire_single_instance_lock(mutex_name: str = OVERLAY_MUTEX_NAME) -> Optional[Any]:
    """
    Acquire an OS-level single-instance lock so at most one overlay window can run.
    Returns an opaque handle to keep alive until process exit, or None if another
    instance is already running.
    """
    if sys.platform == "win32":
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            handle = kernel32.CreateMutexW(None, False, str(mutex_name))
            if not handle:
                return None
            if ctypes.get_last_error() == _ERROR_ALREADY_EXISTS:
                kernel32.CloseHandle(handle)
                return None
            return handle
        except Exception:
            return object()
    try:
        import fcntl
        import tempfile

        lock_path = os.path.join(tempfile.gettempdir(), "antigravity_quota_overlay.lock")
        fp = open(lock_path, "w")
        fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fp
    except OSError:
        return None
    except Exception:
        return object()


def release_single_instance_lock(handle: Any) -> None:
    if handle is None:
        return
    if sys.platform == "win32" and isinstance(handle, int):
        try:
            ctypes.windll.kernel32.CloseHandle(handle)
        except Exception:
            pass
    elif hasattr(handle, "close"):
        try:
            handle.close()
        except Exception:
            pass

WINDOW_5H_SECONDS = 5 * 3600
WINDOW_WEEKLY_SECONDS = 7 * 86400

# Matches Quota Management tab models and colors: Gemini, Claude, Gm-web
OVERLAY_MODELS: Tuple[Tuple[str, str], ...] = (
    ("gemini", "Gemini"),
    ("claude", "Claude"),
    ("gemini-web", "Gm-web"),
)

MODEL_COLOR_MAP: Dict[str, str] = {
    "gemini": "#0969da",
    "claude": "#bc4c00",
    "gemini-web": "#1a7f37",
}

DEFAULT_MODEL_COLORS: List[str] = [
    "#0969da",
    "#bc4c00",
    "#1a7f37",
]

# Brighter tints used for model name labels on the dark overlay panel
MODEL_LABEL_TINTS: Dict[str, str] = {
    "gemini": "#58a6ff",
    "claude": "#ff9e5e",
    "gemini-web": "#56d364",
}

# Click on any bar number to cycle: both -> pct only -> countdown only -> hidden
LABEL_MODES: Tuple[str, ...] = ("both", "pct", "cd", "none")
LABEL_MODE_TITLES: Dict[str, str] = {
    "both": "进度+倒计时",
    "pct": "仅进度",
    "cd": "仅倒计时",
    "none": "隐藏数字",
}


def normalize_label_mode(mode: Any) -> str:
    m = str(mode or "").strip().lower()
    return m if m in LABEL_MODES else "both"


THEMES: Tuple[str, ...] = ("dark", "light")

THEME_COLORS: Dict[str, Dict[str, str]] = {
    "dark": {
        "PANEL_BG": "#1b1f2a",
        "HEADER_BG": "#232938",
        "PANEL_BORDER": "#3a425a",
        "DIVIDER_COLOR": "#2c3345",
        "BAR_TRACK": "#2f374a",
        "BTN_HOVER_BG": "#323a50",
        "ACCENT": "#4c9aff",
        "TEXT_PRIMARY": "#e6eaf2",
        "TEXT_MUTED": "#8b95ab",
    },
    "light": {
        "PANEL_BG": "#f8f9fa",
        "HEADER_BG": "#eceff3",
        "PANEL_BORDER": "#d0d7de",
        "DIVIDER_COLOR": "#d8dee4",
        "BAR_TRACK": "#e5e7eb",
        "BTN_HOVER_BG": "#dde2e8",
        "ACCENT": "#0969da",
        "TEXT_PRIMARY": "#1f2328",
        "TEXT_MUTED": "#57606a",
    },
}


def normalize_theme(theme: Any) -> str:
    t = str(theme or "").strip().lower()
    return t if t in THEMES else "dark"


def next_mode_state(theme: Any, label_mode: Any) -> Tuple[str, str]:
    """Advance one step through every (theme, label_mode) combination; endless cycling."""
    states = [(t, m) for t in THEMES for m in LABEL_MODES]
    cur = (normalize_theme(theme), normalize_label_mode(label_mode))
    return states[(states.index(cur) + 1) % len(states)]


def next_label_mode(mode: Any) -> str:
    cur = normalize_label_mode(mode)
    return LABEL_MODES[(LABEL_MODES.index(cur) + 1) % len(LABEL_MODES)]


def compose_bar_label(metric: Dict[str, Any], mode: Any = "both") -> str:
    """Build the text drawn on a quota bar according to the persisted display mode."""
    m = normalize_label_mode(mode)
    label = str((metric or {}).get("label_text") or "")
    if m == "both":
        return label
    if m == "none":
        return ""
    pct = (metric or {}).get("pct_text")
    cd = (metric or {}).get("cd_text")
    if pct is None or cd is None:
        parsed = re.match(r"^(--|-?\d+%)(?:\((.*)\))?$", label)
        pct = parsed.group(1) if parsed else (label or "--")
        cd = parsed.group(2) if parsed and parsed.group(2) else "--"
    return str(pct) if m == "pct" else str(cd)


def resolve_label_tint(model_key: str, fallback: str) -> str:
    key_l = str(model_key or "").strip().lower()
    for prefix, color in MODEL_LABEL_TINTS.items():
        if key_l == prefix or key_l.startswith(prefix + ":"):
            return color
    return fallback


def format_account_handle(email: str, max_len: int = 8, keep_len: int = 5) -> str:
    s = str(email or "").strip()
    if not s:
        return "--"
    if "@" in s:
        head = s.split("@", 1)[0].strip()
        handle = head or s
    else:
        handle = s
    if len(handle) > max_len:
        return f"{handle[:keep_len]}..."
    return handle


def resolve_model_bar_color(model_key: str, display_name: str = "") -> str:
    key_l = str(model_key or "").strip().lower()
    disp_l = str(display_name or "").strip().lower()
    for prefix, color in MODEL_COLOR_MAP.items():
        if key_l.startswith(prefix + ":") or key_l == prefix:
            return color
    if "gemini-web" in key_l or "gemini-web" in disp_l or "gemini web" in disp_l:
        return MODEL_COLOR_MAP["gemini-web"]
    if "claude" in key_l or "claude" in disp_l or key_l.startswith("3p"):
        return MODEL_COLOR_MAP["claude"]
    if "gemini" in key_l or "gemini" in disp_l:
        return MODEL_COLOR_MAP["gemini"]
    digest = sum((idx + 1) * ord(ch) for idx, ch in enumerate(key_l or disp_l or "model"))
    return DEFAULT_MODEL_COLORS[digest % len(DEFAULT_MODEL_COLORS)]


def _hex_to_rgb(hex_str: str) -> Tuple[int, int, int]:
    h = str(hex_str or "#0969da").lstrip("#")
    if len(h) != 6:
        h = "0969da"
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def _relative_luminance(hex_color: str) -> float:
    r, g, b = _hex_to_rgb(hex_color)

    def _channel(c: int) -> float:
        s = c / 255.0
        return s / 12.92 if s <= 0.03928 else ((s + 0.055) / 1.055) ** 2.4

    return 0.2126 * _channel(r) + 0.7152 * _channel(g) + 0.0722 * _channel(b)


def resolve_contrast_text_color(bg_hex: str, light_text: str = "#ffffff", dark_text: str = "#1f2328") -> str:
    """
    Pick dark or light text color automatically based on background brightness.
    """
    lum = _relative_luminance(bg_hex)
    return dark_text if lum > 0.36 else light_text


def resolve_bar_split_text_colors(
    fill_color: str,
    track_color: str = "#e5e7eb",
    light_text: str = "#ffffff",
    dark_text: str = "#1f2328",
) -> Tuple[str, str]:
    """
    Return (fill_text_color, track_text_color) so text over the filled segment and
    text over the unfilled track each automatically get high-contrast foreground colors.
    """
    fill_fg = resolve_contrast_text_color(fill_color, light_text=light_text, dark_text=dark_text)
    track_fg = resolve_contrast_text_color(track_color, light_text=light_text, dark_text=dark_text)
    return fill_fg, track_fg


def resolve_bar_label_color(
    quota_ratio: float,
    fill_color: str,
    track_color: str = "#e5e7eb",
    bar_width: int = 64,
    light_text: str = "#ffffff",
    dark_text: str = "#1f2328",
) -> str:
    """
    Determine text color over a quota bar based on whether the center/majority of the bar
    sits over the colored fill or light track, and whether that background is light or dark.
    """
    ratio = max(0.0, min(1.0, float(quota_ratio)))
    fill_px = int(round(max(1, bar_width) * ratio))
    if ratio > 0 and fill_px < 1:
        fill_px = 1
    center_x = max(1, bar_width) // 2
    effective_bg = fill_color if fill_px >= center_x else track_color
    return resolve_contrast_text_color(effective_bg, light_text=light_text, dark_text=dark_text)


def _rgb_to_hex(r: int, g: int, b: int) -> str:
    return "#{:02x}{:02x}{:02x}".format(
        max(0, min(255, int(round(r)))),
        max(0, min(255, int(round(g)))),
        max(0, min(255, int(round(b)))),
    )


def compute_cd_bar_color(remaining_seconds: Optional[float], window_seconds: float) -> str:
    """
    Gradient from red (#cf222e) when far from reset to green (#1a7f37) as reset approaches.
    """
    red_rgb = _hex_to_rgb("#cf222e")
    amber_rgb = _hex_to_rgb("#d97706")
    green_rgb = _hex_to_rgb("#1a7f37")

    if remaining_seconds is None:
        return "#d0d7de"
    win = max(float(window_seconds or WINDOW_5H_SECONDS), 1.0)
    rem = max(0.0, float(remaining_seconds))
    # progress = 1.0 when about to reset (rem -> 0), 0.0 when full window remaining
    progress = max(0.0, min(1.0, 1.0 - (rem / win)))

    if progress <= 0.5:
        t = progress / 0.5
        rgb = tuple(red_rgb[i] + (amber_rgb[i] - red_rgb[i]) * t for i in range(3))
    else:
        t = (progress - 0.5) / 0.5
        rgb = tuple(amber_rgb[i] + (green_rgb[i] - amber_rgb[i]) * t for i in range(3))
    return _rgb_to_hex(*rgb)


def _parse_iso_ts(iso_str: Any) -> Optional[float]:
    if not iso_str:
        return None
    s = str(iso_str).strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def format_countdown_and_ratio(reset_iso: Any, window_seconds: float, now_ts: Optional[float] = None) -> Tuple[str, float, Optional[float]]:
    ts = _parse_iso_ts(reset_iso)
    if ts is None:
        return "--", 0.0, None
    cur_ts = now_ts if now_ts is not None else datetime.now(timezone.utc).timestamp()
    rem_sec = max(0.0, ts - cur_ts)
    if rem_sec <= 1.0:
        return "0m", 1.0, 0.0

    days = int(rem_sec // 86400)
    hours = int((rem_sec % 86400) // 3600)
    mins = int(math.ceil((rem_sec % 3600) / 60.0))
    if mins >= 60:
        hours += mins // 60
        mins = mins % 60
    if hours >= 24:
        days += hours // 24
        hours = hours % 24

    if days > 0:
        label = f"{days}d{hours}h" if hours > 0 else f"{days}d"
    elif hours > 0:
        label = f"{hours}h{mins}m" if mins > 0 else f"{hours}h"
    else:
        label = f"{max(1, mins)}m"

    win = max(float(window_seconds or WINDOW_5H_SECONDS), 1.0)
    ratio = max(0.05, min(1.0, 1.0 - (rem_sec / win)))
    return label, ratio, rem_sec


def _is_valid_quota_model(m: Dict[str, Any]) -> bool:
    if not isinstance(m, dict):
        return False
    name = str(m.get("name") or "").strip().lower()
    if not name or "disabled" in name:
        return False
    pct = m.get("percentage")
    if pct is None or isinstance(pct, bool):
        return False
    try:
        val = float(pct)
    except (TypeError, ValueError):
        return False
    return not (math.isnan(val) or math.isinf(val))


def _match_model_group_and_window(model_name: str, display_name: str, buckets: Dict[str, Any]) -> Tuple[str, float]:
    n = str(model_name or "").strip().lower()
    d = str(display_name or "").strip().lower()
    combined = f"{n} {d}"

    is_weekly = any(tok in combined for tok in ("weekly", "week", "7d", "168h", "long"))
    win_sec = float(WINDOW_WEEKLY_SECONDS if is_weekly else WINDOW_5H_SECONDS)

    if "gemini-web" in combined or "gemini web" in combined:
        return ("gemini-web:weekly" if is_weekly else "gemini-web:5h"), win_sec
    if "claude" in combined or n.startswith("3p"):
        return ("claude:weekly" if is_weekly else "claude:5h"), win_sec
    if "gemini" in combined:
        return ("gemini:weekly" if is_weekly else "gemini:5h"), win_sec

    # Fallback: pick first matching bucket key if present
    for k in buckets.keys():
        kl = str(k).lower()
        if is_weekly and ("weekly" in kl or "week" in kl):
            return str(k), win_sec
        if not is_weekly and ("5h" in kl or "short" in kl):
            return str(k), win_sec
    return (n or "model"), win_sec


def _short_model_label(display_name: str, name: str) -> str:
    raw = str(display_name or name or "").strip()
    cleaned = re.sub(r"\s*\([^)]*\)\s*", " ", raw).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned or raw


def _parse_valid_pct(val: Any) -> Optional[int]:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    if math.isnan(num) or math.isinf(num):
        return None
    return int(round(max(0.0, min(100.0, num))))


def _build_window_metric(
    pct_int: Optional[int],
    reset_iso: Any,
    window_seconds: float,
    now_ts: Optional[float] = None,
) -> Dict[str, Any]:
    cd_text, cd_ratio, rem_sec = format_countdown_and_ratio(reset_iso, window_seconds, now_ts=now_ts)
    cd_color = compute_cd_bar_color(rem_sec, window_seconds)
    if pct_int is None:
        label_text = f"--({cd_text})" if cd_text != "--" else "--"
        pct_text = "--"
        quota_ratio = 0.0
    else:
        label_text = f"{pct_int}%({cd_text})"
        pct_text = f"{pct_int}%"
        quota_ratio = max(0.0, min(1.0, pct_int / 100.0))
    return {
        "percentage": pct_int,
        "quota_ratio": quota_ratio,
        "cd_text": cd_text,
        "pct_text": pct_text,
        "cd_ratio": cd_ratio,
        "cd_color": cd_color,
        "label_text": label_text,
    }


CREDENTIAL_INVALID_DEBOUNCE_COUNT = 2
_RT_HARD_INVALID_HINTS = (
    "invalid_grant",
    "revoked",
    "unauthorized_client",
    "token has been expired",
    "refresh_token",
)


def _is_ag_rt_invalid(acc: Dict[str, Any]) -> bool:
    if not isinstance(acc, dict):
        return False
    if "refresh_token" in acc and not str(acc.get("refresh_token") or "").strip():
        return True
    rt_status = str(acc.get("rt_status") or "").strip().lower()
    if rt_status in ("invalid", "expired", "empty"):
        return True
    if bool(acc.get("ag_invalid_notified")):
        return True
    try:
        if int(acc.get("ag_fail_streak") or 0) >= CREDENTIAL_INVALID_DEBOUNCE_COUNT:
            return True
    except (TypeError, ValueError):
        pass
    last_err = str(acc.get("last_error") or "").strip().lower()
    if last_err:
        if any(hint in last_err for hint in _RT_HARD_INVALID_HINTS):
            return True
        if "oauth刷新" in last_err and ("400" in last_err or "401" in last_err):
            return True
    return False


def _is_web_cookie_invalid(acc: Dict[str, Any]) -> bool:
    if not isinstance(acc, dict):
        return False
    if "web_cookie" in acc and not str(acc.get("web_cookie") or "").strip():
        return True
    web_status = str(acc.get("web_cookie_status") or "").strip().lower()
    if web_status in ("invalid", "expired", "empty"):
        return True
    if bool(acc.get("web_invalid_notified")):
        return True
    try:
        if int(acc.get("web_fail_streak") or 0) >= CREDENTIAL_INVALID_DEBOUNCE_COUNT:
            return True
    except (TypeError, ValueError):
        pass
    return False


def is_model_credential_invalid(acc: Dict[str, Any], model_prefix: str) -> bool:
    key = str(model_prefix or "").strip().lower()
    if key == "gemini-web":
        return _is_web_cookie_invalid(acc)
    if key in ("gemini", "claude"):
        return _is_ag_rt_invalid(acc)
    return False


def build_overlay_snapshot(state: Dict[str, Any], now_ts: Optional[float] = None) -> List[Dict[str, Any]]:
    accounts = state.get("accounts") if isinstance(state, dict) else []
    if not isinstance(accounts, list):
        return []

    overlay_cfg = (
        state.get("overlay_config")
        if isinstance(state, dict) and isinstance(state.get("overlay_config"), dict)
        else {}
    )
    raw_acc_ids = overlay_cfg.get("account_ids")
    allowed_acc_ids = (
        {str(x).strip() for x in raw_acc_ids if str(x).strip()}
        if isinstance(raw_acc_ids, list)
        else None
    )
    raw_models = overlay_cfg.get("models")
    global_allowed_models = (
        {str(x).strip().lower() for x in raw_models if str(x).strip()}
        if isinstance(raw_models, list)
        else None
    )
    raw_acc_models = (
        overlay_cfg.get("account_models")
        if isinstance(overlay_cfg.get("account_models"), dict)
        else {}
    )

    if allowed_acc_ids is not None and len(allowed_acc_ids) == 0:
        return []

    active_account_id = str(state.get("active_account_id") or "").strip() if isinstance(state, dict) else ""
    active_email = str(state.get("active_email") or "").strip().lower() if isinstance(state, dict) else ""

    snapshots: List[Dict[str, Any]] = []
    for acc in accounts:
        if not isinstance(acc, dict):
            continue
        if not acc.get("enabled", True) or acc.get("missing"):
            continue
        email = str(acc.get("email") or "").strip()
        handle = format_account_handle(email)
        acc_id = str(acc.get("id") or email or handle)
        if allowed_acc_ids is not None and acc_id not in allowed_acc_ids and email not in allowed_acc_ids:
            continue

        acc_model_entry = raw_acc_models.get(acc_id)
        if acc_model_entry is None and email:
            acc_model_entry = raw_acc_models.get(email)
        if isinstance(acc_model_entry, list):
            acc_allowed_models: Optional[set[str]] = {
                str(x).strip().lower() for x in acc_model_entry if str(x).strip()
            }
        else:
            acc_allowed_models = global_allowed_models

        if acc_allowed_models is not None and len(acc_allowed_models) == 0:
            continue

        selected_models = [
            (prefix, disp_label)
            for prefix, disp_label in OVERLAY_MODELS
            if (acc_allowed_models is None or prefix in acc_allowed_models)
            and not is_model_credential_invalid(acc, prefix)
        ]
        if not selected_models:
            continue

        quota = acc.get("quota") if isinstance(acc.get("quota"), dict) else {}
        buckets = quota.get("buckets") if isinstance(quota.get("buckets"), dict) else {}
        reset_map = quota.get("bucket_reset_times") if isinstance(quota.get("bucket_reset_times"), dict) else {}
        raw_models_list = quota.get("models") if isinstance(quota.get("models"), list) else []

        # Optional model fallback if a bucket percentage wasn't explicitly set
        model_fallback_pct: Dict[str, int] = {}
        model_fallback_reset: Dict[str, str] = {}
        for m in raw_models_list:
            if not _is_valid_quota_model(m):
                continue
            m_name = str(m.get("name") or "").strip()
            m_disp = str(m.get("display_name") or m_name).strip()
            pct_v = _parse_valid_pct(m.get("percentage"))
            if pct_v is None:
                continue
            b_key, _ = _match_model_group_and_window(m_name, m_disp, buckets)
            if b_key and b_key not in model_fallback_pct:
                model_fallback_pct[b_key] = pct_v
                if m.get("reset_time"):
                    model_fallback_reset[b_key] = str(m.get("reset_time"))

        rows: List[Dict[str, Any]] = []
        for prefix, disp_label in selected_models:
            k5 = f"{prefix}:5h"
            kw = f"{prefix}:weekly"

            p5 = _parse_valid_pct(buckets.get(k5))
            if p5 is None and k5 in model_fallback_pct:
                p5 = model_fallback_pct[k5]

            pw = _parse_valid_pct(buckets.get(kw))
            if pw is None and kw in model_fallback_pct:
                pw = model_fallback_pct[kw]

            if p5 is None and pw is None:
                continue

            r5_iso = reset_map.get(k5) or model_fallback_reset.get(k5) or ""
            rw_iso = reset_map.get(kw) or model_fallback_reset.get(kw) or ""

            m5 = _build_window_metric(p5, r5_iso, WINDOW_5H_SECONDS, now_ts=now_ts)
            mw = _build_window_metric(pw, rw_iso, WINDOW_WEEKLY_SECONDS, now_ts=now_ts)
            m_color = resolve_model_bar_color(prefix, disp_label)

            rows.append({
                "key": prefix,
                "name": prefix,
                "display_name": disp_label,
                "model_color": m_color,
                "h5": m5,
                "w1": mw,
                # Keep representative top-level fields for compatibility
                "percentage": p5 if p5 is not None else pw,
                "quota_ratio": m5["quota_ratio"] if p5 is not None else mw["quota_ratio"],
                "cd_text": m5["cd_text"] if p5 is not None else mw["cd_text"],
                "cd_ratio": m5["cd_ratio"] if p5 is not None else mw["cd_ratio"],
                "cd_color": m5["cd_color"] if p5 is not None else mw["cd_color"],
            })

        if rows:
            is_active = bool(
                acc.get("is_active")
                or (active_account_id and acc_id == active_account_id)
                or (active_email and email.lower() == active_email)
            )
            snapshots.append({
                "id": acc_id,
                "email": email,
                "handle": handle,
                "is_active": is_active,
                "rows": rows,
            })

    return snapshots


def fetch_overlay_state_from_api(
    api_base: str,
    etag: Optional[str] = None,
    timeout: float = 2.5,
) -> Tuple[Optional[Dict[str, Any]], Optional[str], bool]:
    """
    Fetch compact overlay state with ETag conditional GET.
    Returns (state_dict_or_none, new_etag, not_modified).
    Falls back to /api/state if /api/overlay/state is unavailable (404).
    """
    url = api_base.rstrip("/") + "/api/overlay/state"
    headers = {"Accept": "application/json"}
    if etag:
        headers["If-None-Match"] = etag
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            new_etag = resp.headers.get("ETag") or etag
            raw = resp.read().decode("utf-8", errors="replace")
            data = json.loads(raw)
            return (data if isinstance(data, dict) else None), new_etag, False
    except urllib.error.HTTPError as exc:
        if exc.code == 304:
            return None, etag, True
        if exc.code == 404:
            fallback = fetch_state_from_api(api_base, timeout=timeout)
            return fallback, None, False
        return None, etag, False
    except (urllib.error.URLError, TimeoutError, ValueError, OSError):
        return None, etag, False


def fetch_state_from_api(api_base: str, timeout: float = 2.5) -> Optional[Dict[str, Any]]:
    url = api_base.rstrip("/") + "/api/state"
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            data = json.loads(raw)
            return data if isinstance(data, dict) else None
    except (urllib.error.URLError, TimeoutError, ValueError, OSError):
        return None


def get_visible_monitor_rects() -> List[Tuple[int, int, int, int]]:
    """Return active monitor bounding rects [(left, top, right, bottom), ...] on Windows."""
    if sys.platform != "win32":
        return []
    try:
        from ctypes import wintypes

        rects: List[Tuple[int, int, int, int]] = []

        MONITORENUMPROC = ctypes.WINFUNCTYPE(
            wintypes.BOOL,
            wintypes.HMONITOR,
            wintypes.HDC,
            ctypes.POINTER(wintypes.RECT),
            wintypes.LPARAM,
        )

        def _cb(_hmon, _hdc, lprc, _lparam):
            r = lprc.contents
            if r.right > r.left and r.bottom > r.top:
                rects.append((int(r.left), int(r.top), int(r.right), int(r.bottom)))
            return True

        user32 = ctypes.windll.user32
        user32.EnumDisplayMonitors(0, 0, MONITORENUMPROC(_cb), 0)
        return rects
    except Exception:
        return []


def ensure_position_visible(
    x: int,
    y: int,
    monitor_rects: Optional[List[Tuple[int, int, int, int]]] = None,
    win_w: int = 240,
    win_h: int = 120,
    default_offset: int = 40,
) -> Tuple[int, int, bool]:
    """
    Ensure the overlay titlebar area is visible on at least one active monitor.
    Returns (safe_x, safe_y, was_clamped). Preserves negative coordinates when a
    left/top secondary monitor actually covers that area.
    """
    rects = get_visible_monitor_rects() if monitor_rects is None else list(monitor_rects)
    if not rects:
        return int(x), int(y), False

    wx1, wy1 = int(x), int(y)
    wx2, wy2 = wx1 + max(80, int(win_w)), wy1 + max(28, min(40, int(win_h)))
    min_overlap_x = 40
    min_overlap_y = 16

    for left, top, right, bottom in rects:
        ox = min(wx2, right) - max(wx1, left)
        oy = min(wy2, bottom) - max(wy1, top)
        if ox >= min_overlap_x and oy >= min_overlap_y:
            return wx1, wy1, False

    # Pick primary monitor (contains (0, 0)), otherwise first monitor
    primary = rects[0]
    for rect in rects:
        if rect[0] <= 0 < rect[2] and rect[1] <= 0 < rect[3]:
            primary = rect
            break
    safe_x = primary[0] + int(default_offset)
    safe_y = primary[1] + int(default_offset)
    return safe_x, safe_y, True


def post_geometry_to_api(
    api_base: str,
    x: int,
    y: int,
    alpha: Optional[float] = None,
    label_mode: Optional[str] = None,
    theme: Optional[str] = None,
    timeout: float = 1.5,
) -> None:
    url = api_base.rstrip("/") + "/api/overlay/geometry"
    payload: Dict[str, Any] = {"x": int(x), "y": int(y)}
    if alpha is not None:
        payload["alpha"] = float(alpha)
    if label_mode is not None:
        payload["label_mode"] = normalize_label_mode(label_mode)
    if theme is not None:
        payload["theme"] = normalize_theme(theme)
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout):
            pass
    except Exception:
        pass


def post_switch_account_to_api(
    api_base: str,
    account_id: str,
    email: str = "",
    restart: bool = True,
    timeout: float = 30.0,
) -> Tuple[bool, str]:
    url = api_base.rstrip("/") + "/api/accounts/switch"
    payload: Dict[str, Any] = {
        "account_id": str(account_id or "").strip() or None,
        "email": str(email or "").strip() or None,
        "restart": bool(restart),
    }
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            data = json.loads(raw) if raw else {}
            if isinstance(data, dict) and data.get("launch_error"):
                return False, str(data["launch_error"])
            return True, ""
    except urllib.error.HTTPError as exc:
        try:
            detail = exc.read().decode("utf-8", errors="replace")
        except Exception:
            detail = str(exc)
        return False, detail or f"HTTP {exc.code}"
    except Exception as exc:
        return False, str(exc)


def post_toggle_to_api(api_base: str, enabled: bool, timeout: float = 1.5) -> None:
    url = api_base.rstrip("/") + "/api/overlay/toggle"
    body = json.dumps({"enabled": bool(enabled)}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout):
            pass
    except Exception:
        pass


class QuotaOverlayApp:
    """
    Transparent, frameless, always-on-top desktop overlay showing account handles,
    4-bar model quota/countdown visuals (5h left, 1w right; thick quota bar above
    thin countdown bar), collapse (-/+) and close (x) controls, and incremental updates.
    """

    PANEL_BG = "#1b1f2a"
    HEADER_BG = "#232938"
    PANEL_BORDER = "#3a425a"
    DIVIDER_COLOR = "#2c3345"
    BAR_TRACK = "#2f374a"
    BTN_HOVER_BG = "#323a50"
    CLOSE_HOVER_BG = "#cf222e"
    ACCENT = "#4c9aff"
    TEXT_LIGHT = "#ffffff"
    TEXT_DARK = "#1f2328"
    TEXT_PRIMARY = "#e6eaf2"
    TEXT_MUTED = "#8b95ab"
    FONT_FAMILY = "Microsoft YaHei UI"

    LABEL_COL_W = 66
    QUOTA_BAR_W = 72
    QUOTA_BAR_H = 14
    CD_BAR_H = 3
    MIN_ALPHA = 0.25
    MAX_ALPHA = 1.0
    ALPHA_STEP = 0.1

    @staticmethod
    def clamp_alpha(alpha: Any) -> float:
        try:
            val = float(alpha)
        except (TypeError, ValueError):
            return 0.92
        if math.isnan(val) or math.isinf(val):
            return 0.92
        return round(max(QuotaOverlayApp.MIN_ALPHA, min(QuotaOverlayApp.MAX_ALPHA, val)), 2)

    def __init__(
        self,
        api_base: str,
        init_x: int = 40,
        init_y: int = 40,
        poll_ms: int = 30000,
        init_alpha: float = 0.92,
        init_label_mode: str = "both",
        init_theme: str = "dark",
    ) -> None:
        self._theme = normalize_theme(init_theme)
        self._apply_theme_colors(self._theme)
        self.api_base = api_base
        self.poll_ms = max(1000, int(poll_ms))
        self.drag_start_x = 0
        self.drag_start_y = 0
        self._press_root_x = 0
        self._press_root_y = 0
        self._drag_moved = False
        self._geom_save_after_id: Optional[str] = None
        self._collapsed = False
        self._alpha = self.clamp_alpha(init_alpha)
        self._label_mode = normalize_label_mode(init_label_mode)
        self._last_snapshots: Optional[List[Dict[str, Any]]] = None
        self._last_raw_state: Optional[Dict[str, Any]] = None
        self._last_state_etag: Optional[str] = None
        self._tick_count: int = 0
        self._stop_event = threading.Event()
        self._sse_thread: Optional[threading.Thread] = None
        self._structure_sig: Optional[str] = None
        self._empty_mode: Optional[bool] = None
        # Maps (acc_id, row_key) -> widget/canvas item references & last applied values
        self._row_widgets: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self._last_metric_state: Dict[Tuple[str, str, str], Tuple[Any, ...]] = {}

        self.root = tk.Tk()
        self.root.title("Antigravity Quota Overlay")
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.root.configure(bg=self.PANEL_BG)

        self.apply_alpha(self._alpha)
        safe_x, safe_y, was_clamped = ensure_position_visible(int(init_x), int(init_y))
        self.root.geometry(f"+{safe_x}+{safe_y}")
        if was_clamped:
            self.root.after(300, self._schedule_geometry_save)

        self.container = tk.Frame(
            self.root,
            bg=self.PANEL_BG,
            highlightbackground=self.PANEL_BORDER,
            highlightthickness=1,
        )
        self.container.pack(fill=tk.BOTH, expand=True)

        self._build_top_bar()
        self.body_frame = tk.Frame(self.container, bg=self.PANEL_BG, padx=6, pady=4)
        self.body_frame.pack(fill=tk.BOTH, expand=True)

        self._bind_drag_recursive(self.container)
        self.refresh_once()
        self._start_sse_listener()
        self._schedule_tick()

    def apply_alpha(self, alpha: Any) -> float:
        clamped = self.clamp_alpha(alpha)
        self._alpha = clamped
        try:
            self.root.attributes("-alpha", clamped)
        except tk.TclError:
            pass
        if hasattr(self, "_alpha_lbl"):
            try:
                self._alpha_lbl.configure(text=f"{int(round(clamped * 100))}%")
            except tk.TclError:
                pass
        return clamped

    def adjust_alpha(self, delta: float) -> float:
        clamped = self.apply_alpha(self._alpha + delta)
        self._schedule_geometry_save()
        return clamped

    def _schedule_geometry_save(self) -> None:
        try:
            x = self.root.winfo_x()
            y = self.root.winfo_y()
        except tk.TclError:
            return
        alpha = self._alpha
        label_mode = getattr(self, "_label_mode", "both")
        theme = getattr(self, "_theme", "dark")
        if self._geom_save_after_id:
            try:
                self.root.after_cancel(self._geom_save_after_id)
            except tk.TclError:
                pass
        self._geom_save_after_id = self.root.after(
            200,
            lambda: post_geometry_to_api(
                self.api_base, x, y, alpha=alpha, label_mode=label_mode, theme=theme
            ),
        )

    def _apply_theme_colors(self, theme: str) -> None:
        for key, val in THEME_COLORS[normalize_theme(theme)].items():
            setattr(self, key, val)

    def _make_icon_btn(
        self,
        parent: tk.Misc,
        text: str,
        command: Any,
        font_size: int = 8,
        padx: int = 4,
        hover_bg: Optional[str] = None,
        hover_fg: Optional[str] = None,
        bold: bool = True,
    ) -> tk.Label:
        h_bg = hover_bg or self.BTN_HOVER_BG
        h_fg = hover_fg or self.TEXT_PRIMARY
        lbl = tk.Label(
            parent,
            text=text,
            bg=self.HEADER_BG,
            fg=self.TEXT_MUTED,
            font=(self.FONT_FAMILY, font_size, "bold" if bold else "normal"),
            padx=padx,
            pady=1,
            cursor="hand2",
        )
        lbl.bind("<Enter>", lambda _e: lbl.configure(fg=h_fg, bg=h_bg))
        lbl.bind("<Leave>", lambda _e: lbl.configure(fg=self.TEXT_MUTED, bg=self.HEADER_BG))
        lbl.bind("<ButtonRelease-1>", lambda _e: command() if not self._drag_moved else None)
        return lbl

    def _build_top_bar(self) -> None:
        top_bar = tk.Frame(self.container, bg=self.HEADER_BG, padx=6, pady=2)
        top_bar.pack(anchor="nw", fill=tk.X)

        tk.Label(
            top_bar,
            text="●",
            bg=self.HEADER_BG,
            fg=self.ACCENT,
            font=(self.FONT_FAMILY, 7),
        ).pack(side=tk.LEFT)
        title_lbl = tk.Label(
            top_bar,
            text="Quota",
            bg=self.HEADER_BG,
            fg=self.TEXT_PRIMARY,
            font=(self.FONT_FAMILY, 8, "bold"),
            padx=3,
            cursor="hand2",
        )
        title_lbl.pack(side=tk.LEFT)
        title_lbl.bind("<Enter>", lambda _e: title_lbl.configure(fg=self.ACCENT))
        title_lbl.bind("<Leave>", lambda _e: title_lbl.configure(fg=self.TEXT_PRIMARY))
        title_lbl.bind(
            "<ButtonRelease-1>",
            lambda _e: self.open_workbench_page() if not self._drag_moved else None,
        )

        close_btn = self._make_icon_btn(
            top_bar, "✕", self.close_overlay, hover_bg=self.CLOSE_HOVER_BG, hover_fg=self.TEXT_LIGHT
        )
        close_btn.pack(side=tk.RIGHT, padx=(2, 0))

        self._collapse_btn = self._make_icon_btn(top_bar, "-", self.toggle_collapse, font_size=9)
        self._collapse_btn.pack(side=tk.RIGHT)

        alpha_inc_btn = self._make_icon_btn(
            top_bar, "+", lambda: self.adjust_alpha(self.ALPHA_STEP), font_size=8, padx=3
        )
        alpha_inc_btn.pack(side=tk.RIGHT)

        self._alpha_lbl = tk.Label(
            top_bar,
            text=f"{int(round(self._alpha * 100))}%",
            bg=self.HEADER_BG,
            fg=self.TEXT_MUTED,
            font=(self.FONT_FAMILY, 7),
            padx=1,
        )
        self._alpha_lbl.pack(side=tk.RIGHT)

        alpha_dec_btn = self._make_icon_btn(
            top_bar, "−", lambda: self.adjust_alpha(-self.ALPHA_STEP), font_size=8, padx=3
        )
        alpha_dec_btn.pack(side=tk.RIGHT)

        self._mode_btn = self._make_icon_btn(
            top_bar,
            "mode",
            self.cycle_mode,
            font_size=7,
            padx=5,
            bold=False,
        )
        self._mode_btn.pack(side=tk.RIGHT, padx=(0, 4))

        tk.Frame(self.container, bg=self.DIVIDER_COLOR, height=1).pack(fill=tk.X)

    def set_label_mode(self, mode: Any, save: bool = True) -> str:
        self._label_mode = normalize_label_mode(mode)
        # Force every bar to repaint with the new label text
        self._last_metric_state.clear()
        if self._last_snapshots:
            self._apply_snapshot_incremental(self._last_snapshots)
        if save:
            self._schedule_geometry_save()
        return self._label_mode

    def cycle_label_mode(self) -> str:
        return self.set_label_mode(next_label_mode(getattr(self, "_label_mode", "both")))

    def set_theme(self, theme: Any, save: bool = True) -> str:
        self._theme = normalize_theme(theme)
        self._apply_theme_colors(self._theme)
        self.root.configure(bg=self.PANEL_BG)
        self.container.configure(bg=self.PANEL_BG, highlightbackground=self.PANEL_BORDER)
        for child in self.container.winfo_children():
            child.destroy()
        self._build_top_bar()
        self.body_frame = tk.Frame(self.container, bg=self.PANEL_BG, padx=6, pady=4)
        if self._collapsed:
            self._collapse_btn.configure(text="+")
        else:
            self.body_frame.pack(fill=tk.BOTH, expand=True)
        self._row_widgets.clear()
        self._last_metric_state.clear()
        self._structure_sig = None
        self._empty_mode = None
        if self._last_snapshots is not None:
            self._apply_snapshot_incremental(self._last_snapshots)
        self._bind_drag_recursive(self.container)
        self.apply_alpha(self._alpha)
        if save:
            self._schedule_geometry_save()
        return self._theme

    def cycle_mode(self) -> Tuple[str, str]:
        """One click on 'mode': step through every label mode, then flip theme, endlessly."""
        theme, mode = next_mode_state(getattr(self, "_theme", "dark"), getattr(self, "_label_mode", "both"))
        if theme != getattr(self, "_theme", "dark"):
            self._label_mode = mode
            self.set_theme(theme)
        else:
            self.set_label_mode(mode)
        return theme, mode

    def toggle_collapse(self) -> None:
        self._collapsed = not self._collapsed
        if self._collapsed:
            self.body_frame.pack_forget()
            self._collapse_btn.configure(text="+")
        else:
            self.body_frame.pack(fill=tk.BOTH, expand=True)
            self._collapse_btn.configure(text="-")
        self._bind_drag_recursive(self.container)

    def open_workbench_page(self) -> None:
        url = str(getattr(self, "api_base", "") or "http://127.0.0.1:63721").strip()
        if url:
            webbrowser.open(url)

    def confirm_and_switch_account(self, account_id: str, email: str) -> bool:
        target = str(email or account_id or "").strip()
        if not target:
            return False
        ok = messagebox.askyesno(
            "切换账号",
            f"确定切入账号 {target} 并重启 Antigravity？",
            parent=getattr(self, "root", None),
        )
        if not ok:
            return False

        def _worker() -> None:
            success, err = post_switch_account_to_api(
                self.api_base, account_id=account_id, email=email, restart=True
            )
            if not success and err:
                try:
                    self.root.after(
                        0,
                        lambda m=err: messagebox.showerror(
                            "切号失败",
                            f"切入账号 {target} 失败：\n{m}",
                            parent=self.root,
                        ),
                    )
                except tk.TclError:
                    pass

        threading.Thread(target=_worker, name="overlay-switch-account", daemon=True).start()
        return True

    def close_overlay(self) -> None:
        if hasattr(self, "_stop_event") and self._stop_event is not None:
            self._stop_event.set()
        post_toggle_to_api(self.api_base, False)
        try:
            self.root.destroy()
        except tk.TclError:
            pass

    def _bind_drag_recursive(self, widget: tk.Misc) -> None:
        widget.bind("<ButtonPress-1>", self._on_drag_start, add="+")
        widget.bind("<B1-Motion>", self._on_drag_move, add="+")
        widget.bind("<ButtonRelease-1>", self._on_drag_end, add="+")
        for child in widget.winfo_children():
            self._bind_drag_recursive(child)

    def _on_drag_start(self, event: tk.Event) -> None:
        self.drag_start_x = event.x_root - self.root.winfo_x()
        self.drag_start_y = event.y_root - self.root.winfo_y()
        self._press_root_x = event.x_root
        self._press_root_y = event.y_root
        self._drag_moved = False

    def _on_drag_move(self, event: tk.Event) -> None:
        if not self._drag_moved:
            if max(abs(event.x_root - self._press_root_x), abs(event.y_root - self._press_root_y)) <= 3:
                return
            self._drag_moved = True
        nx = event.x_root - self.drag_start_x
        ny = event.y_root - self.drag_start_y
        self.root.geometry(f"+{nx}+{ny}")

    def _on_drag_end(self, _event: tk.Event) -> None:
        if self._drag_moved:
            self._schedule_geometry_save()

    def _on_bar_click(self, _event: tk.Event) -> None:
        if getattr(self, "_drag_moved", False):
            return
        self.cycle_label_mode()

    @staticmethod
    def _compute_structure_sig(snapshots: List[Dict[str, Any]]) -> str:
        structure = [
            (
                str(snap.get("id") or snap.get("handle") or ""),
                str(snap.get("handle") or ""),
                bool(snap.get("is_active")),
                [str(r.get("key") or r.get("name") or "") for r in (snap.get("rows") or [])],
            )
            for snap in snapshots
        ]
        return json.dumps(structure, ensure_ascii=False)

    def _create_bar_pair(self, parent: tk.Misc) -> Dict[str, Any]:
        col = tk.Frame(parent, bg=self.PANEL_BG)
        col.pack(side=tk.LEFT, padx=(0, 2))

        q_canvas = tk.Canvas(
            col,
            width=self.QUOTA_BAR_W,
            height=self.QUOTA_BAR_H,
            bg=self.BAR_TRACK,
            highlightthickness=0,
            bd=0,
        )
        q_canvas.pack(anchor="w")
        q_canvas.configure(cursor="hand2")
        q_canvas.bind("<ButtonRelease-1>", self._on_bar_click, add="+")
        q_text = q_canvas.create_text(
            self.QUOTA_BAR_W // 2,
            self.QUOTA_BAR_H // 2,
            text="",
            fill=self.TEXT_DARK,
            font=(self.FONT_FAMILY, 7, "bold"),
        )

        # Clipped child canvas overlays [0, fill_q] with fill color + contrasting text,
        # giving pixel-exact dual-tone text across the fill/track boundary.
        q_fill_canvas = tk.Canvas(
            q_canvas,
            width=0,
            height=self.QUOTA_BAR_H,
            bg=self.BAR_TRACK,
            highlightthickness=0,
            bd=0,
        )
        q_fill_canvas.configure(cursor="hand2")
        q_fill_canvas.bind("<ButtonRelease-1>", self._on_bar_click, add="+")
        q_fill_text = q_fill_canvas.create_text(
            self.QUOTA_BAR_W // 2,
            self.QUOTA_BAR_H // 2,
            text="",
            fill=self.TEXT_LIGHT,
            font=(self.FONT_FAMILY, 7, "bold"),
        )

        cd_canvas = tk.Canvas(
            col,
            width=self.QUOTA_BAR_W,
            height=self.CD_BAR_H,
            bg=self.BAR_TRACK,
            highlightthickness=0,
            bd=0,
        )
        cd_canvas.pack(anchor="w")
        cd_rect = cd_canvas.create_rectangle(0, 0, 0, self.CD_BAR_H, fill=self.BAR_TRACK, outline="")

        return {
            "q_canvas": q_canvas,
            "q_rect": None,
            "q_text": q_text,
            "q_fill_canvas": q_fill_canvas,
            "q_fill_text": q_fill_text,
            "cd_canvas": cd_canvas,
            "cd_rect": cd_rect,
        }

    def _update_bar_pair(
        self,
        widgets: Dict[str, Any],
        state_key: Tuple[str, str, str],
        metric: Dict[str, Any],
        model_color: str,
    ) -> None:
        q_ratio = max(0.0, min(1.0, float(metric.get("quota_ratio", 0.0))))
        cd_ratio = max(0.0, min(1.0, float(metric.get("cd_ratio", 0.0))))
        cd_color = str(metric.get("cd_color") or self.BAR_TRACK)
        label_text = compose_bar_label(metric, getattr(self, "_label_mode", "both"))
        fill_text_color, track_text_color = resolve_bar_split_text_colors(
            model_color,
            track_color=self.BAR_TRACK,
            light_text=self.TEXT_LIGHT,
            dark_text=self.TEXT_DARK,
        )

        cur_sig = (
            round(q_ratio, 4),
            model_color,
            round(cd_ratio, 4),
            cd_color,
            label_text,
            fill_text_color,
            track_text_color,
        )
        prev_sig = self._last_metric_state.get(state_key)
        if prev_sig == cur_sig:
            return
        self._last_metric_state[state_key] = cur_sig

        q_canvas: tk.Canvas = widgets["q_canvas"]
        q_rect = widgets.get("q_rect")
        q_text: int = widgets["q_text"]
        q_fill_canvas = widgets.get("q_fill_canvas")
        q_fill_text = widgets.get("q_fill_text")
        cd_canvas: tk.Canvas = widgets["cd_canvas"]
        cd_rect: int = widgets["cd_rect"]

        fill_q = int(round(self.QUOTA_BAR_W * q_ratio))
        if q_ratio > 0 and fill_q < 1:
            fill_q = 1

        if q_fill_canvas is not None and q_fill_text is not None:
            q_canvas.itemconfig(q_text, text=label_text, fill=track_text_color)
            if fill_q > 0:
                q_fill_canvas.configure(bg=model_color)
                q_fill_canvas.itemconfig(q_fill_text, text=label_text, fill=fill_text_color)
                q_fill_canvas.place(x=0, y=0, width=fill_q, height=self.QUOTA_BAR_H)
            else:
                q_fill_canvas.place_forget()
        else:
            text_color = resolve_bar_label_color(
                q_ratio,
                model_color,
                track_color=self.BAR_TRACK,
                bar_width=self.QUOTA_BAR_W,
                light_text=self.TEXT_LIGHT,
                dark_text=self.TEXT_DARK,
            )
            if q_rect is not None:
                q_canvas.coords(q_rect, 0, 0, fill_q, self.QUOTA_BAR_H)
                q_canvas.itemconfig(q_rect, fill=model_color if fill_q > 0 else self.BAR_TRACK)
            q_canvas.itemconfig(q_text, text=label_text, fill=text_color)
            q_canvas.tag_raise(q_text)

        fill_c = int(round(self.QUOTA_BAR_W * cd_ratio))
        if cd_ratio > 0 and fill_c < 1:
            fill_c = 1
        cd_canvas.coords(cd_rect, 0, 0, fill_c, self.CD_BAR_H)
        cd_canvas.itemconfig(cd_rect, fill=cd_color if fill_c > 0 else self.BAR_TRACK)

    def _rebuild_structure(self, snapshots: List[Dict[str, Any]]) -> None:
        for child in self.body_frame.winfo_children():
            child.destroy()
        self._row_widgets.clear()
        self._last_metric_state.clear()

        panel_fg = self.TEXT_PRIMARY
        muted_fg = self.TEXT_MUTED

        if not snapshots:
            self._empty_mode = True
            lbl = tk.Label(
                self.body_frame,
                text="暂无可用额度数据",
                bg=self.PANEL_BG,
                fg=muted_fg,
                font=(self.FONT_FAMILY, 7),
                pady=2,
            )
            lbl.pack(anchor="w")
            self._bind_drag_recursive(self.container)
            return

        self._empty_mode = False
        for idx, snap in enumerate(snapshots):
            if idx > 0:
                tk.Frame(self.body_frame, bg=self.DIVIDER_COLOR, height=1).pack(fill=tk.X, pady=2)

            acc_id = str(snap.get("id") or snap.get("handle") or "")
            acc_email = str(snap.get("email") or snap.get("handle") or "")
            is_active = bool(snap.get("is_active"))
            acc_block = tk.Frame(self.body_frame, bg=self.PANEL_BG)
            acc_block.pack(anchor="nw", fill=tk.X)

            top_row = tk.Frame(acc_block, bg=self.PANEL_BG)
            top_row.pack(fill=tk.X)

            header_box = tk.Frame(
                top_row,
                width=self.LABEL_COL_W,
                height=15,
                bg=self.PANEL_BG,
            )
            header_box.pack_propagate(False)
            header_box.pack(side=tk.LEFT)

            active_dot = None
            if is_active:
                active_dot_fg = "#3fb950" if getattr(self, "_theme", "dark") == "dark" else "#1a7f37"
                active_dot = tk.Label(
                    header_box,
                    text="●",
                    bg=self.PANEL_BG,
                    fg=active_dot_fg,
                    font=(self.FONT_FAMILY, 6),
                    padx=0,
                    pady=0,
                    cursor="hand2",
                )
                # Pack RIGHT before header so the active dot reserves non-overlapping space
                # and cannot be clipped by long handles or erased when header repaints on hover
                active_dot.pack(side=tk.RIGHT, padx=(1, 2))

            header = tk.Label(
                header_box,
                text=snap["handle"],
                bg=self.PANEL_BG,
                fg=panel_fg,
                font=(self.FONT_FAMILY, 7, "bold"),
                anchor="w",
                padx=0,
                pady=0,
                cursor="hand2",
            )
            header.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

            hover_targets = [header_box, header] + ([active_dot] if active_dot is not None else [])
            for w in hover_targets:
                w.bind("<Enter>", lambda _e, lbl=header: lbl.configure(fg=self.ACCENT))
                w.bind("<Leave>", lambda _e, lbl=header, fg=panel_fg: lbl.configure(fg=fg))
                w.bind(
                    "<ButtonRelease-1>",
                    lambda _e, aid=acc_id, em=acc_email: (
                        self.confirm_and_switch_account(aid, em) if not self._drag_moved else None
                    ),
                )

            for col_text, pad_r in (("5h", 2), ("1w", 0)):
                hdr_box = tk.Frame(
                    top_row,
                    width=self.QUOTA_BAR_W,
                    height=15,
                    bg=self.PANEL_BG,
                )
                hdr_box.pack_propagate(False)
                hdr_box.pack(side=tk.LEFT, padx=(0, pad_r))
                tk.Label(
                    hdr_box,
                    text=col_text,
                    bg=self.PANEL_BG,
                    fg=muted_fg,
                    font=(self.FONT_FAMILY, 7),
                    anchor="center",
                ).pack(expand=True, fill=tk.BOTH)

            for row in snap["rows"]:
                row_key = str(row.get("key") or row.get("name") or "")
                r_frame = tk.Frame(acc_block, bg=self.PANEL_BG)
                r_frame.pack(fill=tk.X, pady=(1, 0))

                base_color = str(row.get("model_color") or resolve_model_bar_color(row_key, row.get("display_name", "")))
                label_fg = (
                    resolve_label_tint(row_key, base_color)
                    if getattr(self, "_theme", "dark") == "dark"
                    else base_color
                )

                name_box = tk.Frame(
                    r_frame,
                    width=self.LABEL_COL_W,
                    height=self.QUOTA_BAR_H + self.CD_BAR_H,
                    bg=self.PANEL_BG,
                )
                name_box.pack_propagate(False)
                name_box.pack(side=tk.LEFT)
                name_lbl = tk.Label(
                    name_box,
                    text=row["display_name"],
                    bg=self.PANEL_BG,
                    fg=label_fg,
                    font=(self.FONT_FAMILY, 7, "bold"),
                    anchor="w",
                    padx=0,
                    pady=0,
                )
                name_lbl.pack(fill=tk.BOTH, expand=True)

                pair_5h = self._create_bar_pair(r_frame)
                pair_1w = self._create_bar_pair(r_frame)
                self._row_widgets[(acc_id, row_key)] = {
                    "h5": pair_5h,
                    "w1": pair_1w,
                }

        self._bind_drag_recursive(self.container)

    def _apply_snapshot_incremental(self, snapshots: List[Dict[str, Any]]) -> None:
        self._last_snapshots = snapshots
        new_sig = self._compute_structure_sig(snapshots)
        if new_sig != self._structure_sig or self._empty_mode is None:
            self._structure_sig = new_sig
            self._rebuild_structure(snapshots)

        for snap in snapshots:
            acc_id = str(snap.get("id") or snap.get("handle") or "")
            for row in snap.get("rows") or []:
                row_key = str(row.get("key") or row.get("name") or "")
                w_pair = self._row_widgets.get((acc_id, row_key))
                if not w_pair:
                    continue
                model_color = str(row.get("model_color") or resolve_model_bar_color(row_key, row.get("display_name", "")))
                if isinstance(row.get("h5"), dict):
                    self._update_bar_pair(w_pair["h5"], (acc_id, row_key, "5h"), row["h5"], model_color)
                if isinstance(row.get("w1"), dict):
                    self._update_bar_pair(w_pair["w1"], (acc_id, row_key, "1w"), row["w1"], model_color)

    def _on_push_state(self, state: Dict[str, Any]) -> None:
        if not isinstance(state, dict):
            return
        self._last_raw_state = state
        snapshots = build_overlay_snapshot(state)
        self._apply_snapshot_incremental(snapshots)

    def _start_sse_listener(self) -> None:
        def _worker() -> None:
            url = self.api_base.rstrip("/") + "/api/overlay/events"
            backoff = 1.0
            while not self._stop_event.is_set():
                req = urllib.request.Request(
                    url,
                    headers={"Accept": "text/event-stream", "Cache-Control": "no-cache"},
                )
                try:
                    with urllib.request.urlopen(req, timeout=90.0) as resp:
                        backoff = 1.0
                        for raw_line in resp:
                            if self._stop_event.is_set():
                                return
                            line = raw_line.decode("utf-8", errors="replace").strip()
                            if not line.startswith("data:"):
                                continue
                            payload_str = line[5:].strip()
                            if not payload_str:
                                continue
                            try:
                                data = json.loads(payload_str)
                            except ValueError:
                                continue
                            if isinstance(data, dict):
                                try:
                                    self.root.after(0, lambda s=data: self._on_push_state(s))
                                except tk.TclError:
                                    return
                except Exception:
                    pass
                if self._stop_event.wait(backoff):
                    return
                backoff = min(10.0, backoff * 2.0)

        t = threading.Thread(target=_worker, name="overlay-sse-listener", daemon=True)
        self._sse_thread = t
        t.start()

    def _refresh_countdown_local(self) -> None:
        state = getattr(self, "_last_raw_state", None)
        if state is None:
            self.refresh_once()
            return
        snapshots = build_overlay_snapshot(state)
        self._apply_snapshot_incremental(snapshots)
        self._tick_count = getattr(self, "_tick_count", 0) + 1
        if self._tick_count % 2 == 1:
            try:
                self.root.attributes("-topmost", True)
            except tk.TclError:
                pass

    def refresh_once(self) -> None:
        state, new_etag, not_modified = fetch_overlay_state_from_api(
            self.api_base, etag=getattr(self, "_last_state_etag", None)
        )
        if not_modified:
            state = getattr(self, "_last_raw_state", None)
        elif state is not None:
            self._last_raw_state = state
            self._last_state_etag = new_etag
        if state is None:
            return
        snapshots = build_overlay_snapshot(state)
        self._apply_snapshot_incremental(snapshots)
        self._tick_count = getattr(self, "_tick_count", 0) + 1
        # Avoid hammering Win32 SetWindowPos every tick; re-assert topmost periodically.
        if self._tick_count % 6 == 1:
            self.root.attributes("-topmost", True)

    def _schedule_tick(self) -> None:
        def _tick() -> None:
            try:
                self._refresh_countdown_local()
            finally:
                self.root.after(self.poll_ms, _tick)

        self.root.after(self.poll_ms, _tick)

    def run(self) -> None:
        self.root.mainloop()


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Antigravity Quota Always-On-Top Overlay")
    parser.add_argument("--api-base", default="http://127.0.0.1:63721", help="Workbench API base URL")
    parser.add_argument("--x", type=int, default=40, help="Initial window X position")
    parser.add_argument("--y", type=int, default=40, help="Initial window Y position")
    parser.add_argument("--geometry-json", default="", help="Initial geometry JSON string, e.g. '{\"x\":40,\"y\":40}'")
    parser.add_argument("--alpha", type=float, default=0.92, help="Initial window opacity (0.25 - 1.0)")
    parser.add_argument("--poll-ms", type=int, default=30000, help="Local countdown refresh interval in milliseconds")
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> None:
    args = parse_args(argv)
    lock_handle = acquire_single_instance_lock()
    if lock_handle is None:
        return
    init_x = args.x
    init_y = args.y
    init_alpha = args.alpha
    init_label_mode = "both"
    init_theme = "dark"
    if args.geometry_json:
        try:
            geom = json.loads(args.geometry_json)
            if isinstance(geom, dict):
                if "x" in geom:
                    init_x = int(geom["x"])
                if "y" in geom:
                    init_y = int(geom["y"])
                if "alpha" in geom:
                    init_alpha = float(geom["alpha"])
                if "label_mode" in geom:
                    init_label_mode = normalize_label_mode(geom["label_mode"])
                if "theme" in geom:
                    init_theme = normalize_theme(geom["theme"])
        except (ValueError, TypeError):
            pass
    try:
        app = QuotaOverlayApp(
            api_base=args.api_base,
            init_x=init_x,
            init_y=init_y,
            poll_ms=args.poll_ms,
            init_alpha=init_alpha,
            init_label_mode=init_label_mode,
            init_theme=init_theme,
        )
        app.run()
    finally:
        release_single_instance_lock(lock_handle)


if __name__ == "__main__":
    main()
