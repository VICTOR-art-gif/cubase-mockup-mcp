"""Read symbolic MusicXML for Cubase, without assigning sampler-specific MIDI."""
from collections import defaultdict
from fractions import Fraction
from io import BytesIO
from pathlib import Path
from xml.etree import ElementTree as ET
import zipfile

from .xmlio import EditError

MAX_XML = 32 * 1024 * 1024
PITCH_CLASS = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}
BEAT_UNITS = {"whole": 4, "half": 2, "quarter": 1, "eighth": 0.5, "16th": 0.25, "32nd": 0.125}


def xml(data):
    if len(data) > MAX_XML or b"<!ENTITY" in data.upper().replace(b"\0", b""):
        raise EditError("MusicXML exceeds 32 MiB or declares unsupported XML entities")
    root = ET.fromstring(data)
    for element in root.iter():
        element.tag = element.tag.rsplit("}", 1)[-1]
    return root


def read_root(path: Path):
    if path.stat().st_size > MAX_XML:
        raise EditError("MusicXML exceeds 32 MiB")
    data = path.read_bytes()
    if path.suffix.lower() != ".mxl":
        return xml(data)
    try:
        with zipfile.ZipFile(BytesIO(data)) as bundle:
            container = bundle.getinfo("META-INF/container.xml")
            if container.file_size > MAX_XML:
                raise EditError("The MXL container is too large")
            rootfile = xml(bundle.read(container)).find("rootfiles/rootfile")
            if rootfile is None or not rootfile.get("full-path"):
                raise EditError("No MusicXML rootfile was declared in the MXL container")
            score = bundle.getinfo(rootfile.get("full-path"))
            if score.file_size > MAX_XML:
                raise EditError("The uncompressed MusicXML exceeds 32 MiB")
            return xml(bundle.read(score))
    except (KeyError, zipfile.BadZipFile) as exc:
        raise EditError("Could not read the compressed MusicXML score") from exc


def text(element, path, default=""):
    return (element.findtext(path) or "").strip() or default


def number(element, path, default=0):
    return Fraction(text(element, path, str(default)))


def meter(element):
    values = [sum(int(x) for x in b.text.split("+")) for b in element.findall("beats")]
    units = [int(x.text) for x in element.findall("beat-type")]
    if len(values) != 1 or len(units) != 1 or not values[0] or not units[0]:
        raise EditError("This MusicXML meter is not a single playable signature")
    return values[0], units[0]


def note_pitch(note, transpose):
    if note.find("unpitched") is not None:
        return -1
    step = text(note, "pitch/step")
    if step not in PITCH_CLASS:
        raise EditError("MusicXML note lacks a valid pitch")
    pitch = 12 * (int(text(note, "pitch/octave")) + 1) + PITCH_CLASS[step] + number(note, "pitch/alter") + transpose
    if pitch.denominator != 1 or not 0 <= pitch <= 127:
        raise EditError("A MusicXML pitch is microtonal or outside the MIDI range")
    return int(pitch)


def read_direction(item, beat, part, tempos, bar):
    direction_type = item.find("direction-type")
    staff, voice = text(item, "staff"), text(item, "voice")
    if direction_type is not None:
        for dynamics in item.findall("direction-type/dynamics/*"):
            if dynamics.tag != "other-dynamics":
                part["directions"].append((bar, {"beat": beat, "kind": "dynamic", "value": dynamics.tag,
                                                  "staff": staff, "voice": voice}))
        for words in item.findall("direction-type/words"):
            label = "".join(words.itertext()).strip()
            if label:
                part["directions"].append((bar, {"beat": beat, "kind": "technique", "value": label.casefold(),
                                                  "staff": staff, "voice": voice}))
    sound = item if item.tag == "sound" else item.find("sound")
    if sound is not None and any(sound.get(key) for key in ("dacapo", "dalsegno", "tocoda", "fine")):
        raise EditError("Expand the playback order of this score before preparing the mockup")
    if sound is not None and sound.get("tempo"):
        tempos.append((bar, beat, float(sound.get("tempo"))))
        return
    metronome = item.find("direction-type/metronome")
    if metronome is not None:
        unit = text(metronome, "beat-unit")
        if unit not in BEAT_UNITS:
            raise EditError(f"Unsupported MusicXML metronome beat unit {unit!r}")
        dots = len(metronome.findall("beat-unit-dot"))
        bpm = float(number(metronome, "per-minute")) * BEAT_UNITS[unit] * sum(0.5**i for i in range(dots + 1))
        if bpm > 0:
            tempos.append((bar, beat, bpm))


