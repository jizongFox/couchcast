"""The whole command line against a stand-in for doubletake."""

import json
import os
import signal
import subprocess
import sys
import time

import pytest

from couchcast.cli import parse_time

FAKE_DOUBLETAKE = """#!{python}
import os, signal, sys, time

def note(text):
    with open(os.environ["FAKE_LOG"], "a") as log:
        log.write(text + "\\n")

def interrupted(*_):
    note("interrupted")
    time.sleep(1)  # the real sender takes a moment to end the session
    sys.exit(0)

signal.signal(signal.SIGINT, interrupted)
note("args " + " ".join(sys.argv[1:]))
print(os.environ.get("FAKE_STDERR", ""), file=sys.stderr, flush=True)
time.sleep(float(os.environ.get("FAKE_SECONDS", "60")))
sys.exit(int(os.environ.get("FAKE_EXIT", "0")))
"""


@pytest.fixture
def cli(tmp_path):
    fake = tmp_path / "doubletake"
    fake.write_text(FAKE_DOUBLETAKE.format(python=sys.executable))
    fake.chmod(0o755)
    environment = os.environ | {
        "COUCHCAST_DOUBLETAKE": str(fake),
        "XDG_RUNTIME_DIR": str(tmp_path),
        "XDG_CONFIG_HOME": str(tmp_path / "config"),  # never touch the real pairing file
        "FAKE_LOG": str(tmp_path / "fake.log"),
    }
    started = []

    class Cli:
        log = tmp_path / "fake.log"
        state = tmp_path / "couchcast" / "session.json"

        def start(self, *arguments, **extra):
            command = [sys.executable, "-m", "couchcast", "-d", "10.0.0.1", *arguments]
            process = subprocess.Popen(
                command, env=environment | extra, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
            )
            started.append(process)
            return process

        def script(self, code):
            process = subprocess.Popen([sys.executable, "-c", code], env=environment, text=True)
            started.append(process)
            return process

        def call(self, *arguments):
            process = self.start(*arguments)
            out, err = process.communicate(timeout=30)
            return process.returncode, out + err

        def lines(self, prefix):
            text = self.log.read_text() if self.log.exists() else ""
            return [line for line in text.splitlines() if line.startswith(prefix)]

        def wait_for(self, condition):
            deadline = time.monotonic() + 20
            while not condition():
                assert time.monotonic() < deadline, "timed out"
                time.sleep(0.1)

        def started_from(self):
            return json.loads(self.state.read_text())["start"]

    yield Cli()
    for process in started:
        if process.poll() is None:
            process.terminate()  # lets couchcast end its player
            process.wait(timeout=20)


def test_seek_and_stop_a_running_session(cli, samples):
    player = cli.start("play", str(samples / "movie.mp4"))
    cli.wait_for(lambda: cli.lines("args") and cli.state.exists())
    assert cli.lines("args")[0] == f"args -target 10.0.0.1 -video-source {samples / 'movie.mp4'}"

    code, output = cli.call("forward", "30s")
    assert code == 0, output
    cli.wait_for(lambda: len(cli.lines("args")) == 2 and cli.started_from() > 0)
    assert cli.lines("args")[1].endswith("-video-source -")
    assert cli.started_from() == pytest.approx(30, abs=4)

    assert cli.call("seek", "0:45")[0] == 0
    assert cli.started_from() == 45  # known at once, so a quick second jump adds to it
    cli.wait_for(lambda: len(cli.lines("args")) == 3)
    code, output = cli.call("status")
    assert "movie.mp4: 0:4" in output and "/ 1:00" in output

    code, output = cli.call("seek", "5m")
    assert code == 1 and "past the end" in output

    assert cli.call("stop") == (0, "stopped\n")
    out, _ = player.communicate(timeout=20)
    assert player.returncode == 0 and "stopped" in out
    assert not cli.state.exists()
    # Every player was asked to end its session with one SIGINT.
    cli.wait_for(lambda: len(cli.lines("interrupted")) == 3)
    assert cli.call("status") == (0, "nothing is playing\n")


SLOW_SOURCE = """
import sys
from couchcast import discovery, media, session
source = "import time; time.sleep({seconds}); print('data', flush=True); time.sleep(30)"
playback = media.Playback("slow source", [sys.executable, "-c", source], "-")
session.run(discovery.Receiver("tv", "10.0.0.1"), [lambda start: playback])
"""


