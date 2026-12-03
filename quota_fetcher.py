import json
import re
from typing import Any, Dict, List, Optional, Tuple
from i18n import tr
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


class CookieInvalidError(RuntimeError):
    """Raised when a Gemini Web cookie is clearly invalid, expired, or redirected to sign-in."""


GEMINI_WEB_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/145.0.0.0 Safari/537.36"
)

ROTATE_COOKIES_URL = "https://accounts.google.com/RotateCookies"
ROTATE_COOKIES_BODY = '[000,"-0000000000000000000"]'
COOKIE_ROTATE_INTERVAL_SECONDS = 10 * 60

GEMINI_WEB_POOL_MAP = {
    "GXU_FIVE_HOURLY": ("gemini-web:5h", "Gemini-web 5h"),
    "GXU_WEEKLY": ("gemini-web:weekly", "Gemini-web Weekly"),
}


def parse_gemini_web_usage_html(html: str) -> Dict[str, Any]:
    """Parse Relay SSR preloaded getUsageInfo from gemini.google.com/u/{n}/usage HTML."""
    scripts = re.findall(
        r'<script[^>]*data-bg3-relay-preload[^>]*>(.*?)</script>',
        html or "",
        flags=re.S,
    )
    chunks: List[str] = []
    for raw in scripts:
        try:
            payload = json.loads(raw)
        except Exception:
            continue
        if not isinstance(payload, dict):
            continue
        for ev in payload.get("events") or []:
            if not isinstance(ev, dict):
                continue
            if ev.get("id") == "usage:0" and ev.get("kind") == "chunk":
                chunks.append(str(ev.get("chunk") or ""))

    if not chunks:
        raise CookieInvalidError("未解析到 usage:0 数据，Cookie 可能已失效或 authuser 不匹配")

    try:
        stream_items = json.loads("".join(chunks))
    except Exception as exc:
        raise CookieInvalidError(f"解析 usage:0 JSON 失败: {exc}") from exc

    usage_info: Optional[Dict[str, Any]] = None
    if isinstance(stream_items, list):
        for item in stream_items:
            if not isinstance(item, dict):
                continue
            info = (
                (item.get("data") or {})
                .get("viewer", {})
                .get("rpcs", {})
                .get("getUsageInfo")
            )
            if isinstance(info, dict):
                usage_info = info
                break

    if not usage_info:
        raise CookieInvalidError("响应中缺少 getUsageInfo 字段，Cookie 可能已失效")

    buckets: Dict[str, Optional[int]] = {
        "gemini-web:5h": None,
        "gemini-web:weekly": None,
    }
    bucket_reset_times: Dict[str, str] = {
        "gemini-web:5h": "",
        "gemini-web:weekly": "",
    }
    parsed_models: List[Dict[str, Any]] = []

    for pool in usage_info.get("pools") or []:
        if not isinstance(pool, dict):
            continue
        pool_type = pool.get("poolType")
        if pool_type not in GEMINI_WEB_POOL_MAP:
            continue
        key, display_name = GEMINI_WEB_POOL_MAP[pool_type]
        pct_used_raw = pool.get("percentageUsed")
        if pct_used_raw is None:
            continue
        remaining_pct = max(0, min(100, int(round((1.0 - float(pct_used_raw)) * 100))))
        gxu = pool.get("gxu") if isinstance(pool.get("gxu"), dict) else {}
        reset_time = str(gxu.get("windowRefreshesAt") or "")
        buckets[key] = remaining_pct
        bucket_reset_times[key] = reset_time
        parsed_models.append(
            {
                "name": key,
                "display_name": display_name,
                "percentage": remaining_pct,
                "reset_time": reset_time,
            }
        )

    if buckets.get("gemini-web:weekly") == 0:
        buckets["gemini-web:5h"] = 0
        bucket_reset_times["gemini-web:5h"] = bucket_reset_times.get("gemini-web:weekly") or ""

    return {
        "subscription_tier": str(usage_info.get("subscriptionTier") or ""),
        "use_overage_ai_credits": bool(usage_info.get("useOverageAiCredits", False)),
        "buckets": buckets,
        "bucket_reset_times": bucket_reset_times,
        "models": parsed_models,
    }


