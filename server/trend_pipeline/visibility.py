"""User list preferences live separately from automatically rebuilt records."""
import json
import re
import unicodedata
from pathlib import Path


def _name(value):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(value or "")).casefold())


def load_exclusions(data_dir, industry):
    path = Path(data_dir) / "preferences" / "visibility.json"
    try:
        settings = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    return [row for row in settings.get("excluded", [])
            if isinstance(row, dict) and row.get("industry") == industry]


def is_excluded(record, exclusions):
    # Broad model aliases must not hide a different keyword (e.g. 우베 디저트
    # when the user removes 우베라떼). Only IDs and explicit exact names apply.
    for entry in exclusions:
        if entry.get("id") and entry["id"] == record.get("id"):
            return True
        names = entry.get("names", [])
        if isinstance(names, list) and _name(record.get("name")) in {_name(n) for n in names if n}:
            return True
    return False


def visible_records(records, exclusions):
    return [row for row in records if isinstance(row, dict) and not is_excluded(row, exclusions)]
