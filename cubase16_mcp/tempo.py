from decimal import Decimal
from pathlib import Path

from .xmlio import EditError, Graph, field, read_xml, require, set_value, value, write_new_xml

TICKS_PER_QUARTER = 480


class TempoTrack:
    """The two active tracks in a native Cubase .smt file."""

    def __init__(self, source):
        self.path = Path(source).expanduser()
        if self.path.suffix.lower() != ".smt":
            raise EditError("Expected a native Cubase Tempo Track export (.smt)")
        self.root = read_xml(self.path, "MasterTrack")
        self.graph = Graph(self.root)
        roots = require(self.root.find("rootObjects"), "Tempo Track roots")
        root_ids = {pointer.get("name"): pointer.get("ID") for pointer in roots}
        self.tempo_track = self._track(root_ids, "Tempo Track", "MTempoTrackEvent")
        meter_track = self._track(root_ids, "Signature Track", "MSignatureTrackEvent")
        self.tempo_events = require(field(self.tempo_track, "TempoEvent"), "tempo events")
        self.meter_events = require(field(meter_track, "SignatureEvent"), "signature events")

    def _track(self, roots, name, class_name):
        element = self.graph.definitions.get(roots.get(name))
        if element is None or element.get("class") != class_name:
            raise EditError(f"Missing native {name} root")
        return element

    def events(self, entries, key, class_name, read_position):
        index = {}
        for pointer in entries:
            event = self.graph.resolve(pointer)
            if event.get("class") != class_name:
                raise EditError(f"Unexpected event type in {entries.get('name')}")
            position = read_position(value(event, key))
            if position in index:
                raise EditError(f"Multiple active {class_name} events at {key}={position}")
            index[position] = (pointer, event)
        if 0 not in index:
            raise EditError(f"Missing initial {class_name}")
        return index

    def _tempo(self):
        return self.events(self.tempo_events, "PPQ", "MTempoEvent", Decimal)

    def _meter(self):
        return self.events(self.meter_events, "Bar", "MTimeSignatureEvent", int)

    def _meter_grid(self, meters, *, check_recorded):
        tick = 0
        previous_bar = 0
        ticks_per_bar = 0
        grid = {}
        for bar, (_, event) in sorted(meters.items()):
            tick += (bar - previous_bar) * ticks_per_bar
            existing = value(event, "Position")
            start = Decimal(value(event, "Start", str(bar)))
            if check_recorded and (start != bar or (existing is not None and int(existing) != tick)):
                raise EditError("This signature track contains a partial or displaced bar; use absolute ticks for tempo edits")
            beats = int(value(event, "Numerator"))
            denominator = int(value(event, "Denominator"))
            if beats <= 0 or denominator <= 0 or (TICKS_PER_QUARTER * 4 * beats) % denominator:
                raise EditError(f"Unsupported native signature {beats}/{denominator} at bar {bar + 1}")
            ticks_per_bar = TICKS_PER_QUARTER * 4 * beats // denominator
            grid[bar] = (tick, ticks_per_bar)
            previous_bar = bar
        return grid

    def inspect(self):
        meter = self._meter()
        grid = self._meter_grid(meter, check_recorded=False)
        return {
            "source": str(self.path), "mode": "offline_read", "ticks_per_quarter": TICKS_PER_QUARTER,
            "fixed_bpm": value(self.tempo_track, "RehearsalTempo"),
            "tempo": [{"tick": str(tick), "bpm": value(event, "BPM")}
                      for tick, (_, event) in sorted(self._tempo().items())],
            "meter": [{"bar": bar + 1, "tick": int(value(event, "Position", str(grid[bar][0]))),
                       "numerator": int(value(event, "Numerator")), "denominator": int(value(event, "Denominator"))}
                      for bar, (_, event) in sorted(meter.items())],
        }

    def _mutable(self, pointer, event):
        ident = event.get("ID")
        if pointer is not event or any(
            entry is not event and entry.get("ID") == ident and not entry.get("class")
            for entry in self.root.iter("obj")
        ):
            raise EditError(f"Tempo or meter event {ident} is shared by another track version")

    def patch(self, tempo_edits, meter_edits, fixed_bpm, output):
        if not (tempo_edits or meter_edits or fixed_bpm is not None):
            raise EditError("Provide a tempo, signature or fixed BPM edit")
        meter = self._meter()
        if meter_edits or any(edit.bar is not None for edit in tempo_edits):
            self._meter_grid(meter, check_recorded=True)
        meter = self._change_meter(meter, meter_edits)
        grid = self._meter_grid(meter, check_recorded=False) if any(e.bar is not None for e in tempo_edits) else {}
        self._change_tempo(self._tempo(), tempo_edits, grid)
        if fixed_bpm is not None:
            set_value(self.tempo_track, "RehearsalTempo", fixed_bpm, tag="float")
        results = self.inspect()
        if output is not None:
            write_new_xml(self.root, Path(output).expanduser(), ".smt")
        return {**results, "mode": "offline_file" if output is not None else "preview",
                "output": output, "cubase_modified": False}

    def _change_meter(self, meter, edits):
        seen = set()
        for edit in edits:
            bar = edit.bar - 1
            if bar in seen:
                raise EditError(f"Multiple meter edits at bar {edit.bar}")
            seen.add(bar)
            existing = meter.get(bar)
            if edit.operation == "delete":
                if edit.numerator is not None or edit.denominator is not None or not bar or existing is None:
                    raise EditError("Delete an existing signature after bar 1 without numerator or denominator")
                self._mutable(*existing)
                del meter[bar]
                continue
            if edit.numerator is None or edit.denominator is None:
                raise EditError("Set requires both numerator and denominator")
            if existing is None:
                event = self.graph.new_object("MTimeSignatureEvent")
                set_value(event, "Flags", 0, tag="int")
                set_value(event, "Start", bar, tag="float")
                set_value(event, "Length", 1, tag="float")
                set_value(event, "Bar", bar, tag="int")
                meter[bar] = (event, event)
            else:
                self._mutable(*existing)
                event = existing[1]
            set_value(event, "Numerator", edit.numerator, tag="int")
            set_value(event, "Denominator", edit.denominator, tag="int")
            if field(event, "TimeSignatureDisplayFlags") is None:
                set_value(event, "TimeSignatureDisplayFlags", 0, tag="int")
        if edits:
            grid = self._meter_grid(meter, check_recorded=False)
            self.meter_events[:] = [pointer for _, (pointer, _) in sorted(meter.items())]
            for bar, entry in sorted(meter.items()):
                event = entry[1]
                tick = grid[bar][0]
                if value(event, "Position") is None and bar not in seen:
                    continue
                if value(event, "Position") != str(tick):
                    self._mutable(*entry)
                    set_value(event, "Position", tick, tag="int")
        return meter

    def _change_tempo(self, tempo, edits, grid):
        seen = set()
        for edit in edits:
            if (edit.tick is None) == (edit.bar is None):
                raise EditError("Specify either an absolute tick or a one-based bar for each tempo event")
            tick = edit.tick
            if tick is None:
                bar = edit.bar - 1
                anchor = max(position for position in grid if position <= bar)
                position, step = grid[anchor]
                tick = Decimal(position + step * (bar - anchor))
            if tick in seen:
                raise EditError(f"Multiple tempo edits at tick {tick}")
            seen.add(tick)
            existing = tempo.get(tick)
            if edit.operation == "delete":
                if not tick or existing is None or edit.bpm is not None:
                    raise EditError("Delete an existing tempo after tick 0 without supplying BPM")
                self._mutable(*existing)
                del tempo[tick]
                continue
            if edit.bpm is None:
                raise EditError("Set requires BPM")
            if existing is None:
                event = self.graph.new_object("MTempoEvent")
                set_value(event, "BPM", edit.bpm, tag="float")
                set_value(event, "PPQ", tick, tag="float")
                tempo[tick] = (event, event)
            else:
                self._mutable(*existing)
                set_value(existing[1], "BPM", edit.bpm)
        if edits:
            self.tempo_events[:] = [pointer for _, (pointer, _) in sorted(tempo.items())]
