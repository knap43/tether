"""The daemon core: sessions, pairing, clipboard, transfers, browsing, sync."""

import asyncio
import base64
import sys
import hashlib
import json
import logging
import os
import pwd
import re
import shutil
import signal
import time
from pathlib import Path
from urllib.parse import quote, urlsplit

from . import bookmarks, clipboard, nautilus
from .channel import CHUNK, Channel, StreamAborted
from .config import Config, Introductions, Paths, PeerStore
from .crypto import HandshakeError, Identity, b64d, b64e, handshake
from .desknotify import REASON_DISMISSED, DesktopNotifier
from .discovery import Discovery
from .errors import ProtoError, from_oserror
from .fsops import TMP_PREFIX, Shares
from .media import Media
from .sleepwatch import SleepWatch
from . import phoneaudio
from . import movies
from . import music
from . import phoneplay
from . import streaming
from . import remoteinput
from . import phonescreen
from .transfers import Transfer, Transfers
from .sync import BaseState, FolderIndex, now_ms, plan, remove_empty_parents, safe_rel, tmp_path_for

log = logging.getLogger("tether")

PAIR_TIMEOUT = 120
RECONNECT_INTERVAL = 30
MAX_UNTRUSTED = 4
INDEX_PART = 5000
MAX_OUTPUT = 64 * 1024
AUDIO_ASK_TIMEOUT = 90  # how long the phone has to accept a request to stream its audio or screen
DEFAULT_PORT = 47291
MAX_INTRODUCED = 64


def user_shell() -> str:
    """The user's login shell (from the account, not $SHELL, which a service may not set)."""
    try:
        sh = pwd.getpwuid(os.getuid()).pw_shell
    except KeyError:
        sh = ""
    return sh if sh and os.access(sh, os.X_OK) else "/bin/sh"


async def run_command(line: str, timeout: float) -> dict:
    """Runs a command line in the user's login shell; returns exit status and combined output (capped)."""
    shell = user_shell()
    # A login shell reads the user's startup files (config.fish, .zprofile, .bash_profile),
    # so their PATH, functions and environment apply. /bin/sh stays as plain `sh -c`.
    args = [shell, "-c", line] if os.path.basename(shell) == "sh" else [shell, "-l", "-c", line]
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        cwd=os.path.expanduser("~"), start_new_session=True,
    )
    buf = bytearray()
    truncated = False

    async def pump():
        nonlocal truncated
        while chunk := await proc.stdout.read(65536):
            room = MAX_OUTPUT - len(buf)
            if room > 0:
                buf.extend(chunk[:room])
            if len(chunk) > room:
                truncated = True

    reader = asyncio.ensure_future(pump())
    timed_out = False
    try:
        await asyncio.wait_for(proc.wait(), timeout)
    except asyncio.TimeoutError:
        timed_out = True
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        await proc.wait()
    # Programs started in the background may keep the pipe open; don't wait for them.
    try:
        await asyncio.wait_for(asyncio.shield(reader), 1.0)
    except asyncio.TimeoutError:
        reader.cancel()
    return {"exit": proc.returncode, "output": buf.decode("utf-8", "replace"),
            "truncated": truncated, "timed_out": timed_out}


async def file_chunks(f, length: int, transfer: Transfer | None = None):
    left = length
    while left > 0:
        data = await asyncio.to_thread(f.read, min(CHUNK * 4, left))
        if not data:
            raise ProtoError("changed", "file shrank while sending")
        left -= len(data)
        if transfer is not None:
            transfer.add(len(data))
        yield data


async def bytes_chunks(data: bytes):
    for i in range(0, len(data), CHUNK):
        yield data[i : i + CHUNK]


async def read_all(inc, limit: int) -> bytes:
    buf = bytearray()
    async for c in inc.chunks():
        buf.extend(c)
        if len(buf) > limit:
            inc.abort()
            raise ProtoError("bad_request", "too large")
    return bytes(buf)


def disk_state(path):
    try:
        st = os.stat(path)
        return (st.st_size, st.st_mtime_ns)
    except FileNotFoundError:
        return None


def clean_name(name) -> str:
    name = os.path.basename(str(name or "")).replace("\0", "")
    name = re.sub(r"[\x00-\x1f]", "", name).strip()
    if name in ("", ".", "..") or name.startswith(".tether"):
        name = "file"
    return name[:200]


def unique_path(d: Path, name: str) -> Path:
    p = d / name
    stem, ext = os.path.splitext(name)
    i = 1
    while p.exists():
        p = d / f"{stem} ({i}){ext}"
        i += 1
    return p


class Session:
    def __init__(self, node: "Node", hs, is_client: bool, addr):
        self.node = node
        self.hs = hs
        self.peer_id = hs.peer_id
        self.name = hs.peer_name
        self.type = hs.peer_type
        self.addr = addr
        self.is_client = is_client
        self.client_id = node.identity.id if is_client else hs.peer_id
        self.trusted = hs.peer_id in node.peers
        self.channel = Channel(hs.framer, is_client, node.handle, label=self.name)
        self.channel.session = self
        self.pair: dict | None = None
        self.remote_index: dict[str, dict] = {}
        self.index_parts: dict[str, dict] = {}
        self.bases: dict[str, BaseState] = {}
        self.sent_digest: dict[str, str] = {}
        self.sync_event = asyncio.Event()
        self.index_lock = asyncio.Lock()
        self.battery: dict | None = None
        self.notifs: dict[str, int] = {}  # phone notification key -> desktop notification id
        self.audio = "off"  # phone audio playing here: off | starting | on
        self.audio_asked = 0.0
        self.screen = "off"  # phone screen showing here: off | starting | on
        self.screen_asked = 0.0
        self.intro_sent = False  # we sent intro_ok on this (untrusted) session
        self.intro_remote = False  # the peer sent intro_ok
        self.transcodes = streaming.Transcodes()  # our films and music it's playing, converted as it goes

    def info(self) -> dict:
        return {"id": self.peer_id, "name": self.name, "type": self.type, "addr": self.addr[0] if self.addr else None}


