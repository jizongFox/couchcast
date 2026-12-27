import subprocess

import pytest


def ffmpeg(*arguments):
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", *map(str, arguments)], check=True)


@pytest.fixture(scope="session")
def samples(tmp_path_factory):
    """Small generated inputs: a video with sound, a song with and without cover art, pictures."""
    folder = tmp_path_factory.mktemp("samples")
    video = ["-f", "lavfi", "-i", "testsrc2=size=640x360:rate=25", "-f", "lavfi", "-i", "sine"]
    ffmpeg(*video, "-t", 60, "-c:v", "libx264", "-preset", "ultrafast", "-g", 25, "-c:a", "aac", folder / "movie.mp4")  # fmt: skip
    ffmpeg("-i", folder / "movie.mp4", "-c", "copy", folder / "movie.ts")
    dark = ["-f", "lavfi", "-i", "color=black:size=640x360:rate=25", "-f", "lavfi", "-i", "sine"]
    ffmpeg(*dark, "-t", 60, "-c:v", "libx264", "-preset", "ultrafast", "-g", 25, "-c:a", "aac", folder / "dark.mp4")  # fmt: skip
    ffmpeg("-f", "lavfi", "-i", "sine", "-t", 3, folder / "song.mp3")
    ffmpeg("-f", "lavfi", "-i", "color=red:size=300x300", "-frames:v", 1, folder / "cover.png")
    ffmpeg(
        "-i", folder / "song.mp3", "-i", folder / "cover.png", "-map", "0:a", "-map", "1:v",
        "-c:a", "copy", "-disposition:v", "attached_pic", folder / "with-cover.mp3",
    )  # fmt: skip
    ffmpeg("-f", "lavfi", "-i", "color=blue:size=800x1200", "-frames:v", 1, folder / "tall.jpg")
    (folder / "movie.srt").write_text("1\n00:00:20,000 --> 00:00:25,000\n字幕测试 Subtitle\n")
    write_pdf(folder / "deck.pdf", pages=2)
    (folder / "notes.txt").write_text("projector 文档测试\n")
    return folder


def write_pdf(path, pages):
    """A minimal PDF with empty pages."""
    kids = " ".join(f"{3 + index} 0 R" for index in range(pages))
    objects = ["<< /Type /Catalog /Pages 2 0 R >>", f"<< /Type /Pages /Kids [{kids}] /Count {pages} >>"]
    objects += ["<< /Type /Page /Parent 2 0 R /MediaBox [0 0 400 300] >>"] * pages
    data, offsets = b"%PDF-1.4\n", []
    for number, body in enumerate(objects, 1):
        offsets.append(len(data))
        data += f"{number} 0 obj\n{body}\nendobj\n".encode()
    table = f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n"
    table += "".join(f"{offset:010d} 00000 n \n" for offset in offsets)
    trailer = f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{len(data)}\n%%EOF\n"
    path.write_bytes(data + (table + trailer).encode())
