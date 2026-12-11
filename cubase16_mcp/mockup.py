"""Convert reviewed notation into an editable Cubase archive using its own Expression Maps."""
import json
import math
import subprocess
import sys
from collections import Counter
from decimal import Decimal
from pathlib import Path
from xml.etree import ElementTree as ET

from .archives import Archive
from .expression import resolve_slot, slot_entries
from .musicxml import read_musicxml
from .tempo import TICKS_PER_QUARTER
from .xmlio import EditError, field, require, set_value, value, write_new_xml

SCORE_FILE_TYPES = {".xml", ".musicxml", ".mxl"}
PHOTO_FILE_TYPES = {".pdf", ".jpg", ".jpeg", ".png", ".heic", ".heif", ".tif", ".tiff", ".webp", ".bmp"}
BASE_VELOCITY = {"ppp": 32, "pp": 42, "p": 54, "mp": 64, "mf": 80, "f": 94, "ff": 108, "fff": 120}

# Reuse only the notation reader. The performance engine and MIDI exporter are not imported.
READ_SCORE = """
from dataclasses import asdict
import json
import sys
from pathlib import Path
from scoretocss.parser import MAX_XML, ScoreError, parse
src = Path(sys.argv[1])
try:
    if src.stat().st_size > MAX_XML:
        raise ScoreError("MusicXML exceeds the parser's 32 MiB limit")
    print(json.dumps(asdict(parse(src.read_bytes(), src.name)), ensure_ascii=False))
except (ScoreError, OSError, ValueError) as exc:
    print(str(exc), file=sys.stderr)
    raise SystemExit(1)
"""


