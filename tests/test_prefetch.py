import os
import threading
import time
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

import pytest
from conftest import ffmpeg
from test_media import render

from couchcast import media, prefetch


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    """An encrypted 30 s HLS stream on a local server that answers slowly."""
    folder = tmp_path_factory.mktemp("site")
    (folder / "key.bin").write_bytes(os.urandom(16))
    (folder / "key.info").write_text(f"key.bin\n{folder / 'key.bin'}\n")
    video = ["-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25", "-f", "lavfi", "-i", "sine", "-t", 30]
    ffmpeg(
        *video, "-c:v", "libx264", "-preset", "ultrafast", "-g", 25, "-c:a", "aac",
        "-f", "hls", "-hls_time", 1, "-hls_playlist_type", "vod", "-hls_key_info_file", folder / "key.info",
        folder / "video.m3u8",
    )  # fmt: skip
    load = {"now": 0, "peak": 0}
    lock = threading.Lock()

    class Slow(SimpleHTTPRequestHandler):
        def do_GET(self):
            with lock:
                load["now"] += 1
                load["peak"] = max(load["peak"], load["now"])
            time.sleep(0.2)
            with lock:
                load["now"] -= 1
            super().do_GET()

        def log_message(self, *arguments):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(Slow, directory=str(folder)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}", folder, load
    server.shutdown()


def test_segments_are_fetched_in_parallel_and_still_decrypt_and_seek(site, monkeypatch, tmp_path):
    base, _, load = site
    resolved = ("clip", 30.0, [(f"{base}/video.m3u8", ())])
    monkeypatch.setattr(media, "resolve_page", lambda url, cookies: resolved)
    playback = media.prepare(media.Item("video", (f"{base}/video.m3u8",)), tmp_path, start=20)
    try:
        assert len(playback.helpers) == 1
        streams, duration = render(playback, tmp_path / "out.mkv")
        assert set(streams) == {"video", "audio"}
        assert duration == pytest.approx(10, abs=1.5)
        assert load["peak"] >= 4
    finally:
        for helper in playback.helpers:
            helper.close()


def test_live_and_missing_playlists_are_left_to_ffmpeg(site):
    base, folder, _ = site
    live = (folder / "video.m3u8").read_text().replace("#EXT-X-ENDLIST", "")
    (folder / "live.m3u8").write_text(live)
    assert prefetch.accelerate(f"{base}/live.m3u8", {}) is None
    assert prefetch.accelerate(f"{base}/missing.m3u8", {}) is None
    assert prefetch.accelerate(f"{base}/movie.mp4", {}) is None
