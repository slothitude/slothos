"""Generate U-Boot boot logo BMPs for RG35XX H from the SlothOS logo.

Outputs match the panel resolution and BMP format that U-Boot on Allwinner H700
expects: 640x480 24-bit BMP. The logo is letterboxed on a black background.

Inputs:  assets/slothos-logo-original.png (1536x1024)
Outputs: assets/bootlogo-640x480.bmp         — replaces /mnt/p2/bootlogo.bmp
         assets/fastbootlogo-640x480.bmp     — replaces /mnt/p2/fastbootlogo.bmp
"""
from pathlib import Path
from PIL import Image

ROOT = Path(__file__).parent
SRC = ROOT / "slothos-logo-original.png"
assert SRC.exists(), f"missing source: {SRC}"

src = Image.open(SRC).convert("RGB")

def letterbox(img, w, h, bg=(0, 0, 0)):
    out = Image.new("RGB", (w, h), bg)
    scale = min(w / img.width, h / img.height)
    nw, nh = max(1, int(img.width * scale)), max(1, int(img.height * scale))
    scaled = img.resize((nw, nh), Image.LANCZOS)
    out.paste(scaled, ((w - nw) // 2, (h - nh) // 2))
    return out

# Main boot logo — fills the panel (640x480)
boot = letterbox(src, 640, 480)
boot.save(ROOT / "bootlogo-640x480.bmp", format="BMP")
print(f"bootlogo-640x480.bmp: {boot.size}, file size {Path(ROOT / 'bootlogo-640x480.bmp').stat().st_size} bytes")

# Fastboot logo — same format
fast = letterbox(src, 640, 480)
fast.save(ROOT / "fastbootlogo-640x480.bmp", format="BMP")
print(f"fastbootlogo-640x480.bmp: {fast.size}, file size {Path(ROOT / 'fastbootlogo-640x480.bmp').stat().st_size} bytes")

# Sanity: print BMP headers
import struct
for p in ("bootlogo-640x480.bmp", "fastbootlogo-640x480.bmp"):
    with open(ROOT / p, "rb") as f:
        hdr = f.read(54)
    sig = hdr[0:2]
    fsize = struct.unpack("<I", hdr[2:6])[0]
    w = struct.unpack("<i", hdr[18:22])[0]
    h = struct.unpack("<i", hdr[22:26])[0]
    bpp = struct.unpack("<H", hdr[28:30])[0]
    print(f"  {p}: sig={sig} size={fsize} {w}x{h} {bpp}bpp")
