"use strict";

const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];

/** Baut Elemente nur über Eigenschaften und Text, nie über HTML-Strings (Titel stammen aus dem Netz). */
function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (key === "data") Object.assign(node.dataset, value);
    else if (key === "class") node.className = value;
    else node[key] = value;
  }
  node.append(...children.filter((child) => child !== null && child !== undefined));
  return node;
}

async function api(path, method = "GET", body) {
  const headers = { "X-Requested-With": "klangdock" };
  if (body !== undefined) headers["Content-Type"] = "application/json";
  let response;
  try {
    response = await fetch(path, { method, headers, body: body === undefined ? undefined : JSON.stringify(body) });
  } catch {
    throw new Error("Server nicht erreichbar");
  }
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : `Fehler ${response.status}`);
  return data;
}

/* ---------- Theme ---------- */
function setTheme(theme, store) {
  document.documentElement.dataset.theme = theme;
  for (const button of $$("[data-theme-choice]")) button.setAttribute("aria-pressed", String(button.dataset.themeChoice === theme));
  if (store) try { localStorage.setItem("klangdock-theme", theme); } catch { /* Speicher gesperrt */ }
}
for (const button of $$("[data-theme-choice]")) button.addEventListener("click", () => setTheme(button.dataset.themeChoice, true));
setTheme(document.documentElement.dataset.theme, false);

