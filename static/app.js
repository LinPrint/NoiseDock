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
  const headers = { "X-Requested-With": "noisedock" };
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
  if (store) try { localStorage.setItem("noisedock-theme", theme); } catch { /* Speicher gesperrt */ }
}
for (const button of $$("[data-theme-choice]")) button.addEventListener("click", () => setTheme(button.dataset.themeChoice, true));
setTheme(document.documentElement.dataset.theme, false);

/* ---------- Navigation ---------- */
const pages = $$(".view").map((view) => view.dataset.view);
let activePage = "overview";
function showView() {
  const wanted = location.hash.slice(1);
  activePage = pages.includes(wanted) ? wanted : "overview";
  for (const view of $$(".view")) view.hidden = view.dataset.view !== activePage;
  for (const link of $$("a[data-page]")) {
    if (link.dataset.page === activePage) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  for (const tabs of $$(".page-tabs")) tabs.hidden = !tabs.dataset.group.split(" ").includes(activePage);
  const tab = $(`.page-tabs a[data-page="${activePage}"]`);
  if (tab) tab.parentElement.scrollLeft = tab.offsetLeft - 60;
  for (const link of $$(".mobile-bar a")) link.setAttribute("aria-current", String(link.dataset.group.split(" ").includes(activePage)));
  window.scrollTo(0, 0);
  if (activePage === "log") scrollLog(true);
  if (activePage === "update") loadUpdate(false);
  if (["accounts", "storage", "overview"].includes(activePage)) refreshStatus();
  if (activePage === "playlists") refreshStatus().then(() => showLibrary(false));
}
window.addEventListener("hashchange", showView);

/** Zahl oder Punkt am Menüeintrag; auf dem Handy zeigt die Kategorie den dringendsten. */
function setBadge(page, tone, text = "", title = "") {
  const badge = $(`[data-badge="${page}"]`);
  badge.textContent = text;
  badge.title = title;
  if (tone) badge.dataset.tone = tone; else delete badge.dataset.tone;
  for (const link of $$(".mobile-bar a")) {
    const all = link.dataset.group.split(" ").map((id) => $(`[data-badge="${id}"]`)).filter((node) => node.dataset.tone);
    const top = ["bad", "warn", "count"].map((level) => all.find((node) => node.dataset.tone === level)).find(Boolean);
    const target = $(".nb", link);
    target.textContent = top?.textContent ?? "";
    if (top) target.dataset.tone = top.dataset.tone; else delete target.dataset.tone;
  }
}

function setRail(on, store) {
  document.body.classList.toggle("rail", on);
  const button = $("#side-toggle");
  button.textContent = on ? "»" : "«";
  button.setAttribute("aria-label", on ? "Menü ausklappen" : "Menü einklappen");
  if (store) try { localStorage.setItem("noisedock-rail", on ? "1" : "0"); } catch { /* Speicher gesperrt */ }
}
$("#side-toggle").addEventListener("click", () => setRail(!document.body.classList.contains("rail"), true));
try { setRail(localStorage.getItem("noisedock-rail") === "1", false); } catch { /* Speicher gesperrt */ }

const navSearch = $("#nav-search");
function filterMenu() {
  const words = navSearch.value.toLowerCase().split(/\s+/).filter(Boolean);
  for (const link of $$(".side-tile a")) {
    const text = `${link.textContent} ${link.dataset.words}`.toLowerCase();
    link.hidden = !words.every((word) => text.includes(word));
  }
  for (const tile of $$(".side-tile")) tile.hidden = !$$("a:not([hidden])", tile).length;
  $(".side-none").hidden = $$(".side-tile:not([hidden])").length > 0;
}
navSearch.addEventListener("input", filterMenu);
navSearch.addEventListener("focus", () => setRail(false, false));
navSearch.addEventListener("keydown", (event) => {
  if (event.key === "Enter") {
    const first = $(".side-tile a:not([hidden])");
    if (first && navSearch.value) location.hash = first.hash;
  }
  if (event.key === "Enter" || event.key === "Escape") { navSearch.value = ""; filterMenu(); navSearch.blur(); }
});
document.addEventListener("keydown", (event) => {
  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "k") { event.preventDefault(); navSearch.focus(); }
});

function askConfirm(title, text, action) {
  const dialog = $("#confirm");
  $("h2", dialog).textContent = title;
  $("p", dialog).textContent = text;
  $("button.primary", dialog).textContent = action;
  dialog.returnValue = "";
  dialog.showModal();
  return new Promise((resolve) => dialog.addEventListener("close", () => resolve(dialog.returnValue === "ok"), { once: true }));
}

