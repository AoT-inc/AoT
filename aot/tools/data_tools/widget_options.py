# coding=utf-8
"""위젯 옵션 — 종류별 스키마, 값 검사, 이름 풀이. 위젯 도구(system.py)가 쓴다."""
from aot.aot_flask.extensions import db


def all_or_nothing(handler):
    """성공이 아니면 세션에 적은 것을 되돌린다. 거절 전에 적은 이름이 세션에 남으면 다음
    커밋이 저장해, 새 펌프 이름을 단 위젯이 옛 펌프를 움직였다(2026-12-25)."""
    import functools

    @functools.wraps(handler)
    def run(*args, **kwargs):
        done = False
        try:
            out = handler(*args, **kwargs)
            done = isinstance(out, dict) and out.get('status') == 'success'
            return out
        finally:
            if not done:
                db.session.rollback()
    return run


class WidgetOptionsMixin:

    @classmethod
    def _widget_option_schema(cls, widget_info):
        """위젯 종류 하나의 옵션 스키마 — 사람이 읽을 수 있는 형태로.

        `name`/`phrase`/`options_select`/`default_value` 는 lazy_gettext
        객체를 담을 수 있어 그대로 JSON 으로 못 나간다 — `_jsonable` 을 지난다.
        """
        out = []
        for opt in (widget_info.get('custom_options') or []):
            if 'id' not in opt:
                continue
            entry = {
                'id': opt['id'],
                'type': opt.get('type'),
                'name': str(opt.get('name') or opt['id']),
            }
            if opt.get('phrase'):
                entry['phrase'] = str(opt['phrase'])
            if 'default_value' in opt:
                entry['default'] = cls._jsonable(
                    opt['default_value'])
            if opt.get('options_select'):
                entry['accepts'] = cls._jsonable(
                    opt['options_select'])
            out.append(entry)
        return out

    @classmethod
    def _coerce_widget_options(cls, widget_info, options, stored=None):
        """AI 가 준 옵션을 스키마에 맞춰 거른다 → (정제된 dict, 오류 목록).

        **스키마에 없는 id 는 조용히 무시하지 않고 오류로 돌려준다.** 무시하면
        오타 하나가 "설정했다고 했는데 화면이 안 바뀐다" 로 나타나고, 그때
        원인이 위젯인지 도구인지 알 방법이 없다.

        선택형 옵션은 이름을 폼이 저장하는 값으로 바꾸고(`option_names`), 못 찾으면
        오류다. 이름이 글자로 저장되면 위젯이 아무 장치도 못 움직인다(2026-12-25).
        """
        from aot.tools.data_tools.function import FunctionToolsMixin
        from aot.tools.option_names import HANDLED_TYPES, resolve_options
        schema = {opt['id']: opt for opt in (widget_info.get('custom_options') or [])
                  if 'id' in opt}
        clean, errors = {}, []
        options, unmatched = resolve_options(schema, options or {}, stored)
        for key, value in options.items():
            opt = schema.get(key)
            if key in unmatched:
                errors.append("option '%s' %s" % (key, unmatched[key]))
                continue
            if opt is None:
                errors.append("unknown option '%s' for this widget type" % key)
                continue
            kind = opt.get('type')
            try:
                if kind == 'integer':
                    clean[key] = int(value)
                elif kind == 'float':
                    clean[key] = float(value)
                elif kind == 'bool':
                    clean[key] = bool(value)
                else:
                    # select_* / text / 그 밖 — 위젯이 문자열이나 목록으로 받는다.
                    if kind in HANDLED_TYPES and value not in (None, '', []):
                        why = FunctionToolsMixin._option_value_problem(opt, value)
                        if why:
                            errors.append("option '%s' %s" % (key, why))
                            continue
                    clean[key] = value
            except (TypeError, ValueError):
                errors.append("option '%s' expects %s, got %r" % (key, kind, value))
        return clean, errors

    @classmethod
    def validate_widget_options(cls, widget_id=None, widget_type=None, options=None, **_extra):
        """create_widget·modify_widget 의 options 를 승인 앞에서 본다. 문제 없으면 None."""
        import json
        from aot.databases.models import Widget
        if not options:
            return None
        stored = {}
        if widget_id:
            row = Widget.query.filter(Widget.unique_id == widget_id).first()
            if row is None:
                return None
            widget_type = row.graph_type
            try:
                stored = json.loads(row.custom_options or '{}')
            except ValueError:
                pass
        info = cls._widget_catalog().get(widget_type)
        if not info:
            return None
        if not isinstance(options, dict):
            return {"error": "options must be an object of {option_id: value}. "
                             "Nothing was changed."}
        errors = cls._coerce_widget_options(info, options, stored)[1]
        if not errors:
            return None
        return {"error": "; ".join(errors) + ". Nothing was changed.",
                "valid_keys": sorted(o['id'] for o in info.get('custom_options') or []
                                     if o.get('id'))}
