# coding=utf-8
"""`aot/twin/contract_check.py` — 트윈 출력 계약 검사기.

노드가 내는 점이 계약(측정·채널·태그·값·발행 유효기한)에 맞는지 거른다. 이 검사가 느슨해지면 늦게 도착한
발행이 새 곡선을 덮거나, 모르는 태그가 계열 수를 늘린다. 시각(now)은 항상 주입한다.
"""
import math

import pytest

from aot.twin import contract_check as C
from aot.twin import output as O
from aot.twin.types import Status

NOW = 1_800_000_000.0
FAC_ID = 'a1b2c3d4-0000-1111-2222-333344445555'
FAC_META = O.FACILITY_META
FLD_META = O.FIELD_META
T_P50 = O.FACILITY_Q['T'] + 1           # T 분위수 세 채널 중 하나
CONDENSATION = O.FACILITY_EVENTS['condensation']


def _pub(fam='facility', dev=FAC_ID, t0=NOW - 60, status=0, valid_until=None):
    return {'family': fam, 'id': dev, 't0': t0, 'status': status,
            'valid_until': (t0 + 3600) if valid_until is None else valid_until}


def _pt(m=O.M_FAC, dev=FAC_ID, ch=T_P50, ts=NOW, v=21.0, tags=None):
    p = {'m': m, 'id': dev, 'ch': ch, 'ts': ts, 'v': v}
    if tags is not None:
        p['tags'] = tags
    return p


def _body(points, pubs=None):
    b = {'points': points}
    if pubs is not None:
        b['pubs'] = pubs
    return b


class TestRequestShape:
    @pytest.mark.parametrize('body', [None, [], 'x', 3])
    def test_non_object_body_is_400(self, body):
        with pytest.raises(C.IngestError) as e:
            C.validate(body, NOW)
        assert e.value.status == 400

    def test_points_must_be_a_list(self):
        with pytest.raises(C.IngestError) as e:
            C.validate({'points': {'a': 1}}, NOW)
        assert e.value.status == 400

    def test_too_many_points_is_413(self):
        with pytest.raises(C.IngestError) as e:
            C.validate({'points': [{}] * (C.MAX_POINTS_PER_REQUEST + 1)}, NOW)
        assert e.value.status == 413

    def test_exactly_max_points_is_accepted_as_a_shape(self):
        res = C.validate({'points': [1] * C.MAX_POINTS_PER_REQUEST}, NOW)
        assert res.rejected == C.MAX_POINTS_PER_REQUEST
        assert res.reasons['malformed'] == C.MAX_POINTS_PER_REQUEST

    def test_non_mapping_points_are_counted_as_malformed(self):
        res = C.validate(_body([1, 'x', None, _pt()], [_pub()]), NOW)
        assert res.reasons['malformed'] == 3
        assert len(res.accepted) == 1


