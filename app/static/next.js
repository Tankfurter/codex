/* What's next (want-to-read list) and Audiobooks (Audiobookshelf) tabs. Uses the helpers and card() from app.js. */
"use strict";

TABS.splice(1, 0, ["next", "What's next"], ["audio", "Audiobooks"]);

let WANT = null, SUGGEST = null, ABS = null, ABS_STATUS = null, FINISH = null;  // fetched on demand, cleared by load()
let wantView = "active", wantQ = "", found = null, sheetPreview = null;
let SHEET = null, sheetSetup = false, sheetResult = null, GAPS = null, gapsAll = false;
let absQ = "", absView = "unread", absOpen = new Set(), finishPct = 85;
let absLib = localStorage.getItem("absLib") || "";

async function api(method, url, body) {
  const r = await fetch(url, { method, headers: body ? { "Content-Type": "application/json" } : {}, body: body && JSON.stringify(body) });
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(typeof j.detail === "string" ? j.detail : Array.isArray(j.detail) ? j.detail.map(d => d.msg).join("; ") : r.statusText);
  return j;
}
function copyText(text, done) {
  const t = document.createElement("textarea");
  t.value = text; t.readOnly = true; t.style.cssText = "position:fixed;top:0;opacity:0"; document.body.append(t); t.select();
  const ok = document.execCommand("copy"); t.remove();  // works on plain http too
  toast(ok ? done : "Your browser blocked the copy.");
}
const num = p => p == null ? "?" : `#${+p}`;
const hrs = h => h >= 100 ? `${fmt(Math.round(h))} h` : `${h} h`;
const pill = (text, color) => `<span class="pill" ${color ? `style="background:color-mix(in srgb, var(--${color}) 22%, transparent)"` : ""}>${text}</span>`;
const STAGE = {
  ready: ["ready to binge", "s3", "Every unread book that's out is downloaded"], partial: ["can start", "s1", "The next book is downloaded, but not all of them"],
  kindle: ["on Kindle/Audible", "s5", "You have the books that aren't on Audiobookshelf on Kindle or Audible"],
  needed: ["need to download", "s2", "The next book isn't on Audiobookshelf"], caught_up: ["nothing left to read", "s7", "You've read everything that's out"],
  unknown: ["looking up…", "s4", "No book list from Hardcover yet"],
};
const STATUS = { want: "Want to read", reading: "Reading", waiting: "Waiting for release", done: "Done", dropped: "Dropped" };
const isActive = e => e.status !== "done" && e.status !== "dropped" && !e.hidden;
const VIEWS = {
  active: ["On the list", isActive, "still to read"],
  ready: ["Ready to start", e => isActive(e) && ["ready", "partial", "kindle"].includes(e.stage), "next book is downloaded or on Kindle/Audible"],
  needed: ["Need downloads", e => isActive(e) && e.missing.length > 0, "missing one or more books"],
  finished: ["Done & dropped", e => e.status === "done" || e.status === "dropped", "kept for reference"],
  hidden: ["Not interested", e => e.hidden, "one dot, hidden"],
};

const loadWant = async (fresh = false) => (WANT = !fresh && WANT || await api("GET", "/api/want?hidden=yes"));
async function refreshWant() {
  await loadWant(true);
  const t = $("#want-tiles"), l = $("#want-table");
  if (t) t.innerHTML = wantTiles();
  if (l) drawWant(); else { drawPanel(); drawWantSlots(); }
}

// "Add to What's next" on the series radar. Several rows can share a series, so every slot is redrawn together.
const radarSeries = id => RADAR.status.find(s => s.series_id === id);
const wantFor = id => { const hc = radarSeries(id)?.hardcover_series_id; return (WANT || []).find(e => e.series_id === id || (hc && e.hardcover_series_id === hc)); };
function wantSlot(id) {
  const e = wantFor(id);
  if (!e) return `<button class="mini" data-wl-add="${id}" title="Adds the whole series">Add series to What's next</button>`;
  if (isActive(e)) return `<button class="linkish small" data-w="panel" data-id="${e.id}">On your list</button>`;
  return `<span class="pill">${e.hidden ? "not interested" : esc(STATUS[e.status].toLowerCase())}</span> <button class="mini" data-wl-back="${e.id}">Bring back</button>`;
}
function drawWantSlots() { document.querySelectorAll("[data-wl]").forEach(s => (s.innerHTML = wantSlot(+s.dataset.wl))); }
document.addEventListener("click", async ev => {
  const b = ev.target.closest("[data-wl-add], [data-wl-back]");
  if (!b) return;
  b.disabled = true;
  try {
    let e;
    if (b.dataset.wlAdd) {
      const id = +b.dataset.wlAdd, r = RADAR.out_now.find(x => x.series_id === id);
      e = await api("POST", "/api/want", { name: r.series_name, author: r.author, hardcover_series_id: radarSeries(id)?.hardcover_series_id ?? null });
    } else {
      const old = WANT.find(x => x.id === +b.dataset.wlBack);
      e = await api("PATCH", `/api/want/${old.id}`, { status: "want", ...(old.desire < 2 && { desire: 3 }) });
    }
    toast(`${e.name} is on What's next: ${e.left ?? "?"} left to read, ${e.missing.length} to download.`);
    SUGGEST = null;
  } catch (err) { toast(err.message, 8000); }
  await loadWant(true); drawWantSlots();
});

// ----------------------------------------------------------- what's next -----
function wantTiles() {
  return Object.entries(VIEWS).map(([k, [label, f, note]]) => `<button class="tile tile-btn ${wantView === k ? "on" : ""}" data-wview="${k}">
    <div class="label">${label}</div><div class="value">${WANT.filter(f).length}</div><div class="note">${note}</div></button>`).join("");
}
card({
  tab: "next", span: 12, plain: true,
  async html() { await loadWant(); return `<div class="tiles" id="want-tiles" data-compact>${wantTiles()}</div>`; },
  after(el) { el.addEventListener("click", e => { const b = e.target.closest("[data-wview]"); if (b) { wantView = b.dataset.wview; refreshWantLocal(); } }); },
});
function refreshWantLocal() {
  if ($("#want-tiles")) { $("#want-tiles").innerHTML = wantTiles(); drawWant(); } else { drawPanel(); drawWantSlots(); }
}

card({
  tab: "next", span: 12, title: "Add to the list", sub: "Series you already track or own are found instantly. Hardcover is only asked when you press the button.",
  html: () => `<form id="want-add" class="toolbar"><input class="search" id="wa-q" placeholder="Series or book name" aria-label="Series or book name" autocomplete="off" required>
      <input class="search slim" id="wa-a" placeholder="Author (optional)" aria-label="Author" autocomplete="off">
      <label class="small">Desire <select id="wa-d">${[5, 4, 3, 2, 1].map(n => `<option ${n === 3 ? "selected" : ""}>${n}</option>`).join("")}</select></label>
      <button class="btn primary">Search Hardcover</button>
      <button class="btn" type="button" data-w="manual" data-kind="series" title="Add as typed; it's matched on Hardcover in the background">Add series as typed</button>
      <button class="btn" type="button" data-w="manual" data-kind="book" title="A standalone book, no series lookup">Add single book</button></form>
    <div id="want-found"></div>`,
  after(el) {
    let timer, seq = 0;
    const draw = () => {
      const q = $("#wa-q", el).value.trim(), box = $("#want-found", el);
      if (!found || !q) { box.innerHTML = ""; return; }
      const taken = new Set(found.local.map(r => r.hardcover_series_id).filter(Boolean));
      const row = (r, i, src) => `<div class="cand"><b>${hcSeries(r.slug, esc(r.name))}</b> <span class="small muted">${esc(r.author || "unknown author")}${r.books ? ` · ${r.books} books` : ""}${r.source ? ` · ${esc(r.source)}` : ""}</span>
        ${r.listed ? `<span class="pill">${isActive(r) ? "on your list" : r.hidden ? "not interested" : esc(STATUS[r.status].toLowerCase())}</span>${isActive(r) ? "" : ` <button class="mini" type="button" data-w="restore" data-id="${r.want_id}" data-desire="${r.hidden ? "" : "keep"}">Bring back</button>`}` : `<button class="mini" type="button" data-w="pick" data-src="${src}" data-i="${i}">Add</button>`}</div>`;
      const hc = found.hardcover?.map((r, i) => taken.has(r.id) ? "" : row(r, i, "hardcover")).join("");
      box.innerHTML = found.local.map((r, i) => row(r, i, "local")).join("")
        + (found.busy ? `<div class="small muted">Searching Hardcover…</div>` : found.error ? `<div class="small" style="color:var(--neg)">${esc(found.error)}</div>`
          : found.hardcover ? (hc || `<div class="small muted">Nothing else on Hardcover. You can still add it as typed.</div>`) : "");
    };
    const local = async () => {
      const q = $("#wa-q", el).value.trim(), n = ++seq;
      if (q.length < 2) { found = null; return draw(); }
      const r = await api("GET", `/api/want/search?q=${encodeURIComponent(q)}`);
      if (n === seq) { found = r; draw(); }
    };
    $("#wa-q", el).addEventListener("input", () => { clearTimeout(timer); timer = setTimeout(local, 250); });
    $("#want-add", el).addEventListener("submit", async e => {
      e.preventDefault(); clearTimeout(timer);
      const n = ++seq, q = $("#wa-q", el).value.trim();
      found = { local: found?.local || [], busy: true }; draw();
      let r;
      try { r = await api("GET", `/api/want/search?hardcover=true&q=${encodeURIComponent(q)}&author=${encodeURIComponent($("#wa-a", el).value.trim())}`); }
      catch (err) { r = { local: found.local, error: err.message }; }
      if (n === seq) { found = r; draw(); }
    });
  },
});

