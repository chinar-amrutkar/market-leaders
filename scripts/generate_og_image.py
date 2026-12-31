"""Generate the 1200x630 Open Graph share image for the RS Leaders dashboard.

Dev-only helper: requires Pillow (not needed by the scanner).
Run from the repository root: python scripts/generate_og_image.py
"""

from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

WIDTH, HEIGHT = 1200, 630
BG = "#0b1018"
GLOW = "#173044"
TEXT = "#e7eef7"
MUTED = "#91a3b8"
ACCENT = "#7dd3c7"
LINE = "#263647"

FONT_CANDIDATES = [
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
]
BOLD_CANDIDATES = [
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
]


def load_font(size, bold=False, index=0):
    for path in BOLD_CANDIDATES if bold else FONT_CANDIDATES:
        if Path(path).exists():
            return ImageFont.truetype(path, size)
    return ImageFont.load_default()


def radial_glow(image, cx, cy, radius, colour):
    overlay = Image.new("RGBA", image.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    r, g, b = (int(colour[i : i + 2], 16) for i in (1, 3, 5))
    steps = 48
    for step in range(steps, 0, -1):
        frac = step / steps
        alpha = int(150 * (1 - frac) ** 2)
        x0, y0 = cx - radius * frac, cy - radius * frac
        draw.ellipse([x0, y0, x0 + 2 * radius * frac, y0 + 2 * radius * frac], fill=(r, g, b, alpha))
    return Image.alpha_composite(image.convert("RGBA"), overlay).convert("RGB")


def wrap(draw, text, font, max_width):
    words, lines, current = text.split(), [], ""
    for word in words:
        trial = f"{current} {word}".strip()
        if draw.textlength(trial, font=font) <= max_width:
            current = trial
        else:
            lines.append(current)
            current = word
    if current:
        lines.append(current)
    return lines


def main():
    image = Image.new("RGB", (WIDTH, HEIGHT), BG)
    image = radial_glow(image, 180, -40, 700, GLOW)
    draw = ImageDraw.Draw(image)

    pad = 76
    eyebrow_font = load_font(22, bold=True)
    title_font = load_font(96, bold=True)
    sub_font = load_font(38)
    foot_font = load_font(24)

    draw.text((pad, 150), "RS LEADERS  ·  MARKET CONSOLE", font=eyebrow_font, fill=ACCENT)
    draw.text((pad, 196), "RS Leaders", font=title_font, fill=TEXT)

    y = 330
    for line in wrap(draw, "US-listed stocks at fresh 3-, 6- and 12-month relative-strength highs versus SPY.", sub_font, WIDTH - pad * 2):
        draw.text((pad, y), line, font=sub_font, fill=TEXT)
        y += 50

    draw.line([(pad, 470), (WIDTH - pad, 470)], fill=LINE, width=2)
    draw.text((pad, 500), "Daily relative-strength watchlist for chart review", font=foot_font, fill=MUTED)
    draw.text((pad, 536), "Built by Chinar Amrutkar  ·  chinaramrutkar.com", font=foot_font, fill=MUTED)

    out = Path(__file__).resolve().parent.parent / "og-image.png"
    image.save(out, "PNG", optimize=True)
    print(f"Wrote {out} ({out.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
