# Tablet Touch

English | [简体中文](README.md)

A pen-display texture-painting helper add-on for Blender.
It provides gesture navigation, pen colour picking and more.
It does not take over the mouse, registers no keymaps, overrides no operators and injects no input.

![Blender](https://img.shields.io/badge/Blender-4.2%2B-orange)
![Platform](https://img.shields.io/badge/Platform-Windows%2010%20%2F%2011-blue)
![Version](https://img.shields.io/badge/Version-0.9.0-lightgrey)




## Gestures

### Gesture navigation

| Input          | Action      |
| ---            | ---         |
| One finger drag | Pan the view |
| Two finger pinch | Zoom the view |
| Two finger drag | Orbit the view |

### Touch is not treated as a mouse button
With this option checked in the N panel, a touch tap in the 3D viewport is no longer treated as a mouse click.

## Pen

### Pick a colour with the third button
**Hold the pen's third button and tap the screen** to pick a colour.

### Paint only where the stroke starts
With this option checked in the N panel, paint is applied only to mesh faces within reach of the pen tip, so it never reaches distant geometry behind them.
Known limitation: viewport overlays must be turned off; otherwise the masked area flashes white.

## Sidebar panel (N panel)

Press N in the 3D viewport, switch to the **Tablet Touch** tab, and a handful of
painting conveniences are there.

## Installation

The usual Blender way: install the ZIP from disk.

## Requirements

* Windows 10 / 11 with multi-touch and Windows Ink.
* Blender 4.2+.
* Tested on: ThinkPad Detachable X12 with Blender 5.3.1.

## Options

*Edit → Preferences → Add-ons → Tablet Touch.*
The top of the panel shows how many Blender windows are hooked right now; 0 means
the hook is not installed.

| Option | Default | Meaning |
| --- | --- | --- |
| Enable gestures | On | Turning it off unhooks the window procedure entirely |
| Pan speed | 1.0 | Follow ratio for one-finger panning |
| Zoom speed | 1.0 | Ratio for two-finger pinch zoom |
| Orbit speed | 0.005 | Radians per pixel of centroid travel when two fingers slide (≈0.29°/px) |
| Palm filter | 0 | Contacts whose area (px²) exceeds this value are ignored; 0 = no filtering. A palm is usually several thousand |
| Swallow synthetic mouse | On | Mouse moves derived from touch are swallowed while a gesture runs, so a drag never box-selects; press and release always pass through |
| Swallow press-and-hold right click | On | After a finger rests for about 0.5 s Windows synthesises a right click; that click is swallowed during viewport gestures |
| Restore selection after drag | On | Blender runs a click when the finger lifts; its selection is rolled back so a drag only moves the view |
| Write debug log | Off | Writes `%TEMP%\tablet_touch.log` |
| Intercept touch | Off | The same switch as row 2 of the sidebar panel; when on, touch in the viewport no longer selects |
| Paint only where the stroke starts | Off | In Texture Paint, at pen-down the brush footprint is sampled and only the nearby hit faces (same depth band) are masked through Face Selection Masking, so the stroke never touches distant surfaces that overlap on screen. Checking the option turns viewport overlays off once (to avoid Blender's white face-mask flash); you can turn them back on manually afterwards and they will not be forced off again. The mask is restored on pen-up, and nothing is ray-cast while hovering |
| Sidebar gestures | On | The sidebar (N panel) strip sits over the right edge of the viewport and is not counted as canvas by default; when on, two fingers there also zoom and orbit, while one finger still taps the panel |
| Single-finger pan on sidebar | Off | Also counts one finger on the sidebar as panning. The cost is that dragging the colour picker or a slider moves the view too |
| Pen pick button | Any pen button | Only useful for pens whose buttons are promoted to mouse buttons; this machine's pen runs on the pointer path, where every barrel button is accepted — see the section above |


Two buttons below the panel:
* **Gesture self-test**: replays pan, zoom and orbit with scripted motion to verify the transform code.
* **Re-hook**: rescans Blender's windows and installs the hook (use it after a new window appears).

## Known limitations
- Touch is only recognised when the gesture **starts inside the 3D viewport**.
- In the UV editor, node editor, graph editor, image editor and similar areas, touch is still a left click.
- The lower part of the N panel stays unusable with one finger even where it is blank.
* Only Blender's main window is recognised.
* Touch panels report at 60–120 Hz, so a very fast pinch can show a slight step within a single frame.
* Picking a colour takes about 4–16 ms (1×1 BitBlt) and is essentially imperceptible; when BitBlt fails and the add-on falls back to a whole-window grab there is a pause of roughly 0.3 s.
* The add-on's UI text is bilingual (Chinese/English) and follows Blender's interface language.