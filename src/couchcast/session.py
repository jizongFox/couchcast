"""Run doubletake, and let a second command seek in or stop the running session."""

import errno
import json
import os
import select
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from couchcast import CouchcastError, doubletake
from couchcast.media import Playback

# Seconds from starting doubletake until the TV shows the first picture.
STARTUP = 3.0
# What doubletake logs when it cannot go on without a new pairing.
PAIRING_ERRORS = ("pair with the receiver first", "pairing failed", "pairing credential cannot be empty")


def format_time(seconds: float) -> str:
    hours, rest = divmod(int(seconds), 3600)
    minutes, seconds = divmod(rest, 60)
    return f"{hours}:{minutes:02}:{seconds:02}" if hours else f"{minutes}:{seconds:02}"


def state_dir() -> Path:
    base = os.environ.get("XDG_RUNTIME_DIR") or f"{tempfile.gettempdir()}/couchcast-{os.getuid()}"
    return Path(base) / "couchcast"


def read_state() -> dict | None:
    try:
        state = json.loads((state_dir() / "session.json").read_text())
    except (OSError, ValueError):
        return None
    return state if _is_couchcast(state.get("pid")) else None


def position(state: dict) -> float:
    """Estimate the position from the time that has passed; "started" is None while loading."""
    if state["started"] is None:
        return state["start"]
    return state["start"] + max(0.0, time.time() - state["started"] - STARTUP)


def stop(timeout: float = 15) -> bool:
    state = read_state()
    if not state:
        return False
    os.kill(state["pid"], signal.SIGTERM)
    deadline = time.monotonic() + timeout
    while _is_couchcast(state["pid"]) and time.monotonic() < deadline:
        time.sleep(0.1)
    return True


def seek(target: float) -> float:
    """Ask the running session to continue from target seconds."""
    state = read_state()
    if not state:
        raise CouchcastError("nothing is playing")
    if not state["seekable"]:
        raise CouchcastError(f"cannot seek in {state['title']}")
    target = max(0.0, target)
    if target >= state["duration"]:
        raise CouchcastError(f"that is past the end ({format_time(state['duration'])})")
    (state_dir() / "seek").write_text(str(target))
    # So that a second jump counts from here while the player is still restarting.
    _write_state(state | {"start": target, "started": None})
    os.kill(state["pid"], signal.SIGUSR1)
    return target


def queue(sources: list[str]) -> None:
    """Add sources to the running session, to be played after what it already has."""
    state = read_state()
    if not state:
        raise CouchcastError("nothing is playing, use couchcast play")
    if not state.get("queue"):
        raise CouchcastError(f"{state['title']} takes no queue, use couchcast play")
    with open(state_dir() / "queue", "a") as file:
        file.writelines(f"{source}\n" for source in sources)


def run(receiver, playlist, *, start: float = 0, options=(), verbose: bool = False, queued=None) -> None:
    """Play each entry in turn. An entry turns a start time into a Playback.

    queued turns the sources added by `couchcast next` into further entries.
    """
    stop()
    folder = state_dir()
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    (folder / "queue").unlink(missing_ok=True)
    # The signals only set flags, so that they cannot cut a cleanup short.
    stop_requested, seek_requested = threading.Event(), threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop_requested.set())
    signal.signal(signal.SIGUSR1, lambda *_: seek_requested.set())
    log_path = folder / "last.log"

    def interrupted() -> bool:
        return stop_requested.is_set() or seek_requested.is_set()

    # Written before anything slow, so that another command can already stop this one.
    state = {"pid": os.getpid(), "title": "starting", "start": 0, "started": None}
    state |= {"seekable": False, "duration": None, "queue": queued is not None}
    _write_state(state)
    try:
        with open(log_path, "wb") as log:
            for make in _entries(playlist, queued):
                offset = start
                while not stop_requested.is_set():
                    seek_requested.clear()
                    playback = make(offset)
                    state |= {"title": playback.title, "start": offset, "started": None}
                    state |= {"seekable": playback.seekable, "duration": playback.duration}
                    _write_state(state)
                    processes, signalled = [], False
                    try:
                        output = None if verbose else log
                        processes = _launch(receiver.host, playback, options, output, interrupted)
                        if processes:
                            _write_state(state | {"started": time.time()})
                            since = f" from {format_time(offset)}" if offset else ""
                            print(
                                f"casting {playback.title} to {receiver.name}{since} (Ctrl+C to stop)",
                                flush=True,
                            )
                            while processes[-1].poll() is None and not interrupted():
                                time.sleep(0.2)
                            if not interrupted():
                                _check(processes, None if verbose else log_path)
                                break
                    except KeyboardInterrupt:
                        signalled = True
                        raise
                    finally:
                        if processes:
                            _end(processes, signalled)
                        for helper in playback.helpers:
                            helper.close()
                    if seek_requested.is_set():
                        offset = float((folder / "seek").read_text())
                if stop_requested.is_set():
                    print("stopped")
                    break
                start = 0
    finally:
        _clear_state()


