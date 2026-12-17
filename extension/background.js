const HOST_NAME = "com.agx.cookie_sync";
const PERIODIC_ALARM = "agx-periodic-sync";
const DEBOUNCE_ALARM = "agx-cookie-debounce";
const SKIP_WINDOW_MS = 25 * 60 * 1000;

const ALLOWED_COOKIE_NAMES = new Set([
  "__Secure-1PSID",
  "__Secure-3PSID",
  "__Secure-1PSIDTS",
  "__Secure-3PSIDTS",
  "__Secure-1PSIDRTS",
  "__Secure-3PSIDRTS",
  "__Secure-1PSIDCC",
  "__Secure-3PSIDCC",
  "__Secure-1PAPISID",
  "__Secure-3PAPISID",
  "SAPISID",
  "APISID",
  "SSID",
  "HSID",
  "SID",
  "SIDCC",
  "OSID",
  "__Secure-OSID",
  "NID",
  "AEC",
  "SEARCH_SAMESITE",
  "COMPASS",
  "OTZ",
  "OGP",
  "OGPC",
  "__Secure-ENID",
  "GOOGLE_ABUSE_EXEMPTION",
]);

const WATCHED_COOKIES = new Set([
  "__Secure-1PSID",
  "__Secure-1PSIDTS",
  "__Secure-1PSIDCC",
  "__Secure-1PSIDRTS",
  "__Secure-3PSID",
  "__Secure-3PSIDTS",
  "__Secure-3PSIDCC",
  "__Secure-3PSIDRTS",
  "SAPISID",
  "SID",
  "SIDCC",
  "OSID",
  "__Secure-OSID",
]);

let syncInFlight = null;
let suppressCookieEventsUntil = 0;

function hasRequiredCookies(ck) {
  if (!ck || !Array.isArray(ck.names)) return false;
  const set = new Set(ck.names);
  const hasOsid = set.has("OSID") || set.has("__Secure-OSID");
  return (
    set.has("__Secure-1PSID") &&
    set.has("__Secure-1PSIDTS") &&
    set.has("SAPISID") &&
    set.has("SID") &&
    hasOsid
  );
}

function isWarmupBlocked(warmup) {
  return Boolean(warmup && (warmup.status === 429 || warmup.finalHost === "www.google.com"));
}

const RATE_LIMIT_MSG =
  "Google paused automatic syncing to verify you're human. Open Gemini in a tab once, finish the check if prompted, then click Sync.";
const NOT_SIGNED_IN_MSG =
  "You're not signed into Google in this browser. Sign in to Google, then try again.";

function normalizeHostError(errMsg) {
  const raw = String(errMsg || "").trim();
  const low = raw.toLowerCase();
  if (
    low.includes("native host has exited") ||
    low.includes("native messaging host not found") ||
    low.includes("wsl.exe") ||
    /\bwsl\b/.test(low) ||
    low.includes("invalid native host response")
  ) {
    return {
      friendly: "Couldn't reach the local sync helper on your PC. Make sure WSL is running, then try Sync again.",
      raw,
    };
  }
  return { friendly: raw || "Sync didn't finish. Please click Sync to try again.", raw };
}

async function warmUpGeminiSession(slot = "0") {
  suppressCookieEventsUntil = Date.now() + 15000;
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), 10000);
  try {
    const resp = await fetch(`https://gemini.google.com/u/${slot}/agent`, {
      method: "GET",
      credentials: "include",
      redirect: "follow",
      cache: "no-store",
      signal: ctrl.signal,
    });
    let finalHost = "";
    try {
      finalHost = new URL(resp.url).host;
    } catch {
      finalHost = "";
    }
    return { ok: resp.ok, status: resp.status, finalHost };
  } catch (err) {
    return { ok: false, error: err && err.message ? err.message : String(err) };
  } finally {
    clearTimeout(timer);
  }
}

async function safeGetCookies(details) {
  try {
    return await chrome.cookies.getAll(details);
  } catch {
    return [];
  }
}

