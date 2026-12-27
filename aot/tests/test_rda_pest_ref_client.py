# coding=utf-8
"""
RDA crop disease/pest reference lookup (ext_rda_pest_ref, data.go.kr 15179310).

Pins the boundary, not the provider's data:
  * image URLs are signed and expire 3 h after issue — an expired (or nearly
    expired, or undecodable) URL is never returned, and the photo-link part can be
    switched off while names keep working;
  * names and labels by default, raw codes only when asked;
  * a slow provider fails fast and never leaks the service key;
  * the preset is query-only (never synced into knowledge) and needs no
    coordinates.

No network: requests.get is replaced. Fixtures are synthetic, shaped like the
real responses recorded on 2026-12-20 (report §8), with fake tokens and no key.
"""
import base64
import json
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), os.path.pardir, os.path.pardir)))
os.environ["ALEMBIC_RUNNING"] = "1"

import requests

from aot.ai.context.ext import rda_pest_ref_client as rda
from aot.ai.services import data_source_query_service as dsq

KEY = 'TESTKEY+abc/def=='
NOW = datetime(2026, 12, 20, 1, 30, tzinfo=timezone.utc)


def _signed_url(img_id, issued, life=timedelta(hours=3), kind='PEST_IMAGE'):
    payload = '%s|%d|%d|%d' % (kind, img_id, int(issued.timestamp()), int((issued + life).timestamp()))
    tok = base64.urlsafe_b64encode(payload.encode()).decode().rstrip('=')
    return 'https://adp.rda.go.kr/pestapi/openapi/v1/files/v1.%s.fakesig' % tok


def _ok(items, total=None):
    return {'response': {'header': {'resultCode': '00', 'resultMsg': 'NORMAL SERVICE.', 'dataType': 'JSON'},
                         'body': {'pageNo': 1, 'numOfRows': len(items),
                                  'totalCount': len(items) if total is None else total,
                                  'items': {'item': items}}}}


PEST_CODES = _ok([
    {'CROP_PEST_MPNG_SN': 77, 'CROP_CD': '601', 'CROP_NM': '사과', 'CROP_ENG_NM': 'Apple',
     'CROP_PEST_CD': '137', 'CROP_PEST_NM': '톱다리개미허리노린재', 'CROP_PEST_ENG_NM': 'Riptortus clavatus'},
    {'CROP_PEST_MPNG_SN': 80, 'CROP_CD': '601', 'CROP_NM': '사과', 'CROP_ENG_NM': 'Apple',
     'CROP_PEST_CD': '247', 'CROP_PEST_NM': '매실애기잎말이나방', 'CROP_PEST_ENG_NM': 'Rhopobota naevana'},
    {'CROP_PEST_MPNG_SN': 90, 'CROP_CD': '1205', 'CROP_NM': '고추', 'CROP_ENG_NM': 'Pepper',
     'CROP_PEST_CD': '300', 'CROP_PEST_NM': '담배나방', 'CROP_PEST_ENG_NM': 'Helicoverpa assulta'},
])


def _pest_images(urls, total=1687):
    return _ok([{'CROP_CD': '601', 'CROP_NM': '사과', 'CROP_PEST_CD': '247',
                 'CROP_PEST_NM': '매실애기잎말이나방', 'CROP_PEST_OCRN_REGN_NM': '잎',
                 'CROP_PEST_STTS_GROUP_NM': '피해', 'IMG_SHT_PLC_NM': '경상북도 영주시 안정면 용주로',
                 'IMG_SHT_DT': '2022-04-30 10:14:05', 'IMG_WDTH_PX_CNT': 3024, 'IMG_VRTC_PX_CNT': 4032,
                 'SOU_IMG_FILE_NM': '7_1_%d.jpg' % i, 'IMG_FILE_URL_ADDR': u}
                for i, u in enumerate(urls)], total=total)


class _Resp(object):
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


def _router(images=None, codes=PEST_CODES, calls=None):
    def fake_get(url, params=None, timeout=None):
        assert timeout == rda._REQUEST_TIMEOUT
        if calls is not None:
            calls.append((url.rsplit('/', 1)[-1], dict(params or {})))
        if url.endswith('/pest_codes') or url.endswith('/disease_codes'):
            return _Resp(codes)
        return _Resp(images)
    return fake_get


