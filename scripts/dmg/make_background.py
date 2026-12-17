"""Draws the disk image's window background (and its Retina twin): an arrow
from the app to the Applications folder, with one line of instructions.
Run once after a change and commit the PNGs: python make_background.py
(needs Pillow). dmg_settings.py places the icons to match."""
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont

W, H = 640, 400
APP_X, APPS_X, ICON_Y = 160, 480, 175      # icon centers, in points; dmg_settings.py uses the same
FONT = "/System/Library/Fonts/SFNS.ttf"
here = Path(__file__).parent


def draw(scale: int) -> Image.Image:
    s = scale
    img = Image.new("RGB", (W * s, H * s), (244, 246, 250))
    d = ImageDraw.Draw(img)
    # A mid-tone band behind the icons: the Finder draws their names black in light mode
    # and white in dark mode, and both read on it.
    d.rounded_rectangle((40 * s, 80 * s, (W - 40) * s, 280 * s), radius=24 * s, fill=(132, 150, 180))
    # The arrow: a shaft and a head, between the two icons.
    y = ICON_Y * s
    x0, x1 = (APP_X + 82) * s, (APPS_X - 82) * s
    blue = (255, 255, 255)
    d.line((x0, y, x1 - 14 * s, y), fill=blue, width=6 * s)
    d.polygon([(x1, y), (x1 - 22 * s, y - 15 * s), (x1 - 22 * s, y + 15 * s)], fill=blue)
    big = ImageFont.truetype(FONT, 22 * s)
    big.set_variation_by_name("Semibold")
    small = ImageFont.truetype(FONT, 15 * s)
    for text, font, ty, color in [
        ("Drag YMCA Booker into Applications", big, 312, (17, 24, 39)),
        ("Then open it from your Applications folder.", small, 346, (75, 85, 99)),
    ]:
        w = d.textlength(text, font=font)
        d.text(((W * s - w) / 2, ty * s), text, font=font, fill=color)
    return img


draw(1).save(here / "background.png")
draw(2).save(here / "background@2x.png")
print("wrote", here / "background.png", here / "background@2x.png")
