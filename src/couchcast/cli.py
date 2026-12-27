"""The couchcast command line."""

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
from functools import partial
from pathlib import Path

from couchcast import CouchcastError, discovery, doubletake, media, session

PACTL_HINT = (
    "pactl is missing, and without it doubletake records the microphone instead of the "
    "computer's sound. Install it with: sudo apt install pulseaudio-utils"
)
GSTREAMER = (
    "pipewiresrc", "pulsesrc", "playbin", "matroskademux", "avdec_h264", "avdec_aac", "x264enc",
)  # fmt: skip


def parse_time(text: str) -> float:
    """'90', '90s', '15m', '1h2m', '21:10' and '1:02:03' as seconds."""
    clock = re.fullmatch(r"(?:(\d+):)?(\d+):(\d+(?:\.\d+)?)", text)
    if clock:
        hours, minutes, seconds = clock.groups()
        return int(hours or 0) * 3600 + int(minutes) * 60 + float(seconds)
    units = re.fullmatch(r"(?:(\d+)h)?(?:(\d+)m)?(?:(\d+(?:\.\d+)?)s?)?", text)
    if units and any(units.groups()):
        hours, minutes, seconds = units.groups()
        return int(hours or 0) * 3600 + int(minutes or 0) * 60 + float(seconds or 0)
    raise argparse.ArgumentTypeError(f"not a time: {text!r} (examples: 90, 15m, 1h2m, 21:10)")


def build_parser() -> argparse.ArgumentParser:
    # SUPPRESS lets these appear before or after the command.
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "-d", "--device", default=argparse.SUPPRESS,
        help="receiver name or IP address (default: $COUCHCAST_DEVICE, else discover)",
    )  # fmt: skip
    common.add_argument(
        "-v", "--verbose", action="store_true", default=argparse.SUPPRESS,
        help="show doubletake and ffmpeg output",
    )  # fmt: skip
    parser = argparse.ArgumentParser(
        prog="couchcast",
        description="Cast videos, audio, web links, images, slides and the desktop to an AirPlay TV.",
        parents=[common],
    )
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def command(name, text):
        return commands.add_parser(name, help=text, description=text, parents=[common])

    play = command("play", "files or web links: video, audio, images, PDF, office documents")
    play.add_argument("sources", nargs="+", metavar="FILE_OR_URL")
    play.add_argument("--start", type=parse_time, default=0, help="start position, e.g. 15m or 21:10")
    play.add_argument("--subs", help="subtitle file to burn in (the video itself for embedded ones)")
    play.add_argument("--interval", type=float, default=8, help="seconds per slide (default: 8)")
    play.add_argument("--no-audio", action="store_true", help="picture only")
    play.add_argument(
        "--cookies-from-browser", metavar="BROWSER",
        help="let yt-dlp use this browser's cookies, for sites that require signing in",
    )  # fmt: skip
    later = command("next", "play files or links after what is playing now")
    later.add_argument("sources", nargs="+", metavar="FILE_OR_URL")
    desktop = command("desktop", "mirror a screen together with the computer's sound")
    desktop.add_argument("--no-audio", action="store_true", help="picture only")
    desktop.add_argument(
        "--same-screen", action="store_true", help="share the screen chosen last time without asking"
    )
    command("audio", "send only the computer's sound")
    command("status", "what is playing, and where")
    for name, text in (("forward", "jump ahead, e.g. forward 15m"), ("back", "jump back, e.g. back 30s")):
        command(name, text).add_argument("time", type=parse_time)
    command("seek", "jump to a position, e.g. seek 21:10").add_argument("time", type=parse_time)
    command("stop", "stop casting")
    command("devices", "list AirPlay receivers")
    command("pair", "pair with a TV by entering the code it shows")
    command("setup", "install doubletake and check the other requirements")
    return parser


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    args.device = getattr(args, "device", None) or os.environ.get("COUCHCAST_DEVICE")
    args.verbose = getattr(args, "verbose", False)
    try:
        run(args)
    except CouchcastError as error:
        sys.exit(f"couchcast: {error}")
    except KeyboardInterrupt:
        sys.exit(130)


