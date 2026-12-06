// 지도 설비 3D 레이어의 setFeatures(DOM 표식 없는 지도, 대시보드 AoT_map 위젯) 하네스.
// 실제 aot-equip-map-layer.js 를 읽어 돌린다. THREE 는 존재만 확인하므로(onAdd 는 지도 스텁이 부르지 않는다) 빈 객체.
// 사용: node equip_map_layer_features.js <aot-equip-map-layer.js> → JSON 한 줄
'use strict';
const fs = require('fs'), vm = require('vm');

function mkMap() {
  const handlers = {}, layers = {}, vis = {};
  return {
    handlers, layers, vis,
    getZoom: () => 18,
    getLayer: (id) => layers[id] || null,
    addLayer: (l) => { layers[l.id] = l; },
    removeLayer: (id) => { delete layers[id]; },
    getLayoutProperty: (id, k) => (k === 'visibility' ? vis[id] : undefined),
    getTerrain: () => null,
    on: (e, f) => { (handlers[e] = handlers[e] || []).push(f); },
    off: (e, f) => { handlers[e] = (handlers[e] || []).filter((x) => x !== f); },
    fire: (e) => { (handlers[e] || []).slice().forEach((f) => f()); },
    triggerRepaint: () => {},
    getCanvas: () => ({ width: 1, height: 1 }),
  };
}

function load(withThree) {
  const sb = {
    console, setTimeout: () => 0, setInterval: () => 1, clearInterval: () => {},
    document: { documentElement: { getAttribute: () => null }, hidden: false },
    localStorage: { getItem: () => null, setItem: () => {} },
    maplibregl: { MercatorCoordinate: { fromLngLat: (ll) => ({ x: ll.lng, y: ll.lat, z: 0, meterInMercatorCoordinateUnits: () => 1e-7 }) } },
    AoTEquipModels: { kinds: () => [{ kind: 'tank', domain: 'water', dims: { w: 1.2, d: 1.2, h: 1.5 } }] },
  };
  if (withThree) sb.THREE = {};
  sb.window = sb; sb.globalThis = sb;
  vm.createContext(sb);
  vm.runInContext(fs.readFileSync(process.argv[2], 'utf8'), sb);
  return sb;
}

const pt = (id, sub, lng, lat) => ({ type: 'Feature', id, properties: { sub_type: sub }, geometry: { type: 'Point', coordinates: [lng, lat] } });
const out = {};

const sb = load(true), L = sb.AoTEquipMapLayer, map = mkMap();
map.layers['equipment-part'] = { id: 'equipment-part' };
out.ok = L.setFeatures(map, [
  pt('a', 'tank', 127.0, 35.0), pt('b', 'pump', 127.0001, 35.0),
  { type: 'Feature', properties: { sub_type: 'pipe_main' }, geometry: { type: 'LineString', coordinates: [[127, 35], [127.001, 35]] } },
  { type: 'Feature', properties: { sub_type: 'tank' }, geometry: { type: 'Point', coordinates: [NaN, 35] } },
], { gateLayer: 'equipment-part' });
out.layerAdded = !!map.layers['aot-equip-3d-layer'];
out.first = L.stats()[0];
out.drawingBeforeOnAdd = L.isDrawing(map);

map.vis['equipment-part'] = 'none';
map.fire('idle');
out.gatedHidden = L.stats()[0].gated;
map.vis['equipment-part'] = 'visible';
map.fire('idle');
out.gatedVisible = L.stats()[0].gated;
delete map.layers['equipment-part'];
map.fire('idle');
out.gatedMissing = L.stats()[0].gated;
map.layers['equipment-part'] = { id: 'equipment-part' };

L.setFeatures(map, [pt('c', 'tank', 127.0, 35.0)], { gateLayer: 'equipment-part' });
out.replaced = L.stats()[0].items;
L.setFeatures(map, [], { gateLayer: 'equipment-part' });
out.cleared = L.stats()[0].items;

map.fire('remove');
out.afterRemove = L.debug();

const sb2 = load(false);
out.noThree = sb2.AoTEquipMapLayer.setFeatures(mkMap(), [pt('a', 'tank', 127, 35)]);

process.stdout.write(JSON.stringify(out) + '\n');