function heat(e) {
  return `<span class="desire" role="group" aria-label="Desire to read">${[1, 2, 3, 4, 5].map(n => `<button class="${n <= e.desire ? "on" : ""}" data-w="desire" data-id="${e.id}" data-n="${n}" title="${n === 1 ? "1 of 5: not interested, hides it" : `Desire ${n} of 5`}" aria-label="Desire ${n} of 5${n === 1 ? ", not interested, hides it" : ""}"></button>`).join("")}</span>`;
}
function bookMeter(e) {
  if (!e.total_books) return `<span class="small muted">${e.downloaded ? `${e.downloaded} downloaded` : "no book list yet"}</span>`;
  const pct = n => n / e.total_books * 100;
  return `<div class="meter stacked"><div style="width:${pct(e.read)}%;background:var(--s1)"></div><div style="width:${pct(e.ready)}%;background:var(--s3)"></div><div style="width:${pct(e.on_kindle.length)}%;background:var(--s5)"></div></div>
    <span class="small muted">${e.read} of ${e.total_books} read · ${e.left} left${e.announced ? ` · ${e.announced} announced` : ""}</span>`;
}
// One menu per column. options(rows) -> [[value, label]], test(entry, value). Filters and sorting survive every redraw.
const uniq = (rows, f) => [...new Set(rows.map(f).filter(Boolean))].sort((a, b) => a.localeCompare(b)).map(v => [v, v]);
const COLS = [
  { h: "Desire", all: "Desire", options: () => [["5", "5"], ["4", "4 or more"], ["3", "3 or more"], ["low", "1 or 2"]], test: (e, v) => v === "low" ? e.desire < 3 : e.desire >= +v },
  { h: "Series", all: "Any author", options: r => uniq(r, e => e.author), test: (e, v) => e.author === v },
  { h: "Category", all: "Any category", options: r => [["-", "No category"], ...uniq(r, e => e.category)], test: (e, v) => v === "-" ? !e.category : e.category === v },
  { h: "Books", all: "Any progress", options: () => [["new", "Not started"], ["mid", "Part read"], ["left", "Some left to read"], ["none", "Nothing left"]],
    test: (e, v) => v === "new" ? !e.read : v === "mid" ? e.read > 0 && e.left > 0 : v === "left" ? e.left !== 0 : e.left === 0 },
  { h: "Audiobooks", all: "Any download", options: () => [...["ready", "partial", "needed", "caught_up"].map(k => [k, STAGE[k][0][0].toUpperCase() + STAGE[k][0].slice(1)]), ["kindle", "On Kindle/Audible"], ["zero", "None downloaded"], ["nohc", "Not on Hardcover"]],
    test: (e, v) => v === "kindle" ? e.source === "kindle" : v === "zero" ? !e.downloaded : v === "nohc" ? e.match_status === "unmatched" : e.stage === v },
  { h: "Series complete", all: "Complete or not", options: () => [["yes", "Complete"], ["no", "Ongoing"], ["?", "Unknown"]], test: (e, v) => v === "?" ? e.is_complete == null : e.is_complete === (v === "yes") },
  { h: "Status", all: "Any status", options: r => Object.entries(STATUS).filter(([k]) => r.some(e => e.status === k)), test: (e, v) => e.status === v },
];
// Titles exactly as the table shows them: same view, search, filters and sort order.
const shownTitles = () => [...document.querySelectorAll('#want-table tbody [data-w="panel"]')].map(b => b.textContent);
const titleCount = n => `${n} title${n === 1 ? "" : "s"}`;
let wantFilter = {}, wantSort = null;  // {column index: value}, {col, dir}
document.addEventListener("sorted", e => { if (e.target.matches("table.want")) wantSort = e.detail; });
function drawWant() {
  const box = $("#want-table"), at = document.activeElement?.dataset?.wfilter, top = $(".table-wrap", box)?.scrollTop || 0;
  box.innerHTML = wantTable();
  const t = $("table.want", box);
  if (t && wantSort) sortTable(t, wantSort.col, wantSort.dir);
  if (t) $(".table-wrap", box).scrollTop = top;
  const n = shownTitles().length, copy = $("#want-copy");
  copy.textContent = `Copy ${titleCount(n)}`; copy.disabled = !n;
  if (at != null) $(`[data-wfilter="${at}"]`, box)?.focus();
  drawDownloads();  // hiding or finishing a series changes what to download
  drawPanel();
}
document.addEventListener("change", e => {
  const i = e.target.dataset?.wfilter;
  if (i == null) return;
  if (e.target.value) wantFilter[i] = e.target.value; else delete wantFilter[i];
  drawWant();
});

