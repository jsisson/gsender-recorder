#!/usr/bin/env python3
"""
gSender session recorder
------------------------
Watches gSender (1.6.x) over its local socket.io connection and, while a job
runs, records everything needed to review it later, in one folder per job:

  video.mkv            the webcam (plus its mic, if AUDIO_DEVICE is set)
  audio-<name>.flac    one lossless file per extra audio source (piezos, mics)
  accel-<name>.csv.gz  accelerometer samples (time, x, y, z), one file per sensor
  events.jsonl         every gSender event during the job: controller status,
                       lines sent and acknowledged, workflow changes
  gcode/<file>         the G-code that was loaded
  NOTES.md             your own notes about the job; write in it any time
  manifest.json        what was recorded, and when each stream started

  running -> start recording
  paused  -> keep recording (so you see what happened around a pause)
  idle    -> stop recording (after a short grace period)

Every stream's start time and every event carry wall-clock timestamps from
the Pi's clock, so they can be lined up afterwards.

Settings come from environment variables (see /etc/gsender-recorder.env),
all optional:

  STREAM_URL        record from a ustreamer MJPEG stream instead of opening the
                    camera directly, e.g. http://127.0.0.1:8080/stream
  GSENDER_URL       e.g. http://127.0.0.1:8000  (default: auto-detect gSender's port)
  VIDEO_DEVICE      default /dev/video0
  VIDEO_SIZE        default 1280x720
  VIDEO_FPS         default 30
  VIDEO_FORMAT      default mjpeg  (camera input format; MJPEG is copied, no re-encode)
  OUTPUT_DIR        default ~/cnc-videos
  KEEP_DAYS         delete sessions older than this; 0 = keep forever (default 14)
  STOP_GRACE_SEC    wait this long in idle before stopping (default 5)
  POST_ROLL_SEC     keep recording this long after the job ends (default 3)
  MAX_MINUTES       safety cap per recording; 0 = none (default 600)
  CAMERA_CONTROLS   v4l2 controls applied before each recording, comma-separated
                    and applied in order, e.g.
                    focus_automatic_continuous=0,focus_absolute=40
  AUDIO_DEVICE      the webcam mic, e.g. plughw:CARD=C920,DEV=0 (empty = none).
                    Recorded by its own ffmpeg to audio-webcam.flac, then
                    merged into video.mkv when the job ends. (Recording it in
                    the same ffmpeg as the video cost about a third of the
                    frames.)
  MERGE_WEBCAM_AUDIO 1 = after each job, copy the webcam mic's track into
                    video.mkv in the background, at low priority (default 1)
  AUDIO_BITRATE     no longer used
  AUDIO_SOURCES     extra audio sources, recorded losslessly to FLAC, one file
                    each, separated by ";"  (see "Audio sources" below)
  LOG_EVENTS        1 = write events.jsonl for each job (default 1)
  SKIP_EVENTS       gSender events left out of events.jsonl, comma-separated
                    (default Grbl:state, a duplicate of controller:state)
  DEBUG_EVENTS      1 = also print every gSender event to the log, all the
                    time, to see what gSender sends (default 0)
  ACCEL_SOURCES     accelerometers read through Klipper, separated by ";"
                    (see "Accelerometers" below)
  FFMPEG_INPUT      advanced: replace the whole video input section (for testing)

Audio sources
-------------
Each source is NAME=DEVICE, optionally followed by |ch=N and |rate=R:

  AUDIO_SOURCES="piezo=plughw:CARD=CODEC,DEV=0|ch=2; room=plughw:CARD=Mic,DEV=0|ch=1"

  NAME    becomes the file name: audio-piezo.flac
  DEVICE  an ALSA capture device; run  gsender_recorder.py --list-audio
  ch      channels to record (default 2)
  rate    sample rate in Hz (default 48000)

The same can be given on the command line, one --audio per source, which adds
to AUDIO_SOURCES:

  gsender_recorder.py --audio "piezo=plughw:CARD=CODEC,DEV=0|ch=2" \\
                      --audio "room=plughw:CARD=Mic,DEV=0|ch=1"

A device can only be opened by one recording at a time, so don't list the
webcam mic both here and in AUDIO_DEVICE.

Accelerometers
--------------
USB accelerometer boards (Mellow FLY, BTT, Fysetc ADXL345 USB) run Klipper
firmware, so a small Klipper service reads the sensor (install-accel.sh sets
it up) and this recorder streams samples from Klipper's API socket. Each
source is NAME=SOCKET, optionally followed by |sensor=S:

  ACCEL_SOURCES="spindle=/tmp/klippy_uds|sensor=adxl345"

  NAME    becomes the file name: accel-spindle.csv.gz
  SOCKET  Klipper's API socket (klippy.py -a ...); default /tmp/klippy_uds
  sensor  the sensor's name in Klipper's config: [adxl345] is "adxl345",
          [adxl345 spindle] is "spindle" (default adxl345)

Or one --accel per source on the command line. Each row of the file is
  t,x,y,z
with t in Unix seconds (the same clock as everything else) and x, y, z in
mm/s^2, in the sensor's axes as set by axes_map in Klipper's config.
Check the chain with  gsender_recorder.py --test-accel
"""

import argparse
import gzip
import json
import logging
import os
import re
import shlex
import select
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import socketio  # pip/apt: python-socketio (client), v5.x talks to socket.io v4

log = logging.getLogger("gsender-recorder")

# ---------------------------------------------------------------- config
def env(name, default):
    v = os.environ.get(name)
    return v if v not in (None, "") else default

GSENDER_URL = env("GSENDER_URL", None)
STREAM_URL = env("STREAM_URL", "")
VIDEO_DEVICE = env("VIDEO_DEVICE", "/dev/video0")
VIDEO_SIZE = env("VIDEO_SIZE", "1280x720")
VIDEO_FPS = env("VIDEO_FPS", "30")
VIDEO_FORMAT = env("VIDEO_FORMAT", "mjpeg")
OUTPUT_DIR = Path(os.path.expanduser(env("OUTPUT_DIR", "~/cnc-videos")))
KEEP_DAYS = float(env("KEEP_DAYS", "14"))
STOP_GRACE_SEC = float(env("STOP_GRACE_SEC", "5"))
POST_ROLL_SEC = float(env("POST_ROLL_SEC", "3"))
MAX_MINUTES = float(env("MAX_MINUTES", "600"))
FFMPEG_INPUT = env("FFMPEG_INPUT", None)
CAMERA_CONTROLS = env("CAMERA_CONTROLS", "")
AUDIO_DEVICE = env("AUDIO_DEVICE", "")
AUDIO_BITRATE = env("AUDIO_BITRATE", "128k")
AUDIO_SOURCES = env("AUDIO_SOURCES", "")
ACCEL_SOURCES = env("ACCEL_SOURCES", "")
MERGE_WEBCAM_AUDIO = env("MERGE_WEBCAM_AUDIO", "1") not in ("0", "false", "no")
COMPRESS_VIDEO = env("COMPRESS_VIDEO", "1") not in ("0", "false", "no")
KEEP_ORIGINAL_VIDEO = env("KEEP_ORIGINAL_VIDEO", "1") not in ("0", "false", "no")
VIDEO_CRF = env("VIDEO_CRF", "23")
LOG_EVENTS = env("LOG_EVENTS", "1") not in ("0", "false", "no")
DEBUG_EVENTS = env("DEBUG_EVENTS", "0") not in ("0", "false", "no")
# gSender sends each Grbl status report twice: as controller:state
# (["Grbl", {status...}]) and again as Grbl:state ({status...}). Keep one.
# SKIP_EVENTS=none keeps everything.
_skip = env("SKIP_EVENTS", "Grbl:state")
SKIP_EVENTS = set() if _skip.strip().lower() == "none" else {
    s.strip() for s in _skip.split(",") if s.strip()}

