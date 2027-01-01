/* Codex — every chart is a card registered with card(); tabs render lazily. */
"use strict";

const $ = (s, el = document) => el.querySelector(s);
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const fmt = n => n == null ? "—" : Number(n).toLocaleString();
const compact = n => n == null ? "—" : Intl.NumberFormat(undefined, { notation: "compact", maximumFractionDigits: 1 }).format(n);
const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
const DOW = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
const SRC = { series_neighbor: "dated from neighbouring books in the series", row_order: "dated from its place in the Goodreads export", date_added_fallback: "dated by when it was added" };
const finished = b => b.estimated ? `<span class="muted" title="No Date Read in Goodreads — ${esc(SRC[b.source] || "inferred")}">~${b.date_read}</span>` : (b.date_read ?? "");
const hcBook = (slug, text) => slug ? `<a href="https://hardcover.app/books/${encodeURIComponent(slug)}" target="_blank" rel="noopener">${text}</a>` : text;
const hcSeries = (slug, text) => slug ? `<a href="https://hardcover.app/series/${encodeURIComponent(slug)}" target="_blank" rel="noopener">${text}</a>` : text;
async function post(url, body = {}) {
  const r = await fetch(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(j.detail || r.statusText);
  return j;
}
const stars = r => r ? "★".repeat(r) + "☆".repeat(5 - r) : "unrated";

let S = null;          // stats payload
// Calendar maths on the server's "YYYY-MM-DD". new Date("2027-01-01") is midnight UTC, which west of Greenwich is
// still 31 Dec, so never mix it with local getters such as getFullYear(): stay in UTC or use the string.
const thisYear = () => +S.today.slice(0, 4);
const dayOfYear = () => (Date.parse(S.today) - Date.UTC(thisYear(), 0, 1)) / 864e5 + 1;
const daysInYear = () => (Date.UTC(thisYear() + 1, 0, 1) - Date.UTC(thisYear(), 0, 1)) / 864e5;
const PROJECT_FROM_DAY = 14;  // one book on 1 January is not "on track for ~365"
let BOOKS = null;      // /api/books, fetched on demand
let IMPORTS = null;    // /api/imports, fetched on demand
let RADAR = null;      // /api/radar
let DISCOVER = null;   // /api/discover, fetched on demand
let DATES = null;      // /api/dates, fetched on demand
let current = location.hash.slice(1) || localStorage.getItem("tab") || "overview";
const charts = [];     // live echarts instances

// ---------------------------------------------------------------- theme ----
function P() {
  const cs = getComputedStyle(document.documentElement);
  const v = n => cs.getPropertyValue(n).trim();
  return {
    surface: v("--surface"), ink: v("--ink"), ink2: v("--ink-2"), muted: v("--muted"), grid: v("--grid"),
    axis: v("--axis"), empty: v("--empty"), neg: v("--neg"), pos: v("--pos"),
    s: [1, 2, 3, 4, 5, 6, 7, 8].map(i => v(`--s${i}`)),
    seq: [1, 2, 3, 4, 5, 6, 7].map(i => v(`--seq-${i}`)),
    font: v("--font"),
  };
}
const THEMES = ["system", "light", "dark"];
function applyTheme(t) {
  if (t === "system") document.documentElement.removeAttribute("data-theme");
  else document.documentElement.setAttribute("data-theme", t);
  $("#theme").title = `Theme: ${t}`;
  $("#theme").textContent = { system: "Auto", light: "Light", dark: "Dark" }[t];
}
let theme = localStorage.getItem("theme") || "system";
applyTheme(theme);
$("#theme").onclick = () => {
  theme = THEMES[(THEMES.indexOf(theme) + 1) % 3];
  localStorage.setItem("theme", theme);
  applyTheme(theme);
  render();
};
matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => theme === "system" && render());

// ------------------------------------------------------- echarts helpers ----
function base(p, opt) {
  return Object.assign({
    animationDuration: 500,
    textStyle: { fontFamily: p.font, color: p.ink2 },
    grid: { left: 8, right: 24, top: 24, bottom: 4, containLabel: true },
    tooltip: {
      trigger: "axis", backgroundColor: p.surface, borderColor: p.grid, textStyle: { color: p.ink, fontSize: 12.5 },
      axisPointer: { type: "line", lineStyle: { color: p.axis } }, confine: true,
    },
  }, opt);
}
const axisCommon = p => ({
  axisLine: { lineStyle: { color: p.axis } }, axisTick: { show: false },
  axisLabel: { color: p.muted, fontSize: 11.5 }, splitLine: { lineStyle: { color: p.grid } },
  nameTextStyle: { color: p.muted, fontSize: 11.5 },
});
const cat = (p, data, extra = {}) => {
  const ax = axisCommon(p);
  if (data.length <= 16) ax.axisLabel = { ...ax.axisLabel, interval: 0, hideOverlap: false };
  return Object.assign({ type: "category", data, ...ax, splitLine: { show: false } }, extra);
};
const val = (p, extra = {}) => Object.assign({ type: "value", ...axisCommon(p), axisLine: { show: false }, minInterval: 1 }, extra);
const bar = (p, data, extra = {}) => Object.assign({
  type: "bar", data, barMaxWidth: 24, barCategoryGap: "28%",
  itemStyle: { color: p.s[0], borderRadius: [4, 4, 0, 0] },
  emphasis: { itemStyle: { opacity: .85 } },
}, extra);
const hbar = (p, data, extra = {}) => bar(p, data, Object.assign({ itemStyle: { color: p.s[0], borderRadius: [0, 4, 4, 0] } }, extra));
const line = (p, data, color, extra = {}) => Object.assign({
  type: "line", data, showSymbol: false, symbolSize: 8, smooth: false,
  lineStyle: { width: 2, color, cap: "round", join: "round" }, itemStyle: { color, borderColor: p.surface, borderWidth: 2 },
}, extra);
const area = color => ({ color, opacity: .1 });

// ------------------------------------------------------------------ cards ----
const TABS = [
  ["overview", "Overview"], ["series", "Series radar"], ["discover", "Discover"], ["time", "Time"], ["books", "Books"],
  ["genres", "Genres & moods"], ["ratings", "Ratings"], ["authors", "Authors & eras"], ["library", "Library & TBR"],
  ["all", "All books"], ["imports", "Imports & sync"],
];
const CARDS = [];
/** def: {tab, title, sub, span, height, chart(p)->option | html()->string | after(el), table()->[headers, rows]} */
const card = def => CARDS.push(def);
const section = (tab, title) => CARDS.push({ tab, section: title });

function listTable(rows, cols) {
  if (!rows?.length) return `<div class="empty">Nothing here yet</div>`;
  return `<div class="table-wrap"><table><thead><tr>${cols.map(c => `<th class="${c.num ? "num" : ""}">${c.h}</th>`).join("")}</tr></thead>
    <tbody>${rows.map((r, i) => `<tr>${cols.map(c => `<td class="${c.num ? "num" : ""}">${c.f(r, i)}</td>`).join("")}</tr>`).join("")}</tbody></table></div>`;
}
const titleCell = b => `${esc(b.title)}<div class="sub">${esc(b.author || "")}</div>`;
function tableHTML([heads, rows]) {
  return `<div class="table-wrap"><table><thead><tr>${heads.map((h, i) => `<th class="${i ? "num" : ""}">${esc(h)}</th>`).join("")}</tr></thead>
    <tbody>${rows.map(r => `<tr>${r.map((c, i) => `<td class="${i ? "num" : ""}">${typeof c === "number" ? fmt(c) : esc(c ?? "—")}</td>`).join("")}</tr>`).join("")}</tbody></table></div>`;
}

// ------------------------------------------------------------- tooltip -----
const tip = $("#tip");
function showTip(e, html) {
  tip.innerHTML = html; tip.hidden = false;
  const r = tip.getBoundingClientRect();
  let x = e.clientX + 14, y = e.clientY + 14;
  if (x + r.width > innerWidth - 8) x = e.clientX - r.width - 14;
  if (y + r.height > innerHeight - 8) y = e.clientY - r.height - 14;
  tip.style.left = x + "px"; tip.style.top = y + "px";
}
const hideTip = () => (tip.hidden = true);

// ============================================================ OVERVIEW =====
card({
  tab: "overview", span: 12, plain: true,
  html() {
    const k = S.kpis, y = thisYear(), goal = S.goal;
    const doy = dayOfYear(), projected = doy >= PROJECT_FROM_DAY ? k.projected_year : null;
    const expected = goal ? goal * doy / daysInYear() : 0;
    const pct = goal ? Math.min(100, k.this_year_books / goal * 100) : 0;
    const diff = goal ? Math.round(k.this_year_books - expected) : 0;
    return `<div class="hero">
      <div><div class="figure">${fmt(k.this_year_books)}</div><div class="caption">books finished in ${y} · ${fmt(k.this_year_pages)} pages${k.this_year_estimated ? `<br><span class="small muted">${k.this_year_estimated} without a Goodreads Date Read — dates inferred</span>` : ""}</div></div>
      <div class="goal">
        ${goal ? `<div class="goal-row"><span>Goal <b>${goal}</b> · ${Math.round(pct)}%</span>
          <span>${diff >= 0 ? `${diff} ahead of pace` : `${-diff} behind pace`}${projected != null ? ` · on track for ~${projected}` : ""}</span></div>
          <div class="meter" title="${k.this_year_books} of ${goal}"><div style="width:${pct}%"></div><i style="left:${Math.min(100, expected / goal * 100)}%" title="Where you'd be at an even pace"></i></div>`
          : `<div class="goal-row"><span>${projected != null ? `On track for ~${projected} books this year` : "Too early in the year for a projection"}</span></div>`}
        <div class="goal-row"><span class="goal-edit">Yearly goal <input id="goal" type="number" min="0" value="${goal || ""}" placeholder="none"></span>
          <span class="muted">${k.days_since_finish != null ? `last finish ${k.days_since_finish === 0 ? "today" : k.days_since_finish === 1 ? "yesterday" : k.days_since_finish + " days ago"}` : ""}</span></div>
      </div></div>`;
  },
  after(el) {
    $("#goal", el).addEventListener("change", async e => {
      await fetch("/api/settings", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ goal: +e.target.value || 0 }) });
      await load();
    });
  },
});

card({
  tab: "overview", span: 12, plain: true,
  html() {
    const k = S.kpis;
    const t = (label, value, note = "") => `<div class="tile"><div class="label">${label}</div><div class="value">${value}</div><div class="note">${note}</div></div>`;
    return `<div class="tiles">
      ${t("Books read, all time", fmt(k.books_read), k.books_undated ? `${k.books_undated} bulk-added, undated` : k.books_estimated ? `${k.books_estimated} with inferred dates` : `${fmt(k.authors)} authors`)}
      ${t("Pages read", compact(k.pages_read), `~${fmt(k.avg_pages)} per book`)}
      ${t("Est. reading time", `${compact(k.hours)} h`, `${compact(k.words)} words at 250 wpm`)}
      ${t("Average rating", k.avg_rating ?? "—", "out of 5 stars")}
      ${t("Monthly streak", `${k.month_streak_current} mo`, `best ${k.month_streak_best} months in a row`)}
      ${t("Currently reading", fmt(k.currently_reading), "")}
      ${t("Want to read", fmt(k.tbr), "on the to-read shelf")}
      ${t("Shelf → finished", k.median_lag_days != null ? `${k.median_lag_days} d` : "—", "median wait after adding")}
      ${RADAR ? t("New in your series", fmt(RADAR.out_now.length), `unread & out now · ${RADAR.upcoming.length} upcoming`) : ""}
      ${RADAR ? t("Series", fmt(RADAR.status.length), `${RADAR.caught_up.length} caught up`) : ""}
    </div>`;
  },
});