class TestPointChecks:
    def test_valid_curve_point_is_accepted_with_normalised_fields(self):
        res = C.validate(_body([_pt(v='21.5', ts=str(NOW))], [_pub()]), NOW)
        assert res.rejected == 0
        (p,) = res.accepted
        assert p == C.IngestPoint(O.M_FAC, FAC_ID, T_P50, NOW, 21.5, {})

    def test_unknown_measurement(self):
        res = C.validate(_body([_pt(m='env_other')], [_pub()]), NOW)
        assert res.reasons == {'measurement': 1}

    @pytest.mark.parametrize('dev', [None, 7, '', 'has space', 'x' * 65, 'semi;colon'])
    def test_bad_device_id(self, dev):
        res = C.validate(_body([_pt(dev=dev)], [_pub()]), NOW)
        assert res.reasons == {'device_id': 1}

    @pytest.mark.parametrize('ch', [True, '1', 1.0, None, 999])
    def test_bad_or_unknown_channel(self, ch):
        res = C.validate(_body([_pt(ch=ch)], [_pub()]), NOW)
        assert res.reasons == {'channel': 1}

    @pytest.mark.parametrize('v', [None, 'abc', math.nan, math.inf, True])
    def test_non_finite_or_bool_value(self, v):
        res = C.validate(_body([_pt(v=v)], [_pub()]), NOW)
        assert res.reasons == {'value': 1}

    def test_missing_timestamp(self):
        res = C.validate(_body([_pt(ts=None)], [_pub()]), NOW)
        assert res.reasons == {'value': 1}

    @pytest.mark.parametrize('v,ok', [(0.0, True), (1.0, True), (-0.01, False), (1.01, False)])
    def test_probability_channels_must_be_within_0_1(self, v, ok):
        res = C.validate(_body([_pt(ch=CONDENSATION, v=v)], [_pub()]), NOW)
        assert (len(res.accepted) == 1) is ok

    def test_non_probability_channel_has_no_0_1_limit(self):
        res = C.validate(_body([_pt(v=35.0)], [_pub()]), NOW)
        assert len(res.accepted) == 1

    def test_unknown_tag_is_rejected(self):
        res = C.validate(_body([_pt(tags={'site': 'x'})], [_pub()]), NOW)
        assert res.reasons == {'tags': 1}

    def test_target_tag_must_match_family(self):
        ok = C.validate(_body([_pt(tags={'target': 'facility'})], [_pub()]), NOW)
        bad = C.validate(_body([_pt(tags={'target': 'field'})], [_pub()]), NOW)
        assert len(ok.accepted) == 1
        assert bad.reasons == {'tags': 1}

    def test_facility_tag_must_look_like_a_uuid_and_only_on_facility_family(self):
        ok = C.validate(_body([_pt(tags={'facility': FAC_ID})], [_pub()]), NOW)
        bad = C.validate(_body([_pt(tags={'facility': 'zz'})], [_pub()]), NOW)
        assert len(ok.accepted) == 1 and bad.reasons == {'tags': 1}

    def test_non_string_tag_values_are_rejected(self):
        res = C.validate(_body([_pt(tags={'target': 1})], [_pub()]), NOW)
        assert res.reasons == {'tags': 1}

    def test_tags_must_be_a_mapping(self):
        res = C.validate(_body([_pt(tags=['target'])], [_pub()]), NOW)
        assert res.reasons == {'tags': 1}

    def test_lead_measurement_requires_known_lead_h(self):
        missing = C.validate(_body([_pt(m=O.M_FAC_LEAD)], [_pub()]), NOW)
        wrong = C.validate(_body([_pt(m=O.M_FAC_LEAD, tags={'lead_h': '5'})], [_pub()]), NOW)
        ok = C.validate(_body([_pt(m=O.M_FAC_LEAD, tags={'lead_h': '6'})], [_pub()]), NOW)
        assert missing.reasons == {'tags': 1}
        assert wrong.reasons == {'tags': 1}
        assert len(ok.accepted) == 1 and ok.accepted[0].tags == {'lead_h': '6'}

    def test_lead_h_is_not_allowed_on_the_plain_curve(self):
        res = C.validate(_body([_pt(tags={'lead_h': '6'})], [_pub()]), NOW)
        assert res.reasons == {'tags': 1}


