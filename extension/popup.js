const els = {
  healthDot: document.getElementById("healthDot"),
  readyPill: document.getElementById("readyPill"),
  syncMeta: document.getElementById("syncMeta"),
  readyCount: document.getElementById("readyCount"),
  syncNowBtn: document.getElementById("syncNowBtn"),
  toast: document.getElementById("toast"),
  errorBanner: document.getElementById("errorBanner"),
  errorText: document.getElementById("errorText"),
  openGeminiBtn: document.getElementById("openGeminiBtn"),
  dismissErrorBtn: document.getElementById("dismissErrorBtn"),
  techDetails: document.getElementById("techDetails"),
  rawErrorCode: document.getElementById("rawErrorCode"),
  poolCount: document.getElementById("poolCount"),
  poolList: document.getElementById("poolList"),
  scanBtn: document.getElementById("scanBtn"),
  addAllBtn: document.getElementById("addAllBtn"),
  discoverList: document.getElementById("discoverList"),
};

let latestDiscovered = [];
let activeSlot = "0";
let busyCount = 0;
let toastTimer = null;

function formatRelative(ts) {
  if (!ts) return "Not synced yet";
  const sec = Math.max(0, Math.floor((Date.now() - ts) / 1000));
  if (sec < 10) return "Updated just now";
  if (sec < 60) return `Updated ${sec}s ago`;
  const min = Math.floor(sec / 60);
  if (min < 60) return `Updated ${min}m ago`;
  const hr = Math.floor(min / 60);
  return `Updated ${hr}h ago`;
}

function formatTier(tier) {
  const t = String(tier || "").toLowerCase();
  if (t === "pro") return "Pro";
  if (t === "ultra") return "Ultra";
  if (t === "free") return "Free";
  return "";
}

function showToast(msg) {
  if (!msg) return;
  els.toast.textContent = msg;
  els.toast.hidden = false;
  if (toastTimer) clearTimeout(toastTimer);
  toastTimer = setTimeout(() => {
    els.toast.hidden = true;
    els.toast.textContent = "";
  }, 2600);
}

function showError(msg, rawDetail = "") {
  if (!msg) {
    els.errorBanner.hidden = true;
    els.errorText.textContent = "";
    els.openGeminiBtn.hidden = true;
    els.techDetails.hidden = true;
    els.rawErrorCode.textContent = "";
    return;
  }
  els.errorText.textContent = msg;
  els.errorBanner.hidden = false;

  const low = msg.toLowerCase();
  els.openGeminiBtn.hidden = !(
    low.includes("gemini") ||
    low.includes("sign in") ||
    low.includes("signed in") ||
    low.includes("human")
  );

  if (rawDetail && rawDetail !== msg) {
    els.rawErrorCode.textContent = rawDetail;
    els.techDetails.hidden = false;
  } else {
    els.techDetails.hidden = true;
    els.rawErrorCode.textContent = "";
  }
}

function setButtonLoading(btn, loading, busyLabel, idleLabel) {
  btn.classList.toggle("is-loading", loading);
  const labelNode = btn.querySelector(".btn-label");
  if (labelNode) labelNode.textContent = loading ? busyLabel : idleLabel;
}

function setBusy(delta) {
  busyCount = Math.max(0, busyCount + delta);
  const busy = busyCount > 0;
  els.syncNowBtn.disabled = busy;
  els.scanBtn.disabled = busy;
  els.addAllBtn.disabled = busy;
}

async function sendBg(msg) {
  return await chrome.runtime.sendMessage(msg);
}

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
}

function initialForEmail(email) {
  const s = String(email || "").trim();
  const ch = s.charAt(0);
  return /[a-z0-9]/i.test(ch) ? ch.toUpperCase() : "G";
}

function buildQuotaBar(label, pctLeftRaw, resetsIn) {
  const pct = Math.max(0, Math.min(100, Number(pctLeftRaw ?? 100)));
  const item = el("div", "quota-item");
  const head = el("div", "quota-head");
  head.appendChild(el("span", "quota-label", label));

  const pctStr = Number.isInteger(pct) ? `${pct}%` : `${pct.toFixed(1)}%`;
  const valText = resetsIn ? `${pctStr} left · resets in ${resetsIn}` : `${pctStr} left`;
  head.appendChild(el("span", "quota-val", valText));

  const track = el("div", "quota-track");
  const fillClass = pct <= 10 ? "quota-fill low" : pct <= 25 ? "quota-fill warn" : "quota-fill";
  const fill = el("div", fillClass);
  fill.style.width = `${pct}%`;
  track.appendChild(fill);

  item.appendChild(head);
  item.appendChild(track);
  return item;
}

