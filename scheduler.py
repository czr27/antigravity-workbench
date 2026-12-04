import asyncio
import os
import subprocess
import sys
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from oauth_client import refresh_access_token
from quota_fetcher import (
    COOKIE_ROTATE_INTERVAL_SECONDS,
    CookieInvalidError,
    fetch_account_quota,
    fetch_gemini_web_quota,
    get_web_cookie_session_fingerprint,
    rotate_google_cookies,
    sync_shared_session_cookies,
)

REFRESH_MAX_RETRIES = 3
REFRESH_RETRY_DELAY_SECONDS = 5
TRIGGER_RECHECK_DELAY_SECONDS = 4
ACCOUNT_INVALID_DEBOUNCE_COUNT = 2


def _canonical_cookie_key(cookie_str: Optional[str]) -> str:
    raw = (cookie_str or "").strip()
    if not raw:
        return ""
    parts = [p.strip() for p in raw.split(";") if p.strip()]
    parts.sort()
    return "; ".join(parts)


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
    error: Optional[str] = None,
) -> str:
    quota_str = f"{quota_pct}%" if quota_pct is not None else "--%"
    prev_str = f"{prev_pct}%" if prev_pct is not None else "--%"
    err_str = error or ""
    return (
        command.replace("{account}", account)
        .replace("{model}", model)
        .replace("{quota}", quota_str)
        .replace("{prev_quota}", prev_str)
        .replace("{error}", err_str)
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
    timeout_ms: int = 120000,
) -> Dict[str, Any]:
    steps: List[Dict[str, Any]] = []
    total_ms = 0
    all_ok = True
    last_rc = 0
    stdouts: List[str] = []
    stderrs: List[str] = []

    for cmd in commands:
        step = execute_command_sync(cmd, env_extra, timeout_ms=timeout_ms)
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


def _kill_process_tree(proc: subprocess.Popen) -> None:
    if sys.platform == "win32":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=0x08000000,
                timeout=5,
            )
        except Exception:
            pass
    try:
        proc.kill()
    except Exception:
        pass


