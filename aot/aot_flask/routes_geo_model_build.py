# coding=utf-8
"""
routes_geo_model_build.py — build a 3D site model (``gis_model_3d``) from photos.

The photos are uploaded per layer, a detached process builds the GLB on this
server or on another AoT server, and the result replaces the layer's model the
same way an uploaded file does. Answers carry codes, never display text.

A ``layer_id`` of the form ``ext-<32 hex>`` is a build another AoT server hands
to this one: it has no layer here and its result is fetched, not shown.

@phase active
@stability experimental
"""
import base64
import json
import logging
import os
import shutil
import threading

from flask import abort, current_app, jsonify, make_response, request, send_file
from flask_login import current_user, login_required

from aot.aot_flask import routes_geo_layer as layers
from aot.aot_flask.extensions import db
from aot.aot_flask.routes_geo import blueprint
from aot.aot_flask.utils import utils_general
from aot.databases.models import User
from aot.utils.site_model import align, capability, engine_install, jobs, paths, remote, sources

logger = logging.getLogger(__name__)

_URL = '/api/geo/model3d/build/'
_MIN_VIEWS = 8          # the engine's floor; a panorama gives six views


def _error(code, status=400, **extra):
    return jsonify(dict(extra, ok=False, error=code)), status


def _json_body():
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


@blueprint.url_value_preprocessor
def _cap_upload(endpoint, _values):
    """Refuse a too large photo upload before anything reads the body (the CSRF
    check does, ahead of the view). Other routes keep the app's own limits."""
    if not (endpoint or '').endswith('.api_geo_model3d_build_source'):
        return
    length = request.content_length          # None for a chunked body
    if length is None or length > capability.MAX_UPLOAD_BYTES:
        abort(make_response(_error('request_too_large', 413)))


def _by_api_key():
    """Was this request authenticated with the caller's own API key?"""
    try:
        user = User.find_by_api_key(base64.b64decode(request.headers.get('X-API-KEY') or ''))
        return bool(user) and user.id == current_user.id
    except Exception:
        return False


def _check(layer_id, external=False):
    """An error answer, or None when the caller may work on ``layer_id``.
    ``external``: the route also serves another server's ``ext-`` ids."""
    if not utils_general.user_has_permission('edit_controllers', silent=True):
        return _error('permission_denied', 403)
    if paths.is_external(layer_id):
        if not external:
            return _error('layer_not_found', 404)
        return None if _by_api_key() else _error('permission_denied', 403)
    if not (paths.valid_layer_id(layer_id) and layers._model3d_layer(layer_id)):
        return _error('layer_not_found', 404)
    return None


def _model_options(layer):
    try:
        return json.loads(layer.options) if layer.options else {}
    except ValueError:
        return {}


# ---------------------------------------------------------------- engine ------

def _reap(process):
    """Collect a finished installer so it does not stay behind as a zombie."""
    if process:
        threading.Thread(target=process.wait, daemon=True, name='aot-site-model-engine').start()


_resume_asked = []


@blueprint.before_app_request
def _resume_engine():
    """A new Docker container has lost the engine's packages: set them up again,
    in the background. Asked on the first request, not when the app is built: the
    daemon and the MCP server build the same app on the same data volume, and
    the engine belongs in the container that serves the web."""
    if not _resume_asked:
        _resume_asked.append(True)
        _reap(engine_install.resume())


def _engine_state():
    engine = engine_install.status()
    engine['can_install'] = bool(
        utils_general.user_has_permission('edit_settings', silent=True))
    return engine


# ---------------------------------------------------------------- finishing ---

class _TooLarge(Exception):
    pass