class _Base(unittest.TestCase):
    def setUp(self):
        rda.clear_cache()
        p = mock.patch.object(rda, 'utc_now', return_value=NOW)
        p.start()
        self.addCleanup(p.stop)


class TestImageUrls(_Base):

    def test_url_expiry_is_decoded_from_the_token(self):
        url = _signed_url(1, NOW)
        self.assertEqual(NOW.replace(second=0) + timedelta(hours=3), rda.url_expiry(url).replace(second=0))
        self.assertIsNone(rda.url_expiry('https://example.invalid/files/not-a-token'))

    def test_fresh_url_is_returned_with_its_expiry_in_utc(self):
        imgs = _pest_images([_signed_url(1, NOW)])
        with mock.patch.object(rda.requests, 'get', side_effect=_router(imgs)):
            rows, err = rda.fetch_operation('pest_images', {'serviceKey': KEY, 'crop': 'Apple', 'part': 'leaf'})
        self.assertIsNone(err)
        meta, row = rows[0], rows[1]
        self.assertEqual(1687, meta['total_count'])
        self.assertTrue(row['image_url'].startswith('https://adp.rda.go.kr/'))
        self.assertTrue(row['image_expires_at'].endswith('+00:00'))
        self.assertEqual('Rhopobota naevana', row['pest_en'])
        self.assertEqual('잎 (leaf)', row['part'])

    def test_expired_nearly_expired_and_undecodable_urls_are_dropped(self):
        urls = [_signed_url(1, NOW - timedelta(hours=3, minutes=1)),        # already expired
                _signed_url(2, NOW - timedelta(hours=2, minutes=50)),       # 10 min left < margin
                'https://adp.rda.go.kr/pestapi/openapi/v1/files/garbage']   # cannot tell
        with mock.patch.object(rda.requests, 'get', side_effect=_router(_pest_images(urls))):
            rows, err = rda.fetch_operation('pest_images', {'serviceKey': KEY})
        self.assertIsNone(err)
        for r in rows[1:]:
            self.assertNotIn('image_url', r)
            self.assertEqual('매실애기잎말이나방', r['pest'])  # names still served

    def test_switch_off_keeps_names_and_drops_every_link(self):
        imgs = _pest_images([_signed_url(1, NOW)])
        for cfg in ({'image_urls': 'off'}, {'image_urls': False}, {'image_urls': '0'}):
            rda.clear_cache()
            with mock.patch.object(rda.requests, 'get', side_effect=_router(imgs)):
                rows, err = rda.fetch_operation('pest_images', {'serviceKey': KEY}, source_config=cfg)
            self.assertIsNone(err)
            self.assertNotIn('image_url', rows[1])
            self.assertNotIn('image_expires_at', rows[1])
            self.assertEqual('매실애기잎말이나방', rows[1]['pest'])

    def test_module_switch_is_the_default_when_the_source_says_nothing(self):
        imgs = _pest_images([_signed_url(1, NOW)])
        with mock.patch.object(rda, 'IMAGE_URLS_ENABLED', False), \
                mock.patch.object(rda.requests, 'get', side_effect=_router(imgs)):
            rows, _ = rda.fetch_operation('pest_images', {'serviceKey': KEY}, source_config={})
        self.assertNotIn('image_url', rows[1])

    def test_cached_rows_are_refetched_before_their_links_expire(self):
        calls = []
        imgs = _pest_images([_signed_url(1, NOW)])
        with mock.patch.object(rda.requests, 'get', side_effect=_router(imgs, calls=calls)):
            rda.fetch_operation('pest_images', {'serviceKey': KEY})
            rda.fetch_operation('pest_images', {'serviceKey': KEY})
        self.assertEqual(1, sum(1 for c in calls if c[0] == 'pest_images'))  # second call: cache
        # 2 h 50 min later the cached link has 10 min left → must not be served from cache
        later = NOW + timedelta(hours=2, minutes=50)
        calls.clear()
        fresh = _pest_images([_signed_url(1, later)])
        with mock.patch.object(rda, 'utc_now', return_value=later), \
                mock.patch.object(rda.requests, 'get', side_effect=_router(fresh, calls=calls)):
            # bypass the 60-min TTL to prove the expiry check itself protects us
            with mock.patch.object(rda, '_cache_get', side_effect=lambda k: (1687, [
                    {'pest': 'x', 'image_url': 'u', 'image_expires_at': (NOW + timedelta(hours=3)).isoformat()}])
                    if k[0] == 'img' else None):
                rows, _ = rda.fetch_operation('pest_images', {'serviceKey': KEY})
        self.assertEqual(1, sum(1 for c in calls if c[0] == 'pest_images'))
        self.assertNotEqual('u', rows[1].get('image_url'))

    def test_expiry_math_is_utc_across_a_dst_change(self):
        """US DST starts 2027-03-14 02:00 local; epoch maths must not shift by an hour."""
        issued = datetime(2027, 3, 14, 6, 30, tzinfo=timezone.utc)   # 01:30 EST
        self.assertEqual(issued + timedelta(hours=3), rda.url_expiry(_signed_url(1, issued)))
        now = issued + timedelta(hours=2, minutes=40)                   # 20 min left > margin
        with mock.patch.object(rda, 'utc_now', return_value=now), \
                mock.patch.object(rda.requests, 'get', side_effect=_router(_pest_images([_signed_url(1, issued)]))):
            rows, _ = rda.fetch_operation('pest_images', {'serviceKey': KEY})
        self.assertIn('image_url', rows[1])

    def test_image_rows_are_capped_on_the_provider_side(self):
        calls = []
        with mock.patch.object(rda.requests, 'get', side_effect=_router(_pest_images([]), calls=calls)):
            rda.fetch_operation('pest_images', {'serviceKey': KEY}, limit=500)
        q = [c[1] for c in calls if c[0] == 'pest_images'][0]
        self.assertEqual(rda._MAX_IMAGE_ROWS, q['numOfRows'])


