const DEFAULT_WORKBENCH_URL = "http://localhost:8000";
const STORAGE_KEYS = {
  workbenchUrl: "ag_workbench_url",
  latestCookie: "ag_latest_cookie",
  latestAuthuser: "ag_latest_authuser",
  observedRequestCookie: "ag_observed_request_cookie",
  observedRequestAuthuser: "ag_observed_request_authuser",
  lastCaptureAt: "ag_last_capture_at",
  lastSyncAt: "ag_last_sync_at",
  lastSyncStatus: "ag_last_sync_status",
  lastSyncError: "ag_last_sync_error"
};

let syncTimer = null;

function getDefaultWorkbenchUrl() {
  return DEFAULT_WORKBENCH_URL;
}

function extractAuthuserFromUrl(urlStr) {
  if (!urlStr) return null;
  const m = String(urlStr).match(/\/u\/(\d+)\//);
  return m ? Number(m[1]) : null;
}

async function getWorkbenchUrl() {
  const data = await chrome.storage.local.get(STORAGE_KEYS.workbenchUrl);
  const raw = (data[STORAGE_KEYS.workbenchUrl] || getDefaultWorkbenchUrl()).trim();
  return raw.replace(/\/+$/, "") || getDefaultWorkbenchUrl();
}

async function setWorkbenchUrl(urlStr) {
  const clean = (urlStr || getDefaultWorkbenchUrl()).trim().replace(/\/+$/, "") || getDefaultWorkbenchUrl();
  await chrome.storage.local.set({ [STORAGE_KEYS.workbenchUrl]: clean });
  return clean;
}

function parseCookieHeaderMap(headerVal) {
  const map = new Map();
  if (!headerVal || typeof headerVal !== "string") return map;
  for (const part of headerVal.split(";")) {
    const idx = part.indexOf("=");
    if (idx <= 0) continue;
    const k = part.slice(0, idx).trim();
    const v = part.slice(idx + 1).trim();
    if (k) map.set(k, v);
  }
  return map;
}

async function collectCookies() {
  const [usageCookies, geminiCookies, googleCookies, store] = await Promise.all([
    chrome.cookies.getAll({ url: "https://gemini.google.com/usage" }),
    chrome.cookies.getAll({ url: "https://gemini.google.com/" }),
    chrome.cookies.getAll({ domain: "google.com" }),
    chrome.storage.local.get([
      STORAGE_KEYS.observedRequestCookie,
      STORAGE_KEYS.observedRequestAuthuser
    ])
  ]);

  const merged = new Map();
  for (const c of [...googleCookies, ...geminiCookies, ...usageCookies]) {
    if (c && c.name && typeof c.value === "string") {
      merged.set(c.name, c.value);
    }
  }

  const observedHeader = store[STORAGE_KEYS.observedRequestCookie] || "";
  const observedMap = parseCookieHeaderMap(observedHeader);
  for (const [k, v] of observedMap.entries()) {
    if (v) merged.set(k, v);
  }

  const cookieStr = Array.from(merged.entries())
    .map(([k, v]) => `${k}=${v}`)
    .join("; ");

  let authuser = 0;
  let foundTabAuthuser = false;
  try {
    const tabs = await chrome.tabs.query({ url: "https://gemini.google.com/*" });
    for (const tab of tabs) {
      const idx = extractAuthuserFromUrl(tab.url || "");
      if (idx !== null) {
        authuser = idx;
        foundTabAuthuser = true;
        if (tab.active) break;
      }
    }
  } catch (_) {}

  if (!foundTabAuthuser && typeof store[STORAGE_KEYS.observedRequestAuthuser] === "number") {
    authuser = store[STORAGE_KEYS.observedRequestAuthuser];
  }

  const capturedAt = Math.floor(Date.now() / 1000);
  await chrome.storage.local.set({
    [STORAGE_KEYS.latestCookie]: cookieStr,
    [STORAGE_KEYS.latestAuthuser]: authuser,
    [STORAGE_KEYS.lastCaptureAt]: capturedAt
  });

  return {
    cookie: cookieStr,
    authuser,
    captured_at: capturedAt,
    count: merged.size
  };
}

async function pushCookieToWorkbench(payload = null, workbenchUrlOverride = null) {
  const baseUrl = workbenchUrlOverride
    ? await setWorkbenchUrl(workbenchUrlOverride)
    : await getWorkbenchUrl();
  const snap = payload && payload.cookie ? payload : await collectCookies();

  if (!snap.cookie) {
    const errMsg = "No session cookie captured";
    await chrome.storage.local.set({
      [STORAGE_KEYS.lastSyncStatus]: "error",
      [STORAGE_KEYS.lastSyncError]: errMsg
    });
    return { ok: false, error: errMsg, captured: snap };
  }

  try {
    const resp = await fetch(`${baseUrl}/api/extension/cookie`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        web_cookie: snap.cookie,
        web_authuser: snap.authuser,
        captured_at: snap.captured_at,
        extension_id: chrome.runtime.id
      })
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok || data.ok === false) {
      const errMsg = data.detail || data.error || `HTTP ${resp.status}`;
      await chrome.storage.local.set({
        [STORAGE_KEYS.lastSyncStatus]: "error",
        [STORAGE_KEYS.lastSyncError]: errMsg
      });
      return { ok: false, error: errMsg, captured: snap };
    }

    const syncedAt = Math.floor(Date.now() / 1000);
    await chrome.storage.local.set({
      [STORAGE_KEYS.lastSyncAt]: syncedAt,
      [STORAGE_KEYS.lastSyncStatus]: "ok",
      [STORAGE_KEYS.lastSyncError]: ""
    });
    return {
      ok: true,
      synced_at: syncedAt,
      matched_count: data.matched_count || 0,
      captured: snap
    };
  } catch (err) {
    const errMsg = err && err.message ? err.message : String(err);
    await chrome.storage.local.set({
      [STORAGE_KEYS.lastSyncStatus]: "error",
      [STORAGE_KEYS.lastSyncError]: errMsg
    });
    return { ok: false, error: errMsg, captured: snap };
  }
}