def test_the_player_waits_for_the_first_data(cli):
    began = time.monotonic()
    process = cli.script(SLOW_SOURCE.format(seconds=3))
    cli.wait_for(lambda: cli.state.exists() and json.loads(cli.state.read_text())["title"] == "slow source")
    assert cli.call("status") == (0, "slow source: 0:00 (loading)\n")
    assert not cli.lines("args")
    cli.wait_for(lambda: cli.lines("args"))
    assert time.monotonic() - began >= 3
    assert cli.call("stop") == (0, "stopped\n")
    assert process.wait(timeout=20) == 0


def test_stop_while_still_loading(cli):
    process = cli.script(SLOW_SOURCE.format(seconds=25))
    cli.wait_for(cli.state.exists)
    time.sleep(0.5)
    assert cli.call("stop") == (0, "stopped\n")
    assert process.wait(timeout=10) == 0
    assert not cli.lines("args")


def test_a_new_cast_replaces_the_old_one(cli, samples):
    first = cli.start("play", str(samples / "movie.mp4"))
    cli.wait_for(lambda: cli.lines("args"))
    cli.wait_for(cli.state.exists)
    cli.start("play", str(samples / "tall.jpg"))
    assert first.wait(timeout=20) == 0
    cli.wait_for(lambda: len(cli.lines("args")) == 2)
    assert cli.lines("args")[1] == "args -target 10.0.0.1 -video-source - -no-audio"

    code, output = cli.call("forward", "10")
    assert code == 1 and "cannot seek" in output


def test_ctrl_c_does_not_interrupt_the_player_twice(cli, samples):
    process = cli.start("play", str(samples / "movie.mp4"))
    cli.wait_for(cli.state.exists)
    cli.wait_for(lambda: cli.lines("args"))
    time.sleep(0.5)
    # A terminal sends Ctrl+C to the whole process group. The player is signalled
    # first here, so that a second signal from couchcast could not merge with it.
    pgrep = ["pgrep", "-P", str(process.pid)]
    children = subprocess.run(pgrep, capture_output=True, text=True, check=False).stdout.split()
    for pid in children:
        os.kill(int(pid), signal.SIGINT)
    cli.wait_for(lambda: cli.lines("interrupted"))
    os.kill(process.pid, signal.SIGINT)
    assert process.wait(timeout=20) == 130
    assert len(cli.lines("interrupted")) == 1


@pytest.mark.parametrize(("flags", "remembered"), [((), False), (("--same-screen",), True)])
def test_desktop_asks_for_the_screen_unless_told_otherwise(cli, tmp_path, flags, remembered):
    credentials = tmp_path / "config" / "doubletake" / "credentials.json"
    credentials.parent.mkdir(parents=True)
    pairing = {"pairing_id": "me", "ed25519_seed": "secret", "restore_token": "laptop screen"}
    credentials.write_text(json.dumps({"tv": pairing}))
    credentials.chmod(0o600)

    cli.start("desktop", *flags)
    cli.wait_for(lambda: cli.lines("args"))
    saved = json.loads(credentials.read_text())["tv"]
    assert ("restore_token" in saved) == remembered
    assert saved["pairing_id"] == "me" and saved["ed25519_seed"] == "secret"
    assert credentials.stat().st_mode & 0o777 == 0o600


def test_next_plays_after_the_current_one(cli, samples):
    code, output = cli.call("next", str(samples / "tall.jpg"))
    assert code == 1 and "nothing is playing" in output

    process = cli.start("play", str(samples / "movie.mp4"), FAKE_SECONDS="3")
    cli.wait_for(lambda: cli.lines("args"))
    assert cli.call("next", str(samples / "tall.jpg")) == (0, "queued 1 to play next\n")
    assert process.wait(timeout=30) == 0
    assert cli.lines("args")[1:] == ["args -target 10.0.0.1 -video-source - -no-audio"]


@pytest.mark.parametrize(
    ("log", "message"),
    [
        # A normal Roku log mentions both pairing and a failed channel.
        ("pairing complete\n[EVENT] channel failed: connection reset", "casting failed"),
        ("stdin carries video; pair with the receiver first", "couchcast pair"),
    ],
)
def test_failure_of_the_player_is_reported(cli, samples, log, message):
    extra = {"FAKE_SECONDS": "0", "FAKE_EXIT": "1", "FAKE_STDERR": log}
    process = cli.start("play", str(samples / "movie.mp4"), **extra)
    _, errors = process.communicate(timeout=20)
    assert process.returncode == 1
    assert message in errors


@pytest.mark.parametrize(
    ("text", "seconds"),
    [("90", 90), ("90s", 90), ("15m", 900), ("1h2m", 3720), ("21:10", 1270), ("1:02:03", 3723)],
)
def test_parse_time(text, seconds):
    assert parse_time(text) == seconds
