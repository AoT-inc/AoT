# Global GIS Settings

The `/geo/setting` page configures system-wide GIS defaults. Settings are stored as a singleton record in the `geo_setting` table.

---

## Default Start Location { #default-start-location }

The default location shown when the map widget and design tool first open.

| Field | Default | Description |
|-------|---------|-------------|
| Latitude | Not set | Empty until you enter or capture a location |
| Longitude | Not set | Empty until you enter or capture a location |
| Zoom Level | 12 | Initial zoom (smaller = wider area, larger = closer in) |

Move the map to the location and zoom you want, then click **Get Location** on the **Current View** row to fill the three fields from the current map view.

---

## Directions { #directions }

Chooses the service that the map widget's directions use to calculate a route.

| Item | Description |
|------|-------------|
| Routing service | The service that calculates routes. The list shows the built-in services together with services registered as [GIS layers](layers.md) that support routing |
| API Key | Shown only when a built-in service is chosen. Saving with the field empty keeps the stored key. A key that contains characters keys do not use, such as spaces, is not saved, and the reason is shown |
| Delete the saved key | Shown only when the chosen built-in service has a stored key. Turn it on and save to delete the key |

The note under the fields says whether a key is stored and whether travel times by car include traffic. The key of a service registered as a layer is set on that layer, not here. The **Sign up and get an API key** link opens the chosen service's sign-up page in a new window.

---

## Design Theme Colors { #design-theme-colors }

Per-layer colors used in the design tool and map widget.

| Layer | Meaning |
|-------|---------|
| Site | Site boundary |
| Zone | Zone boundary |
| Facility | Facility building |
| Equipment | Equipment |
| Device | AoT device marker |
| Panel Background | Property panel background |

Each row has a color picker. A color you have never saved shows the colour currently in use (the global default) and stays unset — it is only saved once you change it. One **Panel Opacity** slider (0–100%, in steps of 5) applies to the property panel background.

---

## Map Behavior

### Zoom Settings { #zoom-settings }

| Field | Default | Description |
|-------|---------|-------------|
| Max Zoom | 25 | Maximum map zoom level (accepts 1–30) |
| Equipment Hide Zoom | 15 | Equipment items are hidden below this zoom level (accepts 1–25) |

**Equipment Hide Zoom** prevents large numbers of equipment items from cluttering the map when zoomed out. When zoom drops below `15`, pipes, connection points, sprinkler coverage areas and 3D facility models are automatically hidden. AoT device markers are not affected — they stay visible at every zoom level.

### Zoom Method { #zoom-method }

| Field | Default | Description |
|-------|---------|-------------|
| Digital Zoom | On | Continue CSS-scale zoom beyond tile resolution |
| Smooth Zoom | On | Smooth interpolation during pinch zoom |

---

## Performance & Rendering { #performance-rendering }

| Field | Default | Description |
|-------|---------|-------------|
| Tile Fade Animation | On | Fade-in animation when tiles load |
| Serve MapLibre Locally | On | Serve the MapLibre GL library from local files instead of the CDN. Turn it off to load the library from the CDN |
| Prefer Canvas Rendering | Off | Prefer Canvas renderer over SVG (Leaflet mode only) |

### Polygon Display Limits { #polygon-display-limits }

Upper counts kept with the map settings. They are stored and can be edited here, but the current map drawing does not apply them yet.

| Field | Default |
|-------|---------|
| Max Site Polygons | 1000 |
| Max Zone Polygons | 1000 |
| Max Device Polygons | 1000 |

---

## Unit Settings { #unit-settings }

Select the length unit for facility engineering calculations and dimension inputs.

| Code | Display |
|------|---------|
| `m` | Meters (default) |
| `cm` | Centimeters |
| `mm` | Millimeters |
| `ft` | Feet |
| `in` | Inches |

---

## API { #api }

```http
GET /api/geo/settings
```

Returns the current global settings as JSON. It requires the Edit Settings permission; without it the request is refused.

The response is `{"ok": true, "saved_state": { ... }, "geo_layers": [...], "search_inputs": [...], "terrain_available": false, "search_provider": "..."}`. `saved_state` carries the stored settings — note that the default start zoom comes back as `zoom` — along with the saved map provider keys. Routing service keys are not included; instead it carries the chosen service (`route_provider`) and the list of services to choose from (`route_providers`: name, whether a key is stored, travel modes, whether traffic is included, and so on).

```http
POST /api/geo/settings
Content-Type: application/json

{
  "default_lat": 37.5665,
  "default_lng": 126.9780,
  "default_zoom": 12,
  "max_zoom": 25,
  "equipment_cull_zoom": 15,
  "digital_zoom": true,
  "smooth_zoom": true,
  "tile_fade_animation": true,
  "maplibre_local_serving": false,
  "prefer_canvas": false,
  "search_provider": "",
  "max_polygons_site": 1000,
  "max_polygons_zone": 1000,
  "max_polygons_device": 1000,
  "theme_site": "#2563eb",
  "theme_zone": "#16a34a",
  "theme_facility": "#ea580c",
  "theme_equipment": "#6b7280",
  "theme_device": "#dc2626",
  "theme_panel_bg": "#ffffff",
  "theme_panel_opacity": 90,
  "route_provider": "openrouteservice",
  "route_api_key": "",
  "route_api_key_clear": false
}
```

Every key is optional — an omitted key keeps its stored value, and keys that are not on the accepted list are silently ignored. Form-encoded bodies are accepted as well as JSON. Theme values are sent as flat `theme_*` keys, not as a nested object; the design drawer's visibility toggles are saved through the same `theme_*` family. An empty `search_provider` means "follow map settings". An empty `route_api_key` keeps the stored key, and `route_api_key_clear: true` deletes the key of the chosen built-in service. A `route_api_key` with characters keys do not use is refused with `{"ok": false, "message": "..."}` before anything is saved. A successful save answers `{"ok": true, "message": "Settings Saved"}`, and saving also requires the Edit Settings permission.

The length unit is not part of this endpoint. It has its own:

```http
GET /api/geo/settings/length_unit
PUT /api/geo/settings/length_unit
Content-Type: application/json

{ "length_unit": "m" }
```

`GET` returns the current unit together with the list of supported units; `PUT` refuses any value outside that list.

---

## Related Pages

- [GIS Layers](layers.md) — Provider API key registration
- [Design Tool](design-tool.md) — Verifying theme color application
