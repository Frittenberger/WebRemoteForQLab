# Web Remote for QLab

A browser remote for QLab 5. It runs on the Mac that runs QLab and serves a web
page. You can open it on any device with a modern browser: the same Mac, another
computer, a tablet or a phone on the same network. Nothing has to be installed
on that device, and the page adapts to its screen size.

It shows the active cue list with running times, the selected cue's notes and
its waveform, and has buttons for GO, STOP (selected cue), PANIC and
previous/next.

<img src="docs/screenshot.png" alt="Cue list with nested groups and many cue types, a running cue, notes and waveform" width="600">

## Requirements

- macOS with QLab 5
- OSC access enabled in QLab (Workspace Settings > Network)
- Python 3.9 or newer. No extra packages are needed.
- For the remote: any device with a modern browser (macOS, Windows, Linux, iOS,
  iPadOS or Android)

## Start

```
python3 WebRemoteForQLab.py
```

The page http://127.0.0.1:8080 then opens in your browser. Add `--no-browser` if
you do not want that.

If the workspace has an OSC passcode, the page asks for it. Whoever enters it
first unlocks the workspace for all devices until the script stops. You can also
give it at the start:

```
python3 WebRemoteForQLab.py --qlab-passcode 1234
```

To use it from another device (tablet, phone or computer), start it on your Mac
with `--host 0.0.0.0` and open `http://<IP of the Mac>:8080` on that device. Anyone
on the same network can then fire cues, unless you set a passcode for the page:

```
python3 WebRemoteForQLab.py --host 0.0.0.0 --web-control-passcode <passcode>
```

Each browser then has to log in once, and again after the script is restarted.
To skip this, open the page with the passcode in the address and bookmark it:
`http://<IP of the Mac>:8080/?passcode=<passcode>`. The terminal shows this link at
the start. Anyone who has the link can control the show.

Instead of the IP address, the Mac's name ending in `.local` works too. Other names,
such as public domain names, are refused, so that websites cannot reach the remote.

This passcode is separate from the one in QLab. The connection is not encrypted,
so still use a network you trust.

To only watch the show, open `http://<IP of the Mac>:8080/monitor`. It shows the
same page without any controls, and it cannot control the show even with its
address changed. It shows the cue selected in QLab while "Follow QLab" is lit.
Tapping a cue, or that button, shows a cue's notes and waveform on that page
only, without moving QLab's selection or playhead. "Follow QLab" (or Esc) goes
back. It needs no passcode, unless you set one for it:

```
python3 WebRemoteForQLab.py --host 0.0.0.0 --web-control-passcode <passcode> --web-monitor-passcode <passcode>
```

Without `--web-control-passcode`, the page with controls stays open to everyone.

### All options

| Option | What it does | Default |
|---|---|---|
| `--host` | Address the web page listens on. `0.0.0.0` = whole network | `127.0.0.1` (this Mac only) |
| `--port` | Port of the web page | `8080` |
| `--web-control-passcode` | Passcode for the page with controls | none |
| `--web-monitor-passcode` | Passcode for `/monitor` | none |
| `--qlab-passcode` | OSC passcode of QLab, used for every workspace that has one | none, the page asks for it |
| `--qlab-host` | Machine that runs QLab | `127.0.0.1` (this Mac) |
| `--qlab-port` | OSC port of QLab | `53000` |
| `--no-browser` | Do not open the page in the browser at the start | off |

`--help` shows this list in the terminal.

## Usage

- Tap a cue to select it. GO then starts this cue, as in QLab.
- STOP stops the selected cue. After GO, that is already the next one, so tap the
  playing cue first. Select the next cue again before the next GO.
- Tap the arrow next to a group's name to fold or unfold it. This does not change
  anything in QLab.
- If several workspaces or cue lists are open, choose one in the menus at the top.
  Choosing a cue list also switches it in QLab.
- Seek: when switched on, tapping the waveform jumps the selected cue to that
  position, even while it is playing. Be careful with this during a show.
- The page fills the screen. Long cue lists and notes scroll inside their panels.
- The bar at the bottom also shows or hides notes and waveform, switches between
  dark and light mode and changes the page size. On a wide page or at a smaller
  size, pre-wait and post-wait get their own columns.
- Tap the arrow next to Duration, Pre-wait or Post-wait to switch between elapsed
  (>) and remaining (<) time, as in QLab.
- Keyboard: Space = GO, Esc = PANIC, Up/Down = move the selection.
- The padlock in the bottom bar locks the controls on this device, after a
  confirmation: no GO, STOP, PANIC, selection or cue list changes, also not from
  the keyboard. Choosing another workspace still works, as it only changes what
  the page shows. Tapping a cue then only shows its notes and waveform on this
  device, as on the monitor page, with "Follow QLab" to go back. Unlocking asks
  again and shows QLab's selection again. The lock stays after a reload, but not
  after the script was restarted.

<img src="docs/screenshot-compact.png" alt="Compact view at 80% with a folded group, the workspace menu, pre-wait and post-wait columns, notes hidden and Seek switched on" width="600">

<img src="docs/screenshot-locked.png" alt="Phone with the controls locked" width="290"> <img src="docs/screenshot-monitor.png" alt="The monitor page on a phone, without controls" width="290">

Left: controls locked. Right: the monitor page.

The waveform is read from the cue's media file, so the files must be on the
Mac that runs the script.

## Disclaimer

This is an unofficial project. It is not affiliated with or endorsed by
Figure 53. QLab is a trademark of Figure 53.

## About this project

Most of this was written by Claude (Anthropic's AI assistant, using Claude
Code), including the code, the QLab OSC testing and this README. I described
what I needed, tested it with QLab and gave feedback.
