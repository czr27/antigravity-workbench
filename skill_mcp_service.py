import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from i18n import tr
from oauth_client import create_async_client

GEMINI_CONFIG_DIR = Path.home() / ".gemini" / "config"
GLOBAL_SKILLS_DIR = GEMINI_CONFIG_DIR / "skills"
GLOBAL_DISABLED_SKILLS_DIR = GEMINI_CONFIG_DIR / ".disabled_skills"
MCP_CONFIG_FILE = GEMINI_CONFIG_DIR / "mcp_config.json"
DEFAULT_BACKUP_DIR = Path(__file__).resolve().parent / "backups"

_SAFE_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,80}$")


def _validate_skill_name(name: str) -> str:
    n = (name or "").strip()
    if not _SAFE_NAME_RE.match(n):
        raise ValueError(
            tr(
                "Skill 名称仅支持字母、数字、连字符、下划线和点，且长度 1~81",
                "Skill name may only contain letters, digits, hyphens, underscores, and dots (length 1-81)",
            )
        )
    return n


def parse_skill_frontmatter(md_text: str) -> Tuple[str, str]:
    """Parse YAML frontmatter name & description from SKILL.md without PyYAML dependency."""
    name = ""
    desc = ""
    m = re.match(r"^\s*---\s*\r?\n(.*?)\r?\n---", md_text, re.DOTALL)
    if not m:
        return name, desc
    block = m.group(1)
    lines = block.splitlines()
    i = 0
    while i < len(lines):
        ln = lines[i]
        if re.match(r"^\s*name\s*:", ln):
            val = ln.split(":", 1)[1].strip().strip('"').strip("'")
            name = val
            i += 1
        elif re.match(r"^\s*description\s*:", ln):
            val = ln.split(":", 1)[1].strip()
            if val in (">-", ">", "|-", "|"):
                parts: List[str] = []
                i += 1
                while i < len(lines) and (lines[i].startswith("  ") or lines[i].startswith("\t") or not lines[i].strip()):
                    if lines[i].strip():
                        parts.append(lines[i].strip())
                    i += 1
                desc = " ".join(parts)
            else:
                desc = val.strip('"').strip("'")
                i += 1
        else:
            i += 1
    return name, desc


def _scan_skills_in_dir(
    root: Path,
    scope: str,
    enabled: bool,
    project_id: Optional[str] = None,
    project_name: Optional[str] = None,
    workspace_path: Optional[str] = None,
) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    if not root.is_dir():
        return items
    for entry in sorted(root.iterdir(), key=lambda p: p.name.lower()):
        if not entry.is_dir() or entry.name.startswith("."):
            continue
        skill_md = entry / "SKILL.md"
        if not skill_md.is_file():
            continue
        try:
            content = skill_md.read_text(encoding="utf-8", errors="replace")
        except Exception:
            content = ""
        fm_name, fm_desc = parse_skill_frontmatter(content)
        file_count = sum(1 for _ in entry.rglob("*") if _.is_file())
        items.append(
            {
                "folder_name": entry.name,
                "name": fm_name or entry.name,
                "description": fm_desc,
                "scope": scope,  # "global" or "project"
                "enabled": enabled,
                "project_id": project_id,
                "project_name": project_name
                or (
                    tr("全局 (~/.gemini/config)", "Global (~/.gemini/config)")
                    if scope == "global"
                    else ""
                ),
                "workspace_path": workspace_path or "",
                "path": str(entry),
                "skill_md_path": str(skill_md),
                "file_count": file_count,
                "updated_at": int(skill_md.stat().st_mtime),
            }
        )
    return items


def _resolve_skill_dirs(
    scope: str,
    workspace_path: Optional[str] = None,
    global_skills_dir: Path = GLOBAL_SKILLS_DIR,
    global_disabled_dir: Path = GLOBAL_DISABLED_SKILLS_DIR,
) -> Tuple[Path, Path]:
    if scope == "global":
        return global_skills_dir, global_disabled_dir
    if not workspace_path or not workspace_path.strip():
        raise ValueError(
            tr("项目级操作需要提供有效的项目路径", "Project-scoped operation requires a valid workspace path")
        )
    ws = Path(workspace_path.strip())
    return ws / ".agents" / "skills", ws / ".agents" / ".disabled_skills"


