# coding=utf-8
"""Messages for the person who pressed Approve in the in-app chat.

These reach a browser `alert()`, so the chat-approval route rewrites them in
words (no permission codes, no UUIDs) on the way out. The machine text stays
where it is made — `_approval_denial`, tool results and history rows are read by
logs, tests, the AI that made the call and external MCP clients — and the
permission code is kept in a separate `required_permission` field.
"""
import logging

logger = logging.getLogger(__name__)


def _t(msgid, **kw):
    try:
        from flask_babel import gettext
        return gettext(msgid, **kw)
    except Exception:  # outside a request/app context
        return msgid % kw if kw else msgid


def sign_in_again():
    return _t('Sign in again to approve this action.')


def no_permission():
    return _t('You do not have permission to run this action.')


def check_failed():
    return _t('The permission check failed, so this action was not run.')


def _device_of(action):
    """The output an approved action points at (device_id/output_id), or None."""
    if not isinstance(action, dict):
        return None
    p = action.get('params') if isinstance(action.get('params'), dict) else {}
    args = p.get('arguments') if isinstance(p.get('arguments'), dict) else {}
    for src in (args, p, action):
        for key in ('device_id', 'output_id'):
            if isinstance(src.get(key), str) and src.get(key):
                return src[key]
    return None


def human_failure_message(result, action):
    """A translated message for a failed approval, or None to keep the original.

    Only the multi-channel refusal is rewritten: the tool's text ("…; pass
    channel=<number> to choose one") tells the AI how to call it again.
    """
    try:
        if not isinstance(result, dict) or result.get('status') == 'success':
            return None
        inner = result.get('result') if isinstance(result.get('result'), dict) else {}
        code = result.get('reason_code') or inner.get('reason_code')
        text = str(result.get('message') or inner.get('error') or '')
        if code != 'ambiguous' and 'pass channel=' not in text:
            return None
        from aot.aot_flask.access import scope
        from aot.databases.models import Output, OutputChannel
        dev = _device_of(action)
        if dev:
            dev = scope.resolve_device_token(dev)
        out = Output.query.filter_by(unique_id=dev).first() if dev else None
        if out is None:
            return None
        rows = (OutputChannel.query.filter_by(output_id=out.unique_id)
                .order_by(OutputChannel.channel).all())
        listed = ', '.join(
            'CH{}{}'.format(r.channel, ' {}'.format(r.name) if r.name else '')
            for r in rows)
        return _t('%(name)s has %(count)d channels (%(channels)s). '
                  'Ask again and name the channel to use. Nothing was sent.',
                  name=out.name, count=len(rows), channels=listed)
    except Exception:
        logger.exception('[chat-approval] could not build the approver message')
        return None


_DENIAL_PREFIX = 'Insufficient permission: '


def denial_for_approver(response):
    """Translate an approval refusal (`error_code == 'permission_denied'`).

    `_approval_denial` keeps its machine text ('Insufficient permission:
    edit_plots' — logs, tests and AI-facing results read the code from it).
    The browser gets words; the code moves to `required_permission`.
    """
    if not isinstance(response, dict) or response.get('error_code') != 'permission_denied':
        return False
    text = str(response.get('message') or '')
    if text.startswith(_DENIAL_PREFIX):
        response['required_permission'] = text[len(_DENIAL_PREFIX):].strip()
        response['message'] = no_permission()
    elif text == 'approval requires a signed-in user':
        response['message'] = sign_in_again()
    elif text == 'permission check failed':
        response['message'] = check_failed()
    else:
        return False   # group scope refusal — already a translated sentence
    return True


def _rewrite(response, action):
    if denial_for_approver(response):
        return
    msg = human_failure_message(response, action)
    if msg:
        response['message'] = msg


def for_approver(response, history_id, action_index):
    """Rewrite failure messages in a chat-approval response for the browser.

    `action_index` is an int, an action uuid, or 'all' (batch). The history row
    and tool results are left as they are.
    """
    try:
        import json
        from aot.databases.models import AIHistory
        h = AIHistory.query.filter_by(unique_id=history_id).first()
        actions = json.loads(h.actions_json or '[]') if h else []
        if not isinstance(actions, list):
            return response

        def _action(idx):
            if isinstance(idx, int) or (isinstance(idx, str) and idx.isdigit()):
                i = int(idx)
                return actions[i] if 0 <= i < len(actions) else None
            return next((a for a in actions if isinstance(a, dict)
                         and a.get('_action_uuid') == idx), None)

        if str(action_index).lower() == 'all':
            for i, r in enumerate(response.get('results') or []):
                _rewrite(r, _action(i))
        else:
            _rewrite(response, _action(action_index))
    except Exception:
        logger.exception('[chat-approval] could not rewrite the approval response')
    return response
