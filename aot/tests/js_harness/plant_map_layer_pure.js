// Runs the DOM-free math of aot-plant-map-layer.js in node and prints one JSON line.
const vm = require('vm');
const fs = require('fs');
let tick = null;
const fakeMap = {
  addLayer() {}, getLayer() { return null; }, removeLayer() {}, getLayersOrder() { return []; },
  getCanvas() { return {}; }, on() {}, off() {}, triggerRepaint() {},
};
const sandbox = { console, window: {
  _: (s) => s,
  document: { hidden: false, querySelectorAll: () => [] },
  setInterval: (f) => { tick = f; return 1; }, clearInterval() {},
  maplibregl: { MercatorCoordinate: { fromLngLat: () => ({ x: 0, y: 0, meterInMercatorCoordinateUnits: () => 1 }) } },
} };
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(process.argv[2], 'utf8'), sandbox);
const P = sandbox.window.AoTPlantMapLayer._pure;

const lat0 = 36, lng0 = 127;
const kx = 111320 * Math.cos(lat0 * Math.PI / 180), ky = 111320;
const ll = (x, y) => [lng0 + x / kx, lat0 + y / ky];
const box = (x0, y0, x1, y1) => [ll(x0, y0), ll(x1, y0), ll(x1, y1), ll(x0, y1), ll(x0, y0)];
const visual = (L, W, angle, sp) => ({
  width_m: sp, height_m: 0.5,
  arrangement: { mode: 'rows', row_spacing_m: sp, plant_spacing_m: sp,
                 rows: Math.floor(W / sp), plants_per_row: Math.floor(L / sp) },
  rect: { center: [lng0, lat0], angle_deg: angle, length_m: L, width_m: W },
});
const place = (v, g, id) => P.placePlants(id || 'p1', v, P.rowLayout(v, g));
const meters = (pts) => pts.map((p) => [(p.lng - lng0) * kx, (p.lat - lat0) * ky]);

const v = visual(20, 10, 0, 1);
const full = { type: 'Polygon', coordinates: [box(-10, -5, 10, 5)] };
const holed = { type: 'Polygon', coordinates: [box(-10, -5, 10, 5), box(-3, -2, 3, 2)] };
const multi = { type: 'MultiPolygon', coordinates: [[box(-10, -5, -4, 5)], [box(4, -5, 10, 5)]] };
const vertical = visual(20, 10, 90, 1);
const tall = { type: 'Polygon', coordinates: [box(-5, -10, 5, 10)] };
const vert = meters(place(vertical, tall));
const holedPts = meters(place(v, holed));
const multiPts = meters(place(v, multi));

const lv = (px, prev) => P.levelFor(px, prev);
const cap = P.applyCap([
  { id: 'far', level: 2, count: 100, dist: 3 },
  { id: 'near', level: 3, count: 4000, dist: 1 },
  { id: 'mid', level: 2, count: 4000, dist: 2 },
  { id: 'flat', level: 0, count: 0, dist: 0 },
], 5000);

// planPlot: the count comes without placing anything; empty layouts return null.
const km = visual(1000, 1000, 0, 0.3);
const kmPoly = { type: 'Polygon', coordinates: [box(-500, -500, 500, 500)] };
let t0 = Date.now();
const big = P.planPlot(km, kmPoly, 20000);
const bigMs = Date.now() - t0;
const counts = [[v, full], [v, holed], [v, multi], [vertical, tall]]
  .map(([vv, g]) => [P.planPlot(vv, g, 20000).count, place(vv, g).length]);
const sliver = { type: 'Polygon', coordinates: [box(-10, -0.05, 10, 0.05)] };
const empty = {
  zeroRows: P.planPlot(visual(50, 2.5, 0, 4), full, 20000),
  zeroPerRow: P.planPlot(visual(2.5, 50, 0, 4), full, 20000),
  noPointInside: P.planPlot(v, { type: 'Polygon', coordinates: [box(0.9, -5, 1.1, 5)] }, 20000),
  noRowInside: P.planPlot(v, sliver, 20000),
  tooManyRows: P.planPlot(visual(10, 30000, 0, 1), full, 20000),
};
const trees = P.applyCap([
  { id: 'a', level: 2, count: 2000, weight: 2, dist: 1 },
  { id: 'b', level: 2, count: 600, weight: 2, dist: 2 },
], 5000);

