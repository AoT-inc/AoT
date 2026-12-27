# coding=utf-8
"""site_model.engine 의 순수 계산·입력 준비 시험 — COLMAP/OpenMVS 같은 외부 도구는 부르지 않는다.

기준값: WGS84 위도 1도·경도 1도 길이 (NGA TR8350.2): 적도 110,574 m / 111,320 m,
위도 45 deg 111,132 m / 78,847 m, 위도 60 deg 111,412 m / 55,800 m (허용 오차 0.1 %).
"""
import math
import os
import sys
from types import SimpleNamespace

import numpy as np
import pytest
from PIL import Image

from aot.utils.site_model import engine as E


@pytest.fixture(autouse=True)
def fresh_stats(monkeypatch):
    monkeypatch.setattr(E, 'STATS', {'stages': {}, 'warnings': [], 'warning_details': []})


# ------------------------------------------------------------ 위경도 -> 미터
@pytest.mark.parametrize('lat,m_lat,m_lon', [(0.0, 110574.0, 111320.0), (45.0, 111132.0, 78847.0),
                                              (60.0, 111412.0, 55800.0)])
def test_metres_per_degree_matches_wgs84_reference(lat, m_lat, m_lon):
    got_lat, got_lon = E.metres_per_degree(lat)
    assert got_lat == pytest.approx(m_lat, rel=1e-3)
    assert got_lon == pytest.approx(m_lon, rel=1e-3)


def test_metres_per_degree_is_symmetric_in_hemispheres_and_longitude_shrinks_to_pole():
    assert E.metres_per_degree(-37.5) == pytest.approx(E.metres_per_degree(37.5))
    lons = [E.metres_per_degree(l)[1] for l in (0, 30, 60, 89)]
    assert lons == sorted(lons, reverse=True) and lons[-1] < 2000


# ------------------------------------------------------------ EXIF GPS
def _jpeg(path, size=(40, 30), gps=None, color=(10, 20, 30), make=None):
    im = Image.new('RGB', size, color)
    ex = Image.Exif()
    if gps:
        g = ex.get_ifd(0x8825)
        for k, v in gps.items():
            g[k] = v
        ex[0x8825] = g
    if make:
        ex[272] = make
    im.save(str(path), 'JPEG', exif=ex)


def test_gps_of_reads_degrees_minutes_seconds_with_hemisphere_signs(tmp_path):
    p = tmp_path / 'a.jpg'
    _jpeg(p, gps={1: 'N', 2: (37.0, 33.0, 59.4), 3: 'E', 4: (126.0, 58.0, 40.0)})
    lat, lon = E.gps_of(str(p))
    assert lat == pytest.approx(37 + 33 / 60 + 59.4 / 3600)
    assert lon == pytest.approx(126 + 58 / 60 + 40 / 3600)
    q = tmp_path / 'b.jpg'
    _jpeg(q, gps={1: 'S', 2: (33.0, 52.0, 0.0), 3: 'W', 4: (70.0, 0.0, 0.0)})
    lat, lon = E.gps_of(str(q))
    assert lat < 0 and lon < 0 and lat == pytest.approx(-(33 + 52 / 60))


def test_gps_of_defaults_missing_hemisphere_refs_to_north_east(tmp_path):
    p = tmp_path / 'a.jpg'
    _jpeg(p, gps={2: (10.0, 0.0, 0.0), 4: (20.0, 0.0, 0.0)})
    assert E.gps_of(str(p)) == (10.0, 20.0)


def test_gps_of_none_without_gps_unreadable_file_or_null_island(tmp_path):
    plain = tmp_path / 'plain.jpg'
    _jpeg(plain)
    assert E.gps_of(str(plain)) is None
    assert E.gps_of(str(tmp_path / 'missing.jpg')) is None
    bad = tmp_path / 'bad.jpg'
    bad.write_bytes(b'not an image')
    assert E.gps_of(str(bad)) is None
    zero = tmp_path / 'zero.jpg'
    _jpeg(zero, gps={1: 'N', 2: (0.0, 0.0, 0.0), 3: 'E', 4: (0.0, 0.0, 0.0)})
    assert E.gps_of(str(zero)) is None            # (0, 0) 은 GPS 고정 실패의 전형이라 버린다
    partial = tmp_path / 'partial.jpg'
    _jpeg(partial, gps={1: 'N', 2: (10.0, 0.0, 0.0)})   # 경도 없음
    assert E.gps_of(str(partial)) is None


