"use strict";

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

const state = {
  settings: null,
  jobs: new Map(),
  order: [],
  media: [],
  filter: "all",
  online: true,
  logTimers: new Map(),
  openLogs: new Set(),
};

/* ------------------------------------------------------------------ utils */

function fmtBytes(n) {
  if (!n) return "0 B";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let i = 0;
  let v = n;
  while (v >= 1024 && i < units.length - 1) { v /= 1024; i++; }
  return `${i === 0 ? Math.round(v) : v.toFixed(1)} ${units[i]}`;
}

function fmtEta(sec) {
  if (sec === null || sec === undefined || !isFinite(sec)) return "";
  sec = Math.max(0, Math.round(sec));
  const h = Math.floor(sec / 3600);
  const m = Math.floor((sec % 3600) / 60);
  const s = sec % 60;
  if (h) return `${h}h ${String(m).padStart(2, "0")}m`;
  if (m) return `${m}m ${String(s).padStart(2, "0")}s`;
  return `${s}s`;
}

function fmtElapsed(a, b) {
  if (!a) return "";
  const sec = Math.max(0, (b || Date.now() / 1000) - a);
  if (sec < 60) return `${Math.round(sec)}s`;
  const m = Math.floor(sec / 60);
  const s = Math.round(sec % 60);
  return `${m}m ${String(s).padStart(2, "0")}s`;
}

function fmtDate(epoch) {
  if (!epoch) return "";
  const d = new Date(epoch * 1000);
  return d.toLocaleString();
}

function toast(message, kind = "") {
  const box = $("#toasts");
  const node = document.createElement("div");
  node.className = `toast ${kind}`;
  node.textContent = message;
  box.appendChild(node);
  setTimeout(() => {
    node.classList.add("gone");
    setTimeout(() => node.remove(), 300);
  }, kind === "err" ? 5200 : 3000);
}

async function api(path, options = {}) {
  const res = await fetch(path, {
    headers: options.body ? { "Content-Type": "application/json" } : undefined,
    ...options,
  });
  let data = null;
  const text = await res.text();
  if (text) {
    try { data = JSON.parse(text); } catch { data = { raw: text }; }
  }
  return { ok: res.ok, status: res.status, data };
}

function setOnline(online) {
  if (state.online === online) return;
  state.online = online;
  $("#conn").classList.toggle("offline", !online);
  $("#conn").title = online ? "Connected" : "Server not reachable";
}

/* --------------------------------------------------------------- confirm */

let confirmState = null;

function openConfirm({ title, text, checkboxLabel = "", checkboxDefault = false, confirmLabel = "Confirm" }) {
  return new Promise((resolve) => {
    confirmState = resolve;
    $("#confirmTitle").textContent = title;
    $("#confirmText").textContent = text;
    const wrap = $("#confirmCheckWrap");
    const check = $("#confirmCheck");
    if (checkboxLabel) {
      wrap.hidden = false;
      $("#confirmCheckLabel").textContent = checkboxLabel;
      check.checked = checkboxDefault;
    } else {
      wrap.hidden = true;
      check.checked = false;
    }
    $("#confirmYes").textContent = confirmLabel;
    showModal("confirmModal");
  });
}

function resolveConfirm(ok) {
  if (!confirmState) return;
  const checked = $("#confirmCheck").checked;
  const fn = confirmState;
  confirmState = null;
  hideModal("confirmModal");
  fn({ ok, checked });
}

/* ---------------------------------------------------------------- modals */

function showModal(id) { $(`#${id}`).hidden = false; }
function hideModal(id) {
  const el = $(`#${id}`);
  if (el) el.hidden = true;
  if (id === "playerModal") stopPlayer();
}

function anyModalOpen() {
  return ["settingsModal", "playerModal", "confirmModal"].some((id) => !$(`#${id}`).hidden);
}

/* ---------------------------------------------------------------- player */

