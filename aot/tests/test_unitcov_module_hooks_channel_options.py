# coding=utf-8
"""`aot/utils/module_hooks.py` — 채널별 사용자 옵션 폼 → 저장 JSON(`custom_channel_options_return_json`).

입력·출력 채널 설정을 저장할 때마다 이 함수를 지난다. 형 검사·기본값·이미 저장된 값 보존 규칙이 틀리면 저장 한 번에
채널 설정이 지워지거나 잘못된 값이 들어간다. 폼은 werkzeug `MultiDict` 로 흉내 낸다.
"""
import json
from types import SimpleNamespace

import pytest
from werkzeug.datastructures import MultiDict

from aot.utils import module_hooks as MH

DEV = 'input-1'
CH = 0


def _constraint_positive(mod, value):
    if value <= 0:
        return False, ['Must be positive'], mod
    return True, [], mod


OPTIONS = {
    'my_input': {
        'input_name': 'My Input',
        'custom_channel_options': [
            {'id': 'scale', 'type': 'float', 'name': 'Scale', 'default_value': 1.0,
             'constraints_pass': _constraint_positive},
            {'id': 'offset', 'type': 'float', 'name': 'Offset', 'default_value': 0.0},
            {'id': 'count', 'type': 'integer', 'name': 'Count', 'default_value': 3},
            {'id': 'opt_count', 'type': 'integer', 'name': 'Optional', 'required': False},
            {'id': 'mode', 'type': 'select', 'name': 'Mode', 'default_value': '2',
             'cast_value': 'integer'},
            {'id': 'label', 'type': 'text', 'name': 'Label', 'default_value': 'x'},
            {'id': 'chans', 'type': 'select_multi_measurement', 'name': 'Chans'},
            {'id': 'enabled', 'type': 'bool', 'name': 'Enabled', 'default_value': True},
            {'name': 'no id — ignored', 'type': 'text'},
        ],
    },
}


def _run(form=None, use_defaults=False, custom_options=None, mod_dev=None, device='my_input'):
    err = []
    if form is not None and not isinstance(form, MultiDict):
        form = MultiDict([('{}_{}_{}'.format(DEV, CH, k), v) for k, v in form])
    if mod_dev is not None:
        device = None
    err, js = MH.custom_channel_options_return_json(
        err, OPTIONS, form, DEV, CH, mod_dev=mod_dev, device=device,
        use_defaults=use_defaults, custom_options=custom_options)
    return err, json.loads(js)


class TestNormalise:
    @pytest.mark.parametrize('value,expected', [(None, ''), ('  None ', ''), ('NULL', ''), ('', ''),
                                                (' a ', 'a'), ('false', 'false'), (0, 0)])
    def test_nullish_value(self, value, expected):
        assert MH.normalize_nullish_value(value) == expected

    def test_option_value_recurses_and_drops_empties(self):
        assert MH.normalize_option_value(['a', ' none', '', None, ' b ']) == ['a', 'b']
        assert MH.normalize_option_value({' k ': ' null ', 'j': ['x', '']}) == {'k': None, 'j': ['x']}
        assert MH.normalize_option_value('none', empty_value='E') == 'E'
        assert MH.normalize_option_value(['a', '', ['b', '']], empty_value=[]) == ['a', ['b']]


class TestDefaultsAndPresave:
    def test_new_channel_gets_module_defaults_with_cast(self):
        err, out = _run(form=None, use_defaults=True)
        assert err == []
        assert out == {'scale': 1.0, 'offset': 0.0, 'count': 3, 'mode': 2, 'label': 'x',
                       'chans': '', 'enabled': True, 'opt_count': None}

    def test_without_defaults_missing_options_are_none(self):
        _err, out = _run(form=None)
        assert out['scale'] is None and out['chans'] == '' and out['enabled'] is None

    def test_presaved_values_survive_a_form_without_their_fields(self):
        saved = {'scale': 2.5, 'label': 'kept', 'extra': 'unrelated'}
        _err, out = _run(form=[('offset', '1.5')], custom_options=saved)
        assert out['scale'] == 2.5 and out['label'] == 'kept' and out['extra'] == 'unrelated'
        assert out['offset'] == 1.5
        assert saved == {'scale': 2.5, 'label': 'kept', 'extra': 'unrelated'}   # 원본 불변


