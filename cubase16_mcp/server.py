import argparse
import atexit
import os
import re
import tempfile
from pathlib import Path
from xml.etree.ElementTree import ParseError
from itertools import islice
from typing import Annotated, Any

import anyio
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from .archives import Archive
from .cc import cc_rows
from .expression import edit_map_file, read_map, sound_slots
from .live import LiveBridge
from .live_cc import CCPorts, CCRecorder
from .mockup import inspect_score, prepare_archive
from .models import (
    CCPoint, LiveInstrument, MeterDenominator, MeterEdit, MidiByte, MockupBinding, NoteFilter, SlotEdit,
    TempoBPM, TempoEdit, TrackEdit,
)
from .notes import note_rows
from .tempo import TempoTrack
from .xmlio import EditError, require, value

READ = ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=False)
FILE = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)
TEST = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)
Offset = Annotated[int, Field(ge=0)]
Limit = Annotated[int, Field(ge=1, le=200)]

INSTRUCTIONS = (
    "Cubase 16 background tools. live_* reads the active Cubase mixer through Trackwright MIDI Remote. "
    "archive_*, tempo_track_* and expression_map_* operate on native files. Writing a new file does not "
    "apply it to Cubase. Live writes are opt-in. A mixer fingerprint is a guard, not a project file path. "
    "The server does not focus windows or send mouse or keyboard input."
)


async def run(function, *args):
    try:
        return await anyio.to_thread.run_sync(function, *args)
    except (EditError, OSError, ParseError) as exc:
        raise ToolError(str(exc)) from exc


def inspect_notes(source, track, filters, offset, limit):
    archive = Archive(source)
    rows = note_rows(archive, archive.find(track), filters or NoteFilter())
    items = [row for row, *_ in islice(rows, offset, offset + limit + 1)]
    return {"mode": "offline_read", "notes": items[:limit],
            "next_offset": offset + limit if len(items) > limit else None}


def inspect_map(source, track):
    if track is not None:
        archive = Archive(source)
        map_root = require(archive.map(archive.find(track)), "track Expression Map")
        graph = archive.graph
    else:
        graph, map_root = read_map(source)
    return {"mode": "offline_read", "name": value(map_root, "name"),
            "slots": [row for row, _ in sound_slots(graph, map_root)]}


def inspect_cc(source, track, part_id, controller, offset, limit):
    archive = Archive(source)
    rows = cc_rows(archive, archive.find(track), part_id, controller)
    items = list(islice(rows, offset, offset + limit + 1))
    return {"mode": "offline_read", "events": items[:limit],
            "next_offset": offset + limit if len(items) > limit else None}