/* ---------- Systemstatus ---------- */
const bytes = (value) => {
  const units = ["B", "KB", "MB", "GB", "TB"];
  let index = 0;
  // Ab 1000 zur nächsten Einheit, sonst stünde da "1'023 KB".
  while (value >= 1000 && index < units.length - 1) { value /= 1024; index += 1; }
  return `${value.toLocaleString("de-CH", { maximumFractionDigits: value < 10 && index > 1 ? 1 : 0 })} ${units[index]}`;
};
const speedText = (value) => (value < 1024 ? "0 KB/s" : `${bytes(value)}/s`);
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
  const { locations, ffmpeg, versions, updates } = status;
  const broken = locations.filter((entry) => !entry.status.ok);
  const main = locations.find((entry) => entry.is_default);
  setStatus("target", broken.length ? "bad" : "ok", broken.length ? `${broken[0].name}: ${broken[0].status.message}`
    : `${locations.length === 1 ? "Bereit" : `${locations.length} bereit`}, ${bytes(main.status.free_bytes)} frei`);
  setBadge("storage", broken.length ? "bad" : "", "", broken.map((entry) => entry.name).join(", "));
  drives = status.drives;
  renderLocations(locations);
  setStatus("ffmpeg", ffmpeg.ok ? "ok" : "bad", ffmpeg.ok ? `Version ${ffmpeg.version}` : "Fehlt im Container");
  setStatus("update", updates.length ? "warn" : "ok", updates.length ? `Verfügbar: ${updates.join(", ")}` : `Version ${status.app_version}, yt-dlp ${versions["yt-dlp"]}`);
  setBadge("update", updates.length ? "warn" : "", "", updates.length ? "Update verfügbar" : "");
  const problem = !main.status.ok ? `Speicherort „${main.name}“ ist nicht bereit: ${main.status.message}` : !ffmpeg.ok ? "Downloads sind nicht möglich: ffmpeg fehlt." : "";
  $("#not-ready").textContent = problem;
  $("#not-ready").hidden = !problem;
  $("#footer").textContent = `NoiseDock ${status.app_version} · yt-dlp ${versions["yt-dlp"]} · spotdl ${versions.spotdl}`;
  renderAccounts(status.accounts);
}
$("#check-target").addEventListener("click", async (event) => {
  event.target.disabled = true;
  await refreshStatus();
  event.target.disabled = false;
});

/* ---------- Speicherorte ---------- */
let places = [];
let drives = [];
function renderLocations(locations) {
  const changed = JSON.stringify(places.map(({ id, name }) => [id, name])) !== JSON.stringify(locations.map(({ id, name }) => [id, name]));
  places = locations;
  if (changed) {
    for (const select of $$("[data-locations]")) {
      const before = select.value;
      select.replaceChildren(...places.map(({ id, name }) => el("option", { value: id }, name)));
      select.value = places.some(({ id }) => id === before) ? before : places.find((entry) => entry.is_default).id;
    }
    applyPlace();
  }
  $("#locations").replaceChildren(...places.map((entry) => {
    const { status } = entry;
    const fixed = [entry.output_format && `${entry.output_format.toUpperCase()}${entry.bitrate ? ` ${bitrateLabel(entry.bitrate)}` : ""}`,
      !entry.output_format && entry.bitrate && bitrateLabel(entry.bitrate), entry.fixed_artist && `Künstler: ${entry.fixed_artist}`, entry.filename_template].filter(Boolean);
    const state = el("p", { class: "state-line", data: { level: status.ok ? "ok" : "bad" } }, el("span", { class: "dot" }), el("span", {}, status.message));
    return el("section", { class: "card tile location" },
      el("div", { class: "tile-head" }, el("h2", {}, entry.name), entry.is_default ? badge(["Standard", "active"]) : null), state,
      el("dl", { class: "kv" }, el("dt", {}, "Ordner"), el("dd", { class: "mono" }, status.path),
        el("dt", {}, "Platz"), el("dd", {}, status.total_bytes ? `${bytes(status.free_bytes)} frei, ${status.is_network ? "Netzlaufwerk" : "lokal"} (${status.filesystem || "?"})` : "–"),
        el("dt", {}, "Archiv"), el("dd", {}, `${entry.archived.toLocaleString("de-CH")} Tracks`),
        el("dt", {}, "Fest"), el("dd", {}, fixed.join(", ") || "allgemeine Einstellungen")),
      el("div", { class: "button-row location-foot" },
        el("button", { type: "button", onclick: () => editLocation(entry) }, "Bearbeiten"),
        entry.is_default ? null : el("button", { type: "button", onclick: () => saveLocations(places, entry.id) }, "Als Standard"),
        places.length > 1 ? el("button", { type: "button", class: "danger", onclick: () => removeLocation(entry) }, "Entfernen") : null));
  }));
}
/** Schickt nur gespeicherte Felder zurück, nicht den mitgelieferten Prüfstatus. */
async function putLocations(list, standard) {
  const locations = list.map(({ status, archived, is_default, ...entry }) => entry);
  await api("/api/config", "PUT", { locations, ...(standard ? { default_location: standard } : {}) });
  await refreshStatus();
}
async function saveLocations(list, standard) {
  const message = $("#location-message");
  message.hidden = true;
  try { await putLocations(list, standard); } catch (error) { message.textContent = error.message; message.hidden = false; }
}
async function removeLocation(entry) {
  if (await askConfirm(`„${entry.name}“ entfernen`, "Nur der Eintrag verschwindet. Die Musikdateien im Ordner bleiben erhalten.", "Entfernen")) {
    saveLocations(places.filter(({ id }) => id !== entry.id));
  }
}
const locationDialog = $("#location-dialog");
const locationForm = $("#location-form");
let editing = null;
function editLocation(entry) {
  editing = entry;
  const inputs = locationForm.elements;
  $("h2", locationForm).textContent = entry ? `„${entry.name}“ bearbeiten` : "Speicherort hinzufügen";
  $("[data-role=message]", locationForm).textContent = "";
  const options = drives.map(({ id, path }) => el("option", { value: id }, id ? `${id} (${path})` : `Musikordner (${path})`));
  if (entry && !drives.some(({ id }) => id === entry.drive)) options.push(el("option", { value: entry.drive }, `${entry.drive} (nicht eingehängt)`));
  inputs.drive.replaceChildren(...options);
  for (const name of ["name", "drive", "folder", "output_format", "bitrate", "filename_template", "fixed_artist"]) inputs[name].value = entry?.[name] ?? "";
  locationDialog.showModal();
}
$("#add-location").addEventListener("click", () => editLocation(null));
$("[data-close]", locationForm).addEventListener("click", () => locationDialog.close());
locationForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  const values = Object.fromEntries(new FormData(locationForm));
  values.output_format ||= null;
  values.bitrate ||= null;
  const id = editing?.id ?? Math.random().toString(36).slice(2, 10);
  const next = { ...editing, ...values, id };
  try {
    await putLocations(editing ? places.map((entry) => (entry.id === id ? next : entry)) : [...places, next]);
    locationDialog.close();
  } catch (error) {
    $("[data-role=message]", locationForm).textContent = error.message;
  }
});
/** Übernimmt die festen Vorgaben des gewählten Ortes ins Formular. */
function applyPlace() {
  const place = places.find(({ id }) => id === $("#job-location").value);
  if (!place || !saved) return;
  $("#job-format").value = place.output_format || saved.output_format;
  $("#job-bitrate").value = place.bitrate || saved.bitrate;
  syncBitrate($("#job-format"), $("#job-bitrate"));
}
$("#job-location").addEventListener("change", applyPlace);