SCHEMA_VERSION = 1


def iso(t):
    return datetime.fromtimestamp(t, timezone.utc).isoformat(timespec="milliseconds")


def apply_camera_controls():
    """Set focus/exposure etc. Applied one at a time, in order, because some
    controls (focus_absolute) are ignored while their auto mode is still on."""
    for ctrl in [c.strip() for c in CAMERA_CONTROLS.split(",") if c.strip()]:
        r = subprocess.run(["v4l2-ctl", "-d", VIDEO_DEVICE, "-c", ctrl],
                           capture_output=True, text=True)
        if r.returncode != 0:
            log.warning("Could not set %s: %s", ctrl, (r.stderr or r.stdout).strip())


# ---------------------------------------------------------------- audio sources
class AudioSource:
    def __init__(self, name, device, channels=2, rate=48000):
        self.name, self.device = name, device
        self.channels, self.rate = int(channels), int(rate)

    def __repr__(self):
        return f"{self.name}={self.device} ({self.channels} ch, {self.rate} Hz)"


def parse_audio_sources(specs):
    """Parse 'name=device|ch=2|rate=48000' entries. Names must be unique;
    an entry without NAME= gets audio1, audio2, ..."""
    sources, used = [], set()
    for i, spec in enumerate([s.strip() for s in specs if s and s.strip()], 1):
        parts = [p.strip() for p in spec.split("|")]
        head, opts = parts[0], parts[1:]
        m = re.match(r"^([A-Za-z0-9_-]+)=(.+)$", head)
        # A bare ALSA name such as plughw:CARD=X,DEV=0 also contains '=', so only
        # treat the first word as a name when it has no ':' before the '='.
        if m and ":" not in m.group(1):
            name, device = m.group(1), m.group(2).strip()
        else:
            name, device = f"audio{i}", head
        if name in used:
            raise ValueError(f"audio source name '{name}' is used twice")
        used.add(name)
        kw = {}
        for o in opts:
            k, _, v = o.partition("=")
            k = k.strip().lower()
            if k in ("ch", "channels"):
                kw["channels"] = int(v)
            elif k in ("rate", "sample_rate"):
                kw["rate"] = int(v)
            elif k:
                raise ValueError(f"unknown audio option '{k}' in '{spec}'")
        sources.append(AudioSource(name, device, **kw))
    return sources


def list_audio_devices():
    """Print capture devices from `arecord -l` as ready-to-use device names."""
    try:
        out = subprocess.run(["arecord", "-l"], capture_output=True, text=True).stdout
    except FileNotFoundError:
        print("arecord not found: sudo apt-get install -y alsa-utils")
        return
    found = False
    for line in out.splitlines():
        m = re.match(r"card (\d+): (\S+) \[(.*?)\], device (\d+): .*?\[(.*?)\]", line)
        if m:
            found = True
            _, card_id, card_name, dev, _ = m.groups()
            print(f"  plughw:CARD={card_id},DEV={dev}    {card_name}")
    if not found:
        print("No audio capture devices found.")
    else:
        print("\nUse one with --audio \"NAME=DEVICE|ch=2\" or in AUDIO_SOURCES.")


# ---------------------------------------------------------------- accelerometers
KLIPPY_SOCKET = "/tmp/klippy_uds"


class AccelSource:
    def __init__(self, name, socket_path=KLIPPY_SOCKET, sensor="adxl345"):
        self.name, self.socket, self.sensor = name, socket_path, sensor

    def __repr__(self):
        return f"{self.name}={self.socket} (sensor {self.sensor})"


def parse_accel_sources(specs):
    """Parse 'name=/tmp/klippy_uds|sensor=adxl345' entries. A bare name
    ('spindle') uses the default socket."""
    sources, used = [], set()
    for i, spec in enumerate([s.strip() for s in specs if s and s.strip()], 1):
        parts = [p.strip() for p in spec.split("|")]
        head, opts = parts[0], parts[1:]
        name, _, sock = head.partition("=")
        if not re.match(r"^[A-Za-z0-9_-]+$", name):
            raise ValueError(f"accelerometer name '{name}' may only use letters, "
                             "digits, - and _")
        if name in used:
            raise ValueError(f"accelerometer name '{name}' is used twice")
        used.add(name)
        kw = {"socket_path": sock.strip() or KLIPPY_SOCKET}
        for o in opts:
            k, _, v = o.partition("=")
            k = k.strip().lower()
            if k == "sensor":
                kw["sensor"] = v.strip()
            elif k:
                raise ValueError(f"unknown accelerometer option '{k}' in '{spec}'")
        sources.append(AccelSource(name, **kw))
    return sources


def raw_to_wall_offset():
    """Klipper times its clock against CLOCK_MONOTONIC_RAW. Return the offset
    that turns that clock into wall-clock Unix time, as of now."""
    a = time.time()
    r = time.clock_gettime(time.CLOCK_MONOTONIC_RAW)
    b = time.time()
    return (a + b) / 2 - r


class KlippyClient:
    """Klipper's API: JSON messages over a Unix socket, each ended by 0x03."""

    def __init__(self, path, timeout=3.0):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(timeout)
        self.sock.connect(path)
        self.sock.setblocking(False)
        self.buf = b""
        self.next_id = 1

    def send(self, method, params=None):
        mid = self.next_id
        self.next_id += 1
        msg = {"id": mid, "method": method, "params": params or {}}
        self.sock.sendall(json.dumps(msg).encode() + b"\x03")
        return mid

    def read(self, timeout):
        """Return the messages that arrive within timeout seconds (maybe none)."""
        r, _, _ = select.select([self.sock], [], [], timeout)
        if not r:
            return []
        data = self.sock.recv(1 << 16)
        if not data:
            raise ConnectionError("Klipper closed the connection")
        self.buf += data
        *msgs, self.buf = self.buf.split(b"\x03")
        out = []
        for m in msgs:
            try:
                out.append(json.loads(m))
            except ValueError:
                log.debug("Bad message from Klipper: %r", m[:200])
        return out

    def call(self, method, params=None, timeout=3.0):
        """Send a request and wait for its answer (other messages are dropped)."""
        mid = self.send(method, params)
        end = time.time() + timeout
        while time.time() < end:
            for m in self.read(max(0.0, end - time.time())):
                if m.get("id") == mid:
                    if "error" in m:
                        raise RuntimeError(m["error"].get("message", m["error"]))
                    return m.get("result", {})
        raise TimeoutError(f"no answer from Klipper to {method}")

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


