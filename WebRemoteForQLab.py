#!/usr/bin/env python3
"""Web Remote for QLab: shows and controls the cue list on any device with a modern browser (computer, tablet, phone).

Runs on the QLab machine. Talks to QLab over OSC/TCP (port 53000, SLIP framing),
polls the cue list, and serves a web page:
GO / PANIC / previous / next, workspace name - clock - total, all cues in
QLab's order with progress behind the time, the selected cue's notes, and the
selected cue's waveform with a live playhead. Running times move smoothly
between polls. A bar at the bottom shows/hides notes and waveform and scales
the whole page (settings are kept in the browser).
Groups (also nested) are framed and can be folded in the page;
all are unfolded when the page loads, and folding changes nothing in QLab.
With several workspaces open in QLab, the workspace name becomes a menu. Each
browser controls the one chosen there, independently of other browsers.
Keyboard: Space = GO, Esc = PANIC, Up/Down = move the selection.

If the QLab workspace has an OSC passcode, pass it with --qlab-passcode 1234
(each connection logs in with /connect, and with the passcode if that is not enough). Without it, the page asks for it when QLab
needs one, and the passcode then counts for that workspace until the script stops.
--web-control-passcode <control passcode> is separate: the page with controls then asks for it before it shows
or does anything. A link with ?passcode=<control passcode> logs in by itself. It does not close /monitor.
/monitor shows the same page without any controls, to anyone who can reach it. Only
--web-monitor-passcode <monitor passcode> makes it ask too. Its login never allows controlling. A lock button
on the page with controls blocks them on that device until it is unlocked.

QLab has no OSC query for waveforms, so the waveform is read from the cue's media
file (path from /cue_id/<id>/fileTarget). Files are decoded in memory with macOS's
AudioToolbox (via ctypes; ffmpeg through a pipe as fallback) - no files are
written. All media files of the list are decoded in the background and kept in
RAM (about 0.7 MB per hour of audio), so switching cues is instant.

Optional "Seek": tapping the waveform jumps the selected cue to that spot
(QLab: pause -> loadActionAt -> resume while running, loadActionAt otherwise). Off by
default, switched on per page load after a confirmation.

Run it with Python 3.9 or newer (standard library only, no packages to install):
    python3 WebRemoteForQLab.py            # or ./WebRemoteForQLab.py
The page http://127.0.0.1:8080 opens in the browser (use --host 0.0.0.0 to reach it from other devices).
"""
import sys

if sys.version_info < (3, 9):
    sys.exit("Web Remote for QLab needs Python 3.9 or newer, this is %d.%d." % sys.version_info[:2])

import argparse
import ctypes
import ctypes.util
import errno
import gzip
import hashlib
import hmac
import json
import os
import queue
import struct
import re
import secrets
import shutil
import socket
import subprocess
import threading
import time
import traceback
import webbrowser
from array import array
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlsplit

STATIC_EVERY = 10          # refresh each cue's name/duration/... every N sweeps
SWEEP_PAUSE = 0.1          # seconds between sweeps
WORKSPACE_IDLE = 10.0      # stop polling a workspace no page has asked for in this many seconds
STALE_AFTER = 3.0          # seconds without a finished sweep until QLab counts as not responding
COMMAND_EXPIRES = 1.0      # seconds after the button press; a later GO is dropped, never sent late
REPLY_TIMEOUT = 1.0        # seconds to wait for one reply
BROWSER_TIMEOUT = 10.0     # seconds without a sign of life until a browser's connection is closed
COMPRESS_FROM = 1000       # bytes; shorter answers are sent as they are

LOGIN_TRIES = 5            # wrong web passcodes from one address until it has to wait
LOGIN_WAIT = 30.0          # seconds it then has to wait

ENV_RATE = 200             # waveform envelope values per second of audio
DECODE_RATE = 8000         # sample rate the file is decoded at (mono)
WAVE_BINS = 1000           # waveform columns sent to the page
MEDIA_TYPES = ("Audio", "Video")

CUE_ID_RE = re.compile(r"[0-9A-Za-z-]{1,64}")   # QLab unique IDs (UUIDs)

COMMANDS = {
    "go": "/go",
    "stop": "/cue/selected/stop",
    "panic": "/panic",
    "prev": "/playhead/previous",
    "next": "/playhead/next",
}


# ---------------------------------------------------------------- OSC / SLIP

def _osc_string(s):
    b = s.encode("utf-8") + b"\x00"
    return b + b"\x00" * ((4 - len(b) % 4) % 4)


def build_msg(address, *args):
    """OSC message with float and string arguments."""
    tags, data = ",", b""
    for a in args:
        if isinstance(a, str):
            tags, data = tags + "s", data + _osc_string(a)
        else:
            tags, data = tags + "f", data + struct.pack(">f", a)
    return _osc_string(address) + _osc_string(tags) + data


def parse_msg(data):
    """Return (address, first string argument or None)."""
    end = data.index(b"\x00")
    address = data[:end].decode("utf-8", "replace")
    i = (end + 4) & ~3
    if data[i:i + 1] != b",":
        return address, None
    tend = data.index(b"\x00", i)
    tags = data[i + 1:tend].decode("ascii", "replace")
    i = (tend + 4) & ~3
    if tags[:1] != "s":
        return address, None
    send = data.index(b"\x00", i)
    return address, data[i:send].decode("utf-8", "replace")


SLIP_END, SLIP_ESC, SLIP_ESC_END, SLIP_ESC_ESC = 0xC0, 0xDB, 0xDC, 0xDD


def slip_encode(payload):
    out = bytearray([SLIP_END])
    for c in payload:
        if c == SLIP_END:
            out += bytes([SLIP_ESC, SLIP_ESC_END])
        elif c == SLIP_ESC:
            out += bytes([SLIP_ESC, SLIP_ESC_ESC])
        else:
            out.append(c)
    out.append(SLIP_END)
    return bytes(out)


class PasscodeError(ValueError):
    pass


def connection_problem(e, host, port):
    """Why QLab cannot be reached, in plain words."""
    if isinstance(e, socket.gaierror):
        return f"The QLab machine \"{host}\" was not found (--qlab-host)"
    if isinstance(e, ConnectionRefusedError):
        return f"QLab is not reachable on port {port}. Is it open?"
    if isinstance(e, socket.timeout) or getattr(e, "errno", None) in (
            errno.EHOSTUNREACH, errno.ENETUNREACH, errno.EHOSTDOWN, errno.ETIMEDOUT):
        return f"The QLab machine {host} does not answer"
    return "No connection to QLab"


class NotSent(Exception):
    """A command was dropped on purpose: it is too old or QLab is not answering."""


class QLabConnection:
    """One OSC/TCP connection to QLab. request() sends and waits for /reply/<address>.
    With a workspace ID, everything sent goes to that workspace only."""

    def __init__(self, host, port, passcode=None, workspace=None):
        self.host, self.port = host, port
        self.prefix = "/workspace/" + workspace if workspace else ""
        self.passcode = passcode
        self.sock = None
        self.lock = threading.Lock()
        self.checks = 0
        self.can_control = True              # False: the passcode (or no passcode) only allows viewing
        self._frame = bytearray()
        self._esc = False
        self._frames = []

    def _connect(self):
        self.sock = socket.create_connection((self.host, self.port), timeout=2)
        self.sock.settimeout(REPLY_TIMEOUT)
        self._frame, self._esc, self._frames = bytearray(), False, []
        if self.passcode or self.prefix:
            self._login()

    def _login(self):
        """Log in without a passcode first, then with ours if that does not allow everything: QLab
        answers "badpass" to any passcode for a workspace that has none."""
        try:
            rights = self._ask_rights()
            if "control" not in rights and self.passcode:
                rights = self._ask_rights(self.passcode)
                if not rights.startswith("ok"):
                    raise PasscodeError("Wrong QLab passcode")
            elif rights == "ok:" or not rights.startswith("ok"):
                raise PasscodeError("This workspace needs its QLab passcode")
            self.can_control = ":" not in rights or "control" in rights
        except BaseException:
            self.close()
            raise

    def _ask_rights(self, *passcode):
        """/connect; QLab answers "ok:view|edit|control" (what is allowed, "ok:" = nothing) or "badpass"."""
        self.sock.sendall(slip_encode(build_msg(self.prefix + "/connect", *passcode)))
        deadline = time.monotonic() + REPLY_TIMEOUT
        while time.monotonic() < deadline:
            while self._frames:
                addr, arg = parse_msg(self._frames.pop(0))
                if addr.startswith("/reply") and addr.endswith("/connect") and arg is not None:
                    return str(json.loads(arg).get("data", ""))
            self._read_frames()
        raise ConnectionError("QLab did not answer /connect")

    def close(self):
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
        self.sock = None

    def _read_frames(self):
        data = self.sock.recv(65536)
        if not data:
            raise ConnectionError("QLab closed the connection")
        for c in data:
            if self._esc:
                self._frame.append(SLIP_END if c == SLIP_ESC_END else SLIP_ESC if c == SLIP_ESC_ESC else c)
                self._esc = False
            elif c == SLIP_ESC:
                self._esc = True
            elif c == SLIP_END:
                if self._frame:
                    self._frames.append(bytes(self._frame))
                    self._frame = bytearray()
            else:
                self._frame.append(c)

    def send(self, address, *floats):
        """Fire-and-forget (buttons): send, then drop any replies already waiting."""
        self.send_many([(address,) + floats])

    def send_many(self, messages):
        """Send several messages back to back in one write (e.g. pause, loadAt, resume)."""
        with self.lock:
            if self.sock is None:
                self._connect()
            try:
                self.sock.sendall(b"".join(slip_encode(build_msg(self.prefix + m[0], *m[1:])) for m in messages))
                self.sock.setblocking(False)
                try:
                    while self.sock.recv(65536):
                        pass
                except (BlockingIOError, InterruptedError):
                    pass
                finally:
                    self.sock.settimeout(REPLY_TIMEOUT)
            except OSError:
                self.close()
                raise

    def check_ready(self, deadline):
        """Return once QLab has just answered on this connection, else raise NotSent.

        Anything written to a QLab that hangs, or to a connection that is gone, would wait and
        be carried out later. The query alternates, also from one command to the next,
        because QLab skips every second reply to a repeated one."""
        for _ in range(4):
            self.checks += 1
            address = "/version" if self.checks % 2 else "/cue/playhead/uniqueID"
            left = deadline - time.monotonic()
            if left <= 0:
                break
            try:
                reply = self.request(address, min(0.25, left))
            except (OSError, ConnectionError):
                continue                     # connection was gone: the next try opens a new one
            if reply and reply.get("status") == "denied":
                self.close()                 # passcode switched on or changed: log in again
                continue
            if reply and time.monotonic() < deadline:
                return
        self.close()
        raise NotSent("QLab is not answering")

    def request(self, address, timeout=REPLY_TIMEOUT):
        """Send address; return the reply's JSON dict, or None on timeout/error reply."""
        address = self.prefix + address
        with self.lock:
            if self.sock is None:
                self._connect()
            try:
                self.sock.settimeout(timeout)
                self.sock.sendall(slip_encode(build_msg(address)))
                want = "/reply" + address
                deadline = time.monotonic() + timeout
                while time.monotonic() < deadline:
                    while self._frames:
                        addr, arg = parse_msg(self._frames.pop(0))
                        if addr == want and arg is not None:
                            return json.loads(arg)
                    self._read_frames()
                return None
            except socket.timeout:
                self._frames = []
                return None
            except (OSError, ConnectionError, ValueError):
                self.close()
                raise


# ---------------------------------------------------------------- polling

def flatten(cues, out, parent=None):
    """Cues in QLab's list order; group children follow their group and get its ID as "parent"."""
    for c in cues:
        c["parent"] = parent
        out.append(c)
        flatten(c.get("cues") or [], out, c["uniqueID"])
    return out


EMPTY_STATE = {"connected": False, "loading": False, "error": "", "playheadId": None, "selectedIds": [], "notes": "", "notesKey": "", "needsPasscode": False,
               "rows": [], "sel": None, "lists": [], "listId": None, "readOnly": False}


MEDIA_KEY_SALT = secrets.token_bytes(16)


def media_key(media):
    """The same for cues that share a waveform. A fingerprint, because every page gets it and file
    paths must not leave this machine; salted, so that a guessed path cannot be checked against it."""
    text = "%s|%s|%s|%s" % (media.get("file", ""), media.get("start", 0), media.get("end", 0), media.get("rate", 1))
    return hashlib.sha256(MEDIA_KEY_SALT + text.encode("utf-8", "surrogatepass")).hexdigest()[:20]


def report_unexpected(what):
    """Something nobody thought of: say so in the terminal, the caller carries on."""
    print(f"Unexpected problem while {what}, trying again:\n{traceback.format_exc()}", file=sys.stderr, flush=True)


class Poller(threading.Thread):
    """Reads one workspace over and over; qlab is a connection to that workspace."""

    def __init__(self, qlab, waveforms=None):
        super().__init__(daemon=True)
        self.qlab = qlab
        self.waveforms = waveforms
        self.state_lock = threading.Lock()
        self.state = dict(EMPTY_STATE, loading=True, error="Loading workspace ...")
        self.read_at = time.monotonic()      # when the times in self.state were read
        self.stopped = False
        self.static = {}     # uniqueID -> {"name":..., "duration":...}
        self.media = {}      # uniqueID -> {"type", "file", "start", "end", "rate"}
        self.media_lock = threading.Lock()
        self.loaded = {}     # uniqueID -> loaded_at() of the cues that are loaded at a time
        self.selected = []   # selected cues of the last sweep
        self.all_notes = {"key": "", "notes": []}      # the different notes in the list, see GET /notes
        self.sweeps = 0
        self.reported = False
        self.wake = threading.Event()        # set: try again now (a passcode was entered)

    def data(self, address):
        reply = self.qlab.request(address)
        if reply and reply.get("status") == "denied":
            raise PasscodeError("QLab denied access: this workspace needs its QLab passcode")
        if not reply or reply.get("status") != "ok":
            return None
        return reply.get("data")

    def sweep(self):
        self.sweeps += 1
        lists = self.data("/cueLists")
        if lists is None:                    # one lost reply is no reason to report a lost connection
            self.data("/version")
            lists = self.data("/cueLists")
            if lists is None:
                raise ConnectionError("no reply from QLab")
        # GO acts on the list that is open in QLab, so that is the one to show
        current = self.data("/currentCueListID")
        shown = next((l for l in lists if l["uniqueID"] == current), lists[0] if lists else None)
        cues = flatten(shown.get("cues") or [], []) if shown else []
        # one query tells which cues to ask for their times, so long lists stay fast
        active = self.data("/runningOrPausedCues/uniqueIDs")
        active = None if active is None else {a.get("uniqueID") for a in active}

        rows = []
        read_at = time.monotonic()
        for i, c in enumerate(cues):
            cid = c["uniqueID"]
            # a tenth of the list per sweep, so no single sweep takes long
            refresh = cid not in self.static or (i + self.sweeps) % STATIC_EVERY == 0
            if refresh:
                cue_notes = self.data(f"/cue_id/{cid}/notes")
                if cue_notes is None:        # a lost reply must not change the size of the notes panel
                    cue_notes = self.static.get(cid, {}).get("notes", "")
                self.static[cid] = {
                    "notes": cue_notes,
                    "name": self.data(f"/cue_id/{cid}/displayName") or c.get("listName") or "",
                    "duration": self.data(f"/cue_id/{cid}/duration"),
                    "broken": self.data(f"/cue_id/{cid}/isBroken") is True,   # e.g. missing media file
                    "continueMode": self.data(f"/cue_id/{cid}/continueMode"),   # 1 auto-continue, 2 auto-follow
                    "preWait": self.data(f"/cue_id/{cid}/preWait") or 0,
                    "postWait": self.data(f"/cue_id/{cid}/postWait") or 0,
                }
                self.fetch_media(cid, c.get("type", ""))
            media = self.media_of(cid) or {}
            st = self.static[cid]
            ask = active is None or cid in active or st["preWait"] > 0 or st["postWait"] > 0
            running = ask and self.data(f"/cue_id/{cid}/isRunning") is True
            paused = ask and self.data(f"/cue_id/{cid}/isPaused") is True
            panicking = ask and self.data(f"/cue_id/{cid}/isPanicking") is True   # fading out
            elapsed = self.data(f"/cue_id/{cid}/actionElapsed") if (running or paused) else 0
            wait, post = self.waits(cid, st, paused, elapsed) if (running or paused) else (None, None)
            # any cue can be loaded at a time; the selected one is the likeliest, so ask it every sweep
            loaded = None
            if not (running or paused) and (refresh or cid in self.loaded or cid in self.selected):
                loaded = self.loaded_at(cid)
            if loaded:
                self.loaded[cid] = loaded
            else:
                self.loaded.pop(cid, None)
            rows.append({
                "id": cid,
                "loaded": loaded,
                "wait": wait,                # {"kind": "pre"|"post", "elapsed", "duration"} while waiting
                "post": post,                # {"elapsed", "duration"} while the post-wait runs
                "preWait": st["preWait"], "postWait": st["postWait"] if st["continueMode"] != 2 else 0,
                "parent": c["parent"],
                "continueMode": st["continueMode"],
                "number": c.get("number", ""),
                "name": st["name"],
                "type": c.get("type", ""),
                "color": c.get("colorName/live") or c.get("colorName") or "none",
                "flagged": bool(c.get("flagged")),
                "armed": c.get("armed", True) is not False,
                "duration": st["duration"],
                "broken": st["broken"],
                "running": running,
                "paused": paused,
                "panicking": panicking,
                "elapsed": elapsed,
                "hasMedia": bool(media.get("file")),
                "mediaKey": media_key(media),
                "start": media.get("start", 0), "end": media.get("end", 0), "rate": media.get("rate", 1),
            })

        playhead_id = self.data("/cue/playhead/uniqueID")           # standby cue, by ID
        selected = [s.get("uniqueID") for s in (self.data("/selectedCues") or [])]
        self.selected = selected
        notes = self.data("/cue/selected/notes") or ""
        texts = sorted({self.static[c["uniqueID"]]["notes"] for c in cues} - {""})
        all_notes = {"key": format(hash(tuple(texts)), "x"), "notes": texts}
        sel = self.selected_info(selected[0], rows, self.sweeps % STATIC_EVERY == 1) if selected else None
        with self.state_lock:
            self.read_at = read_at
            self.all_notes = all_notes
            self.state = {"lists": [{"id": l["uniqueID"], "name": l.get("listName") or l.get("name") or "",
                                     "active": bool(active) and any(c["uniqueID"] in active for c in
                                                                    flatten(l.get("cues") or [], []))}
                                    for l in lists],
                          "listId": shown["uniqueID"] if shown else None,
                          "readOnly": not self.qlab.can_control, "connected": True, "loading": False, "error": "",
                          "playheadId": playhead_id, "selectedIds": selected, "notes": notes,
                          "notesKey": all_notes["key"],
                          "rows": rows, "sel": sel}

    def loaded_at(self, cid):
        """Where a cue that has not been started will begin: {"pre", "action", "post"} = seconds
        already gone of each. None if it begins at the start, as usual."""
        if self.data(f"/cue_id/{cid}/isLoaded") is not True:
            return None
        at = {"pre": self.data(f"/cue_id/{cid}/preWaitElapsed") or 0,
              "action": self.data(f"/cue_id/{cid}/actionElapsed") or 0,
              "post": self.data(f"/cue_id/{cid}/postWaitElapsed") or 0}
        return at if any(at.values()) else None

    def waits(self, cid, st, paused, elapsed):
        """(wait, post) of one running or paused cue, see sweep(). The post-wait starts together with
        the cue's own action, so it only counts as waiting once that is over; "post" is its
        progress from the beginning. For auto-follow QLab sets the post-wait
        to the cue's duration, so there is nothing to show."""
        pre, post = st["preWait"], st["postWait"] if st["continueMode"] != 2 else 0
        if not (pre > 0 or post > 0):
            return None, None
        if paused:                           # isActionRunning is always false while paused
            acting = 0 < (elapsed or 0) < (st["duration"] or 0)
        else:
            acting = self.data(f"/cue_id/{cid}/isActionRunning") is True
        if pre > 0 and not acting:
            gone = self.data(f"/cue_id/{cid}/preWaitElapsed") or 0
            if gone < pre:
                return {"kind": "pre", "elapsed": gone, "duration": pre}, None
        if post > 0:
            gone = self.data(f"/cue_id/{cid}/postWaitElapsed") or 0
            if 0 < gone < post:
                left = {"elapsed": gone, "duration": post}
                return (None if acting else dict(left, kind="post")), left
        return None, None

    def fetch_media(self, cid, ctype):
        """Media file + trim of one cue; queues the file for background decoding."""
        media = {"type": ctype, "file": "", "start": 0, "end": 0, "rate": 1}
        if ctype in MEDIA_TYPES:
            media.update(file=self.data(f"/cue_id/{cid}/fileTarget") or "",
                         start=self.data(f"/cue_id/{cid}/startTime") or 0,
                         end=self.data(f"/cue_id/{cid}/endTime") or 0,
                         rate=self.data(f"/cue_id/{cid}/rate") or 1)
        with self.media_lock:
            self.media[cid] = media
        if media["file"] and self.waveforms:
            self.waveforms.prefetch(media["file"])
        return media

    def selected_info(self, cid, rows, do_static):
        """Everything the waveform panel needs about the (first) selected cue."""
        row = next((r for r in rows if r["id"] == cid), None)
        media = self.media_of(cid)
        if media is None or (do_static and row is None):
            ctype = row["type"] if row else (self.data(f"/cue_id/{cid}/type") or "")
            media = self.fetch_media(cid, ctype)
        if row is None:     # selected cue outside the shown rows: ask for its live state
            running = self.data(f"/cue_id/{cid}/isRunning") is True
            paused = self.data(f"/cue_id/{cid}/isPaused") is True
            row = {"number": self.data(f"/cue_id/{cid}/number") or "",
                   "name": self.data(f"/cue_id/{cid}/displayName") or "",
                   "duration": self.data(f"/cue_id/{cid}/duration"),
                   "running": running, "paused": paused,
                   "elapsed": self.data(f"/cue_id/{cid}/actionElapsed") if (running or paused) else 0}
        elapsed = row["elapsed"]
        if media["file"] and not (row["running"] or row["paused"]):
            elapsed = self.data(f"/cue_id/{cid}/actionElapsed") or 0   # e.g. loaded at a time (Seek)
        return {"id": cid, "number": row["number"], "name": row["name"],
                "duration": row["duration"], "running": row["running"] and not row.get("wait"),
                "paused": row["paused"], "elapsed": elapsed, "hasMedia": bool(media["file"]),
                "mediaKey": media_key(media),
                "start": media["start"], "end": media["end"], "rate": media["rate"]}

    def media_of(self, cid):
        with self.media_lock:
            return self.media.get(cid)

    def notes_of(self, cid):
        """Notes of any cue in the list, from the last full read (for the monitor's preview)."""
        st = self.static.get(cid)
        return st["notes"] if st else ""

    def run(self):
        while not self.stopped:
            try:
                self.sweep()
                time.sleep(SWEEP_PAUSE)
            except PasscodeError as e:
                self.qlab.close()
                with self.state_lock:
                    self.state = dict(self.state, connected=False, loading=False, error=str(e), needsPasscode=True)
                self.wake.wait(2.0)
                self.wake.clear()
                continue
            except (OSError, ConnectionError, ValueError):
                self.qlab.close()
                with self.state_lock:
                    self.state = dict(self.state, connected=False, loading=False, error="")
                time.sleep(1.0)
            except Exception:                # e.g. an answer of an unknown kind: must not end the polling for good
                if not self.reported:
                    self.reported = True     # once is enough, this can repeat every second
                    report_unexpected("reading the workspace")
                self.qlab.close()
                self.static = {}             # read everything again: the odd value may be in here
                with self.state_lock:
                    self.state = dict(self.state, connected=False, loading=False, error="Unexpected answer from QLab")
                time.sleep(1.0)
        self.qlab.close()

    def snapshot(self):
        """The state plus "age": how many seconds ago its elapsed times were read."""
        with self.state_lock:
            state = dict(self.state, age=time.monotonic() - self.read_at)
        if (state["connected"] or state["loading"]) and state["age"] > STALE_AFTER:
            state.update(connected=False, loading=False, error="QLab is not responding")
        return state


