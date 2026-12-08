"""The computer's music and films, streamed to another device that plays them itself: a phone, or another
computer. What the device can decode it reads as it is, range by range, so seeking is the player's own;
the rest ffmpeg converts as it goes, and the device pulls the result as fast as it plays it.

Everything is pulled, a window of at most MAX_READ at a time: a paused player then simply stops asking,
and never fills the connection that everything else shares."""

import asyncio
import json
import logging
import mimetypes
import secrets
import shutil
import subprocess
import time

from .errors import ProtoError

log = logging.getLogger("tether.stream")

MAX_READ = 2 * 1024 * 1024  # bytes per read or pull; at most 32 chunks, so a stream never backs up the channel
PULL_PATIENCE = 0.5  # seconds a pull waits for more once it has something, so playback starts promptly
PROBE_TIMEOUT = 20
IDLE_CLOSE = 300  # a transcode nobody has pulled from for this long is abandoned
MAX_TRANSCODES = 3  # per device; opening another closes its oldest (seeking opens a new one)
PROGRESS_EVERY = 5  # seconds between progress reports from a computer watching another's film

# ffprobe's codec names, against the MIME types Android's MediaCodecList reports for its decoders.
CODEC_MIME = {
    "h264": "video/avc", "hevc": "video/hevc", "vp8": "video/x-vnd.on2.vp8", "vp9": "video/x-vnd.on2.vp9",
    "av1": "video/av01", "mpeg4": "video/mp4v-es", "h263": "video/3gpp",
    "aac": "audio/mp4a-latm", "mp3": "audio/mpeg", "opus": "audio/opus", "vorbis": "audio/vorbis",
    "flac": "audio/flac", "ac3": "audio/ac3", "eac3": "audio/eac3", "alac": "audio/alac",
    "pcm_s16le": "audio/raw", "pcm_u8": "audio/raw", "pcm_s24le": "audio/raw",
}
# Containers Android's own player opens, as ffprobe names them.
CONTAINERS = {"mov,mp4,m4a,3gp,3g2,mj2", "matroska,webm", "mpegts", "ogg", "flac", "mp3", "wav", "aac"}
# What MPEG-TS, the container a converted film travels in, can carry for Android.
TS_VIDEO = {"h264", "hevc"}
TS_AUDIO = {"aac", "mp3"}
EIGHT_BIT = {"yuv420p", "yuvj420p"}


def available() -> bool:
    return shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


def mime_of(name: str) -> str:
    return mimetypes.guess_type(name)[0] or "application/octet-stream"


async def probe(path: str) -> dict | None:
    """The container, the duration, the tags, and the streams worth playing; None without ffprobe or for a file
    it can't make sense of."""
    if not shutil.which("ffprobe"):
        return None
    proc = await asyncio.create_subprocess_exec(
        "ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", "--", path,
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), PROBE_TIMEOUT)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return None
    if proc.returncode:
        return None
    try:
        data = json.loads(out)
    except ValueError:
        return None
    return summarize(data)


