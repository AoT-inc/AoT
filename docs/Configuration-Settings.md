Page\: `Manage -> System Management`

The System Management pages are reached from the top-right Manage menu by selecting "System Management". It is the area where you can set up a variety of system-wide settings.

## General Settings { #general-settings }

Page\: `Manage -> System Management -> General Settings`

<table>
<thead>
<tr class="header">
<th>Setting</th>
<th>Description</th>
</tr>
</thead>
<tbody>
<tr>
<td>Language</td>
<td>Sets the language displayed in the web user interface. &quot;Browser Default&quot; follows the browser's language.</td>
</tr>
<tr>
<td>Landing Page</td>
<td>The page opened right after login: Dashboard, Real-time Measurement, or System Information.</td>
</tr>
<tr>
<td>Index Page</td>
<td>The page opened when you click the brand (logo) link in the navigation bar. &quot;Same as Landing Page&quot; reuses the Landing Page choice.</td>
</tr>
<tr>
<td>System Timezone</td>
<td>The system-wide default timezone, as an IANA name such as <code>Asia/Seoul</code>. It is used for daemon log times and as the last fallback for devices that have no location. Times that people read and write use each person's own timezone from their Account settings.</td>
</tr>
<tr>
<td>Pyro Timeout</td>
<td>Timeout in seconds for the connection between the web application and the daemon. Restart the backend to apply a change.</td>
</tr>
<tr>
<td>Enable Daemon Debug Logging</td>
<td>Writes detailed debug messages to the daemon log for diagnosis. It makes the log much larger, so turn it off when you are done. Restart the backend to apply a change.</td>
</tr>
<tr>
<td>Force HTTPS</td>
<td>Requires the web browser to use SSL/HTTPS. <a href="http://">http://</a> requests are redirected to <a href="https://">https://</a>. <strong>On Docker this setting is forced off</strong> (a direct <code>http://</code> connection would otherwise stop working), unless the environment variable <code>AOT_BEHIND_TLS=1</code> is set for a container that is only reached through an HTTPS reverse proxy. See the &quot;Cookies behind a reverse proxy (Docker)&quot; section of the Security page.</td>
</tr>
<tr>
<td>Hide Success Messages</td>
<td>Hides all success alert boxes shown at the top of the page.</td>
</tr>
<tr>
<td>Hide Info Messages</td>
<td>Hides all info alert boxes shown at the top of the page.</td>
</tr>
<tr>
<td>Hide Warning Messages</td>
<td>Hides all warning alert boxes shown at the top of the page.</td>
</tr>
<tr>
<td>Hide Tooltips</td>
<td>Hides the tooltips that appear when you hover over form fields.</td>
</tr>
<tr>
<td>Opt out of Statistics Collection</td>
<td>Disables the sending of anonymous usage statistics (basic tier). Basic statistics contain the AoT version, country and time zone, and counts of the kinds of items configured; they contain no names or measured values. Unless <em>Send Approximate Site Areas</em> is off, they also contain the approximate area (a cell of about 5 km) of each site that has inputs or outputs, never exact coordinates. This feature helps with development, so please keep it enabled if possible. Turning it on also turns off detailed statistics. <em>View Collected Statistics</em> shows exactly what will be sent next.</td>
</tr>
<tr>
<td>Send Detailed Statistics</td>
<td>Off by default. When on, the detailed tier is added to the daily statistics: the types of devices in use, which screens are opened, AI tool call counts and error kinds. Names, measured values and message text are never sent. It has no effect while statistics collection is opted out.</td>
</tr>
<tr>
<td>Send Approximate Site Areas</td>
<td>On by default, separate from the detailed tier. Sends, for each site that has at least one input or output, the approximate area of the site: a map cell of about 5 km, chosen on this server. Exact coordinates, site names and addresses are never sent. Turn it off to send no area. It has no effect while statistics collection is opted out. <em>View Collected Statistics</em> lists the cells that would be sent.</td>
</tr>
</tbody>
</table>

### AI Service { #general-ai }

