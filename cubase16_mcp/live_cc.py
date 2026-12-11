"""Record new CC events using a dedicated, local CoreMIDI loopback."""
import queue
import subprocess
import threading
import time
from pathlib import Path

from .live import find_uid
from .xmlio import EditError

CC_INPUT = "MCP Test CC In"
CC_OUTPUT = "MCP Test CC Out"
MAX_CAPTURE = 4096


class CCPorts:
    def __init__(self, executable):
        self.executable = Path(executable).expanduser()
        self.process = None
        self.messages = queue.Queue(maxsize=MAX_CAPTURE)

    def start(self):
        if self.process is not None and self.process.poll() is None:
            return
        self.clear()
        self.process = subprocess.Popen([str(self.executable)], stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE, text=True, bufsize=1)
        threading.Thread(target=self._collect, args=(self.process.stdout,), daemon=True).start()
        try:
            if not self.messages.get(timeout=3).startswith("READY "):
                raise EditError("The dedicated CoreMIDI ports did not initialize")
        except (queue.Empty, EditError) as exc:
            self.close()
            raise EditError("The dedicated CoreMIDI ports did not initialize") from exc

    def _collect(self, stream):
        for line in stream:
            try:
                self.messages.put_nowait(line.strip())
            except queue.Full:
                # A full capture buffer must not block MIDI delivery or the subprocess.
                continue

    def send(self, channel, controller, level):
        if self.process is None or self.process.poll() is not None:
            raise EditError("Start the dedicated CoreMIDI ports first")
        self.process.stdin.write(f"cc {channel} {controller} {level}\n")
        self.process.stdin.flush()

    def clear(self):
        while True:
            try:
                self.messages.get_nowait()
            except queue.Empty:
                return

    def received(self):
        values = []
        while True:
            try:
                line = self.messages.get_nowait()
            except queue.Empty:
                return values
            kind, *args = line.split()
            if kind == "RECEIVED":
                values.append(tuple(map(int, args)))
            elif kind == "SENT" and args[-1] != "0":
                raise EditError(f"CoreMIDI send failed with status {args[-1]}")

    def close(self):
        if self.process is not None and self.process.poll() is None:
            try:
                self.process.stdin.close()
                self.process.wait(timeout=1)
            except (OSError, subprocess.TimeoutExpired):
                self.process.terminate()
                self.process.wait(timeout=1)


