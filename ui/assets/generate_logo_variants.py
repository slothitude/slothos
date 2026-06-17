"""Generate SlothOS logo variants for boot screen + UI icons.

Inputs:  assets/slothos-logo-original.png (1536x1024 RGB)
Outputs: assets/bootlogo.png      — 480x320 centered on black, for boot panel
         assets/icon-256.png       — 256x256 letterboxed, Godot project icon
         assets/icon-128.png       — 128x128 letterboxed, UI header
         assets/icon-64.png        — 64x64 letterboxed, small UI uses
         assets/banner-640.png     — 640x480 splash with logo centered
"""
from pathlib import Path
from PIL import Image

ROOT = Path(__file__).parent
SRC = ROOT / "slothos-logo-original.png"

assert SRC.exists(), f"missing source: {SRC}"

src = Image.open(SRC).convert("RGBA")
sw, sh = src.size  # 1536x1024
print(f"source: {sw}x{sh}")


def letterbox(img: Image.Image, target_w: int, target_h: int, bg=(0, 0, 0, 255)) -> Image.Image:
    """Scale image to fit inside target_w x target_h, pad with bg."""
    out = Image.new("RGBA", (target_w, target_h), bg)
    scale = min(target_w / img.width, target_h / img.height)
    new_w = max(1, int(img.width * scale))
    new_h = max(1, int(img.height * scale))
    scaled = img.resize((new_w, new_h), Image.LANCZOS)
    out.alpha_composite(scaled, ((target_w - new_w) // 2, (target_h - new_h) // 2))
    return out


# bootlogo — fits in 480x320 on boot screen
boot = letterbox(src, 480, 320)
boot.convert("RGB").save(ROOT / "bootlogo.png", optimize=True)
print(f"bootlogo.png: {boot.size}")

# Square icons (letterboxed)
for sz in (256, 128, 64):
    icon = letterbox(src, sz, sz)
    icon.convert("RGBA").save(ROOT / f"icon-{sz}.png", optimize=True)
    print(f"icon-{sz}.png: {icon.size}")

# Full-screen splash 640x480 with logo centered (top third)
splash = Image.new("RGBA", (640, 480), (0, 0, 0, 255))
logo_w, logo_h = 400, 266  # 3:2 of 400 wide
scaled = src.resize((logo_w, logo_h), Image.LANCZOS)
splash.alpha_composite(scaled, ((640 - logo_w) // 2, 60))
splash.convert("RGB").save(ROOT / "banner-640.png", optimize=True)
print(f"banner-640.png: 640x480")

print("\nAll variants generated:")
for p in sorted(ROOT.glob("*.png")):
    if p.name != "slothos-logo-original.png":
        print(f"  {p.name:25s}  {p.stat().st_size:>7d} bytes")
