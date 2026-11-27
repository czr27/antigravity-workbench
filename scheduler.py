import asyncio
import os
import subprocess
import sys
import time
from typing import Any, Callable, Dict, List, Optional

from oauth_client import refresh_access_token
from quota_fetcher import fetch_account_quota

REFRESH_MAX_RETRIES = 3
REFRESH_RETRY_DELAY_SECONDS = 5
TRIGGER_RECHECK_DELAY_SECONDS = 4


def evaluate_condition(
    condition: str,
    current_pct: int,
    prev_pct: Optional[int],
    threshold: int = 1,
) -> bool:
    if condition == "increased":
        min_delta = max(1, int(threshold))
        return prev_pct is not None and (current_pct - prev_pct) >= min_delta
    if condition == "reset_to_100":
        return prev_pct is not None and prev_pct < 100 and current_pct >= 100
    if condition == "gte":
        return current_pct >= threshold
    if condition == "lte":
        return current_pct <= threshold
    return False


def render_command(
    command: str,
    account: str,
    model: str,
    quota_pct: Optional[int],
    prev_pct: Optional[int] = None,
) -> str:
    quota_str = f"{quota_pct}%" if quota_pct is not None else "--%"
    prev_str = f"{prev_pct}%" if prev_pct is not None else "--%"
    return (
        command.replace("{account}", account)
        .replace("{model}", model)
        .replace("{quota}", quota_str)
        .replace("{prev_quota}", prev_str)
    )


def is_in_cooldown(
    last_triggered_at: Optional[float],
    cooldown_seconds: int,
    now: Optional[float] = None,
) -> bool:
    if cooldown_seconds <= 0 or last_triggered_at is None:
        return False
    current = time.time() if now is None else now
    return (current - float(last_triggered_at)) < cooldown_seconds


def normalize_commands(
    command: str = "",
    commands: Optional[List[str]] = None,
) -> List[str]:
    result: List[str] = []
    if commands:
        for item in commands:
            if isinstance(item, str) and item.strip():
                result.append(item.strip())
    if not result and isinstance(command, str) and command.strip():
        result.append(command.strip())
    return result