/* ---------- Meine Playlists ---------- */
const library = { service: "youtube", cache: {}, run: 0 };
function libraryMessage(text, bad) {
  $("#library-message").textContent = text;
  $("#library-message").className = bad ? "is-bad" : "hint";
}
async function showLibrary(reload) {
  const { service } = library;
  const run = ++library.run;
  for (const button of $$("[data-library]")) button.setAttribute("aria-pressed", String(button.dataset.library === service));
  $("#library-box").hidden = true;
  $("#library-login").hidden = true;
  if (!accountState[service]?.logged_in) {
    libraryMessage(accountState[service]?.expired ? `Die Anmeldung bei ${SOURCES[service]} ist abgelaufen.` : `Du bist bei ${SOURCES[service]} noch nicht angemeldet.`);
    $("#library-login").hidden = false;
    return;
  }
  if (reload) delete library.cache[service];
  if (!library.cache[service]) {
    libraryMessage("Playlists werden geladen");
    try {
      const { playlists } = await api(`/api/accounts/${service}/playlists`);
      library.cache[service] = playlists;
    } catch (error) {
      if (run === library.run) { libraryMessage(error.message, true); $("#library-box").hidden = true; }
      return;
    }
  }
  if (run !== library.run) return;
  libraryMessage("");
  $("#library-all").checked = false;
  $("#library-list").replaceChildren(...library.cache[service].map(({ title, url, count }) => el("li", {}, el("label", { class: "check" },
    el("input", { type: "checkbox", value: url, onchange: syncLibrary }), el("span", {}, title, count ? el("small", {}, `${count} Tracks`) : null)))));
  $("#library-box").hidden = false;
  syncLibrary();
}
const chosen = () => $$("#library-list input:checked").map((input) => input.value);
function syncLibrary() {
  const count = chosen().length;
  $("#library-download").disabled = !count;
  $("#library-download").textContent = count > 1 ? `${count} Playlists herunterladen` : "Ausgewählte herunterladen";
}
for (const button of $$("[data-library]")) button.addEventListener("click", () => { library.service = button.dataset.library; showLibrary(false); });
$("#library-all").addEventListener("change", ({ target }) => { for (const input of $$("#library-list input")) input.checked = target.checked; syncLibrary(); });
$("#library-reload").addEventListener("click", () => showLibrary(true));
$("#library-download").addEventListener("click", async (event) => {
  event.target.disabled = true;
  try {
    const { created, errors } = await api("/api/jobs", "POST", { urls: chosen(), location: $("#library-location").value });
    libraryMessage(errors.length ? errors[0].message : `${created.length === 1 ? "1 Playlist" : `${created.length} Playlists`} gestartet, Fortschritt in der Übersicht`, errors.length > 0);
    for (const input of $$("#library-list input")) input.checked = false;
    $("#library-all").checked = false;
  } catch (error) {
    libraryMessage(error.message, true);
  }
  syncLibrary();
});

