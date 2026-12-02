# coding=utf-8
"""카메라 사진·타임랩스 프레임을 AI 가 볼 수 있게 고르는 곳(MCP `records.camera_image`).

파일만 읽는다 — 촬영을 시키지 않는다. 촬영 시각은 파일의 수정 시각(UTC 순간)이다:
파일 이름의 시각은 농장 벽시계라 시간대·DST 를 다시 풀어야 하고, 타임랩스 이름에는
시작 시각만 있다. 영상(.h264)은 아직 아니다 — 해석기가 없다(설계 2026-11-28, D2).

경로는 카메라 설정의 `path_still`·`path_timelapse` 또는 기본 폴더
`PATH_CAMERAS/<unique_id>/{still,timelapse}` 다. 웹(`routes_camera.camera_last_image`)과
같은 규칙이다. 사용자가 준 문자열로 경로를 만들지 않는다 — 폴더 안을 훑어 고른다.
"""
import os
import re
from datetime import datetime, timedelta

from aot.utils.timekit import FARM, iso_at, parse_utc, utc_now, wall_to_utc

STILL_SUFFIXES = ('.jpg', '.jpeg', '.png')
#: 한 장에 묶는 프레임 수 상한 — 3×3. 더 많으면 한 칸이 너무 작아 읽을 수 없다.
SHEET_MAX = 9


def camera_dirs(camera):
    """[(종류, 폴더)] — 'still' 다음 'timelapse'. 없는 폴더는 뺀다."""
    from aot.config import PATH_CAMERAS
    out = []
    for kind, custom in (('still', camera.path_still), ('timelapse', camera.path_timelapse)):
        d = custom or os.path.join(PATH_CAMERAS, camera.unique_id, kind)
        if os.path.isdir(d):
            out.append((kind, d))
    return out


def list_frames(dirs):
    """[(epoch 초, 종류, 전체 경로)] 오래된 것부터. 폴더 밖을 가리키는 링크는 뺀다."""
    frames = []
    for kind, d in dirs:
        root = os.path.realpath(d)
        try:
            with os.scandir(d) as entries:
                for e in entries:
                    if not e.name.lower().endswith(STILL_SUFFIXES):
                        continue
                    try:
                        if not e.is_file():
                            continue
                        real = os.path.realpath(e.path)
                        if os.path.commonpath([real, root]) != root:
                            continue
                        frames.append((e.stat().st_mtime, kind, e.path))
                    except (OSError, ValueError):
                        continue
        except OSError:
            continue
    frames.sort(key=lambda f: f[0])
    return frames


_STAMP = re.compile(r'^\d{4}-\d{2}-\d{2}$')


def _instant(text, end_of_day=False):
    """'YYYY-MM-DD' 또는 시각 → UTC 순간. 날짜만이면 그날 0시(end_of_day 면 다음 날 0시).
    오프셋이 없는 시각은 농장 벽시계로 읽는다(timekit.wall_to_utc — DST 정확)."""
    t = str(text).strip()
    if _STAMP.match(t):
        day = datetime.fromisoformat(t)
        if end_of_day:
            day += timedelta(days=1)
        return wall_to_utc(day, FARM)
    return wall_to_utc(t.replace(' ', 'T'), FARM)


def parse_at(at):
    """`at` → UTC 순간(그 시각 이전의 가장 가까운 사진을 고른다). 없으면 지금.
    날짜만 주면 그날의 마지막 사진이다. 못 읽으면 ValueError."""
    if at in (None, ''):
        return utc_now()
    try:
        return _instant(at, end_of_day=True)
    except Exception:
        raise ValueError("at %r not understood (YYYY-MM-DD or YYYY-MM-DDTHH:MM)" % at)


