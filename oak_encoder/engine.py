"""One-file CPU encoding. Publishing, retention and source removal belong to the caller."""

from __future__ import annotations

from fractions import Fraction
import json
import math
import os
from pathlib import Path
import re
import selectors
import stat
import subprocess
import time


class Skip(Exception):
    """Leave the original in place. The candidate is unsuitable or failed a check."""


def _require(ok, reason):
    if not ok:
        raise Skip(reason)


def _run(args, checkpoint, *, on_line=None, pass_fds=()):
    """Drain both pipes without blocking the control loop, even when ffmpeg is quiet."""
    checkpoint(None)
    out, err = bytearray(), bytearray()
    with selectors.DefaultSelector() as sel:
        proc = subprocess.Popen(
            args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, pass_fds=pass_fds,
        )
        try:
            sel.register(proc.stdout, selectors.EVENT_READ, out)
            sel.register(proc.stderr, selectors.EVENT_READ, err)
            next_check = 0
            while sel.get_map() or proc.poll() is None:
                if time.monotonic() >= next_check:
                    if proc.poll() is None:
                        checkpoint(proc)
                    next_check = time.monotonic() + 1
                if not sel.get_map():
                    time.sleep(.05)
                    continue
                for key, _ in sel.select(.5):
                    data = os.read(key.fd, 65536)
                    if not data:
                        sel.unregister(key.fileobj)
                        continue
                    buf = key.data
                    buf.extend(data)
                    if buf is err:
                        del err[:-65536]
                    elif on_line:
                        while (n := out.find(b"\n")) >= 0:
                            on_line(out[:n].decode(errors="replace").strip())
                            del out[:n + 1]
                    if len(out) > 16 * 1024 * 1024:
                        raise Skip("Excessive probe output")
            if proc.returncode:
                tail = err.decode(errors="replace").strip()[-600:]
                raise RuntimeError(f"{args[0]} exited {proc.returncode}: {tail}")
            return bytes(out), err.decode(errors="replace")
        finally:
            if proc.poll() is None:
                proc.kill()  # Also terminates a child paused by SIGSTOP.
            proc.wait()
            proc.stdout.close()
            proc.stderr.close()


def _input(path, mux):
    # Pin the demuxer and restrict protocols, even if a file is mislabeled.
    return ["-protocol_whitelist", "file", "-f", "mov" if mux == "mp4" else "matroska",
            "-i", str(path)]


def _probe(path, mux, checkpoint):
    raw, _ = _run(["ffprobe", "-v", "error", "-of", "json", "-show_streams", "-show_chapters",
                   "-show_format", "-show_data_hash", "sha256", *_input(path, mux)], checkpoint)
    try:
        data = json.loads(raw)
        _require(data.get("streams"), "No streams")
        _require(float(data["format"]["duration"]) > 0, "Invalid duration")
        return data
    except (KeyError, ValueError, TypeError) as exc:
        raise Skip("Unreadable media metadata") from exc


def _flags(stream):
    return {k for k, value in stream.get("disposition", {}).items() if value}


def _side(stream):
    return [s.get("side_data_type", "") for s in stream.get("side_data_list", [])]


def _video(info):
    videos = [s for s in info["streams"] if s["codec_type"] == "video"]
    _require(videos and "attached_pic" not in _flags(videos[0]), "Main video must be first video")
    _require(all("attached_pic" in _flags(v) for v in videos[1:]), "Multiple video tracks")
    return videos[0]