/* ---------- Diagramm ---------- */
const SAMPLES = 60;
const SVG = "http://www.w3.org/2000/svg";
const svg = (tag, attributes) => {
  const node = document.createElementNS(SVG, tag);
  for (const [key, value] of Object.entries(attributes)) node.setAttribute(key, value);
  return node;
};
/** Verlauf der letzten Minute, rechts ist jetzt. Skala passt sich dem Spitzenwert an. */
function createChart(box, large) {
  const root = svg("svg", { viewBox: `0 0 ${SAMPLES - 1} 100`, preserveAspectRatio: "none", role: "img" });
  for (const y of large ? [25, 50, 75] : [50]) root.append(svg("line", { class: "grid-line", x1: 0, x2: SAMPLES - 1, y1: y, y2: y }));
  if (large) for (let x = 9; x < SAMPLES - 1; x += 10) root.append(svg("line", { class: "grid-line", x1: x, x2: x, y1: 0, y2: 100 }));
  const area = svg("path", { class: "area" });
  const line = svg("path", { class: "line" });
  const limitLine = svg("line", { class: "limit", x1: 0, x2: SAMPLES - 1 });
  const cross = svg("line", { class: "cross", y1: 0, y2: 100 });
  root.append(area, line, limitLine, cross);
  const scale = el("span", { class: "scale" });
  const limitLabel = el("span", { class: "limit-label" });
  const tip = el("span", { class: "tip", hidden: true });
  box.replaceChildren(root, scale, limitLabel, tip);
  cross.style.display = "none";
  let values = [];
  let pointer = null;

  function showTip() {
    const index = pointer === null ? -1 : Math.round(pointer * (SAMPLES - 1)) - (SAMPLES - values.length);
    const visible = index >= 0 && index < values.length;
    tip.hidden = !visible;
    cross.style.display = visible ? "" : "none";
    if (!visible) return;
    const x = index + SAMPLES - values.length;
    cross.setAttribute("x1", x);
    cross.setAttribute("x2", x);
    const ago = values.length - 1 - index;
    tip.textContent = `${ago ? `vor ${ago} s` : "jetzt"}: ${speedText(values[index])}`;
    const share = x / (SAMPLES - 1);
    tip.style.left = share < 0.5 ? `calc(${share * 100}% + 8px)` : "auto";
    tip.style.right = share < 0.5 ? "auto" : `calc(${(1 - share) * 100}% + 8px)`;
  }
  box.addEventListener("pointermove", (event) => {
    const rect = box.getBoundingClientRect();
    pointer = Math.min(1, Math.max(0, (event.clientX - rect.left) / rect.width));
    showTip();
  });
  box.addEventListener("pointerleave", () => { pointer = null; showTip(); });

  return (samples, limit) => {
    values = samples.slice(-SAMPLES);
    const peak = Math.max(...values, 0);
    // Runde Obergrenze: 1, 2 oder 5 mal Zehnerpotenz, mindestens 100 KB.
    const highest = Math.max(peak * 1.1, limit && limit < peak * 2.5 ? limit * 1.1 : 0, 100 * 1024);
    const unit = highest > 500 * 1024 ? 1024 ** 2 : 1024;
    const power = 10 ** Math.floor(Math.log10(highest / unit));
    const top = [1, 2, 5, 10].map((step) => step * power).find((step) => step >= highest / unit) * unit;
    const y = (value) => (100 - (value / top) * 98).toFixed(2);
    const offset = SAMPLES - values.length;
    const points = values.map((value, index) => `${index + offset},${y(value)}`);
    line.setAttribute("d", points.length > 1 ? `M${points.join("L")}` : "");
    area.setAttribute("d", points.length > 1 ? `M${offset},100L${points.join("L")}L${SAMPLES - 1},100Z` : "");
    const showLimit = Boolean(limit && limit <= top);
    limitLine.style.display = showLimit ? "" : "none";
    limitLabel.hidden = !showLimit || !large;
    if (showLimit) {
      limitLine.setAttribute("y1", y(limit));
      limitLine.setAttribute("y2", y(limit));
      limitLabel.textContent = "Limit";
      limitLabel.style.top = `calc(${y(limit)}% + 2px)`;
    }
    scale.textContent = speedText(top);
    root.setAttribute("aria-label", `Aktuell ${speedText(values.at(-1) ?? 0)}, Spitze ${speedText(peak)} in der letzten Minute`);
    showTip();
  };
}

