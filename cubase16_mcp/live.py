import hashlib
import json
import os
import re
import socket
import stat
import time
from pathlib import Path
from threading import Lock

from .xmlio import EditError

PAGE_SIZE = 6
MAX_RESPONSE = 1 << 20
TEST_TRACK_PREFIX = "MCP Test "
TEMPO_TOLERANCE = 0.01
METER_TAG = 4027
PROJECT_START = re.compile(r"^\s*1\.\s*1\.\s*1\.\s*0\s*$")


class LiveBridge:
    def __init__(self, path, test_writes=False, tempo_projects=(), meter_projects=()):
        self.path = Path(path).expanduser()
        self.test_writes = test_writes
        self.tempo_projects = frozenset(tempo_projects)
        self.meter_projects = frozenset(meter_projects)
        self.write_lock = Lock()

    def call(self, operation, *, session=None, timeout=4, **parameters):
        try:
            metadata = self.path.lstat()
            if not stat.S_ISSOCK(metadata.st_mode) or metadata.st_uid != os.getuid() or metadata.st_mode & 0o077:
                raise EditError("Trackwright bridge must be a private Unix socket owned by the current user")
            request = {"op": operation, "timeout": timeout, "p": {"scope": "mixer", **parameters}}
            if session is not None:
                request["session"] = session
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                connection.settimeout(timeout + 2)
                connection.connect(str(self.path))
                connection.sendall(json.dumps(request).encode("utf-8") + b"\n")
                with connection.makefile("rb") as stream:
                    line = stream.readline(MAX_RESPONSE + 1)
        except OSError as exc:
            raise EditError(f"Trackwright bridge {self.path}: {exc}") from exc
        if not line or len(line) > MAX_RESPONSE or not line.endswith(b"\n"):
            raise EditError("Incomplete Trackwright response")
        response = json.loads(line)
        if response.get("ok") is not True:
            error = response.get("error", {})
            raise EditError(f"{error.get('code', 'BRIDGE_ERROR')}: {error.get('message', error)}")
        if session is not None and response.get("meta", {}).get("session_id") != session:
            raise EditError("Cubase MIDI Remote session changed during the request")
        return response["result"]

    def status(self):
        hello = self.call("hello")
        return {"mode": "live_read", "connected": True, "host": hello["host"],
                "bridge_version": hello["scriptVersion"], "session": hello["sessionId"],
                "test_writes_enabled": self.test_writes,
                "tempo_write_configured": bool(self.tempo_projects),
                "meter_write_configured": bool(self.meter_projects)}

    def pages(self, op, **params):
        first = self.call(op, offset=0, limit=PAGE_SIZE, **params)
        yield from first["items"]
        count_field = "matched" if op == "pm.entries" else "total"
        # da.channels may skip a repeated channel inside a page, so follow its highest index.
        offset = max((x["index"] for x in first["items"]), default=-1) + 1 if op == "da.channels" else PAGE_SIZE
        while offset < first[count_field]:
            page = self.call(op, offset=offset, limit=PAGE_SIZE, **params)
            if page[count_field] != first[count_field]:
                raise EditError("Cubase list changed while reading it. Run the read again.")
            if not page["items"]:
                break
            yield from page["items"]
            if op == "da.channels":
                offset = page["items"][-1]["index"] + 1
            else:
                offset += PAGE_SIZE

    def list_tracks(self, session=None):
        all_rows = {}
        for row in self.pages("da.channels", session=session, tags=[1024, 1025, 1027, 4101, 4102]):
            values = row["values"]
            all_rows[row["id"]] = {"uid": row["uid"], "name": row["title"], "type": row["type"],
                                   "id": row["id"], "volume": values.get("1025"),
                                   "input": (values.get("4101") or {}).get("display"),
                                   "output": (values.get("4102") or {}).get("display")}
        rows = list(all_rows.values())
        raw = json.dumps(sorted((r["uid"] or "", r["name"], r["type"]) for r in rows), ensure_ascii=False)
        return {"mode": "live_read", "tracks": rows, "count": len(rows),
                "project_fingerprint": hashlib.sha256(raw.encode()).hexdigest()}

    def transport_id(self, session):
        root = self.call("da.object", session=session, id=1)
        if root.get("type") != "Device Root":
            return None
        return next((item["id"] for item in self.pages("da.children", session=session, id=1)
                     if item.get("type") == "Transport"), None)

    def signature(self, session, target):
        if target is None:
            return None
        result = self.call("da.param.get", session=session, id=target, tag=METER_TAG)
        if result.get("title") == "signature":
            return (result.get("display") or "").replace(" ", "") or None
        return None

    def transport(self):
        session = self.status()["session"]
        current = self.call("transport.get", session=session)
        return {"mode": "live_read", "tempo_bpm": current.get("tempoBPM"),
                "signature_at_cursor": self.signature(session, self.transport_id(session)),
                "cursor": (current.get("primary") or {}).get("locator")}

    def authorized_project(self, fingerprint, allowed, control):
        if fingerprint not in allowed:
            raise EditError(f"This project's mixer fingerprint was not enabled for live {control} writes")
        session = self.status()["session"]
        if self.list_tracks(session)["project_fingerprint"] != fingerprint:
            raise EditError("The active Cubase mixer no longer matches the intended project")
        return session

    def set_transport_meter(self, numerator, denominator, expected, fingerprint, dry_run):
        requested = f"{numerator}/{denominator}"
        with self.write_lock:
            session = self.authorized_project(fingerprint, self.meter_projects, "meter")
            current = self.call("transport.get", session=session)
            locator = (current.get("primary") or {}).get("locator") or {}
            if locator.get("format") != "Bars+Beats" or not PROJECT_START.fullmatch(locator.get("time") or ""):
                raise EditError("Set the project cursor to 1.1.1.0 in Bars+Beats before writing the opening time signature")
            target = self.transport_id(session)
            before = self.signature(session, target)
            if before is None or before != expected.replace(" ", ""):
                raise EditError(f"Expected opening meter {expected}; Cubase reports {before!r}")
            result = {"before_meter": before, "requested_meter": requested}
            if dry_run:
                return {**result, "mode": "live_preview", "verified": None}
            if before == requested:
                return {**result, "mode": "live", "after_meter": before, "verified": True, "write_sent": False}
            try:
                self.call("da.param.setDisplay", session=session, id=target, tag=METER_TAG,
                          expectTitle="signature", value=requested)
                for attempt in range(10):
                    after = self.signature(session, target)
                    if after == requested:
                        break
                    if attempt < 9:
                        time.sleep(0.15)
                if self.list_tracks(session)["project_fingerprint"] != fingerprint:
                    raise EditError("The active Cubase mixer changed during readback")
            except EditError as error:
                return {**result, "mode": "live", "verified": False,
                        "outcome": "read_back_required", "error": str(error)}
            return {**result, "mode": "live", "after_meter": after, "verified": after == requested,
                    "write_sent": True}

    def set_transport_tempo(self, bpm, expected_bpm, fingerprint, dry_run):
        with self.write_lock:
            session = self.authorized_project(fingerprint, self.tempo_projects, "tempo")
            before = self.call("transport.get", session=session).get("tempoBPM")
            if before is None or abs(before - float(expected_bpm)) > TEMPO_TOLERANCE:
                raise EditError(f"Expected current BPM {expected_bpm}; Cubase reports {before!r}")
            requested = float(bpm)
            result = {"before_bpm": before, "requested_bpm": requested}
            if dry_run:
                return {**result, "mode": "live_preview", "verified": None}
            if abs(before - requested) <= TEMPO_TOLERANCE:
                return {**result, "mode": "live", "after_bpm": before, "verified": True, "write_sent": False}
            after = None
            try:
                self.call("transport.setTempo", session=session, bpm=requested)
                for _ in range(10):
                    after = self.call("transport.get", session=session).get("tempoBPM")
                    if after is not None and abs(after - requested) <= TEMPO_TOLERANCE:
                        break
                    time.sleep(0.15)
                if self.list_tracks(session)["project_fingerprint"] != fingerprint:
                    raise EditError("The active Cubase mixer changed during readback")
            except EditError as error:
                return {**result, "mode": "live", "after_bpm": after, "verified": False,
                        "outcome": "read_back_required", "error": str(error)}
            verified = after is not None and abs(after - requested) <= TEMPO_TOLERANCE
            return {**result, "mode": "live", "after_bpm": after, "verified": verified, "write_sent": True}

    def find_slot(self, track):
        if track["type"] != "Synth":
            raise EditError(f"{track['name']} is not a MIDI Remote instrument channel")
        matches = [item for item in self.pages("da.children", id=track["id"]) if item["type"] == "Slot"]
        if len(matches) != 1:
            raise EditError(f"Could not uniquely resolve the instrument slot of {track['name']}")
        return matches[0]

    def slot_plugins(self, slot, query=""):
        catalog = self.call("pm.collections", slot=slot["id"])
        collections = {i["index"] for i in catalog["items"]}
        if catalog["defaultIndex"] not in collections:
            raise EditError("Cubase did not return a default instrument plug-in collection")
        return list(self.pages("pm.entries", slot=slot["id"], collection=catalog["defaultIndex"], filter=query))

    def instruments(self, track_uid, query):
        track = find_uid(self.list_tracks()["tracks"], track_uid)
        slot = self.find_slot(track)
        current = [item["title"] for item in self.pages("da.children", id=slot["id"])]
        return {"mode": "live_read", "track": track["name"], "current": current,
                "catalog": self.slot_plugins(slot, query)}

    def load_test_instruments(self, assignments, fingerprint, dry_run):
        if not assignments:
            raise EditError("At least one assignment is required")
        if not dry_run and not self.test_writes:
            raise EditError("Live test writes are disabled; see the test instructions")
        if len({item.track_uid for item in assignments}) != len(assignments):
            raise EditError("Use each track UID only once")
        with self.write_lock:
            info = self.status()
            session = info["session"]
            project = self.list_tracks(session)
            if project["project_fingerprint"] != fingerprint:
                raise EditError("The active Cubase mixer no longer matches the requested test project")
            plan = []
            for item in assignments:
                track = find_uid(project["tracks"], item.track_uid)
                if any(row["type"] == "Synth" and not row["name"].startswith(TEST_TRACK_PREFIX)
                       for row in project["tracks"]):
                    raise EditError("All instrument tracks must belong to the disposable MCP Test project")
                slot = self.find_slot(track)
                if slot["children"] != 0:
                    raise EditError(f"{track['name']}: test loading requires an empty Instrument Track slot")
                plugins = [p for p in self.slot_plugins(slot) if p["uid"] == item.plugin_uid]
                if len(plugins) != 1:
                    raise EditError(f"Plug-in UID {item.plugin_uid} did not match one installed instrument")
                plan.append((track, slot, plugins[0]))
            if dry_run:
                return {"mode": "live_preview", "tracks": [{"track": t["name"], "plugin": p["name"]}
                                                          for t, _, p in plan]}
            results = []
            for index, (track, slot, plugin) in enumerate(plan):
                sent = False
                try:
                    current = self.list_tracks(session)
                    if current["project_fingerprint"] != fingerprint:
                        raise EditError("Active test project changed")
                    now = find_uid(current["tracks"], track["uid"])
                    latest = self.find_slot(now)
                    if latest["id"] != slot["id"] or latest["children"] != 0 or now["id"] != track["id"]:
                        raise EditError("Instrument slot changed")
                    sent = True
                    result = self.call("pm.set", session=session, timeout=12, slot=slot["id"],
                                       uid=plugin["uid"], dontAskDiscard=True)
                    if result.get("result") is not True:
                        raise EditError("Cubase declined the plug-in load")
                    self.verify_plugin(slot, plugin, session)
                except (EditError, OSError, ValueError) as err:
                    return {"mode": "live_test", "verified": results,
                            "stopped_at": {"track": track["name"], "error": str(err),
                                           "outcome": "read_back_required" if sent else "not_sent"},
                            "not_attempted": [later[0]["name"] for later in plan[index + 1:]]}
                results.append({"track": track["name"], "plugin": plugin["name"]})
            return {"mode": "live_test", "verified": results, "not_attempted": []}

    def verify_plugin(self, slot, plugin, session):
        for attempt in range(8):
            children = list(self.pages("da.children", session=session, id=slot["id"]))
            for child in children:
                instance_type = (child["uniqueName"] or "").partition("-")[0]
                if instance_type.casefold() == plugin["uid"].casefold() and child["title"] == plugin["name"]:
                    return
            if attempt < 7:
                time.sleep(0.2)
        raise EditError("The resulting slot plug-in identity could not be verified")


def find_uid(rows, uid):
    matches = [track for track in rows if track["uid"] == uid]
    if len(matches) != 1:
        raise EditError(f"Track UID {uid!r} did not match exactly one visible mixer channel")
    return matches[0]
