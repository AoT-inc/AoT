# coding=utf-8
"""
Can this server build a model, and how much can it take.

The engine is an optional install (not part of the default image), so it is
looked for at run time. Memory figures come from the stage 1 measurements:
a preview of 62 photos peaked at 1.3 GB, full quality at 2.5 GB, 53 panoramas
ran out of memory with 4 GB, and feature extraction takes 0.3-0.55 GB per
worker thread. With the shipped engine the per-view figure below (GB_PER_VIEW)
decides whether full quality is offered.

@phase active
@stability experimental
"""
import importlib.util
import os
import shutil

OPENMVS_TOOLS = ('InterfaceCOLMAP', 'DensifyPointCloud', 'ReconstructMesh', 'TextureMesh')
PYTHON_MODULES = ('numpy', 'cv2', 'trimesh', 'PIL')

#: Free memory below this: no build at all.
MIN_FREE_GB = 1.5
#: Free memory below this: preview (no dense reconstruction) only.
FULL_FREE_GB = 4.0
#: Budget per COLMAP worker thread.
GB_PER_THREAD = 0.6

#: A panorama is cut into this many ordinary views before reconstruction
#: (engine.py ``--pano-views``), and every view costs memory like a photo.
PANO_VIEWS = 6
#: Memory full quality needs per view (a photo, a drone frame or a cut-out of a
#: panorama), in GB. The peak is in ReconstructMesh (max-flow on the Delaunay
#: graph), which grows faster than linearly, so this is an upper estimate
#: calibrated on three runs with the shipped (IBFS-free, Boost max-flow) engine,
#: quality "standard", 2026-12-12:
#:   27 panoramas + 52 photos = 214 views: finished, runner peak 3.9 GB
#:                                          (docker sample 4.8 GiB)       -> 0.018 GB/view
#:   53 panoramas             = 318 views: killed in ReconstructMesh with an 8 GB
#:                                          limit (7.4 GB free, runner peak
#:                                          6.0 GB before the kill)       -> over 0.023
#:   53 panoramas + 106 photos = 424 views: killed with a 10 GB limit
#:                                          (9.4 GB free)                 -> over 0.022
#: 0.025 keeps the finished set allowed on 8 GB (5.4 GB needed, 7.4 free) and
#: sends both killed sets to the preview (8.0 and 10.6 GB needed). Prefer a
#: preview to an hour lost: a set between the points is steered to the preview.
#: Only the verdict moves with it; a server with enough free memory still builds
#: full quality, and the limits on files and panoramas are not touched.
GB_PER_VIEW = 0.025

MAX_FILES = 200      # all kinds together
MAX_PANO = 60        # 53 panoramas took 56 min and 4.7 GB on 8 cores
MAX_FILE_MB = 40
MAX_PIXELS = 60 * 1000 * 1000      # a 48 MP phone photo passes; decompression bombs do not
#: One upload request (spooled to disk by the web server before any check).
MAX_UPLOAD_BYTES = 250 * 1024 * 1024
#: Everything kept under the site_model folder.
MAX_STORE_BYTES = 20 * 1024 ** 3
#: Builds other servers may keep here at once.
MAX_EXTERNAL = 4
#: The model upload route's cap; a built or fetched model obeys it too.
MAX_MODEL_BYTES = 60 * 1024 * 1024


def limits():
    return {'max_files': MAX_FILES, 'max_pano': MAX_PANO, 'max_file_mb': MAX_FILE_MB}


def engine_installed():
    if not shutil.which('colmap'):
        return False
    bin_dir = os.environ.get('OPENMVS_BIN', '/usr/local/bin/OpenMVS')
    for tool in OPENMVS_TOOLS:
        path = os.path.join(bin_dir, tool)
        if not (os.path.isfile(path) and os.access(path, os.X_OK)) and not shutil.which(tool):
            return False
    return all(importlib.util.find_spec(name) for name in PYTHON_MODULES)


def _read(path):
    try:
        with open(path) as fh:
            return fh.read()
    except OSError:
        return None


def free_memory_gb():
    """Memory a new process can get, or None when the system does not tell."""
    found = []
    for line in (_read('/proc/meminfo') or '').splitlines():
        if line.startswith('MemAvailable:'):
            found.append(int(line.split()[1]) * 1024)
    # A container limit is tighter than what the host reports.
    limit = (_read('/sys/fs/cgroup/memory.max') or '').strip()
    used = (_read('/sys/fs/cgroup/memory.current') or '').strip()
    if limit.isdigit() and used.isdigit():
        cache = 0
        for line in (_read('/sys/fs/cgroup/memory.stat') or '').splitlines():
            if line.startswith('inactive_file '):
                cache = int(line.split()[1])
        found.append(int(limit) - int(used) + cache)
    return min(found) / 1024 ** 3 if found else None


def _engine_changing():
    from aot.utils.site_model import jobs        # jobs -> sources -> this module
    return jobs.engine_busy()


def full_quality_gb(counts=None):
    """Free memory full quality needs for ``counts`` ({walk, pano, drone}: n).

    Never less than FULL_FREE_GB, so an empty or small layer is judged as before.
    """
    counts = counts or {}
    views = (counts.get('walk', 0) + counts.get('drone', 0) +
             PANO_VIEWS * counts.get('pano', 0))
    return max(FULL_FREE_GB, GB_PER_VIEW * views)


def local_state(counts=None):
    """The ``local`` block of the capability answer.

    ``counts`` (photos per kind of the layer, optional): a set too big for the
    free memory gets ``preview_only`` instead of an hour of work that ends in
    out_of_memory. Without it only the fixed floor applies.
    """
    if _engine_changing():
        return {'available': False, 'reason': 'installing', 'preview_only': False}
    if not engine_installed():
        return {'available': False, 'reason': 'engine_missing', 'preview_only': False}
    free = free_memory_gb()
    if free is not None and free < MIN_FREE_GB:
        return {'available': False, 'reason': 'low_memory', 'preview_only': True}
    return {'available': True, 'reason': '',
            'preview_only': free is not None and free < full_quality_gb(counts)}


def worker_threads():
    """Cores for the build: one is left to AoT, and memory caps the rest."""
    try:
        cores = len(os.sched_getaffinity(0))
    except AttributeError:
        cores = os.cpu_count() or 1
    if cores > 2:
        cores -= 1
    free = free_memory_gb()
    if free is not None:
        cores = min(cores, int(free / GB_PER_THREAD))
    return max(1, cores)
