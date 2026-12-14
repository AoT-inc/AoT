# coding=utf-8
"""
Where the build keeps its files.

Under the data directory (``DATABASE_PATH``, the ``aot_data`` volume in Docker),
never under ``static``: the sources are raw user photos and must not be
reachable by URL.

@phase active
@stability experimental
"""
import os
import re

from aot.config import DATABASE_PATH

_LAYER_ID = re.compile(r'^[A-Za-z0-9][A-Za-z0-9-]{0,63}$')
#: Layer id used by another AoT server that hands us a build: no GeoLayer row.
EXTERNAL_ID = re.compile(r'^ext-[0-9a-f]{32}$')


def root():
    path = os.environ.get('AOT_SITE_MODEL_DIR') or os.path.join(DATABASE_PATH, 'site_model')
    os.makedirs(path, mode=0o700, exist_ok=True)
    return path


def engine_dir():
    """Archive, marker and progress of the optional engine install."""
    path = os.path.join(root(), 'engine')
    os.makedirs(path, mode=0o700, exist_ok=True)
    return path


def valid_layer_id(layer_id):
    return isinstance(layer_id, str) and bool(_LAYER_ID.match(layer_id))


def is_external(layer_id):
    return isinstance(layer_id, str) and bool(EXTERNAL_ID.match(layer_id))


def layer_dir(layer_id, create=False):
    """The layer's folder. Only code about to write there passes ``create``: a
    read must not leave folders behind for any id it is asked about."""
    if not valid_layer_id(layer_id):
        raise ValueError('bad layer id')
    path = os.path.join(root(), 'layers', layer_id)
    if create:
        os.makedirs(path, mode=0o700, exist_ok=True)
    return path
