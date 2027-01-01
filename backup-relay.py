#!/usr/bin/env python3
"""Backup relay: YouTube live -> Rumble Studio (rtmp://studio-rtmp.rumble.com/live).

Runs on Windows, macOS or Linux with Python 3, ffmpeg and yt-dlp.
The Rumble stream key is read from env RUMBLE_STREAM_KEY or a hidden prompt.
It is never printed, logged or saved.

Usage:
  python backup-relay.py [YOUTUBE_LIVE_URL]
  python backup-relay.py --dry-run          (resolve + probe only, pushes nothing)

Test-only options (never needed for a real stream):
  --source FILE        use a local file instead of YouTube
  --rtmp-url URL       push somewhere other than Rumble Studio (e.g. a local test server)
  --max-seconds N      stop after N seconds
  --stall-seconds N    restart if no new frames for N seconds (default 30)
"""
import argparse
import getpass
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time

DEFAULT_YT = "https://www.youtube.com/@masterxe215/live"
RUMBLE_BASE = "rtmp://studio-rtmp.rumble.com/live"
LIMIT_KBPS = 6000
IS_WIN = os.name == "nt"

KEY = ""
STOP = threading.Event()
CHILDREN = []


def redact(text):
    text = str(text)
    if KEY:
        text = text.replace(KEY, "[hidden]")
    text = re.sub(r"(rtmps?://[^/\s]+/[^/\s]+/)[^\s'\"]+", r"\1[hidden]", text, flags=re.I)
    return text


def log(msg):
    print(time.strftime("%H:%M:%S"), redact(msg), flush=True)


