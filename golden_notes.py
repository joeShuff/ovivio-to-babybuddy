"""Adds each golden moment to Baby Buddy as a note, tagged "Golden Moment"."""

import io
import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import requests
from PIL import Image, ImageOps

from golden_card import sections

log = logging.getLogger(__name__)

TAG = "Golden Moment"
TIMEOUT = 60
WIDTH, GAP = 1600, 16


def note_text(moment: dict) -> str:
    # "Header: text", because Baby Buddy's notes list shows a note without its line breaks
    name = (moment.get("author") or {}).get("fullName")
    parts = [("Added by", name)] if name else []
    return "\n\n".join(f"{header}: {text}" for header, text in parts + sections(moment)) or TAG


def combined_photo(folder: Path) -> Optional[bytes]:
    """Every photo, uncropped, in one picture, because a Baby Buddy note can hold only one image."""
    photos = []
    for file in sorted(folder.glob("[0-9]*.*")):
        try:
            with Image.open(file) as im:
                photos.append(ImageOps.exif_transpose(im).convert("RGB"))
        except OSError:  # a video, or a picture format Pillow can't read
            continue
    if not photos:
        return None

    columns = min(len(photos), 2)
    width = (WIDTH - GAP * (columns - 1)) // columns
    bottoms = [0] * columns
    placed = []
    for photo in photos:
        photo = photo.resize((width, round(photo.height * width / photo.width)), Image.LANCZOS)
        column = bottoms.index(min(bottoms))
        placed.append((photo, (column * (width + GAP), bottoms[column])))
        bottoms[column] += photo.height + GAP

    picture = Image.new("RGB", (WIDTH, max(bottoms) - GAP), "white")
    for photo, position in placed:
        picture.paste(photo, position)
    out = io.BytesIO()
    picture.save(out, "JPEG", quality=88)
    return out.getvalue()


def post_note(cfg: dict, bb_child_id: int, when: datetime, text: str, tag: str,
              photo: Optional[bytes], filename: str) -> int:
    """Add a note to Baby Buddy, unless the same one is already there. Returns its ID."""
    time = when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    url = cfg["babybuddy"]["base_url"].rstrip("/") + "/api/notes/"
    headers = {"Authorization": f"Token {cfg['babybuddy']['token']}"}

    # Look first, in case an earlier run added the note but stopped before recording it
    resp = requests.get(url, headers=headers, timeout=TIMEOUT,
                        params={"child": bb_child_id, "date": time})
    resp.raise_for_status()
    note = next((n for n in resp.json()["results"]
                 if tag in n["tags"] and n["note"] == text), None)
    if note is None:
        resp = requests.post(
            url, headers=headers, timeout=TIMEOUT,
            data={"child": bb_child_id, "time": time, "note": text, "tags": tag},
            files={"image": (filename, photo, "image/jpeg")} if photo else None,
        )
        resp.raise_for_status()
        note = resp.json()
    return note["id"]


def add_note(cfg: dict, bb_child_id: int, folder: Path) -> None:
    """Add the note once. note.json records that it was added, so deleting the note is respected."""
    record = folder / "note.json"
    if record.exists():
        return
    try:
        moment = json.loads((folder / "moment.json").read_text(encoding="utf-8"))
        note_id = post_note(cfg, bb_child_id, datetime.fromisoformat(moment["observationDate"]),
                            note_text(moment), TAG, combined_photo(folder),
                            f"golden-moment-{moment['id']}.jpg")
        record.write_text(json.dumps({"id": note_id}), encoding="utf-8")
        log.info("Added golden moment %s to Baby Buddy", folder.name)
    except Exception as exc:
        log.error("Could not add golden moment %s to Baby Buddy: %s", folder.name, exc)
