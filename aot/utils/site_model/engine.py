# coding=utf-8
"""
Site model engine: a folder of site photos -> site.glb (+ site.placement.json), CPU only.

    python -m aot.utils.site_model.engine <photos_dir> <out_dir> [options]

Needs COLMAP 3.10 and the four OpenMVS 2.4.0 tools (on PATH or in
$OPENMVS_BIN) plus numpy, opencv, trimesh and pillow. The engine is an optional
install; availability is checked by ``capability.py``.

Input kinds come from the first folder level (``walk/``, ``pano/``, ``drone/``).
Without those folders a 2:1 image of at least 2000 px is treated as a panorama.

Protocol: lines starting with ``@@PROGRESS `` carry one JSON object each, the
last line is ``@@RESULT {...}``. Statistics go to <out_dir>/stats.json (warnings
are codes). Work files are deleted unless --keep-work.

@phase active
@stability experimental
"""
import argparse
import io
import json
import math
import os
import shutil
import subprocess
import sys
import threading
import time

import cv2
import numpy as np
import trimesh
from PIL import Image, ImageOps

EARTH_A = 6378137.0
EARTH_E2 = 6.69437999014e-3
IMAGE_EXT = ('.jpg', '.jpeg', '.png')
# name -> (share of the bar at stage start, at stage end)
STAGES = {
    'prepare': (0, 3), 'features': (3, 10), 'match': (10, 35), 'sfm': (35, 50),
    'undistort': (50, 52), 'densify': (52, 80), 'mesh': (80, 86),
    'texture': (86, 97), 'export': (97, 100),
}
STATS = {'stages': {}, 'warnings': [], 'warning_details': []}
T0 = time.time()


def warn(code, detail):
    if code not in STATS['warnings']:
        STATS['warnings'].append(code)
    STATS['warning_details'].append('%s: %s' % (code, detail))


def default_threads():
    try:
        return len(os.sched_getaffinity(0))
    except AttributeError:  # not Linux
        return os.cpu_count() or 1


def progress(stage, state, **extra):
    lo, hi = STAGES[stage]
    msg = {'stage': stage, 'state': state, 'pct': hi if state == 'done' else lo,
           'elapsed_s': round(time.time() - T0, 1)}
    msg.update(extra)
    print('@@PROGRESS ' + json.dumps(msg), flush=True)