class TestCodesAndErrors(_Base):

    def test_english_crop_name_is_resolved_and_codes_carry_no_links(self):
        with mock.patch.object(rda.requests, 'get', side_effect=_router()):
            rows, err = rda.fetch_operation('pest_codes', {'serviceKey': KEY, 'crop': 'apple'})
        self.assertIsNone(err)
        self.assertEqual(2, rows[0]['total_count'])
        self.assertEqual({'사과'}, {r['crop'] for r in rows[1:]})
        self.assertFalse(any('image_url' in r for r in rows[1:]))

    def test_code_table_is_cached(self):
        calls = []
        with mock.patch.object(rda.requests, 'get', side_effect=_router(calls=calls)):
            rda.fetch_operation('pest_codes', {'serviceKey': KEY})
            rda.fetch_operation('pest_codes', {'serviceKey': KEY, 'crop': '고추'})
        self.assertEqual(1, len(calls))

    def test_encoding_key_is_decoded_before_the_call(self):
        calls = []
        with mock.patch.object(rda.requests, 'get', side_effect=_router(calls=calls)):
            rda.fetch_operation('pest_codes', {'serviceKey': 'TESTKEY%2Babc%2Fdef%3D%3D'})
        self.assertEqual(KEY, calls[0][1]['serviceKey'])

    def test_timeout_fails_fast_without_the_key(self):
        with mock.patch.object(rda.requests, 'get', side_effect=requests.Timeout('url ... serviceKey=' + KEY)):
            rows, err = rda.fetch_operation('pest_codes', {'serviceKey': KEY})
        self.assertIsNone(rows)
        self.assertIn('timed out', err)
        self.assertNotIn(KEY, err)

    def test_connection_error_message_never_echoes_the_url(self):
        with mock.patch.object(rda.requests, 'get',
                               side_effect=requests.ConnectionError('GET ...?serviceKey=' + KEY)):
            _, err = rda.fetch_operation('pest_codes', {'serviceKey': KEY})
        self.assertNotIn(KEY, err)

    def test_gateway_error_is_named(self):
        gw = {'OpenAPI_ServiceResponse': {'cmmMsgHeader': {
            'errMsg': 'SERVICE_KEY_IS_NOT_REGISTERED_ERROR', 'returnReasonCode': '30'}}}
        with mock.patch.object(rda.requests, 'get', return_value=_Resp(gw, status=403)):
            _, err = rda.fetch_operation('pest_codes', {'serviceKey': KEY})
        self.assertIn('SERVICE_KEY_IS_NOT_REGISTERED_ERROR', err)

    def test_image_lookup_survives_a_code_table_failure(self):
        def fake_get(url, params=None, timeout=None):
            if url.endswith('_codes'):
                raise requests.Timeout('x')
            return _Resp(_pest_images([_signed_url(1, NOW)]))
        with mock.patch.object(rda.requests, 'get', side_effect=fake_get):
            rows, err = rda.fetch_operation('pest_images', {'serviceKey': KEY, 'crop': '사과'})
        self.assertIsNone(err)
        self.assertEqual('', rows[1]['pest_en'])


