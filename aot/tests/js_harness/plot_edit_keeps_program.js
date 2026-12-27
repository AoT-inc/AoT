// Runs the real aot-plot-form.js + aot-geo-plot.js in node against a minimal fake DOM
// and prints one JSON line: what the plot edit form would save in each scenario.
const vm = require('vm');
const fs = require('fs');
const [formSrc, plotSrc] = process.argv.slice(2);

const win = {
  _: (s) => s,
  // The place is one day ahead of the browser: exposes a start date being overwritten.
  AoTTz: { placeToday: () => Promise.resolve('2999-01-01') },
};
win.window = win;
const sandbox = { window: win, console, Event: function () {} };
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(formSrc, 'utf8'), sandbox);
vm.runInContext(fs.readFileSync(plotSrc, 'utf8'), sandbox);
const F = win.AoTPlotForm, P = win.AoTGeoPlot.prototype;

function options(html) {
  return [...html.matchAll(/<option value="([^"]*)"( selected)?/g)].map((m) => [m[1], !!m[2]]);
}
function makeSelect(html) {
  let inner = '', value = '';
  const el = {
    get innerHTML() { return inner; },
    set innerHTML(h) {
      inner = h;
      const o = options(h);
      value = (o.find((x) => x[1]) || o[0] || [''])[0];
    },
    get value() { return value; },
    set value(v) { value = options(inner).some((x) => x[0] === v) ? v : ''; },
    addEventListener() {}, getAttribute: () => el._key,
  };
  el.innerHTML = html;
  return el;
}
function makeBody(button) {
  let html = '', fields = {};
  return {
    get innerHTML() { return html; },
    set innerHTML(h) {
      html = h; fields = {};
      for (const m of h.matchAll(/<select[^>]*data-veg-field="([^"]+)"[^>]*>([\s\S]*?)<\/select>/g)) {
        fields[m[1]] = makeSelect(m[2]); fields[m[1]]._key = m[1];
      }
      for (const m of h.matchAll(/<input[^>]*data-veg-field="([^"]+)"[^>]*value="([^"]*)"/g)) {
        fields[m[1]] = { value: m[2], _key: m[1], addEventListener() {}, getAttribute: () => m[1] };
      }
    },
    field: (k) => fields[k],
    querySelector(sel) {
      const m = /^\[data-veg-field="([^"]+)"\]$/.exec(sel);
      return m ? fields[m[1]] || null : null;
    },
    querySelectorAll(sel) { return sel === '[data-veg-field]' ? Object.values(fields) : []; },
    closest: () => ({ querySelector: () => button }),
  };
}
const settle = () => new Promise((r) => setTimeout(r, 30));

const now = new Date(), pad = (n) => String(n).padStart(2, '0');
const today = `${now.getFullYear()}-${pad(now.getMonth() + 1)}-${pad(now.getDate())}`;
const LIST = [{ unique_id: 'prog-a', name: 'A' }, { unique_id: 'prog-b', name: 'B' }];

async function editAndSave({ list = LIST, before = () => {}, saveImmediately = false }) {
  const button = {}, body = makeBody(button);
  let sent = null;
  const self = Object.create(P);
  const plot = { unique_id: 'p1', kind: 'vegetation', subject: 's', variety: 'v',
                 started_on: today, program: { unique_id: 'prog-a', name: 'A' } };
  Object.assign(self, {
    data: new Map([['p1', plot]]), layers: new Map(), parent: {},
    _shell: () => body, _mountZoneRow() {}, _initSelectpickers() {}, _mountLayoutRow() {},
    _loadZoneOptions: () => Promise.resolve(), _zonePayload: () => ({}),
    _loadPrograms(kind) {
      if (saveImmediately) return new Promise(() => {});
      this._programs = { vegetation: list };
      return Promise.resolve(list);
    },
    _api(m, u, b) { sent = b; return new Promise(() => {}); },
    _toast() {},
  });
  self.openEditForm('p1');
  if (!saveImmediately) await settle();
  before(body);
  button.onclick();
  return sent;
}

(async () => {
  const out = {};
  out.unchanged = await editAndSave({});
  out.renamed = await editAndSave({ before: (b) => { b.field('name').value = 'new'; } });
  out.recolored = await editAndSave({ before: (b) => { b.field('color').value = '#123456'; } });
  out.cleared = await editAndSave({ before: (b) => { b.field('program_uuid').value = ''; } });
  out.switched = await editAndSave({ before: (b) => { b.field('program_uuid').value = 'prog-b'; } });
  out.listFailed = await editAndSave({ list: [] });
  out.beforeListArrives = await editAndSave({ saveImmediately: true });

  // A new plot has no saved value: the start date still follows the place's today.
  const body = makeBody({});
  body.innerHTML = F.rowsHtml({ attr: 'data-veg-field', today, values: {} });
  F.wire(body, { attr: 'data-veg-field', today, placeId: 'm1' });
  await settle();
  out.newPlotStart = body.field('started_on').value;
  out.today = today;
  console.log(JSON.stringify(out));
})().catch((e) => { console.error(e); process.exit(1); });