class CCRecorder:
    def __init__(self, bridge, ports, allowed):
        self.bridge = bridge
        self.ports = ports
        self.allowed = frozenset(allowed)

    def start_ports(self):
        with self.bridge.write_lock:
            self.ports.start()
            return {"mode": "live_setup", "input": CC_INPUT, "output": CC_OUTPUT}

    def read_param(self, session, oid, tag, scope="mixer"):
        return self.bridge.call("da.param.get", session=session, scope=scope, id=oid, tag=tag)

    def write_param(self, session, oid, tag, title, value, scope="mixer"):
        self.bridge.call("da.param.set", session=session, scope=scope, id=oid,
                         tag=tag, expectTitle=title, value=value)

    def wait_param(self, session, oid, tag, expected, scope="mixer"):
        for _ in range(15):
            state = self.read_param(session, oid, tag, scope)["process"]
            if state == expected:
                return
            time.sleep(0.1)
        raise EditError(f"Cubase did not read back the requested transport or track change (parameter {tag})")

    def inspect_target(self, session, track_uid):
        tracks = self.bridge.list_tracks(session)["tracks"]
        track = find_uid(tracks, track_uid)
        if track["type"] != "MidiChannel":
            raise EditError("CC loopback requires a standard MIDI track with a routable MIDI output")
        obj = self.bridge.call("da.base", session=session, scope="selected").get("object") or {}
        if obj.get("id") != track["id"] or obj.get("uid") != track_uid:
            raise EditError("Select the intended MIDI track before recording")
        return track, tracks

    def read_routes(self, session, midi):
        return tuple(self.read_param(session, midi, tag, "selected")["display"] for tag in (4007, 4008))

    def route(self, track_uid, fingerprint, dry_run):
        with self.bridge.write_lock:
            session = self.bridge.authorized_project(fingerprint, self.allowed, "CC routing")
            track, _ = self.inspect_target(session, track_uid)
            midi = track["id"]
            before = self.read_routes(session, midi)
            requested = (CC_INPUT, CC_OUTPUT)
            result = {"track": track["name"], "before": list(before), "requested": list(requested)}
            if dry_run:
                return {"mode": "live_preview", **result}
            if self.ports.process is None or self.ports.process.poll() is not None:
                raise EditError("Start the dedicated CoreMIDI ports first")
            for tag, title, original, destination in zip((4007, 4008), ("Input", "Output"), before, requested):
                if original != destination:
                    self.bridge.call("da.param.setDisplay", session=session, scope="selected", id=midi,
                                     tag=tag, expectTitle=title, value=destination)
            after = self.read_routes(session, midi)
            return {"mode": "live", **result, "after": list(after), "verified": after == requested}

    def set_record_arm(self, session, track, enabled):
        midi = track["id"]
        setting = self.read_param(session, midi, 4002, "selected")
        if (setting["process"] > 0.5) != enabled:
            self.write_param(session, midi, 4002, "Record", int(enabled), "selected")
            self.wait_param(session, midi, 4002, int(enabled), "selected")
        return setting["process"] > 0.5

    def record(self, track_uid, fingerprint, channel, controller, points, dry_run):
        times = sorted((float(point.position), point.value) for point in points)
        if not times or len({position for position, _ in times}) != len(times):
            raise EditError("Provide one or more CC points at distinct times")
        with self.bridge.write_lock:
            session = self.bridge.authorized_project(fingerprint, self.allowed, "CC recording")
            track, tracks = self.inspect_target(session, track_uid)
            for item in tracks:
                if item["uid"] != track_uid and item["type"] in ("Synth", "AudioChannel", "MidiChannel"):
                    if self.read_param(session, item["id"], 4002)["process"] != 0:
                        raise EditError("Disarm other record-enabled tracks first")
            route = self.read_routes(session, track["id"])
            if route != (CC_INPUT, CC_OUTPUT):
                raise EditError(f"Route the selected track from {CC_INPUT} to {CC_OUTPUT}; Cubase reports {route}")
            transport = self.bridge.transport_id(session)
            if transport is None:
                raise EditError("Could not find Cubase's transport")
            if self.read_param(session, transport, 4016)["process"] != 1:
                raise EditError("Stop the transport before recording")
            if self.read_param(session, transport, 4106)["display"] != "New Parts":
                raise EditError("Set MIDI Record Mode to New Parts before recording CC")
            if any(self.read_param(session, transport, tag)["process"] != 0
                   for tag in (4015, 4019, 4020, 4021, 4022, 4100, 4037)):
                raise EditError("Disable punch, cycle, precount and preroll before recording timed CC")
            locator = self.bridge.call("transport.get", session=session)["primary"]["locator"]
            if not locator or locator["format"] != "Bars+Beats":
                raise EditError("A Bars+Beats transport position is required")
            plan = {"track": track["name"], "controller": controller, "cursor": locator["time"],
                    "points": [{"seconds": when, "value": level} for when, level in times]}
            if dry_run:
                return {"mode": "live_preview", **plan}
            if self.ports.process is None or self.ports.process.poll() is not None:
                raise EditError("Start the dedicated CoreMIDI ports first")
            return self._record_and_play(session, fingerprint, transport, track, locator,
                                         channel, controller, times, plan)

    def set_position(self, session, locator):
        self.bridge.call("transport.setTime", session=session, which="locator",
                         display="primary", time=locator["time"])
        for _ in range(15):
            current = self.bridge.call("transport.get", session=session)["primary"]["locator"]
            if current and current.get("time") == locator["time"]:
                return
            time.sleep(0.1)
        raise EditError("Cubase did not return to the original playback position")

    def verify_project(self, session, fingerprint):
        if self.bridge.list_tracks(session)["project_fingerprint"] != fingerprint:
            raise EditError("The Cubase project changed during CC recording")

    def play_cc(self, session, transport, locator, duration, controller):
        self.set_position(session, locator)
        self.ports.clear()
        self.write_param(session, transport, 4015, "start", 1)
        self.wait_param(session, transport, 4015, 1)
        time.sleep(duration)
        self.write_param(session, transport, 4016, "stop", 1)
        self.wait_param(session, transport, 4016, 1)
        return [(c, level) for c, number, level in self.ports.received() if number == controller]

    def _record_and_play(self, session, fingerprint, transport, track, locator, channel, controller, times, plan):
        arm_was_enabled = self.set_record_arm(session, track, False)
        duration = times[-1][0] + 0.8
        try:
            baseline = self.play_cc(session, transport, locator, duration, controller)
            self.verify_project(session, fingerprint)
            self.set_position(session, locator)
            self.set_record_arm(session, track, True)
            self.ports.clear()
            self.write_param(session, transport, 4019, "record", 1)
            self.wait_param(session, transport, 4019, 1)
            anchor = time.monotonic()
            for seconds, level in times:
                time.sleep(max(0, anchor + seconds - time.monotonic()))
                self.ports.send(channel, controller, level)
            time.sleep(0.25)
            self.ports.received()
            self.verify_project(session, fingerprint)
            self.write_param(session, transport, 4016, "stop", 1)
            self.wait_param(session, transport, 4016, 1)
            self.set_record_arm(session, track, False)
            played = self.play_cc(session, transport, locator, duration, controller)
            self.verify_project(session, fingerprint)
        finally:
            if self.bridge.list_tracks(session)["project_fingerprint"] == fingerprint:
                if self.read_param(session, transport, 4016)["process"] != 1:
                    self.write_param(session, transport, 4016, "stop", 1)
                    self.wait_param(session, transport, 4016, 1)
                self.set_record_arm(session, track, arm_was_enabled)
        expected = [level for _, level in times]
        before = [level for _, level in baseline]
        after = [level for _, level in played]
        verified = len(after) >= len(before) + len(expected) and contains_in_order(after, expected)
        return {"mode": "live_record", **plan, "verified": verified,
                "baseline_playback": baseline, "played_back": played}


def contains_in_order(observed, expected):
    remaining = iter(observed)
    return all(any(candidate == value for candidate in remaining) for value in expected)
