const PAGE_SIZE = 60;
const MAX_PER_PACK = 200;

const state = {
  statusFilter: "all",
  kindFilter: "all",
  sourceFilter: "favorites",
  packFilter: "",
  sortOrder: "recent",
  hideUploaded: false,
  searchQuery: "",
  offset: 0,
  totalFiltered: 0,
  stickers: [],
  counts: {
    total: 0,
    ready: 0,
    fixable: 0,
    unrecoverable: 0,
    static: 0,
    animated: 0,
    favorites: 0,
    chat: 0,
    created: 0,
    pack: 0,
  },
  selected: new Set(),
  sysStatus: null,
  history: [],
  logs: [],
  busy: false,
  loadingMore: false,
  linkPollTimer: null,
  loadToken: 0,
};

const el = {
  adbDot: document.getElementById("adb-dot"),
  adbText: document.getElementById("adb-text"),
  signalStatus: document.getElementById("signal-status"),
  signalDot: document.getElementById("signal-dot"),
  signalText: document.getElementById("signal-text"),
  preflightBanner: document.getElementById("preflight-banner"),
  gridViewport: document.getElementById("grid-viewport"),
  btnRefreshStatus: document.getElementById("btn-refresh-status"),
  pullScope: document.getElementById("pull-scope"),
  btnPull: document.getElementById("btn-pull"),
  btnRescan: document.getElementById("btn-rescan"),
  btnClearWorkspace: document.getElementById("btn-clear-workspace"),
  btnLink: document.getElementById("btn-link"),
  btnHistory: document.getElementById("btn-history"),
  historyCount: document.getElementById("history-count"),
  statusTabs: document.getElementById("status-tabs"),
  kindTabs: document.getElementById("kind-tabs"),
  sourceFilter: document.getElementById("source-filter"),
  packFilter: document.getElementById("pack-filter"),
  sortSelect: document.getElementById("sort-select"),
  hideUploaded: document.getElementById("hide-uploaded"),
  selectedTabCount: document.getElementById("selected-tab-count"),
  searchInput: document.getElementById("search-input"),
  btnSelectReady: document.getElementById("btn-select-ready"),
  btnClearSelection: document.getElementById("btn-clear-selection"),
  btnOptimizeAll: document.getElementById("btn-optimize-all"),
  emptyState: document.getElementById("empty-state"),
  emptyStateTitle: document.getElementById("empty-state-title"),
  emptyStateHint: document.getElementById("empty-state-hint"),
  stickerGrid: document.getElementById("sticker-grid"),
  gridFooter: document.getElementById("grid-footer"),
  gridShowingText: document.getElementById("grid-showing-text"),
  btnLoadMore: document.getElementById("btn-load-more"),
  logDrawer: document.getElementById("log-drawer"),
  logOutput: document.getElementById("log-output"),
  logCount: document.getElementById("log-count"),
  btnToggleLogs: document.getElementById("btn-toggle-logs"),
  btnClearLogs: document.getElementById("btn-clear-logs"),
  btnCloseLogs: document.getElementById("btn-close-logs"),
  uploadModal: document.getElementById("upload-modal"),
  uploadForm: document.getElementById("upload-form"),
  uploadModalSummary: document.getElementById("upload-modal-summary"),
  btnCloseUploadModal: document.getElementById("btn-close-upload-modal"),
  btnCancelUpload: document.getElementById("btn-cancel-upload"),
  btnConfirmUpload: document.getElementById("btn-confirm-upload"),
  packTitle: document.getElementById("pack-title"),
  packAuthor: document.getElementById("pack-author"),
  packEmoji: document.getElementById("pack-emoji"),
  openOnPhone: document.getElementById("open-on-phone"),
  packSummary: document.getElementById("pack-summary"),
  jobStatusText: document.getElementById("job-status-text"),
  btnUpload: document.getElementById("btn-upload"),
  linkModal: document.getElementById("link-modal"),
  linkModalStatus: document.getElementById("link-modal-status"),
  linkQrBox: document.getElementById("link-qr-box"),
  linkUriRow: document.getElementById("link-uri-row"),
  linkUriInput: document.getElementById("link-uri-input"),
  btnStartLink: document.getElementById("btn-start-link"),
  btnOpenLinkPhone: document.getElementById("btn-open-link-phone"),
  btnCopyLinkUri: document.getElementById("btn-copy-link-uri"),
  btnCloseLinkModal: document.getElementById("btn-close-link-modal"),
  historyModal: document.getElementById("history-modal"),
  historyList: document.getElementById("history-list"),
  btnCloseHistoryModal: document.getElementById("btn-close-history-modal"),
};

function formatBytes(bytes) {
  if (bytes < 1024) return `${bytes} B`;
  return `${(bytes / 1024).toFixed(bytes >= 100 * 1024 ? 0 : 1)} KB`;
}

function formatDuration(ms) {
  return `${(ms / 1000).toFixed(1)}s`;
}

function appendLog(message, level = "info") {
  const ts = new Date().toTimeString().slice(0, 8);
  const tag = level === "info" ? "INFO" : level.toUpperCase();
  state.logs.push(`[${ts}] [${tag}] ${message}`);
  if (state.logs.length > 500) {
    state.logs.shift();
  }
  el.logCount.textContent = String(state.logs.length);
  el.logOutput.textContent = state.logs.join("\n");
  el.logOutput.scrollTop = el.logOutput.scrollHeight;
}