def find_tool(name):
    p = shutil.which(name)
    if p:
        return [p]
    if name == "yt-dlp":
        try:
            subprocess.run([sys.executable, "-m", "yt_dlp", "--version"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
            return [sys.executable, "-m", "yt_dlp"]
        except Exception:
            pass
    return None


def ytdlp_base(ytdlp):
    args = list(ytdlp) + ["--no-warnings", "--no-playlist"]
    if shutil.which("node"):
        args += ["--js-runtimes", "node"]
    args += ["--extractor-args", "youtube:player_client=default,web"]
    return args


def run_capture(args, timeout=60):
    return subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          text=True, timeout=timeout)


def resolve_youtube(ytdlp, url):
    base = ytdlp_base(ytdlp)
    r = run_capture(base + ["--print", "%(id)s\t%(live_status)s", url], timeout=60)
    if r.returncode != 0 or not r.stdout.strip():
        raise RuntimeError("yt-dlp could not read the YouTube page: " + r.stderr.strip()[-300:])
    parts = r.stdout.strip().splitlines()[0].split("\t")
    vid, status = parts[0], (parts[1] if len(parts) > 1 else "")
    if status != "is_live":
        raise RuntimeError("YouTube is not live (status: " + (status or "unknown") + ")")
    watch = "https://www.youtube.com/watch?v=" + vid
    try:
        r = run_capture(base + ["-g", "-f", "96/95/b[height<=1080]", watch])
        urls = [u.strip() for u in r.stdout.splitlines() if u.strip()]
        if r.returncode == 0 and len(urls) == 1:
            return urls
    except subprocess.TimeoutExpired:
        pass
    r = run_capture(base + ["-g", "-f", "bv[height<=1080][vcodec^=avc1]/312,ba[ext=mp4]/234", watch])
    urls = [u.strip() for u in r.stdout.splitlines() if u.strip()]
    if r.returncode != 0 or len(urls) < 2:
        raise RuntimeError("yt-dlp could not get the live stream URLs: " + r.stderr.strip()[-300:])
    return urls[:2]


def probe_kbps(ffprobe, urls, is_file):
    """Total bitrate in kbps, or None if unknown."""
    total = 0.0
    known = False
    for u in urls:
        args = [ffprobe, "-v", "error", "-show_entries",
                "format=bit_rate,duration:stream=codec_type,bit_rate", "-of", "json"]
        if not is_file:
            args += ["-rw_timeout", "15000000"]
        args += ["-i", u]
        try:
            r = run_capture(args, timeout=40)
            info = json.loads(r.stdout or "{}")
        except Exception:
            return None
        fmt = info.get("format", {})
        br = fmt.get("bit_rate")
        if br and float(br) > 0:
            total += float(br) / 1000.0
            known = True
            continue
        sb = [float(s["bit_rate"]) for s in info.get("streams", []) if s.get("bit_rate")]
        if sb:
            total += sum(sb) / 1000.0
            known = True
            continue
        return None
    return total if known else None


def measure_kbps(ffmpeg, urls, is_file, seconds=8):
    """Fallback: copy a few seconds to null and read the reported bitrate."""
    args = [ffmpeg, "-hide_banner", "-nostats"]
    for u in urls:
        if is_file:
            args += ["-re"]
        args += ["-i", u]
    if len(urls) == 2:
        args += ["-map", "0:v:0", "-map", "1:a:0"]
    fd, tmp = tempfile.mkstemp(suffix=".ts")
    os.close(fd)
    args += ["-y", "-t", str(seconds), "-c", "copy", "-f", "mpegts", "-progress", "pipe:1", tmp]
    try:
        r = run_capture(args, timeout=seconds + 40)
    except Exception:
        return None
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass
    sizes = re.findall(r"total_size=(\d+)", r.stdout)
    times = re.findall(r"out_time_us=(\d+)", r.stdout)
    if not sizes or not times:
        return None
    size, t = int(sizes[-1]), int(times[-1]) / 1e6
    if size <= 0 or t <= 1:
        return None
    return size * 8 / t / 1000.0


INPUT_OPTS = ["-http_persistent", "0", "-multiple_requests", "0", "-reconnect", "1",
              "-reconnect_streamed", "1", "-reconnect_delay_max", "5", "-rw_timeout", "15000000",
              "-thread_queue_size", "1024", "-live_start_index", "-1"]


def build_ffmpeg(ffmpeg, urls, is_file, copy, out_url):
    args = [ffmpeg, "-hide_banner", "-loglevel", "warning", "-nostats", "-progress", "pipe:1"]
    for u in urls:
        if is_file:
            args += ["-re", "-stream_loop", "-1", "-i", u]
        else:
            args += INPUT_OPTS + ["-i", u]
    if len(urls) == 2:
        args += ["-map", "0:v:0", "-map", "1:a:0"]
    else:
        args += ["-map", "0:v:0", "-map", "0:a:0?"]
    if copy:
        args += ["-c", "copy", "-bsf:a", "aac_adtstoasc"]
    else:
        args += ["-c:v", "libx264", "-preset", "veryfast", "-tune", "zerolatency",
                 "-b:v", "5500k", "-maxrate", "6000k", "-bufsize", "12000k",
                 "-force_key_frames", "expr:gte(t,n_forced*2)", "-pix_fmt", "yuv420p",
                 "-c:a", "aac", "-b:a", "160k", "-ar", "44100"]
    args += ["-flvflags", "no_duration_filesize", "-f", "flv", out_url]
    return args


def popen_kwargs():
    if IS_WIN:
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


def stop_child(p):
    if p.poll() is not None:
        return
    try:
        p.terminate()
        p.wait(timeout=8)
    except Exception:
        try:
            p.kill()
        except Exception:
            pass


def push_once(ffmpeg, urls, is_file, copy, out_url, stall_s, deadline):
    """Run one ffmpeg push. Returns when it exits or stalls. Returns frames sent."""
    args = build_ffmpeg(ffmpeg, urls, is_file, copy, out_url)
    p = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         text=True, errors="replace", **popen_kwargs())
    CHILDREN.append(p)
    state = {"frame": -1, "last_change": time.time(), "errors": []}

    def read_progress():
        for line in p.stdout:
            m = re.match(r"frame=(\d+)", line.strip())
            if m:
                f = int(m.group(1))
                if f != state["frame"]:
                    state["frame"] = f
                    state["last_change"] = time.time()

    def read_errors():
        for line in p.stderr:
            line = line.strip()
            if line:
                state["errors"].append(line)
                del state["errors"][:-5]

    threading.Thread(target=read_progress, daemon=True).start()
    threading.Thread(target=read_errors, daemon=True).start()
    started = time.time()
    last_report = 0
    reason = ""
    while p.poll() is None:
        now = time.time()
        if STOP.is_set():
            reason = "stopped"
            break
        if deadline and now >= deadline:
            STOP.set()
            reason = "time limit reached"
            break
        if now - state["last_change"] > stall_s:
            reason = "no new frames for %d s, restarting" % stall_s
            break
        if now - last_report >= 30:
            last_report = now
            log("pushing, frames sent: %d" % max(state["frame"], 0))
        time.sleep(1)
    stop_child(p)
    if p in CHILDREN:
        CHILDREN.remove(p)
    if not reason:
        reason = "ffmpeg exited (code %s)" % p.returncode
    log(reason)
    for e in state["errors"]:
        log("  ffmpeg: " + e)
    return max(state["frame"], 0), time.time() - started


