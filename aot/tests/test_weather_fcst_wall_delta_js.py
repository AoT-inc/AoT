# coding=utf-8
"""예보 위젯의 '지금 몇 시간 뒤 예보인가' 는 두 벽시계 문자열의 차이다.

두 문자열(`yyyymmddhhmm`)은 모두 **예보 시계**(장치 현지)의 벽시계인데, 예전에는
`new Date(y, m, d, h, mi)` 로 **브라우저 시계**에서 읽어 뺐다. 브라우저 시계에
서머타임 전환이 끼면 차이가 한 시간 틀려 '현재' 칸에 한 시간 어긋난 예보가 떴다
(로스앤젤레스에서 보는 사람, 2026-03-08 · 2026-11-01). 벽시계 차이는 시간대와
무관해야 하므로 UTC 로 읽어 뺀다.
"""
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]


def _widget_js(rel, start_marker, end_marker):
    # Own copy: test_timezone_perception is private-only, and a public test may not import it.
    src = (_ROOT / rel).read_text(encoding='utf-8')
    return src[src.index(start_marker):src.index(end_marker)]

pytestmark = pytest.mark.skipif(shutil.which('node') is None, reason='node is required')


def _deltas(browser_tz, pairs):
    helpers = _widget_js('widgets/AoT_weather_fcst_announcement.py',
                         '  // Helper: convert a "yyyymmddhhmm" string', '  function getWeatherIcon')
    script = """
      var forecastData = {tz: 'Asia/Seoul', now: null};
      %s
      var pairs = %s;
      console.log(JSON.stringify(pairs.map(function (p) {
        return Math.round((parseDateString(p[1]) - parseDateString(p[0])) / 3600000);
      })));
    """ % (helpers, json.dumps(pairs))
    proc = subprocess.run(['node', '-e', script], capture_output=True, text=True, timeout=30,
                          env=dict(os.environ, TZ=browser_tz))
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


PAIRS = [
    ('202603080100', '202603080400'),   # 미국 봄 전환(02:00 → 03:00)을 끼는 3시간
    ('202611010000', '202611010300'),   # 미국 가을 전환(02:00 → 01:00)을 끼는 3시간
    ('202612312200', '202701010100'),   # 해 넘김
]


@pytest.mark.parametrize('browser_tz', ['America/Los_Angeles', 'Pacific/Kiritimati',
                                        'Asia/Seoul', 'UTC'])
def test_wall_clock_difference_does_not_depend_on_the_browser_zone(browser_tz):
    assert _deltas(browser_tz, PAIRS) == [3, 3, 3]