def normalize_web_cookie_input(
    raw_text: str, default_authuser: Optional[int] = None
) -> Tuple[str, Optional[int]]:
    """Normalize pasted Cookie / 'Cookie: ...' header / 'Copy as cURL' command.

    Returns (clean_cookie_str, detected_authuser_or_default).
    """
    text = (raw_text or "").strip()
    detected_authuser = default_authuser
    if not text:
        return "", detected_authuser

    # Detect /u/<N>/ in cURL or pasted URL
    u_match = re.search(r"/u/(\d+)/", text)
    if u_match:
        detected_authuser = int(u_match.group(1))

    # Extract cookie from Copy as cURL (-b '...' / --cookie '...' / -H 'cookie: ...')
    if re.match(r"^\s*curl(?:\.exe)?\s+", text, flags=re.I):
        # Unescape PowerShell/cmd line continuations
        flat = re.sub(r"[\^`\\]\s*\r?\n\s*", " ", text)
        extracted = None
        for pat in (
            r"(?:-b|--cookie)\s+['\"]([^'\"]+)['\"]",
            r"(?:-H|--header)\s+['\"]cookie\s*:\s*([^'\"]+)['\"]",
        ):
            m = re.search(pat, flat, flags=re.I)
            if m:
                extracted = m.group(1).strip()
                break
        if extracted is not None:
            text = extracted

    # Strip surrounding quotes (e.g. copied from console document.cookie -> '...')
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        text = text[1:-1].strip()

    # Strip leading "Cookie:" header label if pasted directly from DevTools
    text = re.sub(r"^cookie\s*:\s*", "", text, flags=re.I).strip()

    # Collapse accidental newlines inside cookie string and deduplicate keys
    text = re.sub(r"\s*[\r\n]+\s*", "; ", text).strip("; ").strip()
    if text:
        jar = _parse_cookie_dict(text)
        if jar:
            text = "; ".join(f"{k}={v}" for k, v in jar.items())
    return text, detected_authuser


SHARED_SESSION_COOKIE_KEYS = (
    "__Secure-1PSIDTS",
    "__Secure-3PSIDTS",
    "__Secure-1PSIDCC",
    "__Secure-3PSIDCC",
    "SIDCC",
    "NID",
    "OSID",
    "__Secure-OSID",
)


def _get_session_fingerprint(jar: Dict[str, str]) -> str:
    return (
        jar.get("__Secure-1PSID")
        or jar.get("__Secure-3PSID")
        or ""
    ).strip()


def get_web_cookie_session_fingerprint(cookie_str: str) -> str:
    return _get_session_fingerprint(_parse_cookie_dict(cookie_str))


def sync_shared_session_cookies(
    accounts: List[Dict[str, Any]],
    source_acc: Dict[str, Any],
    updated_cookie: str,
    reset_invalid: bool = False,
    rotated_at: Optional[int] = None,
) -> int:
    """Propagate rotated session cookies to other accounts sharing the same __Secure-1PSID."""
    src_jar = _parse_cookie_dict(updated_cookie)
    src_fp = _get_session_fingerprint(src_jar)
    if not src_fp:
        return 0

    src_id = source_acc.get("id")
    synced = 0
    for other in accounts:
        if other is source_acc or (src_id and other.get("id") == src_id):
            continue
        other_raw = (other.get("web_cookie") or "").strip()
        if not other_raw:
            continue
        other_jar = _parse_cookie_dict(other_raw)
        if _get_session_fingerprint(other_jar) != src_fp:
            continue

        changed = False
        for key in SHARED_SESSION_COOKIE_KEYS:
            val = src_jar.get(key)
            if val and other_jar.get(key) != val:
                other_jar[key] = val
                changed = True

        if changed:
            other["web_cookie"] = "; ".join(f"{k}={v}" for k, v in other_jar.items())
            synced += 1
        if rotated_at is not None:
            other["web_cookie_rotated_at"] = int(rotated_at)
        if reset_invalid and (changed or other.get("web_cookie_status") == "invalid"):
            other["web_cookie_status"] = "valid"
            other["web_cookie_error"] = None
            other["web_cookie_invalid_at"] = None
            other["web_fail_streak"] = 0
            other["web_invalid_notified"] = False
            if not changed:
                synced += 1
    return synced


