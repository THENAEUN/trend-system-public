"""Consolidate duplicate topic labels before counting their shared documents."""
from copy import deepcopy
import re
import unicodedata

_SEPARATORS = re.compile(r"[·ㆍ,/|]")
_GENERIC = {"음료", "디저트", "카페", "식당", "체험", "관광", "축제", "숙박", "매장", "메뉴"}


def _key(value):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(value or "")).casefold())


def _parts(name):
    return [part.strip() for part in _SEPARATORS.split(name)
            if len(_key(part)) >= 2 and _key(part) not in _GENERIC]


def coalesce_topics(records, industry=""):
    """Match whole primary names or a compound component to a whole name.

    Shared words and shared broad aliases do not make two topics identical.
    Previously consolidated identities survive later model alias changes.
    Inputs and historical counts are never mutated or added together.
    """
    rows = [deepcopy(row) for row in records if isinstance(row, dict)]
    parent = list(range(len(rows)))

    def find(index):
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    def union(left, right):
        parent[find(right)] = find(left)

    def scope(row):
        return row.get("industry", industry)

    active = [i for i, row in enumerate(rows) if row.get("status") != "archived" and row.get("name")]
    names = {}
    for i in active:
        names.setdefault((scope(rows[i]), _key(rows[i]["name"])), []).append(i)
    for owners in names.values():
        for other in owners[1:]:
            union(owners[0], other)
    for i in active:
        for name in rows[i].get("topic_identity_names", []):
            for other in names.get((scope(rows[i]), _key(name)), []):
                union(i, other)
    for i in active:
        if not _SEPARATORS.search(rows[i]["name"]):
            continue
        owners = {other for part in _parts(rows[i]["name"])
                  for other in names.get((scope(rows[i]), _key(part)), []) if other != i}
        # A compound spanning two already separate topics needs a deliberate
        # naming decision, rather than merging those distinct topics together.
        if len({find(other) for other in owners}) == 1:
            union(i, next(iter(owners)))
    groups = {}
    for i in range(len(rows)):
        groups.setdefault(find(i), []).append(rows[i])
    output = []
    for members in groups.values():
        if len(members) == 1:
            output.append(members[0])
            continue
        canonical = min(members, key=lambda row: (
            not bool(row.get("topic_identity_names")), bool(_SEPARATORS.search(row["name"])),
            len(_key(row["name"])), row.get("first_seen", ""), row.get("id", "")))
        merged = deepcopy(canonical)
        identities = []
        for row in members:
            identities.extend([row["name"]] + row.get("aliases", []) + row.get("topic_identity_names", []))
            if _SEPARATORS.search(row["name"]):
                identities.extend(_parts(row["name"]))
        aliases = {}
        for name in identities:
            if isinstance(name, str) and _key(name) and _key(name) != _key(merged["name"]):
                aliases.setdefault(_key(name), name)
        merged["aliases"] = list(aliases.values())
        merged["topic_identity_names"] = [merged["name"]] + merged["aliases"]
        merged_ids = {identity for row in members for identity in row.get("merged_topic_ids", [])}
        merged_ids.update(row["id"] for row in members if row.get("id") and row.get("id") != merged.get("id"))
        merged["merged_topic_ids"] = sorted(merged_ids)
        evidence, seen = [], set()
        for row in [canonical] + [row for row in members if row is not canonical]:
            for item in row.get("evidence", []):
                if isinstance(item, dict) and item.get("url") and item["url"] not in seen:
                    evidence.append(deepcopy(item))
                    seen.add(item["url"])
        merged["evidence"] = evidence
        for field, choose in (("first_seen", min), ("last_seen", max)):
            values = [row[field] for row in members if isinstance(row.get(field), str) and row[field]]
            if values:
                merged[field] = choose(values)
        # Historical member observations remain attributable to the old label;
        # they are not summed into the canonical keyword's prior daily totals.
        history = deepcopy(merged.get("merged_topic_history", {}))
        for row in members:
            history.update(deepcopy(row.get("merged_topic_history", {})))
            if row.get("id") and row.get("id") != merged.get("id"):
                history[row["id"]] = {"name": row["name"], "history": row.get("history", []),
                                      "signal_history": row.get("signal_history", [])}
        merged["merged_topic_history"] = history
        output.append(merged)
    return output