async function apiJson(url, options = {}) {
  const controller = new AbortController();
  const timeoutMs = options.timeoutMs ?? 15000;
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const res = await fetch(url, {
      headers: { "Content-Type": "application/json", ...(options.headers || {}) },
      signal: controller.signal,
      ...options,
    });
    const text = await res.text();
    let data = null;
    try {
      data = text ? JSON.parse(text) : null;
    } catch {
      data = { detail: text };
    }
    if (!res.ok) {
      throw new Error(data?.detail || `Request failed (${res.status})`);
    }
    return data;
  } catch (err) {
    if (err.name === "AbortError") {
      throw new Error(`Request timed out (${url})`);
    }
    throw err;
  } finally {
    clearTimeout(timer);
  }
}

function setBusy(isBusy, label = "") {
  state.busy = isBusy;
  el.jobStatusText.textContent = label;
  el.btnPull.disabled = isBusy || state.sysStatus?.adb?.state !== "connected";
  el.btnOptimizeAll.disabled = isBusy || state.counts.fixable === 0;
  el.btnRescan.disabled = isBusy;
  el.btnClearWorkspace.disabled = isBusy || state.counts.total === 0;
  updatePackSummary();
}

function updateCountsUI() {
  for (const node of document.querySelectorAll("[data-count]")) {
    const key = node.getAttribute("data-count");
    node.textContent = String(state.counts[key] ?? 0);
  }
  el.selectedTabCount.textContent = String(state.selected.size);
  el.btnOptimizeAll.disabled = state.busy || state.counts.fixable === 0;
  el.btnClearWorkspace.disabled = state.busy || state.counts.total === 0;
}

function formatPackSplitText(count) {
  if (count === 0) return "0 selected";
  const packs = Math.ceil(count / MAX_PER_PACK);
  if (packs === 1) return `${count} selected · 1 pack`;
  const sizes = [];
  let rem = count;
  while (rem > 0) {
    const chunk = Math.min(MAX_PER_PACK, rem);
    sizes.push(chunk);
    rem -= chunk;
  }
  const preview =
    sizes.length <= 4
      ? sizes.join(" + ")
      : `${MAX_PER_PACK}x${packs - 1} + ${sizes[sizes.length - 1]}`;
  return `${count} selected · ${packs} packs (${preview})`;
}

function updatePackSummary() {
  const n = state.selected.size;
  el.packSummary.textContent = formatPackSplitText(n);
  const linked = Boolean(state.sysStatus?.signal?.linked);
  el.btnUpload.disabled = state.busy || n === 0 || !linked;
  el.btnUpload.title = !linked
    ? "Link a Signal device before uploading"
    : n === 0
      ? "Select at least one ready sticker"
      : "Configure title/author and upload to Signal";
}

function renderStatus(data) {
  state.sysStatus = data;
  const adb = data.adb;
  if (adb.state === "connected") {
    el.adbDot.className = "dot dot-ready";
    const label = adb.device?.model ? `${adb.device.model} (${adb.device.serial})` : adb.device?.serial;
    el.adbText.textContent = label || "connected";
  } else if (adb.state === "unauthorized") {
    el.adbDot.className = "dot dot-fixable";
    el.adbText.textContent = "unauthorized";
  } else if (adb.state === "missing") {
    el.adbDot.className = "dot dot-failed";
    el.adbText.textContent = "not found";
  } else {
    el.adbDot.className = "dot dot-muted";
    el.adbText.textContent = adb.state || "disconnected";
  }

  const sig = data.signal;
  if (!sig.available) {
    el.signalDot.className = "dot dot-failed";
    el.signalText.textContent = "not found";
    el.signalStatus.classList.remove("clickable");
    el.btnLink.classList.remove("btn-attention");
  } else if (sig.linked) {
    el.signalDot.className = "dot dot-ready";
    el.signalText.textContent = sig.accounts[0];
    el.signalStatus.classList.remove("clickable");
    el.btnLink.classList.remove("btn-attention");
  } else {
    el.signalDot.className = "dot dot-fixable";
    el.signalText.textContent = "unlinked (click to link)";
    el.signalStatus.classList.add("clickable");
    el.btnLink.classList.add("btn-attention");
  }

  const warnings = [];
  if (!data.dependencies.adb.available) {
    warnings.push("adb not found in PATH or Android SDK platform-tools");
  } else if (adb.state === "unauthorized") {
    warnings.push("USB debugging unauthorized; accept the prompt on your phone");
  }
  if (!data.dependencies["signal-cli"].available) {
    warnings.push(
      "signal-cli not found (CLI tool required for Signal link/upload; add signal-cli/bin to PATH or set WA2SIGNAL_SIGNAL_CLI)"
    );
  }

  if (warnings.length > 0) {
    el.preflightBanner.textContent = warnings.join("  |  ");
    el.preflightBanner.classList.remove("hidden");
  } else {
    el.preflightBanner.classList.add("hidden");
  }

  state.counts = data.counts;
  updateCountsUI();
  el.btnPull.disabled = state.busy || adb.state !== "connected";
  el.btnLink.disabled = !sig.available;
  updatePackSummary();
}