function cookieRank(c) {
  const isGemini = c.domain && c.domain.includes("gemini.google.com") ? 2 : 0;
  const unpartitioned = c.partitionKey ? 0 : 1;
  return isGemini + unpartitioned;
}

const ALLOWED_COOKIE_HOSTS = new Set([
  ".google.com",
  "google.com",
  "gemini.google.com",
  ".gemini.google.com",
]);

async function readGoogleCookies() {
  const batches = await Promise.all([
    safeGetCookies({ url: "https://gemini.google.com" }),
    safeGetCookies({ domain: "google.com" }),
    safeGetCookies({ url: "https://gemini.google.com", partitionKey: {} }),
  ]);

  const byName = new Map();
  for (const list of batches) {
    for (const c of list) {
      const host = (c.domain || "").toLowerCase();
      if (!c.name || !c.value || !ALLOWED_COOKIE_NAMES.has(c.name) || !ALLOWED_COOKIE_HOSTS.has(host)) continue;
      const prev = byName.get(c.name);
      if (!prev || cookieRank(c) > cookieRank(prev)) {
        byName.set(c.name, c);
      }
    }
  }

  const names = Array.from(byName.keys()).sort();
  const pairs = names.map((name) => `${name}=${byName.get(name).value}`);
  const header = pairs.join("; ");
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(header));
  const hash = Array.from(new Uint8Array(digest))
    .map((b) => b.toString(16).padStart(2, "0"))
    .join("");
  return { header, hash, count: pairs.length, names };
}

async function sendNative(message) {
  try {
    const resp = await chrome.runtime.sendNativeMessage(HOST_NAME, message);
    if (!resp || typeof resp !== "object") {
      const norm = normalizeHostError("Invalid native host response.");
      return { ok: false, error: norm.friendly, raw_error: norm.raw };
    }
    if (!resp.ok && resp.error) {
      const norm = normalizeHostError(resp.error);
      return {
        ...resp,
        error: norm.friendly,
        raw_error: norm.raw !== norm.friendly ? norm.raw : resp.raw_error || "",
      };
    }
    return resp;
  } catch (err) {
    const norm = normalizeHostError(err && err.message ? err.message : String(err));
    return { ok: false, error: norm.friendly, raw_error: norm.raw };
  }
}

async function updateBadge(pool) {
  if (!pool) {
    await chrome.action.setBadgeText({ text: "!" });
    await chrome.action.setBadgeBackgroundColor({ color: "#d93025" });
    return;
  }
  const ready = Number(pool.ready_accounts || 0);
  const total = Number(pool.total_accounts || 0);
  if (ready > 0) {
    await chrome.action.setBadgeText({ text: String(ready) });
    await chrome.action.setBadgeBackgroundColor({ color: "#1e8e3e" });
  } else if (total === 0) {
    await chrome.action.setBadgeText({ text: "0" });
    await chrome.action.setBadgeBackgroundColor({ color: "#f9ab00" });
  } else {
    await chrome.action.setBadgeText({ text: "!" });
    await chrome.action.setBadgeBackgroundColor({ color: "#d93025" });
  }
}

async function saveMeta(patch) {
  await chrome.storage.local.set(patch);
}

