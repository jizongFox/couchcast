import json
import shutil
import subprocess

import pytest

from projector import ProjectorError, media


def render(playback, output, *limit):
    """Run a producer into a pipe, as doubletake reads it, and describe the result."""
    assert playback.producer[-1] == "-"
    command = [*playback.producer[:-1], *limit, "-"]
    piped = output.with_name("piped.mkv")
    piped.write_bytes(subprocess.run(command, capture_output=True, check=True, timeout=120).stdout)
    # A piped Matroska stream has no duration in its header; copying it adds one.
    remux = ["ffmpeg", "-nostdin", "-v", "error", "-i", str(piped), "-c", "copy", str(output)]
    subprocess.run(remux, check=True)
    probe = ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,width,height:format=duration"]
    result = subprocess.run([*probe, "-of", "json", str(output)], capture_output=True, text=True, check=True)
    described = json.loads(result.stdout)
    streams = {s["codec_type"]: s for s in described["streams"]}
    return streams, float(described["format"]["duration"])


def prepare(tmp_path, source, **options):
    folder = tmp_path / "work"
    folder.mkdir()
    (item,) = media.plan([str(source)])
    return media.prepare(item, folder, **options)


def test_plan_groups_pictures_and_documents(samples, tmp_path):
    deck = tmp_path / "deck.pdf"
    deck.touch()
    items = media.plan(
        [str(samples / "tall.jpg"), str(deck), str(samples / "movie.mp4"), str(samples / "cover.png")]
    )
    assert [item.kind for item in items] == ["slides", "video", "slides"]
    assert len(items[0].sources) == 2


@pytest.mark.parametrize(
    ("source", "kind"),
    [
        ("https://example.com/a/clip.MP4?token=1", "video"),
        ("https://example.com/live.m3u8", "video"),
        ("https://www.youtube.com/watch?v=abc", "video"),
        ("https://example.com/song.mp3", "audio"),
        ("https://example.com/photo.jpg", "slides"),
    ],
)
def test_kind_of_links(source, kind):
    assert media.kind_of(source) == kind


def test_missing_file_is_reported(tmp_path):
    with pytest.raises(ProjectorError, match="no such file"):
        media.plan([str(tmp_path / "absent.mp4")])


def test_local_video_is_played_directly(samples, tmp_path):
    playback = prepare(tmp_path, samples / "movie.mp4")
    assert playback.producer is None
    assert playback.source == str(samples / "movie.mp4")
    assert playback.seekable and playback.duration == pytest.approx(60, abs=0.5)


def test_video_from_a_start_time(samples, tmp_path):
    playback = prepare(tmp_path, samples / "movie.mp4", start=40)
    streams, duration = render(playback, tmp_path / "out.mkv")
    assert playback.source == "-"
    assert set(streams) == {"video", "audio"}
    assert duration == pytest.approx(20, abs=1.5)


def test_mpeg_ts_sound_survives_the_pipe(samples, tmp_path):
    # HLS segments are MPEG-TS, whose AAC lacks the header Matroska wants up front.
    streams, _ = render(prepare(tmp_path, samples / "movie.ts", start=10), tmp_path / "out.mkv", "-t", "5")
    assert set(streams) == {"video", "audio"}


def test_stream_links_are_resolved_like_pages(monkeypatch, tmp_path):
    # A master playlist lists several qualities, and yt-dlp picks the best of them.
    resolved = ("live channel", None, [("https://cdn.example.com/1080.m3u8", ())])
    monkeypatch.setattr(media, "resolve_page", lambda url, cookies: resolved)
    monkeypatch.setattr(media.prefetch, "accelerate", lambda url, headers: None)
    item = media.Item("video", ("https://example.com/master.m3u8",))
    playback = media.prepare(item, tmp_path)
    assert "https://cdn.example.com/1080.m3u8" in playback.producer
    assert not playback.seekable and "-ss" not in playback.producer
    with pytest.raises(ProjectorError, match="live"):
        media.prepare(item, tmp_path, start=30)


def test_start_past_the_end(samples, tmp_path):
    with pytest.raises(ProjectorError, match="past the end"):
        prepare(tmp_path, samples / "movie.mp4", start=90)


def brightest_pixel(video, seconds):
    command = [
        "ffmpeg", "-nostdin", "-ss", str(seconds), "-i", str(video), "-frames:v", "1",
        "-vf", "signalstats,metadata=print", "-f", "null", "-",
    ]  # fmt: skip
    report = subprocess.run(command, capture_output=True, text=True, check=True).stderr
    return int(report.split("lavfi.signalstats.YMAX=")[1].split()[0])


def test_burned_in_subtitles_follow_the_start_time(samples, tmp_path):
    playback = prepare(tmp_path, samples / "dark.mp4", start=20, subtitles=str(samples / "movie.srt"))
    streams, duration = render(playback, tmp_path / "out.mkv", "-t", "8")
    assert set(streams) == {"video", "audio"}
    assert duration == pytest.approx(8, abs=0.5)

    # The line is shown from 00:20 to 00:25 of the original, so on a black video
    # it is visible one second into this playback and gone after seven.
    assert brightest_pixel(tmp_path / "out.mkv", 1) > 180
    assert brightest_pixel(tmp_path / "out.mkv", 7) < 60


@pytest.mark.parametrize("name", ["song.mp3", "with-cover.mp3"])
def test_audio_gets_a_picture(samples, tmp_path, name):
    streams, duration = render(prepare(tmp_path, samples / name), tmp_path / "out.mkv")
    assert (streams["video"]["width"], streams["video"]["height"]) == (1920, 1080)
    assert "audio" in streams
    assert duration == pytest.approx(3, abs=0.5)


def test_each_pdf_page_becomes_a_slide(samples, tmp_path):
    playback = prepare(tmp_path, samples / "deck.pdf", interval=2)
    assert len(list((tmp_path / "work").glob("frame*.png"))) == 2
    streams, _ = render(playback, tmp_path / "out.mkv", "-t", "4")
    assert (streams["video"]["width"], streams["video"]["height"]) == (1920, 1080)


@pytest.mark.skipif(not shutil.which("libreoffice"), reason="libreoffice is not installed")
def test_office_documents_are_converted(samples, tmp_path):
    document = tmp_path / "notes.odt"
    convert = ["libreoffice", "--headless", "--convert-to", "odt", "--outdir", str(tmp_path)]
    subprocess.run([*convert, str(samples / "notes.txt")], check=True, capture_output=True, timeout=120)
    folder = tmp_path / "work"
    folder.mkdir()
    playback = media.prepare(media.Item("slides", (str(document),)), folder)
    assert playback.title == "notes.odt"
    assert list(folder.glob("frame*.png"))


def test_slides_are_letterboxed_and_silent(samples, tmp_path):
    folder = tmp_path / "work"
    folder.mkdir()
    (item,) = media.plan([str(samples / "tall.jpg"), str(samples / "cover.png")])
    playback = media.prepare(item, folder, interval=2)
    streams, duration = render(playback, tmp_path / "out.mkv", "-t", "6")
    assert not playback.audio and not playback.seekable
    assert set(streams) == {"video"}
    assert (streams["video"]["width"], streams["video"]["height"]) == (1920, 1080)
    assert duration == pytest.approx(6, abs=0.5)
