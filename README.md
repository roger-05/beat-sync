# Beat Sync

A desktop overlay that syncs a gif to currently playing audio. 
It listens to your system audio, detects the bpm, and speeds up / slows down gif playback rate.

- Drop in your own gifs (usually transparent)(or use mine) and pick one as the overlay.
- Transparent, always-on-top, click-through window that you can **drag anywhere** when you need to.
- Idle when nothing is playing: the overlay hides and its timers stop.

Only Linux (PipeWire / PulseAudio) is supported AS OF NOW. 
Packaged releases and Windows support are planned.

## Requirements

- Linux with PipeWire + `pipewire-pulse` (or PulseAudio). This provides `pactl` and `parec` through `libpulse`.
- Python 3.10+
- An X11 session or XWayland. On Linux the app always runs Qt on the `xcb` backend (overriding any global `QT_QPA_PLATFORM`), because native Wayland ignores always-on-top, click-through and window positioning. Set `BEAT_SYNC_QPA` to use another backend (`BPM_DANCER_QPA` is also accepted for compatibility).

## Install

```bash
git clone https://github.com/roger-05/beat-sync.git
cd beat-sync
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
```

## Usage

```
python main.py                  # settings window + tray icon
python main.py --minimized      # start in the tray
python main.py --fake-bpm 128   # no audio capture, for testing
python main.py --stats          # print CPU and memory use every 5 s (Linux)
python main.py --gifs-dir DIR   # use another GIF folder

python bpm_detector.py          # test BPM detection on its own
python bpm_detector.py --list   # list audio sources
python overlay.py my.gif --rate 1.5 --drag   # test the overlay on its own (or --pos bounce)
BEAT_SYNC_DEBUG=1 python main.py             # print drag / Hyprland debug output
```

# Demo


https://github.com/user-attachments/assets/5742d1f1-8450-4341-bbd4-63491e1f7c07


### Settings window

| Setting | Description |
|---|---|
| GIF list | Available GIFs with thumbnails. Selecting one makes it the overlay. |
| Add GIF / Open folder | Copies a GIF into the GIF folder, or opens that folder. |
| Override detected BPM | When ticked, the GIF dances at the playback speed derived from the **Custom BPM** (Custom BPM / 120). When off, it follows the detected audio BPM (detected BPM / 120). |
| Custom BPM | The BPM used while the override is on. |
| Show overlay | Master switch (also in the tray menu). |
| Always show | Keeps the overlay visible at a fixed 1x preview when silent. Handy while adjusting. |
| Move mode | Lets you drag the overlay (see below). Also in the tray menu. |
| Opacity | Slider, with Translucent (60%) and Opaque (100%) shortcuts. |
| Height | Overlay height in pixels. Smaller values use less memory. |
| Position / Monitor | A screen corner, the center, or **Bounce (DVD logo)**, on the chosen monitor. Shows "Custom (dragged)" after you move it by hand. |
| Bounce speed | Speed of the DVD-logo bounce in pixels per second. |
| Bypass window manager | Makes the overlay an override-redirect window that the compositor leaves alone. |
| Audio source | Automatic (follows the default output) or a specific `.monitor` source. |

Closing the settings window hides it to the tray. Without a system tray, closing it quits the program.

## Hyprland

The overlay is an XWayland window. Dragging and bouncing move a real window, so it has to be **floating** (or unmanaged). There are two ways to get that:

**Option A: window rule (recommended).** The title is always `beat-sync-overlay`. For Hyprland 0.55+ (Lua configuration):

```lua
hl.window_rule({
    name = "beat-sync-overlay",
    match = { title = "^beat-sync-overlay$" },
    float = true,
    pin = true,
    no_initial_focus = true,
    no_anim = true,
    border_size = 0,
})
```

**Option B: no config.** Enable **Bypass window manager** in the settings. The overlay becomes an override-redirect window, which Hyprland doesn't tile or animate.

### Tuning

All constants are at the top of `bpm_detector.py`: `BPM_LO` / `BPM_HI` (tempo range), `WIN_MAX_SEC` (longer = steadier, shorter = reacts faster), `WIN_MIN_SEC` (how soon the first value appears), `RECENCY_TAPER`, `MIN_CONFIDENCE`, `SMOOTH_ALPHA`.

## Troubleshooting

| Problem | What to check |
|---|---|
| `pactl/parec not found` | Install `libpulse` (and `pipewire-pulse` if you use PipeWire). |
| Status stays at "Listening..." | Run `python bpm_detector.py --list`, then try the source explicitly with `--source NAME.monitor` or pick it in the settings. |
| Overlay can't be dragged on Hyprland | See [Hyprland](#hyprland). It must be floating or bypass the window manager; use `BEAT_SYNC_DEBUG=1` to see what happens. |
| GIF follows the music, not my BPM | Tick **Override detected BPM**. Without it the custom BPM is ignored. |
| Overlay is in the wrong place or on the wrong monitor | Choose a corner and a monitor in the settings, or use Move mode. |
| Speed looks wrong | Enable **Override detected BPM** and adjust **Custom BPM**. |
| Output device changed | Automatic mode follows the default output by itself. If a specific source was chosen, press **Refresh** or pick another. |

## Known limitations

- Always-on-top behavior depends on the compositor.
- Linux only for now.


| File | Purpose |
|---|---|
| `bpm_detector.py` | Audio capture (`ParecCapture`), the `BpmTracker` algorithm, background thread with auto-reconnect |
| `overlay.py` | Overlay window, GIF decoding (done in a background thread), drag handling |
| `main.py` | Controller, settings, tray icon, command line |
| `gui.py` | Settings window |
| `compat.py` | Platform differences: Qt backend, config/data folders, Hyprland IPC client |

Settings and GIFs use `beat-sync` folders under the platform's standard config and data locations for new installations. Existing `bpm-dancer` folders continue to be used when the corresponding `beat-sync` folder does not yet exist. The old `BPM_DANCER_QPA` and `BPM_DANCER_DEBUG` environment variables remain supported.

## Roadmap

- Packaged releases are planned: an AUR package and AppImage for Linux, and an executable for Windows.