class AccelCapture:
    """Streams one sensor's samples from Klipper into accel-<name>.csv.gz.
    Klipper stamps samples in 'print time' (the board's clock); every few
    seconds we ask Klipper where print time stands against the host's
    monotonic clock and convert each sample to wall-clock time."""

    SYNC_EVERY = 5.0

    def __init__(self, src, path):
        self.src, self.path = src, path
        self.label, self.kind = f"accel-{src.name}", "accel"
        self.extra = {"name": src.name, "socket": src.socket, "sensor": src.sensor,
                      "columns": ["t", "x", "y", "z"], "units": "mm/s^2",
                      "time": "Unix seconds, same clock as the other streams"}
        self.spawned_at = None
        self.input_start = None
        self.last_sample = None
        self.samples = 0
        self.errors = 0
        self.overflows = 0
        self.offsets = []        # (wall time of sync, print->wall offset)
        self.error = None
        self._stop = threading.Event()
        self._thread = None

    def start(self):
        self.spawned_at = time.time()
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name=self.label)
        self._thread.start()

    def _sync(self, cl):
        res = cl.call("objects/query",
                      {"objects": {"toolhead": ["estimated_print_time"]}})
        ept = res["status"]["toolhead"]["estimated_print_time"]
        off = res["eventtime"] - ept + raw_to_wall_offset()
        self.offsets.append((round(time.time(), 3), off))
        return off

    def _run(self):
        try:
            cl = KlippyClient(self.src.socket)
        except OSError as e:
            self.error = f"cannot reach Klipper at {self.src.socket}: {e}"
            log.warning("%s: %s (is the cnc-accel service running?)",
                        self.label, self.error)
            return
        out = None
        try:
            off = self._sync(cl)
            sub = cl.send("adxl345/dump_adxl345",
                          {"sensor": self.src.sensor,
                           "response_template": {"stream": "accel"}})
            out = gzip.open(self.path, "wt", compresslevel=3, newline="")
            out.write("t,x,y,z\n")
            next_sync = time.time() + self.SYNC_EVERY
            sync_id = None
            while not self._stop.is_set():
                for m in cl.read(0.25):
                    if m.get("id") == sub:
                        if "error" in m:
                            raise RuntimeError(m["error"].get("message", m["error"]))
                        continue
                    if sync_id is not None and m.get("id") == sync_id:
                        sync_id = None
                        r = m.get("result")
                        if r:
                            ept = r["status"]["toolhead"]["estimated_print_time"]
                            off = r["eventtime"] - ept + raw_to_wall_offset()
                            self.offsets.append((round(time.time(), 3), off))
                        continue
                    p = m.get("params")
                    if m.get("stream") != "accel" or not p:
                        continue
                    rows = p.get("data") or []
                    self.errors = p.get("errors", self.errors)
                    self.overflows = p.get("overflows", self.overflows)
                    if rows:
                        lines = [f"{pt + off:.6f},{x},{y},{z}\n" for pt, x, y, z in rows]
                        out.write("".join(lines))
                        if self.input_start is None:
                            self.input_start = rows[0][0] + off
                        self.last_sample = rows[-1][0] + off
                        self.samples += len(rows)
                if time.time() >= next_sync and sync_id is None:
                    sync_id = cl.send("objects/query",
                                      {"objects": {"toolhead": ["estimated_print_time"]}})
                    next_sync = time.time() + self.SYNC_EVERY
        except Exception as e:
            self.error = str(e)
            log.warning("%s stopped: %s", self.label, e)
        finally:
            cl.close()        # closing the socket ends Klipper's measurement
            if out:
                out.close()

    @property
    def active(self):
        return self._thread is not None and self._thread.is_alive()

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)
        if self.samples == 0 and self.error is None and self._thread:
            self.error = "no samples arrived from Klipper"

    def describe(self, session_start):
        start = self.input_start
        d = {"id": self.label, "kind": self.kind, "file": self.path.name,
             "start_wall": round(start, 6) if start else None,
             "start_source": "klipper_clock" if start else None,
             "offset_ms": round((start - session_start) * 1000, 1) if start else None,
             "saved": self.samples > 0}
        d.update(self.extra)
        d["samples"] = self.samples
        if start and self.last_sample and self.last_sample > start:
            d["rate_hz"] = round((self.samples - 1) / (self.last_sample - start), 1)
        d["errors"] = self.errors
        d["overflows"] = self.overflows
        if len(self.offsets) > 1:
            offs = [o for _, o in self.offsets]
            d["clock_drift_ms"] = round((max(offs) - min(offs)) * 1000, 3)
        if self.error:
            d["error"] = self.error
        return d


def test_accel(sources, seconds=3.0):
    """Record a few seconds from each sensor and print what arrived."""
    import tempfile
    ok = True
    for src in sources:
        print(f"{src.name}: Klipper socket {src.socket}, sensor '{src.sensor}'")
        try:
            cl = KlippyClient(src.socket)
            info = cl.call("info")
            print(f"  Klipper {info.get('software_version', '?')}, "
                  f"state: {info.get('state', '?')}")
            if info.get("state") != "ready":
                print("  " + (info.get("state_message") or "").replace("\n", "\n  "))
                cl.close()
                ok = False
                continue
            cl.close()
        except Exception as e:
            print(f"  cannot reach Klipper: {e}")
            ok = False
            continue
        path = Path(tempfile.mkdtemp()) / "accel.csv.gz"
        cap = AccelCapture(src, path)
        cap.start()
        time.sleep(seconds)
        cap.stop()
        d = cap.describe(cap.spawned_at)
        if cap.error or not cap.samples:
            print(f"  problem: {cap.error}")
            ok = False
            continue
        cols = list(zip(*[[float(v) for v in ln.split(",")]
                          for ln in gzip.open(path, "rt").read().splitlines()[1:]]))
        lag = time.time() - cap.last_sample
        print(f"  {cap.samples} samples, {d.get('rate_hz')} Hz, "
              f"errors {cap.errors}, overflows {cap.overflows}")
        for axis, vals in zip("xyz", cols[1:]):
            mean = sum(vals) / len(vals)
            rms = (sum((v - mean) ** 2 for v in vals) / len(vals)) ** 0.5
            print(f"  {axis}: mean {mean / 9806.65:+.3f} g, vibration {rms:.0f} mm/s^2 RMS")
        print(f"  last sample {lag * 1000:.0f} ms before now (expect under 500)")
        print("  At rest, one axis should read about +/-1 g (gravity), the others near 0.")
    return ok