def list_all_skills(
    projects: List[Dict[str, Any]],
    global_skills_dir: Path = GLOBAL_SKILLS_DIR,
    global_disabled_dir: Path = GLOBAL_DISABLED_SKILLS_DIR,
) -> List[Dict[str, Any]]:
    results: List[Dict[str, Any]] = []
    results.extend(_scan_skills_in_dir(global_skills_dir, "global", True))
    results.extend(_scan_skills_in_dir(global_disabled_dir, "global", False))

    seen_paths = set()
    for p in projects:
        ws = (p.get("workspace_path") or "").strip()
        if not ws:
            continue
        key = ws.lower()
        if key in seen_paths:
            continue
        seen_paths.add(key)
        ws_path = Path(ws)
        if not ws_path.is_dir():
            continue
        pid = p.get("project_id")
        pname = p.get("name") or ws_path.name
        results.extend(
            _scan_skills_in_dir(ws_path / ".agents" / "skills", "project", True, pid, pname, ws)
        )
        results.extend(
            _scan_skills_in_dir(
                ws_path / ".agents" / ".disabled_skills", "project", False, pid, pname, ws
            )
        )
        # Also detect legacy .agent/skills if present
        legacy_dir = ws_path / ".agent" / "skills"
        if legacy_dir.is_dir():
            results.extend(
                _scan_skills_in_dir(legacy_dir, "project", True, pid, f"{pname} (.agent)", ws)
            )
    return results


def read_skill_content(skill_path: str) -> Dict[str, Any]:
    p = Path(skill_path)
    skill_md = p / "SKILL.md" if p.is_dir() else p
    if not skill_md.is_file():
        raise FileNotFoundError(tr(f"找不到 SKILL.md: {skill_md}", f"SKILL.md not found: {skill_md}"))
    content = skill_md.read_text(encoding="utf-8", errors="replace")
    return {"path": str(skill_md), "content": content}


def save_skill_content(skill_path: str, content: str) -> Dict[str, Any]:
    p = Path(skill_path)
    skill_md = p / "SKILL.md" if p.is_dir() else p
    if skill_md.name != "SKILL.md" or not skill_md.is_file():
        raise ValueError(
            tr("只能编辑已存在的 SKILL.md 文件", "Only existing SKILL.md files can be edited")
        )
    skill_md.write_text(content, encoding="utf-8")
    return {"ok": True, "path": str(skill_md)}


def toggle_skill(
    folder_name: str,
    scope: str,
    enable: bool,
    workspace_path: Optional[str] = None,
    global_skills_dir: Path = GLOBAL_SKILLS_DIR,
    global_disabled_dir: Path = GLOBAL_DISABLED_SKILLS_DIR,
) -> Dict[str, Any]:
    fname = _validate_skill_name(folder_name)
    active_dir, disabled_dir = _resolve_skill_dirs(
        scope, workspace_path, global_skills_dir, global_disabled_dir
    )
    src = (disabled_dir if enable else active_dir) / fname
    dst = (active_dir if enable else disabled_dir) / fname
    if not src.is_dir():
        raise FileNotFoundError(
            tr(f"找不到源 Skill 目录: {src}", f"Source Skill directory not found: {src}")
        )
    if dst.exists():
        raise ValueError(
            tr(f"目标目录已存在同名 Skill: {dst}", f"Skill with the same name already exists at target: {dst}")
        )
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src), str(dst))
    return {"ok": True, "folder_name": fname, "enabled": enable, "path": str(dst)}


def assign_skill(
    source_path: str,
    target_scope: str,
    target_workspace_path: Optional[str] = None,
    overwrite: bool = False,
    global_skills_dir: Path = GLOBAL_SKILLS_DIR,
    global_disabled_dir: Path = GLOBAL_DISABLED_SKILLS_DIR,
) -> Dict[str, Any]:
    src = Path(source_path)
    if not src.is_dir() or not (src / "SKILL.md").is_file():
        raise FileNotFoundError(
            tr(
                f"无效的源 Skill 目录（缺少 SKILL.md）: {src}",
                f"Invalid source Skill directory (missing SKILL.md): {src}",
            )
        )
    fname = _validate_skill_name(src.name)
    target_active, _ = _resolve_skill_dirs(
        target_scope, target_workspace_path, global_skills_dir, global_disabled_dir
    )
    dst = target_active / fname
    if src.resolve() == dst.resolve():
        raise ValueError(tr("源目录与目标目录相同", "Source and target directories are identical"))
    if dst.exists():
        if not overwrite:
            raise ValueError(
                tr(
                    f"目标位置已存在同名 Skill '{fname}'，如需覆盖请勾选覆盖选项",
                    f"Skill '{fname}' already exists at target; check overwrite to replace it",
                )
            )
        shutil.rmtree(str(dst))
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(str(src), str(dst))
    return {"ok": True, "folder_name": fname, "target_path": str(dst)}


