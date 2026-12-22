"""Draws a picture of a golden moment: a photo with the date, time and comment below."""

import io
import re
from datetime import datetime
from pathlib import Path
from typing import Optional

from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps

FONT = Path(__file__).parent / "fonts" / "Figtree.ttf"
EMOJI_FONT = "/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf"
EMOJI_SIZE = 109  # the only size this bitmap font has

WIDTH, HEIGHT, PHOTO_HEIGHT, MARGIN = 1080, 1350, 740, 70
LINE_SPACING = 1.42
GOLD, DARK, GREY = "#e0a82e", "#2b2b2b", "#777777"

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


def draw_line(im: Image.Image, x: float, y: float, text: str, f) -> None:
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
            draw.text((x, y), part, font=f, fill=DARK)
        x += text_width(part, f)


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


def comment(moment: dict) -> str:
    """The note about the activity, then the note about this child. Usually only one is set."""
    notes = [moment.get("comments")]
    notes += [c.get("comments") for c in moment.get("childObservations") or []]
    return INVISIBLE.sub("", "\n\n".join(n.strip() for n in notes if n and n.strip()))


def make_card(moment: dict, folder: Path, video_still: Optional[bytes] = None) -> None:
    """Write card.jpg to the moment's folder."""
    # astimezone() uses the container's TZ, as the diary sync does
    when = datetime.fromisoformat(moment["observationDate"]).astimezone()
    day = f"{when:%A} {when.day} {when:%B %Y}"
    clock = f"{when.hour % 12 or 12}:{when:%M} {'am' if when.hour < 12 else 'pm'}"
    photo = first_photo(folder, video_still)
    text = comment(moment)

    bar = PHOTO_HEIGHT if photo else 0
    top = bar + 132 if photo else 250
    largest = 42 if photo else 60
    for size in range(largest, 25, -2):
        f = font(size)
        lines = wrap(text, f, WIDTH - 2 * MARGIN)
        step = size * LINE_SPACING
        if top + len(lines) * step <= HEIGHT - 50:
            break
    # A very long comment makes the card taller instead of the text tiny
    height = max(HEIGHT, round(top + len(lines) * step + 50))

    im = Image.new("RGB", (WIDTH, height), "white")
    draw = ImageDraw.Draw(im)
    if photo:
        im.paste(photo_panel(photo), (0, 0))
        draw.text((MARGIN, bar + 50), day, font=font(46, 700), fill=DARK)
        draw.text((WIDTH - MARGIN, bar + 54), clock, font=font(42), fill=GREY, anchor="ra")
    else:
        draw.text((MARGIN, 80), day, font=font(58, 700), fill=DARK)
        draw.text((MARGIN, 156), clock, font=font(46), fill=GREY)
    draw.rectangle((0, bar, WIDTH, bar + 12), fill=GOLD)
    for n, line in enumerate(lines):
        draw_line(im, MARGIN, top + n * step, line, f)

    # Date taken, so photo libraries sort the card next to that day's photos
    exif = Image.Exif()
    stamp, offset = f"{when:%Y:%m:%d %H:%M:%S}", f"{when:%z}"
    exif[0x0132] = stamp
    exif.get_ifd(0x8769).update({0x9003: stamp, 0x9011: f"{offset[:3]}:{offset[3:5]}"})

    tmp = folder / "card.jpg.tmp"
    im.save(tmp, "JPEG", quality=92, exif=exif)
    tmp.replace(folder / "card.jpg")
