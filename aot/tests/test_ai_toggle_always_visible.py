# coding=utf-8
"""'AI 판단에 포함' 스위치는 내장 AI 가 꺼져 있어도 보여야 한다.

외부 AI(MCP) 도구도 is_ai_enabled 를 따르므로(device_resolver.ai_excluded),
스위치를 `ai_operational` 뒤에 숨기면 켤 방법이 사라진다.
"""
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1] / "aot_flask" / "templates"
PAGES = ["pages/data_options/input_options.html", "pages/output_options.html"]


@pytest.mark.parametrize("page", PAGES)
def test_toggle_not_gated_by_ai_operational(page):
    src = (ROOT / page).read_text(encoding="utf-8")
    depth_gated = 0
    found = False
    for line in src.splitlines():
        if re.search(r"{%-?\s*if\s+ai_operational", line):
            depth_gated += 1
        elif depth_gated and re.search(r"{%-?\s*endif", line):
            depth_gated -= 1
        if "ai-device-toggle-single" in line:
            found = True
            assert depth_gated == 0, f"{page}: toggle is inside ai_operational gate"
    assert found


def test_handler_loaded_regardless_of_ai_state():
    layout = (ROOT / "layout.html").read_text(encoding="utf-8")
    lines = layout.splitlines()
    inc = next(i for i, l in enumerate(lines) if "modals/ai_context_modal.html" in l)
    depth = 0
    for l in lines[:inc]:
        if re.search(r"{%-?\s*if\s+ai_operational", l):
            depth += 1
        elif depth and re.search(r"{%-?\s*endif", l):
            depth -= 1
    assert depth == 0