card({
  tab: "overview", span: 8, height: 340, title: "The yearly race",
  sub: "Cumulative books by day of year — this year vs. every year before",
  chart(p) {
    const year = thisYear();
    const years = Object.keys(S.race).map(Number);
    const past = years.filter(y => y !== year);
    const best = past.sort((a, b) => S.race[b].at(-1)[1] - S.race[a].at(-1)[1])[0];
    const series = years.map(y => {
      const isCur = y === year, isBest = y === best;
      const color = isCur ? p.s[0] : isBest ? p.s[1] : p.axis;
      return line(p, S.race[y], color, {
        name: isCur ? `${y}` : isBest ? `${y} (best)` : "Earlier years", step: "end", z: isCur ? 5 : isBest ? 4 : 1,
        lineStyle: { width: isCur || isBest ? 2 : 1, color },
        endLabel: (isCur || isBest) ? { show: true, formatter: `${y}: {@[1]}`, color: p.ink2, fontSize: 11.5 } : undefined,
      });
    });
    if (S.goal) series.push(line(p, [[0, 0], [daysInYear(), S.goal]], p.muted, { name: "Goal pace", lineStyle: { width: 1, color: p.muted }, z: 2 }));
    return base(p, {
      grid: { left: 8, right: 90, top: 32, bottom: 4, containLabel: true },
      legend: { top: 0, left: 0, textStyle: { color: p.ink2 }, icon: "roundRect", itemHeight: 3, itemWidth: 14 },
      tooltip: { trigger: "item", formatter: x => `${x.seriesName.replace("Earlier years", "")}<br>day ${x.value[0]}: <b>${x.value[1]}</b> books` },
      xAxis: val(p, { min: 0, max: 366, interval: 30.5, axisLabel: { color: p.muted, formatter: v => MONTHS[Math.round(v / 30.5)] ?? "" }, splitLine: { show: false }, axisLine: { show: true, lineStyle: { color: p.axis } } }),
      yAxis: val(p),
      series,
    });
  },
  table: () => [["Year", "Books"], Object.entries(S.race).map(([y, pts]) => [y, pts.at(-1)[1]]).reverse()],
});

card({
  tab: "overview", span: 4, title: "On the nightstand", sub: "Currently reading",
  html() {
    if (!S.currently_reading.length) return `<div class="empty">Nothing on currently-reading</div>`;
    return `<div class="now">${S.currently_reading.map(b => `<div class="book"><b>${esc(b.title)}</b>
      <span class="muted">${esc(b.author)}</span><div class="small muted">${b.pages ? fmt(b.pages) + " pages · " : ""}${b.days != null ? (b.days ? `first seen reading ${b.days} d ago` : "first seen reading today") : ""}</div></div>`).join("")}</div>`;
  },
});