def _plan(v, downscale):
    w, h = v["width"], v["height"]
    _require(v["codec_name"] in (("hevc", "h264", "av1") if downscale else ("h264",)),
             "Unexpected source codec")
    _require(v.get("pix_fmt") in ("yuv420p", "yuv420p10le"), "Unsupported pixel format")
    _require(v.get("field_order", "unknown") in ("unknown", "progressive"), "Interlaced")
    _require(v.get("sample_aspect_ratio", "1:1") in ("1:1", "0:1"), "Anamorphic")
    _require(not v.get("closed_captions") and not v.get("film_grain"),
             "Video contains embedded caption or film grain data")
    _require(not any("Display Matrix" in t or "Stereo 3D" in t for t in _side(v)),
             "Rotated or stereoscopic video")
    _require(v.get("color_range") in (None, "tv", "unknown"), "Unexpected color range")
    transfer = v.get("color_transfer")
    hdr = transfer == "smpte2084"
    for s in v.get("side_data_list", []):
        if "DOVI" in s.get("side_data_type", ""):
            _require(hdr and s.get("dv_profile") in (7, 8) and s.get("bl_present_flag") == 1
                     and s.get("dv_bl_signal_compatibility_id") in (1, 6),
                     "Dolby Vision without compatible HDR10 base")
    if downscale:
        _require(3200 <= w <= 4096 and 1080 <= h <= 2160, "Not a supported UHD source")
        scale = min(1920 / w, 1080 / h)
        w, h = round(w * scale / 2) * 2, round(h * scale / 2) * 2
    else:
        _require(1152 <= w <= 2592 and 480 <= h <= 1080, "Not a supported HD source")
    filters = []
    if hdr:
        _require(downscale and v.get("color_primaries") == "bt2020"
                 and v.get("color_space") == "bt2020nc", "Unexpected HDR transfer")
        filters += [f"zscale=w={w}:h={h}:f=lanczos:t=linear:npl=100", "format=gbrpf32le",
                    "zscale=p=bt709", "tonemap=tonemap=mobius:param=0.3:desat=2",
                    "zscale=t=bt709:m=bt709:r=tv:d=error_diffusion"]
    else:
        _require(all(v.get(k) in (None, "bt709", "unknown")
                     for k in ("color_transfer", "color_primaries", "color_space")),
                 "Unrecognized color signal")
        _require(not any(re.search("HDR|Mastering|Content light", s, re.I) for s in _side(v)),
                 "HDR metadata without HDR10 signal")
        if downscale:
            filters.append(f"scale={w}:{h}:flags=lanczos")
    filters += ["format=yuv420p10le", "setsar=1"]
    if hdr:
        filters += ["sidedata=mode=delete:type=" + t for t in
                    ("MASTERING_DISPLAY_METADATA", "CONTENT_LIGHT_LEVEL", "DYNAMIC_HDR_PLUS",
                     "DOVI_METADATA", "DOVI_RPU_BUFFER")]
    return w, h, hdr, ",".join(filters)


def _duration(stream):
    if "duration" in stream:
        return float(stream["duration"])
    # Matroska can expose the end time in a tag instead of stream.duration.
    match = re.fullmatch(r"(\d+):(\d+):([0-9.]+)", stream.get("tags", {}).get("DURATION", ""))
    if match:
        h, m, s = match.groups()
        return int(h) * 3600 + int(m) * 60 + float(s) - float(stream.get("start_time", 0))
    return -1


def _validate(src, dst, width, height, hdr, frames):
    before, after = src["streams"], dst["streams"]
    _require(len(before) == len(after), "Stream count changed")
    vin, vout = _video(src), _video(dst)
    for i, (a, b) in enumerate(zip(before, after)):
        _require(a["codec_type"] == b["codec_type"], f"Track {i} type changed")
        _require(_flags(a) == _flags(b), f"Track {i} flags changed")
        for k in ("language", "title", "filename", "mimetype"):
            x, y = (s.get("tags", {}).get(k) for s in (a, b))
            _require(x == y or (k == "language" and {x, y} <= {None, "und"}),
                     f"Track {i} {k} changed")
        if a is vin:
            _require(b is vout and b["codec_name"] == "hevc" and b["width"] == width
                     and b["height"] == height and b["pix_fmt"] == "yuv420p10le",
                     "Unexpected video format")
            _require(not any(re.search("DOVI|Mastering|Content light|HDR", s, re.I)
                             for s in _side(b)), "Residual HDR metadata")
            for k in ("color_transfer", "color_space", "color_primaries"):
                expected = "bt709" if hdr else a.get(k)
                if expected not in (None, "unknown"):
                    _require(b.get(k) == expected, f"Unexpected output {k}")
            for video in (a, b):
                if video.get("nb_frames"):
                    _require(int(video["nb_frames"]) == frames, "Frame count changed")
        else:
            for k in ("codec_name", "channels", "channel_layout", "sample_rate", "width",
                      "height", "extradata_hash", "nb_frames"):
                if k in a:
                    _require(a[k] == b.get(k), f"Track {i} {k} changed")
        if a["codec_type"] in ("video", "audio") and "duration" in a:
            _require(abs(float(a["duration"]) - _duration(b)) < .15,
                     f"Track {i} duration changed")
        # ffprobe can substitute container start for a subtitle stream's
        # first cue. Compare A/V starts and keep original packet timestamps.
        if a["codec_type"] in ("audio", "video") and "start_time" in a and "start_time" in b:
            _require(abs(float(a["start_time"]) - float(b["start_time"])) < .1,
                     f"Track {i} start time changed")
    for k in ("title", "artist", "album", "comment"):
        if k in src["format"].get("tags", {}):
            _require(src["format"]["tags"][k] == dst["format"].get("tags", {}).get(k),
                     f"Missing metadata {k}")
    left, right = src.get("chapters", []), dst.get("chapters", [])
    _require(len(left) == len(right), "Chapter count changed")
    for a, b in zip(left, right):
        _require(a.get("tags", {}).get("title") == b.get("tags", {}).get("title")
                 and all(abs(float(a[k]) - float(b[k])) < .1 for k in ("start_time", "end_time")),
                 "Chapter boundaries or title changed")
    _require(abs(float(src["format"]["duration"]) - float(dst["format"]["duration"])) < .5,
             "Container duration changed")


