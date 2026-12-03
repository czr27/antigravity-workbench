import base64
import ctypes
import json
import os
import sqlite3
import subprocess
import sys
import time
from ctypes import wintypes
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

CRED_TARGET_NAME = "gemini:antigravity"
CRED_USER_NAME = "antigravity"
CRED_TYPE_GENERIC = 1
CRED_PERSIST_LOCAL_MACHINE = 2
CRED_MAX_BLOB_SIZE = 5 * 512

DESKTOP_FALLBACK_FILE = "jetski-standalone-oauth-token"


# ==================== Windows Credential Manager (ctypes) ====================
if sys.platform == "win32":
    class _FILETIME(ctypes.Structure):
        _fields_ = [
            ("dwLowDateTime", wintypes.DWORD),
            ("dwHighDateTime", wintypes.DWORD),
        ]

    class _CREDENTIALW(ctypes.Structure):
        _fields_ = [
            ("Flags", wintypes.DWORD),
            ("Type", wintypes.DWORD),
            ("TargetName", wintypes.LPWSTR),
            ("Comment", wintypes.LPWSTR),
            ("LastWritten", _FILETIME),
            ("CredentialBlobSize", wintypes.DWORD),
            ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
            ("Persist", wintypes.DWORD),
            ("AttributeCount", wintypes.DWORD),
            ("Attributes", ctypes.c_void_p),
            ("TargetAlias", wintypes.LPWSTR),
            ("UserName", wintypes.LPWSTR),
        ]

    _advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    _advapi32.CredWriteW.argtypes = [ctypes.POINTER(_CREDENTIALW), wintypes.DWORD]
    _advapi32.CredWriteW.restype = wintypes.BOOL
    _advapi32.CredReadW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.POINTER(_CREDENTIALW)),
    ]
    _advapi32.CredReadW.restype = wintypes.BOOL
    _advapi32.CredFree.argtypes = [ctypes.c_void_p]
    _advapi32.CredFree.restype = None


def write_windows_credential(payload_json: str) -> None:
    if sys.platform != "win32":
        raise RuntimeError("Windows Credential Manager is only supported on Windows")
    raw = payload_json.encode("utf-8")
    if len(raw) > CRED_MAX_BLOB_SIZE:
        raise ValueError("ANTIGRAVITY_WINDOWS_CREDENTIAL_TOO_LARGE")

    buf = (ctypes.c_ubyte * len(raw)).from_buffer_copy(raw)
    cred = _CREDENTIALW()
    cred.Flags = 0
    cred.Type = CRED_TYPE_GENERIC
    cred.TargetName = CRED_TARGET_NAME
    cred.Comment = None
    cred.CredentialBlobSize = len(raw)
    cred.CredentialBlob = buf
    cred.Persist = CRED_PERSIST_LOCAL_MACHINE
    cred.AttributeCount = 0
    cred.Attributes = None
    cred.TargetAlias = None
    cred.UserName = CRED_USER_NAME

    ok = _advapi32.CredWriteW(ctypes.byref(cred), 0)
    if not ok:
        err = ctypes.get_last_error()
        raise OSError(err, f"CredWriteW failed (winerror={err})")


def read_windows_credential() -> Optional[str]:
    if sys.platform != "win32":
        return None
    pcred = ctypes.POINTER(_CREDENTIALW)()
    ok = _advapi32.CredReadW(CRED_TARGET_NAME, CRED_TYPE_GENERIC, 0, ctypes.byref(pcred))
    if not ok:
        return None
    try:
        cred = pcred.contents
        size = int(cred.CredentialBlobSize)
        if size <= 0 or not cred.CredentialBlob:
            return None
        raw = bytes(cred.CredentialBlob[:size])
        # Windows credential blob may be UTF-8 (Antigravity 2.x) or UTF-16LE
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            return raw.decode("utf-16-le", errors="ignore")
    finally:
        _advapi32.CredFree(pcred)


def build_credential_payload(
    access_token: str,
    refresh_token: str,
    expiry_timestamp: int,
    id_token: Optional[str] = None,
) -> str:
    dt = datetime.fromtimestamp(expiry_timestamp, tz=timezone.utc)
    expiry_iso = dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    payload: Dict[str, Any] = {
        "token": {
            "access_token": access_token,
            "token_type": "Bearer",
            "refresh_token": refresh_token,
            "expiry": expiry_iso,
        },
        "auth_method": "consumer",
    }
    if id_token and id_token.strip():
        payload["id_token"] = id_token.strip()
    return json.dumps(payload, separators=(",", ":"))


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(str(tmp), str(path))