def install_skill_from_local(
    local_dir: str,
    target_scope: str = "global",
    target_workspace_path: Optional[str] = None,
    overwrite: bool = False,
    global_skills_dir: Path = GLOBAL_SKILLS_DIR,
    global_disabled_dir: Path = GLOBAL_DISABLED_SKILLS_DIR,
) -> Dict[str, Any]:
    return assign_skill(
        source_path=local_dir,
        target_scope=target_scope,
        target_workspace_path=target_workspace_path,
        overwrite=overwrite,
        global_skills_dir=global_skills_dir,
        global_disabled_dir=global_disabled_dir,
    )


def create_new_skill(
    name: str,
    description: str,
    body: str = "",
    target_scope: str = "global",
    target_workspace_path: Optional[str] = None,
    global_skills_dir: Path = GLOBAL_SKILLS_DIR,
    global_disabled_dir: Path = GLOBAL_DISABLED_SKILLS_DIR,
) -> Dict[str, Any]:
    fname = _validate_skill_name(name)
    target_active, _ = _resolve_skill_dirs(
        target_scope, target_workspace_path, global_skills_dir, global_disabled_dir
    )
    dst = target_active / fname
    if dst.exists():
        raise ValueError(tr(f"已存在同名 Skill: {fname}", f"Skill already exists: {fname}"))
    dst.mkdir(parents=True, exist_ok=True)
    desc_clean = (description or "Custom Antigravity skill.").replace("\n", " ").strip()
    body_text = body.strip() or tr(
        f"# {fname}\n\n在此编写该 Skill 的执行步骤与说明。\n",
        f"# {fname}\n\nWrite the instructions and steps for this Skill here.\n",
    )
    md = f"---\nname: {fname}\ndescription: {desc_clean}\n---\n\n{body_text}\n"
    (dst / "SKILL.md").write_text(md, encoding="utf-8")
    return {"ok": True, "folder_name": fname, "path": str(dst)}


def delete_skill(
    folder_name: str,
    scope: str,
    enabled: bool,
    workspace_path: Optional[str] = None,
    global_skills_dir: Path = GLOBAL_SKILLS_DIR,
    global_disabled_dir: Path = GLOBAL_DISABLED_SKILLS_DIR,
) -> Dict[str, Any]:
    fname = _validate_skill_name(folder_name)
    active_dir, disabled_dir = _resolve_skill_dirs(
        scope, workspace_path, global_skills_dir, global_disabled_dir
    )
    target = (active_dir if enabled else disabled_dir) / fname
    if not target.is_dir():
        raise FileNotFoundError(
            tr(f"找不到要删除的 Skill 目录: {target}", f"Skill directory to delete not found: {target}")
        )
    shutil.rmtree(str(target))
    return {"ok": True, "deleted": str(target)}