async function refreshStatus() {
  try {
    const data = await apiJson("/api/status");
    renderStatus(data);
    if (data.indexing) {
      el.jobStatusText.textContent = "Indexing workspace...";
      setTimeout(async () => {
        const next = await refreshStatus();
        if (next && !next.indexing) {
          el.jobStatusText.textContent = "";
          await loadStickers({ reset: true });
        }
      }, 1000);
    } else if (!state.busy && el.jobStatusText.textContent === "Indexing workspace...") {
      el.jobStatusText.textContent = "";
    }
    return data;
  } catch (err) {
    el.adbDot.className = "dot dot-failed";
    el.adbText.textContent = "error";
    el.signalDot.className = "dot dot-failed";
    el.signalText.textContent = "error";
    appendLog(`Status check failed: ${err.message}`, "error");
    return null;
  }
}

function buildCardElement(sticker) {
  const card = document.createElement("div");
  const isReady = sticker.status === "ready";
  const isFixable = sticker.status === "fixable";
  const isSelected = state.selected.has(sticker.filename);

  card.className = "sticker-card";
  card.dataset.filename = sticker.filename;
  if (isReady) card.classList.add("selectable");
  if (isSelected) card.classList.add("selected");
  if (sticker.status === "unrecoverable") card.classList.add("unrecoverable");

  const preview = document.createElement("div");
  preview.className = "card-preview";

  const checkbox = document.createElement("input");
  checkbox.type = "checkbox";
  checkbox.className = "card-check";
  checkbox.checked = isSelected;
  checkbox.disabled = !isReady;
  checkbox.addEventListener("click", (ev) => {
    ev.stopPropagation();
    toggleSelect(sticker, card, checkbox);
  });
  preview.appendChild(checkbox);

  const tagParts = [];
  if (sticker.uploaded) tagParts.push("UPLOADED");
  if (sticker.is_favorite) tagParts.push("FAV");
  else if (sticker.source === "pack") tagParts.push("STOCK");
  if (sticker.is_created) tagParts.push("MADE");
  if (sticker.is_animated) tagParts.push("ANIM");
  if (sticker.optimized) tagParts.push("OPT");
  if (tagParts.length > 0) {
    const tag = document.createElement("span");
    tag.className = "card-tag";
    tag.textContent = tagParts.join(" · ");
    preview.appendChild(tag);
  }

  if (sticker.width > 0 && sticker.height > 0) {
    const encoded = encodeURIComponent(sticker.filename);
    const ver = encodeURIComponent(sticker.version);
    const thumbUrl = `/api/stickers/${encoded}/thumb?v=${ver}`;
    const fullUrl = `/api/stickers/${encoded}/image?v=${ver}`;

    const img = document.createElement("img");
    img.loading = "lazy";
    img.decoding = "async";
    img.alt = sticker.filename;
    img.src = thumbUrl;
    preview.appendChild(img);

    // Render static thumbnails while scrolling and animate on hover to avoid GPU/CPU churn.
    if (sticker.is_animated) {
      card.addEventListener("mouseenter", () => {
        if (img.src !== fullUrl) img.src = fullUrl;
      });
      card.addEventListener("mouseleave", () => {
        if (img.src !== thumbUrl) img.src = thumbUrl;
      });
    }
  } else {
    const broken = document.createElement("span");
    broken.className = "mono muted";
    broken.textContent = "unreadable";
    preview.appendChild(broken);
  }

  const body = document.createElement("div");
  body.className = "card-body";

  const topRow = document.createElement("div");
  topRow.className = "card-row";

  const statusSpan = document.createElement("span");
  statusSpan.className = `card-status status-${sticker.status}`;
  const dot = document.createElement("span");
  dot.className = `dot dot-${sticker.status === "unrecoverable" ? "failed" : sticker.status}`;
  statusSpan.appendChild(dot);
  statusSpan.appendChild(
    document.createTextNode(
      sticker.status === "unrecoverable"
        ? "Failed"
        : sticker.status.charAt(0).toUpperCase() + sticker.status.slice(1)
    )
  );
  topRow.appendChild(statusSpan);

  if (isFixable) {
    const optBtn = document.createElement("button");
    optBtn.type = "button";
    optBtn.className = "btn btn-secondary btn-xs";
    optBtn.textContent = "Optimize";
    optBtn.addEventListener("click", (ev) => {
      ev.stopPropagation();
      optimizeSingle(sticker.filename, optBtn);
    });
    topRow.appendChild(optBtn);
  }
  body.appendChild(topRow);

  const meta = document.createElement("div");
  meta.className = "card-meta";
  const metaParts = [formatBytes(sticker.size_bytes)];
  if (sticker.width && sticker.height) {
    metaParts.push(`${sticker.width}x${sticker.height}`);
  }
  if (sticker.is_animated) {
    metaParts.push(formatDuration(sticker.duration_ms));
  }
  meta.textContent = metaParts.join(" · ");
  body.appendChild(meta);

  if (sticker.reason) {
    const reason = document.createElement("div");
    reason.className = `card-reason${sticker.status === "unrecoverable" ? " is-failed" : ""}`;
    reason.title = sticker.reason;
    reason.textContent = sticker.reason;
    body.appendChild(reason);
  }

  const dateLabel =
    sticker.phone_mtime > 0
      ? new Date(sticker.phone_mtime * 1000).toISOString().slice(0, 10)
      : "";
  const fname = document.createElement("div");
  fname.className = "card-filename";
  fname.title = [
    sticker.pack_name || sticker.pack_publisher,
    dateLabel,
    sticker.filename,
  ]
    .filter(Boolean)
    .join(" · ");
  fname.textContent = sticker.pack_name || sticker.pack_publisher || dateLabel || sticker.filename;
  body.appendChild(fname);

  card.appendChild(preview);
  card.appendChild(body);

  if (isReady) {
    card.addEventListener("click", () => {
      toggleSelect(sticker, card, checkbox);
    });
  }

  return card;
}

