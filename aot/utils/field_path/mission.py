# coding=utf-8
"""Path model -> MAVLink mission items for upload. Stdlib only.

The same items `adapters.to_wpl110` writes to a file, as plain dicts: a home
placeholder, one speed command, then the waypoints. Waypoint logic is not
repeated here: readiness checks and the point list come from `adapters._ready`.

Only navigation waypoints and a speed command are produced. Takeoff, landing,
start and return commands are never generated: the operator adds those in the
ground station, and nothing here starts the vehicle.
"""
from aot.utils.field_path.adapters import (
    MAV_CMD_DO_CHANGE_SPEED, MAV_CMD_NAV_WAYPOINT, MAV_FRAME_GLOBAL_RELATIVE_ALT,
    MAV_FRAME_MISSION, SPEED_TYPE_GROUND, ExportError, _ready)

MAV_FRAME_GLOBAL = 0
# Vehicles refuse longer missions (ArduPilot answers NO_SPACE); stop earlier and say why.
MAX_ITEMS = 700
_E7 = 1e7


def _e7(degrees):
    return int(round(degrees * _E7))


def mission_items(path):
    """-> list of item dicts with seq, frame, command, param1-4, x, y (degrees * 1e7), z.

    Raises `adapters.ExportError` (`blocked`, `no_altitude`, `too_many`).
    """
    points, altitude = _ready(path)
    lon0, lat0 = points[0]
    items = [
        # seq 0 is the home slot; ArduPilot replaces it with its own home position.
        {'frame': MAV_FRAME_GLOBAL, 'command': MAV_CMD_NAV_WAYPOINT,
         'param1': 0, 'param2': 0, 'param3': 0, 'param4': 0,
         'x': _e7(lat0), 'y': _e7(lon0), 'z': 0.0},
        # Without this the vehicle flies at its own default speed.
        {'frame': MAV_FRAME_MISSION, 'command': MAV_CMD_DO_CHANGE_SPEED,
         'param1': SPEED_TYPE_GROUND, 'param2': float(path['vehicle']['speed_mps']),
         'param3': -1, 'param4': 0, 'x': 0, 'y': 0, 'z': 0.0},
    ]
    for lon, lat in points:
        items.append({
            'frame': MAV_FRAME_GLOBAL_RELATIVE_ALT, 'command': MAV_CMD_NAV_WAYPOINT,
            'param1': 0, 'param2': 0, 'param3': 0, 'param4': 0,
            'x': _e7(lat), 'y': _e7(lon), 'z': float(altitude)})
    if len(items) > MAX_ITEMS:
        raise ExportError('too_many')
    for seq, item in enumerate(items):
        item['seq'] = seq
    return items


def summary(items):
    """What the person confirms: counts, flight height, speed, first and last point."""
    waypoints = [i for i in items
                 if i['command'] == MAV_CMD_NAV_WAYPOINT and i['seq'] > 0]
    speed = next((i['param2'] for i in items
                  if i['command'] == MAV_CMD_DO_CHANGE_SPEED), None)
    first, last = waypoints[0], waypoints[-1]
    return {
        'items': len(items),
        'waypoints': len(waypoints),
        'altitude_m': first['z'],
        'speed_mps': speed,
        # What the vehicle will be told to do, by command: the confirm step shows it.
        'commands': {'waypoint': len(waypoints),
                     'speed': sum(1 for i in items if i['command'] == MAV_CMD_DO_CHANGE_SPEED)},
        'first': {'lat': first['x'] / _E7, 'lon': first['y'] / _E7},
        'last': {'lat': last['x'] / _E7, 'lon': last['y'] / _E7},
    }