# ---------------------------------------------------------------- ffmpeg capture
class Capture:
    """One ffmpeg process. Reads ffmpeg's header to learn the exact wall-clock
    time its input started (ffmpeg prints 'start: <seconds>' for inputs with
    wall-clock timestamps, which ALSA and our video inputs have)."""

    def __init__(self, label, cmd, path, kind, extra=None):
        self.label, self.cmd, self.path, self.kind = label, cmd, path, kind
        self.extra = extra or {}
        self.proc = None
        self.spawned_at = None
        self.input_start = None
        self.error = None

    def start(self):
        log.debug("ffmpeg (%s): %s", self.label, " ".join(self.cmd))
        self.spawned_at = time.time()
        try:
            self.proc = subprocess.Popen(self.cmd, stdin=subprocess.PIPE,
                                         stderr=subprocess.PIPE, text=True,
                                         errors="replace")
        except OSError as e:
            self.error = str(e)
            log.error("Could not start %s: %s", self.label, e)
            return
        threading.Thread(target=self._read_stderr, daemon=True).start()

    def _read_stderr(self):
        in_input = False
        for line in self.proc.stderr:
            line = line.rstrip()
            if line.startswith("Input #0"):
                in_input = True
            elif line.startswith(("Input #", "Output #", "Stream mapping")):
                in_input = False
            m = re.search(r"\bstart: (\d+(?:\.\d+)?)", line) if in_input else None
            if m and self.input_start is None:
                v = float(m.group(1))
                # Only trust it if it looks like a wall-clock time near now.
                if abs(v - self.spawned_at) < 60:
                    self.input_start = v
                continue
            low = line.lower()
            if any(w in low for w in ("error", "invalid", "cannot", "no such",
                                      "failed", "busy", "denied")):
                if "non monotonically increasing dts" in low:
                    continue
                log.warning("%s: %s", self.label, line)
                if self.error is None:
                    self.error = line

    @property
    def active(self):
        return self.proc is not None and self.proc.poll() is None

    def stop(self):
        if self.proc is None:
            return
        if self.proc.poll() is None:
            try:
                self.proc.stdin.write("q")   # ffmpeg's clean shutdown
                self.proc.stdin.flush()
            except Exception:
                pass
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.send_signal(signal.SIGINT)
                try:
                    self.proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
        elif self.proc.returncode not in (0, 255) and self.error is None:
            self.error = f"ffmpeg exited with code {self.proc.returncode}"

    def describe(self, session_start):
        start = self.input_start or self.spawned_at
        d = {"id": self.label, "kind": self.kind, "file": self.path.name,
             "start_wall": round(start, 6) if start else None,
             "start_source": "ffmpeg_input" if self.input_start else "spawn_time",
             "offset_ms": round((start - session_start) * 1000, 1) if start else None,
             "saved": self.path.exists() and self.path.stat().st_size > 0}
        d.update(self.extra)
        if self.error:
            d["error"] = self.error
        return d


def video_command(path):
    if FFMPEG_INPUT:
        inp = shlex.split(FFMPEG_INPUT)
        codec = ["-c:v", "libx264", "-preset", "ultrafast"]
    else:
        # Wall-clock timestamps on both inputs keep sound and picture
        # lined up; bigger queues stop drops while ffmpeg starts.
        if STREAM_URL:
            # ustreamer owns the camera; read its MJPEG stream.
            # Frames are the camera's own JPEGs, copied untouched.
            inp = ["-thread_queue_size", "512",
                   "-use_wallclock_as_timestamps", "1",
                   "-f", "mpjpeg", "-reconnect", "1",
                   "-reconnect_streamed", "1", "-reconnect_delay_max", "5",
                   "-i", STREAM_URL]
            codec = ["-c:v", "copy"]
        else:
            inp = ["-thread_queue_size", "512",
                   "-use_wallclock_as_timestamps", "1",
                   "-f", "v4l2", "-input_format", VIDEO_FORMAT,
                   "-video_size", VIDEO_SIZE, "-framerate", str(VIDEO_FPS),
                   "-i", VIDEO_DEVICE]
            # MJPEG from the camera is stored as-is: almost no CPU on the Pi.
            # For a raw (yuyv422) camera, use hardware H.264 instead.
            codec = (["-c:v", "copy"] if VIDEO_FORMAT == "mjpeg"
                     else ["-c:v", "h264_v4l2m2m", "-b:v", "4M"])
    # Video only. The webcam mic is a separate capture (see Session.start):
    # in one process, waiting on audio made ffmpeg fall behind the camera.
    return (ffmpeg_base() + inp + codec + time_cap() + [str(path)])


def merge_webcam_audio(video, audio, offset_s):
    """Put the webcam mic's track into video.mkv after the job, lined up by
    the measured start times. Video and FLAC are copied, not re-encoded, so
    this takes seconds. Returns an error message or None."""
    tmp = video.with_name("video.merging.mkv")
    # Low CPU and disk priority, so a job that starts meanwhile isn't slowed.
    low = (["ionice", "-c", "3"] if shutil.which("ionice") else []) + ["nice", "-n", "19"]
    cmd = (low + ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
            "-i", str(video), "-itsoffset", f"{offset_s:.3f}", "-i", str(audio),
            "-map", "0:v", "-map", "1:a", "-c", "copy", str(tmp)])
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0 or not tmp.exists() or tmp.stat().st_size < video.stat().st_size // 2:
        try:
            tmp.unlink()
        except OSError:
            pass
        return (r.stderr or "merge failed").strip().splitlines()[-1] if (r.stderr or "").strip() else "merge failed"
    tmp.replace(video)
    return None


def audio_command(src, path):
    # ALSA input timestamps come from the wall clock, so ffmpeg's reported
    # input start is the moment the first samples arrived. FLAC is lossless:
    # nothing above what the interface captures is thrown away.
    inp = ["-thread_queue_size", "2048", "-f", "alsa",
           "-ac", str(src.channels), "-ar", str(src.rate), "-i", src.device]
    return ffmpeg_base() + inp + ["-c:a", "flac"] + time_cap() + [str(path)]


def ffmpeg_base():
    # 'info' prints the input header (with its start time); -nostats keeps the
    # progress line out of the log.
    return ["ffmpeg", "-hide_banner", "-nostats", "-loglevel", "info", "-y"]


def time_cap():
    return ["-t", str(int(MAX_MINUTES * 60))] if MAX_MINUTES > 0 else []


# ---------------------------------------------------------------- compression
def originals_dir():
    """Where original videos go once compressed: beside OUTPUT_DIR, so that
    copying a job folder doesn't copy them."""
    return OUTPUT_DIR.with_name(OUTPUT_DIR.name + "-originals")