# ==================== Legacy state.vscdb Protobuf Injection ====================
def _encode_varint(value: int) -> bytes:
    buf = bytearray()
    v = int(value)
    while v >= 0x80:
        buf.append((v & 0x7F) | 0x80)
        v >>= 7
    buf.append(v)
    return bytes(buf)


def _encode_len_delim(field_num: int, data: bytes) -> bytes:
    return _encode_varint((field_num << 3) | 2) + _encode_varint(len(data)) + data


def _encode_string(field_num: int, value: str) -> bytes:
    return _encode_len_delim(field_num, value.encode("utf-8"))


def _encode_varint_field(field_num: int, value: int) -> bytes:
    return _encode_varint((field_num << 3) | 0) + _encode_varint(value)


def _create_oauth_info_proto(
    access_token: str, refresh_token: str, expiry: int, id_token: Optional[str] = None
) -> bytes:
    ts_msg = _encode_varint_field(1, expiry) + _encode_varint_field(2, 0)
    out = (
        _encode_string(1, access_token)
        + _encode_string(2, "Bearer")
        + _encode_string(3, refresh_token)
        + _encode_len_delim(4, ts_msg)
    )
    if id_token and id_token.strip():
        out += _encode_string(5, id_token.strip())
    return out


def _create_unified_topic_entry(sentinel_key: str, payload: bytes) -> bytes:
    row = _encode_string(1, base64.b64encode(payload).decode("ascii"))
    entry = _encode_string(1, sentinel_key) + _encode_len_delim(2, row)
    return _encode_len_delim(1, entry)


def _inject_legacy_state_dbs(
    access_token: str,
    refresh_token: str,
    expiry: int,
    email: str,
    id_token: Optional[str] = None,
) -> List[str]:
    injected: List[str] = []
    appdata = os.environ.get("APPDATA")
    if not appdata:
        return injected
    for folder in ("Antigravity IDE", "Antigravity"):
        db_path = Path(appdata) / folder / "User" / "globalStorage" / "state.vscdb"
        if not db_path.is_file():
            continue
        try:
            conn = sqlite3.connect(str(db_path), timeout=5.0)
            oauth_info = _create_oauth_info_proto(access_token, refresh_token, expiry, id_token)
            topic = _create_unified_topic_entry("oauthTokenInfoSentinelKey", oauth_info)
            topic_b64 = base64.b64encode(topic).decode("ascii")
            conn.execute(
                "INSERT OR REPLACE INTO ItemTable (key, value) VALUES (?, ?)",
                ("antigravityUnifiedStateSync.oauthToken", topic_b64),
            )
            if email:
                user_payload = _encode_string(3, email) + _encode_string(7, email)
                user_topic = _create_unified_topic_entry("userStatusSentinelKey", user_payload)
                conn.execute(
                    "INSERT OR REPLACE INTO ItemTable (key, value) VALUES (?, ?)",
                    (
                        "antigravityUnifiedStateSync.userStatus",
                        base64.b64encode(user_topic).decode("ascii"),
                    ),
                )
            conn.execute(
                "INSERT OR REPLACE INTO ItemTable (key, value) VALUES (?, ?)",
                ("antigravityOnboarding", "true"),
            )
            conn.commit()
            conn.close()
            injected.append(str(db_path))
        except Exception:
            continue
    return injected


# ==================== Process Detection & Lifecycle ====================
def detect_running_antigravity_processes() -> List[Dict[str, Any]]:
    if sys.platform != "win32":
        return []
    try:
        out = subprocess.check_output(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                "Get-Process -Name 'Antigravity' -ErrorAction SilentlyContinue | Select-Object Id, Path | ConvertTo-Json -Compress",
            ],
            text=True,
            timeout=5,
            creationflags=0x08000000,
        ).strip()
        if not out:
            return []
        data = json.loads(out)
        if isinstance(data, dict):
            return [data]
        if isinstance(data, list):
            return data
    except Exception:
        pass
    return []


