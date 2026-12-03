"""Generate two small PNG fixtures using only the Python standard library."""
from pathlib import Path
import struct
import zlib


def png(path, width, height, sky, ground):
    def chunk(kind, data):
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data)))
    rows = b"".join(b"\x00" + bytes(sky if y < height * 2 // 3 else ground) * width
                    for y in range(height))
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(
        ">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


if __name__ == "__main__":
    root = Path(__file__).parent / "media"
    root.mkdir(exist_ok=True)
    for name, width, height, sky, ground in [
        ("morning view.png", 640, 360, (112, 188, 235), (64, 132, 94)),
        ("evening view.png", 360, 640, (235, 150, 110), (72, 75, 114)),
    ]:
        target = root / name
        if not target.exists():
            png(target, width, height, sky, ground)