async function runRefresh({ force = false, reason = "auto" } = {}) {
  if (syncInFlight) return syncInFlight;
  syncInFlight = (async () => {
    const stored = await chrome.storage.local.get([
      "lastSyncedHash",
      "lastSyncOk",
      "lastSyncAt",
      "lastReadyCount",
      "lastPool",
    ]);

    const age = Date.now() - Number(stored.lastSyncAt || 0);
    let ck = await readGoogleCookies();
    let warmup = null;

    if (!hasRequiredCookies(ck)) {
      const accounts = (stored.lastPool && stored.lastPool.accounts) || [];
      const activeAcc = accounts.find((a) => a.active) || accounts[0];
      const slot = activeAcc && activeAcc.authuser ? String(activeAcc.authuser) : "0";
      warmup = await warmUpGeminiSession(slot);
      if (isWarmupBlocked(warmup)) {
        const res = { ok: false, error: RATE_LIMIT_MSG };
        await saveMeta({
          lastSyncAt: Date.now(),
          lastSyncOk: false,
          lastReason: reason,
          lastError: res.error,
          lastRawError: "",
        });
        await updateBadge(null);
        return res;
      }
      ck = await readGoogleCookies();
    }

    if (!ck.header) {
      const res = { ok: false, error: NOT_SIGNED_IN_MSG };
      await saveMeta({
        lastSyncAt: Date.now(),
        lastSyncOk: false,
        lastReason: reason,
        lastError: res.error,
        lastRawError: "",
      });
      await updateBadge(null);
      return res;
    }

    if (
      !force &&
      stored.lastSyncOk &&
      Number(stored.lastReadyCount || 0) > 0 &&
      stored.lastSyncedHash === ck.hash &&
      age < SKIP_WINDOW_MS
    ) {
      return { ok: true, skipped: true, ...stored.lastPool };
    }

    const resp = await sendNative({ action: "refresh", cookies: ck.header, warmup });

    if (resp.ok) {
      const diagErr = resp.diagnostic || "";
      const rawErr = resp.raw_error || "";
      await saveMeta({
        lastSyncedHash: diagErr ? "" : ck.hash,
        lastSyncAt: Date.now(),
        lastSyncOk: !diagErr,
        lastReason: reason,
        lastRefreshed: resp.refreshed || [],
        lastError: diagErr,
        lastRawError: rawErr,
        lastReadyCount: Number(resp.ready_accounts || 0),
        lastPool: {
          total_accounts: resp.total_accounts,
          ready_accounts: resp.ready_accounts,
          active_account: resp.active_account,
          accounts: resp.accounts || [],
        },
      });
      await updateBadge(resp);
    } else {
      await saveMeta({
        lastSyncAt: Date.now(),
        lastSyncOk: false,
        lastReason: reason,
        lastError: resp.error || "Sync didn't finish. Please click Sync to try again.",
        lastRawError: resp.raw_error || "",
      });
      await updateBadge(null);
    }
    return resp;
  })();

  try {
    return await syncInFlight;
  } finally {
    syncInFlight = null;
  }
}

async function ensurePeriodicAlarm() {
  const existing = await chrome.alarms.get(PERIODIC_ALARM);
  if (!existing) {
    chrome.alarms.create(PERIODIC_ALARM, { periodInMinutes: 30 });
  }
}

chrome.cookies.onChanged.addListener((changeInfo) => {
  if (Date.now() < suppressCookieEventsUntil) return;
  const c = changeInfo && changeInfo.cookie;
  if (!c || !c.domain || !c.domain.endsWith("google.com")) return;
  if (!WATCHED_COOKIES.has(c.name)) return;
  chrome.alarms.create(DEBOUNCE_ALARM, { delayInMinutes: 5 / 60 });
});

chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name === DEBOUNCE_ALARM) {
    void runRefresh({ force: false, reason: "cookie_changed" });
  } else if (alarm.name === PERIODIC_ALARM) {
    void runRefresh({ force: false, reason: "alarm" });
  }
});

chrome.runtime.onInstalled.addListener(() => {
  void ensurePeriodicAlarm();
  void runRefresh({ force: true, reason: "installed" });
});

chrome.runtime.onStartup.addListener(() => {
  void ensurePeriodicAlarm();
  void runRefresh({ force: false, reason: "startup" });
});

