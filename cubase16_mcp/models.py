from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

MidiByte = Annotated[int, Field(ge=0, le=127)]
Semitones = Annotated[int, Field(ge=-127, le=127)]
ArchiveTime = Annotated[Decimal, Field(allow_inf_nan=False)]
TempoBPM = Annotated[Decimal, Field(ge=20, le=300, allow_inf_nan=False)]
Tick = Annotated[Decimal, Field(ge=0, allow_inf_nan=False)]
Bar = Annotated[int, Field(ge=1)]
MeterDenominator = Literal[1, 2, 4, 8, 16, 32, 64, 128]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class NoteFilter(Input):
    part_id: str | None = None
    note_ids: list[str] | None = None
    start: ArchiveTime | None = Field(None, description="Inclusive part-local position")
    end: ArchiveTime | None = Field(None, description="Exclusive part-local position")
    pitch: MidiByte | None = None
    articulation: str | None = Field(None, description="Exact note technique ID or display string")


class NoteEdit(Input):
    match: NoteFilter
    expected_count: int = Field(ge=1)
    pitch: MidiByte | None = None
    transpose: Semitones | None = None
    velocity: int | None = Field(None, ge=1, le=127)
    velocity_delta: int | None = Field(None, ge=-126, le=126)
    shift: ArchiveTime | None = None
    duration: ArchiveTime | None = Field(None, gt=0)
    duration_delta: ArchiveTime | None = None
    time_unit: str | None = Field(None, description="Use the unit reported by note listing: ticks or seconds")


class CCPoint(Input):
    position: ArchiveTime = Field(ge=0, description="Position relative to the MIDI part start")
    value: MidiByte


class CCEdit(Input):
    part_id: str = Field(min_length=1)
    time_unit: Literal["ticks", "seconds"]
    controller: MidiByte
    points: list[CCPoint] = Field(default_factory=list)
    curve: Literal["step", "linear", "smooth"] = "step"
    sample_interval: ArchiveTime | None = Field(None, gt=0)
    replace_start: ArchiveTime | None = Field(None, ge=0)
    replace_end: ArchiveTime | None = Field(None, ge=0)


class TempoEdit(Input):
    operation: Literal["set", "delete"] = "set"
    tick: Tick | None = Field(None, description="Absolute Cubase tick, 480 per quarter note")
    bar: Bar | None = Field(None, description="One-based bar, placed at the downbeat")
    bpm: TempoBPM | None = None


class MeterEdit(Input):
    operation: Literal["set", "delete"] = "set"
    bar: Bar
    numerator: int | None = Field(None, ge=1)
    denominator: MeterDenominator | None = None


class SlotEdit(Input):
    slot: str | int = Field(description="Exact sound slot name, exact technique text or zero-based slot index")
    pre_delay_ms: int | None = Field(None, ge=0, le=1000, description="Positive Cubase attack compensation")
    note_transpose: Semitones | None = None


class MapEdit(Input):
    source: str | None = Field(None, description="Optional external Cubase .expressionmap")
    name: str | None = Field(None, min_length=1)
    slots: list[SlotEdit] = Field(default_factory=list)


class InstrumentCopy(Input):
    track: str = Field(description="Exact name or id:<ID> of a donor instrument track")
    archive: str | None = Field(None, description="Optional donor archive. Default is the input archive")


class SendRoute(Input):
    slot: int = Field(ge=1, le=16)
    destination: str = Field(description="Exact name of an exported FX/group track or No Bus")


class TrackEdit(Input):
    track: str = Field(description="Exact track name or id:<ID> from archive inspection")
    instrument_from: InstrumentCopy | None = None
    notes: list[NoteEdit] = Field(default_factory=list)
    cc: list[CCEdit] = Field(default_factory=list)
    expression_map: MapEdit | None = None
    transpose: Semitones | None = None
    midi_modifier_delay_ms: int | None = Field(None, ge=-50, le=50)
    midi_channel: int | None = Field(None, ge=1, le=16)
    audio_output: str | None = Field(None, description="Exact name of an exported group/FX or No Bus")
    sends: list[SendRoute] = Field(default_factory=list)


class LiveInstrument(Input):
    track_uid: str = Field(min_length=1)
    plugin_uid: str = Field(min_length=1)


class MockupBinding(Input):
    part_id: str = Field(min_length=1, description="Part ID from mockup_inspect_score")
    track: str = Field(min_length=1, description="Exact archived track name or id:<ID>")
    slots: dict[str, str | int] = Field(
        default_factory=dict,
        description="Score mark or combination (e.g. staccato, legato-first, legato, accent+staccato) "
                    "to exact Expression Map slot name or zero-based slot index",
    )
