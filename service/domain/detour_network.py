"""Search effective, audience-scoped evidence and explain the business decision."""

import re
import unicodedata

from . import desk_visibility, ranger_notices
from .ranger_notices import identifier, integer, label


def normalized(value):
    return "".join(character for character in unicodedata.normalize("NFKD", value).casefold()
                   if not unicodedata.combining(character))


def terms(value):
    return set(re.findall(r"[^\W_]+", normalized(value), re.UNICODE))


def enum(value, options, field):
    if not isinstance(value, str) or value not in options:
        raise ValueError(f"Unknown {field}")
    return value


def identifiers(value, field, limit=32):
    if not isinstance(value, list) or len(value) > limit:
        raise ValueError(f"{field} must be an array of at most {limit} identifiers")
    items = [identifier(item) for item in value]
    if len(set(items)) != len(items):
        raise ValueError(f"{field} contains duplicates")
    return items


def request(data):
    desk = identifier(data["desk"])
    at = integer(data["at"], "at")
    raw_query = data["query"]
    if not isinstance(raw_query, dict):
        raise ValueError("query must be a JSON object")
    return desk, at, parse_query(raw_query)


def retrieval(db, desk, at, query):
    policy = desk_visibility.effective(db, desk, at)
    entries = ranger_notices.eligible(db, policy["audiences"], at)
    matches, report = evaluate(entries, query, private_restrictions(db, entries, at))
    return {
        "desk": desk,
        "policy_revision": policy["revision"],
        "source_generation": ranger_notices.current_generation(db),
        "report": report,
        "citations": [ranger_notices.citation(item) for item in matches],
    }


def search(db, data):
    desk, at, query = request(data)
    result = retrieval(db, desk, at, query)
    result["query"] = query
    return result


def search_explain(db, data):
    result = search(db, data)
    return {
        "desk": result["desk"],
        "policy_revision": result["policy_revision"],
        "sources_used": [item["id"] for item in result["citations"]],
        "decision": result["report"].get("status"),
    }

from heapq import heappop, heappush

STOP_REASONS = {"flood", "repair", "erosion", "fire"}
PROFILES = {"wheelchair", "walker", "stroller"}


def parse_record(value):
    shape = enum(value["kind"], {"segment", "closure"}, "record type")
    segment = identifier(value["segment"])
    if shape == "closure":
        return {"kind": shape, "segment": segment,
                "reason": enum(value["reason"], STOP_REASONS, "closure reason")}
    start = identifier(value["start"])
    end = identifier(value["end"])
    if start == end:
        raise ValueError("Segments must connect different junctions")
    return {"kind": shape, "segment": segment, "start": start, "end": end,
            "meters": integer(value["meters"], "meters", 1, 30_000),
            "grade": integer(value["grade"], "grade", 0, 40),
            "width": integer(value["width"], "width", 10, 1_000),
            "surface": enum(value["surface"], {"paved", "packed", "loose"}, "surface")}


def parse_query(value):
    start = identifier(value["start"])
    end = identifier(value["end"])
    if start == end:
        raise ValueError("Arrival and departure junctions must be distinct")
    return {"start": start, "end": end, "profile": enum(value["profile"], PROFILES, "travel profile"),
            "maximum": integer(value.get("maximum", 15_000), "maximum", 1, 30_000)}


def traversable(detail, profile):
    if profile == "wheelchair":
        return detail["grade"] <= 8 and detail["width"] >= 90 and detail["surface"] != "loose"
    if profile == "stroller":
        return detail["grade"] <= 12 and detail["width"] >= 75 and detail["surface"] != "loose"
    return detail["grade"] <= 18 and detail["width"] >= 60


def network(entries, profile, private_segments=()):
    closed = {}
    segments = {}
    for item in entries:
        detail = item["details"]
        registry = closed if detail["kind"] == "closure" else segments
        registry.setdefault(detail["segment"], []).append(item)
    adjacency = {}
    for segment, choices in segments.items():
        if segment in closed or segment in private_segments or len(choices) != 1:
            continue
        item = choices[0]
        detail = item["details"]
        if not traversable(detail, profile):
            continue
        start, end = detail["start"], detail["end"]
        adjacency.setdefault(start, []).append((end, detail["meters"], item))
        adjacency.setdefault(end, []).append((start, detail["meters"], item))
    return adjacency, closed


def shortest(adjacency, start, end, maximum):
    frontier = [(0, (), start, [])]
    best = {}
    while frontier:
        meters, path, junction, sources = heappop(frontier)
        if junction in best:
            continue
        best[junction] = meters
        if junction == end:
            return meters, sources
        for neighbor, distance, item in adjacency.get(junction, []):
            next_distance = meters + distance
            if neighbor not in best and next_distance <= maximum:
                heappush(frontier, (next_distance, (*path, item["source"]), neighbor, [*sources, item]))
    return None, []


def affected(entries, query, closed):
    """Select interruption citations along a nearby normally accessible itinerary."""
    segments, _ = network([item for item in entries if item["details"]["kind"] == "segment"],
                          query["profile"])
    _, direct = shortest(segments, query["start"], query["end"], query["maximum"])
    cited = []
    for item in direct:
        cited.extend(closed.get(item["details"]["segment"], []))
    return cited


def private_restrictions(db, visible, at):
    visible_sources = {item["source"] for item in visible}
    return {
        item["details"]["segment"] for item in ranger_notices.eligible(db, None, at)
        if item["details"]["kind"] == "closure" and item["source"] not in visible_sources
    }


def evaluate(entries, query, private_segments=()):
    adjacency, closed = network(entries, query["profile"], private_segments)
    direct = affected(entries, query, closed)
    meters, path = shortest(adjacency, query["start"], query["end"], query["maximum"])
    reason_ids = [item["details"]["segment"] for item in direct]
    if meters is None:
        return direct, {"status": "unverified", "meters": None, "segments": [],
                        "interrupted": sorted(set(reason_ids))}
    return [*path, *direct], {"status": "complete", "meters": meters,
                             "segments": [item["details"]["segment"] for item in path],
                             "interrupted": sorted(set(reason_ids))}