function renderStatusHeader(pool, meta) {
  const ready = Number(pool && pool.ready_accounts ? pool.ready_accounts : 0);
  const total = Number(pool && pool.total_accounts ? pool.total_accounts : 0);
  els.poolCount.textContent = String(total);

  if (!pool) {
    els.readyCount.textContent = "Offline";
    els.readyPill.className = "status-pill err";
    els.healthDot.className = "status-dot err";
    els.syncMeta.textContent = "Sync helper not responding";
    return;
  }

  if (total === 0) {
    els.readyCount.textContent = "0 ready";
    els.readyPill.className = "status-pill warn";
    els.healthDot.className = "status-dot warn";
  } else if (ready > 0) {
    els.readyCount.textContent = `${ready} ready`;
    els.readyPill.className = "status-pill ok";
    els.healthDot.className = "status-dot ok";
  } else {
    els.readyCount.textContent = "Needs sync";
    els.readyPill.className = "status-pill err";
    els.healthDot.className = "status-dot err";
  }

  const rel = formatRelative(meta && meta.lastSyncAt);
  els.syncMeta.textContent = `${rel} · Smart switch on`;
}

function renderPool(pool) {
  els.poolList.textContent = "";
  const accounts = (pool && Array.isArray(pool.accounts)) ? pool.accounts : [];
  if (accounts.length === 0) {
    els.poolList.appendChild(
      el("p", "empty-note", "No accounts connected yet. Click Find Accounts below to add one.")
    );
    return;
  }

  const currentActive = accounts.find((a) => a.active) || accounts[0];
  if (currentActive && currentActive.authuser !== undefined) {
    activeSlot = String(currentActive.authuser);
  }

  for (const acc of accounts) {
    const row = el("div", "row");
    const left = el("div", "row-left");
    const emailLabel = acc.email || acc.email_masked || acc.id;
    left.appendChild(el("span", "avatar", initialForEmail(emailLabel)));

    const main = el("div", "row-main");
    const top = el("div", "row-top");
    top.appendChild(el("span", "row-email", emailLabel));

    const chips = el("div", "row-chips");
    const tierLabel = formatTier(acc.tier);
    if (tierLabel) chips.appendChild(el("span", "chip", tierLabel));
    if (acc.active) chips.appendChild(el("span", "chip chip-active", "Active"));

    const st = acc.status || "unknown";
    let subText = "";
    if (st === "ready") {
      const used = Number(acc.requests_24h || 0);
      subText = used > 0 ? `Ready · ${used} used today` : "Ready";
    } else if (st === "cooldown") {
      subText = acc.cooldown_remaining ? `Paused (${acc.cooldown_remaining} left)` : "Paused temporarily";
      chips.appendChild(el("span", "chip chip-warn", "Paused"));
    } else {
      subText = "Needs refresh";
      chips.appendChild(el("span", "chip chip-err", "Needs refresh"));
    }

    top.appendChild(chips);
    main.appendChild(top);
    main.appendChild(el("div", "row-sub", subText));

    if (acc.quota) {
      const qGrid = el("div", "quota-grid");
      qGrid.appendChild(
        buildQuotaBar("5-hour quota", acc.quota.five_hour_left_pct, acc.quota.five_hour_resets_in)
      );
      qGrid.appendChild(
        buildQuotaBar("Weekly quota", acc.quota.weekly_left_pct, acc.quota.weekly_resets_in)
      );
      main.appendChild(qGrid);
    } else if (st === "ready") {
      main.appendChild(el("div", "row-sub", "Quota loads on next sync"));
    }

    left.appendChild(main);

    const actions = el("div", "row-actions");
    if (!acc.active || st === "cooldown") {
      const useBtn = el("button", "btn btn-secondary btn-sm", st === "cooldown" ? "Resume" : "Make Active");
      useBtn.type = "button";
      useBtn.addEventListener("click", () => handleSwitch(acc.id, st === "cooldown"));
      actions.appendChild(useBtn);
    }
    const rmBtn = el("button", "btn btn-ghost btn-sm btn-danger", "Remove");
    rmBtn.type = "button";
    rmBtn.addEventListener("click", () => handleRemove(acc.id));
    actions.appendChild(rmBtn);

    row.appendChild(left);
    row.appendChild(actions);
    els.poolList.appendChild(row);
  }
}

function renderDiscovered(items) {
  latestDiscovered = items || [];
  els.discoverList.textContent = "";

  const unadded = latestDiscovered.filter((d) => !d.in_pool);
  els.addAllBtn.hidden = unadded.length < 2;

  if (latestDiscovered.length === 0) {
    els.discoverList.appendChild(
      el("p", "empty-note", "No signed-in Google accounts found in this browser profile.")
    );
    return;
  }

  for (const item of latestDiscovered) {
    const row = el("div", "row");
    const left = el("div", "row-left");
    const emailLabel = item.email || item.email_masked || `Account ${Number(item.authuser || 0) + 1}`;
    left.appendChild(el("span", "avatar", initialForEmail(emailLabel)));

    const main = el("div", "row-main");
    const top = el("div", "row-top");
    top.appendChild(el("span", "row-email", emailLabel));

    const chips = el("div", "row-chips");
    const tierLabel = formatTier(item.tier);
    if (tierLabel) chips.appendChild(el("span", "chip", tierLabel));
    top.appendChild(chips);

    const modelsText = item.models && item.models.length ? item.models.join(", ") : "Standard access";
    main.appendChild(top);
    main.appendChild(el("div", "row-sub", modelsText));
    left.appendChild(main);

    const actions = el("div", "row-actions");
    if (item.in_pool) {
      actions.appendChild(el("span", "chip chip-ok", "Connected"));
    } else {
      const addBtn = el("button", "btn btn-primary btn-sm", "Add");
      addBtn.type = "button";
      addBtn.addEventListener("click", () => handleEnroll(item.authuser, addBtn));
      actions.appendChild(addBtn);
    }

    row.appendChild(left);
    row.appendChild(actions);
    els.discoverList.appendChild(row);
  }
}