class Node:
    def __init__(self, paths: Paths):
        self.paths = paths
        self.cfg = Config(paths)
        self.identity = Identity.load_or_create(paths.identity_file)
        self.peers = PeerStore(paths.peers_file)
        self.intros = Introductions(paths.intros_file)
        self.sessions: dict[str, Session] = {}
        self.untrusted: set[Session] = set()
        self.connecting: set[str] = set()
        self.shares = Shares(self.cfg["shares"])
        self.indexes: dict[str, FolderIndex] = {}
        self.scan_lock = asyncio.Lock()
        self.subscribers: set = set()
        self.discovery = Discovery(self, self.cfg["discovery_port"])
        self.clip = clipboard.choose(self.cfg["clipboard_backend"], self.on_local_clip, self.on_local_clip_image)
        self.last_clip = None
        self.last_clip_image: str | None = None
        self.transfers = Transfers(self.emit)
        self.media = Media()
        self.desk = DesktopNotifier(self._on_notif_action, self._on_notif_closed)
        self.notif_map: dict[int, dict] = {}  # desktop id -> {peer, key, title, app, acted}
        self.notif_apps: dict[str, str] = {}  # package -> label, seen this run
        self.low_battery: set[str] = set()
        self.audio_in = None  # (session, Incoming) of the phone audio stream playing here
        self.audio_sink = phoneaudio.PacatSink
        self.audio_out = None  # the sink playing it
        self.audio_sent_volume: float | None = None  # last volume the streaming phone was told
        self.screen_in = None  # (session, Incoming) of the phone screen stream showing here
        self.screen_sink = phonescreen.ViewerSink
        self.player = None  # what the phone asked us to play: (Player, FileServer or None, session)
        self.music = None  # the MusicPlayer the phone is steering
        self.movie_progress = movies.Progress(self.paths.data_dir / "movie_progress.json")
        self.play_peer = None  # the phone told about what's playing
        self.streaming = None  # (Player, LibraryServer) while another computer's music or films play here
        self.remote = None  # (RemoteInput, session) while a phone is using the mouse and keyboard
        self.remote_input = remoteinput.RemoteInput
        self.suspend_command = ["pmset", "sleepnow"] if sys.platform == "darwin" else ["systemctl", "suspend"]
        self.tasks: set[asyncio.Task] = set()
        self.sleepwatch = SleepWatch(self.before_sleep, self.after_wake)
        self.asleep: set[str] = set()  # peers that told us they went to sleep, until they're back
        self.load_sync_folders()

    # -- lifecycle ----------------------------------------------------------

    def spawn(self, coro):
        t = asyncio.ensure_future(coro)
        self.tasks.add(t)
        t.add_done_callback(self._task_done)
        return t

    def _task_done(self, t):
        self.tasks.discard(t)
        if not t.cancelled() and t.exception():
            log.warning("background task failed: %r", t.exception())

    async def start(self, with_dav: bool = True, with_discovery: bool = True) -> None:
        self.server = await asyncio.start_server(self._accept, "0.0.0.0", self.cfg["port"])
        log.info("device %s (%s) listening on %d", self.cfg["name"], self.identity.id[:12], self.cfg["port"])
        if with_discovery:
            await self.discovery.start()
        await self.clip.start()
        if with_dav:
            from .davserver import DavServer

            self.dav = DavServer(self)
            await self.dav.start()
        self.sync_desktop()
        self.spawn(self._scan_loop())
        self.spawn(self._reconnect_loop())
        self.spawn(self._sweep_transcodes())
        self.spawn(self.desk.watch())
        if with_discovery:
            self.spawn(self.sleepwatch.watch())

    # -- connections --------------------------------------------------------

    def is_connected(self, peer_id: str) -> bool:
        s = self.sessions.get(peer_id)
        return bool(s and not s.channel.closed.is_set())

    def connected(self) -> list[Session]:
        return [s for s in self.sessions.values() if not s.channel.closed.is_set()]

    async def _accept(self, reader, writer):
        s = await self._establish(reader, writer, False, writer.get_extra_info("peername"))
        if s:
            await self._serve(s)

    async def connect(self, host: str, port: int) -> Session:
        reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), 5)
        s = await self._establish(reader, writer, True, (host, port))
        if s is None:
            raise ConnectionError("handshake failed or duplicate session")
        self.spawn(self._serve(s))
        return s

    async def _establish(self, reader, writer, is_client, addr) -> Session | None:
        try:
            hs = await handshake(reader, writer, self.identity, is_client, self.cfg["name"],
                                 self.cfg.get("device_type", "desktop"))
        except (HandshakeError, asyncio.TimeoutError, asyncio.IncompleteReadError, OSError, ValueError) as e:
            log.info("handshake with %s failed: %s", addr, e)
            writer.close()
            return None
        s = Session(self, hs, is_client, addr)
        if s.trusted:
            if not self._register(s):
                hs.framer.close()
                return None
            self.asleep.discard(s.peer_id)
            if self.peers.set_name(s.peer_id, s.name):
                self.sync_desktop()  # renamed: the sidebar and the Files scripts follow
            if is_client:
                self.peers.set_addr(s.peer_id, addr, s.name)
            self.spawn(self._on_trusted(s))
        else:
            if len(self.untrusted) >= MAX_UNTRUSTED:
                hs.framer.close()
                return None
            self.untrusted.add(s)
            s.channel.spawn(self._expire_untrusted(s))
            if self.intros.accepted(s.peer_id):
                s.channel.spawn(self._send_intro_ok(s))
        log.info("session with %s (%s, %s)", s.name, s.peer_id[:12], "trusted" if s.trusted else "unpaired")
        return s

    async def _expire_untrusted(self, s: Session) -> None:
        await asyncio.sleep(PAIR_TIMEOUT)
        if not s.trusted and s.pair is None:
            s.channel.close()

    def _register(self, s: Session) -> bool:
        old = self.sessions.get(s.peer_id)
        if old is not None and old is not s and not old.channel.closed.is_set():
            smaller = min(self.identity.id, s.peer_id)
            if not (s.client_id == smaller or old.client_id != smaller):
                return False
            old.channel.close()
        self.sessions[s.peer_id] = s
        return True

    async def _serve(self, s: Session) -> None:
        try:
            await s.channel.run()
        finally:
            self.untrusted.discard(s)
            self.spawn(s.transcodes.close_all())
            if self.sessions.get(s.peer_id) is s:
                del self.sessions[s.peer_id]
                self.emit_status()
                for nid in list(s.notifs.values()):
                    self.notif_map.pop(nid, None)
                    self.spawn(self.desk.close(nid))

    async def _on_trusted(self, s: Session) -> None:
        self.emit_status()
        s.channel.spawn(self._sync_worker(s))
        await self._introduce(s)
        if s.type == "phone":
            await self._send_host_info(s)
        await self._send_indexes(s)

    def on_beacon(self, peer_id: str, host: str, port: int) -> None:
        if peer_id in self.peers:
            self.peers.set_addr(peer_id, (host, port))
        elif self.intros.accepted(peer_id):
            self.intros.set_addr(peer_id, (host, port))
        else:
            return
        if self.identity.id < peer_id:
            self.spawn(self._try_connect(peer_id, host, port))

    async def _try_connect(self, peer_id, host, port) -> None:
        pairing = any(s.peer_id == peer_id and not s.channel.closed.is_set() for s in self.untrusted)
        if self.is_connected(peer_id) or pairing or peer_id in self.connecting:
            return
        self.connecting.add(peer_id)
        try:
            await self.connect(host, port)
        except (OSError, asyncio.TimeoutError, ConnectionError) as e:
            log.debug("connect to %s:%s failed: %s", host, port, e)
        finally:
            self.connecting.discard(peer_id)

    async def before_sleep(self) -> None:
        """This computer is about to sleep: say so, so devices don't show it as connected."""
        sessions = self.connected()
        await asyncio.gather(*(asyncio.wait_for(s.channel.send({"t": "sleeping"}), 1) for s in sessions),
                             return_exceptions=True)
        for s in sessions:
            s.channel.close()
        log.info("going to sleep; told %d device(s)", len(sessions))

    async def after_wake(self) -> None:
        log.info("awake; reconnecting")
        self.reconnect_now()
        if self.discovery.transport:
            self.discovery.announce()

    def reconnect_now(self) -> None:
        for pid, p in list(self.peers.peers.items()):
            if p.get("addr") and not self.is_connected(pid):
                self.spawn(self._try_connect(pid, p["addr"][0], p["addr"][1]))

    async def _h_sleeping(self, s, msg):
        """A computer is going to sleep."""
        self.asleep.add(s.peer_id)
        s.channel.close()

    async def _reconnect_loop(self) -> None:
        while True:
            for pid, p in list(self.peers.peers.items()):
                if p.get("addr") and not self.is_connected(pid):
                    self.spawn(self._try_connect(pid, p["addr"][0], p["addr"][1]))
            for pid, e in list(self.intros.pending.items()):
                if e.get("accepted") and e.get("addr") and self.identity.id < pid:
                    self.spawn(self._try_connect(pid, e["addr"][0], e["addr"][1]))
            for hp in self.cfg["static_peers"]:
                host, _, port = hp.rpartition(":")
                if host and not any(s.addr and s.addr[0] == host for s in self.connected()):
                    self.spawn(self._try_connect("static:" + hp, host, int(port)))
            await asyncio.sleep(RECONNECT_INTERVAL)

    # -- dispatch -----------------------------------------------------------

    async def handle(self, ch: Channel, msg: dict) -> None:
        s: Session = ch.session
        t = msg.get("t")
        if t in ("pair_req", "pair_ok", "pair_no"):
            return await self._on_pair(s, t)
        if t == "intro_ok":
            return await self._on_intro_ok(s)
        if t == "unpaired":
            if self.peers.remove(s.peer_id):
                self.intros.block(s.peer_id)
                log.info("%s forgot us; unpaired", s.name)
                self.notify("Unpaired", f"{s.name} no longer trusts this computer")
            ch.close()
            return
        if not s.trusted:
            # Mid-pairing the peer may already trust us; don't make it forget us.
            if self._find_pairing(s.peer_id) is None:
                await ch.send({"t": "unpaired"})
            ch.close()
            return
        h = getattr(self, "_h_" + str(t), None)
        if h is None:
            raise ProtoError("unsupported")
        await h(s, msg)

    # -- pairing ------------------------------------------------------------

    def _find_pairing(self, peer_id) -> Session | None:
        for s in list(self.untrusted) + list(self.sessions.values()):
            if s.peer_id == peer_id and s.pair is not None and not s.channel.closed.is_set():
                return s
        return None

    async def start_pairing(self, peer_id: str | None = None, addr: str | None = None) -> Session:
        if addr:
            host, _, port = addr.rpartition(":")
            host, port = (host, int(port)) if host else (addr, self.cfg["port"])
        else:
            d = self.discovery.recent().get(peer_id)
            if not d:
                raise ProtoError("not_found", "device not seen on the network")
            host, port = d["addr"], d["port"]
        s = await self.connect(host, port)
        s.pair = {"local": None, "remote": None, "initiator": True}
        await s.channel.send({"t": "pair_req"})
        self._pair_prompt(s)
        return s

    def _pair_prompt(self, s: Session) -> None:
        self.emit({"ev": "pair_request", "id": s.peer_id, "name": s.name, "sas": s.hs.sas,
                   "initiator": s.pair["initiator"]})
        if not s.pair["initiator"]:
            self.notify("Pairing request", f"{s.name} wants to pair. Code: {s.hs.sas}")
        s.channel.spawn(self._pair_timeout(s))

    async def _pair_timeout(self, s: Session) -> None:
        await asyncio.sleep(PAIR_TIMEOUT)
        if s.pair is not None:
            s.pair = None
            self.emit({"ev": "pair_failed", "id": s.peer_id, "reason": "timeout"})
            if not s.trusted:
                s.channel.close()

    async def _on_pair(self, s: Session, t: str) -> None:
        if t == "pair_req":
            if s.pair is None:
                s.pair = {"local": None, "remote": None, "initiator": False}
                self._pair_prompt(s)
        elif t == "pair_ok":
            if s.pair is not None:
                s.pair["remote"] = True
                self._maybe_paired(s)
        elif t == "pair_no":
            if s.pair is not None:
                s.pair = None
                self.emit({"ev": "pair_failed", "id": s.peer_id, "reason": "rejected"})
                if not s.trusted:
                    s.channel.close()

    async def confirm_pairing(self, peer_id: str, accept: bool) -> None:
        s = self._find_pairing(peer_id)
        if s is None:
            raise ProtoError("not_found", "no pairing in progress with that device")
        if not accept:
            s.pair = None
            await s.channel.send({"t": "pair_no"})
            self.emit({"ev": "pair_failed", "id": peer_id, "reason": "rejected"})
            if not s.trusted:
                s.channel.close()
            return
        s.pair["local"] = True
        await s.channel.send({"t": "pair_ok"})
        self._maybe_paired(s)

    def _maybe_paired(self, s: Session) -> None:
        if not (s.pair and s.pair["local"] and s.pair["remote"]):
            return
        s.pair = None
        self._promote(s)

    def _promote(self, s: Session, introducer: str | None = None) -> None:
        """Stores the peer and makes its session trusted in place."""
        addr = list(s.addr) if s.is_client else None
        intro = self.intros.forget(s.peer_id)
        if addr is None and intro and intro.get("addr"):
            addr = intro["addr"]
        self.peers.add(s.peer_id, s.name, b64e(s.hs.peer_spki), s.type, addr)
        self.sync_desktop()
        s.trusted = True
        self.untrusted.discard(s)
        # Both sides may have dialled; the shared rule keeps the same session on each end.
        if not self._register(s):
            s.channel.close()
            return
        by = (self.peers.get(introducer) or {}).get("name") if introducer else None
        log.info("paired with %s%s", s.name, f" (introduced by {by})" if by else "")
        self.emit({"ev": "paired", "id": s.peer_id, "name": s.name, "introduced_by": by})
        self.notify("Paired", f"Paired with {s.name}" + (f", introduced by {by}" if by else ""))
        self.spawn(self._on_trusted(s))

    # -- introductions (a device paired with both sides vouches for each) ---------

    @staticmethod
    def _introducible(a_type, b_type) -> bool:
        """Phones are introduced to computers and computers to phones."""
        return (a_type == "phone") != (b_type == "phone")

    def _intro_entry(self, pid: str) -> dict | None:
        p = self.peers.get(pid)
        if p is None:
            return None
        addr = p.get("addr")
        s = self.sessions.get(pid)
        if not addr and s is not None and s.addr:
            addr = [s.addr[0], DEFAULT_PORT]
        return {"id": pid, "name": p["name"], "type": p.get("type"), "key": p["key"], "addr": addr}

    async def _introduce(self, s: Session) -> None:
        """Tells a newly trusted peer about our other devices, and them about it."""
        if self.cfg.get("device_type", "desktop") == "phone":
            return
        others = [e for pid, p in list(self.peers.peers.items())
                  if pid != s.peer_id and self._introducible(s.type, p.get("type"))
                  and (e := self._intro_entry(pid)) is not None]
        if others:
            await s.channel.send({"t": "introduce", "peers": others[:MAX_INTRODUCED]})
        entry = self._intro_entry(s.peer_id)
        for o in self.connected():
            if o is not s and entry and self._introducible(o.type, s.type):
                o.channel.spawn(o.channel.send({"t": "introduce", "peers": [entry]}))

    async def _h_introduce(self, s, msg):
        items = msg.get("peers")
        if not isinstance(items, list):
            raise ProtoError("bad_request")
        for e in items[:MAX_INTRODUCED]:
            if not isinstance(e, dict) or not isinstance(e.get("id"), str) or not isinstance(e.get("key"), str):
                continue
            pid = e["id"]
            try:
                spki = b64d(e["key"])
            except ValueError:
                continue
            if hashlib.sha256(spki).hexdigest() != pid:
                continue  # the key must be the one the id names
            if pid == self.identity.id or pid in self.peers or pid in self.intros.blocked:
                continue
            addr = e.get("addr")
            if not (isinstance(addr, list) and len(addr) == 2 and isinstance(addr[0], str) and isinstance(addr[1], int)):
                addr = None
            old = self.intros.get(pid)
            if old is not None:
                if addr and not old.get("addr"):
                    self.intros.set_addr(pid, addr)
                continue
            if not self.cfg["accept_introductions"]:
                log.info("%s introduced %s; ignored (accept_introductions is off)", s.name, e.get("name"))
                continue
            name = str(e.get("name") or "device")[:100]
            self.intros.add(pid, {"name": name, "key": e["key"], "type": str(e.get("type") or ""),
                                  "addr": addr, "by": s.peer_id, "accepted": True})
            log.info("%s introduced %s (%s)", s.name, name, pid[:12])
            self.emit({"ev": "introduced", "id": pid, "name": name, "by": s.peer_id})
            if addr and self.identity.id < pid:
                self.spawn(self._try_connect(pid, addr[0], addr[1]))

    async def _send_intro_ok(self, s: Session) -> None:
        if s.intro_sent or s.trusted:
            return
        s.intro_sent = True
        # Queue the frame first, then promote without yielding: the peer's next messages
        # must find this session trusted, and ours must follow the intro_ok on the wire.
        sending = asyncio.ensure_future(s.channel.send({"t": "intro_ok"}))
        self._maybe_introduced(s)
        await sending

    async def _on_intro_ok(self, s: Session) -> None:
        s.intro_remote = True
        if s.trusted:
            return
        if not s.intro_sent and self.intros.accepted(s.peer_id):
            await self._send_intro_ok(s)
        else:
            self._maybe_introduced(s)

    def _maybe_introduced(self, s: Session) -> None:
        if s.trusted or not (s.intro_sent and s.intro_remote):
            return
        e = self.intros.get(s.peer_id)
        if not e or not e.get("accepted") or e.get("key") != b64e(s.hs.peer_spki):
            return
        self._promote(s, introducer=e.get("by"))

    async def unpair(self, peer_id: str) -> None:
        s = self.sessions.get(peer_id)
        if s:
            try:
                await s.channel.send({"t": "unpaired"})
            except ConnectionError:
                pass
            s.channel.close()
        if not self.peers.remove(peer_id):
            raise ProtoError("not_found")
        self.intros.block(peer_id)  # so other devices don't bring it back
        if isinstance(self.cfg["sidebar"], list) and peer_id in self.cfg["sidebar"]:
            self.cfg["sidebar"] = [i for i in self.cfg["sidebar"] if i != peer_id]
        self.sync_desktop()
        for f in self.paths.sync_dir.glob(f"base-{peer_id[:16]}-*.json"):
            f.unlink(missing_ok=True)
        self.emit_status()

    # -- clipboard ----------------------------------------------------------

    def on_local_clip(self, text: str) -> None:
        if not self.cfg["clipboard"] or not isinstance(text, str) or not text:
            return
        if len(text.encode()) > clipboard.MAX_TEXT or text == self.last_clip:
            return
        self.last_clip = text
        for s in self.connected():
            s.channel.spawn(s.channel.send({"t": "clip", "text": text}))

    async def _h_clip(self, s: Session, msg: dict) -> None:
        text = msg.get("text")
        if not isinstance(text, str):
            raise ProtoError("bad_request")
        if not self.cfg["clipboard"]:
            return
        self.last_clip = text
        await self.clip.set(text)
        self.emit({"ev": "clip_received", "from": s.peer_id, "length": len(text)})

    # -- quick send ---------------------------------------------------------

    async def send_file(self, peer_id: str, path: str) -> dict:
        s = self.sessions.get(peer_id)
        if s is None or s.channel.closed.is_set():
            raise ProtoError("not_found", "device not connected")
        p = Path(path).expanduser()
        if not p.is_file():
            raise ProtoError("not_found", f"{p} is not a file")

        def digest():
            h = hashlib.sha256()
            with open(p, "rb") as f:
                while b := f.read(1 << 20):
                    h.update(b)
            return h.hexdigest()

        sha = await asyncio.to_thread(digest)
        with open(p, "rb") as f:
            size = os.fstat(f.fileno()).st_size
            t = self.transfers.start(p.name, size, "out", s.peer_id, s.name)
            try:
                res = await s.channel.request(
                    {"t": "send", "name": p.name, "size": size, "sha256": sha}, upload=file_chunks(f, size, t)
                )
            except BaseException:
                t.finish("failed")
                raise
            t.finish("done")
        return {"path": str(p), "saved_as": res.get("name")}

    async def _h_send(self, s: Session, msg: dict) -> None:
        inc = msg["_in"]
        name = clean_name(msg.get("name"))
        size, sha = msg.get("size"), msg.get("sha256")
        d = self.cfg.download_dir
        d.mkdir(parents=True, exist_ok=True)
        tmp = d / f"{TMP_PREFIX}{os.urandom(6).hex()}"
        h = hashlib.sha256()
        n = 0
        t = self.transfers.start(name, size if isinstance(size, int) else None, "in", s.peer_id, s.name)
        t.incoming = inc
        try:
            with open(tmp, "wb") as f:
                async for c in inc.chunks():
                    await asyncio.to_thread(f.write, c)
                    h.update(c)
                    n += len(c)
                    t.add(len(c))
            if t.cancelled:
                raise ProtoError("cancelled")
            if (isinstance(size, int) and n != size) or (isinstance(sha, str) and h.hexdigest() != sha):
                raise ProtoError("io", "integrity check failed")
            final = unique_path(d, name)
            os.replace(tmp, final)
        except BaseException:
            t.finish("failed")
            raise
        finally:
            tmp.unlink(missing_ok=True)
        t.finish("done")
        await s.channel.reply(msg, name=final.name)
        log.info("received %s from %s", final, s.name)
        self.emit({"ev": "file_received", "from": s.peer_id, "path": str(final)})
        self.notify(f"File from {s.name}", final.name)

    # -- browsing (we are the server) -----------------------------------------

    async def _h_fs_list(self, s, msg):
        await s.channel.reply(msg, entries=await asyncio.to_thread(self.shares.list, msg.get("path")))

    async def _h_fs_stat(self, s, msg):
        await s.channel.reply(msg, entry=await asyncio.to_thread(self.shares.stat, msg.get("path")))

    async def _h_fs_read(self, s, msg):
        offset, length = msg.get("offset", 0), msg.get("length", -1)
        if not isinstance(offset, int) or not isinstance(length, int):
            raise ProtoError("bad_request")
        f, size, length = self.shares.open_read(msg.get("path"), offset, length)
        with f:
            await s.channel.reply_stream(msg, file_chunks(f, length), size=size, length=length)

    async def _h_fs_write(self, s, msg):
        inc = msg["_in"]
        tmp, final = self.shares.begin_write(msg.get("path"))
        try:
            with open(tmp, "wb") as f:
                async for c in inc.chunks():
                    await asyncio.to_thread(f.write, c)
            os.replace(tmp, final)
        except OSError as e:
            raise from_oserror(e) from None
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        await s.channel.reply(msg)

    async def _h_fs_mkdir(self, s, msg):
        await asyncio.to_thread(self.shares.mkdir, msg.get("path"))
        await s.channel.reply(msg)

    async def _h_fs_delete(self, s, msg):
        await asyncio.to_thread(self.shares.delete, msg.get("path"))
        await s.channel.reply(msg)

    async def _h_fs_move(self, s, msg):
        await asyncio.to_thread(self.shares.move, msg.get("from"), msg.get("to"), bool(msg.get("overwrite")))
        await s.channel.reply(msg)

    # -- sync ---------------------------------------------------------------

    def load_sync_folders(self) -> None:
        self.paths.sync_dir.mkdir(parents=True, exist_ok=True)
        self.indexes = {
            fid: FolderIndex(fid, path, self.paths.sync_dir) for fid, path in self.cfg.sync_folders().items()
        }

    async def _scan_loop(self) -> None:
        while True:
            await self.rescan()
            await asyncio.sleep(self.cfg["scan_interval"])

    async def rescan(self) -> None:
        changed = False
        async with self.scan_lock:
            for idx in list(self.indexes.values()):
                if await asyncio.to_thread(idx.scan):
                    changed = True
        if changed:
            await self._broadcast_indexes()

    async def _broadcast_indexes(self) -> None:
        for s in self.connected():
            s.channel.spawn(self._send_indexes(s))
            s.sync_event.set()

    async def _send_indexes(self, s: Session) -> None:
        async with s.index_lock:
            await self._send_indexes_locked(s)

    async def _send_indexes_locked(self, s: Session) -> None:
        for fid, idx in list(self.indexes.items()):
            wire = idx.wire()
            digest = hashlib.sha256(json.dumps(wire, sort_keys=True).encode()).hexdigest()
            if s.sent_digest.get(fid) == digest:
                continue
            s.sent_digest[fid] = digest
            items = list(wire.items())
            for i in range(0, max(len(items), 1), INDEX_PART):
                part = dict(items[i : i + INDEX_PART])
                more = i + INDEX_PART < len(items)
                await s.channel.send({"t": "sync_index", "folder": fid, "files": part, "more": more})

    async def _h_sync_index(self, s, msg):
        fid, files = msg.get("folder"), msg.get("files")
        if not isinstance(fid, str) or not isinstance(files, dict):
            raise ProtoError("bad_request")
        acc = s.index_parts.setdefault(fid, {})
        acc.update(files)
        if not msg.get("more"):
            s.remote_index[fid] = s.index_parts.pop(fid)
            s.sync_event.set()

    async def _h_sync_get(self, s, msg):
        idx = self.indexes.get(msg.get("folder"))
        if idx is None:
            raise ProtoError("not_found")
        rel = safe_rel(msg.get("path"))
        e = idx.files.get(rel)
        if not e or e["h"] != msg.get("hash") or not idx.matches_disk(rel):
            raise ProtoError("changed")
        try:
            f = open(os.path.join(idx.root, rel), "rb")
        except OSError as err:
            raise from_oserror(err) from None
        with f:
            size = os.fstat(f.fileno()).st_size
            await s.channel.reply_stream(msg, file_chunks(f, size), size=size, mtime=e["m"])

    async def _sync_worker(self, s: Session) -> None:
        while True:
            await s.sync_event.wait()
            s.sync_event.clear()
            acted = False
            for fid, remote in list(s.remote_index.items()):
                idx = self.indexes.get(fid)
                if idx is not None:
                    acted |= await self._sync_folder(s, idx, remote)
            if acted:
                await self._broadcast_indexes()

    async def _sync_folder(self, s: Session, idx: FolderIndex, remote: dict) -> bool:
        base = s.bases.get(idx.id)
        if base is None:
            base = s.bases[idx.id] = BaseState(self.paths.sync_dir, s.peer_id, idx.id)
        if not idx.root.is_dir():
            return False
        async with self.scan_lock:
            actions = plan(idx.wire(), remote, base, self.identity.id, s.peer_id)
        base.save()
        done = False
        for action, rel, r in actions:
            try:
                done |= await self._apply(s, idx, base, action, rel, r)
            except ProtoError as e:
                log.info("sync %s/%s: %s", idx.id, rel, e)
            except OSError as e:
                log.warning("sync %s/%s: %s", idx.id, rel, e)
            base.save()
        if done:
            idx.save()
        return done

    async def _apply(self, s, idx: FolderIndex, base: BaseState, action, rel, r) -> bool:
        target = os.path.join(idx.root, rel)
        if action == "delete":
            async with self.scan_lock:
                if not idx.matches_disk(rel):
                    return False
                try:
                    os.remove(target)
                except FileNotFoundError:
                    pass
                remove_empty_parents(idx.root, rel)
                if rel in idx.files:
                    idx.files[rel] = {"h": None, "s": 0, "m": now_ms(), "n": 0}
                base.set(rel, None)
            log.info("sync %s: deleted %s", idx.id, rel)
            return True

        async with self.scan_lock:
            if not idx.matches_disk(rel):
                return False
            if action == "conflict":
                mine = idx.files.get(rel) or {}
                cname = sync_conflict_name(idx.root, rel, mine.get("m"), mine.get("h"))
                if cname is None:  # another device already made this very copy
                    os.remove(target)
                    log.info("sync %s: conflict copy of %s already here", idx.id, rel)
                else:
                    os.rename(target, os.path.join(idx.root, cname))
                    log.info("sync %s: conflict, kept local copy as %s", idx.id, cname)
                idx.files.pop(rel, None)
            before = disk_state(target)

        res = await s.channel.request({"t": "sync_get", "folder": idx.id, "path": rel, "hash": r[0]})
        inc = res["_in"]
        os.makedirs(os.path.dirname(target), exist_ok=True)
        tmp = tmp_path_for(target)
        h = hashlib.sha256()
        try:
            with open(tmp, "wb") as f:
                async for c in inc.chunks():
                    await asyncio.to_thread(f.write, c)
                    h.update(c)
            if h.hexdigest() != r[0]:
                raise ProtoError("changed", "hash mismatch")
            mtime_ms = res.get("mtime") if isinstance(res.get("mtime"), int) else r[2]
            async with self.scan_lock:
                if disk_state(target) != before:
                    raise ProtoError("changed", "local file changed during download")
                os.utime(tmp, ns=(mtime_ms * 1_000_000, mtime_ms * 1_000_000))
                os.replace(tmp, target)
                st = os.stat(target)
                idx.files[rel] = {"h": r[0], "s": st.st_size, "m": mtime_ms, "n": st.st_mtime_ns}
                base.set(rel, r[0])
        finally:
            if not inc.done:
                inc.abort()
            if os.path.exists(tmp):
                os.unlink(tmp)
        log.info("sync %s: pulled %s", idx.id, rel)
        return True

    # -- remote commands (the phone asks, we run) --------------------------------

    async def _h_cmd_list(self, s, msg):
        cmds = [{"id": c["id"], "name": c["name"]} for c in self.cfg["commands"]]
        await s.channel.reply(msg, commands=cmds, shell=bool(self.cfg["remote_shell"]))

    async def _h_cmd_run(self, s, msg):
        if isinstance(msg.get("id"), str):
            c = next((c for c in self.cfg["commands"] if c["id"] == msg["id"]), None)
            if c is None:
                raise ProtoError("not_found")
            line = c["command"]
            log.info("%s runs saved command %r", s.name, c["name"])
        elif isinstance(msg.get("shell"), str) and msg["shell"].strip():
            if not self.cfg["remote_shell"]:
                raise ProtoError("denied", "remote shell is off")
            line = msg["shell"]
            log.info("%s runs shell command %r", s.name, line)
            self.notify(f"{s.name} ran a command", line[:200])
        else:
            raise ProtoError("bad_request")
        result = await run_command(line, float(self.cfg["command_timeout"]))
        await s.channel.reply(msg, **result)

    # -- notifications to phones ---------------------------------------------------

    async def send_notification(self, title: str, text: str, device: str | None = None) -> list[str]:
        targets = [s for s in self.connected() if (s.peer_id == device if device else s.type == "phone")]
        if not targets:
            raise ProtoError("not_found", "no phone is connected")
        sent = []
        for s in targets:
            await s.channel.request({"t": "notify", "title": title[:200], "text": text[:4000]})
            sent.append(s.name)
        return sent

    # -- clipboard images ---------------------------------------------------------

    def on_local_clip_image(self, mime: str, data: bytes) -> None:
        if not self.cfg["clipboard"] or not data or len(data) > clipboard.MAX_IMAGE:
            return
        h = hashlib.sha256(data).hexdigest()
        if h == self.last_clip_image:
            return
        self.last_clip_image = h
        for s in self.connected():
            s.channel.spawn(s.channel.request({"t": "clip_image", "mime": mime, "size": len(data)},
                                              upload=bytes_chunks(data)))

    async def _h_clip_image(self, s, msg):
        inc = msg["_in"]
        mime = str(msg.get("mime") or "")
        data = await read_all(inc, clipboard.MAX_IMAGE)
        if not mime.startswith("image/"):
            raise ProtoError("bad_request")
        await s.channel.reply(msg)
        if self.cfg["clipboard"]:
            self.last_clip_image = hashlib.sha256(data).hexdigest()
            await self.clip.set_image(mime, data)

    # -- battery --------------------------------------------------------------------

    async def _h_battery(self, s, msg):
        level, charging = msg.get("level"), bool(msg.get("charging"))
        if not isinstance(level, int):
            raise ProtoError("bad_request")
        s.battery = {"level": max(0, min(100, level)), "charging": charging}
        if level <= 15 and not charging and s.peer_id not in self.low_battery:
            self.low_battery.add(s.peer_id)
            self.notify(f"{s.name} battery low", f"{level}% left")
        elif charging or level > 20:
            self.low_battery.discard(s.peer_id)
        self.emit_status()

    # -- phone notifications on the desktop --------------------------------------------

    def _icon_path(self, app: str, b64: str | None) -> str:
        if not b64:
            return ""
        d = self.paths.runtime_dir / "icons"
        p = d / (hashlib.sha256(app.encode()).hexdigest()[:16] + ".png")
        if not p.exists():
            try:
                d.mkdir(exist_ok=True)
                p.write_bytes(base64.b64decode(b64, validate=True)[:256 * 1024])
            except (ValueError, OSError):
                return ""
        return str(p)

    async def _h_notif_posted(self, s, msg):
        key, app = msg.get("key"), str(msg.get("app") or "")
        if not isinstance(key, str):
            raise ProtoError("bad_request")
        label = str(msg.get("app_name") or app)[:100]
        if app and (msg.get("app_name") or app not in self.notif_apps):
            self.notif_apps[app] = label
        if not self.cfg["notifications"] or app in self.cfg["notif_muted"]:
            return
        title = str(msg.get("title") or label)[:300]
        text = str(msg.get("text") or "")[:2000]
        actions = [("reply", "Reply")] if msg.get("reply") else []
        old = s.notifs.get(key, 0)
        nid = await self.desk.notify(f"{label} · {s.name}", title, text, self._icon_path(app, msg.get("icon")),
                                     actions, replaces=old)
        if nid is None:
            return
        if old and old != nid:
            self.notif_map.pop(old, None)
        s.notifs[key] = nid
        self.notif_map[nid] = {"peer": s.peer_id, "key": key, "title": title, "app": label, "acted": False}

    async def _h_notif_removed(self, s, msg):
        nid = s.notifs.pop(str(msg.get("key")), None)
        if nid is not None:
            self.notif_map.pop(nid, None)
            await self.desk.close(nid)

    def _on_notif_action(self, nid: int, action: str) -> None:
        n = self.notif_map.get(nid)
        if n is None or action != "reply":
            return
        n["acted"] = True
        try:
            import subprocess

            subprocess.Popen([sys.executable, "-m", "tether", "reply", "--device", n["peer"], "--key", n["key"],
                              "--title", f"{n['app']}: {n['title']}"], start_new_session=True)
        except OSError as e:
            log.warning("could not open the reply window: %s", e)

    def _on_notif_closed(self, nid: int, reason: int) -> None:
        n = self.notif_map.pop(nid, None)
        if n is None:
            return
        s = self.sessions.get(n["peer"])
        if s is not None:
            s.notifs.pop(n["key"], None)
            if reason == REASON_DISMISSED and not n["acted"] and not s.channel.closed.is_set():
                s.channel.spawn(s.channel.send({"t": "notif_dismiss", "key": n["key"]}))

    async def notif_reply(self, peer_id: str, key: str, text: str) -> None:
        s = self.sessions.get(peer_id)
        if s is None or s.channel.closed.is_set():
            raise ProtoError("not_found", "phone not connected")
        await s.channel.request({"t": "notif_reply", "key": key, "text": text})

    # -- wake-on-LAN ------------------------------------------------------------------

    async def _send_host_info(self, s: Session) -> None:
        """Tells the phone how to wake this computer later."""
        from . import wol

        try:
            ifs = await asyncio.to_thread(wol.interfaces, False)
        except OSError:
            ifs = []
        targets = [{k: i[k] for k in ("mac", "broadcast", "ip", "ifname", "wired")} for i in ifs]
        await s.channel.send({"t": "host_info", "wol": targets})
        if s.peer_id == self.play_peer and self._now_playing():  # back after a dropped connection
            await s.channel.send({"t": "play_state", "on": True})

    # -- phone audio (the phone streams its sound to us) -----------------------------

    def _audio_state(self, s: Session) -> str:
        if s.audio == "starting" and time.monotonic() - s.audio_asked > AUDIO_ASK_TIMEOUT:
            s.audio = "off"
        return s.audio

    async def set_phone_audio(self, peer_id: str, on: bool) -> None:
        """Asks the phone to start or stop streaming its audio here."""
        s = self.sessions.get(peer_id)
        if not s or s.channel.closed.is_set():
            raise ProtoError("not_found", "the phone isn't connected")
        if on and not self.cfg["phone_audio"]:
            raise ProtoError("denied", "playing phone audio is turned off in Settings")
        if on and not phoneaudio.available():
            raise ProtoError("unsupported", "needs pacat (from libpulse)")
        if not on and self.audio_in and self.audio_in[0] is s:
            self.audio_in[1].abort()
        await s.channel.send({"t": "audio_ctl", "on": on})
        if on and s.audio == "off":
            s.audio, s.audio_asked = "starting", time.monotonic()
        elif not on:
            s.audio = "off"
        self.emit_status()

    async def phone_audio_setting_changed(self) -> None:
        if not self.cfg["phone_audio"] and self.audio_in:
            s = self.audio_in[0]
            self.audio_in[1].abort()
            await s.channel.send({"t": "audio_ctl", "on": False})

    async def _h_audio(self, s, msg):
        inc = msg["_in"]
        if not self.cfg["phone_audio"]:
            raise ProtoError("denied", "playing phone audio is turned off")
        rate, channels = msg.get("rate"), msg.get("channels")
        if (msg.get("format") != "s16le" or not isinstance(rate, int) or not 8000 <= rate <= 192000
                or channels not in (1, 2)):
            raise ProtoError("bad_request")
        # With PipeWire the phone's slider is the computer's own volume; the stream plays at full level.
        gain = 1.0 if self.media.has_wpctl else self.cfg["phone_audio_volume"]
        sink = self.audio_sink(rate, channels, f"Audio from {s.name}", gain)
        if self.audio_in:  # one phone at a time; the newest wins
            old, old_in = self.audio_in
            old_in.abort()
            old.audio = "off"
        self.audio_in = (s, inc)
        self.audio_out = sink
        follow = None
        try:
            await s.channel.reply(msg)
            s.audio = "on"
            self.emit_status()
            follow = s.channel.spawn(self._follow_volume(s))
            async for chunk in inc.chunks():
                sink.write(chunk)
        except StreamAborted:
            pass
        finally:
            if follow:
                follow.cancel()
            await sink.close()
            if self.audio_in and self.audio_in[1] is inc:
                self.audio_in = None
                self.audio_out = None
                s.audio = "off"
                self.emit_status()

    async def _audio_volume(self) -> float:
        if self.media.has_wpctl:
            v = await self.media.get_volume()
            if v is not None:
                return round(v, 3)
        return self.cfg["phone_audio_volume"]

    async def _follow_volume(self, s: Session) -> None:
        """While the phone streams, keeps its volume slider in step with the computer's volume."""
        self.audio_sent_volume = None
        while True:
            v = await self._audio_volume()
            if self.audio_sent_volume is None or abs(v - self.audio_sent_volume) > 0.004:
                self.audio_sent_volume = v
                await s.channel.send({"t": "audio_volume", "volume": v})
            await asyncio.sleep(1)

    async def set_phone_audio_volume(self, volume, origin: Session | None = None) -> float:
        """Sets the computer's output volume (0–1) from the phone or here; the streaming phone follows.

        Without wpctl it falls back to scaling the phone's stream only."""
        if volume is None:
            return await self._audio_volume()
        if isinstance(volume, bool) or not isinstance(volume, (int, float)):
            raise ProtoError("bad_request", "volume must be a number from 0 to 1")
        volume = round(min(1.0, max(0.0, float(volume))), 3)
        log.info("output volume set to %.0f%% by %s", volume * 100, origin.name if origin else "this computer")
        if self.media.has_wpctl:
            await self.media.set_volume(volume)
        else:
            self.cfg["phone_audio_volume"] = volume
            if self.audio_out:
                self.audio_out.set_volume(volume)
        if origin is not None:
            self.audio_sent_volume = volume  # the phone already shows it
        elif self.audio_in:
            s = self.audio_in[0]
            self.audio_sent_volume = volume
            s.channel.spawn(s.channel.send({"t": "audio_volume", "volume": volume}))
        return volume

    async def _h_audio_volume(self, s, msg):
        await self.set_phone_audio_volume(msg.get("volume"), origin=s)

    # -- phone screen (the phone streams its display to us) -----------------------------

    def _screen_state(self, s: Session) -> str:
        if s.screen == "starting" and time.monotonic() - s.screen_asked > AUDIO_ASK_TIMEOUT:
            s.screen = "off"
        return s.screen

    async def set_phone_screen(self, peer_id: str, on: bool) -> None:
        """Asks the phone to start or stop streaming its screen here."""
        s = self.sessions.get(peer_id)
        if not s or s.channel.closed.is_set():
            raise ProtoError("not_found", "the phone isn't connected")
        if on and not self.cfg["phone_screen"]:
            raise ProtoError("denied", "showing the phone's screen is turned off in Settings")
        if on and not phonescreen.available():
            raise ProtoError("unsupported", "needs mpv or ffplay")
        if not on and self.screen_in and self.screen_in[0] is s:
            self.screen_in[1].abort()
        await s.channel.send({"t": "screen_ctl", "on": on})
        if on and s.screen == "off":
            s.screen, s.screen_asked = "starting", time.monotonic()
        elif not on:
            s.screen = "off"
        self.emit_status()

    async def phone_screen_setting_changed(self) -> None:
        if not self.cfg["phone_screen"] and self.screen_in:
            s = self.screen_in[0]
            self.screen_in[1].abort()
            await s.channel.send({"t": "screen_ctl", "on": False})

    async def _h_screen(self, s, msg):
        inc = msg["_in"]
        if not self.cfg["phone_screen"]:
            raise ProtoError("denied", "showing the phone's screen is turned off")
        if msg.get("codec") != "h264":
            raise ProtoError("bad_request")
        sink = self.screen_sink(f"{s.name} – Tether")
        sink.sync_delay = self._screen_delay
        if self.screen_in:  # one phone at a time; the newest wins
            old, old_in = self.screen_in
            old_in.abort()
            old.screen = "off"
        self.screen_in = (s, inc)
        watch = None
        try:
            await s.channel.reply(msg)
            s.screen = "on"
            self.emit_status()
            watch = s.channel.spawn(self._watch_viewer(sink, inc))
            async for chunk in inc.chunks():
                sink.write(chunk)
        except StreamAborted:
            pass
        finally:
            if watch:
                watch.cancel()
            await sink.close()
            if self.screen_in and self.screen_in[1] is inc:
                self.screen_in = None
                s.screen = "off"
                self.emit_status()

    def _screen_delay(self) -> float:
        """How long to hold the picture back, so that it plays with the phone's sound."""
        if not self.audio_out:
            return 0.0
        return self.audio_out.latency() + self.cfg["screen_sync_ms"] / 1000

    async def _watch_viewer(self, sink, inc) -> None:
        """Closing the viewer window stops the stream, and so the capture on the phone."""
        await sink.wait_exit()
        inc.abort()

    # -- direct play (the computer fetches what the phone shares, instead of capturing it) ------

    def _check_play(self) -> None:
        if not self.cfg["phone_play"]:
            raise ProtoError("denied", "playing what the phone shares is turned off")
        if not phoneplay.available():
            raise ProtoError("unsupported", "needs mpv")

    async def _h_play_url(self, s, msg):
        self._check_play()
        url = msg.get("url")
        if not phoneplay.valid_url(url):
            raise ProtoError("bad_request")
        if await phoneplay.can_play(url):
            log.info("%s: playing a link from %s", s.name, urlsplit(url).hostname)
            await self._start_player(s, [url], f"{s.name} – Tether")
            await s.channel.reply(msg)
        elif phoneplay.open_in_browser(url):
            log.info("%s: opening a link from %s in the browser", s.name, urlsplit(url).hostname)
            await s.channel.reply(msg, browser=True)
        else:
            raise ProtoError("not_playable")

    async def _h_play_files(self, s, msg):
        self._check_play()
        files = msg.get("files")
        if not isinstance(files, list) or not 1 <= len(files) <= 500 or not all(
            isinstance(f, dict) and isinstance(f.get("id"), str) and isinstance(f.get("name"), str)
            and isinstance(f.get("size"), int) and not isinstance(f.get("size"), bool) and f["size"] > 0
            for f in files
        ):
            raise ProtoError("bad_request")
        server = phoneplay.FileServer(s.channel)
        targets = await server.start(files)
        only_sound = all(str(f.get("mime", "")).startswith("audio/") for f in files)
        try:
            await self._start_player(s, targets, f"{s.name} – Tether", server, fullscreen=not only_sound)
        except Exception:
            await server.stop()
            raise
        await s.channel.reply(msg)

    async def _start_player(self, s, targets, title, server=None, fullscreen=True, **options) -> None:
        await self._stop_player()  # one at a time; the newest wins
        await self._stop_music()
        await self.library_stop()
        player = phoneplay.Player(targets, title, fullscreen, **options)
        self.player = (player, server, s)
        self.play_peer = s.peer_id
        await self._announce_playing()
        self.player_watch = asyncio.ensure_future(self._watch_player(player))

    async def _watch_player(self, player) -> None:
        await player.wait_exit()
        log.info("player ended with status %s", player.returncode)
        if player.returncode:
            for line in player.problems():
                log.warning("player: %s", line)
        player.forget_log()
        if self.player and self.player[0] is player:
            await self._stop_player()

    async def _stop_player(self) -> None:
        if not self.player:
            return
        player, server, s = self.player
        self.player = None
        await player.stop()
        if server:
            await server.stop()
            if not s.channel.closed.is_set():
                await s.channel.send({"t": "play_end"})
        await self._announce_playing()

    # -- the computer's music, with the phone as the remote -----------------------------------

    def _music_root(self):
        return music.music_dir(self.cfg["music_dir"])

    async def _h_music_list(self, s, msg):
        self._check_library()
        root = self._music_root()
        entries = await asyncio.to_thread(music.list_folder, root, msg.get("path", "/"))
        await s.channel.reply(msg, entries=entries, root=root.name)

    async def _h_music_search(self, s, msg):
        self._check_play()
        found = await asyncio.to_thread(music.search, self._music_root(), msg.get("query"))
        await s.channel.reply(msg, entries=found)

    async def _h_music_play(self, s, msg):
        self._check_play()
        tracks, start = await asyncio.to_thread(music.make_queue, self._music_root(), msg.get("path"))
        await self._stop_player()
        await self._stop_music()
        await self.library_stop()
        self.music = music.MusicPlayer(tracks, start)
        self.play_peer = s.peer_id
        await self._announce_playing()
        self.music_watch = asyncio.ensure_future(self._watch_music(self.music))
        log.info("%s: playing music, %d tracks", s.name, len(tracks))
        await s.channel.reply(msg)

    async def _h_music_state(self, s, msg):
        await s.channel.reply(msg, **await self._music_state())

    async def _h_music_cmd(self, s, msg):
        self._check_play()
        action = msg.get("action")
        if action == "stop":
            await self._stop_music()
            await self._stop_player()
        elif action == "volume" and self.media.has_wpctl:  # the computer's own volume, not a second one
            value = msg.get("value")
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ProtoError("bad_request")
            await self.set_phone_audio_volume(value / 100, origin=s)
        elif self._now_playing():
            await self._now_playing().command(action, msg.get("value"))
        await s.channel.reply(msg, **await self._music_state())

    async def _music_state(self) -> dict:
        playing = self._now_playing()
        state = await playing.state() if playing else {"playing": False}
        if state.get("playing") and self.media.has_wpctl:
            state["volume"] = round(await self._audio_volume() * 100)
        return state

    async def _stop_music(self) -> None:
        if self.music:
            player, self.music = self.music, None
            await player.stop()
            await self._announce_playing()

    async def _watch_music(self, player) -> None:
        await player.wait_exit()  # the queue ran out
        if self.music is player:
            await self._stop_music()

    def _now_playing(self):
        """What the phone's controls act on: music, or a video or file it shared."""
        if self.music and self.music.alive():
            return self.music
        if self.player and self.player[0].alive():
            return self.player[0]
        return None

    async def _announce_playing(self) -> None:
        s = self.sessions.get(self.play_peer)
        if s and not s.channel.closed.is_set():
            try:
                await s.channel.send({"t": "play_state", "on": self._now_playing() is not None})
            except ConnectionError:
                pass

    # -- the computer's films, chosen on the phone and played by the same window as what it shares

    def _movies_root(self):
        return movies.movies_dir(self.cfg["movies_dir"])

    async def _h_movies_list(self, s, msg):
        self._check_library()
        await s.channel.reply(msg, **await asyncio.to_thread(movies.listing, self._movies_root(), msg.get("path"), self.movie_progress))

    async def _h_movies_search(self, s, msg):
        self._check_library()
        found = await asyncio.to_thread(movies.search, self._movies_root(), msg.get("query"), self.movie_progress)
        await s.channel.reply(msg, entries=found)

    async def _h_movies_play(self, s, msg):
        self._check_play()
        root = self._movies_root()
        plan = await asyncio.to_thread(movies.playlist, root, msg.get("path"), self.movie_progress, msg.get("resume"))
        title = f"{Path(plan['files'][0]).parent.name} – Tether"
        await self._start_player(s, plan["files"], title, first=plan["first"], resume=plan["resume"], hold=True)
        player = self.player[0]

        async def finish():
            if self.player and self.player[0] is player:
                await self._stop_player()

        self.movie_watch = asyncio.ensure_future(movies.follow(player, plan["rels"], self.movie_progress, finish))
        start = plan["resume"].get(plan["first"], 0)
        log.info("%s: playing film %d of %d from %d seconds", s.name, plan["first"] + 1, len(plan["files"]), start)
        await s.channel.reply(msg, start=start)

    # -- the music and films streamed to a device that plays them itself ------------------------

    def _check_library(self) -> None:
        """Browsing the music and films, to play them here or to stream them."""
        if not self.cfg["media_stream"]:
            self._check_play()

    def _check_stream(self) -> None:
        if not self.cfg["media_stream"]:
            raise ProtoError("denied", "streaming this computer's music and films is turned off")

    def _library(self, lib) -> tuple:
        if lib == "music":
            return self._music_root(), music.is_track
        if lib == "movies":
            return self._movies_root(), movies.is_movie
        raise ProtoError("bad_request")

    def _library_file(self, msg: dict) -> Path:
        root, keep = self._library(msg.get("lib"))
        target = music.resolve(root, msg.get("path"))
        if not target.is_file() or not keep(target):
            raise ProtoError("bad_request")
        return target

    async def _sweep_transcodes(self) -> None:
        while True:
            await asyncio.sleep(60)
            for s in list(self.sessions.values()):
                await s.transcodes.close_idle()

    async def _h_stream_queue(self, s, msg):
        self._check_stream()
        lib = msg.get("lib")
        root, _ = self._library(lib)
        if lib == "music":
            tracks, first = await asyncio.to_thread(music.make_queue, root, msg.get("path"))
            real = root.resolve()
            items = [{"path": Path(t).relative_to(real).as_posix()} for t in tracks]
        else:
            plan = await asyncio.to_thread(movies.playlist, root, msg.get("path"), self.movie_progress, msg.get("resume"))
            first = plan["first"]
            items = [{"path": rel, **({"start": plan["resume"][i]} if i in plan["resume"] else {})}
                     for i, rel in enumerate(plan["rels"])]
        await s.channel.reply(msg, items=items, first=first)

    async def _h_stream_open(self, s, msg):
        self._check_stream()
        decodes, attempt, start = msg.get("decodes"), msg.get("attempt", 0), msg.get("start", 0)
        if ((decodes is not None and not isinstance(decodes, list)) or not isinstance(attempt, int)
                or isinstance(start, bool) or not isinstance(start, (int, float)) or start < 0):
            raise ProtoError("bad_request")
        target = await asyncio.to_thread(self._library_file, msg)
        info = await streaming.probe(str(target)) if decodes is not None else None  # mpv needs no advice
        about = {"duration": info["duration"], **info["tags"]} if info else {}
        how = streaming.plan(info, decodes, attempt) if shutil.which("ffmpeg") else None
        if how is None:
            size = (await asyncio.to_thread(target.stat)).st_size
            await s.channel.reply(msg, mode="file", size=size, mime=streaming.mime_of(target.name), **about)
            return
        await s.transcodes.close_idle()
        t = await streaming.Transcode.start(str(target), how, float(start))
        tid = s.transcodes.add(t)
        log.info("%s: converting %s from %d s (%s)", s.name, target.name, start,
                 "audio" if how["kind"] == "audio" else
                 f"video {'copied' if how['copy_video'] else 'converted'}, audio {'copied' if how['copy_audio'] else 'converted'}")
        await s.channel.reply(msg, mode="transcode", id=tid, mime=t.mime, start=start, **about)

    async def _h_stream_read(self, s, msg):
        self._check_stream()
        offset, length = msg.get("offset", 0), msg.get("length", streaming.MAX_READ)
        if (not isinstance(offset, int) or not isinstance(length, int) or isinstance(offset, bool)
                or offset < 0 or not 0 < length <= streaming.MAX_READ):
            raise ProtoError("bad_request")
        target = await asyncio.to_thread(self._library_file, msg)
        f = await asyncio.to_thread(open, target, "rb")
        with f:
            size = os.fstat(f.fileno()).st_size
            offset = min(offset, size)
            length = min(length, size - offset)
            f.seek(offset)
            await s.channel.reply_stream(msg, file_chunks(f, length), size=size, length=length)

    async def _h_stream_pull(self, s, msg):
        self._check_stream()
        length = msg.get("length", streaming.MAX_READ)
        if not isinstance(length, int) or isinstance(length, bool) or not 0 < length <= streaming.MAX_READ:
            raise ProtoError("bad_request")
        chunks = s.transcodes.get(msg.get("id")).chunks(length)
        try:
            await s.channel.reply_stream(msg, chunks)
        finally:
            await chunks.aclose()  # a cancelled pull must still let go of the transcode

    async def _h_stream_close(self, s, msg):
        await s.transcodes.close(msg.get("id"))
        await s.channel.reply(msg)

    async def _h_movies_progress(self, s, msg):
        self._check_stream()
        position, length = msg.get("position"), msg.get("length", 0)
        if any(isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0 for v in (position, length)):
            raise ProtoError("bad_request")
        _, rel = await asyncio.to_thread(movies.find, self._movies_root(), msg.get("path"))
        self.movie_progress.note(rel, float(position), float(length) or None)
        self.movie_progress.save()
        await s.channel.reply(msg)

    # -- another computer's music and films, played here --------------------------------------

    def _library_peer(self, peer_id: str) -> Session:
        s = self.sessions.get(peer_id)
        if not s or not s.trusted or s.channel.closed.is_set():
            raise ProtoError("not_found", "that device isn't connected")
        return s

    @staticmethod
    def _answer(res: dict) -> dict:
        return {k: v for k, v in res.items() if k not in ("t", "req", "ok")}

    async def library_list(self, peer_id: str, lib: str, path: str) -> dict:
        if lib not in ("music", "movies"):
            raise ProtoError("bad_request")
        s = self._library_peer(peer_id)
        return self._answer(await s.channel.request({"t": f"{lib}_list", "path": path}))

    async def library_search(self, peer_id: str, query: str) -> dict:
        s = self._library_peer(peer_id)
        return self._answer(await s.channel.request({"t": "movies_search", "query": query}))

    async def library_play(self, peer_id: str, lib: str, path: str, resume: bool = True) -> dict:
        """Plays a track and the rest of its folder, a whole folder, or a film and its neighbours, from another
        computer, in mpv here. A film's progress goes back to that computer, which keeps the record."""
        if lib not in ("music", "movies"):
            raise ProtoError("bad_request")
        if not phoneplay.available():
            raise ProtoError("unsupported", "needs mpv")
        s = self._library_peer(peer_id)
        q = await s.channel.request({"t": "stream_queue", "lib": lib, "path": path, "resume": bool(resume)})
        items, first = q.get("items"), q.get("first")
        if (not isinstance(items, list) or not items or not isinstance(first, int) or not 0 <= first < len(items)
                or not all(isinstance(i, dict) and isinstance(i.get("path"), str) for i in items)):
            raise ProtoError("io", "the other computer sent a queue that makes no sense")
        await self.library_stop()
        await self._stop_player()
        await self._stop_music()
        server = streaming.library_server(s.channel, lib)
        urls = await server.start([{"id": str(i), "name": it["path"].rsplit("/", 1)[-1], "path": it["path"]}
                                   for i, it in enumerate(items)])
        starts = {i: float(it["start"]) for i, it in enumerate(items)
                  if isinstance(it.get("start"), (int, float)) and it["start"] > 0}
        film = lib == "movies"
        try:
            player = phoneplay.Player(urls, f"{s.name} – Tether", fullscreen=film, first=first,
                                      resume=starts or None, hold=film)
        except Exception:
            await server.stop()
            raise
        self.streaming = (player, server)
        if film:
            async def finish():
                if self.streaming and self.streaming[0] is player:
                    await self.library_stop()

            progress = streaming.RemoteProgress(s.channel, self.spawn)
            self.spawn(movies.follow(player, [it["path"] for it in items], progress, finish))
        self.spawn(self._watch_streaming(player))
        log.info("playing %s from %s: item %d of %d", lib, s.name, first + 1, len(items))
        return {"start": starts.get(first, 0), "count": len(items)}

    async def _watch_streaming(self, player) -> None:
        await player.wait_exit()
        if self.streaming and self.streaming[0] is player:
            await self.library_stop()

    async def library_stop(self) -> None:
        if not self.streaming:
            return
        (player, server), self.streaming = self.streaming, None
        await player.stop()
        await server.stop()

    # -- the phone as mouse and keyboard ------------------------------------------------------

    async def _h_remote_open(self, s, msg):
        if not self.cfg["phone_remote"]:
            raise ProtoError("denied", "using the mouse and keyboard from the phone is turned off")
        self._close_remote()
        self.remote = (await asyncio.to_thread(self.remote_input), s)
        log.info("%s is using the mouse and keyboard", s.name)
        await s.channel.reply(msg)

    async def _h_remote(self, s, msg):
        if self.remote and self.remote[1] is s and self.cfg["phone_remote"]:
            remoteinput.apply(self.remote[0], msg)

    async def _h_remote_volume(self, s, msg):
        await s.channel.reply(msg, volume=await self._audio_volume())

    async def _h_suspend(self, s, msg):
        """The phone's Suspend button. The usual sleep notice follows, so it shows the wake button."""
        await s.channel.reply(msg)
        log.info("%s is suspending this computer", s.name)
        await asyncio.create_subprocess_exec(*self.suspend_command, stdin=asyncio.subprocess.DEVNULL,
                                             stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)

    async def _h_remote_close(self, s, msg):
        if self.remote and self.remote[1] is s:
            self._close_remote()

    def _close_remote(self) -> None:
        if self.remote:
            self.remote[0].close()
            self.remote = None

    async def _h_screen_state(self, s, msg):
        """The phone reports it stopped (or never started, e.g. the user declined)."""
        if not msg.get("on") and s.screen == "starting":
            s.screen = "off"
            self.emit_status()

    async def _h_audio_state(self, s, msg):
        """The phone reports it stopped (or never started, e.g. the user declined)."""
        if not msg.get("on") and s.audio == "starting":
            s.audio = "off"
            self.emit_status()

    # -- the Files sidebar ---------------------------------------------------------

    def dav_root(self) -> str:
        return f"dav://127.0.0.1:{self.cfg['dav_port']}/{self.cfg['dav_token']}/"

    def sidebar_ids(self) -> list[str]:
        ids = self.cfg["sidebar"] if isinstance(self.cfg["sidebar"], list) else []
        return [i for i in ids if i in self.peers]

    def sync_desktop(self) -> None:
        """Keeps the Files sidebar entries and the “Send to …” scripts in step with paired devices."""
        self.sync_bookmarks()
        try:
            nautilus.sync(self.paths.scripts_dir, [(pid, p["name"]) for pid, p in self.peers.peers.items()])
        except OSError as e:
            log.warning("could not update the Files scripts: %s", e)

    def sync_bookmarks(self) -> None:
        """Writes one Files bookmark per chosen device, labelled with the device's name."""
        dav = getattr(self, "dav", None)
        if dav is None:
            return
        labels = dav.labels()
        names = [self.peers.get(i)["name"] for i in self.sidebar_ids()]
        wanted = []
        for pid in self.sidebar_ids():
            name = self.peers.get(pid)["name"]
            shown = name if names.count(name) == 1 else f"{name} ({pid[:6]})"
            wanted.append((self.dav_root() + quote(labels[pid]) + "/", shown))
        written = self.cfg["sidebar_written"]
        try:
            owned = bookmarks.sync(self.paths.bookmarks_file, self.dav_root(), wanted,
                                   set(written) if isinstance(written, list) else None)
            if written != owned:
                self.cfg["sidebar_written"] = owned
        except OSError as e:
            log.warning("could not update the Files sidebar: %s", e)

    def set_sidebar(self, peer_id: str, on: bool) -> None:
        if peer_id not in self.peers:
            raise ProtoError("not_found")
        ids = [i for i in self.sidebar_ids() if i != peer_id] + ([peer_id] if on else [])
        self.cfg["sidebar"] = ids
        self.sync_bookmarks()
        self.emit_status()

    # -- events / notifications -------------------------------------------------

    def emit(self, ev: dict) -> None:
        for c in list(self.subscribers):
            c.push_nowait(ev)

    def emit_status(self) -> None:
        self.emit({"ev": "status", **self.status()})

    def notify(self, title: str, body: str) -> None:
        if any(c.is_extension for c in self.subscribers):
            self.emit({"ev": "notify", "title": title, "body": body})
        elif shutil.which("notify-send"):
            self.spawn(asyncio.create_subprocess_exec("notify-send", "-a", "Tether", title, body))

    def status(self) -> dict:
        devices = []
        dav = getattr(self, "dav", None)
        dav_root = self.dav_root()
        labels = {s.peer_id: label for label, s in dav.devices().items()} if dav else {}
        sidebar = set(self.sidebar_ids())
        for pid, p in self.peers.peers.items():
            s = self.sessions.get(pid)
            devices.append({"id": pid, "name": p["name"], "type": p.get("type"), "paired": True,
                            "connected": self.is_connected(pid),
                            "asleep": pid in self.asleep and not self.is_connected(pid),
                            "dav_url": dav_root + quote(labels[pid]) + "/" if pid in labels else None,
                            "sidebar": pid in sidebar,
                            "battery": s.battery if s and self.is_connected(pid) else None,
                            "audio": self._audio_state(s) if s and self.is_connected(pid) else "off",
                            "screen": self._screen_state(s) if s and self.is_connected(pid) else "off"})
        pending = [
            {"id": s.peer_id, "name": s.name, "sas": s.hs.sas, "initiator": s.pair["initiator"],
             "confirmed": bool(s.pair["local"])}
            for s in list(self.untrusted) + list(self.sessions.values()) if s.pair is not None
        ]
        discovered = [
            {"id": pid, **{k: v for k, v in d.items() if k != "at"}}
            for pid, d in self.discovery.recent().items() if pid not in self.peers
        ]
        return {
            "id": self.identity.id,
            "name": self.cfg["name"],
            "devices": devices,
            "discovered": discovered,
            "pending": pending,
            "clipboard": self.cfg["clipboard"],
            "clipboard_backend": self.clip.name,
            # The connected phone under its own name, so Files shows it as one mount, not two.
            "dav_url": next((d["dav_url"] for d in devices if d["type"] == "phone" and d["dav_url"]),
                            f"dav://127.0.0.1:{self.cfg['dav_port']}/{self.cfg['dav_token']}/Phone/"),
            "dav_root": dav_root,
            "shares": self.cfg["shares"],
            "sync": self.cfg["sync"],
            "download_dir": str(self.cfg.download_dir),
            "movies_dir": str(self._movies_root()),
            "movies_dir_custom": bool(self.cfg["movies_dir"]),
            "commands": self.cfg["commands"],
            "remote_shell": self.cfg["remote_shell"],
            "command_timeout": self.cfg["command_timeout"],
            "transfers": self.transfers.active(),
            "notifications": self.cfg["notifications"],
            "notif_muted": self.cfg["notif_muted"],
            "notif_apps": [{"app": a, "name": n} for a, n in sorted(self.notif_apps.items(), key=lambda x: x[1].lower())],
            "phone_audio": self.cfg["phone_audio"],
            "phone_audio_available": phoneaudio.available(),
            "phone_screen": self.cfg["phone_screen"],
            "phone_screen_available": phonescreen.available(),
            "phone_play": self.cfg["phone_play"],
            "phone_play_available": phoneplay.available(),
            "phone_remote": self.cfg["phone_remote"],
            "media_stream": self.cfg["media_stream"],
            "media_stream_convert": streaming.available(),
        }


def sync_conflict_name(root, rel: str, mtime_ms: int | None = None, sha: str | None = None) -> str | None:
    """Where the losing copy goes. Named after that version's own mtime, so every device that
    settles the same conflict picks the same name; None if an identical copy is already there."""
    from .sync import conflict_name, sha256_file

    first = conflict_name(rel, mtime_ms / 1000 if mtime_ms else None)
    name, i = first, 1
    while os.path.lexists(path := os.path.join(root, name)):
        try:
            if sha and os.path.isfile(path) and sha256_file(path) == sha:
                return None
        except OSError:
            pass
        stem, ext = os.path.splitext(first)
        name = f"{stem}-{i}{ext}"
        i += 1
    return name