def _media_pass(args, checkpoint, progress, duration, phase, copied, pass_fds=(), frame_rate=0):
    stats, final = {}, {}

    def report(line):
        name, sep, value = line.partition("=")
        if not sep:
            return
        stats[name] = value.strip()
        if name != "progress":
            return
        try:
            frame = int(stats.get("frame", "0"))
            usec = int(stats["out_time_us"]) if stats.get("out_time_us", "").isdigit() else 0
            # Muxer timestamps can be missing or far ahead of the picture.
            seconds = frame / frame_rate if frame_rate > 0 else usec / 1e6
            update = dict(phase=phase, duration=duration, frame=frame, out_time_us=usec,
                          percent=min(100., round(seconds * 100 / duration, 4)),
                          speed=stats.get("speed", "").strip(),
                          fps=float(stats["fps"]) if stats.get("fps", "").replace(".", "").isdigit() else 0,
                          total_size=int(stats["total_size"]) if stats.get("total_size", "").isdigit() else 0)
        except ValueError as exc:
            raise RuntimeError("Invalid encoder progress") from exc
        if value.strip() == "end":
            final.update(stats)
        stats.clear()
        progress(update)

    if copied:
        # Hash the demuxed packets of every audio/subtitle track in each pass.
        # These are independent stream-copy outputs, so decoding can't mask a lost subtitle.
        args += ["-map", "0:a?", "-map", "0:s?", "-c", "copy",
                 "-f", "streamhash", "-hash", "sha256", "pipe:2"]
    _, messages = _run(args, checkpoint, on_line=report, pass_fds=pass_fds)
    frames = int(final.get("frame", "0"))
    _require(frames > 0, f"Incomplete {phase}")
    _require(not any(int(final.get(k, "0")) for k in ("dup_frames", "drop_frames")),
             "Dropped or duplicated frames")
    hashes = re.findall(r"(?im)^\s*(\d+),\s*([as]),\s*SHA256=([\da-f]{64})\s*$", messages)
    _require(len(hashes) == copied, "Could not verify all audio/subtitle payloads")
    return frames, hashes


def _picture_check(source, dest, mux, index, filters, duration, threads, checkpoint, progress):
    values = []
    for offset in (.18, .54, .82):
        seek = str(max(0., min(duration - 3, offset * duration)))
        graph = (f"[0:{index}]{filters},setpts=PTS-STARTPTS[a];"
                 f"[1:{index}]setpts=PTS-STARTPTS[b];[a][b]ssim=shortest=1[out]")
        cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-v", "info", "-xerror",
               "-filter_complex_threads", threads]
        for p in (source, dest):
            cmd += ["-threads", threads, "-ss", seek, *_input(p, mux)]
        cmd += ["-filter_complex", graph, "-map", "[out]", "-t", "3", "-an", "-f", "null", "-"]
        _, log = _run(cmd, checkpoint)
        results = re.findall(r"\bSSIM\b[^\r\n]*?\bAll:([0-9.]+)", log)
        _require(results, "Could not measure picture similarity")
        values.append(float(results[-1]))
        progress({"phase": "ssim", "percent": len(values) * 100 / 3, "ssim": values.copy()})
    _require(min(values) >= .94 and sum(values) / len(values) >= .965,
             f"Picture similarity below threshold: {values}")
    return values


