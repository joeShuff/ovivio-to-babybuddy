#!/usr/bin/env python3
"""
ovivio-to-babybuddy sync script.

Watches an IMAP inbox for the daily Ovivio diary notification email.
When the email arrives, extracts the date and auth token from the diary
link, fetches the diary from the Ovivio API, and imports records into
Baby Buddy. No long-lived Ovivio token needed — each email carries its own.

If an Ovivio login is configured, once a day it also downloads new golden moments
and adds new accidents, reports and absences to Baby Buddy as notes.
"""

import base64
import email
import imaplib
import json
import logging
import os
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, urlparse

import apprise
import requests
import yaml

from golden_moments import sync_golden_moments
from golden_notes import post_note
from nursery_notes import sync_nursery_notes

# ── Logging ──────────────────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger(__name__)

# ── Config ───────────────────────────────────────────────────────────────────

CONFIG_PATH = Path(os.environ.get("CONFIG_PATH", "/config/config.yaml"))
DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))


def load_config() -> dict:
    if not CONFIG_PATH.exists():
        log.error("Config file not found at %s", CONFIG_PATH)
        sys.exit(1)
    with CONFIG_PATH.open() as f:
        return yaml.safe_load(f)


# ── Notifications ─────────────────────────────────────────────────────────────

def notify(cfg: dict, title: str, body: str) -> None:
    urls = cfg.get("apprise_urls", [])
    if not urls:
        return
    ap = apprise.Apprise()
    for url in urls:
        ap.add(url)
    ap.notify(title=title, body=body)


# ── IMAP email watching ───────────────────────────────────────────────────────

# Regex to find the diary URL in the email body
DIARY_URL_RE = re.compile(
    r'https://[^"\'>\s]*ovivio\.com/my-daily-diary\?[^"\'>\s]+'
)


def extract_diary_link(raw_email: bytes) -> Optional[str]:
    """Parse a raw email and return the Ovivio diary URL, or None."""
    msg = email.message_from_bytes(raw_email)

    for part in msg.walk():
        ct = part.get_content_type()
        if ct not in ("text/html", "text/plain"):
            continue

        payload = part.get_payload(decode=True)
        if not payload:
            continue

        charset = part.get_content_charset() or "utf-8"
        try:
            text = payload.decode(charset, errors="replace")
        except Exception:
            text = payload.decode("utf-8", errors="replace")

        # quoted-printable sometimes splits URLs across lines
        text = text.replace("=\n", "").replace("=3D", "=").replace("\r\n", "")

        match = DIARY_URL_RE.search(text)
        if match:
            return match.group(0)

    return None


def parse_diary_url(url: str) -> tuple[Optional[date], Optional[str]]:
    """Extract (diary_date, bearer_token) from the Ovivio diary URL."""
    parsed = urlparse(url)
    qs = parse_qs(parsed.query)

    date_str = qs.get("date", [None])[0]
    token = qs.get("t", [None])[0]

    if not date_str or not token:
        return None, None

    try:
        diary_date = date.fromisoformat(date_str)
    except ValueError:
        return None, None

    # The t= param is base64(JWT) — decode to get the raw JWT bearer token
    try:
        padded = token + "=" * (4 - len(token) % 4)
        raw_jwt = base64.b64decode(padded).decode("utf-8")
    except Exception:
        raw_jwt = token  # use as-is if decoding fails

    return diary_date, raw_jwt


