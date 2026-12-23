"""
Downloads Ovivio golden moments (text, photos and videos) to the data folder.

Uses the same API calls as the Ovivio parent app (Android 3.1.1), where a golden
moment is called an "observation". The token in the diary email is not allowed to
read these, so this logs in with the parent's email and password.
"""

import json
import logging
import mimetypes
import os
import re
import subprocess
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

import requests

from golden_card import is_current, make_card
from golden_notes import add_note

log = logging.getLogger(__name__)

API = "https://api.workspace.uk.ovivio.com"
PAGE_SIZE = 10
TIMEOUT = 60

# The "groups" the app asks for. The API leaves out anything not listed.
CHILD_GROUPS = ["child.nursery", "nursery"]
LIST_GROUPS = ["observation.media", "medium", "childObservation", "observation.childObservations"]
DETAIL_GROUPS = [
    "observation.childObservations", "childObservation", "childObservation.nextSteps",
    "childObservation.nextMontessoriActivities", "childObservation.linkToFrameworks",
    "childObservation.linkToNextSteps", "nextMontessoriActivity",
    "nextMontessoriActivity.montessoriActivity", "montessoriActivity", "nextStep",
    "nextStep.frameworkAreas", "observation.author", "user.details", "user",
    "observation.montessoriActivity", "observation.media", "medium",
    "childObservation.frameworkEvents", "framework", "frameworkArea",
    "frameworkArea.framework", "frameworkCategory", "frameworkCategory.group",
    "frameworkGroup", "frameworkGroup.area", "frameworkItem", "frameworkItem.category",
    "observationItem.progressLevel", "frameworkProgressLevel",
    "childObservation.userLike", "childObservation.child", "childObservation.counter",
]


def groups(names: list) -> list:
    return [("groups[]", f"read:{name}") for name in names]


class Ovivio:
    def __init__(self) -> None:
        self.http = requests.Session()
        self.http.headers.update({
            "X-Blossom-Origin": "ParentApp",
            "X-Blossom-PA-Version": "3.1.1",
        })
        self.token = None

    def login(self, email: str, password: str) -> None:
        resp = self.http.post(
            f"{API}/auth/login",
            json={"identifier": email, "password": password, "passwordAsToken": False},
            headers={"Accept": "application/json"},
            timeout=TIMEOUT,
        )
        resp.raise_for_status()
        body = resp.json()
        self.token = (body.get("data") or body)["token"]

    def get(self, path: str, params: list, subdomain: str = None) -> dict:
        headers = {
            "Accept": "application/blossom+json",
            "Authorization": f"Bearer {self.token}",
        }
        if subdomain:
            headers["X-Blossom-Subdomain"] = subdomain
        resp = self.http.get(f"{API}/{path}", params=params, headers=headers, timeout=TIMEOUT)
        resp.raise_for_status()
        return resp.json()

    def children(self) -> list:
        return rows(self.get("v2/children", groups(CHILD_GROUPS)))

    def moments(self, child_id, subdomain):
        """Yield every golden moment for a child, newest first."""
        page, seen = 1, set()
        while True:
            params = groups(LIST_GROUPS) + [
                ("page", page),
                ("order[observationDate]", "DESC"),
                ("itemsPerPage", PAGE_SIZE),
            ]
            batch = rows(self.get(f"v2/children/{child_id}/observations", params, subdomain))
            new = [m for m in batch if m["id"] not in seen]
            seen.update(m["id"] for m in new)
            yield from new
            # "not new" stops a loop if the server ever ignores the page number
            if len(batch) < PAGE_SIZE or not new:
                return
            page += 1

    def moment(self, child_id, moment_id, subdomain) -> dict:
        params = [("id[]", moment_id)] + groups(DETAIL_GROUPS)
        found = rows(self.get(f"v2/children/{child_id}/observations", params, subdomain))
        return next(m for m in found if m["id"] == moment_id)

    def fetch(self, url: str) -> requests.Response:
        # Video stills need the token; photos and videos don't. Only ever offer it to Ovivio itself.
        resp = requests.get(url, stream=True, timeout=TIMEOUT)
        if resp.status_code in (401, 403) and is_ovivio(url):
            resp.close()
            resp = requests.get(url, stream=True, timeout=TIMEOUT,
                                headers={"Authorization": f"Bearer {self.token}"})
        return resp

    def download(self, url: str, dest_stem: Path, mime: str) -> Path:
        with self.fetch(url) as resp:
            resp.raise_for_status()
            kind = resp.headers.get("Content-Type", "").split(";")[0]
            if not kind.startswith(("image/", "video/")):
                kind = mime or ""
            ext = mimetypes.guess_extension(kind) or Path(urlparse(url).path).suffix or ".bin"
            dest = dest_stem.with_name(dest_stem.name + ext)
            with dest.open("wb") as f:
                for chunk in resp.iter_content(1 << 16):
                    f.write(chunk)
        return dest


def rows(body) -> list:
    data = body.get("data", []) if isinstance(body, dict) else body
    return data if isinstance(data, list) else [data]


def is_ovivio(url: str) -> bool:
    parsed = urlparse(url)
    return parsed.scheme == "https" and (parsed.hostname or "").endswith(".ovivio.com")