def _identity(st):
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def encode(source: Path, dest: Path, *, downscale: bool, config: dict, checkpoint, progress) -> dict:
    """Encode to a new staging file. Only return when all checks succeed.

    checkpoint(child) may suspend the child and must resume it before returning.
    If a callback raises, the subprocess is killed, even if stopped. The caller
    is responsible for publishing the returned candidate and handling old files.
    """
    source, dest = source.absolute(), dest.absolute()
    original = source.lstat()
    _require(stat.S_ISREG(original.st_mode) and source.resolve() == source, "Unsafe source")
    _require(dest.suffix == ".part" and dest.parent.resolve() == dest.parent, "Unsafe staging path")
    _require(not os.path.lexists(dest), "Staging path already exists")
    _require(source.suffix.lower() in (".mkv", ".mp4"), "Unsupported container")
    mux = "mp4" if source.suffix.lower() == ".mp4" else "matroska"
    pool = max(1, int(config.get("threads", len(os.sched_getaffinity(0)))))
    threads = str(min(12, pool))
    parallel_frames = 4 if pool >= 16 else 2
    crf = float(config.get("crf_uhd", 20) if downscale else config.get("crf_hd", 18))
    savings = float(config.get("min_savings", .1))
    preset = config.get("preset", "medium")
    if (not 0 <= savings < 1 or not 0 <= crf <= 51 or
            preset not in ("ultrafast", "superfast", "veryfast", "faster", "fast", "medium",
                           "slow", "slower", "veryslow")):
        raise ValueError("Invalid encoder configuration")
    progress({"phase": "probe", "percent": 0})
    src = _probe(source, mux, checkpoint)
    duration = float(src["format"]["duration"])
    _require(math.isfinite(duration), "Invalid duration")
    v = _video(src)
    width, height, hdr, filters = _plan(v, downscale)
    try:
        rate = float(Fraction(v.get("avg_frame_rate", "0")))
    except (ValueError, ZeroDivisionError):
        rate = 0
    copied = sum(s["codec_type"] in ("audio", "subtitle") for s in src["streams"])
    base = ["ffmpeg", "-nostdin", "-hide_banner", "-v", "error", "-xerror",
            "-progress", "pipe:1", "-stats_period", "3", "-threads", threads,
            "-filter_threads", threads]
    cmd = [*base, "-copyts", *_input(source, mux), "-avoid_negative_ts", "disabled",
           "-map", "0", "-map_metadata", "0",
           "-map_chapters", "0", "-c", "copy", "-c:v:0", "libx265",
           "-filter:v:0", filters, "-fps_mode:v:0", "passthrough",
           "-pix_fmt:v:0", "yuv420p10le", "-preset:v:0", preset, "-crf:v:0", str(crf),
           "-x265-params:v:0", f"pools={pool}:frame-threads={parallel_frames}:log-level=none"]
    if hdr:
        cmd += ["-color_trc:v:0", "bt709", "-colorspace:v:0", "bt709",
                "-color_primaries:v:0", "bt709", "-color_range:v:0", "tv"]
    if mux == "mp4":
        # mov_text already carries its bitrate box. Writing another btrt
        # would modify copied subtitle extradata.
        cmd += ["-tag:v:0", "hvc1", "-write_btrt", "0"]
    for i, stream in enumerate(src["streams"]):
        cmd += [f"-disposition:{i}", "+".join(sorted(_flags(stream))) or "0"]

    # FFmpeg only receives a descriptor for our exclusively created file. This
    # avoids a check-then-open race and keeps MP4 output seekable in the container.
    with dest.open("xb") as staged:
        fd = staged.fileno()
        new = os.fstat(fd)
        complete = False
        try:
            descriptor = f"/proc/self/fd/{fd}" if Path("/proc/self/fd").exists() else f"/dev/fd/{fd}"
            cmd += ["-y", "-f", mux, descriptor]
            frames, hashes = _media_pass(cmd, checkpoint, progress, duration, "encode", copied, (fd,), rate)
            size = os.fstat(fd).st_size
            _require(0 < size < original.st_size and size <= original.st_size * (1 - savings),
                     f"Insufficient savings ({original.st_size} to {size} bytes)")
            progress({"phase": "verify", "percent": 0})
            dst = _probe(dest, mux, checkpoint)
            _validate(src, dst, width, height, hdr, frames)
            values = _picture_check(source, dest, mux, v["index"], filters, duration,
                                    threads, checkpoint, progress)
            decode = [*base, *_input(dest, mux), "-map", "0:v:0", "-fps_mode", "passthrough",
                      "-f", "null", "-"]
            decoded, saved = _media_pass(decode, checkpoint, progress, duration, "decode", copied, frame_rate=rate)
            _require(decoded == frames, "Decoded frame count mismatch")
            _require(hashes == saved, "Copied audio or subtitle payload changed")
            checkpoint(None)
            _require(_identity(original) == _identity(source.lstat()), "Source changed")
            _require(_identity(os.fstat(fd)) == _identity(dest.lstat()), "Staging file changed")
            os.fsync(fd)
            complete = True
            return dict(ssim=values, frames=frames, width=width, height=height, hdr=hdr,
                        duration=duration, crf=crf, old_size=original.st_size, new_size=size,
                        saved_bytes=original.st_size - size, verified_payloads=copied)
        finally:
            if not complete:
                try:
                    if os.path.samestat(new, dest.lstat()):
                        dest.unlink()
                except FileNotFoundError:
                    pass
