// Harness for moving/deleting placed equipment parts on geo/design.
// Loads the real aot-geo-equipment-part.js and aot-geo-panel.js into a vm with small stubs
// (marker = MapLibre-like DOM marker with on/fire/getLngLat) and prints one JSON line.
// Usage: node geo_equip_part_move_delete.js <aot-geo-equipment-part.js> <aot-geo-panel.js>
'use strict';
const fs = require('fs');
const vm = require('vm');

function fakeEl() {
    const cls = new Set();
    return {
        classList: { toggle: (c, on) => { if (on) cls.add(c); else cls.delete(c); }, contains: c => cls.has(c) },
        style: {}, children: [], appendChild() {}, addEventListener() {}, querySelector: () => null,
        setProperty() {},
    };
}

function fakeMl(lng, lat) {
    const h = {};
    let pos = { lng, lat }, draggable = false;
    return {
        on(n, fn) { (h[n] = h[n] || []).push(fn); return this; },
        fire(n) { (h[n] || []).forEach(fn => fn()); },
        handlers: h,
        getLngLat: () => ({ lng: pos.lng, lat: pos.lat }),
        setLngLat(c) { pos = { lng: c[0], lat: c[1] }; return this; },
        moveTo(lng2, lat2) { pos = { lng: lng2, lat: lat2 }; },
        setDraggable(on) { draggable = !!on; return this; },
        isDraggable: () => draggable,
        getElement() { return this._el || (this._el = fakeEl()); },
    };
}

function fakeLayer(nid, lng, lat) {
    const ml = fakeMl(lng, lat);
    const layer = {
        _isEquipmentPart: true,
        _mlDomMarker: ml,
        _latlng: { lat, lng },
        feature: { type: 'Feature', geometry: { type: 'Point', coordinates: [lng, lat] },
            properties: { aot_type: 'equipment', sub_type: 'pump', node_id: nid, name: 'P' } },
        setDraggable(on) { ml.setDraggable(on); return this; },
        setLatLng(ll) {
            this._latlng = { lat: ll.lat, lng: ll.lng };
            this.feature.geometry.coordinates = [ll.lng, ll.lat];
            ml.setLngLat([ll.lng, ll.lat]);
            return this;
        },
    };
    return layer;
}

const events = [];
const refreshes = { n: 0 };
const layerA = fakeLayer('a1', 127.0, 35.0);
const layerB = fakeLayer('b1', 127.1, 35.1);
const group = { eachLayer(fn) { [layerA, layerB].forEach(fn); } };
const design = {
    dirtyNodeIds: new Set(), activeLayer: null, activeMode: 'equipment',
    layerStorage: { equipment: group },
    _setActiveLayer(l) { this.activeLayer = l; },
    _resetActiveLayer() { this.activeLayer = null; this.resetCalls = (this.resetCalls || 0) + 1; },
    geometry: { rebuildConnections() {} }, updateDesignInfo() {},
    ui: { showToast(msg) { design.toast = msg; } },
};
const deleted = [];
const editorCalls = [];
const dm = {
    _editState: { selectedLayer: null },
    editSelectLayerDirect(l) { this._editState.selectedLayer = l; },
    _renderEditVertices() { this.rendered = (this.rendered || 0) + 1; },
    _deleteLayerWithBookkeeping(l) { deleted.push(l.feature.properties.node_id); },
    deleteLayerDirect(l) { deleted.push('direct:' + l.feature.properties.node_id); },
};
const editor = { featureGroup: group, drawManager: dm, toggleEdit(on) { editorCalls.push(['toggleEdit', on]); } };

// jQuery modal stub: records show/hide and lets 'hidden.bs.modal' fire on hide.
function jq(el) {
    return {
        hasClass: c => c === 'show' && !!el._shown,
        one(ev, fn) { (el._once = el._once || {})[ev] = fn; },
        modal(cmd) {
            if (cmd === 'show') el._shown = true;
            if (cmd === 'hide') {
                el._shown = false;
                const fn = el._once && el._once['hidden.bs.modal'];
                if (fn) { el._once['hidden.bs.modal'] = null; fn(); }
            }
        },
    };
}