// New map (currentMapUuid -> null) while the layer is on.
const L = sandbox.window.AoTPlantMapLayer;
const design = { map: fakeMap, currentMapUuid: 'A', plot: { data: new Map() } };
sandbox.window.fetch = () => Promise.resolve({ ok: true, json: () => Promise.resolve({ ok: true, plots: [
  { unique_id: 'p1', color: '#000', feature: { geometry: full }, visual: v },
] }) });
const flush = () => new Promise((r) => setTimeout(r, 20));
const mapSwitch = {};
(async () => {
  L.attach(design);
  L.setEnabled(true);
  await flush();
  mapSwitch.loaded = L.stats().plots;
  design.currentMapUuid = null;
  tick();
  mapSwitch.newMap = L.stats().plots;
  design.currentMapUuid = 'A';
  tick();
  await flush();
  mapSwitch.back = L.stats().plots;
  tick();
  design.currentMapUuid = 'B';
  L.setEnabled(false);
  design.currentMapUuid = 'A';
  L.setEnabled(true);           // request for A in flight
  design.currentMapUuid = null; // ...and "New map" before it lands
  await flush();
  mapSwitch.lateResponse = L.stats().plots;

// Entered layout: beds, margin, and marks for a plot without size information.
const bedV = visual(20, 10, 0, 0.5);
Object.assign(bedV.arrangement, { rows: 10, plants_per_row: 38, bed_pitch_m: 1.6,
                                  rows_per_bed: 2, row_spacing_m: 0.8, margin_m: 0.5 });
const bedPts = meters(place(bedV, full));
const layoutCase = {
  offsets: Array.from({ length: 10 }, (_, r) => Math.round(P.rowOffset(bedV.rect, bedV.arrangement, r) * 100) / 100),
  plants: bedPts.length,
  planned: P.planPlot(bedV, full, 20000).count,
  minX: Math.min(...bedPts.map((p) => p[0])), maxX: Math.max(...bedPts.map((p) => p[0])),
  mark: P.drawable({ basis: 'none', height_m: null, width_m: null,
                     arrangement: { mode: 'rows', row_spacing_m: 1, plant_spacing_m: 0.4 } }),
  cover: P.drawable({ basis: 'none', arrangement: { mode: 'cover' } }).form || null,
};
console.log(JSON.stringify({
  layoutCase,
  big: big && big.count, bigMs, counts, empty, trees, mapSwitch,
  full: place(v, full).length,
  same: JSON.stringify(place(v, full)) === JSON.stringify(place(v, full)),
  otherSeed: JSON.stringify(place(v, full, 'p2')) !== JSON.stringify(place(v, full)),
  holed: holedPts.length,
  inHole: holedPts.filter((p) => Math.abs(p[0]) < 2.8 && Math.abs(p[1]) < 1.8).length,
  holeSpans: P.rowLayout(v, holed).rows.map((r) => r.spans.length),
  multi: multiPts.length,
  inGap: multiPts.filter((p) => Math.abs(p[0]) < 3.8).length,
  vertical: vert.length,
  verticalInside: vert.filter((p) => Math.abs(p[0]) < 5.2 && Math.abs(p[1]) < 10.2).length,
  badGeometry: P.polygonsOf({ type: 'LineString', coordinates: [] }).length,
  levels: [lv(1, null), lv(3, null), lv(10, null), lv(40, null),
           lv(2.2, 0), lv(2.4, 0), lv(1.8, 1), lv(1.6, 1), lv(40, 0), lv(1, 3)],
  cap: cap,
  chips: [
    P.chipText({ basis: 'program', height_m: 0.45 }),
    P.chipText({ basis: 'program', height_m: 1.52 }),
    P.chipText({ basis: 'form_default', height_m: 1.5 }),
    P.chipText({ basis: 'none', height_m: null }),
  ],
}));
})().catch((e) => { console.error(e); process.exit(1); });
