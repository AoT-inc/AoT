Page: `Setup -> Device`

A device stands for one independent piece of hardware — a PLC, a LoRaWAN relay node, a drone, or even another AoT server. It keeps the connection details in one place, can hold the values that hardware reports, and can show a screen with those values and the actions the hardware offers. The Inputs and Outputs the device needs are gathered under it; the connection details you enter once on the device are copied to the ones the device created.

The page is reached from `Settings -> Device`, listed directly above Input. Devices are kept out of the Function list, so a device is added, edited and deleted only here.

## How a device differs from an Input, an Output, or a Function { #concept }

| Entry | What it stands for |
|---|---|
| Input | One source of measurements. Reads values and stores them in the measurement database. |
| Output | One control. Switches a relay, sets a duty cycle, sends a command. |
| Function | Logic that runs on measurements and outputs (conditional, PID, trigger, and so on). |
| Device | The hardware itself. Holds the connection details, owns the Inputs and Outputs that talk to it, switches them on and off together, and — for the types that support it — keeps the hardware's values and shows them on a screen. |

**When to use a device.** Use a device when the hardware is an independent unit with its own controller, or when it brings many channels with it: a PLC with registers, another AoT server, a LoRaWAN node with several sensors and relays, a drone. One place for the connection, one list of what belongs to the hardware, and one switch for the whole set pay off as soon as there is more than one thing to look after.

**When a plain Input or Output is enough.** For a single sensor on a bus or a single relay on a pin, add an Input or an Output directly. There is nothing to group, and a device would only add a layer.

Depending on the type, a device does its work in one of two ways:

