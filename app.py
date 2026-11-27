import asyncio
import json
import secrets
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
import uvicorn

from antigravity_switcher import (
    close_antigravity_processes,
    detect_antigravity_exe_path,
    get_antigravity_runtime_status,
    launch_antigravity,
    write_antigravity_switch_credentials,
)
from conversation_service import (
    clone_conversation,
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
from host_importer import scan_host_cockpit_accounts
from i18n import reset_lang, set_lang, tr
from oauth_client import (
    build_auth_url,
    exchange_code_for_tokens,
    fetch_user_email,
    refresh_access_token,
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
if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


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


def save_store(store: Dict[str, Any]) -> None:
    DATA_FILE.write_text(json.dumps(store, ensure_ascii=False, indent=2), encoding="utf-8")


def add_log(entry: Dict[str, Any]) -> None:
    store = load_store()
    logs: List[Dict[str, Any]] = store.get("logs", [])
    logs.insert(0, entry)
    store["logs"] = logs[:200]
    save_store(store)


class AccountCreate(BaseModel):
    email: str
    refresh_token: str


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


@app.on_event("startup")
async def start_scheduler() -> None:
    async def _loop() -> None:
        while True:
            store = load_store()
            mins = max(1, int(store.get("interval_minutes", 5)))
            await asyncio.sleep(mins * 60)
            try:
                await run_refresh_cycle(load_store, save_store, add_log)
            except Exception as exc:
                msg = str(exc).strip()
                err = f"{type(exc).__name__}: {msg}" if msg else type(exc).__name__
                add_log({"ts": int(time.time()), "type": "scheduler_error", "error": err})

    asyncio.create_task(_loop())


@app.get("/", response_class=HTMLResponse)
async def index() -> HTMLResponse:
    html_path = STATIC_DIR / "index.html"
    if not html_path.exists():
        return HTMLResponse("<h1>static/index.html not found</h1>", status_code=404)
    return HTMLResponse(html_path.read_text(encoding="utf-8"))


@app.get("/api/state")
async def get_state() -> Dict[str, Any]:
    return load_store()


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


@app.post("/api/accounts")
async def add_account(body: AccountCreate) -> Dict[str, Any]:
    store = load_store()
    accounts = store.get("accounts", [])
    for acc in accounts:
        if acc["email"].lower() == body.email.strip().lower():
            acc["refresh_token"] = body.refresh_token.strip()
            save_store(store)
            return acc
    acc = {
        "id": str(uuid.uuid4()),
        "email": body.email.strip(),
        "refresh_token": body.refresh_token.strip(),
        "enabled": True,
        "quota": None,
        "last_refreshed_at": None,
    }
    accounts.append(acc)
    store["accounts"] = accounts
    save_store(store)
    return acc


@app.delete("/api/accounts/{account_id}")
async def delete_account(account_id: str) -> Dict[str, bool]:
    store = load_store()
    store["accounts"] = [a for a in store.get("accounts", []) if a["id"] != account_id]
    save_store(store)
    return {"ok": True}


@app.post("/api/accounts/import-host")
async def import_host_accounts() -> Dict[str, Any]:
    found = scan_host_cockpit_accounts()
    store = load_store()
    accounts = store.get("accounts", [])
    existing = {a["email"].lower(): a for a in accounts}
    added = 0
    for item in found:
        key = item["email"].lower()
        if key in existing:
            existing[key]["refresh_token"] = item["refresh_token"]
        else:
            accounts.append(
                {
                    "id": str(uuid.uuid4()),
                    "email": item["email"],
                    "refresh_token": item["refresh_token"],
                    "enabled": True,
                    "quota": None,
                    "last_refreshed_at": None,
                }
            )
            added += 1
    store["accounts"] = accounts
    save_store(store)
    return {"found": len(found), "added": added}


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
    await add_account(AccountCreate(email=email, refresh_token=rt))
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
    res = execute_commands_sync(
        rendered_cmds,
        {
            "WAKEUP_ACCOUNT_EMAIL": account_email,
            "WAKEUP_MODEL": model_key,
            "WAKEUP_QUOTA_PERCENT": str(cur_pct if cur_pct is not None else ""),
            "WAKEUP_PREV_PERCENT": str(prev_pct if prev_pct is not None else ""),
        },
    )
    res["rendered_commands"] = rendered_cmds
    res["rendered_command"] = rendered_cmds[0]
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


@app.post("/api/accounts/{account_id}/switch")
async def api_switch_account(
    account_id: str, body: SwitchAccountBody
) -> Dict[str, Any]:
    store = load_store()
    acc = next((a for a in store.get("accounts", []) if a.get("id") == account_id), None)
    if not acc:
        raise HTTPException(status_code=404, detail=tr("账号不存在", "Account not found"))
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

    # 4. Relaunch Antigravity
    launched_pid = None
    launch_error = None
    if body.restart and exe_path:
        try:
            launched_pid = await asyncio.get_event_loop().run_in_executor(
                None, launch_antigravity, exe_path
            )
        except Exception as exc:
            launch_error = str(exc)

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
        "email": acc.get("email"),
        "closed_previous": closed,
        "launched_pid": launched_pid,
        "launch_error": launch_error,
        "exe_path": exe_path,
        "targets": write_res.get("targets", []),
    }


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