function openPlayer(file, title) {
  if (!file) return;
  const video = $("#player");
  $("#playerTitle").textContent = title || file;
  const link = $("#playerDownload");
  link.href = `/media/${encodeURIComponent(file)}`;
  link.setAttribute("download", file);
  video.src = `/media/${encodeURIComponent(file)}`;
  showModal("playerModal");
  video.play().catch(() => {});
}

function stopPlayer() {
  const video = $("#player");
  try { video.pause(); } catch { /* ignore */ }
  video.removeAttribute("src");
  video.load();
}

/* ----------------------------------------------------------------- jobs */

const ACTION_BUTTONS = [
  { act: "cancel", label: "Cancel", cls: "btn icon" },
  { act: "retry", label: "Retry", cls: "btn icon" },
  { act: "watch", label: "Watch", cls: "btn icon" },
  { act: "log", label: "Log", cls: "btn icon" },
  { act: "copy", label: "Copy link", cls: "btn icon" },
  { act: "delete", label: "Delete", cls: "btn icon danger-text" },
];

function createJobEl(job) {
  const card = document.createElement("article");
  card.className = "job";
  card.dataset.id = job.id;

  const left = document.createElement("div");
  left.className = "job-left";

  const titleRow = document.createElement("div");
  titleRow.className = "job-title-row";
  const chip = document.createElement("span");
  chip.className = "chip";
  const title = document.createElement("span");
  title.className = "job-title";
  titleRow.append(chip, title);

  const sub = document.createElement("div");
  sub.className = "job-sub";

  const bar = document.createElement("div");
  bar.className = "bar";
  const fill = document.createElement("div");
  fill.className = "bar-fill";
  bar.appendChild(fill);

  const foot = document.createElement("div");
  foot.className = "job-foot";
  const stage = document.createElement("span");
  stage.className = "stage";
  const stats = document.createElement("span");
  stats.className = "stats";
  foot.append(stage, stats);

  const err = document.createElement("div");
  err.className = "job-error";
  err.hidden = true;

  left.append(titleRow, sub, bar, foot, err);

  const actions = document.createElement("div");
  actions.className = "job-actions";
  const buttons = {};
  for (const spec of ACTION_BUTTONS) {
    const b = document.createElement("button");
    b.type = "button";
    b.className = spec.cls;
    b.dataset.act = spec.act;
    b.textContent = spec.label;
    actions.appendChild(b);
    buttons[spec.act] = b;
  }

  const log = document.createElement("pre");
  log.className = "job-log";
  log.hidden = true;

  card.append(left, actions, log);
  card._refs = { chip, title, sub, bar, fill, stage, stats, err, buttons, log };
  return card;
}

