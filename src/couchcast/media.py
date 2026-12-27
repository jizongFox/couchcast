"""Turn user inputs into something doubletake can play.

Every item becomes either a local video file that doubletake reads itself, or an
ffmpeg command that writes a Matroska stream to doubletake's stdin.
"""

import shutil
import subprocess
import urllib.request
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from urllib.parse import unquote, urlparse

from couchcast import CouchcastError, prefetch

VIDEO = {".mp4", ".m4v", ".mkv", ".mov", ".webm", ".avi", ".ts", ".flv", ".wmv", ".mpg", ".mpeg", ".gif"}
STREAMS = {".m3u8", ".mpd"}
AUDIO = {".mp3", ".m4a", ".aac", ".flac", ".wav", ".ogg", ".opus", ".wma"}
IMAGES = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff"}
DOCUMENTS = {".pdf", ".ppt", ".pptx", ".odp", ".doc", ".docx", ".odt"}

FFMPEG = ["ffmpeg", "-nostdin", "-v", "error"]
CANVAS = "scale=1920:1080:force_original_aspect_ratio=decrease,pad=1920:1080:(ow-iw)/2:(oh-ih)/2"
# H.264 with AAC is cheap to decode. web_embedded still answers when YouTube asks
# other clients to sign in.
PAGE_FORMAT = (
    "bv*[vcodec^=avc1][height<=?1080]+ba[acodec^=mp4a]/b[vcodec^=avc1][height<=?1080]/bv*[height<=?1080]+ba/b"
)
YOUTUBE_CLIENTS = ["default", "web_embedded"]


@dataclass(frozen=True)
class Item:
    kind: str  # "video", "audio" or "slides"
    sources: tuple[str, ...]


@dataclass(frozen=True)
class Playback:
    title: str
    producer: list[str] | None = None  # writes the stream to doubletake's stdin
    source: str | None = None  # doubletake -video-source; None mirrors the desktop
    audio: bool = True
    duration: float | None = None
    seekable: bool = False
    helpers: tuple = ()  # objects the producer needs; closed when playback ends


def is_url(source: str) -> bool:
    return urlparse(source).scheme in ("http", "https")


def _path_of(source: str) -> Path:
    return Path(unquote(urlparse(source).path)) if is_url(source) else Path(source)


def _extension(source: str) -> str:
    return _path_of(source).suffix.lower()


def kind_of(source: str) -> str:
    extension = _extension(source)
    if extension in AUDIO:
        return "audio"
    if extension in IMAGES | DOCUMENTS:
        return "slides"
    if is_url(source) or extension in VIDEO | STREAMS:
        return "video"
    types = _probe(source, "stream=codec_type").split()
    if "video" in types:
        return "video"
    if "audio" in types:
        return "audio"
    raise CouchcastError(f"don't know how to play {source}")


def plan(sources: list[str]) -> list[Item]:
    """Classify the inputs, grouping neighbouring images and documents into one slideshow."""
    items: list[Item] = []
    for source in sources:
        if not is_url(source) and not Path(source).is_file():
            raise CouchcastError(f"no such file: {source}")
        kind = kind_of(source)
        if kind == "slides" and items and items[-1].kind == "slides":
            items[-1] = Item(kind, (*items[-1].sources, source))
        else:
            items.append(Item(kind, (source,)))
    return items


def prepare(
    item: Item,
    workdir: Path,
    start: float = 0,
    *,
    subtitles: str | None = None,
    interval: float = 8,
    cookies: str | None = None,
) -> Playback:
    """Build the playback for one item. workdir must be empty and outlive the playback."""
    if item.kind == "slides":
        return _slides(item.sources, workdir, interval)
    if item.kind == "audio":
        return _audio(item.sources[0], workdir, start)
    return _video(item.sources[0], workdir, start, subtitles, cookies)