def compress_command(src, dst):
    low = (["ionice", "-c", "3"] if shutil.which("ionice") else []) + ["nice", "-n", "19"]
    return low + [
        "ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
        "-i", str(src), "-map", "0:v:0", "-map", "0:a?",
        "-vf", "setpts=PTS-STARTPTS,scale=in_range=full:out_range=tv,format=yuv420p",
        # Keep each frame's own time: frames don't arrive evenly.
        "-fps_mode", "passthrough", "-enc_time_base", "1/1000",
        "-video_track_timescale", "1000",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", VIDEO_CRF,
        # A keyframe every second keeps seeking quick in the replay.
        "-force_key_frames", "expr:gte(t,n_forced)",
        "-c:a", "aac", "-b:a", AUDIO_BITRATE,
        "-movflags", "+faststart", "-f", "mp4", str(dst)]


def frame_count(path):
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0",
                        "-count_packets", "-show_entries", "stream=nb_read_packets",
                        "-of", "csv=p=0", str(path)], capture_output=True, text=True)
    try:
        return int(r.stdout.strip().strip(","))
    except ValueError:
        return None


def read_manifest(folder):
    try:
        return json.loads((folder / "manifest.json").read_text())
    except (OSError, ValueError):
        return None


def video_stream(manifest):
    return next((s for s in (manifest or {}).get("streams", [])
                 if s.get("id") == "video"), None)


def save_manifest(folder, manifest):
    tmp = folder / "manifest.json.tmp"
    tmp.write_text(json.dumps(manifest, indent=2))
    tmp.replace(folder / "manifest.json")


class Compressor:
    """Turns finished jobs' video.mkv (the camera's JPEGs) into video.mp4
    (H.264), one at a time. A job waiting to be converted says so in its
    manifest, so the work survives a restart. ffmpeg is suspended while a job
    records."""

    def __init__(self):
        self.queue = []
        self.wake = threading.Condition()
        self.paused = False
        self.stopping = False
        self.proc = None
        self.thread = None

    def start(self):
        try:
            waiting = sorted(d for d in OUTPUT_DIR.iterdir()
                             if d.is_dir() and not d.is_symlink()
                             and (video_stream(read_manifest(d)) or {}).get("compress") == "pending")
        except OSError:
            waiting = []
        for d in waiting:
            self.add(d)
        self.thread = threading.Thread(target=self._run, daemon=True, name="compress")
        self.thread.start()

    def add(self, folder):
        with self.wake:
            if folder not in self.queue:
                self.queue.append(folder)
            self.wake.notify_all()

    def _signal(self, sig):
        if self.proc is not None and self.proc.poll() is None:
            self.proc.send_signal(sig)

    def pause(self):
        with self.wake:
            self.paused = True
            self._signal(signal.SIGSTOP)

    def resume(self):
        with self.wake:
            self.paused = False
            self._signal(signal.SIGCONT)
            self.wake.notify_all()

    def stop(self):
        """Give up on the current conversion; its job stays pending."""
        with self.wake:
            self.stopping = True
            self._signal(signal.SIGKILL)
            self.wake.notify_all()
        if self.thread:
            self.thread.join(timeout=5)

    def _run(self):
        while True:
            with self.wake:
                while not self.stopping and (self.paused or not self.queue):
                    self.wake.wait()
                if self.stopping:
                    return
                folder = self.queue.pop(0)
            try:
                self.compress(folder)
            except Exception as e:  # one bad job must not stop the rest
                log.warning("Could not compress %s: %s", folder.name, e)

    def compress(self, folder):
        src, part, dst = folder / "video.mkv", folder / "video.mp4.part", folder / "video.mp4"
        if (video_stream(read_manifest(folder)) or {}).get("compress") != "pending":
            return
        if not src.exists():
            return
        log.info("Compressing %s", folder.name)
        began = time.time()
        with self.wake:
            if self.stopping:
                return
            self.proc = subprocess.Popen(compress_command(src, part), stdout=subprocess.DEVNULL,
                                         stderr=subprocess.PIPE, text=True, errors="replace")
            if self.paused:  # a job started just now
                self._signal(signal.SIGSTOP)
        _, err = self.proc.communicate()
        code, self.proc = self.proc.returncode, None
        # A service restart signals ffmpeg too: the job stays pending.
        if self.stopping or code < 0 or code == 255:
            part.unlink(missing_ok=True)
            return
        frames = frame_count(src)
        ok = code == 0 and frames is not None and frame_count(part) == frames
        manifest = read_manifest(folder)
        stream = video_stream(manifest)
        if stream is None:
            part.unlink(missing_ok=True)
            return
        if not ok:
            part.unlink(missing_ok=True)
            stream["compress"] = "failed"
            stream["compress_error"] = ((err or "").strip().splitlines() or
                                        ["the frame counts differ"])[-1]
            save_manifest(folder, manifest)
            log.warning("Could not compress %s, keeping video.mkv: %s",
                        folder.name, stream["compress_error"])
            return
        before, after = src.stat().st_size, part.stat().st_size
        part.replace(dst)
        stream.pop("compress", None)
        stream.update({"file": dst.name, "codec": "h264",
                       "original_bytes": before, "bytes": after})
        for other in manifest["streams"]:
            if other.get("merged_into") == src.name:
                other["merged_into"] = dst.name
        save_manifest(folder, manifest)
        if KEEP_ORIGINAL_VIDEO:
            originals_dir().mkdir(parents=True, exist_ok=True)
            shutil.move(str(src), str(originals_dir() / f"{folder.name}.mkv"))
        else:
            src.unlink()
        log.info("Compressed %s in %.0fs: %.0f MB to %.0f MB. Ready to copy.",
                 folder.name, time.time() - began, before / 1e6, after / 1e6)


# ---------------------------------------------------------------- notes
NOTES_FILE = "NOTES.md"
# Setup lines carried over from the previous job's notes, since they rarely
# change between jobs. The bit, router dial and G-code details change with
# each operation, so they start fresh.
CARRY_OVER = ("Material", "Workholding", "Gain")


def gcode_summary(gcode):
    """Comment lines from the G-code header that describe the job, such as
    MillMage's '; Pocket @ 2500 mm/min, 10000 RPMs' or a tool comment."""
    if not gcode:
        return []
    found = []
    for line in gcode.splitlines()[:400]:
        s = line.strip()
        text = s.lstrip(";").strip() if s.startswith(";") else (
            s[1:-1].strip() if s.startswith("(") and s.endswith(")") else "")
        low = text.lower()
        if text and any(k in low for k in ("rpm", "mm/min", "in/min", "tool", "bit", "stock", "@")):
            if text not in found:
                found.append(text)
        if len(found) >= 8:
            break
    return found