<table>
<thead>
<tr class="header">
<th>Setting</th>
<th>Description</th>
</tr>
</thead>
<tbody>
<tr>
<td>Enable AI Service</td>
<td>Turns the AI service on or off. When it is off the AI menu is hidden and AI features are unavailable, but every AI setting is kept. Turning it on only makes AI available; autonomous operation is started separately on the AI page once at least one AI model is registered. This is an experimental feature.</td>
</tr>
<tr>
<td>Translate User-Defined Names</td>
<td>Names you typed yourself (device, zone, crop names) stay in the language you wrote them in. Turn this on to also show them in the interface language. The stored names are never changed. Translations you enter under Name Translations are shown even without an AI engine.</td>
</tr>
<tr>
<td>Enable External MCP Server</td>
<td>Allows or refuses requests from external MCP clients (for example Claude Desktop) to the MCP server that is already running. It takes effect immediately. The address and port it listens on are not set here: on Docker edit the <code>ports:</code> entry of the <code>aot_mcp</code> service and run <code>docker compose up -d</code> again; on a native install edit and restart the <code>aotmcp</code> systemd service.</td>
</tr>
<tr>
<td>Use Matter (Experimental)</td>
<td>Off by default. Turning it on adds <a href="../Matter/">Matter</a> to the Settings menu, where devices already set up in other smart-home apps are added to AoT. A native install is sent to the package page first if the packages Matter needs are missing. The Matter server itself runs on the host and is started separately. Matter cannot be turned off while Matter devices exist.</td>
</tr>
</tbody>
</table>