def check_inbox(cfg: dict) -> list[tuple[date, str]]:
    """
    Connect to IMAP, find unread Ovivio diary emails, mark them read,
    and return a list of (diary_date, token) tuples.
    """
    imap_cfg = cfg["imap"]
    host = imap_cfg["host"]
    port = int(imap_cfg.get("port", 993))
    username = imap_cfg["username"]
    password = imap_cfg["password"]
    folder = imap_cfg.get("folder", "INBOX")

    results = []

    try:
        imap = imaplib.IMAP4_SSL(host, port)
        imap.login(username, password)
        imap.select(f'"{folder}"')

        _, data = imap.search(None, "UNSEEN")
        uids = data[0].split()

        if not uids:
            imap.logout()
            return []

        log.info("Found %d unread Ovivio email(s)", len(uids))

        for uid in uids:
            _, msg_data = imap.fetch(uid, "(RFC822)")
            raw = msg_data[0][1]

            # Mark as read regardless of outcome so we don't reprocess
            imap.store(uid, "+FLAGS", "\\Seen")

            url = extract_diary_link(raw)
            if not url:
                log.warning("Could not find diary URL in email uid=%s", uid.decode())
                continue

            diary_date, token = parse_diary_url(url)
            if not diary_date or not token:
                log.warning("Could not parse date/token from URL: %s", url[:80])
                continue

            log.info("Diary email found for %s", diary_date)
            results.append((diary_date, token))

        imap.logout()

    except imaplib.IMAP4.error as exc:
        log.error("IMAP error: %s", exc)
        notify(cfg, "⚠️ IMAP error", f"Could not connect to mailbox: {exc}")

    return results


# ── Ovivio API ────────────────────────────────────────────────────────────────

OVIVIO_DIARY_URL = "https://api.workspace.uk.ovivio.com/my-daily-diary"


def fetch_diary(ovivio_child_id: int, for_date: date, token: str) -> Optional[dict]:
    """Fetch diary from Ovivio using the token extracted from the email."""
    params = {
        "from": f"{for_date.isoformat()}T00:00:00.000Z",
        "to":   f"{for_date.isoformat()}T23:59:59.999Z",
    }
    headers = {"Authorization": f"Bearer {token}"}
    try:
        resp = requests.get(OVIVIO_DIARY_URL, headers=headers, params=params, timeout=30)
    except requests.RequestException as exc:
        log.error("Network error fetching Ovivio diary: %s", exc)
        return None

    if resp.status_code == 401:
        log.error("Ovivio returned 401 — email token may have expired")
        return None

    if resp.status_code == 404:
        log.info("No diary entry for %s (404)", for_date)
        return None

    if not resp.ok:
        log.warning("Ovivio returned %s: %s", resp.status_code, resp.text[:200])
        return None

    data = resp.json()
    child_data = _extract_child_data(data, ovivio_child_id)
    if child_data is None:
        log.info("Child %s not found in diary response for %s", ovivio_child_id, for_date)
        return None

    records = child_data.get("records", [])
    if not records:
        log.info("Diary present but empty for child %s on %s", ovivio_child_id, for_date)
        return None

    # Normalise to the envelope format the rest of the script expects
    return {"data": child_data}


def _extract_child_data(response: dict, ovivio_child_id: int) -> Optional[dict]:
    """Pull out the child-specific diary block from whatever shape the API returns."""
    data = response.get("data")

    # Shape 1: {"data": {"child": {"id": ...}, "records": [...]}}  (single child)
    if isinstance(data, dict):
        child = data.get("child", {})
        if child.get("id") == ovivio_child_id:
            return data
        # Maybe the API wraps a list under "data"
        if isinstance(data.get("children"), list):
            for entry in data["children"]:
                if entry.get("child", {}).get("id") == ovivio_child_id:
                    return entry

    # Shape 2: {"data": [{...}, {...}]}  (list of children)
    if isinstance(data, list):
        for entry in data:
            if entry.get("child", {}).get("id") == ovivio_child_id:
                return entry

    # Shape 3: top-level list (no "data" wrapper)
    if isinstance(response, list):
        for entry in response:
            if entry.get("child", {}).get("id") == ovivio_child_id:
                return entry

    # Fallback: if there's only one child in the response and no ID mismatch
    # (e.g. the endpoint is already scoped to the authenticated child)
    if isinstance(data, dict) and "records" in data:
        log.debug("Could not match child ID %s; using sole child block from response", ovivio_child_id)
        return data

    return None


# ── Baby Buddy API ────────────────────────────────────────────────────────────

def bb_post(cfg: dict, endpoint: str, payload: dict) -> bool:
    """POST to Baby Buddy. Returns True on success."""
    base = cfg["babybuddy"]["base_url"].rstrip("/")
    url = f"{base}/api/{endpoint}/"
    headers = {
        "Authorization": f"Token {cfg['babybuddy']['token']}",
        "Content-Type": "application/json",
    }
    try:
        resp = requests.post(url, headers=headers, json=payload, timeout=30)
    except requests.RequestException as exc:
        log.error("Network error posting to Baby Buddy (%s): %s", endpoint, exc)
        return False

    if resp.ok:
        return True

    log.warning("Baby Buddy %s returned %s: %s", endpoint, resp.status_code, resp.text[:300])
    return False


