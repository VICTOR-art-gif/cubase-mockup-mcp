from pathlib import Path

from .xmlio import EditError, Graph, field, read_xml, require, set_value, value, write_new_xml


def map_visuals(graph, map_root):
    visuals = field(field(map_root, "slotvisuals"), "obj")
    return [graph.resolve(item) for item in visuals] if visuals is not None else []


def slot_entries(graph, map_root):
    slots = require(field(field(map_root, "slots"), "obj"), "expression map sound slots")
    visuals = map_visuals(graph, map_root)
    by_id = {visual.get("ID"): visual for visual in visuals}
    rows = []
    for index, item in enumerate(slots):
        slot = graph.resolve(item)
        action = require(graph.object(slot, "action"), f"action for slot {index}")
        visual_refs = field(field(slot, "sv"), "obj")
        if visual_refs is not None:
            technique_nodes = [require(by_id.get(ref.get("value")), "slot visual") for ref in visual_refs]
        else:
            indices = value(slot, "visualIndexes", "")
            technique_nodes = [visuals[int(i)] for i in indices.replace(",", " ").split()]
        name = value(field(slot, "name"), "s", "")
        rows.append(({
            "index": index,
            "name": name,
            "articulations": [value(visual, "text", "") for visual in technique_nodes],
            "pre_delay_ms": int(value(action, "preDelayMs", "0")),
            "note_transpose": int(value(action, "transpose", "0")),
        }, action, technique_nodes))
    return rows


def sound_slots(graph, map_root):
    return [(row, action) for row, action, _ in slot_entries(graph, map_root)]


def resolve_slot(entries, selector):
    if isinstance(selector, int):
        matches = [entry for entry in entries if entry[0]["index"] == selector]
    else:
        by_name = [entry for entry in entries if entry[0]["name"] == selector]
        matches = by_name or [entry for entry in entries if selector in entry[0]["articulations"]]
    if len(matches) != 1:
        raise EditError(f"{selector!r} matched {len(matches)} sound slots. Use the slot index.")
    return matches[0]


def edit_slots(graph, map_root, edits):
    rows = sound_slots(graph, map_root)
    changes = []
    edited_actions = set()
    for edit in edits:
        before, action = resolve_slot(rows, edit.slot)
        if action in edited_actions or sum(other is action for _, other in rows) > 1:
            raise EditError(f"Slot {before['index']} has a duplicate or shared native action")
        edited_actions.add(action)
        if edit.pre_delay_ms is None and edit.note_transpose is None:
            raise EditError(f"No changes specified for slot {edit.slot}")
        after = dict(before)
        if edit.pre_delay_ms is not None:
            set_value(action, "preDelayMs", edit.pre_delay_ms, tag="int")
            after["pre_delay_ms"] = edit.pre_delay_ms
        if edit.note_transpose is not None:
            changers = field(field(action, "noteChanger"), "obj")
            if changers is None or len(changers) != 1:
                raise EditError("This slot needs exactly one native note changer for note_transpose")
            changer = graph.resolve(changers[0])
            set_value(changer, "transpose", edit.note_transpose)
            set_value(action, "transpose", edit.note_transpose, tag="int")
            after["note_transpose"] = edit.note_transpose
        changes.append({"before": before, "after": after})
    return changes


def read_map(path: str):
    source = Path(path).expanduser()
    if source.suffix.lower() != ".expressionmap":
        raise EditError("Expected an exported .expressionmap")
    root = read_xml(source, "InstrumentMap")
    return Graph(root), root


def edit_map_file(source: str, output: str | None, name, slots):
    graph, root = read_map(source)
    result = edit_slots(graph, root, slots)
    if name is not None:
        set_value(root, "name", name, tag="string", wide=True)
    if output is not None:
        write_new_xml(root, Path(output).expanduser(), ".expressionmap")
    return {"mode": "offline_file" if output else "preview", "cubase_modified": False,
            "output": output, "name": value(root, "name"), "slot_changes": result}
