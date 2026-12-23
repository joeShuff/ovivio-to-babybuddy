"""Adds accidents, reports and absences from Ovivio to Baby Buddy as notes."""

import json
import logging
from collections import Counter
from datetime import date, datetime
from pathlib import Path

from golden_moments import PAGE_SIZE, Ovivio, groups, media_url, rows, safe
from golden_notes import combined_photo, post_note

log = logging.getLogger(__name__)

ACCIDENT_GROUPS = [
    "injury.injured", "injured", "injured.child", "child", "injured.media", "medium",
    "injured.accidentDetails", "injured.firstAider", "injury.author", "injury.authorCarer",
    "carer", "user", "user.details",
]
REPORT_GROUPS = [
    "formativeReport", "formativeReport.author", "user", "user.details",
    "formativeReport.comments", "formativeReportComment", "formativeReportComment.frameworkArea",
    "frameworkArea", "formativeReport.attainmentLevels", "formativeReportAttainmentLevel",
    "formativeReportAttainmentLevel.frameworkGroup", "frameworkGroup",
    "formativeReportAttainmentLevel.progressLevel", "frameworkProgressLevel",
    "formativeReportAgeBand",
]
ABSENCE_GROUPS = ["childAbsence"]

# The statuses the app shows for a form the nursery has finished with
ACCIDENT_STATUSES = {"APPROVED_AND_SIGNED", "SIGNATURES_NEEDED"}
REPORT_TITLES = {
    "FORMATIVE_REPORT": "Formative report",
    "TRANSITION_REPORT": "Transition report",
    "2_YEAR_PROGRESS_CHECK": "2 year Progress Check",
}


def join(parts: list) -> str:
    # "Header: text", because Baby Buddy's notes list shows a note without its line breaks
    return "\n\n".join(f"{header}: {str(text).strip()}"
                       for header, text in parts if text and str(text).strip())


def name(person) -> str:
    return (person or {}).get("fullName") or (person or {}).get("name") or ""


def day(value: str) -> str:
    d = date.fromisoformat(value[:10])
    return f"{d.day} {d:%B %Y}"


def start_of_day(value: str) -> datetime:
    # astimezone() uses the container's TZ, as the diary sync does
    return datetime.fromisoformat(value[:10]).astimezone()


def accident_text(accident: dict, injured: dict) -> str:
    details = injured.get("accidentDetails") or {}
    home = accident["type"] == "HOME_ACCIDENT"
    return join([
        ("Home accident" if home else "Accident",
         f"added by {name(accident.get('author') or accident.get('authorCarer')) or 'unknown'}"),
        ("Location", accident.get("location")),
        ("Accident details", injured.get("description")),
        ("Accident details", details.get("accidentDetails")),
        ("Injury", (details.get("injuryType") or "").capitalize()),
        ("Injury description", details.get("injuryDescription")),
        ("First aid by", name(injured.get("firstAider")) or injured.get("otherFirstAider")),
        ("Treatment details", details.get("treatment")),
        ("First aid / medical treatment provided", details.get("firstAidProvided")),
        ("Risk assessment & outcomes", injured.get("riskAssessment")),
        ("Additional notes", details.get("additionalNotes")),
    ])


def report_text(report: dict) -> str:
    title = REPORT_TITLES.get(report["type"], report["type"].replace("_", " ").capitalize())
    parts = [(title, f"{day(report['dateFrom'])} to {day(report['dateTo'])}"),
             ("Added by", name(report.get("author")))]
    for level in report.get("attainmentLevels") or []:
        area = (level.get("frameworkGroup") or {}).get("name")
        progress = (level.get("progressLevel") or {}).get("name")
        if area and progress:
            parts.append((f"{area}, progress level", progress))
    for comment in report.get("comments") or []:
        area = (comment.get("frameworkArea") or {}).get("name") or "Comments"
        if comment.get("type") == "WORKING":
            area += ", next steps for home"
        parts.append((area, comment.get("comment")))
    parts += [("Your child's voice", report.get("childVoice")),
              ("Key Person comment", report.get("nurseryComments"))]
    return join(parts)


def absence_text(absence: dict) -> str:
    first, last = day(absence["startDate"]), day(absence["endDate"])
    title = "Holiday" if absence["absenceType"] == "HOLIDAY" else "Absence"
    return join([(title, first if first == last else f"{first} to {last}"),
                 ("Comments", absence.get("comments"))])