def read_part(element, details, lengths, tempos, signatures, warnings):
    part_id = element.get("id") or ""
    title, instrument = details.get(part_id, (part_id, ""))
    part = {"id": part_id, "name": title, "instrument": instrument, "notes": [], "directions": []}
    divisions = Fraction(1)
    signature = Fraction(4)
    transpose = {"": Fraction(0)}
    slurs = defaultdict(dict)
    for bar, measure in enumerate(element.findall("measure")):
        if measure.find(".//repeat") is not None or measure.find(".//ending") is not None:
            raise EditError("Expand written repeats and endings before preparing the mockup")
        label = measure.get("number", str(bar + 1))
        cursor = furthest = Fraction(0)
        previous_onset = None
        chord_marks = ()
        for item in measure:
            if item.tag == "attributes":
                divisions = number(item, "divisions", divisions)
                if divisions <= 0:
                    raise EditError(f"{title} bar {label}: MusicXML divisions must be positive")
                time = item.find("time")
                if time is not None:
                    beats, unit = meter(time)
                    signature = Fraction(beats * 4, unit)
                    signatures.append((bar, cursor, beats, unit))
                for setting in item.findall("transpose"):
                    transpose[setting.get("number", "")] = number(setting, "chromatic") + 12 * number(setting, "octave-change")
            elif item.tag in ("backup", "forward"):
                distance = number(item, "duration") / divisions
                cursor += distance if item.tag == "forward" else -distance
                if cursor < 0:
                    raise EditError(f"{title} bar {label}: invalid voice timing")
                furthest = max(furthest, cursor)
            elif item.tag in ("direction", "sound"):
                read_direction(item, max(0, cursor + number(item, "offset") / divisions), part, tempos, bar)
            elif item.tag == "note":
                if item.find("grace") is not None:
                    warnings.append(f"{title} bar {label}: grace notes need review")
                    continue
                length = number(item, "duration") / divisions
                if length <= 0:
                    raise EditError(f"{title} bar {label}: an ordinary note has no positive duration")
                chord = item.find("chord") is not None
                if not chord:
                    previous_onset = cursor
                    chord_marks = ()
                    cursor += length
                if previous_onset is None:
                    raise EditError(f"{title} bar {label}: a chord has no first note")
                furthest = max(furthest, previous_onset + length)
                if item.find("rest") is not None:
                    continue
                staff, voice = text(item, "staff", "1"), text(item, "voice", "1")
                marks = tuple(node.tag for node in item.findall("notations/articulations/*"))
                marks += tuple(node.tag for node in item.findall("notations/ornaments/*")
                               if node.tag in ("tremolo", "trill-mark", "mordent", "inverted-mordent", "turn"))
                if not chord:
                    chord_marks = marks
                active = slurs[staff, voice]
                slur_nodes = item.findall("notations/slur")
                for slur in slur_nodes:
                    if slur.get("type") == "start":
                        key = slur.get("number", "1")
                        active[key] = (staff, voice, len(part["notes"]), key)
                ties = {tie.get("type") for tie in item.findall("tie") + item.findall("notations/tied")}
                row = {"staff": staff, "voice": voice, "measure": label, "beat": previous_onset,
                       "duration": length, "pitch": note_pitch(item, transpose.get(staff, transpose[""])),
                       "marks": marks or chord_marks, "slurs": list(active.values()),
                       "tie_start": "start" in ties, "tie_stop": "stop" in ties, "velocity": None}
                if item.get("dynamics") is not None:
                    row["velocity"] = float(item.get("dynamics")) * 0.9
                part["notes"].append((bar, row))
                for slur in slur_nodes:
                    if slur.get("type") == "stop":
                        active.pop(slur.get("number", "1"), None)
        played = furthest if measure.get("implicit") == "yes" else max(signature, furthest)
        lengths[bar] = max(lengths.get(bar, 0), played)
    return part


def absolute_notes(notes, starts):
    opened, output = {}, []
    for bar, row in sorted(notes, key=lambda item: starts[item[0]] + item[1]["beat"]):
        row["beat"] += starts[bar]
        key = (row["staff"], row["voice"], row["pitch"])
        tie = opened.pop(key, None)
        if row["tie_stop"] and tie and tie["beat"] + tie["duration"] == row["beat"] and row["pitch"] >= 0:
            tie["duration"] += row["duration"]
            row = tie if row["tie_start"] else None
        else:
            output.append(row)
        if row is not None and row["tie_start"]:
            opened[key] = row
    return output


def read_musicxml(path: Path):
    try:
        root = read_root(path)
        if root.tag != "score-partwise":
            raise EditError("Export a score-partwise MusicXML file")
        details = {part.get("id"): (text(part, "part-name", part.get("id", "Part")),
                                     text(part, "score-instrument/instrument-name"))
                   for part in root.findall("part-list/score-part")}
        warnings, tempos, signatures, lengths = [], [], [], {}
        parts = [read_part(part, details, lengths, tempos, signatures, warnings) for part in root.findall("part")]
        starts, total = {}, Fraction(0)
        for bar, length in sorted(lengths.items()):
            starts[bar] = total
            total += length
        for part in parts:
            part["notes"] = absolute_notes(part["notes"], starts)
            part["directions"] = [{**row, "beat": starts[bar] + row["beat"]} for bar, row in part["directions"]]
        if not any(part["notes"] for part in parts):
            raise EditError("MusicXML contains no playable notes")
        tempo = {starts[bar] + offset: bpm for bar, offset, bpm in tempos}
        signatures = {starts[bar] + offset: (n, d) for bar, offset, n, d in signatures}
        if 0 not in tempo:
            tempo[0] = 120
            warnings.append("No explicit opening tempo. Used 120 BPM.")
        signatures.setdefault(0, (4, 4))
        return {"title": text(root, "work/work-title", text(root, "movement-title", path.stem)),
                "parts": parts, "end": total, "tempos": sorted(tempo.items()),
                "meters": [(beat, *m) for beat, m in sorted(signatures.items())],
                "warnings": list(dict.fromkeys(warnings))}
    except (ValueError, TypeError, ZeroDivisionError, OverflowError) as exc:
        if isinstance(exc, EditError):
            raise
        raise EditError(f"Invalid MusicXML notation: {exc}") from exc