def build_server(socket_path, test_writes=False, tempo_projects=(), meter_projects=(),
                 cc_helper=None, cc_projects=(), score_parser_root=None):
    server = MCPServer(name="cubase16-mcp", version="0.4.0", instructions=INSTRUCTIONS)
    reader_root = Path(score_parser_root).expanduser().resolve() if score_parser_root else None
    live = LiveBridge(socket_path, test_writes, tempo_projects, meter_projects)

    @server.tool(annotations=READ, structured_output=True)
    async def live_status() -> dict[str, Any]:
        """Read the host and bridge versions through the existing MIDI Remote connection."""
        return await run(live.status)

    @server.tool(annotations=READ, structured_output=True)
    async def live_tracks() -> dict[str, Any]:
        """Read the active mixer channels, routing and track UIDs without selecting tracks."""
        return await run(live.list_tracks)

    @server.tool(annotations=READ, structured_output=True)
    async def live_instruments(track_uid: str, query: str = "") -> dict[str, Any]:
        """Read an Instrument Track's current plug-in and its installed VST instruments by UID."""
        return await run(live.instruments, track_uid, query)

    @server.tool(annotations=READ, structured_output=True)
    async def live_transport() -> dict[str, Any]:
        """Read Cubase's current transport BPM, cursor and time signature at the cursor."""
        return await run(live.transport)

    if tempo_projects:
        @server.tool(annotations=TEST, structured_output=True)
        async def live_set_transport_tempo(bpm: TempoBPM, expected_bpm: TempoBPM, project_fingerprint: str,
                                           dry_run: bool = True) -> dict[str, Any]:
            """Preview or set the current transport BPM via MIDI Remote on an explicitly enabled mixer.
            This does not schedule multiple tempo points or set the time signature."""
            return await run(live.set_transport_tempo, bpm, expected_bpm, project_fingerprint, dry_run)

    if meter_projects:
        @server.tool(annotations=TEST, structured_output=True)
        async def live_set_transport_meter(numerator: Annotated[int, Field(ge=1)], denominator: MeterDenominator,
                                           expected_meter: str, project_fingerprint: str,
                                           dry_run: bool = True) -> dict[str, Any]:
            """Preview or set the opening time signature using Cubase DirectAccess.
            The project must be opt-in and the cursor must be at project start in Bars+Beats."""
            return await run(live.set_transport_meter, numerator, denominator, expected_meter,
                             project_fingerprint, dry_run)

    if cc_helper is not None and cc_projects:
        ports = CCPorts(cc_helper)
        atexit.register(ports.close)
        cc = CCRecorder(live, ports, cc_projects)

        @server.tool(annotations=TEST, structured_output=True)
        async def live_cc_ports() -> dict[str, Any]:
            """Keep the dedicated local CoreMIDI ports available for this MCP session."""
            return await run(cc.start_ports)

        @server.tool(annotations=TEST, structured_output=True)
        async def live_cc_route(track_uid: str, project_fingerprint: str,
                                dry_run: bool = True) -> dict[str, Any]:
            """Attempt to set the dedicated MIDI input and output on the selected standard MIDI track.
            Treat the routing as applied only when verified is true."""
            return await run(cc.route, track_uid, project_fingerprint, dry_run)

        @server.tool(annotations=TEST, structured_output=True)
        async def live_record_cc(track_uid: str, project_fingerprint: str, controller: MidiByte,
                                 points: Annotated[list[CCPoint], Field(min_length=1, max_length=128)],
                                 channel: Annotated[int, Field(ge=0, le=15)] = 0,
                                 dry_run: bool = True) -> dict[str, Any]:
            """Experimental: record CC to a new MIDI Part through the dedicated ports, then play it back.
            Points use seconds after recording begins. Requires an explicitly routed selected MIDI track."""
            return await run(cc.record, track_uid, project_fingerprint, channel, controller, points, dry_run)

    @server.tool(annotations=READ, structured_output=True)
    async def tempo_track_inspect(source: str) -> dict[str, Any]:
        """Read active tempo events, signature changes and fixed BPM from a native Cubase .smt."""
        return await run(lambda: TempoTrack(source).inspect())

    @server.tool(annotations=FILE, structured_output=True)
    async def tempo_track_patch(source: str, tempo: list[TempoEdit] | None = None,
                                meter: list[MeterEdit] | None = None, fixed_bpm: TempoBPM | None = None,
                                output: str | None = None) -> dict[str, Any]:
        """Preview or write a new .smt. Upsert or delete tempo events and time signatures.
        Meter edits are applied before resolving any tempo edit by bar."""
        return await run(lambda: TempoTrack(source).patch(tempo or [], meter or [], fixed_bpm, output))

    @server.tool(annotations=READ, structured_output=True)
    async def mockup_inspect_score(source: str) -> dict[str, Any]:
        """Inspect reviewed MusicXML part IDs, marks and timing. For a photo or PDF, reports that transcription is needed."""
        return await run(inspect_score, source, reader_root)

    @server.tool(annotations=FILE, structured_output=True)
    async def mockup_prepare_archive(source: str, template: str, bindings: list[MockupBinding],
                                     output: str | None = None) -> dict[str, Any]:
        """Place score notes into the mapped musical-time-base template tracks, using native note-attribute
        Expression Map slots. Preview first. Creates a new archive and reports any unmapped score marks."""
        return await run(prepare_archive, source, template, bindings, reader_root, output)

    @server.tool(annotations=READ, structured_output=True)
    async def archive_tracks(source: str) -> dict[str, Any]:
        """Inspect tracks, native track IDs, MIDI parts, instruments, maps and routing in a .xml track archive."""
        return await run(lambda: Archive(source).inspect())

    @server.tool(annotations=READ, structured_output=True)
    async def archive_notes(source: str, track: str, filters: NoteFilter | None = None,
                            offset: Offset = 0, limit: Limit = 50) -> dict[str, Any]:
        """List existing MIDI notes with per-part time bases, note IDs, pitch, velocity and techniques."""
        return await run(inspect_notes, source, track, filters, offset, limit)

    @server.tool(annotations=READ, structured_output=True)
    async def archive_cc(source: str, track: str, part_id: str | None = None,
                         controller: MidiByte | None = None, offset: Offset = 0, limit: Limit = 50) -> dict[str, Any]:
        """Read existing MIDI CC in exported MIDI parts, with part-relative positions and values."""
        return await run(inspect_cc, source, track, part_id, controller, offset, limit)

    @server.tool(annotations=READ, structured_output=True)
    async def expression_map_inspect(source: str, track: str | None = None) -> dict[str, Any]:
        """Read sound slots and attack compensation from a .expressionmap, or a specific archived track."""
        return await run(inspect_map, source, track)

    @server.tool(annotations=FILE, structured_output=True)
    async def expression_map_patch(source: str, slots: list[SlotEdit], output: str | None = None,
                                   name: str | None = None) -> dict[str, Any]:
        """Preview or write a new Cubase .expressionmap with per-slot attack compensation or note transpose."""
        return await run(edit_map_file, source, output, name, slots)

    @server.tool(annotations=FILE, structured_output=True)
    async def archive_patch(source: str, edits: list[TrackEdit], output: str | None = None) -> dict[str, Any]:
        """Preview or generate a new .xml track archive. Batch VST3 donor states, existing notes,
        drawn or erased MIDI CC, maps, MIDI modifiers, MIDI channel, exported group/FX destinations, and send routing."""
        return await run(lambda: Archive(source).patch(edits, output))

    if test_writes:
        @server.tool(annotations=TEST, structured_output=True)
        async def live_test_load_instruments(assignments: list[LiveInstrument], project_fingerprint: str,
                                             dry_run: bool = True) -> dict[str, Any]:
            """Experimental live load into empty MCP Test Instrument Tracks. Enable only for a disposable project."""
            return await run(
                live.load_test_instruments, assignments, project_fingerprint, dry_run
            )

    return server


