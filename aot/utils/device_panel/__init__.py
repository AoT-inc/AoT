# coding=utf-8
"""Device panels (장치 화면): declarative control screens for sub-devices.

Three layers, none of which runs AI at run time:

1. `capabilities.py` -- what a device can show and be told (code, or the child's manifest).
2. `validate.py` + the `DevicePanel` table -- a panel spec that may only *reference* (1).
3. `state.py` / `actions.py` -- the values the spec binds, and the fixed table that runs actions.

Design: `.local/plans/2026-12-21_device-panel_design.md`.
"""
