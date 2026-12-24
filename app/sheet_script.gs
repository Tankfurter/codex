/**
 * Bookstats: keeps the "What's next" tab of this spreadsheet in step with the Bookstats app.
 * Deploy > New deployment > Web app > Execute as: Me, Who has access: Anyone.
 * Every request must carry the secret below. Only this spreadsheet can be touched.
 * @OnlyCurrentDoc
 */
const CONFIG = __CONFIG__;

function doPost(e) {
  let out;
  const lock = LockService.getScriptLock();
  try {
    const req = JSON.parse(e.postData.contents);
    if (req.secret !== CONFIG.secret) throw new Error("wrong secret; copy the script from Bookstats again");
    lock.waitLock(30000);
    const sheet = getTab();
    if (req.action === "write") write(sheet, req);
    SpreadsheetApp.flush();
    out = { ok: true, rows: readRows(sheet) };
  } catch (err) {
    out = { ok: false, error: String(err && err.message || err) };
  } finally {
    lock.releaseLock();
  }
  return ContentService.createTextOutput(JSON.stringify(out)).setMimeType(ContentService.MimeType.JSON);
}

/** The managed tab; created and formatted the first time. Other tabs are never touched. */
function getTab() {
  const book = SpreadsheetApp.getActiveSpreadsheet();
  let sheet = book.getSheetByName(CONFIG.tab);
  if (sheet) return sheet;
  sheet = book.insertSheet(CONFIG.tab, 0);
  const cols = CONFIG.columns, rows = sheet.getMaxRows() - 1;
  sheet.getRange(1, 1, 1, cols.length).setValues([cols]).setFontWeight("bold");
  sheet.setFrozenRows(1);
  Object.keys(CONFIG.lists).forEach(function (name) {
    const rule = SpreadsheetApp.newDataValidation().requireValueInList(CONFIG.lists[name], true).setAllowInvalid(true).build();
    sheet.getRange(2, cols.indexOf(name) + 1, rows, 1).setDataValidation(rule);
  });
  CONFIG.computed.forEach(function (name) {
    sheet.getRange(1, cols.indexOf(name) + 1, rows + 1, 1).setBackground("#f3f3f3").setFontColor("#666666");
  });
  sheet.getRange(1, cols.indexOf(CONFIG.computed[0]) + 1).setNote("Grey columns are filled in by Bookstats. Edits here are overwritten.");
  sheet.setColumnWidth(cols.indexOf("Series") + 1, 260);
  sheet.setColumnWidth(cols.indexOf("Notes") + 1, 360);
  sheet.hideColumns(cols.indexOf(CONFIG.id) + 1);
  return sheet;
}

/** Column title -> column number, so columns can be moved around freely. */
function columnMap(sheet) {
  const heads = sheet.getRange(1, 1, 1, sheet.getLastColumn()).getDisplayValues()[0], map = {};
  heads.forEach(function (h, i) { if (h.trim() && !(h.trim() in map)) map[h.trim()] = i + 1; });
  CONFIG.columns.forEach(function (c) { if (!map[c]) throw new Error('the column "' + c + '" is missing from the "' + CONFIG.tab + '" tab'); });
  return map;
}

function readRows(sheet) {
  const map = columnMap(sheet), last = sheet.getLastRow();
  if (last < 2) return [];
  return sheet.getRange(2, 1, last - 1, sheet.getLastColumn()).getDisplayValues().map(function (cells, i) {
    const row = { _row: i + 2 };
    CONFIG.columns.forEach(function (c) { row[c] = cells[map[c] - 1]; });
    return row;
  }).filter(function (row) { return CONFIG.columns.some(function (c) { return String(row[c]).trim(); }); });
}

/** Text starting with = or + would become a formula; a leading apostrophe keeps it text. */
function safe(v) { return typeof v === "string" && /^[=+']/.test(v) ? "'" + v : v; }
function clean(v) { return String(v).replace(/\r\n/g, "\n").trim(); }

function write(sheet, req) {
  const map = columnMap(sheet);
  (req.ids || []).forEach(function (x) {
    if (clean(sheet.getRange(x.row, map["Series"]).getDisplayValue()) === x.name) sheet.getRange(x.row, map[CONFIG.id]).setValue(x.id);
  });
  const at = {};
  readRows(sheet).forEach(function (r) { const id = clean(r[CONFIG.id]); if (id && !at[id]) at[id] = r._row; });
  (req.updates || []).forEach(function (u) {
    if (!at[u.id]) return;
    const cell = sheet.getRange(at[u.id], map[u.column]);
    if (clean(cell.getDisplayValue()) === u.expect) cell.setValue(safe(u.value));  // edited meanwhile: leave it for the next sync
  });
  (req.delete || []).map(function (id) { return at[id]; }).filter(Boolean).sort(function (a, b) { return b - a; })
    .forEach(function (row) { sheet.deleteRow(row); });
  const add = (req.append || []).filter(function (r) { return !at[r[CONFIG.id]]; });  // a retry never adds a row twice
  if (add.length) {
    const width = sheet.getLastColumn(), start = sheet.getLastRow() + 1;
    if (start + add.length - 1 > sheet.getMaxRows()) sheet.insertRowsAfter(sheet.getMaxRows(), start + add.length - 1 - sheet.getMaxRows());
    sheet.getRange(start, 1, add.length, width).setValues(add.map(function (r) {
      const cells = new Array(width).fill("");
      CONFIG.columns.forEach(function (c) { cells[map[c] - 1] = safe(r[c]); });
      return cells;
    }));
  }
}