class TestPublications:
    def test_curve_without_any_publication_is_rejected(self):
        res = C.validate(_body([_pt()]), NOW)
        assert res.reasons == {'no_publication': 1}

    def test_publication_from_meta_points_in_the_same_request(self):
        t0 = NOW - 60
        pts = [_pt(O.M_FAC_META, ch=FAC_META['status'], ts=t0, v=0),
               _pt(O.M_FAC_META, ch=FAC_META['valid_until'], ts=t0, v=t0 + 3600),
               _pt(ts=t0 + 600)]
        res = C.validate(_body(pts), NOW)
        assert res.rejected == 0 and len(res.accepted) == 3

    def test_incomplete_meta_points_make_a_bad_publication(self):
        t0 = NOW - 60
        pts = [_pt(O.M_FAC_META, ch=FAC_META['status'], ts=t0, v=0), _pt(ts=t0)]
        res = C.validate(_body(pts), NOW)
        assert res.reasons == {'bad_publication': 2}

    def test_pubs_summary_wins_over_meta_points(self):
        t0 = NOW - 60
        pts = [_pt(O.M_FAC_META, ch=FAC_META['status'], ts=t0, v=0),
               _pt(ts=t0 + 10)]
        res = C.validate(_body(pts, [_pub(t0=t0)]), NOW)
        assert res.rejected == 0

    @pytest.mark.parametrize('pub', [
        {'family': 'facility', 'id': FAC_ID, 't0': 'x', 'status': 0, 'valid_until': NOW},
        {'family': 'facility', 'id': FAC_ID, 't0': NOW, 'status': 7, 'valid_until': NOW + 10},
        {'family': 'facility', 'id': FAC_ID, 't0': NOW, 'status': None, 'valid_until': NOW + 10},
    ])
    def test_broken_publication_rejects_every_point_of_that_target(self, pub):
        res = C.validate(_body([_pt(), _pt(ts=NOW + 60)], [pub]), NOW)
        assert res.reasons == {'bad_publication': 2}

    def test_pubs_with_unknown_family_or_non_string_id_are_ignored(self):
        res = C.validate(_body([_pt()], [{'family': 'other', 'id': FAC_ID},
                                         {'family': 'facility', 'id': 5}, 'junk']), NOW)
        assert res.reasons == {'no_publication': 1}

    @pytest.mark.parametrize('t0', [NOW - C.T0_PAST_S - 1, NOW + C.T0_FUTURE_S + 1])
    def test_t0_outside_window(self, t0):
        res = C.validate(_body([_pt(ts=t0)], [_pub(t0=t0, valid_until=t0 + 60)]), NOW)
        assert res.reasons == {'t0_out_of_window': 1}

    def test_t0_window_edges_are_inclusive(self):
        t0 = NOW + C.T0_FUTURE_S
        res = C.validate(_body([_pt(ts=t0)], [_pub(t0=t0)]), NOW)
        assert res.rejected == 0

    @pytest.mark.parametrize('dvu', [-1, C.MAX_VALID_S['facility'] + 1])
    def test_bad_valid_until(self, dvu):
        t0 = NOW - 60
        res = C.validate(_body([_pt()], [_pub(t0=t0, valid_until=t0 + dvu)]), NOW)
        assert res.reasons == {'bad_valid_until': 1}

    def test_field_family_has_longer_validity(self):
        t0 = NOW - 60
        dev = 'plot-1'
        pt = _pt(O.M_FLD, dev=dev, ch=O.FIELD_DAILY_EVENTS['frost'], ts=t0, v=0.2)
        res = C.validate(_body([pt], [_pub('field', dev, t0, 0, t0 + 40 * 3600)]), NOW)
        assert res.rejected == 0

    def test_late_arriving_usable_publication_is_expired(self):
        t0 = NOW - 7200
        res = C.validate(_body([_pt(ts=t0)], [_pub(t0=t0, valid_until=t0 + 3600)]), NOW)
        assert res.reasons == {'expired': 1}

    def test_unusable_status_may_be_already_expired_but_carries_no_curve(self):
        t0 = NOW - 7200
        pub = _pub(t0=t0, status=int(Status.UNSYNCED), valid_until=t0)
        meta = _pt(O.M_FAC_META, ch=FAC_META['status'], ts=t0, v=int(Status.UNSYNCED))
        res = C.validate(_body([meta, _pt(ts=t0)], [pub]), NOW)
        assert len(res.accepted) == 1 and res.accepted[0].measurement == O.M_FAC_META
        assert res.reasons == {'curve_on_unusable_status': 1}

    def test_meta_point_must_sit_on_t0(self):
        t0 = NOW - 60
        res = C.validate(_body([_pt(O.M_FAC_META, ch=FAC_META['horizon_h'], ts=t0 + 2, v=48)],
                               [_pub(t0=t0)]), NOW)
        assert res.reasons == {'meta_ts': 1}

    def test_meta_status_value_must_be_a_status_code(self):
        t0 = NOW - 60
        res = C.validate(_body([_pt(O.M_FAC_META, ch=FAC_META['status'], ts=t0, v=4)],
                               [_pub(t0=t0)]), NOW)
        assert res.reasons == {'value': 1}

    @pytest.mark.parametrize('dts,ok', [(-1.0, True), (-1.5, False),
                                        (48 * 3600.0, True), (48 * 3600.0 + 1, False)])
    def test_curve_timestamps_must_be_within_horizon(self, dts, ok):
        t0 = NOW - 60
        res = C.validate(_body([_pt(ts=t0 + dts)], [_pub(t0=t0)]), NOW)
        assert (res.rejected == 0) is ok
        if not ok:
            assert res.reasons == {'ts_out_of_horizon': 1}


class TestKnownTarget:
    def test_unknown_target_is_rejected_and_lookup_is_cached(self):
        calls = []

        def known(fam, dev):
            calls.append((fam, dev))
            return False

        res = C.validate(_body([_pt(), _pt(ts=NOW + 1)], [_pub()]), NOW, known_target=known)
        assert res.reasons == {'unknown_target': 2}
        assert calls == [('facility', FAC_ID)]

    def test_known_target_passes(self):
        res = C.validate(_body([_pt()], [_pub()]), NOW, known_target=lambda f, d: True)
        assert len(res.accepted) == 1


class TestHelpers:
    def test_reject_ignores_non_positive_counts(self):
        r = C.IngestResult()
        r.reject('x', 0)
        r.reject('x', -2)
        assert r.rejected == 0 and not r.reasons

    def test_channels_table_covers_every_measurement(self):
        assert set(C.CHANNELS) == set(C.MEASUREMENTS)
        allowed, prob = C.CHANNELS[O.M_FAC]
        assert {0, 1, 2, 10, 11, 12} <= allowed
        assert prob <= allowed
