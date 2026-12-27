"""API/AI 로 나가는 시각 41곳은 `+00:00` 이 붙은 UTC ISO 로 낸다.

naive UTC 를 `.isoformat()` 으로 그대로 내면 오프셋이 없어 사람·AI 가 현지 시각으로
읽는다. 읽는 쪽(AoTTz.parse, parse_utc, ai_manage/ai_library 정규식)을 모두 확인한
41곳만 `iso_utc` 로 바꿨다(.local/reports/timekit-s-rows-consumers-20261220.md).
warm_storage_service 의 두 INSERT 는 자기 SQLite 에서 `fromisoformat` 으로 다시 읽어
naive 값과 섞어 계산하므로 bare 로 남긴다.
"""
import re
import unittest
from datetime import datetime
from pathlib import Path

import pytz

from aot.utils.timekit import iso_utc

ROOT = Path(__file__).resolve().parents[2]

# file -> field names that must go through iso_utc
FIELDS = {
    'aot/ai/context/ext/nongsaro_client.py': ['fetched_at'],
    'aot/ai/context/ext/smartfarm_client.py': ['fetched_at'],
    'aot/ai/services/ai_facility_learning_service.py': ['last_feedback_at'],
    'aot/ai/services/ai_memory_manager.py': ['created_at', 'last_used_at'],
    'aot/ai/services/ai_onboarding_service.py': [
        'onboarding_started_at', 'contract_acknowledged_at', 'onboarding_completed_at'],
    'aot/ai/services/cache_manager.py': ['timestamp'],
    'aot/ai/services/knowledge_promotion_service.py': ['created_at'],
    'aot/aot_flask/geo/equipment_product_io.py': ['created_at', 'updated_at'],
    'aot/aot_flask/geo/model_asset_io.py': ['created_at', 'updated_at'],
    'aot/aot_flask/geo/site_summary.py': ['timestamp', 'date_time'],
    'aot/aot_flask/routes_ai_agent.py': ['start', 'end'],
    'aot/aot_flask/routes_ai_api.py': ['created_at'],
    'aot/aot_flask/routes_ai_library.py': ['last_synced_at', 'created_at'],
    'aot/aot_flask/routes_mcp_api.py': ['created_at'],
    'aot/aot_flask/utils/utils_ai_context.py': ['confirmed_at', 'created_at'],
    'aot/databases/models/geo_facility_setpoint.py': ['updated_at'],
    'aot/mcp_server/audit.py': ['timestamp'],
    'aot/services/cold_storage_service.py': ['archived_at', 'last_accessed'],
    'aot/services/warm_storage_service.py': ['created_at', 'updated_at', 'last_accessed'],
    'aot/space/facility_io.py': ['created_at', 'updated_at'],
    'aot/space/program_io.py': ['reviewed_at'],
    'aot/tools/mcp_safety_gate.py': ['created_at'],
}


class TestIsoUtcFields(unittest.TestCase):
    def test_fields_use_iso_utc(self):
        for rel, names in FIELDS.items():
            src = (ROOT / rel).read_text(encoding='utf-8')
            for name in names:
                pat = re.compile(r"""['"]%s['"]\s*:\s*\(?\s*iso_utc\(""" % re.escape(name))
                self.assertRegex(src, pat, f'{rel}: {name} should use iso_utc')

    def test_ts_helpers_use_iso_utc_for_datetimes(self):
        for rel in ('aot/aot_flask/geo/device_link_status.py', 'aot/space/facility_sensors.py'):
            src = (ROOT / rel).read_text(encoding='utf-8')
            self.assertRegex(src, r'isinstance\(\w+, datetime\):\s*\n\s*return iso_utc\(', rel)

    def test_warm_storage_inserts_stay_bare(self):
        # Read back with fromisoformat next to naive values: must not gain an offset.
        src = (ROOT / 'aot/services/warm_storage_service.py').read_text(encoding='utf-8')
        self.assertGreaterEqual(src.count('fromisoformat('), 2)
        self.assertIn('document.created_at.isoformat() if document.created_at else now', src)
        self.assertIn('section.created_at.isoformat() if section.created_at else now', src)

    def test_iso_utc_naive_and_aware(self):
        naive = datetime(2026, 3, 8, 10, 30)  # LA springs forward on 2026-03-08
        self.assertEqual(iso_utc(naive), '2026-03-08T10:30:00+00:00')
        la = pytz.timezone('America/Los_Angeles').localize(datetime(2026, 3, 8, 3, 30))
        self.assertEqual(iso_utc(la), '2026-03-08T10:30:00+00:00')
        seoul = pytz.timezone('Asia/Seoul').localize(datetime(2026, 3, 8, 19, 30))
        self.assertEqual(iso_utc(seoul), '2026-03-08T10:30:00+00:00')


if __name__ == '__main__':
    unittest.main()
