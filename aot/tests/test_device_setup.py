# coding=utf-8
"""Device setup floor (`aot/utils/device_setup.py`) and its AI wiring.

- keyword search over the real catalog (model, Korean words, outputs)
- `find.device_types` with query adds readiness
- create with missing packages: ungated -> needs_dependencies, gated -> install starts,
  install running -> installing; never creates the row in those cases
- the approval line for create_* names the package install
"""
import pytest
from flask import Flask

from aot.tools.data_tools.definition import DefinitionToolsMixin as D
from aot.utils import device_setup


# ---------- search (real catalog) ----------

def _types(hits):
    return [h['type'] for h in hits]


def test_search_model_number_finds_it_first():
    hits = device_setup.search('input', 'SHT31')
    assert 'SHT31' in _types(hits)[:3], hits


def test_search_korean_words_use_aliases():
    hits = device_setup.search('input', '온도 습도', limit=50)
    assert hits
    assert 'SHT31' in _types(hits)


def test_search_every_word_must_match():
    assert device_setup.search('input', 'SHT31 zzzz-no-such-word') == []


def test_search_output_relay():
    hits = device_setup.search('output', '릴레이', limit=50)
    assert hits
    assert any('relay' in (h['type'] + h['name']).lower() for h in hits)


def test_search_empty_query():
    assert device_setup.search('input', '  ') == []


def test_search_limit():
    assert len(device_setup.search('input', 'temperature', limit=3)) == 3


def test_search_bad_kind():
    with pytest.raises(ValueError):
        device_setup.search('function', 'x')


# ---------- interface check ----------

def test_interface_check(monkeypatch):
    monkeypatch.setattr(device_setup.glob, 'glob',
                        lambda p: ['/dev/i2c-1'] if p == '/dev/i2c-*' else [])
    assert device_setup.interface_check('I2C') == {
        'interface': 'I2C', 'ok': True, 'found': ['/dev/i2c-1']}
    assert device_setup.interface_check('SPI')['ok'] is False
    assert device_setup.interface_check('IP')['ok'] is None
    assert device_setup.interface_check('')['ok'] is None


# ---------- find.device_types with query ----------

def test_list_device_types_query_adds_readiness(monkeypatch):
    monkeypatch.setattr(device_setup, 'search', lambda kind, q, types=None: [
        {'type': 'A', 'name': 'A sensor', 'manufacturer': 'M', 'interfaces': ['I2C'], 'score': 10},
        {'type': 'B', 'name': 'B sensor', 'manufacturer': '', 'interfaces': ['UART'], 'score': 6}])
    monkeypatch.setattr(device_setup, 'dependency_status', lambda m, sections=None: (
        {'ready': True, 'missing': [], 'installing': False} if m == 'A'
        else {'ready': False, 'missing': ['pkg-b'], 'installing': False}))
    import aot.aot_flask.utils.utils_general as ug
    monkeypatch.setattr(ug, 'dependency_sections', lambda: [])
    monkeypatch.setattr(D, '_input_types', classmethod(lambda cls: {}))
    out = D.list_device_types(kind='input', query='whatever')
    assert out == {'kind': 'input', 'types': [
        {'type': 'A', 'name': 'A sensor', 'interfaces': ['I2C'], 'manufacturer': 'M', 'ready': True},
        {'type': 'B', 'name': 'B sensor', 'interfaces': ['UART'], 'ready': False,
         'missing': ['pkg-b']}]}


def test_list_device_types_search_failure_falls_back(monkeypatch):
    def boom(kind, q, types=None):
        raise RuntimeError('x')
    monkeypatch.setattr(device_setup, 'search', boom)
    monkeypatch.setattr(D, '_input_types', classmethod(
        lambda cls: {'FOO_X': {'input_name': 'Foo', 'interfaces': ['I2C']}}))
    out = D.list_device_types(kind='input', query='foo')
    assert [t['type'] for t in out['types']] == ['FOO_X']


# ---------- create with missing packages ----------

@pytest.fixture
def app_ctx():
    app = Flask('t')
    app.config['TESTING'] = True
    app.config['AOT_DEPENDENCY_CHECK_IN_TESTS'] = True
    with app.app_context():
        yield app


