from collections import Counter
from decimal import Decimal

from .models import NoteFilter
from .xmlio import EditError, field, require, set_value, value


def timing(element, key, default=None):
    raw = value(element, key, default)
    return None if raw is None else Decimal(raw)


def part_events(archive, track):
    for pointer in field(track.node, "Events") or []:
        part = archive.graph.resolve(pointer)
        if part.get("class") != "MMidiPartEvent":
            continue
        content = require(archive.graph.object(part, "Node"), "MIDI part content")
        domain = value(field(content, "Domain"), "Type", value(field(track.node, "Domain"), "Type"))
        unit = {"0": "ticks", "1": "seconds"}.get(domain, "unknown")
        yield part, content, unit


def note_rows(archive, track, match: NoteFilter):
    if match.start is not None and match.end is not None and match.start >= match.end:
        raise EditError("Note filter requires start < end")
    if match.note_ids is not None and (not match.note_ids or len(set(match.note_ids)) != len(match.note_ids)):
        raise EditError("note_ids must be nonempty and unique")
    ids = set(match.note_ids or [])
    for part, content, unit in part_events(archive, track):
        if match.part_id is not None and part.get("ID") != match.part_id:
            continue
        if unit == "unknown" and (match.start is not None or match.end is not None):
            raise EditError("Time filter requires a supported MIDI part time base")
        for pointer in field(content, "Events") or []:
            note = archive.graph.resolve(pointer)
            if note.get("class") != "MMidiNote":
                continue
            note_id = note.get("ID")
            if ids and note_id not in ids:
                continue
            start = timing(note, "Start", "0")
            if (match.start is not None and start < match.start) or (match.end is not None and start >= match.end):
                continue
            pitch = int(value(note, "Data1", 0))
            if match.pitch is not None and pitch != match.pitch:
                continue
            attribute = archive.graph.object(field(note, "Additional Attributes"), "rAcS")
            text_objects = attribute.findall(".//obj[@class='ScTextAttrib']") if attribute is not None else []
            techniques = sorted({
                text for node in text_objects for text in
                [value(node, "PlaybackTechniqueID"), value(node, "String")] if text
            })
            if match.articulation is not None and match.articulation not in techniques:
                continue
            yield {
                "id": note_id, "part_id": part.get("ID"), "part": value(content, "Name"),
                "part_start": str(timing(part, "Start", "0")), "start": str(start), "unit": unit,
                "pitch": pitch, "velocity": int(value(note, "Data2")),
                "duration": str(timing(note, "Length")), "articulations": techniques,
            }, part, content, note


def bounded_midi(data, minimum, name):
    if not minimum <= data <= 127:
        raise EditError(f"{name} {data} is outside {minimum}..127")
    return data


def edit_notes(archive, track, edit, edited_note_ids, reference_counts: Counter):
    matches = list(note_rows(archive, track, edit.match))
    if len(matches) != edit.expected_count:
        raise EditError(f"{track.name}: expected {edit.expected_count} notes, found {len(matches)}")
    if edit.match.note_ids is not None and set(edit.match.note_ids) != {row["id"] for row, *_ in matches}:
        raise EditError("Some requested note IDs did not match")
    if edit.pitch is not None and edit.transpose is not None:
        raise EditError("Choose pitch or transpose")
    if edit.velocity is not None and edit.velocity_delta is not None:
        raise EditError("Choose velocity or velocity_delta")
    if edit.duration is not None and edit.duration_delta is not None:
        raise EditError("Choose duration or duration_delta")
    timing_edit = any(item is not None for item in (edit.shift, edit.duration, edit.duration_delta))
    pitch_edit = edit.pitch is not None or edit.transpose is not None
    velocity_edit = edit.velocity is not None or edit.velocity_delta is not None
    if not (timing_edit or pitch_edit or velocity_edit):
        raise EditError("Specify at least one note change")
    changed = []
    reorder = set()
    for row, part, content, note in matches:
        note_id = row["id"]
        if not note_id or note_id in edited_note_ids or reference_counts[note_id] > 1:
            raise EditError(f"Note {note_id} is shared or already targeted by this batch")
        edited_note_ids.add(note_id)
        after = dict(row)
        if pitch_edit:
            pitch = edit.pitch if edit.pitch is not None else row["pitch"] + edit.transpose
            set_value(note, "Data1", bounded_midi(pitch, 0, "MIDI pitch"), tag="int")
            after["pitch"] = pitch
        if velocity_edit:
            velocity = edit.velocity if edit.velocity is not None else row["velocity"] + edit.velocity_delta
            set_value(note, "Data2", bounded_midi(velocity, 1, "MIDI velocity"))
            if field(note, "HrData") is not None:
                set_value(note, "HrData", Decimal(velocity) / 128)
            after["velocity"] = velocity
        if timing_edit:
            if edit.time_unit != row["unit"] or row["unit"] not in ("ticks", "seconds"):
                raise EditError(f"Note {note_id}: use time_unit={row['unit']} as shown by note listing")
            start = Decimal(row["start"]) + (edit.shift or 0)
            duration = edit.duration if edit.duration is not None else Decimal(row["duration"]) + (edit.duration_delta or 0)
            if start < 0 or duration <= 0 or start + duration > timing(part, "Length", "0"):
                raise EditError(f"Note {note_id}: requested timing runs outside its existing MIDI part")
            if edit.shift is not None:
                set_value(note, "Start", start, tag="float")
                reorder.add(field(content, "Events"))
            if edit.duration is not None or edit.duration_delta is not None:
                set_value(note, "Length", duration)
            after.update(start=str(start), duration=str(duration))
        changed.append({"before": row, "after": after})
    for events in reorder:
        # Preserve relative order at identical time, including controller changes and articulations.
        events[:] = sorted(events, key=lambda event: timing(archive.graph.resolve(event), "Start", "0"))
    return changed
