# coding=utf-8
"""
Geo Information Service Routes.
Unified Geo System.

주제별 라우트는 형제 모듈(routes_geo_layer/shape/summary/schedule/device/map/facility 등)에
있다. 이 파일은 공유 blueprint 선언과 전역 훅(after_request·context_processor)만 갖는다.
"""
from flask import Blueprint, request

blueprint = Blueprint('routes_geo', __name__)




@blueprint.after_request
def add_cors_headers(response):
    """Add CORS headers to API responses so cross-origin callers can read them."""
    if request.path.startswith('/api/'):
        response.headers['Access-Control-Allow-Origin'] = '*'
        response.headers['Access-Control-Allow-Methods'] = 'GET, POST, OPTIONS'
        response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization, X-API-KEY'
    return response

@blueprint.context_processor
def inject_dictionary():
    # inject_variables (incl. geo_config) is already on every render through
    # routes_static's app_context_processor; building it again here cost one more
    # full pass per geo page. Nothing geo-specific is added any more: the old
    # 'geo_config' fallback could not fire because inject_variables always sets it.
    return {}

# 주제별 형제 모듈 — 같은 blueprint 를 공유하며 데코레이트한다.
# 서로 참조하는 모듈은 참조되는 쪽을 먼저 import 한다.
from aot.aot_flask import routes_geo_layer
from aot.aot_flask import routes_geo_model_build   # routes_geo_layer 뒤여야 함
from aot.aot_flask import routes_geo_shape
from aot.aot_flask import routes_geo_summary
from aot.aot_flask import routes_geo_schedule
from aot.aot_flask import routes_geo_device
from aot.aot_flask import routes_geo_map
from aot.aot_flask import routes_geo_facility
from aot.aot_flask import routes_geo_commissioning
from aot.aot_flask import routes_geo_iec
from aot.aot_flask import routes_geo_plot
from aot.aot_flask import routes_geo_field_path   # routes_geo_plot 뒤여야 함
from aot.aot_flask import routes_geo_vehicle   # routes_geo_plot 뒤여야 함
from aot.aot_flask import routes_geo_vehicle_mission   # routes_geo_plot 뒤여야 함
from aot.aot_flask import routes_geo_journal
from aot.aot_flask import routes_geo_equipment
from aot.aot_flask import routes_geo_device_split   # routes_geo_plot 뒤여야 함
