# coding=utf-8
"""AoT device: MAVLink vehicle (read-only telemetry, stage 1).

A drone or ground vehicle running ArduPilot or PX4, seen over MAVLink. Same shape as the other
device modules (device_modbus_plc_generic.py): this parent is only an option container. The
connection options are copied to one child Input (MAVLINK_VEHICLE) which owns the socket, runs
the listener thread and writes the measurements. The parent never touches the network (no
loop()/listener(), so controller_function.py sets has_loop=False).

Stage 1 is passive: it does not command the vehicle. See aot/inputs/mavlink_vehicle.py.

@phase active
@stability experimental
@dependency device_blueprint
"""
from flask_babel import lazy_gettext

# Option ids are prefixed "mav_" so inherit_options (name equality) cannot collide with the
# generic Input option names. Keep this list identical to the child's custom_options ids.
REQUEST_STREAMS_DEFAULT = True
_INHERITED = ['mav_connection', 'mav_system_id', 'mav_stale_s',
              'mav_store_s', 'mav_idle_store_s', 'mav_request_streams',
              'mav_gcs_heartbeat']

FUNCTION_INFORMATION = {
    'function_name_unique': 'device_mavlink_vehicle',
    # No "device:" prefix here, see the comment in device_modbus_plc_generic.py.
    'function_name': lazy_gettext('MAVLink Vehicle'),
    'function_name_short': lazy_gettext('MAVLink'),

    'is_device': True,
    'device_category': 'controller',

    'options_disabled': [
        'measurements_select',
        'measurements_configure',
    ],

    'message': lazy_gettext(
        'A drone or ground vehicle running ArduPilot or PX4, connected over MAVLink (UDP or TCP). '
        'AoT records position, altitude, speed, heading, battery, armed state and flight mode, '
        'and can send a saved work path as a mission. It does not directly control the vehicle. '
        'One device uses one connection.'
    ),

    'options_enabled': ['custom_options'],

    'custom_options': [
        {
            'id': 'mav_connection',
            'type': 'text',
            'default_value': 'udpin:0.0.0.0:14550',
            'required': True,
            'name': lazy_gettext('Connection'),
            'phrase': lazy_gettext(
                'udpin:0.0.0.0:14550 (the vehicle or its radio sends to this server) '
                'or tcp:<ip>:<port>')
        },
        {
            'id': 'mav_system_id',
            'type': 'integer',
            'default_value': 0,
            'required': True,
            'name': lazy_gettext('Vehicle system ID'),
            'phrase': lazy_gettext(
                '0 = the first vehicle heard. Set it when several vehicles share one link')
        },
        {
            'id': 'mav_stale_s',
            'type': 'float',
            'default_value': 5.0,
            'required': True,
            'name': lazy_gettext('Link lost after (seconds)'),
            'phrase': lazy_gettext('No heartbeat from the vehicle for this long = link lost')
        },
        {
            'id': 'mav_store_s',
            'type': 'float',
            'default_value': 1.0,
            'required': True,
            'name': lazy_gettext('Store interval while armed (seconds)'),
            'phrase': lazy_gettext('How often values are saved while the vehicle is armed')
        },
        {
            'id': 'mav_idle_store_s',
            'type': 'float',
            'default_value': 30.0,
            'required': True,
            'name': lazy_gettext('Store interval while disarmed (seconds)'),
            'phrase': lazy_gettext('How often values are saved while the vehicle is disarmed')
        },
        {
            'id': 'mav_request_streams',
            'type': 'bool',
            'default_value': REQUEST_STREAMS_DEFAULT,
            'required': False,
            'name': lazy_gettext('Ask the vehicle for telemetry rates'),
            'phrase': lazy_gettext(
                'On by default: AoT asks the vehicle to send position, battery and speed about '
                'twice a second, because ArduPilot sends nothing but heartbeats until asked. On a '
                'radio shared with a pilot\'s ground station this changes the message rates the '
                'vehicle uses on that link, and may slow it. Turn off to only listen, if the '
                'vehicle already streams telemetry to this server.')
        },
        {
            'id': 'mav_gcs_heartbeat',
            'type': 'bool',
            'default_value': False,
            'required': False,
            'name': lazy_gettext('Send ground station heartbeat'),
            'phrase': lazy_gettext(
                'Off by default: AoT only listens. Turn on only if the vehicle sends no data '
                'until it hears a ground station (some PX4 setups). While on, the vehicle sees '
                'AoT as a connected ground station. If the vehicle has its ground station '
                'failsafe enabled, losing this link (AoT restart, network drop) can make it '
                'return home or land.')
        },
    ],

    # One child Input; no Output child in stage 1 (nothing is commanded).
    'device_blueprint': {
        'inputs': [
            {
                'device': 'MAVLINK_VEHICLE',
                # Hidden transport: owns the socket, never listed or picked (P9). The device
                # panel still resolves it through mavlink_child().
                'transport': True,
                'name': '{device_name} 텔레메트리',
                'inherit_options': list(_INHERITED),
            },
        ],
    },
}


def execute_at_creation(error, new_func, dict_functions=None):
    from aot.utils.device_blueprint import create_blueprint_members
    error, created = create_blueprint_members(
        error, new_func, FUNCTION_INFORMATION['device_blueprint'])
    return error, new_func


FUNCTION_INFORMATION['execute_at_creation'] = execute_at_creation


def execute_at_modification(
        messages,
        mod_controller,
        request_form,
        custom_options_dict_presave,
        custom_options_channels_dict_presave,
        custom_options_dict_postsave,
        custom_options_channels_dict_postsave):
    """Push the connection options to the child Input on every save."""
    import json

    from aot.utils.device_blueprint import sync_inherited_options

    # mod_controller is not committed yet; sync from the postsave values (same as modbus module).
    mod_controller.custom_options = json.dumps(custom_options_dict_postsave)
    sync_inherited_options(mod_controller, FUNCTION_INFORMATION['device_blueprint'])

    return (
        messages,
        mod_controller,
        custom_options_dict_postsave,
        custom_options_channels_dict_postsave,
        False,
    )


FUNCTION_INFORMATION['execute_at_modification'] = execute_at_modification


class CustomModule:
    """Container only: the child Input does all I/O."""

    def __init__(self, function, testing=False):
        pass
