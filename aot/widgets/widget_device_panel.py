# coding=utf-8
# @manual Device#panel_widget
"""Dashboard widget "장치 화면" (device panel).

Draws one saved device panel (`aot/utils/device_panel/`) with the renderer in
`static/js/device-panel/`. Nothing here knows what a panel contains: the widget only keeps the
device uid, the panel uid and the display mode, and the renderer reads the spec and the live
state from the same routes the device page uses (`routes_device_panel.py`): conditional GET
(ETag) for the state, and the same action route (dry-run -> token -> execute for high danger;
draft panels dry-run only). The widget adds no way to run anything.
"""
import logging

from flask_babel import lazy_gettext

from aot.aot_flask.access import scope
from aot.databases.models import CustomController, DevicePanel

logger = logging.getLogger(__name__)

DISPLAY_MODES = ('auto', 'full', 'compact')


def _panel_choices():
    """[(device_uid, device_name, [(panel_uid, title, status), ...]), ...] the user may see."""
    rows = DevicePanel.query.order_by(DevicePanel.device_id, DevicePanel.panel_uid,
                                      DevicePanel.version.desc()).all()
    shown = {}
    for row in rows:
        key = (row.device_id, row.panel_uid)
        # Newest version of each panel; an active one wins over a newer draft.
        if key not in shown or (row.status == 'active' and shown[key].status != 'active'):
            shown[key] = row
    by_device = {}
    for (device_id, panel_uid), row in shown.items():
        by_device.setdefault(device_id, []).append(
            (panel_uid, (row.spec_json or {}).get('title') or panel_uid, row.status))
    out = []
    for device_id, panels in by_device.items():
        try:
            if not scope.can_operate_device(device_id):
                continue
        except Exception:
            continue
        device = CustomController.query.filter_by(unique_id=device_id).first()
        if device is None:
            continue
        out.append((device_id, device.name or device_id, sorted(panels, key=lambda p: p[1])))
    out.sort(key=lambda d: d[1])
    return out


def generate_page_variables(widget_unique_id, widget_options):
    try:
        return {'device_panel_choices': _panel_choices()}
    except Exception:
        logger.exception('device panel widget: listing panels failed')
        return {'device_panel_choices': []}


def execute_at_modification(mod_widget, request_form, custom_options_json_presave,
                            custom_options_json_postsave):
    """The device and the panel arrive as one "device_uid::panel_uid" value so the two cannot
    drift apart in the saved options."""
    choice = (request_form.get('device_panel') or '').strip()
    if '::' in choice:
        device_uid, panel_uid = choice.split('::', 1)
    else:
        device_uid, panel_uid = '', ''
    custom_options_json_postsave['device_uid'] = device_uid
    custom_options_json_postsave['panel_uid'] = panel_uid
    mode = (request_form.get('display_mode') or 'auto').strip()
    custom_options_json_postsave['display_mode'] = mode if mode in DISPLAY_MODES else 'auto'
    show_title = request_form.get('show_title') == 'y'
    custom_options_json_postsave['show_title'] = show_title
    return True, False, mod_widget, custom_options_json_postsave


