# coding=utf-8
"""Structured Conditional rule (B plan, 2026-11-28).

AI sends a rule, never Python: the server checks it, makes condition/action rows
and generates the statement from a fixed template. The generated statement is
run here against a fake controller to check the behaviour (on-change firing,
band hysteresis, hold on missing value, retry after a refractory block).
"""
import json
import textwrap

import pytest

from aot.config import ProdConfig


@pytest.fixture
def app(tmp_path):
    from aot.aot_flask.app import create_app
    from aot.aot_flask.extensions import db

    class _Config(ProdConfig):
        SQLALCHEMY_DATABASE_URI = f"sqlite:///{tmp_path / 'rule.db'}"
        TESTING = True

    application = create_app(config=_Config)
    with application.app_context():
        db.create_all()
    yield application
    with application.app_context():
        db.session.remove()


@pytest.fixture(autouse=True)
def _no_daemon(monkeypatch):
    import aot.aot_client as aot_client

    class _Rec:
        def __getattr__(self, name):
            return lambda *a, **kw: (0, 'ok')
    monkeypatch.setattr(aot_client, 'DaemonControl', lambda *a, **kw: _Rec())


def _F():
    from aot.tools.data_tools.function import FunctionToolsMixin
    return FunctionToolsMixin


def _make():
    """A temperature measurement and an on/off output."""
    from aot.aot_flask.extensions import db
    from aot.databases import set_uuid
    from aot.databases.models import DeviceMeasurements, Output
    from aot.databases.models.output import OutputChannel
    sid, smid = set_uuid(), set_uuid()
    db.session.add(DeviceMeasurements(unique_id=smid, device_id=sid, channel=0,
                                      measurement='temperature', unit='C'))
    oid, ocid = set_uuid(), set_uuid()
    db.session.add(Output(unique_id=oid, name='fan', output_type='virtual_on_off_single'))
    db.session.add(OutputChannel(unique_id=ocid, output_id=oid, channel=0, name=''))
    db.session.commit()
    return '%s,%s' % (sid, smid), '%s,%s' % (oid, ocid)


def _rule(meas, out, **over):
    r = {
        'match': 'all',
        'conditions': [
            {'type': 'measurement', 'measurement': meas, 'op': '>', 'value': 28,
             'max_age': 600, 'band': 1},
            {'type': 'sun_state', 'is': 'day'},
        ],
        'then': [{'type': 'output_on_off', 'options': {'output': out, 'state': 'on'}}],
        'else': [{'type': 'output_on_off', 'options': {'output': out, 'state': 'off'}}],
        'period': 60, 'refractory': 300,
    }
    r.update(over)
    return r


class _FakeRun:
    """Stands in for AbstractConditional when running the generated statement."""

    def __init__(self, values, statement, gate_open=True):
        self.values = values
        self.variables = {}
        self.fired = []
        self.gate_open = gate_open
        self.action_fired = False

        class _L:
            def __init__(self): self.warnings = []
            def warning(self, m): self.warnings.append(m)
        self.logger = _L()
        src = 'def _run(self):\n' + textwrap.indent(statement, '    ')
        ns = {}
        exec(compile(src, 'rule', 'exec'), ns)              # noqa: S102 - test of generated code
        self._fn = ns['_run']

    def condition(self, cid):
        return self.values.get(cid)

    def run_action(self, aid):
        if self.gate_open:
            self.action_fired = True
            self.fired.append(aid)

    def cycle(self):
        self.action_fired = False
        self._fn(self)


def _created(app, rule):
    from aot.databases.models.function import Actions, Conditional, ConditionalConditions
    out = _F().create_function_tool(function_type='conditional_conditional',
                                    name='환기 규칙', params={'rule': rule})
    assert out.get('status') == 'created', out
    cond = Conditional.query.filter_by(unique_id=out['function_id']).first()
    conds = ConditionalConditions.query.filter_by(conditional_id=cond.unique_id).order_by(
        ConditionalConditions.id).all()
    acts = Actions.query.filter_by(function_id=cond.unique_id).order_by(Actions.id).all()
    return out, cond, conds, acts


def test_규칙으로_조건과_동작을_만들고_꺼진_채로_둔다(app):
    from aot.tools.data_tools.conditional_rule import RULE_KEY, is_structured
    with app.test_request_context():
        meas, out = _make()
        res, cond, conds, acts = _created(app, _rule(meas, out))
        assert not cond.is_activated
        assert res['rule'] == {'conditions': 2, 'then_actions': 1, 'else_actions': 1}
        assert [c.condition_type for c in conds] == ['measurement', 'sun_state']
        assert conds[0].measurement == meas and conds[0].max_age == 600
        assert [a.action_type for a in acts] == ['output_on_off', 'output_on_off']
        assert json.loads(acts[0].custom_options)['state'] == 'on'
        assert json.loads(acts[1].custom_options)['output'] == out
        assert cond.period == 60 and cond.refractory_period == 300
        assert cond.conditional_initialize == '' and 'AOT-RULE v1' in cond.conditional_statement
        assert RULE_KEY in json.loads(cond.custom_options)
        assert is_structured(cond)
        assert res['preview_now']['would_run'] in ('then', 'else', 'hold')
        # 사람이 코드를 고치면 더는 규칙이 아니다
        cond.conditional_statement += '\nself.logger.info("x")\n'
        assert not is_structured(cond)