function wantTable() {
  const q = wantQ.trim().toLowerCase(), used = Object.entries(wantFilter);
  if (!WANT.length) return `<div class="empty">Your list is empty. Add a series above, pick from the suggestions, or connect your sheet below.</div>`;
  const hit = e => `${e.name} ${e.author} ${e.category || ""} ${e.tags || ""} ${e.notes || ""}`.toLowerCase().includes(q);
  const pool = WANT.filter(e => q ? hit(e) : VIEWS[wantView][1](e));  // a search looks through every view, hidden series included
  const rows = pool.filter(e => used.every(([i, v]) => COLS[i].test(e, v)));
  const filterRow = `<tr class="filters">${COLS.map((c, i) => {
    const opts = c.options(pool), v = wantFilter[i] || "";
    if (v && !opts.some(([k]) => k === v)) opts.push([v, STATUS[v] || v]);  // chosen in another view: keep it visible so it can be cleared
    return `<td><select class="${v ? "on" : ""}" data-wfilter="${i}" aria-label="Filter ${c.h}"><option value="">${c.all}</option>${opts.map(([k, l]) => `<option value="${esc(k)}" ${k === v ? "selected" : ""}>${esc(l)}</option>`).join("")}</select></td>`;
  }).join("")}<td>${used.length ? `<button class="mini" data-w="clear-filters">Clear filters</button>` : ""}</td></tr>`;
  const count = q || used.length ? `<p class="small muted" id="want-count">${rows.length} of ${pool.length} shown${q ? ". Searching all series, including done and not interested." : ""}</p>` : "";
  return `${count}<datalist id="cats">${[...new Set(WANT.map(e => e.category).filter(Boolean))].sort().map(c => `<option value="${esc(c)}">`).join("")}</datalist>
  <div class="table-wrap tall"><table class="want"><thead><tr>${COLS.map(c => `<th>${c.h}</th>`).join("")}<th></th></tr>${filterRow}</thead><tbody>
  ${rows.length ? "" : `<tr><td colspan="8"><div class="empty">Nothing matches.</div></td></tr>`}${rows.map(e => {
    const st = STAGE[e.stage], unmatched = e.kind === "series" && e.match_status === "unmatched";
    return `<tr class="${e.hidden ? "ignored" : ""}"><td data-v="${e.desire}">${heat(e)}</td>
      <td data-v="${esc(e.name)}">${panelLink(e)}${e.kind === "book" ? ` <span class="pill">single book</span>` : ""}
        <div class="sub">${[e.author ? esc(e.author) : `unknown author <button class="linkish" data-w="fix" data-id="${e.id}">Fix</button>`, esc(e.tags || ""), e.notes ? "" : `<button class="note-peek muted" data-w="note" data-id="${e.id}">+ Add a note</button>`].filter(Boolean).join(" · ")}</div>${e.notes ? `<button class="note-peek small" data-w="note" data-id="${e.id}" title="${esc(e.notes)}" aria-label="Edit your note: ${esc(e.notes)}"><span class="clamp">${esc(e.notes)}</span></button>` : ""}</td>
      <td data-v="${esc(e.category || "")}"><input class="cell" list="cats" value="${esc(e.category || "")}" placeholder="Add…" aria-label="Category" data-wf="category" data-id="${e.id}"></td>
      <td data-v="${e.left ?? ""}" style="min-width:150px">${bookMeter(e)}</td>
      <td data-v="${e.ready}">${unmatched && e.stage !== "kindle" ? pill("not on Hardcover", "s8") : `<span title="${st[2]}">${pill(st[0], st[1])}</span>`}<div class="sub">${e.downloaded}${e.total_books ? ` of ${e.total_books}` : ""} downloaded${e.hours_ready ? ` · ${hrs(e.hours_ready)}` : ""}</div></td>
      <td data-v="${e.is_complete == null ? "" : +e.is_complete}"><select class="cell" data-wf="is_complete" data-id="${e.id}" aria-label="Series complete">
        <option value="" ${e.is_complete_overridden ? "" : "selected"}>${e.is_complete_overridden ? "Ask Hardcover" : e.is_complete == null ? "Unknown" : e.is_complete ? "Complete (auto)" : "Ongoing (auto)"}</option>
        <option value="true" ${e.is_complete_overridden && e.is_complete ? "selected" : ""}>Complete</option><option value="false" ${e.is_complete_overridden && !e.is_complete ? "selected" : ""}>Ongoing</option></select></td>
      <td data-v="${STATUS[e.status]}"><select class="cell" data-wf="status" data-id="${e.id}" aria-label="Status">${Object.entries(STATUS).map(([k, v]) => `<option value="${k}" ${k === e.status ? "selected" : ""}>${v}</option>`).join("")}</select></td>
      <td><span class="row-actions">${isActive(e) ? `<button class="mini" data-w="done" data-id="${e.id}">Done</button>`
        : `<button class="mini" data-w="restore" data-id="${e.id}" data-desire="${e.desire > 1 ? "keep" : ""}">Bring back</button>`}<button class="mini" data-w="remove" data-id="${e.id}">Remove</button></span></td></tr>`;
  }).join("")}</tbody></table></div>
  <div class="legend"><span><i style="background:var(--s1)"></i>read</span><span><i style="background:var(--s3)"></i>downloaded, unread</span><span><i style="background:var(--s5)"></i>on Kindle/Audible, unread</span><span><i style="background:var(--empty);box-shadow:inset 0 0 0 1px var(--axis)"></i>not downloaded</span></div>`;
}
// ------------------------------------------------------------ series panel ---
let panelId = null, fixId = null;  // fixId: the series whose "Correct" form is open
const ABOUT = new Map();  // want id -> blurb, cover, rating
const panelLink = e => `<button class="linkish" data-w="panel" data-id="${e.id}">${esc(e.name)}</button>`;
function openPanel(id) {
  let d = $("#panel");
  if (!d) {
    d = document.createElement("dialog"); d.id = "panel"; d.innerHTML = "<div></div>"; document.body.append(d);
    d.addEventListener("click", e => { if (e.target === d) d.close(); });  // a click outside closes it
    d.addEventListener("close", () => { const id = panelId; panelId = fixId = null; document.body.append($("#toast")); closeNote(id); });
  }
  panelId = id; drawPanel(); d.scrollTop = 0;
  if (!d.open) d.showModal();
  d.append($("#toast"));  // messages would otherwise sit behind the panel
  if (!ABOUT.has(id)) api("GET", `/api/want/${id}/about`).then(a => ABOUT.set(id, a), () => ABOUT.set(id, {})).then(() => { if (panelId === id) drawAbout(); });
}
// ---- your note on a series: saved while you type, kept as a draft until the server has it
const NOTE_MAX = 4000, DRAFTS = new Map();  // want id -> text not saved yet
let noteTimer = null, noteSaving = Promise.resolve(true);
function noteState(id, text, bad) { const s = $("#p-note-state"); if (s && panelId === id) { s.textContent = text; s.style.color = bad ? "var(--neg)" : ""; } }
function saveNote(id) {
  clearTimeout(noteTimer);
  return noteSaving = noteSaving.then(async () => {  // one at a time, so an older text never lands last
    if (!DRAFTS.has(id)) return true;
    const text = DRAFTS.get(id);
    noteState(id, "Saving…");
    try { await api("PATCH", `/api/want/${id}`, { notes: text.trim() || null }); }
    catch (err) { noteState(id, `Not saved: ${err.message}`, true); return false; }
    if (DRAFTS.get(id) === text) DRAFTS.delete(id);
    const e = WANT?.find(x => x.id === id);
    if (e) e.notes = text.trim() || null;
    noteState(id, DRAFTS.has(id) ? "Saving…" : "Saved");
    return true;
  });
}
async function closeNote(id) {
  if (!DRAFTS.has(id)) { if ($("#want-table") && WANT) drawWant(); return; }
  if (!await saveNote(id)) toast("Your note couldn't be saved. It's still there if you open the series again.", 8000);
  if ($("#want-table") && WANT) drawWant();
}
document.addEventListener("input", ev => {
  if (ev.target.id !== "p-note") return;
  const id = +ev.target.dataset.id;
  DRAFTS.set(id, ev.target.value); noteState(id, "Typing…");
  clearTimeout(noteTimer); noteTimer = setTimeout(() => saveNote(id), 800);
});
window.addEventListener("pagehide", () => {  // closing the tab mid-sentence
  for (const [id, text] of DRAFTS) fetch(`/api/want/${id}`, { method: "PATCH", keepalive: true, headers: { "Content-Type": "application/json" }, body: JSON.stringify({ notes: text.trim() || null }) });
});
document.addEventListener("keydown", ev => { if (ev.key === "Enter" && ev.target.id === "fix-author") { ev.preventDefault(); $('[data-w="author-save"]').click(); } });
function drawAbout() {
  const a = ABOUT.get(panelId), img = $("#p-cover"), box = $("#p-about");
  if (!a || !box) return;
  if (a.cover) { img.onerror = () => (img.hidden = true); img.src = a.cover; img.hidden = false; }
  box.innerHTML = `${a.blurb ? `${a.blurb_from ? `<div class="small muted">From “${esc(a.blurb_from)}”</div>` : ""}<p class="blurb">${esc(a.blurb)}</p>` : `<p class="small muted">No description available.</p>`}
    <p class="small muted">${[a.ratings_count > 2 && a.rating ? `Rated ${a.rating.toFixed(1)} by ${fmt(a.ratings_count)} on Hardcover` : "", a.narrator ? `Narrated by ${esc(a.narrator)}` : ""].filter(Boolean).join(" · ")}</p>`;
}
function drawPanel() {
  const d = $("#panel"), e = WANT?.find(x => x.id === panelId);
  if (!d || panelId == null) return;
  if (!e) return d.close();
  const st = STAGE[e.stage], unmatched = e.kind === "series" && e.match_status === "unmatched", keep = d.scrollTop;
  const typing = document.activeElement?.id === "p-note" ? [document.activeElement.selectionStart, document.activeElement.selectionEnd] : null;
  const line = (b, tail) => `<div><span class="muted">${b.position == null ? "" : num(b.position)}</span> ${esc(b.title)} <span class="small muted">${tail}</span></div>`;
  const out = e.books.filter(b => b.released), have = out.filter(b => b.downloaded && !b.read), read = out.filter(b => b.read), soon = e.books.filter(b => !b.released);
  const sec = (title, n, html, note = "") => n ? `<section><h4>${title} <span class="muted">${n}</span></h4>${note}${html}</section>` : "";
  const fix = fixId === e.id || unmatched ? `<section class="fix"><h4>Correct this series</h4>
    <label class="small" for="fix-author">Author</label>
    <div class="toolbar"><input id="fix-author" class="search slim" list="authors" value="${esc(e.author)}" placeholder="Author" data-id="${e.id}"><button class="mini" data-w="author-save" data-id="${e.id}">Save author</button></div>
    <datalist id="authors">${uniq(WANT, x => x.author).map(([a]) => `<option value="${esc(a)}">`).join("")}</datalist>
    ${e.series_id ? `<div class="small" style="margin-top:8px">${unmatched ? "Not found on Hardcover. Search for it:" : "Wrong books, or some missing? Search Hardcover again:"}</div>
    <div class="linker"><input id="q-${e.series_id}" class="search slim" value="${esc(e.name)}" aria-label="Series name"><input id="qa-${e.series_id}" class="search slim" value="${esc(e.author)}" placeholder="Author (optional)" aria-label="Author to search for"><button class="mini" data-act="find" data-id="${e.series_id}">Search Hardcover</button><div id="cand-${e.series_id}"></div></div>` : ""}</section>` : "";
  const complete = e.is_complete == null ? "unknown if complete" : e.is_complete ? "series complete" : "series ongoing";
  d.setAttribute("aria-label", e.name);
  d.firstElementChild.innerHTML = `<button class="mini p-close" data-w="panel-close" aria-label="Close">✕</button>
    <header><img id="p-cover" alt="" hidden><div><h3>${esc(e.name)}</h3><div class="muted">${esc(e.author || "unknown author")}${e.category ? ` · ${esc(e.category)}` : ""} <button class="linkish small" data-w="fix" data-id="${e.id}" aria-expanded="${!!fix}">${e.author ? "Edit" : "Add the author"}</button></div>
      <div style="margin:8px 0">${heat(e)}</div>
      <div>${pill(st[0], st[1])} ${pill(complete)} ${pill(STATUS[e.status].toLowerCase())}</div>
      <div class="small" style="margin-top:8px">${[e.hardcover_slug ? hcSeries(e.hardcover_slug, "View on Hardcover ↗") : "", unmatched ? `<span class="muted">Not found on Hardcover</span>` : ""].join("")}</div></div></header>
    ${fix}
    <section class="p-note"><h4><label for="p-note">Your notes</label> <span class="small muted" id="p-note-state" role="status"></span></h4>
      <textarea class="search" id="p-note" rows="4" maxlength="${NOTE_MAX}" data-id="${e.id}" placeholder="Your thoughts on this series: why you gave it that rating, which books are missing…">${esc(DRAFTS.get(e.id) ?? e.notes ?? "")}</textarea></section>
    <div class="p-stats"><div><b>${e.total_books ?? "?"}</b>books out</div><div><b>${e.downloaded}</b>downloaded</div><div><b>${e.missing.length}</b>to download</div>${e.source === "kindle" ? `<div><b>${e.on_kindle.length}</b>on Kindle/Audible</div>` : ""}<div><b>${e.read}</b>read</div><div><b>${e.hours_ready ? hrs(e.hours_ready) : "—"}</b>ready to hear</div></div>
    <div style="margin-top:14px">${kindleBox(e)}</div>
    ${sec("On Kindle/Audible, not read", e.on_kindle.length, e.on_kindle.map(m => line({ position: m.title ? m.position : null, title: dlName(e, m) }, "")).join(""))}
    ${sec("Left to download", e.missing.length, e.missing.map((m, i) => dlItem(e, m, i)).join(""))}
    ${sec("Downloaded, not read", have.length, have.map(b => line(b, [b.hours ? hrs(b.hours) : "", b.progress > 0 ? `${Math.round(b.progress * 100)}% listened` : ""].filter(Boolean).join(" · "))).join(""))}
    ${sec("Read", read.length, read.map(b => line(b, b.downloaded ? "downloaded" : "")).join(""))}
    ${sec("Not out yet", soon.length, soon.map(b => line(b, b.release_date ? `out ${esc(b.release_date)}` : "date unknown")).join(""))}
    ${sec("Also on Audiobookshelf", e.unmatched_files.length, e.unmatched_files.map(t => `<div>${esc(t)}</div>`).join(""), `<p class="small muted">Files without a clear book number. They may cover some of the books above.</p>`)}
    <section><h4>About</h4><div id="p-about"><p class="small muted">Loading…</p></div></section>
    <section><h4>Labels</h4><input class="search" value="${esc(e.tags || "")}" placeholder="Relationship types or other labels" aria-label="Labels" data-wf="tags" data-id="${e.id}"></section>
    <footer>${isActive(e) ? `<button class="btn" data-w="done" data-id="${e.id}">Mark as done</button>` : `<button class="btn" data-w="restore" data-id="${e.id}" data-desire="${e.desire > 1 ? "keep" : ""}">Bring back</button>`}<button class="btn" data-w="remove" data-id="${e.id}">Remove</button></footer>`;
  drawAbout(); d.scrollTop = keep;
  if (typing) { const t = $("#p-note"); t.focus({ preventScroll: true }); t.setSelectionRange(...typing); }
}
card({
  tab: "next", span: 12, title: "What's next", sub: "Sorted by desire, then by how ready it is. Column titles sort, the menus filter, and a series name opens its details. One dot hides a series.",
  async html() { await loadWant(); SHEET ??= await api("GET", "/api/sheet/status"); return `<div class="toolbar want-bar"><input class="search" id="want-q" placeholder="Search everything, hidden ones too" aria-label="Search the list" value="${esc(wantQ)}"><button class="btn primary" id="want-copy" data-w="copy-titles" title="Copies the series names shown below, one per line, to paste into an AI chat"></button><span class="spacer"></span>${SHEET.connected ? `<button class="btn" data-w="sheet-sync">Sync with sheet</button>` : ""}<button class="btn" data-w="to-downloads" title="Jump to the download checklist">Checklist ↓</button></div><div id="want-table"></div>`; },
  after(el) {
    $("#want-q", el)?.addEventListener("input", e => { wantQ = e.target.value; drawWant(); });
    drawWant();
    if (WANT?.some(e => e.match_status === "pending") && RADAR?.meta?.job?.running && !syncTimer) pollSync();
  },
});