def detect_antigravity_exe_path(custom_path: Optional[str] = None) -> Optional[str]:
    if custom_path and Path(custom_path).is_file():
        return str(Path(custom_path))

    for proc in detect_running_antigravity_processes():
        p = proc.get("Path")
        if p and Path(p).is_file():
            return str(Path(p))

    localappdata = os.environ.get("LOCALAPPDATA", "")
    candidates = [
        Path(localappdata) / "Programs" / "antigravity" / "Antigravity.exe",
        Path(localappdata) / "Programs" / "Antigravity IDE" / "Antigravity.exe",
        Path(r"C:\Program Files\Antigravity\Antigravity.exe"),
    ]
    for c in candidates:
        if c.is_file():
            return str(c)
    return None


def close_antigravity_processes(timeout_sec: int = 8) -> bool:
    if sys.platform != "win32":
        return False
    procs = detect_running_antigravity_processes()
    if not procs:
        return False

    # Graceful close first
    subprocess.run(
        ["taskkill", "/IM", "Antigravity.exe", "/T"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=0x08000000,
    )
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        if not detect_running_antigravity_processes():
            return True
        time.sleep(0.4)

    # Force kill remaining processes
    subprocess.run(
        ["taskkill", "/F", "/IM", "Antigravity.exe", "/T"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=0x08000000,
    )
    time.sleep(0.6)
    return True


from i18n import tr


def launch_antigravity(exe_path: str) -> int:
    if not exe_path or not Path(exe_path).is_file():
        raise FileNotFoundError(
            tr(
                f"找不到 Antigravity 可执行文件: {exe_path}",
                f"Antigravity executable not found: {exe_path}",
            )
        )
    # Strip inherited Electron / Antigravity runtime env vars so the relaunched GUI starts cleanly
    clean_env = {
        k: v
        for k, v in os.environ.items()
        if k.upper() != "ELECTRON_RUN_AS_NODE" and not k.upper().startswith("ANTIGRAVITY_")
    }
    creationflags = 0
    if sys.platform == "win32":
        creationflags = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    proc = subprocess.Popen(
        [exe_path],
        cwd=str(Path(exe_path).parent),
        env=clean_env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        creationflags=creationflags,
    )
    if sys.platform == "win32":
        time.sleep(1.2)
        if not detect_running_antigravity_processes():
            try:
                os.startfile(exe_path)
            except Exception:
                pass
    return int(proc.pid)


def _find_antigravity_hwnds() -> List[Tuple[int, bool, bool]]:
    """Return list of (hwnd, is_visible, is_minimized) for Antigravity.exe windows."""
    if sys.platform != "win32":
        return []
    pids = set()
    for p in detect_running_antigravity_processes():
        if isinstance(p, dict):
            pid_val = p.get("Id") or p.get("id") or p.get("pid") or p.get("Pid")
            if pid_val:
                pids.add(int(pid_val))
        elif isinstance(p, int):
            pids.add(p)
    if not pids:
        return []
    user32 = ctypes.windll.user32
    found: List[Tuple[int, bool, bool]] = []

    EnumWindowsProc = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)

    def _cb(hwnd, _lparam):
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if int(pid.value) in pids:
            cls_buf = ctypes.create_unicode_buffer(128)
            user32.GetClassNameW(hwnd, cls_buf, 128)
            if cls_buf.value == "Chrome_WidgetWin_1":
                title_len = user32.GetWindowTextLengthW(hwnd)
                if title_len > 0:
                    is_vis = bool(user32.IsWindowVisible(hwnd))
                    is_min = bool(user32.IsIconic(hwnd))
                    found.append((int(hwnd), is_vis, is_min))
        return True

    user32.EnumWindows(EnumWindowsProc(_cb), 0)
    return found


def ensure_antigravity_window_ready(
    custom_exe_path: Optional[str] = None,
    timeout_sec: float = 12.0,
) -> Dict[str, Any]:
    """Ensure Antigravity.exe is running, un-hidden from tray, un-minimized, and foregrounded."""
    if sys.platform != "win32":
        return {"ok": True, "action": "non_windows"}

    user32 = ctypes.windll.user32
    SW_RESTORE = 9
    SW_SHOW = 5

    exe_path = detect_antigravity_exe_path(custom_exe_path)
    procs = detect_running_antigravity_processes()
    wins = _find_antigravity_hwnds()
    visible_wins = [w for w in wins if w[1]]
    action = "already_visible"

    if not procs:
        if not exe_path:
            return {"ok": False, "error": "Antigravity.exe 未启动且未检测到安装路径"}
        launch_antigravity(exe_path)
        action = "launched"
    elif not visible_wins:
        # Hidden in system tray: try showing existing Chrome_WidgetWin_1 AND triggering Electron second-instance
        for hwnd, _vis, _min in wins:
            try:
                user32.ShowWindow(hwnd, SW_SHOW)
                user32.ShowWindow(hwnd, SW_RESTORE)
                user32.SetForegroundWindow(hwnd)
            except Exception:
                pass
        if exe_path:
            try:
                launch_antigravity(exe_path)
            except Exception:
                pass
        action = "restored_from_tray"
    else:
        for hwnd, _vis, is_min in visible_wins:
            if is_min:
                user32.ShowWindow(hwnd, SW_RESTORE)
                action = "restored_from_minimized"
            try:
                user32.SetForegroundWindow(hwnd)
            except Exception:
                pass

    # Wait until at least one visible, non-minimized Chrome_WidgetWin_1 window is ready
    deadline = time.time() + max(2.0, float(timeout_sec))
    while time.time() < deadline:
        cur = _find_antigravity_hwnds()
        ready = [w for w in cur if w[1] and not w[2]]
        if ready:
            try:
                user32.SetForegroundWindow(ready[0][0])
            except Exception:
                pass
            time.sleep(0.35 if action != "already_visible" else 0.1)
            return {"ok": True, "action": action, "hwnd": ready[0][0]}
        time.sleep(0.35)

    return {"ok": False, "action": action, "error": "等待 Antigravity 桌面窗口显示超时"}


def get_current_active_refresh_token(gemini_dir: Optional[Path] = None) -> Optional[str]:
    gdir = gemini_dir or (Path.home() / ".gemini")
    raw = read_windows_credential()
    if not raw:
        fb = gdir / DESKTOP_FALLBACK_FILE
        if fb.is_file():
            try:
                raw = fb.read_text(encoding="utf-8", errors="replace")
            except Exception:
                raw = None
    if not raw:
        return None
    try:
        data = json.loads(raw.strip())
        rt = ((data.get("token") or {}).get("refresh_token") or "").strip()
        return rt or None
    except Exception:
        return None


def write_antigravity_switch_credentials(
    access_token: str,
    refresh_token: str,
    expiry_timestamp: int,
    email: str,
    id_token: Optional[str] = None,
    gemini_dir: Optional[Path] = None,
    write_system_cred: bool = True,
    sync_legacy_db: bool = True,
) -> Dict[str, Any]:
    gdir = gemini_dir or (Path.home() / ".gemini")
    payload_json = build_credential_payload(
        access_token=access_token,
        refresh_token=refresh_token,
        expiry_timestamp=expiry_timestamp,
        id_token=id_token,
    )
    written_targets: List[str] = []

    if write_system_cred and sys.platform == "win32":
        write_windows_credential(payload_json)
        written_targets.append("Windows Credential Manager (gemini:antigravity)")

    fallback_path = gdir / DESKTOP_FALLBACK_FILE
    _atomic_write_text(fallback_path, payload_json)
    written_targets.append(str(fallback_path))

    cli_dir = gdir / "antigravity-cli"
    if cli_dir.is_dir():
        cli_path = cli_dir / "antigravity-oauth-token"
        _atomic_write_text(cli_path, payload_json)
        written_targets.append(str(cli_path))

    if sync_legacy_db:
        legacy_dbs = _inject_legacy_state_dbs(
            access_token, refresh_token, expiry_timestamp, email, id_token
        )
        written_targets.extend(legacy_dbs)

    return {"ok": True, "targets": written_targets}


def get_antigravity_runtime_status(custom_exe_path: Optional[str] = None) -> Dict[str, Any]:
    procs = detect_running_antigravity_processes()
    exe_path = detect_antigravity_exe_path(custom_exe_path)
    active_rt = get_current_active_refresh_token()
    return {
        "running": len(procs) > 0,
        "process_count": len(procs),
        "exe_path": exe_path,
        "active_refresh_token_prefix": (active_rt[:10] + "...") if active_rt else None,
        "active_refresh_token": active_rt,
    }