def _parse_cookie_dict(cookie_str: str) -> Dict[str, str]:
    result: Dict[str, str] = {}
    for part in (cookie_str or "").split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        k, _, v = part.partition("=")
        k = k.strip()
        if k:
            result[k] = v.strip()
    return result


def _merge_set_cookies(cookie_str: str, set_cookie_headers: List[str]) -> str:
    if not set_cookie_headers:
        return cookie_str
    jar = _parse_cookie_dict(cookie_str)
    changed = False
    for header in set_cookie_headers:
        parts = [p.strip() for p in (header or "").split(";") if p.strip()]
        if not parts or "=" not in parts[0]:
            continue
        # Skip deletion directives (Max-Age=0)
        if any(p.lower() == "max-age=0" for p in parts[1:]):
            continue
        k, _, v = parts[0].partition("=")
        k = k.strip()
        v = v.strip()
        if not k or not v:
            continue
        if k in jar or k.startswith("__Secure-1PSID") or k.startswith("__Secure-3PSID") or k in ("SIDCC", "NID", "OSID", "__Secure-OSID"):
            if jar.get(k) != v:
                jar[k] = v
                changed = True
    if not changed:
        return cookie_str
    return "; ".join(f"{k}={v}" for k, v in jar.items())


async def rotate_google_cookies(
    cookie: str,
    client: Optional[Any] = None,
) -> Tuple[str, bool]:
    """Call accounts.google.com/RotateCookies to refresh __Secure-1PSIDTS / SIDCC.

    Returns (merged_cookie, changed). Never raises on network or HTTP failures.
    """
    clean_cookie, _ = normalize_web_cookie_input(cookie)
    if not clean_cookie:
        return "", False

    headers = {
        "User-Agent": GEMINI_WEB_UA,
        "Content-Type": "application/json",
        "Origin": "https://accounts.google.com",
        "Referer": "https://accounts.google.com/",
        "Cookie": clean_cookie,
    }

    async def _do_post(http_client: Any) -> Tuple[str, bool]:
        try:
            resp = await http_client.post(
                ROTATE_COOKIES_URL,
                headers=headers,
                content=ROTATE_COOKIES_BODY,
                follow_redirects=False,
            )
        except Exception:
            return clean_cookie, False

        if resp.status_code != 200:
            return clean_cookie, False

        set_cookies: List[str] = []
        for r in list(getattr(resp, "history", []) or []) + [resp]:
            set_cookies.extend(r.headers.get_list("set-cookie"))
        merged = _merge_set_cookies(clean_cookie, set_cookies)
        return merged, (merged != clean_cookie)

    if client is not None:
        return await _do_post(client)

    async with create_async_client(timeout=15.0) as owned_client:
        return await _do_post(owned_client)


def _check_httponly_cookies(cookie_str: str) -> None:
    jar = _parse_cookie_dict(cookie_str)
    if not jar:
        raise CookieInvalidError(tr("Cookie 格式无效", "Invalid Cookie format"))
    has_secure_psid = any(
        k in jar for k in ("__Secure-1PSID", "__Secure-3PSID", "__Secure-1PSIDTS", "__Secure-3PSIDTS")
    )
    if not has_secure_psid:
        raise CookieInvalidError(
            tr(
                "缺少 HttpOnly 登录态 Cookie（如 __Secure-1PSID），不能直接用控制台 document.cookie；"
                "请按 F12 → Network → 点击任意 gemini.google.com 请求 → 复制请求头中的 Cookie（或直接右键 Copy as cURL 粘贴）",
                "Missing HttpOnly auth cookies (e.g. __Secure-1PSID). Console document.cookie cannot read HttpOnly cookies; "
                "please open DevTools -> Network -> click a gemini.google.com request -> copy the Request Header 'Cookie' (or paste Copy as cURL).",
            )
        )


