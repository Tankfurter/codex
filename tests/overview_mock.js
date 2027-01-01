// Runs the real app.js with a stub page and prints what the Overview cards make of a stats payload (stdin).
const fs = require("fs"), path = require("path"), vm = require("vm");
const el = new Proxy(function () {}, { get: (t, k) => k === Symbol.toPrimitive ? () => "" : el, set: () => true, apply: () => el });
const ctx = vm.createContext({
  document: el, location: { hash: "" }, localStorage: { getItem: () => null, setItem() {} }, matchMedia: () => el,
  getComputedStyle: () => ({ getPropertyValue: n => n }), addEventListener() {}, setInterval() {}, clearInterval() {}, setTimeout() {}, clearTimeout() {}, Intl,
});
vm.runInContext(fs.readFileSync(path.join(__dirname, "../app/static/app.js"), "utf8"), ctx);
ctx.payload = JSON.parse(fs.readFileSync(0, "utf8"));
console.log(vm.runInContext(`(() => {
  S = payload;
  const cards = CARDS.filter(c => c.tab === "overview"), p = P();
  const race = cards.find(c => c.title === "The yearly race").chart(p), bars = cards.find(c => c.title === "Books per year").chart(p);
  return JSON.stringify({
    hero: cards[0].html(), day: dayOfYear(), days: daysInYear(),
    current: race.series.filter(s => s.z === 5).map(s => s.name), best: race.series.filter(s => s.z === 4).map(s => s.name),
    highlighted: bars.xAxis.data.filter((_, i) => bars.series[0].data[i].itemStyle.color === p.s[0]),
  });
})()`, ctx));
