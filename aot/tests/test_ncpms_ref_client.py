# coding=utf-8
"""
NCPMS disease/pest reference text (ext_ncpms_ref).

Fixtures follow the provider's documented field names (ncpms.rda.go.kr
apiDtlPopup1/2/5/6) inside an ASSUMED `service` envelope — not recorded from the
live API (no key yet). What is pinned is our side of the boundary:
  * search → detail_key → detail; long control text is not cut to 200 chars;
  * chemical-control text is passed through as written, with retrieval time;
  * KOGL Type 2 (non-commercial) attribution is distinct from the RDA Type 1 line
    and rides on every response, with a "not a recommendation" caveat;
  * no photos, no key in errors, fast failure, query-only preset.
"""
import os
import sys
import unittest
from datetime import datetime, timezone
from unittest import mock

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), os.path.pardir, os.path.pardir)))
os.environ["ALEMBIC_RUNNING"] = "1"

import requests

from aot.ai.context.ext import ncpms_ref_client as nc
from aot.ai.services import data_source_query_service as dsq

KEY = 'NCPMSTESTKEY0001'
NOW = datetime(2026, 12, 20, 2, 0, tzinfo=timezone.utc)

PEST_SEARCH = {'service': {'buildTime': '2026-12-20 11:00:00', 'totalCount': 37, 'startPoint': 1,
                           'displayCount': 2, 'list': [
    {'cropName': '사과', 'insectKorName': '복숭아순나방', 'speciesName': 'Grapholita molesta',
     'thumbImg': 'http://ncpms.rda.go.kr/x_t.jpg', 'oriImg': 'http://ncpms.rda.go.kr/x.jpg', 'insectKey': 101},
    {'cropName': '사과', 'insectKorName': '사과응애', 'speciesName': 'Panonychus ulmi',
     'thumbImg': 'http://ncpms.rda.go.kr/y_t.jpg', 'oriImg': 'http://ncpms.rda.go.kr/y.jpg', 'insectKey': 102},
]}}

LONG = '약제 A 를 1,000배로 희석하여 살포한다. ' * 40   # ~1,000 chars, well over 200

DISEASE_DETAIL = {'service': {
    'buildTime': '2026-12-20 11:00:00', 'cropName': '고추', 'sickNameKor': '탄저병',
    'sickNameChn': '炭疽病', 'sickNameEng': 'Anthracnose',
    'infectionRoute': '병든 과실<br>빗물', 'developmentCondition': '고온 다습',
    'symptoms': '과실에 원형 병반이 생긴다.', 'preventionMethod': '병든 과실 제거',
    'biologyPrvnbeMth': '-', 'chemicalPrvnbeMth': LONG, 'etc': '',
    'virusName': 'Colletotrichum acutatum',
    'imageList': [{'image': 'http://ncpms.rda.go.kr/z.jpg', 'imageTitle': '피해'}],
}}


class _Resp(object):
    def __init__(self, payload, status=200):
        self._p, self.status_code = payload, status

    def json(self):
        if isinstance(self._p, Exception):
            raise self._p
        return self._p


class _Base(unittest.TestCase):
    def setUp(self):
        nc.clear_cache()
        p = mock.patch.object(nc, 'utc_now', return_value=NOW)
        p.start()
        self.addCleanup(p.stop)


class TestClient(_Base):

    def test_search_returns_names_and_a_detail_key_but_no_photos(self):
        calls = []

        def fake_get(url, params=None, timeout=None):
            calls.append(dict(params))
            self.assertEqual(nc._REQUEST_TIMEOUT, timeout)
            return _Resp(PEST_SEARCH)
        with mock.patch.object(nc.requests, 'get', side_effect=fake_get):
            rows, err = nc.fetch_operation('pest_search', {'apiKey': KEY, 'crop': '사과'}, limit=2)
        self.assertIsNone(err)
        self.assertEqual(37, rows[0]['total_count'])
        self.assertEqual({'crop': '사과', 'pest': '복숭아순나방', 'pest_scientific': 'Grapholita molesta',
                          'detail_key': '101'}, rows[1])
        self.assertEqual('SVC03', calls[0]['serviceCode'])
        self.assertEqual('AA003', calls[0]['serviceType'])
        self.assertFalse(any('Img' in k or 'image' in k for r in rows[1:] for k in r))

    def test_detail_passes_control_text_through_with_retrieval_time(self):
        with mock.patch.object(nc.requests, 'get', return_value=_Resp(DISEASE_DETAIL)):
            rows, err = nc.fetch_operation('disease_detail', {'apiKey': KEY, 'detail_key': '55'})
        self.assertIsNone(err)
        row = rows[1]
        self.assertEqual(LONG.strip(), row['chemical_control'])
        self.assertEqual('병든 과실\n빗물', row['infection_route'])
        self.assertEqual('', row['biological_control'])
        self.assertEqual('2026-12-20T02:00:00+00:00', row['retrieved_at'])
        self.assertNotIn('imageList', row)

    def test_detail_needs_a_numeric_key(self):
        rows, err = nc.fetch_operation('disease_detail', {'apiKey': KEY, 'detail_key': '탄저병'})
        self.assertIsNone(rows)
        self.assertIn('detail_key', err)

    def test_search_needs_crop_or_name(self):
        _, err = nc.fetch_operation('disease_search', {'apiKey': KEY})
        self.assertIn('crop', err)

    def test_documented_error_codes_are_named(self):
        with mock.patch.object(nc.requests, 'get', return_value=_Resp(
                {'service': {'errorCode': 'ERR_105', 'errorMsg': '인증받지 않은 도메인'}})):
            _, err = nc.fetch_operation('pest_search', {'apiKey': KEY, 'crop': '사과'})
        self.assertTrue(err.startswith('ERR_105'))

    def test_timeout_and_connection_errors_never_echo_the_key(self):
        for exc in (requests.Timeout('...apiKey=' + KEY), requests.ConnectionError('...apiKey=' + KEY)):
            nc.clear_cache()
            with mock.patch.object(nc.requests, 'get', side_effect=exc):
                rows, err = nc.fetch_operation('pest_search', {'apiKey': KEY, 'crop': '사과'})
            self.assertIsNone(rows)
            self.assertNotIn(KEY, err)

    def test_results_are_cached_and_keep_their_original_retrieval_time(self):
        calls = []
        with mock.patch.object(nc.requests, 'get',
                               side_effect=lambda *a, **k: calls.append(1) or _Resp(DISEASE_DETAIL)):
            nc.fetch_operation('disease_detail', {'apiKey': KEY, 'detail_key': '55'})
        later = datetime(2026, 12, 21, 2, 0, tzinfo=timezone.utc)
        with mock.patch.object(nc, 'utc_now', return_value=later), \
                mock.patch.object(nc.requests, 'get', side_effect=AssertionError('no second call')):
            rows, _ = nc.fetch_operation('disease_detail', {'apiKey': KEY, 'detail_key': '55'})
        self.assertEqual(1, len(calls))
        self.assertEqual('2026-12-20T02:00:00+00:00', rows[1]['retrieved_at'])

    def test_unexpected_envelope_fails_loudly_not_silently(self):
        with mock.patch.object(nc.requests, 'get', return_value=_Resp({'weird': True})):
            _, err = nc.fetch_operation('disease_detail', {'apiKey': KEY, 'detail_key': '55'})
        self.assertIn('unverified', err)


