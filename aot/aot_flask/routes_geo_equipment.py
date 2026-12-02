# coding=utf-8
"""Equipment product library API — a submodule of routes_geo.

Imported at the bottom of routes_geo.py and registered on the shared blueprint
(same pattern as routes_geo_journal). No UI page here; a later session builds it.

Permissions: read = any logged-in user; write = ``edit_settings`` (the same
permission the geo design shape writes use).

Placement contract (no GeoShape schema change): a placed feature stores
``properties.product_id`` (product unique_id) and ``properties.heading_deg``.
"""
import json
import logging

from flask import jsonify, request
from flask_babel import gettext
from flask_login import current_user, login_required

from aot.aot_flask.geo import equipment_product_io as io
from aot.aot_flask.routes_geo import blueprint  # noqa: E402
from aot.aot_flask.utils import utils_general

logger = logging.getLogger(__name__)


def _denied():
    return jsonify({'ok': False, 'error': gettext('Insufficient permission')}), 403


def _can_write():
    return utils_general.user_has_permission('edit_settings', silent=True)


def _reply(result, err, ok_status=200):
    if err:
        status = 404 if 'not found' in err.lower() else 400
        return jsonify({'ok': False, 'error': err}), status
    return jsonify({'ok': True, 'result': result}), ok_status


_seeded = False


def _ensure_seeded():
    """Seed built-in packs once per process (idempotent by unique_id)."""
    global _seeded
    if _seeded:
        return
    try:
        res = io.seed_builtin()
    except Exception as e:
        logger.warning("equipment seed failed: %s", e)
        return
    # 한 파일이라도 못 읽었으면 다음 요청에서 다시 시도한다(실패를 영구히 굳히지 않는다).
    if res.get('errors'):
        logger.warning("equipment seed had errors: %s", res['errors'])
        return
    _seeded = True


def _owner():
    return getattr(current_user, 'id', None)


@blueprint.route('/api/geo/equipment/kinds', methods=['GET'])
@login_required
def equipment_kinds():
    """Kinds that can hold products, with their rating keys."""
    try:
        from aot.functions.utils import equipment_kinds
        kinds = [{'kind': p.kind, 'domain': p.domain, 'group': p.group,
                  'dims_m': list(p.dims_m), 'builder': p.builder_key, 'ratings': [
                      {'key': r.key, 'unit': r.unit, 'label': r.label} for r in p.ratings]}
                 for p in equipment_kinds.KINDS]
    except Exception:
        kinds = []
    return jsonify({'ok': True, 'result': kinds})


@blueprint.route('/api/geo/equipment/products', methods=['GET'])
@login_required
def equipment_products_list():
    _ensure_seeded()
    res, err = io.list_products(kind=request.args.get('kind') or None,
                                source=request.args.get('source') or None,
                                q=request.args.get('q') or None)
    return _reply(res, err)


@blueprint.route('/api/geo/equipment/products', methods=['POST'])
@login_required
def equipment_products_create():
    if not _can_write():
        return _denied()
    res, err = io.create_product(request.get_json(silent=True) or {}, _owner())
    return _reply(res, err, 201)


@blueprint.route('/api/geo/equipment/products/<string:uid>', methods=['GET'])
@login_required
def equipment_product_get(uid):
    _ensure_seeded()
    return _reply(*io.get_product(uid))


@blueprint.route('/api/geo/equipment/products/<string:uid>', methods=['PUT', 'PATCH'])
@login_required
def equipment_product_update(uid):
    if not _can_write():
        return _denied()
    return _reply(*io.update_product(uid, request.get_json(silent=True) or {}))


@blueprint.route('/api/geo/equipment/products/<string:uid>', methods=['DELETE'])
@login_required
def equipment_product_delete(uid):
    if not _can_write():
        return _denied()
    return _reply(*io.delete_product(uid))


@blueprint.route('/api/geo/equipment/products/<string:uid>/duplicate', methods=['POST'])
@login_required
def equipment_product_duplicate(uid):
    if not _can_write():
        return _denied()
    res, err = io.duplicate_product(uid, _owner())
    return _reply(res, err, 201)


@blueprint.route('/api/geo/equipment/products/<string:uid>/photos', methods=['POST'])
@login_required
def equipment_product_photo_add(uid):
    if not _can_write():
        return _denied()
    return _reply(*io.add_photo(uid, request.files.get('photo')), 201)


@blueprint.route('/api/geo/equipment/products/<string:uid>/photos/<string:filename>',
                 methods=['DELETE'])
@login_required
def equipment_product_photo_remove(uid, filename):
    if not _can_write():
        return _denied()
    return _reply(*io.remove_photo(uid, filename))


@blueprint.route('/api/geo/equipment/packs/export', methods=['GET'])
@login_required
def equipment_pack_export():
    _ensure_seeded()
    pack = io.export_pack(kind=request.args.get('kind') or None,
                          source=request.args.get('source') or None)
    return jsonify(pack)


@blueprint.route('/api/geo/equipment/packs/import', methods=['POST'])
@login_required
def equipment_pack_import():
    if not _can_write():
        return _denied()
    pack = request.get_json(silent=True)
    if pack is None and request.files.get('pack'):
        try:
            raw = request.files['pack'].read(5 * 1024 * 1024 + 1)
            if len(raw) > 5 * 1024 * 1024:
                return jsonify({'ok': False, 'error': 'Pack exceeds 5 MB'}), 400
            pack = json.loads(raw.decode('utf-8'))
        except (ValueError, UnicodeDecodeError):
            return jsonify({'ok': False, 'error': 'Invalid JSON'}), 400
    return _reply(*io.import_pack(pack, _owner()))