function syncVisibleSelectionClasses() {
  for (const card of el.stickerGrid.children) {
    const name = card.dataset.filename;
    const checked = state.selected.has(name);
    card.classList.toggle("selected", checked);
    const box = card.querySelector(".card-check");
    if (box) box.checked = checked;
  }
}

function updateCardInPlace(updated) {
  const idx = state.stickers.findIndex((s) => s.filename === updated.filename);
  const existingCard = el.stickerGrid.querySelector(
    `.sticker-card[data-filename="${CSS.escape(updated.filename)}"]`
  );

  const stillMatchesTab =
    state.statusFilter === "all" ||
    state.statusFilter === updated.status ||
    (state.statusFilter === "selected" && state.selected.has(updated.filename));

  if (stillMatchesTab) {
    if (idx !== -1) state.stickers[idx] = updated;
    if (existingCard) {
      existingCard.replaceWith(buildCardElement(updated));
    }
  } else {
    if (idx !== -1) {
      state.stickers.splice(idx, 1);
      state.offset = Math.max(0, state.offset - 1);
      state.totalFiltered = Math.max(0, state.totalFiltered - 1);
    }
    if (existingCard) existingCard.remove();
    updateGridFooter();
  }
}

function toggleSelect(sticker, card, checkbox) {
  if (sticker.status !== "ready") return;
  if (state.selected.has(sticker.filename)) {
    state.selected.delete(sticker.filename);
    card.classList.remove("selected");
    checkbox.checked = false;
    if (state.statusFilter === "selected") {
      card.remove();
      state.stickers = state.stickers.filter((s) => s.filename !== sticker.filename);
      state.offset = state.stickers.length;
      state.totalFiltered = Math.max(0, state.totalFiltered - 1);
      updateGridFooter();
    }
  } else {
    state.selected.add(sticker.filename);
    card.classList.add("selected");
    checkbox.checked = true;
  }
  el.selectedTabCount.textContent = String(state.selected.size);
  updatePackSummary();
}

function updateGridFooter() {
  if (state.stickers.length === 0) {
    el.emptyState.classList.remove("hidden");
    el.gridFooter.classList.add("hidden");
    if (state.counts.total === 0) {
      el.emptyStateTitle.textContent = "No stickers in workspace.";
      el.emptyStateHint.textContent =
        "Connect an Android phone with USB debugging enabled and click Pull, or place .webp files in workspace/raw.";
    } else {
      el.emptyStateTitle.textContent = "No stickers match the current filter.";
      el.emptyStateHint.textContent = "Adjust the status tab, type toggle, or filename filter.";
    }
    return;
  }

  el.emptyState.classList.add("hidden");
  if (state.stickers.length < state.totalFiltered) {
    el.gridShowingText.textContent = state.loadingMore
      ? `Loading... (${state.stickers.length} / ${state.totalFiltered})`
      : `Showing ${state.stickers.length} of ${state.totalFiltered}`;
    el.btnLoadMore.disabled = state.loadingMore;
    el.gridFooter.classList.remove("hidden");
  } else {
    el.gridFooter.classList.add("hidden");
  }
}

function renderGrid(append = false) {
  if (!append) {
    el.stickerGrid.innerHTML = "";
  }

  if (state.stickers.length > 0) {
    const frag = document.createDocumentFragment();
    const start = append ? el.stickerGrid.children.length : 0;
    for (let i = start; i < state.stickers.length; i += 1) {
      frag.appendChild(buildCardElement(state.stickers[i]));
    }
    el.stickerGrid.appendChild(frag);
  }

  updateGridFooter();
}

async function loadPacks() {
  try {
    const params = new URLSearchParams({ source: state.sourceFilter });
    const data = await apiJson(`/api/packs?${params.toString()}`);
    const current = state.packFilter;
    el.packFilter.innerHTML = "";
    const allOpt = document.createElement("option");
    allOpt.value = "";
    allOpt.textContent = "All Packs";
    el.packFilter.appendChild(allOpt);
    let foundCurrent = current === "";
    for (const item of data.items || []) {
      const opt = document.createElement("option");
      opt.value = item.name;
      opt.textContent = `${item.name} (${item.count})`;
      if (item.name === current) foundCurrent = true;
      el.packFilter.appendChild(opt);
    }
    if (!foundCurrent) {
      state.packFilter = "";
    }
    el.packFilter.value = state.packFilter;
  } catch {
    // non-fatal
  }
}

