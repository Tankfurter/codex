// Runs the real sheet_script.gs against an in-memory spreadsheet. One JSON command per stdin line, one JSON reply per line.
const vm = require("vm"), readline = require("readline");
let grid = null, maxRows = 1000, hidden = [];
const cellAt = (r, c) => (grid[r - 1] || [])[c - 1] ?? "";
const chain = o => new Proxy(o, { get: (t, k) => k in t ? t[k] : () => chain(o) });
const range = (r, c, h = 1, w = 1) => chain({
  getDisplayValue: () => String(cellAt(r, c)),
  getDisplayValues: () => Array.from({ length: h }, (_, i) => Array.from({ length: w }, (_, j) => String(cellAt(r + i, c + j)))),
  setValue: v => put(r, c, v),
  setValues: vs => { vs.forEach((row, i) => row.forEach((v, j) => put(r + i, c + j, v))); return range(r, c, h, w); },
});
function put(r, c, v) {
  if (typeof v === "string" && /^[=+]/.test(v)) throw new Error("became a formula: " + v);
  if (typeof v === "string" && v[0] === "'") v = v.slice(1);
  while (grid.length < r) grid.push([]);
  while (grid[r - 1].length < c) grid[r - 1].push("");
  grid[r - 1][c - 1] = v;
}
const lastRow = () => { for (let i = grid.length; i; i--) if (grid[i - 1].some(v => v !== "")) return i; return 0; };
const sheet = chain({
  getRange: range, getMaxRows: () => maxRows, getLastRow: lastRow, getLastColumn: () => Math.max(...grid.map(r => r.length)),
  deleteRow: r => grid.splice(r - 1, 1), insertRowsAfter: (_, n) => (maxRows += n), hideColumns: c => hidden.push(c),
});
const ctx = {
  SpreadsheetApp: { getActiveSpreadsheet: () => ({ getSheetByName: () => grid && sheet, insertSheet: () => { grid = []; return sheet; } }), flush() {},
    newDataValidation: () => chain({}) },
  LockService: { getScriptLock: () => ({ waitLock() {}, releaseLock() {} }) },
  ContentService: { createTextOutput: t => ({ setMimeType: () => t }), MimeType: { JSON: 1 } },
};
readline.createInterface({ input: process.stdin }).on("line", l => {
  const m = JSON.parse(l);
  let out = { ok: true };
  if (m.script) { vm.createContext(ctx); vm.runInContext(m.script, ctx); }
  else if (m.post) out = JSON.parse(ctx.doPost({ postData: { contents: JSON.stringify(m.post) } }));
  else if (m.eval) out = { ok: true, value: eval(m.eval) ?? null };
  console.log(JSON.stringify(out));
});
