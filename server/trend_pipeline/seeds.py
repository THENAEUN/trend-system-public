"""Bring old names into the watch queue without inheriting old verdicts."""
from __future__ import annotations

import re
from pathlib import Path

from .storage import SERVER_DIR, read_json


def _latest(directory, prefix, as_of):
    files = []
    for path in directory.glob(prefix + "*.json"):
        match = re.fullmatch(re.escape(prefix) + r"(\d{4}-\d{2}-\d{2})\.json", path.name)
        if match and match.group(1) <= as_of:
            files.append(path)
    return read_json(sorted(files)[-1], {}) if files else {}


def legacy_seeds(industry, analysis_date, server_dir=SERVER_DIR):
    data = Path(server_dir) / "data"
    rows = []
    if industry == "cafe-dessert":
        discovered = _latest(data / "discovery", "cafe_discovery_", analysis_date.isoformat())
        rows.extend(discovered.get("candidates", []))
        rows.extend(discovered.get("promotion_watchlist", []))
    final = _latest(data / "final_trends", industry + "_final_trends_", analysis_date.isoformat())
    for key in ("finalTrends", "watchCandidates", "reviewRequired"):
        rows.extend(final.get(key, []))
    output = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        name = next((row.get(key) for key in (
            "canonical_hint", "suggestedDisplayLabel", "displayTarget", "trend", "target"
        ) if isinstance(row.get(key), str) and row[key].strip()), "")
        if not name:
            continue
        aliases = row.get("memberLabels", [])
        aliases = list(aliases) if isinstance(aliases, list) else []
        if row.get("observed_name"):
            aliases.append(row["observed_name"])
        evidence = []
        for source in row.get("observed_evidence", []):
            if not isinstance(source, dict):
                continue
            evidence.append({
                "url": source.get("source_url", ""),
                "title": source.get("source_title", ""),
                "published_at": source.get("published_at", ""),
                "publisher": "",
                "signal_type": "media",
                "is_promotional": source.get("is_promotional", True) is not False,
                "excerpt": str(source.get("expression", ""))[:100],
                "verified": False,
                "verification_scope": "legacy_unverified",
            })
        output.append({
            "name": name,
            "aliases": aliases,
            "summary": "기존 분석에서 발견한 항목입니다. 최신 독립 출처로 재검증할 예정입니다.",
            "evidence": evidence,
        })
    return output
