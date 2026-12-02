# coding=utf-8
"""Camera capacity policy: hardware tier x resource-pressure stage -> limits.

One place answers "how much camera work may this machine do right now":
  * tier  (low | mid | high) is derived once from system_environment and cached;
  * stage (normal | watch | overload) is read from resource_pressure.peek() (no compute,
    no thread of its own; its hysteresis is reused, nothing is timed here).
Streamers and the recorder ask this module; they never look at hardware themselves.
Everything fails open: a detection or pressure error means tier `high`, stage `normal`.
"""
import logging
import os
import threading

logger = logging.getLogger(__name__)

TIER_ENV = 'AOT_CAMERA_TIER'
TIERS = ('low', 'mid', 'high')
STAGES = ('normal', 'watch', 'overload')

# ── every number lives in this table ─────────────────────────────────────────
# NOTE: Pi values (low / mid) are UNMEASURED estimates. No measurement Pi existed when
# this was written (2026-11-29). Re-tune after measuring on Pi Zero 2 / 3 / 4 / 5.
#   fps       max live-stream frames per second (decode + JPEG encode rate)
#   edge      max long edge in pixels of a live-stream frame
#   viewers   max concurrent MJPEG viewers, all cameras together. SAME in every stage: a stream's
#             own load raises pressure, so tying the cap to the stage made a loop (stream ->
#             overload -> cap shrinks -> viewers refused). Pressure lowers fps/edge instead.
#   per_cam   max concurrent MJPEG viewers on one camera
#   reencode  False: the decode+re-encode stream (ip_camera) drops to SNAPSHOT_FPS
#   recorders max simultaneous ffmpeg recorders (stream copy, cheap but not free)
#   heavy_ok  slot reserved for heavy jobs (timelapse render, analysis); not used yet
LIMITS = {
    'low': {
        'normal':   dict(fps=3,  edge=640,  viewers=2,  per_cam=2, reencode=True,  recorders=2,  heavy_ok=False),
        'watch':    dict(fps=2,  edge=480,  viewers=2,  per_cam=2, reencode=True,  recorders=2,  heavy_ok=False),
        'overload': dict(fps=1,  edge=320,  viewers=2,  per_cam=2, reencode=False, recorders=1,  heavy_ok=False),
    },
    'mid': {
        'normal':   dict(fps=10, edge=1280, viewers=4,  per_cam=3, reencode=True,  recorders=4,  heavy_ok=True),
        'watch':    dict(fps=5,  edge=960,  viewers=4,  per_cam=3, reencode=True,  recorders=4,  heavy_ok=False),
        'overload': dict(fps=1,  edge=640,  viewers=4,  per_cam=3, reencode=False, recorders=2,  heavy_ok=False),
    },
    'high': {
        'normal':   dict(fps=15, edge=1920, viewers=16, per_cam=8, reencode=True,  recorders=16, heavy_ok=True),
        'watch':    dict(fps=10, edge=1280, viewers=16, per_cam=8, reencode=True,  recorders=16, heavy_ok=True),
        'overload': dict(fps=2,  edge=960,  viewers=16, per_cam=8, reencode=True,  recorders=8,  heavy_ok=False),
    },
}
SNAPSHOT_FPS = 1            # rate used when reencode is not allowed
LOW_MEM_GB = 1.5            # <= about 1 GB boards report ~0.9 GB usable
MID_MEM_GB = 6.0            # below this (with few cores) is mid, not high
MID_PI_MARKERS = ('pi 4', 'pi 5', 'pi 400', 'pi 500')

_tier_cache = {'tier': None}
_lock = threading.Lock()


def classify(env):
    """Pure: system_environment.detect()-shaped dict -> tier."""
    pi = (env.get('host_pi_model') or env.get('pi_model') or '').lower()
    cores = env.get('cpu_cores') or 0
    mem = env.get('mem_total_gb')
    if pi:
        if any(m in pi for m in MID_PI_MARKERS):
            tier = 'mid'
        else:
            tier = 'low'        # Zero / 1 / 2 / 3 and anything unknown on a Pi
    elif cores and cores <= 1:
        tier = 'low'
    elif cores and cores <= 4:
        tier = 'mid'
    else:
        tier = 'high'
    if mem is not None:
        if mem <= LOW_MEM_GB:
            tier = 'low'
        elif mem < MID_MEM_GB and tier == 'high':
            tier = 'mid'
    return tier