def accidents(api: Ovivio, child_id, subdomain):
    # This lists every child on the account, so keep only this child's
    for accident in pages(api, "v2/injuries", groups(ACCIDENT_GROUPS), subdomain):
        injured = next((i for i in accident.get("injured") or []
                        if str((i.get("child") or {}).get("id")) == str(child_id)), None)
        if injured and accident.get("status") in ACCIDENT_STATUSES:
            yield (accident, datetime.fromisoformat(accident["date"]),
                   accident_text(accident, injured), injured.get("media") or [])


def reports(api: Ovivio, child_id, subdomain):
    params = groups(REPORT_GROUPS) + [("child", child_id)]
    for report in pages(api, "v2/formative_reports", params, subdomain):
        if report.get("status") == "APPROVED":
            when = report.get("approvedAt") or report["updatedAt"]
            yield report, datetime.fromisoformat(when), report_text(report), []


def absences(api: Ovivio, child_id, subdomain):
    params = groups(ABSENCE_GROUPS) + [("child", child_id), ("archived", 0)]
    for absence in pages(api, "v2/child_absences", params, subdomain):
        # Wait for the first day: until then it can be cancelled, and a note can't be in the future
        when = start_of_day(absence["startDate"])
        if when <= datetime.now().astimezone():
            yield absence, when, absence_text(absence), []


KINDS = [
    ("accident", "Accident", accidents),
    ("report", "Nursery Report", reports),
    ("absence", "Absence", absences),
]


def pages(api: Ovivio, path: str, params: list, subdomain):
    page, seen = 1, set()
    while True:
        batch = rows(api.get(path, params + [("page", page), ("itemsPerPage", PAGE_SIZE)], subdomain))
        new = [item for item in batch if item["id"] not in seen]
        seen.update(item["id"] for item in new)
        yield from new
        # "not new" stops a loop if the server ever ignores the page number
        if len(batch) < PAGE_SIZE or not new:
            return
        page += 1


def add(cfg: dict, api: Ovivio, bb_child_id: int, folder: Path, tag: str,
        item: dict, when: datetime, text: str, media: list) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "record.json").write_text(json.dumps(item, indent=2, ensure_ascii=False), encoding="utf-8")
    for n, medium in enumerate(media, 1):
        if media_url(medium):
            api.download(media_url(medium), folder / f"{n:02d}", medium.get("mimeType"))
    note_id = post_note(cfg, bb_child_id, when, text, tag, combined_photo(folder), f"{folder.name}.jpg")
    # Written last: note.json marks this as done, so a failed one is tried again
    (folder / "note.json").write_text(json.dumps({"id": note_id}), encoding="utf-8")
    log.info("Added %s to Baby Buddy", folder.name)


def sync_nursery_notes(cfg: dict, data_dir: Path) -> tuple[Counter, int]:
    """Add every new accident, report and absence. Returns (added per kind, failed)."""
    api = Ovivio()
    api.login(cfg["ovivio"]["email"], cfg["ovivio"]["password"])
    wanted = {str(child_id): bb_id for child_id, bb_id in cfg.get("child_map", {}).items()}

    added, failed = Counter(), 0
    for child in api.children():
        child_id = child["id"]
        if str(child_id) not in wanted:
            continue
        subdomain = (child.get("nursery") or {}).get("subdomain")
        for kind, tag, fetch in KINDS:
            try:
                for item, when, text, media in fetch(api, child_id, subdomain):
                    folder = data_dir / "nursery_notes" / safe(child_id) / f"{kind}_{safe(item['id'])}"
                    if (folder / "note.json").exists():
                        continue
                    try:
                        add(cfg, api, wanted[str(child_id)], folder, tag, item, when, text, media)
                        added[tag.lower() + "s"] += 1
                    except Exception as exc:
                        failed += 1
                        log.error("Could not add %s: %s", folder.name, exc)
            except Exception as exc:  # one kind failing shouldn't stop the others
                failed += 1
                log.error("Could not read %ss from Ovivio: %s", kind, exc)
    log.info("Accidents, reports and absences: %d new, %d failed", sum(added.values()), failed)
    return added, failed
