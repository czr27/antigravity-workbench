from typing import Any, Dict, List, Optional
from oauth_client import create_async_client

CLOUD_CODE_URLS = [
    "https://daily-cloudcode-pa.googleapis.com",
    "https://cloudcode-pa.googleapis.com",
]
LOAD_CODE_ASSIST_PATH = "v1internal:loadCodeAssist"
FETCH_AVAILABLE_MODELS_PATH = "v1internal:fetchAvailableModels"
RETRIEVE_QUOTA_SUMMARY_PATH = "v1internal:retrieveUserQuotaSummary"

USER_AGENT = "antigravity/2.25.0 (aidev_client; os_type=windows; arch=amd64; cl=1003475615)"
LOAD_UA = "antigravity/2.25.0 windows/amd64 google-api-nodejs-client/10.3.0"


async def _post_single(
    client: Any,
    base: str,
    access_token: str,
    path: str,
    payload: Dict[str, Any],
    ua: str,
) -> Dict[str, Any]:
    url = f"{base}/{path}"
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
        "User-Agent": ua,
    }
    try:
        resp = await client.post(url, json=payload, headers=headers)
        if resp.status_code == 200:
            return resp.json()
        raise RuntimeError(f"HTTP {resp.status_code} ({base}/{path}): {resp.text[:300]}")
    except RuntimeError:
        raise
    except Exception as exc:
        msg = str(exc).strip()
        err_desc = f"{type(exc).__name__}: {msg}" if msg else type(exc).__name__
        raise RuntimeError(f"{path} ({base}): {err_desc}") from exc


async def _post_with_fallback(
    access_token: str, path: str, payload: Dict[str, Any], ua: str
) -> Dict[str, Any]:
    last_err: Optional[str] = None
    async with create_async_client(timeout=20.0) as client:
        for base in CLOUD_CODE_URLS:
            try:
                return await _post_single(client, base, access_token, path, payload, ua)
            except Exception as exc:
                last_err = str(exc)
    raise RuntimeError(last_err or f"Request failed for {path}")


def _extract_project_id(load_resp: Dict[str, Any]) -> Optional[str]:
    proj = load_resp.get("cloudaicompanionProject")
    if isinstance(proj, str) and proj.strip():
        return proj.strip()
    if isinstance(proj, dict):
        pid = proj.get("id")
        if isinstance(pid, str) and pid.strip():
            return pid.strip()
    return None


def _normalize_bucket_key(bucket_id: str, window: str = "") -> Optional[str]:
    bid = (bucket_id or "").strip().lower()
    win = (window or "").strip().lower()
    if not bid:
        return None
    if bid in ("argon:weekly", "argon:5h") or (
        bid.startswith("gemini-argon-") and (bid.endswith("-weekly") or bid.endswith("-5h"))
    ):
        return None

    if not win:
        if bid.endswith("weekly"):
            win = "weekly"
        elif bid.endswith("5h"):
            win = "5h"

    prefix = bid
    if win and prefix.endswith(win):
        prefix = prefix[: -len(win)].rstrip(":-")

    if prefix in ("3p", "claude"):
        group = "claude"
    elif prefix in ("gemini", "gemini-pro", "gemini-flash"):
        group = "gemini"
    else:
        group = prefix

    if group in ("gemini", "claude") and win in ("5h", "weekly"):
        return f"{group}:{win}"
    return None


def _aggregate_buckets_with_reset(
    models: List[Dict[str, Any]], summary_resp: Optional[Dict[str, Any]] = None
) -> tuple:
    buckets: Dict[str, Optional[int]] = {
        "gemini:5h": None,
        "gemini:weekly": None,
        "claude:5h": None,
        "claude:weekly": None,
    }
    reset_times: Dict[str, str] = {
        "gemini:5h": "",
        "gemini:weekly": "",
        "claude:5h": "",
        "claude:weekly": "",
    }

    # 1. Primary source: retrieveUserQuotaSummary groups -> buckets
    if isinstance(summary_resp, dict):
        for group in summary_resp.get("groups") or []:
            if not isinstance(group, dict):
                continue
            for bucket in group.get("buckets") or []:
                if not isinstance(bucket, dict):
                    continue
                bid = bucket.get("bucketId") or ""
                win = bucket.get("window") or ""
                frac = bucket.get("remainingFraction")
                if frac is None:
                    continue
                key = _normalize_bucket_key(bid, win)
                if key in buckets:
                    buckets[key] = max(0, min(100, int(float(frac) * 100)))
                    reset_times[key] = bucket.get("resetTime") or ""

    # 2. Secondary source: model entries carrying bucket IDs
    for m in models:
        name = (m.get("name") or "").lower()
        pct = m.get("percentage")
        if pct is None:
            continue
        key = _normalize_bucket_key(name)
        if key in buckets and buckets[key] is None:
            buckets[key] = pct
            reset_times[key] = m.get("reset_time") or ""

    # 3. Fallback heuristic for accounts without explicit 5h summary bucket
    # Sort by name so selection is deterministic regardless of API JSON key order.
    sorted_models = sorted(models, key=lambda x: (x.get("name") or "").lower())
    if buckets["gemini:5h"] is None:
        for m in sorted_models:
            n = (m.get("name") or "").lower()
            if "disabled" in n or m.get("percentage") is None:
                continue
            if "gemini" in n and ("pro" in n or "hydrogen" in n or "flash" in n):
                buckets["gemini:5h"] = m.get("percentage")
                reset_times["gemini:5h"] = m.get("reset_time") or ""
                break
    if buckets["claude:5h"] is None:
        for m in sorted_models:
            n = (m.get("name") or "").lower()
            if "disabled" in n or m.get("percentage") is None:
                continue
            if "claude" in n and ("high" in n or "low" not in n):
                buckets["claude:5h"] = m.get("percentage")
                reset_times["claude:5h"] = m.get("reset_time") or ""
                break

    # When weekly quota is 0%, force 5h quota and reset_time to follow weekly
    for group in ("gemini", "claude"):
        wk_key = f"{group}:weekly"
        h5_key = f"{group}:5h"
        if buckets.get(wk_key) == 0:
            buckets[h5_key] = 0
            reset_times[h5_key] = reset_times.get(wk_key) or ""

    return buckets, reset_times