function updateJobEl(card, job) {
  const r = card._refs;
  card.classList.toggle("running", job.status === "running");
  card.classList.toggle("done", job.status === "done");
  card.classList.toggle("failed", job.status === "failed");
  card.classList.toggle("cancelled", job.status === "cancelled" || job.status === "interrupted");

  r.chip.className = `chip ${job.status}`;
  r.chip.textContent = job.status;

  r.title.textContent = job.title || job.stem || "Untitled";
  r.title.title = job.title || job.link;
  r.sub.textContent = job.link;
  r.sub.title = job.link;

  const pct = job.total > 0 ? Math.min(100, Math.round((job.done / job.total) * 100)) : 0;
  const inDownload = job.status === "running" && job.stage === "download" && job.total > 0;
  const indeterminate = job.status === "running" && !inDownload;

  r.bar.classList.toggle("indeterminate", indeterminate);
  if (indeterminate) {
    r.fill.style.width = "35%";
  } else if (job.status === "done") {
    r.fill.style.width = "100%";
  } else {
    r.fill.style.width = `${pct}%`;
  }

  if (job.status === "running") {
    r.stage.textContent = job.stage_label || "working";
    if (inDownload) {
      const speed = job.speed ? `${fmtBytes(job.speed)}/s` : "";
      const eta = job.eta ? `eta ${fmtEta(job.eta)}` : "";
      r.stats.textContent = [`${job.done}/${job.total} (${pct}%)`, speed, eta].filter(Boolean).join(" · ");
    } else if (job.stage === "mux") {
      r.stats.textContent = "remuxing, no re-encode";
    } else {
      r.stats.textContent = "";
    }
  } else if (job.status === "queued") {
    r.stage.textContent = "waiting in line";
    r.stats.textContent = "";
  } else if (job.status === "done") {
    r.stage.textContent = "complete";
    r.stats.textContent = `${fmtElapsed(job.started, job.finished)}${job.bytes ? ` · ${fmtBytes(job.bytes)} downloaded` : ""}`;
  } else if (job.status === "cancelled") {
    r.stage.textContent = "cancelled";
    r.stats.textContent = fmtElapsed(job.started, job.finished);
  } else if (job.status === "interrupted") {
    r.stage.textContent = "interrupted";
    r.stats.textContent = "";
  } else {
    r.stage.textContent = "failed";
    r.stats.textContent = fmtElapsed(job.started, job.finished);
  }

  if (job.error && (job.status === "failed" || job.status === "interrupted")) {
    r.err.hidden = false;
    r.err.textContent = job.error;
  } else {
    r.err.hidden = true;
    r.err.textContent = "";
  }

  const b = r.buttons;
  b.cancel.hidden = !(job.status === "queued" || job.status === "running");
  b.retry.hidden = !(job.status === "failed" || job.status === "cancelled" || job.status === "interrupted");
  b.watch.hidden = !job.file;
  b.copy.hidden = false;
  b.delete.hidden = job.status === "running";
  b.log.hidden = false;
  b.log.textContent = r.log.hidden ? "Log" : "Hide log";
}

function isVisible(job) {
  switch (state.filter) {
    case "active": return job.status === "queued" || job.status === "running";
    case "done": return job.status === "done";
    case "failed": return ["failed", "cancelled", "interrupted"].includes(job.status);
    default: return true;
  }
}

function renderJobs() {
  const container = $("#jobs");
  const seen = new Set();
  let visibleCount = 0;

  for (const id of state.order) {
    const job = state.jobs.get(id);
    if (!job) continue;
    seen.add(id);
    let card = container.querySelector(`[data-id="${id}"]`);
    if (!card) {
      card = createJobEl(job);
      container.appendChild(card);
    }
    updateJobEl(card, job);
    const show = isVisible(job);
    card.hidden = !show;
    if (show) visibleCount++;
  }

  for (const card of $$(".job", container)) {
    if (!seen.has(card.dataset.id)) card.remove();
  }

  // enforce order
  for (const id of state.order) {
    const card = container.querySelector(`[data-id="${id}"]`);
    if (card) container.appendChild(card);
  }

  $("#jobsEmpty").hidden = visibleCount > 0;
  const running = state.order.filter((id) => state.jobs.get(id)?.status === "running").length;
  const queued = state.order.filter((id) => state.jobs.get(id)?.status === "queued").length;
  const parts = [];
  if (running) parts.push(`${running} running`);
  if (queued) parts.push(`${queued} waiting`);
  $("#jobsSummary").textContent = parts.join(" · ");
}

function applyJobs(list) {
  const incoming = new Map();
  for (const job of list) incoming.set(job.id, job);
  state.jobs = incoming;
  const order = [];
  for (const job of list) order.push(job.id);
  // keep stable order for entries already shown, append new ones
  const kept = state.order.filter((id) => incoming.has(id));
  for (const id of order) if (!kept.includes(id)) kept.push(id);
  state.order = kept;
  renderJobs();
}