class Workspace:
    """An open QLab workspace some page is using: its poller and its connection for commands."""

    def __init__(self, hub, wid):
        passcode = hub.passcodes.get(wid, hub.passcode)
        self.qlab = QLabConnection(hub.host, hub.port, passcode, wid)
        self.poller = Poller(QLabConnection(hub.host, hub.port, passcode, wid), hub.waveforms)
        self.used = time.monotonic()
        self.panic_lock = threading.Lock()
        self.panic_at = 0.0                  # when PANIC was last pressed, on any device
        self.poller.start()

    def panic_pressed(self, at):
        with self.panic_lock:
            self.panic_at = max(self.panic_at, min(at, time.monotonic()))

    def go(self, at):
        """Send a GO that was pressed at this time. False if PANIC was pressed after it: a GO that was
        slow on the way must not start a cue right after everything was stopped."""
        with self.panic_lock:                # a PANIC now either stops this GO here, or is sent after it
            if at <= self.panic_at:
                return False
            self.qlab.send(COMMANDS["go"])
            return True

    def needs_passcode(self):
        return bool(self.poller.snapshot().get("needsPasscode"))

    def use_passcode(self, passcode):
        """Log both connections in again with this passcode; every page shows "loading" until it works."""
        for conn in (self.qlab, self.poller.qlab):
            with conn.lock:
                conn.passcode = passcode
                conn.close()
        with self.poller.state_lock:
            self.poller.state = dict(self.poller.state, needsPasscode=False, loading=True, error="Loading workspace ...")
        self.poller.wake.set()

    def close(self):
        self.poller.stopped = True
        self.qlab.close()


class Hub(threading.Thread):
    """Knows which workspaces are open in QLab and polls those that pages ask for."""

    def __init__(self, host, port, passcode, waveforms):
        super().__init__(daemon=True)
        self.host, self.port, self.passcode, self.waveforms = host, port, passcode, waveforms
        self.lock = threading.Lock()
        self.online = False
        self.problem = ""    # why QLab is not reachable
        self.names = {}      # workspace ID -> name, in QLab's order
        self.active = {}     # workspace ID -> Workspace
        self.passcodes = {}  # workspace ID -> QLab passcode entered in the page
        self.unlocking = threading.Lock()      # one passcode at a time, see unlock()

    def run(self):
        qlab = QLabConnection(self.host, self.port)      # /workspaces needs no passcode
        reported = False
        while True:
            try:
                reply = qlab.request("/workspaces")
                qlab.request("/version")                 # QLab skips replies to a repeated query
                if reply and reply.get("status") == "ok":
                    self.update({w["uniqueID"]: w.get("displayName", "") for w in reply.get("data") or []})
                elif reply is None:                      # only shown while there was never an answer
                    self.problem = f"Something answers on port {self.port}, but not like QLab"
            except (OSError, ConnectionError, ValueError) as e:
                with self.lock:
                    self.online, self.problem = False, connection_problem(e, self.host, self.port)
            except Exception:                            # must not end for good, see Poller.run()
                if not reported:
                    reported = True
                    report_unexpected("asking for the workspaces")
                qlab.close()
                with self.lock:
                    self.online, self.problem = False, "Unexpected answer from QLab"
            time.sleep(1.0)

    def update(self, names):
        with self.lock:
            self.online, self.names = True, names
            for wid, w in list(self.active.items()):
                if wid not in names or time.monotonic() - w.used > WORKSPACE_IDLE:
                    self.active.pop(wid).close()

    def get(self, wid):
        """The Workspace for this ID, or None if it is not open. Without an ID: the only open one.
        A closed workspace is never replaced by another, so GO cannot reach the wrong one."""
        with self.lock:
            if not wid and len(self.names) == 1:
                wid = next(iter(self.names))
            if wid not in self.names:
                return None
            if wid not in self.active:
                self.active[wid] = Workspace(self, wid)
            self.active[wid].used = time.monotonic()
            return self.active[wid]

    def unlock(self, wid, passcode):
        """A QLab passcode entered in the page: None if it works now, else why not. One at a time: if
        two people enter one, the second finds the workspace already unlocked and changes nothing,
        so a wrong passcode never replaces a right one."""
        with self.lock:              # no ID (page just opened): the workspace /state shows it
            wid = wid or next(iter(self.names), "")
        with self.unlocking:
            w = self.get(wid)
            if w is None:
                return "This workspace is no longer open"
            if not w.needs_passcode():
                return None
            test = QLabConnection(self.host, self.port, passcode, wid)
            try:
                reply = test.request("/cue/playhead/uniqueID")
                if not reply:
                    return "QLab did not answer. Try again."
                if reply.get("status") == "denied":
                    return "Wrong QLab passcode"
            except PasscodeError:
                return "Wrong QLab passcode"
            except (OSError, ConnectionError, ValueError):
                return "QLab not reachable"
            finally:
                test.close()
            with self.lock:
                self.passcodes[wid] = passcode
            w.use_passcode(passcode)
            return None

    def state(self, wid):
        """State for the page; without an ID (page just opened) that of the first workspace."""
        with self.lock:
            online, names = self.online, dict(self.names)
        wid = wid or next(iter(names), "")
        w = self.get(wid)
        state = w.poller.snapshot() if w else dict(EMPTY_STATE)
        if not online:
            state.update(connected=False, loading=False, error=self.problem)
        elif not w:
            state["error"] = ("This workspace is no longer open. Choose another one above." if names
                              else "No workspace is open in QLab")
        state.update(workspaceId=wid, workspace=names.get(wid, ""), closed=online and not w,
                     workspaces=[{"id": i, "name": n} for i, n in names.items()])
        return state


# ---------------------------------------------------------------- waveforms

class _ASBD(ctypes.Structure):          # AudioStreamBasicDescription
    _fields_ = [("mSampleRate", ctypes.c_double), ("mFormatID", ctypes.c_uint32),
                ("mFormatFlags", ctypes.c_uint32), ("mBytesPerPacket", ctypes.c_uint32),
                ("mFramesPerPacket", ctypes.c_uint32), ("mBytesPerFrame", ctypes.c_uint32),
                ("mChannelsPerFrame", ctypes.c_uint32), ("mBitsPerChannel", ctypes.c_uint32),
                ("mReserved", ctypes.c_uint32)]


class _AudioBuffer(ctypes.Structure):
    _fields_ = [("mNumberChannels", ctypes.c_uint32), ("mDataByteSize", ctypes.c_uint32),
                ("mData", ctypes.c_void_p)]


class _AudioBufferList(ctypes.Structure):
    _fields_ = [("mNumberBuffers", ctypes.c_uint32), ("mBuffers", _AudioBuffer * 1)]


def _fourcc(s):
    return struct.unpack(">I", s.encode("ascii"))[0]


_AT = _CF = None


def _audiotoolbox():
    """Load AudioToolbox/CoreFoundation once (macOS only); None elsewhere."""
    global _AT, _CF
    if _AT is None:
        at, cf = ctypes.util.find_library("AudioToolbox"), ctypes.util.find_library("CoreFoundation")
        if not at or not cf:
            _AT = False
            return None
        _AT, _CF = ctypes.CDLL(at), ctypes.CDLL(cf)
        _CF.CFURLCreateFromFileSystemRepresentation.restype = ctypes.c_void_p
        _CF.CFURLCreateFromFileSystemRepresentation.argtypes = [ctypes.c_void_p, ctypes.c_char_p,
                                                                ctypes.c_long, ctypes.c_bool]
        _CF.CFRelease.argtypes = [ctypes.c_void_p]
        _AT.ExtAudioFileOpenURL.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
        _AT.ExtAudioFileGetProperty.argtypes = [ctypes.c_void_p, ctypes.c_uint32,
                                                ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p]
        _AT.ExtAudioFileSetProperty.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32,
                                                ctypes.c_void_p]
        _AT.ExtAudioFileRead.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32),
                                         ctypes.POINTER(_AudioBufferList)]
        _AT.ExtAudioFileDispose.argtypes = [ctypes.c_void_p]
    return _AT or None