class _Src(object):
    source_id = 'nc1'
    source_name = 'NCPMS reference'


_CFG = {'preset_key': 'ext_ncpms_ref', 'api_key': KEY}


class TestQueryService(_Base):

    def _query(self, op, params, payload, limit=5):
        with mock.patch.object(dsq, '_sources', return_value=[(_Src(), dict(_CFG))]), \
                mock.patch.object(nc.requests, 'get', return_value=_Resp(payload)):
            return dsq.query('nc1', op, params, limit=limit)

    def test_detail_text_is_not_cut_to_the_default_cell_size(self):
        payload, err = self._query('disease_detail', {'detail_key': '55'}, DISEASE_DETAIL)
        self.assertIsNone(err)
        self.assertEqual(LONG.strip(), payload['rows'][0]['chemical_control'])

    def test_detail_key_is_required_by_the_service(self):
        with mock.patch.object(dsq, '_sources', return_value=[(_Src(), dict(_CFG))]):
            _, err = dsq.query('nc1', 'pest_detail', {})
        self.assertIn('detail_key', err)

    def test_type2_attribution_and_caveat_on_every_response(self):
        for op, params, fx in (('pest_search', {'crop': '사과'}, PEST_SEARCH),
                               ('disease_detail', {'detail_key': '55'}, DISEASE_DETAIL)):
            nc.clear_cache()
            payload, _ = self._query(op, params, fx)
            self.assertIn('KOGL Type 2', payload['attribution'])
            self.assertIn('non-commercial', payload['attribution'])
            self.assertIn('not a diagnosis or a spraying recommendation', payload['caveat'])

    def test_total_is_the_providers(self):
        payload, _ = self._query('pest_search', {'crop': '사과'}, PEST_SEARCH, limit=2)
        self.assertEqual(37, payload['total_available'])
        self.assertIn('truncated', payload)


class TestPresetWiring(unittest.TestCase):

    def test_preset_is_query_only_keyed_and_states_the_licence(self):
        from aot.aot_flask.routes_ai_library import LIBRARY_PRESETS
        p = LIBRARY_PRESETS['ext_ncpms_ref']
        self.assertEqual('query_api', p['source_type'])
        self.assertEqual(0, p['sync_interval_min'])
        self.assertEqual('KR', p['region'])
        self.assertFalse(p['needs_coordinates'])
        self.assertIn('제2유형', p['description_ko'])
        self.assertIn('non-commercial', p['description'])
        self.assertIn('non-commercial', p['defaults']['attribution'])

    def test_two_sources_keep_distinct_licence_lines(self):
        from aot.utils.source_attribution import PRESET_ATTRIBUTION
        rda = PRESET_ATTRIBUTION['ext_rda_pest_ref']['attribution']
        ncp = PRESET_ATTRIBUTION['ext_ncpms_ref']['attribution']
        self.assertIn('Type 1', rda)
        self.assertNotIn('Type 2', rda)
        self.assertIn('Type 2', ncp)
        self.assertNotIn('Type 1', ncp)

    def test_probe_sends_a_search_term(self):
        from aot.ai.services.context_source_service import _PRESET_PROBE
        op, params = _PRESET_PROBE['ext_ncpms_ref']
        self.assertEqual('pest_search', op)
        self.assertTrue(params.get('crop'))

    def test_tool_description_does_not_call_it_a_recommendation(self):
        text = dsq._PRESET_ANSWERS['ext_ncpms_ref'] + dsq._PRESET_NOTES['ext_ncpms_ref']
        self.assertIn('not a diagnosis or a spraying recommendation', text)
        self.assertNotIn('recommended dose', text.lower())


if __name__ == '__main__':
    unittest.main()
