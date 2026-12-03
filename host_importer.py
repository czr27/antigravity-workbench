import base64
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

KEY_FILE = "secure-account-storage.key"
LEGACY_TOKEN_KEY_FILE = "account-token.key"
_PROCESS_EXE_DIRS_CACHE: Tuple[float, List[Path]] = (0.0, [])
_PROCESS_EXE_DIRS_TTL_SECONDS = 300.0


def _aes_gcm_decrypt(key: bytes, nonce_b64: str, ciphertext_b64: str) -> bytes:
    nonce = base64.b64decode(nonce_b64.strip())
    raw_ct = base64.b64decode(ciphertext_b64.strip())
    if len(nonce) != 12:
        raise ValueError("Invalid AES-GCM nonce length")

    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        return AESGCM(key).decrypt(nonce, raw_ct, None)
    except ImportError:
        pass

    try:
        from Crypto.Cipher import AES

        if len(raw_ct) < 16:
            raise ValueError("Ciphertext too short for GCM tag")
        cipher = AES.new(key, AES.MODE_GCM, nonce=nonce)
        return cipher.decrypt_and_verify(raw_ct[:-16], raw_ct[-16:])
    except ImportError as exc:
        raise RuntimeError(
            "Decryption requires 'cryptography' or 'pycryptodome' package"
        ) from exc


def _read_key(path: Path) -> Optional[bytes]:
    if not path.is_file():
        return None
    try:
        raw = path.read_text(encoding="utf-8-sig").strip()
        key = base64.b64decode(raw)
        return key if len(key) == 32 else None
    except Exception:
        return None


def _decode_account_json(root: Path, path: Path) -> Optional[Any]:
    try:
        text = path.read_text(encoding="utf-8-sig")
        data = json.loads(text)
    except Exception:
        return None

    if not isinstance(data, dict):
        return data

    # 1. New whole-file AES-256-GCM envelope (secure_account_storage.rs)
    if "ciphertext" in data and "nonce" in data:
        kind = data.get("kind")
        if kind is not None and kind != "antigravity":
            return None
        if data.get("version") != 1 or data.get("algorithm") != "AES-256-GCM":
            return None
        key = _read_key(root / KEY_FILE)
        if not key:
            return None
        try:
            plaintext = _aes_gcm_decrypt(key, data["nonce"], data["ciphertext"])
            data = json.loads(plaintext.decode("utf-8"))
        except Exception:
            return None

    # 2. Legacy token-only AES-256-GCM envelope (account_file_crypto.rs)
    if isinstance(data, dict) and "token_encrypted" in data and "token" not in data:
        enc = data.get("token_encrypted")
        key = _read_key(root / LEGACY_TOKEN_KEY_FILE)
        if isinstance(enc, dict) and key and enc.get("version") == 1:
            try:
                plaintext = _aes_gcm_decrypt(key, enc["nonce"], enc["ciphertext"])
                data["token"] = json.loads(plaintext.decode("utf-8"))
            except Exception:
                return None

    return data


def _process_exe_dirs() -> List[Path]:
    global _PROCESS_EXE_DIRS_CACHE
    now = time.time()
    cached_ts, cached_dirs = _PROCESS_EXE_DIRS_CACHE
    if cached_ts > 0 and (now - cached_ts) < _PROCESS_EXE_DIRS_TTL_SECONDS:
        return list(cached_dirs)
    dirs: List[Path] = []
    if sys.platform == "win32":
        try:
            out = subprocess.check_output(
                [
                    "powershell",
                    "-NoProfile",
                    "-Command",
                    "(Get-Process -Name 'cockpit-tools' -ErrorAction SilentlyContinue).Path",
                ],
                text=True,
                timeout=5,
                creationflags=0x08000000,
            )
            for line in out.splitlines():
                p = line.strip()
                if p:
                    exe_path = Path(p)
                    if exe_path.parent.exists():
                        dirs.append(exe_path.parent)
        except Exception:
            pass
    _PROCESS_EXE_DIRS_CACHE = (now, list(dirs))
    return dirs