# ------------------------------------------------------------ 진행·경고·도구
def test_warn_records_each_code_once_but_keeps_every_detail():
    E.warn('few_placed', 'a')
    E.warn('few_placed', 'b')
    E.warn('unreadable_skipped', 'c')
    assert E.STATS['warnings'] == ['few_placed', 'unreadable_skipped']
    assert E.STATS['warning_details'] == ['few_placed: a', 'few_placed: b', 'unreadable_skipped: c']


def test_progress_emits_one_json_line_with_stage_percent_bounds(capsys):
    import json
    E.progress('sfm', 'start', images=12)
    msg = json.loads(capsys.readouterr().out.split('@@PROGRESS ', 1)[1])
    assert msg['stage'] == 'sfm' and msg['pct'] == 35 and msg['images'] == 12
    E.progress('sfm', 'done')
    assert json.loads(capsys.readouterr().out.split('@@PROGRESS ', 1)[1])['pct'] == 50


def test_stage_percent_ranges_are_contiguous_and_cover_zero_to_hundred():
    spans = sorted(E.STAGES.values())
    assert spans[0][0] == 0 and spans[-1][1] == 100
    for (a0, a1), (b0, b1) in zip(spans, spans[1:]):
        assert a1 == b0 and a0 < a1


def test_default_threads_is_a_positive_int():
    assert isinstance(E.default_threads(), int) and E.default_threads() >= 1


def test_default_threads_falls_back_to_cpu_count_off_linux(monkeypatch):
    monkeypatch.delattr(E.os, 'sched_getaffinity', raising=False)
    monkeypatch.setattr(E.os, 'cpu_count', lambda: 7)
    assert E.default_threads() == 7
    monkeypatch.setattr(E.os, 'cpu_count', lambda: None)
    assert E.default_threads() == 1


def test_tool_prefers_openmvs_bin_when_binary_exists(tmp_path, monkeypatch):
    (tmp_path / 'DensifyPointCloud').write_text('')
    monkeypatch.setenv('OPENMVS_BIN', str(tmp_path))
    assert E.tool('DensifyPointCloud') == str(tmp_path / 'DensifyPointCloud')
    assert E.tool('ReconstructMesh') == 'ReconstructMesh'          # 없으면 PATH 에 맡긴다


def test_run_accumulates_stage_stats_and_logs_the_command(tmp_path):
    E.run('features', [sys.executable, '-c', 'print("hello")'], str(tmp_path))
    E.run('features', [sys.executable, '-c', 'pass'], str(tmp_path))
    s = E.STATS['stages']['features']
    assert s['wall_s'] >= 0 and s['cpu_s'] >= 0 and s['peak_rss_mb'] > 0
    log = (tmp_path / 'features.log').read_text()
    assert 'hello' in log and log.count('$ ') == 2


def test_run_raises_tool_failed_with_exit_code_and_log_path(tmp_path):
    with pytest.raises(E.Fail) as ei:
        E.run('match', [sys.executable, '-c', 'import sys; sys.exit(3)'], str(tmp_path))
    assert ei.value.code == 'tool_failed'
    assert 'rc=3' in str(ei.value) and 'match.log' in str(ei.value)


def test_run_maps_sigkill_to_out_of_memory(tmp_path):
    with pytest.raises(E.Fail) as ei:
        E.run('densify', [sys.executable, '-c', 'import os, signal; os.kill(os.getpid(), signal.SIGKILL)'],
              str(tmp_path))
    assert ei.value.code == 'out_of_memory'