class TestFormParsing:
    def test_valid_values_are_typed(self):
        form = [('scale', '2'), ('offset', '-0.5'), ('count', '7'), ('opt_count', '9'),
                ('mode', '3'), ('label', '  north  '), ('enabled', 'y')]
        err, out = _run(form=form)
        assert err == []
        assert out['scale'] == 2.0 and out['offset'] == -0.5
        assert out['count'] == 7 and out['opt_count'] == 9
        assert out['mode'] == 3 and isinstance(out['mode'], int)
        assert out['label'] == 'north'
        assert out['enabled'] is True

    def test_select_float_and_text_values(self):
        _err, out = _run(form=[('mode', '2.5')])
        assert out['mode'] == 2.5
        _err, out = _run(form=[('mode', 'auto')])
        assert out['mode'] == 'auto'

    def test_float_that_is_not_a_number_is_an_error_and_keeps_presave(self):
        err, out = _run(form=[('offset', 'abc')], custom_options={'offset': 4.0})
        assert len(err) == 1 and "Offset must represent a float" in err[0]
        assert out['offset'] == 4.0

    def test_empty_float_falls_back_to_default(self):
        err, out = _run(form=[('offset', '')])
        assert err == [] and out['offset'] == 0.0

    def test_constraint_failure_reports_and_does_not_store(self):
        err, out = _run(form=[('scale', '-1')])
        assert err == ['Error: Scale: Must be positive']
        assert out['scale'] is None

    def test_integer_errors(self):
        err, out = _run(form=[('count', '1.5'), ('opt_count', 'x')])
        assert len(err) == 1 and 'Count must represent an integer' in err[0]
        assert out['opt_count'] is None

    def test_unchecked_checkbox_is_false_even_with_presave(self):
        _err, out = _run(form=[('label', 'a')], custom_options={'enabled': True})
        assert out['enabled'] is False

    def test_unchecked_checkbox_keeps_default_when_using_defaults(self):
        _err, out = _run(form=[('label', 'a')], use_defaults=True)
        assert out['enabled'] is True

    def test_multi_select_uses_every_submitted_value(self):
        key = '{}_{}_chans'.format(DEV, CH)
        form = MultiDict([(key, 'a,0'), (key, 'b,1')])
        _err, out = _run(form=form)
        assert out['chans'] == ['a,0', 'b,1']

    def test_multi_select_with_only_blank_items_is_an_empty_list(self):
        key = '{}_{}_chans'.format(DEV, CH)
        _err, out = _run(form=MultiDict([(key, ''), (key, 'none')]))
        assert out['chans'] == []

    @pytest.mark.parametrize('blank', ['', 'none'])
    def test_multi_select_drops_blank_items(self, blank):
        key = '{}_{}_chans'.format(DEV, CH)
        form = MultiDict([(key, 'a,0'), (key, blank), (key, 'b,1')])
        _err, out = _run(form=form)
        assert out['chans'] == ['a,0', 'b,1']

    def test_fields_for_another_channel_are_ignored(self):
        form = MultiDict([('{}_{}_scale'.format(DEV, CH + 1), '9')])
        _err, out = _run(form=form)
        assert out['scale'] is None


class TestDeviceResolution:
    @pytest.mark.parametrize('attr', ['device', 'graph_type', 'output_type'])
    def test_device_name_from_row(self, attr):
        _err, out = _run(form=None, use_defaults=True,
                         mod_dev=SimpleNamespace(**{attr: 'my_input'}))
        assert out['count'] == 3

    def test_unknown_row_or_module_returns_empty(self):
        assert _run(mod_dev=SimpleNamespace(x=1))[1] == {}
        assert _run(device='missing')[1] == {}

    def test_module_without_channel_options_keeps_presave(self):
        err, js = MH.custom_channel_options_return_json(
            [], {'bare': {}}, None, DEV, CH, device='bare', custom_options={'a': 1})
        assert json.loads(js) == {'a': 1}


class TestFlashQueue:
    def test_queue_then_drain_once(self):
        msgs = {}
        MH.queue_flash(msgs, 'error', 'one')
        MH.queue_flash(msgs, 'info', 'two')
        assert MH.drain_flash(msgs) == [('error', 'one'), ('info', 'two')]
        assert MH.drain_flash(msgs) == []