def main():
    parser = argparse.ArgumentParser(description="Cubase 16 MCP over stdio")
    temporary_dir = Path(os.environ.get("TMPDIR") or tempfile.gettempdir())
    default_socket = temporary_dir / f"trackwright-{os.getuid()}" / "bridge.sock"
    parser.add_argument("--socket", default=str(default_socket),
                        help="Path to the Trackwright bridge Unix socket")
    parser.add_argument("--enable-test-instrument-writes", action="store_true")
    parser.add_argument("--allow-tempo-project", action="append", default=[], metavar="MIXER_FINGERPRINT",
                        help="Opt in to MIDI Remote tempo writes for the supplied live_tracks fingerprint")
    parser.add_argument("--allow-meter-project", action="append", default=[], metavar="MIXER_FINGERPRINT",
                        help="Opt in to opening time signature writes for the supplied live_tracks fingerprint")
    parser.add_argument("--cc-helper", type=Path, help="Compiled local CoreMIDI loopback companion")
    parser.add_argument("--allow-cc-project", action="append", default=[], metavar="MIXER_FINGERPRINT",
                        help="Opt in to experimental live CC recording on this mixer fingerprint")
    parser.add_argument("--score-parser-root", type=Path, help="ScoreToCSS checkout for its MusicXML notation parser")
    settings = parser.parse_args()
    if bool(settings.cc_helper) != bool(settings.allow_cc_project):
        parser.error("Configure both --cc-helper and --allow-cc-project to expose live CC tools")
    for option, values in (("--allow-tempo-project", settings.allow_tempo_project),
                           ("--allow-meter-project", settings.allow_meter_project),
                           ("--allow-cc-project", settings.allow_cc_project)):
        if any(not re.fullmatch(r"[0-9a-f]{64}", item) for item in values):
            parser.error(f"{option} expects the 64-character lower-case live_tracks fingerprint")
    build_server(settings.socket, settings.enable_test_instrument_writes,
                 settings.allow_tempo_project, settings.allow_meter_project,
                 settings.cc_helper, settings.allow_cc_project,
                 settings.score_parser_root).run(transport="stdio")


if __name__ == "__main__":
    main()