async function loadStickers({ reset = true } = {}) {
  if (!reset) {
    if (state.loadingMore || state.stickers.length >= state.totalFiltered) return;
    state.loadingMore = true;
    updateGridFooter();
  }
  const token = ++state.loadToken;
  if (reset) {
    state.offset = 0;
    state.stickers = [];
    state.loadingMore = false;
  }

  try {
    let data;
    if (state.statusFilter === "selected") {
      data = await apiJson("/api/stickers/by-names", {
        method: "POST",
        body: JSON.stringify({
          filenames: Array.from(state.selected),
          kind: state.kindFilter,
          source: state.sourceFilter,
          pack: state.packFilter,
          sort: state.sortOrder,
          q: state.searchQuery,
          offset: state.offset,
          limit: PAGE_SIZE,
        }),
      });
    } else {
      const params = new URLSearchParams({
        status: state.statusFilter,
        kind: state.kindFilter,
        source: state.sourceFilter,
        pack: state.packFilter,
        sort: state.sortOrder,
        q: state.searchQuery,
        hide_uploaded: String(state.hideUploaded),
        offset: String(state.offset),
        limit: String(PAGE_SIZE),
      });
      data = await apiJson(`/api/stickers?${params.toString()}`);
    }

    if (token !== state.loadToken) return;

    state.counts = data.counts;
    state.stickers = reset ? data.items : state.stickers.concat(data.items);
    state.totalFiltered = data.total_filtered;
    state.offset = state.stickers.length;
    state.loadingMore = false;
    updateCountsUI();
    renderGrid(!reset);
  } catch (err) {
    if (token === state.loadToken) {
      state.loadingMore = false;
      updateGridFooter();
      appendLog(`Failed to load stickers: ${err.message}`, "error");
    }
  }
}

async function optimizeSingle(filename, button) {
  button.disabled = true;
  button.textContent = "...";
  try {
    const data = await apiJson(`/api/stickers/${encodeURIComponent(filename)}/optimize`, {
      method: "POST",
    });
    const updated = data.sticker;
    if (data.counts) state.counts = data.counts;
    if (updated.status === "ready") {
      appendLog(`Optimized ${filename} -> ${formatBytes(updated.size_bytes)}`);
    } else {
      appendLog(`Optimization failed for ${filename}: ${updated.reason}`, "error");
    }
    updateCountsUI();
    updateCardInPlace(updated);
  } catch (err) {
    appendLog(`Optimize error (${filename}): ${err.message}`, "error");
    button.disabled = false;
    button.textContent = "Optimize";
  }
}

function subscribeJob(jobId, handlers) {
  return new Promise((resolve, reject) => {
    const source = new EventSource(`/api/jobs/${encodeURIComponent(jobId)}/events`);

    source.addEventListener("log", (ev) => {
      const payload = JSON.parse(ev.data);
      appendLog(payload.message, payload.level || "info");
    });

    source.addEventListener("progress", (ev) => {
      const payload = JSON.parse(ev.data);
      handlers.onProgress?.(payload);
    });

    source.addEventListener("sticker_updated", (ev) => {
      const payload = JSON.parse(ev.data);
      handlers.onStickerUpdated?.(payload);
    });

    source.addEventListener("pack_uploaded", (ev) => {
      const payload = JSON.parse(ev.data);
      handlers.onPackUploaded?.(payload);
    });

    source.addEventListener("done", (ev) => {
      const payload = JSON.parse(ev.data);
      source.close();
      resolve(payload);
    });

    source.addEventListener("error", (ev) => {
      source.close();
      if (ev.data) {
        try {
          const payload = JSON.parse(ev.data);
          reject(new Error(payload.message || "Job failed"));
          return;
        } catch {
          // fall through
        }
      }
      reject(new Error("Job stream interrupted"));
    });
  });
}

async function handlePull() {
  const scope = el.pullScope.value || "favorites";
  setBusy(true, `Pulling (${scope})...`);
  try {
    const { job_id } = await apiJson("/api/adb/pull", {
      method: "POST",
      body: JSON.stringify({ scope }),
    });
    await subscribeJob(job_id, {
      onProgress: (p) => {
        if (p.label) {
          el.jobStatusText.textContent = p.label;
        } else {
          el.jobStatusText.textContent = `Pull ${p.completed}/${p.total}`;
        }
      },
    });
    await refreshStatus();
    if (scope === "favorites") {
      state.sourceFilter = "favorites";
      el.sourceFilter.value = "favorites";
    }
    await Promise.all([loadPacks(), loadStickers({ reset: true })]);
  } catch (err) {
    appendLog(`Pull error: ${err.message}`, "error");
  } finally {
    setBusy(false);
  }
}

async function handleOptimizeAll() {
  setBusy(true, "Optimizing...");
  try {
    const { job_id, total } = await apiJson("/api/optimize/all", {
      method: "POST",
      body: JSON.stringify({
        source: state.sourceFilter,
        kind: state.kindFilter,
        pack: state.packFilter,
        q: state.searchQuery,
      }),
    });
    if (total === 0) {
      appendLog("No fixable stickers found.");
      setBusy(false);
      return;
    }
    await subscribeJob(job_id, {
      onProgress: (p) => {
        el.jobStatusText.textContent = `Optimize ${p.completed}/${p.total}`;
      },
      onStickerUpdated: (payload) => {
        if (payload.counts) {
          state.counts = payload.counts;
          updateCountsUI();
        }
        if (payload.sticker) {
          updateCardInPlace(payload.sticker);
        }
      },
    });
    await loadStickers({ reset: true });
  } catch (err) {
    appendLog(`Batch optimize error: ${err.message}`, "error");
  } finally {
    setBusy(false);
  }
}

