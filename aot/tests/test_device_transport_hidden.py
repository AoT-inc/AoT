# coding=utf-8
"""P9: a blueprint-declared transport Input is hidden from lists/pickers; legacy rows unchanged."""
from types import SimpleNamespace as NS
from unittest.mock import patch

from aot.functions.custom_functions import device_mavlink_vehicle as dev_mod
from aot.utils import device_blueprint as bp

CTRL = {'device_mavlink_vehicle': dev_mod.FUNCTION_INFORMATION}


def _row(device, parent):
    return NS(device=device, parent_device_id=parent, unique_id='u-' + device + str(parent))


def test_mavlink_blueprint_flags_transport():
    spec = dev_mod.FUNCTION_INFORMATION['device_blueprint']['inputs'][0]
    assert spec['transport'] is True
    assert bp.transport_driver_names(CTRL) == {'MAVLINK_VEHICLE'}


def test_child_hidden_standalone_and_other_kept():
    child = _row('MAVLINK_VEHICLE', 'dev1')
    standalone = _row('MAVLINK_VEHICLE', None)      # not owned by a device: still listed
    other = _row('BME280', 'dev1')
    with patch.object(bp, 'transport_driver_names', return_value={'MAVLINK_VEHICLE'}):
        out = bp.exclude_transport_inputs([child, standalone, other])
    assert out == [standalone, other]


def test_legacy_without_flag_behaves_as_before():
    legacy = {'x': {'device_blueprint': {'inputs': [{'device': 'MAVLINK_VEHICLE'}]}}}
    assert bp.transport_driver_names(legacy) == set()
    child = _row('MAVLINK_VEHICLE', 'dev1')
    with patch.object(bp, 'transport_driver_names', return_value=set()):
        assert bp.exclude_transport_inputs([child]) == [child]


def test_is_transport_input_none_and_dispatch_query_untouched():
    assert bp.is_transport_input(None) is False
    # The panel resolves the child by a direct query, not through the filter.
    import inspect
    from aot.utils.device_panel import capabilities as caps
    src = inspect.getsource(caps.mavlink_child)
    assert 'exclude_transport_inputs' not in src and 'parent_device_id' in src


def test_input_list_page_hides_transport_child(tmp_path):
    """The main /input list page hands the template no transport Input."""
    from unittest import mock
    from flask import Blueprint, Flask
    import flask_login
    from flask_babel import Babel
    from aot.aot_flask.extensions import db, csrf
    import aot.databases.models  # noqa: F401
    from aot.databases.models import DisplayOrder, Input
    from aot.aot_flask import routes_input

    app = Flask(__name__)
    app.config.update(SQLALCHEMY_DATABASE_URI='sqlite:///' + str(tmp_path / 't.db'),
                      SQLALCHEMY_TRACK_MODIFICATIONS=False, SECRET_KEY='s',
                      WTF_CSRF_ENABLED=False, TESTING=True, LOGIN_DISABLED=True)
    db.init_app(app)
    csrf.init_app(app)
    Babel(app)
    app.register_blueprint(routes_input.blueprint)
    general = Blueprint('routes_general', __name__)
    app.register_blueprint(general)
    flask_login.LoginManager().init_app(app)
    with app.app_context():
        db.create_all()
        for uid, driver, parent in (('child', 'MAVLINK_VEHICLE', 'dev1'),
                                    ('plain', 'BME280', None)):
            row = Input()
            row.unique_id, row.name, row.device = uid, uid, driver
            row.parent_device_id = parent
            row.tab_id = None
            db.session.add(row)
        db.session.add(DisplayOrder())
        db.session.commit()

    captured = {}

    def fake_render(template, **ctx):
        captured.update(ctx)
        return 'ok'

    with app.app_context(), \
            mock.patch.object(routes_input, 'render_template', fake_render), \
            mock.patch.object(routes_input.TabService, 'visible_tabs_for_page', return_value=[]), \
            mock.patch.object(routes_input.TabService, 'default_visible_tab', return_value=None), \
            mock.patch.object(bp, 'transport_driver_names', return_value={'MAVLINK_VEHICLE'}):
        resp = app.test_client().get('/input')
    assert resp.status_code == 200, resp.data[:300]
    ids = [r.unique_id for r in captured['input_dev']]
    assert 'child' not in ids and 'plain' in ids