def execute_commands_sync(
    commands: List[str],
    env_extra: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    steps: List[Dict[str, Any]] = []
    total_ms = 0
    all_ok = True
    last_rc = 0
    stdouts: List[str] = []
    stderrs: List[str] = []

    for cmd in commands:
        step = execute_command_sync(cmd, env_extra)
        step["command"] = cmd
        steps.append(step)
        total_ms += int(step.get("duration_ms", 0))
        if not step.get("success"):
            all_ok = False
            last_rc = int(step.get("returncode", -1))
        if step.get("stdout"):
            stdouts.append(step["stdout"])
        if step.get("stderr"):
            stderrs.append(step["stderr"])

    return {
        "success": all_ok,
        "returncode": 0 if all_ok else last_rc,
        "stdout": "\n".join(stdouts),
        "stderr": "\n".join(stderrs),
        "duration_ms": total_ms,
        "steps": steps,
    }


def _format_exception(exc: Exception) -> str:
    msg = str(exc).strip()
    return f"{type(exc).__name__}: {msg}" if msg else type(exc).__name__


def _decode_output(raw: Optional[bytes]) -> str:
    if not raw:
        return ""
    for enc in ("utf-8", "gbk"):
        try:
            return raw.decode(enc).strip()
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace").strip()


def execute_command_sync(
    command: str,
    env_extra: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    started = time.time()
    env = os.environ.copy()
    if env_extra:
        env.update(env_extra)

    kwargs: Dict[str, Any] = {
        "shell": True,
        "capture_output": True,
        "env": env,
        "timeout": 120,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = 0x08000000  # CREATE_NO_WINDOW

    try:
        proc = subprocess.run(command, **kwargs)
        duration_ms = int((time.time() - started) * 1000)
        return {
            "success": proc.returncode == 0,
            "returncode": proc.returncode,
            "stdout": _decode_output(proc.stdout),
            "stderr": _decode_output(proc.stderr),
            "duration_ms": duration_ms,
        }
    except Exception as exc:
        duration_ms = int((time.time() - started) * 1000)
        return {
            "success": False,
            "returncode": -1,
            "stdout": "",
            "stderr": _format_exception(exc),
            "duration_ms": duration_ms,
        }


def sort_pending_triggers(pending: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return sorted(
        pending,
        key=lambda item: (-int(item["task"].get("priority", 0) or 0), item["order"]),
    )


def _collect_matching_tasks(
    tasks: List[Dict[str, Any]],
    acc: Dict[str, Any],
    quota: Dict[str, Any],
    prev_quota: Dict[str, Any],
) -> List[Dict[str, Any]]:
    matched: List[Dict[str, Any]] = []
    for task in tasks:
        if not task.get("enabled", True):
            continue
        if task.get("account_id") != acc["id"]:
            continue
        model_key = task.get("model_key", "gemini:5h")
        cur_pct = _resolve_model_pct(quota, model_key)
        prev_pct = _resolve_model_pct(prev_quota, model_key) if prev_quota else None
        if cur_pct is None:
            continue

        cond = task.get("condition", "increased")
        threshold = int(task.get("threshold", 100))
        if evaluate_condition(cond, cur_pct, prev_pct, threshold):
            raw_cmds = normalize_commands(
                task.get("command", ""), task.get("commands")
            )
            if not raw_cmds:
                continue
            matched.append(
                {
                    "task": task,
                    "acc": acc,
                    "model_key": model_key,
                    "cur_pct": cur_pct,
                    "prev_pct": prev_pct,
                    "raw_cmds": raw_cmds,
                }
            )
    return matched


async def run_refresh_cycle(
    store_getter: Callable[[], Dict[str, Any]],
    store_saver: Callable[[Dict[str, Any]], None],
    log_adder: Callable[[Dict[str, Any]], None],
) -> Dict[str, Any]:
    store = store_getter()
    accounts: List[Dict[str, Any]] = store.get("accounts", [])
    tasks: List[Dict[str, Any]] = store.get("tasks", [])
    logs: List[Dict[str, Any]] = store.setdefault("logs", [])
    cooldown_seconds = max(0, int(store.get("trigger_cooldown_seconds", 0) or 0))
    cooldown_scope = store.get("cooldown_scope") or "global"
    if cooldown_scope not in ("global", "per_account"):
        cooldown_scope = "global"
    last_global_trigger_at: Optional[float] = store.get("last_global_trigger_at")
    refreshed = 0
    triggered = 0
    skipped = 0

    def _append_log(entry: Dict[str, Any]) -> None:
        logs.insert(0, entry)
        del logs[200:]

    # Phase 1: Refresh all enabled accounts and collect all triggered tasks
    pending_triggers: List[Dict[str, Any]] = []
    order_idx = 0

    for acc in accounts:
        if not acc.get("enabled", True):
            continue
        rt = acc.get("refresh_token", "").strip()
        if not rt:
            continue
        stage = "OAuth刷新"
        quota = None
        access_token: Optional[str] = None
        last_err: Optional[str] = None
        for attempt in range(REFRESH_MAX_RETRIES + 1):
            stage = "OAuth刷新"
            try:
                tok = await refresh_access_token(rt)
                access_token = tok["access_token"]
                stage = "查询配额"
                quota = await fetch_account_quota(access_token)
                last_err = None
                break
            except Exception as exc:
                last_err = f"[{stage}] {_format_exception(exc)}"
                if attempt < REFRESH_MAX_RETRIES:
                    await asyncio.sleep(REFRESH_RETRY_DELAY_SECONDS)

        if quota is None:
            err_msg = f"{last_err or '未知错误'} (重试{REFRESH_MAX_RETRIES}次后仍失败)"
            acc["last_error"] = err_msg
            _append_log(
                {
                    "ts": int(time.time()),
                    "type": "refresh_error",
                    "account": acc.get("email"),
                    "error": err_msg,
                }
            )
            continue

        prev_quota = acc.get("quota") or {}
        initial_matches = _collect_matching_tasks(tasks, acc, quota, prev_quota)
        final_matches = initial_matches
        keep_prev_baseline = False

        # Secondary re-check when an upward quota jump matches any trigger task,
        # filtering out transient single-poll 100% API glitches (common on Free accounts).
        needs_recheck = any(
            m["prev_pct"] is not None and m["cur_pct"] > m["prev_pct"]
            for m in initial_matches
        )
        if needs_recheck and access_token:
            await asyncio.sleep(TRIGGER_RECHECK_DELAY_SECONDS)
            try:
                confirm_quota = await fetch_account_quota(access_token)
            except Exception as exc:
                keep_prev_baseline = True
                final_matches = []
                for m in initial_matches:
                    skipped += 1
                    _append_log(
                        {
                            "ts": int(time.time()),
                            "type": "task_skipped_glitch",
                            "task_name": m["task"].get("name"),
                            "priority": int(m["task"].get("priority", 0) or 0),
                            "account": acc.get("email"),
                            "model": m["model_key"],
                            "prev_pct": m["prev_pct"],
                            "glitch_pct": m["cur_pct"],
                            "cur_pct": None,
                            "reason": f"二次复核失败: {_format_exception(exc)}",
                        }
                    )
            else:
                confirmed_matches = _collect_matching_tasks(
                    tasks, acc, confirm_quota, prev_quota
                )
                confirmed_ids = {m["task"].get("id") for m in confirmed_matches}
                for m in initial_matches:
                    if m["task"].get("id") not in confirmed_ids:
                        skipped += 1
                        _append_log(
                            {
                                "ts": int(time.time()),
                                "type": "task_skipped_glitch",
                                "task_name": m["task"].get("name"),
                                "priority": int(m["task"].get("priority", 0) or 0),
                                "account": acc.get("email"),
                                "model": m["model_key"],
                                "prev_pct": m["prev_pct"],
                                "glitch_pct": m["cur_pct"],
                                "cur_pct": _resolve_model_pct(
                                    confirm_quota, m["model_key"]
                                ),
                                "reason": "二次复核回落，判定为接口抖动",
                            }
                        )
                quota = confirm_quota
                final_matches = confirmed_matches

        if not keep_prev_baseline:
            acc["prev_quota"] = prev_quota
            acc["quota"] = quota
        refreshed_ts = int(time.time())
        acc["last_refreshed_at"] = refreshed_ts
        acc["last_error"] = None
        if not keep_prev_baseline and acc.get("id"):
            record_quota_history(store, acc["id"], quota, ts=refreshed_ts)
        refreshed += 1

        for m in final_matches:
            pending_triggers.append({"order": order_idx, **m})
            order_idx += 1

    # Phase 2: Execute collected tasks in descending priority order (higher priority first)
    for item in sort_pending_triggers(pending_triggers):
        task = item["task"]
        acc = item["acc"]
        model_key = item["model_key"]
        cur_pct = item["cur_pct"]
        prev_pct = item["prev_pct"]
        raw_cmds = item["raw_cmds"]
        priority = int(task.get("priority", 0) or 0)

        now_ts = time.time()
        last_cd_ts = (
            acc.get("last_trigger_at")
            if cooldown_scope == "per_account"
            else last_global_trigger_at
        )
        if is_in_cooldown(last_cd_ts, cooldown_seconds, now_ts):
            remain = max(
                0, int(round(cooldown_seconds - (now_ts - float(last_cd_ts))))
            )
            skipped += 1
            _append_log(
                {
                    "ts": int(now_ts),
                    "type": "task_skipped_cooldown",
                    "task_name": task.get("name"),
                    "priority": priority,
                    "account": acc.get("email"),
                    "model": model_key,
                    "prev_pct": prev_pct,
                    "cur_pct": cur_pct,
                    "cooldown_scope": cooldown_scope,
                    "cooldown_seconds": cooldown_seconds,
                    "remaining_seconds": remain,
                }
            )
            continue

        rendered_cmds = [
            render_command(
                c,
                account=acc.get("email", ""),
                model=model_key,
                quota_pct=cur_pct,
                prev_pct=prev_pct,
            )
            for c in raw_cmds
        ]
        res = await asyncio.get_event_loop().run_in_executor(
            None,
            execute_commands_sync,
            rendered_cmds,
            {
                "WAKEUP_ACCOUNT_EMAIL": acc.get("email", ""),
                "WAKEUP_MODEL": model_key,
                "WAKEUP_QUOTA_PERCENT": str(cur_pct),
                "WAKEUP_PREV_PERCENT": str(prev_pct if prev_pct is not None else ""),
            },
        )
        trigger_ts = time.time()
        task["last_triggered_at"] = int(trigger_ts)
        acc["last_trigger_at"] = trigger_ts
        last_global_trigger_at = trigger_ts
        store["last_global_trigger_at"] = trigger_ts
        triggered += 1
        _append_log(
            {
                "ts": int(trigger_ts),
                "type": "task_trigger",
                "task_name": task.get("name"),
                "priority": priority,
                "account": acc.get("email"),
                "model": model_key,
                "prev_pct": prev_pct,
                "cur_pct": cur_pct,
                "commands": rendered_cmds,
                "command": rendered_cmds[0],
                "result": res,
            }
        )

    store_saver(store)
    return {"refreshed": refreshed, "triggered": triggered, "skipped": skipped}


def _resolve_model_pct(quota: Dict[str, Any], model_key: str) -> Optional[int]:
    if not quota:
        return None
    buckets = quota.get("buckets") or {}
    if model_key in buckets and buckets[model_key] is not None:
        return int(buckets[model_key])
    for m in quota.get("models") or []:
        if m.get("name") == model_key:
            return int(m.get("percentage", 0))
    return None


QUOTA_HISTORY_BUCKETS = ("gemini:5h", "gemini:weekly", "claude:5h", "claude:weekly")
QUOTA_HISTORY_RETENTION_DAYS = 31
QUOTA_HISTORY_RANGES = {
    "10h": 10 * 3600,
    "3d": 3 * 86400,
    "7d": 7 * 86400,
    "1month": 30 * 86400,
    "30d": 30 * 86400,
}


def record_quota_history(
    store: Dict[str, Any],
    account_id: str,
    quota: Optional[Dict[str, Any]],
    ts: Optional[int] = None,
    retention_days: int = QUOTA_HISTORY_RETENTION_DAYS,
) -> Optional[Dict[str, Any]]:
    if not account_id or not quota:
        return None
    buckets = quota.get("buckets") or {}
    if not any(buckets.get(k) is not None for k in QUOTA_HISTORY_BUCKETS):
        return None

    now_ts = int(ts if ts is not None else time.time())
    entry: Dict[str, Any] = {"ts": now_ts}
    for k in QUOTA_HISTORY_BUCKETS:
        val = buckets.get(k)
        entry[k] = int(val) if val is not None else None

    history_map = store.setdefault("quota_history", {})
    series: List[Dict[str, Any]] = history_map.setdefault(account_id, [])

    if series and int(series[-1].get("ts", 0)) == now_ts:
        series[-1] = entry
    else:
        series.append(entry)

    cutoff = now_ts - max(1, int(retention_days)) * 86400
    history_map[account_id] = [p for p in series if int(p.get("ts", 0)) >= cutoff]
    return entry


def get_quota_history(
    store: Dict[str, Any],
    account_id: Optional[str] = None,
    range_key: str = "7d",
    now_ts: Optional[int] = None,
) -> Dict[str, Any]:
    norm_key = str(range_key or "7d").lower()
    span_seconds = int(QUOTA_HISTORY_RANGES.get(norm_key, QUOTA_HISTORY_RANGES["7d"]))
    end_ts = int(now_ts if now_ts is not None else time.time())
    start_ts = end_ts - span_seconds

    history_map = store.get("quota_history") or {}
    accounts = store.get("accounts") or []
    acc_by_id = {a.get("id"): a for a in accounts if a.get("id")}

    target_ids = [account_id] if account_id else list(acc_by_id.keys())
    series_out: Dict[str, List[Dict[str, Any]]] = {}

    for aid in target_ids:
        raw = history_map.get(aid) or []
        pts = [
            p for p in raw
            if start_ts <= int(p.get("ts", 0)) <= end_ts + 60
        ]
        pts.sort(key=lambda p: int(p.get("ts", 0)))

        # Seed current snapshot if no historical points exist yet
        if not pts and aid in acc_by_id:
            acc = acc_by_id[aid]
            buckets = (acc.get("quota") or {}).get("buckets") or {}
            if any(buckets.get(k) is not None for k in QUOTA_HISTORY_BUCKETS):
                snap_ts = int(acc.get("last_refreshed_at") or end_ts)
                if snap_ts < start_ts:
                    snap_ts = end_ts
                pt: Dict[str, Any] = {"ts": snap_ts}
                for k in QUOTA_HISTORY_BUCKETS:
                    val = buckets.get(k)
                    pt[k] = int(val) if val is not None else None
                pts = [pt]

        series_out[aid] = pts

    return {
        "range": norm_key if norm_key in QUOTA_HISTORY_RANGES else "7d",
        "start_ts": start_ts,
        "end_ts": end_ts,
        "series": series_out,
    }
