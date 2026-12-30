# Roto Bridge: Roto-Control for Pro Tools

Two-way mixer control of Pro Tools from a [Melbourne Instruments ROTO-CONTROL](https://melbourneinstruments.com).
The motorized knobs follow Pro Tools' faders, pans, sends and automation, and the screens show your
full track names, colours and levels.

Free and open source. This is an unofficial project, not affiliated with or endorsed by
Melbourne Instruments, Avid or Mackie.

## You need

- A Mac. It's been used on Apple Silicon only, on one setup so far, so reports are welcome.
- A Roto-Control with current firmware (from ROTO-SETUP 3.0.1 or later)
- Pro Tools. Full track names, colours and stereo balance use its scripting API, which needs
  2022.12 or later. Without it you get 4-letter names.

## Install

Paste this into Terminal:

```
curl -L https://github.com/steveflato/Roto-Control-for-Pro-Tools/archive/refs/heads/main.tar.gz | tar xz && bash Roto-Control-for-Pro-Tools-main/install.sh
```

Or download the ZIP from the green **Code** button, `cd` into the folder and run `bash install.sh`.
It sets up its own copy of Python, puts Roto Bridge in the Applications folder inside your home
folder, and opens it. Nothing needs an admin password. Do the same again to update.

The window shows the connections and has **Calibrate**, **Start at Login**, **Refresh Roto**,
**Show Log** and **Quit**. Closing it leaves the bridge running: click the Dock icon to get it back.

Quit ROTO-SETUP and any other DAW that uses the Roto before you start.

First time only, in Pro Tools:
- **Setup > MIDI > MIDI Input Devices**: tick **PT Bridge HUI**, untick the **Roto-Control**.
- **Setup > Peripherals > MIDI Controllers**: Type **HUI**, Receive From and Send To
  **PT Bridge HUI**, 8 channels.

Then choose **Calibrate**. It runs by itself on the first track of the Mix window's current bank:
use a scratch session or a spare mono audio track. Hands off mouse and keyboard until it's done.

## Controls

| Roto | Pro Tools |
|---|---|
| MIX, knobs = Volume | Volume, full fader resolution |
| MIX, knobs = Pan | Pan. On stereo tracks, balance |
| MIX, knobs = Send 1-5 | Sends A-E, by flipping them onto Pro Tools' faders |
| Buttons: Mute / Solo / Arm | The same. While knobs are on a send, Mute mutes that send |
| Page left / right | Banks of 8 |
| Touching a knob | Selects the track |
| FUNC (one track) | Volume, pan, sends A-E of the selected track |
| Transport | Play, Stop, Record, Loop, Punch In, Punch Out. "Session Rec" = QuickPunch, "Re-enable Auto" = return to zero. Arrows = rewind / fast forward |

## Pan

On a stereo track the knob is a balance control. From hard left/right, turning right brings the left
side over while the right side stays put, and the other way round. If you've narrowed the two pans
in Pro Tools, the bridge roughly keeps that width and moves them together. `"balance": false` in
`config.json` goes back to controlling the left pan only. This needs the scripting API (`ptsl`).

HUI reports pan as one of 11 positions. When you stop turning, the bridge briefly holds HUI's
"fine" key (Pro Tools treats it as Command) so Pro Tools shows the real number, then nudges until it
matches the knob. A `~` in front of a value means it's an estimate.
Pans changed in Pro Tools itself come back in 11 steps, unless your Pro Tools version reports
exact pan through its scripting API.

## Limits

- In FUNC mode, automation moves only the send or pan touched last.
- Sends F-J and master-section controls aren't in HUI. PLUGIN mode is empty in this version.
- Meters stay dark while EUCON is on in Pro Tools.

## Trouble

If the Roto's screens look wrong, press **Refresh Roto** in the window.

The log is at `~/Library/Logs/Roto Bridge.log`. To see every MIDI message, quit the app
and run `bash run.sh --monitor` here. `bash run.sh calibrate` and `bash run.sh ports` also work.

Uninstall: turn off Start at Login, quit, then delete `~/Applications/Roto Bridge.app` and
`~/Library/Application Support/Roto Bridge`.

When reporting a problem, include the log. It contains your track names, so check it first.

## How it works

Pro Tools sees a Mackie HUI on a virtual MIDI port. The bridge translates between that and the Roto's
published SysEx API, and reads names, colours and track formats through Pro Tools' scripting API (PTSL).
`roto_protools.py` is the bridge, `menubar.py` is the app window around it.

Tests run against a simulated Pro Tools and a simulated Roto: `python3 -m pytest`.

## Credits

- [Melbourne Instruments](https://github.com/Melbourne-Instruments/roto_control) for publishing the Roto's API
- [py-ptsl](https://github.com/iluvcapra/py-ptsl) and [python-rtmidi](https://github.com/SpotlightKid/python-rtmidi)
- [swift-midi-controlsurfaces](https://github.com/orchetect/swift-midi-controlsurfaces), used to cross-check the HUI protocol

MIT license. Copyright (c) 2026 Safie Flato.
