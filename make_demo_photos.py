"""Generate three MIT-licensed procedural PNGs for the offline walkthrough."""
from pathlib import Path
from struct import pack
import zlib


def chunk(kind, data):
    return pack(">I", len(data)) + kind + data + pack(">I", zlib.crc32(kind + data))


def photo(palette):
    width = height = 320
    pixels = bytearray()
    for y in range(height):
        pixels.append(0)
        for x in range(width):
            index = 2 if (x - 213) ** 2 + (y - 90) ** 2 < 37 ** 2 else int(y > 167 + x // 4)
            pixels.extend(palette[index])
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", pack(">IIBBBBB",width,height,8,2,0,0,0))
            + chunk(b"IDAT",zlib.compress(pixels)) + chunk(b"IEND",b""))


if __name__ == "__main__":
    root = Path("outputs/demo-photos")
    root.mkdir(parents=True,exist_ok=True)
    for index, colors in enumerate((
        ((225,202,174),(128,146,123),(247,220,146)),
        ((217,174,161),(118,135,130),(242,213,164)),
        ((209,197,173),(171,131,102),(248,226,179)),
    ),1):
        target = root / f"procedural-memory-{index}.png"
        if not target.exists():
            target.write_bytes(photo(colors))
