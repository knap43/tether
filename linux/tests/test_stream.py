"""Streaming the music and films to a device that plays them itself: what is sent as it is and what is
converted, reading in windows, pulling a conversion, progress coming back, and another computer's mpv
reading through the local server.

Run:  python3 tests/test_stream.py
"""

import asyncio
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import aiohttp  # noqa: E402

from test_e2e import make_node, pair  # noqa: E402
from tether import streaming  # noqa: E402
from tether.errors import ProtoError  # noqa: E402

# What a typical phone decodes, as Android names it.
PHONE = ["video/avc", "video/hevc", "video/x-vnd.on2.vp9", "audio/mp4a-latm", "audio/mpeg", "audio/opus",
         "audio/vorbis", "audio/flac", "audio/raw"]


def ffmpeg(*args):
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args], check=True)


def ffprobe(path: Path) -> dict:
    out = subprocess.run(["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)],
                         check=True, capture_output=True).stdout
    return json.loads(out)


def code_of(fn, *args):
    try:
        fn(*args)
    except ProtoError as e:
        return e.code
    return None


def test_plan():
    def info(fmt, v=None, a=None, pix="yuv420p", height=720):
        return {"format": fmt, "duration": 60.0, "tags": {},
                "video": v and {"index": 0, "codec": v, "pix_fmt": pix, "height": height},
                "audio": a and {"index": 1, "codec": a, "channels": 2, "rate": 48000}}

    assert streaming.plan(info("mov,mp4,m4a,3gp,3g2,mj2", "h264", "aac"), PHONE) is None
    assert streaming.plan(info("matroska,webm", "h264", "aac"), None) is None  # mpv plays anything
    assert streaming.plan(None, PHONE) is None  # without ffprobe, try it as it is
    how = streaming.plan(info("matroska,webm", "h264", "dts"), PHONE)
    assert how["copy_video"] and not how["copy_audio"]
    how = streaming.plan(info("avi", "mpeg4", "mp3"), PHONE)
    assert not how["copy_video"] and how["copy_audio"]
    how = streaming.plan(info("matroska,webm", "h264", "aac", pix="yuv420p10le"), PHONE)
    assert not how["copy_video"]  # 10-bit H.264 is beyond almost every phone
    how = streaming.plan(info("mov,mp4,m4a,3gp,3g2,mj2", "hevc", "aac"), PHONE, attempt=1)
    assert how["copy_video"] and how["copy_audio"]  # the first retry changes the container only
    how = streaming.plan(info("mov,mp4,m4a,3gp,3g2,mj2", "hevc", "aac"), PHONE, attempt=2)
    assert not how["copy_video"] and not how["copy_audio"]
    assert streaming.plan(info("ape", a="ape"), PHONE)["codec"] == "flac"
    assert streaming.plan(info("ape", a="ape"), ["audio/mp4a-latm"])["codec"] == "aac"
    assert code_of(streaming.plan, info("bin"), PHONE) == "unsupported"
    args, mime = streaming.ffmpeg_args("in.mkv", streaming.plan(info("avi", "mpeg4", "mp3", height=2160), PHONE), 12.5)
    assert mime == "video/mp2t" and args[args.index("-ss") + 1] == "12.500" and "scale=-2:1080" in args
    print("ok  what is converted, and how")


async def read_all(sb, lib, path, size) -> bytes:
    out, offset = bytearray(), 0
    while offset < size:
        res = await sb.request({"t": "stream_read", "lib": lib, "path": path, "offset": offset, "length": streaming.MAX_READ})
        assert res["size"] == size and res["length"] == min(streaming.MAX_READ, size - offset)
        async for chunk in res["_in"].chunks():
            out += chunk
        offset = len(out)
    return bytes(out)


async def pull_all(sb, tid) -> bytes:
    out = bytearray()
    while True:
        res = await sb.request({"t": "stream_pull", "id": tid, "length": streaming.MAX_READ})
        got = 0
        async for chunk in res["_in"].chunks():
            out += chunk
            got += len(chunk)
        if not got:
            return bytes(out)


async def main(root: Path):
    music, films = root / "Music", root / "Movies"
    (music / "Album").mkdir(parents=True)
    (films / "Show").mkdir(parents=True)
    ffmpeg("-f", "lavfi", "-i", "sine=frequency=440:duration=3", "-metadata", "title=Plain", "-metadata", "artist=Tester",
           str(music / "Album" / "01 plain.flac"))
    ffmpeg("-f", "lavfi", "-i", "sine=frequency=550:duration=3", "-c:a", "wavpack", str(music / "Album" / "02 odd.wv"))
    ffmpeg("-f", "lavfi", "-i", "testsrc=size=320x240:rate=25:duration=4", "-f", "lavfi", "-i", "sine=duration=4",
           "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(films / "Show" / "Show s01e01.mp4"))
    ffmpeg("-f", "lavfi", "-i", "testsrc=size=320x240:rate=25:duration=4", "-f", "lavfi", "-i", "sine=duration=4",
           "-c:v", "mpeg2video", "-c:a", "mp2", "-shortest", str(films / "Show" / "Show s01e02.mkv"))

    A = make_node(root, "A", 48491, {"music_dir": str(music), "movies_dir": str(films), "phone_play": False})
    B = make_node(root, "B", 48591, {"device_type": "phone"})
    await A.start(with_dav=False, with_discovery=False)
    await B.start(with_dav=False, with_discovery=False)
    await pair(A, B, 48591)
    sb = B.sessions[A.identity.id].channel

    # --- browsing works for streaming alone, with playing here turned off
    listed = await sb.request({"t": "music_list", "path": "/Album"})
    assert [e["name"] for e in listed["entries"]] == ["01 plain.flac", "02 odd.wv"]
    q = await sb.request({"t": "stream_queue", "lib": "music", "path": "Album/02 odd.wv"})
    assert [i["path"] for i in q["items"]] == ["Album/01 plain.flac", "Album/02 odd.wv"] and q["first"] == 1
    print("ok  browsing and queueing")

    # --- what the phone decodes goes as it is, read in windows
    flac = music / "Album" / "01 plain.flac"
    res = await sb.request({"t": "stream_open", "lib": "music", "path": "Album/01 plain.flac", "decodes": PHONE})
    assert res["mode"] == "file" and res["size"] == flac.stat().st_size and res["title"] == "Plain"
    assert res["artist"] == "Tester" and 2.9 < res["duration"] < 3.1
    assert await read_all(sb, "music", "Album/01 plain.flac", res["size"]) == flac.read_bytes()
    res = await sb.request({"t": "stream_read", "lib": "music", "path": "Album/01 plain.flac", "offset": 10, "length": 5})
    assert b"".join([c async for c in res["_in"].chunks()]) == flac.read_bytes()[10:15]
    print("ok  sent as it is")

    # --- what it doesn't is converted as it's pulled
    res = await sb.request({"t": "stream_open", "lib": "music", "path": "Album/02 odd.wv", "decodes": PHONE})
    assert res["mode"] == "transcode" and res["mime"] == "audio/flac"
    out = root / "odd.flac"
    out.write_bytes(await pull_all(sb, res["id"]))
    assert ffprobe(out)["streams"][0]["codec_name"] == "flac"
    await sb.request({"t": "stream_close", "id": res["id"]})

    res = await sb.request({"t": "stream_open", "lib": "movies", "path": "Show/Show s01e02.mkv", "decodes": PHONE, "start": 1})
    assert res["mode"] == "transcode" and res["mime"] == "video/mp2t" and res["start"] == 1
    out = root / "ep2.ts"
    out.write_bytes(await pull_all(sb, res["id"]))
    probed = ffprobe(out)
    assert probed["format"]["format_name"] == "mpegts"
    assert sorted(s["codec_name"] for s in probed["streams"]) == ["aac", "h264"]
    assert 2.5 < float(probed["format"]["duration"]) < 3.5  # from a second in
    await sb.request({"t": "stream_close", "id": res["id"]})
    try:
        await sb.request({"t": "stream_pull", "id": res["id"]})
        raise AssertionError("a closed stream was pulled")
    except ProtoError as e:
        assert e.code == "not_found"

    res = await sb.request({"t": "stream_open", "lib": "movies", "path": "Show/Show s01e01.mp4", "decodes": PHONE})
    assert res["mode"] == "file"
    res = await sb.request({"t": "stream_open", "lib": "movies", "path": "Show/Show s01e01.mp4", "decodes": PHONE, "attempt": 1})
    assert res["mode"] == "transcode"  # it didn't play as it was, so it's repackaged
    assert len(B.sessions[A.identity.id].transcodes.open) == 0
    assert len(A.sessions[B.identity.id].transcodes.open) == 1
    print("ok  converted as it's pulled")

    # --- the library's edges hold
    for bad in ({"lib": "music", "path": "../Movies/Show/Show s01e01.mp4"}, {"lib": "movies", "path": "/etc/passwd"},
                {"lib": "elsewhere", "path": "x"}, {"lib": "music", "path": "Album"}):
        try:
            await sb.request({"t": "stream_read", "offset": 0, "length": 10, **bad})
            raise AssertionError(f"read {bad}")
        except ProtoError as e:
            assert e.code in ("denied", "not_found", "bad_request"), e.code
    try:
        await sb.request({"t": "stream_read", "lib": "music", "path": "Album/01 plain.flac", "offset": 0,
                          "length": streaming.MAX_READ + 1})
        raise AssertionError("an oversized read was accepted")
    except ProtoError as e:
        assert e.code == "bad_request"
    print("ok  confined to the library")

    # --- progress watched elsewhere lands in the same record
    await sb.request({"t": "movies_progress", "path": "Show/Show s01e01.mp4", "position": 120, "length": 1000})
    top = await sb.request({"t": "movies_list", "path": "/"})
    assert [e["path"] for e in top["continue"]] == ["Show/Show s01e01.mp4"] and top["continue"][0]["position"] == 120
    q = await sb.request({"t": "stream_queue", "lib": "movies", "path": "Show/Show s01e01.mp4", "resume": True})
    assert q["items"][0] == {"path": "Show/Show s01e01.mp4", "start": 120} and q["items"][1] == {"path": "Show/Show s01e02.mkv"}
    print("ok  progress")

    # --- another computer's mpv reads through a local server, ranges and all
    server = streaming.library_server(sb, "movies")
    [url] = await server.start([{"id": "0", "name": "Show s01e01.mp4", "path": "Show/Show s01e01.mp4"}])
    whole = (films / "Show" / "Show s01e01.mp4").read_bytes()
    async with aiohttp.ClientSession() as http:
        async with http.get(url) as r:
            assert r.status == 200 and await r.read() == whole
        async with http.get(url, headers={"Range": "bytes=100-199"}) as r:
            assert r.status == 206 and await r.read() == whole[100:200]
        async with http.get(url.replace(server.token, "wrong")) as r:
            assert r.status == 404
    await server.stop()
    print("ok  served to mpv")

    # --- and it can all be turned off
    A.cfg["media_stream"] = False
    for msg in ({"t": "stream_open", "lib": "music", "path": "Album/01 plain.flac"}, {"t": "music_list", "path": "/"}):
        try:
            await sb.request(msg)
            raise AssertionError(f"{msg['t']} while turned off")
        except ProtoError as e:
            assert e.code in ("denied", "unsupported"), e.code
    print("ok  turned off")

    B.sessions[A.identity.id].channel.close()
    await asyncio.sleep(0.3)
    assert not A.sessions.get(B.identity.id) or not A.sessions[B.identity.id].transcodes.open
    print("ALL PASSED")


if __name__ == "__main__":
    if not streaming.available():
        sys.exit("needs ffmpeg and ffprobe")
    test_plan()
    root = Path(tempfile.mkdtemp(prefix="tether-stream-"))
    try:
        asyncio.run(asyncio.wait_for(main(root), 90))
    finally:
        shutil.rmtree(root, ignore_errors=True)