/* ---------- Übersicht ---------- */
const stats = { speeds: [], received: 0, limit: null };
const drawTotal = createChart($("#speed-chart"), true);
function renderTotal() {
  drawTotal(stats.speeds, stats.limit);
  $("#speed-now").textContent = speedText(stats.speeds.at(-1) ?? 0);
  $("#fact-limit").textContent = stats.limit ? speedText(stats.limit) : "unbegrenzt";
  $("#fact-received").textContent = bytes(stats.received);
}
function push(list, value) { list.push(value); if (list.length > SAMPLES) list.shift(); }
function onSpeed({ total, jobs: perJob, received }) {
  push(stats.speeds, total);
  stats.received = received;
  renderTotal();
  for (const [id, value] of Object.entries(perJob)) {
    const entry = jobs.get(id);
    if (!entry) continue;
    push(entry.job.speeds, value);
    entry.job.received += value;
    updateTile(entry);
  }
}

function createTile(job) {
  const nodes = {
    title: el("div", { class: "tile-title" }), meta: el("div", { class: "job-meta" }), badge: el("div"), speed: el("strong"), count: el("span"),
    chart: el("div", { class: "chart" }), track: el("div", { class: "tile-track" }), progress: el("progress", { max: 100 }), foot: el("span"),
    cancel: el("button", { type: "button", onclick: () => jobAction(job.id, "cancel") }, "Abbrechen"),
  };
  nodes.speedRow = el("div", { class: "tile-speed" }, nodes.speed, nodes.count);
  const card = el("article", { class: "card tile" },
    el("div", { class: "tile-head" }, el("div", {}, nodes.title, nodes.meta), nodes.badge), nodes.speedRow, nodes.chart, nodes.track, nodes.progress,
    el("div", { class: "tile-foot" }, nodes.foot, nodes.cancel));
  return { card, nodes, draw: createChart(nodes.chart, false) };
}
function updateTile(entry) {
  const { job } = entry;
  if (!ACTIVE.has(job.state)) {
    entry.tile?.card.remove();
    entry.tile = null;
    return;
  }
  if (!entry.tile) {
    entry.tile = createTile(job);
    $("#job-tiles").append(entry.tile.card);
  }
  const { nodes, draw } = entry.tile;
  const queued = job.state === "queued";
  const { counts, total } = job;
  const finished = counts.done + counts.skipped + counts.failed;
  const current = job.tracks.find((track) => ["searching", "downloading", "converting", "saving"].includes(track.state));
  nodes.title.textContent = job.title.replace(/^https?:\/\/(www\.)?/, "");
  nodes.meta.textContent = jobMeta({ ...job, total: 0 });
  nodes.badge.replaceChildren(badge(JOB_STATES[job.state]));
  nodes.speedRow.hidden = nodes.chart.hidden = queued;
  nodes.speed.textContent = speedText(job.speeds.at(-1) ?? 0);
  nodes.count.textContent = bytes(job.received);
  if (!queued) draw(job.speeds, null);
  nodes.track.textContent = current ? current.title : queued ? "Startet, sobald ein Platz frei ist" : job.message || "Wird vorbereitet";
  nodes.track.title = nodes.track.textContent;
  nodes.progress.hidden = queued;
  // Gesamtfortschritt des Auftrags inklusive des laufenden Tracks.
  nodes.progress.value = total ? (100 * finished + (current?.percent ?? 0)) / total : 0;
  const failed = counts.failed ? `, ${counts.failed} fehlgeschlagen` : "";
  nodes.foot.textContent = total ? `${finished} von ${total} Tracks${failed}` : "";
}
function updateOverview() {
  const states = [...jobs.values()].map(({ job }) => job.state).filter((state) => ACTIVE.has(state));
  const queued = states.filter((state) => state === "queued").length;
  $("#fact-active").textContent = states.length - queued;
  $("#fact-queued").textContent = queued;
  $("#no-tiles").hidden = states.length > 0;
  setBadge("downloads", states.length ? "count" : "", states.length ? String(states.length) : "", states.length ? "Laufende Aufträge" : "");
}
$("#quick-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  await startJobs($("#quick-url"), $("#quick-errors"), $("button", event.target), { location: $("#quick-location").value });
});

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
  if (job.location && places.length > 1) parts.push(job.location);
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
  updateTile(entry);
  updateOverview();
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
  $("#job-tiles").replaceChildren();
  for (const job of list) renderJob(job, false);
  updateJobList();
  updateOverview();
}
async function jobAction(id, action) {
  const entry = jobs.get(id);
  try { await api(`/api/jobs/${id}/${action}`, "POST"); } catch (error) {
    entry.nodes.message.textContent = error.message;
    entry.nodes.message.hidden = false;
  }
}
$("#clear-jobs").addEventListener("click", () => api("/api/jobs", "DELETE").catch((error) => showJobErrors([error.message])));

