from collections import Counter
from decimal import Decimal, ROUND_CEILING, ROUND_HALF_UP

from .notes import part_events, timing
from .xmlio import EditError, field, require, set_value, value

CONTROLLER = "MMidiController"
MAX_POINTS = 100_000


def cc_rows(archive, track, part_id, cc):
    for part, content, unit in part_events(archive, track):
        if part_id is not None and part.get("ID") != part_id:
            continue
        for pointer in field(content, "Events") or []:
            event = archive.graph.resolve(pointer)
            if event.get("class") != CONTROLLER:
                continue
            number = int(value(event, "Data1"))
            if cc is not None and number != cc:
                continue
            yield {"id": event.get("ID"), "part_id": part.get("ID"), "unit": unit,
                   "position": str(timing(event, "Start", "0")), "controller": number,
                   "value": int(value(event, "Data2")), "normalized": value(event, "HrData"),
                   "native_curve": field(event, "Curve") is not None or field(event, "CuTy") is not None}


def draw(edit):
    anchors = sorted((p.position, p.value) for p in edit.points)
    if len({position for position, _ in anchors}) != len(anchors):
        raise EditError("CC positions must be unique within a draw operation")
    if edit.curve == "step":
        if edit.sample_interval is not None:
            raise EditError("sample_interval is for linear or smooth curves")
        return dict(anchors)
    if len(anchors) < 2 or edit.sample_interval is None:
        raise EditError("Linear and smooth CC curves need two or more anchors and a sample_interval")
    interval = edit.sample_interval
    if sum(((b - a) / interval).to_integral_value(rounding=ROUND_CEILING)
           for (a, _), (b, _) in zip(anchors, anchors[1:])) + 1 > MAX_POINTS:
        raise EditError(f"CC curve exceeds {MAX_POINTS} points. Increase sample_interval.")
    points = dict(anchors)
    for (a, low), (b, high) in zip(anchors, anchors[1:]):
        count = int(((b - a) / interval).to_integral_value(rounding=ROUND_CEILING))
        previous = low
        for index in range(1, count):
            position = a + index * interval
            t = (position - a) / (b - a)
            if edit.curve == "smooth":
                t = t * t * (3 - 2 * t)
            sampled = int((low + t * (high - low)).to_integral_value(rounding=ROUND_HALF_UP))
            if sampled != previous:
                points[position] = sampled
                previous = sampled
    return points


def edit_cc(archive, track, edits, content_counts: Counter, event_refs: Counter):
    parts = {part.get("ID"): (part, content, unit) for part, content, unit in part_events(archive, track)}
    reports = []
    for edit in edits:
        part, content, unit = require(parts.get(edit.part_id), f"MIDI part {edit.part_id} of {track.name}")
        if content_counts[content] != 1:
            raise EditError(f"MIDI part {edit.part_id} shares its event data with another part")
        if edit.time_unit != unit:
            raise EditError(f"MIDI part {edit.part_id} uses {unit}")
        events = require(field(content, "Events"), "MIDI part event list")
        length = timing(part, "Length", "0")
        start, end = edit.replace_start, edit.replace_end
        if (start is None) != (end is None) or (start is not None and not start <= end <= length):
            raise EditError("Provide both range endpoints within the MIDI part, in ascending order")
        points = draw(edit)
        if not points and start is None:
            raise EditError("Provide CC points or a range to erase")
        if any(position >= length for position in points):
            raise EditError("CC points must precede the end of the existing MIDI part")
        if start is not None and any(not start <= position <= end for position in points):
            raise EditError("CC points must be inside the requested replacement range")
        replaced = 0
        kept = []
        added = set()
        for pointer in events:
            event = archive.graph.resolve(pointer)
            position = timing(event, "Start", "0")
            target = event.get("class") == CONTROLLER and value(event, "Data1") == str(edit.controller)
            if not target or not (position in points or (start is not None and start <= position <= end)):
                kept.append(pointer)
                continue
            if pointer is not event or event_refs[event.get("ID")] > 1:
                raise EditError("A matching CC event is shared and cannot be replaced independently")
            replaced += 1
        for position, level in sorted(points.items()):
            event = archive.graph.new_object(CONTROLLER)
            set_value(event, "Start", position, tag="float")
            set_value(event, "Data1", edit.controller, tag="int")
            set_value(event, "Data2", level, tag="int")
            set_value(event, "HrData", Decimal(level) / 127, tag="float")
            set_value(event, "PreNoteOn", 0, tag="int")
            set_value(event, "OneShotDef", 0, tag="int")
            kept.append(event)
            added.add(event)
        events[:] = sorted(kept, key=lambda node: (
            timing(archive.graph.resolve(node), "Start", "0"), node not in added
        ))
        reports.append({"part_id": edit.part_id, "controller": edit.controller,
                        "inserted": len(points), "removed": replaced,
                        "examples": [{"position": str(position), "value": points[position]}
                                     for position in sorted(points)[:8]]})
    return reports
