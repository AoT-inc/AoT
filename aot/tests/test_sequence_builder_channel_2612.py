# coding=utf-8
"""create_sequence_function must not guess a channel (cross-check 2026-12-20).

It used to put the FIRST OutputChannel row into each step, so a sequence over an
8-relay board drove CH0 whichever relay was meant, and the approver of
activate_function saw only the output name. The tool takes no channel, so an
output with several channels is refused before anything is created; a
single-channel output is filled in as before.
"""
import json

import pytest

from aot.config import ProdConfig


@pytest.fixture
def app(tmp_path):
    from aot.aot_flask.app import create_app
    from aot.aot_flask.extensions import db

    class _Config(ProdConfig):
        SQLALCHEMY_DATABASE_URI = f"sqlite:///{tmp_path / 'seq_channel.db'}"
        TESTING = True

    application = create_app(config=_Config)
    with application.app_context():
        db.create_all()
    yield application
    with application.app_context():
        db.session.remove()


def _output(name, n_channels):
    from aot.aot_flask.extensions import db
    from aot.databases import set_uuid
    from aot.databases.models import Output, OutputChannel

    oid = set_uuid()
    out = Output(unique_id=oid)
    out.name = name
    db.session.add(out)
    for ch in range(n_channels):
        db.session.add(OutputChannel(unique_id=set_uuid(), output_id=oid,
                                     channel=ch, name=f"Valve {ch}"))
    db.session.commit()
    return oid


def test_multi_channel_output_is_refused_and_nothing_is_created(app):
    from aot.databases.models.function import Actions, Trigger
    from aot.tools.aot_data_tool_service import AoTDataToolService

    with app.test_request_context():
        single = _output("pump", 1)
        board = _output("relay board", 8)
        before = Trigger.query.count()

        res = AoTDataToolService.create_sequence_function(
            name='seq', device_ids=[single, board], state='on', step_duration=30)

        assert res.get('reason_code') == 'ambiguous', res
        assert "'relay board' has 8 channels" in res['error']
        assert "CH3 'Valve 3'" in res['error']
        assert board not in res['error']          # no UUID in the text
        assert Trigger.query.count() == before    # no half-built sequence
        assert Actions.query.count() == 0


def test_single_channel_output_is_filled_in_as_before(app):
    from aot.databases.models import OutputChannel
    from aot.databases.models.function import Actions
    from aot.tools.aot_data_tool_service import AoTDataToolService

    with app.test_request_context():
        oid = _output("pump", 1)
        res = AoTDataToolService.create_sequence_function(
            name='seq', device_ids=[oid], state='on', step_duration=30)
        assert not res.get('error'), res
        act = Actions.query.filter_by(function_id=res['function_id']).one()
        chid = OutputChannel.query.filter_by(output_id=oid).one().unique_id
        assert json.loads(act.custom_options)['output'] == f"{oid},{chid}"
