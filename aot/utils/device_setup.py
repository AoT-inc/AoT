"""Device setup floor — keyword search, readiness and dependency install for adding
an input or output. The AI path (`find.device_types` / `configure.input_create`)
uses it now; the web add flow is meant to call the same functions.

Design: .local/plans/2026-12-12_device_setup_c_plan.md (private).

Nothing here creates a device row. Creating stays in `utils_input.input_add` /
`utils_output.output_add`, so the web and the AI keep one creation path.
"""
import glob
import logging
import os
import threading

logger = logging.getLogger('aot.device_setup')

#: Words people use for what a device measures or moves -> tokens found in the
#: catalog (measurement keys, module names, output kinds). Keys are lower case.
#: Only words that do not already appear in module names need an entry.
KEYWORD_ALIASES = {
    # measurements
    '온도': ('temperature',), '기온': ('temperature',), 'temp': ('temperature',),
    '습도': ('humidity',), 'rh': ('humidity',),
    '토양': ('soil', 'moisture'), '수분': ('moisture',), '토양수분': ('moisture',),
    '조도': ('light', 'lux', 'illuminance'), '빛': ('light', 'lux'), '광량': ('light', 'par', 'ppfd'),
    '이산화탄소': ('co2',), '탄산가스': ('co2',),
    '기압': ('pressure',), '압력': ('pressure',), '수압': ('pressure',),
    '전압': ('voltage',), '전류': ('current',), '전력': ('power',),
    '수위': ('level', 'distance'), '거리': ('distance',),
    '유량': ('flow',), '산도': ('ph',), '전기전도도': ('ec', 'electrical_conductivity'),
    '용존산소': ('do', 'dissolved_oxygen'), '수온': ('temperature',),
    '풍속': ('wind', 'speed'), '풍향': ('wind', 'direction'), '강우': ('rain', 'precipitation'),
    '비': ('rain', 'precipitation'), '날씨': ('weather',), '기상대': ('weather', 'station'),
    'cpu': ('cpu',), '디스크': ('disk',),
    # outputs
    '릴레이': ('relay', 'gpio', 'on/off'), '스위치': ('switch', 'relay', 'on_off'),
    '펌프': ('pump', 'peristaltic'), '밸브': ('valve',), '모터': ('motor',),
    '조명': ('light', 'led', 'pwm'), '팬': ('fan', 'pwm'), '환풍기': ('fan',),
    '플러그': ('plug', 'kasa', 'tasmota', 'shelly'), '스마트플러그': ('plug',),
    '서보': ('servo',), '스테퍼': ('stepper',),
    '가상': ('virtual',),
    # connections
    '로라': ('lorawan', 'chirpstack', 'ttn'), '로라완': ('lorawan',),
    '와이파이': ('wifi', 'ip', 'http'), '블루투스': ('bt', 'bluetooth'),
    '시리얼': ('uart', 'serial'), '원와이어': ('1wire', 'onewire'),
}

#: The most results returned for one search; readiness is computed only for these.
SEARCH_LIMIT = 10


def _norm(value):
    return str(value or '').strip().lower()


def _query_tokens(query):
    """Split a query into tokens; each token is a tuple of alternatives
    (the word itself plus its aliases). Every token must match one alternative."""
    tokens = []
    for raw in str(query or '').replace(',', ' ').replace('/', ' ').split():
        word = _norm(raw).strip('()[]:')
        if not word:
            continue
        alts = [word]
        for alias in KEYWORD_ALIASES.get(word, ()):
            if alias not in alts:
                alts.append(alias)
        tokens.append(tuple(alts))
    return tokens


def _haystack(entry, conns, purposes=()):
    """Searchable fields of one catalog entry, weighted: (text, weight)."""
    from aot.config_devices_units import MEASUREMENTS
    strong = ' '.join([entry.get('module') or '', str(entry.get('name') or '')])
    names = []
    for key in entry.get('measure_keys') or ():
        names.append(key)
        info = MEASUREMENTS.get(key) or {}
        if info.get('name'):
            names.append(str(info['name']))
    weak = ' '.join([
        str(entry.get('manufacturer') or ''), str(entry.get('library') or ''),
        str(entry.get('measurements_name') or ''), ' '.join(names),
        ' '.join(entry.get('interfaces') or ()), ' '.join(conns),
        ' '.join(entry.get('output_types') or ()), ' '.join(purposes),
    ])
    return _norm(strong).replace('_', ' '), _norm(weak).replace('_', ' ')


