"""Draws a picture of a golden moment: a photo with the date, name, activity and notes below."""

import io
import math
import re
from datetime import datetime
from pathlib import Path
from typing import Optional

from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps

FONT = Path(__file__).parent / "fonts" / "Figtree.ttf"
EMOJI_FONT = "/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf"
EMOJI_SIZE = 109  # the only size this bitmap font has

# Saved in each card. Change it when the design changes, and the next sync redraws every card.
DESIGN = "golden-card 2"
SOFTWARE_TAG = 0x0131

WIDTH, HEIGHT, PHOTO_HEIGHT, MARGIN = 1080, 1350, 740, 70
LINE_SPACING = 1.42
GOLD, DARK_GOLD, DARK, GREY = "#e0a82e", "#a87412", "#2b2b2b", "#777777"

EMOJI = re.compile("([\U0001F000-\U0001FAFF\u2600-\u27BF\u2B50\u2B55])")
INVISIBLE = re.compile("[\u200d\ufe0e\ufe0f]")  # emoji joiners and style marks


def font(size: int, weight: int = 400) -> ImageFont.FreeTypeFont:
    f = ImageFont.truetype(str(FONT), size)
    f.set_variation_by_axes([weight])
    return f


def text_width(text: str, f) -> float:
    return sum(f.size * 1.2 if EMOJI.fullmatch(part) else f.getlength(part)
               for part in EMOJI.split(text) if part)


def wrap(text: str, f, width: int) -> list[str]:
    lines = []
    for paragraph in text.splitlines():
        line = ""
        for word in paragraph.split():
            longer = f"{line} {word}".strip()
            if line and text_width(longer, f) > width:
                lines.append(line)
                line = word
            else:
                line = longer
        lines.append(line)
    return lines


def draw_line(im: Image.Image, x: float, y: float, text: str, f, fill: str) -> None:
    draw = ImageDraw.Draw(im)
    for part in EMOJI.split(text):
        if not part:
            continue
        if EMOJI.fullmatch(part):
            glyph = Image.new("RGBA", (136, 128))
            emoji_font = ImageFont.truetype(EMOJI_FONT, EMOJI_SIZE)
            ImageDraw.Draw(glyph).text((0, 0), part, font=emoji_font, embedded_color=True)
            glyph = glyph.resize((round(f.size * 1.15), round(f.size * 1.08)), Image.LANCZOS)
            im.paste(glyph, (round(x), round(y + f.size * 0.08)), glyph)
        else:
            draw.text((x, y), part, font=f, fill=fill)
        x += text_width(part, f)


def draw_title(im: Image.Image, y: int, size: int) -> None:
    """A gold star followed by "Golden Moment"."""
    big = size * 4  # drawn large and shrunk, for smooth edges
    star = Image.new("L", (big, big))
    points = []
    for n in range(10):
        radius = big / 2 * (0.45 if n % 2 else 1)
        angle = n * math.pi / 5
        points.append((big / 2 + radius * math.sin(angle), big / 2 - radius * math.cos(angle)))
    ImageDraw.Draw(star).polygon(points, fill=255)
    star = star.resize((size, size), Image.LANCZOS)
    im.paste(GOLD, (MARGIN, y), star)
    ImageDraw.Draw(im).text((MARGIN + size + 14, y + size / 2), "Golden Moment",
                            font=font(round(size * 0.9), 700), fill=DARK_GOLD, anchor="lm")


