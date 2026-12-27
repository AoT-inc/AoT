# Map Design Tool

The `/geo/design` page is where you lay out a farm on a map — draw the property boundary, mark out growing zones, place buildings, and pin down exactly where each sensor and valve physically sits. Whatever you draw here is what shows up on the [AoT Map](../Data-Viewing.md#widget-map) dashboard widget, so this page is worth getting right before you start wiring up widgets.

---

## Worked Example: Laying Out a New Greenhouse Bay

A typical first pass, from the outside in:

1. **Site** — switch to **Site** mode and draw a polygon around the whole property. Name it in the property panel; it saves automatically as soon as you finish drawing.
2. **Zone** — switch to **Zone** mode and draw a polygon for the growing bay inside the site boundary. Name it (for example, "Bay 1").
3. **Facility** — facilities are not drawn here; they are created on the facility page. Switch to **Facility** mode and click **New facility on this map** next to **Facility Design** (**Open selected facility design** when a facility is selected) in the settings drawer (or go to `/geo/facility` directly), then **+ New Facility**, pick this map, **Place on Map** and **Save Facility** — see [Facility Registration Flow](facility.md#facility-registration-flow). Saving puts the facility's outline on this map, in the Facility layer.
4. **Equipment** — switch to **Equipment** mode to add a pump, a couple of valves, and the piping between them (see [Equipment mode](#equipment) below for the Pipe/Irrigation auto-generation tools).
5. **Devices** — switch to the device mode (labeled **A** in the mode panel) to place your real Input/Output/Function devices — see [Device mode](#device-a) below.
6. **Check the dashboard** — add an AoT Map widget pointed at this design; the shapes and markers you just placed appear there, and clicking a device marker shows its live value and controls.

Nothing in the tool forces you to follow this order (you can place a device before its zone exists, for instance), but drawing outside-in like this means equipment and device markers land inside their zone automatically once you draw the zone around them (see [Editing Modes](#editing-modes) for how that auto-linking actually works, and what it *doesn't* do).

---

## Screen Layout { #screen-layout }

```
┌──────┬──────────────────────────────────┬────────────┐
│      │                                  │            │
│ Left │       Map canvas                 │  Settings  │
│tools │  (MapLibre GL vector rendering)  │  drawer    │
│      │                                  │            │
│      │  ┌────────────────────────────┐  │ (per mode) │
│      │  │ Mode tabs (Site/Zone/…)    │  │            │
└──────┴──┴────────────────────────────┴──┴────────────┘
```

**Mode tabs sit in a bar below the map; that mode's settings live in a drawer to the right.** The drawer pushes the map aside rather than covering it, so you can see the effect of a setting while you change it, and you can still pan the map or click shapes with the drawer open. On a phone the drawer covers the screen, and a handle at the top drops it down so you can see the map.

---

## Editing Modes { #editing-modes }

Select the editing target from the mode tabs below the map — there are **6 modes**: Site, Zone, Facility, Plot, Equipment, and Device (labeled **A**, for "AoT device"). Each has different drawable shapes and properties. Pressing a tab also opens that mode's settings drawer.

### Site { #site }

Defines the top-level boundary of a property.

- **Draw**: Rectangle, Circle, or Polygon.
- **Properties**: Name, theme color — color changes save automatically.
- **Switches**: **Show on map** hides this kind of shape while you work in another mode; **Show length labels** puts the measured length of each edge on the map.
- **Special**: VWorld/CSV parcel import (see [Parcel Import](#parcel-import) below).

### Zone { #zone }

Defines growing blocks, sections, or management areas within a site.

- **Draw**: Rectangle, Circle, or Polygon.
- **Properties**: Name, theme color.

!!! note
    Drawing a Zone does **not** automatically link it to whichever Site it's inside — that link isn't tracked. What *is* automatic is the other direction: Equipment and Device items you place **inside** a Zone or Site get auto-linked to it (see below), which is why drawing zones before placing equipment/devices in them is the easier order. Where shapes overlap, the item links to the **smallest** shape that contains it — usually the zone rather than the site around it.

### Facility

Places physical buildings (greenhouses, warehouses, equipment rooms).

- **Draw**: Line, Rectangle, Circle, Polygon, Marker, or Label — draw the building footprint as a polygon.
- **Properties**: Name, theme color.
- **Special**: the button next to **Facility Design** (**New facility on this map**, or **Open selected facility design** when a facility is selected) goes to `/geo/facility`, where a facility is created and saved — placement, 3D modeling, engineering calculations and picking the site all happen on that page, not here. A polygon you draw by hand in this mode stays an ordinary shape and does not become a facility there. See [Facility Registration Flow](facility.md#facility-registration-flow).

### Plot { #plot }

Records **what is where**. If a Zone says "this area is block 3-1", a plot says "in this part of block 3-1, lettuce has been there since March 20".

**Not vegetation-only.** A plot has a **kind** — Vegetation, Livestock, Facility, Other. Choosing the kind narrows the program choices to that kind.

**Attach a program** and the current stage, target environment and expected end date follow automatically. See [Management Programs](programs.md).

- **Draw**: Rectangle, Circle, Polygon.
- **Properties**: Kind, crop, variety, plot name, program, start date, expected end date, color.
- **Planting layout**: shown in the edit window of a vegetation plot that has not ended. See [below](#bed-layout).

!!! note "Unlike zones, plots have a lifespan"
    A plot ends — 3 to 9 months for open-field beds, 30 years for an orchard. It is therefore **stored separately** from other shapes, and ending a season does not erase it: the record stays as history. That is what lets you answer "what has been in this spot for the last three years" for crop-rotation and replant-disease decisions.

**Overlapping is allowed.** Intercropping and mixed cropping are normal, so plots are not prevented from overlapping. Area percentages summing above 100% is not an error.

**You do not pick a parent zone.** Just draw it — which zone it belongs to is derived from its position, the same way equipment and devices work.

#### Splitting a zone into plots { #split }

When one zone is planted in several pieces, you do not have to draw each piece — you can have it **split**. Switch to Plot mode and the split form is already there, above the plot's subject/variety fields.

- **Area to split** — pick from the zones and sites already drawn on the map. A shape you have not saved yet is not in the list (save it first).
- **Split by** — **Equal parts** (how many pieces), **Equal areas** (how many pieces, each with the same area), **Area per piece** (how many m² each piece is) or **Strip width** (how many cm each piece is). Setting **Equal parts** to **1** does not divide at all — the whole area becomes a single plot (still inset if you set an edge margin), which is what you want when a field is planted as one. On an irregular zone, equal parts have equal width but different areas; **Equal areas** keeps the area the same instead, so the pieces differ in width. With **Area per piece**, pieces of that area are cut one after another from the start, and whatever is left at the far end is not made into a piece — the summary line shows how much was left unused. Choosing **Strip width** or **Area per piece** also reveals **Exact piece count (optional)** — leave it empty and the count is worked out automatically (as many as fit); fill it in and exactly that many pieces are cut. For **Strip width** they are cut at exactly that width, with the leftover space becoming margin split evenly on both sides. This is not an equal split — use it when both the count and the spacing are already decided (e.g. "5 rows, exactly 40 cm apart"). For **Area per piece**, if that many pieces do not fit, the proposal is refused instead.
- **Direction** — shown for every mode except **Strip width** with the exact piece count left empty (the other cases are all "N pieces laid out which way"). **Long side** (default) follows the field's long direction; **Short side** divides across it instead, giving squarer pieces. If the goal is splitting the zone between different crops rather than laying beds, the short side is often easier to manage. **Custom angle** shows an angle slider so you can rotate to any direction — while you drag it, a baseline through the zone's center turns to match on the map, and after a brief pause the piece preview redraws at that angle.
- **Gap between pieces** — leaves a walkway of the width you enter between neighbouring pieces. The gap belongs to no plot, and the summary line shows its total area. Use 0 for no gap.
- **Edge margin** — leaves room inside the shape for machinery to turn. Use 0 if you do not need it.
- **Adjust each piece width** — the modes above all cut pieces by a single rule. Turn this on to give each piece its own width instead: it starts from the split you already have, with one number field per piece (in meters) so you can edit them, plus buttons to add or remove a piece (minimum 1). Direction still applies — the width list only sets how thick each piece is, not which way the cutting axis runs. If the last piece you enter is too wide for what is left, it is not rejected — it is shortened to whatever fits, and the summary line below says so. On the map, each dashed preview piece is numbered to match its input field.
- **Crop, variety, plot name, start date, color** — every piece gets the same values. The plot name gets the piece number appended (`Trial 1`, `Trial 2`, …).

**The map follows as you change values.** The proposal is drawn as a **dashed** outline, with the piece count, piece width, length range and direction shown below the form. If the pieces come out long and narrow (roughly above 4:1), the aspect ratio is shown as a warning — a hint to try the short side instead. There is no separate step to confirm the preview — because the drawer does not cover the map, **what you see is the proposal**. If it looks right press **Create plots**; otherwise just close the drawer (nothing is saved).

!!! note "Pieces follow the field's long direction by default"
    Cutting on true north leaves beds running diagonally across an irregular field, producing nothing but offcuts. So pieces follow the shape's **longest side** by default, and irregular edges are clipped. That is why pieces differ in length, and pieces too short to be a bed (under 2 m) are dropped — the number dropped is shown too. Strip-width (bed-by-bed) splits without an exact piece count always follow the long side — furrow direction has to match how the field is actually worked, so direction cannot be changed there.

#### Planting layout { #bed-layout }

When you open a vegetation plot that has not ended, its edit window has a **Planting layout** row (shown only on maps that can draw the crop 3D layer). It reads **Automatic** until values are entered, and **Entered values** after that. **Adjust on the map** closes the edit window and opens a **Planting layout** window that does not cover the map. As you change a value, the rows and plant positions on the crop 3D layer are redrawn at once, before anything is saved, and the top of the window shows the number of rows, plants per row and plants.

| Item | Description |
|---|---|
| Bed spacing (cm) | From the centre of one bed to the centre of the next, as one number that includes the furrow (a 120 cm bed + 40 cm furrow is `160`) |
| Rows per bed | How many rows go on one bed (1–50). Enter it together with the bed spacing |
| Row spacing (cm) | Used only when planting flat, without beds. The field turns off when a bed spacing is entered |
| Plant spacing (cm) | The distance between plants in a row. Plant positions appear on the map only when this is set |
| Row direction | **Along the long side** by default. A slider sets an angle: 0° is east–west, 90° is north–south |
| Edge margin (cm) | The width kept empty inside the plot outline |

An empty field means automatic. **Reset to automatic** empties all fields. The layout is kept on the plot only after **Save**; closing with **Cancel** puts the map back to the saved layout. The layout of an ended plot cannot be changed.

When you ask the AI "how many plants fit here", it counts with the layout saved on the plot if that layout has a plant spacing — the same numbers as the rows on the map. Without a saved layout the AI does not give a number spread evenly over the whole field as the answer; it **asks first** for the bed spacing and rows per bed. Counting without beds treats the furrows as planted, so the number comes out higher than what is actually planted.

#### Migrating crops from facility bays { #migrating-crops-from-facility-bays }

Crop names previously entered on facility (greenhouse) bays can be migrated into plots with a backfill script — ask your administrator. Geometry is **copied** as a snapshot at that moment, so changing the bay count later does not drag past seasons along with it.

### Equipment { #equipment }

Places pumps, valves, piping, and irrigation layouts. This mode has three sub-tabs:

- **Device** — a catalog of point markers grouped by category: Water Supply (river / water tank / pump), Filter (disc / screen / sand), Valve (union / adapter / inline / reducer), and Connection (suction / elbow / tee / reducer — pipe fittings, not a separate drawing mode). Pick an item and click on the map to place it. A selected part shows its ratings with where each value comes from (entered, or not entered and so not counted) and which Output or Input marker it is linked to — a marker within 5 m of the part; if several are that close, none is linked and the panel lists them. Below the map, the design info lists for each circuit with a supply the pump rating against demand and how long a full tank lasts; a value that is not known says why.
- **Pipe** — draw a **Reference line** or **Main pipe**, set the branch spacing/angle/offset under **Spacing and angle**, then click **Generate** next to **Generate branches** to automatically sweep parallel branch pipes across the zone, clipped to its boundary and split where they cross the main pipe. **Branch at 90 degrees** lays the branches square to the main pipe instead of following the reference line, and **Reset** removes the generated pipes so you can start over.
- **Irrigation** — choose Sprinkler or Drip, set the spacing, flow rate and pressure (sprinklers also take a radius), then click **Generate** to lay out coverage points or emitters across the zone automatically, instead of placing them one by one. **Reset** removes them again.

Equipment placed inside a Zone or Site polygon is automatically linked to it — this re-check happens when the map loads and whenever you edit a shape, so a marker you *just* placed may not show its zone link in the stats panel until you reload or nudge it slightly.

### Device { #device-a }

Shows the physical location of your AoT Input, Output, and Function devices, and links them to the map. In this mode you first pick a **Device kind** (**Input** / **Output** / **Function** / **Device**). The actual workflow:

1. Click **Open** next to **Selection list** to open a list of your real devices (per-channel for outputs).
2. Toggle a device on — it appears as a marker at the **center of the current map view**, not wherever you were looking. Drag it to its real physical position; the new position saves automatically.
3. Toggle a device off to remove its marker.

**Linking a shape (not just a marker) to a device**: click an already-placed device marker to "activate" it (it changes color and shows a toast confirming it's active) — the next shape you draw, of any kind, is automatically linked to that device instead of becoming a plain unlinked shape. Use this to draw, say, a fan's coverage area or a sprinkler zone tied to a specific device, separate from that device's own location marker.

**Putting a device in charge of a place, not a point**: select a zone or site on the map and an **Assign device** row appears in the drawer — **Assign** records which device looks after that place. **Places with no device** → **Show** lists the zones that still have none. **Split into device areas** cuts a zone or site into pieces — **Equal parts** or **Strip width**, with **Direction** (long side, short side, or a custom angle) and **Edge margin (cm)**; unlike the plot split, the direction stays selectable in strip-width mode, and a piece is only dropped when it comes out under 50 cm. Name the pieces in **Area name**, then press **Create device areas** — nothing is saved before that. Each new area is linked to the device whose marker falls inside it; an area with no marker inside — or with more than one — is left unlinked and reported. **Link only this device kind** narrows that matching to Input, Output, Function or Device Unit; the default, **Any kind**, matches all of them. If the map has no zone or site drawn yet, the form is replaced by a line asking you to draw one first.

**If the map, or the device's tab, is assigned to another access group**, saving the position is refused — placing, dragging and removing a marker all go through the same save. The screen does not say so: the marker stays where you put it until you reload the page, which puts it back where the server has it.

*Notable:* clicking a device marker on the [AoT Map](../Data-Viewing.md#widget-map) widget's dashboard view shows its live value and, for outputs, an on/off control — this is why placing devices accurately here matters.

---

## Toolbar

### Left Toolbar { #left-toolbar }

| Icon | Function |
|------|----------|
| + / − | Zoom in/out |
| Compass | Shows which way the map faces; click to face north again |
| Fullscreen | Toggle fullscreen |
| Search | Address search and directions — opens the Location sheet in a right-hand drawer (see [Location Sheet](#location-sheet) below). Pressing it again while the drawer is open closes it. |
| My location | Move to GPS position |
| Reset | Return to default position |
| 3D | Toggle 3D terrain on/off for this map. Only appears when the map has elevation data configured and your browser can render terrain. The on/off state is remembered per map in your browser, not on the server. |

### Location Sheet { #location-sheet }

The **Search** tool (magnifier) on the left toolbar opens the **Location sheet** in the same right-hand drawer as the settings drawers, instead of the old search overlay. The drawer pushes the map aside without covering it, and only one drawer is open at a time, so any other open drawer closes. The sheet is the same one the [map widget](map-widget.md#location-sheet) uses, and does these in one place:

- **Search Address**: type an address and search (or press Enter) to get a result list; pasting a latitude/longitude pair skips the search and gives that spot as the result. Choosing a result flies the map there and makes it the "chosen spot".
- **Chosen spot**: you can also set the spot with **My location** (device GPS), **Map center** (the center of the visible map area), or **Mark on the map** (the next place you click). The spot's address is shown with it.
- **Favorites / Recent**: save a spot to your favorites and pick it again later. Recent remembers the last 5 spots chosen through search, in this browser only.
- **Directions**: set the chosen spot as the **Origin**, a **Waypoint** or the **Destination**, choose **Car** or **On foot** (and a departure time if you want one), then press **Find route**. The travel time and distance are shown and the route is drawn on the map; cards can be reordered by dragging. **Save route** keeps the points and travel mode in **Saved routes**. A routing service and its key are set in the [map settings](settings.md#directions); without a key the sheet says so.

The sheet's buttons are **icon pills** with no text. Hover to see the name in a tooltip; on touch screens, long-press. This screen's sheet has no **Add note here** button, which only the map widget has.

### Drawing Tools

Available tools depend on the mode: Site and Zone offer **Rectangle, Circle, and Polygon**; Facility, Equipment, and Device modes additionally offer **Line, Marker, and Label**. There are no keyboard shortcuts for any drawing tool — use the toolbar buttons.

- **Edit** — drag an existing shape's vertices to reshape it.
- **Delete** — click a shape to remove it. If shapes overlap, each click removes only the topmost one under your cursor, so click again to remove the shape underneath it.

---

## Saving Features

### Auto-save { #auto-save }

Shapes save automatically as you draw, edit, or delete them — there's no separate "commit" step. If you want to double-check that a change really persisted, reloading the page is a reliable way to confirm it.

!!! note "A facility's own outline can't be reshaped here"
    If a facility has a floor-plan model, its outline on the map is derived from that model rather than stored on its own. Dragging or reshaping it in the design tool appears to work, but the geometry change is dropped when it saves — reload and it snaps back to where the model puts it. Moving the facility itself means editing it on the [facility page](facility.md#facility-registration-flow), not here.

### Manual Save { #manual-save }

The **Save** button at the top forces a full save of the current state. There is no keyboard shortcut for it.

---

## Parcel Import { #parcel-import }

Use Korean land data (VWorld) to quickly import site boundaries instead of drawing them by hand. In **Site** mode, click **Search** next to **Add from Address** in the settings drawer — this opens a right-hand drawer with an **Address Input** tab (type one or more addresses, uses the VWorld PNU API) and a **CSV Batch** tab (one address per line, first column only; a **CSV Format** card at the top of the tab states the rules the file is read by and how to write addresses for VWorld and Google Maps). The **Location** button at the right of an address row unfolds the Location sheet inside the drawer, so instead of typing the address you can pick the spot with the [Location sheet](#location-sheet) and fill that row with **Use this address**. This drawer's buttons are icon pills too: hover for the name (long-press on touch). Either way you land on the same preview: matched parcels drawn on the map, an optional **Merge Adjacent Parcels** checkbox to union touching results into one Site (nothing is merged unless it is ticked), and a **Save as Site** button. Re-importing a parcel you already saved is skipped, not duplicated. Saving into a map that is assigned to another access group is refused — those parcels are counted as **failed** in the status line, with no reason given.

See [Parcel Import Details](parcel-import.md) for the full walkthrough and the underlying API.

---

## Layer Control { #layer-control }

Use the **Layers** panel in the upper right to toggle layer visibility.

- **Base Map**: pick one of the registered GIS layer providers — only one can be active at a time.
- **Overlay**: the registered overlay layers (weather radar and the like), each toggled on its own.
- **Shapes**: show or hide Site, Zone, Facility, Plot, Equipment, and Device shapes — these are the same switches as **Show on map** in each mode's settings drawer.
- **Crops 3D**: draws the plants of vegetation plots in 3D, sized from the crop's stage sizes and the plot's [planting layout](#bed-layout). It is separate from the Plot shape switch, so you can hide the shapes and keep the crops. **View by date** shows the plants as they were or will be on another day, marked as an estimate.

See [GIS Layers](layers.md) for registering new layer providers.

---

## Statistics Panel { #statistics-panel }

The **Design Information** section below the map fills itself in — there is no button to press.

- **Design Summary** — site count, zone count, total pipe length, number of emitters, and AoT device count.
- **Per site, then per zone inside it** — area (m²), main and branch pipe length and count, number of emitters, flow rate (L/h and L/min), the pipe fittings counted from the layout (tee, elbow, end), and how many Input, Output and Logic devices belong there. Rows whose value is 0 are left out.
- **Pipe details** — one row per main and branch pipe: its number, length, the emitters on it, and its flow.
- With two or more sites, a site picker and **Apply Filter** narrow everything above to the sites you tick.

Clicking a site or zone name in the panel moves the map to that shape. Areas are shown in m².

---

## Map Lock { #map-lock }

Click the **Lock** button in the upper right to lock map panning and zooming. This prevents accidental map movement in the AoT Map dashboard widget.

---

## Deleting a map { #deleting-a-map }

If a map widget still shows the map, deletion is refused and AoT tells you
which widgets those are. Delete or repoint them first, then delete the map.

Deleting a map also deletes the shapes and facilities on it. Previously the
map was deleted even while widgets were showing it, and those widgets then
displayed an empty map with no error — there was no way to tell why. Shapes
and device references are cleaned up by the database, but a widget's map
reference sits where that cleanup cannot reach.

---

## Related Pages

- [Facility Management](facility.md) — creating facilities and their 3D setup
- [GIS Layers](layers.md) — Base layer provider configuration
- [Parcel Import Details](parcel-import.md)