async function handleSelectAllReady() {
  try {
    const params = new URLSearchParams({
      status: "ready",
      kind: state.kindFilter,
      source: state.sourceFilter,
      pack: state.packFilter,
      sort: state.sortOrder,
      q: state.searchQuery,
      hide_uploaded: String(state.hideUploaded),
    });
    const data = await apiJson(`/api/stickers/filenames?${params.toString()}`);
    for (const filename of data.filenames) {
      state.selected.add(filename);
    }
    updateCountsUI();
    updatePackSummary();
    if (state.statusFilter === "selected") {
      loadStickers({ reset: true });
    } else {
      syncVisibleSelectionClasses();
    }
  } catch (err) {
    appendLog(`Select failed: ${err.message}`, "error");
  }
}

function openUploadModal() {
  if (state.busy || state.selected.size === 0 || !state.sysStatus?.signal?.linked) return;
  el.uploadModalSummary.textContent = formatPackSplitText(state.selected.size);
  if (!el.packAuthor.value.trim()) {
    el.packAuthor.value = localStorage.getItem("wa2signal:author") || "";
  }
  if (!el.packEmoji.value.trim()) {
    el.packEmoji.value = localStorage.getItem("wa2signal:emoji") || "🙂";
  }
  el.openOnPhone.disabled = state.sysStatus?.adb?.state !== "connected";
  el.uploadModal.classList.remove("hidden");
  el.packTitle.focus();
  el.packTitle.select();
}

function closeUploadModal() {
  el.uploadModal.classList.add("hidden");
}

async function handleUpload() {
  const title = el.packTitle.value.trim();
  const author = el.packAuthor.value.trim();
  const defaultEmoji = el.packEmoji.value.trim() || "🙂";
  const filenames = Array.from(state.selected);
  if (!title || !author || filenames.length === 0) return;

  localStorage.setItem("wa2signal:author", author);
  localStorage.setItem("wa2signal:emoji", defaultEmoji);
  closeUploadModal();

  setBusy(true, "Uploading...");
  el.logDrawer.classList.remove("hidden");
  try {
    const { job_id, pack_count } = await apiJson("/api/signal/upload", {
      method: "POST",
      body: JSON.stringify({
        filenames,
        title,
        author,
        default_emoji: defaultEmoji,
        open_on_phone: el.openOnPhone.checked && !el.openOnPhone.disabled,
      }),
    });
    el.jobStatusText.textContent = `Upload 0/${pack_count}`;
    await subscribeJob(job_id, {
      onProgress: (p) => {
        el.jobStatusText.textContent = `Upload ${p.completed}/${p.total}`;
      },
    });
    state.selected.clear();
    updateCountsUI();
    updatePackSummary();
    await Promise.all([loadHistory(), loadStickers({ reset: true })]);
  } catch (err) {
    appendLog(`Upload failed: ${err.message}`, "error");
  } finally {
    setBusy(false);
  }
}

function stopLinkPolling() {
  if (state.linkPollTimer) {
    clearInterval(state.linkPollTimer);
    state.linkPollTimer = null;
  }
}

function renderLinkSession(session) {
  if (!session) return;
  if (session.uri) {
    el.linkQrBox.innerHTML = "";
    if (session.qr_svg) {
      const qrImg = document.createElement("img");
      qrImg.alt = "Signal link QR code";
      qrImg.src = `data:image/svg+xml;charset=utf-8,${encodeURIComponent(session.qr_svg)}`;
      el.linkQrBox.appendChild(qrImg);
    }
    el.linkQrBox.classList.remove("hidden");
    el.linkUriInput.value = session.uri;
    el.linkUriRow.classList.remove("hidden");
    el.btnOpenLinkPhone.disabled = state.sysStatus?.adb?.state !== "connected";
  } else {
    el.linkQrBox.classList.add("hidden");
    el.linkUriRow.classList.add("hidden");
    el.btnOpenLinkPhone.disabled = true;
  }

  if (session.state === "awaiting_scan") {
    el.linkModalStatus.textContent = "Open on Phone via ADB or scan the QR code in Signal -> Linked Devices.";
  } else if (session.state === "linked") {
    el.linkModalStatus.textContent = "Device linked successfully.";
    stopLinkPolling();
    refreshStatus();
  } else if (session.state === "failed") {
    el.linkModalStatus.textContent = `Linking failed: ${session.error || "unknown error"}`;
    stopLinkPolling();
  } else if (session.state === "waiting_uri") {
    el.linkModalStatus.textContent = "Waiting for signal-cli to emit link URI...";
  }
}