def _custom_preference_dirs(home: Path) -> List[Path]:
    dirs: List[Path] = []
    env_dir = os.environ.get("COCKPIT_TOOLS_DATA_DIR", "").strip()
    if env_dir:
        dirs.append(Path(env_dir))
    for pref_name in (
        ".cockpit_tools-data-root.json",
        ".cockpit_tools_dev-data-root.json",
    ):
        pref_path = home / pref_name
        if pref_path.is_file():
            try:
                val = json.loads(pref_path.read_text(encoding="utf-8-sig"))
                if isinstance(val, str) and val.strip():
                    dirs.append(Path(val.strip()))
            except Exception:
                pass
    return dirs


def _candidate_dirs() -> List[Path]:
    dirs: List[Path] = []
    home = Path.home()

    # Official cockpit-tools data roots (data_paths.rs)
    dirs.extend(_custom_preference_dirs(home))
    dirs.append(home / ".cockpit_tools")
    dirs.append(home / ".antigravity_cockpit")
    dirs.append(home / ".cockpit_tools_dev")
    dirs.append(home / ".antigravity_cockpit_dev")

    # Fallback legacy / portable locations (check standard dirs first; only probe running
    # cockpit-tools process via PowerShell if no standard data directory exists)
    appdata = os.environ.get("APPDATA")
    localappdata = os.environ.get("LOCALAPPDATA")
    for base in (appdata, localappdata):
        if base:
            dirs.append(Path(base) / ".cockpit_tools")
            dirs.append(Path(base) / ".antigravity_cockpit")
            dirs.append(Path(base) / "antigravity_cockpit")
            dirs.append(Path(base) / "com.jlcodes.cockpit-tools")
            dirs.append(Path(base) / "Cockpit Tools")
    dirs.append(home / ".cockpit-tools")
    dirs.append(home / ".antigravity_tools")

    seen = set()
    unique: List[Path] = []
    for d in dirs:
        try:
            if d.exists() and d.is_dir():
                key = str(d.resolve()).lower()
                if key not in seen:
                    seen.add(key)
                    unique.append(d)
        except Exception:
            continue
    if not unique:
        for d in _process_exe_dirs():
            try:
                if d.exists() and d.is_dir():
                    key = str(d.resolve()).lower()
                    if key not in seen:
                        seen.add(key)
                        unique.append(d)
            except Exception:
                continue
    return unique


def _extract_from_json(data: Any) -> List[Dict[str, str]]:
    found: List[Dict[str, str]] = []
    if isinstance(data, dict):
        email = data.get("email")
        token = data.get("token")
        rt = None
        if isinstance(token, dict):
            rt = token.get("refresh_token")
        elif isinstance(data.get("refresh_token"), str):
            rt = data.get("refresh_token")
        if isinstance(email, str) and isinstance(rt, str) and email.strip() and rt.strip():
            found.append({"email": email.strip(), "refresh_token": rt.strip()})
        for v in data.values():
            found.extend(_extract_from_json(v))
    elif isinstance(data, list):
        for item in data:
            found.extend(_extract_from_json(item))
    return found


def _iter_antigravity_json_files(base: Path) -> List[Path]:
    files: List[Path] = []
    accounts_dir = base / "accounts"
    if accounts_dir.is_dir():
        for entry in sorted(accounts_dir.iterdir()):
            if entry.is_file() and entry.name.lower().endswith(".json"):
                files.append(entry)

    legacy_file = base / "accounts.json"
    if legacy_file.is_file():
        files.append(legacy_file)

    return files


def scan_host_cockpit_accounts() -> List[Dict[str, str]]:
    results: Dict[str, str] = {}
    for base in _candidate_dirs():
        for fpath in _iter_antigravity_json_files(base):
            decoded = _decode_account_json(base, fpath)
            if decoded is None:
                continue
            for item in _extract_from_json(decoded):
                results[item["email"]] = item["refresh_token"]
    return [{"email": k, "refresh_token": v} for k, v in sorted(results.items())]