// ------------------------------------------------------ download checklist ---
let dlAuthor = "", dlAll = false;
const dlGot = new Set(JSON.parse(localStorage.getItem("dl-got") || "[]"));  // ticked here, not on Audiobookshelf yet
const dlKey = (e, m, i) => `${e.id}:${m.position ?? m.title ?? `x${i}`}`;
const dlName = (e, m) => m.title || (m.position == null ? `${e.name}, one more book (number unknown)` : `${e.name} ${num(m.position)}`);
function dlItem(e, m, i) {
  const k = dlKey(e, m, i), on = dlGot.has(k);
  return `<label class="dl-item ${on ? "got" : ""}"><input type="checkbox" data-dl="${esc(k)}" ${on ? "checked" : ""}> ${m.title && m.position != null ? `<span class="muted">${num(m.position)}</span> ` : ""}${esc(dlName(e, m))}</label>`;
}
// One switch per series, on the checklist and in the panel. On Kindle/Audible = nothing to download, now or when a new book comes out.
const kindleBox = e => `<label class="small" title="You have this series on Kindle/Audible, so nothing needs downloading"><input type="checkbox" data-kindle="${e.id}" ${e.source === "kindle" ? "checked" : ""}> On Kindle/Audible</label>`;
document.addEventListener("change", async ev => {
  const id = +ev.target.dataset?.kindle;
  if (!id) return;
  const on = ev.target.checked, inPanel = !!ev.target.closest("#panel");
  ev.target.disabled = true;
  try {
    const e = await api("PATCH", `/api/want/${id}`, { source: on ? "kindle" : null });
    toast(on ? `${e.name} is on Kindle/Audible: nothing to download. To undo, click its name and untick On Kindle/Audible.` : `${e.name} is back to Audiobookshelf: ${e.missing.length} to download.`, 6000);
  } catch (err) { toast(err.message, 8000); }
  await refreshWant();
  $(`${inPanel ? "#panel" : "#dl-out"} [data-kindle="${id}"]`)?.focus({ preventScroll: true });
});
document.addEventListener("change", e => {
  const k = e.target.dataset?.dl;
  if (!k) return;
  dlGot[e.target.checked ? "add" : "delete"](k);
  const live = new Set(WANT.flatMap(w => w.missing.map((m, i) => dlKey(w, m, i))));  // forget ticks that have since arrived
  localStorage.setItem("dl-got", JSON.stringify([...dlGot].filter(x => live.has(x))));
  const inPanel = !!e.target.closest("#panel");
  drawDownloads(); drawPanel();
  $(`${inPanel ? "#panel" : "#dl-out"} [data-dl="${CSS.escape(k)}"]`)?.focus({ preventScroll: true });
});
const dlPool = () => WANT.filter(e => isActive(e) && (dlAll || e.missing.length));
const dlRows = () => dlPool().filter(e => !dlAuthor || e.author === dlAuthor);
function drawDownloads() {
  const box = $("#dl-out");
  if (!box) return;
  if (dlAuthor && !dlPool().some(e => e.author === dlAuthor)) dlAuthor = "";
  const rows = dlRows(), sum = f => rows.reduce((n, e) => n + f(e), 0);
  const need = sum(e => e.missing.length), got = sum(e => e.missing.filter((m, i) => dlGot.has(dlKey(e, m, i))).length);
  $("#dl-author").innerHTML = `<option value="">All authors</option>${uniq(dlPool(), e => e.author).map(([a]) => `<option ${a === dlAuthor ? "selected" : ""}>${esc(a)}</option>`).join("")}`;
  $("#dl-sum").innerHTML = `<b>${need - got}</b> to download in ${sum(e => e.missing.some((m, i) => !dlGot.has(dlKey(e, m, i))) ? 1 : 0)} series${got ? `, ${got} ticked off` : ""}`;
  box.innerHTML = !rows.length ? `<div class="empty">Nothing left to download: everything on your list is downloaded or on Kindle/Audible.</div>` : rows.map(e => {
    const chips = [...e.books.filter(b => b.released).map(b => [b.position, b.read ? "read" : b.downloaded ? "have" : e.source === "kindle" ? "kindle" : "need", b.title]),
      ...e.missing.filter(m => !m.title).map(m => [m.position, "need", dlName(e, m)]),
      ...e.on_kindle.filter(m => !m.title).map(m => [m.position, "kindle", dlName(e, m)])].sort((a, b) => (a[0] ?? 1e9) - (b[0] ?? 1e9));
    const word = { read: "read", have: "downloaded", kindle: "on Kindle/Audible", need: "not downloaded" };
    return `<div class="dl"><div>${panelLink(e)} <span class="sub">${esc(e.author)}</span>
        <div class="dl-chips">${chips.map(([n, c, t]) => `<span class="dl-chip ${c}" title="${esc(t)}: ${word[c]}">${n == null ? "?" : num(n)}</span>`).join("")}</div>
        <div class="sub">${e.downloaded}${e.total_books ? ` of ${e.total_books}` : ""} downloaded${e.unmatched_files.length ? ` · ${e.unmatched_files.length} more on Audiobookshelf without a clear number: ${e.unmatched_files.map(esc).join("; ")}` : ""} ${kindleBox(e)}</div></div>
      <div class="dl-items">${e.missing.length ? e.missing.map((m, i) => dlItem(e, m, i)).join("") : `<span class="muted small">Nothing left to download.</span>`}</div></div>`;
  }).join("");
}
card({
  tab: "next", span: 12, title: "Download checklist", sub: "Every book still missing from Audiobookshelf, in the same order as your list. Books you've already read are left out. Tick On Kindle/Audible for a series you don't need to download.",
  async html() {
    await loadWant();
    return `<div class="toolbar" id="downloads"><select id="dl-author" class="search slim" aria-label="Author"></select>
        <label class="small"><input type="checkbox" id="dl-all" ${dlAll ? "checked" : ""}> Show series with nothing to download too</label>
        <span class="small" id="dl-sum"></span><span class="spacer"></span>
        <button class="btn" id="dl-copy">Copy list</button><button class="btn" id="dl-check">Check Audiobookshelf now</button></div>
      <div class="legend"><span><i style="background:var(--s1)"></i>read</span><span><i style="background:var(--s3)"></i>downloaded</span><span><i style="background:var(--s5)"></i>on Kindle/Audible</span><span><i style="background:var(--empty);box-shadow:inset 0 0 0 1px var(--axis)"></i>not downloaded</span></div>
      <div id="dl-out" class="dl-list"></div>`;
  },
  after(el) {
    drawDownloads();
    el.addEventListener("change", e => {
      const t = e.target;
      if (t.id === "dl-author") dlAuthor = t.value;
      else if (t.id === "dl-all") dlAll = t.checked;
      else return;
      drawDownloads();
    });
    $("#dl-copy", el)?.addEventListener("click", () => {
      const text = dlRows().map(e => [e, e.missing.filter((m, i) => !dlGot.has(dlKey(e, m, i)))]).filter(([, ms]) => ms.length)
        .map(([e, ms]) => `${e.name} (${e.author})\n${ms.map(m => `  ${m.title && m.position != null ? `${num(m.position)} ` : ""}${dlName(e, m)}`).join("\n")}`).join("\n\n");
      copyText(text, "List copied.");
    });
    $("#dl-check", el)?.addEventListener("click", async e => {
      e.target.disabled = true; e.target.textContent = "Checking…";
      try { const r = await api("POST", "/api/abs/sync"); FINISH = null; toast(`Read ${fmt(r.items)} audiobooks.`); await absReload(); }
      catch (err) { e.target.disabled = false; e.target.textContent = "Check Audiobookshelf now"; toast(err.message, 8000); }
    });
  },
});
card({
  tab: "next", span: 7, title: "Suggestions", sub: "Downloaded or on your Goodreads to-read shelf, not started, not on the list",
  async html() {
    SUGGEST ??= await api("GET", "/api/want/suggestions");
    await loadAbs();
    const main = ABS.libraries.find(l => l.id === absLib)?.name || (absLib === "all" ? null : ABS.libraries[0]?.name);
    const rows = SUGGEST.map((s, i) => ({ ...s, i })).filter(s => !s.library || !main || s.library === main);
    return listTable(rows, [
      { h: "Series", f: s => `<b>${esc(s.name)}</b><div class="sub">${esc(s.author)}</div>` },
      { h: "Downloaded", num: true, f: s => s.downloaded ? `${s.downloaded}<div class="sub">${hrs(s.hours)}</div>` : "—" },
      { h: "To-read shelf", num: true, f: s => s.to_read_shelf || "—" },
      { h: "", f: s => `<span class="row-actions"><button class="mini" data-w="suggest" data-i="${s.i}">Add</button><button class="mini" data-w="suggest-ignore" data-i="${s.i}">Not interested</button></span>` },
    ]);
  },
});
card({
  tab: "next", span: 5, title: "Google Sheet", sub: "Keeps this list and the “What's next” tab of your sheet the same, whichever one you edit",
  async html() {
    SHEET ??= await api("GET", "/api/sheet/status");
    const paste = `<details style="margin-top:12px"><summary class="small muted">Paste rows from any spreadsheet instead</summary>
      <textarea id="sheet" class="search" rows="5" style="max-width:none;margin-top:8px" aria-label="Spreadsheet cells" placeholder="Series	Author	Books	Category	Complete"></textarea>
      <div class="toolbar" style="margin-top:8px"><button class="btn" data-w="sheet-preview">Check it</button><span id="sheet-go"></span></div><div id="sheet-out" class="small"></div></details>`;
    if (SHEET.connected && !sheetSetup) return `<div class="toolbar"><button class="btn primary" data-w="sheet-sync">Sync with sheet</button>
        <span class="small muted">${SHEET.last_sync ? `last synced ${SHEET.last_sync.replace("T", " ").slice(0, 16)} UTC` : "never synced"}</span></div>
      <div id="sync-out" class="small">${sheetResult ? syncReport(sheetResult) : `<p class="muted">If the same cell changed in both places, the sheet wins and you'll see it listed here. Grey columns in the sheet are filled in by this app.</p>`}</div>
      <button class="mini" data-w="sheet-setup">Connection settings</button>${paste}`;
    return `<ol class="small" style="padding-left:18px;margin:0">
        <li>In your sheet, open <b>Extensions → Apps Script</b> and delete what's in the editor.</li>
        <li><button class="mini" data-w="script-copy">Copy the script</button> and paste it there, then save.</li>
        <li>Choose <b>Deploy → New deployment → Web app</b>. Set <b>Execute as</b> to <b>Me</b> and <b>Who has access</b> to <b>Anyone</b>, then deploy and allow access.</li>
        <li>Paste the web app URL here:</li></ol>
      <textarea id="gs-src" class="search" rows="4" readonly hidden style="max-width:none" aria-label="Apps Script"></textarea>
      <div class="toolbar" style="margin-top:8px"><input class="search" id="gs-url" placeholder="https://script.google.com/macros/s/…/exec" aria-label="Web app URL"><button class="btn primary" data-w="sheet-connect">Connect</button>
      ${SHEET.connected ? `<button class="btn" data-w="sheet-setup">Cancel</button>` : ""}</div>${paste}`;
  },
});
function syncReport(r) {
  const list = (title, rows, f = esc) => rows.length ? `<p><b>${title}</b><br>${rows.slice(0, 12).map(f).join("<br>")}${rows.length > 12 ? `<br>and ${rows.length - 12} more` : ""}</p>` : "";
  return `<p>${esc(r.summary[0].toUpperCase() + r.summary.slice(1))}.</p>
    ${list("Changed in both places, sheet kept", r.clashes, c => `${esc(c.name)}, ${esc(c.column)}: “${esc(c.sheet)}” replaced “${esc(c.app)}”`)}
    ${list("Couldn't use", r.problems)}${list("Added from the sheet", r.added_here)}${list("Removed here", r.removed_here)}
    ${list("Changed from the sheet", r.changed_here, c => `${esc(c.name)}, ${esc(c.column)}: ${esc(c.to || "blank")}`)}${list("Removed from the sheet", r.removed_from_sheet)}`;
}
async function sheetSync(missing = "ask") {
  const r = await fetch("/api/sheet/sync", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ missing }) });
  const j = await r.json();
  if (r.status === 409 && j.detail?.missing) {
    if (confirm(`${j.detail.message}\n\nPut these rows back in the sheet?\n${j.detail.missing.slice(0, 10).join(", ")}${j.detail.missing.length > 10 ? "…" : ""}`)) return sheetSync("restore");
    return null;
  }
  if (!r.ok) throw new Error(typeof j.detail === "string" ? j.detail : r.statusText);
  return j;
}

async function wantAct(el) {
  const a = el.dataset.w, id = +el.dataset.id;
  const added = async (body, extra = "") => {
    const e = await api("POST", "/api/want", { desire: +$("#wa-d").value, ...body });
    found = null; SUGGEST = null; $("#wa-q").value = ""; $("#wa-a").value = "";
    toast(`Added ${e.name}.${e.match_status === "pending" ? " Looking it up on Hardcover in the background." : ""}${extra}`);
    WANT = null;
    if (e.match_status === "pending") pollSync();
    await render();
  };
  try {
    if (a === "panel") return openPanel(id);
    if (a === "note") { openPanel(id); const t = $("#p-note"); t.focus(); return t.setSelectionRange(t.value.length, t.value.length); }
    if (a === "fix") {
      fixId = fixId === id && panelId === id ? null : id;
      if (panelId === id) drawPanel(); else openPanel(id);
      return $("#fix-author")?.focus();
    }
    if (a === "author-save") {
      const author = $("#fix-author").value.trim(), e = WANT.find(x => x.id === id);
      if (author !== e.author) {
        const r = await api("PATCH", `/api/want/${id}`, { author });
        toast(r.author ? `${r.name} is by ${r.author}.` : "Author cleared.");
      }
      fixId = null;
    }
    if (a === "panel-close") return $("#panel").close();
    if (a === "pick") {
      const r = found[el.dataset.src][+el.dataset.i];
      el.disabled = true; el.textContent = "Adding…";
      return await added({ name: r.name, author: r.author || "", hardcover_series_id: r.hardcover_series_id ?? (el.dataset.src === "hardcover" ? r.id : null) });
    }
    if (a === "manual") {
      const name = $("#wa-q").value.trim();
      if (!name) return $("#wa-q").focus();
      return await added({ name, author: $("#wa-a").value.trim(), kind: el.dataset.kind });
    }
    if (a === "suggest") { const s = SUGGEST[+el.dataset.i]; el.disabled = true; return await added({ name: s.name, author: s.author, desire: 3 }); }
    if (a === "desire") {  // shown at once, saved behind the scenes
      const at = WANT.findIndex(e => e.id === id), old = WANT[at], desire = +el.dataset.n;
      const hidden = desire < 2 && (old.status === "want" || old.status === "waiting");
      WANT[at] = { ...old, desire, hidden }; refreshWantLocal();
      if (hidden && !old.hidden) toast(`${old.name} is hidden. Find it under Not interested or by searching.`, 6000);
      if (old.hidden && !hidden) toast(`${old.name} is back on your list.`);
      try {
        const e = await api("PATCH", `/api/want/${id}`, { desire });
        if (old.hidden && !e.hidden && e.match_status === "pending") pollSync();
      } catch (err) { WANT = null; await render(); throw err; }
      return;
    }
    if (a === "copy-titles") { const names = shownTitles(); return copyText(names.join("\n"), `Copied ${titleCount(names.length)}.`); }
    if (a === "to-downloads") return $("#downloads").closest(".card").scrollIntoView({ behavior: "smooth" });
    if (a === "clear-filters") { wantFilter = {}; return drawWant(); }
    if (a === "restore") {
      const e = await api("PATCH", `/api/want/${id}`, { status: "want", ...(el.dataset.desire !== "keep" && { desire: 3 }) });
      toast(`${e.name} is back on your list.`); if (e.match_status === "pending") pollSync();
      found = null; const box = $("#want-found"); if (box) box.innerHTML = "";
    }
    if (a === "suggest-ignore") {
      const s = SUGGEST[+el.dataset.i]; el.disabled = true;
      await api("POST", "/api/want", { name: s.name, author: s.author, desire: 1 });
      toast(`${s.name} is hidden. It's under Not interested if you change your mind.`); SUGGEST = WANT = null; return await render();
    }
    if (a === "done") await api("PATCH", `/api/want/${id}`, { status: "done" });
    if (a === "remove") {
      const e = WANT.find(x => x.id === id);
      if (!confirm(`Remove ${e.name} from your list?`)) return;
      await api("DELETE", `/api/want/${id}`); SUGGEST = null;
    }
    if (a === "sheet-setup") { sheetSetup = !sheetSetup; return await render(); }
    if (a === "script-copy") {
      const t = $("#gs-src"); t.value = await (await fetch("/api/sheet/script")).text(); t.hidden = false; t.select();
      const ok = document.execCommand("copy");  // works on plain http too
      return toast(ok ? "Script copied." : "Press Ctrl+C to copy the selected script.");
    }
    if (a === "sheet-connect") {
      el.disabled = true; el.textContent = "Checking…";
      try { await api("POST", "/api/sheet/connect", { url: $("#gs-url").value.trim() }); } catch (e) { el.disabled = false; el.textContent = "Connect"; throw e; }
      SHEET = null; sheetSetup = false; toast("Connected. Press Sync with sheet to fill the new tab."); return await render();
    }
    if (a === "sheet-sync") {
      el.disabled = true; el.textContent = "Syncing…";
      try { const r = await sheetSync(); if (!r) return; sheetResult = r; toast(`Sheet: ${r.summary}. Details are in the Google Sheet box below.`, 8000); } finally { el.disabled = false; el.textContent = "Sync with sheet"; }
      WANT = SUGGEST = SHEET = null;
      if (sheetResult?.sync_started) pollSync();
      return await render();
    }
    if (a === "sheet-preview") {
      const r = await api("POST", "/api/want/import", { text: $("#sheet").value, dry_run: true });
      sheetPreview = $("#sheet").value;
      $("#sheet-out").innerHTML = `<p><b>${r.rows.length}</b> rows. Using: ${Object.entries(r.mapped).map(([f, h]) => `${esc(h)} → ${esc(f.replaceAll("_", " "))}`).join(", ")}.${r.ignored.length ? ` Ignoring: ${r.ignored.map(esc).join(", ")}.` : ""}</p>
        <p class="muted">${r.rows.slice(0, 5).map(x => esc([x.name, x.author, x.category, x.total_books && `${x.total_books} books`].filter(Boolean).join(" · "))).join("<br>")}${r.rows.length > 5 ? "<br>…" : ""}</p>`;
      $("#sheet-go").innerHTML = `<button class="btn primary" data-w="sheet-import">Add ${r.rows.length} rows</button>`;
      return;
    }
    if (a === "sheet-import") {
      const r = await api("POST", "/api/want/import", { text: sheetPreview });
      toast(`Added ${r.added.length}${r.already_listed.length ? `, ${r.already_listed.length} already listed` : ""}.${r.sync_started ? " Matching on Hardcover in the background." : ""}`, 8000);
      WANT = SUGGEST = null;
      if (r.sync_started) pollSync();
      return await render();
    }
    await refreshWant();
  } catch (e) { toast(e.message, 8000); if (el.disabled) { el.disabled = false; if (el.textContent === "Adding…") el.textContent = "Add"; } }
}
document.addEventListener("click", e => { const b = e.target.closest("[data-w]"); if (b) wantAct(b); });
document.addEventListener("change", async e => {
  const f = e.target.dataset?.wf;
  if (!f) return;
  const v = e.target.value.trim();
  try { await api("PATCH", `/api/want/${e.target.dataset.id}`, { [f]: f === "is_complete" ? (v === "" ? null : v === "true") : v || null }); }
  catch (err) { toast(err.message, 8000); }
  await refreshWant();
});