class _Src(object):
    source_id = 'rda1'
    source_name = 'RDA crop disease/pest reference'


_CFG = {'preset_key': 'ext_rda_pest_ref', 'api_key': KEY}


class TestQueryService(_Base):

    def _query(self, op='pest_images', params=None, limit=5, columns=None, cfg=None, images=None):
        imgs = images or _pest_images([_signed_url(i, NOW) for i in range(12)])
        with mock.patch.object(dsq, '_sources', return_value=[(_Src(), dict(cfg or _CFG))]), \
                mock.patch.object(rda.requests, 'get', side_effect=_router(imgs)):
            return dsq.query('rda1', op, params or {}, limit=limit, columns=columns)

    def test_it_is_queryable_and_described(self):
        self.assertIn('ext_rda_pest_ref', dsq.queryable_presets())
        with mock.patch.object(dsq, '_sources', return_value=[(_Src(), dict(_CFG))]):
            out = dsq.describe_all()
        ops = {o['operation'] for o in out[0]['operations']}
        self.assertEqual({'disease_codes', 'pest_codes', 'disease_images', 'pest_images'}, ops)
        self.assertIn('not a diagnosis', out[0]['answers'])

    def test_default_rows_are_names_without_raw_codes_or_place(self):
        payload, err = self._query()
        self.assertIsNone(err)
        row = payload['rows'][0]
        self.assertIn('pest', row)
        self.assertNotIn('pest_code', row)
        self.assertNotIn('crop_code', row)
        self.assertFalse(any('영주' in str(v) for v in row.values()))

    def test_codes_appear_when_asked(self):
        payload, _ = self._query(columns='*')
        self.assertIn('pest_code', payload['rows'][0])

    def test_image_rows_are_capped_and_total_is_the_providers(self):
        payload, _ = self._query(limit=25)
        self.assertEqual(rda._MAX_IMAGE_ROWS, payload['returned'])
        self.assertEqual(1687, payload['total_available'])
        self.assertIn('max %d' % rda._MAX_IMAGE_ROWS, payload['truncated'])

    def test_attribution_and_caveat_ride_on_every_response(self):
        for op in ('pest_images', 'pest_codes'):
            payload, _ = self._query(op=op)
            self.assertIn('KOGL Type 1', payload['attribution'])
            self.assertIn('not a diagnosis', payload['caveat'])

    def test_switch_in_source_config_turns_links_off(self):
        payload, _ = self._query(cfg=dict(_CFG, image_urls='off'))
        self.assertNotIn('image_url', payload['rows'][0])


class TestPresetWiring(unittest.TestCase):

    def test_preset_is_query_only_and_off_by_default(self):
        from aot.aot_flask.routes_ai_library import LIBRARY_PRESETS
        p = LIBRARY_PRESETS['ext_rda_pest_ref']
        self.assertEqual('query_api', p['source_type'])
        self.assertEqual(0, p['sync_interval_min'])          # never shelved as knowledge
        self.assertEqual('KR', p['region'])                    # country-specific → opt-in only
        self.assertFalse(p['needs_coordinates'])
        self.assertTrue(p.get('needs_api_key', True))

    def test_connectivity_probe_is_a_code_operation(self):
        """The probe's response is stored as raw_payload; it must hold no expiring link."""
        from aot.ai.services.context_source_service import _PRESET_PROBE
        self.assertIn(_PRESET_PROBE['ext_rda_pest_ref'], ('pest_codes', 'disease_codes'))

    def test_activation_needs_a_key_but_no_coordinates(self):
        from aot.aot_flask.routes_ai_library import _missing_config_error

        class _S(object):
            source_type = 'query_api'
            config_json = json.dumps({'preset_key': 'ext_rda_pest_ref'})
        self.assertIn('service key', _missing_config_error(_S()))
        _S.config_json = json.dumps({'preset_key': 'ext_rda_pest_ref', 'api_key': 'k'})
        self.assertIsNone(_missing_config_error(_S()))
        _S.config_json = json.dumps({'preset_key': 'ext_openmeteo'})
        self.assertIn('coordinates', _missing_config_error(_S()))   # Open-Meteo unchanged


if __name__ == '__main__':
    unittest.main()
