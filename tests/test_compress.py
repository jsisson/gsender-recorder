"""Compressing finished jobs. Needs ffmpeg with libx264:  python3 -m unittest discover tests"""
import json
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path

sys.modules.setdefault("socketio", types.ModuleType("socketio"))  # not used here
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import gsender_recorder as rec  # noqa: E402


def make_job(root, name="job", seconds=2, broken=False):
    folder = root / name
    folder.mkdir(parents=True)
    video = folder / "video.mkv"
    if broken:
        video.write_bytes(b"not a video")
    else:
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                        f"testsrc=duration={seconds}:size=320x240:rate=30",
                        "-f", "lavfi", "-i", f"sine=duration={seconds}",
                        # uneven frame times, as from the camera
                        "-vf", "select=not(eq(mod(n\\,7)\\,3))", "-fps_mode", "passthrough",
                        "-c:v", "mjpeg", "-c:a", "aac", str(video)], check=True)
    rec.save_manifest(folder, {"streams": [
        {"id": "video", "file": "video.mkv", "compress": "pending"},
        {"id": "audio-webcam", "file": "audio-webcam.flac", "merged_into": "video.mkv"}]})
    return folder


def frame_times(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                          "packet=pts_time", "-of", "csv=p=0", str(path)],
                         capture_output=True, text=True, check=True).stdout.split()
    times = sorted(float(t.strip(",")) for t in out)
    return [round(t - times[0], 2) for t in times]


class CompressTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        rec.OUTPUT_DIR = Path(tmp.name) / "cnc-videos"
        rec.OUTPUT_DIR.mkdir()
        rec.KEEP_ORIGINAL_VIDEO = True

    def stream(self, folder):
        return rec.video_stream(rec.read_manifest(folder))

    def wait_for(self, condition):
        deadline = time.time() + 30
        while not condition():
            self.assertLess(time.time(), deadline, "timed out")
            time.sleep(0.05)

    def test_replaces_video_and_keeps_frame_times_and_original(self):
        folder = make_job(rec.OUTPUT_DIR)
        times = frame_times(folder / "video.mkv")
        rec.Compressor().compress(folder)
        self.assertEqual(frame_times(folder / "video.mp4"), times)
        self.assertFalse((folder / "video.mkv").exists())
        self.assertTrue((rec.originals_dir() / "job.mkv").exists())
        self.assertNotIn("compress", self.stream(folder))
        self.assertEqual(self.stream(folder)["file"], "video.mp4")
        self.assertEqual(self.stream(folder)["codec"], "h264")
        self.assertEqual(rec.read_manifest(folder)["streams"][1]["merged_into"], "video.mp4")

    def test_original_can_be_deleted(self):
        rec.KEEP_ORIGINAL_VIDEO = False
        folder = make_job(rec.OUTPUT_DIR)
        rec.Compressor().compress(folder)
        self.assertFalse((folder / "video.mkv").exists())
        self.assertFalse(rec.originals_dir().exists())

    def test_failure_keeps_the_original(self):
        folder = make_job(rec.OUTPUT_DIR, broken=True)
        rec.Compressor().compress(folder)
        self.assertEqual((folder / "video.mkv").read_bytes(), b"not a video")
        self.assertEqual(self.stream(folder)["compress"], "failed")
        self.assertEqual(sorted(p.name for p in folder.iterdir()), ["manifest.json", "video.mkv"])

    def test_waits_while_paused_and_finds_pending_jobs(self):
        folder = make_job(rec.OUTPUT_DIR)
        c = rec.Compressor()
        c.pause()
        c.start()
        self.addCleanup(c.stop)
        time.sleep(0.5)
        self.assertTrue((folder / "video.mkv").exists())
        c.resume()
        self.wait_for(lambda: (folder / "video.mp4").exists() and "compress" not in self.stream(folder))

    def test_pause_suspends_and_stop_leaves_job_pending(self):
        folder = make_job(rec.OUTPUT_DIR, seconds=120)
        c = rec.Compressor()
        c.start()
        self.wait_for(lambda: c.proc is not None)
        c.pause()
        time.sleep(1.0)
        state = subprocess.run(["ps", "-o", "state=", "-p", str(c.proc.pid)],
                               capture_output=True, text=True).stdout.strip()
        self.assertTrue(state.startswith("T"), state)
        c.stop()
        self.assertEqual(self.stream(folder)["compress"], "pending")
        self.assertTrue((folder / "video.mkv").exists())
        self.assertFalse((folder / "video.mp4").exists())


if __name__ == "__main__":
    unittest.main()