// ------------------------------------------------------------ audiobooks -----
async function loadAbs() {
  ABS ??= await api("GET", "/api/abs/library");
  ABS_STATUS ??= await api("GET", "/api/abs/status");
}
const inLib = x => { const l = ABS.libraries.find(l => l.id === absLib); return !l || x.library === l.name; };
const when = ms => ms ? new Date(ms).toISOString().slice(0, 10) : "—";
async function absReload() { ABS = ABS_STATUS = WANT = SUGGEST = GAPS = null; await render(); }

card({
  tab: "audio", span: 12, plain: true,
  async html() {
    await loadAbs();
    if (!ABS_STATUS.configured) return `<div class="toolbar"><span class="muted">Audiobookshelf isn't connected. Add <code>ABS_URL</code> and <code>ABS_API_TOKEN</code> to <code>.env</code> and restart.</span></div>`;
    const every = [...ABS.standalone, ...ABS.series.flatMap(g => g.books)].filter(inLib), sum = f => every.reduce((n, b) => n + f(b), 0);
    const t = (l, v, n) => `<div class="tile"><div class="label">${l}</div><div class="value">${v}</div><div class="note">${n}</div></div>`;
    const unread = sum(b => !b.read);
    return `<div class="toolbar"><button class="btn primary" id="abs-sync">Refresh from Audiobookshelf</button>
        <span class="small muted">${ABS_STATUS.last_sync ? `last refreshed ${ABS_STATUS.last_sync.replace("T", " ").slice(0, 16)} UTC` : "never refreshed"}${ABS_STATUS.auto_sync_minutes ? ` · auto every ${ABS_STATUS.auto_sync_minutes} min` : ""}</span>
        ${ABS_STATUS.last_error ? `<span class="small" style="color:var(--neg)">${esc(ABS_STATUS.last_error)}</span>` : ""}<span class="spacer"></span>
        ${ABS.libraries.length < 2 ? "" : `<label class="small">Library <select id="abs-lib"><option value="all">All libraries</option>${ABS.libraries.map(l => `<option value="${esc(l.id)}" ${l.id === absLib ? "selected" : ""}>${esc(l.name)} (${fmt(l.items)})</option>`).join("")}</select></label>`}</div>
      <div class="tiles" style="margin-top:12px">${t("Audiobooks", fmt(every.length), `${fmt(ABS.series.filter(inLib).length)} series`)}
        ${t("Read", fmt(every.length - unread), `${fmt(sum(b => b.read && !b.finished))} known only from Goodreads`)}
        ${t("Unread", fmt(unread), `${fmt(sum(b => !b.read && b.progress > 0))} in progress`)}
        ${t("Unread hours", fmt(Math.round(sum(b => b.hours_left))), `of ${fmt(Math.round(sum(b => b.hours)))} h in total`)}</div>`;
  },
  after(el) {
    $("#abs-lib", el)?.addEventListener("change", e => { absLib = e.target.value; localStorage.setItem("absLib", absLib); render(); });
    $("#abs-sync", el)?.addEventListener("click", async e => {
      e.target.disabled = true; e.target.textContent = "Refreshing…";
      try { const r = await api("POST", "/api/abs/sync"); toast(`Read ${fmt(r.items)} audiobooks.`); FINISH = null; } catch (err) { toast(err.message, 8000); }
      await absReload();
    });
  },
});