# ── Helpers ───────────────────────────────────────────────────────────────────

def ms_to_time(ms: int) -> str:
    """Convert milliseconds-since-midnight to HH:MM:SS string."""
    total_seconds = ms // 1000
    h = total_seconds // 3600
    m = (total_seconds % 3600) // 60
    s = total_seconds % 60
    return f"{h:02d}:{m:02d}:{s:02d}"


def iso_to_datetime(ts: str) -> datetime:
    return datetime.fromisoformat(ts)


AMOUNT_LABELS = {
    "ALL": "ate all",
    "MOST": "ate most",
    "SOME": "ate some",
    "LITTLE": "ate a little",
    "NONE": "ate none",
    "HALF": "ate half",
    "OVER": "ate more than one portion"
}


def food_note(items: list) -> str:
    parts = []
    for item in items:
        name = item["food"]["name"]
        amount = AMOUNT_LABELS.get(item.get("amount", ""), item.get("amount", ""))
        parts.append(f"{name} ({amount})")
    return ", ".join(parts)


MEAL_TYPE_LABELS = {
    "BREAKFAST": "Breakfast",
    "SNACK_AM": "AM Snack",
    "LUNCH": "Lunch",
    "SNACK_PM": "PM Snack",
    "DINNER": "Dinner",
    "SUPPER": "Supper",
}

NAPPY_TYPE_MAP = {
    "WET":   (True,  False),
    "SOILED": (False, True),
    "BOTH":  (True,  True),
    "CLEAN": (False, False),
}


# ── Record processors ─────────────────────────────────────────────────────────

def process_nappy(record: dict, bb_child_id: int, cfg: dict) -> bool:
    nappy = record["record"]
    nappy_type = nappy.get("type", "")
    wet, solid = NAPPY_TYPE_MAP.get(nappy_type, (False, False))
    recorded_at = iso_to_datetime(nappy["recordedAt"])
    notes = nappy.get("comments") or ""
    if nappy.get("nappyRash"):
        notes = (notes + " [nappy rash]").strip()
    if nappy.get("wasCreamApplied"):
        notes = (notes + " [cream applied]").strip()
    payload = {
        "child": bb_child_id,
        "time": recorded_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "wet": wet,
        "solid": solid,
        "color": "",
        "amount": None,
        "notes": notes,
    }
    log.info("  → Nappy change (%s) at %s", nappy_type, recorded_at)
    return bb_post(cfg, "changes", payload)