def previous_setup(current_dir):
    """Setup values from the most recent other job's NOTES.md."""
    try:
        others = sorted((d for d in OUTPUT_DIR.iterdir()
                         if d.is_dir() and d != current_dir and (d / NOTES_FILE).exists()),
                        key=lambda d: d.name, reverse=True)
    except OSError:
        return {}
    for d in others[:1]:
        vals = {}
        for line in (d / NOTES_FILE).read_text(errors="replace").splitlines():
            m = re.match(r"^- ([^:]+):\s*(.*)$", line.strip())
            if m and m.group(1).strip() in CARRY_OVER and m.group(2).strip():
                vals[m.group(1).strip()] = m.group(2).strip()
        return vals
    return {}


def write_notes(session):
    path = session.dir / NOTES_FILE
    if path.exists():          # never overwrite what you've written
        return
    job = session.job_name or "job"
    stem = Path(str(job)).stem
    # MillMage file names end in " - Tool N <name> (<part number>)".
    tool = stem.split(" - ", 1)[1].strip() if " - " in stem else ""
    prev = previous_setup(session.dir)
    started = datetime.fromtimestamp(session.started_at).strftime("%Y-%m-%d %H:%M:%S")
    lines = [f"# Notes: {stem}", "",
             f"Started {started} (Pi clock).", "",
             "## Setup", ""]
    lines += [f"- Bit: {tool}", "- Router dial: "]
    for key in CARRY_OVER:
        lines.append(f"- {key}: {prev.get(key, '')}")
    summary = gcode_summary(session.gcode)
    if summary:
        lines += ["", "## From the G-code", ""] + [f"- {s}" for s in summary]
    lines += ["", "## Observations", "",
              "Write each one with the time: clock time (14:53:20) or time into the job (2:10).",
              "", "- ", ""]
    text = "\n".join(lines)
    path.write_text(text)
    session.notes_initial = text


# ---------------------------------------------------------------- session
class Session:
    """One job: a folder holding video, audio, events, G-code and a manifest."""

    def __init__(self, job_name, gcode, audio_sources, record_video=True,
                 accel_sources=(), compressor=None):
        self.compressor = compressor
        stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        label = f"_{safe_name(job_name)}" if job_name else ""
        self.stamp = stamp
        self.dir = OUTPUT_DIR / f"{stamp}{label}"
        self.job_name = job_name
        self.job_name_source = "file:load" if job_name else None
        self.notes_initial = None
        self.old_link = None
        self.gcode = gcode
        self.audio_sources = audio_sources
        self.accel_sources = list(accel_sources)
        self.record_video = record_video
        self.captures = []
        self.events = None
        self.event_count = 0
        self.events_lock = threading.Lock()
        self.started_at = None
        self.ended_at = None

    def start(self):
        self.dir.mkdir(parents=True, exist_ok=True)
        self.started_at = time.time()
        if self.gcode:
            gdir = self.dir / "gcode"
            gdir.mkdir(exist_ok=True)
            fname = Path(str(self.job_name or "job.nc")).name
            (gdir / fname).write_text(self.gcode)
        try:
            write_notes(self)
        except OSError as e:
            log.warning("Could not create %s: %s", NOTES_FILE, e)
        if LOG_EVENTS:
            self.events = open(self.dir / "events.jsonl", "a", buffering=1)

        if self.record_video:
            if not FFMPEG_INPUT:
                apply_camera_controls()
            path = self.dir / "video.mkv"
            extra = {"source": STREAM_URL or VIDEO_DEVICE}
            self.captures.append(Capture("video", video_command(path), path,
                                         "video", extra))
            if AUDIO_DEVICE:
                cam = AudioSource("webcam", AUDIO_DEVICE, 2, 48000)
                apath = self.dir / "audio-webcam.flac"
                self.captures.append(Capture(
                    "audio-webcam", audio_command(cam, apath), apath, "audio",
                    {"name": "webcam", "device": AUDIO_DEVICE, "channels": 2,
                     "sample_rate": 48000, "merged_into": "video.mkv"}))
        for src in self.audio_sources:
            path = self.dir / f"audio-{src.name}.flac"
            self.captures.append(Capture(
                f"audio-{src.name}", audio_command(src, path), path, "audio",
                {"name": src.name, "device": src.device,
                 "channels": src.channels, "sample_rate": src.rate}))
        for src in self.accel_sources:
            self.captures.append(AccelCapture(src, self.dir / f"accel-{src.name}.csv.gz"))
        # Start everything as close together as possible.
        for c in self.captures:
            c.start()
        log.info("Recording session -> %s (%s)", self.dir,
                 ", ".join(c.label for c in self.captures) or "events only")
        self.write_manifest()

    def adopt_name(self, name):
        """Name a session that started without one. This happens when the
        recorder (re)started after the file was loaded in gSender, so it never
        saw file:load; gSender's sender:status still carries the file name.
        Renames the folder (open files keep writing) and refreshes NOTES.md if
        it hasn't been edited yet."""
        if self.job_name or not name:
            return
        self.job_name = name
        self.job_name_source = "sender:status"
        new_dir = OUTPUT_DIR / f"{self.stamp}_{safe_name(name)}"
        try:
            if not new_dir.exists():
                old_dir = self.dir
                os.rename(old_dir, new_dir)
                # ffmpeg may still be opening its output under the old name,
                # so point the old name at the new folder until the job ends.
                os.symlink(new_dir.name, old_dir)
                self.old_link = old_dir
                self.dir = new_dir
                for c in self.captures:
                    c.path = new_dir / c.path.name
        except OSError as e:
            log.warning("Could not rename session folder: %s", e)
        notes = self.dir / NOTES_FILE
        try:
            if self.notes_initial is not None and notes.read_text() == self.notes_initial:
                notes.unlink()
                write_notes(self)
        except OSError:
            pass
        log.info("Session named from gSender: %s (G-code text not available; "
                 "load the file in gSender after restarting the recorder to "
                 "capture it)", name)
        self.write_manifest()

    def log_event(self, name, args):
        if self.events is None:
            return
        rec = {"t": round(time.time(), 6), "event": name,
               "args": list(args) if len(args) != 1 else args[0]}
        try:
            line = json.dumps(rec, default=str, separators=(",", ":"))
        except (TypeError, ValueError):
            line = json.dumps({"t": rec["t"], "event": name, "args": repr(args)})
        with self.events_lock:
            if self.events:
                self.events.write(line + "\n")
                self.event_count += 1

    @property
    def active(self):
        return self.started_at is not None and self.ended_at is None

    def stop(self):
        for c in self.captures:
            c.stop()
        self.ended_at = time.time()
        if self.old_link is not None:
            try:
                if self.old_link.is_symlink():
                    self.old_link.unlink()
            except OSError:
                pass
        with self.events_lock:
            if self.events:
                self.events.close()
                self.events = None
        vid = next((c for c in self.captures if c.label == "video"), None)
        compress = bool(self.compressor and vid and vid.path.exists()
                        and vid.path.stat().st_size > 0)
        if compress:
            vid.extra["compress"] = "pending"
        self.write_manifest()

        def _finish():
            if MERGE_WEBCAM_AUDIO:
                self.merge_audio()
                self.write_manifest()
            if compress:  # after the merge, which rewrites video.mkv
                self.compressor.add(self.dir)
        threading.Thread(target=_finish, daemon=False).start()
        log.info("Saved session %s (%.0fs, %d events)", self.dir.name,
                 self.ended_at - self.started_at, self.event_count)
        for c in self.captures:
            if c.error:
                log.warning("  %s had a problem: %s", c.label, c.error)

    def merge_audio(self):
        vid = next((c for c in self.captures if c.label == "video"), None)
        aud = next((c for c in self.captures if c.label == "audio-webcam"), None)
        if not (vid and aud and vid.path.exists() and aud.path.exists()
                and aud.path.stat().st_size > 0):
            return
        v0 = vid.input_start or vid.spawned_at
        a0 = aud.input_start or aud.spawned_at
        t0 = time.time()
        err = merge_webcam_audio(vid.path, aud.path, a0 - v0)
        if err:
            log.warning("Could not merge the webcam mic into the video: %s", err)
            vid.extra["audio_merge_error"] = err
        else:
            vid.extra["audio"] = {"file": aud.path.name, "offset_s": round(a0 - v0, 3)}
            log.info("Merged the webcam mic into %s/video.mkv (%.0fs)",
                     self.dir.name, time.time() - t0)

    def write_manifest(self):
        m = {
            "schema": SCHEMA_VERSION,
            "recorder": "gsender-recorder",
            "host": os.uname().nodename,
            "job": self.job_name,
            "job_name_source": self.job_name_source,
            "gcode_file": f"gcode/{Path(str(self.job_name)).name}" if self.gcode else None,
            "clock": {"source": "wall", "note": "all times are Unix seconds from the Pi's clock"},
            "started_at": iso(self.started_at),
            "start_wall": round(self.started_at, 6),
            "ended_at": iso(self.ended_at) if self.ended_at else None,
            "duration_s": round(self.ended_at - self.started_at, 3) if self.ended_at else None,
            "complete": self.ended_at is not None,
            "streams": [c.describe(self.started_at) for c in self.captures],
            "events": {"file": "events.jsonl", "count": self.event_count} if LOG_EVENTS else None,
            "notes_file": NOTES_FILE,
        }
        tmp = self.dir / "manifest.json.tmp"
        tmp.write_text(json.dumps(m, indent=2))
        tmp.replace(self.dir / "manifest.json")