def test_run_honours_working_directory(tmp_path):
    wd = tmp_path / 'wd'
    wd.mkdir()
    E.run('x', [sys.executable, '-c', 'open("made.txt","w").write("1")'], str(tmp_path), cwd=str(wd))
    assert (wd / 'made.txt').exists()


# ------------------------------------------------------------ 파노라마 절단
def _equirect(w=400, h=200):
    """경도 방향으로 색이 변하는 파노라마: 열 u 의 파랑값 = 경도(0..255)."""
    img = np.zeros((h, w, 3), np.uint8)
    img[:, :, 0] = (np.arange(w) * 255 // (w - 1))[None, :]
    return img


def test_pano_view_focal_length_follows_field_of_view():
    _view, f = E.pano_view(_equirect(), 0.0, 200, 150, 90.0)
    assert f == pytest.approx(100.0)                                 # (w/2)/tan(45 deg)
    _view, f60 = E.pano_view(_equirect(), 0.0, 200, 150, 60.0)
    assert f60 == pytest.approx(100.0 / math.tan(math.radians(30)))


def test_pano_view_centre_pixel_samples_the_requested_yaw():
    pano = _equirect(720, 360)
    # 파노라마 중앙 열 = 경도 0 = yaw 0 이 바라보는 방향. 값은 대략 중간(127).
    v0, _ = E.pano_view(pano, 0.0, 100, 100, 90.0)
    assert abs(int(v0[50, 50, 0]) - 127) <= 3
    # yaw +90 -> 경도 +90 -> 열 비율 0.75 -> 값 약 191
    v90, _ = E.pano_view(pano, 90.0, 100, 100, 90.0)
    assert abs(int(v90[50, 50, 0]) - 191) <= 4
    # yaw -90 -> 비율 0.25 -> 약 64
    vm, _ = E.pano_view(pano, -90.0, 100, 100, 90.0)
    assert abs(int(vm[50, 50, 0]) - 64) <= 4


def test_pano_view_wraps_around_the_seam_without_a_black_gap():
    pano = np.full((200, 400, 3), 200, np.uint8)
    view, _ = E.pano_view(pano, 180.0, 120, 90, 100.0)               # 이음매(경도 +-180) 한가운데
    assert view.shape == (90, 120, 3) and int(view.min()) == 200


def test_pano_view_horizon_stays_in_the_middle_row_for_pitch_zero():
    pano = np.zeros((200, 400, 3), np.uint8)
    pano[:100, :, 1] = 255                                           # 위 반구 = 초록
    view, _ = E.pano_view(pano, 33.0, 80, 60, 90.0)
    assert view[10, 40, 1] == 255 and view[50, 40, 1] == 0


# ------------------------------------------------------------ 유사 변환
def _transform(src, s, theta, t):
    c, sn = math.cos(theta), math.sin(theta)
    R = np.array([[c, -sn], [sn, c]])
    return s * (R @ np.asarray(src, float).T).T + np.asarray(t, float)


def test_fit_similarity_recovers_scale_rotation_translation_exactly():
    src = [[0, 0], [10, 0], [10, 5], [2, 8], [-3, 4], [6, -7]]
    dst = _transform(src, 2.5, math.radians(30), [100.0, -40.0])
    s, theta, t, rmse = E.fit_similarity_2d(src, dst)
    assert s == pytest.approx(2.5, abs=1e-9)
    assert theta == pytest.approx(math.radians(30), abs=1e-9)
    assert t == pytest.approx([100.0, -40.0], abs=1e-8)
    assert rmse == pytest.approx(0.0, abs=1e-8)


def test_fit_similarity_reports_residual_for_noisy_correspondences():
    rng = np.random.default_rng(0)
    src = rng.uniform(-50, 50, size=(30, 2))
    dst = _transform(src, 1.2, math.radians(-75), [5.0, 9.0]) + rng.normal(0, 0.5, size=(30, 2))
    s, theta, t, rmse = E.fit_similarity_2d(src, dst)
    assert s == pytest.approx(1.2, rel=0.02)
    assert theta == pytest.approx(math.radians(-75), abs=0.02)
    assert 0.3 < rmse < 0.9                                           # 주입한 잡음(sigma 0.5 x sqrt2)과 같은 크기


def test_fit_similarity_never_returns_a_reflection():
    src = np.array([[0, 0], [4, 0], [4, 3], [0, 3.0]])
    mirrored = src * np.array([-1.0, 1.0])
    s, theta, _t, rmse = E.fit_similarity_2d(src, mirrored)
    assert s > 0 and rmse > 0.1                                       # 거울상은 맞출 수 없고 오차로 드러난다


# ------------------------------------------------------------ 중력·카메라 높이
def _pose(right, down, fwd):
    return (np.array([right, down, fwd], float), np.zeros(3))


def test_gravity_from_cameras_panning_around_a_vertical_axis():
    poses = {}
    for k in range(12):
        phi = 2 * math.pi * k / 12
        poses['i%d' % k] = _pose((math.cos(phi), math.sin(phi), 0), (0, 0, -1), (-math.sin(phi), math.cos(phi), 0))
    up = E.gravity(poses)
    assert up == pytest.approx([0, 0, 1], abs=1e-9)


def test_gravity_sign_is_fixed_by_which_way_the_cameras_look_down():
    # 같은 배치를 위아래 뒤집은 세계 — up 은 -z
    poses = {}
    for k in range(12):
        phi = 2 * math.pi * k / 12
        poses['i%d' % k] = _pose((math.cos(phi), math.sin(phi), 0), (0, 0, 1), (math.sin(phi), -math.cos(phi), 0))
    assert E.gravity(poses) == pytest.approx([0, 0, -1], abs=1e-9)


def test_gravity_with_parallel_cameras_uses_the_mean_down_direction():
    same = _pose((1, 0, 0), (0, -1, 0), (0, 0, 1))
    up = E.gravity({'a': same, 'b': same, 'c': same})
    assert up == pytest.approx([0, 1, 0], abs=1e-9) and np.linalg.norm(up) == pytest.approx(1.0)


def test_camera_height_is_median_clearance_over_the_surface_below():
    xs, zs = np.meshgrid(np.linspace(-10, 10, 41), np.linspace(-10, 10, 41))
    verts = np.column_stack([xs.ravel(), np.zeros(xs.size), zs.ravel()])        # y=0 평지
    cams = np.array([[-5, 1.6, 0], [0, 1.6, 0], [5, 1.7, 0], [0, 1.5, 5]], float)
    assert E.camera_height(cams, verts, ground=0.0) == pytest.approx(1.6, abs=1e-6)


def test_camera_height_falls_back_to_ground_reference_when_surface_is_sparse():
    verts = np.array([[100.0, 0.0, 100.0]] * 50)                                # 카메라 근처에 점이 없다
    cams = np.array([[0, 2.0, 0], [1, 2.2, 1], [2, 1.8, 0]], float)
    assert E.camera_height(cams, verts, ground=0.5) == pytest.approx(2.0 - 0.5)


# ------------------------------------------------------------ images.txt
def test_read_poses_converts_quaternion_to_rotation_and_camera_centre(tmp_path):
    f = tmp_path / 'images.txt'
    c = math.cos(math.pi / 4)
    f.write_text('# header\n# more\n'
                 '1 1 0 0 0 1 2 3 1 cam0/a.jpg\n0 0 -1\n'
                 '2 %.12f 0 %.12f 0 0 0 5 1 cam0/b.jpg\n0 0 -1\n' % (c, c))
    poses = E.read_poses(str(f))
    R, centre = poses['cam0/a.jpg']
    assert np.allclose(R, np.eye(3)) and np.allclose(centre, [-1, -2, -3])
    R2, centre2 = poses['cam0/b.jpg']
    assert np.allclose(R2 @ R2.T, np.eye(3)) and np.linalg.det(R2) == pytest.approx(1.0)
    assert np.allclose(R2, [[0, 0, 1], [0, 1, 0], [-1, 0, 0]], atol=1e-9)        # y 축 90 도
    assert np.allclose(centre2, -R2.T @ np.array([0, 0, 5]))


def test_read_poses_empty_when_only_comments(tmp_path):
    f = tmp_path / 'images.txt'
    f.write_text('# only\n# comments\n')
    assert E.read_poses(str(f)) == {}


# ------------------------------------------------------------ 입력 준비
def _args(photos, **kw):
    base = dict(photos=str(photos), pano_view_px=64, pano_views=4, max_px=100)
    base.update(kw)
    return SimpleNamespace(**base)


def _make_photos(root, n=9, **kw):
    for i in range(n):
        _jpeg(root / ('p%02d.jpg' % i), size=(160, 120), make='AoTCam', **kw)


def test_prepare_converts_photos_downscales_and_groups_by_camera(tmp_path):
    photos, out = tmp_path / 'in', tmp_path / 'out'
    photos.mkdir()
    out.mkdir()
    _make_photos(photos)
    recs = E.prepare(_args(photos), str(out))
    assert len(recs) == 9 and {r['kind'] for r in recs} == {'photo'}
    assert {r['name'].split('/')[0] for r in recs} == {'cam00'}
    im = Image.open(out / recs[0]['name'])
    assert max(im.size) == 100                                         # max_px 로 줄였다
    assert E.STATS['inputs']['photo'] == 9 and E.STATS['inputs']['sfm_images'] == 9
    assert E.STATS['inputs']['with_gps'] == 0


def test_prepare_separates_camera_models_into_groups(tmp_path):
    photos, out = tmp_path / 'in', tmp_path / 'out'
    photos.mkdir()
    out.mkdir()
    _make_photos(photos, n=5)
    for i in range(4):
        _jpeg(photos / ('q%02d.jpg' % i), size=(160, 120), make='OtherCam')
    recs = E.prepare(_args(photos), str(out))
    assert {r['name'].split('/')[0] for r in recs} == {'cam00', 'cam01'}


def test_prepare_cuts_panoramas_into_overlapping_pinhole_views(tmp_path):
    photos, out = tmp_path / 'in', tmp_path / 'out'
    (photos / 'pano').mkdir(parents=True)
    out.mkdir()
    Image.new('RGB', (2000, 1000), (50, 60, 70)).save(photos / 'pano' / 'a.jpg')
    Image.new('RGB', (2000, 1000), (50, 60, 70)).save(photos / 'pano' / 'b.jpg')
    recs = E.prepare(_args(photos, pano_views=4), str(out))
    assert len(recs) == 8 and {r['kind'] for r in recs} == {'pano'}
    assert all(r['size'] == (64, 48) and r['f'] == pytest.approx(32.0) for r in recs)
    assert sorted(r['yaw'] for r in recs if r['station'] == recs[0]['station']) == [0, 1, 2, 3]
    assert E.STATS['inputs']['pano'] == 2


def test_prepare_treats_a_large_two_to_one_image_without_folder_as_panorama(tmp_path):
    photos, out = tmp_path / 'in', tmp_path / 'out'
    photos.mkdir()
    out.mkdir()
    Image.new('RGB', (2000, 1000), (1, 2, 3)).save(photos / 'sphere.jpg')
    Image.new('RGB', (2000, 1000), (1, 2, 3)).save(photos / 'sphere2.jpg')
    recs = E.prepare(_args(photos, pano_views=4), str(out))
    assert {r['kind'] for r in recs} == {'pano'}


def test_prepare_skips_non_panorama_in_pano_folder_and_unreadable_files(tmp_path):
    photos, out = tmp_path / 'in', tmp_path / 'out'
    (photos / 'pano').mkdir(parents=True)
    out.mkdir()
    _make_photos(photos, n=9)
    _jpeg(photos / 'pano' / 'flat.jpg', size=(160, 120))
    (photos / 'broken.jpg').write_bytes(b'garbage')
    (photos / '.hidden.jpg').write_bytes(b'ignored')
    (photos / 'notes.txt').write_text('x')
    recs = E.prepare(_args(photos), str(out))
    assert len(recs) == 9
    assert E.STATS['inputs']['skipped'] == 2
    assert E.STATS['warnings'] == ['unreadable_skipped']
    assert E.STATS['inputs']['files'] == 11                             # 숨김 파일·비이미지는 세지 않는다


def test_prepare_counts_gps_and_keeps_it_on_the_record(tmp_path):
    photos, out = tmp_path / 'in', tmp_path / 'out'
    photos.mkdir()
    out.mkdir()
    gps = {1: 'N', 2: (37.0, 30.0, 0.0), 3: 'E', 4: (127.0, 0.0, 0.0)}
    _make_photos(photos, n=8, gps=gps)
    recs = E.prepare(_args(photos), str(out))
    assert all(r['gps'] == (37.5, 127.0) for r in recs)
    assert E.STATS['inputs']['with_gps'] == 8


def test_prepare_fails_with_codes_for_empty_and_too_small_inputs(tmp_path):
    photos, out = tmp_path / 'in', tmp_path / 'out'
    photos.mkdir()
    out.mkdir()
    with pytest.raises(E.Fail) as ei:
        E.prepare(_args(photos), str(out))
    assert ei.value.code == 'no_images'
    _make_photos(photos, n=7)
    with pytest.raises(E.Fail) as ei:
        E.prepare(_args(photos), str(out))
    assert ei.value.code == 'too_few_images' and 'have 7' in str(ei.value)
    _jpeg(photos / 'extra.jpg', size=(160, 120), make='AoTCam')
    assert len(E.prepare(_args(photos), str(out))) == 8                  # 정확히 8장은 통과


# ------------------------------------------------------------ 짝 고르기
def _recs(n, kind='photo', gps=False, base=0):
    out = []
    for i in range(n):
        out.append({'name': 'cam00/p%04d.jpg' % (base + i), 'kind': kind, 'station': base + i,
                    'gps': (37.0 + 0.0001 * i, 127.0) if gps else None})
    return out


def _pair_args(**kw):
    base = dict(exhaustive_max=10, photo_neighbours=2, pano_neighbours=2)
    base.update(kw)
    return SimpleNamespace(**base)


def test_pair_list_is_none_when_exhaustive_matching_is_affordable():
    assert E.pair_list(_recs(10), _pair_args()) is None
    assert E.pair_list(_recs(11), _pair_args()) is not None


def test_pair_list_with_gps_pairs_each_view_with_its_nearest_stations():
    recs = _recs(12, gps=True)
    pairs = E.pair_list(recs, _pair_args(photo_neighbours=2))
    names = [r['name'] for r in recs]
    assert (names[5], names[6]) in pairs and (names[4], names[5]) in pairs
    assert (names[0], names[11]) not in pairs                           # 먼 짝은 제외
    assert all(a < b for a, b in pairs) and pairs == sorted(set(pairs))


def test_pair_list_without_gps_uses_sequence_neighbours_plus_loop_closure():
    recs = _recs(20)
    pairs = set(E.pair_list(recs, _pair_args(photo_neighbours=2)))
    names = [r['name'] for r in recs]
    assert (names[3], names[4]) in pairs
    assert (names[0], names[18]) in pairs                               # 6 칸마다 닫는 고리 (0, 6, 12, 18)
    assert (names[1], names[18]) not in pairs                           # 고리는 6 의 배수 역만


def test_pair_list_links_neighbouring_yaw_views_of_one_panorama_cyclically():
    recs = []
    for st in range(6):
        for k in range(4):
            recs.append({'name': 's%d/v%d.jpg' % (st, k), 'kind': 'pano', 'station': st, 'yaw': k, 'gps': None})
    pairs = set(E.pair_list(recs, _pair_args(exhaustive_max=5, pano_neighbours=2)))
    for k in range(4):
        a, b = 's0/v%d.jpg' % k, 's0/v%d.jpg' % ((k + 1) % 4)
        assert tuple(sorted((a, b))) in pairs