function showErrors(box, messages) {
  box.replaceChildren(...messages.map((message) => el("li", {}, message)));
  box.hidden = !messages.length;
}
const showJobErrors = (messages) => showErrors($("#job-errors"), messages);
async function startJobs(input, errorBox, button, extra) {
  const urls = input.value.split(/\s+/).filter(Boolean);
  if (!urls.length) return false;
  if (urls.length > 200) { showErrors(errorBox, ["Höchstens 200 Links auf einmal"]); return false; }
  button.disabled = true;
  try {
    const result = await api("/api/jobs", "POST", { urls, ...extra });
    showErrors(errorBox, result.errors.map(({ url, message }) => `${url}: ${message}`));
    // Fehlerhafte Links bleiben zum Korrigieren stehen.
    input.value = result.errors.map(({ url }) => url).join("\n");
    return result.created.length > 0;
  } catch (error) {
    showErrors(errorBox, [error.message]);
    return false;
  } finally {
    button.disabled = false;
  }
}
$("#job-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const started = await startJobs($("#urls"), $("#job-errors"), $("button[type=submit]", event.target), {
    location: $("#job-location").value, output_format: $("#job-format").value, bitrate: $("#job-bitrate").value, ignore_archive: $("#job-force").checked,
  });
  if (started) $("#job-force").checked = false;
});