async function jobAction(id, act) {
  const job = state.jobs.get(id);
  if (!job) return;
  if (act === "cancel") {
    const res = await api(`/api/jobs/${id}/cancel`, { method: "POST" });
    if (!res.ok) toast(res.data?.message || "could not cancel", "err");
    else toast("Cancel requested");
  } else if (act === "retry") {
    const res = await api(`/api/jobs/${id}/retry`, { method: "POST" });
    if (!res.ok) toast(res.data?.message || "could not retry", "err");
    else toast("Back in line");
  } else if (act === "watch") {
    openPlayer(job.file, job.title || job.stem);
  } else if (act === "copy") {
    try {
      await navigator.clipboard.writeText(job.link);
      toast("Link copied");
    } catch {
      toast("Copy failed", "err");
    }
  } else if (act === "log") {
    toggleLog(id);
  } else if (act === "delete") {
    const { ok, checked } = await openConfirm({
      title: "Delete this download?",
      text: job.title || job.stem || job.link,
      checkboxLabel: "Also delete files on disk",
      checkboxDefault: Boolean(job.file),
      confirmLabel: "Delete",
    });
    if (!ok) return;
    const res = await api(`/api/jobs/${id}?files=${checked ? 1 : 0}`, { method: "DELETE" });
    if (!res.ok) { toast(res.data?.message || "could not delete", "err"); return; }
    toast("Deleted");
    if (state.openLogs.has(id)) toggleLog(id, false);
    state.order = state.order.filter((x) => x !== id);
    state.jobs.delete(id);
    renderJobs();
    loadMedia();
  }
}

async function toggleLog(id, force) {
  const card = $(`[data-id="${id}"]`);
  if (!card) return;
  const log = card._refs.log;
  const show = force === undefined ? log.hidden : force;
  log.hidden = !show;
  card._refs.buttons.log.textContent = show ? "Hide log" : "Log";
  if (show) {
    state.openLogs.add(id);
    await refreshLog(id);
    if (!state.logTimers.has(id)) {
      state.logTimers.set(id, setInterval(() => refreshLog(id), 2500));
    }
  } else {
    state.openLogs.delete(id);
    const timer = state.logTimers.get(id);
    if (timer) { clearInterval(timer); state.logTimers.delete(id); }
  }
}

async function refreshLog(id) {
  const card = $(`[data-id="${id}"]`);
  if (!card || card._refs.log.hidden) return;
  const res = await api(`/api/jobs/${id}/log`);
  if (!res.ok) return;
  const log = card._refs.log;
  const atBottom = log.scrollTop + log.clientHeight >= log.scrollHeight - 30;
  log.textContent = res.data.log || "(empty)";
  if (atBottom) log.scrollTop = log.scrollHeight;
}

/* --------------------------------------------------------------- media */

async function loadMedia() {
  const res = await api("/api/media");
  if (!res.ok) return;
  state.media = res.data.files || [];
  renderMedia();
}

function renderMedia() {
  const box = $("#media");
  box.textContent = "";
  $("#mediaSummary").textContent = state.media.length ? `${state.media.length} file(s)` : "";
  $("#mediaEmpty").hidden = state.media.length > 0;

  for (const file of state.media) {
    const card = document.createElement("div");
    card.className = "media-card";

    const name = document.createElement("div");
    name.className = "media-name";
    name.textContent = file.name;

    const meta = document.createElement("div");
    meta.className = "media-meta";
    meta.textContent = `${fmtBytes(file.size)} · ${fmtDate(file.mtime)}`;

    const actions = document.createElement("div");
    actions.className = "media-actions";

    const watch = document.createElement("button");
    watch.type = "button";
    watch.className = "btn small";
    watch.textContent = "Watch";
    watch.addEventListener("click", () => openPlayer(file.name, file.name));

    const del = document.createElement("button");
    del.type = "button";
    del.className = "btn ghost small";
    del.textContent = "Delete";
    del.addEventListener("click", async () => {
      const { ok } = await openConfirm({
        title: "Delete file?",
        text: file.name,
        confirmLabel: "Delete",
      });
      if (!ok) return;
      const res = await api(`/api/media/${encodeURIComponent(file.name)}`, { method: "DELETE" });
      if (!res.ok) { toast(res.data?.error || "could not delete", "err"); return; }
      toast("File deleted");
      loadMedia();
    });

    actions.append(watch, del);
    card.append(name, meta, actions);
    box.appendChild(card);
  }
}