# ==================== MCP Config Management ====================
def backup_mcp_config(
    mcp_file: Path = MCP_CONFIG_FILE,
    backup_dir: Path = DEFAULT_BACKUP_DIR,
    keep: int = 10,
) -> Optional[str]:
    if not mcp_file.is_file() or mcp_file.stat().st_size == 0:
        return None
    backup_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    dst = backup_dir / f"mcp_config_{ts}_{int(time.time() * 1000) % 1000:03d}.json"
    shutil.copy2(str(mcp_file), str(dst))
    backups = sorted(
        backup_dir.glob("mcp_config_*.json"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for old in backups[keep:]:
        try:
            old.unlink()
        except Exception:
            pass
    return str(dst)


def read_mcp_config(mcp_file: Path = MCP_CONFIG_FILE) -> Dict[str, Any]:
    if not mcp_file.is_file():
        return {"mcpServers": {}}
    raw = mcp_file.read_text(encoding="utf-8", errors="replace").strip()
    if not raw:
        return {"mcpServers": {}}
    data = json.loads(raw)
    if not isinstance(data, dict):
        return {"mcpServers": {}}
    if not isinstance(data.get("mcpServers"), dict):
        data["mcpServers"] = {}
    return data


def write_mcp_config(
    data: Dict[str, Any],
    mcp_file: Path = MCP_CONFIG_FILE,
    backup_dir: Path = DEFAULT_BACKUP_DIR,
) -> Optional[str]:
    backup_path = backup_mcp_config(mcp_file, backup_dir)
    mcp_file.parent.mkdir(parents=True, exist_ok=True)
    tmp = mcp_file.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(str(tmp), str(mcp_file))
    return backup_path


def list_mcp_servers(
    disabled_map: Dict[str, Any],
    mcp_file: Path = MCP_CONFIG_FILE,
) -> Dict[str, Any]:
    cfg = read_mcp_config(mcp_file)
    active_map: Dict[str, Any] = cfg.get("mcpServers") or {}
    servers: List[Dict[str, Any]] = []

    for name, conf in sorted(active_map.items()):
        if not isinstance(conf, dict):
            continue
        transport = "http" if (conf.get("url") or conf.get("serverUrl")) else "stdio"
        servers.append(
            {
                "name": name,
                "enabled": True,
                "transport": transport,
                "config": conf,
            }
        )

    for name, conf in sorted((disabled_map or {}).items()):
        if name in active_map or not isinstance(conf, dict):
            continue
        transport = "http" if (conf.get("url") or conf.get("serverUrl")) else "stdio"
        servers.append(
            {
                "name": name,
                "enabled": False,
                "transport": transport,
                "config": conf,
            }
        )

    return {"config_path": str(mcp_file), "servers": servers}


def parse_mcp_json_snippet(raw_json: str) -> Dict[str, Dict[str, Any]]:
    """Accept either {"mcpServers": {...}}, {"server-name": {"command": ...}}, or a single server config."""
    text = (raw_json or "").strip()
    if not text:
        raise ValueError(tr("JSON 内容不能为空", "JSON content cannot be empty"))
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError(tr("JSON 根节点必须是对象", "JSON root must be an object"))

    if isinstance(data.get("mcpServers"), dict):
        servers = data["mcpServers"]
    elif "command" in data or "url" in data or "serverUrl" in data:
        raise ValueError(
            tr(
                '单条配置请包在 {"server-name": { ... }} 或 {"mcpServers": { ... }} 中以提供名称',
                'Wrap single server config in {"server-name": { ... }} or {"mcpServers": { ... }} to provide a name',
            )
        )
    else:
        servers = data

    parsed: Dict[str, Dict[str, Any]] = {}
    for name, conf in servers.items():
        sname = str(name).strip()
        if not sname:
            continue
        if not isinstance(conf, dict):
            raise ValueError(
                tr(
                    f"MCP '{sname}' 的配置必须是 JSON 对象",
                    f"Configuration for MCP '{sname}' must be a JSON object",
                )
            )
        if not (conf.get("command") or conf.get("url") or conf.get("serverUrl")):
            raise ValueError(
                tr(
                    f"MCP '{sname}' 必须包含 command (Stdio) 或 url (Streamable HTTP)",
                    f"MCP '{sname}' must include command (Stdio) or url (Streamable HTTP)",
                )
            )
        parsed[sname] = conf

    if not parsed:
        raise ValueError(
            tr("未解析出任何有效的 MCP 服务器配置", "No valid MCP server configurations found")
        )
    return parsed


def _parse_jsonrpc_from_sse_or_json(text: str) -> Optional[Dict[str, Any]]:
    raw = (text or "").strip()
    if not raw:
        return None
    if raw.startswith("{"):
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
    for line in raw.splitlines():
        s = line.strip()
        if s.startswith("data:"):
            payload = s[5:].strip()
            if payload.startswith("{"):
                try:
                    obj = json.loads(payload)
                    if isinstance(obj, dict):
                        return obj
                except Exception:
                    continue
    return None


def _test_stdio_mcp_sync(config: Dict[str, Any], timeout: float = 12.0) -> Dict[str, Any]:
    started = time.time()
    cmd = str(config.get("command") or "").strip()
    if not cmd:
        return {
            "ok": False,
            "transport": "stdio",
            "latency_ms": 0,
            "error": tr("缺少 command", "Missing command"),
        }
    args = [str(a) for a in (config.get("args") or [])]
    env = os.environ.copy()
    if isinstance(config.get("env"), dict):
        for k, v in config["env"].items():
            env[str(k)] = str(v)

    resolved_cmd = shutil.which(cmd) or cmd
    kwargs: Dict[str, Any] = {
        "stdin": subprocess.PIPE,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "env": env,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = 0x08000000  # CREATE_NO_WINDOW

    proc: Optional[subprocess.Popen] = None
    stderr_lines: List[str] = []

    try:
        proc = subprocess.Popen([resolved_cmd] + args, **kwargs)
    except Exception as exc:
        return {
            "ok": False,
            "transport": "stdio",
            "latency_ms": int((time.time() - started) * 1000),
            "error": tr(
                f"启动进程失败: {type(exc).__name__}: {exc}",
                f"Failed to spawn process: {type(exc).__name__}: {exc}",
            ),
        }

    def _drain_stderr() -> None:
        if not proc or not proc.stderr:
            return
        try:
            for raw_line in iter(proc.stderr.readline, b""):
                txt = raw_line.decode("utf-8", errors="replace").strip()
                if txt and len(stderr_lines) < 20:
                    stderr_lines.append(txt)
        except Exception:
            pass

    t_err = threading.Thread(target=_drain_stderr, daemon=True)
    t_err.start()

    def _send(obj: Dict[str, Any]) -> None:
        assert proc and proc.stdin
        payload = (json.dumps(obj, separators=(",", ":")) + "\n").encode("utf-8")
        proc.stdin.write(payload)
        proc.stdin.flush()

    def _read_response(target_id: int, wait_sec: float) -> Optional[Dict[str, Any]]:
        result_holder: List[Optional[Dict[str, Any]]] = [None]

        def _reader() -> None:
            assert proc and proc.stdout
            for raw_line in iter(proc.stdout.readline, b""):
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line or not line.startswith("{"):
                    continue
                try:
                    msg = json.loads(line)
                except Exception:
                    continue
                if isinstance(msg, dict) and msg.get("id") == target_id:
                    result_holder[0] = msg
                    return

        th = threading.Thread(target=_reader, daemon=True)
        th.start()
        th.join(wait_sec)
        return result_holder[0]

    try:
        init_req = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "antigravity-workbench", "version": "1.0.0"},
            },
        }
        _send(init_req)
        init_resp = _read_response(1, timeout)
        latency_ms = int((time.time() - started) * 1000)

        if not init_resp:
            rc = proc.poll()
            err_tail = " | ".join(stderr_lines[-3:])
            detail = (
                tr(f"进程已退出(code={rc})", f"Process exited (code={rc})")
                if rc is not None
                else tr(f"握手超时({int(timeout)}s)", f"Handshake timed out ({int(timeout)}s)")
            )
            if err_tail:
                detail += f": {err_tail[:240]}"
            return {
                "ok": False,
                "transport": "stdio",
                "latency_ms": latency_ms,
                "error": detail,
            }

        if "error" in init_resp:
            return {
                "ok": False,
                "transport": "stdio",
                "latency_ms": latency_ms,
                "error": tr(
                    f"initialize 返回错误: {init_resp['error']}",
                    f"initialize returned error: {init_resp['error']}",
                ),
            }

        res_body = init_resp.get("result") or {}
        server_info = res_body.get("serverInfo") or {}
        proto_ver = res_body.get("protocolVersion") or ""

        # Optional tools/list probe
        tools_count: Optional[int] = None
        tools_sample: List[str] = []
        try:
            _send({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
            _send({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
            tools_resp = _read_response(2, 4.0)
            if tools_resp and isinstance(tools_resp.get("result"), dict):
                tools = tools_resp["result"].get("tools") or []
                tools_count = len(tools)
                tools_sample = [str(t.get("name") or "") for t in tools[:10] if isinstance(t, dict)]
        except Exception:
            pass

        return {
            "ok": True,
            "transport": "stdio",
            "latency_ms": latency_ms,
            "server_info": server_info,
            "protocol_version": proto_ver,
            "tools_count": tools_count,
            "tools_sample": tools_sample,
            "error": None,
        }
    except Exception as exc:
        return {
            "ok": False,
            "transport": "stdio",
            "latency_ms": int((time.time() - started) * 1000),
            "error": f"{type(exc).__name__}: {exc}",
        }
    finally:
        if proc:
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            for pipe in (proc.stdin, proc.stdout, proc.stderr):
                if pipe:
                    try:
                        pipe.close()
                    except Exception:
                        pass


async def _test_http_mcp_async(config: Dict[str, Any], timeout: float = 12.0) -> Dict[str, Any]:
    started = time.time()
    url = str(config.get("url") or config.get("serverUrl") or "").strip()
    if not url:
        return {"ok": False, "transport": "http", "latency_ms": 0, "error": tr("缺少 url", "Missing url")}

    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if isinstance(config.get("headers"), dict):
        for k, v in config["headers"].items():
            headers[str(k)] = str(v)

    init_req = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "antigravity-workbench", "version": "1.0.0"},
        },
    }

    try:
        async with create_async_client(timeout=timeout) as client:
            resp = await client.post(url, json=init_req, headers=headers)
            latency_ms = int((time.time() - started) * 1000)
            if resp.status_code >= 400:
                return {
                    "ok": False,
                    "transport": "http",
                    "latency_ms": latency_ms,
                    "error": f"HTTP {resp.status_code}: {resp.text[:240]}",
                }
            init_resp = _parse_jsonrpc_from_sse_or_json(resp.text)
            if not init_resp:
                return {
                    "ok": False,
                    "transport": "http",
                    "latency_ms": latency_ms,
                    "error": tr(
                        f"HTTP {resp.status_code} 但响应不是有效 MCP JSON-RPC: {resp.text[:160]}",
                        f"HTTP {resp.status_code} response is not valid MCP JSON-RPC: {resp.text[:160]}",
                    ),
                }
            if "error" in init_resp:
                return {
                    "ok": False,
                    "transport": "http",
                    "latency_ms": latency_ms,
                    "error": tr(
                        f"initialize 返回错误: {init_resp['error']}",
                        f"initialize returned error: {init_resp['error']}",
                    ),
                }

            res_body = init_resp.get("result") or {}
            server_info = res_body.get("serverInfo") or {}
            proto_ver = res_body.get("protocolVersion") or ""

            tools_count: Optional[int] = None
            tools_sample: List[str] = []
            try:
                session_id = resp.headers.get("mcp-session-id") or resp.headers.get("Mcp-Session-Id")
                req_headers = dict(headers)
                if session_id:
                    req_headers["Mcp-Session-Id"] = session_id
                t_resp = await client.post(
                    url,
                    json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                    headers=req_headers,
                )
                if t_resp.status_code < 400:
                    t_json = _parse_jsonrpc_from_sse_or_json(t_resp.text)
                    if t_json and isinstance(t_json.get("result"), dict):
                        tools = t_json["result"].get("tools") or []
                        tools_count = len(tools)
                        tools_sample = [str(t.get("name") or "") for t in tools[:10] if isinstance(t, dict)]
            except Exception:
                pass

            return {
                "ok": True,
                "transport": "http",
                "latency_ms": latency_ms,
                "server_info": server_info,
                "protocol_version": proto_ver,
                "tools_count": tools_count,
                "tools_sample": tools_sample,
                "error": None,
            }
    except Exception as exc:
        msg = str(exc).strip()
        return {
            "ok": False,
            "transport": "http",
            "latency_ms": int((time.time() - started) * 1000),
            "error": f"{type(exc).__name__}: {msg}" if msg else type(exc).__name__,
        }


async def test_mcp_server_config(
    config: Dict[str, Any], timeout: float = 12.0
) -> Dict[str, Any]:
    if not isinstance(config, dict):
        return {
            "ok": False,
            "transport": "unknown",
            "latency_ms": 0,
            "error": tr("配置必须是对象", "Config must be an object"),
        }
    if config.get("url") or config.get("serverUrl"):
        return await _test_http_mcp_async(config, timeout=timeout)
    return await asyncio.get_event_loop().run_in_executor(
        None, _test_stdio_mcp_sync, config, timeout
    )