def parse_window(period):
    """도메인 표면이 넘기는 기간 문자열(registry `period_form='range'`) → (시작, 끝) UTC.

    '24h'·'7d' 는 지금까지 거슬러, 'A/B' 는 두 날 포함(시각이 있으면 그 시각),
    'A/' 는 A 부터 지금까지. 못 읽으면 ValueError."""
    t = str(period or '').strip().lower()
    now = utc_now()
    m = re.fullmatch(r'(\d+)([hd])', t)
    if m:
        n = int(m.group(1))
        return now - timedelta(hours=n * (24 if m.group(2) == 'd' else 1)), now
    parts = t.split('/') if '/' in t else [t, t]
    if len(parts) != 2 or not parts[0]:
        raise ValueError("period %r not understood" % period)
    try:
        start = _instant(parts[0])
        end = _instant(parts[1], end_of_day=True) if parts[1] else now
    except Exception:
        raise ValueError("period %r not understood" % period)
    if end < start:
        start, end = end, start
    return start, end


# ── 사진 출처(source) — 로컬 폴더 또는 하위 AoT 의 공유 카메라 ──────────────────
#
# 도구 몸체는 출처를 모른다: `source_frames` 로 [(epoch, 종류, 핸들)] 을 받고 `open_frame` 으로 연다.
# 로컬 카메라의 핸들은 파일 경로, `remote_aot` 카메라의 핸들은 하위의 ref(`camera:<하위 id>/<이름>`)다.
# 하위 파일은 상위에 저장하지 않는다(통과만). 두 문은 그대로다 — 상위의 'AI가 봐도 됨'은 호출하는
# 쪽이, 하위의 `share_view` 는 하위가(공유하지 않으면 404 → 못 찾은 것으로 읽힌다).

class SourceError(Exception):
    """사진 출처에 닿지 못했다(하위가 꺼져 있음 등). 메시지는 사용자에게 그대로 간다."""


def is_remote(cam):
    return getattr(cam, 'library', None) == 'remote_aot'


def _remote_error(exc):
    from aot.utils.remote_aot_client import RemoteAoTNotFound
    if isinstance(exc, RemoteAoTNotFound):
        return SourceError('This camera is no longer shared by the child AoT.')
    return SourceError('The child AoT could not be reached.')


def source_frames(cam, start=None, end=None):
    """[(epoch 초, 종류, 핸들)] 오래된 것부터. start·end(epoch)는 하위 목록을 좁히는 데만 쓴다
    (로컬은 늘 전부 — 호출자가 걸러낸다)."""
    if not is_remote(cam):
        return list_frames(camera_dirs(cam))
    from aot.aot_flask.camera import camera_remote_aot
    from aot.utils.remote_aot_client import RemoteAoTError
    from aot.utils.timekit import iso_utc
    from datetime import datetime, timezone
    try:
        rows = camera_remote_aot.list_media(
            cam, kind=('still', 'timelapse'),
            start=iso_utc(datetime.fromtimestamp(start, timezone.utc)) if start else None,
            end=iso_utc(datetime.fromtimestamp(end, timezone.utc)) if end else None,
            limit=500)
    except RemoteAoTError as exc:
        raise _remote_error(exc)
    frames = []
    for row in rows:
        try:
            frames.append((parse_utc(row['ts']).timestamp(), row.get('kind') or 'still', row['ref']))
        except Exception:
            continue
    frames.sort(key=lambda f: f[0])
    return frames


def open_frame(cam, handle):
    """핸들 → PIL 이미지(읽기 끝난 상태)."""
    from PIL import Image
    if not is_remote(cam):
        img = Image.open(handle)
        img.load()
        return img
    import io
    from aot.aot_flask.camera import camera_remote_aot
    from aot.utils.remote_aot_client import RemoteAoTError
    try:
        data = camera_remote_aot.read_media(cam, handle)
    except (RemoteAoTError, ValueError) as exc:
        raise _remote_error(exc) if isinstance(exc, RemoteAoTError) else SourceError(str(exc))
    img = Image.open(io.BytesIO(data))
    img.load()
    return img


def pick_even(frames, n=SHEET_MAX):
    """구간 전체에 고르게 n 장 — 처음과 끝을 꼭 넣는다."""
    if len(frames) <= n:
        return list(frames)
    step = (len(frames) - 1) / float(n - 1)
    return [frames[round(i * step)] for i in range(n)]