WIDGET_INFORMATION = {
    'widget_name_unique': 'widget_device_panel',
    'widget_name': lazy_gettext('Device Screen'),
    'widget_library': '',
    'no_class': True,

    'message': lazy_gettext('Shows a device screen saved on the Devices page: live values and the '
                            'actions of that screen. Choose the device and the screen in the '
                            'options. A small widget shows only the parts of the screen marked '
                            'for small displays.'),

    'dependencies_module': [],

    'widget_width': 4,
    'widget_height': 8,

    'generate_page_variables': generate_page_variables,
    'execute_at_modification': execute_at_modification,

    'custom_options': [],

    'widget_dashboard_configure_options': """
<div class="aot-modal-section-title">{{_('Device Screen')}}</div>
<div class="aot-modal-container">
  <div class="aot-modal-option-row">
    <label class="aot-modal-option-label" title="{{_('The device and its saved screen to show')}}">{{_('Device screen')}}<span class="fas fa-info-circle aot-option-tip" aria-hidden="true"></span></label>
    <div class="aot-modal-option-control">
      {% set dp_choices = widget_variables.get('device_panel_choices', []) %}
      {% if dp_choices %}
      <select class="form-control aot-modern-select selectpicker" id="device_panel" name="device_panel" title="{{_('Select')}}" data-size="auto" data-style="btn-white" data-container="body">
        {% for dev_uid, dev_name, panels in dp_choices %}
        <optgroup label="{{ dev_name }}">
          {% for p_uid, p_title, p_status in panels %}
          <option value="{{ dev_uid }}::{{ p_uid }}"{% if widget_options.get('device_uid') == dev_uid and widget_options.get('panel_uid') == p_uid %} selected{% endif %}>{{ p_title }}{% if p_status != 'active' %} ({{_('draft')}}){% endif %}</option>
          {% endfor %}
        </optgroup>
        {% endfor %}
      </select>
      {% else %}
      <div class="text-muted small">{{_('No device screen has been saved yet. Create one on the Devices page.')}}</div>
      {% endif %}
    </div>
  </div>
  <div class="aot-modal-option-row">
    <label class="aot-modal-option-label" title="{{_('Auto switches to the small display when the widget is narrow')}}">{{_('Display')}}<span class="fas fa-info-circle aot-option-tip" aria-hidden="true"></span></label>
    <div class="aot-modal-option-control">
      <select class="form-control aot-modern-select" id="display_mode" name="display_mode">
        <option value="auto"{% if widget_options.get('display_mode', 'auto') == 'auto' %} selected{% endif %}>{{_('Auto')}}</option>
        <option value="full"{% if widget_options.get('display_mode', 'auto') == 'full' %} selected{% endif %}>{{_('Show all')}}</option>
        <option value="compact"{% if widget_options.get('display_mode', 'auto') == 'compact' %} selected{% endif %}>{{_('Small')}}</option>
      </select>
    </div>
  </div>
  <div class="aot-modal-option-row">
    <label class="aot-modal-option-label" title="{{_('Show the screen title above the values')}}">{{_('Show Title')}}<span class="fas fa-info-circle aot-option-tip" aria-hidden="true"></span></label>
    <div class="aot-modal-option-control">
      <label class="btn-toggle mb-0">
        <input id="show_title" name="show_title" type="checkbox" value="y" class="btn-toggle-input"{% if widget_options.get('show_title', True) %} checked{% endif %}>
        <div class="btn-toggle-slider"><div class="btn-toggle-thumb"></div></div>
      </label>
    </div>
  </div>
</div>
""",

    'widget_dashboard_head': """
<link rel="stylesheet" href="{{ url_for('static', filename='css/pages/device-panel.css') }}" />
<script src="{{ asset('widget-device-panel') }}"></script>
""",

    'widget_dashboard_title_bar': """""",

    'widget_dashboard_body': """
<div class="dp-widget-host" id="device-panel-widget-{{each_widget.unique_id}}">
  <div class="dp-empty">{{_('Loading...')}}</div>
</div>
""",

    'widget_dashboard_js': """<!-- No JS content -->""",

    'widget_dashboard_js_ready': """<!-- No JS ready content -->""",

    'widget_dashboard_js_ready_end': """
(function () {
  var View = window.AoTDevicePanelView;
  var host = document.getElementById('device-panel-widget-{{each_widget.unique_id}}');
  if (!View || !host) return;
  View.setText({{ {
    'failed': _('The request failed. Try again.'),
    'seconds': _('s ago'),
    'minutes': _('min ago'),
    'no_value': _('No value'),
    'no_signal': _('No signal'),
    'receiving': _('Receiving'),
    'yes': _('Yes'),
    'no': _('No'),
    'draft_band': _('This screen is a draft. Actions only show what they would do; approve it to run them.'),
    'draft_dry_run': _('Draft: the action only shows what it would do.'),
    'capability_changed': _('The device changed since this screen was approved. Check this screen.'),
    'source_unreadable': _('The device could not be read. Showing what is stored.'),
    'missing_values': _('Some values on this screen are no longer offered by the device.'),
    'pick_path': _('Choose a saved path'),
    'stale': _('outdated'),
    'duration': _('Seconds (empty: until turned off)'),
    'duty': _('Duty (percent)'),
    'cancel': _('Cancel'),
    'run': _('Run'),
    'done': _('Done.'),
    'not_available': _('Not available now.'),
    'panel_missing': _('This screen is not available. Choose another one in the widget options.'),
    'not_chosen': _('Choose a device screen in the widget options.')
  } | tojson }});
  var deviceUid = {{ widget_options.get('device_uid', '') | tojson }};
  var panelUid = {{ widget_options.get('panel_uid', '') | tojson }};
  var wanted = {{ widget_options.get('display_mode', 'auto') | tojson }};
  if (!deviceUid || !panelUid) {
    host.textContent = '';
    var msg = View.el('div', 'dp-empty', View.T.not_chosen);
    host.appendChild(msg);
    return;
  }
  var NARROW_PX = 420;
  var panel = new View.Panel(host, deviceUid, {mode: wanted === 'compact' ? 'compact' : 'full',
    showTitle: {{ widget_options.get('show_title', True) | tojson }}});
  function apply() {
    var narrow = host.clientWidth > 0 && host.clientWidth < NARROW_PX;
    var grid = host.querySelector('.dp-grid');
    if (grid) grid.classList.toggle('dp-narrow', narrow || wanted === 'compact');
    if (wanted === 'auto') panel.setMode(narrow ? 'compact' : 'full');
    grid = host.querySelector('.dp-grid');
    if (grid) grid.classList.toggle('dp-narrow', narrow || wanted === 'compact');
  }
  panel.onRender = apply;
  panel.showShown(panelUid).then(apply);
  if (window.ResizeObserver) new ResizeObserver(apply).observe(host);
}());
"""
}