/* -------------------------------------------------------------- settings */

function fillSettingsForm(settings) {
  if (!settings) return;
  $$("#settingsMode button").forEach((b) => b.classList.toggle("active", b.dataset.mode === settings.mode));
  $("#setMaxJobs").value = settings.max_jobs;
  $("#setWorkers").value = settings.workers;
  $("#setOutDir").value = settings.out_dir;
  $("#setDelete").checked = settings.delete_segments;
  $("#setFfmpegTimeout").value = settings.ffmpeg_timeout;
  $("#setAndroid").checked = settings.android;
  $("#setSkipNoCookie").checked = settings.skip_nocookie;
}

function applySettingsToBar(settings) {
  $$("#modeToggle button").forEach((b) => b.classList.toggle("active", b.dataset.mode === settings.mode));
  $("#maxJobsField").hidden = settings.mode !== "concurrent";
  $("#maxJobs").value = settings.max_jobs;
}

async function saveSettings() {
  const payload = {
    mode: $("#settingsMode button.active")?.dataset.mode || state.settings.mode,
    max_jobs: Number($("#setMaxJobs").value) || state.settings.max_jobs,
    workers: Number($("#setWorkers").value) || state.settings.workers,
    out_dir: $("#setOutDir").value.trim() || state.settings.out_dir,
    delete_segments: $("#setDelete").checked,
    ffmpeg_timeout: Number($("#setFfmpegTimeout").value) || state.settings.ffmpeg_timeout,
    android: $("#setAndroid").checked,
    skip_nocookie: $("#setSkipNoCookie").checked,
  };
  const res = await api("/api/settings", { method: "POST", body: JSON.stringify(payload) });
  if (!res.ok) { toast("Could not save settings", "err"); return; }
  state.settings = res.data.settings;
  applySettingsToBar(state.settings);
  hideModal("settingsModal");
  toast("Settings saved");
}

async function patchSettings(patch) {
  const res = await api("/api/settings", { method: "POST", body: JSON.stringify(patch) });
  if (!res.ok) { toast("Could not update settings", "err"); return; }
  state.settings = res.data.settings;
  applySettingsToBar(state.settings);
}

/* ----------------------------------------------------------------- poll */

async function tick() {
  try {
    const res = await api("/api/state");
    if (!res.ok) { setOnline(false); return; }
    setOnline(true);
    state.settings = res.data.settings;
    applySettingsToBar(state.settings);
    applyJobs(res.data.jobs || []);
    const doneNow = (res.data.jobs || []).filter((j) => j.status === "done").length;
    if (doneNow !== (state._doneCount || 0)) {
      state._doneCount = doneNow;
      loadMedia();
    }
  } catch {
    setOnline(false);
  }
}

/* ------------------------------------------------------------------ init */

function addLinks() {
  const raw = $("#linksInput").value;
  const links = raw.split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
  if (!links.length) { toast("Add at least one link", "err"); return; }
  const btn = $("#addBtn");
  btn.disabled = true;
  api("/api/jobs", { method: "POST", body: JSON.stringify({ links }) })
    .then((res) => {
      if (!res.ok) { toast("Could not add links", "err"); return; }
      const created = (res.data.created || []).length;
      const skipped = (res.data.skipped || []).length;
      toast(`Added ${created} link(s)${skipped ? `, skipped ${skipped} duplicate(s)` : ""}`, "ok");
      $("#linksInput").value = "";
      updateLinkCount();
      tick();
    })
    .catch(() => toast("Could not add links", "err"))
    .finally(() => { btn.disabled = false; });
}