async def _fetch_gemini_web_single(
    client: Any, clean_cookie: str, authuser: int
) -> Tuple[Optional[Dict[str, Any]], str, str, List[str], int, str]:
    idx = max(0, int(authuser or 0))
    url = f"https://gemini.google.com/u/{idx}/usage?pageId=none"
    headers = {
        "User-Agent": GEMINI_WEB_UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Referer": "https://gemini.google.com/",
        "Cookie": clean_cookie,
    }
    try:
        resp = await client.get(url, headers=headers, follow_redirects=True)
    except Exception as exc:
        msg = str(exc).strip()
        err_desc = f"{type(exc).__name__}: {msg}" if msg else type(exc).__name__
        raise RuntimeError(f"gemini-web/usage: {err_desc}") from exc

    final_url = str(resp.url)
    set_cookies: List[str] = []
    for r in list(resp.history) + [resp]:
        set_cookies.extend(r.headers.get_list("set-cookie"))

    if resp.status_code in (401, 403) or "accounts.google.com" in final_url:
        raise CookieInvalidError(tr("Cookie 已失效或被重定向至登录页", "Cookie expired or redirected to sign-in"))
    if resp.status_code != 200:
        raise RuntimeError(f"HTTP {resp.status_code} (gemini.google.com/u/{idx}/usage)")

    html = resp.text
    try:
        parsed = parse_gemini_web_usage_html(html)
    except CookieInvalidError:
        parsed = None
    return parsed, html, final_url, set_cookies, resp.status_code, url


async def _probe_gemini_web_candidates(
    client: Any,
    clean_cookie: str,
    candidate_indices: List[int],
    start_idx: int,
    target_email: str,
) -> Optional[Dict[str, Any]]:
    fallback_result: Optional[Dict[str, Any]] = None
    for idx in candidate_indices:
        parsed, html, final_url, set_cookies, _, _ = await _fetch_gemini_web_single(
            client, clean_cookie, idx
        )
        if parsed is None:
            # If redirected to /usage without /u/N/, session is likely logged out; no need to probe further
            if f"/u/{idx}/" not in final_url and "/usage" in final_url and idx > 0:
                continue
            if idx == start_idx and f"/u/{idx}/" not in final_url and idx == 0:
                # Still try u/1 once in case u/0 is unauthenticated/default
                continue
            continue

        updated_cookie = _merge_set_cookies(clean_cookie, set_cookies)
        parsed["matched_authuser"] = idx
        parsed["updated_cookie"] = updated_cookie

        if not target_email:
            return parsed

        if target_email in (html or "").lower():
            return parsed

        if fallback_result is None:
            fallback_result = parsed

    return fallback_result


async def fetch_gemini_web_quota(
    cookie: str,
    authuser: Optional[int] = None,
    expected_email: Optional[str] = None,
    allow_rotate: bool = True,
) -> Dict[str, Any]:
    clean_cookie, detected_idx = normalize_web_cookie_input(cookie, default_authuser=authuser)
    if not clean_cookie:
        raise CookieInvalidError(tr("Cookie 为空", "Cookie is empty"))
    _check_httponly_cookies(clean_cookie)

    start_idx = max(0, int(detected_idx or 0))
    candidate_indices: List[int] = [start_idx]
    for i in range(5):
        if i not in candidate_indices:
            candidate_indices.append(i)

    target_email = (expected_email or "").strip().lower()

    async with create_async_client(timeout=20.0) as client:
        first_err: Optional[CookieInvalidError] = None
        try:
            res = await _probe_gemini_web_candidates(
                client, clean_cookie, candidate_indices, start_idx, target_email
            )
        except CookieInvalidError as exc:
            first_err = exc
            res = None

        if res is not None:
            res.setdefault("cookie_rotated", False)
            return res

        # Fallback: try RotateCookies once to refresh short-lived __Secure-1PSIDTS
        if allow_rotate:
            rotated_cookie, rotated = await rotate_google_cookies(clean_cookie, client=client)
            if rotated:
                retry_res = await _probe_gemini_web_candidates(
                    client, rotated_cookie, candidate_indices, start_idx, target_email
                )
                if retry_res is not None:
                    retry_res["cookie_rotated"] = True
                    return retry_res

        if first_err is not None:
            raise first_err

    raise CookieInvalidError(
        tr(
            "未解析到 usage:0 数据，Cookie 可能已失效或已退出登录，请从 DevTools Network 重新复制完整 Cookie",
            "Failed to parse usage:0 data; Cookie may have expired or signed out. Please re-copy full Cookie from DevTools Network.",
        )
    )