function scheduleCookieSync(delayMs = 1500) {
  if (syncTimer) clearTimeout(syncTimer);
  syncTimer = setTimeout(async () => {
    syncTimer = null;
    const snap = await collectCookies();
    await pushCookieToWorkbench(snap);
  }, delayMs);
}

chrome.cookies.onChanged.addListener((changeInfo) => {
  const domain = ((changeInfo.cookie && changeInfo.cookie.domain) || "").toLowerCase();
  if (domain.endsWith("google.com")) {
    scheduleCookieSync(1500);
  }
});

chrome.tabs.onUpdated.addListener((_tabId, changeInfo, tab) => {
  const nextUrl = changeInfo.url || (tab && tab.url) || "";
  if (nextUrl.includes("gemini.google.com")) {
    const idx = extractAuthuserFromUrl(nextUrl);
    if (idx !== null) {
      chrome.storage.local.set({ [STORAGE_KEYS.latestAuthuser]: idx });
      scheduleCookieSync(800);
    } else if (changeInfo.status === "complete") {
      scheduleCookieSync(1200);
    }
  }
});

if (chrome.webRequest && chrome.webRequest.onBeforeSendHeaders) {
  chrome.webRequest.onBeforeSendHeaders.addListener(
    (details) => {
      if (!details || !details.url || !details.requestHeaders) return;
      const cookieHdr = details.requestHeaders.find(
        (h) => h && h.name && h.name.toLowerCase() === "cookie" && typeof h.value === "string" && h.value.trim()
      );
      if (!cookieHdr) return;
      const idx = extractAuthuserFromUrl(details.url);
      const updates = {
        [STORAGE_KEYS.observedRequestCookie]: cookieHdr.value.trim()
      };
      if (idx !== null) {
        updates[STORAGE_KEYS.observedRequestAuthuser] = idx;
      }
      chrome.storage.local.set(updates);
      if (details.url.includes("/usage")) {
        scheduleCookieSync(600);
      }
    },
    { urls: ["https://gemini.google.com/*"] },
    ["requestHeaders", "extraHeaders"]
  );
}