def envelope_of(samples, channels, env):
    """Append one peak (0..255) per DECODE_RATE/ENV_RATE frames of interleaved int16 samples."""
    blk = (DECODE_RATE // ENV_RATE) * channels
    for i in range(0, len(samples), blk):
        seg = samples[i:i + blk]
        m = max(max(seg), -min(seg))
        env.append(min(255, m * 255 // 32767))


def decode_audiotoolbox(path):
    at = _audiotoolbox()
    if not at:
        raise ValueError("AudioToolbox not available")
    raw = os.fsencode(path)
    url = _CF.CFURLCreateFromFileSystemRepresentation(None, raw, len(raw), False)
    if not url:
        raise ValueError("Invalid path")
    ref = ctypes.c_void_p()
    try:
        if at.ExtAudioFileOpenURL(url, ctypes.byref(ref)) != 0:
            raise ValueError("File could not be opened")
        ffmt, size = _ASBD(), ctypes.c_uint32(ctypes.sizeof(_ASBD))
        if at.ExtAudioFileGetProperty(ref, _fourcc("ffmt"), ctypes.byref(size), ctypes.byref(ffmt)) != 0:
            raise ValueError("Unknown format")
        ch = max(1, min(int(ffmt.mChannelsPerFrame), 8))
        client = _ASBD(DECODE_RATE, _fourcc("lpcm"), 4 | 8, 2 * ch, 1, 2 * ch, ch, 16, 0)  # int16, packed
        if at.ExtAudioFileSetProperty(ref, _fourcc("cfmt"), ctypes.sizeof(_ASBD), ctypes.byref(client)) != 0:
            raise ValueError("Format cannot be converted")
        frames_per_read = (DECODE_RATE // ENV_RATE) * 256
        buf = ctypes.create_string_buffer(frames_per_read * 2 * ch)
        env, pending = bytearray(), array("h")
        blk = (DECODE_RATE // ENV_RATE) * ch
        while True:
            abl = _AudioBufferList(1, (_AudioBuffer * 1)(_AudioBuffer(ch, len(buf), ctypes.cast(buf, ctypes.c_void_p))))
            n = ctypes.c_uint32(frames_per_read)
            if at.ExtAudioFileRead(ref, ctypes.byref(n), ctypes.byref(abl)) != 0:
                raise ValueError("Read error")
            if n.value == 0:
                break
            pending.frombytes(buf.raw[:n.value * 2 * ch])
            full = len(pending) - len(pending) % blk
            envelope_of(pending[:full], ch, env)
            del pending[:full]
        if pending:
            envelope_of(pending, ch, env)
        return bytes(env)
    finally:
        if ref:
            at.ExtAudioFileDispose(ref)
        _CF.CFRelease(url)


def find_ffmpeg():
    """ffmpeg on the PATH, or where Homebrew puts it: started from Finder, the PATH lacks those."""
    return shutil.which("ffmpeg") or next((p for p in ("/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg")
                                           if os.access(p, os.X_OK)), None)


def decode_ffmpeg(path):
    exe = find_ffmpeg()
    if not exe:
        raise LookupError("ffmpeg not installed")
    # the first sound track, as macOS reads it and QLab plays it unless told otherwise
    proc = subprocess.Popen([exe, "-nostdin", "-loglevel", "error", "-i", path, "-map", "0:a:0", "-ac", "1",
                             "-ar", str(DECODE_RATE), "-f", "s16le", "-"],
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    env = bytearray()
    size = DECODE_RATE // ENV_RATE * 2 * 256         # bytes: whole envelope steps, so only the last read has a rest
    try:
        while True:                                  # piece by piece: an hour of audio is 58 MB
            data = proc.stdout.read(size)
            samples = array("h")
            samples.frombytes(data[:len(data) - len(data) % 2])
            if sys.byteorder == "big":
                samples.byteswap()
            envelope_of(samples, 1, env)
            if len(data) < size:
                break
        failed = proc.wait() != 0
    finally:
        proc.kill()                                  # does nothing if it has ended
        proc.stdout.close()
        proc.wait()
    if failed or not env:
        raise ValueError("No audio in this file")
    return bytes(env)


class Waveforms:
    """Peak envelopes (ENV_RATE values/s, 0..255) of media files, decoded in a background
    thread and kept in RAM only. A requested file jumps ahead of prefetched ones."""

    def __init__(self):
        self.lock = threading.Lock()
        self.cache = {}       # (path, mtime, size) -> {"status": "pending"|"ok"|"error", "env": bytes}
        self.jobs = queue.PriorityQueue()
        self.seq = 0
        threading.Thread(target=self._worker, daemon=True).start()

    def _entry(self, path, priority):
        try:
            st = os.stat(path)
        except OSError:
            return None
        key = (path, st.st_mtime, st.st_size)
        with self.lock:
            for old in [k for k in self.cache if k[0] == path and k != key]:
                del self.cache[old]                       # file changed on disk
            entry = self.cache.get(key)
            if entry is None:
                entry = self.cache[key] = {"status": "pending", "env": b"", "queued": 9}
            if entry["status"] == "pending" and priority < entry["queued"]:
                entry["queued"] = priority
                self.seq += 1
                self.jobs.put((priority, self.seq, key))
        return entry

    def prefetch(self, path):
        self._entry(path, 1)

    def get(self, media):
        """JSON-able dict for the cue's trimmed region; decodes first if needed."""
        entry = self._entry(media["file"], 0)
        if entry is None:
            return {"status": "error", "message": "File not found"}
        if entry["status"] != "ok":
            if entry.get("again"):
                with self.lock:
                    self.cache = {k: v for k, v in self.cache.items() if v is not entry}
            return {"status": entry["status"], "message": entry.get("message", "")}
        env = entry["env"]
        file_len = len(env) / ENV_RATE
        start = max(0.0, float(media["start"] or 0))
        end = float(media["end"] or 0)
        if end <= start or end > file_len:
            end = file_len
        a, b = int(start * ENV_RATE), max(int(end * ENV_RATE), int(start * ENV_RATE) + 1)
        region = env[a:b]
        peaks = []
        n = len(region)
        for i in range(WAVE_BINS):
            seg = region[i * n // WAVE_BINS:max((i + 1) * n // WAVE_BINS, i * n // WAVE_BINS + 1)]
            peaks.append(max(seg) if seg else 0)
        return {"status": "ok", "start": start, "end": end, "peaks": peaks}

    def _worker(self):
        while True:
            _, _, key = self.jobs.get()
            with self.lock:
                entry = self.cache.get(key)
            if entry is None or entry["status"] != "pending" or entry.get("busy"):
                continue
            entry["busy"] = True
            try:
                try:              # macOS privacy: QLab may read Desktop, Documents etc., the script maybe not
                    open(key[0], "rb").close()
                except PermissionError:
                    entry["again"] = True        # tried again when asked next, once access is allowed
                    raise ValueError("macOS does not let the script read this file. Allow the app that runs it "
                                     "(e.g. Terminal) in System Settings > Privacy & Security > Files and Folders.")
                try:
                    env = decode_audiotoolbox(key[0])
                except (OSError, ValueError) as e:
                    try:
                        env = decode_ffmpeg(key[0])
                    except LookupError:          # say what macOS had to say about the file
                        why = "File could not be read" if isinstance(e, OSError) else e
                        raise ValueError(f"{why} (macOS cannot read this file, and ffmpeg is not installed)")
                entry["env"], entry["status"] = env, "ok"
            except ValueError as e:
                entry["message"], entry["status"] = str(e), "error"
            except Exception as e:           # the text of an OSError has the path in it: not for the page
                entry["message"], entry["status"] = "File could not be read", "error"
                if not isinstance(e, OSError):
                    report_unexpected("reading a media file")


# ---------------------------------------------------------------- web page

PAGE = r"""<!DOCTYPE html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, user-scalable=no, viewport-fit=cover">
<meta name="apple-mobile-web-app-capable" content="yes">
<title>Web Remote for QLab</title>
<style>
  :root {
    --bg:#1b1b1b; --panel:#252525; --row-a:#2c2c2c; --row-b:#272727; --line:#3a3a3a;
    --text:#e8e8e8; --dim:#8c8c8c; --header:#9a9a9a;
    --select:#2257d6; --green:#3cb44b; --red:#ff3b30; --yellow:#f5c518; --bar:#0a5c24;
    --raised:#2e2e2e; --head:#323232; --edge:#5a5a5a; --frame:#858585; --mark:#fff;
    --on:#3a3a3a; --on-text:#fff; --on-edge:#8a8a8a; --seek:#e8862a; --seek-bg:#5a3a10; --press:1.5;
    --go:linear-gradient(#1f3d24,#16301b); --stop:linear-gradient(#4a3a14,#382c0f); --stop-text:#fff;
    --panic:linear-gradient(#4a1c1a,#381513); --pulse-a:#4a1c1a; --pulse-b:#e0352b; --arrow-edge:#fff; --arrow:#fff;
    --wave-line:#3a3a3a; --wave-rest:#9a9a9a; --wave-played:#3cb44b; --wave-pos:#fff;
    --wait:#3cc3d6; --wait-bar:#0d5561; --load-bar:#75691a;
    color-scheme:dark;
  }
  :root.light {
    --bg:#ececf0; --panel:#fff; --row-a:#fff; --row-b:#f3f3f6; --line:#cfcfd6;
    --text:#1b1b1b; --dim:#6a6a70; --header:#55555c;
    --green:#1f8a34; --red:#d42318; --yellow:#a87900; --bar:#a9dfb4;
    --raised:#f7f7f9; --head:#e2e2e8; --edge:#9a9aa3; --frame:#85858f; --mark:#1b1b1b;
    --on:#d3d3db; --on-text:#1b1b1b; --on-edge:#77777f; --seek:#b85c00; --seek-bg:#ffe0bd; --press:.85;
    --go:linear-gradient(#2f9e47,#24833a); --stop:linear-gradient(#f7d25a,#eebd2c); --stop-text:#1b1b1b;
    --panic:linear-gradient(#dc3d33,#c42a21); --pulse-a:#dc3d33; --pulse-b:#6d0b06; --arrow-edge:#85858f; --arrow:#d0d0d9;
    --wave-line:#cfcfd6; --wave-rest:#8b8b94; --wave-played:#1f8a34; --wave-pos:#1b1b1b;
    --wait:#08798b; --wait-bar:#a9e2ea; --load-bar:#efdf8c;
    color-scheme:light;
  }
  /* a selected row is blue with white text in both modes, so it always uses the dark mode's colours */
  .row.selected { --green:#3cb44b; --red:#ff3b30; --yellow:#f5c518; --bar:#0a5c24; --mark:#fff; --dim:#c3cfee;
                  --wait:#3cc3d6; --wait-bar:#0d5561; --load-bar:#75691a; }
  * { box-sizing:border-box; }
  html,body { margin:0; background:var(--bg); color:var(--text);
              font-family:-apple-system,BlinkMacSystemFont,"SF Pro Text","Helvetica Neue",Arial,sans-serif;
              -webkit-font-smoothing:antialiased; }
  html { -webkit-text-size-adjust:none; text-size-adjust:none; }
  /* extra room at the top/bottom so the iPad status bar / home indicator never cover anything */
  /* The page size is a CSS zoom. Safari on iPad and iPhone does not apply it to text, so all font sizes
     in here are multiplied by --font, see fontFactor() */
  #app { --font:1; font-size:calc(16px * var(--font)); width:100%; max-width:1000px; margin:0 auto;
         padding:calc(28px + env(safe-area-inset-top, 0px)) calc(16px + env(safe-area-inset-right, 0px))
                 0 calc(16px + env(safe-area-inset-left, 0px)); }
  /* The page is as high as the screen (set in applyWidth). If not everything fits, #middle (cue list and notes) gets smaller
     and scrolls inside. On a very low screen it stops shrinking and the page scrolls instead. */
  #app { display:flex; flex-direction:column; }
  #app > * { flex:none; }
  #app::after { content:""; flex:none; height:calc(20px + env(safe-area-inset-bottom, 0px)); }      /* space at the bottom */
  /* The grid gives both their minimum, then the rest evenly until one has all it needs. --rows: rows in the list.
     --notes-fit: the notes panel with the longest notes, up to a few lines (fitNotes) */
  #app > #middle { --list-min:calc(30px + 30px * min(var(--rows, 1), 6)); --notes-min:min(var(--notes-fit, 100px), 190px);
                   flex:0 1 auto; min-height:calc(var(--list-min) + var(--notes-min)); display:grid; grid-template-columns:minmax(0,1fr);
                   grid-template-rows:minmax(var(--list-min), max-content) minmax(var(--notes-min), max-content); }
  #app > #middle.no-notes { --notes-min:0px; grid-template-rows:minmax(var(--list-min), max-content); }
  .lost #middle { --list-min:190px !important; }

  /* transport: GO / Panic / previous / next */
  .buttons { display:grid; grid-template-columns:200fr 150fr 150fr 110fr 110fr; gap:12px; height:90px; }
  .btn { border-radius:10px; display:flex; align-items:center; justify-content:center;
         font-size:calc(30px * var(--font)); font-weight:600; letter-spacing:.5px; cursor:pointer; user-select:none;
         -webkit-user-select:none; touch-action:manipulation; transition:filter .06s, transform .06s; }
  .btn:active, .btn.down { filter:brightness(var(--press)); transform:scale(.98); }
  #go    { background:var(--go); border:2px solid var(--green); color:#fff; }
  #stop  { background:var(--stop); border:2px solid var(--yellow); color:var(--stop-text); font-size:calc(24px * var(--font)); }
  #panic { background:var(--panic); border:2px solid #d9342b; color:#fff; font-size:calc(24px * var(--font)); }
  #prev, #next { background:var(--arrow); border:2px solid var(--arrow-edge); color:#1b1b1b; font-size:calc(26px * var(--font)); }
  .small .buttons { gap:8px; }
  .small #stop, .small #panic { font-size:calc(17px * var(--font)); letter-spacing:0; }

  /* info line: cue list - clock - total */
  .info { display:grid; grid-template-columns:1fr auto 1fr; align-items:center; gap:8px 12px;
          margin:12px 0 10px; padding:0 4px; font-size:calc(14px * var(--font)); color:var(--header); }
  /* dropdowns for the workspace and the cue list; plain text while there is only one to choose */
  .menu-box { position:relative; min-width:0; }
  .menu-label { display:flex; align-items:center; gap:8px; color:var(--text); }
  .menu-name { flex:1; min-width:0; text-align:left; overflow:hidden; white-space:nowrap; text-overflow:ellipsis; }
  .menu-arrow { display:none; flex:none; }
  svg.icon.menu-arrow { width:22px; height:22px; stroke-width:2.8; }
  .choice .menu-label { cursor:pointer; padding:6px 8px 6px 10px; border:1px solid var(--edge); border-radius:6px;
                        background:var(--raised); user-select:none; -webkit-user-select:none; }
  .choice .menu-arrow { display:block; }
  .open .menu-arrow { transform:rotate(180deg); }
  .menu { position:absolute; left:0; top:calc(100% + 4px); z-index:10; min-width:100%;
          max-width:calc(85vw / var(--zoom, 1)); max-height:400px; overflow-y:auto;
          border:1px solid var(--edge); border-radius:6px; background:var(--raised);
          box-shadow:0 6px 20px rgba(0,0,0,.45); }
  .menu div { padding:12px; color:var(--text); cursor:pointer; white-space:nowrap; overflow:hidden;
              text-overflow:ellipsis; user-select:none; -webkit-user-select:none; }
  .menu div + div { border-top:1px solid var(--line); }
  .menu div.current { background:var(--select); color:#fff; }
  .menu div.active::after { content:" \25B6\FE0E"; color:var(--green); }        /* something is running there */
  .menu div.current.active::after { color:#fff; }
  .menu-title { flex:none; color:var(--header); }
  .menu-box.empty .menu-label { visibility:hidden; }      /* nothing known yet: keep the space */
  #ws-menu { margin-bottom:10px; font-size:calc(20px * var(--font)); font-weight:600; }      /* the page's heading */
  #ws-menu .menu-title { font-weight:400; }
  #ws-menu .menu { font-size:calc(16px * var(--font)); font-weight:400; }
  .small .menu-title { display:none; }
  #readonly { display:none; margin-bottom:10px; padding:8px 12px; border-radius:6px; text-align:center;
              background:var(--seek-bg); color:var(--on-text); border:1px solid var(--seek); font-size:calc(14px * var(--font)); }
  .readonly #readonly { display:block; }
  .readonly .btn { opacity:.3; }
  #clock { text-align:center; font-size:calc(20px * var(--font)); color:var(--text); font-variant-numeric:tabular-nums; min-width:110px; }
  #total { text-align:right; overflow:hidden; white-space:nowrap; text-overflow:ellipsis; font-variant-numeric:tabular-nums; }
  /* connection lost: the last known state stays visible, but grey and frozen, under a message */
  #list-box { position:relative; min-height:0; display:flex; flex-direction:column; }
  .lost #list, .lost #notes-panel, .lost #wave-panel { filter:grayscale(1); opacity:.3; }
  .lost .icon { animation-play-state:paused !important; }
  #lost { display:none; position:absolute; inset:0; z-index:5; align-items:center; justify-content:center; }
  .lost #lost { display:flex; }
  #lost > div { max-width:90%; overflow-wrap:anywhere; padding:18px 26px; border-radius:10px; text-align:center; background:#a3211a;
                border:2px solid #ff6b61; color:#fff; box-shadow:0 8px 30px rgba(0,0,0,.7); }
  .loading #lost > div { background:var(--raised); border-color:var(--edge); color:var(--text); }
  #lost-text { font-size:calc(24px * var(--font)); font-weight:700; }
  #lost-sub { margin-top:6px; font-size:calc(15px * var(--font)); line-height:21px; font-variant-numeric:tabular-nums; }
  #toast { position:fixed; left:50%; top:132px; transform:translateX(-50%); z-index:20; width:max-content; max-width:88%; padding:12px 20px;
           border-radius:8px; background:#e8862a; color:#1b1b1b; font-size:calc(18px * var(--font)); font-weight:700;
           text-align:center; box-shadow:0 6px 20px rgba(0,0,0,.6); pointer-events:none; }
  .loading #lost-sub { display:none; }
  /* QLab passcode, when the workspace needs one: whoever enters it first unlocks it for every page */
  /* number pad; tapping the field instead brings up the device's keyboard */
  /* It has the whole page below the workspace menu, as nothing else can be used meanwhile */
  .needs-pass #lost { position:fixed; inset:60px 0 0; padding:0 8px 8px; overflow:auto; }
  .needs-pass #lost > div { margin:auto; }
  /* QLab passcode needed, or the workspace still loading: only the pad and the workspace menu can be
     used (another workspace may be ready). A cover over the rest dims it and takes the taps. Not a
     filter on the buttons: Safari did not always repaint them when it was taken off again */
  #app.needs-pass::before, #app.loading::before { content:""; position:fixed; inset:0; z-index:4;
                                                background:var(--bg); opacity:.75; }
  #ws-menu { z-index:6; }                                   /* above the cover, like #lost */
  .needs-pass :is(#list, #notes-panel, #wave-panel), .loading :is(#list, #notes-panel, #wave-panel) {
    filter:none; opacity:1; }                               /* the cover dims them already */
  .needs-pass #lost > div { width:100%; max-width:440px; padding:16px; }      /* full width on a phone */
  #qlab-pass { width:100%; max-width:340px; margin:14px auto 0; }
  #qlab-pass input { display:block; width:100%; height:44px; padding:0 12px; border-radius:8px; border:none; font:inherit;
                     font-size:max(16px, calc(20px * var(--font))); text-align:center; letter-spacing:4px;
                     user-select:text; -webkit-user-select:text; }
  #qlab-pass input:placeholder-shown { letter-spacing:0; }
  .pad { display:grid; grid-template-columns:repeat(3, 1fr); gap:8px; margin:10px auto 0;
         max-width:clamp(204px, calc((var(--page-h, 900px) - 356px) * .74), 340px); }      /* square keys, smaller on a short screen */
  .pad button { aspect-ratio:1; min-width:0; padding:0; border-radius:8px; border:1px solid rgba(255,255,255,.5); background:rgba(255,255,255,.14);
                color:#fff; font:inherit; font-size:calc(22px * var(--font)); font-weight:600; cursor:pointer;
                user-select:none; -webkit-user-select:none; touch-action:manipulation; }
  .pad [data-key="del"] { grid-column:1; }
  .pad button:active { background:rgba(255,255,255,.35); }
  /* which workspace the code is for: with several open, each can have its own */
  #qlab-pass-ws { margin-top:12px; padding:8px 12px; border-radius:8px; background:rgba(255,255,255,.14);
                  font-size:calc(20px * var(--font)); font-weight:700; overflow-wrap:anywhere; }
  #qlab-pass-ws:empty { display:none; }
  #qlab-pass-msg { margin-top:8px; min-height:20px; font-size:calc(14px * var(--font)); font-weight:600; }

  /* cue list, styled after QLab's main list */
  /* Each row is its own grid (as in v6 - selecting by tap works on the iPad).
     Times and numbers get what their widest text needs in the font in use, measured by fitCols() (--tw: the
     durations, --tww: pre- and post-waits, --nw: the cue numbers); the name column gives way, never the times.
     The "ch" values are only for the moment before that. */
  .list { border:1px solid var(--line); border-radius:6px; overflow:hidden; background:var(--row-b);
          position:relative; --dur:calc(var(--tw, 8ch) + var(--pad)); --w:0px; --type:26px; --auto:38px;
          --pad:20px; --npad:14px; --num:calc(var(--nw, 4ch) + var(--npad)); }
  /* .wide: room for the columns with the pre-wait and post-wait */
  .list.wide { --w:calc(var(--tww, 8ch) + var(--pad)); }
  .col-probe { position:absolute; left:0; top:0; visibility:hidden; white-space:pre; }
  .col-probe > div { width:max-content; }
  .col-probe > .ref { width:100px; height:1px; }
  .col-probe .t { font-size:calc(13px * var(--font)); font-variant-numeric:tabular-nums; }
  .col-probe .n { font-size:calc(14px * var(--font)); font-variant-numeric:tabular-nums; }
  .w-col { display:none !important; }
  .list.wide .w-col { display:flex !important; }
  .list.wide .cols { grid-template-columns:14px 26px var(--type) var(--num) minmax(0,1fr) var(--w) var(--dur) var(--w) var(--auto); }
  /* too little room for the names (squeezeCols): first without the continue mode, then also without the type,
     then less space around numbers and times */
  :is(.sq1, .sq2, .sq3, .sq4) .list { --auto:0px; }
  :is(.sq2, .sq3, .sq4) .list { --type:0px; }
  :is(.sq3, .sq4) .list { --pad:12px; --npad:8px; }
  :is(.sq1, .sq2, .sq3, .sq4) .c-auto, :is(.sq2, .sq3, .sq4) .c-type { visibility:hidden; overflow:hidden; padding:0; }
  #app.sq4 { padding-left:calc(6px + env(safe-area-inset-left, 0px)); padding-right:calc(6px + env(safe-area-inset-right, 0px)); }
  #list { min-height:0; overflow-y:auto; }
  .cols { display:grid; align-items:center;
          grid-template-columns:14px 26px var(--type) var(--num) minmax(0,1fr) var(--dur) var(--auto); }
  .head { position:sticky; top:0; z-index:2; height:28px; background:var(--head); border-bottom:1px solid var(--line); color:var(--header);
          font-size:calc(14px * var(--font)); }   /* same font size as the rows, so the ch-based columns line up */
  .head > div { font-size:calc(13px * var(--font)); padding:0 6px; border-left:1px solid var(--line); height:100%; display:flex; align-items:center; }
  .head > div:nth-child(-n+3) { border-left:none; }
  .head > :is(.c-num, .c-name, .c-dur) { overflow:hidden; white-space:nowrap; }      /* the heading never runs into the next column */
  .head .c-num { justify-content:safe center; }          /* too narrow: cut at the end, not at both sides */
  /* a tap switches the column between elapsed and remaining time, with the arrows QLab uses for it */
  .head .c-dur { justify-content:safe center; gap:5px; cursor:pointer; white-space:nowrap; user-select:none;
                 -webkit-user-select:none; touch-action:manipulation; }
  .head .c-dur svg { flex:none; width:11px; height:11px; stroke-width:5; color:var(--text); }
  .head .c-dur.left svg { transform:scaleX(-1); }
  .row { scroll-margin:58px 0 30px; height:30px; font-size:calc(14px * var(--font)); position:relative; cursor:pointer; user-select:none;
         -webkit-user-select:none; touch-action:manipulation; }
  .row { background:var(--row-b); }
  .row.odd { background:var(--row-a); }
  .row.tinted { background-image:linear-gradient(var(--tint), var(--tint)); }      /* cue colour, over the row's own */
  .row.selected { background:var(--select) !important; color:#fff; }
  .row.disarmed { color:var(--dim); }
  .row > div { overflow:hidden; white-space:nowrap; }
  .c-mark { height:100%; position:relative; }
  .row.playhead .c-mark::before { content:""; position:absolute; left:5px; top:4px; bottom:4px;      /* right of the swatch */
           border-left:9px solid var(--mark); border-top:11px solid transparent; border-bottom:11px solid transparent; }
  .c-status, .c-type { display:flex; align-items:center; justify-content:center; }
  .c-num { text-align:center; text-overflow:ellipsis; font-variant-numeric:tabular-nums; padding:0 4px; }
  .c-name, .head > .c-name { padding:0 calc(8px + 4px * var(--i, 0)) 0 36px;
           text-overflow:ellipsis; }   /* left: room for the fold arrow, right: for the group frames */
  .c-dur { position:relative; height:24px; margin-right:6px; display:flex; align-items:center;
           justify-content:center; font-size:calc(13px * var(--font)); font-variant-numeric:tabular-nums;
           border:1px solid transparent; border-radius:3px; }
  .c-dur .bar { position:absolute; left:0; top:0; bottom:0; width:0; background:var(--bar); }
  .c-dur span { position:relative; white-space:pre; }
  .row.running .c-dur:not(.w-col) { border-color:var(--green); }
  .row.paused  .c-dur:not(.w-col) { border-color:var(--yellow); }
  .c-dur.wait { border-color:var(--wait) !important; }
  .row.waiting .c-dur:not(.wait) { border-color:transparent !important; }       /* its own time is not running */
  .c-dur.wait .bar { background:var(--wait-bar); }
  .c-dur.loaded { border-color:var(--yellow); }            /* not started, but loaded at a time */
  .c-dur.loaded .bar { background:var(--load-bar); }
  .c-auto { position:relative; height:100%; display:flex; align-items:center; justify-content:center; }
  .head .c-auto { padding:0; }
  .c-auto svg { position:relative; }
  .c-auto .bar { position:absolute; left:0; top:3px; bottom:3px; width:0; background:var(--wait-bar); border-radius:3px; }
  /* Groups: plain nested blocks around the rows, nothing is indented. The frame is drawn on top of
     the name column only and takes no space; each level (--i) is a little smaller than the one
     around it. The offsets repeat the widths in .cols, so the font size must be that of the rows. */
  #rows { font-size:calc(14px * var(--font)); }
  .group { position:relative; --i:0; }
  .group .group { --i:1; }
  .group .group .group { --i:2; }
  .group .group .group .group { --i:3; }
  .group::after { content:""; position:absolute; top:1px; bottom:calc(1px + 3px * var(--i));
                  left:calc(41px + var(--type) + var(--num) + 4px * var(--i));
                  right:calc(var(--dur) + 2 * var(--w) + var(--auto) + 3px + 4px * var(--i));
                  border:1px solid var(--frame); border-radius:5px; pointer-events:none; }
  /* fold arrow: sits left of the name, the area to tap is much wider */
  .c-fold { position:absolute; top:0; bottom:0; left:calc(18px + var(--type) + var(--num)); width:66px; padding-left:36px;
            display:flex; align-items:center; }
  .c-fold svg { transform:rotate(90deg); }
  .c-fold.folded svg { transform:none; }
  .list.narrow .c-name { padding-left:24px; }
  .list.narrow .c-fold { padding-left:26px; width:52px; }
  .list.no-groups .c-name { padding-left:8px; }          /* no group in the list: no room needed for fold arrows */
  /* folded group that hides the playhead / the selected cue: the same marks, dashed */
  .row.playhead-inside .c-mark::before { content:""; position:absolute; left:5px; top:4px; width:10px; height:22px;
           background:var(--mark); -webkit-mask:var(--hollow) center / 100% 100% no-repeat; mask:var(--hollow) center / 100% 100% no-repeat;
           --hollow:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 10 22'%3E%3Cpath d='M1 1.5L9 11L1 20.5Z' fill='none' stroke='%23000' stroke-width='2' stroke-linejoin='round' stroke-dasharray='3.2 2.2'/%3E%3C/svg%3E"); }
  .row.selected-inside::after { content:""; position:absolute; inset:1px 1px 1px 18px; border:2px dashed var(--select); border-radius:4px;
           pointer-events:none; }
  .swatch { position:absolute; left:0; top:0; bottom:0; width:4px; }
  svg.icon { width:18px; height:18px; stroke:currentColor; fill:none; stroke-width:1.6;
             stroke-linecap:round; stroke-linejoin:round; }
  .st-run   { color:var(--green); }
  .st-pause { color:var(--yellow); }
  .st-broken{ color:var(--red); }
  .st-panic { color:var(--red); }
  .st-wait  { color:var(--wait); }
  .st-panic svg { animation:spin 1s linear infinite; }
  .row.panicking .c-dur:not(.w-col) { border-color:var(--red); }
  #panic.active { animation:panic .6s ease-in-out infinite alternate; }
  @keyframes spin { to { transform:rotate(360deg); } }
  @keyframes panic { from { background:var(--pulse-a); } to { background:var(--pulse-b); } }
  .empty { padding:14px; text-align:center; color:var(--dim); font-size:calc(14px * var(--font)); }

  /* notes of the selected cue */
  .notes { margin-top:12px; border:1px solid var(--line); border-radius:6px; background:var(--panel); overflow:hidden;
           min-height:0; display:flex; flex-direction:column; }
  .notes .title, .wave .title { flex:none; height:26px; padding:0 10px; display:flex; align-items:center; font-size:calc(12px * var(--font));
                  color:var(--header); border-bottom:1px solid var(--line); background:var(--raised);
                  text-transform:uppercase; letter-spacing:.6px; }
  /* The panel is as high as the longest notes in the cue list need (fitNotes), so it stays the same for every cue */
  .notes { position:relative; }
  #notes { min-height:60px; overflow-y:auto; }
  .notes-probe { position:absolute; left:0; right:0; top:0; visibility:hidden; }
  #notes, .notes-probe div { padding:8px 10px; font-size:calc(14px * var(--font));
           line-height:22px; white-space:pre-wrap; overflow-wrap:anywhere; }

  /* waveform of the selected cue */
  .wave { margin-top:12px; border:1px solid var(--line); border-radius:6px; background:var(--panel); overflow:hidden; }
  .wave .title { justify-content:space-between; gap:12px; }
  .wave .title > span:last-child { flex:none; }          /* the name gives way, never the time */
  #wave-name { min-width:0; overflow:hidden; white-space:pre; text-overflow:ellipsis; text-transform:none;
               letter-spacing:0; font-size:calc(13px * var(--font)); color:var(--text); }
  #wave-time { white-space:pre; font-variant-numeric:tabular-nums; text-transform:none; letter-spacing:0;
               font-size:calc(13px * var(--font)); color:var(--text); }
  #wave-box { position:relative; height:130px; }
  #wave-canvas { position:absolute; inset:0; width:100%; height:100%; }
  .hidden { display:none !important; }

  /* bottom bar: show/hide panels, page size */
  /* question before Seek is switched on: lies over the waveform, nothing moves and nothing is blocked */
  .ask { position:absolute; left:0; right:0; bottom:calc(100% + 12px); z-index:6; padding:14px 16px;
         border:2px solid var(--seek); border-radius:8px; background:var(--raised); color:var(--text);
         font-size:calc(15px * var(--font)); line-height:21px; box-shadow:0 6px 20px rgba(0,0,0,.45); }
  .ask .buttons-row { display:flex; justify-content:flex-end; gap:10px; margin-top:12px; }
  #seek-yes, #lock-yes { background:var(--seek-bg); color:var(--on-text); border-color:var(--seek); }
  /* lock: this device only shows. Plain grey colours, no filter (see the cover above) */
  #t-lock svg.icon { width:22px; height:22px; margin:-2px 0; }
  .btn-lock { display:none; }
  .btn { position:relative; }
  .ctl-locked .btn-lock { display:block; position:absolute; top:8px; left:8px; width:18px; height:18px; stroke-width:2; }
  .ctl-locked .btn { background:var(--panel) !important; border-color:var(--line) !important;
                     color:var(--header) !important; animation:none !important; cursor:default; }
  .ctl-locked #t-seek { opacity:.35; pointer-events:none; }
  .ctl-locked #list-menu .menu-arrow { visibility:hidden; }
  /* /monitor: no controls at all */
  .monitor .buttons, .monitor #t-seek, .monitor #t-lock, .monitor .ask, .monitor #qlab-pass,
  .monitor #qlab-pass-msg, .monitor #list-menu .menu-arrow { display:none !important; }
  #t-follow { display:none; }
  .monitor #t-follow, .ctl-locked #t-follow { display:flex; }
  #qlab-pass-hint { display:none; margin-top:10px; font-size:calc(15px * var(--font)); }
  .monitor #qlab-pass-hint { display:block; }
  .toolbar { position:relative; margin-top:12px; display:flex; align-items:center; gap:8px; flex-wrap:wrap; }
  /* theme and page size wrap to the next line only together, and stay on the right */
  .view-group { display:flex; flex-wrap:wrap; justify-content:flex-end; align-items:center; gap:8px; margin-left:auto; }
  .size-group { display:flex; align-items:center; gap:8px; }
  .view-group.wrapped { margin-left:0; justify-content:flex-start; }      /* on a line of its own: left */      /* if even a whole line is too short */
  .tbtn { height:40px; min-width:52px; padding:0 14px; border-radius:8px; border:1px solid var(--line);
          background:var(--raised); color:var(--header); font-size:calc(15px * var(--font)); display:flex; align-items:center;
          justify-content:center; cursor:pointer; user-select:none; -webkit-user-select:none;
          touch-action:manipulation; }
  .tbtn.on { background:var(--on); color:var(--on-text); border-color:var(--on-edge); }
  .tbtn:active { filter:brightness(var(--press)); }
  .tbtn.at-limit { opacity:.35; pointer-events:none; }     /* A+ when the screen has no room for a larger page */
  #t-theme svg.icon { width:26px; height:26px; stroke-width:1.4; margin:-4px 0; }
  #t-scale { min-width:52px; text-align:center; color:var(--header); font-size:calc(14px * var(--font));
             font-variant-numeric:tabular-nums; }
  .tbtn.seek.on { background:var(--seek-bg); color:var(--on-text); border-color:var(--seek); }
  .wave.seek-on { border-color:var(--seek); box-shadow:0 0 0 1px var(--seek); }
  .wave.seek-on #wave-canvas { cursor:crosshair; }
  #seek-badge { display:none; color:var(--seek); font-weight:600; }
  .wave.seek-on #seek-badge { display:inline; }
  /* login, only with --web-control-passcode: covers the whole page. Near the top, so the iPad's keyboard does not hide it */
  #login { position:fixed; inset:0; z-index:50; display:flex; justify-content:center; align-items:flex-start;
           padding:16vh 20px 20px; background:var(--bg); }
  #login form { width:100%; max-width:340px; display:flex; flex-direction:column; gap:14px; }
  #login label { font-size:20px; font-weight:600; text-align:center; }
  #login input { height:48px; padding:0 14px; border-radius:8px; border:1px solid var(--edge); background:var(--panel);
                 color:var(--text); font:inherit; font-size:18px; user-select:text; -webkit-user-select:text; }
  #login button { height:48px; border-radius:8px; border:2px solid var(--green); background:var(--go); color:#fff;
                  font:inherit; font-size:18px; font-weight:600; cursor:pointer; }
  #login-what { margin-top:-8px; font-size:16px; text-align:center; color:var(--header); }
  #login-msg { min-height:22px; font-size:15px; line-height:22px; text-align:center; color:var(--red); }
  #wave-msg { position:absolute; inset:0; display:flex; align-items:center; justify-content:center;
              padding:0 16px; text-align:center; overflow-wrap:anywhere;
              color:var(--header); font-size:calc(18px * var(--font)); pointer-events:none; }
</style></head>
<body><div id="app">
  <div id="ws-menu" class="menu-box"><div class="menu-label"><span class="menu-title">Workspace:</span><span class="menu-name"></span><svg class="icon menu-arrow" viewBox="0 0 24 24"><path d="M5 9l7 7 7-7"/></svg></div><div class="menu hidden"></div></div>
  <div class="buttons">
    <div class="btn" id="go">GO</div>
    <div class="btn" id="stop">STOP</div>
    <div class="btn" id="panic">PANIC</div>
    <div class="btn" id="prev">&#9664;</div>
    <div class="btn" id="next">&#9654;</div>
  </div>
  <div id="toast" class="hidden"></div>
  <div class="info"><div id="list-menu" class="menu-box"><div class="menu-label"><span class="menu-title">Cue List:</span><span class="menu-name"></span><svg class="icon menu-arrow" viewBox="0 0 24 24"><path d="M5 9l7 7 7-7"/></svg></div><div class="menu hidden"></div></div><div id="clock"></div><div id="total"></div></div>
  <div id="readonly">View only: QLab's passcode for this remote only allows viewing. Start it with another one (--qlab-passcode).</div>
  <div id="middle">
  <div id="list-box">
  <div class="list" id="list">
    <div class="cols head"><div></div><div></div><div class="c-type"></div>
      <div class="c-num" id="h-num"><span data-short="No.">Number</span></div><div class="c-name">Name</div><div class="c-dur w-col" id="h-pre"><span data-short="Pre">Pre-wait</span><svg class="icon" viewBox="0 0 24 24"><path d="M7 3l10 9-10 9"/></svg></div><div class="c-dur" id="h-dur"><span data-short="Dur.">Duration</span><svg class="icon" viewBox="0 0 24 24"><path d="M7 3l10 9-10 9"/></svg></div><div class="c-dur w-col" id="h-post"><span data-short="Post">Post-wait</span><svg class="icon" viewBox="0 0 24 24"><path d="M7 3l10 9-10 9"/></svg></div><div class="c-auto" title="Continue mode"><svg class="icon" viewBox="0 0 24 24"><circle cx="12" cy="6.5" r="4.5"/><path d="M12 6.5V22M6 16l6 6 6-6"/></svg></div></div>
    <div id="rows"></div>
  </div>
  <div id="lost"><div><div id="lost-text"></div><div id="lost-sub"></div>
    <div id="qlab-pass-box" class="hidden"><div id="qlab-pass-ws"></div><div id="qlab-pass-hint">Enter it on a page with controls.</div><form id="qlab-pass">
      <input id="qlab-pass-code" type="password" inputmode="numeric" maxlength="4" autocomplete="off" autocapitalize="off" autocorrect="off" spellcheck="false" placeholder="QLab passcode">
      <div class="pad"><button type="button">1</button><button type="button">2</button><button type="button">3</button><button type="button">4</button><button type="button">5</button><button type="button">6</button><button type="button">7</button><button type="button">8</button><button type="button">9</button><button type="button" data-key="del" title="Delete last digit" aria-label="Delete last digit">&#9003;</button><button type="button">0</button></div></form><div id="qlab-pass-msg" role="alert"></div></div>
  </div></div>
  </div>
  <div class="notes" id="notes-panel"><div class="title">Notes</div><div id="notes"></div></div>
  </div>
  <div class="wave" id="wave-panel">
    <div class="title"><span id="wave-name">Waveform</span><span><span id="seek-badge">SEEK&nbsp;&nbsp;</span><span id="wave-time"></span></span></div>
    <div id="wave-box"><canvas id="wave-canvas"></canvas><div id="wave-msg"></div></div>
  </div>
  <div class="toolbar">
    <div id="lock-ask" class="ask hidden"><div id="lock-text"></div>
      <div class="buttons-row"><div class="tbtn" id="lock-no">Cancel</div><div class="tbtn" id="lock-yes"></div></div></div>
    <div id="seek-ask" class="ask hidden"><b>Enable Seek?</b><br>Tapping the waveform will then immediately jump the
      selected cue to that position, even while it is playing.
      <div class="buttons-row"><div class="tbtn" id="seek-no">Cancel</div><div class="tbtn" id="seek-yes">Enable Seek</div></div></div>
    <div class="tbtn" id="t-notes">Notes</div>
    <div class="tbtn" id="t-wave">Waveform</div>
    <div class="tbtn seek" id="t-seek">Seek</div>
    <div class="tbtn" id="t-lock"></div>
    <div class="tbtn on" id="t-follow" title="Show the cue selected in QLab">Follow QLab</div>
    <div class="view-group">
    <div class="tbtn" id="t-theme"></div>
    <div class="size-group">
    <div class="tbtn" id="t-smaller">A&minus;</div>
    <div id="t-scale">100%</div>
    <div class="tbtn" id="t-bigger">A+</div>
    </div>
    </div>
  </div>
</div>
<div id="login" class="hidden"><form id="login-form">
  <label for="login-code">Web Remote for QLab</label>
  <div id="login-what">Enter the control passcode</div>
  <input id="login-code" type="password" autocomplete="current-password" autocapitalize="off" autocorrect="off" spellcheck="false" placeholder="Passcode">
  <button type="submit">Log in</button>
  <div id="login-msg" role="alert"></div>
</form></div>
<script>
const SVG = {
  run:   '<svg class="icon" viewBox="0 0 24 24" style="fill:currentColor;stroke:none"><path d="M6 4l14 8-14 8z"/></svg>',
  pause: '<svg class="icon" viewBox="0 0 24 24" style="fill:currentColor;stroke:none"><rect x="6" y="5" width="4" height="14"/><rect x="14" y="5" width="4" height="14"/></svg>',
  wait:  '<svg class="icon" viewBox="0 0 24 24"><path d="M5 3h14M5 21h14M7 3v3.5l5 5.5 5-5.5V3M7 21v-3.5l5-5.5 5 5.5V21"/></svg>',
  panic: '<svg class="icon" viewBox="0 0 24 24" style="stroke-width:2.6"><circle cx="12" cy="12" r="8.5" opacity=".3"/><path d="M12 3.5a8.5 8.5 0 0 1 8.5 8.5"/></svg>',
  fold:  '<svg class="icon" viewBox="0 0 24 24" style="stroke-width:2.4"><path d="M9 5l7 7-7 7"/></svg>',
  broken:'<svg class="icon" viewBox="0 0 24 24" style="stroke-width:1.8"><path d="M5 5l14 14M19 5L5 19"/></svg>',
};
// QLab's continueMode (0 = none). Own icons: an arrow, and an arrow starting from a bar (= the cue's end)
const AUTO = {
  1: {title:"Auto-continue", svg:'<svg class="icon" viewBox="0 0 24 24"><path d="M12 2v20M6 16l6 6 6-6"/></svg>'},
  2: {title:"Auto-follow",   svg:'<svg class="icon" viewBox="0 0 24 24"><path d="M5 3h14M12 3v19M6 16l6 6 6-6"/></svg>'},
};
// One icon per cue type. These are our own drawings, on purpose not copies of QLab's icons.
// Keys: QLab's type name in lower case, letters only ("MIDI File" -> "midifile").
const TYPES = {
  group:   '<path d="M3 6.5h6l2 2.5h10v10H3z"/>',                                            // folder
  audio:   '<path d="M4 9h4l5-4v14l-5-4H4z"/><path d="M16.5 8.5a5 5 0 0 1 0 7"/><path d="M19 6a8.5 8.5 0 0 1 0 12"/>',
  mic:     '<rect x="9" y="2.5" width="6" height="11" rx="3"/><path d="M5.5 11a6.5 6.5 0 0 0 13 0M12 17.5v4"/>',
  video:   '<rect x="3" y="4" width="18" height="16" rx="1"/><path d="M7 4v16M17 4v16M3 8h4M3 12h4M3 16h4M17 8h4M17 12h4M17 16h4"/>',
  camera:  '<circle cx="12" cy="9.5" r="7"/><circle cx="12" cy="9.5" r="2.6"/><path d="M12 16.5v4M7 21h10"/>',   // webcam
  text:    '<path d="M5 7V4h14v3M12 4v16M9 20h6"/>',
  light:   '<path d="M8.5 3h7l2.5 8H6zM12 15v5.5M7.5 14.5L5 19.5M16.5 14.5l2.5 5"/>',        // spotlight
  fade:    '<path d="M3 5c10 0 8 14 18 14"/>',                                        // level going down
  network: '<circle cx="12" cy="5" r="2.5"/><circle cx="5" cy="19" r="2.5"/><circle cx="19" cy="19" r="2.5"/><path d="M12 7.5V12M5 16.5V12h14v4.5"/>',
  midi:    '<rect x="3" y="5" width="18" height="14" rx="1"/><path d="M9 13v6M15 13v6"/><path d="M9 5v8M15 5v8" stroke-width="3.6" stroke-linecap="butt"/>',   // piano keys
  midifile:'<path d="M5 2.5h9l5 5v14H5zM14 2.5v5h5"/><circle cx="10.2" cy="16.5" r="1.8"/><path d="M12 16.5V10.5l3 1.2"/>',
  timecode:'<circle cx="12" cy="12" r="9"/><path d="M12 6.5V12l3.8 2.3"/>',                 // clock
  start:   '<path d="M7 4.5l12 7.5-12 7.5z"/>',
  stop:    '<rect x="5" y="5" width="14" height="14" rx="1"/>',
  pause:   '<rect x="5.5" y="4.5" width="4.5" height="15" rx="1"/><rect x="14" y="4.5" width="4.5" height="15" rx="1"/>',
  load:    '<path d="M12 3v11M7.5 10l4.5 4.5 4.5-4.5M4 15.5V20h16v-4.5"/>',                  // into a tray
  reset:   '<path d="M4.5 4v5.5H10M4.8 9.3A8 8 0 1 1 4 13.5"/>',
  devamp:  '<path d="M13.5 18.2a7 7 0 1 1 0-12.4M10 12h11.5M17.5 8l4 4-4 4"/>',              // out of the loop
  goto:    '<path d="M3 18C3 6 16 5 19.5 14M20.5 7.5l-1 6.7-6.2-2.4"/>',                     // jump
  target:  '<circle cx="12" cy="12" r="6.5"/><path d="M12 2v6M12 16v6M2 12h6M16 12h6"/>',    // crosshair
  arm:     '<rect x="2" y="6.5" width="20" height="11" rx="5.5"/><circle cx="16.5" cy="12" r="2.6" fill="currentColor"/>',   // switch on
  disarm:  '<rect x="2" y="6.5" width="20" height="11" rx="5.5"/><circle cx="7.5" cy="12" r="2.6"/>',                        // switch off
  wait:    '<path d="M5 3h14M5 21h14M7 3v3.5l5 5.5 5-5.5V3M7 21v-3.5l5-5.5 5 5.5V21"/>', // hourglass, as in the status column
  memo:    '<path d="M4 3.5h16v11l-6 6H4zM20 14.5h-6v6M8 8h8M8 12h5"/>',                     // sticky note
  script:  '<path d="M7.5 7L2.5 12l5 5M16.5 7l5 5-5 5M13.8 5l-3.6 14"/>',
};
function typeIcon(type) {
  const body = TYPES[String(type).toLowerCase().replace(/[^a-z]/g, "")] || '<circle cx="12" cy="12" r="6"/>';
  return '<svg class="icon" viewBox="0 0 24 24">' + body + '</svg>';
}
// QLab's cue colours. Keys: QLab's name in lower case, letters only ("hot pink" -> "hotpink").
const COLORS = {
  avocado:"#568202", bastardamber:"#ffc8b4", berry:"#6e1a4d", bisque:"#ffe5c4", blue:"#415ad9",
  canary:"#ffd34a", celadon:"#abe1af", cerulean:"#007ba7", chartreuse:"#dfff00", chestnut:"#5a2407",
  chocolate:"#563325", conch:"#ffaf86", coral:"#ff7e4f", crimson:"#a40122", cyan:"#1ae5e5", ecru:"#c2b180",
  edgecombgray:"#dbd4c5", forest:"#11531c", fuchsia:"#ff40ff", fulvous:"#e48500", glaucous:"#5e7fb2",
  gray:"#8f8a99", green:"#00cc22", hotpink:"#ff0080", indigo:"#5a5499", lavender:"#d78ee4", lilac:"#c39ec3",
  lucasblue:"#002e58", magenta:"#c70080", maize:"#f7e85c", marigold:"#ffa108", mauve:"#dfb0ff",
  midnight:"#1a1e80", mustard:"#a48500", ochre:"#cc7722", olive:"#808000", orange:"#ff9500",
  peach:"#ff8253", periwinkle:"#796aff", plum:"#3b003f", puce:"#cc8899", purple:"#9500b3", red:"#fc363b",
  royalpurple:"#381553", rufous:"#a81c07", sage:"#bcb88a", scarlet:"#fd2635", seafoamgreen:"#c3e2be",
  skyblue:"#87c2e8", taupe:"#b28a6c", verdigris:"#44b3ae", vermilion:"#e34334", viridian:"#41816c",
  wenge:"#645451", yellow:"#f7e519"
};
function cueColor(name) {              // null = no colour; a name that is not known here gets a grey mark
  const key = String(name || "none").toLowerCase().replace(/[^a-z]/g, "");
  return key === "none" ? null : COLORS[key] || "#8f8a99";
}

function two(v) { return String(v).padStart(2, "0"); }
// QLab style: mm:ss.cc, from one hour on h:mm:ss.cc
function fmt(s) {
  if (typeof s !== "number" || isNaN(s)) return "";
  const c = Math.round(Math.abs(s) * 100);       // whole hundredths, so nothing is rounded up to 60 seconds
  const h = Math.floor(c / 360000), m = Math.floor(c / 6000) % 60;
  return (s < 0 ? "-" : "") + (h ? h + ":" : "") + two(m) + ":" + two(Math.floor(c / 100) % 60) + "." + two(c % 100);
}
function fmtTotal(s) {
  return Math.floor(s / 3600) + ":" + two(Math.floor((s % 3600) / 60)) + ":" + two(Math.floor(s % 60));
}
// ---------------------------------------------------------------- sending
let toastTimer = null;
function toast(text) {
  const t = document.getElementById("toast");
  t.textContent = text; t.classList.remove("hidden");
  clearTimeout(toastTimer); toastTimer = setTimeout(() => t.classList.add("hidden"), 3000);
}
// /monitor only shows: no controls, and its login is not enough for them on the server either
const MONITOR = document.documentElement.classList.contains("monitor");
// Lock: this device only shows until it is unlocked. Kept over a reload, but not over a restart
// of the script: it is stored with the ID of this run of the server (data-run).
const RUN = document.documentElement.dataset.run;
let ctlLocked = !MONITOR && localStorage.getItem("qlabRemoteLocked") === RUN;
let serverNow = null, serverNowAt = 0;         // the server's clock, from the last poll
const waiting = new Set();
// These depend on each other: GO and STOP act on the cue that is selected when they arrive. Two requests
// can overtake each other on the way, so each of these waits until those pressed before it are answered.
// The time of the press still counts, so waiting never makes one late. PANIC and Seek never wait.
const MOVES = ["Selection", "Previous", "Next", "Cue list"], IN_ORDER = [...MOVES, "GO", "STOP"];
let onTheWay = [];                    // {label, done} of these, in the order they were pressed
let panics = 0;                       // PANICs pressed here
function selecting() { return onTheWay.some(j => j.label === "Selection"); }
async function inOrder(label, send) {
  const before = [...onTheWay], job = {label}, panicsBefore = panics;
  onTheWay.push(job);
  job.done = (async () => {
    await Promise.all(before.map(j => j.done));
    if (panics !== panicsBefore) { toast(label + " not sent: PANIC was pressed"); return false; }
    // cues tapped (or arrow keys pressed) faster than they are sent: only the last one matters
    const next = onTheWay[onTheWay.indexOf(job) + 1];
    if (label === "Selection" && before.length && next && next.label === "Selection") return null;
    const move = before.filter(j => MOVES.includes(j.label)).pop();
    if (["GO", "STOP", "Previous", "Next"].includes(label) && move && !await move.done) {
      toast(label + " not sent: QLab did not confirm the cue before it"); return false;
    }
    return send();
  })();
  try { return await job.done; } finally { onTheWay = onTheWay.filter(j => j !== job); }
}
// Send one action. It carries the time of the press and the server drops it when it arrives late,
// so nothing pressed during a connection problem is carried out afterwards.
// true = sent, false = not sent or not confirmed, null = a newer selection took its place
async function post(path, label) {
  if (MONITOR) return false;
  if (ctlLocked) { toast(label + " not sent: controls are locked"); return false; }
  const at = serverNow === null ? null : serverNow + (performance.now() - serverNowAt) / 1000;
  // PANIC is always tried, everything else only with a working connection
  if (at === null || (lost !== null && label !== "PANIC")) { toast(label + " not sent: no connection"); return false; }
  if (loginShown()) return false;
  if (readOnly) { toast(label + " not sent: view only"); return false; }
  if (label === "GO" && waiting.has(label)) return false;      // the first GO is still on its way
  if (label === "PANIC") panics++;
  const url = api(path) + "&at=" + at.toFixed(3);      // now: the workspace may be another one after waiting
  const send = () => sendNow(url, label);
  waiting.add(label);
  try { return await (IN_ORDER.includes(label) ? inOrder(label, send) : send()); }
  finally { waiting.delete(label); }
}
async function sendNow(url, label) {
  const abort = new AbortController(), timer = setTimeout(() => abort.abort(), 1500);
  try {
    const res = await fetch(url, {method: "POST", signal: abort.signal});
    if (res.ok) return true;
    toast(label + " not sent: " + await res.text());
  } catch (e) {
    toast(label + " not confirmed: check QLab before pressing again");
  } finally { clearTimeout(timer); }
  return false;
}
function tickClock() {
  const d = new Date();
  document.getElementById("clock").textContent = [d.getHours(), d.getMinutes(), d.getSeconds()].map(two).join(":");
}
setInterval(tickClock, 250); tickClock();

// ---------------------------------------------------------------- login (only with --web-control-passcode)
// Shown when the server answers 401, also in the middle of a show if the server was restarted.
function loginShown() { return !document.getElementById("login").classList.contains("hidden"); }
function showLogin(on) {
  if (on === loginShown()) return;
  const code = document.getElementById("login-code");
  document.getElementById("login").classList.toggle("hidden", !on);
  document.getElementById("login-msg").textContent = code.value = "";
  if (on) code.focus(); else code.blur();
}
// "" = logged in: the next poll gets an answer and closes the login
async function login(code) {
  try {
    const res = await fetch(MONITOR ? "/login?monitor=1" : "/login", {method: "POST", body: code});
    return res.ok ? "" : await res.text();
  } catch (e) { return "No connection to the Mac"; }
}
// ?passcode=... in the page's address logs in without asking. It stays there, so a bookmark or Home
// Screen icon keeps it. Tried once each time the login is needed: an old link must not use up the tries.
const linkCode = new URLSearchParams(location.search).get("passcode");
if (MONITOR) {
  document.querySelector("#login label").textContent = "Web Remote for QLab: Monitor";
  document.getElementById("login-what").textContent = "Enter the monitor passcode";
}
let linkLogin = linkCode ? "ready" : "used";      // "ready", "busy" or "used"
async function loginByLink() {
  linkLogin = "busy";
  const problem = await login(linkCode);
  linkLogin = "used";
  if (problem) { showLogin(true); document.getElementById("login-msg").textContent = problem; }
}
document.getElementById("login-form").addEventListener("submit", async ev => {
  ev.preventDefault();
  const code = document.getElementById("login-code"), msg = document.getElementById("login-msg");
  msg.textContent = "";
  msg.textContent = await login(code.value);
  if (msg.textContent) code.select();
});

// ---------------------------------------------------------------- QLab passcode
// Shown while QLab refuses the workspace. Every page sees the same state, so when anyone enters
// the right passcode, the form goes away on all of them with their next poll.
function showQlabPass(on) {
  const box = document.getElementById("qlab-pass-box");
  if (on === !box.classList.contains("hidden")) return;
  box.classList.toggle("hidden", !on);
  document.getElementById("app").classList.toggle("needs-pass", on);
  document.getElementById("qlab-pass-code").value = document.getElementById("qlab-pass-msg").textContent = "";
}
// QLab passcodes are always four digits: the fourth one sends it, no OK needed.
// The pad types into the field without focusing it, so no on-screen keyboard comes up.
const PASS_DIGITS = 4;
function padKey(key) {
  const code = document.getElementById("qlab-pass-code");
  if (key === "del") code.value = code.value.slice(0, -1);
  else if (key === "ok") document.getElementById("qlab-pass").requestSubmit();
  else if (code.value.length < PASS_DIGITS) code.value += key;
  document.getElementById("qlab-pass-msg").textContent = "";
  if (key !== "del" && key !== "ok" && code.value.length === PASS_DIGITS) document.getElementById("qlab-pass").requestSubmit();
}
document.getElementById("qlab-pass-code").addEventListener("input", ev => {      // typed into the field
  const code = ev.target;
  code.value = code.value.replace(/[^0-9]/g, "").slice(0, PASS_DIGITS);
  document.getElementById("qlab-pass-msg").textContent = "";
  if (code.value.length === PASS_DIGITS) document.getElementById("qlab-pass").requestSubmit();
});
let passSending = false;
for (const b of document.querySelectorAll(".pad button")) {
  b.addEventListener("pointerdown", ev => ev.preventDefault());      // keeps the focus (and keyboard) where it is
  if (b.type === "button") b.addEventListener("click", () => padKey(b.dataset.key || b.textContent));
}
document.getElementById("qlab-pass").addEventListener("submit", async ev => {
  ev.preventDefault();
  const code = document.getElementById("qlab-pass-code"), msg = document.getElementById("qlab-pass-msg");
  if (passSending || !code.value) return;
  passSending = true;
  msg.textContent = "";
  try {
    const res = await fetch(api("/qlab-passcode"), {method: "POST", body: code.value});
    if (res.ok) { code.value = ""; code.blur(); return; }       // the next poll shows the workspace
    msg.textContent = await res.text();
    code.value = "";                                          // start over; the focus stays where it was
  } catch (e) { msg.textContent = "No connection to the Mac"; }
  finally { passSending = false; }
});

// ---------------------------------------------------------------- connection lost
let lost = null;                      // null = connected, else when the connection was lost
function setLost(text, loading) {
  const app = document.getElementById("app");
  app.classList.toggle("lost", !!text);
  app.classList.toggle("loading", !!text && !!loading);
  if (!text) { lost = null; return; }
  if (lost === null) for (const l of liveRows) showRowTime(l, l.elapsed);     // last time QLab reported
  if (lost === null || loading) lost = Date.now();
  document.getElementById("lost-text").textContent = text;
  showLostTime();
}
function showLostTime() {
  if (lost === null) return;
  const s = Math.floor((Date.now() - lost) / 1000);
  const known = lastState && lastState.rows.length;
  document.getElementById("lost-sub").textContent = "for " + Math.floor(s / 60) + ":" + two(s % 60) +
    (known ? " - showing the last known state. Cues may still be running." : "");
}
setInterval(showLostTime, 250);

function el(tag, cls) { const e = document.createElement(tag); if (cls) e.className = cls; return e; }

// ---------------------------------------------------------------- workspace
// The workspace this page controls. It is sent with every request, so other browsers can use
// another one. Remembered for the next visit; "" = let the server pick the first one.
let ws = localStorage.getItem("qlabRemoteWorkspace") || "";
let wsFixed = false;                  // true once shown: from then on only the user changes it
function api(path) {
  return path + (path.includes("?") ? "&" : "?") + "ws=" + encodeURIComponent(ws) + (MONITOR ? "&monitor=1" : "");
}
function setWorkspace(id) {
  ws = id; wsFixed = true; previewId = null;
  localStorage.setItem("qlabRemoteWorkspace", id);
}

// A dropdown: update() shows the entries [{id, name, active}], pick(id) is called for a choice.
const menus = [];
function makeMenu(id, pick) {
  const box = document.getElementById(id), menu = box.querySelector(".menu"), label = box.querySelector(".menu-label");
  let shown = null;
  const self = {
    box, isOpen: () => !menu.classList.contains("hidden"),
    show(on) { menu.classList.toggle("hidden", !on); box.classList.toggle("open", on); },
    update(list, current, text, choice) {
      const key = JSON.stringify([list, current, text, choice]);
      if (key === shown) return;
      shown = key;
      const name = label.querySelector(".menu-name");
      name.textContent = name.title = text;
      box.classList.toggle("choice", choice);
      box.classList.toggle("empty", !text);
      if (!choice) self.show(false);
      menu.replaceChildren(...list.map(x => {
        const e = el("div", (x.id === current ? "current" : "") + (x.active ? " active" : ""));
        e.textContent = e.title = x.name || "Untitled"; e.dataset.id = x.id;
        return e;
      }));
    },
  };
  label.addEventListener("click", () => { if (box.classList.contains("choice")) self.show(!self.isOpen()); });
  menu.addEventListener("click", ev => {
    const id = ev.target.dataset.id;
    if (!id) return;
    self.show(false); pick(id);
  });
  document.addEventListener("pointerdown", ev => { if (!box.contains(ev.target)) self.show(false); });
  menus.push(self);
  return self;
}
const wsMenu = makeMenu("ws-menu", id => {
  if (id === ws) return;
  setWorkspace(id);
  // nothing of the old workspace stays on screen, and Seek starts switched off again
  pendingAt = 0; press = null; focusId = null; rowsKey = null; seekOn = false; applySeek(); askSeek(false);
  document.getElementById("list").scrollTop = 0;
  const list = lastState.workspaces;
  render({connected: false, loading: true, error: "Loading workspace ...", rows: [], workspaces: list, workspaceId: id,
          workspace: (list.find(w => w.id === id) || {}).name});
});
// The cue list is switched in QLab itself, because GO always acts on QLab's current list.
const listMenu = makeMenu("list-menu", id => { if (id !== listId) post("/list/" + encodeURIComponent(id), "Cue list"); });
let listId = null, readOnly = false;
function renderMenus(st) {
  const list = st.workspaces || [], choice = list.length > 1 || (st.closed && list.length > 0);
  wsMenu.update(list, st.workspaceId, st.workspace || (choice ? "Choose workspace" : ""), choice);      // only changes this page
  const lists = st.lists || [];
  if (st.listId !== listId) { listId = st.listId; pendingAt = 0; focusId = null; document.getElementById("list").scrollTop = 0; }
  listMenu.update(lists, listId, lists.length ? (lists.find(l => l.id === listId) || {}).name || "Untitled" : "", lists.length > 1 && !ctlLocked && !MONITOR);
  readOnly = !!st.readOnly;
  document.getElementById("app").classList.toggle("readonly", readOnly);
}

let pendingSel = null, pendingAt = 0;
// shown as selected before QLab says so: while the selection is on its way and shortly after
function pending() { return pendingAt > 0 && (selecting() || Date.now() - pendingAt < 600); }
// Monitor, and controls locked: a tapped cue shows its notes and waveform on this page only; QLab's
// selection and playhead stay as they are. "Follow QLab" (lit while it does, the default) shows QLab's
// selection again. Unlocking always ends it: with controls, blue is what QLab has selected.
let previewId = null;
let qlabSel = [], rowOrder = [];      // QLab's selection and the cue order, from the last poll
let liveRows = [], stateAt = 0;       // running/paused rows, updated every frame
let lastState = null;
let rowsKey = null;                   // what the rows on screen were built from; null = build again
let wide = false;                     // own columns for the pre-wait and post-wait (fitCols)
let narrow = false;                   // little width: smaller buttons and labels
let press = null;                     // finger on a row that may become a tap
let focusId = null;                   // cue the list was last scrolled to
// Scroll the list (not the page) so that this cue, or the folded group hiding it, is visible.
function scrollToCue(id) {
  const list = document.getElementById("list");
  const row = document.querySelector('#rows .row[data-id="' + CSS.escape(hiddenIn.get(id) || id) + '"]');
  if (!row) return;
  let y = 0;
  for (let e = row; e && e !== list; e = e.offsetParent) y += e.offsetTop;
  const top = y - 58, bottom = y + 60 - list.clientHeight;      // header / one more row stay in view
  if (list.scrollTop > top) list.scrollTop = top;
  else if (list.scrollTop < bottom) list.scrollTop = bottom;
}
const folded = new Set();             // folded groups by cue ID; every page load starts unfolded
let hiddenIn = new Map();             // cue inside a folded group -> the visible group row
function toggleFold(id) {
  if (!folded.delete(id)) folded.add(id);
  redraw();
}
// at = when this state arrived (running times are counted from there)
// The PANIC button pulses while cues fade out, whoever pressed it, and briefly after every PANIC
// sent from here (so there is feedback even if nothing was running).
let panicking = false, panicSentAt = -1e9;
function showPanic() {
  document.getElementById("panic").classList.toggle("active", panicking || performance.now() - panicSentAt < 700);
}
// fresh = false: the last state drawn again after a tap. It says nothing about the connection now.
function redraw() { if (lastState) render(lastState, stateAt, false); }
function render(st, at = performance.now(), fresh = true) {
  lastState = st;
  stateAt = at;
  if (fresh) {
    setLost(st.connected ? null : st.error || "No connection to QLab", st.loading);
    showQlabPass(!st.connected && !!st.needsPasscode);
  }
  document.getElementById("qlab-pass-ws").textContent = st.workspace ? "Workspace: " + st.workspace : "";
  renderMenus(st);
  panicking = st.connected && lost === null && st.rows.some(c => c.panicking);
  showPanic();
  // a click is shown at once; QLab's own selection takes over after a short moment
  qlabSel = st.selectedIds || [];
  const groups = new Set(st.rows.map(c => c.parent));      // rows that have children
  const noGroups = !st.rows.some(c => groups.has(c.id)), list = document.getElementById("list");
  if (noGroups !== list.classList.contains("no-groups")) { list.classList.toggle("no-groups", noGroups); fitCols(); }
  hiddenIn = new Map();
  for (const c of st.rows) {                               // parents always come first
    if (hiddenIn.has(c.parent)) hiddenIn.set(c.id, hiddenIn.get(c.parent));
    else if (folded.has(c.parent)) hiddenIn.set(c.id, c.parent);
  }
  // what a folded group hides is shown on its own row
  const inside = new Map();
  for (const c of st.rows) {
    const g = hiddenIn.get(c.id);
    if (!g) continue;
    const i = inside.get(g) || {};
    inside.set(g, {panicking: i.panicking || c.panicking, waiting: i.waiting || !!c.wait, running: i.running || c.running, paused: i.paused || c.paused, broken: i.broken || c.broken});
  }
  rowOrder = st.rows.map(c => c.id).filter(id => !hiddenIn.has(id));
  if (previewId && !st.rows.some(c => c.id === previewId)) previewId = null;      // other cue list now
  const preview = previewId ? st.rows.find(c => c.id === previewId) : null;
  const sel = new Set(preview ? [previewId] : pending() ? [pendingSel] : qlabSel);
  document.getElementById("t-follow").classList.toggle("on", !preview);
  // Rows are only built again when something other than the elapsed times changed, and never
  // under a finger: the browser would lose the tap.
  const key = JSON.stringify([st.rows.map(c => ({...c, elapsed: 0, wait: c.wait && {...c.wait, elapsed: 0}, post: c.post && {...c.post, elapsed: 0}})), [...sel], st.playheadId, st.connected, [...folded]]);
  const held = press && Date.now() - press.at < 3000;
  if (key !== rowsKey && !held) { rowsKey = key; buildRows(st, sel, groups, inside); }
  const now = new Map(st.rows.map(c => [c.id, c]));
  for (const l of liveRows) {
    const c = now.get(l.id), part = c && l.of ? c[l.of] : c, e = part && part.elapsed;
    if (typeof e === "number") { l.elapsed = e; showRowTime(l, l.moving && lost === null ? e + (performance.now() - at) / 1000 : e); }
  }
  // a preview's notes come with the next poll: until then the notes shown stay
  const notes = document.getElementById("notes");
  const text = !preview ? st.notes || "" : st.previewId === previewId ? st.previewNotes || "" : notes.textContent;
  if (notes.textContent !== text) { notes.textContent = text; notes.scrollTop = 0; }
  if (st.connected && st.notesKey !== notesKey) loadNotes();
  const focus = [...sel][0];
  if (!held && focus !== focusId) { focusId = focus; if (focus) scrollToCue(focus); }
  rowById = new Map(st.rows.map(c => [c.id, c]));
  if (preview) updateWave(previewInfo(preview));
  else if (pending() && rowById.has(pendingSel)) updateWave(rowById.get(pendingSel));
  else updateWave(st.sel);
  wRecvAt = at;
  prefetchWaves();
}

// All notes of the cue list, only to find out how much room the longest ones need
let notesKey = null, allNotes = [], notesLoading = false;
async function loadNotes() {
  if (notesLoading) return;
  notesLoading = true;
  const asked = ws;
  try {
    const res = await fetch(api("/notes"), {cache: "no-store"});
    const d = res.ok ? await res.json() : null;
    if (d && asked === ws) { notesKey = d.key; allNotes = d.notes; fitNotes(); }
  } catch (e) {}                      // the next poll tries again
  notesLoading = false;
}
function fitNotes() {
  if (!view.notes) return;
  const probe = el("div", "notes-probe"), notes = document.getElementById("notes");
  for (const text of allNotes) { const d = el("div"); d.textContent = text; probe.append(d); }
  document.getElementById("notes-panel").append(probe);
  const height = Math.max(60, ...[...probe.children].map(d => d.offsetHeight)) + "px";
  probe.remove();
  if (notes.style.height !== height) { notes.style.height = height; focusId = null; }      // the list may be lower now
  // never less than that, unless the notes are very long: then they scroll
  const panel = document.getElementById("notes-panel"), title = panel.querySelector(".title");
  const fit = parseFloat(getComputedStyle(panel).marginTop) + title.offsetHeight + panel.offsetHeight - panel.clientHeight + parseFloat(height);
  document.getElementById("middle").style.setProperty("--notes-fit", fit + "px");
}

function buildRows(st, sel, groups, inside) {
  liveRows = [];
  const frag = document.createDocumentFragment();
  const kidsOf = new Map();           // group ID -> element its children go into
  let total = 0, shown = 0;
  for (const c of st.rows) {
    const dur = typeof c.duration === "number" ? c.duration : null;
    if (dur !== null) total += dur;
    if (hiddenIn.has(c.id)) continue;
    const isGroup = groups.has(c.id), hid = inside.get(c.id) || {};
    const r = el("div", "cols row");
    if (shown++ % 2 === 0) r.classList.add("odd");
    r.dataset.id = c.id;
    if (c.id === st.playheadId) r.classList.add("playhead");
    if (sel.has(c.id)) r.classList.add("selected");
    if (hiddenIn.get(st.playheadId) === c.id) r.classList.add("playhead-inside");
    if ([...sel].some(id => hiddenIn.get(id) === c.id)) r.classList.add("selected-inside");
    if (c.running) r.classList.add("running");
    if (c.paused) r.classList.add("paused");
    if (c.panicking) r.classList.add("panicking");
    if (c.wait) r.classList.add("waiting");
    if (!c.armed) r.classList.add("disarmed");

    const mark = el("div", "c-mark");
    const status = el("div", "c-status");
    if (c.panicking || hid.panicking) {
      status.innerHTML = SVG.panic; status.classList.add("st-panic");
      // keep turning evenly when the rows are built again
      status.firstChild.style.animationDelay = -(performance.now() % 1000) + "ms";
    }
    else if (c.wait) { status.innerHTML = SVG.wait; status.classList.add("st-wait"); }
    else if (c.running || hid.running){ status.innerHTML = SVG.run;    status.classList.add("st-run"); }
    else if (c.paused || hid.paused)  { status.innerHTML = SVG.pause;  status.classList.add("st-pause"); }
    else if (hid.waiting)             { status.innerHTML = SVG.wait;   status.classList.add("st-wait"); }
    else if (c.broken || hid.broken)  { status.innerHTML = SVG.broken; status.classList.add("st-broken"); }
    const type = el("div", "c-type"); type.innerHTML = typeIcon(c.type); type.title = c.type;
    const num = el("div", "c-num"); num.textContent = num.title = c.number;
    const name = el("div", "c-name"); name.textContent = name.title = c.name || "";
    const durEl = el("div", "c-dur"); const bar = el("div", "bar"); const txt = el("span");
    durEl.append(bar, txt);
    const elapsed = typeof c.elapsed === "number" ? c.elapsed : 0;
    if (c.wait && !wide) {
      durEl.classList.add("wait");
      const live = {id: c.id, of: "wait", txt, bar, elapsed: c.wait.elapsed, dur: c.wait.duration, moving: !c.paused};
      liveRows.push(live); showRowTime(live, live.elapsed);
    } else if ((c.running || c.paused) && !c.wait && dur && dur > 0) {
      const live = {id: c.id, txt, bar, elapsed, dur, moving: c.running && !c.paused};
      liveRows.push(live); showRowTime(live, elapsed);
    } else if (c.loaded && c.loaded.action > 0 && dur > 0) {
      durEl.classList.add("loaded"); showRowTime({txt, bar, dur}, c.loaded.action);
    } else if (c.loaded && !wide && c.preWait > 0 && c.loaded.pre < c.preWait) {
      durEl.classList.add("loaded"); showRowTime({txt, bar, dur: c.preWait}, c.loaded.pre);
    } else {
      txt.textContent = fmt(dur);
    }
    const auto = el("div", "c-auto"); const mode = AUTO[c.continueMode];
    if (mode) { auto.innerHTML = mode.svg; auto.title = mode.title; }
    if (c.post && c.continueMode === 1 && !wide) {     // fills up until the next cue is started
      const fill = el("div", "bar"); auto.prepend(fill);
      const live = {id: c.id, of: "post", bar: fill, elapsed: c.post.elapsed, dur: c.post.duration, moving: !c.paused};
      liveRows.push(live); showRowTime(live, live.elapsed);
    }
    if (wide) {
      r.append(mark, status, type, num, name, waitCell(c, "wait", c.preWait, c.wait && c.wait.kind === "pre"), durEl,
               waitCell(c, "post", c.postWait, c.post), auto);
    } else r.append(mark, status, type, num, name, durEl, auto);
    if (isGroup) {
      const fold = el("div", "c-fold" + (folded.has(c.id) ? " folded" : ""));
      fold.innerHTML = SVG.fold;
      r.append(fold);
    }
    const color = cueColor(c.color);
    if (color) {
      const sw = el("div", "swatch"); sw.style.background = color; r.append(sw);
      r.classList.add("tinted"); r.style.setProperty("--tint", color + "38");      // 22% opacity
    }
    const into = kidsOf.get(c.parent) || frag;
    if (isGroup) {
      const g = el("div", "group"), kids = el("div", "kids");
      g.append(r, kids); into.append(g); kidsOf.set(c.id, kids);
    } else {
      into.append(r);
    }
  }
  if (!st.rows.length) { const e = el("div", "empty"); e.textContent = st.connected ? "No cues" : ""; frag.append(e); }
  document.getElementById("rows").replaceChildren(frag);
  const list = document.getElementById("list");
  document.getElementById("middle").style.setProperty("--rows", Math.max(shown, 1));
  // what the time and number columns must fit: measured again when it changes
  const longest = Math.max(0, ...st.rows.map(c => c.duration || 0)), longestWait = Math.max(0, ...st.rows.map(c => Math.max(c.preWait || 0, c.postWait || 0)));
  const fits = {time: fmt(longest).replace(/\d/g, "0"), wait: fmt(longestWait).replace(/\d/g, "0"),
                numbers: [...new Set(st.rows.map(c => String(c.number || "")))]};
  const fitsKey = JSON.stringify(fits);
  if (fitsKey !== colsKey) { colsKey = fitsKey; colTexts = fits; fitCols(); }
  document.getElementById("total").textContent = "Total " + fmtTotal(total);
}

// Pre-wait or post-wait of one cue: its length, or bar and countdown while it runs (c[of] has the progress)
function waitCell(c, of, length, runs) {
  const cell = el("div", "c-dur w-col"), bar = el("div", "bar"), txt = el("span");
  cell.append(bar, txt);
  if (runs) {
    cell.classList.add("wait");
    const live = {id: c.id, of, txt, bar, elapsed: c[of].elapsed, dur: c[of].duration, moving: !c.paused, col: of === "wait" ? "pre" : "post"};
    liveRows.push(live); showRowTime(live, live.elapsed);
  } else if (length > 0) {
    const gone = c.loaded ? c.loaded[of === "wait" ? "pre" : "post"] : 0;
    if (gone > 0) { cell.classList.add("loaded"); showRowTime({txt, bar, dur: length, col: of === "wait" ? "pre" : "post"}, gone); }
    if (!(gone > 0 && gone < length)) txt.textContent = fmt(length);      // all gone: full bar and the length
  }
  return cell;
}

// live.col: column whose elapsed/remaining setting counts. Waits without a column of their own follow Duration.
function showRowTime(live, e) {
  e = Math.min(e, live.dur);
  if (live.txt) live.txt.textContent = fmt(view.remaining[live.col || "dur"] ? live.dur - e : e);
  live.bar.style.width = (e / live.dur * 100) + "%";
}
// same interpolation as the waveform playhead: last reported time + time since it arrived
function tickRows() {
  if (lost !== null) return;          // nobody knows how far the cues are: do not pretend
  const dt = (performance.now() - stateAt) / 1000;
  for (const l of liveRows) if (l.moving) showRowTime(l, l.elapsed + dt);
}

// ---------------------------------------------------------------- waveform
let wSel = null, wRecvAt = 0;          // last selected-cue info and when it arrived
let wKey = null, wData = null, wRetry = null;
const waveFailed = new Map();         // waveKey -> when there was none: asked again after WAVE_RETRY, the file may be fixed
const WAVE_RETRY = 30000;
const waveCache = new Map();          // waveKey -> waveform data (kept for the page's lifetime)
let rowById = new Map();
// cues with the same file and the same start/end share one waveform
function waveKey(c) { return c && c.hasMedia ? c.mediaKey : null; }
function updateWave(sel) {
  wSel = sel || null; wRecvAt = performance.now();
  const nameEl = document.getElementById("wave-name");
  nameEl.textContent = nameEl.title = sel ? ((sel.number ? sel.number + "  " : "") + (sel.name || "")) : "Waveform";
  const key = waveKey(sel) || (sel ? "no media" : "no cue");
  if (key === wKey) return;
  wKey = key; wData = null; clearTimeout(wRetry);
  if (!sel) setMsg("No cue selected");
  else if (!sel.hasMedia) setMsg("No media file");
  else if (waveCache.has(key)) { wData = waveCache.get(key); setMsg(""); }
  else { setMsg("Loading waveform ..."); loadWave(key, sel.id); }
}
// load the other cues' waveforms quietly in the background, one at a time
let prefetching = false;
async function prefetchWaves() {
  if (prefetching) return;
  prefetching = true;
  const asked = ws;
  try {
    for (const c of rowById.values()) {
      if (ws !== asked) break;         // another workspace now: these cues are not in it
      const key = waveKey(c);
      if (!key || waveCache.has(key) || performance.now() - waveFailed.get(key) < WAVE_RETRY) continue;
      const res = await fetch(api("/waveform/" + encodeURIComponent(c.id)), {cache: "no-store"});
      const d = res.ok ? await res.json() : {status: "error"};
      if (!res.ok && ws !== asked) break;
      if (d.status === "ok") {
        waveCache.set(key, d);
        if (key === wKey && !wData) { wData = d; setMsg(""); }      // the selected cue's file can be read now
      } else if (d.status === "error") waveFailed.set(key, performance.now());
      else if (d.status === "pending") { setTimeout(() => { prefetching = false; prefetchWaves(); }, 500); return; }
    }
  } catch (e) {}
  prefetching = false;
}
async function loadWave(key, id) {
  if (waveCache.has(key)) { wData = waveCache.get(key); setMsg(""); return; }   // came in for another cue
  try {
    const res = await fetch(api("/waveform/" + encodeURIComponent(id)), {cache: "no-store"});
    if (key !== wKey) return;
    const d = res.ok ? await res.json() : {status: "pending"};
    if (key !== wKey) return;
    if (d.status === "ok") { waveCache.set(key, d); wData = d; setMsg(""); }
    else if (d.status === "error") setMsg(d.message || "No waveform");
    else wRetry = setTimeout(() => loadWave(key, id), 400);
  } catch (e) {
    if (key === wKey) wRetry = setTimeout(() => loadWave(key, id), 1000);
  }
}
function setMsg(t) { document.getElementById("wave-msg").textContent = t; }

// position inside the cue in seconds, moving smoothly between two polls
function wavePos() {
  if (!wSel) return 0;
  let e = typeof wSel.elapsed === "number" ? wSel.elapsed : 0;
  if (wSel.running && !wSel.paused && !wSel.wait && lost === null) e += (performance.now() - wRecvAt) / 1000;
  const dur = typeof wSel.duration === "number" && wSel.duration > 0 ? wSel.duration : null;
  return dur ? Math.min(e, dur) : e;
}

function frame() {
  tickRows();
  if (view.wave) drawWave();
  requestAnimationFrame(frame);
}
let drawn = "", drawnData = null, drawnAt = 0;      // what the canvas shows, and since when
function setText(e, text) { if (e.textContent !== text) e.textContent = text; }
function drawWave() {
  const cv = document.getElementById("wave-canvas");
  const dpr = (window.devicePixelRatio || 1) * scale;
  const W = Math.round(cv.clientWidth * dpr), H = Math.round(cv.clientHeight * dpr);
  const tEl = document.getElementById("wave-time");
  const pos = wavePos(), dur = wSel && typeof wSel.duration === "number" ? wSel.duration : 0;
  setText(tEl, wSel ? fmt(pos) + "  -" + fmt(Math.max(dur - pos, 0)) : "");
  let frac = 0;
  if (wSel && wData) frac = Math.max(0, Math.min(1, pos * (wSel.rate || 1) / ((wData.end - wData.start) || 1)));
  else if (dur > 0) frac = Math.max(0, Math.min(1, pos / dur));
  const played = Math.ceil(frac * W), x0 = Math.round(frac * (W - 2 * dpr));      // columns played, playhead
  // Only drawn when something on it changes, which is a few times a second in a long cue. Once a second
  // anyway, in case the browser threw the picture away (iPad in the background).
  const key = [W, H, dpr, !!wSel, dur > 0, played, x0, waveColors.line, waveColors.rest, waveColors.played, waveColors.pos].join();
  if (key === drawn && wData === drawnData && performance.now() - drawnAt < 1000) return;
  drawn = key; drawnData = wData; drawnAt = performance.now();
  if (cv.width !== W || cv.height !== H) { cv.width = W; cv.height = H; }
  const g = cv.getContext("2d");
  g.clearRect(0, 0, W, H);
  if (!wSel) return;

  const mid = H / 2;
  if (wData) {                             // without a waveform there is a message here instead
    g.fillStyle = waveColors.line; g.fillRect(0, Math.round(mid), W, Math.max(1, Math.round(dpr)));   // centre line
    const P = wData.peaks, n = P.length;
    for (let x = 0; x < W; x++) {
      const i0 = Math.floor(x * n / W), i1 = Math.max(Math.floor((x + 1) * n / W), i0 + 1);
      let m = 0;
      for (let i = i0; i < i1 && i < n; i++) if (P[i] > m) m = P[i];
      const h = Math.max(1, (m / 255) * (mid - 4 * dpr));
      g.fillStyle = x < played ? waveColors.played : waveColors.rest;
      g.fillRect(x, mid - h, 1, h * 2);
    }
  }
  if (wData || dur > 0) {                  // playhead
    g.fillStyle = waveColors.pos; g.fillRect(x0, 0, Math.max(2, Math.round(2 * dpr)), H);
  }
}

// ---------------------------------------------------------------- seek (tap in the waveform)
// Never remembered: every page load starts with Seek off.
let seekOn = false;
function applySeek() {
  document.getElementById("t-seek").classList.toggle("on", seekOn);
  document.getElementById("wave-panel").classList.toggle("seek-on", seekOn);
}
// Not confirm(): that would freeze the whole page, times included, while the show goes on.
function askSeek(on) { document.getElementById("seek-ask").classList.toggle("hidden", !on); }
function seekAsked() { return !document.getElementById("seek-ask").classList.contains("hidden"); }
document.getElementById("t-seek").addEventListener("click", () => {
  if (ctlLocked || MONITOR) return;
  if (seekOn) { seekOn = false; applySeek(); } else askSeek(!seekAsked());
});
document.getElementById("seek-no").addEventListener("click", () => askSeek(false));
document.getElementById("t-seek").addEventListener("click", () => askLock(false));
document.getElementById("seek-yes").addEventListener("click", () => { askSeek(false); seekOn = true; applySeek(); });
// Lock and unlock both ask first, in the same way as Seek
const PADLOCK = '<svg class="icon" viewBox="0 0 24 24"><rect x="5" y="11" width="14" height="10" rx="2"/><path d="M8 11V7a4 4 0 0 1 8 0v4"/></svg>';
const PADLOCK_OPEN = '<svg class="icon" viewBox="0 0 24 24"><rect x="5" y="11" width="14" height="10" rx="2"/><path d="M8 11V7a4 4 0 0 1 7.7-1.5"/></svg>';
for (const b of document.querySelectorAll(".btn")) b.insertAdjacentHTML("afterbegin", PADLOCK.replace('class="icon"', 'class="icon btn-lock"'));
function lockAsked() { return !document.getElementById("lock-ask").classList.contains("hidden"); }
function askLock(on) {
  if (on) {
    askSeek(false);
    document.getElementById("lock-text").innerHTML = ctlLocked
      ? "<b>Unlock the controls?</b><br>GO, STOP, PANIC and the keyboard shortcuts work again. Tapping a cue selects it in QLab again and moves the playhead."
      : "<b>Lock the controls?</b><br>GO, STOP, PANIC, Seek and the keyboard shortcuts are off on this device. You can still tap cues to see their notes and waveform; nothing changes in QLab.";
    document.getElementById("lock-yes").textContent = ctlLocked ? "Unlock" : "Lock";
  }
  document.getElementById("lock-ask").classList.toggle("hidden", !on);
}
function applyLock() {
  document.getElementById("app").classList.toggle("ctl-locked", ctlLocked);
  const b = document.getElementById("t-lock");
  b.innerHTML = ctlLocked ? PADLOCK : PADLOCK_OPEN;
  b.classList.toggle("on", ctlLocked);
  b.title = ctlLocked ? "Controls locked. Click to unlock" : "Lock the controls on this device";
  if (ctlLocked) { seekOn = false; applySeek(); askSeek(false); for (const m of menus) m.show(false); }
  else if (previewId) previewCue(null);              // controls again: show what QLab has selected
  if (lastState) renderMenus(lastState);
}
document.getElementById("t-lock").addEventListener("click", () => askLock(!lockAsked()));
document.getElementById("lock-no").addEventListener("click", () => askLock(false));
document.getElementById("lock-yes").addEventListener("click", () => {
  askLock(false);
  ctlLocked = !ctlLocked;
  if (ctlLocked) localStorage.setItem("qlabRemoteLocked", RUN); else localStorage.removeItem("qlabRemoteLocked");
  applyLock();
});
applyLock();
document.getElementById("wave-canvas").addEventListener("pointerdown", ev => {
  if (!seekOn || ctlLocked || MONITOR || !wSel || !wData || lost !== null) return;
  ev.preventDefault();
  const r = ev.currentTarget.getBoundingClientRect();
  const frac = Math.max(0, Math.min(1, (ev.clientX - r.left) / r.width));
  const t = frac * (wData.end - wData.start) / (wSel.rate || 1);
  // show the jump at once; the next poll confirms it
  wSel = Object.assign({}, wSel, {elapsed: t, wait: null}); wRecvAt = performance.now();
  post("/seek/" + encodeURIComponent(wSel.id) + "?t=" + t.toFixed(3), "Seek");
});

// ---------------------------------------------------------------- view settings (kept in the browser)
// sun and moon, divided by a diagonal line
document.getElementById("t-theme").innerHTML = '<svg class="icon" viewBox="0 0 24 24"><path d="M21 3L3 21"/><circle cx="6.5" cy="6.5" r="2.2"/><path d="M6.5 1.5v1.3M6.5 10.2v1.3M1.5 6.5h1.3M10.2 6.5h1.3M3 3l.9.9M9.1 9.1l.9.9M3 10l.9-.9M9.1 3.9L10 3"/><path d="M22 17.9A4.5 4.5 0 1 1 17.1 13a3.5 3.5 0 0 0 4.9 4.9z"/></svg>';
let waveColors = {};                  // the canvas cannot use CSS variables itself
const view = Object.assign({notes: true, wave: true, scale: 1, theme: null, remaining: {pre: false, dur: false, post: false}},
                           JSON.parse(localStorage.getItem("qlabRemoteView") || "{}"));
const MAX_WIDTH = 1000;
// Narrowest page before the zoom that still leaves the cue names some room. Above 100%, a narrow screen
// shows the page only as large as that allows (view.scale stays as chosen, for a wider window later).
const MIN_WIDTH = 300;
let scale = 1;                        // the page size in use
function maxScale() { return Math.max(1, Math.floor(document.documentElement.clientWidth / MIN_WIDTH * 10) / 10); }
function fitScale() { return Math.min(view.scale, maxScale()); }
const systemLight = matchMedia("(prefers-color-scheme: light)");
// theme: "light"/"dark" once chosen here, null = same as the system (also when that changes)
function isLight() { return view.theme ? view.theme === "light" : systemLight.matches; }
systemLight.addEventListener("change", () => applyView());
// 1 where the zoom also scales text, else the factor that is missing. Measured, because it depends on
// the browser: text of a known size is compared with a box, without and with the zoom.
function fontFactor(app) {
  const box = el("div"), text = el("span");
  box.style.cssText = "position:absolute;visibility:hidden;left:0;top:0;width:300px;font-size:100px;white-space:nowrap";
  text.textContent = "00000"; box.append(text); app.append(box);
  const ratio = zoom => { app.style.zoom = zoom; return text.getBoundingClientRect().width / box.getBoundingClientRect().width; };
  const f = ratio(1) / ratio(scale);
  box.remove();
  return Math.abs(f - 1) < 0.03 ? 1 : f;
}
function applyView() {
  const app = document.getElementById("app");
  scale = fitScale();
  app.style.setProperty("--font", fontFactor(app));
  app.style.zoom = scale;
  app.style.setProperty("--zoom", scale);             // vw units ignore the zoom
  app.style.maxWidth = maxWidth() + "px";
  document.getElementById("notes-panel").classList.toggle("hidden", !view.notes);
  document.getElementById("middle").classList.toggle("no-notes", !view.notes);
  document.getElementById("wave-panel").classList.toggle("hidden", !view.wave);
  document.getElementById("t-notes").classList.toggle("on", view.notes);
  document.getElementById("t-wave").classList.toggle("on", view.wave);
  for (const col of ["pre", "dur", "post"]) {
    const h = document.getElementById("h-" + col);
    h.classList.toggle("left", view.remaining[col]);
    h.title = "Running cues: " + (view.remaining[col] ? "remaining" : "elapsed") + " time. Click to switch";
  }
  document.getElementById("t-scale").textContent = Math.round(scale * 100) + "%";
  document.getElementById("t-bigger").classList.toggle("at-limit", scale >= Math.min(1.5, maxScale()));
  document.documentElement.classList.toggle("light", isLight());
  document.getElementById("t-theme").title = "Switch to " + (isLight() ? "dark" : "light") + " mode";
  const css = getComputedStyle(document.documentElement);
  for (const k of ["line", "rest", "played", "pos"]) waveColors[k] = css.getPropertyValue("--wave-" + k).trim();
  localStorage.setItem("qlabRemoteView", JSON.stringify(view));
  applyWidth();
}
// Widest page, before the zoom. Below 100% it keeps filling MAX_WIDTH screen pixels; above, it grows with
// the zoom where the window has room, so a larger page size on a laptop keeps the wait columns.
function maxWidth() { return MAX_WIDTH / Math.min(scale, 1); }
function applyWidth() {
  if (fitScale() !== scale) return applyView();      // the window got narrower or wider: other page size, then back here
  const width = Math.min(document.documentElement.clientWidth / scale, maxWidth());
  if (narrow !== width < 560) rowsKey = null;
  narrow = width < 560;
  document.getElementById("list").classList.toggle("narrow", narrow);
  document.getElementById("app").classList.toggle("small", narrow);
  // not in vh: Safari and Chrome disagree on what the zoom does to it
  document.getElementById("app").style.height = (window.innerHeight / scale) + "px";
  document.getElementById("app").style.setProperty("--page-h", (window.innerHeight / scale) + "px");
  fitCols();
  fitNotes();
  focusId = null;                     // the list may be lower now: bring the selected cue into view again
  alignToolbar();
}
// Times and cue numbers: as wide as their widest text in the font in use. Measured against a box of
// known width, so the zoom and the iPad's own text scaling are included. Then the name, then the headings.
let colsKey = null, colTexts = {time: "00:00.00", wait: "00:00.00", numbers: ["0000"]};
// Room the names keep (page px): below NAME_MIN the squeeze steps start; the pre-wait and post-wait
// columns show while the names keep NAME_FOR_WAITS, full headings while they keep NAME_FOR_HEADS.
const NAME_MIN = 90, NAME_FOR_WAITS = 240, NAME_FOR_HEADS = 120;
let colPx = 1;                        // screen px per page px in the list (zoom, iPad text scaling)
function fitCols() {
  const list = document.getElementById("list"), probe = el("div", "col-probe"), ref = el("div", "ref");
  const span = (cls, text) => { const s = el("div", cls); s.textContent = text; probe.append(s); return s; };
  const time = span("t", colTexts.time), wait = span("t", colTexts.wait);
  const most = span("n", "00000000"), least = span("n", "000");        // numbers: at least 3 digits wide, at most 8
  const nums = colTexts.numbers.map(t => span("n", t));
  probe.append(ref); list.append(probe);
  const px = ref.getBoundingClientRect().width / 100;
  const w = e => e.getBoundingClientRect().width / px;
  const widths = px > 0 && {tw: w(time), tww: w(wait), nw: Math.min(w(most), Math.max(w(least), ...nums.map(w)))};
  probe.remove();
  if (!widths) return;                             // hidden: measured again when it shows
  colPx = px;
  for (const [prop, v] of Object.entries(widths)) list.style.setProperty("--" + prop, Math.ceil(v + 1) + "px");
  list.classList.remove("wide");
  squeezeCols();
  // pre-wait and post-wait in their own columns, when the names keep enough room
  const app = document.getElementById("app");
  if (!["sq1", "sq2", "sq3", "sq4"].some(c => app.classList.contains(c))) {
    list.classList.add("wide");
    if (nameWidth() < NAME_FOR_WAITS) list.classList.remove("wide");
  }
  const nowWide = list.classList.contains("wide");
  if (nowWide !== wide) { wide = nowWide; rowsKey = null; }     // the rows show the waits differently
  fitHeads();
}
function nameWidth() { return document.querySelector("#list .head .c-name").getBoundingClientRect().width / colPx; }
// Headings: the full one where its column can grow for it and the names keep NAME_FOR_HEADS,
// else the short one. In this order: duration, number, then pre-wait and post-wait together.
function fitHeads() {
  const list = document.getElementById("list");
  const spans = [...document.querySelectorAll("#list .head span[data-short]")];
  for (const s of spans) { if (!s.dataset.long) s.dataset.long = s.textContent; s.textContent = s.dataset.long; }
  // how much wider (page px) a heading cell must get to show all it holds
  const missing = cell => {
    if (!cell.offsetWidth) return 0;
    const css = getComputedStyle(cell), kids = [...cell.children];
    const used = (kids[kids.length - 1].getBoundingClientRect().right - kids[0].getBoundingClientRect().left) / colPx;
    const room = cell.getBoundingClientRect().width / colPx - parseFloat(css.paddingLeft) - parseFloat(css.paddingRight)
                 - parseFloat(css.borderLeftWidth) - parseFloat(css.borderRightWidth);
    return Math.max(0, used - room);
  };
  for (const [ids, prop] of [[["h-dur"], "--tw"], [["h-num"], "--nw"], [["h-pre", "h-post"], "--tww"]]) {
    const cells = ids.map(id => document.getElementById(id));
    const extra = Math.max(...cells.map(missing));
    if (!extra) continue;
    const was = list.style.getPropertyValue(prop);
    list.style.setProperty(prop, Math.ceil(parseFloat(was) + extra + 1) + "px");
    if (nameWidth() < NAME_FOR_HEADS || cells.some(c => missing(c) > 0.5)) {
      list.style.setProperty(prop, was);
      for (const c of cells) c.querySelector("span[data-short]").textContent = c.querySelector("span[data-short]").dataset.short;
    }
  }
}
// The name column gets what the others leave. When that is too little (large page size on a phone), leave out
// the continue mode, then also the type icon, then less padding, then narrower page margins.
function squeezeCols() {
  const app = document.getElementById("app");
  const steps = ["sq1", "sq2", "sq3", "sq4"];       // the last one: also less space at the sides of the page
  app.classList.remove(...steps);
  for (let i = 0; i < steps.length && nameWidth() < NAME_MIN; i++) {
    app.classList.remove(...steps); app.classList.add(steps[i]);
  }
}
// Theme and page size sit on the right of the bottom bar, or on the left when they had to wrap to a
// line of their own. CSS cannot tell whether something wrapped, so measure it.
function alignToolbar() {
  const group = document.querySelector(".view-group");
  group.classList.remove("wrapped");
  const top = el => el.getBoundingClientRect().top;
  group.classList.toggle("wrapped", top(group) > top(document.getElementById("t-notes")) + 2);
}
window.addEventListener("resize", applyWidth);
function onTap(id, fn) { document.getElementById(id).addEventListener("click", fn); }
onTap("t-notes", () => { view.notes = !view.notes; applyView(); });
onTap("t-wave", () => { view.wave = !view.wave; applyView(); });
onTap("t-theme", () => {
  const next = isLight() ? "dark" : "light";
  view.theme = next === (systemLight.matches ? "light" : "dark") ? null : next;
  applyView();
});
for (const col of ["pre", "dur", "post"]) onTap("h-" + col, () => {
  view.remaining[col] = !view.remaining[col]; applyView();
  rowsKey = null;                     // also the cues that are only loaded at a time, with the next poll
  if (lost !== null) for (const l of liveRows) showRowTime(l, l.elapsed);
});
onTap("t-smaller", () => { view.scale = Math.max(0.5, Math.round((scale - 0.1) * 10) / 10); applyView(); });
onTap("t-bigger", () => {
  if (scale >= Math.min(1.5, maxScale())) return;    // at the limit: keep the size chosen for a wider window
  view.scale = Math.min(1.5, maxScale(), Math.round((scale + 0.1) * 10) / 10); applyView();
});
applyView();
requestAnimationFrame(frame);

async function poll() {
  const asked = ws;
  const abort = new AbortController();               // without Wi-Fi a request can hang for a minute
  const timer = setTimeout(() => abort.abort(), 2500);
  let st = null, locked = false;
  try {
    const res = await fetch(api("/state" + (previewId ? "?preview=" + encodeURIComponent(previewId) : "")),
                            {cache: "no-store", signal: abort.signal});
    locked = res.status === 401;
    if (!locked) {
      st = await res.json();
      serverNow = st.now; serverNowAt = performance.now();
    }
  } catch (e) {}
  clearTimeout(timer);
  setTimeout(poll, locked ? 500 : 200);
  if (st) { showLogin(false); if (linkCode) linkLogin = "ready"; }
  if (locked && linkLogin !== "used") {
    setLost("Logging in ...", true);
    if (linkLogin === "ready") await loginByLink();
  } else if (!st) {
    showQlabPass(false);
    if (locked) showLogin(true);
    setLost("No connection to the Mac");
    panicking = false; showPanic();
  } else if (asked === ws) {          // else: the user switched in the meantime
    if (!wsFixed && st.closed && st.workspaces.length) ws = "";      // remembered one is not open: ask again
    else {
      if (!wsFixed && st.workspaceId && st.connected) setWorkspace(st.workspaceId);
      // count from when QLab was asked, not from when the answer got here
      render(st, performance.now() - (st.age || 0) * 1000);
    }
  }
}
poll();

// click / tap on a row selects that cue in QLab
// select a cue in QLab; shown at once, QLab's own selection takes over after a moment
function selectCue(id) {
  if (MONITOR || ctlLocked) { previewCue(id); return; }
  if (readOnly) { toast("Selection not sent: view only"); return; }
  pendingSel = id; pendingAt = Date.now(); rowsKey = null;
  for (const o of document.querySelectorAll("#rows .row")) {
    o.classList.toggle("selected", o.dataset.id === id);
    o.classList.remove("selected-inside");
  }
  post("/select/" + encodeURIComponent(id), "Selection").then(ok => {
    if (pendingSel !== id || !pendingAt || ok === null) return;
    if (ok) { pendingAt = Date.now(); return; }
    pendingAt = 0; rowsKey = null;                     // not selected: show at once what QLab has
    redraw();
  });
  if (rowById.has(id)) updateWave(rowById.get(id));   // waveform at once
}
// the monitor's own selection: nothing goes to QLab
function previewCue(id) {
  previewId = id || null; rowsKey = null;
  redraw();         // at once, the notes with the next poll
}
// off: the cue QLab has selected now stays on this page; on: follow QLab's selection again
onTap("t-follow", () => previewCue(previewId ? null : qlabSel[0]));
// what the waveform panel needs, from the cue's row: a cue that is not running may be loaded at a time
function previewInfo(c) {
  const elapsed = c.running || c.paused ? c.elapsed : (c.loaded && c.loaded.action) || 0;
  return {...c, elapsed, running: c.running && !c.wait};
}
// Selecting moves QLab's playhead, so a finger only counts when it taps: not when it scrolls, and
// not when it stops a list that is still moving. The mouse acts at once.
let scrolledAt = 0;
document.addEventListener("scroll", () => { scrolledAt = Date.now(); press = null; }, true);
function tapRow(id, fold) { if (fold) toggleFold(id); else selectCue(id); }
document.getElementById("rows").addEventListener("pointerdown", ev => {
  const t = ev.target.nodeType === 1 ? ev.target : ev.target.parentElement;
  const r = t && t.closest(".row");
  press = null;
  if (!r || !r.dataset.id || !ev.isPrimary) return;
  const id = r.dataset.id, fold = !!t.closest(".c-fold");
  if (ev.pointerType === "mouse") { ev.preventDefault(); if (ev.button === 0) tapRow(id, fold); return; }
  if (Date.now() - scrolledAt < 150) return;
  press = {id, fold, pointer: ev.pointerId, x: ev.clientX, y: ev.clientY, at: Date.now()};
});
document.addEventListener("pointerup", ev => {
  const p = press;
  if (!p || ev.pointerId !== p.pointer) return;
  press = null;
  if (Math.hypot(ev.clientX - p.x, ev.clientY - p.y) < 10) tapRow(p.id, p.fold);
});
document.addEventListener("pointercancel", () => { press = null; });

function fire(id) {
  const label = {go: "GO", stop: "STOP", panic: "PANIC", prev: "Previous", next: "Next"}[id];
  post("/cmd/" + id + "?list=" + encodeURIComponent(listId || ""), label).then(ok => {
    if (id === "panic" && ok) { panicSentAt = performance.now(); showPanic(); setTimeout(showPanic, 750); }
  });
}
for (const id of ["go", "stop", "panic", "prev", "next"]) {
  const b = document.getElementById(id);
  b.addEventListener("pointerdown", ev => {
    ev.preventDefault();
    b.classList.add("down");
    fire(id);
  });
  for (const t of ["pointerup", "pointerleave", "pointercancel"])
    b.addEventListener(t, () => b.classList.remove("down"));
}

// ---------------------------------------------------------------- keyboard
// Space = GO, Esc = PANIC, Up/Down = selection. Holding a key does not repeat GO/PANIC.
function flash(id) {
  const b = document.getElementById(id);
  b.classList.add("down"); setTimeout(() => b.classList.remove("down"), 120);
}
function moveSelection(step) {
  if (!rowOrder.length || lost !== null) return;
  const cur = pending() ? pendingSel : qlabSel[0];
  const group = hiddenIn.get(cur);    // selection inside a folded group: continue from the group's row
  if (group && step < 0) { selectCue(group); return; }
  let i = rowOrder.indexOf(group || cur);
  if (group && i === rowOrder.length - 1) return;
  i = i < 0 ? (step > 0 ? 0 : rowOrder.length - 1) : Math.max(0, Math.min(rowOrder.length - 1, i + step));
  selectCue(rowOrder[i]);
  const r = document.querySelector('#rows .row[data-id="' + CSS.escape(rowOrder[i]) + '"]');
  if (r) r.scrollIntoView({block: "nearest"});
}
document.addEventListener("keydown", ev => {
  if (ev.metaKey || ev.ctrlKey || ev.altKey) return;      // leave browser shortcuts alone
  if (loginShown()) return;            // typing the passcode: a space is not a GO
  if (ev.target.closest && ev.target.closest("input")) return;      // same for the QLab passcode
  const openMenu = menus.find(m => m.isOpen());
  if (MONITOR || ctlLocked) {          // only shows: keys close what is open, nothing else
    if (openMenu) { ev.preventDefault(); openMenu.show(false); }
    else if (lockAsked() && ev.key === "Escape") { ev.preventDefault(); askLock(false); }
    else if (previewId && ev.key === "Escape") { ev.preventDefault(); previewCue(null); }
    return;
  }
  if (!openMenu && document.getElementById("app").classList.contains("loading")) return;     // greyed out: no GO
  if (!openMenu && !document.getElementById("qlab-pass-box").classList.contains("hidden")) {     // Mac keyboard without clicking the field
    const key = /^[0-9]$/.test(ev.key) ? ev.key : {Backspace: "del", Enter: "ok"}[ev.key];
    if (key) { ev.preventDefault(); padKey(key); }
    return;                            // nothing else works while QLab wants its passcode
  }
  const open = menus.find(m => m.isOpen());
  if (open) {                          // keys only close the menu: Esc must not be a PANIC here
    ev.preventDefault(); open.show(false);
  } else if ((seekAsked() || lockAsked()) && ev.key === "Escape") {     // closes the question, no PANIC; GO keeps working
    ev.preventDefault(); if (!ev.repeat) { askSeek(false); askLock(false); }
  } else if (ev.code === "Space" || ev.key === " ") {
    ev.preventDefault();
    if (!ev.repeat) { flash("go"); fire("go"); }
  } else if (ev.key === "Escape") {
    ev.preventDefault();
    if (!ev.repeat) { flash("panic"); fire("panic"); }
  } else if (ev.key === "ArrowUp" || ev.key === "ArrowDown") {
    ev.preventDefault();
    moveSelection(ev.key === "ArrowUp" ? -1 : 1);
  }
});
</script>
</body></html>
"""


# A new ID each time the script starts: a locked page stays locked over a reload, not over a restart
RUN_ID = secrets.token_hex(8)
PAGE = PAGE.replace('<html lang="en">', f'<html lang="en" data-run="{RUN_ID}">', 1)
# /monitor: the same page without controls (see MONITOR in its script)
MONITOR_PAGE = PAGE.replace('<html lang="en"', '<html lang="en" class="monitor"', 1).replace(
    "<title>Web Remote for QLab</title>", "<title>Web Remote for QLab: Monitor</title>", 1)


# ---------------------------------------------------------------- HTTP

def seek(qlab, cid, t):
    """Jump cue <cid> to t seconds of its audio or video.

    loadActionAt instead of loadAt, because loadAt counts the pre-wait as part of the time.

    Found by testing QLab 5.4: loadAt is ignored on a running cue, and also when it arrives
    less than ~20 ms after a pause; an identical message sent twice in a row gets no second
    reply. So: pause -> wait until paused + 30 ms -> loadAt -> check (alternating queries)
    until the time arrived, retry once -> resume. Gap ~50 ms. A cue that was running is
    always resumed, even if QLab does not confirm a step."""
    def get(field):
        return (qlab.request(f"/cue_id/{cid}/{field}") or {}).get("data")

    if not (get("isRunning") is True and get("isPaused") is not True):
        qlab.send(f"/cue_id/{cid}/loadActionAt", t)         # stopped/paused: just load at that time
        return
    qlab.send(f"/cue_id/{cid}/pause")
    try:
        deadline = time.monotonic() + 0.5
        while get("isPaused") is not True and time.monotonic() < deadline:
            get("isRunning")                            # alternate so no query repeats
        time.sleep(0.03)
        for _ in range(2):
            qlab.send(f"/cue_id/{cid}/loadActionAt", t)
            deadline = time.monotonic() + 0.25
            while time.monotonic() < deadline:
                e = get("actionElapsed")
                if e is not None and abs(e - t) < 0.25:
                    return
                get("isPaused")                         # alternate so no query repeats
    finally:
        qlab.send(f"/cue_id/{cid}/resume")


class Tries:
    """Wrong passcodes per address: after LOGIN_TRIES of them, LOGIN_WAIT seconds without trying."""

    def __init__(self):
        self.lock = threading.Lock()
        self.wrong = {}      # address -> (wrong tries, time of the last one)

    def blocked(self, address):
        """None, or the message for an address that has to wait."""
        with self.lock:
            now = time.monotonic()
            self.wrong = {a: w for a, w in self.wrong.items() if now - w[1] < LOGIN_WAIT}
            tries, last = self.wrong.get(address, (0, now))
            return f"Too many tries. Wait {int(LOGIN_WAIT - (now - last)) + 1} s." if tries >= LOGIN_TRIES else None

    def result(self, address, right):
        with self.lock:
            if right:
                self.wrong.pop(address, None)
            else:
                self.wrong[address] = (self.wrong.get(address, (0, 0))[0] + 1, time.monotonic())


class WebLogin:
    """Optional passcodes for the web page: --web-control-passcode for the page with controls,
    --web-monitor-passcode for /monitor, which only shows. A browser that sent the right one gets a
    cookie with a random token, which is valid until the server stops. Without a monitor passcode
    anyone may monitor; the control login allows monitoring too."""

    def __init__(self, passcode, port, monitor_passcode=None):
        self.passcode = None if passcode is None else os.fsencode(passcode)
        self.monitor_passcode = None if monitor_passcode is None else os.fsencode(monitor_passcode)
        self.cookie = f"qlab_remote_{port}={secrets.token_urlsafe(32)}"     # cookies are shared by all ports
        self.monitor_cookie = f"qlab_monitor_{port}={secrets.token_urlsafe(32)}"
        self.tries = Tries()

    @staticmethod
    def _has(cookies, cookie):
        return any(hmac.compare_digest(c.strip().encode("utf-8", "replace"), cookie.encode())
                   for c in (cookies or "").split(";"))

    def allowed(self, cookies):
        """May control (and see) everything."""
        return self.passcode is None or self._has(cookies, self.cookie)

    def may_monitor(self, cookies):
        """May see, from /monitor: anyone without a monitor passcode, else after logging in with it or
        with the web passcode. Not just because the page with controls is open (no web passcode)."""
        if self.monitor_passcode is None or self._has(cookies, self.monitor_cookie):
            return True
        return self.passcode is not None and self._has(cookies, self.cookie)

    def attempt(self, address, passcode, monitor=False):
        """None if the passcode is right, else (HTTP status, message)."""
        waiting = self.tries.blocked(address)
        if waiting:
            return 429, waiting
        wanted = self.monitor_passcode if monitor else self.passcode
        right = wanted is None or hmac.compare_digest(passcode, wanted)
        self.tries.result(address, right)
        return None if right else (403, "Wrong passcode")


class WebServer(ThreadingHTTPServer):
    request_queue_size = 128                 # devices connecting at the same moment; with Python's 5 some are refused

    def handle_error(self, request, client_address):
        """A browser that went away mid-answer (reload, closed tab, iPad asleep, no Wi-Fi) is no error."""
        if isinstance(sys.exc_info()[1], OSError):
            return
        super().handle_error(request, client_address)


LOCAL_NAMES = (".local", ".lan", ".home", ".internal", ".home.arpa")      # never on the internet


def host_allowed(header, own):
    """Is this Host header an address, a name in a local network, or one in own? A website can point its
    own name at this machine (DNS rebinding) and would then count as this page for the browser."""
    if not header:
        return True                          # not a browser
    try:
        host = (urlsplit("//" + header).hostname or "").rstrip(".")
    except ValueError:
        return False
    if ":" in host or re.fullmatch(r"[0-9]+(\.[0-9]+){3}", host):
        return True
    return bool(host) and ("." not in host or host.endswith(LOCAL_NAMES) or host in own)


def takes_gzip(header):
    """Does this Accept-Encoding header allow gzip? "gzip;q=0" means no."""
    for part in (header or "").lower().split(","):
        name, _, quality = part.partition(";")
        if name.strip() == "gzip":
            return not re.fullmatch(r"\s*q\s*=\s*0(\.0*)?\s*", quality)
    return False


def make_handler(hub, waveforms, login, own_names=()):
    qlab_tries = Tries()                     # QLab passcodes entered in the page

    class Handler(BaseHTTPRequestHandler):
        timeout = BROWSER_TIMEOUT            # else a device that lost its Wi-Fi keeps a thread and a socket for good

        def log_message(self, fmt, *args):   # keep the console quiet
            pass

        def _send(self, code, body=b"", ctype="text/plain; charset=utf-8", cookie=None):
            self.send_response(code)
            if cookie:
                self.send_header("Set-Cookie", cookie + "; Path=/; Max-Age=2592000; HttpOnly; SameSite=Strict")
            self.send_header("Content-Type", ctype)
            if len(body) >= COMPRESS_FROM:   # the state of a long cue list, five times a second for every page
                self.send_header("Vary", "Accept-Encoding")
                if takes_gzip(self.headers.get("Accept-Encoding")):
                    body = gzip.compress(body, compresslevel=1, mtime=0)      # level 1: fast, and small enough
                    self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")         # no other website may show the page inside its own
            self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(body)

        def _foreign(self):
            """Answer and return True if another website is behind this request."""
            if not host_allowed(self.headers.get("Host"), own_names):
                self._send(403, b"Open this page with the IP address of the Mac, or with its name ending in .local")
            elif self.command == "POST" and self.headers.get("Sec-Fetch-Site", "same-origin") not in ("same-origin", "none"):
                self._send(403, b"not from this page")
            else:
                return False
            return True

        def _parse(self):
            """(path, last part of the path, query parameters)"""
            url = urlsplit(self.path)
            query = {k: v[-1] for k, v in parse_qs(url.query).items()}
            return url.path, url.path.rsplit("/", 1)[-1], query

        def _body(self):
            """The request's body (a passcode), or None if there is none or it is too long."""
            try:
                size = int(self.headers.get("Content-Length", ""))
            except ValueError:
                return None
            return self.rfile.read(size) if 0 <= size <= 1000 else None

        def _login(self, query):
            body, monitor = self._body(), query.get("monitor") == "1"
            if body is None:
                self._send(400, b"bad passcode")
                return
            problem = login.attempt(self.client_address[0], body, monitor)
            if problem:
                self._send(problem[0], problem[1].encode("utf-8"))
            else:
                self._send(204, cookie=login.monitor_cookie if monitor else login.cookie)

        def _qlab_passcode(self, query):
            body, address = self._body(), self.client_address[0]
            waiting = qlab_tries.blocked(address)
            if body is None or not body.strip():
                self._send(400, b"Enter the passcode")
            elif waiting:
                self._send(429, waiting.encode("utf-8"))
            else:
                problem = hub.unlock(query.get("ws"), body.decode("utf-8", "replace"))
                qlab_tries.result(address, problem != "Wrong QLab passcode")
                if problem:
                    self._send(403, problem.encode("utf-8"))
                else:
                    self._send(204)

        def do_GET(self):
            if self._foreign():
                return
            path, name, query = self._parse()
            cookies = self.headers.get("Cookie")
            if path in ("/", "/index.html"):            # the page itself holds nothing from QLab
                self._send(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")
            elif path == "/monitor":
                self._send(200, MONITOR_PAGE.encode("utf-8"), "text/html; charset=utf-8")
            # reading: the page with controls needs its login, /monitor (monitor=1) the monitor one
            elif not (login.may_monitor(cookies) if query.get("monitor") == "1" else login.allowed(cookies)):
                self._send(401, b"log in first")
            elif path == "/state":
                state = dict(hub.state(query.get("ws")), now=time.monotonic())
                preview, w = query.get("preview"), hub.get(query.get("ws"))
                if preview and w and CUE_ID_RE.fullmatch(preview):     # a cue the monitor looks at, not QLab's
                    state.update(previewId=preview, previewNotes=w.poller.notes_of(preview))
                self._send(200, json.dumps(state).encode("utf-8"), "application/json")
            elif path == "/notes":
                w = hub.get(query.get("ws"))
                body = json.dumps(w.poller.all_notes if w else {"key": "", "notes": []}).encode("utf-8")
                self._send(200, body, "application/json")
            elif path.startswith("/waveform/"):
                w = hub.get(query.get("ws"))
                media = w.poller.media_of(name) if w and CUE_ID_RE.fullmatch(name) else None
                if not media or not media["file"]:      # only files QLab named for a selected cue
                    self._send(404, b"no media")
                    return
                body = json.dumps(waveforms.get(media)).encode("utf-8")
                self._send(200, body, "application/json")
            else:
                self._send(404, b"not found")

        def do_POST(self):
            if self._foreign():
                return
            path, name, query = self._parse()
            if path == "/login":
                self._login(query)
                return
            if not login.allowed(self.headers.get("Cookie")):       # the monitor login never allows this
                self._send(401, b"log in first")
                return
            if path == "/qlab-passcode":
                self._qlab_passcode(query)
                return
            action = path[:-len(name)] if name else path
            if action not in ("/seek/", "/select/", "/cmd/", "/list/") or (action == "/cmd/" and name not in COMMANDS):
                self._send(404, b"not found")
                return
            if action != "/cmd/" and not CUE_ID_RE.fullmatch(name):
                self._send(400, b"bad cue id")
                return
            # "at": when the button was pressed, on this server's clock (from "now" in /state).
            # After a Wi-Fi gap old requests arrive all at once; they must not be carried out.
            try:
                deadline = float(query["at"]) + COMMAND_EXPIRES
            except (KeyError, ValueError):
                self._send(400, b"no time given, reload the page")
                return
            if not 0 < deadline - time.monotonic() < 2 * COMMAND_EXPIRES:
                self._send(503, b"it took too long to arrive")
                return
            w = hub.get(query.get("ws"))
            if w is None:
                self._send(409, b"workspace not open")
                return
            t = query.get("t", "")
            if action == "/seek/" and not (re.fullmatch(r"[0-9]+(\.[0-9]+)?", t) and w.poller.media_of(name)):
                self._send(400, b"bad seek")
                return
            if action == "/cmd/" and name == "panic":
                w.panic_pressed(deadline - COMMAND_EXPIRES)      # before anything that takes time
            try:
                w.qlab.check_ready(deadline)
                if not w.qlab.can_control:
                    self._send(403, b"QLab only allows viewing")
                    return
                if name in ("go", "prev", "next"):
                    # these act on QLab's current list: make sure it is the one the page shows
                    current = (w.qlab.request("/currentCueListID", 0.25) or {}).get("data")
                    if current is None or time.monotonic() > deadline:
                        raise NotSent("QLab is not answering")
                    if query.get("list") != current:
                        self._send(409, b"the cue list was just changed in QLab")
                        return
                if action == "/seek/":
                    seek(w.qlab, name, float(t))
                elif action == "/select/":
                    w.qlab.send("/select_id/" + name)
                elif action == "/list/":
                    w.qlab.send("/currentCueListID/" + name)
                elif name == "go":
                    if not w.go(deadline - COMMAND_EXPIRES):
                        self._send(409, b"PANIC was pressed after it")
                        return
                else:
                    w.qlab.send(COMMANDS[name])
                self._send(204)
            except NotSent:
                self._send(503, b"QLab is not answering")
            except PasscodeError as e:
                self._send(403, str(e).encode("utf-8"))
            except (OSError, ConnectionError, ValueError):
                self._send(502, b"QLab not reachable")

    return Handler


def port_taken(host, port):
    try:
        with socket.create_connection((host, port), timeout=0.5):
            return True
    except OSError:
        return False


def lan_address():
    """This machine's address on the local network, or None. Nothing is sent: connecting a UDP
    socket only makes the system choose the network interface."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))
            return s.getsockname()[0]
    except OSError:
        return None


def port_number(text):
    if not text.isdigit() or not 1 <= int(text) <= 65535:
        raise argparse.ArgumentTypeError(f"{text!r} is not a port number (1 to 65535)")
    return int(text)


def web_passcode(text):
    if not text.strip():                     # e.g. an unset shell variable: do not start unprotected
        raise argparse.ArgumentTypeError("the passcode is empty")
    return text


def qlab_problems(host, port, passcode):
    """Look at QLab once after the start and return what would keep the remote from working.
    Only reads."""
    qlab = QLabConnection(host, port)
    try:
        for _ in range(3):
            reply = qlab.request("/workspaces")
            version = (qlab.request("/version") or {}).get("data")
            if reply:
                break
    except (OSError, ValueError) as e:
        return [connection_problem(e, host, port)]
    finally:
        qlab.close()
    if not reply:
        return [f"Something answers on {host}:{port}, but not like QLab. Is another program using this port?"]
    problems = []
    if version and not str(version).startswith("5"):
        problems.append(f"This is QLab {version}. The remote is made for QLab 5.")
    if not reply.get("data"):
        problems.append("No workspace is open in QLab.")
    for w in reply.get("data") or []:
        name, conn = w.get("displayName") or "Untitled", QLabConnection(host, port, passcode, w["uniqueID"])
        try:
            answer = conn.request("/cue/playhead/uniqueID")
            if answer and answer.get("status") == "denied":
                problems.append(f"{name}: QLab denied access. Check the OSC access and passcode in QLab "
                                "(Workspace Settings > Network).")
            elif not conn.can_control:
                problems.append(f"{name}: QLab only allows viewing. GO, STOP and PANIC will not work.")
        except PasscodeError as e:
            problems.append(f"{name}: {e}. Enter it in the web page or start with --qlab-passcode.")
        except (OSError, ValueError) as e:
            problems.append(f"{name}: {connection_problem(e, host, port)}")
        finally:
            conn.close()
    return problems


def report_qlab(args):
    problems = qlab_problems(args.qlab_host, args.qlab_port, args.qlab_passcode)
    if problems:
        print("\nThe remote is running, but there is a problem with QLab:\n  " + "\n  ".join(problems) +
              "\nThe page connects by itself once QLab is ready. "
              "Changed options need a restart.", file=sys.stderr, flush=True)


def open_browser(url):
    try:
        opened = webbrowser.open(url)
    except (OSError, webbrowser.Error):
        opened = False
    if not opened:
        print(f"The browser could not be opened. Open {url} yourself.", file=sys.stderr, flush=True)


def main():
    ap = argparse.ArgumentParser(description="Web Remote for QLab (cue list, GO/PANIC, notes).")
    ap.add_argument("--host", default="127.0.0.1",
                    help="address the web page listens on (0.0.0.0 = whole network). Default 127.0.0.1")
    ap.add_argument("--port", type=port_number, default=8080, help="web page port. Default 8080")
    ap.add_argument("--qlab-host", default="127.0.0.1", help="QLab machine. Default 127.0.0.1")
    ap.add_argument("--qlab-port", type=port_number, default=53000, help="QLab OSC port. Default 53000")
    ap.add_argument("--qlab-passcode", default=None,
                    help="QLab OSC passcode, used for every workspace that has one "
                         "(Workspace Settings > Network). Without it, the page asks for it. Default: none")
    ap.add_argument("--web-control-passcode", type=web_passcode, default=None,
                    help="ask for this passcode on the page with controls. Separate from the QLab one. Default: none")
    ap.add_argument("--passcode", default=None, dest="old_passcode", help=argparse.SUPPRESS)     # the old names:
    ap.add_argument("--web-passcode", type=web_passcode, default=None, dest="old_web_passcode",
                    help=argparse.SUPPRESS)       # still work, with a note
    ap.add_argument("--web-monitor-passcode", type=web_passcode, default=None,
                    help="ask for this passcode on /monitor, the page that only shows. "
                         "Default: none, anyone who can reach the page may watch")
    ap.add_argument("--no-browser", action="store_true", help="do not open the page in the browser")
    args = ap.parse_args()
    for old, new in (("--web-passcode", "--web-control-passcode"), ("--passcode", "--qlab-passcode")):
        given, dest = getattr(args, "old_" + old[2:].replace("-", "_")), new[2:].replace("-", "_")
        if given is None:
            continue
        if getattr(args, dest) is not None:
            ap.error(f"{old} is the old name of {new}: give only one of them")
        print(f"Note: {old} has been renamed to {new}. It still works, but please use the new name.",
              file=sys.stderr, flush=True)
        setattr(args, dest, given)

    local = "127.0.0.1" if args.host == "0.0.0.0" else args.host
    waveforms = Waveforms()
    hub = Hub(args.qlab_host, args.qlab_port, args.qlab_passcode, waveforms)
    try:
        if port_taken(local, args.port):     # macOS would let two servers share the port
            raise OSError(errno.EADDRINUSE, "in use")
        login = WebLogin(args.web_control_passcode, args.port, args.web_monitor_passcode)
        own_names = {args.host.lower(), socket.gethostname().lower()}
        server = WebServer((args.host, args.port), make_handler(hub, waveforms, login, own_names))
    except OSError as e:
        if e.errno == errno.EADDRINUSE:
            sys.exit(f"Port {args.port} is already in use. Is the remote already running? "
                     f"Otherwise choose another one, e.g. --port {args.port + 1 if args.port < 65535 else 8080}")
        if e.errno == errno.EACCES:
            sys.exit(f"macOS does not allow port {args.port}. Choose one above 1023, e.g. --port 8080")
        if e.errno == errno.EADDRNOTAVAIL or isinstance(e, socket.gaierror):
            sys.exit(f"{args.host} is not an address of this machine. Use --host 0.0.0.0 for the whole "
                     "network, or leave --host out. (The QLab machine is set with --qlab-host.)")
        sys.exit(f"Cannot start on {args.host}:{args.port}: {e.strerror or e}")
    hub.start()
    url = f"http://{local}:{args.port}"
    if len(sys.argv) == 1:                   # started without arguments: say what is possible
        print(f"Web Remote for QLab is running.\n"
              f"To use it from other devices, stop it and start it with --host 0.0.0.0\n"
              f"(add --web-control-passcode <control passcode> to protect the page),\n"
              f"then open http://{lan_address() or '<IP of this Mac>'}:{args.port} there.\n"
              f"All options: --help. Stop with Ctrl+C.", flush=True)
    # both pages, with their passcode in the address if there is one: such a link logs in by itself
    address = lan_address() or "<IP of this Mac>" if args.host == "0.0.0.0" else args.host
    control, monitor = f"http://{address}:{args.port}/", f"http://{address}:{args.port}/monitor"
    if args.web_control_passcode is not None:
        query = "?passcode=" + quote(os.fsencode(args.web_control_passcode), safe="")
        url, control = url + "/" + query, control + query
    if args.web_monitor_passcode is not None:
        monitor += "?passcode=" + quote(os.fsencode(args.web_monitor_passcode), safe="")
    print(f"Page with controls:    {control}\n"
          f"Monitor (no controls): {monitor}", flush=True)
    if args.web_monitor_passcode is not None and args.web_control_passcode is None:
        print("Note: without --web-control-passcode, the page with controls needs no passcode at all.", flush=True)
    if not args.no_browser:                  # the server is already listening, so the page will load
        threading.Thread(target=open_browser, args=(url,), daemon=True).start()
    threading.Thread(target=report_qlab, args=(args,), daemon=True).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