async function handleStartLink() {
  el.btnStartLink.disabled = true;
  el.linkModalStatus.textContent = "Starting signal-cli link...";
  try {
    const session = await apiJson("/api/signal/link/start", { method: "POST" });
    renderLinkSession(session);
    stopLinkPolling();
    state.linkPollTimer = setInterval(async () => {
      try {
        const res = await apiJson("/api/signal/link/status");
        renderLinkSession(res.link_session);
        if (res.linked && res.link_session.state === "linked") {
          stopLinkPolling();
          await refreshStatus();
        }
      } catch {
        // ignore transient poll error
      }
    }, 2000);
  } catch (err) {
    el.linkModalStatus.textContent = `Error: ${err.message}`;
    appendLog(`Signal link failed: ${err.message}`, "error");
  } finally {
    el.btnStartLink.disabled = false;
  }
}

async function handleOpenLinkOnPhone() {
  try {
    await apiJson("/api/signal/link/open-phone", { method: "POST" });
    appendLog("Opened Signal device link prompt on phone via ADB.");
  } catch (err) {
    appendLog(`Failed to open link on phone: ${err.message}`, "error");
    el.linkModalStatus.textContent = `ADB error: ${err.message}`;
  }
}

async function loadHistory() {
  try {
    const data = await apiJson("/api/history");
    state.history = data.items || [];
    el.historyCount.textContent = String(state.history.length);
    renderHistory();
  } catch (err) {
    appendLog(`Failed to load history: ${err.message}`, "error");
  }
}

function renderHistory() {
  el.historyList.innerHTML = "";
  if (state.history.length === 0) {
    const p = document.createElement("p");
    p.className = "muted";
    p.textContent = "No uploaded sticker packs yet.";
    el.historyList.appendChild(p);
    return;
  }

  for (const item of state.history) {
    const row = document.createElement("div");
    row.className = "history-item";

    const info = document.createElement("div");
    info.className = "history-info";

    const title = document.createElement("div");
    title.className = "history-title";
    title.textContent = `${item.title} (${item.sticker_count})`;
    info.appendChild(title);

    const meta = document.createElement("div");
    meta.className = "history-meta mono";
    const dateStr = item.created_at ? item.created_at.slice(0, 19).replace("T", " ") : "";
    meta.textContent = `${item.pack_id} · ${dateStr}`;
    meta.title = item.url;
    info.appendChild(meta);

    const actions = document.createElement("div");
    actions.className = "history-actions";

    const openBtn = document.createElement("button");
    openBtn.type = "button";
    openBtn.className = "btn btn-secondary btn-xs";
    openBtn.textContent = "Open on Phone";
    openBtn.disabled = state.sysStatus?.adb?.state !== "connected";
    openBtn.addEventListener("click", async () => {
      try {
        await apiJson(`/api/history/${encodeURIComponent(item.pack_id)}/open-phone`, {
          method: "POST",
        });
        appendLog(`Opened pack '${item.title}' on phone.`);
      } catch (err) {
        appendLog(`Open on phone failed: ${err.message}`, "error");
      }
    });

    const copyBtn = document.createElement("button");
    copyBtn.type = "button";
    copyBtn.className = "btn btn-secondary btn-xs";
    copyBtn.textContent = "Copy Link";
    copyBtn.addEventListener("click", async () => {
      await navigator.clipboard.writeText(item.url);
      copyBtn.textContent = "Copied";
      setTimeout(() => {
        copyBtn.textContent = "Copy Link";
      }, 1200);
    });

    const delBtn = document.createElement("button");
    delBtn.type = "button";
    delBtn.className = "btn btn-ghost btn-xs";
    delBtn.textContent = "Remove";
    delBtn.addEventListener("click", async () => {
      await apiJson(`/api/history/${encodeURIComponent(item.pack_id)}`, { method: "DELETE" });
      await loadHistory();
    });

    actions.append(openBtn, copyBtn, delBtn);
    row.append(info, actions);
    el.historyList.appendChild(row);
  }
}

function openLinkModal() {
  if (!state.sysStatus?.signal?.available) return;
  el.linkModal.classList.remove("hidden");
  const session = state.sysStatus?.signal?.link_session;
  if (session?.uri && session.active) {
    renderLinkSession(session);
  } else {
    handleStartLink();
  }
}

function setupInfiniteScroll() {
  const observer = new IntersectionObserver(
    (entries) => {
      if (entries.some((entry) => entry.isIntersecting)) {
        loadStickers({ reset: false });
      }
    },
    { root: el.gridViewport, rootMargin: "450px 0px" }
  );
  observer.observe(el.gridFooter);
}