def test_생성된_코드는_바뀔_때만_한_번_실행하고_띠를_지킨다(app):
    with app.test_request_context():
        meas, out = _make()
        _, cond, conds, acts = _created(app, _rule(meas, out))
        c_t, c_sun = conds[0].unique_id, conds[1].unique_id
        on_id, off_id = acts[0].unique_id, acts[1].unique_id
        run = _FakeRun({c_t: 29.0, c_sun: True}, cond.conditional_statement)
        run.cycle()
        assert run.fired == [on_id]
        run.cycle()                                   # still true → nothing new
        assert run.fired == [on_id]
        run.values[c_t] = 27.5                        # inside band (28-1) → stays true
        run.cycle()
        assert run.fired == [on_id]
        run.values[c_t] = 26.9                        # below band → else
        run.cycle()
        assert run.fired == [on_id, off_id]
        run.values[c_t] = 28.5                        # was false: needs > 28 → true
        run.cycle()
        assert run.fired == [on_id, off_id, on_id]


def test_값이_없으면_아무것도_하지_않는다(app):
    with app.test_request_context():
        meas, out = _make()
        _, cond, conds, _a = _created(app, _rule(meas, out))
        run = _FakeRun({conds[0].unique_id: None, conds[1].unique_id: True},
                       cond.conditional_statement)
        run.cycle()
        assert run.fired == [] and run.logger.warnings


def test_불응기에_막히면_다음_주기에_다시_시도한다(app):
    with app.test_request_context():
        meas, out = _make()
        _, cond, conds, acts = _created(app, _rule(meas, out))
        run = _FakeRun({conds[0].unique_id: 30.0, conds[1].unique_id: True},
                       cond.conditional_statement, gate_open=False)
        run.cycle()
        assert run.fired == [] and run.variables.get('_branch') is None
        run.gate_open = True
        run.cycle()
        assert run.fired == [acts[0].unique_id]


def test_every_period_는_참인_동안_매번_실행(app):
    with app.test_request_context():
        meas, out = _make()
        _, cond, conds, acts = _created(app, _rule(meas, out, fire='every_period'))
        run = _FakeRun({conds[0].unique_id: 30.0, conds[1].unique_id: True},
                       cond.conditional_statement)
        run.cycle()
        run.cycle()
        assert run.fired == [acts[0].unique_id] * 2


def test_any_는_하나만_참이어도_then(app):
    with app.test_request_context():
        meas, out = _make()
        _, cond, conds, acts = _created(app, _rule(meas, out, match='any'))
        run = _FakeRun({conds[0].unique_id: 10.0, conds[1].unique_id: True},
                       cond.conditional_statement)
        run.cycle()
        assert run.fired == [acts[0].unique_id]


@pytest.mark.parametrize('change,needle', [
    ({'then': [{'type': 'command_bash', 'options': {'cmd': 'rm -rf /'}}]}, 'then[0].type'),
    ({'refractory': 0, 'conditions': [{'type': 'measurement', 'op': '>', 'value': 1,
                                       'max_age': 60, 'measurement': None}]}, 'refractory'),
    ({'period': 0}, 'period'),
    ({'conditions': []}, 'conditions'),
    ({'code': 'import os'}, 'unknown key'),
    ({'then': [{'type': 'output_on_off', 'options': {'output': 'x,y', 'state': 'on'}}]}, 'then[0].options.output'),
    ({'then': [{'type': 'output_on_off', 'options': {'output': None, 'state': 'maybe'}}]}, 'state'),
])
def test_틀린_규칙은_아무것도_만들지_않는다(app, change, needle):
    from aot.databases.models.function import Actions, Conditional, ConditionalConditions
    with app.test_request_context():
        meas, out = _make()
        rule = _rule(meas, out, **change)
        if 'then' in change and change['then'][0]['options'].get('output') is None \
                and change['then'][0]['type'] == 'output_on_off':
            rule['then'][0]['options']['output'] = out
        res = _F().create_function_tool(function_type='conditional_conditional',
                                        name='x', params={'rule': rule})
        assert 'error' in res and 'Nothing was created' in res['error'], res
        assert any(needle in e for e in res['rule_errors']), res['rule_errors']
        assert Conditional.query.count() == 0
        assert ConditionalConditions.query.count() == 0 and Actions.query.count() == 0


def test_측정값_나이는_필수(app):
    with app.test_request_context():
        meas, out = _make()
        rule = _rule(meas, out)
        del rule['conditions'][0]['max_age']
        res = _F().create_function_tool(function_type='conditional_conditional',
                                        name='x', params={'rule': rule})
        assert any('max_age' in e for e in res['rule_errors'])