chrome.runtime.onMessageExternal.addListener((message, _sender, sendResponse) => {
  (async () => {
    const action = message && message.type;
    if (action === "PING") {
      const store = await chrome.storage.local.get(null);
      sendResponse({
        ok: true,
        extension_id: chrome.runtime.id,
        version: chrome.runtime.getManifest().version,
        workbench_url: await getWorkbenchUrl(),
        has_cookie: Boolean(store[STORAGE_KEYS.latestCookie]),
        cookie_length: (store[STORAGE_KEYS.latestCookie] || "").length,
        authuser: store[STORAGE_KEYS.latestAuthuser] ?? 0,
        last_capture_at: store[STORAGE_KEYS.lastCaptureAt] || null,
        last_sync_at: store[STORAGE_KEYS.lastSyncAt] || null,
        last_sync_status: store[STORAGE_KEYS.lastSyncStatus] || "idle",
        last_sync_error: store[STORAGE_KEYS.lastSyncError] || ""
      });
      return;
    }

    if (action === "CAPTURE_AND_SYNC") {
      const urlOverride = message.workbench_url || null;
      const snap = await collectCookies();
      const syncRes = await pushCookieToWorkbench(snap, urlOverride);
      sendResponse({
        ok: true,
        extension_id: chrome.runtime.id,
        captured: snap,
        sync: syncRes
      });
      return;
    }

    if (action === "GET_LATEST_COOKIE") {
      if (message.workbench_url) {
        await setWorkbenchUrl(message.workbench_url);
      }
      const snap = await collectCookies();
      const store = await chrome.storage.local.get(null);
      sendResponse({
        ok: true,
        extension_id: chrome.runtime.id,
        cookie: snap.cookie,
        authuser: snap.authuser,
        captured_at: snap.captured_at,
        last_sync_at: store[STORAGE_KEYS.lastSyncAt] || null,
        last_sync_status: store[STORAGE_KEYS.lastSyncStatus] || "idle",
        last_sync_error: store[STORAGE_KEYS.lastSyncError] || ""
      });
      return;
    }

    sendResponse({ ok: false, error: `Unknown action: ${String(action)}` });
  })().catch((err) => {
    sendResponse({ ok: false, error: err && err.message ? err.message : String(err) });
  });
  return true;
});

chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
  (async () => {
    const action = message && message.type;
    if (action === "PING") {
      const store = await chrome.storage.local.get(null);
      sendResponse({
        ok: true,
        extension_id: chrome.runtime.id,
        version: chrome.runtime.getManifest().version,
        workbench_url: await getWorkbenchUrl(),
        has_cookie: Boolean(store[STORAGE_KEYS.latestCookie]),
        cookie_length: (store[STORAGE_KEYS.latestCookie] || "").length,
        authuser: store[STORAGE_KEYS.latestAuthuser] ?? 0,
        last_capture_at: store[STORAGE_KEYS.lastCaptureAt] || null,
        last_sync_at: store[STORAGE_KEYS.lastSyncAt] || null,
        last_sync_status: store[STORAGE_KEYS.lastSyncStatus] || "idle",
        last_sync_error: store[STORAGE_KEYS.lastSyncError] || ""
      });
      return;
    }

    if (action === "CAPTURE_AND_SYNC") {
      const urlOverride = message.workbench_url || null;
      const snap = await collectCookies();
      const syncRes = await pushCookieToWorkbench(snap, urlOverride);
      sendResponse({
        ok: true,
        extension_id: chrome.runtime.id,
        captured: snap,
        sync: syncRes
      });
      return;
    }

    if (action === "GET_LATEST_COOKIE") {
      if (message.workbench_url) {
        await setWorkbenchUrl(message.workbench_url);
      }
      const snap = await collectCookies();
      const store = await chrome.storage.local.get(null);
      sendResponse({
        ok: true,
        extension_id: chrome.runtime.id,
        cookie: snap.cookie,
        authuser: snap.authuser,
        captured_at: snap.captured_at,
        last_sync_at: store[STORAGE_KEYS.lastSyncAt] || null,
        last_sync_status: store[STORAGE_KEYS.lastSyncStatus] || "idle",
        last_sync_error: store[STORAGE_KEYS.lastSyncError] || ""
      });
      return;
    }

    sendResponse({ ok: false, error: `Unknown action: ${String(action)}` });
  })().catch((err) => {
    sendResponse({ ok: false, error: err && err.message ? err.message : String(err) });
  });
  return true;
});

chrome.runtime.onInstalled.addListener(() => {
  scheduleCookieSync(1000);
});