def on_signal(signum, frame):
    STOP.set()


def main():
    global KEY
    ap = argparse.ArgumentParser(description="Backup relay: YouTube live -> Rumble Studio")
    ap.add_argument("url", nargs="?", default=DEFAULT_YT)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--source")
    ap.add_argument("--rtmp-url")
    ap.add_argument("--max-seconds", type=float, default=0)
    ap.add_argument("--stall-seconds", type=float, default=30)
    a = ap.parse_args()

    ffmpeg_l = find_tool("ffmpeg")
    if not ffmpeg_l:
        log("ffmpeg not found. Install ffmpeg and try again.")
        return 2
    ffmpeg = ffmpeg_l[0]
    ffprobe_l = find_tool("ffprobe")
    ffprobe = ffprobe_l[0] if ffprobe_l else None
    ytdlp = None
    if not a.source:
        ytdlp = find_tool("yt-dlp")
        if not ytdlp:
            log("yt-dlp not found. Install it (pip install -U yt-dlp) and try again.")
            return 2

    base = (a.rtmp_url or RUMBLE_BASE).rstrip("/")
    if not a.dry_run:
        KEY = os.environ.get("RUMBLE_STREAM_KEY", "").strip()
        if not KEY and a.rtmp_url and base.count("/") >= 4:
            KEY = "local"
        if not KEY:
            try:
                KEY = getpass.getpass("Rumble stream key (hidden): ").strip()
            except (EOFError, KeyboardInterrupt):
                KEY = ""
        if not KEY:
            log("No stream key given. Nothing was pushed.")
            return 2
        if "/" in KEY or " " in KEY:
            log("That does not look like a stream key. Nothing was pushed.")
            return 2
    out_url = base if (a.rtmp_url and base.count("/") >= 4) else base + "/" + KEY

    signal.signal(signal.SIGINT, on_signal)
    signal.signal(signal.SIGTERM, on_signal)
    if IS_WIN and hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, on_signal)

    log("Backup relay starting. Source: " + (a.source or a.url))
    log("Destination: " + base + ("/[hidden]" if out_url != base else ""))
    deadline = time.time() + a.max_seconds if a.max_seconds else 0
    backoff = 3
    try:
        while not STOP.is_set():
            if deadline and time.time() >= deadline:
                break
            try:
                if a.source:
                    urls, is_file = [a.source], True
                else:
                    urls, is_file = resolve_youtube(ytdlp, a.url), False
            except Exception as e:
                log("Waiting: " + str(e))
                STOP.wait(15)
                continue
            kbps = probe_kbps(ffprobe, urls, is_file) if ffprobe else None
            if kbps is None:
                kbps = measure_kbps(ffmpeg, urls, is_file)
            if kbps is None:
                copy = False
                log("Source bitrate unknown: re-encoding under 6000 kbps.")
            elif kbps <= LIMIT_KBPS:
                copy = True
                log("Source bitrate about %d kbps: copying as is." % kbps)
            else:
                copy = False
                log("Source bitrate about %d kbps: re-encoding, capped at 6000 kbps." % kbps)
            if a.dry_run:
                cmd = build_ffmpeg(ffmpeg, ["<source>"] * len(urls), is_file, copy, base + "/[hidden]")
                log("Dry run. Would run: " + " ".join(cmd))
                return 0
            frames, ran = push_once(ffmpeg, urls, is_file, copy, out_url, a.stall_seconds, deadline)
            if STOP.is_set():
                break
            backoff = 3 if ran > 60 else min(backoff * 2, 30)
            log("Restarting in %d s with a fresh YouTube URL." % backoff)
            STOP.wait(backoff)
    finally:
        for p in list(CHILDREN):
            stop_child(p)
    log("Backup relay stopped.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