class Fail(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def tool(name):
    d = os.environ.get('OPENMVS_BIN', '/usr/local/bin/OpenMVS')
    p = os.path.join(d, name)
    return p if os.path.exists(p) else name


def run(stage, cmd, log_dir, cwd=None):
    """Run one external command; add its wall/CPU time and peak RSS to the stage."""
    log = os.path.join(log_dir, '%s.log' % stage)
    start = time.time()
    with open(log, 'ab') as fh:
        fh.write(('\n$ %s\n' % ' '.join(cmd)).encode())
        fh.flush()
        proc = subprocess.Popen(cmd, stdout=fh, stderr=subprocess.STDOUT, cwd=cwd)
        _, status, ru = os.wait4(proc.pid, 0)
        proc.returncode = os.waitstatus_to_exitcode(status)
    s = STATS['stages'].setdefault(stage, {'wall_s': 0.0, 'cpu_s': 0.0, 'peak_rss_mb': 0})
    wall = time.time() - start
    s['wall_s'] = round(s['wall_s'] + wall, 1)
    s['cpu_s'] = round(s['cpu_s'] + ru.ru_utime + ru.ru_stime, 1)
    s['peak_rss_mb'] = max(s['peak_rss_mb'], int(ru.ru_maxrss / 1024))
    if proc.returncode != 0:
        code = 'out_of_memory' if proc.returncode == -9 else 'tool_failed'
        raise Fail(code, '%s failed (rc=%s), see %s' % (os.path.basename(cmd[0]), proc.returncode, log))


# ---------------------------------------------------------------- input -------

def gps_of(path):
    try:
        g = Image.open(path).getexif().get_ifd(0x8825)
    except Exception:
        return None
    if not g or 2 not in g or 4 not in g:
        return None

    def deg(v, ref):
        d = float(v[0]) + float(v[1]) / 60.0 + float(v[2]) / 3600.0
        return -d if ref in ('S', 'W') else d
    try:
        lat, lon = deg(g[2], g.get(1, 'N')), deg(g[4], g.get(3, 'E'))
    except Exception:
        return None
    if not (math.isfinite(lat) and math.isfinite(lon)) or (lat == 0 and lon == 0):
        return None
    return lat, lon


def metres_per_degree(lat):
    s = math.sin(math.radians(lat))
    w = math.sqrt(1.0 - EARTH_E2 * s * s)
    return (math.radians(1.0) * EARTH_A * (1.0 - EARTH_E2) / (w ** 3),
            math.radians(1.0) * EARTH_A * math.cos(math.radians(lat)) / w)


def pano_view(img, yaw_deg, width, height, hfov_deg):
    """Pinhole view (pitch 0) cut out of an equirectangular image."""
    f = (width / 2.0) / math.tan(math.radians(hfov_deg) / 2.0)
    x = (np.arange(width, dtype=np.float32) + 0.5 - width / 2.0) / f
    y = (np.arange(height, dtype=np.float32) + 0.5 - height / 2.0) / f
    xx, yy = np.meshgrid(x, y)
    yaw = math.radians(yaw_deg)
    dx = xx * math.cos(yaw) + math.sin(yaw)
    dz = -xx * math.sin(yaw) + math.cos(yaw)
    lon = np.arctan2(dx, dz)
    lat = np.arctan2(-yy, np.sqrt(dx * dx + dz * dz))
    ph, pw = img.shape[:2]
    u = ((lon / (2 * math.pi) + 0.5) * pw - 0.5).astype(np.float32)
    v = ((0.5 - lat / math.pi) * ph - 0.5).astype(np.float32)
    return cv2.remap(img, u, v, cv2.INTER_LINEAR, borderMode=cv2.BORDER_WRAP), f


def prepare(args, img_dir):
    """Copy/convert inputs into img_dir. Returns a list of image records."""
    files = sorted(os.path.join(r, n) for r, _, ns in os.walk(args.photos) for n in ns
                   if n.lower().endswith(IMAGE_EXT) and not n.startswith('.'))
    if not files:
        raise Fail('no_images', 'no jpg/png in %s' % args.photos)
    records, groups, sources = [], {}, {'photo': 0, 'pano': 0, 'skipped': 0}
    for index, path in enumerate(files):
        try:
            im = Image.open(path)
            exif = im.getexif()
            gps = gps_of(path)
            im = ImageOps.exif_transpose(im).convert('RGB')
        except Exception as e:
            warn('unreadable_skipped', '%s (%s)' % (os.path.basename(path), e))
            sources['skipped'] += 1
            continue
        w, h = im.size
        source = os.path.relpath(path, args.photos)
        folder_kind = source.split(os.sep)[0] if os.sep in source else None
        panorama_shape = w >= 2000 and abs(w - 2 * h) <= 0.01 * w
        if folder_kind == 'pano' and not panorama_shape:
            warn('unreadable_skipped', '%s is not a 2:1 panorama' % source)
            sources['skipped'] += 1
            continue
        if panorama_shape and folder_kind in (None, 'pano'):
            sources['pano'] += 1
            bgr = cv2.cvtColor(np.asarray(im), cv2.COLOR_RGB2BGR)
            vw, vh = args.pano_view_px, args.pano_view_px * 3 // 4
            os.makedirs(os.path.join(img_dir, 'pano'), exist_ok=True)
            for k in range(args.pano_views):
                view, f = pano_view(bgr, k * 360.0 / args.pano_views, vw, vh, 90.0)
                name = 'pano/p%04d_%d.jpg' % (index, k)
                cv2.imwrite(os.path.join(img_dir, name), view, [cv2.IMWRITE_JPEG_QUALITY, 92])
                records.append({'name': name, 'source': source,
                                'kind': 'pano', 'station': index, 'yaw': k,
                                'gps': gps, 'f': f, 'size': (vw, vh)})
            continue
        sources['photo'] += 1
        key = (str(exif.get(272, '')).strip(), w, h, str(exif.get_ifd(0x8769).get(37386, '')))
        folder = 'cam%02d' % groups.setdefault(key, len(groups))
        os.makedirs(os.path.join(img_dir, folder), exist_ok=True)
        name = '%s/p%04d.jpg' % (folder, index)
        if max(w, h) > args.max_px:
            r = args.max_px / max(w, h)
            im = im.resize((round(w * r), round(h * r)), Image.LANCZOS)
        out = Image.Exif()  # keep only what COLMAP reads for the focal length
        for tag in (271, 272):
            if tag in exif:
                out[tag] = exif[tag]
        sub = exif.get_ifd(0x8769)
        keep = {k: sub[k] for k in (37386, 41989) if k in sub}
        if keep:
            out[0x8769] = keep
        im.save(os.path.join(img_dir, name), 'JPEG', quality=92, exif=out)
        records.append({'name': name, 'source': source,
                        'kind': 'photo', 'station': index, 'gps': gps})
    STATS['inputs'] = dict(sources, files=len(files), sfm_images=len(records),
                           with_gps=sum(1 for r in records if r['gps']))
    if len(records) < 8:
        raise Fail('too_few_images', 'need at least 8 usable views, have %d' % len(records))
    return records


# ---------------------------------------------------------------- SfM ---------

def pair_list(records, args):
    """Image pairs to match, or None for exhaustive matching."""
    n = len(records)
    if n <= args.exhaustive_max:
        return None
    stations = {}
    for r in records:
        stations.setdefault(r['station'], []).append(r)
    ids = sorted(stations)
    gps = {s: stations[s][0]['gps'] for s in ids}
    near = {}
    if all(gps.values()):
        lat0 = sum(g[0] for g in gps.values()) / len(gps)
        mn, me = metres_per_degree(lat0)
        pos = np.array([[gps[s][1] * me, gps[s][0] * mn] for s in ids])
        for i, s in enumerate(ids):
            order = np.argsort(((pos - pos[i]) ** 2).sum(1))
            k = args.pano_neighbours if stations[s][0]['kind'] == 'pano' else args.photo_neighbours
            near[s] = [ids[j] for j in order[1:k + 1]]
    else:
        for i, s in enumerate(ids):
            k = args.pano_neighbours if stations[s][0]['kind'] == 'pano' else args.photo_neighbours
            near[s] = [ids[j] for j in range(max(0, i - k // 2), min(len(ids), i + k // 2 + 1)) if j != i]
            if i % 6 == 0:  # coarse loop closure
                near[s] += [ids[j] for j in range(0, len(ids), 6) if j != i]
    pairs = set()
    for s in ids:
        for t in near[s]:
            for a in stations[s]:
                for b in stations[t]:
                    pairs.add(tuple(sorted((a['name'], b['name']))))
        views = stations[s]
        if len(views) > 1:  # neighbouring yaws of one panorama
            for k in range(len(views)):
                pairs.add(tuple(sorted((views[k]['name'], views[(k + 1) % len(views)]['name']))))
    return sorted(pairs)


def sfm(args, records, work, img_dir, logs):
    db = os.path.join(work, 'db.db')
    th = str(args.threads)
    progress('features', 'start', images=len(records))
    for kind in ('photo', 'pano'):
        names = [r['name'] for r in records if r['kind'] == kind]
        if not names:
            continue
        lst = os.path.join(work, '%s.txt' % kind)
        open(lst, 'w').write('\n'.join(names) + '\n')
        cmd = ['colmap', 'feature_extractor', '--database_path', db, '--image_path', img_dir,
               '--image_list_path', lst, '--SiftExtraction.use_gpu', '0',
               '--SiftExtraction.num_threads', th,
               '--SiftExtraction.max_num_features', str(args.features)]
        if kind == 'pano':
            r = next(r for r in records if r['kind'] == 'pano')
            w, h = r['size']
            cmd += ['--ImageReader.single_camera', '1', '--ImageReader.camera_model', 'PINHOLE',
                    '--ImageReader.camera_params', '%f,%f,%f,%f' % (r['f'], r['f'], w / 2, h / 2)]
        else:
            cmd += ['--ImageReader.single_camera_per_folder', '1',
                    '--ImageReader.camera_model', 'SIMPLE_RADIAL']
        run('features', cmd, logs)
    progress('features', 'done')

    pairs = pair_list(records, args)
    n = len(records)
    count = n * (n - 1) // 2 if pairs is None else len(pairs)
    progress('match', 'start', pairs=count, mode='exhaustive' if pairs is None else 'neighbours')
    common = ['--database_path', db, '--SiftMatching.use_gpu', '0', '--SiftMatching.num_threads', th]
    if pairs is None:
        run('match', ['colmap', 'exhaustive_matcher'] + common, logs)
    else:
        lst = os.path.join(work, 'pairs.txt')
        open(lst, 'w').write(''.join('%s %s\n' % p for p in pairs))
        run('match', ['colmap', 'matches_importer', '--match_list_path', lst,
                      '--match_type', 'pairs'] + common, logs)
    STATS['pairs'] = count
    progress('match', 'done')

    progress('sfm', 'start')
    sparse = os.path.join(work, 'sparse')
    os.makedirs(sparse, exist_ok=True)
    cmd = ['colmap', 'mapper', '--database_path', db, '--image_path', img_dir, '--output_path', sparse,
           '--Mapper.num_threads', th, '--Mapper.ba_global_function_tolerance', '1e-6']
    if all(r['kind'] == 'pano' for r in records):
        cmd += ['--Mapper.ba_refine_focal_length', '0', '--Mapper.ba_refine_extra_params', '0']
    run('sfm', cmd, logs)
    models = []
    for d in sorted(os.listdir(sparse)):
        txt = os.path.join(work, 'txt', d)
        os.makedirs(txt, exist_ok=True)
        run('sfm', ['colmap', 'model_converter', '--input_path', os.path.join(sparse, d),
                    '--output_path', txt, '--output_type', 'TXT'], logs)
        models.append((read_poses(os.path.join(txt, 'images.txt')), os.path.join(sparse, d), txt))
    if not models:
        raise Fail('sfm_failed', 'no camera could be placed: the photos do not overlap enough')
    poses, model_dir, txt = max(models, key=lambda m: len(m[0]))
    st_all = {r['station'] for r in records}
    st_reg = {r['station'] for r in records if r['name'] in poses}
    STATS['sfm'] = {'models': len(models), 'registered': len(poses), 'images': len(records),
                    'registered_inputs': len(st_reg), 'inputs': len(st_all),
                    'sparse_points': sum(1 for ln in open(os.path.join(txt, 'points3D.txt'))
                                         if not ln.startswith('#'))}
    progress('sfm', 'done', **STATS['sfm'])
    if len(models) > 1:
        warn('group_dropped', 'photos split into %d groups; only the largest is used' % len(models))
    if len(st_reg) < max(5, 0.3 * len(st_all)):
        warn('few_placed', 'only %d of %d inputs placed' % (len(st_reg), len(st_all)))
    return poses, model_dir


def read_poses(path):
    """images.txt -> {name: (R world->cam, centre)}."""
    poses = {}
    lines = [ln for ln in open(path) if not ln.startswith('#')]
    for ln in lines[::2]:
        p = ln.split()
        w, x, y, z = map(float, p[1:5])
        t = np.array(list(map(float, p[5:8])))
        R = np.array([
            [1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
            [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
            [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)]])
        poses[p[9]] = (R, -R.T @ t)
    return poses


# ---------------------------------------------------------------- MVS ---------

def mvs(args, work, img_dir, model_dir, logs):
    und = os.path.join(work, 'undist')
    m = os.path.join(work, 'mvs')
    os.makedirs(m, exist_ok=True)
    th = str(args.threads)
    progress('undistort', 'start')
    run('undistort', ['colmap', 'image_undistorter', '--image_path', img_dir, '--input_path', model_dir,
                      '--output_path', und, '--output_type', 'COLMAP',
                      '--max_image_size', str(args.max_px)], logs)
    run('undistort', [tool('InterfaceCOLMAP'), '-i', und, '-o', os.path.join(m, 'scene.mvs'),
                      '--image-folder', os.path.join(und, 'images'), '-w', m], logs)
    progress('undistort', 'done')

    common = ['-w', m, '--max-threads', th]
    scene = 'scene.mvs'
    if args.dense:
        progress('densify', 'start')
        run('densify', [tool('DensifyPointCloud'), scene, '-o', 'dense.mvs',
                        '--resolution-level', str(args.resolution_level),
                        '--max-resolution', str(args.max_px),
                        '--number-views', str(args.number_views)] + common, logs, cwd=m)
        scene = 'dense.mvs'
        progress('densify', 'done')

    progress('mesh', 'start')
    cmd = [tool('ReconstructMesh'), scene, '-o', 'mesh.ply'] + common
    if os.path.exists(os.path.join(m, 'dense.ply')) and args.dense:
        cmd += ['-p', 'dense.ply']
    run('mesh', cmd, logs, cwd=m)
    mesh_ply = os.path.join(m, 'mesh.ply')
    if not os.path.exists(mesh_ply):
        raise Fail('mesh_failed', 'no surface was produced')
    raw = trimesh.load(mesh_ply, process=False)
    STATS['mesh_raw'] = {'vertices': len(raw.vertices), 'faces': len(raw.faces)}
    progress('mesh', 'done', **STATS['mesh_raw'])
    return m, scene, raw


# ---------------------------------------------------------------- frame -------

def fit_similarity_2d(src, dst):
    src, dst = np.asarray(src, float), np.asarray(dst, float)
    ms, md = src.mean(0), dst.mean(0)
    a, b = src - ms, dst - md
    u, d, vt = np.linalg.svd(b.T @ a / len(src))
    sign = np.diag([1.0, np.sign(np.linalg.det(u) * np.linalg.det(vt))])
    rot = u @ sign @ vt
    s = np.trace(np.diag(d) @ sign) / a.var(0).sum()
    t = md - s * rot @ ms
    res = dst - (s * (rot @ src.T).T + t)
    return s, math.atan2(rot[1, 0], rot[0, 0]), t, float(np.sqrt((res ** 2).sum(1).mean()))


def gravity(poses):
    """Unit 'up' in the SfM frame, from how the cameras were held."""
    R = [p[0] for p in poses.values()]
    right = np.array([r[0] for r in R])
    down = np.array([r[1] for r in R]).mean(0)
    fwd = np.array([r[2] for r in R]).mean(0)
    _, s, vt = np.linalg.svd(right, full_matrices=False)
    if s[1] > 0.2 * s[0]:
        up = vt[2]                      # camera x axes lie in the horizontal plane
        if up @ -(down + fwd) < 0:
            up = -up
    else:
        up = -down
    return up / np.linalg.norm(up)


def camera_height(cams, verts, ground):
    """Median height of the cameras over the surface straight below them (SfM units)."""
    span = np.ptp(cams[:, [0, 2]], axis=0)
    radius = 0.05 * max(float(np.hypot(*span)), 1e-6)
    heights = []
    sample = verts[::max(1, len(verts) // 200000)]
    for c in cams:
        near = sample[(np.hypot(sample[:, 0] - c[0], sample[:, 2] - c[2]) < radius) & (sample[:, 1] < c[1])]
        if len(near) >= 20:
            heights.append(c[1] - np.median(near[:, 1]))
    if len(heights) >= max(3, len(cams) // 3):
        return float(np.median(heights))
    return float(np.median(cams[:, 1]) - ground)


def world_frame(args, records, poses, vertices):
    """4x4 SfM -> model frame (+X east, +Y up, +Z south, metres) and the placement."""
    up = gravity(poses)
    a = np.array([1.0, 0, 0]) if abs(up[0]) < 0.9 else np.array([0, 0, 1.0])
    x = a - up * (a @ up)
    x /= np.linalg.norm(x)
    z = np.cross(x, up)
    R = np.vstack([x, up, z])
    by_name = {r['name']: r for r in records}
    # one camera position per input file (pano views share theirs)
    st = {}
    for name, (_, c) in poses.items():
        st.setdefault(by_name[name]['station'], []).append(R @ c)
    cams = {s: np.mean(v, axis=0) for s, v in st.items()}
    gps = {r['station']: r['gps'] for r in records if r['gps'] and r['station'] in cams}
    place, scale, theta, info = None, None, 0.0, {}
    if len(gps) >= 3:
        lat0 = sum(g[0] for g in gps.values()) / len(gps)
        lon0 = sum(g[1] for g in gps.values()) / len(gps)
        mn, me = metres_per_degree(lat0)
        src = [(cams[s][0], -cams[s][2]) for s in gps]
        dst = [((g[1] - lon0) * me, (g[0] - lat0) * mn) for g in gps.values()]
        spread = float(np.sqrt(np.var(np.array(dst), axis=0).sum()))
        s2, th, t, rmse = fit_similarity_2d(src, dst)
        info = {'gps_inputs': len(gps), 'gps_spread_m': round(spread, 2), 'rmse_m': round(rmse, 2)}
        if spread > 3.0 and rmse < 0.5 * spread and s2 > 0:
            scale, theta = float(s2), th
            info['scale_source'] = 'gps'
        else:
            warn('gps_rejected', 'GPS too weak to scale the model (spread %.1f m, error %.1f m)'
                 % (spread, rmse))
    v = vertices @ R.T
    cam_arr = np.array(list(cams.values()))
    ground = float(np.percentile(v[:, 1], 5))
    if scale is None:
        h = camera_height(cam_arr, v, ground)
        if h <= 0:
            h = float(np.ptp(cam_arr, axis=0).max()) * 0.2 or 1.0
        scale = args.camera_height / h
        info['scale_source'] = 'assumed_camera_height'
        warn('scale_guessed', 'scale assumes cameras %.1f m above the ground' % args.camera_height)
    c, s = math.cos(theta), math.sin(theta)
    # theta turns (east, north) = (x, -z) counter-clockwise, i.e. about +Y
    Ry = np.array([[c, 0, s], [0, 1, 0], [-s, 0, c]])
    rot = Ry @ R
    centre = np.median(cam_arr, axis=0)
    centre[1] = ground
    shift = scale * (Ry @ centre)
    M = np.eye(4)
    M[:3, :3] = scale * rot
    M[:3, 3] = -shift
    if info.get('scale_source') == 'gps':
        en = np.array([shift[0], -shift[2]]) + t
        place = {'origin_lat': float(lat0 + en[1] / mn), 'origin_lon': float(lon0 + en[0] / me),
                 'heading': 0.0, 'altitude': 0.0, 'scale': 1.0,
                 'fit': {'photos': len(gps), 'rmse_m': info['rmse_m']}}
    cam_model = trimesh.transformations.transform_points(
        np.array([c for _, c in poses.values()]), M)
    # where each input stood in the model (metres): lets a UI place the model from two map clicks
    seen = {}
    for name, p in zip(poses, cam_model):
        seen.setdefault(by_name[name]['source'], []).append(p)
    STATS['cameras'] = [dict(zip(('file', 'x', 'y', 'z'),
                                 [f] + [round(float(n), 2) for n in np.mean(v, axis=0)]))
                        for f, v in sorted(seen.items())]
    STATS['frame'] = dict(info, scale_factor=round(scale, 5),
                          camera_height_m=round(float(np.median(cam_model[:, 1])), 2))
    return M, place, cam_model


def crop_mesh(mesh, M, cam_model, margin):
    """Drop the far background: faces outside the camera footprint plus a margin."""
    v = trimesh.transformations.transform_points(mesh.vertices, M)
    c = v[mesh.faces].mean(axis=1)
    lo, hi = np.percentile(cam_model, 1, axis=0), np.percentile(cam_model, 99, axis=0)
    pad = margin * max(hi[0] - lo[0], hi[2] - lo[2], 2.0)
    keep = ((c[:, 0] > lo[0] - pad) & (c[:, 0] < hi[0] + pad) &
            (c[:, 2] > lo[2] - pad) & (c[:, 2] < hi[2] + pad) &
            (c[:, 1] < hi[1] + pad) & (c[:, 1] > lo[1] - max(pad, 3 * abs(lo[1]))))
    if keep.sum() < 100:
        return mesh
    out = mesh.copy()
    out.update_faces(keep)
    out.remove_unreferenced_vertices()
    return out


def drop_long_faces(mesh, factor=8.0):
    p = mesh.vertices[mesh.faces]
    longest = np.linalg.norm(p - np.roll(p, 1, axis=1), axis=2).max(axis=1)
    mesh.update_faces(longest < factor * np.median(longest))
    mesh.remove_unreferenced_vertices()


# ---------------------------------------------------------------- output ------

def texture(args, m, scene, mesh, logs):
    th = str(args.threads)
    progress('texture', 'start', faces=len(mesh.faces))
    mesh.export(os.path.join(m, 'crop.ply'))
    cmd = [tool('TextureMesh'), scene, '-m', 'crop.ply', '-o', 'textured.mvs', '-w', m,
           '--max-threads', th, '--export-type', 'obj',
           '--resolution-level', '0', '--max-texture-size', str(args.texture_px),
           '--empty-color', '8421504',
           # both levelings write saturated garbage in the aarch64 build of OpenMVS 2.4.0
           '--global-seam-leveling', str(args.seam_leveling),
           '--local-seam-leveling', str(args.seam_leveling)]
    if len(mesh.faces) > args.max_faces:
        cmd += ['--decimate', '%.4f' % (args.max_faces / len(mesh.faces))]
    run('texture', cmd, logs, cwd=m)
    obj = os.path.join(m, 'textured.obj')
    if not os.path.exists(obj):
        raise Fail('texture_failed', 'texturing produced no mesh')
    progress('texture', 'done')
    return obj


def weld(g):
    """The OBJ loader gives one vertex per face corner; merge equal position+UV."""
    uv = getattr(g.visual, 'uv', None)
    if uv is None:
        return
    key = np.round(np.hstack([g.vertices, uv]), 6)
    _, first, inverse = np.unique(key, axis=0, return_index=True, return_inverse=True)
    material = g.visual.material
    faces = inverse.reshape(-1)[g.faces]
    verts, uv = g.vertices[first], uv[first]
    g.vertices, g.faces = verts, faces
    g.visual = trimesh.visual.texture.TextureVisuals(uv=uv, material=material)


def export_glb(args, obj, M, out_path):
    progress('export', 'start')
    start = time.time()
    Image.MAX_IMAGE_PIXELS = None
    loaded = trimesh.load(obj, process=False)
    geoms = list(loaded.geometry.values()) if isinstance(loaded, trimesh.Scene) else [loaded]
    # total texture budget shared between the atlases
    side = args.texture_px if len(geoms) == 1 else int(args.texture_px / math.sqrt(min(len(geoms), 4)))
    scene = trimesh.Scene()
    verts = faces = 0
    tex = []
    for g in geoms:
        g.apply_transform(M)
        mat = getattr(g.visual, 'material', None)
        img = getattr(mat, 'image', None) or getattr(mat, 'baseColorTexture', None)
        if img is not None:
            img = img.convert('RGB')
            img.thumbnail((side, side), Image.LANCZOS)
            buf = io.BytesIO()
            img.save(buf, 'JPEG', quality=args.jpeg_quality)
            jpeg = Image.open(io.BytesIO(buf.getvalue()))
            tex.append(list(jpeg.size))
            g.visual.material = trimesh.visual.material.PBRMaterial(
                baseColorTexture=jpeg, metallicFactor=0.0, roughnessFactor=1.0, doubleSided=True)
        weld(g)
        verts += len(g.vertices)
        faces += len(g.faces)
        scene.add_geometry(g)
    data = scene.export(file_type='glb')
    open(out_path, 'wb').write(data)
    STATS['output'] = {'vertices': verts, 'faces': faces, 'textures_px': tex,
                       'glb_mb': round(len(data) / 1e6, 2),
                       'size_m': [round(float(v), 1) for v in scene.extents]}
    STATS['stages']['export'] = {'wall_s': round(time.time() - start, 1)}
    if len(data) > 60e6:
        warn('model_large', 'GLB is over 60 MB')
    progress('export', 'done', **STATS['output'])


def main():
    ap = argparse.ArgumentParser(description='Build site.glb from a folder of site photos.')
    ap.add_argument('photos')
    ap.add_argument('out')
    ap.add_argument('--threads', type=int, default=default_threads())
    ap.add_argument('--max-px', type=int, default=1600, help='longest side used for photos')
    ap.add_argument('--pano-views', type=int, default=6, help='views cut from each panorama')
    ap.add_argument('--pano-view-px', type=int, default=1200)
    ap.add_argument('--features', type=int, default=4096)
    ap.add_argument('--exhaustive-max', type=int, default=120)
    ap.add_argument('--photo-neighbours', type=int, default=30)
    ap.add_argument('--pano-neighbours', type=int, default=6)
    ap.add_argument('--no-dense', dest='dense', action='store_false',
                    help='mesh straight from the sparse points (fast preview quality)')
    ap.add_argument('--resolution-level', type=int, default=1, help='dense depth: 1 = half size')
    ap.add_argument('--number-views', type=int, default=4)
    ap.add_argument('--seam-leveling', type=int, choices=(0, 1), default=0)
    ap.add_argument('--max-faces', type=int, default=300000)
    ap.add_argument('--texture-px', type=int, default=4096)
    ap.add_argument('--jpeg-quality', type=int, default=82)
    ap.add_argument('--crop-margin', type=float, default=0.75)
    ap.add_argument('--camera-height', type=float, default=1.5, help='metres, used without GPS')
    ap.add_argument('--sfm-only', action='store_true', help='only check how many photos register')
    ap.add_argument('--keep-work', action='store_true')
    args = ap.parse_args()

    work = os.path.abspath(os.path.join(args.out, 'work'))
    logs = os.path.abspath(os.path.join(args.out, 'logs'))
    img_dir = os.path.join(work, 'images')
    shutil.rmtree(work, ignore_errors=True)
    shutil.rmtree(logs, ignore_errors=True)
    os.makedirs(img_dir)
    os.makedirs(logs)
    STATS['args'] = {k: v for k, v in vars(args).items() if k not in ('photos', 'out')}
    code = 0
    try:
        progress('prepare', 'start')
        t = time.time()
        records = prepare(args, img_dir)
        STATS['stages']['prepare'] = {'wall_s': round(time.time() - t, 1)}
        progress('prepare', 'done', **STATS['inputs'])
        poses, model_dir = sfm(args, records, work, img_dir, logs)
        if args.sfm_only:
            raise Fail('sfm_only', 'stopped after camera placement')
        m, scene, raw = mvs(args, work, img_dir, model_dir, logs)
        M, place, cam_model = world_frame(args, records, poses, raw.vertices)
        mesh = crop_mesh(raw, M, cam_model, args.crop_margin)
        if not args.dense:  # sparse meshing spans gaps with huge flat triangles
            drop_long_faces(mesh)
        STATS['mesh_cropped'] = {'vertices': len(mesh.vertices), 'faces': len(mesh.faces)}
        obj = texture(args, m, scene, mesh, logs)
        export_glb(args, obj, M, os.path.join(args.out, 'site.glb'))
        pj = os.path.join(args.out, 'site.placement.json')
        if place:
            json.dump(place, open(pj, 'w'), indent=1)
        elif os.path.exists(pj):
            os.remove(pj)
        STATS['placement'] = place
        STATS['result'] = 'ok'
    except Fail as e:
        STATS['result'] = e.code
        STATS['error'] = str(e)
        code = 1
    except MemoryError:
        STATS['result'] = 'out_of_memory'
        code = 1
    STATS['total_s'] = round(time.time() - T0, 1)
    STATS['peak_rss_mb'] = max([s.get('peak_rss_mb', 0) for s in STATS['stages'].values()] or [0])
    json.dump(STATS, open(os.path.join(args.out, 'stats.json'), 'w'), indent=1)
    print('@@RESULT ' + json.dumps({'result': STATS['result'], 'error': STATS.get('error'),
                                    'total_s': STATS['total_s']}), flush=True)
    if not args.keep_work:
        shutil.rmtree(work, ignore_errors=True)
    return code


if __name__ == '__main__':
    sys.exit(main())