/* ---------- Navigation ---------- */
function showView() {
  const views = $$(".view").map((view) => view.dataset.view);
  const wanted = location.hash.slice(1);
  const active = views.includes(wanted) ? wanted : "downloads";
  for (const view of $$(".view")) view.hidden = view.dataset.view !== active;
  for (const link of $$(".tabs a")) {
    if (link.hash === `#${active}`) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  if (active === "log") scrollLog(true);
  if (active === "accounts") refreshStatus();
}
window.addEventListener("hashchange", showView);

/* ---------- Systemstatus ---------- */
const bytes = (value) => {
  const units = ["B", "KB", "MB", "GB", "TB"];
  let index = 0;
  while (value >= 1024 && index < units.length - 1) { value /= 1024; index += 1; }
  return `${value.toLocaleString("de-CH", { maximumFractionDigits: value < 10 && index ? 1 : 0 })} ${units[index]}`;
};
function setStatus(id, level, detail) {
  const node = $(`#status-${id}`);
  node.dataset.level = level;
  $(".detail", node).textContent = detail;
}
async function refreshStatus() {
  let status;
  try { status = await api("/api/status"); } catch (error) {
    setStatus("target", "bad", error.message);
    return;
  }
  const { target, ffmpeg, versions } = status;
  let detail = target.message;
  if (target.ok) {
    const kind = target.is_network ? `Netzlaufwerk (${target.filesystem})` : `Lokales Dateisystem (${target.filesystem || "unbekannt"})`;
    detail = `${target.message}. ${kind}, ${bytes(target.free_bytes)} frei`;
  }
  setStatus("target", target.ok ? "ok" : "bad", detail);
  setStatus("ffmpeg", ffmpeg.ok ? "ok" : "bad", ffmpeg.ok ? `Version ${ffmpeg.version}` : "Fehlt im Container");
  $("#footer").textContent = `Klangdock ${status.app_version} · yt-dlp ${versions["yt-dlp"]} · spotdl ${versions.spotdl} · ${status.archive_count} Einträge im Archiv`;
  renderAccounts(status.accounts);
}

/* ---------- Aufträge ---------- */
const SOURCES = { youtube: "YouTube", soundcloud: "SoundCloud", spotify: "Spotify" };
const TRACK_STATES = {
  pending: ["Wartet", ""], searching: ["Sucht", "active"], downloading: ["Lädt", "active"], converting: ["Konvertiert", "active"],
  saving: ["Speichert", "active"], done: ["Fertig", "ok"], skipped: ["Übersprungen", ""], failed: ["Fehler", "bad"], cancelled: ["Abgebrochen", "warn"],
};
const JOB_STATES = {
  queued: ["In der Warteschlange", ""], reading: ["Link wird gelesen", "active"], running: ["Läuft", "active"], waiting: ["Pause", "active"],
  done: ["Fertig", "ok"], partial: ["Teilweise fertig", "warn"], failed: ["Fehlgeschlagen", "bad"], cancelled: ["Abgebrochen", "warn"],
};
const ACTIVE = new Set(["queued", "reading", "running", "waiting"]);
const jobs = new Map();

const badge = ([label, tone]) => el("span", { class: "badge", data: { tone } }, label);

function trackNode(track) {
  const main = el("div", { class: "track-main" }, track.title);
  let sub = track.message || (track.state === "done" ? track.file : "");
  if (track.state === "downloading") {
    sub = `${Math.round(track.percent)} %${track.speed ? `, ${bytes(track.speed)}/s` : ""}`;
    main.append(el("progress", { max: 100, value: track.percent }));
  }
  if (sub) main.append(el("span", { class: "track-sub" }, sub));
  return el("li", { class: "track" }, el("span", { class: "track-no" }, String(track.index + 1)), main, badge(TRACK_STATES[track.state]));
}

function jobMeta(job) {
  const { counts, total } = job;
  const parts = [SOURCES[job.source], `${job.format.toUpperCase()}${["flac", "wav"].includes(job.format) ? "" : ` ${bitrateLabel(job.bitrate)}`}`];
  if (total) parts.push(`${counts.done} von ${total} geladen`);
  if (counts.skipped) parts.push(`${counts.skipped} übersprungen`);
  if (counts.failed) parts.push(`${counts.failed} fehlgeschlagen`);
  return parts.join(" · ");
}

function fillHead(entry) {
  const { job, nodes } = entry;
  nodes.title.textContent = job.title;
  nodes.meta.textContent = jobMeta(job);
  nodes.badge.replaceChildren(badge(JOB_STATES[job.state]));
  const finished = job.counts.done + job.counts.skipped + job.counts.failed;
  nodes.progress.hidden = !ACTIVE.has(job.state) || !job.total;
  nodes.progress.max = job.total || 1;
  nodes.progress.value = finished;
  nodes.message.textContent = job.state === "reading" ? "" : job.message;
  nodes.message.hidden = !nodes.message.textContent;
  nodes.message.classList.toggle("is-bad", !ACTIVE.has(job.state));
  nodes.cancel.hidden = !ACTIVE.has(job.state);
  nodes.retry.hidden = ACTIVE.has(job.state) || !(job.counts.failed || job.counts.cancelled || !job.total);
  nodes.count.textContent = job.total === 1 ? "1 Track" : `${job.total} Tracks`;
}

function renderJob(job, atTop) {
  let entry = jobs.get(job.id);
  if (!entry) {
    const nodes = {
      title: el("div", { class: "job-title" }), meta: el("div", { class: "job-meta" }), badge: el("div"),
      progress: el("progress", { class: "job-progress" }), message: el("p", { class: "job-message" }),
      cancel: el("button", { type: "button", onclick: () => jobAction(job.id, "cancel") }, "Abbrechen"),
      retry: el("button", { type: "button", onclick: () => jobAction(job.id, "retry") }, "Offene Tracks erneut laden"),
      count: el("summary"), tracks: el("ol", { class: "tracks" }),
    };
    nodes.details = el("details", { open: true }, nodes.count, nodes.tracks);
    const card = el("article", { class: "card job" },
      el("div", { class: "job-head" }, el("div", {}, nodes.title, nodes.meta), nodes.badge, nodes.progress, nodes.message,
        el("div", { class: "button-row" }, nodes.cancel, nodes.retry)),
      nodes.details);
    entry = { job, nodes, card };
    jobs.set(job.id, entry);
    if (atTop) $("#jobs").prepend(card); else $("#jobs").append(card);
  }
  entry.job = job;
  entry.nodes.tracks.replaceChildren(...job.tracks.map(trackNode));
  entry.nodes.details.hidden = !job.tracks.length;
  fillHead(entry);
  updateJobList();
}

function updateJobList() {
  $("#no-jobs").hidden = jobs.size > 0;
  $("#clear-jobs").hidden = ![...jobs.values()].some(({ job }) => !ACTIVE.has(job.state));
}
function replaceJobs(list) {
  jobs.clear();
  $("#jobs").replaceChildren();
  for (const job of list) renderJob(job, false);
  updateJobList();
}
async function jobAction(id, action) {
  const entry = jobs.get(id);
  try { await api(`/api/jobs/${id}/${action}`, "POST"); } catch (error) {
    entry.nodes.message.textContent = error.message;
    entry.nodes.message.hidden = false;
  }
}
$("#clear-jobs").addEventListener("click", () => api("/api/jobs", "DELETE").catch((error) => showJobErrors([error.message])));

function showJobErrors(messages) {
  const box = $("#job-errors");
  box.replaceChildren(...messages.map((message) => el("li", {}, message)));
  box.hidden = !messages.length;
}
$("#job-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const button = $("button[type=submit]", event.target);
  const urls = $("#urls").value.split(/\s+/).filter(Boolean);
  if (!urls.length) return;
  if (urls.length > 50) { showJobErrors(["Höchstens 50 Links auf einmal"]); return; }
  button.disabled = true;
  try {
    const result = await api("/api/jobs", "POST", {
      urls, output_format: $("#job-format").value, bitrate: $("#job-bitrate").value, ignore_archive: $("#job-force").checked,
    });
    showJobErrors(result.errors.map(({ url, message }) => `${url}: ${message}`));
    // Fehlerhafte Links bleiben zum Korrigieren stehen.
    $("#urls").value = result.errors.map(({ url }) => url).join("\n");
    if (result.created.length) $("#job-force").checked = false;
  } catch (error) {
    showJobErrors([error.message]);
  } finally {
    button.disabled = false;
  }
});