/* ---------- Live-Verbindung ---------- */
function connect() {
  const events = new EventSource("/api/events");
  const on = (name, handler) => events.addEventListener(name, (event) => handler(JSON.parse(event.data)));
  events.onopen = async () => {
    setStatus("live", "ok", "Verbunden");
    await refreshStatus();
    if (restarting) await finishRestart();
  };
  events.onerror = () => {
    setStatus("live", restarting ? "warn" : "bad", restarting ? "NoiseDock startet neu" : "Getrennt, neuer Versuch läuft");
    if (events.readyState === EventSource.CLOSED) setTimeout(connect, 5000);
  };
  on("snapshot", (data) => {
    Object.assign(stats, data.stats);
    renderTotal();
    replaceJobs(data.jobs);
    $("#log-lines").replaceChildren();
    data.logs.forEach(addLog);
    scrollLog(true);
  });
  on("jobs", (data) => replaceJobs(data.jobs));
  on("speed", onSpeed);
  on("update", onUpdateProgress);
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
const settingsForms = $$("form[data-settings]");
const field = (name) => $(`form[data-settings] [name="${name}"]`);
let options = null;
let saved = null;
const bitrateLabel = (value) => (value === "auto" ? "beste Qualität" : `${parseInt(value, 10)} kbit/s`);

function fillSelect(select, values, label = (value) => value) {
  select.replaceChildren(...values.map((value) => el("option", { value }, label(value))));
}
function syncBitrate(format, bitrate) {
  const lossless = options.lossless.includes(format.value);
  bitrate.disabled = lossless;
  bitrate.title = lossless ? "FLAC und WAV haben keine Bitrate" : "";
}
const parseRate = (text) => {
  const match = /^([\d.]+)([KMG]?)$/.exec(text);
  return match && Number(match[1]) ? Number(match[1]) * { "": 1, K: 1024, M: 1024 ** 2, G: 1024 ** 3 }[match[2]] : null;
};
function fillSettings(settings) {
  for (const input of $$("form[data-settings] [name]")) {
    const value = settings[input.name];
    if (input.type === "checkbox") input.checked = value; else input.value = value;
  }
  stats.limit = parseRate(settings.rate_limit);
  renderTotal();
  $("#update-auto").checked = settings.update_check;
  saved = settings;
  applyPlace();
  syncBitrate($("#job-format"), $("#job-bitrate"));
  syncBitrate(field("output_format"), field("bitrate"));
  syncPreset();
  updatePreview();
}
function syncPreset() {
  const current = field("filename_template").value;
  $("#template-preset").value = options.templates.some(({ template }) => template === current) ? current : "";
}
let previewTimer = 0;
let previewRun = 0;
function schedulePreview() { clearTimeout(previewTimer); previewTimer = setTimeout(updatePreview, 150); }
async function updatePreview() {
  const run = ++previewRun;
  const list = $("#template-preview");
  let lines;
  try {
    const { names } = await api("/api/naming/preview", "POST", {
      template: field("filename_template").value, output_format: field("output_format").value, name_case: field("name_case").value,
      name_ascii: field("name_ascii").checked, name_spaces: field("name_spaces").value,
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
  for (const select of [$("#job-format"), field("output_format")]) fillSelect(select, options.formats, (value) => value.toUpperCase());
  for (const select of [$("#job-bitrate"), field("bitrate")]) fillSelect(select, options.bitrates, bitrateLabel);
  const general = el("option", { value: "" }, "allgemeine Einstellung");
  fillSelect(locationForm.elements.output_format, options.formats, (value) => value.toUpperCase());
  fillSelect(locationForm.elements.bitrate, options.bitrates, bitrateLabel);
  for (const select of [locationForm.elements.output_format, locationForm.elements.bitrate]) select.prepend(general.cloneNode(true));
  $("#rate-presets").replaceChildren(...options.rate_presets.filter(Boolean).map((value) => el("option", { value })));
  $("#template-preset").replaceChildren(
    ...options.templates.map(({ label, template }) => el("option", { value: template }, label)), el("option", { value: "" }, "Eigene Vorlage"));
  $("#template-fields").replaceChildren(...Object.entries(options.fields).filter(([name]) => name !== "ext").map(([name, label]) =>
    el("button", { type: "button", title: label, onclick: () => insertField(name) }, `{${name}}`)));
  fillSettings(data.settings);
}
function insertField(name) {
  const input = field("filename_template");
  const token = { track: "{track:02d}", position: "{position:03d}" }[name] || `{${name}}`;
  // Hinter ".{ext}" gehört nichts mehr hin.
  const end = input.value.endsWith(".{ext}") ? input.value.length - 6 : input.value.length;
  input.setRangeText(token, Math.min(input.selectionStart, end), Math.min(input.selectionEnd, end), "end");
  input.focus();
  syncPreset();
  updatePreview();
}
$("#template-preset").addEventListener("change", (event) => {
  if (event.target.value) field("filename_template").value = event.target.value;
  updatePreview();
});
$("#job-format").addEventListener("change", (event) => syncBitrate(event.target, $("#job-bitrate")));
for (const form of settingsForms) {
  form.addEventListener("input", ({ target }) => {
    $("[data-role=message]", form).textContent = "";
    if (target.name === "filename_template") syncPreset();
    if (target.name === "output_format") syncBitrate(target, field("bitrate"));
    if (/^(filename_template|output_format|name_)/.test(target.name)) schedulePreview();
  });
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const message = $("[data-role=message]", form);
    const changes = {};
    for (const input of $$("[name]", form)) {
      changes[input.name] = input.type === "checkbox" ? input.checked : input.type === "number" ? input.valueAsNumber : input.value;
    }
    try {
      if (Object.values(changes).some(Number.isNaN)) throw new Error("Bitte alle Zahlenfelder ausfüllen");
      const { settings } = await api("/api/config", "PUT", changes);
      // Nur diese Seite neu füllen, damit Ungespeichertes auf anderen Seiten erhalten bleibt.
      for (const input of $$("[name]", form)) if (input.type !== "checkbox") input.value = settings[input.name];
      saved = settings;
      if ("output_format" in changes) applyPlace();
      if ("rate_limit" in changes) { stats.limit = parseRate(settings.rate_limit); renderTotal(); }
      message.className = "is-ok";
      message.textContent = "Gespeichert";
    } catch (error) {
      message.className = "is-bad";
      message.textContent = error.message;
    }
  });
}

/* ---------- Konten ---------- */
let accountState = {};
let browserInfo = { ready: false, url: "", port: "" };
function renderAccounts({ services, browser }) {
  browserInfo = browser;
  accountState = services;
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
  setBadge("accounts", expired ? "warn" : "", "", expired ? "Anmeldung abgelaufen" : "");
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

/* ---------- Update ---------- */
let restarting = false;
const time = (seconds) => new Date(seconds * 1000).toLocaleString("de-CH", { dateStyle: "medium", timeStyle: "short" });

async function loadUpdate(check) {
  try {
    if (check) $("#update-checked").textContent = "Wird geprüft";
    renderUpdate(await api(`/api/update${check ? "?check=true" : ""}`));
  } catch (error) {
    $("#update-checked").textContent = error.message;
  }
}
function componentNode(id, item, info) {
  const locked = !info.supported;
  const status = item.available ? badge(["Update verfügbar", "warn"]) : item.latest ? badge(["Aktuell", "ok"]) : badge(["Nicht geprüft", ""]);
  const node = el("section", { class: `component${item.available ? " has-update" : ""}` },
    el("div", { class: "account-head" }, el("h2", {}, item.label), status),
    el("p", { class: "hint" }, id === "app" ? "Die App selbst." : "Lädt von YouTube und SoundCloud. Bei plötzlichen Download-Fehlern zuerst aktualisieren."),
    el("dl", { class: "kv" }, el("dt", {}, "Installiert"), el("dd", {}, item.current), el("dt", {}, "Neueste"), el("dd", {}, item.latest || "–"),
      el("dt", {}, "Im Image"), el("dd", {}, item.image)));
  const buttons = el("div", { class: "button-row" });
  if (item.error) node.append(el("p", { class: "alert bad" }, item.error));
  if (item.available) {
    if (item.notes) node.append(el("details", { open: true }, el("summary", {}, "Änderungen"), el("div", { class: "notes" }, item.notes)));
    buttons.append(el("button", { type: "button", class: "primary", disabled: locked, onclick: () => installVersion(id, item, item.latest, false) }, `Auf ${item.latest} aktualisieren`));
  }
  const picker = el("div", { hidden: true });
  const open = el("button", { type: "button", onclick: () => showVersions(id, item, picker, open, locked) }, "Andere Version wählen");
  buttons.append(open);
  node.append(buttons, picker);
  return node;
}
function renderUpdate(info) {
  $("#update-unsupported").hidden = info.supported;
  $("#update-repo").textContent = info.repo;
  $("#update-checked").textContent = info.checked ? `Zuletzt geprüft: ${time(info.checked)}` : "Noch nicht geprüft";
  for (const button of $$("[data-channel]")) button.setAttribute("aria-pressed", String(button.dataset.channel === info.channel));
  $("#update-components").replaceChildren(...Object.entries(info.components).map(([id, item]) => componentNode(id, item, info)));
  $("#rollback").hidden = !info.can_rollback || !info.supported;
  $("#rollback-text").textContent = info.can_rollback
    ? `NoiseDock ${info.previous.app} mit yt-dlp ${info.previous.ytdlp}` : "Nach dem ersten Update kannst du hier zurückwechseln.";
  const results = { ok: "Installiert", rollback: "Zurückgewechselt", failed: "Fehlgeschlagen", "auto-rollback": "Automatisch zurückgerollt" };
  $("#update-history").replaceChildren(...(info.history.length ? info.history : [null]).map((item) => (item
    ? el("li", {}, `${info.components[item.component]?.label ?? item.component} ${item.from} → ${item.to}`,
      el("small", {}, `${results[item.result] ?? item.result}, ${time(item.time)}${item.note ? `. ${item.note}` : ""}`))
    : el("li", { class: "hint" }, "Noch keine Updates"))));
  onUpdateProgress(info.progress);
}
async function showVersions(id, item, box, button, locked) {
  button.disabled = true;
  box.hidden = false;
  box.replaceChildren(el("p", { class: "hint" }, "Versionen werden geladen"));
  try {
    const { releases } = await api(`/api/update/${id}/releases`);
    const others = releases.filter((release) => !release.installed);
    if (!others.length) { box.replaceChildren(el("p", { class: "hint" }, "In diesem Kanal gibt es keine andere Version.")); return; }
    const select = el("select", {}, ...others.map((release) =>
      el("option", { value: release.version }, [release.version, release.date, release.older ? "älter" : "neuer", release.prerelease ? "Vorabversion" : ""].filter(Boolean).join(" · "))));
    const install = el("button", { type: "button", disabled: locked, onclick: () => {
      const release = others.find(({ version }) => version === select.value);
      installVersion(id, item, release.version, release.older);
    } }, "Diese Version installieren");
    box.replaceChildren(el("label", { class: "field" }, "Version", select), install);
    button.hidden = true;
  } catch (error) {
    box.replaceChildren(el("p", { class: "is-bad" }, error.message));
  } finally {
    button.disabled = false;
  }
}
async function updateAction(path, body) {
  try { await api(path, "POST", body); return true; } catch (error) {
    onUpdateProgress({ running: false, percent: 0, step: "", error: error.message });
    return false;
  }
}
async function installVersion(id, item, version, older) {
  const text = `NoiseDock lädt ${item.label} ${version}, prüft sie und startet kurz neu. Einstellungen und Archiv bleiben erhalten.`
    + (older ? " Es ist eine ältere Version, neuere Funktionen fallen weg." : "");
  if (await askConfirm(`${item.label} ${item.current} → ${version}`, text, "Installieren")) await updateAction(`/api/update/${id}`, { version });
}
$("#rollback").addEventListener("click", async () => {
  if (!await askConfirm("Zur vorherigen Version zurück", `Danach läuft wieder ${$("#rollback-text").textContent}. NoiseDock startet kurz neu.`, "Zurückwechseln")) return;
  if (await updateAction("/api/update/rollback")) onUpdateProgress({ running: false, percent: 100, step: "Neustart", error: "" });
});
function onUpdateProgress({ running, percent, step, error, target }) {
  const box = $("#update-progress");
  if (step === "Neustart") restarting = true;
  box.hidden = !(running || error || restarting);
  if (!running && !restarting && !error) refreshStatus();
  const text = $("p", box);
  text.textContent = error || (restarting ? "NoiseDock startet neu, die Seite lädt danach selbst" : `${target ?? ""} ${step}`.trim());
  text.classList.toggle("is-bad", Boolean(error));
  $("progress", box).hidden = Boolean(error);
  $("progress", box).value = percent;
  for (const button of $$("#update-components button, #rollback, #update-check")) button.disabled = running || restarting;
  if (error && activePage === "update" && !running) $("#update-check").disabled = false;
}
async function finishRestart() {
  restarting = false;
  location.reload();
}
$("#update-check").addEventListener("click", () => loadUpdate(true).then(refreshStatus));
for (const button of $$("[data-channel]")) {
  button.addEventListener("click", async () => {
    try { await api("/api/config", "PUT", { update_channel: button.dataset.channel }); await loadUpdate(false); refreshStatus(); } catch (error) { $("#update-checked").textContent = error.message; }
  });
}
$("#update-auto").addEventListener("change", async ({ target }) => {
  try { await api("/api/config", "PUT", { update_check: target.checked }); } catch (error) { target.checked = !target.checked; $("#update-checked").textContent = error.message; }
});

/* ---------- Start ---------- */
showView();
loadSettings().catch((error) => showJobErrors([`Einstellungen konnten nicht geladen werden: ${error.message}`]));
connect();
setInterval(refreshStatus, 60_000);