def _apply_result(layer_id, job):
    """Put the built GLB where it belongs; returns the fields of a done job."""
    folder = paths.layer_dir(layer_id)
    built = os.path.join(folder, 'work', 'site.glb')
    if os.path.getsize(built) > capability.MAX_MODEL_BYTES:
        os.remove(built)
        raise _TooLarge()
    with open(built, 'rb') as fh:
        if fh.read(4) != b'glTF':
            raise ValueError('not a GLB')
    if paths.is_external(layer_id):
        shutil.move(built, os.path.join(folder, 'result.glb'))
        return {'model_url': '%sresult?layer_id=%s' % (_URL, layer_id)}
    layer = layers._model3d_layer(layer_id)
    if not layer:
        raise LookupError('layer is gone')
    opts = _model_options(layer)
    placement = job.get('placement')
    if placement:
        placed = dict(opts)
        if layers._model3d_apply_placement(placed, placement):
            placement = None
        else:
            opts = placed
    with open(built, 'rb') as fh:
        url = layers._model3d_replace_file(layer, opts, fh, 'site_model')
    os.remove(built)
    return {'model_url': url, 'placement': placement}


def _settle(layer_id):
    """The stored job, finished off if its files are waiting."""
    job = jobs.current(layer_id)
    if not job or job.get('state') != 'built':
        return job
    with jobs.locked(os.path.join(paths.layer_dir(layer_id), 'finalize.lock')):
        job = jobs.read_job(layer_id)
        if job.get('state') != 'built':
            return job
        try:
            changes = dict(_apply_result(layer_id, job), state='done', pct=100, result='ok',
                           stage='export' if job.get('server') != 'remote' else 'download')
        except _TooLarge:
            changes = {'state': 'failed', 'result': 'model_too_large'}
        except Exception:
            db.session.rollback()
            logger.exception('could not store the built model of %s', layer_id)
            changes = {'state': 'failed', 'result': 'tool_failed'}
        return jobs.update_job(layer_id, changes, only_from=('built',))


def _watch(app, layer_id, process):
    """Finish the job even when nobody is looking at the panel."""
    process.wait()
    with app.app_context():
        try:
            _settle(layer_id)
        except Exception:
            logger.exception('could not finish the model build of %s', layer_id)
        finally:
            db.session.remove()


# ---------------------------------------------------------------- routes ------

# @manual geo/api-reference#site-3d-models
@blueprint.route(_URL + 'capability', methods=['GET'])
@login_required
def api_geo_model3d_build_capability():
    layer_id = request.args.get('layer_id')
    denied = _check(layer_id, external=True)
    if denied:
        return denied
    jobs.sweep_external()
    server = dict(remote.public_config(), can_edit=not paths.is_external(layer_id) and bool(
        utils_general.user_has_permission('edit_settings', silent=True)))
    answer = {'ok': True,
              'local': capability.local_state({k: v['count'] for k, v in sources.summary(layer_id).items()}),
              'limits': capability.limits(), 'remote': server}
    if not paths.is_external(layer_id):
        answer['engine'] = _engine_state()
    return jsonify(answer)


# @manual geo/api-reference#site-3d-models
@blueprint.route(_URL + 'source', methods=['POST'])
@login_required
def api_geo_model3d_build_source():
    layer_id = request.form.get('layer_id')
    denied = _check(layer_id, external=True)
    if denied:
        return denied
    if paths.is_external(layer_id):
        jobs.sweep_external()
    try:
        with jobs.idle(layer_id):
            sources.add(layer_id, request.form.get('kind'), request.files.getlist('file'))
    except jobs.Busy:
        return _error('busy', 409)
    except sources.SourceError as e:
        return _error(e.code, 400, **({'file': e.file_name} if e.file_name else {}))
    except OSError:
        logger.exception('could not store photos')
        return _error('save_failed', 500)
    return jsonify({'ok': True, 'sources': sources.summary(layer_id)})


# @manual geo/api-reference#site-3d-models
@blueprint.route(_URL + 'sources', methods=['GET'])
@login_required
def api_geo_model3d_build_sources():
    layer_id = request.args.get('layer_id')
    denied = _check(layer_id)
    if denied:
        return denied
    return jsonify({'ok': True, 'sources': sources.summary(layer_id)})