/* ---------- Live-Verbindung ---------- */
function connect() {
  const events = new EventSource("/api/events");
  const on = (name, handler) => events.addEventListener(name, (event) => handler(JSON.parse(event.data)));
  events.onopen = () => { setStatus("live", "ok", "Verbunden"); refreshStatus(); };
  events.onerror = () => {
    setStatus("live", "bad", "Getrennt, neuer Versuch läuft");
    if (events.readyState === EventSource.CLOSED) setTimeout(connect, 5000);
  };
  on("snapshot", (data) => {
    replaceJobs(data.jobs);
    $("#log-lines").replaceChildren();
    data.logs.forEach(addLog);
    scrollLog(true);
  });
  on("jobs", (data) => replaceJobs(data.jobs));
  on("job", (job) => { renderJob(job, true); if (!ACTIVE.has(job.state)) refreshStatus(); });
  on("job_state", (summary) => {
    const entry = jobs.get(summary.id);
    if (entry) { Object.assign(entry.job, summary); fillHead(entry); }
  });
  on("track", ({ job: id, track, counts }) => {
    const entry = jobs.get(id);
    if (!entry) return;
    entry.job.tracks[track.index] = track;
    entry.job.counts = counts;
    entry.nodes.tracks.children[track.index]?.replaceWith(trackNode(track));
    fillHead(entry);
  });
  on("log", (line) => { const follow = logAtEnd(); addLog(line); if (follow) scrollLog(true); });
}

/* ---------- Protokoll ---------- */
const logBox = $("#log-lines");
const logAtEnd = () => logBox.scrollHeight - logBox.scrollTop - logBox.clientHeight < 40;
function scrollLog(force) { if (force) logBox.scrollTop = logBox.scrollHeight; }
function addLog({ time, level, message }) {
  logBox.append(el("li", { data: { log: level } }, el("time", {}, new Date(time * 1000).toLocaleTimeString("de-CH")), message));
  while (logBox.children.length > 500) logBox.firstChild.remove();
}
$("#log-problems").addEventListener("change", (event) => { logBox.classList.toggle("only-problems", event.target.checked); scrollLog(true); });

/* ---------- Einstellungen ---------- */
const settingsForm = $("#settings-form");
let options = null;
const bitrateLabel = (value) => (value === "auto" ? "beste Qualität" : `${parseInt(value, 10)} kbit/s`);