card({
  tab: "overview", span: 7, title: "Up next in your series",
  sub: "The next volume is out — series you read most recently first",
  when: () => RADAR?.up_next?.length,
  html: () => listTable(RADAR.up_next.slice(0, 10), [
    { h: "Series", f: e => `${hcSeries(e.series_slug, esc(e.series_name))}<div class="sub">${esc(e.author)} · read thru #${e.highest_read}${e.last_read ? ` · last ${e.last_read}` : ""}</div>` },
    { h: "Next", f: e => `${hcBook(e.book_slug, `#${esc(e.position_raw)} ${esc(e.title)}`)}${e.on_to_read ? ` <span class="pill">to-read</span>` : ""}${e.is_new ? ` <span class="pill new">new</span>` : ""}` },
    { h: "Out", num: true, f: e => e.release_date || e.release_year || "" },
  ]),
});
card({
  tab: "overview", span: 5, title: "Coming soon", sub: "Announced books in series you follow",
  when: () => RADAR?.upcoming?.length,
  html: () => listTable(RADAR.upcoming.filter(e => e.release_date).slice(0, 10), [
    { h: "Book", f: e => `${hcBook(e.book_slug, esc(e.title))}<div class="sub">${esc(e.series_name)} #${esc(e.position_raw)}</div>` },
    { h: "Date", num: true, f: e => `${e.release_date}<div class="sub">${daysUntil(e.release_date)}</div>` },
  ]),
});

card({
  tab: "overview", span: 6, height: 300, title: "Books per year",
  chart: p => base(p, {
    xAxis: cat(p, S.per_year.map(r => r.year)), yAxis: val(p),
    series: [bar(p, S.per_year.map(r => ({ value: r.books, itemStyle: { color: r.year === thisYear() ? p.s[0] : p.seq[2], borderRadius: [4, 4, 0, 0] } })),
      { name: "Books", label: { show: true, position: "top", color: p.ink2, fontSize: 11 } })],
  }),
  table: () => [["Year", "Books", "Pages", "Avg rating"], S.per_year.map(r => [String(r.year), r.books, r.pages, r.avg_rating])],
});

card({
  tab: "overview", span: 6, title: "Recently finished",
  html: () => listTable(S.recent, [
    { h: "Book", f: titleCell }, { h: "Rating", f: b => stars(b.rating) }, { h: "Finished", num: true, f: finished },
  ]),
});

// ======================================================== SERIES RADAR =====
const daysUntil = d => { const n = Math.round((new Date(d) - new Date(S?.today || Date.now())) / 864e5); return n === 0 ? "today" : n === 1 ? "tomorrow" : n > 0 ? `in ${n} days` : `${-n} days ago`; };
const STATE = { reading: ["reading", "s2"], behind: ["behind", "s1"], "caught up": ["caught up", "s3"], waiting: ["next announced", "s4"], finished: ["finished", "s7"] };
let radarView = "out_now", radarQ = "", showExtras = false;

function syncBar(meta, extra = "") {
  const j = meta.job;
  const last = meta.last_sync ? `last synced ${meta.last_sync.replace("T", " ").slice(0, 16)} UTC` : "never synced";
  if (!meta.has_token) return `<div class="toolbar"><span class="muted">No Hardcover API key — add <code>HARDCOVER_API_KEY=…</code> to <code>.env</code> and restart.</span></div>`;
  return `<div class="toolbar">
    <button class="btn primary" data-act="sync" ${j.running ? "disabled" : ""}>${j.running ? "Syncing…" : "Sync Hardcover"}</button>
    <button class="btn" data-act="sync-retry" ${j.running ? "disabled" : ""} title="Also retry series that couldn't be matched">Retry unmatched</button>
    <span class="small muted">${j.running ? esc(j.message) : esc(last)}${meta.auto_sync_hours && !j.running ? ` · auto every ${meta.auto_sync_hours} h` : ""}${j.running ? "" : ` · ${fmt(meta.usage.today)} Hardcover calls today`}</span>
    ${j.last_error && !j.running ? `<span class="small" style="color:var(--neg)">${esc(j.last_error)}</span>` : ""}
    <span class="spacer"></span>${extra}</div>`;
}

async function act(el) {
  const a = el.dataset.act, id = el.dataset.id;
  try {
    if (a === "sync" || a === "sync-retry") { await post("/api/sync", { retry_unmatched: a === "sync-retry" }); pollSync(); return render(); }
    if (a === "skip") await post(`/api/release/${id}/skip`, { on: true });
    if (a === "unskip") await post(`/api/release/${id}/skip`, { on: false });
    if (a === "mute") await post(`/api/series/${id}/mute`, { on: true });
    if (a === "unmute") await post(`/api/series/${id}/mute`, { on: false });
    if (a === "extras") await post(`/api/series/${id}/extras`, { on: el.checked });
    if (a === "dskip") { await post(`/api/author-release/${id}/skip`, { on: true }); DISCOVER = null; }
    if (a === "amute") { await post(`/api/author/${id}/mute`, { on: true }); DISCOVER = null; }
    if (a === "aunmute") { await post(`/api/author/${id}/mute`, { on: false }); DISCOVER = null; }
    if (a === "find") return findCandidates(el);
    if (a === "link") {
      toast("Linking and fetching the series from Hardcover…", 20000);
      const r = await post(`/api/series/${id}/link`, { hardcover_series_id: +el.dataset.hc || +$(`#hc-${id}`).value });
      toast(r.message);
    }
    await refreshRadar();
  } catch (e) { toast(e.message, 8000); }
}
document.addEventListener("click", e => { const b = e.target.closest("button[data-act]"); if (b) act(b); });
document.addEventListener("change", e => { const b = e.target.closest("input[data-act]"); if (b) act(b); });

async function findCandidates(el) {
  const id = el.dataset.id, box = $(`#cand-${id}`);
  box.innerHTML = `<span class="small muted">Searching Hardcover…</span>`;
  try {
    const q = $(`#q-${id}`)?.value;
    const by = $(`#qa-${id}`), p = new URLSearchParams({ ...(q && { q }), ...(by && { author: by.value.trim() }) });
    const r = await (await fetch(`/api/series/${id}/candidates?${p}`)).json();
    if (!Array.isArray(r)) throw new Error(r.detail || "search failed");
    box.innerHTML = r.length ? r.slice(0, 6).map(c => `<div class="cand">${hcSeries(c.slug, esc(c.name))} <span class="small muted">${esc(c.author || "no author listed")} · ${c.books ?? "?"} books · score ${c.score}</span>
      <button class="mini" data-act="link" data-id="${id}" data-hc="${c.id}">Link</button></div>`).join("") : `<span class="small muted">No candidates — try a different search.</span>`;
  } catch (e) { box.innerHTML = `<span class="small" style="color:var(--neg)">${esc(e.message)}</span>`; }
}

async function refreshRadar() {
  WANT = null;  // linking a series changes the what's-next list too
  RADAR = await (await fetch(`/api/radar${showExtras ? "?extras=1" : ""}`)).json();
  await render();
}
let syncTimer = null;
function pollSync() {
  clearInterval(syncTimer);
  syncTimer = setInterval(async () => {
    const m = await (await fetch("/api/sync/status")).json();
    if (RADAR) RADAR.meta = m;
    $("#sync-state").textContent = m.job.running ? `⟳ ${m.job.message}` : "";
    document.querySelectorAll(".toolbar .small.muted").forEach(el => { if (m.job.running) el.textContent = m.job.message; });
    if (!m.job.running) { clearInterval(syncTimer); syncTimer = null; $("#sync-state").textContent = ""; toast(m.job.last_error ? `Sync problem: ${m.job.last_error}` : m.job.last_summary || "Sync finished", 8000); load(); }
  }, 2000);
}

const relFilter = rows => { const q = radarQ.toLowerCase(); return q ? rows.filter(r => `${r.series_name || r.name} ${r.title || ""} ${r.author}`.toLowerCase().includes(q)) : rows; };

card({
  tab: "series", span: 12, plain: true,
  html: () => syncBar(RADAR.meta, `<input class="search" id="rq" placeholder="Filter series, title, author…" value="${esc(radarQ)}">
    <label class="small"><input type="checkbox" id="rx" ${showExtras ? "checked" : ""}> novellas &amp; extras</label>
    <a class="btn" href="/calendar.ics" title="Subscribe to this URL in your calendar app">📅 Calendar feed</a>`),
  after(el) {
    $("#rq", el)?.addEventListener("input", e => { radarQ = e.target.value; const t = $("#radar-table"); if (t) t.innerHTML = radarTable(); });
    $("#rx", el)?.addEventListener("change", e => { showExtras = e.target.checked; refreshRadar(); });
  },
});
card({
  tab: "series", span: 12, plain: true,
  html() {
    const t = (label, value, note, view) => `<button class="tile tile-btn ${radarView === view ? "on" : ""}" data-view="${view}"><div class="label">${label}</div><div class="value">${value}</div><div class="note">${note}</div></button>`;
    return `<div class="tiles">
      ${t("Out now, unread", fmt(RADAR.out_now.length), `${RADAR.out_now.filter(e => e.on_to_read).length} already on to-read`, "out_now")}
      ${t("Upcoming", fmt(RADAR.upcoming.length), RADAR.upcoming[0]?.release_date ? `next ${RADAR.upcoming[0].release_date}` : "", "upcoming")}
      ${t("Caught up", fmt(RADAR.caught_up.length), "nothing released left to read", "caught_up")}
      ${t("Unmatched", fmt(RADAR.unmatched.length), "need a Hardcover link", "unmatched")}
      ${t("Muted", fmt(RADAR.muted.length), "not tracked", "muted")}
      ${t("Skipped", "…", "dismissed releases", "skipped")}
    </div>`;
  },
  after(el) { el.addEventListener("click", e => { const b = e.target.closest("[data-view]"); if (b) { radarView = b.dataset.view; render(); } }); },
});

function radarTable() {
  const v = radarView;
  if (v === "out_now" || v === "upcoming") {
    const rows = relFilter(RADAR[v]);
    if (!rows.length) return `<div class="empty">${v === "upcoming" ? "No announced releases." : "You're caught up on everything released!"}</div>`;
    return listTable(rows, [
      { h: "Series", f: r => `<b>${hcSeries(r.series_slug, esc(r.series_name))}</b><div class="sub">${esc(r.author)}${r.highest_read ? ` · read thru #${r.highest_read}` : ""}</div>` },
      { h: "#", f: r => esc(r.position_raw) },
      { h: "Title", f: r => `${hcBook(r.book_slug, esc(r.title))}${r.is_next ? ` <span class="pill next">next</span>` : ""}${r.on_to_read ? ` <span class="pill">to-read</span>` : ""}${r.downloaded ? ` <span class="pill new">downloaded</span>` : ""}${!r.is_main_entry ? ` <span class="pill">extra</span>` : ""}${r.is_new ? ` <span class="pill new">new</span>` : ""}` },
      { h: "Release", num: true, f: r => `${r.release_date || r.release_year || "TBA"}${v === "upcoming" && r.release_date ? `<div class="sub">${daysUntil(r.release_date)}</div>` : ""}` },
      { h: "", f: r => `<span class="row-actions">${v === "out_now" ? `<span data-wl="${r.series_id}">${wantSlot(r.series_id)}</span>` : ""}<button class="mini" data-act="skip" data-id="${r.release_id}" title="Hide this book">Skip</button><button class="mini" data-act="mute" data-id="${r.series_id}" title="Stop tracking this series">Mute series</button></span>` },
    ]);
  }
  if (v === "skipped") return `<div id="skipped">Loading…</div>`;
  const rows = relFilter(RADAR[v]);
  if (!rows.length) return `<div class="empty">No series here.</div>`;
  return listTable(rows, [
    { h: "Series", f: s => `<b>${hcSeries(s.hardcover_slug, esc(s.name))}</b>${s.is_completed ? ` <span class="pill">complete</span>` : ""}${s.goodreads_name !== s.name ? `<div class="sub">Goodreads: ${esc(s.goodreads_name)}</div>` : ""}` },
    { h: "Author", f: s => esc(s.author) },
    { h: "Progress", f: s => `${s.read_count} read${s.highest_read ? ` (thru #${s.highest_read})` : ""}${s.next_release ? `<div class="sub">next: ${esc(s.next_release)}</div>` : ""}` },
    { h: "", f: s => v === "muted" ? `<button class="mini" data-act="unmute" data-id="${s.series_id}">Unmute</button>`
      : v === "unmatched" ? `<div class="linker"><input id="q-${s.series_id}" class="search slim" value="${esc(s.name)}"><button class="mini" data-act="find" data-id="${s.series_id}">Find on Hardcover</button>
          <input id="hc-${s.series_id}" class="search slim id" placeholder="or series id"><button class="mini" data-act="link" data-id="${s.series_id}">Link</button>
          <button class="mini" data-act="mute" data-id="${s.series_id}">Mute</button><div id="cand-${s.series_id}"></div></div>`
      : `<button class="mini" data-act="mute" data-id="${s.series_id}">Mute</button>` },
  ]);
}
card({
  tab: "series", span: 12, title: "Series radar", sub: "Books in series you've read, matched against Hardcover. Read and currently-reading volumes drop off automatically.",
  async html() { await loadWant(); return `<div id="radar-table">${radarTable()}</div>`; },
  async after(el) {
    if (radarView !== "skipped") return;
    const rows = await (await fetch("/api/releases/skipped")).json();
    $("#skipped", el).outerHTML = rows.length ? listTable(rows, [
      { h: "Series", f: r => esc(r.series_name) }, { h: "Book", f: r => `#${esc(r.position_raw || "?")} ${esc(r.title)}` },
      { h: "Release", num: true, f: r => r.release_date || "" }, { h: "", f: r => `<button class="mini" data-act="unskip" data-id="${r.id}">Restore</button>` },
    ]) : `<div class="empty">Nothing skipped</div>`;
  },
});

card({
  tab: "series", span: 7, height: 300, title: "Release calendar", sub: "Announced books in your series and by your authors, next 24 months",
  chart(p) {
    const months = {};
    const add = (d, k, t) => { if (!d || d.length < 7) return; const m = d.slice(0, 7); (months[m] ??= { s: [], a: [] })[k].push(t); };
    RADAR.upcoming.forEach(e => add(e.release_date, "s", `${e.series_name} #${e.position_raw}`));
    (DISCOVER?.upcoming || []).forEach(e => add(e.release_date, "a", `${e.title} — ${e.author}`));
    const horizon = `${thisYear() + 2}${S.today.slice(4, 7)}`;
    const keys = Object.keys(months).sort().filter(k => k <= horizon);
    if (!keys.length) return null;
    const label = k => `${MONTHS[+k.slice(5) - 1]} ${k.slice(2, 4)}`;
    return base(p, {
      legend: { top: 0, left: 0, textStyle: { color: p.ink2 }, icon: "roundRect", itemWidth: 10, itemHeight: 10 },
      grid: { left: 8, right: 8, top: 32, bottom: 4, containLabel: true },
      tooltip: { trigger: "axis", axisPointer: { type: "shadow" }, formatter: x => { const m = months[keys[x[0].dataIndex]]; return `<b>${label(keys[x[0].dataIndex])}</b><br>${[...m.s, ...m.a].map(esc).join("<br>")}`; } },
      xAxis: cat(p, keys.map(label)), yAxis: val(p),
      series: [
        bar(p, keys.map(k => months[k].s.length), { name: "Your series", stack: "r", itemStyle: { color: p.s[0], borderRadius: 0, borderColor: p.surface, borderWidth: 1 } }),
        bar(p, keys.map(k => months[k].a.length), { name: "Your authors", stack: "r", itemStyle: { color: p.s[2], borderRadius: [4, 4, 0, 0], borderColor: p.surface, borderWidth: 1 } }),
      ],
    });
  },
  empty: "No dated upcoming releases yet",
  table: () => [["Release", "Book"], RADAR.upcoming.filter(e => e.release_date).map(e => [e.release_date, `${e.series_name} #${e.position_raw}: ${e.title}`])],
});
card({
  tab: "series", span: 5, height: 300, title: "Where you stand", sub: "Every matched series by state",
  chart(p) {
    const c = {}; RADAR.status.forEach(s => (c[s.state] = (c[s.state] || 0) + 1));
    const keys = Object.keys(STATE).filter(k => c[k]);
    return base(p, {
      tooltip: { trigger: "item", formatter: x => `${x.name}: <b>${x.value}</b> series` },
      legend: { orient: "vertical", right: 0, top: "middle", textStyle: { color: p.ink2 }, icon: "roundRect", itemWidth: 10, itemHeight: 10 },
      series: [{ type: "pie", radius: ["48%", "78%"], center: ["38%", "50%"], padAngle: 1.5, itemStyle: { borderRadius: 4, borderColor: p.surface, borderWidth: 2 },
        label: { show: true, color: p.ink2, formatter: "{c}" }, labelLine: { show: false }, labelLayout: { hideOverlap: true },
        data: keys.map(k => ({ name: STATE[k][0], value: c[k], itemStyle: { color: p.s[+STATE[k][1].slice(1) - 1] } })) }],
    });
  },
  table: () => [["State", "Series"], Object.entries(RADAR.status.reduce((a, s) => (a[s.state] = (a[s.state] || 0) + 1, a), {}))],
});
card({
  tab: "series", span: 12, title: "Every series you follow", sub: "Read volumes against main-series books released so far — most recently read first",
  html() {
    const rows = relFilter(RADAR.status);
    return `<div class="table-wrap" style="max-height:560px"><table><thead><tr><th>Series</th><th>Progress</th><th>State</th><th class="num">Last read</th><th class="num">Next release</th><th class="num" title="Show novellas and #x.5 entries for this series">Extras</th></tr></thead><tbody>
      ${rows.map(s => { const pct = s.released ? Math.min(100, s.read_count / s.released * 100) : 0, st = STATE[s.state];
        return `<tr><td>${hcSeries(s.hardcover_slug, esc(s.name))}<div class="sub">${esc(s.author)}</div></td>
          <td style="min-width:160px"><div class="meter thin"><div style="width:${pct}%"></div></div><span class="small muted">${s.read_count} of ${s.released} released${s.unread_out ? ` · ${s.unread_out} to read` : ""}</span></td>
          <td><span class="pill" style="background:color-mix(in srgb, var(--${st[1]}) 22%, transparent)">${st[0]}</span></td>
          <td class="num">${s.last_read || "—"}</td><td class="num">${esc(s.next_release || "")}</td>
          <td class="num"><input type="checkbox" data-act="extras" data-id="${s.series_id}" ${s.include_extras ? "checked" : ""}></td></tr>`; }).join("")}
    </tbody></table></div>`;
  },
});

// ============================================================ DISCOVER =====
card({
  tab: "discover", span: 12, plain: true,
  async html() {
    DISCOVER ??= await (await fetch("/api/discover")).json();
    return syncBar(DISCOVER.meta, `<span class="small muted">Watching ${DISCOVER.authors.filter(a => !a.muted).length} authors (2+ books read, or one you rated 4★+)</span>`);
  },
});
const discoverCols = [
  { h: "Book", f: e => `${hcBook(e.slug, esc(e.title))}${e.series_name ? `<div class="sub">${esc(e.series_name)}${e.position ? ` #${e.position}` : ""}</div>` : ""}` },
  { h: "Author", f: e => `${esc(e.author)}<div class="sub">${e.author_books} read</div>` },
  { h: "Release", num: true, f: e => `${e.release_date || e.release_year || ""}${e.release_date && e.release_date > S.today ? `<div class="sub">${daysUntil(e.release_date)}</div>` : ""}` },
  { h: "", f: e => `<span class="row-actions"><button class="mini" data-act="dskip" data-id="${e.id}">Skip</button><button class="mini" data-act="amute" data-id="${e.author_id}" title="Stop watching this author">Mute author</button></span>` },
];
card({
  tab: "discover", span: 7, title: "Fresh from your authors", sub: "Released in the last 12 months, not in your library and not already on the series radar",
  async html() { DISCOVER ??= await (await fetch("/api/discover")).json(); return listTable(DISCOVER.recent, discoverCols); },
});
card({
  tab: "discover", span: 5, title: "Announced", sub: "Upcoming books by authors you read",
  async html() { DISCOVER ??= await (await fetch("/api/discover")).json(); return listTable(DISCOVER.upcoming, discoverCols); },
});
card({
  tab: "discover", span: 12, title: "Authors you follow", sub: "Muted authors are skipped by the discover feed",
  async html() {
    DISCOVER ??= await (await fetch("/api/discover")).json();
    if (!DISCOVER.authors.length) return `<div class="empty">Run a Hardcover sync to find your authors</div>`;
    return `<div class="chips">${DISCOVER.authors.map(a => `<span class="chip ${a.muted ? "off" : ""}">${esc(a.name)} <span class="muted">${a.books}</span>
      <button class="mini" data-act="${a.muted ? "aunmute" : "amute"}" data-id="${a.id}">${a.muted ? "unmute" : "mute"}</button></span>`).join("")}</div>`;
  },
});

// ============================================================== GENRES =====
const noGenres = () => !S.genres?.length;
card({
  tab: "genres", span: 12, plain: true, when: noGenres,
  html: () => `<div class="empty">Genres and moods come from Hardcover. Run a sync (Series radar → Sync Hardcover) to fetch them.</div>`,
});
card({
  tab: "genres", span: 7, height: 460, title: "Your genres", sub: () => `Top Hardcover genres of books you've read (${fmt(S.hc_coverage.matched)} of ${fmt(S.hc_coverage.total)} books matched)`,
  when: () => !noGenres(),
  chart: p => base(p, {
    tooltip: { trigger: "axis", axisPointer: { type: "none" }, formatter: x => { const g = S.genres[S.genres.length - 1 - x[0].dataIndex]; return `<b>${esc(g.name)}</b><br>${g.count} books${g.avg_rating ? ` · you average ${g.avg_rating}★` : ""}`; } },
    yAxis: cat(p, S.genres.map(g => g.name).reverse(), { axisLine: { show: false } }), xAxis: val(p),
    series: [hbar(p, S.genres.map(g => g.count).reverse(), { name: "Books", barMaxWidth: 16, label: { show: true, position: "right", color: p.ink2, fontSize: 11 } })],
  }),
  table: () => [["Genre", "Books", "Your avg"], S.genres.map(g => [g.name, g.count, g.avg_rating])],
});
card({
  tab: "genres", span: 5, height: 460, title: "Moods", sub: "How the books you read feel, per Hardcover readers",
  when: () => !noGenres(),
  chart: p => base(p, {
    tooltip: { trigger: "axis", axisPointer: { type: "none" } },
    yAxis: cat(p, S.moods.map(g => g.name).reverse(), { axisLine: { show: false } }), xAxis: val(p),
    series: [hbar(p, S.moods.map(g => g.count).reverse(), { name: "Books", barMaxWidth: 16, itemStyle: { color: p.s[6], borderRadius: [0, 4, 4, 0] } })],
  }),
  table: () => [["Mood", "Books"], S.moods.map(g => [g.name, g.count])],
});
card({
  tab: "genres", span: 7, height: 320, title: "Genres over the years", sub: "Books per year in your six most-read genres (a book can count in several)",
  when: () => !noGenres(),
  chart(p) {
    const gy = S.genre_years;
    return base(p, {
      legend: { top: 0, left: 0, textStyle: { color: p.ink2 }, icon: "roundRect", itemWidth: 10, itemHeight: 10 },
      grid: { left: 8, right: 8, top: 36, bottom: 4, containLabel: true },
      xAxis: cat(p, gy.rows.map(r => r[0])), yAxis: val(p),
      series: gy.genres.map((g, i) => line(p, gy.rows.map(r => r[i + 1]), p.s[i], { name: g, showSymbol: true, symbolSize: 6 })),
    });
  },
  table: () => [["Year", ...S.genre_years.genres], S.genre_years.rows.map(r => [String(r[0]), ...r.slice(1)])],
});
card({
  tab: "genres", span: 5, height: 320, title: "What's waiting vs. what you finish", sub: "Genres on your to-read shelf next to genres you've read",
  when: () => S.tbr_genres?.length,
  chart: p => base(p, {
    legend: { top: 0, left: 0, textStyle: { color: p.ink2 }, icon: "roundRect", itemWidth: 10, itemHeight: 10 },
    grid: { left: 8, right: 8, top: 32, bottom: 4, containLabel: true },
    tooltip: { trigger: "axis", axisPointer: { type: "shadow" } },
    yAxis: cat(p, S.tbr_genres.map(g => g.name).reverse(), { axisLine: { show: false } }), xAxis: val(p),
    series: [
      hbar(p, S.tbr_genres.map(g => g.read).reverse(), { name: "Read", barMaxWidth: 10 }),
      hbar(p, S.tbr_genres.map(g => g.tbr).reverse(), { name: "To-read", barMaxWidth: 10, itemStyle: { color: p.s[2], borderRadius: [0, 4, 4, 0] } }),
    ],
  }),
  table: () => [["Genre", "Read", "To-read"], S.tbr_genres.map(g => [g.name, g.read, g.tbr])],
});

// ================================================================ TIME =====
section("time", "Rhythm");
card({
  tab: "time", span: 12, title: "Finish-date calendar", sub: "Every day you finished a book, one row per year",
  height: () => Math.max(1, Math.min(S.per_year.length, 8)) * 150 + 40,
  chart(p) {
    const years = S.per_year.map(r => r.year).reverse().slice(0, 8);
    const titles = S.day_titles;
    return base(p, {
      tooltip: { trigger: "item", formatter: x => `${x.value[0]}<br>${(titles[x.value[0]] || []).map(esc).join("<br>")}` },
      visualMap: {
        type: "piecewise", orient: "horizontal", right: 8, top: 0, itemWidth: 12, itemHeight: 12, textStyle: { color: p.ink2 },
        pieces: [{ value: 1, label: "1 book", color: p.seq[3] }, { value: 2, label: "2", color: p.seq[5] }, { min: 3, label: "3+", color: p.seq[6] }],
      },
      calendar: years.map((y, i) => ({
        range: String(y), top: 40 + i * 150, left: 50, right: 12, cellSize: ["auto", 15],
        splitLine: { show: false }, itemStyle: { color: p.empty, borderColor: p.surface, borderWidth: 2 },
        yearLabel: { color: p.ink2, fontSize: 13, margin: 30 }, dayLabel: { firstDay: 1, color: p.muted, fontSize: 10, nameMap: ["S", "M", "T", "W", "T", "F", "S"] },
        monthLabel: { color: p.muted, fontSize: 11 },
      })),
      series: years.map((y, i) => ({ type: "heatmap", coordinateSystem: "calendar", calendarIndex: i, data: S.per_day.filter(d => d[0].startsWith(y)) })),
    });
  },
  table: () => [["Date", "Books"], S.per_day.slice().reverse().map(([d, c]) => [d, c])],
});

card({
  tab: "time", span: 7, title: "Month by month", sub: "Books finished each month — darker is more",
  height: () => Math.max(200, S.per_year.length * 30 + 70),
  chart(p) {
    const years = S.per_year.map(r => String(r.year));
    const max = Math.max(1, ...S.per_month.map(r => r[2]));
    return base(p, {
      grid: { left: 8, right: 8, top: 8, bottom: 40, containLabel: true },
      tooltip: { trigger: "item", formatter: x => `${MONTHS[x.value[0]]} ${years[x.value[1]]}: <b>${x.value[2]}</b> books` },
      xAxis: cat(p, MONTHS, { axisLine: { show: false } }), yAxis: cat(p, years, { axisLine: { show: false } }),
      visualMap: {
        type: "continuous", min: 0, max, orient: "horizontal", left: "center", bottom: 0, itemHeight: 140, itemWidth: 10,
        text: [String(max), "0"], textStyle: { color: p.muted }, inRange: { color: [p.empty, p.seq[1], p.seq[3], p.seq[5], p.seq[6]] }, calculable: false,
      },
      series: [{ type: "heatmap", data: S.per_month.map(([y, m, c]) => [m - 1, years.indexOf(String(y)), c]),
        itemStyle: { borderColor: p.surface, borderWidth: 2, borderRadius: 4 }, label: { show: true, color: p.ink, fontSize: 10, formatter: x => x.value[2] || "" } }],
    });
  },
  table: () => [["Month", "Books"], S.per_month.filter(r => r[2]).reverse().map(([y, m, c]) => [`${MONTHS[m - 1]} ${y}`, c])],
});

card({
  tab: "time", span: 5, height: 330, title: "Seasons", sub: "All-time finishes by calendar month",
  chart: p => base(p, {
    tooltip: { trigger: "item", formatter: x => `${x.name}: <b>${x.value}</b> books` },
    polar: { radius: ["12%", "78%"] },
    angleAxis: { type: "category", data: MONTHS, startAngle: 90 + 15, axisLine: { lineStyle: { color: p.axis } }, axisTick: { show: false }, axisLabel: { color: p.muted }, splitLine: { show: true, lineStyle: { color: p.grid } } },
    radiusAxis: { axisLabel: { show: false }, axisLine: { show: false }, axisTick: { show: false }, splitLine: { lineStyle: { color: p.grid } } },
    series: [{ type: "bar", coordinateSystem: "polar", data: S.month_of_year, itemStyle: { color: p.s[0], borderRadius: 4 }, barCategoryGap: "12%" }],
  }),
  table: () => [["Month", "Books"], MONTHS.map((m, i) => [m, S.month_of_year[i]])],
});

card({
  tab: "time", span: 4, height: 260, title: "Finish day", sub: "Which weekday books get finished",
  chart: p => base(p, { xAxis: cat(p, DOW), yAxis: val(p), series: [bar(p, S.dow, { name: "Books" })] }),
  table: () => [["Day", "Books"], DOW.map((d, i) => [d, S.dow[i]])],
});

card({
  tab: "time", span: 4, height: 260, title: "Breathing room", sub: "Days between consecutive finishes",
  chart: p => base(p, { xAxis: cat(p, S.gaps_hist.map(b => b.label)), yAxis: val(p), series: [bar(p, S.gaps_hist.map(b => b.count), { name: "Gaps" })] }),
  table: () => [["Gap", "Count"], S.gaps_hist.map(b => [b.label, b.count])],
});

card({
  tab: "time", span: 4, title: "Longest droughts",
  html: () => listTable(S.longest_gaps, [
    { h: "Days", num: true, f: g => `<b>${g.days}</b>` },
    { h: "Between", f: g => `${esc(g.before)} <span class="muted">(${g.from})</span><div class="sub">→ ${esc(g.after)} (${g.to})</div>` },
  ]),
});

section("time", "Volume");
card({
  tab: "time", span: 6, height: 280, title: "Pages per year",
  chart: p => base(p, { xAxis: cat(p, S.per_year.map(r => r.year)), yAxis: val(p, { axisLabel: { color: p.muted, formatter: compact } }), series: [bar(p, S.per_year.map(r => r.pages), { name: "Pages" })] }),
  table: () => [["Year", "Pages"], S.per_year.map(r => [String(r.year), r.pages])],
});
card({
  tab: "time", span: 6, height: 280, title: "Every book, cumulatively", sub: "Running total of finished books",
  chart: p => base(p, {
    xAxis: { type: "time", ...axisCommon(p), splitLine: { show: false } }, yAxis: val(p),
    series: [line(p, S.cumulative, p.s[0], { name: "Books", step: "end", areaStyle: area(p.s[0]),
      endLabel: { show: true, color: p.ink2, formatter: x => fmt(x.value[1]) } })],
    grid: { left: 8, right: 48, top: 24, bottom: 4, containLabel: true },
  }),
  table: () => [["Date", "Total"], S.cumulative.slice(-50).reverse()],
});

card({
  tab: "time", span: 12, title: "Reading sessions",
  sub: "Start dates are inferred: a book's start is the first import that saw it on currently-reading. The faint lead-in shows the window it could have started in.",
  height: () => Math.max(160, S.timeline.length * 22 + 60),
  chart(p) {
    if (!S.timeline.length) return null;
    const rows = S.timeline;
    return base(p, {
      grid: { left: 8, right: 24, top: 8, bottom: 4, containLabel: true },
      tooltip: { trigger: "item", formatter: x => { const b = rows[x.value[0]]; return `<b>${esc(b.title)}</b><br>${esc(b.author)}<br>${b.start} → ${b.open ? "still reading" : b.end}${b.pages ? `<br>${fmt(b.pages)} pages` : ""}`; } },
      xAxis: { type: "time", ...axisCommon(p), min: rows.reduce((m, b) => (b.started_after || b.start) < m ? (b.started_after || b.start) : m, rows[0].start) },
      yAxis: cat(p, rows.map(b => b.title.length > 34 ? b.title.slice(0, 33) + "…" : b.title), { axisLine: { show: false }, inverse: true }),
      series: [{
        type: "custom", clip: true, encode: { x: [1, 2], y: 0 },
        data: rows.map((b, i) => [i, b.start, b.end, b.started_after || b.start, b.open ? 1 : 0]),
        renderItem(params, api) {
          const y = api.value(0), a = api.coord([api.value(1), y]), z = api.coord([api.value(2), y]), pre = api.coord([api.value(3), y]);
          const h = api.size([0, 1])[1] * .55, open = api.value(4);
          const color = open ? p.s[1] : p.s[0];
          return { type: "group", children: [
            { type: "rect", shape: { x: pre[0], y: a[1] - 1, width: Math.max(0, a[0] - pre[0]), height: 2 }, style: { fill: color, opacity: .3 } },
            { type: "rect", shape: { x: a[0], y: a[1] - h / 2, width: Math.max(6, z[0] - a[0]), height: h, r: 4 }, style: { fill: color } },
          ] };
        },
      }],
    });
  },
  empty: "Import a few exports over time — books caught on currently-reading show up here with inferred start dates.",
  table: () => [["Book", "Start", "End"], S.timeline.map(b => [b.title, b.start, b.open ? "reading" : b.end])],
});

// =============================================================== BOOKS =====
card({
  tab: "books", span: 12, title: "The bookshelf",
  sub: "Every dated book as a spine — thickness is page count, colour is your rating. Hover a spine.",
  html() {
    const p = P();
    const col = r => r ? p.seq[[1, 2, 3, 4, 6][r - 1]] : p.empty;
    const legend = `<div class="legend">${[1, 2, 3, 4, 5].map(r => `<span><i style="background:${col(r)}"></i>${r}★</span>`).join("")}<span><i style="background:${p.empty};box-shadow:inset 0 0 0 1px ${p.axis}"></i>unrated</span></div>`;
    const h = id => 74 + (parseInt(String(id).slice(-3), 10) * 7919 % 34);
    return legend + S.spines.map(y => `<div class="shelf-year"><div class="yr">${y.year}</div><div class="shelf-books">${y.books.map(b => {
      const w = Math.max(7, Math.min(34, Math.round((b.pages || 250) / 22)));
      const ink = b.rating >= 3 ? p.surface : p.ink;
      return `<div class="spine" tabindex="0" data-b='${esc(JSON.stringify([b.title, b.author, b.pages, b.rating, b.date_read, b.estimated]))}'
        style="width:${w}px;height:${h(b.id)}px;background:${col(b.rating)};color:${ink}">${w >= 14 ? esc(b.title) : ""}</div>`;
    }).join("")}</div></div>`).join("");
  },
  after(el) {
    el.addEventListener("mousemove", e => {
      const s = e.target.closest(".spine");
      if (!s) return hideTip();
      const [t, a, pg, r, d, est] = JSON.parse(s.dataset.b);
      showTip(e, `<b>${esc(t)}</b><br>${esc(a)}<br>${pg ? fmt(pg) + " pages · " : ""}${stars(r)}<br><span class="muted">${est ? `added ${d} (no finish date)` : `finished ${d}`}</span>`);
    });
    el.addEventListener("mouseleave", hideTip);
  },
});

card({
  tab: "books", span: 5, title: "How tall is the pile?",
  sub: "Every page you've read, stacked as paperback paper",
  html() {
    const st = S.stack, p = P();
    const bars = [{ n: "Your pile", m: st.metres, c: p.s[0] }];
    const lm = { "a coffee mug": .1, "a cat": .3, "a bookshelf": 1.8, "a double-decker bus": 4.4, "a giraffe": 5.5, "a two-storey house": 7.5, "a telephone pole": 12, "a blue whale (on its nose)": 25, "the Statue of Liberty": 93, "Big Ben": 96, "the Great Pyramid": 139, "the Eiffel Tower": 330 };
    if (st.taller_than) bars.unshift({ n: st.taller_than, m: lm[st.taller_than], c: p.axis });
    if (st.next) bars.push({ n: st.next.name, m: st.next.metres, c: p.axis });
    const max = Math.max(...bars.map(b => b.m)), H = 180, W = 100;
    const svg = `<svg viewBox="0 0 ${bars.length * W} ${H + 44}" width="100%" style="max-height:240px">${bars.map((b, i) => {
      const h = Math.max(2, b.m / max * H);
      return `<rect x="${i * W + 28}" y="${H - h + 4}" width="44" height="${h}" rx="4" fill="${b.c}"/>
        <text x="${i * W + 50}" y="${H + 22}" text-anchor="middle">${esc(b.n.replace(/^(a|the) /, ""))}</text>
        <text x="${i * W + 50}" y="${H + 38}" text-anchor="middle" style="fill:var(--muted)">${b.m} m</text>`;
    }).join("")}</svg>`;
    return `<div class="stack">${svg}</div><p>At <b>${st.metres} m</b>, it's taller than ${esc(st.taller_than || "nothing yet")}.
      ${st.next ? `Another <b>${fmt(st.next.pages_to_go)}</b> pages and it beats ${esc(st.next.name)}.` : ""}
      That's <b>${st.war_and_peace}</b> copies of <i>War and Peace</i>.</p>`;
  },
});

card({
  tab: "books", span: 7, height: 300, title: "Page counts", sub: "How long are the books you finish?",
  chart: p => base(p, { xAxis: cat(p, S.pages_hist.map(b => b.label)), yAxis: val(p), series: [bar(p, S.pages_hist.map(b => b.count), { name: "Books" })] }),
  table: () => [["Pages", "Books"], S.pages_hist.map(b => [b.label, b.count])],
});

card({
  tab: "books", span: 6, height: 260, title: "Average length by year", sub: "Mean pages per finished book",
  chart: p => base(p, {
    xAxis: cat(p, S.per_year.map(r => r.year), { boundaryGap: false }), yAxis: val(p, { scale: true }),
    series: [line(p, S.per_year.map(r => r.avg_pages), p.s[0], { name: "Avg pages", showSymbol: true, connectNulls: true })],
  }),
  table: () => [["Year", "Avg pages"], S.per_year.map(r => [String(r.year), r.avg_pages])],
});

card({
  tab: "books", span: 6, height: 260, title: "Formats", sub: "Binding of books read",
  chart: p => base(p, { yAxis: cat(p, S.bindings.map(b => b.name).reverse()), xAxis: val(p), series: [hbar(p, S.bindings.map(b => b.count).reverse(), { name: "Books" })] }),
  table: () => [["Format", "Books"], S.bindings.map(b => [b.name, b.count])],
});

card({
  tab: "books", span: 6, title: "Doorstoppers", sub: "Longest books finished",
  html: () => listTable(S.longest, [{ h: "#", f: (_, i) => i + 1 }, { h: "Book", f: titleCell }, { h: "Pages", num: true, f: b => fmt(b.pages) }]),
});
card({
  tab: "books", span: 6, title: "Quick reads", sub: "Shortest books finished",
  html: () => listTable(S.shortest, [{ h: "#", f: (_, i) => i + 1 }, { h: "Book", f: titleCell }, { h: "Pages", num: true, f: b => fmt(b.pages) }]),
});

// ============================================================= RATINGS =====
card({
  tab: "ratings", span: 4, height: 280, title: "Star distribution",
  sub: () => S.unrated === 1 ? "1 read book is unrated" : `${S.unrated} read books are unrated`,
  chart: p => base(p, {
    xAxis: cat(p, ["1★", "2★", "3★", "4★", "5★"]), yAxis: val(p),
    series: [bar(p, S.rating_dist, { name: "Books", label: { show: true, position: "top", color: p.ink2, fontSize: 11 } })],
  }),
  table: () => [["Stars", "Books"], S.rating_dist.map((c, i) => [`${i + 1}★`, c])],
});

card({
  tab: "ratings", span: 8, height: 280, title: "You vs. the crowd",
  sub: () => `Your rating against the ${S.crowd_source} community average — dots above the line are books you liked more`,
  when: () => S.has_avg,  // newer Goodreads exports dropped the Average Rating column
  chart(p) {
    const jit = i => ((i * 9301 + 49297) % 233280) / 233280 * .36 - .18;
    return base(p, {
      tooltip: { trigger: "item", formatter: x => `<b>${esc(x.data[2])}</b><br>${esc(x.data[3])}<br>you ${x.data[4]}★ · crowd ${x.data[0]}` },
      xAxis: val(p, { name: `${S.crowd_source} average`, nameLocation: "middle", nameGap: 26, min: v => Math.floor(v.min * 2) / 2, max: 5, minInterval: 0 }),
      yAxis: val(p, { min: .5, max: 5.5, interval: .5, minInterval: 0, splitLine: { show: false }, axisLabel: { color: p.muted, formatter: v => Number.isInteger(v) ? v + "★" : "" } }),
      grid: { left: 8, right: 16, top: 12, bottom: 28, containLabel: true },
      series: [{
        type: "scatter", symbolSize: 9, data: S.rating_scatter.map((r, i) => [r[0], r[1] + jit(i), r[2], r[3], r[1]]),
        itemStyle: { color: p.s[0], opacity: .7, borderColor: p.surface, borderWidth: 1.5 },
        markLine: { silent: true, symbol: "none", lineStyle: { color: p.muted, width: 1, type: "solid" }, label: { show: false }, data: [[{ coord: [1, 1] }, { coord: [5, 5] }]] },
      }],
    });
  },
  table: () => [["Book", "You", "Crowd"], S.rating_scatter.map(r => [r[2], r[1], r[0]])],
});

card({
  tab: "ratings", span: 6, height: 320, title: "Biggest disagreements", sub: () => `Your stars minus the ${S.crowd_source} average`,
  when: () => S.has_avg,
  chart(p) {
    const rows = [...S.loved_less.slice(0, 6).reverse(), ...S.loved_more.slice(0, 6).reverse()].sort((a, b) => a.delta - b.delta);
    const short = t => t.length > 28 ? t.slice(0, 27) + "…" : t;
    return base(p, {
      tooltip: { trigger: "item", formatter: x => { const b = rows[x.dataIndex]; return `<b>${esc(b.title)}</b><br>you ${b.rating}★ · crowd ${b.avg}<br>${b.delta > 0 ? "+" : ""}${b.delta}`; } },
      yAxis: cat(p, rows.map(b => short(b.title)), { axisLine: { show: false } }),
      xAxis: val(p, { minInterval: 0 }),
      series: [bar(p, rows.map(b => ({ value: b.delta, itemStyle: { color: b.delta >= 0 ? p.pos : p.neg, borderRadius: b.delta >= 0 ? [0, 4, 4, 0] : [4, 0, 0, 4] } })), { barMaxWidth: 16 })],
    });
  },
  table: () => [["Book", "You", "Crowd", "Δ"], [...S.loved_more, ...S.loved_less].map(b => [b.title, b.rating, b.avg, b.delta])],
});

card({
  tab: "ratings", span: 6, height: 320, title: "Does length win stars?", sub: "Average rating by page count",
  chart: p => base(p, {
    tooltip: { trigger: "axis", formatter: x => `${x[0].name} pages<br>avg <b>${x[0].value ?? "—"}★</b> (${S.rating_by_length[x[0].dataIndex].n} books)` },
    xAxis: cat(p, S.rating_by_length.map(b => b.label)), yAxis: val(p, { min: 0, max: 5, minInterval: 0 }),
    series: [bar(p, S.rating_by_length.map(b => b.avg), { label: { show: true, position: "top", color: p.ink2, fontSize: 11 } })],
  }),
  table: () => [["Pages", "Avg rating", "Books"], S.rating_by_length.map(b => [b.label, b.avg, b.n])],
});

card({
  tab: "ratings", span: 6, height: 260, title: "Rating mood by year", sub: "Average stars given each year",
  chart: p => base(p, {
    xAxis: cat(p, S.per_year.map(r => r.year), { boundaryGap: false }), yAxis: val(p, { min: 1, max: 5, minInterval: 0 }),
    series: [line(p, S.per_year.map(r => r.avg_rating), p.s[0], { name: "Avg rating", showSymbol: true, connectNulls: true, areaStyle: area(p.s[0]) })],
  }),
  table: () => [["Year", "Avg rating"], S.per_year.map(r => [String(r.year), r.avg_rating])],
});

card({
  tab: "ratings", span: 6, title: "Hall of fame", sub: "Your highest-rated books",
  html: () => listTable(S.top_rated, [{ h: "Book", f: titleCell }, { h: "You", f: b => stars(b.rating) }, ...(S.has_avg ? [{ h: "Crowd", num: true, f: b => b.avg }] : [])]),
});

// ============================================================= AUTHORS =====
section("authors", "Authors");
card({
  tab: "authors", span: 6, height: 420, title: "Most-read authors", sub: "By number of books finished",
  chart: p => base(p, {
    tooltip: { trigger: "axis", axisPointer: { type: "none" } },
    yAxis: cat(p, S.top_authors.map(a => a.author).reverse(), { axisLine: { show: false } }), xAxis: val(p),
    series: [hbar(p, S.top_authors.map(a => a.books).reverse(), { name: "Books", barMaxWidth: 16, label: { show: true, position: "right", color: p.ink2, fontSize: 11 } })],
  }),
  table: () => [["Author", "Books", "Pages", "Avg rating"], S.top_authors.map(a => [a.author, a.books, a.pages, a.avg_rating])],
});
card({
  tab: "authors", span: 6, height: 420, title: "Most pages by author", sub: "Where your reading time actually went",
  chart: p => base(p, {
    tooltip: { trigger: "axis", axisPointer: { type: "none" } },
    yAxis: cat(p, S.top_authors_pages.map(a => a.author).reverse(), { axisLine: { show: false } }), xAxis: val(p, { axisLabel: { color: p.muted, formatter: compact } }),
    series: [hbar(p, S.top_authors_pages.map(a => a.pages).reverse(), { name: "Pages", barMaxWidth: 16 })],
  }),
  table: () => [["Author", "Pages"], S.top_authors_pages.map(a => [a.author, a.pages])],
});
card({
  tab: "authors", span: 4, height: 260, title: "Author loyalty", sub: "How many books you've read per author",
  chart: p => base(p, { xAxis: cat(p, S.author_loyalty.map(b => b.label)), yAxis: val(p), series: [bar(p, S.author_loyalty.map(b => b.count), { name: "Authors" })] }),
  table: () => [["Books by author", "Authors"], S.author_loyalty.map(b => [b.label, b.count])],
});
card({
  tab: "authors", span: 8, height: 260, title: "New voices vs. old friends", sub: "Books per year by an author you'd never read before vs. one you had",
  chart: p => base(p, {
    legend: { top: 0, right: 0, textStyle: { color: p.ink2 }, icon: "roundRect", itemWidth: 10, itemHeight: 10 },
    grid: { left: 8, right: 8, top: 32, bottom: 4, containLabel: true },
    xAxis: cat(p, S.new_authors_per_year.map(r => r.year)), yAxis: val(p),
    series: [
      bar(p, S.new_authors_per_year.map(r => r.returning), { name: "Returning author", stack: "a", itemStyle: { color: p.s[2], borderRadius: 0, borderColor: p.surface, borderWidth: 1 } }),
      bar(p, S.new_authors_per_year.map(r => r.new), { name: "New author", stack: "a", itemStyle: { color: p.s[0], borderRadius: [4, 4, 0, 0], borderColor: p.surface, borderWidth: 1 } }),
    ],
  }),
  table: () => [["Year", "New", "Returning"], S.new_authors_per_year.map(r => [String(r.year), r.new, r.returning])],
});

section("authors", "Eras");
card({
  tab: "authors", span: 6, height: 280, title: "Publication decades", sub: "When the books you read were first published",
  chart: p => base(p, { xAxis: cat(p, S.decades.map(d => `${d.decade}s`)), yAxis: val(p), series: [bar(p, S.decades.map(d => d.count), { name: "Books" })] }),
  table: () => [["Decade", "Books"], S.decades.map(d => [`${d.decade}s`, d.count])],
});
card({
  tab: "authors", span: 6, height: 280, title: "Book age when read", sub: "Years between first publication and when you finished it",
  chart: p => base(p, { xAxis: cat(p, S.age_hist.map(b => b.label)), yAxis: val(p), series: [bar(p, S.age_hist.map(b => b.count), { name: "Books" })] }),
  table: () => [["Age", "Books"], S.age_hist.map(b => [b.label, b.count])],
});
card({
  tab: "authors", span: 12, height: 320, title: "Time travel", sub: "Each dot is a book: when you read it vs. when it was written",
  chart: p => base(p, {
    tooltip: { trigger: "item", formatter: x => `<b>${esc(x.data[2])}</b><br>published ${x.data[1]} · read ${x.data[0]}` },
    xAxis: { type: "time", ...axisCommon(p), splitLine: { show: false } },
    yAxis: val(p, { scale: true, name: "Published", axisLabel: { color: p.muted, formatter: v => v } }),
    series: [{ type: "scatter", symbolSize: 8, data: S.pub_vs_read, itemStyle: { color: p.s[0], opacity: .65, borderColor: p.surface, borderWidth: 1.5 } }],
  }),
  table: () => [["Book", "Published", "Read"], S.pub_vs_read.map(r => [r[2], String(r[1]), r[0]])],
});

section("authors", "Tags");
card({
  tab: "series", span: 12, title: "Series on your shelves",
  sub: "Parsed from “(Series, #n)” in Goodreads titles — filled is read, the second colour is in progress, hollow is shelved",
  html: () => S.series.length ? S.series.map(s => `<div class="series-row"><div class="name" title="${esc(s.name)}">${esc(s.name)}</div>
    <div class="vols">${s.books.map(b => `<span class="vol ${b.shelf}" title="#${b.n} ${esc(b.title)} — ${b.shelf}"></span>`).join("")}</div>
    <div class="num small muted">${s.read}/${s.total}</div></div>`).join("") : `<div class="empty">No series detected</div>`,
});
card({
  tab: "authors", span: 5, height: 420, title: "Your shelves", sub: "Custom shelves and tags across the library",
  chart: p => S.tags.length ? base(p, {
    tooltip: { trigger: "item", formatter: x => `${esc(x.name)}: <b>${x.value}</b> books` },
    series: [{
      type: "treemap", roam: false, nodeClick: false, breadcrumb: { show: false }, width: "100%", height: "100%",
      data: S.tags.map((t, i) => ({ name: t.name, value: t.count, itemStyle: { color: p.seq[[5, 4, 3][i % 3]] } })),
      itemStyle: { borderColor: p.surface, borderWidth: 2, gapWidth: 2, borderRadius: 6 },
      label: { color: p.surface, fontSize: 12, formatter: "{b}\n{c}" },
    }],
  }) : null,
  empty: "No custom shelves found",
  table: () => [["Shelf", "Books"], S.tags.map(t => [t.name, t.count])],
});
card({
  tab: "authors", span: 6, height: 320, title: "Publishers",
  chart: p => base(p, {
    tooltip: { trigger: "axis", axisPointer: { type: "none" } },
    yAxis: cat(p, S.publishers.map(x => x.name).reverse(), { axisLine: { show: false } }), xAxis: val(p),
    series: [hbar(p, S.publishers.map(x => x.count).reverse(), { name: "Books", barMaxWidth: 16 })],
  }),
  table: () => [["Publisher", "Books"], S.publishers.map(x => [x.name, x.count])],
});

// ============================================================= LIBRARY =====
card({
  tab: "library", span: 12, height: 380, title: "Where every book ends up", sub: "Library → shelf → the stars you gave",
  chart(p) {
    const shelfColor = { read: p.s[0], "to-read": p.s[2], "currently-reading": p.s[1] };
    let other = 3;
    const color = n => n === "Library" ? p.muted : shelfColor[n] ?? (n.endsWith("★") ? p.seq[[1, 2, 3, 4, 6][+n[0] - 1]] : n === "unrated" ? p.axis : p.s[Math.min(7, other++)]);
    return base(p, {
      tooltip: { trigger: "item", formatter: x => x.dataType === "edge" ? `${esc(x.data.source)} → ${esc(x.data.target)}: <b>${x.data.value}</b>` : `${esc(x.name)}: <b>${x.value}</b>` },
      series: [{
        type: "sankey", left: 8, right: 90, top: 8, bottom: 8, nodeGap: 10, nodeWidth: 12, draggable: false,
        layoutIterations: 0, nodeAlign: "left",
        data: S.sankey.nodes.map(n => ({ ...n, itemStyle: { color: color(n.name), borderWidth: 0 } })),
        links: S.sankey.links, lineStyle: { color: "source", opacity: .22, curveness: .5 },
        label: { color: p.ink, fontSize: 12, formatter: x => `${x.name}  ${fmt(x.value)}` }, emphasis: { focus: "adjacency" },
      }],
    });
  },
  table: () => [["From", "To", "Books"], S.sankey.links.map(l => [l.source, l.target, l.value])],
});

card({
  tab: "library", span: 7, height: 300, title: "Collecting vs. reading",
  sub: "Running totals of books added to Goodreads and books finished — the gap is the backlog",
  chart: p => base(p, {
    legend: { top: 0, left: 0, textStyle: { color: p.ink2 }, icon: "roundRect", itemHeight: 3, itemWidth: 14 },
    grid: { left: 8, right: 56, top: 32, bottom: 4, containLabel: true },
    xAxis: cat(p, S.growth.map(g => g[0]), { boundaryGap: false }), yAxis: val(p),
    series: [
      line(p, S.growth.map(g => g[1]), p.s[1], { name: "Added", endLabel: { show: true, color: p.ink2, formatter: x => fmt(x.value) } }),
      line(p, S.growth.map(g => g[2]), p.s[0], { name: "Finished", areaStyle: area(p.s[0]), endLabel: { show: true, color: p.ink2, formatter: x => fmt(x.value) } }),
    ],
  }),
  table: () => [["Month", "Added", "Finished"], S.growth.slice().reverse()],
});
card({
  tab: "library", span: 5, height: 300, title: "Backlog size", sub: "Books added but not (yet) finished, month by month",
  chart: p => base(p, {
    xAxis: cat(p, S.growth.map(g => g[0]), { boundaryGap: false }), yAxis: val(p),
    series: [line(p, S.growth.map(g => g[1] - g[2]), p.s[1], { name: "Backlog", areaStyle: area(p.s[1]) })],
  }),
  table: () => [["Month", "Backlog"], S.growth.slice().reverse().map(g => [g[0], g[1] - g[2]])],
});
card({
  tab: "library", span: 6, height: 260, title: "Shelf to finish", sub: "How long books wait between being added and finished",
  chart: p => base(p, { xAxis: cat(p, S.lag_hist.map(b => b.label)), yAxis: val(p), series: [bar(p, S.lag_hist.map(b => b.count), { name: "Books" })] }),
  table: () => [["Wait", "Books"], S.lag_hist.map(b => [b.label, b.count])],
});
card({
  tab: "library", span: 6, height: 260, title: "Age of the TBR pile", sub: "How long books on to-read have been waiting",
  chart: p => base(p, { xAxis: cat(p, S.tbr_age_hist.map(b => b.label)), yAxis: val(p), series: [bar(p, S.tbr_age_hist.map(b => b.count), { name: "Books", itemStyle: { color: p.s[2], borderRadius: [4, 4, 0, 0] } })] }),
  table: () => [["Waiting", "Books"], S.tbr_age_hist.map(b => [b.label, b.count])],
});
card({
  tab: "library", span: 6, title: "Gathering dust", sub: "Longest-waiting books on your to-read shelf",
  html: () => listTable(S.tbr_oldest, [{ h: "Book", f: titleCell }, { h: "Added", num: true, f: b => b.date_added }, { h: "Waiting", num: true, f: b => b.days > 730 ? `${(b.days / 365).toFixed(1)} y` : `${b.days} d` }]),
});
card({
  tab: "library", span: 6, title: "Shelf moves seen between imports", sub: "Counted from the changes between your exports",
  html: () => S.shelf_moves.length ? listTable(S.shelf_moves, [
    { h: "From", f: m => `<span class="pill">${esc(m.from)}</span>` }, { h: "To", f: m => `<span class="pill">${esc(m.to)}</span>` }, { h: "Books", num: true, f: m => m.count },
  ]) : `<div class="empty">Import a newer export to start seeing changes</div>`,
});

// ============================================================ ALL BOOKS ====
let sortKey = "date", sortDir = -1, query = "";
card({
  tab: "all", span: 12, title: "Every book", sub: "Search and sort the whole library",
  html: () => `<input class="search" id="q" placeholder="Search title, author, shelf…" value="${esc(query)}"><div id="all-books" style="margin-top:10px"></div>`,
  async after(el) {
    BOOKS ??= await (await fetch("/api/books")).json();
    const cols = [
      ["title", "Book", b => titleCell(b), b => b.title.toLowerCase()],
      ["shelf", "Shelf", b => `<span class="pill">${esc(b.exclusive_shelf)}</span>`, b => b.exclusive_shelf],
      ["rating", "Rating", b => b.my_rating ? stars(b.my_rating) : "", b => b.my_rating || 0],
      ...(S.has_avg ? [["avg", "Crowd", b => b.avg_rating ?? "", b => b.avg_rating || 0, true]] : []),
      ["pages", "Pages", b => fmt(b.pages), b => b.pages || 0, true],
      ["pub", "Published", b => b.orig_pub_year || b.year_published || "", b => b.orig_pub_year || b.year_published || 0, true],
      ["date", "Finished", b => b.date_read || (b.exclusive_shelf === "read" && b.date_added ? `<span class="muted" title="No Date Read in Goodreads">~${b.date_added}</span>` : ""),
        b => b.date_read || (b.exclusive_shelf === "read" ? b.date_added || "" : ""), true],
      ["added", "Added", b => b.date_added || "", b => b.date_added || "", true],
    ];
    const draw = () => {
      const q = query.toLowerCase();
      const col = cols.find(c => c[0] === sortKey);
      const rows = BOOKS.filter(b => !q || `${b.title} ${b.author} ${b.exclusive_shelf} ${b.bookshelves}`.toLowerCase().includes(q))
        .sort((a, b) => (col[3](a) > col[3](b) ? 1 : col[3](a) < col[3](b) ? -1 : 0) * sortDir);
      $("#all-books", el).innerHTML = `<div class="small muted" style="margin-bottom:6px">${rows.length} books</div>
        <div class="table-wrap" style="max-height:70vh"><table><thead><tr>${cols.map(c => `<th class="sortable ${c[4] ? "num" : ""}" data-k="${c[0]}">${c[1]}${c[0] === sortKey ? (sortDir > 0 ? " ▲" : " ▼") : ""}</th>`).join("")}</tr></thead>
        <tbody>${rows.slice(0, 1000).map(b => `<tr>${cols.map(c => `<td class="${c[4] ? "num" : ""}">${c[2](b)}</td>`).join("")}</tr>`).join("")}</tbody></table></div>`;
    };
    el.addEventListener("click", e => {
      const th = e.target.closest("th[data-k]");
      if (!th) return;
      sortDir = th.dataset.k === sortKey ? -sortDir : -1; sortKey = th.dataset.k; draw();
    });
    $("#q", el).addEventListener("input", e => { query = e.target.value; draw(); });
    draw();
  },
});

// ============================================================== IMPORTS ====
card({
  tab: "imports", span: 5, title: "Import a Goodreads export",
  html: () => `<label class="dropzone" for="file-input"><b>Drop a CSV anywhere, or click here</b>
    <div class="small">Re-importing is safe: only the changes since your last import are applied.</div>
    <ol><li>Goodreads → My Books → <b>Import and export</b></li><li>Click <b>Export Library</b>, wait for the link</li><li>Download <code>goodreads_library_export.csv</code> and drop it here</li></ol></label>
    <p class="small muted">Or copy files into <code>data/inbox/</code> — they're picked up within a minute.</p>`,
});
card({
  tab: "imports", span: 7, title: "Import history",
  async html() {
    IMPORTS ??= await (await fetch("/api/imports")).json();
    return listTable(IMPORTS.imports, [
      { h: "When", f: i => esc(i.imported_at.replace("T", " ").slice(0, 16)) }, { h: "File", f: i => `<span class="small">${esc(i.filename || "")}</span>` },
      { h: "Books", num: true, f: i => fmt(i.row_count) }, { h: "New", num: true, f: i => i.added }, { h: "Changed", num: true, f: i => i.updated }, { h: "Gone", num: true, f: i => i.removed },
    ]);
  },
});
card({
  tab: "imports", span: 5, title: "Hardcover",
  html() {
    const m = RADAR?.meta, cov = S.hc_coverage || { matched: 0, total: 0 };
    if (!m) return `<div class="empty">Loading…</div>`;
    return `${syncBar(m)}<p class="small">Series releases, genres, moods and community ratings come from <a href="https://hardcover.app" target="_blank" rel="noopener">Hardcover</a>.
      Syncs run automatically after each import${m.auto_sync_hours ? ` and every ${m.auto_sync_hours} hours` : ""}.</p>
      <p class="small"><b>${fmt(cov.matched)}</b> of ${fmt(cov.total)} books matched on Hardcover · <b>${RADAR.status.length}</b> series tracked</p>
      <p class="small">Release calendar feed: <code>${esc(location.origin)}/calendar.ics</code> — add it as a subscribed calendar.</p>`;
  },
});
card({
  tab: "imports", span: 7, title: "Sync log",
  async html() {
    IMPORTS ??= await (await fetch("/api/imports")).json();
    return listTable(IMPORTS.sync_log, [
      { h: "When", f: l => `<span class="small">${esc(l.created_at.replace("T", " ").slice(0, 16))}</span>` },
      { h: "What", f: l => `<span class="pill">${esc(l.event_type)}</span> <span class="small">${esc(l.summary)}</span>` },
    ]);
  },
});
card({
  tab: "imports", span: 12, title: "Read-date detective",
  sub: "Goodreads leaves Date Read blank on many books. Dates are inferred from neighbouring books in the series, the export's row order (newest-updated first), then Date Added; big bulk-add days stay undated.",
  async html() {
    DATES ??= await (await fetch("/api/dates")).json();
    const yearly = `<div class="table-wrap" style="max-height:300px"><table><thead><tr><th>Year</th><th class="num">Goodreads Date Read</th><th class="num">With inferred dates</th><th class="num">Recovered</th></tr></thead><tbody>
      ${DATES.yearly.map(y => `<tr><td>${y.year}</td><td class="num">${y.raw}</td><td class="num"><b>${y.effective}</b></td><td class="num">${y.effective - y.raw > 0 ? "+" : ""}${y.effective - y.raw}</td></tr>`).join("")}</tbody></table></div>`;
    const list = listTable(DATES.inferred, [
      { h: "Book", f: titleCell }, { h: "Added", num: true, f: b => b.date_added || "" },
      { h: "Inferred read", num: true, f: b => b.effective_date_read ? `<b>${b.effective_date_read}</b>` : `<span class="muted">undated</span>` },
      { h: "How", f: b => `<span class="pill">${esc((b.date_read_source || "").replaceAll("_", " "))}</span>` },
    ]);
    return `<div class="toolbar"><a class="btn primary" href="/api/export-clean?rating_mode=round">Download cleaned CSV (whole-star ratings)</a>
      <a class="btn" href="/api/export-clean?rating_mode=keep">Cleaned CSV (keep half/quarter stars)</a>
      <span class="small muted">Your latest Goodreads export with inferred Date Read filled in and ISBNs unwrapped — ready to import into Hardcover or StoryGraph.</span></div>
      <div class="grid"><div class="card s5" style="padding:0;border:0">${yearly}</div><div class="card s7" style="padding:0;border:0">${list}</div></div>`;
  },
});
// ===================================================== sortable tables =====
// Click any column header to sort (again to reverse). The All-books table keeps its own sorter (th[data-k]).
function cellValue(td) {
  if (!td) return null;
  if (td.dataset.v != null) return td.dataset.v === "" ? null : (isNaN(+td.dataset.v) ? td.dataset.v.toLowerCase() : +td.dataset.v);
  const cb = td.querySelector("input[type=checkbox]");
  if (cb) return cb.checked ? 1 : 0;
  const t = td.textContent.trim();
  if (/[★☆]/.test(t)) return (t.match(/★/g) || []).length;
  if (!t || t === "—" || t === "unrated" || t === "TBA") return null;
  if (/^\d{4}(-\d{2}(-\d{2})?)?(\D|$)/.test(t)) return t.slice(0, 10).replace(/\D+$/, "");  // dates & years sort as text
  const m = t.replace(/[,~+]/g, "").match(/^-?\d+(\.\d+)?/);
  if (m && /^[~+\-]?[\d.,]+\s*(%|d|y|h|mo|K|M|of\b|read\b|books?\b|pages?\b|days?\b)?/.test(t)) {
    let n = parseFloat(m[0]);
    if (/^[\d.,]+\s*y\b/.test(t)) n *= 365;
    if (/K\b/.test(t)) n *= 1e3; if (/M\b/.test(t)) n *= 1e6;
    return n;
  }
  return t.toLowerCase();
}
function cmp(a, b) {
  if (a == null && b == null) return 0;
  if (a == null) return 1;
  if (b == null) return -1;
  if (typeof a === "number" && typeof b === "number") return a - b;
  if (typeof a === "number") return -1;
  if (typeof b === "number") return 1;
  return a.localeCompare(b, undefined, { numeric: true });
}
document.addEventListener("click", e => {
  const th = e.target.closest("th");
  if (!th || th.dataset.k != null || !th.textContent.trim() || e.target.closest("input,button,a")) return;
  const table = th.closest("table");
  if (table?.tBodies[0]) sortTable(table, [...th.parentElement.children].indexOf(th), th.dataset.dir === "asc" ? "desc" : "asc");
});
function sortTable(table, col, dir) {
  const tbody = table.tBodies[0], th = table.tHead.rows[0].cells[col];
  table.querySelectorAll("th[data-dir]").forEach(h => { delete h.dataset.dir; });
  th.dataset.dir = dir;
  const rows = [...tbody.rows].filter(r => !r.classList.contains("detail"));
  const detail = new Map(rows.map(r => [r, r.nextElementSibling?.classList.contains("detail") ? r.nextElementSibling : null]));
  const vals = new Map(rows.map(r => [r, cellValue(r.cells[col])]));
  rows.sort((a, b) => { const va = vals.get(a), vb = vals.get(b);
    if (va == null || vb == null) return cmp(va, vb);  // blanks always last
    return dir === "asc" ? cmp(va, vb) : cmp(vb, va); });
  tbody.append(...rows.flatMap(r => detail.get(r) ? [r, detail.get(r)] : [r]));  // opened details stay under their row
  table.dispatchEvent(new CustomEvent("sorted", { bubbles: true, detail: { col, dir } }));
}

// ================================================== push to Hardcover ======
let PUSH = null, pushOpts = { overwrite_ratings: false, include_inferred: true };
const PUSH_KIND = { add: "Add to library", status: "Move shelf", rating: "Rating", date: "Finish date" };
card({
  tab: "imports", span: 12, title: "Push to Hardcover",
  sub: "Send your Goodreads shelves, ratings and read dates up to your Hardcover account. Nothing is written until you review the changes and press Push.",
  html() {
    const m = RADAR?.meta;
    if (!m?.has_token) return `<div class="empty">Needs a Hardcover API key</div>`;
    const opts = `<label class="small"><input type="checkbox" id="po-ow" ${pushOpts.overwrite_ratings ? "checked" : ""}> overwrite ratings that differ on Hardcover</label>
      <label class="small"><input type="checkbox" id="po-inf" ${pushOpts.include_inferred ? "checked" : ""}> include inferred finish dates</label>`;
    const rules = `<p class="small muted">Rules: books missing on Hardcover are added · shelves only move forward (want to read → reading → read); Paused, DNF and Ignored are never touched ·
      ratings fill blanks only (unless overwrite is ticked) · finish dates only go on read books with none · bulk-imported books never get a date.</p>`;
    if (!PUSH) return `<div class="toolbar"><button class="btn primary" id="push-preview" ${m.job.running ? "disabled" : ""}>Preview changes</button>${opts}</div>${rules}`;
    if (PUSH.loading) return `<div class="toolbar"><span class="muted">Reading your Hardcover library…</span></div>`;
    if (PUSH.error) return `<div class="toolbar"><button class="btn" id="push-preview">Try again</button><span style="color:var(--neg)">${esc(PUSH.error)}</span></div>`;
    const acts = PUSH.actions;
    const counts = Object.entries(acts.reduce((c, a) => (c[a.kind] = (c[a.kind] || 0) + 1, c), {})).map(([k, n]) => `${n} ${PUSH_KIND[k].toLowerCase()}`).join(" · ");
    if (!acts.length) return `<div class="toolbar"><button class="btn" id="push-preview">Check again</button>${opts}<span class="muted">Hardcover already matches your Goodreads data (${fmt(PUSH.library_size)} books in your Hardcover library).</span></div>`;
    return `<div class="toolbar"><button class="btn primary" id="push-go" ${m.job.running ? "disabled" : ""}>Push <span id="push-n">${acts.length}</span> changes to Hardcover</button>
        <button class="btn" id="push-preview">Refresh preview</button>${opts}</div>
      <p class="small">${counts} · your Hardcover library has ${fmt(PUSH.library_size)} books. Untick anything you don't want sent.</p>
      <div class="table-wrap" style="max-height:480px"><table><thead><tr><th><input type="checkbox" id="push-all" checked></th><th>Change</th><th>Book</th><th>What</th></tr></thead><tbody>
      ${acts.map(a => `<tr><td data-v="1"><input type="checkbox" class="push-cb" value="${a.kind}:${esc(a.gr_id)}" checked></td>
        <td><span class="pill">${PUSH_KIND[a.kind]}</span></td><td>${esc(a.title)}<div class="sub">${esc(a.author || "")}</div></td>
        <td class="small">${esc(a.detail)}</td></tr>`).join("")}</tbody></table></div>${rules}`;
  },
  after(el) {
    const preview = async () => {
      PUSH = { loading: true }; render();
      try {
        const q = new URLSearchParams({ overwrite_ratings: pushOpts.overwrite_ratings, include_inferred: pushOpts.include_inferred });
        const r = await fetch(`/api/push/preview?${q}`), j = await r.json();
        PUSH = r.ok ? j : { error: j.detail || r.statusText };
      } catch (e) { PUSH = { error: e.message }; }
      render();
    };
    $("#push-preview", el)?.addEventListener("click", preview);
    $("#po-ow", el)?.addEventListener("change", e => { pushOpts.overwrite_ratings = e.target.checked; if (PUSH) preview(); });
    $("#po-inf", el)?.addEventListener("change", e => { pushOpts.include_inferred = e.target.checked; if (PUSH) preview(); });
    const count = () => { const n = el.querySelectorAll(".push-cb:checked").length; $("#push-n", el).textContent = n; $("#push-go", el).disabled = !n; };
    $("#push-all", el)?.addEventListener("change", e => { el.querySelectorAll(".push-cb").forEach(cb => (cb.checked = e.target.checked)); count(); });
    el.addEventListener("change", e => { if (e.target.classList.contains("push-cb")) count(); });
    $("#push-go", el)?.addEventListener("click", async () => {
      const keys = [...el.querySelectorAll(".push-cb:checked")].map(cb => cb.value);
      if (!keys.length || !confirm(`Write ${keys.length} changes to your Hardcover account?`)) return;
      try { await post("/api/push", { ...pushOpts, keys }); PUSH = null; toast("Pushing to Hardcover…"); pollSync(); render(); }
      catch (e) { toast(e.message, 8000); }
    });
  },
});

const KIND = { added: "added", removed: "removed", restored: "restored", shelf: "moved", rating: "rated", finished: "finished", reread: "re-read", field: "edited" };
card({
  tab: "imports", span: 12, title: "What changed", sub: "Every difference detected between consecutive exports (newest first)",
  async html() {
    IMPORTS ??= await (await fetch("/api/imports")).json();
    return listTable(IMPORTS.changes, [
      { h: "Import", f: c => `<span class="small muted">${esc(c.imported_at.slice(0, 10))}</span>` },
      { h: "Book", f: titleCell },
      { h: "Change", f: c => `<span class="pill">${KIND[c.kind] || c.kind}</span>` },
      { h: "Detail", f: c => c.field ? `<span class="small"><span class="muted">${esc(c.field.replace("_", " "))}:</span> ${esc(c.old_value ?? "∅")} → <b>${esc(c.new_value ?? "∅")}</b></span>` : "" },
    ]);
  },
});

// ============================================================ rendering ====
function renderTabs() {
  $("#tabs").innerHTML = TABS.map(([id, label]) => `<button role="tab" data-tab="${id}" aria-selected="${id === current}">${label}</button>`).join("");
  $("#tabs").onclick = e => {
    const b = e.target.closest("button[data-tab]");
    if (!b) return;
    current = b.dataset.tab; localStorage.setItem("tab", current); history.replaceState(null, "", `#${current}`); render(); scrollTo({ top: 0 });
  };
  const on = $('#tabs [aria-selected="true"]'), nav = $("#tabs");
  if (on && nav.scrollWidth > nav.clientWidth) nav.scrollLeft = on.offsetLeft - nav.offsetLeft - (nav.clientWidth - on.offsetWidth) / 2;  // keep the open tab in view on phones
}

async function render() {
  renderTabs();
  charts.splice(0).forEach(c => c.dispose());
  hideTip();
  const main = $("#main");
  if (!S?.has_data && current !== "imports") {
    main.innerHTML = `<div class="welcome"><h1>Your reading, in pictures</h1>
      <p class="muted">Export your library from Goodreads (My Books → Import and export → Export Library) and drop the CSV here.</p>
      <p><label class="btn primary" for="file-input">Import your first CSV</label></p></div>`;
    return;
  }
  const p = P();
  main.innerHTML = "";
  let grid = null;
  for (const def of CARDS.filter(c => c.tab === current)) {
    if (def.section) {
      main.insertAdjacentHTML("beforeend", `<div class="section-title">${esc(def.section)}</div>`);
      grid = null;
      continue;
    }
    if (def.when && !def.when()) continue;
    if (!grid) { grid = document.createElement("div"); grid.className = "grid"; main.appendChild(grid); }
    const el = document.createElement("section");
    el.className = `card s${def.span || 6}`;
    if (def.plain) { el.style.background = "none"; el.style.border = "0"; el.style.padding = "0"; }
    const sub = typeof def.sub === "function" ? def.sub() : def.sub;
    el.innerHTML = (def.title ? `<div class="card-head"><div><h3>${esc(def.title)}</h3>${sub ? `<p>${esc(sub)}</p>` : ""}</div><div class="spacer"></div>
      ${def.table ? `<button aria-pressed="false" title="Show the data as a table">Table</button>` : ""}</div>` : "") + `<div class="body"></div>`;
    grid.appendChild(el);
    const body = $(".body", el);
    try {
      if (def.chart) {
        const opt = def.chart(p);
        if (!opt) { body.innerHTML = `<div class="empty">${esc(def.empty || "Not enough data yet")}</div>`; }
        else {
          const h = typeof def.height === "function" ? def.height() : def.height || 280;
          body.innerHTML = `<div class="chart" style="height:${h}px"></div>`;
          const inst = echarts.init($(".chart", body), null, { renderer: "svg" });
          inst.setOption(opt);
          charts.push(inst);
        }
      } else if (def.html) {
        body.innerHTML = await def.html();
      }
      if (def.after) await def.after(el);
    } catch (err) {
      console.error(def.title, err);
      body.innerHTML = `<div class="empty">Couldn't draw this chart (${esc(err.message)})</div>`;
    }
    const tbtn = $(".card-head button", el);
    if (tbtn) tbtn.onclick = () => {
      const on = tbtn.getAttribute("aria-pressed") !== "true";
      tbtn.setAttribute("aria-pressed", on);
      let t = $(".tableview", el);
      if (!t) { t = document.createElement("div"); t.className = "tableview"; t.innerHTML = tableHTML(def.table()); el.appendChild(t); }
      t.hidden = !on;
      [...body.children].forEach(c => (c.style.display = on ? "none" : ""));
    };
  }
}
addEventListener("resize", () => charts.forEach(c => c.resize()));
addEventListener("hashchange", () => {
  const t = location.hash.slice(1);
  if (t && t !== current && TABS.some(([id]) => id === t)) { current = t; localStorage.setItem("tab", t); render(); }
});

let loadedOn = null;  // browser's calendar day at the last load
async function load() {
  const [s, r] = await Promise.all([fetch("/api/stats").then(x => x.json()), fetch(`/api/radar${showExtras ? "?extras=1" : ""}`).then(x => x.json()).catch(() => null)]);
  S = s; RADAR = r; loadedOn = new Date().toDateString();
  IMPORTS = null; BOOKS = null; DATES = null;
  WANT = SUGGEST = ABS = ABS_STATUS = GAPS = null;  // next.js
  DISCOVER = RADAR?.meta?.has_token ? await fetch("/api/discover").then(x => x.json()).catch(() => null) : null;
  if (RADAR?.meta?.job?.running && !syncTimer) pollSync();
  const li = S.last_import;
  $("#last-import").textContent = li ? `updated ${li.imported_at.slice(0, 10)}` : "";
  await render();
}

// A tab left open past midnight would keep yesterday's "today" (and on 1 January, last year): fetch again.
function reloadOnNewDay() {
  if (!document.hidden && loadedOn && loadedOn !== new Date().toDateString()) load().catch(() => {});
}
document.addEventListener("visibilitychange", reloadOnNewDay);
setInterval(reloadOnNewDay, 60000);

// --------------------------------------------------------------- import ----
function toast(msg, ms = 5000) {
  const t = $("#toast"); t.textContent = msg; t.hidden = false;
  clearTimeout(toast.t); toast.t = setTimeout(() => (t.hidden = true), ms);
}
async function upload(file) {
  if (!file) return;
  toast(`Importing ${file.name}…`, 60000);
  const fd = new FormData(); fd.append("file", file);
  const r = await fetch("/api/import", { method: "POST", body: fd });
  const j = await r.json();
  if (!r.ok) return toast(`Import failed: ${j.detail || r.statusText}`, 8000);
  const i = j.import;
  toast(j.duplicate ? "That exact file was already imported — nothing to do."
    : j.first_import ? `Imported ${fmt(i.added)} books. Welcome!`
    : `Imported: ${i.added} new, ${i.updated} changed, ${i.removed} removed, ${i.unchanged} unchanged.`
      + (j.sync_started ? " Syncing with Hardcover in the background…" : ""), 7000);
  await load();
}
$("#file-input").addEventListener("change", e => { upload(e.target.files[0]); e.target.value = ""; });
let dragDepth = 0;
addEventListener("dragenter", e => { if (e.dataTransfer?.types.includes("Files")) { dragDepth++; $("#drop").hidden = false; } });
addEventListener("dragleave", () => { if (--dragDepth <= 0) { dragDepth = 0; $("#drop").hidden = true; } });
addEventListener("dragover", e => e.preventDefault());
addEventListener("drop", e => { e.preventDefault(); dragDepth = 0; $("#drop").hidden = true; upload(e.dataTransfer.files[0]); });