# @manual geo/api-reference#site-3d-models
@blueprint.route(_URL + 'thumb', methods=['GET'])
@login_required
def api_geo_model3d_build_thumb():
    """A small picture of one stored photo, to pick it out for ``align``."""
    layer_id = request.args.get('layer_id')
    denied = _check(layer_id)
    if denied:
        return denied
    path = sources.find(layer_id, request.args.get('file'))
    if not path:
        return _error('unknown_file', 404)
    try:
        picture = sources.thumbnail(path)
    except Exception:
        logger.exception('could not make a thumbnail')
        return _error('unsupported_type', 500)
    response = send_file(picture, mimetype='image/jpeg')
    response.headers['Cache-Control'] = 'private, max-age=300'
    return response


# @manual geo/api-reference#site-3d-models
@blueprint.route(_URL + 'source/clear', methods=['POST'])
@login_required
def api_geo_model3d_build_source_clear():
    data = _json_body()
    layer_id = data.get('layer_id')
    denied = _check(layer_id, external=True)
    if denied:
        return denied
    try:
        with jobs.idle(layer_id):
            sources.clear(layer_id, data.get('kind'))
    except jobs.Busy:
        return _error('busy', 409)
    except sources.SourceError as e:
        return _error(e.code)
    left = sources.summary(layer_id)
    if paths.is_external(layer_id) and not any(k['count'] for k in left.values()):
        jobs.discard(layer_id)      # the other server has collected what it wanted
    return jsonify({'ok': True, 'sources': left})


# @manual geo/api-reference#site-3d-models
@blueprint.route(_URL + 'server', methods=['POST'])
@login_required
def api_geo_model3d_build_server():
    data = _json_body()
    denied = _check(data.get('layer_id'))
    if denied:
        return denied
    # One setting for the whole installation, with a key in it.
    if not utils_general.user_has_permission('edit_settings', silent=True):
        return _error('permission_denied', 403)
    code = remote.save_config(data.get('url'), data.get('api_key'), data.get('verify_tls'))
    if code:
        return _error(code)
    return jsonify({'ok': True, 'remote': remote.public_config()})


# @manual geo/api-reference#site-3d-models
@blueprint.route(_URL + 'engine', methods=['POST'])
@login_required
def api_geo_model3d_build_engine():
    """Install or remove the optional engine on this server."""
    data = _json_body()
    denied = _check(data.get('layer_id'))
    if denied:
        return denied
    # Installs system packages: for whoever manages the installation.
    if not utils_general.user_has_permission('edit_settings', silent=True):
        return _error('permission_denied', 403)
    action = data.get('action')
    if action not in ('install', 'remove'):
        return _error('invalid_server')
    try:
        if action == 'remove':
            engine_install.remove()
        else:
            _reap(engine_install.start())
    except engine_install.Refused as e:
        return _error('busy' if e.code == 'build_running' else e.code, 409)
    except OSError:
        logger.exception('could not %s the model engine', action)
        return _error('tool_failed', 500)
    return jsonify({'ok': True, 'engine': _engine_state()})


# @manual geo/api-reference#site-3d-models
@blueprint.route(_URL + 'start', methods=['POST'])
@login_required
def api_geo_model3d_build_start():
    data = _json_body()
    layer_id = data.get('layer_id')
    denied = _check(layer_id, external=True)
    if denied:
        return denied
    quality = data.get('quality') or 'standard'
    server = data.get('server') or 'local'
    if quality not in ('preview', 'standard'):
        return _error('invalid_quality')
    if server not in ('local', 'remote') or (server == 'remote' and paths.is_external(layer_id)):
        return _error('invalid_server')
    counts = {k: v['count'] for k, v in sources.summary(layer_id).items()}
    if not any(counts.values()):
        return _error('no_images')
    if counts['walk'] + counts['drone'] + 6 * counts['pano'] < _MIN_VIEWS:
        return _error('too_few_images')
    if server == 'local':
        state = capability.local_state(counts)
        if not state['available']:
            return _error(state['reason'], 409)
        if state['preview_only'] and quality != 'preview':
            return _error('low_memory', 409)
    elif not remote.public_config()['configured']:
        return _error('remote_not_configured', 409)
    jobs.sweep_external()
    _settle(layer_id)               # do not throw away a finished, unapplied model
    try:
        process = jobs.start(layer_id, quality, server)
    except jobs.Busy as e:
        return _error(str(e) or 'busy', 409)
    except OSError:
        logger.exception('could not start the model build')
        return _error('tool_failed', 500)
    threading.Thread(target=_watch, args=(current_app._get_current_object(), layer_id, process),
                     daemon=True, name='aot-site-model-watch').start()
    return jsonify({'ok': True, 'job': jobs.public(jobs.read_job(layer_id))})