function fillSelect(select, values, label = (value) => value) {
  select.replaceChildren(...values.map((value) => el("option", { value }, label(value))));
}
function syncBitrate(format, bitrate) {
  const lossless = options.lossless.includes(format.value);
  bitrate.disabled = lossless;
  bitrate.title = lossless ? "FLAC und WAV haben keine Bitrate" : "";
}
function fillSettings(settings) {
  for (const field of $$("[name]", settingsForm)) {
    const value = settings[field.name];
    if (field.type === "checkbox") field.checked = value; else field.value = value;
  }
  $("#job-format").value = settings.output_format;
  $("#job-bitrate").value = settings.bitrate;
  syncBitrate($("#job-format"), $("#job-bitrate"));
  syncBitrate(settingsForm.elements.output_format, settingsForm.elements.bitrate);
  syncPreset();
  updatePreview();
}
function syncPreset() {
  const current = settingsForm.elements.filename_template.value;
  $("#template-preset").value = options.templates.some(({ template }) => template === current) ? current : "";
}
let previewTimer = 0;
let previewRun = 0;
function schedulePreview() { clearTimeout(previewTimer); previewTimer = setTimeout(updatePreview, 150); }
async function updatePreview() {
  const fields = settingsForm.elements;
  const run = ++previewRun;
  const list = $("#template-preview");
  let lines;
  try {
    const { names } = await api("/api/naming/preview", "POST", {
      template: fields.filename_template.value, output_format: fields.output_format.value, name_case: fields.name_case.value,
      name_ascii: fields.name_ascii.checked, name_spaces: fields.name_spaces.value,
    });
    lines = names.map((name) => {
      const cut = name.lastIndexOf("/") + 1;
      return el("li", {}, el("span", { class: "folder" }, name.slice(0, cut)), name.slice(cut));
    });
  } catch (error) {
    lines = [el("li", { class: "invalid" }, error.message)];
  }
  if (run === previewRun) list.replaceChildren(...lines);
}

async function loadSettings() {
  const data = await api("/api/config");
  options = data.options;
  for (const select of [$("#job-format"), settingsForm.elements.output_format]) fillSelect(select, options.formats, (value) => value.toUpperCase());
  for (const select of [$("#job-bitrate"), settingsForm.elements.bitrate]) fillSelect(select, options.bitrates, bitrateLabel);
  $("#rate-presets").replaceChildren(...options.rate_presets.filter(Boolean).map((value) => el("option", { value })));
  $("#template-preset").replaceChildren(
    ...options.templates.map(({ label, template }) => el("option", { value: template }, label)), el("option", { value: "" }, "Eigene Vorlage"));
  $("#template-fields").replaceChildren(...Object.entries(options.fields).filter(([name]) => name !== "ext").map(([name, label]) =>
    el("button", { type: "button", title: label, onclick: () => insertField(name) }, `{${name}}`)));
  fillSettings(data.settings);
}
function insertField(name) {
  const input = settingsForm.elements.filename_template;
  const token = { track: "{track:02d}", position: "{position:03d}" }[name] || `{${name}}`;
  // Hinter ".{ext}" gehört nichts mehr hin.
  const end = input.value.endsWith(".{ext}") ? input.value.length - 6 : input.value.length;
  input.setRangeText(token, Math.min(input.selectionStart, end), Math.min(input.selectionEnd, end), "end");
  input.focus();
  syncPreset();
  updatePreview();
}
$("#template-preset").addEventListener("change", (event) => {
  if (event.target.value) settingsForm.elements.filename_template.value = event.target.value;
  updatePreview();
});
$("#job-format").addEventListener("change", (event) => syncBitrate(event.target, $("#job-bitrate")));
settingsForm.addEventListener("input", (event) => {
  $("#settings-message").textContent = "";
  if (event.target.name === "filename_template") syncPreset();
  if (event.target.name === "output_format") syncBitrate(event.target, settingsForm.elements.bitrate);
  if (/^(filename_template|output_format|name_)/.test(event.target.name)) schedulePreview();
});
settingsForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  const message = $("#settings-message");
  const changes = {};
  for (const field of $$("[name]", settingsForm)) {
    changes[field.name] = field.type === "checkbox" ? field.checked : field.type === "number" ? field.valueAsNumber : field.value;
  }
  try {
    if (Object.values(changes).some(Number.isNaN)) throw new Error("Bitte alle Zahlenfelder ausfüllen");
    const { settings } = await api("/api/config", "PUT", changes);
    fillSettings(settings);
    message.className = "is-ok";
    message.textContent = "Gespeichert. Gilt für neue Aufträge.";
  } catch (error) {
    message.className = "is-bad";
    message.textContent = error.message;
  }
});