def summarize(data: dict) -> dict:
    fmt = data.get("format") or {}
    streams = data.get("streams") or []

    def pick(kind):
        found = [s for s in streams if s.get("codec_type") == kind and not (s.get("disposition") or {}).get("attached_pic")]
        return next((s for s in found if (s.get("disposition") or {}).get("default")), found[0] if found else None)

    def number(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    video, audio = pick("video"), pick("audio")
    tags = {k.lower(): v for k, v in (fmt.get("tags") or {}).items() if isinstance(v, str)}
    if audio:  # Ogg and Opus keep their tags on the stream
        tags = {**{k.lower(): v for k, v in (audio.get("tags") or {}).items() if isinstance(v, str)}, **tags}
    return {
        "format": fmt.get("format_name", ""),
        "duration": number(fmt.get("duration")),
        "tags": {k: tags[k] for k in ("title", "artist", "album") if tags.get(k)},
        "video": video and {"index": video["index"], "codec": video.get("codec_name", ""),
                            "pix_fmt": video.get("pix_fmt", ""), "height": video.get("height") or 0},
        "audio": audio and {"index": audio["index"], "codec": audio.get("codec_name", ""),
                            "channels": audio.get("channels") or 2, "rate": int(number(audio.get("sample_rate")) or 0)},
    }


def plan(info: dict | None, decodes, attempt: int = 0) -> dict | None:
    """None to send the file as it is, else how to convert it. `decodes` is what the device says it can decode
    (None: anything, as mpv can); `attempt` goes up each time it couldn't play what it was sent:
    1 converts what it can't play, 2 converts everything."""
    if decodes is None or info is None:
        return None
    decodes = {d for d in decodes if isinstance(d, str)}
    video, audio = info["video"], info["audio"]

    def ok(stream):
        if stream is None:
            return True
        if stream["codec"] == "h264" and stream.get("pix_fmt") not in EIGHT_BIT:
            return False  # 10-bit and 4:4:4 H.264 are beyond almost every phone, whatever it claims
        return CODEC_MIME.get(stream["codec"]) in decodes

    if attempt == 0 and info["format"] in CONTAINERS and ok(video) and ok(audio):
        return None
    if video is None:
        if audio is None:
            raise ProtoError("unsupported", "nothing to play in it")
        return {"kind": "audio", "audio": audio, "codec": "flac" if "audio/flac" in decodes else "aac"}
    copy_video = attempt < 2 and video["codec"] in TS_VIDEO and ok(video)
    copy_audio = audio is not None and attempt < 2 and audio["codec"] in TS_AUDIO and ok(audio)
    return {"kind": "video", "video": video, "audio": audio, "copy_video": copy_video, "copy_audio": copy_audio}


def ffmpeg_args(path: str, how: dict, start: float) -> tuple[list[str], str]:
    """The ffmpeg command for a plan, from `start` seconds in, and the MIME type of what it writes."""
    cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error"]
    if start > 0:
        cmd += ["-ss", f"{start:.3f}"]
    cmd += ["-i", path, "-sn", "-dn", "-map_metadata", "-1"]
    if how["kind"] == "audio":
        a = how["audio"]
        cmd += ["-vn", "-map", f"0:{a['index']}"]
        if a["rate"] > 96000:  # DSD and the like
            cmd += ["-ar", "96000"]
        if how["codec"] == "flac":
            return cmd + ["-c:a", "flac", "-f", "flac", "pipe:1"], "audio/flac"
        return cmd + ["-c:a", "aac", "-b:a", "256k", "-f", "adts", "pipe:1"], "audio/aac"
    v, a = how["video"], how["audio"]
    cmd += ["-map", f"0:{v['index']}"]
    if how["copy_video"]:
        cmd += ["-c:v", "copy"]
    else:
        cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-pix_fmt", "yuv420p", "-g", "50"]
        if v["height"] > 1080:
            cmd += ["-vf", "scale=-2:1080"]
    if a is not None:
        cmd += ["-map", f"0:{a['index']}"]
        cmd += ["-c:a", "copy"] if how["copy_audio"] else ["-c:a", "aac", "-ac", "2", "-b:a", "192k"]
    return cmd + ["-f", "mpegts", "-muxdelay", "0", "pipe:1"], "video/mp2t"


class Transcode:
    """ffmpeg writing to a pipe that only empties as fast as the device pulls: a paused player holds it still."""

    def __init__(self, proc, mime: str):
        self.proc = proc
        self.mime = mime
        self.used = time.monotonic()
        self.lock = asyncio.Lock()

    @classmethod
    async def start(cls, path: str, how: dict, start: float) -> "Transcode":
        args, mime = ffmpeg_args(path, how, start)
        proc = await asyncio.create_subprocess_exec(
            *args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            limit=MAX_READ, start_new_session=True)
        return cls(proc, mime)

    async def chunks(self, length: int):
        """Up to `length` bytes of what comes next: as many as are ready once some are, and nothing at the end."""
        async with self.lock:
            self.used = time.monotonic()
            got, since = 0, None
            while got < length:
                wait = None if since is None else max(PULL_PATIENCE - (time.monotonic() - since), 0)
                try:
                    data = await asyncio.wait_for(self.proc.stdout.read(min(length - got, MAX_READ)), wait)
                except asyncio.TimeoutError:
                    break
                if not data:
                    break
                got += len(data)
                since = since or time.monotonic()
                yield data
            self.used = time.monotonic()

    async def close(self) -> None:
        if self.proc.returncode is None:
            try:
                self.proc.kill()
            except ProcessLookupError:
                pass
            await self.proc.wait()


class Transcodes:
    """One device's open transcodes."""

    def __init__(self):
        self.open: dict[str, Transcode] = {}

    def add(self, t: Transcode) -> str:
        while len(self.open) >= MAX_TRANSCODES:
            oldest = min(self.open, key=lambda k: self.open[k].used)
            asyncio.ensure_future(self.open.pop(oldest).close())
        tid = secrets.token_hex(8)
        self.open[tid] = t
        return tid

    def get(self, tid) -> Transcode:
        t = self.open.get(tid) if isinstance(tid, str) else None
        if t is None:
            raise ProtoError("not_found", "no such stream")
        return t

    async def close(self, tid) -> None:
        t = self.open.pop(tid, None) if isinstance(tid, str) else None
        if t:
            await t.close()

    async def close_idle(self) -> None:
        now = time.monotonic()
        for tid in [k for k, t in self.open.items() if now - t.used > IDLE_CLOSE and not t.lock.locked()]:
            await self.close(tid)

    async def close_all(self) -> None:
        for tid in list(self.open):
            await self.close(tid)


# -- the other end: this computer plays another computer's library ----------------------------


class RemoteProgress:
    """Stands in for movies.Progress while another computer's film plays here: how far it got goes back
    to that computer, which keeps the record, now and then and when it ends."""

    def __init__(self, channel, spawn):
        self.channel, self.spawn = channel, spawn
        self.sent: dict[str, float] = {}
        self.last: tuple | None = None

    def note(self, rel: str, position: float, length: float | None) -> None:
        self.last = (rel, position, length)
        if abs(position - self.sent.get(rel, -PROGRESS_EVERY)) >= PROGRESS_EVERY:
            self._send()

    def save(self) -> None:
        self._send()

    def _send(self) -> None:
        if not self.last or self.channel.closed.is_set():
            return
        rel, position, length = self.last
        if self.sent.get(rel) == position:
            return
        self.sent[rel] = position
        self.spawn(self._post({"t": "movies_progress", "path": rel, "position": position, "length": length or 0}))

    async def _post(self, msg: dict) -> None:
        try:
            await self.channel.request(msg)
        except (ProtoError, ConnectionError, asyncio.TimeoutError) as e:
            log.info("couldn't report watching progress: %s", e)


def library_server(channel, lib: str):
    """Another computer's music or films, served to mpv here; mpv decodes anything, so files go as they are."""
    from .phoneplay import RangeServer

    class LibraryServer(RangeServer):
        async def describe(self, f: dict) -> tuple[int, str]:
            if "size" not in f:
                res = await channel.request({"t": "stream_open", "lib": lib, "path": f["path"]})
                if res.get("mode") != "file":
                    raise ProtoError("unsupported")
                f["size"], f["mime"] = int(res["size"]), res.get("mime") or mime_of(f["name"])
            return f["size"], f["mime"]

        async def read(self, f: dict, offset: int, length: int):
            end = offset + length
            while offset < end:
                res = await channel.request({"t": "stream_read", "lib": lib, "path": f["path"],
                                             "offset": offset, "length": min(MAX_READ, end - offset)})
                inc = res["_in"]
                got = 0
                try:
                    async for chunk in inc.chunks():
                        got += len(chunk)
                        yield chunk
                finally:
                    if not inc.done:
                        inc.abort()
                if not got:
                    return  # the file shrank
                offset += got

    return LibraryServer()
