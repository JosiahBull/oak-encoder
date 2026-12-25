"""Unit tests and an optional end-to-end, synthetic, silent FFmpeg fixture."""
from copy import deepcopy
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from oak_encoder import engine


def source_video(**kw):
    video = dict(index=0, codec_type="video", codec_name="h264", width=1920, height=1080,
                 pix_fmt="yuv420p", field_order="progressive", nb_frames="100")
    video.update(kw)
    return video


class Plans(unittest.TestCase):
    def test_hd_does_not_resize(self):
        w, h, hdr, graph = engine._plan(source_video(height=804), False)
        self.assertEqual((w, h, hdr), (1920, 804, False))
        self.assertNotIn("scale", graph)
        self.assertIn("yuv420p10le", graph)

    def test_cropped_uhd(self):
        v = source_video(codec_name="hevc", width=3840, height=1608)
        self.assertEqual(engine._plan(v, True)[:3], (1920, 804, False))

    def test_hdr10_dolby_base(self):
        v = source_video(codec_name="hevc", width=3840, height=2160, color_transfer="smpte2084",
                         color_space="bt2020nc", color_primaries="bt2020",
                         side_data_list=[dict(side_data_type="DOVI configuration record",
                                              dv_profile=8, bl_present_flag=1,
                                              dv_bl_signal_compatibility_id=1)])
        w, h, hdr, graph = engine._plan(v, True)
        self.assertEqual((w, h, hdr), (1920, 1080, True))
        self.assertIn("tonemap=", graph)
        self.assertIn("t=bt709", graph)
        v["side_data_list"][0]["dv_profile"] = 5
        with self.assertRaises(engine.Skip):
            engine._plan(v, True)

    def test_reject_unexpected_video(self):
        for changed in (dict(field_order="tt"), dict(closed_captions=1), dict(width=800),
                        dict(codec_name="hevc"), dict(sample_aspect_ratio="8:9"),
                        dict(color_transfer="arib-std-b67"), dict(pix_fmt="yuv444p")):
            with self.subTest(changed=changed), self.assertRaises(engine.Skip):
                engine._plan(source_video(**changed), False)
        with self.assertRaises(engine.Skip):
            engine._plan(source_video(), True)
        with self.assertRaises(engine.Skip):
            engine._video(dict(streams=[source_video(), source_video()]))


class Metadata(unittest.TestCase):
    def setUp(self):
        self.src = dict(
            streams=[source_video(),
                     dict(index=1, codec_type="subtitle", codec_name="hdmv_pgs_subtitle",
                          tags={"language": "ara", "title": "Arabic"}, disposition={"forced": 1}),
                     dict(index=2, codec_type="audio", codec_name="ac3", channels=6,
                          tags={"language": "eng"}, disposition={"default": 1}),
                     dict(index=3, codec_type="attachment", codec_name="ttf",
                          tags={"filename": "font.ttf"}, extradata_hash="hash")],
            chapters=[dict(tags={"title": "Chapter 1"}, start_time="0", end_time="4")],
            format={"duration": "4", "tags": {"title": "Film"}})
        self.dst = deepcopy(self.src)
        self.dst["streams"][0].update(codec_name="hevc", pix_fmt="yuv420p10le")

    def check(self, d):
        engine._validate(self.src, d, 1920, 1080, False, 100)

    def test_all_tracks_preserved(self):
        self.check(self.dst)

    def test_metadata_changes_fail_closed(self):
        for change in (lambda d: d["streams"].pop(1),
                       lambda d: d["streams"][1]["tags"].update(language="eng"),
                       lambda d: d["streams"][1]["tags"].pop("title"),
                       lambda d: d["streams"][1]["disposition"].update(forced=0),
                       lambda d: d["streams"][2].update(channels=2),
                       lambda d: d["streams"][3].update(extradata_hash="different"),
                       lambda d: d["chapters"].clear(),
                       lambda d: d["format"].update(duration="3"),
                       lambda d: d["streams"][0].update(nb_frames="98")):
            d = deepcopy(self.dst)
            change(d)
            with self.subTest(change=change), self.assertRaises(engine.Skip):
                self.check(d)


