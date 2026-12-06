// Delete-mode cancel must restore a zone's cascaded label (aot-006 2026-12-04).
// Loads the real maplibre-draw.js and aot-map-editor-v2.js, deletes a zone in
// delete mode, cancels, and reports what is still queued for server deletion.
// Usage: node geo_delete_cancel_label.js <maplibre-draw.js> <aot-map-editor-v2.js> → one JSON line
'use strict';
const fs = require('fs'), vm = require('vm');

function group(name) {
  const m = new Map();
  return {
    name,
    _layers: m,
    addLayer(l) { m.set(l._layerId, l); return this; },
    removeLayer(l) { m.delete(l._layerId); return this; },
    eachLayer(fn) { Array.from(m.values()).forEach(fn); },
    has(l) { return m.has(l._layerId); },
  };
}
function layer(id, props) {
  return { _layerId: id, feature: { type: 'Feature', properties: props, geometry: { type: 'Point', coordinates: [0, 0] } } };
}

const sb = { console, setTimeout: () => 0, clearTimeout() {}, document: { addEventListener() {} } };
sb.window = sb; sb.global = sb; sb.globalThis = sb;
vm.createContext(sb);
vm.runInContext(fs.readFileSync(process.argv[2], 'utf8'), sb);
vm.runInContext(fs.readFileSync(process.argv[3], 'utf8') + '\n;this.AoTMapEditor = AoTMapEditor;', sb);

function run(cancel) {
  const zone = layer('z1', { aot_type: 'zone', node_id: 'zone-1' });
  const label = layer('l1', { aot_type: 'label_aux', node_id: 'lab-1', parent_node_id: 'zone-1' });
  const other = layer('l2', { aot_type: 'label_aux', node_id: 'lab-2', parent_node_id: 'zone-2' });
  const fg = group('featureGroup');
  const design = {
    deletedNodeIds: new Set(),
    layerStorage: { zone: group('zone'), label_aux: group('label_aux') },
  };
  design.layerStorage.zone.addLayer(zone);
  fg.addLayer(zone);
  // Delete mode moves labels into the editor's featureGroup.
  fg.addLayer(label); fg.addLayer(other);
  sb.geoDesign = design;

  const ed = sb.AoTMapEditor;
  ed.featureGroup = fg;
  ed.drawManager = { disableDelete() {}, disableEdit() {} };
  ed.deleteEnabled = true;
  ed.editEnabled = false;
  ed._pendingDeletes = [];
  ed._triggerStateChange = () => {};

  const fakeDraw = { map: { getLayer() { return null; }, getSource() { return null; } },
                     deleteLayerDirect(l) { fg.removeLayer(l); } };
  sb.MapLibreDraw.prototype._deleteLayerWithBookkeeping.call(fakeDraw, zone);
  const afterDelete = Array.from(design.deletedNodeIds).sort();

  if (cancel) ed.cancelActions();
  return {
    afterDelete,
    queued: Array.from(design.deletedNodeIds).sort(),
    labelInStorage: design.layerStorage.label_aux.has(label),
    otherInStorage: design.layerStorage.label_aux.has(other),
    zoneBack: fg.has(zone) || design.layerStorage.zone.has(zone),
  };
}

process.stdout.write(JSON.stringify({ cancelled: run(true), kept: run(false) }) + '\n');
