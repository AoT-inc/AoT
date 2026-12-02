# -*- coding: utf-8 -*-
"""MCP 도구 목록의 '모양' 고정 — 목록이 조용히 바뀌어 커넥터가 사라지는 일을 막는다 (2026-11-10).

사건: claude.ai 맥 음성에서 농장 커넥터가 아예 안 보였다(11-05 이후). 서버는 정상 응답했고 11-09 저녁
도구 목록을 고쳐 다시 수집시킨 뒤에야 보였다(21:24 재수집 → 21:33 첫 도구 호출). 어느 항목이 결정적이었는지는
끝내 가리지 못했다. 그래서 목록의 모양(도구·인자 이름, 타입, enum, 필수)이 바뀌면 이 시험이 멈춘다.
설명 문장은 고정하지 않는다(자주 바뀌고 고정비 시험이 따로 있다).

이 시험이 깨졌다면:
1. 바꾼 것이 의도한 것인지 본다(`git diff aot/tests/mcp_list_shape.json`).
2. 개발 서버에 반영한 뒤 claude.ai 커넥터를 끊고 다시 연결해 목록을 새로 수집시킨다.
3. 맥 음성 모드에서 커넥터가 보이고 도구가 불리는지 확인한다(아이폰만 보고 끝내지 않는다).
4. 확인한 뒤 `AOT_UPDATE_MCP_SHAPE=1 pytest aot/tests/test_mcp_list_shape_snapshot.py` 로 스냅샷을 갱신해 같은 PR 에 싣는다.
마지막 확인된 정상 상태: main c59e6f5b6 (#644) 이후 (맥 음성 성공 2026-11-09 21:33 KST).
"""
import json
import os
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
_SNAP = os.path.join(_HERE, 'mcp_list_shape.json')


def _shape():
    from aot.tools.domain.surface import entries
    from aot.tools.domain.registry_data import OPS
    out = {}
    for t in entries(OPS, lambda name: True, set()):
        sch = t['inputSchema']
        props = {}
        for k, v in sorted(sch.get('properties', {}).items()):
            props[k] = {'type': v.get('type'), 'enum': v.get('enum')}
        out[t['name']] = {'required': sorted(sch.get('required', [])), 'props': props}
    return out


class McpListShapeTest(unittest.TestCase):
    def test_shape_matches_snapshot(self):
        cur = _shape()
        if os.environ.get('AOT_UPDATE_MCP_SHAPE') == '1':
            with open(_SNAP, 'w', encoding='utf-8') as f:
                json.dump(cur, f, ensure_ascii=False, indent=1, sort_keys=True)
                f.write('\n')
        with open(_SNAP, encoding='utf-8') as f:
            snap = json.load(f)
        if cur != snap:
            names = sorted(set(cur) | set(snap))
            diff = []
            for n in names:
                a, b = snap.get(n), cur.get(n)
                if a == b:
                    continue
                pa = (a or {}).get('props', {})
                pb = (b or {}).get('props', {})
                for k in sorted(set(pa) | set(pb)):
                    if pa.get(k) != pb.get(k):
                        diff.append('%s.%s: %s -> %s' % (n, k, pa.get(k), pb.get(k)))
                if (a or {}).get('required') != (b or {}).get('required'):
                    diff.append('%s.required changed' % n)
            self.fail("MCP 도구 목록의 모양이 바뀌었다 — 이 파일 머리말의 절차(재연결·맥 음성 확인 뒤 스냅샷 갱신)를 따른다.\n"
                      + "\n".join(diff[:20]))

    def test_every_tool_is_object_schema_with_op_or_target(self):
        for name, t in _shape().items():
            self.assertTrue(t['props'], name)
            self.assertTrue('op' in t['props'] or 'target' in t['props'], name)


if __name__ == '__main__':
    unittest.main()
