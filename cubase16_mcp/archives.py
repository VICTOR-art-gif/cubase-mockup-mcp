from collections import Counter
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from xml.etree import ElementTree as ET

from .cc import edit_cc
from .expression import edit_slots, map_visuals, read_map
from .notes import edit_notes, part_events, timing
from .xmlio import EditError, Graph, field, read_xml, require, set_value, value, write_new_xml

TRACK_CLASSES = {"MInstrumentTrackEvent", "MMidiTrackEvent", "MAudioTrackEvent",
                 "MDeviceTrackEvent", "MGroupTrackEvent", "MFXTrackEvent"}


@dataclass
class Track:
    event: ET.Element
    node: ET.Element
    device: ET.Element | None
    attributes: ET.Element | None

    @property
    def name(self):
        return value(self.node, "Name", "")

    @property
    def id(self):
        return self.event.get("ID")

    @property
    def bus(self):
        return value(field(self.attributes, "OwnInputBus"), "Bus UID")


class Archive:
    def __init__(self, source: str):
        self.path = Path(source).expanduser().resolve()
        if self.path.suffix.lower() != ".xml":
            raise EditError("Expected an exported Cubase track archive (.xml)")
        self.root = read_xml(self.path, "tracklist2")
        self.graph = Graph(self.root)
        tracks = require(field(self.root, "track"), "archive track list")
        self.tracks = list(self._tracks(tracks))
        self.next_runtime_id = 1 + max(
            (int(x.get("value")) for x in self.root.iter("int")
             if x.get("name") == "RuntimeID" and x.get("value", "").isdigit()), default=0
        )

    def _tracks(self, entries, ancestors=frozenset()):
        for pointer in entries:
            event = self.graph.resolve(pointer)
            if event in ancestors:
                raise EditError("Cyclic track folder")
            kind = event.get("class")
            if kind == "MFolderTrack":
                node = self.graph.object(event, "Node")
                group = self.graph.object(event, "GroupTrackEvent")
                if group is not None:
                    yield from self._tracks([group], ancestors | {event})
                yield from self._tracks(field(node, "Tracks") or [], ancestors | {event})
            elif kind in TRACK_CLASSES:
                node = self.graph.object(event, "Node")
                if node is not None:
                    device = self.graph.object(event, "Track Device")
                    yield Track(event, node, device, field(device, "DeviceAttributes"))

    def find(self, selector):
        if selector.startswith("id:"):
            matches = [track for track in self.tracks if track.id == selector[3:]]
        else:
            matches = [track for track in self.tracks if track.name == selector]
        if len(matches) != 1:
            raise EditError(f"Track {selector!r} matched {len(matches)} entries. Use its id:<ID>.")
        return matches[0]

    def modifiers(self, track):
        attrs = track.attributes
        chain = field(field(field(attrs, "Midi Channel"), "MidiInsertFolder"), "Midi Inserts")
        candidates = [self.graph.resolve(node) for node in chain] if chain is not None else []
        return next((node for node in candidates if node.get("class") == "TrackParaEffect"
                     and value(node, "Name") == "MIDI Modifiers"), None)

    def synth(self, track):
        return field(track.attributes, "Synth Slot")

    def map(self, track):
        return self.graph.object(track.device, "InstrumentMap")

    def bus_name(self, number):
        if number in (None, "0"):
            return "No Bus" if number == "0" else None
        names = [t.name for t in self.tracks if t.bus == number]
        return names[0] if len(names) == 1 else None

    def route_slots(self, attributes):
        return field(field(attributes, "SendFolder"), "Slot")

    def inspect(self):
        tracks = []
        for track in self.tracks:
            plugin = field(self.synth(track), "Plugin")
            instrument_map = self.map(track)
            mods = self.modifiers(track)
            output = value(field(track.attributes, "OutputBusValue"), "Value")
            channel = value(track.device, "Midi Channel", value(track.device, "MidiChannel"))
            tracks.append({
                "track": f"id:{track.id}", "name": track.name, "type": track.event.get("class"),
                "instrument": value(plugin, "Plugin Name"),
                "map": value(instrument_map, "name"),
                "transpose": value(field(mods, "Transpose"), "Value"),
                "midi_modifier_delay_ms": value(field(mods, "Delay"), "Value"),
                "midi_channel": None if channel is None else "any" if channel == "-1" else int(channel) + 1,
                "audio_output": self.bus_name(output), "audio_output_bus_uid": output, "own_bus_uid": track.bus,
                "midi_parts": [{"id": part.get("ID"), "name": value(content, "Name"), "unit": unit,
                               "start": str(timing(part, "Start", "0")), "length": str(timing(part, "Length"))}
                              for part, content, unit in part_events(self, track)],
            })
        return {"source": str(self.path), "tracks": tracks, "mode": "offline_read"}

    def note_references(self):
        return Counter(self.graph.resolve(note).get("ID") for track in self.tracks
                       for _, content, _ in part_events(self, track)
                       for note in field(content, "Events") or [])

    def destination(self, name, *, send=False):
        if name == "No Bus":
            return "0"
        target = self.find(name)
        ident = value(target.attributes, "IDString", "")
        accepted = ("GroupChannel", "FXChannel") if send else ("GroupChannel", "FXChannel", "OutputChannel")
        if not target.bus or not ident.startswith(accepted):
            raise EditError(f"{name!r} is not an exported audio destination bus")
        if sum(t.bus == target.bus for t in self.tracks) != 1:
            raise EditError(f"Bus UID {target.bus} is ambiguous")
        return target.bus

    def check_routes(self, changes: list[tuple[str | None, str]]):
        graph = {}
        for track in self.tracks:
            if not track.bus:
                continue
            params = [field(track.attributes, "OutputBusValue")]
            params.extend(field(slot, "Output") for slot in self.route_slots(track.attributes) or [])
            graph[track.bus] = {value(param, "Value") for param in params} - {None, "0"}
        for source, dest in changes:
            if source is None or dest == "0":
                continue
            seen = set()
            pending = [dest]
            while pending:
                bus = pending.pop()
                if bus == source:
                    raise EditError(f"Requested routing creates a feedback loop at bus {source}")
                if bus not in seen:
                    seen.add(bus)
                    pending.extend(graph.get(bus, ()))

    def replace_instrument(self, target, donor_archive, donor):
        target_slot = require(self.synth(target), f"{target.name} instrument slot")
        donor_slot = require(donor_archive.synth(donor), f"{donor.name} instrument slot")
        plugin = field(donor_slot, "Plugin")
        if plugin is None or field(plugin, "audioComponent") is None:
            raise EditError("The donor must have a loaded VST3 with serialized component state")
        copy, detached = self.graph.copy_from(donor_archive.graph, plugin)
        if detached:
            self.root.extend(detached)
        old = field(target_slot, "Plugin")
        target_outputs = field(target_slot, "Output Channels")
        donor_outputs = require(field(donor_slot, "Output Channels"), "donor VST3 outputs")
        require(primary_output(donor_outputs), "donor main instrument output")
        existing_primary = primary_output(target_outputs)
        new_outputs = deepcopy(donor_outputs)
        new_primary = require(primary_output(new_outputs), "donor main instrument output")
        primary_entry = next(entry for entry in new_outputs if field(entry, "Output Channel") is new_primary)
        if existing_primary is not None:
            replace(primary_entry, new_primary, existing_primary)
        else:
            # A blank track may have no modeled main output. Seed the donor layout
            # with this track's channel settings, including its own object references.
            for prop in list(new_primary):
                original = field(target.attributes, prop.get("name"))
                if original is not None:
                    substitute, definitions = self.graph.copy_from(self.graph, original)
                    replace(new_primary, prop, substitute)
                    self.root.extend(definitions)
            if any(node.get("ID") and node.get("ID") not in self.graph.definitions
                   for node in new_primary.iter("obj")):
                raise EditError("The donor's main output depends on channel settings absent from the target")
        runtime_id = value(old, "RuntimeID", self.next_runtime_id)
        if old is None or field(old, "RuntimeID") is None:
            self.next_runtime_id += 1
        if field(copy, "RuntimeID") is not None:
            set_value(copy, "RuntimeID", runtime_id)
        donor_instance = value(copy, "IDString", "")
        if donor_instance:
            kind = donor_instance.partition("-")[0]
            # The instrument type UID is unchanged. The instance ID is unique to this target.
            original_kind, _, original_instance = value(old, "IDString", "").partition("-")
            instance = original_instance if original_kind == kind and original_instance else str(runtime_id)
            set_value(copy, "IDString", f"{kind}-{instance}")
        previous = value(old, "Plugin Name")
        replace(target_slot, old, copy)
        replace(target_slot, target_outputs, new_outputs)
        set_value(target_slot, "Plugin isA", value(donor_slot, "Plugin isA", "VstCtrlInternalEffect"), tag="string")
        set_value(target_slot, "State", value(donor_slot, "State", "1"), tag="int")
        set_value(target.attributes, "hasVSTi", 1, tag="int")
        return {"before": previous, "after": value(copy, "Plugin Name"), "donor": donor.name,
                "donor_archive": str(donor_archive.path)}

    def edit_map(self, track, edit):
        old = self.map(track)
        if edit.source is not None:
            origin, source = read_map(edit.source)
        else:
            origin, source = self.graph, require(old, f"{track.name} expression map")
        if not (edit.source or edit.name or edit.slots):
            raise EditError("Specify a map source, name or sound slot changes")
        copy, detached = self.graph.copy_from(origin, source)
        copy.tag = "obj"
        copy.set("class", "PInstrumentMap")
        copy.set("name", "InstrumentMap")
        if not copy.get("ID"):
            copy.set("ID", str(self.graph.next_id))
            self.graph.next_id += 1
        name = edit.name or f"{value(source, 'name')} - {track.name}"
        if any(other is not track and value(self.map(other), "name") == name for other in self.tracks):
            raise EditError(f"Expression Map name {name!r} is used by another track")
        set_value(copy, "name", name, tag="string", wide=True)
        if edit.source:
            missing = self.techniques(track) - {
                value(view, "techniqueID") for view in map_visuals(self.graph, copy)
            }
            if missing:
                raise EditError(f"The replacement map is missing techniques used by existing notes: {sorted(missing)}")
        changes = edit_slots(self.graph, copy, edit.slots)
        self.root.extend(detached)
        reference = field(track.device, "InstrumentMap")
        replace(track.device, reference, copy)
        if reference is old and old is not None:
            # Keep the old definition available to any other original map aliases.
            old.attrib.pop("name", None)
            definitions = {entry.get("ID") for entry in old.iter("obj") if entry.get("class")}
            if any(pointer.get("ID") in definitions and not pointer.get("class")
                   for pointer in self.root.iter("obj")):
                self.root.append(old)
        set_value(track.device, "IMapName", name, tag="string", wide=True)
        if old is None:
            set_value(track.device, "IMapState", 1, tag="int")
        return {"before": value(old, "name"), "after": name, "slot_changes": changes}

    def techniques(self, track):
        found = set()
        for _, content, _ in part_events(self, track):
            for pointer in field(content, "Events") or []:
                event = self.graph.resolve(pointer)
                attributes = self.graph.object(field(event, "Additional Attributes"), "rAcS")
                if attributes is not None:
                    found.update(value(item, "PlaybackTechniqueID") for item in attributes.iter("obj")
                                 if item.get("class") == "ScTextAttrib")
        return found - {None, ""}

    def patch(self, edits, output):
        if not edits:
            raise EditError("At least one track edit is required")
        targets = [(self.find(edit.track), edit) for edit in edits]
        if len({track.event for track, _ in targets}) != len(targets):
            raise EditError("Supply one edit object per target track")
        note_counts = self.note_references() if any(edit.notes for _, edit in targets) else Counter()
        cc_requested = any(edit.cc for _, edit in targets)
        cc_contents = (Counter(content for track in self.tracks for _, content, _ in part_events(self, track))
                       if cc_requested else Counter())
        cc_refs = (Counter(node.get("ID") for node in self.root.iter("obj") if node.get("ID"))
                   if cc_requested else Counter())
        route_changes = []
        results = []
        edited_notes = set()
        donors = {self.path: self}
        # Copy before changing any donor settings. All instrument requests use input archive state.
        original_self_donor = None
        for spec in (edit.instrument_from for _, edit in targets if edit.instrument_from):
            if spec.archive:
                donor_path = Path(spec.archive).expanduser().resolve()
                if donor_path not in donors:
                    donors[donor_path] = Archive(str(donor_path))
            else:
                donor_path = self.path
            if donor_path == self.path and original_self_donor is None:
                original_self_donor = Archive(str(self.path))
                donors[self.path] = original_self_donor

        for track, edit in targets:
            result = {"track": track.name, "id": track.id}
            if edit.instrument_from:
                spec = edit.instrument_from
                donor_path = Path(spec.archive).expanduser().resolve() if spec.archive else self.path
                donor_archive = donors[donor_path]
                result["instrument"] = self.replace_instrument(track, donor_archive, donor_archive.find(spec.track))
            if edit.expression_map:
                result["expression_map"] = self.edit_map(track, edit.expression_map)
            if edit.notes:
                rows = [change for rule in edit.notes
                        for change in edit_notes(self, track, rule, edited_notes, note_counts)]
                result["notes"] = {"count": len(rows), "examples": rows[:8]}
            if edit.cc:
                result["cc"] = edit_cc(self, track, edit.cc, cc_contents, cc_refs)
            self.set_track_values(track, edit, result)
            routing = self.set_routing(track, edit, result)
            route_changes.extend(routing)
            if len(result) == 2:
                raise EditError(f"{track.name}: empty track edit")
            results.append(result)
        self.check_routes(route_changes)
        if output is not None:
            if Path(output).expanduser().resolve() == self.path:
                raise EditError("Choose a new output path")
            write_new_xml(self.root, Path(output).expanduser(), ".xml")
        return {"mode": "offline_file" if output else "preview", "cubase_modified": False,
                "output": output, "tracks": results,
                "import": {"events": any(edit.notes or edit.cc for _, edit in targets),
                           "channel_and_inspector": any(any([edit.instrument_from, edit.expression_map,
                               edit.transpose is not None, edit.midi_modifier_delay_ms is not None,
                               edit.midi_channel is not None, edit.audio_output is not None, edit.sends])
                               for _, edit in targets)}}

    def set_track_values(self, track, edit, result):
        for key, label, desired in (
            ("transpose", "Transpose", edit.transpose),
            ("midi_modifier_delay_ms", "Delay", edit.midi_modifier_delay_ms),
        ):
            if desired is None:
                continue
            mods = require(self.modifiers(track), f"{track.name} MIDI Modifiers")
            param = require(field(mods, label), f"MIDI Modifiers {label}")
            before = value(param, "Value")
            if not int(value(param, "Min")) <= desired <= int(value(param, "Max")):
                raise EditError(f"{track.name}: {label} {desired} outside native range")
            set_value(param, "Value", desired)
            result[key] = {"before": int(before), "after": desired}
        if edit.midi_channel is not None:
            device = require(track.device, f"{track.name} MIDI track device")
            channel = edit.midi_channel - 1
            keys = [key for key in ("Midi Channel", "MidiChannel") if field(device, key) is not None]
            if not keys:
                raise EditError(f"{track.name}: missing native MIDI output channel")
            for key in keys:
                set_value(device, key, channel)
            result["midi_channel"] = edit.midi_channel

    def set_routing(self, track, edit, result):
        changes = []
        attributes = track.attributes
        primary = primary_output(field(self.synth(track), "Output Channels"))
        copies = [attributes, primary] if primary is not None else [attributes]
        if edit.audio_output is not None:
            bus = self.destination(edit.audio_output)
            for attr in copies:
                output = require(field(attr, "OutputBusValue"), f"{track.name} audio output")
                set_value(output, "Value", bus)
            changes.append((track.bus, bus))
            result["audio_output"] = {"target": edit.audio_output, "bus_uid": bus}
        if edit.sends:
            if len({route.slot for route in edit.sends}) != len(edit.sends):
                raise EditError(f"{track.name}: duplicate send slot")
            result["sends"] = []
            for route in edit.sends:
                bus = self.destination(route.destination, send=True)
                for attr in copies:
                    slots = require(self.route_slots(attr), f"{track.name} send folder")
                    if route.slot > len(slots):
                        raise EditError(f"{track.name} has no send {route.slot}")
                    slot = slots[route.slot - 1]
                    set_value(require(field(slot, "Output"), "send destination"), "Value", bus)
                    if bus == "0" and field(slot, "On") is not None:
                        set_value(slot, "On", 0)
                result["sends"].append({"slot": route.slot, "target": route.destination, "bus_uid": bus})
                changes.append((track.bus, bus))
        return changes


def primary_output(outputs):
    if outputs is None:
        return None
    active = [item for item in outputs if field(item, "Output Channel") is not None]
    if len(active) > 1 or (active and value(active[0], "Output Index") != "0"):
        raise EditError("Multiple or non-primary synth outputs require a native Cubase transfer")
    return field(active[0], "Output Channel") if active else None


def replace(parent, original, replacement):
    if original is None:
        parent.append(replacement)
    else:
        parent[list(parent).index(original)] = replacement