def tier():
    """Hardware tier, detected once and cached. AOT_CAMERA_TIER overrides (testing)."""
    forced = (os.environ.get(TIER_ENV) or '').strip().lower()
    if forced in TIERS:
        return forced
    cached = _tier_cache['tier']
    if cached:
        return cached
    try:
        from aot.utils import system_environment
        value = classify(system_environment.detect())
    except Exception:                                   # noqa: BLE001 — fail open
        logger.warning('camera tier detection failed; assuming high', exc_info=True)
        value = 'high'
    with _lock:
        _tier_cache['tier'] = value
    return value


def stage_name():
    """Current pressure stage name from the sampler's last verdict (normal if none)."""
    try:
        from aot.utils import resource_pressure
        snap = resource_pressure.peek()
        if snap:
            return resource_pressure.STAGE_NAMES.get(snap.get('stage'), 'normal')
    except Exception:                                   # noqa: BLE001 — fail open
        pass
    return 'normal'


def limits(stage=None, tier_name=None):
    """Limits dict for (tier, stage), plus 'tier' and 'stage'. Cheap; safe to call per frame."""
    t = tier_name if tier_name in TIERS else tier()
    s = stage if stage in STAGES else stage_name()
    return dict(LIMITS[t][s], tier=t, stage=s)


# ── stream: fps and size ─────────────────────────────────────────────────────

def stream_fps(configured, lim=None):
    """Frames per second to produce: the user's setting, clamped to the cap."""
    lim = lim or limits()
    try:
        want = float(configured) if configured else 5.0
    except (TypeError, ValueError):
        want = 5.0
    cap = lim['fps'] if lim['reencode'] else min(lim['fps'], SNAPSHOT_FPS)
    return max(0.1, min(want, cap))


def stream_edge(stream_w=None, stream_h=None, lim=None):
    """Long-edge cap in px: the policy cap, or the camera's own stream size when smaller."""
    lim = lim or limits()
    own = max(int(stream_w or 0), int(stream_h or 0))
    return min(lim['edge'], own) if own > 0 else lim['edge']


def target_size(width, height, edge):
    """(w, h) scaled down so the long edge <= edge, aspect kept, even numbers; unchanged if smaller."""
    long_edge = max(width, height)
    if long_edge <= edge or edge <= 0:
        return width, height
    k = edge / float(long_edge)
    return max(2, int(width * k) // 2 * 2), max(2, int(height * k) // 2 * 2)


# ── viewers ──────────────────────────────────────────────────────────────────

class ViewerLimitExceeded(Exception):
    """A new MJPEG viewer would exceed the cap. Maps to HTTP 429 (see viewer_check)."""
    status = 429

    def __init__(self, scope, cap):
        super().__init__('viewer limit reached ({}: {})'.format(scope, cap))
        self.scope = scope
        self.cap = cap


def viewer_check(per_camera_now, total_now, lim=None):
    """None if one more viewer fits, else a ViewerLimitExceeded. Existing viewers are never cut."""
    lim = lim or limits()
    if per_camera_now >= lim['per_cam']:
        return ViewerLimitExceeded('camera', lim['per_cam'])
    if total_now >= lim['viewers']:
        return ViewerLimitExceeded('total', lim['viewers'])
    return None


# ── recorders ────────────────────────────────────────────────────────────────

def select_recorders(candidates, running, lim=None, base=None):
    """Which recorder candidates may run. Deterministic.

    candidates: iterable of (sort_key, uid) that want to run. running: set of uids running now.
    A running recorder is kept up to the *normal-stage* cap, and only `overload` lowers that
    (never `watch`, so a segment is not cut for a mere warning). A new one starts only
    within the current stage's cap. Order: running first, then sort_key, then uid.
    Returns (allowed set, held list).
    """
    lim = lim or limits()
    base = base or limits(stage='normal', tier_name=lim['tier'])
    keep_cap = lim['recorders'] if lim['stage'] == 'overload' else base['recorders']
    start_cap = lim['recorders']
    order = sorted(candidates, key=lambda c: (c[1] not in running, c[0], c[1]))
    allowed, held = set(), []
    for _key, uid in order:
        cap = keep_cap if uid in running else start_cap
        if len(allowed) < cap:
            allowed.add(uid)
        else:
            held.append(uid)
    return allowed, held


# ── settings page ────────────────────────────────────────────────────────────

def describe():
    """Plain dict for the settings page: tier and the limits now in force."""
    try:
        return limits()
    except Exception:                                   # noqa: BLE001
        return dict(LIMITS['high']['normal'], tier='high', stage='normal')


def _reset_for_tests():
    _tier_cache['tier'] = None
