# coding=utf-8
"""Path model -> file formats. Stdlib only.

Both MAVLink formats carry a speed command followed by navigation waypoints.
The path ends on its first waypoint, so the operator takes off there. Takeoff,
landing and payload (spray) switching are not generated; the operator adds them
in the ground station.

`to_wpml_kmz` writes the DJI WPML route file (`.kmz`) for DJI Pilot 2. That
format is EXPERIMENTAL in AoT: it follows the WPML spec as published in
github.com/dji-sdk/Cloud-API-Doc (2024 copy, namespace 1.0.2) and has not been
opened on a real DJI controller yet. Like the MAVLink files it carries no
takeoff, landing, camera or payload action; the pilot starts it in Pilot 2.
"""
import io
import json
import zipfile
from xml.etree import ElementTree as ET

from aot.utils.field_path.planner import is_blocked, waypoints

MAV_CMD_NAV_WAYPOINT = 16
MAV_CMD_DO_CHANGE_SPEED = 178
MAV_FRAME_MISSION = 2
MAV_FRAME_GLOBAL_RELATIVE_ALT = 3
SPEED_TYPE_GROUND = 1


class ExportError(ValueError):
    """The path cannot be exported. `code` is a check code."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _ready(path):
    if is_blocked(path) or not path['segments']:
        raise ExportError('blocked')
    altitude = path['vehicle'].get('altitude_m')
    if not altitude:
        raise ExportError('no_altitude')
    return waypoints(path), altitude


def _latlon_ring(ring):
    # QGC polygons are open [lat, lon] lists; GeoJSON rings are closed [lon, lat].
    pts = ring[:-1] if len(ring) > 1 and ring[0] == ring[-1] else ring
    return [[lat, lon] for lon, lat in pts]


def to_qgc_plan(path):
    """QGroundControl `.plan`: mission plus inclusion / exclusion geofence."""
    points, altitude = _ready(path)
    speed = path['vehicle']['speed_mps']
    # Without this the vehicle flies at its own default speed.
    items = [{
        'type': 'SimpleItem', 'autoContinue': True,
        'command': MAV_CMD_DO_CHANGE_SPEED, 'doJumpId': 1,
        'frame': MAV_FRAME_MISSION,
        'params': [SPEED_TYPE_GROUND, speed, -1, 0, 0, 0, 0],
    }] + [{
        'type': 'SimpleItem', 'autoContinue': True,
        'command': MAV_CMD_NAV_WAYPOINT, 'doJumpId': i,
        'frame': MAV_FRAME_GLOBAL_RELATIVE_ALT,
        'params': [0, 0, 0, None, lat, lon, altitude],
    } for i, (lon, lat) in enumerate(points, start=2)]
    area = path['area']
    fences = [{'inclusion': True, 'version': 1,
               'polygon': _latlon_ring(area['boundary'])}]
    fences += [{'inclusion': False, 'version': 1, 'polygon': _latlon_ring(r)}
               for r in area['exclusions']]
    doc = {
        'fileType': 'Plan', 'version': 1, 'groundStation': 'QGroundControl',
        'geoFence': {'version': 2, 'circles': [], 'polygons': fences},
        'rallyPoints': {'version': 2, 'points': []},
        'mission': {
            'version': 2, 'firmwareType': 0, 'vehicleType': 2,
            'cruiseSpeed': speed, 'hoverSpeed': speed,
            'globalPlanAltitudeMode': 1,
            'plannedHomePosition': [points[0][1], points[0][0], 0],
            'items': items,
        },
    }
    return json.dumps(doc, indent=2).encode('utf-8')


def to_wpl110(path):
    """`QGC WPL 110` text (Mission Planner). Carries no geofence."""
    points, altitude = _ready(path)
    lon0, lat0 = points[0]
    rows = ['QGC WPL 110',
            '\t'.join(['0', '1', '0', '16', '0', '0', '0', '0',
                       '%.7f' % lat0, '%.7f' % lon0, '0', '1']),
            '\t'.join(['1', '0', str(MAV_FRAME_MISSION),
                       str(MAV_CMD_DO_CHANGE_SPEED), str(SPEED_TYPE_GROUND),
                       '%.2f' % path['vehicle']['speed_mps'], '-1', '0',
                       '0', '0', '0', '1'])]
    for i, (lon, lat) in enumerate(points, start=2):
        rows.append('\t'.join([
            str(i), '0', str(MAV_FRAME_GLOBAL_RELATIVE_ALT),
            str(MAV_CMD_NAV_WAYPOINT), '0', '0', '0', '0',
            '%.7f' % lat, '%.7f' % lon, '%.2f' % altitude, '1']))
    return ('\n'.join(rows) + '\n').encode('ascii')


# ── DJI WPML (.kmz) — experimental, untested on a real controller ───────────
# Spec: Cloud-API-Doc docs/en/60.api-reference/00.dji-wpml (template-kml,
# waylines-wpml, common-element). Element names and enum values below are
# copied from there; nothing here is verified on hardware.
KML_NS = 'http://www.opengis.net/kml/2.2'
WPML_NS = 'http://www.dji.com/wpmz/1.0.2'
# droneInfo / payloadInfo are required by the format. Default = the model of
# DJI's own sample file (Matrice 30: drone 67 sub 0, payload 52 "M30 Camera").
# Before a field test the user must tell us the real aircraft and camera;
# other documented codes: 89 M350 RTK, 60 M300 RTK, 77 Mavic 3 Enterprise
# (sub 0 M3E, 1 M3T, 2 M3M), 91 Matrice 3D (sub 0 M3D, 1 M3TD).
DJI_DRONE_ENUM_DEFAULT = 67
DJI_DRONE_SUB_ENUM_DEFAULT = 0
DJI_PAYLOAD_ENUM_DEFAULT = 52
DJI_PAYLOAD_POSITION = 0
# Decided 2026-12-21: at the end the aircraft leaves route mode and hovers;
# the pilot takes over (the MAVLink files end without RTL either).
DJI_FINISH_ACTION = 'noAction'
# Decided 2026-12-21: on RC signal loss leave the route and run the aircraft's
# own lost-signal action (return home); never "goContinue".
DJI_EXIT_ON_RC_LOST = 'executeLostAction'
DJI_RC_LOST_ACTION = 'goBack'
DJI_FLY_TO_WAYLINE = 'safely'          # climb first, then fly to waypoint 0
# Stop on every waypoint, straight legs: the corners are flown as planned,
# which is what the planner's clearance checks assume.
DJI_TURN_MODE = 'toPointAndStopWithDiscontinuityCurvature'
DJI_HEADING_MODE = 'followWayline'
DJI_HEADING_PATH_MODE = 'followBadArc'
# Heights are relative to the takeoff point, like MAV_FRAME_GLOBAL_RELATIVE_ALT.
DJI_HEIGHT_MODE = 'relativeToStartPoint'
DJI_MIN_SECURITY_HEIGHT_M = 1.2        # RC range [1.2, 1500] per the spec
WPML_KMZ_MIMETYPE = 'application/vnd.google-earth.kmz'
_ZIP_DATE = (1980, 1, 1, 0, 0, 0)      # fixed: same path, same bytes

ET.register_namespace('', KML_NS)
ET.register_namespace('wpml', WPML_NS)


def _k(parent, tag, text=None):
    el = ET.SubElement(parent, '{%s}%s' % (KML_NS, tag))
    if text is not None:
        el.text = text
    return el


def _w(parent, tag, text=None):
    el = ET.SubElement(parent, '{%s}%s' % (WPML_NS, tag))
    if text is not None:
        el.text = str(text)
    return el


def _num(value):
    return ('%.2f' % float(value)).rstrip('0').rstrip('.')


def _mission_config(doc, altitude, speed, waylines):
    cfg = _w(doc, 'missionConfig')
    _w(cfg, 'flyToWaylineMode', DJI_FLY_TO_WAYLINE)
    _w(cfg, 'finishAction', DJI_FINISH_ACTION)
    _w(cfg, 'exitOnRCLost', DJI_EXIT_ON_RC_LOST)
    _w(cfg, 'executeRCLostAction', DJI_RC_LOST_ACTION)
    _w(cfg, 'takeOffSecurityHeight',
       _num(max(DJI_MIN_SECURITY_HEIGHT_M, altitude)))
    _w(cfg, 'globalTransitionalSpeed', _num(speed))
    if waylines:
        # Required in waylines.wpml. The route height, so a return climbs no
        # higher than the work itself; the pilot may raise it in Pilot 2.
        _w(cfg, 'globalRTHHeight', _num(altitude))
    drone = _w(cfg, 'droneInfo')
    _w(drone, 'droneEnumValue', DJI_DRONE_ENUM_DEFAULT)
    _w(drone, 'droneSubEnumValue', DJI_DRONE_SUB_ENUM_DEFAULT)
    payload = _w(cfg, 'payloadInfo')
    _w(payload, 'payloadEnumValue', DJI_PAYLOAD_ENUM_DEFAULT)
    _w(payload, 'payloadPositionIndex', DJI_PAYLOAD_POSITION)


def _point(placemark, lon, lat):
    # KML order is longitude,latitude.
    _k(_k(placemark, 'Point'), 'coordinates', '%.8f,%.8f' % (lon, lat))


def _xml(root):
    return ET.tostring(root, encoding='UTF-8', xml_declaration=True)


def _template_kml(points, altitude, speed):
    root = ET.Element('{%s}kml' % KML_NS)
    doc = _k(root, 'Document')
    _mission_config(doc, altitude, speed, waylines=False)
    folder = _k(doc, 'Folder')
    _w(folder, 'templateType', 'waypoint')
    _w(folder, 'templateId', 0)
    sys_param = _w(folder, 'waylineCoordinateSysParam')
    _w(sys_param, 'coordinateMode', 'WGS84')
    _w(sys_param, 'heightMode', DJI_HEIGHT_MODE)
    _w(folder, 'autoFlightSpeed', _num(speed))
    _w(folder, 'globalHeight', _num(altitude))
    _w(folder, 'gimbalPitchMode', 'manual')    # no per-point gimbal setting
    heading = _w(folder, 'globalWaypointHeadingParam')
    _w(heading, 'waypointHeadingMode', DJI_HEADING_MODE)
    _w(heading, 'waypointHeadingPathMode', DJI_HEADING_PATH_MODE)
    _w(folder, 'globalWaypointTurnMode', DJI_TURN_MODE)
    for i, (lon, lat) in enumerate(points):
        pm = _k(folder, 'Placemark')
        _point(pm, lon, lat)
        _w(pm, 'index', i)
        for flag in ('useGlobalHeight', 'useGlobalSpeed',
                     'useGlobalHeadingParam', 'useGlobalTurnParam'):
            _w(pm, flag, 1)
    return _xml(root)


def _waylines_wpml(points, altitude, speed):
    root = ET.Element('{%s}kml' % KML_NS)
    doc = _k(root, 'Document')
    _mission_config(doc, altitude, speed, waylines=True)
    folder = _k(doc, 'Folder')
    _w(folder, 'templateId', 0)
    _w(folder, 'executeHeightMode', DJI_HEIGHT_MODE)
    _w(folder, 'waylineId', 0)
    _w(folder, 'autoFlightSpeed', _num(speed))
    for i, (lon, lat) in enumerate(points):
        pm = _k(folder, 'Placemark')
        _point(pm, lon, lat)
        _w(pm, 'index', i)
        _w(pm, 'executeHeight', _num(altitude))
        _w(pm, 'waypointSpeed', _num(speed))
        heading = _w(pm, 'waypointHeadingParam')
        _w(heading, 'waypointHeadingMode', DJI_HEADING_MODE)
        _w(heading, 'waypointHeadingPathMode', DJI_HEADING_PATH_MODE)
        turn = _w(pm, 'waypointTurnParam')
        _w(turn, 'waypointTurnMode', DJI_TURN_MODE)
        _w(turn, 'waypointTurnDampingDist', 0)
    return _xml(root)


def to_wpml_kmz(path):
    """DJI WPML route file (`.kmz`) for DJI Pilot 2. Experimental, see above.

    A ZIP holding `wpmz/template.kml` (editable template), `wpmz/waylines.wpml`
    (what the aircraft executes) and an empty `wpmz/res/`. One waypoint
    template, heights relative to the takeoff point, global speed. No actions.
    """
    points, altitude = _ready(path)
    speed = path['vehicle']['speed_mps']
    files = (('wpmz/template.kml', _template_kml(points, altitude, speed)),
             ('wpmz/waylines.wpml', _waylines_wpml(points, altitude, speed)))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as zf:
        for name, body in files:
            info = zipfile.ZipInfo(name, date_time=_ZIP_DATE)
            info.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(info, body)
        zf.writestr(zipfile.ZipInfo('wpmz/res/', date_time=_ZIP_DATE), b'')
    return buf.getvalue()


FORMATS = {
    'qgc_plan': (to_qgc_plan, 'plan', 'application/json'),
    'wpl110': (to_wpl110, 'waypoints', 'text/plain'),
    'dji_wpml': (to_wpml_kmz, 'kmz', WPML_KMZ_MIMETYPE),
}