card({
  tab: "audio", span: 12, title: "Clear out “Continue listening”",
  sub: "Marks nearly finished books as finished on Audiobookshelf, dated to when you last played them. You can undo it.",
  async html() {
    await loadAbs();
    if (!ABS_STATUS.configured) return `<div class="empty">Needs Audiobookshelf</div>`;
    const u = ABS_STATUS.undoable;
    const undo = u ? `<button class="btn" id="fin-undo" data-batch="${esc(u.batch)}">Undo the last ${u.books} (${esc(u.applied_at.slice(0, 10))})</button>` : "";
    try { FINISH ??= await api("GET", `/api/abs/finish?threshold=${finishPct / 100}`); }
    catch (e) { return `<div class="toolbar"><span style="color:var(--neg)">${esc(e.message)}</span>${undo}</div>`; }
    const n = FINISH.length;
    return `<div class="toolbar"><button class="btn primary" id="fin-go" ${n ? "" : "disabled"}>Mark <span id="fin-n">${n}</span> as finished</button>
        <label class="small">more than <input type="number" id="fin-pct" class="search slim id" style="width:64px" min="50" max="99" value="${finishPct}"> % listened</label>${undo}</div>
      ${n ? `<div class="table-wrap" style="max-height:340px"><table><thead><tr><th><input type="checkbox" id="fin-all" checked aria-label="Select all"></th><th>Book</th><th class="num">Listened</th><th class="num">Left</th><th class="num">Last played</th></tr></thead><tbody>
        ${FINISH.map(b => `<tr><td><input type="checkbox" class="fin-cb" value="${esc(b.item_id)}" checked aria-label="Select ${esc(b.title)}"></td><td>${titleCell(b)}</td>
          <td class="num">${(b.progress * 100).toFixed(1)}%</td><td class="num" data-v="${b.minutes_left}">${b.minutes_left} min</td>
          <td class="num">${when(b.last_played)}${Date.now() - b.last_played < 3 * 864e5 && b.minutes_left > 10 ? `<div class="sub">still listening?</div>` : ""}</td></tr>`).join("")}</tbody></table></div>`
        : `<div class="empty">Nothing over ${finishPct}% is waiting to be finished.</div>`}`;
  },
  after(el) {
    const picked = () => [...el.querySelectorAll(".fin-cb:checked")].map(c => c.value);
    $("#fin-all", el)?.addEventListener("change", e => el.querySelectorAll(".fin-cb").forEach(c => (c.checked = e.target.checked)));
    el.addEventListener("change", e => { if (e.target.matches(".fin-cb, #fin-all")) { const n = picked().length; $("#fin-n", el).textContent = n; $("#fin-go", el).disabled = !n; } });
    $("#fin-pct", el)?.addEventListener("change", e => { finishPct = Math.max(50, Math.min(99, +e.target.value || 85)); FINISH = null; render(); });
    $("#fin-go", el)?.addEventListener("click", async e => {
      const ids = picked();
      if (!ids.length || !confirm(`Mark ${ids.length} books as finished on Audiobookshelf?`)) return;
      e.target.disabled = true;
      try {
        const r = await api("POST", "/api/abs/finish", { threshold: finishPct / 100, item_ids: ids });
        toast(`Marked ${r.finished.length} as finished.${r.failed.length ? ` ${r.failed.length} couldn't be updated.` : ""}`, 8000);
      } catch (err) { toast(err.message, 8000); }
      FINISH = null; await absReload();
    });
    $("#fin-undo", el)?.addEventListener("click", async e => {
      if (!confirm("Put those books back to in progress, at the positions they had?")) return;
      try { const r = await api("POST", "/api/abs/finish/undo", { batch: e.target.dataset.batch }); toast(`Restored ${r.restored} books.`); } catch (err) { toast(err.message, 8000); }
      FINISH = null; await absReload();
    });
  },
});

card({
  tab: "audio", span: 12, title: "Mark these read on Goodreads", sub: "Finished on Audiobookshelf, but not read in your latest Goodreads export. They also drop off by themselves after your next import.",
  async html() {
    GAPS ??= await api("GET", "/api/goodreads/missing?include_handled=true");
    const rows = GAPS.filter(b => gapsAll || !b.handled), hidden = GAPS.filter(b => b.handled).length;
    const more = hidden ? `<div class="toolbar"><button class="mini" id="gaps-all">${gapsAll ? "Hide" : "Show"} ${hidden} already done</button></div>` : "";
    if (!rows.length) return `<div class="empty">Goodreads has everything you've finished.</div>${more}`;
    return listTable(rows, [
      { h: "Book", f: b => `<a href="${esc(b.goodreads_url)}" target="_blank" rel="noopener">${esc(b.title)}</a><div class="sub">${esc(b.author)}${b.goodreads_shelf ? ` · on your ${esc(b.goodreads_shelf)} shelf` : ""}</div>` },
      { h: "Started", num: true, f: b => b.started || "—" },
      { h: "Finished", num: true, f: b => b.date_reliable ? `<b>${b.finished}</b>` : `<span class="muted" title="Many books were marked finished on this day">~${b.finished || "unknown"}</span><div class="sub">bulk-marked</div>` },
      { h: "", f: b => `<button class="mini" data-gap="${esc(b.item_id)}" data-on="${b.handled ? "" : "1"}">${b.handled ? "Put back" : "Done"}</button>` },
    ]) + more;
  },
  after(el) {
    el.addEventListener("click", async e => {
      if (e.target.id === "gaps-all") { gapsAll = !gapsAll; return render(); }
      const b = e.target.closest("[data-gap]");
      if (!b) return;
      try { await api("POST", `/api/goodreads/missing/${encodeURIComponent(b.dataset.gap)}/handled`, { on: !!b.dataset.on }); } catch (err) { return toast(err.message, 8000); }
      GAPS = null; render();
    });
  },
});

const ABS_VIEWS = { unread: ["Unread left", g => g.left > 0], started: ["Started", g => g.left > 0 && (g.read > 0 || g.listening > 0)], fresh: ["Not started", g => !g.read && !g.listening], read: ["All read", g => !g.left], all: ["Everything", () => true] };
function absTable() {
  const q = absQ.toLowerCase(), hit = s => s.toLowerCase().includes(q);
  const listed = new Map((WANT || []).flatMap(e => [e.name, e.hardcover_name].filter(Boolean).map(s => [s.toLowerCase(), e])));
  const rows = ABS.series.map((g, i) => ({ ...g, i })).filter(g => inLib(g) && ABS_VIEWS[absView][1](g) && (hit(`${g.name} ${g.author}`) || g.books.some(b => hit(b.title))));
  if (!rows.length) return `<div class="empty">No series here.</div>`;
  return `<div class="table-wrap tall"><table class="abs"><thead><tr><th>Series</th><th>Progress</th><th class="num">Left</th><th class="num">Hours left</th><th class="num">Downloaded</th><th class="num">Last played</th><th></th></tr></thead><tbody>
    ${rows.map(g => { const open = absOpen.has(g.i);
      return `<tr><td><button class="disclose" data-abs-open="${g.i}" aria-expanded="${open}" aria-label="Show books">${open ? "▾" : "▸"}</button><b>${esc(g.name)}</b>${g.is_complete ? ` <span class="pill">complete</span>` : ""}<div class="sub">${esc(g.author)}</div></td>
        <td style="min-width:150px" data-v="${g.read / g.have}"><div class="meter thin"><div style="width:${g.read / g.have * 100}%"></div></div><span class="small muted">${g.read} of ${g.have} read${g.listening ? ` · ${g.listening} in progress` : ""}</span></td>
        <td class="num">${g.left}</td><td class="num" data-v="${g.hours_left}">${hrs(g.hours_left)}</td>
        <td class="num" data-v="${g.have}">${g.have}${g.released ? `<div class="sub">of ${g.released} released</div>` : ""}</td><td class="num ${g.last_played ? "" : "never"}">${when(g.last_played)}</td>
        <td>${listed.has(g.name.toLowerCase()) ? `<span class="pill">${listed.get(g.name.toLowerCase()).hidden ? "not interested" : "on your list"}</span>` : g.left ? `<button class="mini" data-abs-add="${g.i}">Add to list</button>` : ""}</td></tr>
        ${open ? `<tr class="detail"><td colspan="7"><div class="vol-list">${g.books.map(b => `<div class="${b.read ? "is-read" : ""}"><span class="muted">${b.position == null ? "" : num(b.position) + (b.position_end > b.position ? `–${b.position_end}` : "")}</span> ${esc(b.title)} <span class="small muted">${hrs(b.hours)}</span>
          ${b.read ? pill(b.finished ? "finished" : "read on Goodreads", "s1") : b.progress > 0 ? pill(`${Math.round(b.progress * 100)}% listened`, "s2") : ""}</div>`).join("")}</div></td></tr>` : ""}`; }).join("")}
  </tbody></table></div>`;
}
card({
  tab: "audio", span: 12, title: "Your audiobook series", sub: "What you own, what you've read there or on Goodreads, and how much is left",
  async html() {
    await loadAbs(); await loadWant();
    return `<div class="toolbar"><input class="search" id="abs-q" placeholder="Filter by series, author, title" aria-label="Filter series" value="${esc(absQ)}">
      <select id="abs-view" class="search slim" aria-label="Show">${Object.entries(ABS_VIEWS).map(([k, [l]]) => `<option value="${k}" ${k === absView ? "selected" : ""}>${l}</option>`).join("")}</select></div><div id="abs-table">${absTable()}</div>`;
  },
  after(el) {
    const draw = () => ($("#abs-table").innerHTML = absTable());
    $("#abs-q", el)?.addEventListener("input", e => { absQ = e.target.value; draw(); });
    $("#abs-view", el)?.addEventListener("change", e => { absView = e.target.value; draw(); });
    el.addEventListener("click", async e => {
      const o = e.target.closest("[data-abs-open]"), a = e.target.closest("[data-abs-add]");
      if (o) { const i = +o.dataset.absOpen; absOpen.has(i) ? absOpen.delete(i) : absOpen.add(i); draw(); }
      if (a) {
        const g = ABS.series[+a.dataset.absAdd]; a.disabled = true;
        try { const r = await api("POST", "/api/want", { name: g.name, author: g.author }); toast(`Added ${r.name} to What's next.`); if (r.match_status === "pending") pollSync(); }
        catch (err) { toast(err.message, 8000); }
        SUGGEST = null; await loadWant(true); draw();
      }
    });
  },
});
card({
  tab: "audio", span: 12, title: "Not in a series", sub: "Standalone audiobooks, or files whose series isn't filled in on Audiobookshelf",
  async html() {
    await loadAbs();
    return listTable(ABS.standalone.filter(inLib), [
      { h: "Book", f: titleCell }, { h: "Length", num: true, f: b => hrs(b.hours) }, { h: "Added", num: true, f: b => when(b.added_at) },
      { h: "Status", f: b => b.read ? pill(b.finished ? "finished" : "read on Goodreads", "s1") : b.progress > 0 ? pill(`${Math.round(b.progress * 100)}% listened`, "s2") : pill("unread") },
    ]);
  },
});

load();
