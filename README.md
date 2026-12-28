# gSender Session Recorder

Records each CNC job that gSender (1.6.x) runs on a Raspberry Pi: the webcam, any number of extra audio sources (contact mics, audio interfaces, USB mics), a USB accelerometer, and gSender's own controller events, all stamped with the Pi's clock so they can be lined up afterwards. It also gives you a live camera preview you can watch at any time from any browser on your network.

You get one folder per job, named after the G-code file:

```
~/cnc-videos/2026-12-18_14-02-11_tray-pocket/
  video.mp4             webcam video, with the webcam mic's sound merged in
  audio-webcam.flac     the webcam mic on its own
  audio-piezo.flac      one lossless file per extra audio source
  audio-room.flac
  accel-spindle.csv.gz  accelerometer samples (optional)
  events.jsonl          every gSender event during the job, one per line
  gcode/tray-pocket.nc  the G-code that was loaded
  NOTES.md              your notes about the job
  manifest.json         what was recorded, and when each stream started
```

## How it works

Two services run on the Pi:

```
C920 webcam ──► cnc-camera (ustreamer)  ──► live preview in any browser
                    │
                    └──► gsender-recorder ──► one folder per job
audio sources ──────────────────┤   (video, FLAC audio, vibration, events, G-code)
accelerometer ─► cnc-accel ─────┤
gSender events ─────────────────┘
```

**`cnc-camera`** owns the webcam and serves its picture as an MJPEG stream. It passes the camera's own frames straight through without re-encoding, so 1080p costs almost no CPU. Because it's the only program that opens the camera, the preview and the recording no longer block each other.

**`gsender-recorder`** listens to gSender's job state over gSender's local socket.io connection:

| gSender state | Recorder action |
|---|---|
| `running` | Start recording |
| `paused` | Keep recording |
| `idle` | Stop recording a few seconds later |

While recording, it saves:

- **Video** with `ffmpeg`. The camera's frames are copied untouched.
- **The webcam mic**, if set, with its own `ffmpeg` to `audio-webcam.flac`. When the job ends, its track is copied into `video.mkv` in the background, lined up by the measured start times, so the video plays with sound; it is then [compressed](#smaller-video) to `video.mp4`. (Recording the mic in the same `ffmpeg` as the video made it fall behind the camera and drop about a third of the frames.)
- **Extra audio sources** with one `ffmpeg` each, losslessly to FLAC (see [Extra audio sources](#extra-audio-sources)).
- **Every gSender event** to `events.jsonl` (see [Controller events](#controller-events)).
- **The G-code** gSender loaded, and a **manifest** with the measured start time of every stream.

Nothing in gSender needs to change. No plugin, macro, or setting is required.

## Requirements

- Raspberry Pi OS (Bookworm or newer) running gSender 1.6.x
- A USB webcam that outputs MJPEG (the Logitech C920 does)
- Internet access during install, to pull packages with `apt`

## Install

Do all of this on the Pi, **as your normal user** (the one that runs gSender), not as root.

1. Install git if it isn't already there, then download this repository:

   ```bash
   sudo apt-get install -y git
   cd ~
   git clone https://github.com/jsisson/gsender-recorder.git
   cd gsender-recorder
   ```

2. Run the installer:

   ```bash
   bash install.sh
   ```

   Don't run it with `sudo`. The script calls `sudo` itself where it needs to and asks for your password. It uses your username to decide who the services run as and where videos are saved.

3. Double-click the **CNC Camera** icon on the desktop to check the live view, then start a job in gSender and check that a video appears in `~/cnc-videos`.

No reboot is needed. The installer adds you to the `video` and `audio` groups (camera and mic access) and then restarts the services, which pick up the new groups as they start. Your own terminal doesn't: if a command you type yourself, such as `v4l2-ctl` or `arecord`, says "Permission denied", log out and back in once.

The downloaded folder only holds the installer. After installing, the services run from `/opt/gsender-recorder/`, so you can keep the folder for updates or delete it.

## Update

```bash
cd ~/gsender-recorder
git pull
bash install.sh
```

If you deleted the folder, clone it again as in step 1.

The installer:

- installs `ffmpeg`, `v4l-utils`, `ustreamer`, and the Python socket.io client
- copies the script and the camera viewer page to `/opt/gsender-recorder/`
- creates the settings file `/etc/gsender-recorder.env`
- creates and starts the `cnc-camera` and `gsender-recorder` services, which start on boot
- adds a **CNC Camera** launcher to the Pi menu (Sound & Video) and the desktop

**Re-running the installer is safe.** Your existing settings, including your focus value, are kept. If you're upgrading from the earlier version, where settings lived inside the service file, they're moved into `/etc/gsender-recorder.env` automatically. Only settings that didn't exist before are added.

## Smaller video

The camera's frames are recorded untouched, which is cheap while cutting but large. After a job ends the recorder converts `video.mkv` to `video.mp4` (H.264), keeping each frame's time, and names the new file in `manifest.json`. On a Pi 5 a 2-minute job takes about a minute and a half, and the video shrinks to a few percent of its size.

- **Wait before copying a job.** While it is being converted the manifest's video stream says `"compress": "pending"`. The log says `Ready to copy` when it's done: `journalctl -u gsender-recorder -f`.
- A new job pauses the conversion, which carries on when the job ends, or after a restart.
- The original is only moved (or deleted) once the new file has the same number of frames. Originals are kept beside the job folders, in `cnc-videos-originals`, for `KEEP_DAYS`.
- `cncmon` needs to be new enough to read a job without converting it again.

## Live preview

### On the Pi: the CNC Camera icon

Double-click **CNC Camera** on the desktop, or find it in the menu under Sound & Video. It opens the camera in its own small window, with no tabs or address bar. Resize and move it like any window; the picture always scales to fit. Double-click the picture to go full screen, and again to come back.

The first time you double-click the desktop icon, the Pi may ask whether to execute the file. Choose **Execute**. To stop it asking, open the File Manager, go to Edit → Preferences, and tick "Don't ask options on launch executable file". You can also right-click **CNC Camera** in the menu and choose "Add to Desktop" or add it to the taskbar.

If Chromium asks to **unlock the keyring** when it opens, the camera won't load until you answer. Enter your login password once.

### From any device on your network

Open this in any browser, on a phone, tablet or laptop:

```
http://cnc.local:8080/
```

Replace `cnc` with your Pi's hostname, or use its IP address. The installer prints the exact address when it finishes.

The page fits the camera to the window in every browser, reconnects by itself if the camera service restarts, and goes full screen on double-click. It works whether or not a job is running, and any number of people can watch at once.

The bare stream is also available at `http://cnc.local:8080/stream`, for other apps that accept an MJPEG URL. When opened directly in a browser, some browsers, including Chromium on the Pi, show it at full size with scrollbars instead of fitting it to the window. Use the page above for viewing.

The camera is open to anyone on your local network, with no password. That's normal for a shop camera on a home network. Don't forward port 8080 on your router.

## Check your camera's modes

Confirm the camera supports the resolution and frame rate in the settings:

```bash
v4l2-ctl -d /dev/video0 --list-formats-ext
```

Look for a `1920x1080` line under `MJPG` and note the fps values listed for it.

## Lock the focus

Autofocus webcams tend to refocus on the gantry as it passes, so the picture pulses during a job. Find a fixed focus value once, while watching the live preview in a browser:

```bash
v4l2-ctl -d /dev/video0 -c focus_automatic_continuous=0
v4l2-ctl -d /dev/video0 -c focus_absolute=40    # try 0–250 in steps of 5
```

Higher numbers focus closer. When the workpiece looks sharp, put that number in `CAMERA_CONTROLS` in the settings file. The camera forgets these values on unplug or reboot, so they're applied when the camera service starts and again before every job.

## Audio

The C920's built-in mic is recorded alongside the video. Find your mic with:

```bash
arecord -l
```

`card 2: C920 [...]` becomes `plughw:CARD=C920,DEV=0`. Use the name rather than the number (`plughw:2,0`), because card numbers can change between reboots. Set `AUDIO_DEVICE=` (empty) to record video only. The live preview has no sound.

Expect the spindle and dust collector to dominate. It's good for hearing chatter or a dull bit, not for narration.

## Extra audio sources

For analysis you'll want better sound than the webcam mic: contact (piezo) mics on the machine through an audio interface, or extra USB mics. The recorder can record any number of ALSA capture devices at once, each to its own lossless FLAC file in the job's folder. FLAC keeps every detail the device captures, including high-frequency detail that matters for things like chatter.

List the devices the Pi can see:

```bash
python3 /opt/gsender-recorder/gsender_recorder.py --list-audio
```

```
  plughw:CARD=CODEC,DEV=0    USB Audio CODEC
  plughw:CARD=C920,DEV=0     HD Pro Webcam C920
```

Each source is written as `NAME=DEVICE`, optionally followed by `|ch=N` (channels, default 2) and `|rate=R` (sample rate, default 48000). The name becomes the file name: `audio-NAME.flac`.

**In the settings file** (for the service), separate sources with `;`:

```bash
AUDIO_SOURCES=piezo=plughw:CARD=CODEC,DEV=0|ch=2; room=plughw:CARD=Mic,DEV=0|ch=1
```

**On the command line**, one `--audio` per source. These are added to `AUDIO_SOURCES`; add `--no-env-audio` to use only the command line:

```bash
python3 /opt/gsender-recorder/gsender_recorder.py \
  --audio "piezo=plughw:CARD=CODEC,DEV=0|ch=2" \
  --audio "room=plughw:CARD=Mic,DEV=0|ch=1"
```

Quote each `--audio` value: the shell treats `|` as a pipe otherwise. Stop the service first (`sudo systemctl stop gsender-recorder`) when running it by hand, so two recorders don't fight over the devices.

Things to know:

- A Behringer UMC22 shows up as `CODEC` with 2 channels: input 1 (MIC/LINE) is the left channel, input 2 (INST) the right. A 4-input interface becomes `|ch=4`.
- A device can be opened by only one recording at a time. Don't list the webcam mic in both `AUDIO_DEVICE` and `AUDIO_SOURCES`.
- If one source fails to open (unplugged, busy), the others still record. The problem is written to the log and to that stream's `error` in `manifest.json`.

## Accelerometer

A USB accelerometer on the router mount records vibration at 3,200 samples a second, up to 1,600 Hz. That's enough to see the router's rotation (about 160–500 Hz across the dial) and most chatter. It works with the common ADXL345 USB boards sold for 3D printers: Mellow FLY ADXL345 USB, BTT ADXL345 V2.0 and Fysetc's Portable Input Shaper.

Those boards run Klipper firmware, so `install-accel.sh` sets up a small Klipper service, `cnc-accel`, that only reads the sensor. It has no printer and drives no motors. The recorder streams samples from Klipper's API socket into `accel-<name>.csv.gz` for each job.

### Set it up

1. Plug the board into the Pi and check it shows up as a Klipper board:

   ```bash
   ls -l /dev/serial/by-id/
   # usb-Klipper_rp2040_MELLOW-if00 -> ../../ttyACM0
   ```

2. Run the installer from the repo folder:

   ```bash
   bash install-accel.sh
   ```

   It installs Klipper in `~/klipper`, writes `~/cnc-accel.cfg` for the board it finds, starts the `cnc-accel` service, adds `ACCEL_SOURCES=spindle=/tmp/klippy_uds|sensor=adxl345` to the recorder's settings and ends with a 3-second test:

   ```
   spindle: Klipper socket /tmp/klippy_uds, sensor 'adxl345'
     Klipper v0.13.0-..., state: ready
     9600 samples, 3200.0 Hz, errors 0, overflows 0
     x: mean +0.012 g, vibration 41 mm/s^2 RMS
     y: mean -0.006 g, vibration 38 mm/s^2 RMS
     z: mean -0.998 g, vibration 52 mm/s^2 RMS
   ```

   At rest, the axis pointing up or down reads about ±1 g (gravity) and the others read near 0. Run the test again any time with `python3 /opt/gsender-recorder/gsender_recorder.py --test-accel`.

3. Mount the board rigidly on the router mount, near the spindle piezo: screws, or a printed case bolted on. Foam tape or a loose cable tie damps exactly the vibration you want to measure. Clamp the USB cable down so its weight doesn't shake the board.

4. Note the orientation. Either set `axes_map` in `~/cnc-accel.cfg` so the board's axes become the machine's (then `sudo systemctl restart cnc-accel`), or leave it and write the orientation in `NOTES.md`, for example "accel X = machine Y, accel Z = up".

### If Klipper won't talk to the board

The board's firmware has to match the Klipper version on the Pi. If `--test-accel` says Klipper isn't ready and `/tmp/cnc-accel.log` mentions a protocol or version mismatch, rebuild and flash the firmware:

```bash
sudo apt-get install -y gcc-arm-none-eabi libnewlib-arm-none-eabi
cd ~/klipper
make menuconfig
#   Micro-controller Architecture:  Raspberry Pi RP2040/RP235x
#   Processor model:                rp2040
#   Bootloader offset:              No bootloader
#   Communication interface:        USBSERIAL
make
sudo systemctl stop cnc-accel
# Unplug the board, hold its button, plug it back in, release the button
make flash FLASH_DEVICE=2e8a:0003
sudo systemctl start cnc-accel
```

The config uses software SPI, which works with older firmware such as the v0.12 that Mellow boards ship with. "Invalid adxl345 id" means the pins are wrong for your board; the config lists the common ones.

### The file

```
t,x,y,z
1797615435.523192,-36.505,-14.602,9784.747
1797615435.523504,-31.20,-12.48,9790.1
```

`t` is Unix seconds on the Pi's clock, the same clock as the video, audio and events. `x`, `y` and `z` are in mm/s² (9806.65 = 1 g), in the board's axes or as `axes_map` sets them. Klipper stamps each sample with the board's own clock. Every 5 seconds the recorder asks Klipper how that clock lines up with the Pi's and converts the samples, so they stay in step with the other streams. `manifest.json` records the measured sample rate, any dropped samples (`errors`, `overflows`) and how much that alignment moved during the job (`clock_drift_ms`). Expect a few MB per minute.

More than one sensor? Add a section such as `[adxl345 table]` to `~/cnc-accel.cfg` and list it as `table=/tmp/klippy_uds|sensor=table` in `ACCEL_SOURCES`, separated from the first by `;`.

**gSender and the board both use `/dev/ttyACM*`.** Klipper holds the accelerometer's port, so in gSender pick the CNC's port by its name, not by number, and make sure gSender isn't set to connect to `ttyACM0` automatically.

## Controller events

While a job runs, the recorder writes every socket.io event gSender sends to `events.jsonl`, one JSON object per line, each with a wall-clock time `t` (Unix seconds):

```json
{"t":1797615435.426485,"event":"controller:state","args":["Grbl",{"status":{"activeState":"Run","mpos":{"x":88.98,"y":91.4,"z":-6},"feedrate":1500}}]}
{"t":1797615435.427006,"event":"sender:status","args":{"sent":1452,"received":1449,"total":5210}}
```

That includes the controller's status reports (position, feed, spindle, state), gSender's count of lines sent and acknowledged, serial traffic and workflow changes. Together with the G-code file, this is what lets a review tool work out which line was actually cutting at any moment, and line it up with the video and audio. Events are logged as gSender sends them, without assuming their names, so nothing is lost if a gSender update renames one. The one exception: gSender sends every status report twice, as `controller:state` and again as `Grbl:state`, so `Grbl:state` is left out by default (set `SKIP_EVENTS=none` to keep it). `--debug-events` still shows both.

To see which events your gSender sends, and how often, turn on debug logging and watch the log while you jog or run a short job:

```bash
python3 /opt/gsender-recorder/gsender_recorder.py --debug-events
```

or set `DEBUG_EVENTS=1` in the settings file and restart the service. When it stops, it prints a count of every event seen. Set `LOG_EVENTS=0` to skip `events.jsonl`.

## Job notes

Each job folder starts with a `NOTES.md` for you to fill in, during the job or afterwards:

```markdown
# Notes: Tray 1 Rounded Pocket (rough) - Tool 1 Hardwood 34 Bowl New (W08001)

Started 2026-12-22 14:52:12 (Pi clock).

## Setup

- Bit: Tool 1 Hardwood 34 Bowl New (W08001)
- Router dial:
- Material: walnut
- Workholding: tape and CA
- Gain: INST 2 at 2 o'clock, MIC/LINE 1 at noon

## From the G-code

- Rounded Pocket Bowl Rough @ 2500 mm/min, 10000 RPMs

## Observations

Write each one with the time: clock time (14:53:20) or time into the job (2:10).

- 2:10 chatter on the long Y passes
```

- **Bit** comes from the G-code file name when it has MillMage's `... - Tool N <name>` ending.
- **Material, Workholding and Gain** are copied from the previous job's notes, since they rarely change between operations. **Router dial** starts empty each time, because it usually changes with the bit.
- **From the G-code** lists the header comments that mention feeds, speeds, tools or stock.
- The recorder only creates the file. It never changes it afterwards, so edit it whenever you like, even while the job is still recording.

Observations with times become the first tags for reviewing and training later, so jot down anything you see or hear: chatter, a tab vibrating, a fuzzy edge, a part shifting.

## Lining streams up

Each stream starts a fraction of a second apart. `manifest.json` records when each one actually started, read from ffmpeg (which timestamps ALSA audio and the video stream from the wall clock), so tools can line them up exactly:

```json
{"id": "audio-piezo", "file": "audio-piezo.flac", "start_wall": 1797615435.527167,
 "start_source": "ffmpeg_input", "offset_ms": 200.6, "channels": 2, "sample_rate": 48000}
```

`offset_ms` is the stream's start relative to the session's `start_wall`. Event times in `events.jsonl` use the same clock. Keep the Pi's clock synced (Raspberry Pi OS does this by default when it's online). A quick tap on the router mount at the start of a job shows up in the video, every audio file and the accelerometer at the same moment, which is a handy cross-check.

## Settings

All settings are in one file, shared by both services:

```bash
sudo nano /etc/gsender-recorder.env
```

Then apply them:

```bash
sudo systemctl restart cnc-camera gsender-recorder
```

| Setting | Default | Meaning |
|---|---|---|
| `VIDEO_DEVICE` | `/dev/video0` | Webcam device |
| `VIDEO_SIZE` | `1920x1080` | Resolution (must be a mode the camera supports) |
| `VIDEO_FPS` | `30` | Frame rate |
| `STREAM_PORT` | `8080` | Port for the live preview |
| `STREAM_URL` | `http://127.0.0.1:8080/stream` | Where the recorder reads video from. Change the port if you change `STREAM_PORT`. Remove the line to have the recorder open the camera directly; the preview then can't run during jobs |
| `OUTPUT_DIR` | `~/cnc-videos` | Where job folders are saved |
| `CAMERA_CONTROLS` | `exposure_dynamic_framerate=0,focus_automatic_continuous=0,focus_absolute=0` | Webcam controls, comma-separated, applied in order. List yours with `v4l2-ctl -d /dev/video0 --list-ctrls` |
| `AUDIO_DEVICE` | `plughw:CARD=C920,DEV=0` | Webcam mic, recorded to `audio-webcam.flac`; empty for none |
| `MERGE_WEBCAM_AUDIO` | `1` | After each job, copy the webcam mic's track into `video.mkv` (background, low priority); `0` to skip |
| `COMPRESS_VIDEO` | `1` | After each job, turn `video.mkv` into a much smaller `video.mp4`; see [Smaller video](#smaller-video); `0` to skip |
| `KEEP_ORIGINAL_VIDEO` | `1` | Move the original to `<OUTPUT_DIR>-originals` once compressed; `0` deletes it |
| `VIDEO_CRF` | `23` | H.264 quality: lower is better and larger |
| `AUDIO_SOURCES` | empty | Extra audio sources, recorded to FLAC; see [Extra audio sources](#extra-audio-sources) |
| `ACCEL_SOURCES` | empty | Accelerometers read through Klipper, e.g. `spindle=/tmp/klippy_uds\|sensor=adxl345`; see [Accelerometer](#accelerometer) |
| `LOG_EVENTS` | `1` | Write gSender's events to `events.jsonl`; `0` to skip |
| `SKIP_EVENTS` | `Grbl:state` | Events left out of `events.jsonl`, comma-separated; `none` keeps all |
| `DEBUG_EVENTS` | `0` | `1` prints every gSender event to the log, all the time |
| `KEEP_DAYS` | `14` | Delete job folders older than this; `0` keeps everything |
| `STOP_GRACE_SEC` | `5` | How long gSender must stay idle before stopping |
| `POST_ROLL_SEC` | `3` | Extra seconds recorded after the job ends |
| `MAX_MINUTES` | `600` | Safety cap per recording; `0` means no cap |
| `GSENDER_URL` | auto-detect | Set only if gSender's Remote Mode is on with a fixed port, e.g. `http://127.0.0.1:8000` |

**Disk space:** 1080p MJPEG is roughly 15–25 GB per hour of cutting. Each 2-channel FLAC source adds roughly 0.5–1 GB per hour; events add a few MB. Lower `KEEP_DAYS`, or point `OUTPUT_DIR` at a USB SSD, if the SD card fills up.

## Using it

Load a file in gSender and start the job. That's it.

Watch what the recorder is doing:

```bash
journalctl -u gsender-recorder -f
```

A normal job looks like this in the log:

```
Connected to gSender
Attaching to machine on /dev/ttyACM0
File loaded: tray-pocket.nc
Workflow: idle -> running
Recording session -> /home/pi/cnc-videos/2026-10-20_18-56-39_tray-pocket (video, audio-piezo)
Workflow: running -> idle
Saved session 2026-10-20_18-56-39_tray-pocket (2412s, 48211 events)
```

Video files are `.mkv`, so a recording stays playable even if the Pi loses power mid-job. VLC plays them directly. To convert one to `.mp4` without re-encoding:

```bash
ffmpeg -i input.mkv -c copy output.mp4
```

## Troubleshooting

**Preview page doesn't load.** On the Pi, check for a hidden "Unlock keyring" window first. Check the camera service with `journalctl -u cnc-camera -f`. "Device or resource busy" means another program has the camera open. Close ffplay, VLC or guvcview; ustreamer must be the only program using it. An error about the resolution or format means `VIDEO_SIZE`/`VIDEO_FPS` don't match a mode the camera offers in MJPEG.

**Focus or exposure settings don't stick.** Look for "Could not set ..." in either service's log. The control name is probably misspelled; compare with `v4l2-ctl --list-ctrls`.

**Never says "Connected to gSender".** gSender must be open. Desktop gSender uses a random port each launch, and the recorder finds it by looking for a listening process with "sender" in its name. If that fails, turn on Remote Mode in gSender with a fixed port and set `GSENDER_URL`.

**Connects but never "Attaching to machine".** Connect to the CNC in gSender first. The recorder re-checks every 10 seconds.

**Recording starts, but the file is empty or ffmpeg errors.** Make sure the preview works. The recorder reads the same stream, so if the preview is broken, recording is too.

**No sound in the recording.** Check the log for an ALSA error. Make sure `AUDIO_DEVICE` matches `arecord -l`, and test with `arecord -D plughw:CARD=C920,DEV=0 -d 5 -f cd test.wav`.

**An extra audio source is missing or empty.** Check the log and that stream's `error` in `manifest.json`. "Device or resource busy" means another program has it open, often because the same device is also in `AUDIO_DEVICE`. Test the device on its own with `arecord -D plughw:CARD=CODEC,DEV=0 -c 2 -r 48000 -f S16_LE -d 5 test.wav`. If it refuses the channel count or rate, change `|ch=` or `|rate=` to match.

**A job folder has no `gcode/` folder.** The recorder gets the G-code when you load a file in gSender. If the recorder (re)started after the file was already loaded, for example after `bash install.sh`, it missed that moment. The session still gets the right name from gSender's status messages, but not the G-code text. Load the file again in gSender after restarting the recorder.

**No `accel-*.csv.gz` in a job folder.** Check that stream's `error` in `manifest.json` and run `python3 /opt/gsender-recorder/gsender_recorder.py --test-accel`. "cannot reach Klipper" means the `cnc-accel` service isn't running: `sudo systemctl status cnc-accel` and `tail -n 40 /tmp/cnc-accel.log`. "Unknown sensor" means the `sensor=` name doesn't match a section in `~/cnc-accel.cfg`. See also [If Klipper won't talk to the board](#if-klipper-wont-talk-to-the-board).

**`events.jsonl` is missing or has no status lines.** Run with `--debug-events` and check that events appear while gSender is connected to the machine. If you see none, the recorder isn't attached to the machine (see above).

**"Permission denied" on `/dev/video0` or the mic.** In a service log, restart the services so they pick up the `video` and `audio` groups: `sudo systemctl restart cnc-camera gsender-recorder`. For a command you typed yourself, log out and back in once so your terminal session gets the groups too.

## Uninstall

```bash
sudo systemctl disable --now gsender-recorder cnc-camera
sudo rm /etc/systemd/system/gsender-recorder.service /etc/systemd/system/cnc-camera.service
sudo rm -r /opt/gsender-recorder
sudo rm /etc/gsender-recorder.env
rm -f ~/.local/share/applications/cnc-camera.desktop ~/Desktop/cnc-camera.desktop
sudo systemctl daemon-reload
rm -rf ~/gsender-recorder
```

To remove the accelerometer service too:

```bash
sudo systemctl disable --now cnc-accel
sudo rm /etc/systemd/system/cnc-accel.service
rm -rf ~/klipper ~/klippy-env ~/cnc-accel.cfg
```

Your job folders in `~/cnc-videos` are left in place.

## Notes

- Built and tested against gSender 1.6.3's socket events. gSender 1.7+ adds a plugin system and may change these events, so re-check after upgrading.
- The recorder only listens. It never sends commands to the machine.
- Older versions saved one `.mkv` per job directly in `OUTPUT_DIR`. Those files are still cleaned up after `KEEP_DAYS`; new jobs get a folder each.
- This is an independent project, not affiliated with or endorsed by Sienci Labs. It contains no gSender code; it only listens to gSender's local socket events.

## License

MIT. See [LICENSE](LICENSE).