async function handlePopupAction(msg) {
  const type = msg && msg.type;
  if (type === "get_state") {
    const [live, meta] = await Promise.all([
      sendNative({ action: "status" }),
      chrome.storage.local.get([
        "lastSyncAt",
        "lastSyncOk",
        "lastReason",
        "lastRefreshed",
        "lastError",
        "lastRawError",
        "lastPool",
      ]),
    ]);
    const pool = live.ok ? live : meta.lastPool || null;
    if (live.ok) {
      await saveMeta({
        lastReadyCount: Number(live.ready_accounts || 0),
        lastPool: {
          total_accounts: live.total_accounts,
          ready_accounts: live.ready_accounts,
          active_account: live.active_account,
          accounts: live.accounts || [],
        },
      });
      await updateBadge(live);
    }
    return {
      ok: Boolean(live.ok),
      error: live.ok ? "" : live.error || "Couldn't reach the local sync helper on your PC.",
      raw_error: live.ok ? "" : live.raw_error || "",
      pool,
      meta: {
        lastSyncAt: meta.lastSyncAt || 0,
        lastSyncOk: meta.lastSyncOk,
        lastReason: meta.lastReason || "",
        lastRefreshed: meta.lastRefreshed || [],
        lastError: meta.lastError || "",
        lastRawError: meta.lastRawError || "",
      },
    };
  }

  if (type === "sync_now") {
    return await runRefresh({ force: true, reason: "manual" });
  }

  if (type === "discover") {
    let ck = await readGoogleCookies();
    let warmup = null;
    if (!hasRequiredCookies(ck)) {
      warmup = await warmUpGeminiSession("0");
      if (isWarmupBlocked(warmup)) {
        return { ok: false, error: RATE_LIMIT_MSG };
      }
      ck = await readGoogleCookies();
    }
    if (!ck.header) return { ok: false, error: NOT_SIGNED_IN_MSG };
    const resp = await sendNative({ action: "discover", cookies: ck.header, max_slots: 10, warmup });
    if (resp.ok) {
      const diagErr = resp.diagnostic || "";
      const rawErr = resp.raw_error || "";
      await saveMeta({
        lastSyncedHash: diagErr ? "" : ck.hash,
        lastSyncAt: Date.now(),
        lastSyncOk: !diagErr,
        lastReason: "discover",
        lastRefreshed: resp.refreshed || [],
        lastError: diagErr,
        lastRawError: rawErr,
        lastReadyCount: Number(resp.ready_accounts || 0),
        lastPool: {
          total_accounts: resp.total_accounts,
          ready_accounts: resp.ready_accounts,
          active_account: resp.active_account,
          accounts: resp.accounts || [],
        },
      });
      await updateBadge(resp);
    }
    return resp;
  }

  if (type === "enroll") {
    let ck = await readGoogleCookies();
    let warmup = null;
    if (!hasRequiredCookies(ck)) {
      warmup = await warmUpGeminiSession(String(msg.authuser || "0"));
      if (isWarmupBlocked(warmup)) {
        return { ok: false, error: RATE_LIMIT_MSG };
      }
      ck = await readGoogleCookies();
    }
    if (!ck.header) return { ok: false, error: NOT_SIGNED_IN_MSG };
    const resp = await sendNative({
      action: "enroll",
      cookies: ck.header,
      authuser: msg.authuser,
      label: msg.label || "",
      warmup,
    });
    if (resp.ok && resp.pool) {
      await saveMeta({
        lastSyncAt: Date.now(),
        lastSyncOk: true,
        lastReason: "enroll",
        lastError: "",
        lastRawError: "",
        lastReadyCount: Number(resp.pool.ready_accounts || 0),
        lastPool: resp.pool,
      });
      await updateBadge(resp.pool);
    }
    return resp;
  }

  if (type === "switch" || type === "remove") {
    const resp = await sendNative({
      action: type,
      account_id: msg.account_id,
      reset_cooldown: Boolean(msg.reset_cooldown),
    });
    if (resp.ok && resp.pool) {
      await saveMeta({
        lastReadyCount: Number(resp.pool.ready_accounts || 0),
        lastPool: resp.pool,
      });
      await updateBadge(resp.pool);
    }
    return resp;
  }

  return { ok: false, error: "Unknown popup action." };
}

chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  handlePopupAction(msg)
    .then(sendResponse)
    .catch((err) => sendResponse({ ok: false, error: err && err.message ? err.message : String(err) }));
  return true;
});
