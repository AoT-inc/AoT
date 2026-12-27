# coding=utf-8
"""An approval sent through a connection whose API key does not take chat approval
(`user_api_key.approval_channel`; the rule itself is `mcp_safety_gate.approval_needs_web`)."""
import logging

from aot.tools import mcp_safety_gate as gate

logger = logging.getLogger(__name__)


def refusal(role, confirmation_id):
    """Refusal body when this connection may not approve the request, else None.

    The request stays pending. One that is already decided or does not exist passes through:
    `gate.approve` says so and runs nothing. A failed lookup is refused."""
    tool = None
    try:
        from aot.databases.models import MCPConfirmation
        row = MCPConfirmation.query.filter_by(unique_id=confirmation_id).first()
        if row is None or row.status != 'pending':
            return None
        tool = row.tool_name
    except Exception:                                       # noqa: BLE001
        logger.exception("[AoTMCP] approval request lookup failed")
    if not gate.approval_needs_web(role, tool):
        return None
    return {"status": "refused", "reason_code": "approval_channel",
            "message": "Nothing was run; the request is still waiting. " + gate.WEB_APPROVAL_NOTE}


def batch_refusal(results):
    """Body for a batch in which every item was refused here, else None. Nothing ran: say so on
    top, not only per item (the caller would read "executed")."""
    if not all(r.get("reason_code") == "approval_channel" for r in results):
        return None
    return {"status": "refused", "reason_code": "approval_channel",
            "message": results[0]["message"], "count": len(results), "succeeded": 0,
            "results": [{k: r[k] for k in ("confirmation_id", "status")} for r in results]}