def read_score(source, reader_root):
    source = Path(source).expanduser().resolve(strict=True)
    if source.suffix.lower() not in SCORE_FILE_TYPES:
        raise EditError("Use a MusicXML transcription for score preparation")
    if reader_root is None:
        return read_musicxml(source)
    if not (reader_root / "scoretocss" / "parser.py").is_file():
        raise EditError("Configure --score-parser-root to the ScoreToCSS checkout for its MusicXML reader")
    try:
        result = subprocess.run(
            [sys.executable, "-c", READ_SCORE, str(source)], cwd=reader_root,
            capture_output=True, text=True, timeout=45, check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise EditError("The MusicXML reader timed out") from exc
    if result.returncode:
        raise EditError(result.stderr.strip() or "The MusicXML reader could not parse the score")
    return json.loads(result.stdout)


def tick(beats):
    if not math.isfinite(beats) or beats < 0:
        raise EditError(f"Invalid MusicXML position {beats}")
    return round(beats * TICKS_PER_QUARTER)


def inspect_score(source, reader_root):
    path = Path(source).expanduser().resolve(strict=True)
    if path.suffix.lower() in PHOTO_FILE_TYPES:
        return {"mode": "transcription_needed", "source": str(path),
                "recommended_next_artifact": "Reviewed MusicXML transcription",
                "review": ["part and staff layout", "clefs, key and meter", "rhythm, pitches and repeats",
                           "dynamics and articulation marks", "ambiguous bars in the original image"]}
    score = read_score(path, reader_root)
    return {"mode": "score_read", "title": score["title"],
            "parts": [part_summary(part) for part in score["parts"]],
            "warnings": score["warnings"], **timing_map(score)}


def part_summary(part):
    marks = Counter(mark for note in part["notes"] for mark in note["marks"])
    directions = Counter(d["value"] for d in part["directions"] if d["kind"] == "technique")
    return {"part_id": part["id"], "name": part["name"], "instrument": part["instrument"],
            "notes": len(part["notes"]), "marks": dict(marks),
            "technique_directions": dict(directions),
            "slurred_notes": sum(bool(note["slurs"]) for note in part["notes"])}


def timing_map(score):
    return {
        "tempo": [{"tick": tick(beat), "bpm": bpm} for beat, bpm in score["tempos"]],
        "meter": [{"tick": tick(beat), "numerator": numerator, "denominator": denominator}
                  for beat, numerator, denominator in score["meters"]],
    }


def prepare_archive(source, archive_path, bindings, reader_root, output):
    if not bindings:
        raise EditError("Provide one or more mappings from score part IDs to Cubase tracks")
    score = read_score(source, reader_root)
    archive = Archive(archive_path)
    parts = {part["id"]: part for part in score["parts"]}
    if len(parts) != len(score["parts"]):
        raise EditError("The score contains duplicate part IDs")
    report = {"mode": "preview", "cubase_modified": False, "title": score["title"],
              "tracks": [], "unmapped_parts": [], "unmapped_articulations": [],
              "warnings": score["warnings"], **timing_map(score)}
    targets = set()
    mapped = set()
    duration = max(1, tick(score["end"]))
    for binding in bindings:
        track = archive.find(binding.track)
        part = require(parts.get(binding.part_id), f"score part {binding.part_id}")
        if binding.part_id in mapped or track.id in targets:
            raise EditError("Each score part and destination track may appear once")
        mapped.add(binding.part_id)
        targets.add(track.id)
        if not part["notes"]:
            continue
        native_map = archive.map(track)
        mappings = resolve_note_mappings(archive, track, native_map, binding.slots)
        missing = Counter()
        counts = place_notes(archive, track, part, duration, mappings, missing)
        report["tracks"].append({"track": track.name, "part_id": part["id"],
                                 "expression_map": value(native_map, "name"), **counts})
        report["unmapped_articulations"].extend(
            {"part_id": part["id"], "part": part["name"], "measure": measure, "mark": mark, "notes": count}
            for (measure, mark), count in sorted(missing.items())
        )
    report["unmapped_parts"] = [part_summary(part) for key, part in parts.items()
                                 if part["notes"] and key not in mapped]
    if not report["tracks"]:
        raise EditError("No mapped score part has playable notes")
    if output is not None:
        write_new_xml(archive.root, Path(output).expanduser(), ".xml")
        report.update(mode="offline_file", output=output)
    return report


def resolve_note_mappings(archive, track, native_map, bindings):
    if not bindings:
        return {}
    if value(track.device, "IMapState") != "1":
        raise EditError(f"{track.name}: enable its Expression Map before exporting the template")
    entries = slot_entries(archive.graph, require(native_map, f"{track.name} Expression Map"))
    result = {}
    for mark, selector in bindings.items():
        row, _, visuals = resolve_slot(entries, selector)
        if not visuals or any(value(visual, "articulationtype") != "0" for visual in visuals):
            raise EditError(f"{track.name}: {row['name']!r} needs note-attribute articulations")
        identifiers = tuple((value(visual, "text"), value(visual, "techniqueID"), value(visual, "ptaID"))
                            for visual in visuals)
        if any(not all(fields) for fields in identifiers):
            raise EditError(f"{track.name}: {row['name']!r} has incomplete native technique IDs")
        result[mark] = identifiers
    return result


def note_marks(note, directions, previous):
    marks = set(note["marks"])
    for kind in ("technique", "dynamic"):
        chosen = next((d for d in reversed(directions) if d["beat"] <= note["beat"] and d["kind"] == kind
                       and d["staff"] in ("", note["staff"]) and d["voice"] in ("", note["voice"])), None)
        if kind == "technique" and chosen:
            marks.add(chosen["value"])
        if kind == "dynamic":
            velocity = BASE_VELOCITY.get(chosen["value"], 80) if chosen else 80
    if note["slurs"]:
        continuous = previous and previous["beat"] < note["beat"] and (
            previous["beat"] + previous["duration"] + 1e-6 >= note["beat"]
            and set(previous["slurs"]).intersection(note["slurs"]))
        marks.add("legato" if continuous else "legato-first")
    if note["velocity"] is not None:
        velocity = min(127, max(1, round(note["velocity"])))
    return marks, velocity


def place_notes(archive, track, part, duration, mappings, missing):
    if track.event.get("class") not in ("MInstrumentTrackEvent", "MMidiTrackEvent"):
        raise EditError(f"{track.name} is not an archived MIDI or instrument track")
    domain = require(field(track.node, "Domain"), f"{track.name} time base")
    if value(domain, "Type") != "0":
        raise EditError(f"{track.name} has a linear time base; export a musical-time-base template")
    events = field(track.node, "Events")
    if events is None:
        events = ET.SubElement(track.node, "list", name="Events", type="obj")
    old_parts = [event for event in events if archive.graph.resolve(event).get("class") == "MMidiPartEvent"]
    shared_contents = Counter(
        archive.graph.object(archive.graph.resolve(pointer), "Node")
        for other in archive.tracks for pointer in field(other.node, "Events") or []
        if archive.graph.resolve(pointer).get("class") == "MMidiPartEvent"
    )
    if any(shared_contents[archive.graph.object(archive.graph.resolve(event), "Node")] > 1 for event in old_parts):
        raise EditError(f"{track.name} contains shared MIDI parts")
    removed = {node for part_event in old_parts for node in part_event.iter("obj")}
    removed_definitions = {node.get("ID") for node in removed if node.get("class") and node.get("ID")}
    if any(node not in removed and not node.get("class") and node.get("ID") in removed_definitions
           for node in archive.root.iter("obj")):
        raise EditError(f"{track.name} has a template MIDI part referenced by another track version")
    # Keep the template's other event types, routing, plug-in state, maps and compensation.
    events[:] = [event for event in events if event not in old_parts]
    part_event = archive.graph.new_object("MMidiPartEvent")
    set_value(part_event, "Start", 0, tag="float")
    set_value(part_event, "Length", duration, tag="float")
    content = archive.graph.new_object("MMidiPart")
    content.set("name", "Node")
    set_value(content, "Name", part["name"], tag="string", wide=True)
    part_domain = ET.SubElement(content, "member", name="Domain")
    set_value(part_domain, "Type", 0, tag="int")
    destination = ET.SubElement(content, "list", name="Events", type="obj")
    part_event.append(content)
    events.append(part_event)
    length_field = field(track.event, "Length")
    if length_field is not None and Decimal(length_field.get("value")) < duration:
        set_value(track.event, "Length", duration)
    previous = {}
    collections = {}
    directions = sorted(part["directions"], key=lambda row: row["beat"])
    marked = 0
    for row in part["notes"]:
        if row["pitch"] < 0:
            raise EditError(f"{part['name']} bar {row['measure']}: the unpitched note needs an instrument pitch map")
        identity = row["staff"], row["voice"]
        onset, preceding = previous.get(identity, (None, None))
        if onset is None or onset["beat"] != row["beat"]:
            onset, preceding = row, onset
            previous[identity] = onset, preceding
        marks, velocity = note_marks(row, directions, preceding)
        combination = "+".join(sorted(marks))
        for mark in sorted(marks):
            if mark not in mappings and combination not in mappings:
                missing[row["measure"], mark] += 1
        techniques = mappings.get(combination)
        if techniques is None:
            found = {mappings[mark] for mark in marks if mark in mappings}
            if len(found) > 1:
                raise EditError(f"{part['name']} bar {row['measure']}: map the marked articulation combination")
            techniques = next(iter(found), ())
        midi_note = archive.graph.new_object("MMidiNote")
        start = tick(row["beat"])
        length = max(1, tick(row["beat"] + row["duration"]) - start)
        fields = (("Start", start, "float"), ("Data1", row["pitch"], "int"), ("Data2", velocity, "int"),
                  ("HrData", Decimal(velocity) / 128, "float"), ("PreNoteOn", 0, "int"),
                  ("OneShotDef", 0, "int"), ("Length", length, "float"), ("Data3", 0, "int"),
                  ("pitchFlags", 32 if techniques else 0, "int"), ("OffVelocity", 0, "float"))
        for name, data, tag in fields:
            set_value(midi_note, name, data, tag=tag)
        if techniques:
            marked += 1
            if techniques not in collections:
                collections[techniques] = make_articulation_collection(archive, techniques)
            attrs = ET.SubElement(midi_note, "member", name="Additional Attributes")
            ET.SubElement(attrs, "obj", name="rAcS", ID=collections[techniques].get("ID"))
        destination.append(midi_note)
    return {"notes": len(destination), "native_articulation_notes": marked, "replaced_template_parts": len(old_parts)}


def make_articulation_collection(archive, techniques):
    collection = archive.graph.new_object("CmAttribCollection")
    set_value(collection, "ownership", 2, tag="int")
    entries = ET.SubElement(collection, "list", name="obj", type="obj")
    for text, technique_id, appearance_id in techniques:
        attribute = archive.graph.new_object("ScTextAttrib")
        numbers = {"voiceIndexOnStave": -1, "staveIndex": -1, "SuppressPlayback": 0,
                   "Visibility": 0, "Size": 12, "Style": 0, "Flags": 0, "Set": 0, "ID": 0,
                   "color": 0, "Melisma": 0, "Page Flags": 9, "Verse": 0, "ResetGroupIndex": -1}
        for key, data in numbers.items():
            set_value(attribute, key, data, tag="int")
        for key in ("x", "y"):
            set_value(attribute, key, 0, tag="float")
        for key, data in (("String", text), ("PlaybackTechniqueID", technique_id),
                          ("PlayingTechniqueAppearanceID", appearance_id)):
            set_value(attribute, key, data, tag="string", wide=True)
        entries.append(attribute)
    archive.root.append(collection)
    return collection