def safe(value) -> str:
    return re.sub(r"[^A-Za-z0-9-]", "_", str(value))


def media_url(item: dict):
    """Videos have a converted copy, which is the one the app plays and saves."""
    return (item.get("videoEncoded") or {}).get("url") or item.get("url")


def save_moment(api: Ovivio, child_id, moment_id, subdomain, folder: Path) -> int:
    moment = api.moment(child_id, moment_id, subdomain)
    folder.mkdir(parents=True, exist_ok=True)
    count = 0
    for n, item in enumerate(moment.get("media") or [], 1):
        url = media_url(item)
        if url:
            mime = "video/mp4" if item.get("videoEncoded") else item.get("mimeType")
            api.download(url, folder / f"{n:02d}", mime)
            count += 1
    # Written last: moment.json marks the folder as complete, so a failed run is retried.
    tmp = folder / "moment.json.tmp"
    tmp.write_text(json.dumps(moment, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(folder / "moment.json")
    return count


def add_card(api: Ovivio, summary: dict, folder: Path) -> None:
    """Draw card.jpg if it is missing or has an old design. A failure is logged and tried again on the next run."""
    if is_current(folder / "card.jpg"):
        return
    try:
        moment = json.loads((folder / "moment.json").read_text(encoding="utf-8"))
        media = summary.get("media") or []
        still = None
        if media and not any((m.get("mimeType") or "").startswith("image/") for m in media):
            url = next((m["videoThumbnail"]["url"] for m in media if m.get("videoThumbnail")), None)
            if url:
                with api.fetch(url) as resp:
                    resp.raise_for_status()
                    still = resp.content
        make_card(moment, folder, still)
    except Exception as exc:
        log.error("Could not draw the card for golden moment %s: %s", summary["id"], type(exc).__name__)


def set_dates(folder: Path) -> None:
    """Set the date of every photo and video to the moment's date, without re-encoding them."""
    try:
        moment = json.loads((folder / "moment.json").read_text(encoding="utf-8"))
        # astimezone() uses the container's TZ, as the diary sync does
        when = datetime.fromisoformat(moment["observationDate"]).astimezone()
        # A dated file's modified time matches the moment, so it is skipped next time
        todo = [f for f in folder.iterdir()
                if f.suffix not in (".json", ".tmp") and int(f.stat().st_mtime) != int(when.timestamp())]
        stamp = when.strftime("%Y:%m:%d %H:%M:%S")
        offset = when.isoformat()[-6:]
        for file in todo:
            if (mimetypes.guess_type(file.name)[0] or "").startswith("video/"):
                # Video dates are stored in UTC; the Keys tag also keeps the time zone
                tags = ["-api", "QuickTimeUTC=1", "-Keys:CreationDate=" + stamp + offset]
                tags += [f"-QuickTime:{tag}={stamp}{offset}" for tag in (
                    "CreateDate", "ModifyDate", "TrackCreateDate", "TrackModifyDate",
                    "MediaCreateDate", "MediaModifyDate")]
            else:
                tags = [f"-EXIF:{tag}={stamp}" for tag in ("DateTimeOriginal", "CreateDate", "ModifyDate")]
                tags += [f"-EXIF:{tag}={offset}" for tag in (
                    "OffsetTimeOriginal", "OffsetTimeDigitized", "OffsetTime")]
            subprocess.run(["exiftool", "-q", "-m", "-overwrite_original", *tags, str(file)],
                           check=True, capture_output=True, timeout=120)
            os.utime(file, (when.timestamp(), when.timestamp()))
    except Exception as exc:
        log.error("Could not set the dates in %s: %s", folder.name, type(exc).__name__)


def sync_golden_moments(cfg: dict, data_dir: Path) -> tuple[int, int]:
    """Save every new golden moment. Returns (saved, failed)."""
    api = Ovivio()
    api.login(cfg["ovivio"]["email"], cfg["ovivio"]["password"])
    wanted = {str(child_id): bb_id for child_id, bb_id in cfg.get("child_map", {}).items()}

    saved = failed = 0
    for child in api.children():
        child_id = child["id"]
        if str(child_id) not in wanted:
            continue
        subdomain = (child.get("nursery") or {}).get("subdomain")
        for summary in api.moments(child_id, subdomain):
            day = safe(str(summary.get("observationDate") or "undated")[:10])
            folder = data_dir / "golden_moments" / safe(child_id) / f"{day}_{safe(summary['id'])}"
            if (folder / "moment.json").exists():
                add_card(api, summary, folder)
                set_dates(folder)
                add_note(cfg, wanted[str(child_id)], folder)
                continue
            try:
                files = save_moment(api, child_id, summary["id"], subdomain, folder)
            except (requests.RequestException, OSError, StopIteration) as exc:
                failed += 1
                log.error("Could not save golden moment %s: %s", summary["id"], type(exc).__name__)
                continue
            add_card(api, summary, folder)
            set_dates(folder)
            add_note(cfg, wanted[str(child_id)], folder)
            saved += 1
            log.info("Saved golden moment %s (%d media files)", folder.name, files)
    log.info("Golden moments: %d new, %d failed", saved, failed)
    return saved, failed