const confirms = [];
const window_ = {
    AoTMapEditor: editor,
    AoTEquipMapLayer: { refresh() { refreshes.n += 1; }, setSelected() {}, track() {}, untrack() {} },
    AOT_EQUIPMENT_PARTS: { ratings: { pump: [{ key: 'rated_lpm', label: 'Rated flow', unit: 'L/min', step: 1 }] } },
    dispatchEvent(e) { events.push(e.type); return true; },
    jQuery: jq,
    // run the confirm callback right away (OK pressed) but remember the drawer state at ask time
    aotConfirm(msg, ok) { confirms.push({ msg, drawerOpen: !!drawer._shown }); ok(); },
    requestAnimationFrame: fn => fn(),
};
window_.geoDesign = design;
class CustomEvent_ { constructor(type, init) { this.type = type; this.detail = init && init.detail; } }
const drawer = {};
const document_ = { getElementById: () => null, createElement: () => fakeEl(), head: { appendChild() {} } };
const sandbox = Object.assign(window_, { window: window_, document: document_, _: s => s, console, setTimeout, clearTimeout, CustomEvent: CustomEvent_ });
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(process.argv[2], 'utf8'), sandbox);
vm.runInContext(fs.readFileSync(process.argv[3], 'utf8') + '\nthis.__Panel = AoTGeoPanel;', sandbox);
const api = sandbox.AoTEquipmentPart;
api.labelOf = () => 'Pump';
api.isPart = () => true;   // no catalog in the stub
const out = {};

// 1) Edit mode: every part becomes draggable; leaving edit mode turns it off.
api.setAllMovable(true);
out.movableOn = [layerA, layerB].every(l => l._mlDomMarker.isDraggable());
out.movableClass = layerA._mlDomMarker.getElement().classList.contains('is-movable');

// 2) Dragging moves the stored geometry, selects the part, marks it dirty and announces the edit.
const ml = layerA._mlDomMarker;
ml.fire('dragstart');
out.selectedOnDrag = design.activeLayer === layerA && dm._editState.selectedLayer === layerA;
ml.moveTo(127.5, 35.5); ml.fire('drag');
out.duringDrag = layerA.feature.geometry.coordinates;
out.vertexFollows = dm.rendered > 0;
ml.moveTo(127.6, 35.6); ml.fire('dragend');
out.afterDrag = layerA.feature.geometry.coordinates;
out.dirty = design.dirtyNodeIds.has('a1');
out.editedEvent = events.includes('aot:editor:edited');
out.refreshed3d = refreshes.n > 0;

// 3) Cancel restores the first position (even after two drags) and clears the dirty mark.
ml.fire('dragstart'); ml.moveTo(128, 36); ml.fire('dragend');
api.revertMoves();
out.afterRevert = layerA.feature.geometry.coordinates;
out.markerAfterRevert = [ml.getLngLat().lng, ml.getLngLat().lat];
out.dirtyAfterRevert = design.dirtyNodeIds.has('a1');

// 4) Save keeps the new position: a later cancel has nothing to undo.
ml.fire('dragstart'); ml.moveTo(129, 37); ml.fire('dragend');
api.commitMoves();
api.revertMoves();
out.afterCommit = layerA.feature.geometry.coordinates;

// 5) Handlers are bound once per marker even if edit mode is toggled repeatedly.
api.setAllMovable(false); api.setAllMovable(true); api.setAllMovable(false);
out.dragHandlers = (ml.handlers.drag || []).length;
out.movableOff = !layerA._mlDomMarker.isDraggable();

// 6) Settings drawer: the part shows Move and Delete buttons.
const panel = Object.create(sandbox.__Panel.prototype);
panel.drawer = drawer;
panel.closeSettings = function () { jq(drawer).modal('hide'); };
panel.geoDesign = design;
design.activeLayer = layerB;
const tpl = { innerHTML: '' };
panel.selectedFeature = layerB.feature; panel.currentMode = 'equipment';
panel._partDeviceHtml = () => '';
panel._row = (label, control) => `<row>${label}${control}</row>`;
panel._btnRow = inner => inner;
panel._group = t => t; panel._numberRow = () => '';
let html = '';
const container = { insertBefore(w) { html = w.innerHTML; } };
sandbox.document.createElement = () => ({ set innerHTML(v) { this._h = v; }, get innerHTML() { return this._h; }, querySelector: () => null });
panel._appendPartRatings(container);
out.hasMoveBtn = html.includes('id="part-move"');
out.hasDeleteBtn = html.includes('id="part-delete"');

// 7) Move on map: closes the drawer and turns on the edit tool.
drawer._shown = true;
panel._movePart();
out.moveClosedDrawer = !drawer._shown;
out.moveEnabledEdit = editorCalls.some(c => c[0] === 'toggleEdit' && c[1] === true);
out.moveToast = !!design.toast;

// 8) Delete: the confirm is asked only after the drawer has closed, then deletes through the delete tool path.
design.activeLayer = layerB;
drawer._shown = true;
panel._deletePart();
out.confirmAsked = confirms.length === 1;
out.confirmAfterDrawerClosed = confirms.length === 1 && confirms[0].drawerOpen === false;
out.deleted = deleted.slice();
out.resetSelection = design.resetCalls === 1;

console.log(JSON.stringify(out));