def test_띠가_모두_있으면_불응기_0_허용(app):
    with app.test_request_context():
        meas, out = _make()
        rule = _rule(meas, out, refractory=0)
        res = _F().create_function_tool(function_type='conditional_conditional',
                                        name='x', params={'rule': rule})
        assert res.get('status') == 'created', res


def test_rule_과_다른_키를_섞으면_거절(app):
    with app.test_request_context():
        meas, out = _make()
        res = _F().create_function_tool(function_type='conditional_conditional', name='x',
                                        params={'rule': _rule(meas, out), 'threshold': 1})
        assert 'only' in res['error']


def test_승인_전에_틀린_규칙을_거절한다(app):
    from aot.tools.tool_execution import _pre_gate_validation
    with app.test_request_context():
        meas, out = _make()
        bad = _rule(meas, out, then=[{'type': 'system_shutdown', 'options': {}}])
        body = _pre_gate_validation('create_function', {
            'function_type': 'conditional_conditional', 'name': 'x', 'params': {'rule': bad}})
        assert body and body['reason_code'] == 'invalid_arguments', body
        ok = _pre_gate_validation('create_function', {
            'function_type': 'conditional_conditional', 'name': 'x',
            'params': {'rule': _rule(meas, out)}})
        assert ok is None


def test_종류_옵션_조회가_규칙_형식을_싣는다(app):
    from aot.tools.data_tools.definition import DefinitionToolsMixin as D
    with app.test_request_context():
        view = D.get_device_type_options(kind='function', device_type='conditional_conditional')
        assert 'rule' in view['rule_format']['params']


def test_다른_켜진_제어가_같은_출력을_쓰면_알린다(app):
    from aot.aot_flask.extensions import db
    from aot.databases.models import CustomController
    with app.test_request_context():
        meas, out = _make()
        db.session.add(CustomController(name='기존 Bang-Bang', device='bang_bang',
                                        is_activated=True,
                                        custom_options=json.dumps({'output': out + ',m'})))
        db.session.commit()
        res = _F().create_function_tool(function_type='conditional_conditional',
                                        name='x', params={'rule': _rule(meas, out)})
        assert res['output_conflicts'][0]['also_controlled_by'] == ['기존 Bang-Bang'], res
        assert res['output_conflicts'][0]['outputs'] == ['fan']


def test_규칙_없는_예전_생성은_그대로(app):
    from aot.databases.models.function import Conditional
    with app.test_request_context():
        res = _F().create_function_tool(function_type='conditional_conditional', name='빈 조건')
        assert res.get('status') == 'created' and 'rule' not in res
        cond = Conditional.query.filter_by(unique_id=res['function_id']).first()
        assert 'self.condition("asdf1234")' in cond.conditional_statement


def test_생성된_코드가_실제_Conditional_파일_틀에서_컴파일된다(app, tmp_path, monkeypatch):
    import aot.utils.conditional as uc
    from aot.databases.models.function import Actions, ConditionalConditions
    monkeypatch.setattr(uc, 'PATH_PYTHON_CODE_USER', str(tmp_path))
    monkeypatch.setattr(uc, 'set_user_grp', lambda *a, **kw: None)
    with app.test_request_context():
        meas, out = _make()
        _, cond, _c, _a = _created(app, _rule(meas, out))
        err, _lines, _st, _out = uc.save_conditional_code(
            [], cond.conditional_import, cond.conditional_initialize,
            cond.conditional_statement, cond.conditional_status, cond.unique_id,
            ConditionalConditions.query.all(), Actions.query.all(), test=False)
        assert not err, err
        path = tmp_path / ('conditional_%s.py' % cond.unique_id)
        compile(path.read_text(), str(path), 'exec')


def test_규칙_코드를_데몬이_도는_파일에도_쓴다(app):
    """function_add 가 만들 때 예제 코드 파일을 먼저 쓰고, 데몬은 파일이 없을 때만
    새로 만든다 — 다시 쓰지 않으면 예제 코드가 돈다(26-11-28 맥미니 실측)."""
    from aot.tools.data_tools.conditional_rule import write_code_file
    seen = {}

    def _save(errors, imp, init, stmt, status, uid, conds, acts, timeout=30, test=False):
        seen.update(stmt=stmt, uid=uid, n=len(conds))
        return [], '', None, None
    with app.test_request_context():
        meas, out = _make()
        _, cond, _c, _a = _created(app, _rule(meas, out))
        write_code_file(cond, save=_save)
        assert seen['uid'] == cond.unique_id and 'AOT-RULE v1' in seen['stmt'] and seen['n'] == 2

        def _bad(*a, **kw):
            return ['pylint failed'], '', None, None
        with pytest.raises(RuntimeError):
            write_code_file(cond, save=_bad)


def test_응답의_이름_바꾸기가_규칙_형식과_이유를_건드리지_않는다():
    from aot.tools.domain import dispatch
    body = {'rule_format': {'then': 'create_note'}, 'rule_errors': ['must be one of: create_note'],
            'note': 'x'}
    dispatch._domain_hints(body)
    assert body['rule_format'] == {'then': 'create_note'}
    assert body['rule_errors'] == ['must be one of: create_note']