def execute_command_sync(
    command: str,
    env_extra: Optional[Dict[str, str]] = None,
    timeout_ms: int = 120000,
) -> Dict[str, Any]:
    started = time.time()
    env = os.environ.copy()
    if env_extra:
        env.update(env_extra)

    eff_timeout_ms = max(500, min(600000, int(timeout_ms or 10000)))
    timeout_sec = eff_timeout_ms / 1000.0

    kwargs: Dict[str, Any] = {
        "shell": True,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "env": env,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = 0x08000000  # CREATE_NO_WINDOW

    proc: Optional[subprocess.Popen] = None
    try:
        proc = subprocess.Popen(command, **kwargs)
        out_b, err_b = proc.communicate(timeout=timeout_sec)
        duration_ms = int((time.time() - started) * 1000)
        return {
            "success": proc.returncode == 0,
            "returncode": proc.returncode,
            "stdout": _decode_output(out_b),
            "stderr": _decode_output(err_b),
            "duration_ms": duration_ms,
            "timed_out": False,
        }
    except subprocess.TimeoutExpired:
        if proc is not None:
            _kill_process_tree(proc)
            try:
                out_b, err_b = proc.communicate(timeout=2)
            except Exception:
                out_b, err_b = b"", b""
        else:
            out_b, err_b = b"", b""
        duration_ms = int((time.time() - started) * 1000)
        err_text = _decode_output(err_b)
        timeout_msg = f"命令执行超时 ({eff_timeout_ms}ms)"
        return {
            "success": False,
            "returncode": -1,
            "stdout": _decode_output(out_b),
            "stderr": f"{timeout_msg}\n{err_text}".strip() if err_text else timeout_msg,
            "duration_ms": duration_ms,
            "timed_out": True,
        }
    except Exception as exc:
        if proc is not None and proc.poll() is None:
            _kill_process_tree(proc)
        duration_ms = int((time.time() - started) * 1000)
        return {
            "success": False,
            "returncode": -1,
            "stdout": "",
            "stderr": _format_exception(exc),
            "duration_ms": duration_ms,
            "timed_out": False,
        }


def sort_pending_triggers(pending: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return sorted(
        pending,
        key=lambda item: (-int(item["task"].get("priority", 0) or 0), item["order"]),
    )


def _is_web_model_key(model_key: str) -> bool:
    return str(model_key or "").startswith("gemini-web")


def _merge_quota_data(
    base_quota: Optional[Dict[str, Any]],
    ag_quota: Optional[Dict[str, Any]],
    web_quota: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    base = base_quota if isinstance(base_quota, dict) else {}
    merged_buckets: Dict[str, Any] = dict(base.get("buckets") or {})
    merged_resets: Dict[str, str] = dict(base.get("bucket_reset_times") or {})
    base_models: List[Dict[str, Any]] = list(base.get("models") or [])

    project_id = base.get("project_id")
    source_endpoint = base.get("source_endpoint")
    web_tier = base.get("web_subscription_tier")

    ag_models = [m for m in base_models if not _is_web_model_key(m.get("name", ""))]
    web_models = [m for m in base_models if _is_web_model_key(m.get("name", ""))]

    if isinstance(ag_quota, dict):
        if "project_id" in ag_quota:
            project_id = ag_quota.get("project_id")
        if "source_endpoint" in ag_quota:
            source_endpoint = ag_quota.get("source_endpoint")
        for k, v in (ag_quota.get("buckets") or {}).items():
            merged_buckets[k] = v
        for k, v in (ag_quota.get("bucket_reset_times") or {}).items():
            merged_resets[k] = v
        ag_models = [
            m for m in (ag_quota.get("models") or [])
            if not _is_web_model_key(m.get("name", ""))
        ]

    if isinstance(web_quota, dict):
        if web_quota.get("subscription_tier"):
            web_tier = web_quota.get("subscription_tier")
        for k, v in (web_quota.get("buckets") or {}).items():
            merged_buckets[k] = v
        for k, v in (web_quota.get("bucket_reset_times") or {}).items():
            merged_resets[k] = v
        web_models = list(web_quota.get("models") or [])

    result: Dict[str, Any] = {
        "buckets": merged_buckets,
        "bucket_reset_times": merged_resets,
        "models": ag_models + web_models,
    }
    if project_id is not None:
        result["project_id"] = project_id
    if source_endpoint is not None:
        result["source_endpoint"] = source_endpoint
    if web_tier:
        result["web_subscription_tier"] = web_tier
    return result


def _collect_invalid_account_tasks(
    tasks: List[Dict[str, Any]],
    acc: Dict[str, Any],
    channel: str,
    reason: str,
) -> List[Dict[str, Any]]:
    matched: List[Dict[str, Any]] = []
    for task in tasks:
        if not task.get("enabled", True):
            continue
        if task.get("account_id") != acc.get("id"):
            continue
        if task.get("condition") != "account_invalid":
            continue
        mk = (task.get("model_key") or "any").strip()
        if mk not in ("", "any"):
            if channel == "gemini-web" and not _is_web_model_key(mk):
                continue
            if channel == "antigravity" and _is_web_model_key(mk):
                continue
        raw_cmds = normalize_commands(
            task.get("command", ""), task.get("commands")
        )
        if not raw_cmds:
            continue
        matched.append(
            {
                "task": task,
                "acc": acc,
                "model_key": channel,
                "cur_pct": None,
                "prev_pct": None,
                "raw_cmds": raw_cmds,
                "error_reason": reason,
            }
        )
    return matched


def _collect_matching_tasks(
    tasks: List[Dict[str, Any]],
    acc: Dict[str, Any],
    quota: Dict[str, Any],
    prev_quota: Dict[str, Any],
    allowed_channels: Optional[set] = None,
) -> List[Dict[str, Any]]:
    matched: List[Dict[str, Any]] = []
    for task in tasks:
        if not task.get("enabled", True):
            continue
        if task.get("account_id") != acc["id"]:
            continue
        cond = task.get("condition", "increased")
        if cond == "account_invalid":
            continue
        model_key = task.get("model_key", "gemini:5h")
        if allowed_channels is not None:
            ch = "gemini-web" if _is_web_model_key(model_key) else "antigravity"
            if ch not in allowed_channels:
                continue
        cur_pct = _resolve_model_pct(quota, model_key)
        prev_pct = _resolve_model_pct(prev_quota, model_key) if prev_quota else None
        if cur_pct is None:
            continue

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
    rotated_session_fps = set()
    order_idx = 0

    ext_state = store.get("extension_cookie_state") or {}
    ext_recovery_enabled = bool(ext_state.get("recovery_enabled"))
    ext_cached_cookie = (ext_state.get("web_cookie") or "").strip()
    ext_cached_authuser = max(0, int(ext_state.get("web_authuser") or 0))

    for acc in accounts:
        if not acc.get("enabled", True):
            continue
        rt = (acc.get("refresh_token") or "").strip()
        web_cookie = (acc.get("web_cookie") or "").strip()
        web_authuser = max(0, int(acc.get("web_authuser") or 0))
        if not web_cookie:
            # Cleared / empty cookie: never auto-maintain and never CRX self-heal.
            acc["web_cookie_status"] = "empty"
            acc["web_cookie_error"] = None
            acc["web_fail_streak"] = 0
            acc["web_invalid_notified"] = False
            acc["crx_recovery_enabled"] = False
            acc.pop("last_failed_crx_cookie_key", None)
            can_recover_from_crx = False
            is_web_invalid = False
            ext_cookie_key = ""
            cur_cookie_key = ""
            last_failed_crx_key = ""
            web_should_refresh = False
        else:
            acc_recovery_enabled = ext_recovery_enabled or bool(acc.get("crx_recovery_enabled"))
            can_recover_from_crx = acc_recovery_enabled and bool(ext_cached_cookie)
            is_web_invalid = acc.get("web_cookie_status") == "invalid"
            ext_cookie_key = _canonical_cookie_key(ext_cached_cookie) if can_recover_from_crx else ""
            cur_cookie_key = _canonical_cookie_key(web_cookie)
            last_failed_crx_key = str(acc.get("last_failed_crx_cookie_key") or "").strip()
            crx_has_fresh_cookie = (
                can_recover_from_crx
                and bool(ext_cookie_key)
                and ext_cookie_key != cur_cookie_key
                and ext_cookie_key != last_failed_crx_key
            )
            # Once cookie is invalid, stop proactive maintenance/polling on the dead cookie;
            # only attempt CRX self-healing when CRX provides a genuinely different cookie.
            web_should_refresh = (not is_web_invalid) or crx_has_fresh_cookie

        if not rt and not web_should_refresh:
            continue

        ag_quota: Optional[Dict[str, Any]] = None
        access_token: Optional[str] = None
        if rt:
            stage = "OAuth刷新"
            last_err: Optional[str] = None
            for attempt in range(REFRESH_MAX_RETRIES + 1):
                stage = "OAuth刷新"
                try:
                    tok = await refresh_access_token(rt)
                    access_token = tok["access_token"]
                    stage = "查询配额"
                    ag_quota = await fetch_account_quota(access_token)
                    last_err = None
                    break
                except Exception as exc:
                    last_err = f"[{stage}] {_format_exception(exc)}"
                    if attempt < REFRESH_MAX_RETRIES:
                        await asyncio.sleep(REFRESH_RETRY_DELAY_SECONDS)

            if ag_quota is None:
                err_msg = f"{last_err or '未知错误'} (重试{REFRESH_MAX_RETRIES}次后仍失败)"
                acc["last_error"] = err_msg
                acc["ag_fail_streak"] = int(acc.get("ag_fail_streak") or 0) + 1
                _append_log(
                    {
                        "ts": int(time.time()),
                        "type": "refresh_error",
                        "account": acc.get("email"),
                        "error": err_msg,
                    }
                )
                if (
                    acc["ag_fail_streak"] >= ACCOUNT_INVALID_DEBOUNCE_COUNT
                    and not acc.get("ag_invalid_notified")
                ):
                    acc["ag_invalid_notified"] = True
                    for m in _collect_invalid_account_tasks(
                        tasks, acc, "antigravity", err_msg
                    ):
                        pending_triggers.append({"order": order_idx, **m})
                        order_idx += 1
            else:
                acc["last_error"] = None
                acc["ag_fail_streak"] = 0
                acc["ag_invalid_notified"] = False

        web_quota: Optional[Dict[str, Any]] = None
        if web_should_refresh:
            web_last_err: Optional[str] = None
            if not is_web_invalid:
                # Proactive keep-alive via accounts.google.com/RotateCookies (only for valid cookies)
                last_rotated_at = acc.get("web_cookie_rotated_at")
                now_ts = int(time.time())
                if (
                    last_rotated_at is not None
                    and (now_ts - int(last_rotated_at)) >= COOKIE_ROTATE_INTERVAL_SECONDS
                ):
                    fp = get_web_cookie_session_fingerprint(web_cookie)
                    if not fp or fp not in rotated_session_fps:
                        if fp:
                            rotated_session_fps.add(fp)
                        rotated_cookie, rotated = await rotate_google_cookies(web_cookie)
                        acc["web_cookie_rotated_at"] = now_ts
                        if rotated:
                            web_cookie = rotated_cookie
                            cur_cookie_key = _canonical_cookie_key(web_cookie)
                            acc["web_cookie"] = web_cookie
                        sync_shared_session_cookies(
                            accounts, acc, web_cookie, reset_invalid=False, rotated_at=now_ts
                        )

                web_max_retries = REFRESH_MAX_RETRIES
                for attempt in range(web_max_retries + 1):
                    try:
                        web_quota = await fetch_gemini_web_quota(
                            web_cookie,
                            authuser=web_authuser,
                            expected_email=acc.get("email"),
                        )
                        web_last_err = None
                        break
                    except CookieInvalidError as exc:
                        web_last_err = f"[Web配额] {_format_exception(exc)}"
                        if attempt == 0:
                            await asyncio.sleep(REFRESH_RETRY_DELAY_SECONDS)
                            continue
                        break
                    except Exception as exc:
                        web_last_err = f"[Web配额] {_format_exception(exc)}"
                        if attempt < web_max_retries:
                            await asyncio.sleep(REFRESH_RETRY_DELAY_SECONDS)

            # Re-evaluate CRX freshness in case proactive rotate updated cur_cookie_key
            can_try_crx_now = (
                web_quota is None
                and can_recover_from_crx
                and bool(ext_cookie_key)
                and ext_cookie_key != cur_cookie_key
                and ext_cookie_key != last_failed_crx_key
            )
            if can_try_crx_now:
                candidate_cookie = ext_cached_cookie
                candidate_authuser = ext_cached_authuser
                try:
                    recovered_quota = await fetch_gemini_web_quota(
                        candidate_cookie,
                        authuser=candidate_authuser,
                        expected_email=acc.get("email"),
                    )
                    if recovered_quota is not None:
                        web_quota = recovered_quota
                        web_cookie = str(recovered_quota.get("updated_cookie") or candidate_cookie)
                        web_authuser = max(
                            0, int(recovered_quota.get("matched_authuser", candidate_authuser) or 0)
                        )
                        acc["web_cookie"] = web_cookie
                        acc["web_authuser"] = web_authuser
                        acc["crx_recovery_enabled"] = True
                        acc.pop("last_failed_crx_cookie_key", None)
                        sync_shared_session_cookies(
                            accounts,
                            acc,
                            web_cookie,
                            reset_invalid=True,
                            rotated_at=acc.get("web_cookie_rotated_at"),
                        )
                        _append_log(
                            {
                                "ts": int(time.time()),
                                "type": "web_cookie_crx_recovered",
                                "account": acc.get("email"),
                                "message": "Cookie 失效后已从 CRX 拉取并校验有效，恢复自维护",
                            }
                        )
                except Exception as rec_exc:
                    acc["last_failed_crx_cookie_key"] = ext_cookie_key
                    web_last_err = f"[Web配额] CRX 拉取的 Cookie 校验未通过（已跳过重复尝试，待 CRX 推送新 Cookie 后再自愈）：{_format_exception(rec_exc)}"

            if web_quota is None:
                err_msg = web_last_err or "[Web配额] 未知错误"
                acc["web_cookie_error"] = err_msg
                acc["web_fail_streak"] = int(acc.get("web_fail_streak") or 0) + 1
                _append_log(
                    {
                        "ts": int(time.time()),
                        "type": "web_refresh_error",
                        "account": acc.get("email"),
                        "error": err_msg,
                    }
                )
                if acc["web_fail_streak"] >= ACCOUNT_INVALID_DEBOUNCE_COUNT or is_web_invalid:
                    acc["web_cookie_status"] = "invalid"
                    acc["web_cookie_invalid_at"] = int(time.time())
                    if not acc.get("web_invalid_notified"):
                        acc["web_invalid_notified"] = True
                        for m in _collect_invalid_account_tasks(
                            tasks, acc, "gemini-web", err_msg
                        ):
                            pending_triggers.append({"order": order_idx, **m})
                            order_idx += 1
            else:
                acc.pop("last_failed_crx_cookie_key", None)
                if web_quota.get("matched_authuser") is not None:
                    web_authuser = int(web_quota["matched_authuser"])
                    acc["web_authuser"] = web_authuser
                if web_quota.get("cookie_rotated") or acc.get("web_cookie_rotated_at") is None:
                    acc["web_cookie_rotated_at"] = int(time.time())
                if web_quota.get("cookie_rotated"):
                    _append_log(
                        {
                            "ts": int(time.time()),
                            "type": "web_cookie_rotated",
                            "account": acc.get("email"),
                            "message": "已通过 RotateCookies 自动续签 Web Cookie",
                        }
                    )
                if web_quota.get("updated_cookie"):
                    web_cookie = str(web_quota["updated_cookie"])
                    acc["web_cookie"] = web_cookie
                    sync_shared_session_cookies(
                        accounts,
                        acc,
                        web_cookie,
                        reset_invalid=False,
                        rotated_at=acc.get("web_cookie_rotated_at"),
                    )
                acc["web_cookie_status"] = "valid"
                acc["web_cookie_error"] = None
                acc["web_cookie_invalid_at"] = None
                acc["web_fail_streak"] = 0
                acc["web_invalid_notified"] = False

        if ag_quota is None and web_quota is None:
            continue

        prev_quota = acc.get("quota") or {}
        quota = _merge_quota_data(prev_quota, ag_quota, web_quota)
        refreshed_channels = set()
        if ag_quota is not None:
            refreshed_channels.add("antigravity")
        if web_quota is not None:
            refreshed_channels.add("gemini-web")

        # Two-consecutive-refresh-cycle debounce for ALL quota trigger conditions
        # (increased, reset_to_100, gte, lte); account_invalid uses ACCOUNT_INVALID_DEBOUNCE_COUNT=2.
        # Cycle 1 (e.g. 5% -> 100%, or drop <= 20%): record pending_confirm with baseline_pct and wait.
        # Cycle 2: evaluate new quota against the preserved baseline_pct.
        #   - If still matching: confirm and trigger.
        #   - If reverted: discard pending_confirm and log task_skipped_glitch.
        final_matches: List[Dict[str, Any]] = []
        now_confirm_ts = int(time.time())
        for task in tasks:
            if not task.get("enabled", True):
                continue
            if task.get("account_id") != acc["id"]:
                continue
            cond = task.get("condition", "increased")
            if cond == "account_invalid":
                continue
            model_key = task.get("model_key", "gemini:5h")
            channel = "gemini-web" if _is_web_model_key(model_key) else "antigravity"
            if channel not in refreshed_channels:
                continue
            cur_pct = _resolve_model_pct(quota, model_key)
            if cur_pct is None:
                continue
            threshold = int(task.get("threshold", 100))
            pending = task.get("pending_confirm")
            if isinstance(pending, dict) and "baseline_pct" in pending:
                raw_base = pending.get("baseline_pct")
                eff_prev_pct: Optional[int] = int(raw_base) if raw_base is not None else None
            else:
                pending = None
                eff_prev_pct = _resolve_model_pct(prev_quota, model_key) if prev_quota else None

            matched = evaluate_condition(cond, cur_pct, eff_prev_pct, threshold)
            if pending is not None:
                task.pop("pending_confirm", None)
                if matched:
                    raw_cmds = normalize_commands(
                        task.get("command", ""), task.get("commands")
                    )
                    if raw_cmds:
                        final_matches.append(
                            {
                                "task": task,
                                "acc": acc,
                                "model_key": model_key,
                                "cur_pct": cur_pct,
                                "prev_pct": eff_prev_pct,
                                "raw_cmds": raw_cmds,
                            }
                        )
                else:
                    skipped += 1
                    _append_log(
                        {
                            "ts": now_confirm_ts,
                            "type": "task_skipped_glitch",
                            "task_name": task.get("name"),
                            "priority": int(task.get("priority", 0) or 0),
                            "account": acc.get("email"),
                            "model": model_key,
                            "prev_pct": eff_prev_pct,
                            "glitch_pct": pending.get("first_pct"),
                            "cur_pct": cur_pct,
                            "reason": "跨轮次复核回落，判定为接口抖动",
                        }
                    )
            elif matched:
                task["pending_confirm"] = {
                    "baseline_pct": eff_prev_pct,
                    "first_pct": cur_pct,
                    "ts": now_confirm_ts,
                }

        acc["prev_quota"] = prev_quota
        acc["quota"] = quota
        refreshed_ts = int(time.time())
        acc["last_refreshed_at"] = refreshed_ts
        if acc.get("id"):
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

        error_reason = item.get("error_reason") or ""
        rendered_cmds = [
            render_command(
                c,
                account=acc.get("email", ""),
                model=model_key,
                quota_pct=cur_pct,
                prev_pct=prev_pct,
                error=error_reason,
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
                "WAKEUP_QUOTA_PERCENT": str(cur_pct if cur_pct is not None else ""),
                "WAKEUP_PREV_PERCENT": str(prev_pct if prev_pct is not None else ""),
                "WAKEUP_ERROR": error_reason,
                "WAKEUP_CONDITION": str(task.get("condition") or ""),
            },
        )
        trigger_ts = time.time()
        task["last_triggered_at"] = int(trigger_ts)
        acc["last_trigger_at"] = trigger_ts
        last_global_trigger_at = trigger_ts
        store["last_global_trigger_at"] = trigger_ts
        triggered += 1
        log_entry: Dict[str, Any] = {
            "ts": int(trigger_ts),
            "type": "task_trigger",
            "task_name": task.get("name"),
            "condition": task.get("condition"),
            "priority": priority,
            "account": acc.get("email"),
            "model": model_key,
            "prev_pct": prev_pct,
            "cur_pct": cur_pct,
            "commands": rendered_cmds,
            "command": rendered_cmds[0],
            "result": res,
        }
        if error_reason:
            log_entry["error"] = error_reason
        _append_log(log_entry)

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


QUOTA_HISTORY_BUCKETS = (
    "gemini:5h",
    "gemini:weekly",
    "claude:5h",
    "claude:weekly",
    "gemini-web:5h",
    "gemini-web:weekly",
)
QUOTA_HISTORY_RETENTION_DAYS = 31
QUOTA_HISTORY_GLITCH_WINDOW_SEC = 1800
QUOTA_HISTORY_GLITCH_MAX_RUN = 3
QUOTA_HISTORY_RANGES = {
    "10h": 10 * 3600,
    "3d": 3 * 86400,
    "7d": 7 * 86400,
    "1month": 30 * 86400,
    "30d": 30 * 86400,
}


def _is_single_point_glitch(
    t_prev: int,
    v_prev: int,
    t_cur: int,
    v_cur: int,
    t_next: int,
    v_next: int,
    max_window_sec: int = QUOTA_HISTORY_GLITCH_WINDOW_SEC,
) -> bool:
    if (t_next - t_prev) > max_window_sec:
        return False
    # Single-sample spike to 100% that immediately reverts to <= prev + 2
    # (real resets stay elevated, e.g. 0->100->68, 0->42->5, or 20->100->95)
    if v_cur == 100 and v_prev < 95 and v_next <= v_prev + 2:
        return True
    # General isolated upward spike (>= +10% then reverts to <= prev + 2)
    if (v_cur - v_prev) >= 10 and (v_cur - v_next) >= 10 and v_next <= v_prev + 2:
        return True
    # Isolated downward false dip to 0% that immediately recovers to >= prev - 2
    if v_cur == 0 and v_prev >= 10 and v_next >= v_prev - 2:
        return True
    return False


def _is_unconfirmed_trailing_spike(
    t_prev: int,
    v_prev: int,
    t_cur: int,
    v_cur: int,
    max_window_sec: int = QUOTA_HISTORY_GLITCH_WINDOW_SEC,
) -> bool:
    if (t_cur - t_prev) > max_window_sec:
        return False
    return v_cur == 100 and v_prev <= 90


def filter_quota_history_glitches(
    points: List[Dict[str, Any]],
    now_ts: Optional[int] = None,
    max_window_sec: int = QUOTA_HISTORY_GLITCH_WINDOW_SEC,
    hold_trailing_unconfirmed: bool = True,
) -> List[Dict[str, Any]]:
    if not points:
        return []
    cleaned: List[Dict[str, Any]] = [dict(p) for p in points]
    cleaned.sort(key=lambda p: int(p.get("ts", 0)))

    for k in QUOTA_HISTORY_BUCKETS:
        seq: List[Tuple[int, int, int]] = []
        for idx, pt in enumerate(cleaned):
            val = pt.get(k)
            if val is not None:
                seq.append((idx, int(pt.get("ts", 0)), int(val)))

        if len(seq) >= 3:
            j = 1
            while j < len(seq) - 1:
                _, t_prev, v_prev = seq[j - 1]
                matched_run = 0
                max_run = min(QUOTA_HISTORY_GLITCH_MAX_RUN, len(seq) - 1 - j)
                for run_len in range(1, max_run + 1):
                    _, t_next, v_next = seq[j + run_len]
                    if (t_next - t_prev) > max_window_sec:
                        break
                    if all(
                        _is_single_point_glitch(
                            t_prev, v_prev, seq[j + off][1], seq[j + off][2],
                            t_next, v_next, max_window_sec=max_window_sec,
                        )
                        for off in range(run_len)
                    ):
                        matched_run = run_len
                        break
                if matched_run > 0:
                    for off in range(matched_run):
                        cleaned[seq[j + off][0]][k] = None
                    j += matched_run
                else:
                    j += 1

        if hold_trailing_unconfirmed and len(seq) >= 2:
            prev_idx, t_prev, v_prev = seq[-2]
            cur_idx, t_cur, v_cur = seq[-1]
            if cleaned[prev_idx].get(k) is not None and cleaned[cur_idx].get(k) is not None:
                if _is_unconfirmed_trailing_spike(
                    t_prev, v_prev, t_cur, v_cur, max_window_sec=max_window_sec
                ):
                    if now_ts is None or (now_ts - t_cur) <= max_window_sec:
                        cleaned[cur_idx][k] = None

    return [
        p for p in cleaned
        if any(p.get(k) is not None for k in QUOTA_HISTORY_BUCKETS)
    ]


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

    # Retroactively strip confirmed single-point glitch on the previous sample
    if len(series) >= 3:
        p0, p1, p2 = series[-3], series[-2], series[-1]
        t0, t1, t2 = int(p0.get("ts", 0)), int(p1.get("ts", 0)), int(p2.get("ts", 0))
        for k in QUOTA_HISTORY_BUCKETS:
            v0, v1, v2 = p0.get(k), p1.get(k), p2.get(k)
            if v0 is not None and v1 is not None and v2 is not None:
                if _is_single_point_glitch(t0, int(v0), t1, int(v1), t2, int(v2)):
                    p1[k] = None
        if not any(p1.get(k) is not None for k in QUOTA_HISTORY_BUCKETS):
            series.pop(-2)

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
    acc_by_id = {
        a.get("id"): a
        for a in accounts
        if a.get("id") and a.get("enabled", True) and not a.get("missing")
    }

    target_ids = [account_id] if account_id else list(acc_by_id.keys())
    series_out: Dict[str, List[Dict[str, Any]]] = {}

    for aid in target_ids:
        raw = history_map.get(aid) or []
        # Include a small leading buffer before start_ts so boundary glitches are detected
        buffered = [
            p for p in raw
            if (start_ts - QUOTA_HISTORY_GLITCH_WINDOW_SEC) <= int(p.get("ts", 0)) <= end_ts + 60
        ]
        filtered = filter_quota_history_glitches(buffered, now_ts=end_ts)
        pts = [
            p for p in filtered
            if start_ts <= int(p.get("ts", 0)) <= end_ts + 60
        ]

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