function bindEvents() {
  el.btnRefreshStatus.addEventListener("click", async () => {
    el.btnRefreshStatus.disabled = true;
    await refreshStatus();
    el.btnRefreshStatus.disabled = false;
  });

  el.statusTabs.addEventListener("click", (ev) => {
    const btn = ev.target.closest(".tab");
    if (!btn) return;
    for (const tab of el.statusTabs.querySelectorAll(".tab")) {
      tab.classList.remove("active");
      tab.setAttribute("aria-selected", "false");
    }
    btn.classList.add("active");
    btn.setAttribute("aria-selected", "true");
    state.statusFilter = btn.dataset.status;
    loadStickers({ reset: true });
  });

  el.kindTabs.addEventListener("click", (ev) => {
    const btn = ev.target.closest(".seg-btn");
    if (!btn) return;
    for (const seg of el.kindTabs.querySelectorAll(".seg-btn")) {
      seg.classList.remove("active");
    }
    btn.classList.add("active");
    state.kindFilter = btn.dataset.kind;
    loadStickers({ reset: true });
  });

  el.sourceFilter.addEventListener("change", async () => {
    state.sourceFilter = el.sourceFilter.value;
    state.packFilter = "";
    await loadPacks();
    loadStickers({ reset: true });
  });

  el.packFilter.addEventListener("change", () => {
    state.packFilter = el.packFilter.value;
    loadStickers({ reset: true });
  });

  el.sortSelect.addEventListener("change", () => {
    state.sortOrder = el.sortSelect.value;
    loadStickers({ reset: true });
  });

  el.hideUploaded.addEventListener("change", () => {
    state.hideUploaded = el.hideUploaded.checked;
    loadStickers({ reset: true });
  });

  let searchTimer = null;
  el.searchInput.addEventListener("input", () => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => {
      state.searchQuery = el.searchInput.value;
      loadStickers({ reset: true });
    }, 180);
  });

  el.btnPull.addEventListener("click", handlePull);
  el.btnRescan.addEventListener("click", async () => {
    setBusy(true, "Rescanning...");
    try {
      await apiJson("/api/stickers/rescan", { method: "POST" });
      await refreshStatus();
      await Promise.all([loadPacks(), loadStickers({ reset: true })]);
      appendLog("Workspace rescanned.");
    } catch (err) {
      appendLog(`Rescan failed: ${err.message}`, "error");
    } finally {
      setBusy(false);
    }
  });

  el.btnClearWorkspace.addEventListener("click", async () => {
    const count = state.counts.total;
    if (count === 0) return;
    const confirmed = window.confirm(
      `Delete all ${count} locally pulled stickers and cached files from workspace/? Your phone files and upload history will not be affected.`
    );
    if (!confirmed) return;

    setBusy(true, "Clearing workspace...");
    try {
      const res = await apiJson("/api/workspace/clear", { method: "POST" });
      state.selected.clear();
      state.packFilter = "";
      await refreshStatus();
      await Promise.all([loadPacks(), loadStickers({ reset: true })]);
      appendLog(`Cleared local workspace (${res.cleared_files} files removed).`);
    } catch (err) {
      appendLog(`Clear workspace failed: ${err.message}`, "error");
    } finally {
      setBusy(false);
    }
  });

  el.btnSelectReady.addEventListener("click", handleSelectAllReady);
  el.btnClearSelection.addEventListener("click", () => {
    state.selected.clear();
    updateCountsUI();
    updatePackSummary();
    if (state.statusFilter === "selected") {
      loadStickers({ reset: true });
    } else {
      syncVisibleSelectionClasses();
    }
  });

  el.btnOptimizeAll.addEventListener("click", handleOptimizeAll);
  el.btnLoadMore.addEventListener("click", () => loadStickers({ reset: false }));

  el.btnUpload.addEventListener("click", openUploadModal);
  el.btnCloseUploadModal.addEventListener("click", closeUploadModal);
  el.btnCancelUpload.addEventListener("click", closeUploadModal);
  el.uploadForm.addEventListener("submit", (ev) => {
    ev.preventDefault();
    handleUpload();
  });

  el.btnToggleLogs.addEventListener("click", () => {
    el.logDrawer.classList.toggle("hidden");
  });
  el.btnCloseLogs.addEventListener("click", () => {
    el.logDrawer.classList.add("hidden");
  });
  el.btnClearLogs.addEventListener("click", () => {
    state.logs = [];
    el.logOutput.textContent = "";
    el.logCount.textContent = "0";
  });

  el.btnLink.addEventListener("click", openLinkModal);
  el.signalStatus.addEventListener("click", () => {
    if (state.sysStatus?.signal?.available && !state.sysStatus?.signal?.linked) {
      openLinkModal();
    }
  });
  el.btnCloseLinkModal.addEventListener("click", () => {
    stopLinkPolling();
    el.linkModal.classList.add("hidden");
  });
  el.btnStartLink.addEventListener("click", handleStartLink);
  el.btnOpenLinkPhone.addEventListener("click", handleOpenLinkOnPhone);
  el.btnCopyLinkUri.addEventListener("click", async () => {
    if (!el.linkUriInput.value) return;
    await navigator.clipboard.writeText(el.linkUriInput.value);
    el.btnCopyLinkUri.textContent = "Copied";
    setTimeout(() => {
      el.btnCopyLinkUri.textContent = "Copy";
    }, 1200);
  });

  el.btnHistory.addEventListener("click", async () => {
    await loadHistory();
    el.historyModal.classList.remove("hidden");
  });
  el.btnCloseHistoryModal.addEventListener("click", () => {
    el.historyModal.classList.add("hidden");
  });

  for (const modal of [el.linkModal, el.historyModal, el.uploadModal]) {
    modal.addEventListener("click", (ev) => {
      if (ev.target === modal) {
        stopLinkPolling();
        modal.classList.add("hidden");
      }
    });
  }
}

async function init() {
  bindEvents();
  setupInfiniteScroll();
  await Promise.all([refreshStatus(), loadPacks(), loadStickers({ reset: true }), loadHistory()]);
}

init();