def process_sleep(record: dict, bb_child_id: int, cfg: dict) -> bool:
    sleep = record["record"]
    if sleep.get("didNotSleep"):
        log.info("  → Sleep record: did not sleep, skipping")
        return True

    start_ms = sleep.get("startTime")
    end_ms = sleep.get("endTime")
    if start_ms is None or end_ms is None:
        log.warning("  → Sleep record missing start/end time, skipping")
        return True

    notes = f"Nursery Nap: {sleep.get('comments') or 'No Comments'}"

    # Ovivio stores startTime/endTime as ms since midnight in local time.
    # Use the system timezone to interpret them, then convert to UTC for Baby Buddy.
    recorded_at = iso_to_datetime(sleep["recordedAt"])
    local_date = recorded_at.astimezone().date()
    local_midnight = datetime(local_date.year, local_date.month, local_date.day).astimezone()
    start_utc = (local_midnight + timedelta(milliseconds=start_ms)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    end_utc   = (local_midnight + timedelta(milliseconds=end_ms)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    payload = {
        "child": bb_child_id,
        "start": start_utc,
        "end": end_utc,
        "nap": True,
        "notes": notes,
    }
    log.info("  → Sleep %s → %s (UTC)", start_utc, end_utc)
    return bb_post(cfg, "sleep", payload)


def process_eating(record: dict, bb_child_id: int, cfg: dict) -> bool:
    eating = record["record"]
    meal_type = eating.get("type", "")
    items = eating.get("items", [])
    recorded_at = iso_to_datetime(eating["recordedAt"]).strftime("%Y-%m-%dT%H:%M:%SZ")
    note = f"{MEAL_TYPE_LABELS.get(meal_type, meal_type)}: {food_note(items)}"
    if eating.get("comments"):
        note += f". Comment: {eating['comments']}"

    payload = {
        "child": bb_child_id,
        "start": recorded_at,
        "end": recorded_at,
        "type": "solid food",
        "method": "self fed",
        "amount": None,
        "notes": note,
    }
    log.info("  → Eating (%s): %s", meal_type, note)
    return bb_post(cfg, "feedings", payload)


OZ_TO_ML = 29.5735


def process_bottle(record: dict, bb_child_id: int, cfg: dict) -> bool:
    bottle = record["record"]
    recorded_at = iso_to_datetime(bottle["recordedAt"]).strftime("%Y-%m-%dT%H:%M:%SZ")
    amount_oz = bottle.get("amount")
    amount_ml = round(amount_oz * OZ_TO_ML, 1) if amount_oz is not None else None
    bottle_type = cfg.get("babybuddy", {}).get("bottle_type", "breast milk")

    notes = f"Bottle: {amount_oz} oz ({amount_ml} ml)" if amount_oz is not None else "Bottle feed"
    if bottle.get("comments"):
        notes += f". Comment: {bottle['comments']}"

    payload = {
        "child": bb_child_id,
        "start": recorded_at,
        "end": recorded_at,
        "type": bottle_type,
        "method": "bottle",
        "amount": amount_ml,
        "notes": notes,
    }
    log.info("  → Bottle feed: %s oz = %s ml at %s", amount_oz, amount_ml, recorded_at)
    return bb_post(cfg, "feedings", payload)


def process_attendance(record: dict, bb_child_id: int, cfg: dict) -> bool:
    """Arrival and leaving times aren't imported, but a comment on them becomes a note."""
    attendance = record["record"]
    text = f"Attendance: {attendance['comments']}"
    log.info("  → Attendance comment")
    try:
        # post_note skips a note that is already there, as arriving and leaving share one comment
        when = datetime.fromisoformat(attendance["day"][:10]).astimezone()
        when += timedelta(milliseconds=attendance.get("startTime") or 0)
        post_note(cfg, bb_child_id, when, text, "Attendance", None, "")
        return True
    except (requests.RequestException, KeyError, ValueError) as exc:
        log.error("Could not add the attendance comment to Baby Buddy: %s", exc)
        return False


# ── Core sync logic ───────────────────────────────────────────────────────────

PROCESSORS = {
    "nappy-change-record": process_nappy,
    "sleep-record": process_sleep,
    "eating-record": process_eating,
    "bottle-feed-record": process_bottle,
    "attendance-start-record": process_attendance,
    "attendance-stop-record": process_attendance,
}

ATTENDANCE_TYPES = {"attendance-start-record", "attendance-stop-record"}


def diary_file_path(for_date: date, ovivio_child_id: int) -> Path:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    return DATA_DIR / f"diary_{ovivio_child_id}_{for_date.isoformat()}.json"


def sync_child(cfg: dict, ovivio_child_id: int, bb_child_id: int,
               for_date: date, token: str) -> None:
    diary_path = diary_file_path(for_date, ovivio_child_id)

    if diary_path.exists():
        log.info("Diary already processed for child %s on %s – skipping",
                 ovivio_child_id, for_date)
        return

    log.info("Fetching diary for child %s on %s …", ovivio_child_id, for_date)
    diary = fetch_diary(ovivio_child_id, for_date, token)
    if diary is None:
        return

    records = diary.get("data", {}).get("records", [])
    child_name = diary.get("data", {}).get("child", {}).get("displayName", str(ovivio_child_id))

    imported = 0
    skipped = 0
    attendance_comments = set()

    for record in records:
        rtype = record.get("type")
        if rtype in ATTENDANCE_TYPES:
            comment = (record.get("record") or {}).get("comments")
            if not comment or comment in attendance_comments:
                continue
            attendance_comments.add(comment)
        processor = PROCESSORS.get(rtype)
        if processor is None:
            log.debug("Unknown record type '%s', skipping", rtype)
            skipped += 1
            continue
        success = processor(record, bb_child_id, cfg)
        if success:
            imported += 1
        else:
            skipped += 1

    with diary_path.open("w") as f:
        json.dump(diary, f, indent=2)
    log.info("Saved diary to %s", diary_path)

    summary = (
        f"Imported {imported} records for {child_name} on {for_date.isoformat()}. "
        f"({skipped} skipped)"
    )
    log.info(summary)
    notify(cfg, f"🍼 Nursery diary imported for {child_name}", summary)


def process_emails(cfg: dict) -> None:
    """Check inbox and process any diary emails found."""
    emails = check_inbox(cfg)
    if not emails:
        log.info("No emails")
        return

    child_map: dict = cfg.get("child_map", {})
    if not child_map:
        log.error("No child_map entries in config")
        return

    for diary_date, token in emails:
        for ovivio_id_str, bb_child_id in child_map.items():
            ovivio_child_id = int(ovivio_id_str)
            sync_child(cfg, ovivio_child_id, bb_child_id, diary_date, token)


# ── Golden moments ────────────────────────────────────────────────────────────

def process_golden_moments(cfg: dict) -> None:
    saved, failed = sync_golden_moments(cfg, DATA_DIR)
    if saved or failed:
        summary = f"Saved {saved} new golden moments."
        if failed:
            summary += f" {failed} failed and will be retried tomorrow."
        notify(cfg, "🌟 Ovivio golden moments", summary)


# ── Accidents, reports and absences ───────────────────────────────────────────

def process_nursery_notes(cfg: dict) -> None:
    added, failed = sync_nursery_notes(cfg, DATA_DIR)
    if added or failed:
        parts = [f"{count} {kind}" for kind, count in added.items()]
        summary = f"Added to Baby Buddy: {', '.join(parts) or 'nothing'}."
        if failed:
            summary += f" {failed} failed and will be retried tomorrow."
        notify(cfg, "📋 Ovivio accidents, reports and absences", summary)


# ── Main loop ─────────────────────────────────────────────────────────────────

def in_check_window(cfg: dict) -> bool:
    """Return True if the current local time is within the configured check window."""
    imap_cfg = cfg.get("imap", {})
    window_start = imap_cfg.get("window_start", "17:00")
    window_end   = imap_cfg.get("window_end",   "19:00")
    now = datetime.now().strftime("%H:%M")
    return window_start <= now <= window_end


def main() -> None:
    log.info("Ovivio → Baby Buddy sync starting (IMAP mode)")
    cfg = load_config()

    imap_cfg = cfg.get("imap", {})
    poll_seconds = int(imap_cfg.get("poll_interval_seconds", 300))
    window_start = imap_cfg.get("window_start", "17:00")
    window_end   = imap_cfg.get("window_end",   "19:00")
    log.info("Check window: %s–%s, polling every %ds", window_start, window_end, poll_seconds)

    ovivio_cfg = cfg.get("ovivio") or {}
    login_enabled = bool(ovivio_cfg.get("email") and ovivio_cfg.get("password"))
    login_last_run: Optional[date] = None
    log.info("Golden moments, accidents, reports and absences: %s", "on" if login_enabled else "off (no Ovivio login in config)")

    while True:
        if in_check_window(cfg):
            try:
                process_emails(cfg)
            except Exception as exc:
                log.exception("Unexpected error: %s", exc)

            # Once a day, even if it fails, so a wrong password can't lock the account
            if login_enabled and login_last_run != date.today():
                login_last_run = date.today()
                for name, process in (("golden moments", process_golden_moments),
                                      ("accidents, reports and absences", process_nursery_notes)):
                    try:
                        process(cfg)
                    except Exception as exc:
                        log.exception("Ovivio %s failed: %s", name, exc)
                        notify(cfg, f"⚠️ Ovivio {name} failed", type(exc).__name__)

            time.sleep(poll_seconds)
        else:
            now = datetime.now().strftime("%H:%M")
            log.debug("Outside check window (%s), sleeping 60s …", now)
            time.sleep(60)


if __name__ == "__main__":
    main()