class Control(unittest.TestCase):
    def test_kills_stopped_child_when_cancelled(self):
        children = []

        def abort(child):
            if child is not None:
                children.append(child)
                child.send_signal(signal.SIGSTOP)
                raise InterruptedError("cancelled")

        with self.assertRaises(InterruptedError):
            engine._run([sys.executable, "-c", "import time; time.sleep(60)"], abort)
        self.assertEqual(children[0].returncode, -signal.SIGKILL)

    def test_destination_collision_and_cleanup(self):
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            src, dst = root / "source.mkv", root / "candidate.part"
            src.write_bytes(b"source")
            dst.symlink_to(src)
            kwargs = dict(downscale=False, config={}, checkpoint=lambda _: None, progress=lambda _: None)
            with self.assertRaises(engine.Skip):
                engine.encode(src, dst, **kwargs)
            self.assertTrue(dst.is_symlink())
            dst.unlink()
            info = dict(streams=[source_video()], format={"duration": "10"})
            with patch.object(engine, "_probe", return_value=info), \
                    patch.object(engine, "_media_pass", side_effect=InterruptedError):
                with self.assertRaises(InterruptedError):
                    engine.encode(src, dst, **kwargs)
            self.assertFalse(dst.exists())
            self.assertEqual(src.read_bytes(), b"source")


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg required")
class Integration(unittest.TestCase):
    def test_hdr10_to_sdr(self):
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            src, dst = root / "sample.mkv", root / "encoded.part"
            subprocess.run([
                "ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                "testsrc2=size=3840x2160:rate=3:duration=3", "-c:v", "libx264",
                "-pix_fmt", "yuv420p10le", "-x264-params",
                "colorprim=bt2020:transfer=smpte2084:colormatrix=bt2020nc",
                "-preset", "ultrafast", "-threads", "2", "-qp", "0", str(src),
            ], check=True)
            result = engine.encode(src, dst, downscale=True, config={"preset": "veryfast", "threads": 2},
                                   checkpoint=lambda _: None, progress=lambda _: None)
            self.assertTrue(result["hdr"])
            self.assertEqual((result["width"], result["height"], result["frames"]), (1920, 1080, 9))

    def test_mkv_audio_and_arabic_subtitles(self):
        self._exercise("mkv", "srt")

    def test_mp4_audio_and_arabic_subtitles(self):
        self._exercise("mp4", "mov_text")

    def _exercise(self, ext, codec):
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            src, dst = root / f"source $[].{ext}", root / "encoded.part"
            srt = root / "text.srt"
            srt.write_text("1\n00:00:00,200 --> 00:00:02,500\nمرحبا\n", encoding="utf-8")
            subprocess.run([
                "ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                "testsrc2=size=1280x720:rate=8:duration=4", "-f", "lavfi", "-i",
                "anullsrc=d=4:r=48000", "-i", str(srt), "-map", "0:v", "-map", "1:a",
                "-map", "2:s", "-c:v", "libx264", "-threads", "2", "-preset", "ultrafast",
                "-qp", "0", "-c:a", "aac", "-c:s", codec, "-metadata:s:s:0", "language=ara",
                "-metadata:s:s:0", "title=Arabic", "-disposition:s:0", "forced", str(src),
            ], check=True)
            start = src.stat()
            updates = []
            result = engine.encode(src, dst, downscale=False, config={"preset": "veryfast", "threads": 2},
                                   checkpoint=lambda _: None, progress=updates.append)
            self.assertTrue(os.path.samestat(src.stat(), start))
            self.assertEqual(src.stat().st_size, start.st_size)
            self.assertEqual(result["verified_payloads"], 2)
            self.assertEqual(result["frames"], 32)
            self.assertLess(dst.stat().st_size, start.st_size)
            self.assertEqual(len(result["ssim"]), 3)
            self.assertTrue(any(e["phase"] == "decode" for e in updates))


if __name__ == "__main__":
    unittest.main()