@pytest.fixture
def fake_types(monkeypatch):
    monkeypatch.setattr(D, '_input_types', classmethod(
        lambda cls: {'NEEDS': {'input_name': 'Needs', 'interfaces': ['I2C']}}))
    monkeypatch.setattr(D, '_output_types', classmethod(
        lambda cls: {'NEEDS_O': {'output_name': 'Needs O', 'interfaces': ['GPIO']}}))
    import aot.aot_flask.utils.utils_input as ui
    import aot.aot_flask.utils.utils_output as uo

    def no_add(*a, **k):
        raise AssertionError('must not create while packages are missing')
    monkeypatch.setattr(ui, 'input_add', no_add)
    monkeypatch.setattr(uo, 'output_add', no_add)


def _missing(monkeypatch, installing=False):
    monkeypatch.setattr(device_setup, 'dependency_status', lambda m, sections=None: {
        'ready': False, 'missing': ['adafruit-x'], 'installing': installing})


def test_create_ungated_reports_needs(app_ctx, fake_types, monkeypatch):
    _missing(monkeypatch)
    monkeypatch.setattr(device_setup, 'start_install',
                        lambda m: pytest.fail('ungated call must not install'))
    out = D.create_input(input_type='NEEDS', name='n')
    assert out['status'] == 'needs_dependencies'
    assert out['dependencies'] == ['adafruit-x']


def test_create_gated_starts_install(app_ctx, fake_types, monkeypatch):
    _missing(monkeypatch)
    started = []
    monkeypatch.setattr(device_setup, 'start_install',
                        lambda m: started.append(m) or {'started': True, 'dependencies': ['adafruit-x']})
    from aot.tools.mcp_safety_gate import approval_granted
    with approval_granted():
        out = D.create_output(output_type='NEEDS_O', name='n')
    assert started == ['NEEDS_O']
    assert out['status'] == 'installing'
    assert out['output_type'] == 'NEEDS_O'
    assert 'output_create' in out['next']['call']


def test_create_while_installing(app_ctx, fake_types, monkeypatch):
    _missing(monkeypatch, installing=True)
    monkeypatch.setattr(device_setup, 'start_install',
                        lambda m: pytest.fail('second install must not start'))
    from aot.tools.mcp_safety_gate import approval_granted
    with approval_granted():
        out = D.create_input(input_type='NEEDS')
    assert out['status'] == 'installing'


def test_testing_mode_skips_check(fake_types, monkeypatch):
    app = Flask('t')
    app.config['TESTING'] = True
    monkeypatch.setattr(device_setup, 'dependency_status',
                        lambda m, sections=None: pytest.fail('checked under TESTING'))
    with app.app_context():
        assert D._dependency_block('input', 'NEEDS') is None


# ---------- approval read-back ----------

def test_readback_names_the_install(monkeypatch):
    """create_input always waits for a human; the line they approve must say a
    package install and a restart come with it."""
    from aot.tools import mcp_safety_gate as gate
    monkeypatch.setattr(device_setup, 'dependency_status', lambda m, sections=None: (
        {'ready': False, 'missing': ['smbus2==0.4.1'], 'installing': False} if m == 'CHIRP'
        else {'ready': True, 'missing': [], 'installing': False}))
    line = gate.read_back_text('create_input', {'input_type': 'CHIRP', 'name': '토양'})
    assert line == "입력 추가: '토양' (CHIRP) — 먼저 라이브러리 설치(smbus2==0.4.1), 끝나면 데몬·웹 재시작"
    assert gate.read_back_text('create_output', {'output_type': 'X'}) == '출력 추가: X'


def test_readback_when_check_fails(monkeypatch):
    from aot.tools import mcp_safety_gate as gate

    def boom(m, sections=None):
        raise RuntimeError('x')
    monkeypatch.setattr(device_setup, 'dependency_status', boom)
    assert '설치가 함께 시작될 수 있음' in gate.read_back_text('create_input', {'input_type': 'X'})


def test_create_tools_need_approval():
    """The install-on-create path relies on create_* never being approval-free."""
    from aot.tools.mcp_safety_gate import config_only_tools
    assert not ({'create_input', 'create_output'} & config_only_tools())


def test_needs_install_closes_on_error(monkeypatch):
    def boom(m, sections=None):
        raise RuntimeError('x')
    monkeypatch.setattr(device_setup, 'dependency_status', boom)
    assert device_setup.needs_install('X') is True
