# coding=utf-8
#
#  Copyright (C) 2015-2022 Kyle T. Gabriel <mycodo@kylegabriel.com>
#
#  This file is part of Mycodo
#
#  Mycodo is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.
#
#  Mycodo is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
#  GNU General Public License for more details.
#
#  You should have received a copy of the GNU General Public License
#  along with Mycodo. If not, see <https://www.gnu.org/licenses/>.
#
#  Contact at kylegabriel.com
import logging

from flask_babel import lazy_gettext

from aot.utils.constraints_pass import constraints_pass_positive_value
from aot.utils.lazy_text import lazy_format

logger = logging.getLogger(__name__)


WIDGET_INFORMATION = {
    'widget_name_unique': 'widget_indicator',
    'widget_name': lazy_gettext('Indicator'),
    'widget_library': '',
    'no_class': True,

    'message': lazy_gettext('Displays a red or green circular image based on a measurement value. Useful for showing if an Output is on or off.'),

    'widget_width': 2,
    'widget_height': 7,

    'custom_options': [
        {
            'type': 'header',
            'name': lazy_gettext('Device Settings')
        },
        {
            'id': 'measurement',
            'type': 'select_measurement',
            'default_value': '',
            'options_select': [
                'Input',
                'Function',
                'Output_Channels_Measurements',
                'PID'
            ],
            'name': lazy_gettext('Measurement'),
            'phrase': lazy_gettext('Select a measurement to display')
        },
        {
            'id': 'measurement_max_age',
            'type': 'integer',
            'default_value': 120,
            'required': True,
            'constraints_pass': constraints_pass_positive_value,
            'name': lazy_format(lazy_gettext("{} ({})"), lazy_gettext('Max Age'), lazy_gettext('Seconds')),
            'phrase': lazy_gettext('The maximum age of the measurement to use')
        },
        {
            'id': 'refresh_seconds',
            'type': 'text',
            'class': 'aot-time-input',
            'default_value': 30.0,
            'constraints_pass': constraints_pass_positive_value,
            'name': lazy_format(lazy_gettext('{} ({})'), lazy_gettext("Refresh"), lazy_gettext("Seconds")),
            'phrase': lazy_gettext('The period of time between refreshing the widget')
        },
        {
            'type': 'header',
            'name': lazy_gettext('Display Settings')
        },
        {
            'id': 'decimal_places',
            'type': 'integer',
            'default_value': 2,
            'constraints_pass': constraints_pass_positive_value,
            'name': lazy_gettext('Decimal Places'),
            'phrase': lazy_gettext('The number of measurement decimal places')
        },
        {
            'id': 'option_invert',
            'type': 'bool',
            'default_value': False,
            'name': lazy_gettext('Invert Colors'),
            'phrase': lazy_gettext('Invert the indicator colors')
        }
    ],

    'widget_dashboard_head': """<!-- No head content -->""",

    'widget_dashboard_title_bar': """""",

    'widget_dashboard_body': """<div class="widget-indicator-body"><img id="value-{{each_widget.unique_id}}" src="data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7" alt=""></div>""",

    'widget_dashboard_js': """
  // Retrieve the latest/last measurement for indicator widget
  function getLastDataIndicator(widget_id,
                       unique_id,
                       measure_type,
                       measurement_id,
                       max_measure_age_sec,
                       decimal_places,
                       invert) {
    if (decimal_places === null) {
      decimal_places = 1;
    }

    // Get output state for indicator and output widgets
    if (measure_type === "output") {
      const url = '/outputstate_unique_id/' + unique_id + '/' + measurement_id;
      $.ajax(url, {
        success: function (data, responseText, jqXHR) {
          if (jqXHR.status !== 204) {
            if (data === 'fault' || data === 'pending') {
              // 장치가 응답하지 않거나(fault) 확인 대기 중(pending)이다. 'off' 가
              // 아니라는 이유로 켜짐 처리하면 꺼진 장치가 켜진 것으로 보인다.
              document.getElementById('value-' + widget_id).title = (data === 'fault') ? "{{_('Fault')}}" : "{{_('Pending')}}";
              document.getElementById('value-' + widget_id).src = '/static/img/button-yellow.png';
            } else if (data === null) {
              // 한 번도 응답한 적 없는 장치(join 전) — 켜짐도 꺼짐도 아니다.
              document.getElementById('value-' + widget_id).title = "{{_('Not connected')}}";
              document.getElementById('value-' + widget_id).src = '/static/img/button-yellow.png';
            } else {
              if (data !== 'off') {
                document.getElementById('value-' + widget_id).title = "{{_('On')}}";
              } else {
                document.getElementById('value-' + widget_id).title = "{{_('Off')}}";
              }
              if ((data !== 'off' && !invert) || (data === 'off' && invert)) {
                document.getElementById('value-' + widget_id).src = '/static/img/button-green.png';
              }
              else {
                document.getElementById('value-' + widget_id).src = '/static/img/button-red.png';
              }
            }
          } else {
            document.getElementById('value-' + widget_id).src = '/static/img/button-yellow.png';
          }
        },
        error: function (jqXHR, textStatus, errorThrown) {
          // 빈 문자열 src 는 브라우저가 '현재 페이지 URL'(대시보드 HTML)을
          // 다시 요청하게 만든다 — 위젯 수 × 폴링마다 1.3MB 페이지 재요청이
          // 발생해 워커 풀을 포화시킨다. 투명 1x1 데이터 URI 로 대체한다.
          document.getElementById('value-' + widget_id).src = 'data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7';
          document.getElementById('value-' + widget_id).innerHTML = '{{_("NO DATA")}}';
        }
      });
    }

    // Get last measurement
    else {
      const url = '/last/' + unique_id + '/' + measure_type + '/' + measurement_id + '/' + max_measure_age_sec.toString();
      $.ajax(url, {
        success: function(data, responseText, jqXHR) {
          if (jqXHR.status === 204) {
            document.getElementById('value-' + widget_id).innerHTML = '{{_("NO DATA")}}';
          }
          else {
            const formattedTime = epoch_to_timestamp(data[0] * 1000);
            const measurement = data[1];
            if ((measurement && !invert) || (!measurement && invert)) {
              document.getElementById('value-' + widget_id).src = '/static/img/button-green.png';
            } else {
              document.getElementById('value-' + widget_id).src = '/static/img/button-red.png';
            }
            document.getElementById('value-' + widget_id).title = "{{_('Value')}}: " + measurement.toFixed(decimal_places);
          }
        },
        error: function(jqXHR, textStatus, errorThrown) {
          document.getElementById('value-' + widget_id).title = 'NO DATA';
        }
      });
    }
  }

  // Repeat function for getLastDataIndicator()
  function repeatLastDataIndicator(widget_id,
                                   dev_id,
                                   measure_type,
                                   measurement_id,
                                   period_sec,
                                   max_measure_age_sec,
                                   decimal_places,
                                   invert) {
    setInterval(function () {
      getLastDataIndicator(widget_id,
                           dev_id,
                           measure_type,
                           measurement_id,
                           max_measure_age_sec,
                           decimal_places,
                           invert)
    }, period_sec * 1000);
  }
""",

    'widget_dashboard_js_ready': """<!-- No JS ready content -->""",

    'widget_dashboard_js_ready_end': """
  {%- set device_id = widget_options['measurement'].split(",")[0] -%}
  {%- set measurement_id = widget_options['measurement'].split(",")[1] -%}
  {%- set channel_id = widget_options['measurement'].split(",")[2] -%}
  
  {% for each_input in input if each_input.unique_id == device_id %}
  getLastDataIndicator('{{each_widget.unique_id}}', '{{each_input.unique_id}}', 'input', '{{measurement_id}}', {{widget_options['measurement_max_age']}}, {{widget_options['decimal_places']}}, {{widget_options['option_invert']|int}});
  repeatLastDataIndicator('{{each_widget.unique_id}}', '{{each_input.unique_id}}', 'input', '{{measurement_id}}', {{widget_options['refresh_seconds']}}, {{widget_options['measurement_max_age']}}, {{each_widget.decimal_places}}, {{widget_options['option_invert']|int}});
  {%- endfor -%}

  {% for each_output in output if each_output.unique_id == device_id %}
  getLastDataIndicator('{{each_widget.unique_id}}', '{{each_output.unique_id}}', 'output', '{{channel_id}}', {{widget_options['measurement_max_age']}}, {{widget_options['decimal_places']}}, {{widget_options['option_invert']|int}});
  repeatLastDataIndicator('{{each_widget.unique_id}}', '{{each_output.unique_id}}', 'output', '{{channel_id}}', {{widget_options['refresh_seconds']}}, {{widget_options['measurement_max_age']}}, {{each_widget.decimal_places}}, {{widget_options['option_invert']|int}});
  {%- endfor -%}

  {% for each_pid in pid if each_pid.unique_id == device_id %}
  getLastDataIndicator('{{each_widget.unique_id}}', '{{each_pid.unique_id}}', 'pid', '{{measurement_id}}', {{widget_options['measurement_max_age']}}, {{widget_options['decimal_places']}}, {{widget_options['option_invert']|int}});
  repeatLastDataIndicator('{{each_widget.unique_id}}', '{{each_pid.unique_id}}', 'pid', '{{measurement_id}}', {{widget_options['refresh_seconds']}}, {{widget_options['measurement_max_age']}}, {{each_widget.decimal_places}}, {{widget_options['option_invert']|int}});
  {%- endfor -%}
"""
}