async function loadState() {
  setBusy(1);
  try {
    const res = await sendBg({ type: "get_state" });
    renderStatusHeader(res.pool, res.meta);
    renderPool(res.pool);
    if (!res.ok) {
      showError(
        res.error || (res.meta && res.meta.lastError) || "Couldn't reach the local sync helper on your PC.",
        res.raw_error || (res.meta && res.meta.lastRawError) || ""
      );
    } else if (res.meta && res.meta.lastSyncOk === false && res.meta.lastError) {
      showError(res.meta.lastError, res.meta.lastRawError || "");
    } else {
      showError("");
    }
  } catch (err) {
    showError(err && err.message ? err.message : "Something went wrong loading your accounts.");
  } finally {
    setBusy(-1);
  }
}

async function handleSyncNow() {
  setBusy(1);
  setButtonLoading(els.syncNowBtn, true, "Syncing", "Sync");
  showError("");
  try {
    const res = await sendBg({ type: "sync_now" });
    await loadState();
    if (!res.ok || res.diagnostic) {
      showError(res.diagnostic || res.error || "Sync didn't finish. Try again.", res.raw_error || "");
    } else {
      showToast("Accounts synced");
    }
  } finally {
    setButtonLoading(els.syncNowBtn, false, "Syncing", "Sync");
    setBusy(-1);
  }
}

async function handleScan() {
  setBusy(1);
  setButtonLoading(els.scanBtn, true, "Finding", "Find Accounts");
  showError("");
  try {
    const res = await sendBg({ type: "discover" });
    if (!res.ok) {
      showError(res.error || "Couldn't scan browser accounts.", res.raw_error || "");
      return;
    }
    renderDiscovered(res.discovered || []);
    renderPool(res);
    renderStatusHeader(res, { lastSyncAt: Date.now() });
    if (res.diagnostic) {
      showError(res.diagnostic, res.raw_error || "");
    }
  } finally {
    setButtonLoading(els.scanBtn, false, "Finding", "Find Accounts");
    setBusy(-1);
  }
}

async function handleEnroll(authuser, btn) {
  setBusy(1);
  if (btn) btn.textContent = "Adding…";
  showError("");
  try {
    const res = await sendBg({ type: "enroll", authuser });
    if (!res.ok) {
      showError(res.error || "Couldn't connect that account.", res.raw_error || "");
      return;
    }
    if (res.pool) {
      renderPool(res.pool);
      renderStatusHeader(res.pool, { lastSyncAt: Date.now() });
    }
    latestDiscovered = latestDiscovered.map((d) =>
      String(d.authuser) === String(authuser)
        ? { ...d, in_pool: true, account_id: res.account_id }
        : d
    );
    renderDiscovered(latestDiscovered);
    showToast("Account connected");
  } finally {
    setBusy(-1);
  }
}

async function handleAddAll() {
  const pending = latestDiscovered.filter((d) => !d.in_pool);
  for (const item of pending) {
    await handleEnroll(item.authuser, null);
  }
}

async function handleSwitch(accountId, resetCooldown) {
  setBusy(1);
  showError("");
  try {
    const res = await sendBg({ type: "switch", account_id: accountId, reset_cooldown: resetCooldown });
    if (!res.ok) {
      showError(res.error || "Couldn't update active account.", res.raw_error || "");
      return;
    }
    await loadState();
    showToast(resetCooldown ? "Account resumed" : "Active account updated");
  } finally {
    setBusy(-1);
  }
}

async function handleRemove(accountId) {
  setBusy(1);
  showError("");
  try {
    const res = await sendBg({ type: "remove", account_id: accountId });
    if (!res.ok) {
      showError(res.error || "Couldn't remove account.", res.raw_error || "");
      return;
    }
    latestDiscovered = latestDiscovered.map((d) =>
      d.account_id === accountId ? { ...d, in_pool: false, account_id: "" } : d
    );
    if (latestDiscovered.length > 0) renderDiscovered(latestDiscovered);
    await loadState();
    showToast("Account removed");
  } finally {
    setBusy(-1);
  }
}

els.syncNowBtn.addEventListener("click", handleSyncNow);
els.scanBtn.addEventListener("click", handleScan);
els.addAllBtn.addEventListener("click", handleAddAll);
els.openGeminiBtn.addEventListener("click", () => {
  chrome.tabs.create({ url: `https://gemini.google.com/u/${activeSlot}/agent` });
});
els.dismissErrorBtn.addEventListener("click", () => showError(""));

void loadState();