def _video(source, workdir, start, subtitles, cookies) -> Playback:
    if is_url(source) and _extension(source) not in VIDEO:
        title, duration, inputs = resolve_page(source, cookies)
    else:
        title, duration, inputs = _path_of(source).name, _duration(source), [(source, ())]
    if start and duration is None:
        raise CouchcastError("--start needs a video of known length, not a live stream")
    _check_start(start, duration)
    seekable = duration is not None

    if subtitles:
        if is_url(source):
            raise CouchcastError("--subs only works with local video files")
        command = _burn_subtitles(source, subtitles, workdir, start)
        return Playback(title, command, "-", duration=duration, seekable=seekable)
    if not start and not is_url(source):
        return Playback(title, None, str(Path(source).resolve()), duration=duration, seekable=seekable)

    command, helpers = list(FFMPEG), []
    for url, headers in inputs:
        helper = prefetch.accelerate(url, dict(headers)) if is_url(url) else None
        if helper:
            helpers.append(helper)
            url = helper.url
        command += _input(url, start, dict(headers))
    # A web page may offer video and audio separately; the last input carries the sound.
    # The sound is decoded to PCM: AAC from MPEG-TS (HLS) lacks the header Matroska
    # needs up front, which cannot be patched in later on a pipe.
    command += ["-map", "0:v:0", "-map", f"{len(inputs) - 1}:a:0?", "-c:v", "copy", "-c:a", "pcm_s16le"]
    command += ["-f", "matroska", "-"]
    return Playback(title, command, "-", duration=duration, seekable=seekable, helpers=tuple(helpers))


def _input(source: str, start: float = 0, headers: dict | None = None) -> list[str]:
    arguments = []
    if headers:
        arguments += ["-headers", "".join(f"{key}: {value}\r\n" for key, value in headers.items())]
    if is_url(source):
        arguments += ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5"]
    if start:
        arguments += ["-ss", f"{start:.3f}"]
    return [*arguments, "-i", source]


@cache
def resolve_page(url: str, cookies: str | None = None):
    """Return (title, duration, [(media url, headers), ...]) for a video web page."""
    from yt_dlp import YoutubeDL
    from yt_dlp.utils import DownloadError

    options = {
        "format": PAGE_FORMAT,
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "js_runtimes": {"deno": {}, "node": {}},
        "extractor_args": {"youtube": {"player_client": YOUTUBE_CLIENTS}},
    }
    if cookies:
        options["cookiesfrombrowser"] = (cookies,)
    try:
        with YoutubeDL(options) as downloader:
            info = downloader.extract_info(url, download=False)
    except DownloadError as error:
        hint = "" if cookies else "\nIf the site asks to sign in, add --cookies-from-browser chrome"
        raise CouchcastError(f"cannot read {url}: {error}{hint}") from None
    if "entries" in info:
        raise CouchcastError("playlist links are not supported, pass the links of single videos")
    formats = info.get("requested_formats") or [info]
    inputs = [(f["url"], tuple(f.get("http_headers", {}).items())) for f in formats]
    duration = None if info.get("is_live") else info.get("duration")
    return info.get("title") or url, duration, inputs


def _burn_subtitles(source: str, subtitles: str, workdir: Path, start: float) -> list[str]:
    if not Path(subtitles).is_file():
        raise CouchcastError(f"no such subtitle file: {subtitles}")
    # Links with plain names avoid ffmpeg's filter-argument escaping rules.
    video = workdir / f"video{_extension(source)}"
    video.symlink_to(Path(source).resolve())
    if Path(subtitles).samefile(source):
        text = video
    else:
        text = workdir / f"subtitles{Path(subtitles).suffix.lower()}"
        shutil.copyfile(subtitles, text)
    seek = ["-ss", f"{start:.3f}"] if start else []
    return [
        *FFMPEG, *seek, "-copyts", "-i", str(video),
        "-map", "0:v:0", "-map", "0:a:0?",
        "-vf", f"subtitles={text},setpts=PTS-STARTPTS", "-af", "asetpts=PTS-STARTPTS",
        *_encoder(["-b:v", "30M"], ["-crf", "18"]),
        "-c:a", "aac", "-b:a", "256k", "-f", "matroska", "-",
    ]  # fmt: skip


def _audio(source: str, workdir: Path, start: float) -> Playback:
    """Show the cover art (or the title) while the file plays."""
    duration = _duration(source)
    _check_start(start, duration)
    title = _path_of(source).name
    cover = workdir / "cover.png"
    extract = [*FFMPEG, *_input(source), "-map", "0:v:0", "-frames:v", "1", str(cover)]
    if subprocess.run(extract, capture_output=True, check=False).returncode == 0 and cover.exists():
        picture = ["-loop", "1", "-framerate", "5", "-i", str(cover)]
        look = CANVAS
    else:
        text = workdir / "title.txt"
        text.write_text(title)
        picture = ["-f", "lavfi", "-i", "color=c=0x101418:s=1920x1080:r=5"]
        look = (
            f"drawtext=textfile={text}:expansion=none{_font()}:fontcolor=white:fontsize=56"
            ":x=(w-tw)/2:y=(h-th)/2"
        )
    length = ["-t", f"{duration - start:.3f}"] if duration else ["-shortest"]
    command = [
        *FFMPEG, *picture, *_input(source, start),
        "-map", "0:v:0", "-map", "1:a:0", "-vf", f"{look},format=yuv420p",
        *_still_encoder(), "-c:a", "aac", "-b:a", "256k", *length, "-f", "matroska", "-",
    ]  # fmt: skip
    return Playback(title, command, "-", duration=duration, seekable=duration is not None)