/* ---------- Konten ---------- */
let browserInfo = { ready: false, url: "", port: "" };
function renderAccounts({ services, browser }) {
  browserInfo = browser;
  const configured = Boolean(browser.url || browser.port);
  const active = [];
  let expired = false;
  for (const card of $$(".account")) {
    const { service } = card.dataset;
    const { logged_in: loggedIn, expired: old, saved_at: savedAt } = services[service];
    if (loggedIn) active.push(SOURCES[service]);
    expired ||= old;
    const state = $("[data-role=state]", card);
    state.textContent = loggedIn ? "Angemeldet" : old ? "Abgelaufen" : "Nicht angemeldet";
    state.dataset.tone = loggedIn ? "ok" : old ? "warn" : "";
    $("[data-role=info]", card).textContent = savedAt
      ? `Gespeichert am ${new Date(savedAt * 1000).toLocaleString("de-CH", { dateStyle: "medium", timeStyle: "short" })}` : "Öffentliche Inhalte funktionieren auch so.";
    $("[data-role=logged-in]", card).hidden = !savedAt;
    $("[data-role=browser-hint]", card).hidden = configured;
    $("[data-action=open-browser]", card).disabled = !configured;
    $("[data-action=import-browser]", card).disabled = !browser.ready;
  }
  setStatus("accounts", expired ? "warn" : active.length ? "ok" : "idle", expired ? "Anmeldung abgelaufen" : active.join(", ") || "Ohne Anmeldung");
}
for (const card of $$(".account")) {
  const { service } = card.dataset;
  const say = (text, good) => {
    const node = $("[data-role=message]", card);
    node.textContent = text;
    node.classList.toggle("is-ok", good === true);
    node.classList.toggle("is-bad", good === false);
  };
  const run = async (button, action) => {
    if (button) button.disabled = true;
    say("Bitte warten");
    try { await action(); } catch (error) { say(error.message, false); } finally {
      if (button) button.disabled = false;
    }
  };
  const update = (accounts, text) => { renderAccounts(accounts); say(text, true); };
  const actions = {
    "open-browser": () => {
      const target = browserInfo.url || `${location.protocol}//${location.hostname}:${browserInfo.port}`;
      window.open(target, "_blank", "noopener");
      // Das Profil entsteht erst beim ersten Start.
      setTimeout(refreshStatus, 3000);
    },
    "import-browser": (button) => run(button, async () => update(await api(`/api/accounts/${service}/browser`, "POST"), "Anmeldung übernommen.")),
    test: (button) => run(button, async () => say((await api(`/api/accounts/${service}/test`, "POST")).message, true)),
    logout: (button) => run(button, async () => update(await api(`/api/accounts/${service}`, "DELETE"), "Abgemeldet und Cookies gelöscht.")),
  };
  card.addEventListener("click", (event) => {
    const button = event.target.closest("[data-action]");
    if (button) actions[button.dataset.action](button);
  });
  $("[data-role=cookie-file]", card).addEventListener("change", (event) => {
    const [file] = event.target.files;
    if (!file) return;
    run(null, async () => {
      if (file.size > 2_000_000) throw new Error("Die Datei ist zu gross für eine cookies.txt");
      update(await api(`/api/accounts/${service}/cookies`, "POST", { cookies: await file.text() }), "Anmeldung gespeichert.");
    }).finally(() => { event.target.value = ""; });
  });
  $("[data-role=token-form]", card)?.addEventListener("submit", (event) => {
    event.preventDefault();
    const input = $("input", event.target);
    run($("button", event.target), async () => {
      update(await api("/api/accounts/soundcloud/token", "POST", { token: input.value }), "Token gespeichert.");
      input.value = "";
    });
  });
}

/* ---------- Start ---------- */
showView();
loadSettings().catch((error) => showJobErrors([`Einstellungen konnten nicht geladen werden: ${error.message}`]));
connect();
setInterval(refreshStatus, 60_000);