def run(args: argparse.Namespace) -> None:
    match args.command:
        case "play":
            _play(args)
        case "next":
            # The session may run in another directory.
            sources = [s if media.is_url(s) else str(Path(s).resolve()) for s in args.sources]
            media.plan(sources)  # report a wrong path now, not when its turn comes
            session.queue(sources)
            print(f"queued {len(sources)} to play next")
        case "desktop":
            _desktop(args)
        case "audio":
            _computer_sound(args)
        case "status":
            state = session.read_state()
            if not state:
                print("nothing is playing")
                return
            total = f" / {session.format_time(state['duration'])}" if state["duration"] else ""
            loading = " (loading)" if state["started"] is None else ""
            print(f"{state['title']}: {session.format_time(session.position(state))}{total}{loading}")
        case "forward" | "back" | "seek":
            state = session.read_state()
            target = args.time
            if args.command != "seek" and state:
                sign = 1 if args.command == "forward" else -1
                target = session.position(state) + sign * args.time
            print(f"jumping to {session.format_time(session.seek(target))}")
        case "stop":
            print("stopped" if session.stop() else "nothing is playing")
        case "devices":
            receivers = discovery.discover()
            for receiver in receivers:
                print(f"{receiver.name}\t{receiver.host}\t{receiver.model}")
            if not receivers:
                print("no AirPlay receiver found")
        case "pair":
            session.pair(discovery.resolve(args.device).host)
        case "setup":
            _setup()


def _play(args: argparse.Namespace) -> None:
    items = media.plan(args.sources)
    if (args.start or args.subs) and len(items) > 1:
        raise CouchcastError("--start and --subs apply to a single video or audio file")
    if (args.start or args.subs) and items[0].kind == "slides":
        raise CouchcastError("--start and --subs do not apply to slides")
    receiver = discovery.resolve(args.device)
    with tempfile.TemporaryDirectory(prefix="couchcast-") as work:

        def prepare(item, subtitles, start):
            return media.prepare(
                item, Path(tempfile.mkdtemp(dir=work)), start,
                subtitles=subtitles, interval=args.interval, cookies=args.cookies_from_browser,
            )  # fmt: skip

        session.run(
            receiver,
            [partial(prepare, item, args.subs) for item in items],
            start=args.start,
            options=["-no-audio"] if args.no_audio else [],
            verbose=args.verbose,
            queued=lambda sources: [partial(prepare, item, None) for item in media.plan(sources)],
        )


def _desktop(args: argparse.Namespace) -> None:
    silent = args.no_audio
    if not silent and not shutil.which("pactl"):
        print(f"couchcast: casting without sound. {PACTL_HINT}", file=sys.stderr)
        silent = True
    receiver = discovery.resolve(args.device)
    if not args.same_screen:
        doubletake.forget_screen()
        print("choose the screen to share in the dialog that opens")
    session.run(
        receiver,
        [lambda _: media.Playback("desktop")],
        options=["-no-audio"] if silent else [],
        verbose=args.verbose,
    )


def _computer_sound(args: argparse.Namespace) -> None:
    if not shutil.which("pactl"):
        raise CouchcastError(PACTL_HINT)
    session.run(
        discovery.resolve(args.device),
        [lambda _: media.Playback("the computer's sound")],
        options=["-no-video"],
        verbose=args.verbose,
    )


def _setup() -> None:
    print(f"doubletake {doubletake.VERSION} installed at {doubletake.install()}")
    missing = [tool for tool in ("ffmpeg", "ffprobe", "gst-inspect-1.0") if not shutil.which(tool)]
    if shutil.which("gst-inspect-1.0"):
        for element in GSTREAMER:
            if subprocess.run(["gst-inspect-1.0", element], capture_output=True, check=False).returncode:
                missing.append(f"GStreamer element {element}")
    for item in missing:
        print(f"missing: {item}")
    if not shutil.which("pactl"):
        print(f"missing, needed for desktop sound only: {PACTL_HINT}")
    for tool in ("pdftoppm", "libreoffice"):
        if not shutil.which(tool):
            print(f"missing, needed for documents only: {tool}")
