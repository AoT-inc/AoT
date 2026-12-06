# coding=utf-8
"""Channel-option name follows into the measurement name (duplicated Input).

Field report (aot-lite-014): a duplicated MQTT JSON input was renamed in
"Channel Options -> CH 0 -> Name"; the channel row saved, but every other
screen kept showing the measurement name copied from the source ("온도"),
so the rename looked undone.
"""
import json
import os
from unittest import mock

import pytest
from flask import Flask, request

import aot
from aot.aot_flask.extensions import db
from aot.aot_flask.forms.forms_input import InputMod
from aot.aot_flask.utils import utils_input
from aot.databases.models import DeviceMeasurements, Input, InputChannel

TEMPLATES = os.path.join(os.path.dirname(aot.__file__), 'aot_flask', 'templates')
DEVICE = 'MQTT_PAHO_JSON'


@pytest.fixture
def app():
    app = Flask(__name__, template_folder=TEMPLATES)
    app.config.update(SQLALCHEMY_DATABASE_URI='sqlite://', WTF_CSRF_ENABLED=False,
                      SECRET_KEY='t', TESTING=True)
    db.init_app(app)
    from flask_babel import Babel
    Babel(app)
    with app.app_context():
        db.create_all()
        yield app
        db.session.remove()
        db.drop_all()


def _source():
    Input(unique_id='src', name='온습도', device=DEVICE, is_activated=False,
          custom_options='{"mqtt_hostname": "localhost", "mqtt_port": 1883, '
                         '"mqtt_channel": "ew"}').save()
    for ch, (nm, meas, unit, js) in enumerate([('온도', 'temperature', 'C', 'temp1f'),
                                                ('습도', 'humidity', 'percent', 'humidity1')]):
        DeviceMeasurements(device_id='src', channel=ch, name=nm,
                           measurement=meas, unit=unit).save()
        InputChannel(input_id='src', channel=ch, name=nm,
                     custom_options=json.dumps({'name': nm, 'json_name': js})).save()


def _duplicate():
    form = mock.Mock()
    form.input_id.data = 'src'
    with mock.patch('aot.aot_flask.access.scope.can_operate_device', return_value=True):
        _msgs, new_id = utils_input.input_duplicate(form)
    return new_id


def _save(app, uid, chan_names=None, meas_names=None):
    """Post the options form the way the modal serializes it (unchanged values
    for every box unless overridden)."""
    meas = DeviceMeasurements.query.filter_by(device_id=uid).order_by(
        DeviceMeasurements.channel).all()
    data = {'input_id': uid, 'name': 'copy', 'num_channels': str(len(meas)),
            'period': '30', 'start_offset': '0'}
    for m in meas:
        data['measurement_id_select_%s' % m.unique_id] = m.unique_id
        data['measurement_meas_name_%s' % m.unique_id] = (meas_names or {}).get(m.channel, m.name)
        data['measurement_meas_unit_%s' % m.unique_id] = '%s,%s' % (m.measurement, m.unit)
    for ch in InputChannel.query.filter_by(input_id=uid).all():
        co = json.loads(ch.custom_options)
        data['%s_%d_name' % (uid, ch.channel)] = (chan_names or {}).get(ch.channel, co.get('name', ''))
        data['%s_%d_json_name' % (uid, ch.channel)] = co.get('json_name', '')
    with mock.patch('aot.aot_flask.access.scope.can_operate_device', return_value=True):
        with app.test_request_context(method='POST', data=data):
            msgs, _ = utils_input.input_mod(InputMod(), request.form)
    db.session.remove()
    assert not msgs['error'], msgs


def _names(uid, ch):
    m = DeviceMeasurements.query.filter_by(device_id=uid, channel=ch).first()
    c = InputChannel.query.filter_by(input_id=uid, channel=ch).first()
    return m.name, c.name


def test_channel_rename_on_duplicate_carries_to_measurement(app):
    _source()
    uid = _duplicate()
    _save(app, uid, chan_names={0: '토양수분'})
    assert _names(uid, 0) == ('토양수분', '토양수분')
    # other channel untouched
    assert _names(uid, 1) == ('습도', '습도')
    # the source keeps its own names
    assert _names('src', 0) == ('온도', '온도')


def test_explicit_measurement_name_wins(app):
    _source()
    uid = _duplicate()
    _save(app, uid, chan_names={0: '토양수분'}, meas_names={0: '수분 센서'})
    assert _names(uid, 0) == ('수분 센서', '토양수분')


def test_deliberately_different_measurement_name_is_kept(app):
    _source()
    uid = _duplicate()
    _save(app, uid, meas_names={0: '내 이름'})
    _save(app, uid, chan_names={0: '토양수분'})
    assert _names(uid, 0) == ('내 이름', '토양수분')


def test_empty_measurement_name_is_filled(app):
    _source()
    DeviceMeasurements.query.filter_by(device_id='src', channel=0).first().name = ''
    db.session.commit()
    # measurement_mod_form stores '' for an empty box
    _save(app, 'src', chan_names={0: '토양수분'}, meas_names={0: ''})
    assert _names('src', 0) == ('토양수분', '토양수분')


def test_clearing_channel_name_leaves_measurement(app):
    _source()
    _save(app, 'src', chan_names={0: ''})
    assert _names('src', 0)[0] == '온도'


def test_input_without_one_to_one_channels_is_untouched(app):
    _source()
    with mock.patch.object(utils_input, 'DeviceMeasurements', wraps=DeviceMeasurements) as dm:
        utils_input.sync_channel_name_to_measurement({}, 'src', 0, '온도', 'X')
        dm.query.filter.assert_not_called()
    assert _names('src', 0)[0] == '온도'