- Through **Inputs and Outputs it owns**. The device itself measures and controls nothing; those items do the work. What the device adds is a single place for the connection details, a single list of what belongs to the hardware, and one switch that activates the whole set.
- Through **values it keeps itself** (see [Device values](#values)). A Remote AoT Server device created now reads the other server's measurements itself, without a collection Input. Controls still go through Outputs.

Items that belong to a device are still listed on the Input and Output pages and are still configured there. The device page does not hide them and is not a replacement for those pages. The one exception is an Input that only carries a device's connection (for example, the one under a MAVLink Vehicle): it is hidden from the Input list, pickers and AI search, because there is nothing to configure on it.

A device holds membership in two different ways:

| Membership | Meaning | Follows activation |
|---|---|---|
| Owned | The item was created by this device, or it belonged to no device when you linked it. An item has at most one owner. | Yes |
| Reference | The item already belongs somewhere else and is shown in this device as well. Marked **(Reference)** in the list. | No |

Devices can contain other devices. A sub-device is always a reference, never an owned item, and a link that would create a loop (a device ending up inside itself) is refused.

## Adding a device { #adding }

Pick a type in the dropdown at the top of the page — the entries read `Device: <type name>` — and press **Add**.

If the type has a blueprint, its Inputs and Outputs are created at once and are already linked to the device. Their channels are left empty on purpose: register maps and remote measurement lists differ per site and cannot be assumed. You fill the channels in on the Input and Output pages, or, for a remote AoT server, by picking from the list the device discovers after you save the connection details.

If a software dependency that one of the device's Inputs or Outputs needs is missing, nothing is created. The same install dialog that the Input and Function pages use opens and lists what is missing; install it, then add the device again.

Adding, editing, linking and reordering devices requires the **Edit Controllers** permission.

This page has no tabs. Cards are reordered by dragging the handle on the left of each card, and the order is saved as you drop them.

## Built-in device types { #device-types }

| Type | What it creates | Connection details you enter on the device |
|---|---|---|
| Remote AoT Server | No Input. The device keeps the remote server's measurements as its own values ([Device values](#values)). Outputs are created when you save, one per output channel of the remote server (see [Connecting another AoT server](#remote-aot)). Devices created before this change keep their collection Input until you [switch them to the new method](#convert). | Remote host (a port may be included), remote API key, protocol (HTTPS/HTTP), TLS certificate verification, request timeout, value poll period |
| MAVLink Vehicle (experimental) | A hidden Input that holds the connection and records telemetry. No Output. | Connection (`udpin:0.0.0.0:14550` or `tcp:<ip>:<port>`), vehicle system ID, link-lost time, storage intervals, whether to ask for telemetry rates, whether to send a ground-station heartbeat |
| Modbus PLC (Generic) | A Modbus TCP Input and a Modbus TCP Coil Output | Host, port (502 by default), unit/slave ID, timeout, retries |
| AoT-C (Solar 12V Relay Node) | A ChirpStack MQTT telemetry Input and a ChirpStack downlink Output | DevEUI, MQTT broker host/port/credentials/TLS, ChirpStack gRPC server and API key, and an existing LoRaWAN class scheduler to join |
| Matter (experimental) | A sensor Input and one Output per controllable endpoint (switch, dimmer, curtain), filled in from what the device reports | None — created only from **Manage → System Management → Matter** (see [Matter](Matter.md)) |
| Custom (no fixed type) | Nothing — an empty container | None. You attach existing Inputs, Outputs and devices yourself. |

The MAVLink Vehicle type is for a drone or ground vehicle running ArduPilot or PX4. It records position, altitude, speed, heading, battery, armed state and flight mode. The only command AoT can send is a saved work path as a mission (see [Actions](#panel-actions)); there is no arm, takeoff, mode or return command. Read the notes on the **Send ground station heartbeat** option before turning it on: a vehicle with a ground-station failsafe can return home or land when that link is lost.

The AoT-C type joins an **existing** LoRaWAN class scheduler rather than creating one, so several nodes share a single scheduler.

The Matter type cannot be added from the dropdown on this page: the Device page refuses it, because a Matter device only makes sense after the physical device has joined AoT's Matter fabric. Add Matter devices from **Manage → System Management → Matter** with a pairing code; the AoT device is created for you. See [Matter](Matter.md).

## The device list { #device-list }

Each card shows, from left to right:

- The drag handle, for reordering.
- The device name. Clicking it opens the [device window](#settings). Hovering over it shows the device's unique ID.
- A status badge and a count of how many Inputs and Outputs the device owns. On phone-width screens the count is left out.
- **Activate** / **Deactivate**.
- The gear icon, which opens the same window.

The badge is derived from what the device's Inputs and Outputs report about their communication, and is refreshed every few seconds:

| Badge | Meaning |
|---|---|
| Device OK | At least one item can report on its communication, and none reports a fault. |
| Fault | At least one item reports a communication fault. |
| Unverifiable | Nothing under this device can report communication status. This is not a failure — most drivers simply have no way to answer the question. |

The count is the number of Inputs and Outputs the device **owns**; referenced items are not counted. The values a device keeps itself are not counted either; they are listed in the device window.

## Device settings { #settings }

The device name or the gear icon on a card opens the device window, titled with the device name. It has these tabs:

| Tab | What is in it |
|---|---|
| **Device screen** | The device's [screen](#panel). Only on the types that have one. |
| **Measurements · Control** | The values and states of the channels under this device ([Channels](#channels)), the values the device keeps itself ([Device values](#values)) and the actions you can use in automation ([Using an action in automation](#expose)). |
| **Connection** | **Input / Output** and **Sub-devices**: link and unlink, and see what is linked now ([Linking](#linking)). |
| **Settings** | **Basic settings** (name, notes and [map placement](#map)), **Advanced Settings** (the device's own options, which for most types means the connection details) and, for administrators, **Groups that can operate this device** ([who may operate a device](#panel)). |

**Which tab opens first.** A device whose type has a screen opens on **Device screen**. If no screen has been saved for it yet, it opens on **Measurements · Control**, and the **Device screen** tab stays available to people who may edit, so that they can make one. Other devices open on **Measurements · Control**.

A Remote AoT Server device that still uses the old method also shows a **Value storage method** group on the **Measurements · Control** tab, with a button to switch it (see [Switching an existing device to the new method](#convert)).

The buttons at the bottom follow the open tab. **Close** is always there. **Delete**, **Duplicate** and **Save** appear on the **Settings** tab, and the screen's own buttons on the **Device screen** tab. If a screen is being edited and has unsaved changes, **Save**, **Duplicate** and **Delete** first ask whether to discard them.

!!! note
    A device must be deactivated before its settings can be saved. Saving while it is active is refused with an error and nothing is changed. Deactivate, save, then activate again.

## Device values { #values }

Some device types keep values themselves, as the device's own measurements, instead of leaving them to an Input underneath. A Remote AoT Server device created now does this: on every save it reads the list of measurements the other server offers and creates one value for each, named `<source name>: <measurement name>`, and a poll loop on this server then reads new points and stores them under the device. Each point keeps the time the other server recorded it.

- **Device values** on the **Measurements · Control** tab lists each value with its latest reading, unit, and a freshness label: **Fresh**, **Stale**, or **No data**. The list is refreshed every few seconds while the window is open.
- A reading is **Fresh** while it is younger than three poll periods (but never less than 300 seconds). Set the period with **Value Poll Period (Seconds)** on the device (30 by default).
- A device keeps at most 200 values by default (and the window shows at most 200). If the other server offers more, the extra ones are skipped and the save reports how many.
- A value the other server no longer offers is **retired**: it stops being listed and updated, and what was already recorded stays.
- In measurement pickers, a device's values are listed as `[Device 01] …`, next to `[Input 01] …` and `[Function 01] …`. Pick them in graphs, conditions and the like in the same way.

A device that has no values of its own, such as one that only owns Inputs, shows no such group.

## Measurement and control channels { #channels }

The **Measurement Channels** and **Control Channels** groups on the **Measurements · Control** tab show the current value of each measurement channel and the current state of each control channel, and nothing else. They have no buttons: linked Outputs may be simple on/off channels, paired open/close actuators, PWM channels and more, and a single set of controls here would not fit them all.

To operate or configure a channel, use the name links under **Input / Output** on the **Connection** tab, which lead to that item's own page.

## Linking existing Inputs, Outputs and devices { #linking }

On the **Connection** tab, under **Input / Output** and **Sub-devices**, the searchable dropdown lists everything not yet linked to this device; pick one and press **Link**. What is linked now is listed directly underneath, so the effect of the button is visible right below it.

- An Input or Output that belongs to no device becomes **owned** by this device.
- One that already belongs elsewhere is added as a **reference** and marked accordingly. The same item can be referenced by several devices.
- Another device is always added as a reference, and a link that would create a loop is refused.
- Spacers are not offered as candidates.

**Unlink** removes the membership only. The Input, Output or device itself is untouched and keeps working; it simply no longer appears in this device.

## Activation { #activation }

Activating a device activates the device itself and then the Inputs it **owns**. Deactivating does the reverse.

- A device that keeps its own values ([Device values](#values)) reads them only while the device is active.
- Referenced items are never switched by this cascade. Two devices may reference the same Input, and one of them turning off must not stop the other's data.
- Outputs are not part of the cascade. An Output has no activation state of its own; it is registered with the daemon as soon as it is created.
- If an owned Input cannot be activated — most often right after adding a device, when its connection details are still empty — the device still activates and the failure is reported as a warning. Otherwise you could never reach the settings needed to fix it.

## Connection details and how they reach the sub-items { #connection-details }

Connection details entered on the device are copied down to the Inputs and Outputs the device created **every time you save the device**, not only when it is created. At creation those fields are still empty, so the save is the moment the values actually exist.

- The copy is one-way, parent to child. Editing a child directly is never overwritten by the parent for any field outside the copied set.
- Only the fields the device type declares as shared are copied, and only to items the device created. Items you linked yourself keep their own connection details, which you enter on their own pages.
- Only fields with the same name on both sides are copied. Where a driver names the same fact differently, the device type handles that pair explicitly (the AoT-C type does this for the DevEUI).

## Connecting another AoT server { #remote-aot }

The **Remote AoT Server** type treats one other AoT installation as a single device: its measurements become values of this device, and one Output per remote output channel switches that channel.

A device created now keeps the remote measurements as its own [values](#values); no collection Input is created. A device created earlier still has a collection Input (`AoT: Remote AoT: Measurements`) that pulls the measurements in; the steps below that mention the collection Input apply to those devices, and you can [switch them to the new method](#convert).

What you need before you start:

- The remote server's host or IP address, with a port if it does not answer on the default one (for example `192.168.0.9:8084`).
- An API key **issued on the remote server**, under `Manage -> System Management -> Users`, by editing the user and generating a key. The key is shown once, at the moment it is generated. See [Security](Security.md#api-keys).
- Whether that server is reachable over HTTPS or only over plain HTTP.

!!! note
    An API key carries the permissions of the user it belongs to. A full key belonging to an administrator grants control of that server's physical devices and its settings, not just its readings. For a collection-only connection, use a **Read only** key. To also switch outputs, use a **Device link (read + output control)** key — never a full key. To expose only some outputs, issue the key to a remote user whose group covers just those outputs; outputs outside it are not created here.

Keep **Verify TLS Certificate** on. While it is off, the API key can be read in transit by anyone between the two servers, and that key can open and close valves on the remote farm.

After you save the connection details:

- The device asks the remote server which measurements it has. On a device that keeps its own values, it creates or updates one value for each, and the save reports how many were created, updated and retired. On an older device with a collection Input, it fills in the **Remote Measurement** dropdowns on that Input, so you do not have to save twice. If the remote server cannot be reached, the save still succeeds and you can retry.
- Older devices only: open the collection Input, set how many measurements you want, pick a remote measurement for each channel, and set each channel's measurement unit to match the one shown in the dropdown.
- The device reads the remote server's device description and creates one Output for each on/off or PWM output channel that the key may operate, named after the remote output with the remote host in parentheses. Channels that already have an Output here are not created again. At most 20 Outputs are created per save; save again to add the rest.
- Channels that cannot be controlled from here are skipped and reported after saving: channels the key may not operate, position or volume channels, and outputs that themselves control yet another server.
- If a remote output channel disappears, its Output here is **kept**, because other settings may refer to it. While the channel is missing, the Output reports an unknown state. Delete it yourself if you no longer need it.
- An older remote server without a device description is read from its output list instead; then whether the key may operate a channel is only known when a command is sent.
- If the remote server turns out to be this server, nothing is created. If another Remote AoT device already points at a server with the same installation ID, you are warned: it is either the same server added twice or a copy of its database.
- Outputs are only created or checked when you save the device. After you change outputs on the remote server, save this device again.
- The names of the created Input (older devices) and Outputs get the remote host appended in parentheses, so you can tell several remote servers apart in lists and graphs. The part before the parentheses is yours and is never rewritten; only the host in parentheses is maintained by AoT. The API key is never put in a name.

Devices created before outputs were generated from the remote server keep their single control Output as it was.

Outputs of a Remote AoT Server device are the connection path for commands, whichever method the device uses. They own the safety behaviour described next, and the [actions](#panel-actions) on the device's screen go through them.

**If the connection between the two servers is lost.** A timed On (for example, on for 10 minutes) is sent with its duration, so the remote server turns the output off by itself when the time is up. An On without a duration is sent with a deadline of three state-query periods (at least 60 seconds; 6 minutes with the default 120-second period), and this server keeps extending it on every state query while it can reach the remote. If the connection is lost, the remote server turns the output off when the deadline passes. To keep an output on through a lost connection instead, set **If the Connection Is Lost** to **Keep the last state** in that Output's channel options.

**Who wins when both servers command the same output.** The remote server's own safety rules (paired-actuator interlock, maximum on time, minimum off time) apply to commands from this server too, because every command passes the same gate there. Otherwise the most recent command wins, whether it came from this server or from the remote server's own automation. A deadline is only extended while the remote server still reports the output as on, so an output the remote turned off stays off. In the remote server's audit log, commands from this server appear with the origin `parent` and this server's installation ID (see [Security](Security.md#audit-log)).

## The device screen { #panel }

A device screen shows one device's values and actions on one page, and can be opened from the device list or placed on a dashboard. Screens exist for the **Remote AoT Server** and **MAVLink Vehicle** types; other types have no **Device screen** tab.

Open the device from the list and choose the **Device screen** tab (the window starts there once a screen has been saved). The tab shows the saved screen and refreshes it every couple of seconds:

- **Values** — numbers, text, yes/no states, gauges, and a map for a vehicle position. Each value is marked **outdated** when its last reading is too old to trust, and a value shows **No value** or **No signal** when none has arrived. For a vehicle, "too old" follows the vehicle's own storage intervals (a position that is minutes old does not look current); for a Remote AoT Server device it follows the poll period of the device.
- **Actions** — buttons for what the device can be told to do (see [Actions and two-step confirmation](#panel-actions)).
- Notices when the device has changed since the screen was approved (**The device changed since this screen was approved. Check this screen.**), when the device cannot be read (the screen then shows what is stored), or when some values are no longer offered by the device.

A screen can only use values and actions the device itself offers. A screen cannot contain markup, styles or scripts, so it cannot do anything else.

When group access is set up, the Devices page lists only the devices the signed-in user can operate. A device outside the user's group is left out of the list, and its screen, values and connection details are reported as not found. An administrator chooses which groups may operate a device on the **Settings** tab of that device's window, under **Groups that can operate this device**. With no group chosen the device is open to everyone, as before. The Outputs the device owns (created with it, or linked so that the device is their main owner) follow its groups as well: only those groups can operate them, on top of the groups of the Output's own tab. Outputs that are only linked to the device as a reference do not follow it, and Inputs always follow only their own tab's groups. The Outputs page still lists these Outputs, but their controls are refused for everyone outside the groups. An Output that drives other Outputs, such as an open/close pair or a bus selector, also follows the groups of the relays it drives: if any of those relays is closed to a person, the paired Output is too, and that person cannot point one at such a relay when saving its settings. Facility controls on the map are judged by the facility, but they also respect these device groups. An automation someone is allowed to run can still move Outputs they could not switch by hand. This only hides the device from the Devices page. Its values still appear in pickers, graphs, dashboards and the Inputs and Outputs pages, so it is not a way to keep data private. Without group access set up, or for users exempt from group scope, every device is listed.

### Editing, drafts and approval { #panel-edit }

Editing needs the **Edit Controllers** permission.

1. Press **Edit**. If the device has no screen yet, press **Fill from device** to start from everything the device offers.
2. The screen is edited as text in JSON form (a title, then sections made of components). Each component refers to a value or an action by its id. The editor checks the text when you save and lists every problem it finds, so you can fix them in one round.
3. Press **Save draft**. Saving never changes the live screen: it creates a new **draft** (each screen has at most one open draft; a new save replaces it).
4. Press **Back** to look at the draft. A draft shows live values, but its actions only show what they would do.
5. Press **Approve** to make the draft the live (**active**) screen. The version it replaces becomes **older**. If the editor has unsaved changes, AoT asks first: approving uses the last saved version, not the text you just typed. It also asks before **Back**, **Fill from device** or choosing another version drops unsaved changes.

Switching tabs keeps what you have typed in the editor. Closing the window, opening another device or leaving the page asks first if there are unsaved changes. If you continue they are lost, so press **Save draft** to keep them.

The list at the top of the tab shows every version as `<title> v<number> · <state>`, where the state is **active**, **draft** or **older**. Open an older version and press **Approve** to go back to it; its content is checked again against what the device offers now, and refused if it no longer fits. AoT keeps the latest 30 older versions of each screen.

Limits of a screen: up to 12 sections and 40 components, 16 KB in total, and plain-text labels of at most 40 characters. The component types are `number`, `text_value`, `state`, `gauge`, `freshness`, `map`, `ref_select` (choose a saved item, such as a work path, for an action) and `action`.

### Actions and two-step confirmation { #panel-actions }

An action runs only from an **active** screen, only if the device still offers it exactly as it was when the screen was approved, and only if you have the permission it needs. Everything is checked on the server; the screen cannot lower any of it. Each run is written to the audit log with the screen and version it came from.

| Device | Action | Needs | Confirmation |
|---|---|---|---|
| Remote AoT Server | **Turn on …** (with an optional number of seconds; empty means until turned off), **Turn off …**, **Set … duty** (percent) — one set for each output channel the API key may operate | **Edit Controllers** | One press |
| MAVLink Vehicle | **Send work path as mission** | **Edit Plots** and **Edit Controllers**, plus group access to the path's plot | Two steps |

**Two-step confirmation.** For a high-risk action, the first press does not send anything. It shows a card describing exactly what will happen, with **Cancel** and a confirm button. Only the confirm button sends, and it works for a short time: a confirmation for a mission is valid for two minutes, after which you start again. If the path changed in the meantime, the confirmation is refused. On a draft screen the card appears but has no confirm button.

For **Send work path as mission**, pick a saved path first. The action is offered only when the vehicle has recent telemetry, is not armed, and the path is ready to send. The card lists the vehicle, the number of waypoints, flight height and speed, the first and last point, and states that the mission stored on the vehicle is replaced and that the vehicle is not started. After sending, AoT reads the mission back from the vehicle and reports it if what the vehicle holds differs. This is the only vehicle command: it does not arm, take off, change the flight mode or return the vehicle.

If an action is not available, the button is disabled and the reason is shown below it, for example that the link is lost, that the vehicle is armed, or that you do not have permission.

## The screen on a dashboard { #panel_widget }

The **Device Screen** widget (**장치 화면** in Korean) shows a saved device screen on a dashboard. Add it from the dashboard's widget list and set:

- **Device screen** — pick the device and one of its screens.
- **Display** — **Auto** (switches to the small display when the widget is narrower than about 420 pixels), **Show all**, or **Small**. A small display shows only the sections the screen marks as compact.
- **Show Title** — shows or hides the screen title.

The widget shows the screen's active version, or its newest draft if the screen has never been approved. It reads from the same routes as the device page, so it follows the same rules: the viewer's own permissions and group scope apply, drafts only preview actions, and an action that needs two steps asks for them in the widget too. If the screen is removed, the widget says so and asks you to choose another.

## Using an action in automation { #expose }

A device action can be turned into an ordinary Output so that schedules, PID controllers, Functions and widgets can switch it like any other on/off or PWM Output.

1. Open the device window. On the **Measurements · Control** tab, under **Automation**, each action that can be used this way has a button.
2. Press **Use in automation**. AoT creates an Output named `<device name>: <action name>` of the type `Device: Action`, owned by the device. If it already exists, nothing new is created.
3. Use that Output wherever you would use an Output.

What can be used: **Turn on** actions (as an on/off Output, with an optional duration) and **Set duty** actions (as a PWM Output). **Turn off** is not listed on its own; the on/off Output finds its matching off action. Vehicle actions cannot be used in automation.

Every time the Output is switched, the server checks again that the device still offers that action, and the run is written to the audit log as `automation:<caller>`. If the action has gone, the command is refused. Because the permission is decided when the action is exposed and when the automation is started, the automation itself has no user at run time; set it up with care.

To undo it, press **Remove from automation** on the same row. If a schedule, Function or other setting still uses the Output, the removal is refused and the users are listed; remove those first. Removing deletes the Output only; the action on the device screen is not affected.

Both buttons need the **Edit Controllers** permission and group access to the device.

## Switching an existing device to the new method { #convert }

A Remote AoT Server device created before values moved onto the device has a collection Input. The **Measurements · Control** tab of its window shows a **Value storage method** group with **Switch to the new method**. Switching changes where the values live; it does not touch the connection.

1. Press **Switch to the new method**. A preview opens; nothing has changed yet. It lists
    - the Outputs, each marked **Kept for the connection, works as before**, with anything that refers to them;
    - the collection Input and how many values it collects, with anything that refers to it.
2. If the collection Input is not used by anything else, a checkbox **Also delete this unused collection Input** is offered. It is off by default, and nothing is deleted unless you check it.
3. Press **Convert**. The device defines its own values from what the remote server offers, then switches to the new method as the last step. If a step before that fails, the device stays as it was.

While the old collection Input is still active, it keeps collecting the values it already collected, and the device does not store those values a second time. Functions, graphs and schedules that use the Outputs keep working untouched, because **the Outputs stay as the connection path**: they own the link-loss safety (the deadline after which the remote server turns an output off) and the state queries, and device actions are sent through them.

If a later step (restarting the device, deleting the Input) fails, the result says **Changed, but a step failed. Check the device.** and lists what failed.

**Going back.** A device converted here shows **Go back to the previous method**. After you confirm, it returns to the old method. Values already recorded under the device are kept. Only a device converted with this button can go back.

Switching and going back need the **Edit Controllers** permission and group access to the device.

## Asking AI to draft a screen { #panel-ai }

If AI is set up (see [AI Features Overview](ai/overview.md)), you can ask it to make a screen for a device. This is always a draft:

- Saving the draft is a request that waits for a person's approval. The draft goes through the same check as the editor, so it can only use values and actions the device offers. It never replaces a draft that a person made; it adds a new version.
- A draft does nothing by itself. Making it the live screen is a second, separate request that also waits for a person's approval and names the screen and version. Whoever approves it is recorded as the approver.
- The AI can also ask to run an action on a screen. The first call only previews what would happen and sends nothing; the preview is valid for ten minutes. The second call, with the preview's confirmation, goes to the approval queue, and the approver sees the preview text. Only actions that need **Edit Controllers** alone are available this way, so the vehicle mission upload cannot be run by AI.
- The screen keeps working without AI. AI is one way to write the draft; the editor, approval, actions and widget work the same whether a person or AI wrote the screen.

## Placing a device on the map { #map }

The map section at the top of the **Settings** tab places the device on a map: choose the map, set the position, and set the marker icon, colour and size. A composite device on the map is treated as a container for the devices under it.

Map shapes and facility fittings do not store a device inside themselves. A place — a zone polygon, a facility slot, a sensor role — exists on its own, and a device is bound to it for a period of time. That is why a device can be replaced without redrawing anything, and why graphs continue across a replacement.

## Deleting and duplicating { #deleting }

**Delete** removes the device entry itself and its [screens](#panel). It does not delete its Inputs and Outputs: they remain on their own pages and keep working, and only the record of belonging to this device disappears. That includes Outputs made with [Use in automation](#expose).

When a device is deleted:

- Its current bindings to places are closed, keeping the history of which hardware occupied which place and when.
- Zone polygons and facility slots are **kept** and become unassigned places, listed as such in the map and facility editors. Only the device's own position marker, which points at nothing once the device is gone, is removed with it.
- Maps are never deleted with a device.

!!! note
    An Input or Output whose owning device was deleted still records that former owner. Linking it into another device therefore attaches it as a reference rather than as an owned item, and the new device's activation will not switch it. Activate such an Input from the Input page.

**Duplicate** copies the device entry only. The new device has no Inputs or Outputs; use the blueprint of a freshly added device, or link items to the copy yourself.
