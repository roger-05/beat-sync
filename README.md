# Beat Sync

A desktop overlay that shows a dancing GIF and plays it in time with whatever music your computer is playing. It listens to your system audio, detects the tempo, and speeds the GIF up or slows it down to match.

- Drop in your own GIFs (usually transparent)(or use mine) and pick one as the overlay.
- Transparent, always-on-top, click-through window that you can **drag anywhere** when you need to.
- Idle when nothing is playing: the overlay hides and its timers stop.

Linux (PipeWire / PulseAudio) is supported AS OF NOW. Packaged releases and Windows support are planned, see [Roadmap](#roadmap).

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

### Moving the overlay

The overlay is click-through by default, so it never gets in your way. To reposition it:

1. Tick **Move mode** in the settings window (or **Move overlay** in the tray menu). The overlay appears with a dashed blue outline, even if no music is playing. While Move mode is on, the overlay can be clicked and focused; it goes back to click-through when you untick it.
2. Drag it with the left mouse button. It stays at least partly on screen, so you can't lose it.
3. Untick Move mode. The position is saved and restored on the next start.

Choosing a corner from the **Position** list resets it.

### DVD-logo bounce

Choose **Bounce (DVD logo)** as the position and the GIF glides across the monitor at a constant speed and bounces off the edges, like the old DVD screensaver. The direction is random, so it doesn't repeat the same path. It pauses while Move mode is on, and dragging it to a spot ends the bounce. Set the speed with **Bounce speed**.

On Hyprland the bounce moves a real window through Hyprland's IPC. When it starts, it waits for Hyprland to know about the overlay, makes it floating if it is tiled, and from then on uses Hyprland's own coordinates and monitor layout (the monitor the window is on) for the whole run. If Hyprland never lists the overlay (for example with **Bypass window manager**), or keeps rejecting moves, it switches to plain window moves using Qt's coordinates instead. It never mixes the two, which is what could throw the window off-screen.

Hyprland's move animation can make the bounce look laggy. Add `no_anim` to the window rule, or use **Bypass window manager**, for smooth motion.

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

## BPM detection

The detector is written in numpy and runs about 0.4% of one CPU core.

1. Audio is captured as 22.05 kHz mono and turned into a spectrogram (46 ms windows every 11.6 ms), grouped into 24 mel bands and log-compressed.
2. Positive changes between frames (spectral flux, SuperFlux style) give an *onset strength* signal for four frequency groups from bass to treble. Each group is analysed separately, so hi-hats cannot drown out the kick drum.
3. Every 0.5 s, the autocorrelation of the last 8 seconds (recent audio weighted more) is combined over all groups. Each candidate tempo is scored by comb-summing the autocorrelation at 1, 2, 3 and 4 beat periods, which gives much finer resolution than a single peak. A parabolic fit refines the peak to well under 1 BPM.
4. A confidence check rejects unclear results, so music without a beat (noise, sustained pads) doesn't produce a made-up tempo. The overlay keeps the last good value through short breakdowns, and drops it after 20 s without a confident beat.
5. Smoothing: the first confident estimate is used immediately; small changes are followed smoothly; a large change must be seen three times in a row (1.5 s) before it is accepted, which is how a song change is picked up.

Compared with the previous aubio-based version, the first reading now appears about **3 seconds** after music starts instead of roughly 9 or more.

Measured on synthetic test tracks (kick, snare, hi-hats, bass, pads, reverb; 62-185 BPM, with swing, quiet and dry mixes):

| | Result |
|---|---|
| First reading after music starts | about 3 s |
| Typical error | 0.05-0.3% (well under 1 BPM) |
| Gapless tempo change (e.g. 120 → 150 BPM) | locked on after about 4-5 s |
| New song after silence | about 3 s |
| Device change (e.g. Bluetooth headphones) | follows automatically within about 3 s |

These numbers come from synthetic audio, which is cleaner than real music. Real recordings with weak drums, heavy syncopation or tempo changes will be less precise.

Tempos are folded into roughly 80-160 BPM (with a 3% margin at each end), so a 70 BPM song is read as 140. When a result is an exact 2x or 0.5x of the current value, the detector keeps the current octave so the detected BPM stays stable near the edges.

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
- A WASAPI loopback capture class for Windows (`parec` doesn't exist there). On Windows the `xcb` override and the Hyprland helper are skipped automatically, but overlay behavior there has not been tested.
- Move the modules into a proper Python package (`beat_sync/`) with a `pyproject.toml` and entry point. The current flat layout is fine for running from source but would put generic module names like `main` and `gui` into site-packages.
- A desktop entry, icon, and the packaging recipes (`PKGBUILD`, PyInstaller spec).