def _score(tokens, strong, weak):
    """0 when a token matches nothing; otherwise higher = better.

    The typed word and its first alias count fully; broader aliases (e.g. 릴레이 ->
    gpio) count half, so a device named for the word ranks above a generic one."""
    total = 0
    words = strong.split()
    compact = strong.replace(' ', '').replace('-', '')
    for alts in tokens:
        best = 0
        for idx, alt in enumerate(alts):
            a = alt.replace('_', ' ')
            if a in words:
                pts = 10
            elif a in strong or a.replace(' ', '').replace('-', '') in compact:
                pts = 6
            elif a in weak:
                pts = 2
            else:
                continue
            best = max(best, pts if idx <= 1 else max(1, pts // 2))
        if not best:
            return 0
        total += best
    return total


def _entries(kind, types):
    """Catalog-shaped entries from a type dict (`parse_input_information()` /
    `parse_output_information()`), so search sees exactly what create accepts."""
    from aot.aot_flask.utils.utils_device_catalog import _as_list, _measurement_keys
    from aot.config import PATH_INPUTS_GIS
    p = 'input' if kind == 'input' else 'output'
    entries = []
    for module, info in (types or {}).items():
        if not isinstance(info, dict):
            continue
        if str(info.get('file_path') or '').startswith(PATH_INPUTS_GIS):
            continue            # GIS layers are added on the map page
        maker = info.get(f'{p}_manufacturer') or ''
        entries.append({
            'module': module, 'manufacturer': maker, 'is_aot': maker == 'AoT',
            'name': info.get(f'{p}_name') or module,
            'measurements_name': info.get('measurements_name') or '',
            'library': info.get(f'{p}_library') or '',
            'interfaces': _as_list(info.get('interfaces')),
            'output_types': _as_list(info.get('output_types')),
            'measure_keys': _measurement_keys(info)})
    return entries


def _types_of(kind):
    if kind == 'input':
        from aot.aot_flask.utils.utils_input import parse_input_information
        return parse_input_information()
    from aot.utils.outputs import parse_output_information
    return parse_output_information()


def module_types(kind):
    """Type keys the add pickers offer for `kind` (GIS layers excluded)."""
    return [e['module'] for e in _entries(kind, _types_of(kind))]


def search(kind, query, limit=SEARCH_LIMIT, types=None):
    """Types matching every word of `query`, best first.

    `types` is the type dict create uses (default: parsed module files).
    Returns [{type, name, manufacturer, interfaces, score}] (at most `limit`)."""
    from aot.aot_flask.utils import utils_device_catalog as cat
    if kind not in ('input', 'output'):
        raise ValueError("kind must be 'input' or 'output'")
    by_module = cat.INPUT_CONN_BY_MODULE if kind == 'input' else cat.OUTPUT_CONN_BY_MODULE
    tokens = _query_tokens(query)
    if not tokens:
        return []
    wants_virtual = any('virtual' in alt for alts in tokens for alt in alts)
    hits = []
    for entry in _entries(kind, types if types is not None else _types_of(kind)):
        conns = cat.module_conns(entry['module'], entry.get('interfaces') or [], by_module)
        # Output kinds name what moves ("Pump, Motor & Valve"). Input purposes are
        # left out: "Temperature & Humidity" would make temperature-only sensors
        # match "humidity" — inputs match on their measurement keys instead.
        purposes = cat.output_purposes(entry['module']) if kind == 'output' else ()
        strong, weak = _haystack(entry, conns, purposes)
        score = _score(tokens, strong, weak)
        if score:
            if entry.get('is_aot'):
                score += 1          # tie-break toward our own drivers
            if 'virtual' in entry['module'].lower() and not wants_virtual:
                score = max(1, score - 3)   # a physical-device word should find hardware first
            hits.append((score, entry))
    hits.sort(key=lambda h: (-h[0], str(h[1].get('name'))))
    return [{'type': e['module'], 'name': str(e.get('name') or e['module']),
             'manufacturer': str(e.get('manufacturer') or ''),
             'interfaces': list(e.get('interfaces') or ()), 'score': s}
            for s, e in hits[:max(1, int(limit or SEARCH_LIMIT))]]


def dependency_status(module, sections=None):
    """{'ready': bool, 'missing': [package names], 'installing': bool}.

    `sections` is `utils_general.dependency_sections()`; pass it when checking
    several modules in a row (building it parses every module file)."""
    from aot.aot_flask.utils.utils_general import return_dependencies
    import importlib
    from aot.utils.dependency_install import install_in_progress
    importlib.invalidate_caches()           # a package installed after start must be seen
    unmet, _met, _msg = return_dependencies(module, sections=sections)
    missing = []
    for dep in unmet:
        name = str(dep[3] if len(dep) > 3 else dep[0])
        if name not in missing:
            missing.append(name)
    return {'ready': not missing, 'missing': missing,
            'installing': bool(missing) and install_in_progress()}


def unmet_dependencies(module):
    """Raw unmet list in the shape `install_dependencies` takes."""
    from aot.aot_flask.utils.utils_general import return_dependencies
    unmet, _met, _msg = return_dependencies(module)
    return unmet


def needs_install(module):
    """True when adding `module` would need a dependency install that is not
    already running. Errors close toward True (ask a human)."""
    try:
        status = dependency_status(module)
    except Exception:                                    # noqa: BLE001
        logger.exception('dependency check failed for %s — treating as needs install', module)
        return True
    return (not status['ready']) and not status['installing']


#: Bus -> device paths that show it is enabled on this host.
_BUS_PATHS = {
    'I2C': ('/dev/i2c-*',),
    'SPI': ('/dev/spidev*',),
    'UART': ('/dev/serial*', '/dev/ttyAMA*', '/dev/ttyS*', '/dev/ttyUSB*', '/dev/ttyACM*'),
    'FTDI': ('/dev/ttyUSB*',),
    '1WIRE': ('/sys/bus/w1/devices/*-*',),
    'GPIO': ('/dev/gpiochip*',),
}


def interface_check(interface):
    """Is the bus the device needs visible here?

    {'interface', 'ok': True|False|None, 'found': [paths]} — None for interfaces
    with nothing local to check (IP, MQTT, LoRaWAN, system)."""
    key = str(interface or '').upper()
    patterns = _BUS_PATHS.get(key)
    if not patterns:
        return {'interface': key or None, 'ok': None, 'found': []}
    found = []
    for pattern in patterns:
        found.extend(sorted(glob.glob(pattern)))
    return {'interface': key, 'ok': bool(found), 'found': found[:4]}


_install_lock = threading.Lock()


def start_install(module):
    """Start installing `module`'s unmet dependencies in a background thread.

    Returns {'started': bool, 'dependencies': [names], 'reason'?}. Same installer
    and progress flag as the admin dependency page."""
    from aot.config import DEPENDENCY_INIT_FILE
    from aot.utils.dependency_install import install_dependencies, install_in_progress
    with _install_lock:
        if install_in_progress():
            return {'started': False, 'reason': 'install_in_progress', 'dependencies': []}
        unmet = unmet_dependencies(module)
        names = []
        for dep in unmet:
            name = str(dep[3] if len(dep) > 3 else dep[0])
            if name not in names:
                names.append(name)
        if not unmet:
            return {'started': False, 'reason': 'nothing_to_install', 'dependencies': []}
        with open(DEPENDENCY_INIT_FILE, 'w') as f:
            f.write('1')
        logger.info('dependency install for %s: %s', module, ', '.join(names))
        threading.Thread(target=install_dependencies, args=(unmet,),
                         name='aot-dep-install', daemon=True).start()
        return {'started': True, 'dependencies': names}


def dependency_log_tail(lines=20):
    """Last lines of the dependency install log (for a failed install)."""
    from aot.config import DEPENDENCY_LOG_FILE
    try:
        with open(DEPENDENCY_LOG_FILE, errors='replace') as f:
            return [ln.rstrip() for ln in f.readlines()[-lines:] if ln.strip()]
    except (IOError, OSError):
        return []


def is_docker():
    return os.environ.get('DOCKER_CONTAINER', '').lower() in ('true', '1', 'yes')