There is no site-name field on this page. The name shown in the navigation bar and the browser tab is set under `Manage -> System Management -> Custom UI` (Brand Text); see [Custom UI](#custom-ui) below for branding and colors.

## Custom UI { #custom-ui }

Page\: `Manage -> System Management -> Custom UI`

This page customizes the branding and color palette of the web interface — useful for putting your own name and logo on AoT, or simply changing its color scheme. A live preview at the top of the page shows every color as you change it; nothing is applied elsewhere until you click Save.

<table>
<thead>
<tr class="header">
<th>Setting</th>
<th>Description</th>
</tr>
</thead>
<tbody>
<tr>
<td>Brand Display</td>
<td>What appears in the navigation bar\: the default AoT branding, the hostname, custom text, or an uploaded image.</td>
</tr>
<tr>
<td>Title Display</td>
<td>What appears in the browser tab title\: the hostname or custom brand text.</td>
</tr>
<tr>
<td>Brand Text</td>
<td>Custom text used in place of the hostname when Brand Display or Title Display is set to use it.</td>
</tr>
<tr>
<td>Brand Image</td>
<td>An uploaded logo (JPG, PNG, GIF, SVG, or WebP) used when Brand Display is set to Brand Image.</td>
</tr>
<tr>
<td>Brand Image Height</td>
<td>Height of the uploaded brand image, in pixels.</td>
</tr>
<tr>
<td>Favicon Display</td>
<td>Use the default AoT favicon or an uploaded custom icon.</td>
</tr>
<tr>
<td>Favicon Image</td>
<td>An uploaded icon used when Favicon Display is set to use it.</td>
</tr>
</tbody>
</table>

Below Branding, colors are organized into groups\: Brand Colors is always visible, and the rest appear as tabs. Every color has its own hex input and color picker, and clicking an element in the live preview jumps to the color that controls it.

<table>
<thead>
<tr class="header"><th>Color Group</th><th>What it controls</th></tr>
</thead>
<tbody>
<tr>
<td>Brand Colors</td>
<td>Primary, secondary, and accent tones used for accent icons, drag handles, and AI chat elements.</td>
</tr>
<tr>
<td>Text Colors</td>
<td>Primary and secondary text, plus the tertiary color used for text on filled buttons and badges.</td>
</tr>
<tr>
<td>Background Colors</td>
<td>Card and page background colors.</td>
</tr>
<tr>
<td>State Colors</td>
<td>Device on/off/pending/warning row backgrounds, and the four semantic colors — Success, Warning, Danger, Info — used app-wide for measurement status, alerts, and confirmations, each with a soft tint background/text/border variant.</td>
</tr>
<tr>
<td>Button Colors</td>
<td>Primary and secondary button backgrounds, and the On/Off/Pause/Hold action button colors.</td>
</tr>
<tr>
<td>Badge Colors</td>
<td>The AI (LLM) badge, MCP tool badge, and Upgrade-available badge.</td>
</tr>
<tr>
<td>Measurement Band Colors</td>
<td>The 5 threshold bands (very low to very high) used by gauge widgets and sensor value labels.</td>
</tr>
<tr>
<td>Chart Series Colors</td>
<td>The default 6 line colors assigned to graph, PID, and calendar widget series.</td>
</tr>
</tbody>
</table>

Theme Preset switches between built-in palettes (AoT Default, Ocean Blue, Warm Sunset, Minimal Gray, Night Mode) or a palette you saved yourself with Save Preset. Reset to Defaults restores AoT's built-in colors.

<table>
<thead>
<tr class="header"><th>Setting</th><th>Description</th></tr>
</thead>
<tbody>
<tr>
<td>Custom CSS</td>
<td>Additional CSS applied to every page, for changes beyond what the color settings above allow.</td>
</tr>
<tr>
<td>Custom Layout</td>
<td>Custom HTML injected into the page layout.</td>
</tr>
</tbody>
</table>

## Time Series Database Settings

Page\: `Manage -> System Management -> General Settings`

Measurements are stored in a time series database. The options currently available in AoT are InfluxDB 1.x and InfluxDB 2.x. InfluxDB 1.x works on both 32-bit and 64-bit operating systems, but 2.x only works on 64-bit operating systems. Therefore, if you are using a 32-bit operating system, you must use InfluxDB 1.x. During AoT installation, you can choose InfluxDB 1.x, 2.x, or no installation. If InfluxDB is not installed, you must specify a separate installation address and credentials so that AoT can store and retrieve measurements.

If installing with Docker, after installation you must change the host name to "aot_influxdb" in order to connect to the InfluxDB Docker container.

<table>
<thead>
<tr class="header">
<th>Setting</th>
<th>Description</th>
</tr>
</thead>
<tbody>
<tr>
<td>Database</td>
<td>Select the influxdb version to use.</td>
</tr>
<tr>
<td>Retention Policy</td>
<td>Select the retention policy. The default is "autogen" for v1.x and "infinite" for v2.x.</td>
</tr>
<tr>
<td>Host Name</td>
<td>The host name used to connect to the time series server. The default is "localhost".</td>
</tr>
<tr>
<td>Port</td>
<td>The port of the time series database. The default is 8086.</td>
</tr>
<tr>
<td>Database Name</td>
<td>The name of the database (v1.x) or bucket (v2.x) that AoT stores to and retrieves from. The default is "aot_db".</td>
</tr>
<tr>
<td>User Name</td>
<td>The user name for accessing the database (if authentication is required). The default is "aot".</td>
</tr>
<tr>
<td>Password</td>
<td>The password for accessing the database (if authentication is required).</td>
</tr>
</tbody>
</table>

## Dashboard Settings

Page\: `Manage -> System Management -> General Settings`

<table>
<thead>
<tr class="header">
<th>Setting</th>
<th>Description</th>
</tr>
</thead>
<tbody>
<tr>
<td>Grid Cell Height (px)</td>
<td>Sets the height of each widget cell in pixels.</td>
</tr>
</tbody>
</table>

## Upgrade Settings

Page\: `Manage -> System Management -> General Settings`

<table>
<thead>
<tr class="header">
<th>Setting</th>
<th>Description</th>
</tr>
</thead>
<tbody>
<tr>
<td>Internet Test IP Address</td>
<td>The IP address used to test whether an internet connection is active before an upgrade. <strong>Native install only</strong>: the Docker Upgrade page does not run this check.</td>
</tr>
<tr>
<td>Internet Test Port</td>
<td>The port used to test whether an internet connection is active. Native install only.</td>
</tr>
<tr>
<td>Internet Test Timeout</td>
<td>The timeout duration used when testing the internet connection. Native install only.</td>
</tr>
<tr>
<td>Check for Updates</td>
<td>Automatically checks for updates every 2 days and displays a notification through the web interface. If a new update is available, the Upgrade item in the Manage menu is highlighted.</td>
</tr>
</tbody>
</table>

## Energy Usage Settings

Page\: `Manage -> System Management -> General Settings`

To calculate accurate energy usage statistics, you need to know a few characteristics of your electrical system. These variables should describe the characteristics of the electrical system that operates electrical devices through relays.

!!! note
    If you are not using a current sensor, you must set the accurate current usage for each output in order to accurately calculate energy usage (see [Output Settings](Outputs.md)).

<table>
<thead>
<tr class="header">
<th>Setting</th>
<th>Description</th>
</tr>
</thead>
<tbody>
<tr>
<td>Max Amps (A)</td>
<td>Sets the maximum current allowed at one time. If turning an output on would cause the total of the active devices to exceed this value, the output cannot be turned on, to prevent damage.</td>
</tr>
<tr>
<td>Voltage (V)</td>
<td>The AC voltage that is switched through the output. Typically 120 or 240.</td>
</tr>
<tr>
<td>Cost per kWh</td>
<td>Enter the electricity cost per kWh.</td>
</tr>
<tr>
<td>Currency Unit</td>
<td>The currency unit used for the electricity cost.</td>
</tr>
<tr>
<td>Day of Month for Meter Reading</td>
<td>The day (1–30) on which the electricity meter is checked. This should match the electricity billing date.</td>
</tr>
<tr>
<td>Generate Usage/Cost Report</td>
<td>Defines when the energy usage report is generated. Currently only output time-based calculation is supported.</td>
</tr>
<tr>
<td>Report Generation Frequency</td>
<td>Sets the frequency at which the usage/cost report is automatically generated.</td>
</tr>
<tr>
<td>Report Generation Day of Week/Month</td>
<td>Sets the day of the week (Daily: 1–7, Monday=1) or the day of the month (1–28) on which the report is generated.</td>
</tr>
<tr>
<td>Report Generation Hour</td>
<td>Sets the hour at which the report is generated, from 0 to 23.</td>
</tr>
</tbody>
</table>

## Controller Sampling Period Settings { #controller-settings }
 
Page\: `Manage -> System Management -> General Settings`
 
Each controller for Inputs, Outputs, and Functions operates periodically. The fastest speed at which each controller can respond is determined by that controller's sampling period. The controller pauses its loop for the duration of the period. For example, if the Output controller's sampling period is set to 1 second, an output on/off command will react within at most 1 second.
 
<table>
<thead>
<tr class="header">
<th>Setting</th>
<th>Description</th>
</tr>
</thead>
<tbody>
<tr>
<td>Max Amps</td>
<td>Sets the maximum current (A) allowed at one time. If a command to turn an output on would, combined with the devices currently on, exceed this value, the output will not turn on, to prevent damage.</td>
</tr>
<tr>
<td>Voltage</td>
<td>The AC voltage that is switched through the output. Typically 120 or 240.</td>
</tr>
<tr>
<td>Cost per kWh</td>
<td>Enter the electricity cost per kWh.</td>
</tr>
<tr>
<td>Currency Unit</td>
<td>The currency unit used when paying the electricity cost.</td>
</tr>
<tr>
<td>Day of Month for Meter Reading</td>
<td>The day (1–30) on which the electricity meter is checked. This should match the electricity billing date.</td>
</tr>
<tr>
<td>Generate Usage/Cost Report</td>
<td>Defines when the energy usage report is generated. Currently only output time-based calculation is supported.</td>
</tr>
</tbody>
</table>

## Input Settings { #input-settings }

Page\: `Manage -> System Management -> Custom Inputs`

Input modules can be imported into AoT for use. These modules must follow a specific format. For details, see [Custom Inputs](Inputs.md#custom-inputs).

<table>
<thead>
<tr class="header">
<th>Setting</th>
<th>Description</th>
</tr>
</thead>
<tbody>
<tr>
<td>Import Input Module</td>
<td>Select the input module file, then click this button to start the import.</td>
</tr>
</tbody>
</table>

## Output Settings { #output-settings }

Page\: `Manage -> System Management -> Custom Outputs`

Output modules can be imported into AoT for use. These modules must follow a specific format. For details, see [Custom Outputs](Outputs.md#custom-outputs).

<table>
<thead>
<tr class="header">
<th>Setting</th>
<th>Description</th>
</tr>
</thead>
<tbody>
<tr>
<td>Import Output Module</td>
<td>Select the output module file, then click this button to start the import.</td>
</tr>
</tbody>
</table>

## Function Settings

Page\: `Manage -> System Management -> Custom Functions`

Function modules can be imported into AoT for use. These modules must follow a specific format. For details, see [Custom Functions](Functions.md#custom-functions).

<table>
<thead>
<tr class="header">
<th>Setting</th>
<th>Description</th>
</tr>
</thead>
<tbody>
<tr>
<td>Import Function Module</td>
<td>Select the function module file, then click this button to start the import.</td>
</tr>
</tbody>
</table>

## Action Settings { #action-settings }

Page\: `Manage -> System Management -> Custom Actions`

Action modules can be imported into AoT for use. These modules must follow a specific format. For details, see [Custom Actions](Actions.md#custom-actions).

<table>
<thead>
<tr class="header">
<th>Setting</th>
<th>Description</th>
</tr>
</thead>
<tbody>
<tr>
<td>Import Action Module</td>
<td>Select the action module file, then click this button to start the import.</td>
</tr>
</tbody>
</table>

## Widget Settings { #widget-settings }

Page\: `Manage -> System Management -> Custom Widgets`

Widget modules can be imported into AoT for use. These modules must follow a specific format. For details, see [Custom Widgets](Data-Viewing.md#custom-widgets).

<table>
<thead>
<tr class="header">
<th>Setting</th>
<th>Description</th>
</tr>
</thead>
<tbody>
<tr>
<td>Import Widget Module</td>
<td>Select the widget module file, then click this button to start the import.</td>
</tr>
</tbody>
</table>

## Measurement Settings { #measurement-settings }

Page\: `Manage -> System Management -> Measurements`

You can create new measurements, units, and conversions to extend functionality beyond AoT's built-in types and formulas. Before creating a measurement, you must first create the unit, because you need to select a unit when creating a measurement. You can also assign additional units to a measurement that already exists. For example: `altitude` already exists, but if you want to add the `fathom` unit, first create the `fathom` unit, then create the `altitude` measurement with `fathom` selected.

<table>
<thead>
<tr class="header">
<th>Setting</th>
<th>Description</th>
</tr>
</thead>
<tbody>
<tr>
<td>Measurement ID</td>
<td>The ID of the measurement to use in the measurements_dict of the input module (e.g. &quot;length&quot;, &quot;width&quot;, &quot;speed&quot;)</td>
</tr>
<tr>
<td>Measurement Name</td>
<td>The common name of the measurement (e.g. &quot;Length&quot;, &quot;Weight&quot;, &quot;Speed&quot;)</td>
</tr>
<tr>
<td>Measurement Units</td>
<td>Select all units associated with the measurement.</td>
</tr>
<tr>
<td>Unit ID</td>
<td>The ID of the unit to use in the measurements_dict of the input module (e.g. &quot;K&quot;, &quot;g&quot;, &quot;m&quot;)</td>
</tr>
<tr>
<td>Unit Name</td>
<td>The common name of the unit (e.g. &quot;Kilogram&quot;, &quot;Meter&quot;)</td>
</tr>
<tr>
<td>Unit Abbreviation</td>
<td>The abbreviation of the unit (e.g. &quot;kg&quot;, &quot;m&quot;)</td>
</tr>
<tr>
<td>Convert From Unit</td>
<td>The unit that the conversion is based on</td>
</tr>
<tr>
<td>Convert To Unit</td>
<td>The unit to convert to</td>
</tr>
<tr>
<td>Conversion Equation</td>
<td>The equation used to convert one unit to another. It must contain a lowercase &quot;x&quot; (e.g. &quot;x/1000+20&quot;, &quot;250*(x/3)&quot;), and the actual measurement value replaces that x.</td>
</tr>
</tbody>
</table>

## User Settings { #users }

Page\: `Manage -> System Management -> Users`

At least one Admin user is required for AoT's login system to be enabled. If no Admin user exists, the web server redirects to the Admin creation form. This is the first page shown when AoT is started for the first time. After the Admin user has been created, additional users can be created on the User Settings page.

<table>
<thead>
<tr class="header">
<th>Setting</th>
<th>Description</th>
</tr>
</thead>
<tbody>
<tr>
<td>User Name</td>
<td>Choose a user name between 3 and 64 characters, using only letters and numbers. It is case-insensitive and converted to all lowercase.</td>
</tr>
<tr>
<td>Email</td>
<td>The email address to associate with the account.</td>
</tr>
<tr>
<td>Password/Repeat</td>
<td>Choose a password of at least 8 characters. Commonly used passwords are rejected even if they meet this length. See [Security](Security.md#password-requirements).</td>
</tr>
<tr>
<td>Keypad Code</td>
<td>A numeric code of 4 or more digits used to log in with a keypad (optional).</td>
</tr>
<tr>
<td>Role</td>
<td>The role used to set the user's permissions. See the descriptions of the 4 default roles below.</td>
</tr>
<tr>
<td>Theme</td>
<td>The theme applied to the web user interface. Includes colors, design elements, and so on.</td>
</tr>
</tbody>
</table>

### Roles { #roles }

Roles define the permissions of each user. Five default roles are provided (Admin, Editor, Monitor, Guest, and Kiosk, a display-only role that can view the camera and statistics) that determine whether a user can view or edit specific areas of AoT. In addition to the default roles, you can create custom roles.

<table>
<thead>
<tr class="header">
<th>Role</th>
<th>Admin</th>
<th>Editor</th>
<th>Monitor</th>
<th>Guest</th>
<th>Kiosk</th>
</tr>
</thead>
<tbody>
<tr>
<td>Edit Users</td>
<td>X</td>
<td></td>
<td></td>
<td></td>
<td></td>
</tr>
<tr>
<td>Edit Controllers</td>
<td>X</td>
<td>X</td>
<td></td>
<td></td>
<td></td>
</tr>
<tr>
<td>Edit Settings</td>
<td>X</td>
<td>X</td>
<td></td>
<td></td>
<td></td>
</tr>
<tr>
<td>View Settings</td>
<td>X</td>
<td>X</td>
<td>X</td>
<td></td>
<td></td>
</tr>
<tr>
<td>View Camera</td>
<td>X</td>
<td>X</td>
<td>X</td>
<td></td>
<td>X</td>
</tr>
<tr>
<td>View Stats</td>
<td>X</td>
<td>X</td>
<td>X</td>
<td></td>
<td>X</td>
</tr>
<tr>
<td>View Logs</td>
<td>X</td>
<td>X</td>
<td>X</td>
<td></td>
<td></td>
</tr>
</tbody>
</table>

The `Edit Controllers` permission protects editing of Conditionals, Graphs, LCDs, Methods, PIDs, Outputs, and Inputs. It also protects work tasks for people (weeding, inspection and the like): creating, editing or cancelling one needs this permission wherever it happens — the Scheduler, a note passage, the AI assistant or MCP, or a Google Calendar import. Roles without it can see work tasks but not change them, even if they can edit settings.

The `View Stats` permission protects viewing of the Usage Statistics, System Information, and Energy Usage pages.

### Groups { #groups }

Page\: `Manage -> System Management -> Users -> Groups`

Roles and Groups answer two different questions. A Role decides **what** a user is allowed to do (edit settings, edit controllers, view stats, and so on — see [Roles](#roles) above). A Group decides **which** dashboards, maps, facilities, and tabs (and the inputs, outputs, functions, and controllers placed on those tabs) a user is allowed to operate. The two combine: to perform an action on something, a user needs both the Role permission for that action, and membership in a Group the target has been granted to.

By default, no resource belongs to any group, so behavior is unchanged from before Groups existed\: anyone whose Role allows an action can perform it on anything. This only changes once you grant a Group to a specific resource. From that point on, only members of the granted Group(s) — plus any user whose Role has "Access all groups" enabled — can operate that one resource. Everyone else immediately loses the ability to operate it, so check who currently uses a resource before granting a Group to it.

Groups restrict **operating** a resource only\: turning a device on or off, changing its settings, deleting it, or opening its dashboard/map/facility/tab page. They do not restrict **viewing**. Sensor readings, history, and exported data remain visible to every logged-in user whether or not they belong to the relevant group.

The same limit applies when you ask the AI assistant or an external MCP client to change something\: a change that touches another group's resource is refused, whether that resource is named, given by id, reached through a schedule or sequence step, or only mentioned in the text of a note or request. A scheduled job is checked again each time it runs, against the person responsible for it.

This page (the Groups tab under Users) is only for creating groups and choosing their members. Resources are not granted to a group here.

<table>
<thead>
<tr class="header">
<th>Setting</th>
<th>Description</th>
</tr>
</thead>
<tbody>
<tr>
<td>Group Name</td>
<td>A name for the group.</td>
</tr>
<tr>
<td>Description</td>
<td>What the group is for. Without it, nobody can tell later whether the group is still needed.</td>
</tr>
<tr>
<td>Members</td>
<td>The users who belong to this group.</td>
</tr>
</tbody>
</table>

A Group is granted to a resource from that resource's own settings, not from this page. Each of the following carries a "Groups that can operate this ___" section in its own settings dialog:

<table>
<thead>
<tr class="header">
<th>Resource</th>
<th>Where the group is assigned</th>
</tr>
</thead>
<tbody>
<tr>
<td>Tab</td>
<td>The tab's own settings. This also covers every Input, Output, Function, Conditional, Trigger, PID, and Custom Controller placed on that tab — a device does not carry its own group assignment, it always follows the tab it is on. If a device seems to be missing or locked for a user, check the groups granted to its tab.</td>
</tr>
<tr>
<td>Dashboard</td>
<td>The dashboard's own settings.</td>
</tr>
<tr>
<td>Map</td>
<td>The map's own settings.</td>
</tr>
<tr>
<td>Facility</td>
<td>The facility's own settings.</td>
</tr>
</tbody>
</table>

Notes and scheduled tasks can also be attached to a zone, a site outline, a facility's own boundary, or a section inside a facility drawn on a map — not only to a tab, dashboard, map, or facility. Those shapes are not granted to a group directly; there is no "Groups that can operate this ___" section for them. Instead, a note or task attached to one follows the Facility that contains it, if it is inside one; otherwise it follows the Map it is drawn on. So restricting a Facility also restricts writing notes and tasks anywhere inside its outline, and restricting a Map restricts everything drawn on it that is not inside a Facility. This applies the same way on the notes and schedule screens as it does through the AI assistant or an MCP client.

A Facility does not inherit its Map's groups. If you restrict only the Map, notes and tasks inside its Facilities are not restricted — restrict each Facility as well.

A user can belong to more than one group. When a user's groups disagree about a resource, the widest access applies — belonging to any one group the resource is granted to is enough.

On the [Roles](#roles) screen, a Role can be marked "Access all groups". Users with such a Role bypass every group restriction and can operate every resource regardless of what has been granted — intended for the small number of people who manage the whole system rather than one area of it. The built-in Admin role has this enabled by default.

## Raspberry Pi Settings { #pi-settings }

Page\: `Manage -> System Management -> Raspberry Pi`

The Raspberry Pi settings configure part of the Linux system on which AoT runs.

This page works only on a Raspberry Pi installation with `raspi-config`. In Docker (or on any system without `raspi-config`) it shows a notice instead of the settings.

pigpiod is required to use PWM outputs and PWM, RPM, DHT22, DHT11, and HTU21D inputs.

<table>
<thead>
<tr class="header">
<th>Setting</th>
<th>Description</th>
</tr>
</thead>
<tbody>
<tr>
<td>Enable/Disable Features</td>
<td>System interfaces (I2C, 1-Wire, Serial Hardware, Serial Login Shell, SPI, SSH) that can be enabled and disabled from the web UI via the <code>raspi-config</code> command. Each row shows the current state read from <code>raspi-config</code> and offers the opposite action. Serial Hardware should be enabled and Serial Login Shell disabled to use serial devices. Changes apply after <code>Manage -> Restart System</code>. On Bookworm, the boot configuration file is <code>/boot/firmware/config.txt</code>.</td>
</tr>
<tr>
<td>pigpiod Sampling Rate</td>
<td>The sampling rate at which the pigpiod service operates. A lower number allows a faster PWM frequency, but can significantly increase the processor load on a Pi Zero. pigpiod can also be completely disabled if it is not needed (see the note above).</td>
</tr>
</tbody>
</table>

## Alert Settings { #alert-settings }

Page\: `Manage -> System Management -> Alerts`

The Alert settings hold the SMTP account AoT uses to send email. Nothing is emailed until a [Conditional function](Functions.md#conditional) with a Send Email [action](Actions.md) (or one of the other email paths described in [Alerts](Alerts.md)) runs, so configuring this page alone sends no alerts.

<table>
<thead>
<tr class="header">
<th>Setting</th>
<th>Description</th>
</tr>
</thead>
<tbody>
<tr>
<td>SMTP Host</td>
<td>The SMTP server used to send email.</td>
</tr>
<tr>
<td>SMTP Port</td>
<td>The port used to communicate with the SMTP server. Leave blank to use the default for the selected protocol (465 for SSL, 587 for TLS, 25 for unencrypted).</td>
</tr>
<tr>
<td>SMTP Protocol</td>
<td>A dropdown with four choices: <strong>SSL</strong>, <strong>TLS</strong>, <strong>Unencrypted</strong>, and <strong>Unencrypted (No Login)</strong>. The last option skips the SMTP login entirely, for internal relays that do not require one. A warning is shown when an unencrypted protocol is selected.</td>
</tr>
<tr>
<td>SMTP User</td>
<td>The user name used to sign in to the SMTP server. You can enter just the name or the full email address.</td>
</tr>
<tr>
<td>SMTP Password</td>
<td>The account's password. The saved password is never shown; enter a value only when you want to change it.</td>
</tr>
<tr>
<td>From Email</td>
<td>The address shown as the sender. Most providers require it to be the login account itself or an address that account is allowed to send as.</td>
</tr>
<tr>
<td>Max Emails per Hour</td>
<td>The maximum number of emails the Send Email actions may send per hour (at least 1). Emails beyond the limit are dropped, not queued. See <a href="#email-hourly-limit">the hourly limit</a> below.</td>
</tr>
</tbody>
</table>

Click **Save** to store the settings.

### Send a test email

The **Send Test Email** section sends one message to the address you type in **Test recipient**. The test uses the settings that are **already saved**, not the values currently typed in the form, so click **Save** first and then send the test. A success or failure message appears at the top of the page.

### Using Gmail

Google does not accept a normal account password for SMTP. Turn on 2-step verification for the Google account, create an **app password** (Google Account -> Security -> App passwords), and enter that 16-character password as the SMTP password. Use `smtp.gmail.com` with **SSL** (port 465) or **TLS** (port 587), enter the full Gmail address as the SMTP user, and set From Email to the same address, because Gmail rewrites or rejects other sender addresses.

### The hourly limit { #email-hourly-limit }

The limit applies to the **Send Email** and **Send Email with Photo** actions. The counter starts a one-hour window; once the number of emails in that window reaches the limit, further emails are dropped until the window ends. Dropped emails are not sent later. Each one leaves an error line in the daemon log (`Wait N seconds to email again`; see [Log Viewer](Log-Viewer.md)). The counter also counts attempts made while the limit was already reached.

To clear the counter and start a fresh window immediately, use **Reset Email Counter** on the [Diagnostic](#diagnostic-settings) page.

## Camera Settings

Page\: `Manage -> System Management -> Camera`

AoT can use multiple cameras simultaneously. Each camera can be used throughout the software after being configured in the Camera settings.

!!! note
    Due to manufacturer-specific hardware and software differences, some options (e.g. hue or white balance) may not be available on certain cameras.

<table>
<thead>
<tr class="header">
<th>Setting</th>
<th>Description</th>
</tr>
</thead>
<tbody>
<tr>
<td>Type</td>
<td>Select whether the camera is a Raspberry Pi camera or a USB camera.</td>
</tr>
<tr>
<td>Library</td>
<td>Select the library used to communicate with the camera. Raspberry Pi cameras use picamera, and USB cameras should be set to fswebcam.</td>
</tr>
<tr>
<td>Device</td>
<td>Specify the device to connect the camera to. Only the fswebcam library uses this option.</td>
</tr>
<tr>
<td>Output</td>
<td>Sets the output that is activated during still image capture (including time-lapse).</td>
</tr>
<tr>
<td>Output Duration</td>
<td>Sets the duration for which the output is activated before capturing an image.</td>
</tr>
<tr>
<td>Rotate Image</td>
<td>Sets the angle by which to rotate the image.</td>
</tr>
<tr>
<td>...</td>
<td>Image Width, Image Height, Brightness, Contrast, Exposure, Gain, Hue, Saturation, White Balance. These options are self-explanatory. Not all options may work on all cameras.</td>
</tr>
<tr>
<td>Pre Command</td>
<td>A command to run as the 'root' user before a still image is captured.</td>
</tr>
<tr>
<td>Post Command</td>
<td>A command to run as the 'root' user after a still image is captured.</td>
</tr>
<tr>
<td>Flip Horizontally</td>
<td>Flips or mirrors the image horizontally.</td>
</tr>
<tr>
<td>Flip Vertically</td>
<td>Flips or mirrors the image vertically.</td>
</tr>
</tbody>
</table>

## Diagnostic Settings { #diagnostic-settings }

Page\: `Manage -> System Management -> Diagnostics`

Problems can occur in the system due to incompatible configurations. These can result from a part of the system (Input, Output, etc.) being misconfigured, an update in which the database upgrade was not handled properly, or other unexpected issues. There are times when you need to perform diagnostics to identify the cause of a problem or to resolve the problem itself. The options below are intended to mitigate problems. For example, if the `Data -> Dashboard` page cannot be accessed because of a misconfigured dashboard element that causes an error, deleting all dashboard elements may be the most economical way to regain access. Note, however, that in this case you will have to re-add all existing dashboard elements.

<table>
<thead>
<tr class="header">
<th>Setting</th>
<th>Description</th>
</tr>
</thead>
<tbody>
<tr>
<td>Delete All Dashboards</td>
<td>Deletes all dashboards saved on the Data -> Dashboard page.</td>
</tr>
<tr>
<td>Delete All Inputs</td>
<td>Deletes all inputs on the Setup -> Input page.</td>
</tr>
<tr>
<td>Delete All Notes and Tags</td>
<td>Deletes all notes and tags on the More -> Note page.</td>
</tr>
<tr>
<td>Delete All Outputs</td>
<td>Deletes all outputs on the Setup -> Output page.</td>
</tr>
<tr>
<td>Delete Settings Database</td>
<td>Deletes the aot.db settings database (Warning: this deletes all settings and users).</td>
</tr>
<tr>
<td>Delete File: .dependency</td>
<td>Deletes the .dependency file. Try this if you have trouble accessing the dependency installation page.</td>
</tr>
<tr>
<td>Delete File: .upgrade</td>
<td>Deletes the .upgrade file. Try this if you have trouble accessing the upgrade page or running an upgrade.</td>
</tr>
<tr>
<td>Recreate InfluxDB 1.x Database</td>
<td>Deletes and then recreates the InfluxDB 1.x measurement database. This deletes all measurement data!</td>
</tr>
<tr>
<td>Recreate InfluxDB 2.x Database</td>
<td>Deletes and then recreates the InfluxDB 2.x measurement database. This deletes all measurement data!</td>
</tr>
<tr>
<td>Reset Email Counter</td>
<td>Clears the hourly email counter and starts a new one-hour window. Use it when emails are being held back by the hourly limit.</td>
</tr>
<tr>
<td>Install Dependencies</td>
<td>Starts the script that installs all dependencies required across the entire AoT system.</td>
</tr>
<tr>
<td>Set Upgrade to Master</td>
<td>Changes FORCE_UPGRADE_MASTER to True in config.py. This is a way to instruct the upgrade system to upgrade to the main branch on GitHub, without having to log in and manually edit the config.py file.</td>
</tr>
</tbody>
</table>