def pair(host: str) -> None:
    """Enter the code shown on the TV once; doubletake saves the pairing."""
    stop()
    command = [doubletake.find(), "-target", host, "-pair", "-test", "-no-audio"]
    player = subprocess.Popen(command, stderr=subprocess.PIPE, text=True)
    paired = False
    try:
        for line in player.stderr:
            sys.stderr.write(line)
            if "pairing complete" in line and not paired:
                paired = True
                player.send_signal(signal.SIGINT)
    finally:
        if player.poll() is None and not paired:
            player.kill()
        player.wait()
    if not paired:
        raise CouchcastError("pairing did not complete")


def _entries(playlist, queued):
    yield from playlist
    path = state_dir() / "queue"
    while queued and path.exists():
        # Renamed first, so that sources added meanwhile go into a new file.
        taken = path.replace(path.with_suffix(".taken"))
        yield from queued(taken.read_text().splitlines())


def _launch(host: str, playback: Playback, options, log, cancelled) -> list[subprocess.Popen]:
    """Start the player, preceded by its producer if it has one. The player is last.

    Returns nothing if cancelled while the producer was still buffering.
    """
    command = [doubletake.find(), "-target", host, *options]
    if playback.source:
        command += ["-video-source", playback.source]
    if not playback.audio:
        command.append("-no-audio")
    if not playback.producer:
        # stdin stays the terminal, so a first-time pairing code can be typed.
        return [subprocess.Popen(command, stderr=log)]
    producer = subprocess.Popen(
        playback.producer, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=log
    )
    player = None
    try:
        # Connect to the TV only once there is something to show: a slow source can
        # take a while, and the TV should not sit on an empty session.
        while not select.select([producer.stdout], [], [], 0.2)[0]:
            if cancelled():
                return []
        player = subprocess.Popen(command, stdin=producer.stdout, stderr=log)
    finally:
        producer.stdout.close()
        if player is None:
            producer.kill()
            producer.wait()
    return [producer, player]


def _check(processes: list[subprocess.Popen], log_path: Path | None) -> None:
    """Raise if a session that ended by itself did not end well."""
    player = processes[-1]
    # A broken pipe only means that the player stopped reading first.
    fine = (None, 0, -signal.SIGPIPE, 256 - errno.EPIPE)
    failed = player.returncode != 0 or any(p.poll() not in fine for p in processes[:-1])
    if not failed:
        return
    if log_path is None:
        raise CouchcastError("casting failed, see the output above")
    log = log_path.read_text(errors="replace")
    if any(message in log for message in PAIRING_ERRORS):
        raise CouchcastError("the TV needs pairing. Run: couchcast pair")
    tail = "\n".join(log.splitlines()[-8:])
    raise CouchcastError(f"casting failed (full log: {log_path}):\n{tail}")


def _end(processes: list[subprocess.Popen], signalled: bool) -> None:
    player = processes[-1]
    if player.poll() is None:
        # A terminal Ctrl+C has already reached doubletake, and a second SIGINT
        # would make it exit without ending the session on the TV.
        if not signalled:
            player.send_signal(signal.SIGINT)
        _wait(player, 6)
    for producer in processes[:-1]:
        if producer.poll() is None:
            producer.terminate()
            _wait(producer, 3)


def _wait(process: subprocess.Popen, seconds: float) -> None:
    try:
        process.wait(seconds)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def _write_state(state: dict) -> None:
    staged = state_dir() / "session.new"
    staged.write_text(json.dumps(state))
    staged.replace(state_dir() / "session.json")


def _clear_state() -> None:
    state = read_state()
    if state and state["pid"] == os.getpid():
        (state_dir() / "session.json").unlink(missing_ok=True)


def _is_couchcast(pid: int | None) -> bool:
    try:
        return b"couchcast" in Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return False
