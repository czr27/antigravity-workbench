import asyncio
import ctypes
import io
import json
import math
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import uuid
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
import uvicorn

from antigravity_switcher import (
    close_antigravity_processes,
    detect_antigravity_exe_path,
    get_antigravity_runtime_status,
    get_current_active_refresh_token,
    launch_antigravity,
    write_antigravity_switch_credentials,
)
from conversation_service import (
    BRAIN_DIR,
    clone_conversation,
    get_conversation_chat_feed,
    get_conversation_context_steps,
    get_conversation_metrics,
    list_projects_and_conversations,
    move_conversation,
    rename_project_config,
    set_conversation_archived,
    set_project_hidden,
    update_conversation_context_step,
    update_project_path,
)
from host_importer import _candidate_dirs as _host_candidate_dirs, scan_host_cockpit_accounts
from i18n import reset_lang, set_lang, tr
from oauth_client import (
    build_auth_url,
    exchange_code_for_tokens,
    fetch_user_email,
    refresh_access_token,
)
from quota_fetcher import (
    fetch_gemini_web_quota,
    normalize_web_cookie_input,
    sync_shared_session_cookies,
)
from scheduler import (
    _resolve_model_pct,
    execute_commands_sync,
    get_quota_history,
    normalize_commands,
    render_command,
    run_refresh_cycle,
)
from skill_mcp_service import (
    assign_skill,
    create_new_skill,
    delete_skill,
    install_skill_from_local,
    list_all_skills,
    list_mcp_servers,
    parse_mcp_json_snippet,
    read_mcp_config,
    read_skill_content,
    save_skill_content,
    test_mcp_server_config,
    toggle_skill,
    write_mcp_config,
)

BASE_DIR = Path(__file__).resolve().parent
DATA_FILE = BASE_DIR / "data.json"
STATIC_DIR = BASE_DIR / "static"

app = FastAPI(title="Antigravity Workbench")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_origin_regex=r"^chrome-extension://.*$",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.middleware("http")
async def post_error_echo_middleware(request: Request, call_next):
    raw_body = b""
    if request.method.upper() == "POST":
        raw_body = await request.body()
        body_sent = False

        async def _receive() -> Dict[str, Any]:
            nonlocal body_sent
            if not body_sent:
                body_sent = True
                return {"type": "http.request", "body": raw_body, "more_body": False}
            return {"type": "http.request", "body": b"", "more_body": False}

        request = Request(request.scope, receive=_receive)

    try:
        response = await call_next(request)
    except Exception as exc:
        if request.method.upper() == "POST":
            content = raw_body.decode("utf-8", errors="replace")
            status_code = exc.status_code if isinstance(exc, HTTPException) else 500
            detail = exc.detail if isinstance(exc, HTTPException) else str(exc)
            print(f"[POST ERROR] {request.method} {request.url.path} -> {status_code}: {detail} | content={content}", flush=True)
            headers = dict(exc.headers) if isinstance(exc, HTTPException) and exc.headers else None
            return JSONResponse(
                status_code=status_code,
                content={"detail": detail, "content": content},
                headers=headers,
            )
        raise

    if request.method.upper() == "POST" and response.status_code >= 400:
        content = raw_body.decode("utf-8", errors="replace")
        resp_body = b""
        async for chunk in response.body_iterator:
            resp_body += chunk if isinstance(chunk, bytes) else chunk.encode("utf-8")
        print(f"[POST ERROR] {request.method} {request.url.path} -> {response.status_code} | content={content}", flush=True)
        payload: Dict[str, Any] = {"content": content}
        try:
            parsed = json.loads(resp_body.decode("utf-8", errors="replace"))
            if isinstance(parsed, dict):
                payload.update(parsed)
                payload["content"] = content
            else:
                payload["detail"] = parsed
        except Exception:
            payload["detail"] = resp_body.decode("utf-8", errors="replace")
        headers = {
            k: v for k, v in response.headers.items()
            if k.lower() not in ("content-length", "content-type")
        }
        return JSONResponse(status_code=response.status_code, content=payload, headers=headers)

    return response


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    errors = exc.errors()
    if request.method.upper() == "POST":
        raw_body = await request.body()
        content = raw_body.decode("utf-8", errors="replace")
        print(f"[POST VALIDATION ERROR] {request.url.path} -> 422 | content={content}", flush=True)
        return JSONResponse(
            status_code=422,
            content={"detail": errors, "content": content},
        )
    return JSONResponse(status_code=422, content={"detail": errors})


@app.middleware("http")
async def i18n_middleware(request: Request, call_next):
    raw_lang = (request.headers.get("x-lang") or "").strip().lower()
    if raw_lang not in ("zh", "en"):
        accept = (request.headers.get("accept-language") or "").lower()
        raw_lang = "en" if (accept.startswith("en") and "zh" not in accept[:12]) else "zh"
    token = set_lang(raw_lang)
    try:
        return await call_next(request)
    finally:
        reset_lang(token)

_oauth_states: Dict[str, str] = {}


def load_store() -> Dict[str, Any]:
    default = {
        "interval_minutes": 5,
        "trigger_cooldown_seconds": 0,
        "cooldown_scope": "global",
        "last_global_trigger_at": None,
        "project_names": {},
        "pinned_projects": [],
        "hidden_project_convs": {},
        "disabled_mcp_servers": {},
        "quota_history": {},
        "overlay_enabled": False,
        "overlay_pid": None,
        "overlay_geometry": {"x": 40, "y": 40},
        "overlay_config": {"account_ids": None, "models": None, "account_models": None},
        "accounts": [],
        "tasks": [],
        "logs": [],
    }
    if not DATA_FILE.exists():
        return default
    try:
        data = json.loads(DATA_FILE.read_text(encoding="utf-8"))
        for k, v in default.items():
            data.setdefault(k, v)
        return data
    except Exception:
        return default


_overlay_sse_subscribers: List[Tuple[Any, Any]] = []
_overlay_sse_lock = threading.Lock()


def _notify_overlay_subscribers() -> None:
    with _overlay_sse_lock:
        subs = list(_overlay_sse_subscribers)
    for loop, queue in subs:
        try:
            def _push(q=queue) -> None:
                if q.empty():
                    try:
                        q.put_nowait("update")
                    except Exception:
                        pass

            loop.call_soon_threadsafe(_push)
        except Exception:
            pass


def save_store(store: Dict[str, Any]) -> None:
    DATA_FILE.write_text(json.dumps(store, ensure_ascii=False, indent=2), encoding="utf-8")
    _notify_overlay_subscribers()


def add_log(entry: Dict[str, Any]) -> None:
    store = load_store()
    logs: List[Dict[str, Any]] = store.get("logs", [])
    logs.insert(0, entry)
    store["logs"] = logs[:200]
    save_store(store)


class AccountCreate(BaseModel):
    email: str
    refresh_token: str = ""
    web_cookie: Optional[str] = None
    web_authuser: Optional[int] = None


class WebCookieUpdate(BaseModel):
    web_cookie: str = ""
    web_authuser: Optional[int] = None


class WebCookieTest(BaseModel):
    web_cookie: str
    web_authuser: Optional[int] = None
    email: Optional[str] = None


class ExtensionCookieSync(BaseModel):
    web_cookie: str
    web_authuser: Optional[int] = None
    captured_at: Optional[int] = None
    extension_id: Optional[str] = None
    account_id: Optional[str] = None
    email: Optional[str] = None
    recovery_enabled: Optional[bool] = None


class TaskCreate(BaseModel):
    model_config = {"protected_namespaces": ()}
    name: str
    account_id: str
    model_key: str
    condition: str = "increased"
    threshold: int = 3
    priority: int = 0
    command: str = ""
    commands: Optional[List[str]] = None
    enabled: bool = True


class CommandTest(BaseModel):
    model_config = {"protected_namespaces": ()}
    command: str = ""
    commands: Optional[List[str]] = None
    account_id: Optional[str] = None
    model_key: Optional[str] = None
    timeout_ms: int = 10000


class SettingsUpdate(BaseModel):
    interval_minutes: int = 5
    trigger_cooldown_seconds: int = 0
    cooldown_scope: str = "global"


class TaskToggle(BaseModel):
    enabled: bool


class ConversationArchiveBody(BaseModel):
    archived: bool


class ConversationMoveBody(BaseModel):
    target_project_id: str
    target_workspace_path: Optional[str] = None


class ConversationCloneBody(BaseModel):
    title: Optional[str] = None
    target_project_id: Optional[str] = None
    target_workspace_path: Optional[str] = None


class ContextStepUpdateBody(BaseModel):
    text: str


class MobileSettingsBody(BaseModel):
    show_aux: Optional[bool] = None
    theme: Optional[str] = None


class ProjectPathUpdateBody(BaseModel):
    new_path: str
    move_folder: bool = False


class ProjectRenameBody(BaseModel):
    name: str = ""