def _slides(sources: tuple[str, ...], workdir: Path, interval: float) -> Playback:
    pages = []
    for number, source in enumerate(sources):
        if _extension(source) in DOCUMENTS:
            pages += _document_pages(source, workdir / f"document{number}")
        else:
            pages.append(source)
    for index, page in enumerate(pages):
        frame = workdir / f"frame{index:05}.png"
        _run([*FFMPEG, *_input(page), "-vf", f"{CANVAS},format=rgb24", "-frames:v", "1", str(frame)])
    command = [
        *FFMPEG, "-framerate", f"1/{interval:g}", "-loop", "1", "-i", str(workdir / "frame%05d.png"),
        "-vf", "fps=5,format=yuv420p", *_still_encoder(), "-f", "matroska", "-",
    ]  # fmt: skip
    title = _path_of(sources[0]).name + (f" (+{len(pages) - 1})" if len(pages) > 1 else "")
    return Playback(title, command, "-", audio=False)


def _document_pages(source: str, folder: Path) -> list[str]:
    folder.mkdir()
    if is_url(source):
        download = folder / f"download{_extension(source)}"
        urllib.request.urlretrieve(source, download)
        source = str(download)
    if _extension(source) != ".pdf":
        profile = (folder / "profile").resolve().as_uri()
        _run([
            "libreoffice", f"-env:UserInstallation={profile}", "--headless",
            "--convert-to", "pdf", "--outdir", str(folder), str(Path(source).resolve()),
        ])  # fmt: skip
        source = str(folder / f"{Path(source).stem}.pdf")
    _run(["pdftoppm", "-png", "-scale-to", "1920", source, str(folder / "page")])
    pages = sorted(str(page) for page in folder.glob("page*.png"))
    if not pages:
        raise CouchcastError(f"no pages in {source}")
    return pages


@cache
def _has_nvenc() -> bool:
    probe = ["-f", "lavfi", "-i", "color=s=256x256:d=0.1", "-c:v", "h264_nvenc", "-f", "null", "-"]
    return subprocess.run([*FFMPEG, *probe], capture_output=True, check=False).returncode == 0


def _encoder(nvenc: list[str], x264: list[str]) -> list[str]:
    if _has_nvenc():
        return ["-c:v", "h264_nvenc", "-preset", "p4", "-pix_fmt", "yuv420p", *nvenc]
    return ["-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", *x264]


def _still_encoder() -> list[str]:
    # A keyframe every second and no B-frames, so that a still picture appears at once.
    return [*_encoder(["-tune", "ll", "-b:v", "8M"], ["-tune", "stillimage"]), "-g", "5", "-bf", "0"]


def _font() -> str:
    if not shutil.which("fc-match"):
        return ""
    query = ["fc-match", "-f", "%{file}", "sans:lang=zh-cn"]
    found = subprocess.run(query, capture_output=True, text=True, check=False)
    return f":fontfile={found.stdout}" if found.stdout else ""


def _probe(source: str, entries: str) -> str:
    command = ["ffprobe", "-v", "error", "-show_entries", entries, "-of", "default=nw=1:nk=1", source]
    return subprocess.run(command, capture_output=True, text=True, check=False).stdout.strip()


def _duration(source: str) -> float | None:
    try:
        return float(_probe(source, "format=duration"))
    except ValueError:
        return None


def _check_start(start: float, duration: float | None) -> None:
    if duration and start >= duration:
        raise CouchcastError(f"start time is past the end ({duration:.0f} s)")


def _run(command: list[str]) -> None:
    try:
        result = subprocess.run(command, capture_output=True, text=True, check=False)
    except FileNotFoundError:
        raise CouchcastError(f"{command[0]} is not installed") from None
    if result.returncode:
        raise CouchcastError(f"{command[0]} failed: {result.stderr.strip()[-500:]}")