def stamp(ts):
    return iso_at(parse_utc(ts), FARM)


def contact_sheet(frames, max_dimension=1024, opener=None):
    """프레임 여러 장 → 한 장(3열 격자, 칸마다 촬영 시각). PIL 이미지."""
    from PIL import Image, ImageDraw
    cols = 3 if len(frames) > 4 else 2
    rows = (len(frames) + cols - 1) // cols
    try:
        limit = max(256, min(int(max_dimension), 2048))
    except (TypeError, ValueError):
        limit = 1024
    cell_w = limit // cols
    tiles = []
    for ts, _kind, path in frames:
        try:
            if opener is not None:
                im = opener(path)
            else:
                im = Image.open(path)
                im.load()
        except SourceError:
            raise
        except Exception:
            continue
        if im.mode not in ('RGB', 'L'):
            im = im.convert('RGB')
        im.thumbnail((cell_w, cell_w), Image.LANCZOS)
        tiles.append((ts, im.convert('RGB')))
    if not tiles:
        return None
    cell_h = max(im.size[1] for _ts, im in tiles)
    sheet = Image.new('RGB', (cell_w * cols, cell_h * rows), (0, 0, 0))
    draw = ImageDraw.Draw(sheet)
    for i, (ts, im) in enumerate(tiles):
        x, y = (i % cols) * cell_w, (i // cols) * cell_h
        sheet.paste(im, (x, y))
        label = stamp(ts)[:16].replace('T', ' ')
        draw.rectangle([x, y, x + 7 * len(label) + 6, y + 14], fill=(0, 0, 0))
        draw.text((x + 3, y + 2), label, fill=(255, 255, 255))
    return sheet


# ── 참조(ref) — AI 가 본 사진을 카드·노트에 붙이는 길 ─────────────────────────
#
# AI 는 받은 이미지를 다른 도구에 되넘길 수 없다(2026-11-28 음성 시험: 조회는 됐으나
# 카드·노트에 붙일 길이 없었다). 그래서 조회 결과에 파일을 가리키는 짧은 참조를 싣고,
# 카드 첨부(ai_card_files.read_ref)와 노트 첨부가 그 참조로 서버에서 파일을 읽는다.
#   camera:<카메라 id>/<파일 이름>                 — 한 장
#   camera:<카메라 id>/sheet-<시작 epoch>-<끝 epoch>.jpg — 기간 묶음(쓸 때 다시 만든다)
# 쓰는 순간에 'AI가 봐도 됨' 과 역할 view_camera 를 다시 본다. 사용자가 준 문자열로 경로를
# 만들지 않는다 — 폴더를 훑은 목록에서 같은 이름을 고른다.

REF_PREFIX = 'camera:'
_SHEET = re.compile(r'^sheet-(\d+)-(\d+)\.jpg$')


def frame_ref(cam, path):
    return '%s%s/%s' % (REF_PREFIX, cam.unique_id, os.path.basename(path))


def sheet_ref(cam, lo, hi):
    return '%s%s/sheet-%d-%d.jpg' % (REF_PREFIX, cam.unique_id, int(lo), int(hi))


def _jpeg(img, quality=85):
    import io
    if img.mode not in ('RGB', 'L'):
        img = img.convert('RGB')
    buf = io.BytesIO()
    img.save(buf, format='JPEG', quality=quality, optimize=True)
    return buf.getvalue()


VIDEO_SUFFIXES = ('.mp4', '.mkv', '.h264', '.ts')


def _safe_name(name):
    name = str(name or '')
    return bool(name) and name == os.path.basename(name) and name not in ('.', '..') \
        and '/' not in name and '\\' not in name and '\0' not in name


def list_files(cam, kinds=('still', 'timelapse', 'video')):
    """[(mtime, kind, path, size)] oldest first. No AI gate - callers gate.

    still / timelapse: the same folder scan as `list_frames` (symlinks outside the folder are
    dropped). video: this camera's own regular files via `camera_retention.own_files`.
    """
    out = []
    frame_kinds = [k for k in ('still', 'timelapse') if k in kinds]
    if frame_kinds:
        dirs = [(k, d) for k, d in camera_dirs(cam) if k in frame_kinds]
        for ts, kind, path in list_frames(dirs):
            try:
                out.append((ts, kind, path, os.stat(path).st_size))
            except OSError:
                continue
    if 'video' in kinds:
        from aot.utils import camera_retention
        folder = camera_retention.camera_dirs(cam)['video']
        root = os.path.realpath(folder)
        for mtime, size, path in camera_retention.own_files(cam, 'video', folder):
            if not path.lower().endswith(VIDEO_SUFFIXES):
                continue
            try:
                if os.path.commonpath([os.path.realpath(path), root]) != root:
                    continue
            except ValueError:
                continue
            out.append((mtime, 'video', path, size))
    out.sort(key=lambda f: (f[0], f[2]))
    return out


def resolve_file(cam, name, kinds=('still', 'timelapse', 'video'), frames=None):
    """(path, kind) of the file called `name` in this camera's folders, else None.

    Gate-free (the caller applies its own: the MCP AI gate in `read_ref`, the share gate in the
    shared camera API). The name is matched against a fresh folder scan - never joined into a
    path - so `..`, separators and symlinks that leave the folder cannot reach another file.
    """
    if not _safe_name(name):
        return None
    if frames is not None:                       # callers that already scanned (read_ref)
        hit = next((f for f in frames if os.path.basename(f[2]) == name), None)
        return (hit[2], hit[1]) if hit else None
    for _ts, kind, path, _size in list_files(cam, kinds):
        if os.path.basename(path) == name:
            return path, kind
    return None


def read_ref(rest, user):
    """'<카메라 id>/<이름>' → (파일 이름, 바이트). 못 찾거나 허락이 없으면 LookupError —
    이유를 가르지 않는다(존재 노출 금지, ai_card_files 의 note:/card: 와 같다)."""
    from aot.databases.models import Camera, Role
    from aot.tools.mcp_auth import role_row_allows
    cam_id, _sep, name = str(rest or '').strip().partition('/')
    cam_id, name = cam_id.strip(), name.strip()
    if not cam_id or not name or '/' in name or '\\' in name:
        raise LookupError(rest)
    cam = Camera.query.filter_by(unique_id=cam_id).first()
    if cam is None or not getattr(cam, 'is_ai_view_enabled', False):
        raise LookupError(rest)
    role_id = getattr(user, 'role_id', None)
    role = Role.query.filter_by(id=role_id).first() if role_id else None
    if role is None or not role_row_allows(role, 'view_camera'):
        raise LookupError(rest)
    m = _SHEET.match(name)
    remote = is_remote(cam)
    try:
        frames = (source_frames(cam, int(m.group(1)), int(m.group(2)) + 1) if (m and remote)
                  else ([] if remote else list_frames(camera_dirs(cam))))
    except SourceError:
        raise LookupError(rest)
    if m:
        lo, hi = int(m.group(1)), int(m.group(2))
        inside = [f for f in frames if lo <= f[0] <= hi + 1]
        if not inside:
            raise LookupError(rest)
        picked = pick_even(inside)
        try:
            if len(picked) == 1:
                img = open_frame(cam, picked[0][2])
            else:
                img = contact_sheet(picked, 1536, opener=lambda h: open_frame(cam, h))
        except SourceError:
            raise LookupError(rest)
        if img is None:
            raise LookupError(rest)
        return name, _jpeg(img)
    if remote:
        # A file of the child: the child decides (share_view, own folders); no path is built here.
        from aot.aot_flask.camera import camera_remote_aot
        try:
            return name, camera_remote_aot.read_media(cam, name)
        except Exception:
            raise LookupError(rest)
    hit = resolve_file(cam, name, ('still', 'timelapse'), frames=frames)
    if hit is None:
        raise LookupError(rest)
    with open(hit[0], 'rb') as fh:
        return name, fh.read()
