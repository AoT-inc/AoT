# coding=utf-8
"""Live vehicle position endpoint: values, stale judgement, scope, ETag."""
import types
from unittest import mock

from flask import Flask

from aot.aot_flask import routes_geo_vehicle as routes
from aot.inputs.mavlink_vehicle import measurements_dict
from aot.utils.influx import bulk_key
from aot.utils.timekit import utc_now

NOW = 1_800_000_000.0


def _row(uid='v1', name='Drone', parent='d1', **kw):
    return types.SimpleNamespace(unique_id=uid, name=name, parent_device_id=parent,
                                 custom_options=kw.get('custom_options', ''))


def _bulk(uid, values, at=NOW - 1.0):
    out = {}
    for ch, v in values.items():
        m = measurements_dict[ch]
        out[bulk_key(m['unit'], uid, ch, m['measurement'])] = [at, v]
    return out


FLYING = {0: 35.8, 1: 127.0, 2: 12.5, 5: 90.0, 6: 71.0, 8: 1, 9: 4, 12: 2}


def _item(row, bulk, options=None, now=NOW):
    return routes._item(row, bulk, options or {}, now)


def test_item_values():
    item = _item(_row(), _bulk('v1', FLYING))
    assert item['lat'] == 35.8 and item['lon'] == 127.0
    assert item['heading_deg'] == 90.0 and item['battery_pct'] == 71.0
    assert item['armed'] is True and item['mode'] == 4
    assert item['stale'] is False
    assert item['ts'].endswith('+00:00')


def test_no_point_is_stale_and_null():
    item = _item(_row(), {})
    assert item['lat'] is None and item['stale'] is True and item['ts'] is None


def test_armed_vs_disarmed_limit():
    # 10 s old: stale while armed (limit max(3*1, 5) = 5), fine while disarmed (2*30).
    old = NOW - 10
    armed = dict(FLYING)
    idle = {**FLYING, 8: 0}
    assert _item(_row(), _bulk('v1', armed, at=old))['stale'] is True
    assert _item(_row(), _bulk('v1', idle, at=old))['stale'] is False
    assert _item(_row(), _bulk('v1', idle, at=NOW - 61))['stale'] is True


def test_limit_follows_device_options():
    assert routes.stale_limit_s({'mav_stale_s': 20}, True) == 20
    assert routes.stale_limit_s({'mav_store_s': 10}, True) == 30
    assert routes.stale_limit_s({'mav_idle_store_s': 60}, False) == 120
    assert routes.stale_limit_s({'mav_stale_s': 'x'}, True) == 5   # bad value -> default
    assert routes.stale_limit_s({}, False) == 60


def _client_call(rows, bulk, allowed=lambda uid: True, denied=None, headers=None):
    app = Flask(__name__)
    query = mock.Mock()
    query.filter_by.return_value.all.return_value = rows
    with app.test_request_context(headers=headers or {}), \
            mock.patch.object(routes, 'Input', mock.Mock(query=query)), \
            mock.patch.object(routes.scope, 'can_operate_device', allowed), \
            mock.patch.object(routes, 'query_last_values_bulk',
                              mock.Mock(return_value=bulk)) as q, \
            mock.patch.object(routes, '_require_edit', lambda *_: denied), \
            mock.patch.object(routes, 'utc_now',
                              lambda: __import__('datetime').datetime.fromtimestamp(
                                  NOW, tz=__import__('datetime').timezone.utc)):
        out = routes.api_plot_vehicles.__wrapped__('p1')
        resp = app.make_response(out)
        resp.direct_passthrough = False
        resp.get_data()
        return resp, q


def test_endpoint_lists_vehicle():
    resp, q = _client_call([_row()], _bulk('v1', FLYING))
    assert resp.status_code == 200
    items = resp.get_json()['items']
    assert [i['input_uuid'] for i in items] == ['v1']
    assert items[0]['stale'] is False
    assert q.call_count == 1           # one bulk query for all vehicles


def test_scope_omits_denied_vehicle():
    rows = [_row('v1'), _row('v2')]
    bulk = {**_bulk('v1', FLYING), **_bulk('v2', FLYING)}
    resp, q = _client_call(rows, bulk, allowed=lambda uid: uid in ('v2', 'd1'))
    assert [i['input_uuid'] for i in resp.get_json()['items']] == ['v2']
    # The denied vehicle is not even queried.
    assert all(spec[1] == 'v2' for spec in q.call_args[0][0])