# @manual geo/api-reference#site-3d-models
@blueprint.route(_URL + 'status', methods=['GET'])
@login_required
def api_geo_model3d_build_status():
    layer_id = request.args.get('layer_id')
    denied = _check(layer_id, external=True)
    if denied:
        return denied
    answer = {'ok': True, 'job': jobs.public(_settle(layer_id))}
    if not paths.is_external(layer_id):
        answer['engine'] = _engine_state()
    return jsonify(answer)


# @manual geo/api-reference#site-3d-models
@blueprint.route(_URL + 'cancel', methods=['POST'])
@login_required
def api_geo_model3d_build_cancel():
    layer_id = _json_body().get('layer_id')
    denied = _check(layer_id, external=True)
    if denied:
        return denied
    before = jobs.read_job(layer_id)
    if before and before.get('state') in jobs.LIVE_STATES + ('built',):
        with jobs.locked(os.path.join(paths.layer_dir(layer_id), 'finalize.lock')):
            stopped = jobs.cancel(layer_id)     # newer than ``before``: has remote_id
        if before.get('server') == 'remote':
            remote.cancel_remote(stopped)
    return jsonify({'ok': True, 'job': jobs.public(jobs.read_job(layer_id))})


# @manual geo/api-reference#site-3d-models
@blueprint.route(_URL + 'align', methods=['POST'])
@login_required
def api_geo_model3d_build_align():
    """Compute (only) a placement from two inputs pointed to on the map."""
    data = _json_body()
    layer_id = data.get('layer_id')
    denied = _check(layer_id)
    if denied:
        return denied
    job = _settle(layer_id)
    cameras = {c['file']: c for c in (job or {}).get('cameras') or []}
    if not job or job.get('state') != 'done' or not cameras:
        return _error('no_cameras', 409)
    layer = layers._model3d_layer(layer_id)
    if layer and _model_options(layer).get('model_url') != job.get('model_url'):
        return _error('model_changed', 409)     # positions belong to another file
    points = data.get('points')
    if not (isinstance(points, list) and len(points) == 2 and
            all(isinstance(p, dict) for p in points)):
        return _error('invalid_point')
    pairs = []
    for point in points:
        name = point.get('file')
        camera = cameras.get(name) if isinstance(name, str) else None
        if not camera:
            return _error('unknown_file')
        try:
            where = (float(point['lat']), float(point['lon']))
        except (KeyError, TypeError, ValueError):
            return _error('invalid_point')
        pairs.append(((camera['x'], camera['z']), where))
    if points[0]['file'] == points[1]['file']:
        return _error('same_input')
    try:
        placement = align.solve(pairs[0][0], pairs[0][1], pairs[1][0], pairs[1][1])
    except align.AlignError as e:
        return _error(e.code)
    return jsonify({'ok': True, 'placement': placement})


# @manual geo/api-reference#site-3d-models
@blueprint.route(_URL + 'result', methods=['GET'])
@login_required
def api_geo_model3d_build_result():
    """The GLB of a build another AoT server asked for."""
    layer_id = request.args.get('layer_id')
    denied = _check(layer_id, external=True)
    if denied:
        return denied
    if not paths.is_external(layer_id):
        return _error('layer_not_found', 404)
    _settle(layer_id)
    path = os.path.join(paths.layer_dir(layer_id), 'result.glb')
    if not os.path.isfile(path):
        return _error('not_found', 404)
    return send_file(path, mimetype='model/gltf-binary')