class Recorder:
    def __init__(self, audio_sources, accel_sources=()):
        self.audio_sources = audio_sources
        self.accel_sources = list(accel_sources)
        self.session = None
        self.lock = threading.Lock()
        self.compressor = Compressor() if COMPRESS_VIDEO else None

    @property
    def active(self):
        return self.session is not None and self.session.active

    def start(self, job_name=None, gcode=None):
        with self.lock:
            if self.active:
                return
            OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
            if self.compressor:  # the job being recorded comes first
                self.compressor.pause()
            self.session = Session(job_name, gcode, self.audio_sources,
                                   accel_sources=self.accel_sources,
                                   compressor=self.compressor)
            self.session.start()

    def log_event(self, name, args):
        s = self.session
        if s is not None and s.active:
            s.log_event(name, args)

    def adopt_name(self, name):
        s = self.session
        if s is not None and s.active and not s.job_name:
            with self.lock:
                s.adopt_name(name)

    def stop(self):
        with self.lock:
            if not self.active:
                return
            self.session.stop()
            if self.compressor:
                self.compressor.resume()
        cleanup_old()


def safe_name(name):
    stem = Path(str(name)).stem
    return re.sub(r"[^A-Za-z0-9._-]+", "-", stem).strip("-")[:60] or "job"


def cleanup_old():
    if KEEP_DAYS <= 0 or not OUTPUT_DIR.exists():
        return
    cutoff = time.time() - KEEP_DAYS * 86400
    for f in OUTPUT_DIR.iterdir():
        if f.is_symlink():
            continue
        try:
            old = f.stat().st_mtime < cutoff
            if f.is_dir() and old and (f / "manifest.json").exists():
                shutil.rmtree(f)
                log.info("Deleted old session %s", f.name)
            elif f.is_file() and f.suffix == ".mkv" and old:   # older layout
                f.unlink()
                log.info("Deleted old recording %s", f.name)
        except OSError:
            pass
    cleanup_originals(cutoff)


def cleanup_originals(cutoff):
    if not originals_dir().exists():
        return
    for f in originals_dir().glob("*.mkv"):
        try:
            if f.stat().st_mtime < cutoff:
                f.unlink()
                log.info("Deleted old original video %s", f.name)
        except OSError:
            pass


# ---------------------------------------------------------------- gSender discovery
def find_gsender_urls():
    """gSender desktop listens on a random localhost port unless Remote Mode
    is on. Find TCP ports owned by a gSender process."""
    if GSENDER_URL:
        return [GSENDER_URL]
    urls = []
    try:
        out = subprocess.run(["ss", "-ltnpH"], capture_output=True, text=True).stdout
    except FileNotFoundError:
        out = ""
    for line in out.splitlines():
        if "gsender" not in line.lower() and "sender" not in line.lower():
            continue
        m = re.search(r"\s(\S+):(\d+)\s", line)
        if not m:
            continue
        host, port = m.group(1), m.group(2)
        host = "127.0.0.1" if host in ("*", "0.0.0.0", "[::]", "::") else host.strip("[]")
        urls.append(f"http://{host}:{port}")
    return urls


def short(args, limit=200):
    try:
        s = json.dumps(args, default=str, separators=(",", ":"))
    except (TypeError, ValueError):
        s = repr(args)
    return s if len(s) <= limit else s[:limit] + f"... ({len(s)} chars)"


