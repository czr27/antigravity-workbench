import json
import os
import re
import shutil
import sqlite3
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote, unquote

from i18n import tr

GEMINI_DIR = Path.home() / ".gemini" / "antigravity"
ANNOTATIONS_DIR = GEMINI_DIR / "annotations"
SUMMARIES_DB = GEMINI_DIR / "conversation_summaries.db"
BRAIN_DIR = GEMINI_DIR / "brain"
CONV_DIR = GEMINI_DIR / "conversations"
PROJECTS_CONFIG_DIR = Path.home() / ".gemini" / "config" / "projects"
HIDDEN_PROJECTS_DIR = Path.home() / ".gemini" / "config" / ".hidden_projects"
DEFAULT_BACKUP_DIR = Path(__file__).resolve().parent / "backups"
OUTSIDE_PROJECT_ID = "outside-of-project"


def _connect_db(path: Path) -> sqlite3.Connection:
    if not path.exists():
        raise FileNotFoundError(f"Database not found: {path}")
    conn = sqlite3.connect(str(path), timeout=10.0)
    return conn


def backup_summaries_db(
    db_path: Path = SUMMARIES_DB,
    backup_dir: Path = DEFAULT_BACKUP_DIR,
    keep: int = 10,
) -> Optional[str]:
    if not db_path.exists():
        return None
    backup_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    dst = backup_dir / f"conversation_summaries_{ts}_{int(time.time() * 1000) % 1000:03d}.db"
    shutil.copy2(str(db_path), str(dst))

    backups = sorted(
        backup_dir.glob("conversation_summaries_*.db"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for old in backups[keep:]:
        try:
            old.unlink()
        except Exception:
            pass
    return str(dst)


def uri_to_local_path(uri: str) -> str:
    if not uri:
        return ""
    s = uri.strip()
    if s.startswith("file:///"):
        s = s[len("file:///"):]
    elif s.startswith("file://"):
        s = s[len("file://"):]
    s = unquote(s)
    if os.name == "nt":
        # e:/foo/bar -> E:\foo\bar
        if len(s) >= 2 and s[1] == ":":
            s = s[0].upper() + s[1:]
        s = s.replace("/", "\\")
    return s


def local_path_to_uris(local_path: str) -> Tuple[str, str]:
    """Return (encoded_uri, colon_uri) matching Antigravity's Windows URI conventions."""
    p = local_path.strip().rstrip("\\/")
    if not p:
        return "", ""
    p_posix = p.replace("\\", "/")
    if len(p_posix) >= 2 and p_posix[1] == ":":
        drive = p_posix[0].lower()
        rest = p_posix[2:]
        encoded_rest = quote(rest, safe="/")
        encoded_uri = f"file:///{drive}%3A{encoded_rest}"
        colon_uri = f"file:///{drive}:{encoded_rest}"
        return encoded_uri, colon_uri
    encoded_rest = quote(p_posix, safe="/")
    uri = f"file://{encoded_rest}" if encoded_rest.startswith("/") else f"file:///{encoded_rest}"
    return uri, uri


def _parse_workspace_uris(raw: str) -> List[str]:
    if not raw or not raw.strip():
        return []
    try:
        val = json.loads(raw)
        if isinstance(val, list):
            return [str(x) for x in val if isinstance(x, str) and x.strip()]
    except Exception:
        pass
    return [raw.strip()]


def _encode_varint(v: int) -> bytes:
    res = bytearray()
    while True:
        b = v & 0x7F
        v >>= 7
        if v:
            res.append(b | 0x80)
        else:
            res.append(b)
            break
    return bytes(res)


def _decode_protobuf(raw: bytes) -> List[Tuple[int, int, Any]]:
    fields: List[Tuple[int, int, Any]] = []
    i = 0
    n = len(raw)
    while i < n:
        tag = 0
        shift = 0
        while i < n:
            b = raw[i]
            tag |= (b & 0x7F) << shift
            i += 1
            shift += 7
            if not (b & 0x80):
                break
        field_num = tag >> 3
        wire_type = tag & 0x7
        if wire_type == 0:
            val = 0
            s = 0
            while i < n:
                b = raw[i]
                val |= (b & 0x7F) << s
                i += 1
                s += 7
                if not (b & 0x80):
                    break
            fields.append((field_num, wire_type, val))
        elif wire_type == 2:
            length = 0
            s = 0
            while i < n:
                b = raw[i]
                length |= (b & 0x7F) << s
                i += 1
                s += 7
                if not (b & 0x80):
                    break
            val_bytes = raw[i : i + length]
            i += length
            fields.append((field_num, wire_type, val_bytes))
        elif wire_type == 1:
            fields.append((field_num, wire_type, raw[i : i + 8]))
            i += 8
        elif wire_type == 5:
            fields.append((field_num, wire_type, raw[i : i + 4]))
            i += 4
        else:
            break
    return fields


def _encode_protobuf(fields: List[Tuple[int, int, Any]]) -> bytes:
    res = bytearray()
    for f_num, w_type, val in fields:
        tag = (f_num << 3) | w_type
        res.extend(_encode_varint(tag))
        if w_type == 0:
            res.extend(_encode_varint(int(val)))
        elif w_type == 2:
            b = val if isinstance(val, (bytes, bytearray)) else str(val).encode("utf-8")
            res.extend(_encode_varint(len(b)))
            res.extend(b)
        elif w_type in (1, 5):
            res.extend(val)
    return bytes(res)


def _rewrite_workspace_submsg(raw_sub: bytes, colon_uri: str) -> bytes:
    """Update field 1 (workspace uri) and field 2 (git root uri, if present) in a workspace protobuf sub-message."""
    colon_b = colon_uri.encode("utf-8")
    try:
        sub_fields = _decode_protobuf(raw_sub)
    except Exception:
        return _encode_protobuf([(1, 2, colon_b), (2, 2, colon_b)])
    out: List[Tuple[int, int, Any]] = []
    seen_1 = False
    for f_num, w_type, val in sub_fields:
        if f_num == 1 and w_type == 2:
            out.append((1, 2, colon_b))
            seen_1 = True
        elif f_num == 2 and w_type == 2:
            out.append((2, 2, colon_b))
        else:
            out.append((f_num, w_type, val))
    if not seen_1:
        out.insert(0, (1, 2, colon_b))
    return _encode_protobuf(out)


def _rewrite_summary_blob_workspace(
    raw_summary: bytes,
    colon_uri: str,
    encoded_uri: str,
) -> bytes:
    """
    Rewrite embedded workspace URIs inside conversation_summaries.raw_summary protobuf:
    - field 9: workspace sub-message (sub-fields 1 & 2 = colon_uri)
    - field 17: embedded trajectory metadata sub-message (sub-field 1 = workspace sub-msg, sub-field 7 = encoded_uri)
    """
    if not raw_summary or not colon_uri:
        return raw_summary
    try:
        fields = _decode_protobuf(raw_summary)
    except Exception:
        return raw_summary

    encoded_b = encoded_uri.encode("utf-8") if encoded_uri else b""
    out: List[Tuple[int, int, Any]] = []
    changed = False
    for f_num, w_type, val in fields:
        if f_num == 9 and w_type == 2 and isinstance(val, (bytes, bytearray)):
            new_val = _rewrite_workspace_submsg(bytes(val), colon_uri)
            out.append((f_num, w_type, new_val))
            changed = True
        elif f_num == 17 and w_type == 2 and isinstance(val, (bytes, bytearray)):
            try:
                inner = _decode_protobuf(bytes(val))
                new_inner: List[Tuple[int, int, Any]] = []
                for inf_num, inw_type, inval in inner:
                    if inf_num == 1 and inw_type == 2 and isinstance(inval, (bytes, bytearray)):
                        new_inner.append((1, 2, _rewrite_workspace_submsg(bytes(inval), colon_uri)))
                        changed = True
                    elif inf_num == 7 and inw_type == 2 and encoded_b:
                        new_inner.append((7, 2, encoded_b))
                        changed = True
                    else:
                        new_inner.append((inf_num, inw_type, inval))
                out.append((f_num, w_type, _encode_protobuf(new_inner)))
            except Exception:
                out.append((f_num, w_type, val))
        else:
            out.append((f_num, w_type, val))
    return _encode_protobuf(out) if changed else raw_summary


def _update_conv_db_workspace(
    conv_db_path: Path,
    target_project_id: str,
    encoded_uri: str,
    colon_uri: str,
) -> None:
    if not conv_db_path.exists():
        return
    try:
        conn = _connect_db(conv_db_path)
        cur = conn.cursor()
        cur.execute("SELECT data FROM trajectory_metadata_blob WHERE id = 'main'")
        row = cur.fetchone()
        if row and row[0]:
            fields = _decode_protobuf(row[0])
            new_fields: List[Tuple[int, int, Any]] = []
            seen_project = False
            old_ws_sub: Optional[bytes] = None
            for f_num, w_type, val in fields:
                if f_num == 1 and w_type == 2 and isinstance(val, (bytes, bytearray)):
                    if old_ws_sub is None:
                        old_ws_sub = bytes(val)
                    continue
                if f_num == 7:
                    continue
                if f_num == 18:
                    new_fields.append((18, 2, target_project_id.encode("utf-8")))
                    seen_project = True
                else:
                    new_fields.append((f_num, w_type, val))
            if encoded_uri:
                if old_ws_sub is not None:
                    sub_msg = _rewrite_workspace_submsg(old_ws_sub, colon_uri)
                else:
                    sub_msg = _encode_protobuf([(1, 2, colon_uri.encode("utf-8")), (2, 2, colon_uri.encode("utf-8"))])
                new_fields.insert(0, (1, 2, sub_msg))
                new_fields.append((7, 2, encoded_uri.encode("utf-8")))
            if not seen_project:
                new_fields.append((18, 2, target_project_id.encode("utf-8")))
            new_blob = _encode_protobuf(new_fields)
            cur.execute(
                "UPDATE trajectory_metadata_blob SET data = ? WHERE id = 'main'",
                (new_blob,),
            )
            conn.commit()
        conn.close()
    except Exception:
        pass


def _is_archived_from_pbtxt(cid: str, fallback: int, annotations_dir: Path = ANNOTATIONS_DIR) -> bool:
    pbtxt = annotations_dir / f"{cid}.pbtxt"
    if pbtxt.is_file():
        try:
            content = pbtxt.read_text(encoding="utf-8", errors="replace")
            return bool(re.search(r"archived:\s*true", content))
        except Exception:
            pass
    return bool(fallback)


def _scan_project_configs(
    projects_dir: Path = PROJECTS_CONFIG_DIR,
    hidden_dir: Path = HIDDEN_PROJECTS_DIR,
) -> Dict[str, Dict[str, Any]]:
    result: Dict[str, Dict[str, Any]] = {}
    for folder, legacy_hidden in ((hidden_dir, True), (projects_dir, False)):
        if not folder.is_dir():
            continue
        for f in sorted(folder.glob("*.json")):
            try:
                data = json.loads(f.read_text(encoding="utf-8", errors="replace"))
            except Exception:
                continue
            if not isinstance(data, dict):
                continue
            pid = str(data.get("id") or f.stem).strip()
            if not pid:
                continue
            name = str(data.get("name") or "").strip()
            folder_uri = ""
            resources = (data.get("projectResources") or {}).get("resources") or []
            if isinstance(resources, list):
                for res in resources:
                    if not isinstance(res, dict):
                        continue
                    git_folder = res.get("gitFolder")
                    if isinstance(git_folder, dict) and git_folder.get("folderUri"):
                        folder_uri = str(git_folder["folderUri"]).strip()
                        break
                    if res.get("folderUri"):
                        folder_uri = str(res["folderUri"]).strip()
                        break
            is_hidden = legacy_hidden or bool(data.get("archived", False))
            result[pid] = {
                "project_id": pid,
                "name": name,
                "workspace_uri": folder_uri,
                "workspace_path": uri_to_local_path(folder_uri) if folder_uri else "",
                "hidden": is_hidden,
                "config_path": str(f),
            }
    return result


def _find_project_config_file(
    project_id: str,
    projects_dir: Path = PROJECTS_CONFIG_DIR,
    hidden_dir: Path = HIDDEN_PROJECTS_DIR,
) -> Optional[Path]:
    for folder in (projects_dir, hidden_dir):
        p = folder / f"{project_id}.json"
        if p.is_file():
            return p
    return None


def set_project_hidden(
    project_id: str,
    hidden: bool,
    projects_dir: Path = PROJECTS_CONFIG_DIR,
    hidden_dir: Path = HIDDEN_PROJECTS_DIR,
    summaries_db: Path = SUMMARIES_DB,
    annotations_dir: Path = ANNOTATIONS_DIR,
    backup_dir: Path = DEFAULT_BACKUP_DIR,
    previously_archived_cids: Optional[List[str]] = None,
) -> Dict[str, Any]:
    pid = (project_id or "").strip()
    if not pid or pid == OUTSIDE_PROJECT_ID:
        raise ValueError(tr("不能隐藏无项目区", "Cannot hide the default No-Project area"))

    # Migrate from legacy .hidden_projects if present, keeping file inside projects_dir
    # because Antigravity checks Project.archived inside projects/<pid>.json.
    projects_dir.mkdir(parents=True, exist_ok=True)
    active_cfg = projects_dir / f"{pid}.json"
    legacy_cfg = hidden_dir / f"{pid}.json"
    if not active_cfg.is_file() and legacy_cfg.is_file():
        shutil.move(str(legacy_cfg), str(active_cfg))

    if not active_cfg.is_file():
        raise FileNotFoundError(
            tr(f"未找到项目配置文件: {active_cfg}", f"Project config file not found: {active_cfg}")
        )

    data = json.loads(active_cfg.read_text(encoding="utf-8", errors="replace"))
    if not isinstance(data, dict):
        raise ValueError(
            tr(f"项目配置文件格式无效: {active_cfg}", f"Invalid project config file format: {active_cfg}")
        )

    if hidden:
        data["archived"] = True
    else:
        data.pop("archived", None)
    tmp = active_cfg.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(str(tmp), str(active_cfg))

    affected_cids: List[str] = []
    if summaries_db.is_file():
        if hidden:
            conn = _connect_db(summaries_db)
            rows = conn.execute(
                "SELECT conversation_id FROM conversation_summaries WHERE project_id = ?",
                (pid,),
            ).fetchall()
            conn.close()
            for (cid,) in rows:
                if not _is_archived_from_pbtxt(cid, 0, annotations_dir):
                    set_conversation_archived(
                        cid, True, summaries_db, annotations_dir, backup_dir
                    )
                    affected_cids.append(cid)
        else:
            for cid in previously_archived_cids or []:
                try:
                    set_conversation_archived(
                        cid, False, summaries_db, annotations_dir, backup_dir
                    )
                    affected_cids.append(cid)
                except Exception:
                    pass

    return {
        "ok": True,
        "project_id": pid,
        "hidden": hidden,
        "path": str(active_cfg),
        "affected_conversations": affected_cids,
    }


def rename_project_config(
    project_id: str,
    new_name: str,
    projects_dir: Path = PROJECTS_CONFIG_DIR,
    hidden_dir: Path = HIDDEN_PROJECTS_DIR,
) -> bool:
    cfg_path = _find_project_config_file(project_id, projects_dir, hidden_dir)
    if not cfg_path or not new_name.strip():
        return False
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8", errors="replace"))
        if not isinstance(data, dict):
            return False
        data["name"] = new_name.strip()
        tmp = cfg_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(str(tmp), str(cfg_path))
        return True
    except Exception:
        return False


def _sync_project_config_uri(
    project_id: str,
    encoded_uri: str,
    projects_dir: Path = PROJECTS_CONFIG_DIR,
    hidden_dir: Path = HIDDEN_PROJECTS_DIR,
) -> bool:
    cfg_path = _find_project_config_file(project_id, projects_dir, hidden_dir)
    if not cfg_path:
        return False
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8", errors="replace"))
        if not isinstance(data, dict):
            return False
        pr = data.setdefault("projectResources", {})
        resources = pr.get("resources")
        if isinstance(resources, list) and resources and isinstance(resources[0], dict):
            first_res = resources[0]
            if isinstance(first_res.get("gitFolder"), dict):
                first_res["gitFolder"]["folderUri"] = encoded_uri
                # Keep gitFolder clean; remove any duplicate top-level folderUri injected earlier
                first_res.pop("folderUri", None)
            else:
                first_res["folderUri"] = encoded_uri
        else:
            pr["resources"] = [{"folderUri": encoded_uri}]
        tmp = cfg_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(str(tmp), str(cfg_path))
        return True
    except Exception:
        return False


_CHECKPOINT_COUNT_CACHE: Dict[str, Tuple[int, int, int]] = {}
_CONV_TOKENS_CACHE: Dict[str, Tuple[int, int, Tuple[int, int, int]]] = {}


def _get_conversation_token_stats(cid: str, brain_dir: Path = BRAIN_DIR) -> Tuple[int, int, int]:
    """Return (total_tokens, total_prompt_tokens, total_cache_read_tokens) with mtime+size caching."""
    transcript_path = brain_dir / cid / ".system_generated" / "logs" / "transcript.jsonl"
    try:
        st = transcript_path.stat()
    except OSError:
        return (0, 0, 0)
    key = str(transcript_path)
    cached = _CONV_TOKENS_CACHE.get(key)
    if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
        return cached[2]
    total_tokens = 0
    total_prompt = 0
    total_cache = 0
    try:
        with transcript_path.open("r", encoding="utf-8", errors="replace") as fp:
            for line in fp:
                if '"PLANNER_RESPONSE"' not in line:
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if obj.get("type") != "PLANNER_RESPONSE":
                    continue
                inp = int(obj.get("input_tokens") or 0)
                cache = int(obj.get("cache_read_tokens") or 0)
                out = int(obj.get("output_tokens") or 0)
                prompt = inp + cache
                total_prompt += prompt
                total_cache += cache
                total_tokens += prompt + out
    except Exception:
        total_tokens, total_prompt, total_cache = 0, 0, 0
    val = (total_tokens, total_prompt, total_cache)
    if len(_CONV_TOKENS_CACHE) > 2048:
        _CONV_TOKENS_CACHE.clear()
    _CONV_TOKENS_CACHE[key] = (st.st_mtime_ns, st.st_size, val)
    return val


def _get_checkpoint_count(cid: str, conv_dir: Path = CONV_DIR) -> int:
    """Count CHECKPOINT (step_type=23) rows in <cid>.db with mtime+size caching."""
    conv_db = conv_dir / f"{cid}.db"
    try:
        st = conv_db.stat()
    except OSError:
        return 0
    key = str(conv_db)
    cached = _CHECKPOINT_COUNT_CACHE.get(key)
    if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
        return cached[2]
    count = 0
    try:
        conn = _connect_db(conv_db)
        row = conn.execute("SELECT COUNT(*) FROM steps WHERE step_type = 23").fetchone()
        conn.close()
        if row:
            count = int(row[0] or 0)
    except Exception:
        count = 0
    if len(_CHECKPOINT_COUNT_CACHE) > 2048:
        _CHECKPOINT_COUNT_CACHE.clear()
    _CHECKPOINT_COUNT_CACHE[key] = (st.st_mtime_ns, st.st_size, count)
    return count


def list_projects_and_conversations(
    include_archived: bool = True,
    keyword: Optional[str] = None,
    project_id: Optional[str] = None,
    summaries_db: Path = SUMMARIES_DB,
    annotations_dir: Path = ANNOTATIONS_DIR,
    projects_dir: Path = PROJECTS_CONFIG_DIR,
    hidden_dir: Path = HIDDEN_PROJECTS_DIR,
    conv_dir: Path = CONV_DIR,
    brain_dir: Path = BRAIN_DIR,
) -> Dict[str, Any]:
    cfg_map = _scan_project_configs(projects_dir, hidden_dir)
    if not summaries_db.exists():
        return {"projects": [], "conversations": [], "stats": {"total": 0, "active": 0, "archived": 0, "running": 0, "total_tokens": 0}}

    conn = _connect_db(summaries_db)
    cur = conn.cursor()
    cur.execute(
        """
        SELECT
            s.conversation_id,
            s.title,
            s.step_count,
            s.last_modified_time,
            s.project_id,
            s.workspace_uris,
            s.status,
            s.not_fully_idle,
            s.parent_conversation_id,
            COALESCE(MAX(f.archived), 0) AS is_archived
        FROM conversation_summaries s
        LEFT JOIN conversations_fts f ON s.conversation_id = f.conversation_id
        GROUP BY s.conversation_id
        ORDER BY s.last_modified_time DESC
        """
    )
    rows = cur.fetchall()
    conn.close()

    projects_map: Dict[str, Dict[str, Any]] = {}
    all_convs: List[Dict[str, Any]] = []

    for (
        cid,
        title,
        step_count,
        mtime,
        pid,
        raw_uris,
        status,
        not_fully_idle,
        parent_id,
        fts_archived,
    ) in rows:
        # Skip internal child/subagent conversations in top-level list
        if parent_id:
            continue
        archived = _is_archived_from_pbtxt(cid, fts_archived, annotations_dir)
        uris = _parse_workspace_uris(raw_uris or "")
        primary_uri = uris[0] if uris else ""
        local_path = uri_to_local_path(primary_uri) if primary_uri else ""
        eff_pid = (pid or "").strip() or OUTSIDE_PROJECT_ID
        is_running = (status == "CASCADE_RUN_STATUS_RUNNING") or bool(not_fully_idle)

        if eff_pid not in projects_map:
            cfg = cfg_map.get(eff_pid)
            if eff_pid == OUTSIDE_PROJECT_ID or (not local_path and not cfg):
                proj_name = tr("无项目 (默认区)", "No Project (Default)")
                path_exists = True
            else:
                eff_path = local_path or (cfg.get("workspace_path") if cfg else "")
                eff_uri = primary_uri or (cfg.get("workspace_uri") if cfg else "")
                proj_name = (cfg.get("name") if cfg and cfg.get("name") else "") or (Path(eff_path).name if eff_path else eff_pid[:8])
                path_exists = Path(eff_path).exists() if eff_path else True
                local_path = eff_path
                primary_uri = eff_uri
            projects_map[eff_pid] = {
                "project_id": eff_pid,
                "name": proj_name,
                "workspace_path": local_path,
                "workspace_uri": primary_uri,
                "path_exists": path_exists,
                "hidden": bool(cfg.get("hidden")) if cfg else False,
                "has_config_file": cfg is not None,
                "active_count": 0,
                "archived_count": 0,
                "running_count": 0,
                "total_count": 0,
                "total_tokens": 0,
                "_prompt_tokens": 0,
                "_cache_tokens": 0,
                "avg_cache_hit_rate": None,
                "last_modified_time": mtime or "",
            }

        conv_tokens, conv_prompt, conv_cache = _get_conversation_token_stats(cid, brain_dir)
        conv_hit_rate = round((conv_cache / conv_prompt) * 100.0, 1) if conv_prompt > 0 else None
        proj = projects_map[eff_pid]
        proj["total_count"] += 1
        proj["total_tokens"] += conv_tokens
        proj["_prompt_tokens"] += conv_prompt
        proj["_cache_tokens"] += conv_cache
        if archived:
            proj["archived_count"] += 1
        else:
            proj["active_count"] += 1
        if is_running and not archived:
            proj["running_count"] += 1
        if (mtime or "") > (proj["last_modified_time"] or ""):
            proj["last_modified_time"] = mtime or ""
        if not proj["workspace_path"] and local_path:
            proj["workspace_path"] = local_path
            proj["workspace_uri"] = primary_uri
            proj["name"] = Path(local_path).name or local_path
            proj["path_exists"] = Path(local_path).exists()

        all_convs.append(
            {
                "conversation_id": cid,
                "title": (title or "").strip() or tr("(未命名会话)", "(Untitled Session)"),
                "step_count": int(step_count or 0),
                "checkpoint_count": _get_checkpoint_count(cid, conv_dir),
                "total_tokens": conv_tokens,
                "avg_cache_hit_rate": conv_hit_rate,
                "last_modified_time": mtime or "",
                "project_id": eff_pid,
                "project_name": proj["name"],
                "workspace_path": local_path,
                "status": "running" if is_running else "idle",
                "archived": archived,
            }
        )

    # Also include projects that have config files (active or hidden) even if 0 conversations
    for pid, cfg in cfg_map.items():
        if pid not in projects_map:
            ws = cfg.get("workspace_path") or ""
            projects_map[pid] = {
                "project_id": pid,
                "name": cfg.get("name") or (Path(ws).name if ws else pid[:8]),
                "workspace_path": ws,
                "workspace_uri": cfg.get("workspace_uri") or "",
                "path_exists": Path(ws).exists() if ws else True,
                "hidden": bool(cfg.get("hidden")),
                "has_config_file": True,
                "active_count": 0,
                "archived_count": 0,
                "running_count": 0,
                "total_count": 0,
                "total_tokens": 0,
                "_prompt_tokens": 0,
                "_cache_tokens": 0,
                "avg_cache_hit_rate": None,
                "last_modified_time": "",
            }

    # Filter conversations
    filtered: List[Dict[str, Any]] = []
    kw = (keyword or "").strip().lower()
    for c in all_convs:
        if not include_archived and c["archived"]:
            continue
        if project_id and project_id != "__all__" and c["project_id"] != project_id:
            continue
        if kw:
            hay = f"{c['title']} {c['conversation_id']} {c['workspace_path']} {c['project_name']}".lower()
            if kw not in hay:
                continue
        filtered.append(c)

    projects = sorted(
        projects_map.values(),
        key=lambda p: (p["project_id"] == OUTSIDE_PROJECT_ID, -(p["running_count"]), p["last_modified_time"] or ""),
        reverse=False,
    )
    # Sort projects by last_modified_time DESC while keeping outside-of-project at bottom
    projects = sorted(
        projects_map.values(),
        key=lambda p: (
            1 if p["project_id"] == OUTSIDE_PROJECT_ID else 0,
            "" if not p["last_modified_time"] else p["last_modified_time"],
        ),
    )
    non_outside = sorted(
        [p for p in projects_map.values() if p["project_id"] != OUTSIDE_PROJECT_ID],
        key=lambda p: p["last_modified_time"] or "",
        reverse=True,
    )
    outside = [p for p in projects_map.values() if p["project_id"] == OUTSIDE_PROJECT_ID]
    projects = non_outside + outside

    global_prompt = 0
    global_cache = 0
    for p in projects_map.values():
        pr = int(p.pop("_prompt_tokens", 0) or 0)
        ca = int(p.pop("_cache_tokens", 0) or 0)
        global_prompt += pr
        global_cache += ca
        p["avg_cache_hit_rate"] = round((ca / pr) * 100.0, 1) if pr > 0 else None

    stats = {
        "total": len(all_convs),
        "active": sum(1 for c in all_convs if not c["archived"]),
        "archived": sum(1 for c in all_convs if c["archived"]),
        "running": sum(1 for c in all_convs if c["status"] == "running" and not c["archived"]),
        "total_tokens": sum(int(c.get("total_tokens") or 0) for c in all_convs),
        "avg_cache_hit_rate": round((global_cache / global_prompt) * 100.0, 1) if global_prompt > 0 else None,
    }
    return {"projects": projects, "conversations": filtered, "stats": stats}


def set_conversation_archived(
    cid: str,
    archived: bool,
    summaries_db: Path = SUMMARIES_DB,
    annotations_dir: Path = ANNOTATIONS_DIR,
    backup_dir: Path = DEFAULT_BACKUP_DIR,
) -> Dict[str, Any]:
    backup_path = backup_summaries_db(summaries_db, backup_dir)
    annotations_dir.mkdir(parents=True, exist_ok=True)
    pbtxt = annotations_dir / f"{cid}.pbtxt"
    content = pbtxt.read_text(encoding="utf-8", errors="replace") if pbtxt.exists() else ""

    if archived:
        if not re.search(r"archived:\s*true", content):
            now_sec = int(time.time())
            extra = f"\narchived:true\narchival_status_timestamp:{{seconds:{now_sec}}}"
            content = (content.strip() + extra).strip()
    else:
        content = re.sub(r"\s*archived:\s*true", "", content)
        content = re.sub(r"\s*archival_status_timestamp:\{[^}]*\}", "", content).strip()

    pbtxt.write_text(content, encoding="utf-8")

    conn = _connect_db(summaries_db)
    cur = conn.cursor()
    cur.execute(
        "UPDATE conversations_fts SET archived = ? WHERE conversation_id = ?",
        (1 if archived else 0, cid),
    )
    conn.commit()
    conn.close()
    return {"ok": True, "conversation_id": cid, "archived": archived, "backup": backup_path}


def move_conversation(
    cid: str,
    target_project_id: str,
    target_workspace_path: Optional[str] = None,
    summaries_db: Path = SUMMARIES_DB,
    conv_dir: Path = CONV_DIR,
    backup_dir: Path = DEFAULT_BACKUP_DIR,
) -> Dict[str, Any]:
    backup_path = backup_summaries_db(summaries_db, backup_dir)
    pid = (target_project_id or "").strip() or OUTSIDE_PROJECT_ID
    path_str = (target_workspace_path or "").strip()

    if pid == OUTSIDE_PROJECT_ID or not path_str:
        pid = OUTSIDE_PROJECT_ID
        encoded_uri, colon_uri = "", ""
        uris_json = ""
        fts_ws = ""
    else:
        encoded_uri, colon_uri = local_path_to_uris(path_str)
        uris_json = json.dumps([encoded_uri], ensure_ascii=False)
        fts_ws = path_str

    conn = _connect_db(summaries_db)
    cur = conn.cursor()
    cur.execute(
        """
        UPDATE conversation_summaries
        SET project_id = ?, workspace_uris = ?
        WHERE conversation_id = ?
        """,
        (pid, uris_json, cid),
    )
    cur.execute(
        """
        UPDATE conversations_fts
        SET workspace = ?, project = ?
        WHERE conversation_id = ?
        """,
        (fts_ws, "" if pid == OUTSIDE_PROJECT_ID else pid, cid),
    )
    conn.commit()
    conn.close()

    _update_conv_db_workspace(conv_dir / f"{cid}.db", pid, encoded_uri, colon_uri)
    return {
        "ok": True,
        "conversation_id": cid,
        "project_id": pid,
        "workspace_path": "" if pid == OUTSIDE_PROJECT_ID else path_str,
        "backup": backup_path,
    }


def update_project_path(
    project_id: str,
    new_path: str,
    move_folder: bool = False,
    summaries_db: Path = SUMMARIES_DB,
    conv_dir: Path = CONV_DIR,
    backup_dir: Path = DEFAULT_BACKUP_DIR,
    projects_dir: Path = PROJECTS_CONFIG_DIR,
    hidden_dir: Path = HIDDEN_PROJECTS_DIR,
) -> Dict[str, Any]:
    pid = (project_id or "").strip()
    target_path = (new_path or "").strip().rstrip("\\/")
    if not pid or pid == OUTSIDE_PROJECT_ID:
        raise ValueError(tr("不能修改无项目区的路径", "Cannot update path for the default No-Project area"))
    if not target_path:
        raise ValueError(tr("新路径不能为空", "New path cannot be empty"))

    conn = _connect_db(summaries_db)
    cur = conn.cursor()
    cur.execute(
        "SELECT conversation_id, workspace_uris FROM conversation_summaries WHERE project_id = ?",
        (pid,),
    )
    rows = cur.fetchall()
    conn.close()
    if not rows:
        raise ValueError(
            tr(f"未找到项目 {pid} 下的任何会话", f"No conversations found under project {pid}")
        )

    old_path = ""
    for _, raw_uris in rows:
        uris = _parse_workspace_uris(raw_uris or "")
        if uris:
            old_path = uri_to_local_path(uris[0])
            if old_path:
                break

    moved_folder = False
    if move_folder:
        if not old_path:
            raise ValueError(
                tr(
                    "原项目没有记录磁盘路径，无法移动文件夹",
                    "Original project has no recorded disk path; cannot move folder",
                )
            )
        old_p = Path(old_path).resolve()
        new_p = Path(target_path).resolve()
        if old_p == new_p:
            moved_folder = False
        else:
            if not old_p.exists() or not old_p.is_dir():
                raise ValueError(
                    tr(f"原项目文件夹不存在: {old_p}", f"Original project folder does not exist: {old_p}")
                )
            if new_p.exists():
                raise ValueError(
                    tr(
                        f"目标路径已存在，为防覆盖已中止移动: {new_p}",
                        f"Target path already exists; move aborted to prevent overwrite: {new_p}",
                    )
                )
            is_inside = False
            try:
                new_p.relative_to(old_p)
                is_inside = True
            except ValueError:
                pass
            if is_inside:
                raise ValueError(
                    tr("目标路径不能位于原文件夹内部", "Target path cannot be inside the original folder")
                )
            new_p.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(old_p), str(new_p))
            moved_folder = True

    backup_path = backup_summaries_db(summaries_db, backup_dir)
    encoded_uri, colon_uri = local_path_to_uris(target_path)
    uris_json = json.dumps([encoded_uri], ensure_ascii=False)

    conn = _connect_db(summaries_db)
    cur = conn.cursor()
    cids = [r[0] for r in rows]
    cur.execute(
        "UPDATE conversation_summaries SET workspace_uris = ? WHERE project_id = ?",
        (uris_json, pid),
    )
    # Also rewrite embedded workspace URIs inside raw_summary protobuf so Antigravity
    # does not revert workspace_uris back to the old path on reload/restart.
    table_cols = {
        c[1] for c in cur.execute("PRAGMA table_info(conversation_summaries)").fetchall()
    }
    if "raw_summary" in table_cols:
        raw_rows = cur.execute(
            "SELECT conversation_id, raw_summary FROM conversation_summaries WHERE project_id = ?",
            (pid,),
        ).fetchall()
        for r_cid, r_blob in raw_rows:
            if isinstance(r_blob, (bytes, bytearray)) and r_blob:
                new_blob = _rewrite_summary_blob_workspace(bytes(r_blob), colon_uri, encoded_uri)
                if new_blob != bytes(r_blob):
                    cur.execute(
                        "UPDATE conversation_summaries SET raw_summary = ? WHERE conversation_id = ?",
                        (new_blob, r_cid),
                    )
    cur.execute(
        "UPDATE conversations_fts SET workspace = ? WHERE project = ?",
        (target_path, pid),
    )
    conn.commit()
    conn.close()

    for cid in cids:
        _update_conv_db_workspace(conv_dir / f"{cid}.db", pid, encoded_uri, colon_uri)

    config_synced = _sync_project_config_uri(pid, encoded_uri, projects_dir, hidden_dir)

    return {
        "ok": True,
        "project_id": pid,
        "old_path": old_path,
        "new_path": target_path,
        "updated_conversations": len(cids),
        "moved_folder": moved_folder,
        "config_synced": config_synced,
        "backup": backup_path,
    }


def _replace_equal_len_ids_in_bytes(
    data: bytes, old_cid_b: bytes, new_cid_b: bytes, old_tid_b: Optional[bytes], new_tid_b: Optional[bytes]
) -> bytes:
    out = data
    if old_cid_b and len(old_cid_b) == len(new_cid_b) and old_cid_b in out:
        out = out.replace(old_cid_b, new_cid_b)
    if old_tid_b and new_tid_b and len(old_tid_b) == len(new_tid_b) and old_tid_b in out:
        out = out.replace(old_tid_b, new_tid_b)
    return out


def _clone_single_conv_db(
    src_db: Path,
    dst_db: Path,
    old_cid: str,
    new_cid: str,
    new_tid: str,
) -> Optional[str]:
    if not src_db.is_file():
        return None
    dst_db.parent.mkdir(parents=True, exist_ok=True)
    # Safe online SQLite backup (handles WAL mode cleanly)
    src_conn = _connect_db(src_db)
    dst_conn = sqlite3.connect(str(dst_db), timeout=10.0)
    try:
        src_conn.backup(dst_conn)
    finally:
        src_conn.close()

    old_tid = ""
    try:
        cur = dst_conn.cursor()
        tables = {
            r[0]
            for r in cur.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if "trajectory_meta" in tables:
            row = cur.execute("SELECT trajectory_id FROM trajectory_meta LIMIT 1").fetchone()
            if row and row[0]:
                old_tid = str(row[0])
            cur.execute(
                "UPDATE trajectory_meta SET trajectory_id = ?, cascade_id = ?",
                (new_tid, new_cid),
            )

        old_cid_b = old_cid.encode("utf-8")
        new_cid_b = new_cid.encode("utf-8")
        old_tid_b = old_tid.encode("utf-8") if old_tid else None
        new_tid_b = new_tid.encode("utf-8") if old_tid else None

        for tbl in (
            "steps",
            "gen_metadata",
            "executor_metadata",
            "parent_references",
            "trajectory_metadata_blob",
            "battle_mode_infos",
        ):
            if tbl not in tables:
                continue
            cols_info = cur.execute(f"PRAGMA table_info({tbl})").fetchall()
            col_names = [c[1] for c in cols_info]
            pk_col = next((c[1] for c in cols_info if c[5] == 1), None)
            if not pk_col:
                continue
            rows = cur.execute(f"SELECT {', '.join(col_names)} FROM {tbl}").fetchall()
            for r in rows:
                pk_val = r[col_names.index(pk_col)]
                updates: Dict[str, Any] = {}
                for col, val in zip(col_names, r):
                    if col == pk_col or val is None:
                        continue
                    if isinstance(val, bytes):
                        nv = _replace_equal_len_ids_in_bytes(
                            val, old_cid_b, new_cid_b, old_tid_b, new_tid_b
                        )
                        if nv != val:
                            updates[col] = nv
                    elif isinstance(val, str):
                        nv = val.replace(old_cid, new_cid)
                        if old_tid:
                            nv = nv.replace(old_tid, new_tid)
                        if nv != val:
                            updates[col] = nv
                if updates:
                    set_clause = ", ".join(f"{k} = ?" for k in updates.keys())
                    cur.execute(
                        f"UPDATE {tbl} SET {set_clause} WHERE {pk_col} = ?",
                        list(updates.values()) + [pk_val],
                    )
        dst_conn.commit()
    finally:
        dst_conn.close()
    return old_tid or None


def clone_conversation(
    source_cid: str,
    new_title: Optional[str] = None,
    target_project_id: Optional[str] = None,
    target_workspace_path: Optional[str] = None,
    summaries_db: Path = SUMMARIES_DB,
    annotations_dir: Path = ANNOTATIONS_DIR,
    conv_dir: Path = CONV_DIR,
    brain_dir: Path = BRAIN_DIR,
    backup_dir: Path = DEFAULT_BACKUP_DIR,
) -> Dict[str, Any]:
    conn = _connect_db(summaries_db)
    cur = conn.cursor()
    cols = [c[1] for c in cur.execute("PRAGMA table_info(conversation_summaries)").fetchall()]
    row = cur.execute(
        f"SELECT {', '.join(cols)} FROM conversation_summaries WHERE conversation_id = ?",
        (source_cid,),
    ).fetchone()
    if not row:
        conn.close()
        raise FileNotFoundError(
            tr(f"找不到源会话: {source_cid}", f"Source conversation not found: {source_cid}")
        )

    rec = dict(zip(cols, row))
    if rec.get("status") == "CASCADE_RUN_STATUS_RUNNING" or bool(rec.get("not_fully_idle")):
        conn.close()
        raise ValueError(
            tr(
                "源会话正在运行中，请等待其空闲后再创建副本",
                "Source conversation is currently running; please wait until it is idle before cloning",
            )
        )

    fts_cols = [c[1] for c in cur.execute("PRAGMA table_info(conversations_fts)").fetchall()]
    fts_rows = cur.execute(
        f"SELECT {', '.join(fts_cols)} FROM conversations_fts WHERE conversation_id = ?",
        (source_cid,),
    ).fetchall()
    conn.close()

    backup_path = backup_summaries_db(summaries_db, backup_dir)

    new_cid = str(uuid.uuid4())
    new_tid = str(uuid.uuid4())
    orig_title = (rec.get("title") or "").strip() or tr("未命名会话", "Untitled Session")
    final_title = (new_title or "").strip() or tr(f"{orig_title} (副本)", f"{orig_title} (Copy)")

    # Determine target project & workspace (default: preserve source exactly)
    if target_project_id is not None:
        eff_pid = target_project_id.strip() or OUTSIDE_PROJECT_ID
        if eff_pid == OUTSIDE_PROJECT_ID or not (target_workspace_path or "").strip():
            eff_pid = OUTSIDE_PROJECT_ID
            enc_uri, col_uri = "", ""
            eff_uris_json = ""
            eff_ws_text = ""
        else:
            ws_str = (target_workspace_path or "").strip()
            enc_uri, col_uri = local_path_to_uris(ws_str)
            eff_uris_json = json.dumps([enc_uri], ensure_ascii=False)
            eff_ws_text = ws_str
    else:
        eff_pid = (rec.get("project_id") or "").strip() or OUTSIDE_PROJECT_ID
        eff_uris_json = rec.get("workspace_uris") or ""
        parsed_uris = _parse_workspace_uris(eff_uris_json)
        eff_ws_text = uri_to_local_path(parsed_uris[0]) if parsed_uris else ""
        enc_uri, col_uri = local_path_to_uris(eff_ws_text) if eff_ws_text else ("", "")

    # 1. Clone conversations/<cid>.db and rewrite internal UUIDs
    dst_conv_db = conv_dir / f"{new_cid}.db"
    _clone_single_conv_db(conv_dir / f"{source_cid}.db", dst_conv_db, source_cid, new_cid, new_tid)
    if target_project_id is not None and dst_conv_db.is_file():
        _update_conv_db_workspace(dst_conv_db, eff_pid, enc_uri, col_uri)

    # 2. Clone brain/<cid>/ directory if present
    src_brain = brain_dir / source_cid
    dst_brain = brain_dir / new_cid
    if src_brain.is_dir():
        shutil.copytree(
            str(src_brain),
            str(dst_brain),
            ignore=shutil.ignore_patterns("*.lock"),
        )
        for text_file in dst_brain.rglob("*"):
            if text_file.is_file() and text_file.suffix.lower() in (".md", ".jsonl", ".json"):
                try:
                    txt = text_file.read_text(encoding="utf-8", errors="replace")
                    if source_cid in txt:
                        text_file.write_text(txt.replace(source_cid, new_cid), encoding="utf-8")
                except Exception:
                    pass

    # 3. Create annotations/<new_cid>.pbtxt
    annotations_dir.mkdir(parents=True, exist_ok=True)
    now_sec = int(time.time())
    escaped_title = final_title.replace("\\", "\\\\").replace('"', '\\"')
    ann_content = f'title:"{escaped_title}"  last_user_view_time:{{seconds:{now_sec}  nanos:0}}'
    (annotations_dir / f"{new_cid}.pbtxt").write_text(ann_content, encoding="utf-8")

    # 4. Insert cloned rows into conversation_summaries.db
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    rec["conversation_id"] = new_cid
    rec["title"] = final_title
    rec["project_id"] = eff_pid
    rec["workspace_uris"] = eff_uris_json
    rec["status"] = "CASCADE_RUN_STATUS_IDLE"
    if "not_fully_idle" in rec:
        rec["not_fully_idle"] = 0
    if "last_modified_time" in rec:
        rec["last_modified_time"] = now_iso
    if isinstance(rec.get("raw_summary"), bytes):
        rec["raw_summary"] = _replace_equal_len_ids_in_bytes(
            rec["raw_summary"],
            source_cid.encode("utf-8"),
            new_cid.encode("utf-8"),
            None,
            None,
        )

    conn = _connect_db(summaries_db)
    cur = conn.cursor()
    placeholders = ", ".join(["?"] * len(cols))
    cur.execute(
        f"INSERT INTO conversation_summaries ({', '.join(cols)}) VALUES ({placeholders})",
        [rec[c] for c in cols],
    )
    if fts_rows:
        fts_ph = ", ".join(["?"] * len(fts_cols))
        for fr in fts_rows:
            frec = dict(zip(fts_cols, fr))
            frec["conversation_id"] = new_cid
            if "title" in frec:
                frec["title"] = final_title
            if "archived" in frec:
                frec["archived"] = 0
            if "workspace" in frec:
                frec["workspace"] = eff_ws_text
            if "project" in frec:
                frec["project"] = "" if eff_pid == OUTSIDE_PROJECT_ID else eff_pid
            if "last_modified_time" in frec:
                frec["last_modified_time"] = now_iso
            cur.execute(
                f"INSERT INTO conversations_fts ({', '.join(fts_cols)}) VALUES ({fts_ph})",
                [frec[c] for c in fts_cols],
            )
    conn.commit()
    conn.close()

    return {
        "ok": True,
        "source_conversation_id": source_cid,
        "new_conversation_id": new_cid,
        "title": final_title,
        "project_id": eff_pid,
        "workspace_path": eff_ws_text,
        "backup": backup_path,
    }


def _parse_iso_ts(raw: Optional[str]) -> Optional[float]:
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    try:
        # Handle trailing Z and fractional seconds > 6 digits in Python 3.7
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        s = re.sub(r"\.(\d{6})\d+", r".\1", s)
        return datetime.fromisoformat(s).timestamp()
    except Exception:
        return None


_METRICS_CACHE: Dict[str, Tuple[int, int, Dict[str, Any]]] = {}
_METRICS_CACHE_MAX_SIZE = 32


def get_conversation_metrics(
    cid: str,
    brain_dir: Path = BRAIN_DIR,
    limit: int = 200,
) -> Dict[str, Any]:
    transcript_path = brain_dir / cid / ".system_generated" / "logs" / "transcript.jsonl"
    try:
        st = transcript_path.stat()
        if not transcript_path.is_file():
            raise FileNotFoundError
    except OSError:
        return {
            "conversation_id": cid,
            "has_transcript": False,
            "summary": {
                "current_context_tokens": 0,
                "peak_context_tokens": 0,
                "total_input_tokens": 0,
                "total_cache_read_tokens": 0,
                "total_output_tokens": 0,
                "avg_cache_hit_rate": 0.0,
                "avg_tps": None,
                "latest_tps": None,
                "planner_steps": 0,
                "models": [],
            },
            "series": [],
        }

    cache_key = str(transcript_path)
    cached = _METRICS_CACHE.get(cache_key)
    if cached and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
        base_res = cached[2]
        full_series = base_res["series"]
        return {
            **base_res,
            "series": full_series[-limit:] if limit > 0 else full_series,
        }

    series: List[Dict[str, Any]] = []
    checkpoints: List[Dict[str, Any]] = []
    prev_event_ts: Optional[float] = None
    total_input = 0
    total_cache = 0
    total_output = 0
    peak_context = 0
    tps_values: List[float] = []
    model_stats: Dict[str, Dict[str, Any]] = {}

    with transcript_path.open("r", encoding="utf-8", errors="replace") as fp:
        for line in fp:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            cur_ts = _parse_iso_ts(obj.get("created_at"))
            if obj.get("type") == "CHECKPOINT":
                content = str(obj.get("content") or "")
                checkpoints.append(
                    {
                        "step": int(obj.get("step_index") or 0),
                        "ts": cur_ts,
                        "created_at": obj.get("created_at") or "",
                        "input_tokens": int(obj.get("input_tokens") or 0),
                        "output_tokens": int(obj.get("output_tokens") or 0),
                        "preview": content[:180],
                    }
                )
            elif obj.get("type") == "PLANNER_RESPONSE":
                inp = int(obj.get("input_tokens") or 0)
                cache = int(obj.get("cache_read_tokens") or 0)
                out = int(obj.get("output_tokens") or 0)
                ctx = inp + cache
                model = str(obj.get("model") or "unknown")
                step_idx = int(obj.get("step_index") or len(series))

                if ctx > 0 or out > 0:
                    total_input += inp
                    total_cache += cache
                    total_output += out
                    if ctx > peak_context:
                        peak_context = ctx

                    hit_rate = round((cache / ctx) * 100.0, 1) if ctx > 0 else 0.0
                    tps: Optional[float] = None
                    duration_sec: Optional[float] = None
                    if cur_ts is not None and prev_event_ts is not None and out > 0:
                        delta = cur_ts - prev_event_ts
                        if 0.2 <= delta <= 180.0:
                            duration_sec = round(delta, 2)
                            tps = round(out / delta, 1)
                            tps_values.append(tps)

                    ms = model_stats.setdefault(
                        model,
                        {"model": model, "steps": 0, "output_tokens": 0, "tps_list": []},
                    )
                    ms["steps"] += 1
                    ms["output_tokens"] += out
                    if tps is not None:
                        ms["tps_list"].append(tps)

                    series.append(
                        {
                            "step": step_idx,
                            "ts": cur_ts,
                            "created_at": obj.get("created_at") or "",
                            "model": model,
                            "context_tokens": ctx,
                            "input_tokens": inp,
                            "cache_read_tokens": cache,
                            "output_tokens": out,
                            "cache_hit_rate": hit_rate,
                            "duration_sec": duration_sec,
                            "tps": tps,
                        }
                    )
            if cur_ts is not None:
                prev_event_ts = cur_ts

    current_ctx = series[-1]["context_tokens"] if series else 0
    total_ctx = total_input + total_cache
    avg_hit = round((total_cache / total_ctx) * 100.0, 1) if total_ctx > 0 else 0.0
    avg_tps = round(sum(tps_values) / len(tps_values), 1) if tps_values else None
    latest_tps = next((item["tps"] for item in reversed(series) if item["tps"] is not None), None)

    models_out = []
    for ms in sorted(model_stats.values(), key=lambda x: x["steps"], reverse=True):
        tl = ms["tps_list"]
        models_out.append(
            {
                "model": ms["model"],
                "steps": ms["steps"],
                "output_tokens": ms["output_tokens"],
                "avg_tps": round(sum(tl) / len(tl), 1) if tl else None,
            }
        )

    base_res = {
        "conversation_id": cid,
        "has_transcript": True,
        "summary": {
            "current_context_tokens": current_ctx,
            "peak_context_tokens": peak_context,
            "total_input_tokens": total_input,
            "total_cache_read_tokens": total_cache,
            "total_output_tokens": total_output,
            "avg_cache_hit_rate": avg_hit,
            "avg_tps": avg_tps,
            "latest_tps": latest_tps,
            "planner_steps": len(series),
            "checkpoint_count": len(checkpoints),
            "models": models_out,
        },
        "checkpoints": checkpoints,
        "series": series,
    }
    if len(_METRICS_CACHE) >= _METRICS_CACHE_MAX_SIZE:
        _METRICS_CACHE.pop(next(iter(_METRICS_CACHE)))
    _METRICS_CACHE[cache_key] = (st.st_mtime_ns, st.st_size, base_res)
    return {
        **base_res,
        "series": series[-limit:] if limit > 0 else series,
    }


# ==================== Context Viewing & Editing ====================
def backup_conv_db(
    conv_db: Path,
    backup_dir: Path = DEFAULT_BACKUP_DIR,
    keep: int = 10,
) -> Optional[str]:
    if not conv_db.is_file():
        return None
    backup_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    dst = backup_dir / f"conv_{conv_db.stem[:12]}_{ts}_{int(time.time() * 1000) % 1000:03d}.db"
    src_conn = _connect_db(conv_db)
    dst_conn = sqlite3.connect(str(dst), timeout=10.0)
    try:
        src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
        src_conn.close()
    backups = sorted(
        backup_dir.glob("conv_*.db"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for old in backups[keep:]:
        try:
            old.unlink()
        except Exception:
            pass
    return str(dst)


def _extract_step_text(step_type: int, payload: bytes) -> Optional[Tuple[str, str, bool]]:
    """Return (kind, text, editable) for CHECKPOINT(23), USER_INPUT(14), PLANNER_RESPONSE(15)."""
    if not payload:
        return None
    top_fields = _decode_protobuf(payload)
    if step_type == 23:  # CHECKPOINT
        for fnum, wtype, val in top_fields:
            if fnum == 30 and wtype == 2 and isinstance(val, bytes):
                for sf, sw, sv in _decode_protobuf(val):
                    if sf == 5 and sw == 2 and isinstance(sv, bytes):
                        return ("CHECKPOINT", sv.decode("utf-8", errors="replace"), True)
        return None
    if step_type == 14:  # USER_INPUT
        for fnum, wtype, val in top_fields:
            if fnum == 19 and wtype == 2 and isinstance(val, bytes):
                for sf, sw, sv in _decode_protobuf(val):
                    if sf == 2 and sw == 2 and isinstance(sv, bytes):
                        return ("USER_INPUT", sv.decode("utf-8", errors="replace"), True)
        return None
    if step_type == 15:  # PLANNER_RESPONSE
        for fnum, wtype, val in top_fields:
            if fnum == 20 and wtype == 2 and isinstance(val, bytes):
                for sf, sw, sv in _decode_protobuf(val):
                    if sf == 1 and sw == 2 and isinstance(sv, bytes):
                        txt = sv.decode("utf-8", errors="replace")
                        if txt.strip():
                            return ("PLANNER_RESPONSE", txt, True)
        return None
    return None


def _rewrite_step_text_protobuf(step_type: int, payload: bytes, new_text: str) -> bytes:
    new_bytes = new_text.encode("utf-8")
    top_fields = _decode_protobuf(payload)
    out_top: List[Tuple[int, int, Any]] = []
    modified = False

    if step_type == 23:  # CHECKPOINT -> field 30 -> sub 5
        for fnum, wtype, val in top_fields:
            if fnum == 30 and wtype == 2 and isinstance(val, bytes):
                sub_out: List[Tuple[int, int, Any]] = []
                replaced_sub = False
                for sf, sw, sv in _decode_protobuf(val):
                    if sf == 5 and sw == 2 and not replaced_sub:
                        sub_out.append((5, 2, new_bytes))
                        replaced_sub = True
                        modified = True
                    else:
                        sub_out.append((sf, sw, sv))
                if not replaced_sub:
                    sub_out.append((5, 2, new_bytes))
                    modified = True
                out_top.append((fnum, wtype, _encode_protobuf(sub_out)))
            else:
                out_top.append((fnum, wtype, val))

    elif step_type == 14:  # USER_INPUT -> field 19 -> sub 2 and sub 3.1
        for fnum, wtype, val in top_fields:
            if fnum == 19 and wtype == 2 and isinstance(val, bytes):
                sub_out = []
                replaced_sub2 = False
                for sf, sw, sv in _decode_protobuf(val):
                    if sf == 2 and sw == 2 and not replaced_sub2:
                        sub_out.append((2, 2, new_bytes))
                        replaced_sub2 = True
                        modified = True
                    elif sf == 3 and sw == 2 and isinstance(sv, bytes):
                        item_fields = []
                        replaced_item = False
                        for isf, isw, isv in _decode_protobuf(sv):
                            if isf == 1 and isw == 2 and not replaced_item:
                                item_fields.append((1, 2, new_bytes))
                                replaced_item = True
                            else:
                                item_fields.append((isf, isw, isv))
                        sub_out.append((3, 2, _encode_protobuf(item_fields)))
                    else:
                        sub_out.append((sf, sw, sv))
                out_top.append((fnum, wtype, _encode_protobuf(sub_out)))
            else:
                out_top.append((fnum, wtype, val))

    elif step_type == 15:  # PLANNER_RESPONSE -> field 20 -> sub 1 (visible response only, never touch signed thinking)
        for fnum, wtype, val in top_fields:
            if fnum == 20 and wtype == 2 and isinstance(val, bytes):
                sub_out = []
                replaced_sub1 = False
                for sf, sw, sv in _decode_protobuf(val):
                    if sf == 1 and sw == 2 and not replaced_sub1:
                        sub_out.append((1, 2, new_bytes))
                        replaced_sub1 = True
                        modified = True
                    else:
                        sub_out.append((sf, sw, sv))
                out_top.append((fnum, wtype, _encode_protobuf(sub_out)))
            else:
                out_top.append((fnum, wtype, val))

    if not modified:
        raise ValueError(
            tr(
                f"无法在该步骤 (step_type={step_type}) 中定位可编辑文本字段",
                f"Could not locate an editable text field in step (step_type={step_type})",
            )
        )
    return _encode_protobuf(out_top)


def get_conversation_context_steps(
    cid: str,
    conv_dir: Path = CONV_DIR,
    summaries_db: Path = SUMMARIES_DB,
) -> Dict[str, Any]:
    conv_db = conv_dir / f"{cid}.db"
    if not conv_db.is_file():
        raise FileNotFoundError(
            tr(f"找不到会话数据库: {conv_db}", f"Conversation database not found: {conv_db}")
        )

    is_running = False
    if summaries_db.is_file():
        try:
            sconn = _connect_db(summaries_db)
            row = sconn.execute(
                "SELECT status, not_fully_idle FROM conversation_summaries WHERE conversation_id = ?",
                (cid,),
            ).fetchone()
            sconn.close()
            if row:
                is_running = (row[0] == "CASCADE_RUN_STATUS_RUNNING") or bool(row[1])
        except Exception:
            pass

    conn = _connect_db(conv_db)
    rows = conn.execute(
        "SELECT idx, step_type, step_payload FROM steps WHERE step_type IN (14, 15, 23) ORDER BY idx ASC"
    ).fetchall()
    conn.close()

    items: List[Dict[str, Any]] = []
    last_checkpoint_idx = -1
    for idx, step_type, payload in rows:
        extracted = _extract_step_text(int(step_type), payload)
        if not extracted:
            continue
        kind, text, editable = extracted
        if kind == "CHECKPOINT":
            last_checkpoint_idx = int(idx)
        items.append(
            {
                "step": int(idx),
                "step_type": int(step_type),
                "kind": kind,
                "text": text,
                "char_count": len(text),
                "editable": editable and (not is_running),
            }
        )

    for item in items:
        item["in_active_window"] = (
            last_checkpoint_idx < 0 or item["step"] >= last_checkpoint_idx
        )

    return {
        "conversation_id": cid,
        "is_running": is_running,
        "last_checkpoint_step": last_checkpoint_idx if last_checkpoint_idx >= 0 else None,
        "total_items": len(items),
        "items": items,
    }


def update_conversation_context_step(
    cid: str,
    step_idx: int,
    new_text: str,
    conv_dir: Path = CONV_DIR,
    summaries_db: Path = SUMMARIES_DB,
    brain_dir: Path = BRAIN_DIR,
    backup_dir: Path = DEFAULT_BACKUP_DIR,
) -> Dict[str, Any]:
    if summaries_db.is_file():
        sconn = _connect_db(summaries_db)
        row = sconn.execute(
            "SELECT status, not_fully_idle FROM conversation_summaries WHERE conversation_id = ?",
            (cid,),
        ).fetchone()
        sconn.close()
        if row and (row[0] == "CASCADE_RUN_STATUS_RUNNING" or bool(row[1])):
            raise ValueError(
                tr(
                    "会话正在运行中，请等待其空闲后再修改上下文",
                    "Conversation is currently running; please wait until it is idle before editing context",
                )
            )

    conv_db = conv_dir / f"{cid}.db"
    if not conv_db.is_file():
        raise FileNotFoundError(
            tr(f"找不到会话数据库: {conv_db}", f"Conversation database not found: {conv_db}")
        )

    backup_path = backup_conv_db(conv_db, backup_dir)

    conn = _connect_db(conv_db)
    row = conn.execute(
        "SELECT step_type, step_payload FROM steps WHERE idx = ?", (int(step_idx),)
    ).fetchone()
    if not row:
        conn.close()
        raise FileNotFoundError(
            tr(f"未找到步骤 idx={step_idx}", f"Step idx={step_idx} not found")
        )

    step_type, payload = int(row[0]), row[1]
    if step_type not in (14, 15, 23):
        conn.close()
        raise ValueError(
            tr(
                f"步骤类型 {step_type} 不支持直接编辑",
                f"Step type {step_type} does not support direct editing",
            )
        )

    new_payload = _rewrite_step_text_protobuf(step_type, payload, new_text)
    conn.execute(
        "UPDATE steps SET step_payload = ? WHERE idx = ?",
        (new_payload, int(step_idx)),
    )
    conn.commit()
    conn.close()

    # Best-effort sync to transcript.jsonl so UI metrics/preview stay consistent
    tr_path = brain_dir / cid / ".system_generated" / "logs" / "transcript.jsonl"
    if tr_path.is_file():
        try:
            lines = tr_path.read_text(encoding="utf-8", errors="replace").splitlines()
            changed = False
            new_lines: List[str] = []
            for ln in lines:
                try:
                    obj = json.loads(ln)
                    if int(obj.get("step_index", -1)) == int(step_idx):
                        if "content" in obj:
                            obj["content"] = new_text
                            changed = True
                        elif "text" in obj:
                            obj["text"] = new_text
                            changed = True
                        ln = json.dumps(obj, ensure_ascii=False)
                except Exception:
                    pass
                new_lines.append(ln)
            if changed:
                tr_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
        except Exception:
            pass

    return {
        "ok": True,
        "conversation_id": cid,
        "step": int(step_idx),
        "char_count": len(new_text),
        "backup": backup_path,
    }


_USER_REQ_TAG_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)


def _clean_user_request_text(raw: str) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    m = _USER_REQ_TAG_RE.search(text)
    if m:
        return m.group(1).strip()
    if "<CONTEXT_SUMMARY>" in text and "<USER_REQUEST>" not in text:
        return "[上下文压缩摘要续接]"
    return text


def _unquote_arg(val: Any) -> str:
    s = str(val or "").strip()
    if len(s) >= 2 and ((s[0] == '"' and s[-1] == '"') or (s[0] == "'" and s[-1] == "'")):
        try:
            parsed = json.loads(s)
            if isinstance(parsed, str):
                return parsed
        except Exception:
            return s[1:-1]
    return s


def _summarize_tool_call(tc: Dict[str, Any]) -> Dict[str, str]:
    name = str(tc.get("name") or "tool")
    args = tc.get("args") if isinstance(tc.get("args"), dict) else {}
    summary = ""
    if "toolSummary" in args:
        summary = _unquote_arg(args.get("toolSummary"))
    elif "Path" in args:
        p = _unquote_arg(args.get("Path")).replace("\\", "/")
        summary = p.rsplit("/", 1)[-1] if "/" in p else p
    elif "CommandLine" in args:
        summary = _unquote_arg(args.get("CommandLine"))[:80]
    elif "query" in args:
        summary = _unquote_arg(args.get("query"))[:80]
    elif "focus" in args:
        summary = _unquote_arg(args.get("focus"))[:80]
    elif args:
        first_k = next(iter(args.keys()))
        summary = f"{first_k}={_unquote_arg(args.get(first_k))[:60]}"
    return {"name": name, "summary": summary}


def _get_conversation_meta(
    cid: str,
    summaries_db: Path = SUMMARIES_DB,
    annotations_dir: Path = ANNOTATIONS_DIR,
) -> Dict[str, Any]:
    meta: Dict[str, Any] = {
        "conversation_id": cid,
        "title": "(未命名会话)",
        "status": "idle",
        "archived": False,
        "step_count": 0,
        "last_modified_time": "",
        "project_id": OUTSIDE_PROJECT_ID,
    }
    if summaries_db.is_file():
        try:
            conn = _connect_db(summaries_db)
            row = conn.execute(
                """
                SELECT title, step_count, last_modified_time, project_id, status, not_fully_idle
                FROM conversation_summaries
                WHERE conversation_id = ?
                """,
                (cid,),
            ).fetchone()
            conn.close()
            if row:
                title, step_count, mtime, pid, status, not_idle = row
                is_running = (status == "CASCADE_RUN_STATUS_RUNNING") or bool(not_idle)
                meta["title"] = (title or "").strip() or "(未命名会话)"
                meta["step_count"] = int(step_count or 0)
                meta["last_modified_time"] = mtime or ""
                meta["project_id"] = (pid or "").strip() or OUTSIDE_PROJECT_ID
                meta["status"] = "running" if is_running else "idle"
        except Exception:
            pass
    meta["archived"] = _is_archived_from_pbtxt(cid, 0, annotations_dir)
    return meta


def get_conversation_chat_feed(
    cid: str,
    since_line: int = -1,
    before_line: int = -1,
    limit: int = 50,
    brain_dir: Path = BRAIN_DIR,
    summaries_db: Path = SUMMARIES_DB,
    annotations_dir: Path = ANNOTATIONS_DIR,
    conv_dir: Path = CONV_DIR,
) -> Dict[str, Any]:
    """Return structured chat bubbles from transcript.jsonl with incremental since_line and backward before_line pagination."""
    meta = _get_conversation_meta(cid, summaries_db=summaries_db, annotations_dir=annotations_dir)
    tr_path = brain_dir / cid / ".system_generated" / "logs" / "transcript.jsonl"

    if not tr_path.is_file():
        # Fallback to conversations/<cid>.db if transcript.jsonl does not exist yet
        items: List[Dict[str, Any]] = []
        if since_line < 0:
            try:
                ctx = get_conversation_context_steps(cid, conv_dir=conv_dir)
                for s in ctx.get("items") or []:
                    kind = s.get("kind")
                    step_i = int(s.get("step", 0))
                    if before_line >= 0 and step_i >= before_line:
                        continue
                    if kind == "USER_INPUT":
                        items.append(
                            {
                                "line_index": step_i,
                                "step_index": step_i,
                                "role": "user",
                                "content": _clean_user_request_text(s.get("text") or ""),
                                "created_at": "",
                            }
                        )
                    elif kind == "PLANNER_RESPONSE":
                        items.append(
                            {
                                "line_index": step_i,
                                "step_index": step_i,
                                "role": "assistant",
                                "content": str(s.get("text") or ""),
                                "thinking": "",
                                "tool_calls": [],
                                "model": "",
                                "created_at": "",
                            }
                        )
                    elif kind == "CHECKPOINT":
                        items.append(
                            {
                                "line_index": step_i,
                                "step_index": step_i,
                                "role": "checkpoint",
                                "content": str(s.get("text") or "")[:400],
                                "created_at": "",
                            }
                        )
            except Exception:
                pass
        has_more = False
        if limit > 0 and len(items) > limit:
            has_more = True
            items = items[-limit:]
        oldest_line = items[0]["line_index"] if items else -1
        next_since = items[-1]["line_index"] if items else -1
        return {
            **meta,
            "has_transcript": False,
            "total_lines": len(items),
            "oldest_line": oldest_line,
            "next_since": next_since,
            "has_more": has_more,
            "items": items,
        }

    raw_lines = tr_path.read_text(encoding="utf-8", errors="replace").splitlines()
    total_lines = len(raw_lines)

    def _parse_line(line_idx: int) -> Optional[Dict[str, Any]]:
        line = raw_lines[line_idx].strip()
        if not line:
            return None
        try:
            obj = json.loads(line)
        except Exception:
            return None
        typ = str(obj.get("type") or "")
        step_idx = int(obj.get("step_index", line_idx))
        created_at = str(obj.get("created_at") or "")

        if typ == "USER_INPUT":
            content = _clean_user_request_text(obj.get("content") or "")
            if not content:
                return None
            return {
                "line_index": line_idx,
                "step_index": step_idx,
                "role": "user",
                "content": content,
                "created_at": created_at,
            }
        if typ == "PLANNER_RESPONSE":
            content = str(obj.get("content") or "").strip()
            thinking = str(obj.get("thinking") or "").strip()
            raw_tcs = obj.get("tool_calls") if isinstance(obj.get("tool_calls"), list) else []
            tool_calls = [_summarize_tool_call(tc) for tc in raw_tcs if isinstance(tc, dict)]
            if not content and not thinking and not tool_calls:
                return None
            return {
                "line_index": line_idx,
                "step_index": step_idx,
                "role": "assistant",
                "content": content,
                "thinking": thinking,
                "tool_calls": tool_calls,
                "model": str(obj.get("model") or ""),
                "input_tokens": int(obj.get("input_tokens") or 0),
                "cache_read_tokens": int(obj.get("cache_read_tokens") or 0),
                "output_tokens": int(obj.get("output_tokens") or 0),
                "created_at": created_at,
            }
        if typ == "CHECKPOINT":
            content = str(obj.get("content") or "").strip()
            return {
                "line_index": line_idx,
                "step_index": step_idx,
                "role": "checkpoint",
                "content": content[:500],
                "created_at": created_at,
            }
        return None

    parsed: List[Dict[str, Any]] = []
    has_more = False

    if since_line >= 0:
        # Forward incremental delta
        start_idx = max(0, int(since_line) + 1)
        for line_idx in range(start_idx, total_lines):
            item = _parse_line(line_idx)
            if item is not None:
                parsed.append(item)
    else:
        # Backward scan from end (or from before_line - 1) so loading last N items is O(N) instead of O(total)
        end_idx = min(total_lines, int(before_line)) - 1 if before_line >= 0 else total_lines - 1
        eff_limit = int(limit) if limit > 0 else 0
        for line_idx in range(end_idx, -1, -1):
            item = _parse_line(line_idx)
            if item is None:
                continue
            if eff_limit > 0 and len(parsed) >= eff_limit:
                has_more = True
                break
            parsed.append(item)
        parsed.reverse()

    oldest_line = parsed[0]["line_index"] if parsed else (before_line if before_line >= 0 else -1)
    # Find the most recent model used in this conversation so mobile continues with it by default
    last_model = ""
    for item in reversed(parsed):
        if item.get("model"):
            last_model = str(item["model"])
            break
    if not last_model and total_lines > 0:
        for idx in range(total_lines - 1, max(-1, total_lines - 120), -1):
            ln = raw_lines[idx]
            if '"PLANNER_RESPONSE"' not in ln:
                continue
            try:
                obj = json.loads(ln)
                m = str(obj.get("model") or "").strip()
                if m:
                    last_model = m
                    break
            except Exception:
                continue

    return {
        **meta,
        "has_transcript": True,
        "total_lines": total_lines,
        "oldest_line": oldest_line,
        "next_since": total_lines - 1,
        "has_more": has_more,
        "last_model": last_model,
        "items": parsed,
    }
