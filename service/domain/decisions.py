"""Use structured domain evidence and preserve exact quoted provenance."""
from . import releases


def common_record(raw, required):
    releases.fields(raw, ("heading", "quotation", *required))
    return {"heading": releases.text(raw["heading"], 150), "quotation": releases.text(raw["quotation"], 1800)}


def common_query(raw, required):
    releases.fields(raw, ("words", *required))
    value = raw["words"]
    if not isinstance(value, str) or len(value) > 160:
        raise ValueError("words must be a string up to 160 characters")
    return {"words": releases.text(value, 160) if value.strip() else ""}


def choice(raw, choices):
    if raw not in choices:
        raise ValueError("Unknown value. Expected one of " + ", ".join(choices))
    return raw


def keys(raw, parser=releases.key, minimum=1, maximum=20):
    if not isinstance(raw, list) or not minimum <= len(raw) <= maximum:
        raise ValueError(f"Use between {minimum} and {maximum} list entries")
    normalized = [parser(item) for item in raw]
    if len(set(normalized)) != len(normalized):
        raise ValueError("Duplicate list entry")
    return sorted(normalized)


def interval(raw, low=0, high=3600):
    if not isinstance(raw, list) or len(raw) != 2:
        raise ValueError("Use a two-endpoint interval")
    left = releases.integer(raw[0], low, high - 1)
    return [left, releases.integer(raw[1], left + 1, high)]


def result(status, issuable, **details):
    return {"state": status, "issuable": issuable} | details


def unverified():
    return result("evidence_unavailable", False), []


def compile_answer(query, ranked, reader, channel, hidden, clock):
    decision, citations = decide(query, ranked, reader, channel, hidden, clock)
    eligible = {row["document"]: row for _, row in ranked}
    distinct = {row["document"]: row for row in citations}
    if any(eligible.get(name) != row for name, row in distinct.items()):
        raise RuntimeError("Citation must come from the visible evidence set")
    if len(distinct) > 64:
        return result("refinement_required", False), []
    if decision["issuable"] and not distinct:
        raise RuntimeError("An issuable decision requires at least one citation")
    return decision, list(distinct.values())


def union_spans(spans):
    """Coalesce ordered, half-open intervals for observed coverage and gap checks."""
    merged = []
    for left, right in sorted(spans):
        if merged and left <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], right)
        else:
            merged.append([left, right])
    return merged


def span_length(spans):
    return sum(right - left for left, right in spans)


def intersection(first, second):
    left, right = max(first[0], second[0]), min(first[1], second[1])
    return [left, right] if left < right else None


def diagnosis(metric, expected, observed, checks):
    return {"metric": metric, "expected": expected, "observed": observed,
            "failed": [name for name, valid in checks if not valid]}

import re
import unicodedata

KINDS = ("public-notice", "diagram-key")
CHANNELS = ("residents", "resident-desk")


def _alias(raw):
    label = unicodedata.normalize("NFKC", releases.text(raw, 90)).casefold()
    clean = " ".join(re.findall(r"[^\W_]+", label))
    if not clean:
        raise ValueError("Alley aliases need letters or numbers")
    return clean


def validate(raw):
    base = common_record(raw, ("district", "alley", "aliases", "campaign", "notice", "kind", "lamps", "recorded_count", "hours"))
    lamps = keys(raw["lamps"], maximum=40)
    return base | {"district": releases.key(raw["district"]), "alley": releases.key(raw["alley"]),
                   "aliases": keys(raw["aliases"], _alias), "campaign": releases.key(raw["campaign"]),
                   "notice": releases.integer(raw["notice"], 1), "kind": choice(raw["kind"], KINDS), "lamps": lamps,
                   "recorded_count": releases.integer(raw["recorded_count"], 1, 80), "hours": interval(raw["hours"], 0, 8760)}


def query(raw):
    base = common_query(raw, ("district", "alley_hint", "campaign", "lamp", "hour"))
    return base | {"district": releases.key(raw["district"]), "alley_hint": _alias(raw["alley_hint"]),
                   "campaign": releases.key(raw["campaign"]), "lamp": releases.key(raw["lamp"]), "hour": releases.integer(raw["hour"], 0, 8759)}


def search_fields(record):
    return [(record["district"], 4), (record["alley"], 6), (" ".join(record["aliases"]), 5),
            (" ".join(record["lamps"]), 6), (str(record["notice"]), 3)]


def relevance(question, row, clock):
    if (question["district"], question["campaign"]) != (row["district"], row["campaign"]):
        return None
    aliases = set(row["aliases"]) | {_alias(row["alley"])}
    return 2 if question["alley_hint"] in aliases else 1


def narrow(scored):
    alleys = {row["payload"]["alley"] for score, row in scored if score == 2}
    return [(score, row) for score, row in scored if row["payload"]["alley"] in alleys]


def _agreement(notices, diagrams):
    notice_lamps = {lamp for entry in notices for lamp in entry["lamps"]}
    diagram_lamps = {lamp for entry in diagrams for lamp in entry["lamps"]}
    expected_count = sum(entry["recorded_count"] for entry in notices)
    shared = notice_lamps & diagram_lamps
    alone_notice = sorted(notice_lamps - diagram_lamps)
    alone_diagram = sorted(diagram_lamps - notice_lamps)
    observed = {"notice_lamps": len(notice_lamps), "diagram_lamps": len(diagram_lamps), "shared_lamps": len(shared),
                "notice_only": alone_notice, "diagram_only": alone_diagram, "window_variants": len({tuple(row["hours"]) for row in notices})}
    return diagnosis("notice-diagram-lamp-reconciliation", {"affected_lamps": expected_count, "window_variants": 1}, observed, [
        ("notice_count", expected_count == len(notice_lamps)),
        ("lamp_scope", not alone_notice and not alone_diagram),
        ("diagram_count", all(row["recorded_count"] == len(row["lamps"]) for row in diagrams)),
        ("notice_window", observed["window_variants"] == 1),
    ])


def decide(question, ranked, reader, channel, hidden, clock):
    if channel not in CHANNELS or hidden or not ranked:
        return unverified()
    alleys = {row["payload"]["alley"] for _, row in ranked}
    if len(alleys) != 1:
        return result("alley_alias_ambiguous", False), []
    current = max(row["payload"]["notice"] for _, row in ranked if row["payload"]["kind"] == "public-notice") if any(
        row["payload"]["kind"] == "public-notice" for _, row in ranked) else None
    selected = [row for _, row in ranked if row["payload"]["notice"] == current]
    notices = [row["payload"] for row in selected if row["payload"]["kind"] == "public-notice"]
    diagrams = [row["payload"] for row in selected if row["payload"]["kind"] == "diagram-key"]
    if not notices or not diagrams:
        return result("notice_lineage_incomplete", False, notice=current), selected
    metrics = _agreement(notices, diagrams)
    if metrics["failed"]:
        return result("lamp_register_mismatch", False, notice=current, diagnostic=metrics), selected
    if not any(question["lamp"] in row["lamps"] for row in notices):
        return result("lamp_outside_notice", False, notice=current, diagnostic=metrics), []
    start, end = notices[0]["hours"]
    return result("resident_notice_ready", True, notice=current, lamp=question["lamp"], alley=next(iter(alleys)), hours=[start, end],
                  during_notice=start <= question["hour"] < end, diagnostic=metrics), selected
