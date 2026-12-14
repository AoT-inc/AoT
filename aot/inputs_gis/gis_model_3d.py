# coding=utf-8
"""
gis_model_3d.py
User-uploaded 3D site model (GLB) drawn on the map.

The model is built from site photos (aot/utils/site_model) or made elsewhere
(a scanner app, a CAD export) and uploaded as one binary glTF file. This layer
places it: an origin (lat/lon), a heading, a height offset and a scale, stored
in the GeoLayer ``options`` JSON by the upload/save routes.

Model frame (same as the facility models): +X east, +Y up, +Z south, metres,
with the model origin sitting on ``origin_lat`` / ``origin_lon``.

@phase active
@stability experimental
@dependency AbstractGisInput
"""
from flask_babel import lazy_gettext as lg

from aot.inputs_gis.base_input_gis import AbstractGisInput

# Placement fields: (option id, default, min, max). The save route and the
# provider both read this so the limits live in one place.
PLACEMENT_FIELDS = (
    ('origin_lat', None, -90.0, 90.0),
    ('origin_lon', None, -180.0, 180.0),
    ('heading', 0.0, -360.0, 360.0),
    ('altitude', 0.0, -1000.0, 10000.0),
    ('scale', 1.0, 0.001, 1000.0),
)


def parse_hide_under_facility(raw):
    """Off only when saved as off; a layer without the key reads as on."""
    return str(raw).strip().lower() not in ('false', '0')


def parse_placement_value(option_id, raw):
    """Return ``raw`` as a float inside the field's range, or None if invalid."""
    for fid, _default, lo, hi in PLACEMENT_FIELDS:
        if fid != option_id:
            continue
        try:
            val = float(raw)
        except (TypeError, ValueError):
            return None
        if val != val or val < lo or val > hi:  # NaN or out of range
            return None
        return val
    return None


INPUT_INFORMATION = {
    'input_name_unique': 'gis_model_3d',
    'input_manufacturer': lg('AoT'),
    'message': lg(
        'Show a 3D model of the site on the map. Build it here from photos of the '
        'site or upload a GLB file made elsewhere, then set where it sits.'),
    'country': ['GL'],
    'input_name': '3D Site Model',
    'input_library': 'gis_model_3d',
    'measurements_name': 'Status',
    'measurements_dict': {
        'status': {
            'measurement': 'status',
            'unit': 'enabled',
            'name': 'Status'
        }
    },
    'url_manufacturer': '',
    'attribution': '',
    'options_enabled': ['custom_options'],
    'options_disabled': ['period', 'measurements_delay'],
    'layer_role': 'overlay',
    'ambient_role': 'ground.imagery',
    'layer_type': 'model3d',
    'dependencies_module': [],
    'time_enabled': False,
    # Rendered by a dedicated panel (file upload + placement), not the generic
    # option form. Declared here so values persist through geo_layer_mod.
    'custom_options': [
        {'id': 'model_url', 'type': 'hidden', 'default': '', 'name': 'Model URL'},
        {'id': 'origin_lat', 'type': 'hidden', 'default': '', 'name': 'Origin latitude'},
        {'id': 'origin_lon', 'type': 'hidden', 'default': '', 'name': 'Origin longitude'},
        {'id': 'heading', 'type': 'hidden', 'default': '0', 'name': 'Heading (deg)'},
        {'id': 'altitude', 'type': 'hidden', 'default': '0', 'name': 'Height offset (m)'},
        {'id': 'scale', 'type': 'hidden', 'default': '1', 'name': 'Scale'},
        {'id': 'hide_under_facility', 'type': 'hidden', 'default': 'true',
         'name': 'Hide under facility models'},
    ],
}


class InputModule(AbstractGisInput):
    """
    Georeferenced 3D model layer (GLB).

    @phase active
    @stability experimental
    @dependency AbstractGisInput
    """
    def __init__(self, input_dev, testing=False):
        super(InputModule, self).__init__(input_dev, testing=testing, name=__name__)
        self.layer_type = 'model3d'
        self.layer_category = 'overlay'
        self.default_url = ''
        self.attribution = ''

    def get_url(self):
        """The 'url' of a model layer is the served path of the uploaded GLB."""
        return self.get_custom_option('model_url', '') or ''

    def get_placement(self):
        """Stored placement as floats; None when the origin is not set yet."""
        out = {}
        for fid, default, _lo, _hi in PLACEMENT_FIELDS:
            val = parse_placement_value(fid, self.get_custom_option(fid, ''))
            if val is None:
                if default is None:
                    return None
                val = default
            out[fid] = val
        return out

    def get_leaflet_options(self):
        """Carry the placement to the frontend via the layer's ``options``."""
        options = super(InputModule, self).get_leaflet_options()
        placement = self.get_placement()
        if placement:
            options.update(placement)
        options['hide_under_facility'] = parse_hide_under_facility(
            self.get_custom_option('hide_under_facility', ''))
        return options