def test_no_vehicles_skips_influx():
    resp, q = _client_call([], {})
    assert resp.get_json() == {'ok': True, 'items': []}
    q.assert_not_called()


def test_permission_denied_passes_through():
    denied = ({'ok': False}, 403)
    app = Flask(__name__)
    with app.test_request_context(), \
            mock.patch.object(routes, '_require_edit', lambda *_: denied):
        assert routes.api_plot_vehicles.__wrapped__('p1') is denied


def test_etag_gives_304_when_unchanged():
    bulk = _bulk('v1', FLYING)
    first, _ = _client_call([_row()], bulk)
    etag = first.headers['ETag']
    second, _ = _client_call([_row()], bulk, headers={'If-None-Match': etag})
    assert second.status_code == 304
    changed, _ = _client_call([_row()], _bulk('v1', {**FLYING, 0: 35.9}),
                              headers={'If-None-Match': etag})
    assert changed.status_code == 200


def test_widget_endpoint_same_list_and_scope():
    app = Flask(__name__)
    query = mock.Mock()
    query.filter_by.return_value.all.return_value = [_row('v1'), _row('v2')]
    bulk = {**_bulk('v1', FLYING), **_bulk('v2', FLYING)}
    with app.test_request_context('/api/geo/vehicles?map_uuid=m1'), \
            mock.patch.object(routes, 'Input', mock.Mock(query=query)), \
            mock.patch.object(routes.scope, 'can_operate_device', lambda uid: uid in ('v1', 'd1')), \
            mock.patch.object(routes, 'query_last_values_bulk', mock.Mock(return_value=bulk)):
        resp = app.make_response(routes.api_vehicles.__wrapped__())
        resp.direct_passthrough = False
        resp.get_data()
    assert [i['input_uuid'] for i in resp.get_json()['items']] == ['v1']


def test_widget_option_defaults_off():
    from aot.widgets.AoT_map import WIDGET_INFORMATION
    opt = next(o for o in WIDGET_INFORMATION['custom_options'] if o.get('id') == 'show_vehicles')
    assert opt['default_value'] is False


def _bulk_split(uid, pos_at, other_at, values=None):
    """Position channels written at pos_at, everything else at other_at."""
    values = values or FLYING
    out = {}
    for ch, v in values.items():
        out.update(_bulk(uid, {ch: v}, at=pos_at if ch in (0, 1) else other_at))
    return out


def test_gps_lost_but_linked_position_is_stale():
    # Armed/mode keep arriving (1 s old); lat/lon were last written 60 s ago.
    item = _item(_row(), _bulk_split('v1', NOW - 60, NOW - 1))
    assert item['linked'] is True
    assert item['stale'] is True
    assert item['lat'] == 35.8                 # last known, drawn faded
    assert item['ts'].endswith('+00:00')


def test_fresh_position_is_linked_and_live():
    item = _item(_row(), _bulk_split('v1', NOW - 1, NOW - 1))
    assert item['linked'] is True and item['stale'] is False


def test_link_lost_means_not_linked():
    item = _item(_row(), _bulk_split('v1', NOW - 100, NOW - 100))
    assert item['linked'] is False and item['stale'] is True


def test_no_ts_only_from_position_channels():
    bulk = {k: v for k, v in _bulk('v1', FLYING).items() if k[2] not in ('0', '1')}
    item = _item(_row(), bulk)
    assert item['ts'] is None and item['lat'] is None and item['linked'] is True


def test_invalid_positions_are_dropped():
    for lat, lon in ((0.0, 0.0), (float('nan'), 127.0), (float('inf'), 1.0),
                     (91.0, 10.0), (10.0, 181.0), (None, 127.0)):
        item = _item(_row(), _bulk('v1', {**FLYING, 0: lat, 1: lon}))
        assert item['lat'] is None and item['lon'] is None, (lat, lon)
        assert item['stale'] is True
    assert routes.valid_position(0.0, 127.0)    # one zero is a real place


def test_parent_device_scope_also_checked():
    rows = [_row('v1', parent='d1'), _row('v2', parent='d2'), _row('v3', parent=None)]
    bulk = {k: v for u in ('v1', 'v2', 'v3') for k, v in _bulk(u, FLYING).items()}
    resp, _ = _client_call(rows, bulk, allowed=lambda uid: uid != 'd2')   # tab sits on parent d2
    assert [i['input_uuid'] for i in resp.get_json()['items']] == ['v1', 'v3']
