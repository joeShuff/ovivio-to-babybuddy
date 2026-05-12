#!/usr/bin/env python3
"""
ovivio-to-babybuddy sync script.
Runs hourly, fetches today's nursery diary from Ovivio and imports
nappy changes, sleeps, feeding (meals + bottles) into Baby Buddy.
"""

import json
import logging
import os
import sys
import time
from datetime import date, datetime, timezone, timedelta
from pathlib import Path
from typing import Optional

import apprise
import requests
import yaml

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


# ── Ovivio API ────────────────────────────────────────────────────────────────

OVIVIO_DIARY_URL = "https://api.workspace.uk.ovivio.com/my-daily-diary"


def fetch_diary(cfg: dict, ovivio_child_id: int, for_date: date) -> Optional[dict]:
    """Return parsed diary JSON for the given child, or None if not available yet.

    The endpoint returns diary entries for the authenticated user's children;
    we filter down to the requested child by ID after fetching.
    """
    params = {
        "from": f"{for_date.isoformat()}T00:00:00.000Z",
        "to": f"{for_date.isoformat()}T23:59:59.999Z",
    }
    headers = {"Authorization": f"Bearer {cfg['ovivio']['token']}"}
    try:
        resp = requests.get(OVIVIO_DIARY_URL, headers=headers, params=params, timeout=30)
    except requests.RequestException as exc:
        log.error("Network error fetching Ovivio diary: %s", exc)
        return None

    if resp.status_code == 401:
        log.error("Ovivio returned 401 – token may have expired")
        notify(cfg, "⚠️ Ovivio token expired", "The Ovivio API returned 401. Please refresh your token.")
        return None

    if resp.status_code == 404:
        log.info("No diary entry yet for %s (404)", for_date)
        return None

    if not resp.ok:
        log.warning("Ovivio returned %s: %s", resp.status_code, resp.text[:200])
        return None

    data = resp.json()

    # The response may contain data for multiple children — filter to ours.
    # We support both a top-level list and a single-child envelope.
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


def bb_get_existing(cfg: dict, endpoint: str, child_id: int, for_date: date) -> list:
    """Fetch existing records for today to detect duplicates."""
    base = cfg["babybuddy"]["base_url"].rstrip("/")
    url = f"{base}/api/{endpoint}/"
    headers = {"Authorization": f"Token {cfg['babybuddy']['token']}"}
    params = {"child": child_id, "date": for_date.isoformat()}
    try:
        resp = requests.get(url, headers=headers, params=params, timeout=30)
        if resp.ok:
            return resp.json().get("results", [])
    except requests.RequestException:
        pass
    return []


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


def datetime_for_date(for_date: date, time_str: str) -> str:
    """Combine a date and HH:MM:SS into an ISO datetime string (UTC)."""
    return f"{for_date.isoformat()}T{time_str}Z"


AMOUNT_LABELS = {
    "ALL": "ate all",
    "MOST": "ate most",
    "SOME": "ate some",
    "LITTLE": "ate a little",
    "NONE": "ate none",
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

# Nappy type → (wet, solid) booleans matching BB DiaperChange schema
NAPPY_TYPE_MAP = {
    "WET": (True, False),
    "DIRTY": (False, True),
    "BOTH": (True, True),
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
    # We use the system timezone to interpret them, then convert to UTC for Baby Buddy.
    recorded_at = iso_to_datetime(sleep["recordedAt"])
    local_date = recorded_at.astimezone().date()  # system local date
    local_midnight = datetime(local_date.year, local_date.month, local_date.day).astimezone()
    start_utc = (local_midnight + timedelta(milliseconds=start_ms)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    end_utc = (local_midnight + timedelta(milliseconds=end_ms)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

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
    comments = bottle["comments"] or "No Comments"

    notes = f"Bottle: {amount_oz} oz ({amount_ml} ml)" if amount_oz is not None else "Bottle feed" + f": {comments}"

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


# ── Core sync logic ───────────────────────────────────────────────────────────

PROCESSORS = {
    "nappy-change-record": process_nappy,
    "sleep-record": process_sleep,
    "eating-record": process_eating,
    "bottle-feed-record": process_bottle,
}

SKIP_TYPES = {"attendance-start-record", "attendance-stop-record"}


def diary_file_path(for_date: date, ovivio_child_id: int) -> Path:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    return DATA_DIR / f"diary_{ovivio_child_id}_{for_date.isoformat()}.json"


def sync_child(cfg: dict, ovivio_child_id: int, bb_child_id: int, for_date: date) -> None:
    diary_path = diary_file_path(for_date, ovivio_child_id)

    if diary_path.exists():
        log.info("Diary already processed for child %s on %s – skipping", ovivio_child_id, for_date)
        return

    log.info("Fetching diary for child %s on %s …", ovivio_child_id, for_date)
    diary = fetch_diary(cfg, ovivio_child_id, for_date)
    if diary is None:
        return

    records = diary.get("data", {}).get("records", [])
    child_name = diary.get("data", {}).get("child", {}).get("displayName", str(ovivio_child_id))

    imported = 0
    skipped = 0

    for record in records:
        rtype = record.get("type")
        if rtype in SKIP_TYPES:
            continue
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


def run_once(cfg: dict) -> None:
    today = date.today()
    child_map: dict = cfg.get("child_map", {})
    if not child_map:
        log.error("No child_map entries in config")
        return
    for ovivio_id_str, bb_child_id in child_map.items():
        ovivio_child_id = int(ovivio_id_str)
        sync_child(cfg, ovivio_child_id, bb_child_id, today)


def seconds_until_next_hour() -> int:
    """Return the number of seconds until the top of the next hour."""
    now = datetime.now()
    seconds_past = now.minute * 60 + now.second
    return 3600 - seconds_past


def main() -> None:
    log.info("Ovivio → Baby Buddy sync starting")
    cfg = load_config()

    # Run immediately on startup
    try:
        run_once(cfg)
    except Exception as exc:
        log.exception("Unexpected error during sync: %s", exc)

    # Then run on the hour, every hour
    while True:
        wait = seconds_until_next_hour()
        now = datetime.now()
        next_hour = (now.hour + 1) % 24
        log.info("Next sync at %02d:00 (in %ds) …", next_hour, wait)
        time.sleep(wait)
        try:
            run_once(cfg)
        except Exception as exc:
            log.exception("Unexpected error during sync: %s", exc)


if __name__ == "__main__":
    main()