class ProjectPinBody(BaseModel):
    pinned: bool


class ProjectPinnedOrderBody(BaseModel):
    order: List[str]


class ProjectHideBody(BaseModel):
    hidden: bool


class SwitchAccountBody(BaseModel):
    account_id: Optional[str] = None
    email: Optional[str] = None
    account: Optional[str] = None
    restart: bool = True
    exe_path: Optional[str] = None


class SkillToggleBody(BaseModel):
    folder_name: str
    scope: str = "global"
    enable: bool
    workspace_path: Optional[str] = None


class SkillAssignBody(BaseModel):
    source_path: str
    target_scope: str = "project"
    target_workspace_path: Optional[str] = None
    overwrite: bool = False


class SkillCreateBody(BaseModel):
    name: str
    description: str
    body: str = ""
    target_scope: str = "global"
    target_workspace_path: Optional[str] = None


class SkillImportLocalBody(BaseModel):
    local_dir: str
    target_scope: str = "global"
    target_workspace_path: Optional[str] = None
    overwrite: bool = False


class SkillDeleteBody(BaseModel):
    folder_name: str
    scope: str = "global"
    enabled: bool = True
    workspace_path: Optional[str] = None


class SkillContentSaveBody(BaseModel):
    path: str
    content: str


class McpUpsertBody(BaseModel):
    name: str
    config: Dict[str, Any]
    enabled: bool = True


class McpImportJsonBody(BaseModel):
    raw_json: str


class McpToggleBody(BaseModel):
    enabled: bool


class McpTestBody(BaseModel):
    config: Dict[str, Any]


class OverlayToggleBody(BaseModel):
    enabled: bool


class OverlayGeometryBody(BaseModel):
    x: int
    y: int
    alpha: Optional[float] = None
    label_mode: Optional[str] = None
    theme: Optional[str] = None


class OverlayConfigBody(BaseModel):
    account_ids: Optional[List[str]] = None
    models: Optional[List[str]] = None
    account_models: Optional[Dict[str, List[str]]] = None


VALID_OVERLAY_MODELS = ("gemini", "claude", "gemini-web")


def _normalize_overlay_model_list(raw_list: Any) -> List[str]:
    if not isinstance(raw_list, list):
        return []
    wanted = {str(item or "").strip().lower() for item in raw_list if str(item or "").strip()}
    return [m for m in VALID_OVERLAY_MODELS if m in wanted]


def _normalize_overlay_config(raw: Any) -> Dict[str, Any]:
    cfg = raw if isinstance(raw, dict) else {}
    raw_accs = cfg.get("account_ids")
    if isinstance(raw_accs, list):
        seen_accs: List[str] = []
        for item in raw_accs:
            s = str(item or "").strip()
            if s and s not in seen_accs:
                seen_accs.append(s)
        acc_ids: Optional[List[str]] = seen_accs
    else:
        acc_ids = None

    raw_models = cfg.get("models")
    if isinstance(raw_models, list):
        models: Optional[List[str]] = _normalize_overlay_model_list(raw_models)
    else:
        models = None

    raw_acc_models = cfg.get("account_models")
    if isinstance(raw_acc_models, dict):
        acc_models: Optional[Dict[str, List[str]]] = {}
        for k, v in raw_acc_models.items():
            acc_key = str(k or "").strip()
            if acc_key and isinstance(v, list):
                acc_models[acc_key] = _normalize_overlay_model_list(v)
    else:
        acc_models = None

    return {
        "account_ids": acc_ids,
        "models": models,
        "account_models": acc_models,
    }


OVERLAY_SCRIPT = BASE_DIR / "overlay_window.py"


