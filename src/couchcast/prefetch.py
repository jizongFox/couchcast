"""Fetch the segments of a finite HLS stream over several connections.

Some hosts give each connection less than the video needs, and ffmpeg reads one
segment at a time. So ffmpeg is given a local copy of the playlist, and the
segments after the one it asks for are downloaded in parallel. Decryption and
seeking stay with ffmpeg.
"""

import re
import threading
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import PurePosixPath
from urllib.parse import urljoin, urlparse

CONNECTIONS = 8
AHEAD = 16  # segments


def accelerate(url: str, headers: dict) -> "Prefetcher | None":
    """Serve url through a Prefetcher, if it is a finite HLS media playlist."""
    if not urlparse(url).path.lower().endswith(".m3u8"):
        return None
    try:
        text = _fetch(url, headers).decode()
    except (OSError, UnicodeDecodeError):
        return None  # ffmpeg will report what is wrong
    finite = "#EXT-X-ENDLIST" in text
    if not finite or "#EXT-X-STREAM-INF" in text or "#EXT-X-BYTERANGE" in text:
        return None
    return Prefetcher(url, text, headers)


def _fetch(url: str, headers: dict, tries: int = 3) -> bytes:
    for attempt in range(1, tries + 1):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=15) as response:
                return response.read()
        except OSError:
            if attempt == tries:
                raise


class Prefetcher:
    def __init__(self, url: str, text: str, headers: dict):
        self._headers = headers
        self._segments: list[str] = []
        lines = []
        for line in text.splitlines():
            if line.startswith(("#EXT-X-KEY", "#EXT-X-MAP")):
                line = re.sub(r'URI="([^"]*)"', lambda found: f'URI="{urljoin(url, found[1])}"', line)
            elif line.strip() and not line.startswith("#"):
                segment = urljoin(url, line.strip())
                line = f"{len(self._segments)}{PurePosixPath(urlparse(segment).path).suffix or '.ts'}"
                self._segments.append(segment)
            lines.append(line)
        self._playlist = ("\n".join(lines) + "\n").encode()
        self._pool = ThreadPoolExecutor(CONNECTIONS)
        self._fetches = {}
        self._last, self._width = None, 1
        self._lock = threading.Lock()
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(self))
        self._server.daemon_threads = True
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self._server.server_port}/index.m3u8"

    def read(self, name: str) -> bytes:
        if name == "index.m3u8":
            return self._playlist
        index = int(name.partition(".")[0])
        if not 0 <= index < len(self._segments):
            raise ValueError(name)
        with self._lock:
            # ffmpeg looks at the first segment and then jumps to the start time, so a
            # jump starts with a few segments and widens as ffmpeg reads on.
            self._width = min(AHEAD, self._width * 2) if index - 1 == self._last else 4
            self._last = index
            window = range(index, min(index + self._width, len(self._segments)))
            for ahead in window:
                if ahead not in self._fetches:
                    self._fetches[ahead] = self._pool.submit(_fetch, self._segments[ahead], self._headers)
            # Forget what has been played, and what was queued before a jump.
            for stale in [i for i in self._fetches if i not in window]:
                self._fetches.pop(stale).cancel()
            wanted = self._fetches[index]
        try:
            return wanted.result()
        except OSError:
            with self._lock:
                self._fetches.pop(index, None)  # try again on the next request
            raise

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._pool.shutdown(wait=False, cancel_futures=True)


def _handler(prefetcher: Prefetcher):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            try:
                data = prefetcher.read(self.path.lstrip("/"))
            except ValueError:
                return self.send_error(404)
            except OSError:
                return self.send_error(502)
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass  # ffmpeg closed the connection, for example to seek

        def log_message(self, *arguments):
            pass

    return Handler
