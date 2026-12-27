# coding=utf-8
"""Registry pieces of the device panel AI tools (kept out of tool_registry.py: size ratchet).

All three are domain-only inner tools (`configure.edit` kind=device, `configure.activate`
device, `control.device_action`), each behind human approval: a draft is saved only after
approval, activation is a second approval, an action is a physical-class approval.
"""
DEVICE_PANEL_TOOLS = frozenset({'save_device_panel_draft', 'activate_device_panel',
                                'operate_device_action'})

_S = {"type": "string"}
_O = {"type": "object"}


def _tool(name, description, props):
    return {"tool_name": name, "description": description,
            "input_schema": {"type": "object", "properties": props}}


DEVICE_PANEL_SCHEMAS = [
    _tool("save_device_panel_draft", "Save a device screen (params) as a draft.",
          {"device_id": _S, "params": _O, "panel_uid": _S}),
    _tool("activate_device_panel", "Make a draft screen live. Approval.",
          {"device_id": _S, "panel_uid": _S}),
    _tool("operate_device_action", "Preview, then run with confirm_token. Approval.",
          {"device_id": _S, "action": _S, "params": _O, "confirm_token": _S}),
]