def photo_panel(photo: Image.Image) -> Image.Image:
    """Fill the panel, unless that would crop away a lot, as it would for a portrait photo."""
    size = (WIDTH, PHOTO_HEIGHT)
    filled = ImageOps.fit(photo, size, Image.LANCZOS)
    ratio = (photo.width / photo.height) / (WIDTH / PHOTO_HEIGHT)
    if min(ratio, 1 / ratio) > 0.7:
        return filled
    panel = filled.filter(ImageFilter.GaussianBlur(40))
    whole = ImageOps.contain(photo, size, Image.LANCZOS)
    panel.paste(whole, ((WIDTH - whole.width) // 2, (PHOTO_HEIGHT - whole.height) // 2))
    return panel


def first_photo(folder: Path, video_still: Optional[bytes]) -> Optional[Image.Image]:
    sources = sorted(folder.glob("[0-9]*.*")) + ([io.BytesIO(video_still)] if video_still else [])
    for source in sources:
        try:
            with Image.open(source) as im:
                return ImageOps.exif_transpose(im).convert("RGB")
        except OSError:  # a video, or a picture format Pillow can't read
            continue
    return None


def sections(moment: dict) -> list[tuple[str, str]]:
    """The headers and texts the app shows for a moment, leaving out the empty ones."""
    activity = (moment.get("customMontessoriActivity")
                or (moment.get("montessoriActivity") or {}).get("name"))
    found = [("Activity", activity), ("General observation", moment.get("comments"))]
    found += [("Additional observation note", c.get("comments"))
              for c in moment.get("childObservations") or []]
    return [(header, INVISIBLE.sub("", text.strip()))
            for header, text in found if text and text.strip()]


def layout(parts: list[tuple[str, str]], size: int) -> tuple[list[tuple], float]:
    """Place each header and its text. Returns (y, text, font, colour) lines and the height."""
    lines, y = [], 0
    header_font, text_font = font(round(size * 0.76), 600), font(size)
    for header, text in parts:
        if lines:
            y += size * 0.7
        lines.append((y, header, header_font, GREY))
        y += size * 1.2
        for line in wrap(text, text_font, WIDTH - 2 * MARGIN):
            lines.append((y, line, text_font, DARK))
            y += size * LINE_SPACING
    return lines, y


def is_current(card: Path) -> bool:
    """Whether the card exists and was drawn with the current design."""
    try:
        with Image.open(card) as im:
            return im.getexif().get(SOFTWARE_TAG) == DESIGN
    except OSError:
        return False


def make_card(moment: dict, folder: Path, video_still: Optional[bytes] = None) -> None:
    """Write card.jpg to the moment's folder."""
    # astimezone() uses the container's TZ, as the diary sync does
    when = datetime.fromisoformat(moment["observationDate"]).astimezone()
    day = f"{when:%A} {when.day} {when:%B %Y}"
    clock = f"{when.hour % 12 or 12}:{when:%M} {'am' if when.hour < 12 else 'pm'}"
    photo = first_photo(folder, video_still)
    name = (moment.get("author") or {}).get("fullName") or ""
    parts = sections(moment)

    bar = PHOTO_HEIGHT if photo else 0
    top = bar + 254 if photo else 400
    largest = 42 if photo else 60
    for size in range(largest, 41, -2):
        lines, text_height = layout(parts, size)
        if top + text_height <= HEIGHT - 50:
            break
    # Long notes make the white area taller instead of the text small
    height = max(HEIGHT, round(top + text_height + 50))

    im = Image.new("RGB", (WIDTH, height), "white")
    draw = ImageDraw.Draw(im)
    if photo:
        im.paste(photo_panel(photo), (0, 0))
        draw_title(im, bar + 48, 44)
        draw.text((MARGIN, bar + 120), day, font=font(46, 700), fill=DARK)
        draw.text((WIDTH - MARGIN, bar + 124), clock, font=font(42), fill=GREY, anchor="ra")
        draw.text((MARGIN, bar + 182), name, font=font(36), fill=GREY)
    else:
        draw_title(im, 74, 56)
        draw.text((MARGIN, 170), day, font=font(58, 700), fill=DARK)
        draw.text((MARGIN, 246), clock, font=font(46), fill=GREY)
        draw.text((MARGIN, 312), name, font=font(40), fill=GREY)
    draw.rectangle((0, bar, WIDTH, bar + 12), fill=GOLD)
    for y, line, f, fill in lines:
        draw_line(im, MARGIN, top + y, line, f, fill)

    # Date taken, so photo libraries sort the card next to that day's photos
    exif = Image.Exif()
    stamp, offset = f"{when:%Y:%m:%d %H:%M:%S}", f"{when:%z}"
    exif[0x0132] = stamp
    exif[SOFTWARE_TAG] = DESIGN
    exif.get_ifd(0x8769).update({0x9003: stamp, 0x9011: f"{offset[:3]}:{offset[3:5]}"})

    tmp = folder / "card.jpg.tmp"
    im.save(tmp, "JPEG", quality=92, exif=exif)
    tmp.replace(folder / "card.jpg")