# ---------------------------------------------------------------- main loop
def main(audio_sources, debug_events, accel_sources=()):
    rec = Recorder(audio_sources, accel_sources)
    state = {"workflow": "idle", "job": None, "gcode": None, "port": None,
             "stop_timer": None}
    seen_events = {}

    if audio_sources:
        log.info("Audio sources: %s", "; ".join(map(repr, audio_sources)))
    if accel_sources:
        log.info("Accelerometers: %s", "; ".join(map(repr, accel_sources)))
    if debug_events:
        log.info("Debug: printing every gSender event")

    sio = socketio.Client(reconnection=True, reconnection_delay=2,
                          reconnection_delay_max=10, logger=False)

    def note(name, args):
        """Every event passes through here: into the job's events.jsonl while
        recording, and into the log when debugging."""
        if name == "file:load":
            # The G-code text is saved as its own file; keep events.jsonl small.
            args = [None] + list(args[1:]) if args else args
        if name not in SKIP_EVENTS:
            rec.log_event(name, args)
        if name == "sender:status" and args and isinstance(args[0], dict):
            fname = args[0].get("name")
            if fname:
                if not state["job"]:
                    state["job"] = fname
                rec.adopt_name(fname)
        if debug_events:
            seen_events[name] = seen_events.get(name, 0) + 1
            log.info("event %s %s", name, short(args))

    def cancel_stop():
        t = state["stop_timer"]
        if t:
            t.cancel()
            state["stop_timer"] = None

    def schedule_stop():
        cancel_stop()
        def _stop():
            state["stop_timer"] = None
            if state["workflow"] == "idle":
                if POST_ROLL_SEC > 0:
                    time.sleep(POST_ROLL_SEC)
                rec.stop()
        t = threading.Timer(STOP_GRACE_SEC, _stop)
        t.daemon = True
        state["stop_timer"] = t
        t.start()

    def attach(port):
        if port and port != state["port"]:
            log.info("Attaching to machine on %s", port)
            state["port"] = port
            sio.emit("addclient", port)

    @sio.event
    def connect():
        log.info("Connected to gSender")
        state["port"] = None
        sio.emit("list")

    @sio.event
    def disconnect():
        log.warning("Disconnected from gSender")
        state["port"] = None

    @sio.on("serialport:list")
    def on_list(*args):
        note("serialport:list", args)
        recognized, unrecognized, network = (list(args) + [None] * 3)[:3]
        for p in (recognized or []) + (unrecognized or []) + (network or []):
            if p and p.get("inuse"):
                attach(p.get("port"))
                return

    @sio.on("serialport:open")
    def on_open(*args):
        note("serialport:open", args)
        opts = args[0] if args else None
        if isinstance(opts, dict):
            attach(opts.get("port"))

    @sio.on("serialport:close")
    def on_close(*args):
        note("serialport:close", args)
        log.info("Machine disconnected")
        state["port"] = None

    @sio.on("file:load")
    def on_file(*args):
        gcode, _size, name = (list(args) + [None] * 3)[:3]
        state["job"] = name
        state["gcode"] = gcode if isinstance(gcode, str) else None
        note("file:load", args)
        log.info("File loaded: %s", name)

    @sio.on("workflow:state")
    def on_workflow(*args):
        new_state = args[0] if args else None
        if new_state == "running":
            # Open the session first so this event is its first line.
            cancel_stop()
            rec.start(state["job"], state["gcode"])
        note("workflow:state", args)
        if new_state == state["workflow"]:
            return
        log.info("Workflow: %s -> %s", state["workflow"], new_state)
        state["workflow"] = new_state
        if new_state == "idle":
            schedule_stop()
        # paused: keep recording

    @sio.on("job:start")
    def on_job_start(*args):
        cancel_stop()
        rec.start(state["job"], state["gcode"])
        note("job:start", args)

    # Everything else gSender sends (controller status, sender progress,
    # serial traffic...). Logged as-is, so nothing depends on guessing names.
    try:
        @sio.on("*")
        def on_any(event, *args):
            note(event, args)
    except Exception as e:  # very old python-socketio without catch-all
        log.warning("This python-socketio can't log all events (%s); "
                    "only job events will be recorded", e)

    def shutdown(*_):
        log.info("Shutting down")
        cancel_stop()
        rec.stop()
        if rec.compressor:
            rec.compressor.stop()
        if debug_events and seen_events:
            log.info("Events seen: %s", ", ".join(
                f"{k} x{v}" for k, v in sorted(seen_events.items())))
        try:
            sio.disconnect()
        except Exception:
            pass
        os._exit(0)

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)

    cleanup_old()
    if rec.compressor:
        rec.compressor.start()
    while True:
        if not sio.connected:
            for url in find_gsender_urls():
                try:
                    sio.connect(url, transports=["websocket", "polling"],
                                socketio_path="/socket.io", wait_timeout=5)
                    log.info("Using %s", url)
                    break
                except Exception as e:
                    log.debug("No gSender at %s (%s)", url, e)
            else:
                time.sleep(5)
                continue
        # Machine connected in gSender after we started? Ask again.
        if state["port"] is None and sio.connected:
            sio.emit("list")
        time.sleep(10)


def parse_args(argv):
    p = argparse.ArgumentParser(
        description="Record webcam, audio sources and gSender events for each CNC job.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Audio source format: NAME=DEVICE[|ch=N][|rate=R]\n"
               "  e.g. --audio \"piezo=plughw:CARD=CODEC,DEV=0|ch=2\"\n"
               "Settings not given here come from environment variables "
               "(/etc/gsender-recorder.env).")
    p.add_argument("--audio", action="append", default=[], metavar="SOURCE",
                   help="record an extra audio source to FLAC; repeat for more "
                        "(adds to AUDIO_SOURCES)")
    p.add_argument("--no-env-audio", action="store_true",
                   help="ignore AUDIO_SOURCES and use only --audio")
    p.add_argument("--accel", action="append", default=[], metavar="SOURCE",
                   help="record an accelerometer through Klipper; repeat for more "
                        "(adds to ACCEL_SOURCES), e.g. spindle=/tmp/klippy_uds|sensor=adxl345")
    p.add_argument("--no-env-accel", action="store_true",
                   help="ignore ACCEL_SOURCES and use only --accel")
    p.add_argument("--test-accel", action="store_true",
                   help="record 3 seconds from each accelerometer, print a summary and exit")
    p.add_argument("--list-audio", action="store_true",
                   help="list audio capture devices and exit")
    p.add_argument("--debug-events", action="store_true",
                   help="print every gSender event to the log (same as DEBUG_EVENTS=1)")
    p.add_argument("--apply-controls", action="store_true", help=argparse.SUPPRESS)
    return p.parse_args(argv)


if __name__ == "__main__":
    args = parse_args(sys.argv[1:])
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    if args.apply_controls:
        # Used by the camera-stream service at startup.
        apply_camera_controls()
        sys.exit(0)
    if args.list_audio:
        list_audio_devices()
        sys.exit(0)
    specs = [] if args.no_env_audio else AUDIO_SOURCES.split(";")
    try:
        sources = parse_audio_sources(specs + args.audio)
    except ValueError as e:
        sys.exit(f"Audio source problem: {e}")
    aspecs = [] if args.no_env_accel else ACCEL_SOURCES.split(";")
    try:
        accels = parse_accel_sources(aspecs + args.accel)
    except ValueError as e:
        sys.exit(f"Accelerometer problem: {e}")
    if args.test_accel:
        if not accels:
            accels = parse_accel_sources(["accel"])
        sys.exit(0 if test_accel(accels) else 1)
    main(sources, args.debug_events or DEBUG_EVENTS, accels)
