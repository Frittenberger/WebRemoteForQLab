# Web Remote for QLab

A browser remote for QLab 5. It runs on the Mac that runs QLab and serves a web
page. You can open it on any device with a modern browser: the same Mac, another
computer, a tablet or a phone on the same network. Nothing has to be installed
on that device, and the page adapts to its screen size.

It shows the active cue list with running times, the selected cue's notes and
its waveform, and has buttons for GO, STOP (selected cue), PANIC and
previous/next. A second page only shows the state, without any controls.

<img src="docs/screenshot.png" alt="Cue list with nested groups and many cue types, a running cue, notes and waveform" width="600">

## Requirements

- macOS with QLab 5
- OSC access enabled in QLab (Workspace Settings > Network)
- Python 3.9 or newer. No extra packages are needed.
- Optional: ffmpeg, for the waveforms of media files that macOS cannot read

## Start

Download `WebRemoteForQLab.py` from this page, open the Terminal in its folder
and run:

```
python3 WebRemoteForQLab.py
```

The page then opens in your browser. Press Ctrl+C in the Terminal to stop the
remote. QLab keeps running.

If the workspace has an OSC passcode, the page asks for it. Whoever enters it
first unlocks the workspace for all devices until the script stops. You can also
give it at the start:

```
python3 WebRemoteForQLab.py --qlab-passcode 1234
```

## Use it from other devices

```
python3 WebRemoteForQLab.py --host 0.0.0.0 --web-control-passcode <control passcode>
```

The Terminal then shows the addresses to open on the other devices:

| Page | Address |
|---|---|
| With controls | `http://<IP of the Mac>:8080/?passcode=<control passcode>` |
| Monitor | `http://<IP of the Mac>:8080/monitor` |

- **Without `--web-control-passcode`, anyone on the same network can fire cues.**
  It is separate from the passcode in QLab.
- The address with the passcode logs in by itself, so you can bookmark it. Anyone
  who has it can control the show. Without the passcode in the address, the page
  asks for it, and again after the script was restarted.
- The connection is not encrypted, so use a network you trust.
- The Mac's name ending in `.local` works instead of the IP address. Other names,
  such as public domain names, are refused, so that websites cannot reach the
  remote.
- On an iPhone or iPad, add the page to the Home Screen. It then opens without
  the address bar and has more room.

## Monitor page

<img src="docs/screenshot-monitor.png" alt="The monitor page on a phone, without controls" width="290">

`/monitor` shows the same page without any controls, for people who only need to
watch. It follows the cue selected in QLab. Tap another cue to see its notes and
waveform on that device only: nothing changes in QLab. "Follow QLab" goes back.

Anyone on the network can open it, unless you set a passcode for it:

```
python3 WebRemoteForQLab.py --host 0.0.0.0 --web-control-passcode <control passcode> --web-monitor-passcode <monitor passcode>
```

The address to share is then
`http://<IP of the Mac>:8080/monitor?passcode=<monitor passcode>`.

Always set a control passcode as well. Without one, anyone can open the page with
controls by removing `/monitor` from the address.

## Usage

### Cues and playback

- Tap a cue to select it. GO then starts this cue, as in QLab.
- STOP stops the selected cue. After GO, that is already the next one, so tap the
  playing cue first. Select the next cue again before the next GO.
- Seek: when switched on, tapping the waveform jumps the selected cue to that
  position, even while it is playing. Be careful with this during a show.
- Keyboard: Space = GO, Esc = PANIC, Up/Down = move the selection.
- If several workspaces or cue lists are open, choose one in the menus at the top.
  Choosing a cue list also switches it in QLab.

### View

- Tap the arrow next to a group's name to fold or unfold it. This does not change
  anything in QLab.
- Tap Duration, Pre-wait or Post-wait to switch between elapsed (>) and remaining
  (<) time, as in QLab.
- The bar at the bottom shows or hides notes and waveform, switches between dark
  and light mode and changes the page size. Pre-wait and post-wait get their own
  columns when there is enough room.
- The waveform is read from the cue's media file, so the files must be on the Mac
  that runs the script.

<img src="docs/screenshot-compact.png" alt="Compact view at 80% with a folded group, the workspace menu, pre-wait and post-wait columns, notes hidden and Seek switched on" width="600">

### Lock

The padlock in the bottom bar locks the controls on this device, also the
keyboard. You can still look at cues as on the monitor page, and choose another
workspace. The lock stays after a reload, but not after the script was restarted.

<img src="docs/screenshot-locked.png" alt="Phone with the controls locked" width="290">

## All options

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

`--help` shows this list in the Terminal.

## Disclaimer

This is an unofficial project. It is not affiliated with or endorsed by
Figure 53. QLab is a trademark of Figure 53.

## About this project

Most of this was written by Claude (Anthropic's AI assistant, using Claude
Code), including the code, the QLab OSC testing and this README. I described
what I needed, tested it with QLab and gave feedback.

## License

[MIT](LICENSE)