def _aggregate_buckets(
    models: List[Dict[str, Any]], summary_resp: Optional[Dict[str, Any]] = None
) -> Dict[str, Optional[int]]:
    buckets, _ = _aggregate_buckets_with_reset(models, summary_resp)
    return buckets


async def fetch_account_quota(access_token: str) -> Dict[str, Any]:
    # Bind all 3 API calls to the same upstream endpoint to prevent mixed daily/prod quota reads.
    last_err: Optional[str] = None
    load_resp: Optional[Dict[str, Any]] = None
    models_resp: Optional[Dict[str, Any]] = None
    summary_resp: Optional[Dict[str, Any]] = None
    used_base: Optional[str] = None

    async with create_async_client(timeout=20.0) as client:
        for base in CLOUD_CODE_URLS:
            try:
                load_resp = await _post_single(
                    client,
                    base,
                    access_token,
                    LOAD_CODE_ASSIST_PATH,
                    {"metadata": {"ideType": "ANTIGRAVITY"}},
                    LOAD_UA,
                )
                project_id = _extract_project_id(load_resp)
                payload: Dict[str, Any] = {}
                if project_id:
                    payload["project"] = project_id

                models_resp = await _post_single(
                    client,
                    base,
                    access_token,
                    FETCH_AVAILABLE_MODELS_PATH,
                    payload,
                    USER_AGENT,
                )
                summary_resp = await _post_single(
                    client,
                    base,
                    access_token,
                    RETRIEVE_QUOTA_SUMMARY_PATH,
                    payload,
                    USER_AGENT,
                )
                used_base = base
                break
            except Exception as exc:
                last_err = str(exc)

    if used_base is None or load_resp is None or models_resp is None:
        raise RuntimeError(last_err or "Failed to fetch account quota from all endpoints")

    project_id = _extract_project_id(load_resp)

    raw_models = models_resp.get("models") or {}
    parsed_models: List[Dict[str, Any]] = []
    for name, info in raw_models.items():
        if not isinstance(info, dict):
            continue
        quota_info = info.get("quotaInfo") or {}
        remaining = quota_info.get("remainingFraction")
        if remaining is None:
            continue
        pct = int(float(remaining) * 100)
        parsed_models.append(
            {
                "name": name,
                "display_name": info.get("displayName") or name,
                "percentage": max(0, min(100, pct)),
                "reset_time": quota_info.get("resetTime") or "",
            }
        )

    # Also append summary buckets into models list (matches cockpit-tools)
    if isinstance(summary_resp, dict):
        for group in summary_resp.get("groups") or []:
            if not isinstance(group, dict):
                continue
            for bucket in group.get("buckets") or []:
                if not isinstance(bucket, dict):
                    continue
                bid = bucket.get("bucketId")
                frac = bucket.get("remainingFraction")
                if bid and frac is not None:
                    parsed_models.append(
                        {
                            "name": bid,
                            "display_name": bucket.get("displayName") or bid,
                            "percentage": max(0, min(100, int(float(frac) * 100))),
                            "reset_time": bucket.get("resetTime") or "",
                        }
                    )

    buckets, bucket_reset_times = _aggregate_buckets_with_reset(parsed_models, summary_resp)
    return {
        "project_id": project_id,
        "source_endpoint": used_base,
        "buckets": buckets,
        "bucket_reset_times": bucket_reset_times,
        "models": parsed_models,
    }