def _is_pid_running(pid: Any) -> bool:
    if pid is None or isinstance(pid, bool):
        return False
    try:
        ip = int(pid)
    except (TypeError, ValueError):
        return False
    if ip <= 0:
        return False
    if sys.platform == "win32":
        try:
            kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            process_query_limited_information = 0x1000
            still_active = 259
            handle = kernel32.OpenProcess(process_query_limited_information, False, ip)
            if not handle:
                return False
            try:
                exit_code = ctypes.c_ulong(0)
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return exit_code.value == still_active
                return False
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(ip, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        return False


def _stop_overlay_process(pid: Any) -> None:
    if not _is_pid_running(pid):
        return
    ip = int(pid)
    if sys.platform == "win32":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(ip), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
            return
        except Exception:
            pass
    try:
        os.kill(ip, 15)
    except Exception:
        pass


def _start_overlay_process(api_base: str = "http://127.0.0.1:63721", geometry: Optional[Dict[str, Any]] = None) -> Optional[int]:
    if not OVERLAY_SCRIPT.exists():
        raise RuntimeError(tr("未找到悬浮窗脚本 overlay_window.py", "Overlay script overlay_window.py not found"))
    cmd = [
        sys.executable,
        str(OVERLAY_SCRIPT),
        "--api-base",
        api_base,
    ]
    if isinstance(geometry, dict):
        cmd.extend(["--geometry-json", json.dumps(geometry, ensure_ascii=False)])

    kwargs: Dict[str, Any] = {
        "cwd": str(BASE_DIR),
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = (
            getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        )
    else:
        kwargs["start_new_session"] = True

    proc = subprocess.Popen(cmd, **kwargs)
    return int(proc.pid)


_overlay_lock = threading.Lock()
_runtime_overlay_pid: Optional[int] = None


def _resolve_active_overlay_pid(store_pid: Any) -> Optional[int]:
    global _runtime_overlay_pid
    if _is_pid_running(store_pid):
        _runtime_overlay_pid = int(store_pid)
        return _runtime_overlay_pid
    if _runtime_overlay_pid is not None and _is_pid_running(_runtime_overlay_pid):
        return _runtime_overlay_pid
    _runtime_overlay_pid = None
    return None


def get_overlay_status_payload(store: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    data = store if isinstance(store, dict) else load_store()
    active_pid = _resolve_active_overlay_pid(data.get("overlay_pid"))
    running = active_pid is not None
    enabled = bool(data.get("overlay_enabled", False)) or running
    geom = data.get("overlay_geometry") if isinstance(data.get("overlay_geometry"), dict) else {"x": 40, "y": 40}
    overlay_cfg = _normalize_overlay_config(data.get("overlay_config"))
    return {
        "enabled": enabled,
        "running": running,
        "pid": active_pid,
        "geometry": geom,
        "overlay_config": overlay_cfg,
    }


def restore_overlay_on_startup() -> Dict[str, Any]:
    global _runtime_overlay_pid
    with _overlay_lock:
        store = load_store()
        enabled = bool(store.get("overlay_enabled", False))
        active_pid = _resolve_active_overlay_pid(store.get("overlay_pid"))
        geom = store.get("overlay_geometry") if isinstance(store.get("overlay_geometry"), dict) else {"x": 40, "y": 40}

        if enabled:
            if active_pid is None:
                new_pid = _start_overlay_process(api_base="http://127.0.0.1:63721", geometry=geom)
                _runtime_overlay_pid = new_pid
                store["overlay_pid"] = new_pid
                store["overlay_enabled"] = True
                save_store(store)
            elif store.get("overlay_pid") != active_pid:
                store["overlay_pid"] = active_pid
                save_store(store)
        else:
            if store.get("overlay_pid") is not None or store.get("overlay_enabled") is not False:
                store["overlay_pid"] = None
                store["overlay_enabled"] = False
                save_store(store)

        return get_overlay_status_payload(store)


def sync_host_accounts_in_store(
    store: Dict[str, Any],
    found: Optional[List[Dict[str, str]]] = None,
    has_host_dir: Optional[bool] = None,
) -> Tuple[bool, int, int]:
    """Reconcile store['accounts'] against actual host accounts.

    - Newly discovered host accounts are added with enabled=True.
    - Existing accounts present on host are updated and re-enabled if previously missing.
    - Existing host-managed accounts that no longer exist on host are NOT deleted,
      but marked enabled=False and missing=True so they are hidden from config UI,
      skipped by quota refresh, and excluded from overlay snapshots.
    """
    if has_host_dir is None:
        has_host_dir = len(_host_candidate_dirs()) > 0
    if found is None:
        found = scan_host_cockpit_accounts() if has_host_dir else []

    if not has_host_dir and not found:
        return False, 0, 0

    accounts: List[Dict[str, Any]] = store.setdefault("accounts", [])
    existing_by_email: Dict[str, Dict[str, Any]] = {}
    for acc in accounts:
        em = (acc.get("email") or "").strip().lower()
        if em and em not in existing_by_email:
            existing_by_email[em] = acc

    found_by_email: Dict[str, Dict[str, str]] = {}
    for item in found:
        em = (item.get("email") or "").strip()
        rt = (item.get("refresh_token") or "").strip()
        if em and rt:
            found_by_email[em.lower()] = {"email": em, "refresh_token": rt}

    changed = False
    added = 0
    for em_low, item in found_by_email.items():
        if em_low in existing_by_email:
            acc = existing_by_email[em_low]
            if (acc.get("refresh_token") or "").strip() != item["refresh_token"]:
                acc["refresh_token"] = item["refresh_token"]
                acc["last_error"] = None
                acc["ag_fail_streak"] = 0
                acc["ag_invalid_notified"] = False
                changed = True
            if acc.get("enabled") is False or acc.get("missing"):
                acc["enabled"] = True
                acc.pop("missing", None)
                changed = True
            if not acc.get("source"):
                acc["source"] = "host"
                changed = True
        else:
            accounts.append(
                {
                    "id": str(uuid.uuid4()),
                    "email": item["email"],
                    "refresh_token": item["refresh_token"],
                    "source": "host",
                    "enabled": True,
                    "quota": None,
                    "last_refreshed_at": None,
                    "ag_fail_streak": 0,
                    "ag_invalid_notified": False,
                }
            )
            added += 1
            changed = True

    disabled_count = 0
    for acc in accounts:
        em_low = (acc.get("email") or "").strip().lower()
        if not em_low or em_low in found_by_email:
            continue
        src = (acc.get("source") or "").strip().lower()
        # Preserve explicitly manual/oauth-only accounts unless they were host-managed
        if src in ("manual", "oauth"):
            continue
        if acc.get("enabled", True) or not acc.get("missing"):
            acc["enabled"] = False
            acc["missing"] = True
            disabled_count += 1
            changed = True

    return changed, added, disabled_count


def _maybe_sync_host_accounts_on_live_store(store: Dict[str, Any]) -> bool:
    """Auto-sync host accounts when operating on the live DATA_FILE."""
    if DATA_FILE != BASE_DIR / "data.json":
        return False
    changed, _, _ = sync_host_accounts_in_store(store)
    if changed:
        save_store(store)
    return changed


@app.on_event("startup")
async def start_scheduler() -> None:
    try:
        init_store = load_store()
        _maybe_sync_host_accounts_on_live_store(init_store)
    except Exception:
        pass
    try:
        restore_overlay_on_startup()
    except Exception as exc:
        msg = str(exc).strip()
        err = f"{type(exc).__name__}: {msg}" if msg else type(exc).__name__
        add_log({"ts": int(time.time()), "type": "overlay_startup_error", "error": err})

    async def _loop() -> None:
        while True:
            store = load_store()
            mins = max(1, int(store.get("interval_minutes", 5)))
            await asyncio.sleep(mins * 60)
            try:
                cur_store = load_store()
                _maybe_sync_host_accounts_on_live_store(cur_store)
                await run_refresh_cycle(load_store, save_store, add_log)
            except Exception as exc:
                msg = str(exc).strip()
                err = f"{type(exc).__name__}: {msg}" if msg else type(exc).__name__
                add_log({"ts": int(time.time()), "type": "scheduler_error", "error": err})

    asyncio.create_task(_loop())


_MOBILE_UA_RE = re.compile(
    r"iphone|ipod|android.*mobile|windows phone|blackberry|iemobile|opera mini|mobile safari|micromessenger|harmonyos",
    re.IGNORECASE,
)


def _is_mobile_request(request: Request) -> bool:
    ch_mobile = (request.headers.get("sec-ch-ua-mobile") or "").strip()
    if ch_mobile == "?1":
        return True
    if ch_mobile == "?0":
        return False
    ua = request.headers.get("user-agent") or ""
    return bool(_MOBILE_UA_RE.search(ua))


@app.get("/", response_class=HTMLResponse)
async def index(request: Request, view: Optional[str] = None) -> Any:
    req_view = (view or "").strip().lower()
    if req_view == "mobile":
        resp = RedirectResponse(url="/m", status_code=302)
        resp.set_cookie("agw_view", "mobile", max_age=31536000, path="/", samesite="lax")
        return resp

    cookie_view = (request.cookies.get("agw_view") or "").strip().lower()
    if req_view != "pc":
        if cookie_view == "mobile" or (cookie_view != "pc" and _is_mobile_request(request)):
            return RedirectResponse(url="/m", status_code=302)

    html_path = STATIC_DIR / "index.html"
    if not html_path.exists():
        return HTMLResponse("<h1>static/index.html not found</h1>", status_code=404)
    resp = HTMLResponse(html_path.read_text(encoding="utf-8"))
    if req_view == "pc":
        resp.set_cookie("agw_view", "pc", max_age=31536000, path="/", samesite="lax")
    return resp


@app.get("/m", response_class=HTMLResponse)
async def mobile_index(request: Request, view: Optional[str] = None) -> Any:
    req_view = (view or "").strip().lower()
    if req_view == "pc":
        resp = RedirectResponse(url="/?view=pc", status_code=302)
        resp.set_cookie("agw_view", "pc", max_age=31536000, path="/", samesite="lax")
        return resp
    html_path = STATIC_DIR / "mobile.html"
    if not html_path.exists():
        return HTMLResponse("<h1>static/mobile.html not found</h1>", status_code=404)
    resp = HTMLResponse(html_path.read_text(encoding="utf-8"))
    if req_view == "mobile":
        resp.set_cookie("agw_view", "mobile", max_age=31536000, path="/", samesite="lax")
    return resp


@app.get("/api/state")
async def get_state() -> Dict[str, Any]:
    return load_store()


_overlay_state_cache: Dict[str, Any] = {
    "key": None,
    "etag": "",
    "body": b"{}",
}


_active_rt_cache: Tuple[float, Optional[str]] = (0.0, None)


def _get_cached_active_rt() -> Optional[str]:
    global _active_rt_cache
    now = time.time()
    cached_ts, cached_rt = _active_rt_cache
    if cached_ts > 0 and (now - cached_ts) < 5.0:
        return cached_rt
    try:
        rt = get_current_active_refresh_token()
    except Exception:
        rt = None
    _active_rt_cache = (now, rt)
    return rt


def _invalidate_active_rt_cache() -> None:
    global _active_rt_cache
    _active_rt_cache = (0.0, None)


def _build_overlay_compact_state(
    store: Dict[str, Any], active_rt: Optional[str] = None
) -> Dict[str, Any]:
    compact_accounts: List[Dict[str, Any]] = []
    active_account_id: Optional[str] = None
    active_email: Optional[str] = None
    active_rt_clean = (active_rt or "").strip()
    for acc in store.get("accounts") or []:
        if not isinstance(acc, dict):
            continue
        acc_rt = (acc.get("refresh_token") or "").strip()
        is_active = bool(active_rt_clean and acc_rt and acc_rt == active_rt_clean)
        if is_active:
            active_account_id = acc.get("id")
            active_email = acc.get("email")
        quota = acc.get("quota") if isinstance(acc.get("quota"), dict) else {}
        compact_accounts.append(
            {
                "id": acc.get("id"),
                "email": acc.get("email"),
                "enabled": acc.get("enabled", True),
                "missing": bool(acc.get("missing")),
                "is_active": is_active,
                "refresh_token": "***" if acc_rt else "",
                "rt_status": acc.get("rt_status"),
                "ag_invalid_notified": bool(acc.get("ag_invalid_notified")),
                "ag_fail_streak": int(acc.get("ag_fail_streak") or 0),
                "last_error": acc.get("last_error"),
                "web_cookie": "***" if (acc.get("web_cookie") or "").strip() else "",
                "web_cookie_status": acc.get("web_cookie_status"),
                "web_invalid_notified": bool(acc.get("web_invalid_notified")),
                "web_fail_streak": int(acc.get("web_fail_streak") or 0),
                "quota": {
                    "buckets": quota.get("buckets") if isinstance(quota.get("buckets"), dict) else {},
                    "bucket_reset_times": (
                        quota.get("bucket_reset_times")
                        if isinstance(quota.get("bucket_reset_times"), dict)
                        else {}
                    ),
                },
            }
        )
    return {
        "active_account_id": active_account_id,
        "active_email": active_email,
        "accounts": compact_accounts,
        "overlay_config": store.get("overlay_config")
        if isinstance(store.get("overlay_config"), dict)
        else {},
    }


def _get_cached_overlay_state_bytes() -> Tuple[str, bytes]:
    try:
        st = DATA_FILE.stat()
        file_key = (str(DATA_FILE), st.st_mtime_ns, st.st_size)
    except OSError:
        file_key = (str(DATA_FILE), 0, 0)

    active_rt = _get_cached_active_rt()
    rt_sig = active_rt[:16] if active_rt else ""
    cache_key = (file_key[0], file_key[1], file_key[2], rt_sig)

    if _overlay_state_cache["key"] != cache_key:
        store = load_store()
        payload = _build_overlay_compact_state(store, active_rt=active_rt)
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        etag = f'"{file_key[1]}-{file_key[2]}-{hash(rt_sig) & 0xffffffff:x}"'
        _overlay_state_cache["key"] = cache_key
        _overlay_state_cache["etag"] = etag
        _overlay_state_cache["body"] = body

    return _overlay_state_cache["etag"], _overlay_state_cache["body"]


@app.get("/api/overlay/state")
async def api_overlay_state(request: Request) -> Response:
    etag, body = _get_cached_overlay_state_bytes()
    if_none_match = (request.headers.get("if-none-match") or "").strip()
    if if_none_match and if_none_match == etag:
        return Response(status_code=304, headers={"ETag": etag})

    return Response(
        content=body,
        media_type="application/json",
        headers={"ETag": etag},
    )


@app.get("/api/overlay/events")
async def api_overlay_events(request: Request) -> StreamingResponse:
    async def event_stream():
        loop = asyncio.get_event_loop()
        queue: asyncio.Queue = asyncio.Queue(maxsize=2)
        sub = (loop, queue)
        with _overlay_sse_lock:
            _overlay_sse_subscribers.append(sub)
        last_etag = ""
        try:
            etag, body = _get_cached_overlay_state_bytes()
            last_etag = etag
            yield f"event: state\ndata: {body.decode('utf-8')}\n\n"
            while not await request.is_disconnected():
                try:
                    await asyncio.wait_for(queue.get(), timeout=60.0)
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
                    continue
                etag, body = _get_cached_overlay_state_bytes()
                if etag != last_etag:
                    last_etag = etag
                    yield f"event: state\ndata: {body.decode('utf-8')}\n\n"
        except asyncio.CancelledError:
            pass
        finally:
            with _overlay_sse_lock:
                if sub in _overlay_sse_subscribers:
                    _overlay_sse_subscribers.remove(sub)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.get("/api/overlay/status")
async def api_overlay_status() -> Dict[str, Any]:
    store = load_store()
    payload = get_overlay_status_payload(store)
    if store.get("overlay_pid") is not None and not payload["running"]:
        store["overlay_pid"] = None
        save_store(store)
    return payload


@app.post("/api/overlay/toggle")
async def api_overlay_toggle(body: OverlayToggleBody) -> Dict[str, Any]:
    global _runtime_overlay_pid
    with _overlay_lock:
        store = load_store()
        enabled = bool(body.enabled)
        cur_pid = store.get("overlay_pid")
        active_pid = _resolve_active_overlay_pid(cur_pid)
        geom = store.get("overlay_geometry") if isinstance(store.get("overlay_geometry"), dict) else {"x": 40, "y": 40}

        if enabled:
            if active_pid is None:
                try:
                    new_pid = _start_overlay_process(api_base="http://127.0.0.1:63721", geometry=geom)
                except Exception as exc:
                    raise HTTPException(status_code=500, detail=str(exc)) from exc
                _runtime_overlay_pid = new_pid
                store["overlay_pid"] = new_pid
            else:
                store["overlay_pid"] = active_pid
            store["overlay_enabled"] = True
        else:
            if active_pid is not None:
                _stop_overlay_process(active_pid)
            elif cur_pid is not None:
                _stop_overlay_process(cur_pid)
            _runtime_overlay_pid = None
            store["overlay_pid"] = None
            store["overlay_enabled"] = False

        save_store(store)
        return get_overlay_status_payload(store)


@app.post("/api/overlay/geometry")
async def api_overlay_geometry(body: OverlayGeometryBody) -> Dict[str, Any]:
    store = load_store()
    geom: Dict[str, Any] = {"x": int(body.x), "y": int(body.y)}
    prev_geom = store.get("overlay_geometry") if isinstance(store.get("overlay_geometry"), dict) else {}
    # Persisted display settings survive plain position updates
    for keep_key in ("alpha", "label_mode", "theme"):
        if keep_key in prev_geom:
            geom[keep_key] = prev_geom[keep_key]
    if body.alpha is not None:
        try:
            a_val = float(body.alpha)
            if math.isfinite(a_val):
                geom["alpha"] = round(max(0.25, min(1.0, a_val)), 2)
        except (TypeError, ValueError):
            pass
    if body.label_mode is not None:
        mode = str(body.label_mode).strip().lower()
        if mode in ("both", "pct", "cd", "none"):
            geom["label_mode"] = mode
    if body.theme is not None:
        theme = str(body.theme).strip().lower()
        if theme in ("dark", "light"):
            geom["theme"] = theme
    store["overlay_geometry"] = geom
    save_store(store)
    return {"ok": True, "geometry": store["overlay_geometry"]}


@app.post("/api/overlay/config")
async def api_overlay_config(body: OverlayConfigBody) -> Dict[str, Any]:
    store = load_store()
    cur_cfg = _normalize_overlay_config(store.get("overlay_config"))
    fields_set = getattr(body, "model_fields_set", None)
    if fields_set is None:
        fields_set = getattr(body, "__fields_set__", set())
    if "account_ids" in fields_set:
        cur_cfg["account_ids"] = body.account_ids
    if "models" in fields_set:
        cur_cfg["models"] = body.models
    if "account_models" in fields_set:
        cur_cfg["account_models"] = body.account_models
    store["overlay_config"] = _normalize_overlay_config(cur_cfg)
    save_store(store)
    return get_overlay_status_payload(store)


@app.post("/api/settings")
async def update_settings(body: SettingsUpdate) -> Dict[str, Any]:
    store = load_store()
    scope = body.cooldown_scope if body.cooldown_scope in ("global", "per_account") else "global"
    store["interval_minutes"] = max(1, body.interval_minutes)
    store["trigger_cooldown_seconds"] = max(0, body.trigger_cooldown_seconds)
    store["cooldown_scope"] = scope
    save_store(store)
    return {
        "interval_minutes": store["interval_minutes"],
        "trigger_cooldown_seconds": store["trigger_cooldown_seconds"],
        "cooldown_scope": store["cooldown_scope"],
    }


def _apply_web_cookie_to_account(
    acc: Dict[str, Any], web_cookie: str, web_authuser: Optional[int] = None
) -> None:
    clean, detected_idx = normalize_web_cookie_input(web_cookie, default_authuser=web_authuser)
    authuser = max(0, int(detected_idx if detected_idx is not None else (acc.get("web_authuser") or 0)))
    acc["web_cookie"] = clean
    acc["web_authuser"] = authuser
    acc["web_cookie_error"] = None
    acc["web_cookie_invalid_at"] = None
    acc["web_cookie_rotated_at"] = int(time.time()) if clean else None
    acc["web_fail_streak"] = 0
    acc["web_invalid_notified"] = False
    acc.pop("last_failed_crx_cookie_key", None)
    if clean:
        acc["web_cookie_status"] = "valid"
        acc.pop("web_cookie_cleared", None)
    else:
        acc["web_cookie_status"] = "empty"
        acc["crx_recovery_enabled"] = False
        acc["web_cookie_cleared"] = True


@app.post("/api/accounts")
async def add_account(body: AccountCreate, source: str = "manual") -> Dict[str, Any]:
    email = body.email.strip()
    rt = (body.refresh_token or "").strip()
    cookie_str = (body.web_cookie or "").strip() if body.web_cookie is not None else ""
    if not email:
        raise HTTPException(status_code=400, detail=tr("请填写邮箱", "Email is required"))
    store = load_store()
    accounts = store.get("accounts", [])
    for acc in accounts:
        if acc["email"].lower() == email.lower():
            acc["enabled"] = True
            acc.pop("missing", None)
            if rt:
                acc["refresh_token"] = rt
                acc["last_error"] = None
                acc["ag_fail_streak"] = 0
                acc["ag_invalid_notified"] = False
            if cookie_str:
                _apply_web_cookie_to_account(acc, cookie_str, body.web_authuser)
                sync_shared_session_cookies(
                    accounts, acc, acc["web_cookie"], reset_invalid=True
                )
            save_store(store)
            return acc
    if not rt and not cookie_str:
        raise HTTPException(
            status_code=400,
            detail=tr(
                "请至少填写 refresh_token 或 Web Cookie",
                "Please provide at least refresh_token or Web Cookie",
            ),
        )
    acc: Dict[str, Any] = {
        "id": str(uuid.uuid4()),
        "email": email,
        "refresh_token": rt,
        "source": source,
        "enabled": True,
        "quota": None,
        "last_refreshed_at": None,
        "ag_fail_streak": 0,
        "ag_invalid_notified": False,
    }
    _apply_web_cookie_to_account(acc, cookie_str, body.web_authuser)
    accounts.append(acc)
    if acc.get("web_cookie"):
        sync_shared_session_cookies(
            accounts, acc, acc["web_cookie"], reset_invalid=True
        )
    store["accounts"] = accounts
    save_store(store)
    return acc


@app.patch("/api/accounts/{account_id}/web-cookie")
async def update_account_web_cookie(
    account_id: str, body: WebCookieUpdate
) -> Dict[str, Any]:
    store = load_store()
    accounts = store.get("accounts", [])
    for acc in accounts:
        if acc.get("id") == account_id:
            _apply_web_cookie_to_account(acc, body.web_cookie, body.web_authuser)
            if acc.get("web_cookie"):
                sync_shared_session_cookies(
                    accounts, acc, acc["web_cookie"], reset_invalid=True
                )
            save_store(store)
            return acc
    raise HTTPException(status_code=404, detail=tr("账号不存在", "Account not found"))


@app.post("/api/accounts/test-web-cookie")
async def test_account_web_cookie(body: WebCookieTest) -> Dict[str, Any]:
    clean, detected_idx = normalize_web_cookie_input(
        body.web_cookie, default_authuser=body.web_authuser
    )
    if not clean:
        return {"ok": False, "error": tr("Cookie 不能为空", "Cookie cannot be empty")}
    try:
        quota = await fetch_gemini_web_quota(
            clean,
            authuser=detected_idx,
            expected_email=body.email,
        )
        return {"ok": True, "quota": quota}
    except Exception as exc:
        msg = str(exc).strip()
        err = f"{type(exc).__name__}: {msg}" if msg else type(exc).__name__
        return {"ok": False, "error": err}


@app.get("/api/extension/status")
async def get_extension_status() -> Dict[str, Any]:
    store = load_store()
    ext_state = store.get("extension_cookie_state") or {}
    return {
        "ok": True,
        "extension_dir": str(BASE_DIR / "chrome_extension"),
        "download_url": "/api/extension/download.zip",
        "has_cached_cookie": bool((ext_state.get("web_cookie") or "").strip()),
        "recovery_enabled": bool(ext_state.get("recovery_enabled")),
        "web_authuser": ext_state.get("web_authuser", 0),
        "captured_at": ext_state.get("captured_at"),
        "synced_at": ext_state.get("synced_at"),
        "extension_id": ext_state.get("extension_id"),
        "matched_count": ext_state.get("matched_count", 0),
    }


@app.get("/api/extension/download.zip")
async def download_extension_zip() -> Response:
    ext_dir = BASE_DIR / "chrome_extension"
    if not ext_dir.exists() or not ext_dir.is_dir():
        raise HTTPException(status_code=404, detail=tr("扩展目录不存在", "Extension directory not found"))

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for file_path in sorted(ext_dir.rglob("*")):
            if file_path.is_file():
                arcname = Path("chrome_extension") / file_path.relative_to(ext_dir)
                zf.write(file_path, arcname.as_posix())
    buf.seek(0)
    return Response(
        content=buf.getvalue(),
        media_type="application/zip",
        headers={"Content-Disposition": 'attachment; filename="antigravity-cookie-sync-extension.zip"'},
    )


@app.post("/api/extension/cookie")
async def sync_extension_cookie(body: ExtensionCookieSync) -> Dict[str, Any]:
    clean, detected_idx = normalize_web_cookie_input(
        body.web_cookie, default_authuser=body.web_authuser
    )
    if not clean:
        raise HTTPException(status_code=400, detail=tr("Cookie 不能为空", "Cookie cannot be empty"))

    target_authuser = max(0, int(detected_idx if detected_idx is not None else (body.web_authuser or 0)))
    try:
        quota = await fetch_gemini_web_quota(
            clean,
            authuser=target_authuser,
            expected_email=body.email,
        )
    except Exception as exc:
        msg = str(exc).strip()
        err = f"{type(exc).__name__}: {msg}" if msg else type(exc).__name__
        raise HTTPException(
            status_code=400,
            detail=tr(f"获取用量失败，未写入 Cookie 记录：{err}", f"Failed to fetch usage; Cookie record was not saved: {err}"),
        )

    effective_cookie = (quota.get("updated_cookie") or clean).strip()
    effective_authuser = max(0, int(quota.get("matched_authuser", target_authuser) or 0))
    now_ts = int(time.time())
    store = load_store()
    prev_ext = store.get("extension_cookie_state") or {}
    recovery_enabled = bool(body.recovery_enabled) or bool(prev_ext.get("recovery_enabled"))
    accounts = store.get("accounts", [])
    matched_count = 0

    for acc in accounts:
        if not acc.get("enabled", True) or acc.get("missing"):
            continue
        if body.account_id and acc.get("id") != body.account_id:
            continue
        if body.email and (acc.get("email") or "").strip().lower() != body.email.strip().lower():
            continue
        if not (acc.get("web_cookie") or "").strip() and not body.account_id and not body.email:
            continue
        _apply_web_cookie_to_account(acc, effective_cookie, effective_authuser)
        acc["crx_recovery_enabled"] = recovery_enabled
        sync_shared_session_cookies(accounts, acc, acc["web_cookie"], reset_invalid=True)
        for peer in accounts:
            if not peer.get("enabled", True) or peer.get("missing"):
                continue
            if peer is not acc and (peer.get("web_cookie") or "").strip() == acc["web_cookie"].strip():
                peer["crx_recovery_enabled"] = recovery_enabled
        matched_count += 1

    if matched_count == 0 and accounts and not body.account_id and not body.email:
        for acc in accounts:
            if not acc.get("enabled", True) or acc.get("missing"):
                continue
            # Never auto-inject CRX cookies into accounts whose cookie was explicitly cleared
            if acc.get("web_cookie_cleared") or acc.get("web_cookie_status") == "empty":
                continue
            _apply_web_cookie_to_account(acc, effective_cookie, effective_authuser)
            acc["crx_recovery_enabled"] = recovery_enabled
            sync_shared_session_cookies(accounts, acc, acc["web_cookie"], reset_invalid=True)
            matched_count += 1

    ext_state = {
        "web_cookie": effective_cookie,
        "web_authuser": effective_authuser,
        "captured_at": body.captured_at or now_ts,
        "synced_at": now_ts,
        "extension_id": (body.extension_id or "").strip() or (prev_ext.get("extension_id") or "").strip(),
        "matched_count": matched_count,
        "recovery_enabled": recovery_enabled,
    }
    store["extension_cookie_state"] = ext_state
    store["accounts"] = accounts
    save_store(store)
    return {
        "ok": True,
        "matched_count": matched_count,
        "synced_at": now_ts,
        "captured_at": ext_state["captured_at"],
        "web_authuser": ext_state["web_authuser"],
        "quota": quota,
    }


@app.delete("/api/accounts/{account_id}")
async def delete_account(account_id: str) -> Dict[str, bool]:
    store = load_store()
    for acc in store.get("accounts", []):
        if acc.get("id") == account_id:
            acc["enabled"] = False
            acc["missing"] = True
    save_store(store)
    return {"ok": True}


@app.post("/api/accounts/import-host")
async def import_host_accounts() -> Dict[str, Any]:
    found = scan_host_cockpit_accounts()
    store = load_store()
    _, added, disabled_count = sync_host_accounts_in_store(
        store, found=found, has_host_dir=True
    )
    save_store(store)
    return {"found": len(found), "added": added, "disabled": disabled_count}


@app.get("/api/oauth/start")
async def oauth_start(request: Request) -> Dict[str, str]:
    state = secrets.token_urlsafe(16)
    redirect_uri = str(request.url_for("oauth_callback"))
    _oauth_states[state] = redirect_uri
    return {"url": build_auth_url(redirect_uri, state)}


@app.get("/api/oauth/callback")
async def oauth_callback(code: str, state: str) -> RedirectResponse:
    redirect_uri = _oauth_states.pop(state, None)
    if not redirect_uri:
        raise HTTPException(status_code=400, detail="Invalid OAuth state")
    tokens = await exchange_code_for_tokens(code, redirect_uri)
    rt = tokens.get("refresh_token")
    at = tokens.get("access_token")
    if not rt or not at:
        raise HTTPException(status_code=400, detail="Missing refresh_token or access_token")
    email = await fetch_user_email(at) or f"oauth-{int(time.time())}"
    await add_account(AccountCreate(email=email, refresh_token=rt), source="oauth")
    return RedirectResponse(url="/")


@app.get("/api/quotas/history")
async def api_quota_history(
    range: str = "7d",
    account_id: Optional[str] = None,
) -> Dict[str, Any]:
    store = load_store()
    return get_quota_history(store, account_id=account_id, range_key=range)


@app.post("/api/quotas/refresh")
async def refresh_quotas_now() -> Dict[str, Any]:
    store = load_store()
    _maybe_sync_host_accounts_on_live_store(store)
    return await run_refresh_cycle(load_store, save_store, add_log)


def _build_default_task_name(
    store: Dict[str, Any],
    account_id: str,
    model_key: str,
    condition: str,
    threshold: int,
) -> str:
    email = ""
    for acc in store.get("accounts", []):
        if acc.get("id") == account_id:
            email = (acc.get("email") or "").strip()
            break
    email_prefix = (email or account_id or "account").split("@")[0].strip()
    model_part = (model_key or "gemini:5h").replace(":", "_")
    if condition == "increased":
        cond_part = f"+{threshold}"
    elif condition == "reset_to_100":
        cond_part = "to100"
    elif condition == "gte":
        cond_part = f"gte{threshold}"
    elif condition == "lte":
        cond_part = f"lte{threshold}"
    elif condition == "account_invalid":
        cond_part = "invalid"
    else:
        cond_part = condition or "cond"
    return f"{email_prefix}_{model_part}_{cond_part}"


@app.post("/api/tasks")
async def create_task(body: TaskCreate) -> Dict[str, Any]:
    cmds = normalize_commands(body.command, body.commands)
    if not cmds:
        raise HTTPException(status_code=400, detail="At least one command is required")
    store = load_store()
    task = body.dict()
    if not (task.get("name") or "").strip():
        task["name"] = _build_default_task_name(
            store, body.account_id, body.model_key, body.condition, body.threshold
        )
    else:
        task["name"] = task["name"].strip()
    task["commands"] = cmds
    task["command"] = cmds[0]
    task["id"] = str(uuid.uuid4())
    task["last_triggered_at"] = None
    store.setdefault("tasks", []).append(task)
    save_store(store)
    return task


@app.put("/api/tasks/{task_id}")
async def update_task(task_id: str, body: TaskCreate) -> Dict[str, Any]:
    cmds = normalize_commands(body.command, body.commands)
    if not cmds:
        raise HTTPException(status_code=400, detail="At least one command is required")
    store = load_store()
    for task in store.get("tasks", []):
        if task.get("id") == task_id:
            data = body.dict()
            if not (data.get("name") or "").strip():
                data["name"] = _build_default_task_name(
                    store, body.account_id, body.model_key, body.condition, body.threshold
                )
            else:
                data["name"] = data["name"].strip()
            data["commands"] = cmds
            data["command"] = cmds[0]
            task.update(data)
            save_store(store)
            return task
    raise HTTPException(status_code=404, detail="Task not found")


@app.patch("/api/tasks/{task_id}/toggle")
async def toggle_task(task_id: str, body: TaskToggle) -> Dict[str, Any]:
    store = load_store()
    for task in store.get("tasks", []):
        if task.get("id") == task_id:
            task["enabled"] = bool(body.enabled)
            save_store(store)
            return task
    raise HTTPException(status_code=404, detail="Task not found")


@app.delete("/api/tasks/{task_id}")
async def delete_task(task_id: str) -> Dict[str, bool]:
    store = load_store()
    store["tasks"] = [t for t in store.get("tasks", []) if t["id"] != task_id]
    save_store(store)
    return {"ok": True}


@app.post("/api/tasks/test-command")
async def test_command(body: CommandTest) -> Dict[str, Any]:
    cmds = normalize_commands(body.command, body.commands)
    if not cmds:
        raise HTTPException(status_code=400, detail="Command is empty")
    store = load_store()
    account_email = "test@example.com"
    model_key = (body.model_key or "gemini:5h").strip() or "gemini:5h"
    cur_pct: Optional[int] = 100
    prev_pct: Optional[int] = None

    if body.account_id:
        for acc in store.get("accounts", []):
            if acc.get("id") == body.account_id:
                account_email = acc.get("email") or account_email
                resolved = _resolve_model_pct(acc.get("quota") or {}, model_key)
                if resolved is not None:
                    cur_pct = resolved
                prev_resolved = _resolve_model_pct(acc.get("prev_quota") or {}, model_key)
                if prev_resolved is not None:
                    prev_pct = prev_resolved
                break

    rendered_cmds = [
        render_command(
            c,
            account=account_email,
            model=model_key,
            quota_pct=cur_pct,
            prev_pct=prev_pct,
        )
        for c in cmds
    ]
    timeout_ms = max(500, min(600000, int(body.timeout_ms or 10000)))
    env_extra = {
        "WAKEUP_ACCOUNT_EMAIL": account_email,
        "WAKEUP_MODEL": model_key,
        "WAKEUP_QUOTA_PERCENT": str(cur_pct if cur_pct is not None else ""),
        "WAKEUP_PREV_PERCENT": str(prev_pct if prev_pct is not None else ""),
    }
    # Run in thread pool so the asyncio event loop is never blocked (prevents self-deadlock
    # when the tested command calls back into this workbench HTTP server, e.g. /api/accounts/switch).
    res = await asyncio.get_event_loop().run_in_executor(
        None,
        execute_commands_sync,
        rendered_cmds,
        env_extra,
        timeout_ms,
    )
    res["rendered_commands"] = rendered_cmds
    res["rendered_command"] = rendered_cmds[0]
    res["timeout_ms"] = timeout_ms
    return res


@app.get("/api/antigravity/status")
async def api_antigravity_status() -> Dict[str, Any]:
    store = load_store()
    status = get_antigravity_runtime_status(store.get("antigravity_exe_path"))
    active_rt = status.pop("active_refresh_token", None)
    active_email = None
    active_account_id = None
    if active_rt:
        for acc in store.get("accounts", []):
            if acc.get("refresh_token", "").strip() == active_rt:
                active_email = acc.get("email")
                active_account_id = acc.get("id")
                break
    status["active_email"] = active_email
    status["active_account_id"] = active_account_id
    return status


def _find_account_for_switch(
    accounts: List[Dict[str, Any]],
    path_identifier: Optional[str],
    body: SwitchAccountBody,
) -> Dict[str, Any]:
    path_val = (path_identifier or "").strip()
    id_val = (body.account_id or "").strip()
    email_val = (body.email or "").strip()
    generic_val = (body.account or "").strip()

    if not any((path_val, id_val, email_val, generic_val)):
        raise HTTPException(
            status_code=400,
            detail=tr(
                "请在请求体中提供 account_id、email 或 account",
                "Please provide account_id, email, or account in request body",
            ),
        )

    def _match_id(val: str) -> Optional[Dict[str, Any]]:
        return next((a for a in accounts if (a.get("id") or "").strip() == val), None)

    def _match_email(val: str) -> Optional[Dict[str, Any]]:
        low = val.lower()
        return next(
            (a for a in accounts if (a.get("email") or "").strip().lower() == low),
            None,
        )

    acc: Optional[Dict[str, Any]] = None
    if path_val:
        acc = _match_id(path_val) or _match_email(path_val)
    if acc is None and id_val:
        acc = _match_id(id_val)
    if acc is None and email_val:
        acc = _match_email(email_val)
    if acc is None and generic_val:
        acc = _match_id(generic_val) or _match_email(generic_val)

    if not acc:
        raise HTTPException(status_code=404, detail=tr("账号不存在", "Account not found"))
    return acc


async def _perform_switch_account(
    body: SwitchAccountBody,
    path_identifier: Optional[str] = None,
) -> Dict[str, Any]:
    store = load_store()
    acc = _find_account_for_switch(store.get("accounts", []), path_identifier, body)
    rt = (acc.get("refresh_token") or "").strip()
    if not rt:
        raise HTTPException(
            status_code=400,
            detail=tr("该账号缺少 refresh_token", "Account is missing refresh_token"),
        )

    exe_path = detect_antigravity_exe_path(body.exe_path or store.get("antigravity_exe_path"))
    if body.exe_path and body.exe_path.strip():
        store["antigravity_exe_path"] = body.exe_path.strip()
        save_store(store)

    if body.restart and not exe_path:
        raise HTTPException(
            status_code=400,
            detail=tr(
                "未检测到 Antigravity.exe 路径，请先启动 Antigravity 或手动指定可执行文件路径",
                "Antigravity.exe path not detected; please launch Antigravity first or specify the executable path manually",
            ),
        )

    # 1. Refresh fresh access_token before closing IDE
    try:
        tok = await refresh_access_token(rt)
    except Exception as exc:
        msg = str(exc).strip()
        suffix = f": {msg}" if msg else ""
        raise HTTPException(
            status_code=502,
            detail=tr(
                f"刷新目标账号 OAuth Token 失败: {type(exc).__name__}{suffix}",
                f"Failed to refresh OAuth token for target account: {type(exc).__name__}{suffix}",
            ),
        )

    access_token = tok.get("access_token")
    if not access_token:
        raise HTTPException(
            status_code=502,
            detail=tr("OAuth 未返回 access_token", "OAuth did not return access_token"),
        )
    expires_in = int(tok.get("expires_in") or 3600)
    expiry_ts = int(time.time()) + expires_in
    id_token = tok.get("id_token")

    # 2. Close running Antigravity if restarting
    closed = False
    if body.restart:
        closed = await asyncio.get_event_loop().run_in_executor(
            None, close_antigravity_processes, 8
        )

    # 3. Write Windows Credential Manager + desktop fallback + CLI + legacy state.vscdb
    try:
        write_res = await asyncio.get_event_loop().run_in_executor(
            None,
            write_antigravity_switch_credentials,
            access_token,
            rt,
            expiry_ts,
            acc.get("email", ""),
            id_token,
        )
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail=tr(
                f"写入 Antigravity 凭据失败: {exc}",
                f"Failed to write Antigravity credentials: {exc}",
            ),
        )

    # 4. Relaunch Antigravity (wait briefly for Electron singleton mutex to release)
    launched_pid = None
    launch_error = None
    if body.restart and exe_path:
        if closed:
            await asyncio.sleep(1.0)
        try:
            launched_pid = await asyncio.get_event_loop().run_in_executor(
                None, launch_antigravity, exe_path
            )
        except Exception as exc:
            launch_error = str(exc)

    _invalidate_active_rt_cache()
    add_log(
        {
            "ts": int(time.time()),
            "type": "account_switch",
            "account": acc.get("email"),
            "restart": body.restart,
            "closed_previous": closed,
            "launched_pid": launched_pid,
            "launch_error": launch_error,
            "targets": write_res.get("targets", []),
        }
    )

    return {
        "ok": True,
        "account_id": acc.get("id"),
        "email": acc.get("email"),
        "closed_previous": closed,
        "launched_pid": launched_pid,
        "launch_error": launch_error,
        "exe_path": exe_path,
        "targets": write_res.get("targets", []),
    }


@app.post("/api/accounts/switch")
async def api_switch_account_body(body: SwitchAccountBody) -> Dict[str, Any]:
    return await _perform_switch_account(body)


@app.post("/api/accounts/{account_id}/switch")
async def api_switch_account(
    account_id: str, body: SwitchAccountBody
) -> Dict[str, Any]:
    return await _perform_switch_account(body, path_identifier=account_id)


@app.get("/api/projects-conversations")
async def api_projects_conversations(
    include_archived: bool = True,
    keyword: Optional[str] = None,
    project_id: Optional[str] = None,
) -> Dict[str, Any]:
    data = list_projects_and_conversations(
        include_archived=include_archived,
        keyword=keyword,
        project_id=project_id,
    )
    store = load_store()
    custom_names: Dict[str, str] = store.get("project_names") or {}
    pinned_order: List[str] = [str(x) for x in (store.get("pinned_projects") or []) if x]
    pinned_rank = {pid: idx for idx, pid in enumerate(pinned_order)}

    for p in data.get("projects", []):
        pid = p.get("project_id")
        p["default_name"] = p.get("name")
        p["pinned"] = pid in pinned_rank
        if pid in custom_names and custom_names[pid].strip():
            wanted = custom_names[pid].strip()
            if p.get("name") != wanted:
                rename_project_config(pid, wanted)
            p["name"] = wanted

    # Sort: pinned projects by custom drag order first, then unpinned by last_modified_time DESC (outside-of-project last)
    pinned_list = sorted(
        [p for p in data.get("projects", []) if p.get("pinned")],
        key=lambda p: pinned_rank.get(p.get("project_id"), 999999),
    )
    unpinned_normal = sorted(
        [
            p
            for p in data.get("projects", [])
            if not p.get("pinned") and p.get("project_id") != "outside-of-project"
        ],
        key=lambda p: p.get("last_modified_time") or "",
        reverse=True,
    )
    unpinned_outside = [
        p
        for p in data.get("projects", [])
        if not p.get("pinned") and p.get("project_id") == "outside-of-project"
    ]
    data["projects"] = pinned_list + unpinned_normal + unpinned_outside

    for c in data.get("conversations", []):
        pid = c.get("project_id")
        if pid in custom_names and custom_names[pid].strip():
            c["project_name"] = custom_names[pid].strip()
    return data


@app.post("/api/projects/{project_id}/pin")
async def api_pin_project(project_id: str, body: ProjectPinBody) -> Dict[str, Any]:
    store = load_store()
    pinned: List[str] = [str(x) for x in (store.get("pinned_projects") or []) if x]
    if body.pinned:
        if project_id not in pinned:
            pinned.append(project_id)
    else:
        pinned = [x for x in pinned if x != project_id]
    store["pinned_projects"] = pinned
    save_store(store)
    return {"ok": True, "project_id": project_id, "pinned": body.pinned, "order": pinned}


@app.post("/api/projects/pinned-order")
async def api_update_pinned_order(body: ProjectPinnedOrderBody) -> Dict[str, Any]:
    store = load_store()
    seen = set()
    cleaned: List[str] = []
    for pid in body.order:
        s = str(pid).strip()
        if s and s not in seen:
            seen.add(s)
            cleaned.append(s)
    store["pinned_projects"] = cleaned
    save_store(store)
    return {"ok": True, "order": cleaned}


@app.post("/api/projects/{project_id}/rename")
async def api_rename_project(
    project_id: str, body: ProjectRenameBody
) -> Dict[str, Any]:
    store = load_store()
    names: Dict[str, str] = store.setdefault("project_names", {})
    new_name = (body.name or "").strip()
    config_synced = False
    if new_name:
        names[project_id] = new_name
        config_synced = rename_project_config(project_id, new_name)
    else:
        names.pop(project_id, None)
        # Restore folder basename in official project config if workspace exists
        data = list_projects_and_conversations(include_archived=True)
        for p in data.get("projects", []):
            if p.get("project_id") == project_id and p.get("workspace_path"):
                from pathlib import Path as _P
                config_synced = rename_project_config(project_id, _P(p["workspace_path"]).name)
                break
    save_store(store)
    return {"ok": True, "project_id": project_id, "name": new_name, "config_synced": config_synced}


@app.post("/api/projects/{project_id}/hide")
async def api_hide_project(
    project_id: str, body: ProjectHideBody
) -> Dict[str, Any]:
    store = load_store()
    hidden_convs_map: Dict[str, List[str]] = store.setdefault("hidden_project_convs", {})
    try:
        prev_cids = hidden_convs_map.get(project_id) if not body.hidden else None
        res = set_project_hidden(
            project_id,
            body.hidden,
            previously_archived_cids=prev_cids,
        )
        if body.hidden:
            existing = hidden_convs_map.get(project_id) or []
            merged = list(dict.fromkeys(existing + (res.get("affected_conversations") or [])))
            if merged:
                hidden_convs_map[project_id] = merged
        else:
            hidden_convs_map.pop(project_id, None)
        save_store(store)
        return res
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/conversations/{conversation_id}/archive")
async def api_archive_conversation(
    conversation_id: str, body: ConversationArchiveBody
) -> Dict[str, Any]:
    try:
        return set_conversation_archived(conversation_id, body.archived)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/conversations/{conversation_id}/move")
async def api_move_conversation(
    conversation_id: str, body: ConversationMoveBody
) -> Dict[str, Any]:
    try:
        return move_conversation(
            conversation_id, body.target_project_id, body.target_workspace_path
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/conversations/{conversation_id}/clone")
async def api_clone_conversation(
    conversation_id: str, body: ConversationCloneBody
) -> Dict[str, Any]:
    try:
        return clone_conversation(
            source_cid=conversation_id,
            new_title=body.title,
            target_project_id=body.target_project_id,
            target_workspace_path=body.target_workspace_path,
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/projects/{project_id}/update-path")
async def api_update_project_path(
    project_id: str, body: ProjectPathUpdateBody
) -> Dict[str, Any]:
    try:
        return update_project_path(project_id, body.new_path, body.move_folder)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/api/conversations/{conversation_id}/metrics")
async def api_conversation_metrics(conversation_id: str, limit: int = 200) -> Dict[str, Any]:
    return get_conversation_metrics(conversation_id, limit=limit)


@app.get("/api/conversations/{conversation_id}/context")
async def api_get_conversation_context(conversation_id: str) -> Dict[str, Any]:
    try:
        return get_conversation_context_steps(conversation_id)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/api/mobile/conversations/{conversation_id}/feed")
async def api_mobile_conversation_feed(
    conversation_id: str,
    since_line: int = -1,
    before_line: int = -1,
    limit: int = 50,
) -> Dict[str, Any]:
    try:
        return get_conversation_chat_feed(
            conversation_id,
            since_line=since_line,
            before_line=before_line,
            limit=limit,
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


def _default_mobile_settings() -> Dict[str, Any]:
    return {
        "show_aux": False,
        "theme": "system",
    }


@app.get("/api/mobile/settings")
async def api_get_mobile_settings() -> Dict[str, Any]:
    store = load_store()
    saved = store.get("mobile_settings") if isinstance(store.get("mobile_settings"), dict) else {}
    res = _default_mobile_settings()
    for k in ("show_aux", "theme"):
        if k in saved:
            res[k] = saved[k]
    return res


@app.post("/api/mobile/settings")
async def api_save_mobile_settings(body: MobileSettingsBody) -> Dict[str, Any]:
    store = load_store()
    cur = _default_mobile_settings()
    if isinstance(store.get("mobile_settings"), dict):
        for k in ("show_aux", "theme"):
            if k in store["mobile_settings"]:
                cur[k] = store["mobile_settings"][k]
    if body.show_aux is not None:
        cur["show_aux"] = bool(body.show_aux)
    if body.theme is not None and body.theme in ("system", "light", "dark"):
        cur["theme"] = body.theme
    store["mobile_settings"] = cur
    save_store(store)
    return cur


@app.get("/api/mobile/conversations/{conversation_id}/stream")
async def api_mobile_conversation_stream(
    conversation_id: str,
    request: Request,
    since_line: int = -1,
) -> StreamingResponse:
    tr_path = BRAIN_DIR / conversation_id / ".system_generated" / "logs" / "transcript.jsonl"

    async def event_stream():
        cursor = int(since_line)
        last_sig: Tuple[int, int] = (-1, -1)
        last_status = ""
        ticks = 0
        try:
            init_data = get_conversation_chat_feed(conversation_id, since_line=cursor, limit=120)
            cursor = int(init_data.get("next_since", cursor))
            last_status = str(init_data.get("status") or "idle")
            if tr_path.is_file():
                st = tr_path.stat()
                last_sig = (st.st_mtime_ns, st.st_size)
            yield f"event: init\ndata: {json.dumps(init_data, ensure_ascii=False)}\n\n"

            while not await request.is_disconnected():
                await asyncio.sleep(1.2)
                ticks += 1
                cur_sig: Tuple[int, int] = (-1, -1)
                if tr_path.is_file():
                    try:
                        st = tr_path.stat()
                        cur_sig = (st.st_mtime_ns, st.st_size)
                    except OSError:
                        pass

                need_check = (cur_sig != last_sig) or (ticks % 3 == 0)
                if need_check:
                    delta = get_conversation_chat_feed(conversation_id, since_line=cursor, limit=0)
                    new_items = delta.get("items") or []
                    new_status = str(delta.get("status") or "idle")
                    if new_items or new_status != last_status or cur_sig != last_sig:
                        last_sig = cur_sig
                        last_status = new_status
                        cursor = int(delta.get("next_since", cursor))
                        yield f"event: delta\ndata: {json.dumps(delta, ensure_ascii=False)}\n\n"
                if ticks % 12 == 0:
                    yield ": keepalive\n\n"
        except asyncio.CancelledError:
            pass

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.post("/api/conversations/{conversation_id}/context/{step_idx}")
async def api_update_conversation_context(
    conversation_id: str, step_idx: int, body: ContextStepUpdateBody
) -> Dict[str, Any]:
    try:
        return update_conversation_context_step(conversation_id, step_idx, body.text)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


# ==================== Skills APIs ====================
@app.get("/api/skills")
async def api_list_skills() -> Dict[str, Any]:
    proj_data = list_projects_and_conversations(include_archived=True)
    custom_names: Dict[str, str] = load_store().get("project_names") or {}
    projects = proj_data.get("projects", [])
    for p in projects:
        pid = p.get("project_id")
        if pid in custom_names and custom_names[pid].strip():
            p["name"] = custom_names[pid].strip()
    skills = list_all_skills(projects)
    return {"skills": skills, "projects": projects}


@app.get("/api/skills/content")
async def api_read_skill_content(path: str) -> Dict[str, Any]:
    try:
        return read_skill_content(path)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/skills/content")
async def api_save_skill_content(body: SkillContentSaveBody) -> Dict[str, Any]:
    try:
        return save_skill_content(body.path, body.content)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/skills/toggle")
async def api_toggle_skill(body: SkillToggleBody) -> Dict[str, Any]:
    try:
        return toggle_skill(body.folder_name, body.scope, body.enable, body.workspace_path)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/skills/assign")
async def api_assign_skill(body: SkillAssignBody) -> Dict[str, Any]:
    try:
        return assign_skill(
            body.source_path, body.target_scope, body.target_workspace_path, body.overwrite
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/skills/create")
async def api_create_skill(body: SkillCreateBody) -> Dict[str, Any]:
    try:
        return create_new_skill(
            body.name,
            body.description,
            body.body,
            body.target_scope,
            body.target_workspace_path,
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/skills/import-local")
async def api_import_skill_local(body: SkillImportLocalBody) -> Dict[str, Any]:
    try:
        return install_skill_from_local(
            body.local_dir, body.target_scope, body.target_workspace_path, body.overwrite
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/skills/delete")
async def api_delete_skill(body: SkillDeleteBody) -> Dict[str, Any]:
    try:
        return delete_skill(body.folder_name, body.scope, body.enabled, body.workspace_path)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


# ==================== MCP APIs ====================
@app.get("/api/mcp")
async def api_list_mcp() -> Dict[str, Any]:
    store = load_store()
    return list_mcp_servers(store.get("disabled_mcp_servers") or {})


@app.post("/api/mcp/upsert")
async def api_upsert_mcp(body: McpUpsertBody) -> Dict[str, Any]:
    name = (body.name or "").strip()
    if not name:
        raise HTTPException(
            status_code=400,
            detail=tr("MCP 名称不能为空", "MCP server name cannot be empty"),
        )
    if not isinstance(body.config, dict) or not (
        body.config.get("command") or body.config.get("url") or body.config.get("serverUrl")
    ):
        raise HTTPException(
            status_code=400,
            detail=tr("MCP 配置必须包含 command 或 url", "MCP config must include command or url"),
        )
    store = load_store()
    disabled = store.setdefault("disabled_mcp_servers", {})
    cfg = read_mcp_config()
    if body.enabled:
        cfg["mcpServers"][name] = body.config
        disabled.pop(name, None)
    else:
        cfg["mcpServers"].pop(name, None)
        disabled[name] = body.config
    backup = write_mcp_config(cfg)
    save_store(store)
    return {"ok": True, "name": name, "enabled": body.enabled, "backup": backup}


@app.post("/api/mcp/import-json")
async def api_import_mcp_json(body: McpImportJsonBody) -> Dict[str, Any]:
    try:
        parsed = parse_mcp_json_snippet(body.raw_json)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    store = load_store()
    disabled = store.setdefault("disabled_mcp_servers", {})
    cfg = read_mcp_config()
    for name, conf in parsed.items():
        cfg["mcpServers"][name] = conf
        disabled.pop(name, None)
    backup = write_mcp_config(cfg)
    save_store(store)
    return {"ok": True, "imported": list(parsed.keys()), "backup": backup}


@app.post("/api/mcp/{server_name}/toggle")
async def api_toggle_mcp(server_name: str, body: McpToggleBody) -> Dict[str, Any]:
    store = load_store()
    disabled = store.setdefault("disabled_mcp_servers", {})
    cfg = read_mcp_config()
    active = cfg["mcpServers"]
    if body.enabled:
        if server_name in disabled:
            active[server_name] = disabled.pop(server_name)
        elif server_name not in active:
            raise HTTPException(
                status_code=404,
                detail=tr(f"未找到 MCP: {server_name}", f"MCP server not found: {server_name}"),
            )
    else:
        if server_name in active:
            disabled[server_name] = active.pop(server_name)
        elif server_name not in disabled:
            raise HTTPException(
                status_code=404,
                detail=tr(f"未找到 MCP: {server_name}", f"MCP server not found: {server_name}"),
            )
    backup = write_mcp_config(cfg)
    save_store(store)
    return {"ok": True, "name": server_name, "enabled": body.enabled, "backup": backup}


@app.delete("/api/mcp/{server_name}")
async def api_delete_mcp(server_name: str) -> Dict[str, Any]:
    store = load_store()
    disabled = store.setdefault("disabled_mcp_servers", {})
    cfg = read_mcp_config()
    removed = False
    if server_name in cfg["mcpServers"]:
        cfg["mcpServers"].pop(server_name)
        removed = True
    if server_name in disabled:
        disabled.pop(server_name)
        removed = True
    if not removed:
        raise HTTPException(
            status_code=404,
            detail=tr(f"未找到 MCP: {server_name}", f"MCP server not found: {server_name}"),
        )
    backup = write_mcp_config(cfg)
    save_store(store)
    return {"ok": True, "deleted": server_name, "backup": backup}


@app.post("/api/mcp/test")
async def api_test_mcp_config(body: McpTestBody) -> Dict[str, Any]:
    return await test_mcp_server_config(body.config)


@app.post("/api/mcp/{server_name}/test")
async def api_test_mcp_by_name(server_name: str) -> Dict[str, Any]:
    store = load_store()
    disabled = store.get("disabled_mcp_servers") or {}
    active = read_mcp_config().get("mcpServers") or {}
    conf = active.get(server_name) or disabled.get(server_name)
    if not conf:
        raise HTTPException(
            status_code=404,
            detail=tr(f"未找到 MCP: {server_name}", f"MCP server not found: {server_name}"),
        )
    res = await test_mcp_server_config(conf)
    res["name"] = server_name
    return res


if __name__ == "__main__":
    uvicorn.run("app:app", host="127.0.0.1", port=63721, reload=False)
