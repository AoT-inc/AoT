// Drives aot-map-plant3d.js with fake maps and a fake loader; prints one JSON line.
const vm = require('vm');
const fs = require('fs');
const loads = [];
const made = [];
const win = {
  setTimeout: (f) => { f(); return null; }, clearTimeout() {},
};
const state = {};
win.AoTMapPlot = { state: (uid) => state[uid] };
win.AoTFacility3DLoader = { ensurePlant() {
  loads.push(1);
  win.AoTPlantMapLayer = { isAvailable: () => true, create(host) {
    const l = { host, on: false, setEnabled(v) { l.on = v; }, isEnabled: () => l.on, refresh() {}, stats() {} };
    made.push(l);
    return l;
  } };
  return Promise.resolve();
} };
const sandbox = { console, window: win };
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(process.argv[2], 'utf8'), sandbox);
const A = win.AoTMapPlant3D;
function mapFor(uid, vis) {
  const h = {};
  return {
    vis,
    getLayer: (id) => id === 'aot-plot-fill-' + uid,
    getLayoutProperty() { return this.vis; },
    on: (e, f) => { h[e] = f; }, off: (e) => { delete h[e]; },
    fire: (e) => h[e] && h[e](),
  };
}
const geom = { type: 'Polygon', coordinates: [[[0, 0], [1, 0], [1, 1], [0, 0]]] };
const plot = { unique_id: 'p', subject: 'x', feature: { geometry: geom } };
const flush = () => new Promise((r) => setTimeout(r, 10));
const out = {};
(async () => {
  state.a = { shapeVisible: false, plots: [plot] };
  const a = mapFor('a', 'none');
  A.attach('a', a, 'M');
  a.fire('styledata'); a.fire('idle'); await flush();
  out.offLoads = loads.length;

  state.a.shapeVisible = true;                 // on, but hidden by the zoom LOD
  a.fire('styledata'); await flush();
  out.zoomedOutLoads = loads.length;

  a.vis = 'visible'; state.a.plots = [{ unique_id: 'bay' }, { ...plot, planned: true }];
  a.fire('styledata'); await flush();
  out.nothingToDrawLoads = loads.length;

  state.a.plots = [plot];
  a.fire('styledata'); await flush();
  out.onLoads = loads.length;
  out.onEnabled = made.length === 1 && made[0].on;
  out.visible = made[0].host.visible();
  a.vis = 'none';
  out.hiddenByZoom = !made[0].host.visible() && made[0].on;

  state.a.shapeVisible = false;
  a.fire('styledata');
  out.offDisables = !made[0].on;
  state.a.shapeVisible = true; a.vis = 'visible';
  a.fire('styledata');
  out.onAgain = made.length === 1 && made[0].on;

  state.b = { shapeVisible: true, plots: [plot] };   // second widget, its own instance
  const b = mapFor('b', 'visible');
  A.attach('b', b, 'N');
  b.fire('styledata'); await flush();
  out.instances = made.length;
  out.ownMap = made[1].host.nativeMap() === b && made[0].host.nativeMap() === a;
  out.ownUuid = [made[0].host.mapUuid(), made[1].host.mapUuid()];
  state.b.shapeVisible = false;
  b.fire('styledata');
  out.independent = made[0].on && !made[1].on;

  a.fire('remove');
  out.removeDisables = !made[0].on;
  console.log(JSON.stringify(out));
})().catch((e) => { console.error(e); process.exit(1); });