function updateLinkCount() {
  const n = $("#linksInput").value.split(/\r?\n/).filter((s) => s.trim()).length;
  $("#linkCount").textContent = `${n} link${n === 1 ? "" : "s"}`;
}

function wire() {
  $("#settingsBtn").addEventListener("click", () => {
    fillSettingsForm(state.settings);
    showModal("settingsModal");
  });
  $("#saveSettings").addEventListener("click", saveSettings);

  $$("#settingsMode button").forEach((b) => b.addEventListener("click", () => {
    $$("#settingsMode button").forEach((x) => x.classList.toggle("active", x === b));
  }));

  $$("#modeToggle button").forEach((b) => b.addEventListener("click", () => patchSettings({ mode: b.dataset.mode })));

  $("#maxJobs").addEventListener("change", (e) => {
    const v = Math.max(1, Math.min(16, Number(e.target.value) || 1));
    e.target.value = v;
    patchSettings({ max_jobs: v });
  });

  $("#addBtn").addEventListener("click", addLinks);
  $("#linksInput").addEventListener("input", updateLinkCount);
  $("#linksInput").addEventListener("keydown", (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key === "Enter") addLinks();
  });

  $("#clearBtn").addEventListener("click", async () => {
    const { ok } = await openConfirm({ title: "Clear finished jobs?", text: "Records only. Files are kept.", confirmLabel: "Clear" });
    if (!ok) return;
    await api("/api/jobs/clear", { method: "POST" });
    tick();
  });

  $$("#filters button").forEach((b) => b.addEventListener("click", () => {
    state.filter = b.dataset.filter;
    $$("#filters button").forEach((x) => x.classList.toggle("active", x === b));
    renderJobs();
  }));

  $("#jobs").addEventListener("click", (e) => {
    const btn = e.target.closest("button[data-act]");
    if (!btn) return;
    const card = btn.closest(".job");
    if (!card) return;
    jobAction(card.dataset.id, btn.dataset.act);
  });

  $("#refreshMedia").addEventListener("click", loadMedia);

  $$("[data-close]").forEach((b) => b.addEventListener("click", () => hideModal(b.dataset.close)));
  $$(".modal-backdrop").forEach((backdrop) => backdrop.addEventListener("mousedown", (e) => {
    if (e.target === backdrop && backdrop.id !== "confirmModal") hideModal(backdrop.id);
  }));

  $("#confirmYes").addEventListener("click", () => resolveConfirm(true));
  $("#confirmNo").addEventListener("click", () => resolveConfirm(false));

  document.addEventListener("keydown", (e) => {
    if (e.key !== "Escape") return;
    if (!$("#playerModal").hidden) { hideModal("playerModal"); return; }
    if (!$("#settingsModal").hidden) { hideModal("settingsModal"); return; }
    if (!$("#confirmModal").hidden) resolveConfirm(false);
  });

  // drag and drop a .txt list of links
  const zone = $("#dropzone");
  ["dragenter", "dragover"].forEach((ev) => zone.addEventListener(ev, (e) => {
    e.preventDefault();
    zone.classList.add("drag");
  }));
  ["dragleave", "drop"].forEach((ev) => zone.addEventListener(ev, (e) => {
    e.preventDefault();
    zone.classList.remove("drag");
  }));
  zone.addEventListener("drop", async (e) => {
    const file = e.dataTransfer?.files?.[0];
    if (!file) return;
    const text = await file.text();
    const existing = $("#linksInput").value.trim();
    $("#linksInput").value = (existing ? existing + "\n" : "") + text.trim();
    updateLinkCount();
    toast(`Loaded ${file.name}`);
  });
}

wire();
updateLinkCount();
loadMedia();
tick();
setInterval(tick, 1000);
