import os
import tempfile
from copy import deepcopy
from pathlib import Path
from xml.etree import ElementTree as ET

class EditError(ValueError):
    """The requested edit is incompatible with this native file or its current contents."""


def field(element, name):
    if element is not None:
        return next((child for child in element if child.get("name") == name), None)
    return None


def value(element, name, default=None):
    child = field(element, name)
    return default if child is None else child.get("value", default)


def require(element, description):
    if element is None:
        raise EditError(f"Missing native field: {description}")
    return element


def set_value(element, name, data, *, tag=None, wide=False):
    child = field(element, name)
    if child is None and tag:
        child = ET.SubElement(element, tag, name=name)
        if wide:
            child.set("wide", "true")
    require(child, name).set("value", str(data))


class CubaseTreeBuilder(ET.TreeBuilder):
    def doctype(self, name, pubid, system):
        raise EditError("Native Cubase XML does not use document type declarations")


def read_xml(path: Path, root_tag: str) -> ET.Element:
    parser = ET.XMLParser(target=CubaseTreeBuilder(insert_comments=True, insert_pis=True))
    root = ET.parse(path, parser=parser).getroot()
    if root.tag != root_tag:
        raise EditError(f"{path.name}: expected a native <{root_tag}> file")
    return root


def write_new_xml(root: ET.Element, output: Path, suffix: str) -> None:
    if output.suffix.lower() != suffix:
        raise EditError(f"Output must end with {suffix}")
    # Publish a complete file in one step. link() refuses any existing path, including symlinks.
    fd, temporary = tempfile.mkstemp(dir=output.parent, prefix=".cubase16-")
    try:
        with os.fdopen(fd, "wb") as handle:
            ET.ElementTree(root).write(handle, encoding="utf-8", xml_declaration=True)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(temporary, output)
        except FileExistsError as exc:
            raise EditError(f"Choose a new output file: {output}") from exc
    finally:
        os.unlink(temporary)


class Graph:
    """Cubase XML uses inline objects, aliases and detached object definitions."""

    def __init__(self, root):
        self.root = root
        self.definitions = {}
        for element in root.iter("obj"):
            ident = element.get("ID")
            if ident and element.get("class"):
                if ident in self.definitions:
                    raise EditError(f"Duplicate Cubase object ID {ident}")
                self.definitions[ident] = element
        ids = [int(i) for i in self.definitions if i.isdecimal()]
        self.next_id = max(ids, default=0) + 1

    def new_object(self, class_name):
        ident = str(self.next_id)
        self.next_id += 1
        element = ET.Element("obj", {"class": class_name, "ID": ident})
        self.definitions[ident] = element
        return element

    def resolve(self, element):
        if element is None or element.tag != "obj" or element.get("class") or not element.get("ID"):
            return element
        ident = element.get("ID")
        return require(self.definitions.get(ident), f"object ID {ident}")

    def object(self, parent, name):
        return self.resolve(field(parent, name))

    def copy_from(self, origin, element):
        """Clone an object subtree and any detached definitions that it references."""
        copies = [deepcopy(element)]
        included = set()
        needed = set()
        visited = 0
        while visited < len(copies):
            for node in copies[visited].iter():
                if node.tag == "obj" and node.get("ID"):
                    (included if node.get("class") else needed).add(node.get("ID"))
                if node.tag == "item" and node.get("value") in origin.definitions:
                    needed.add(node.get("value"))
            visited += 1
            for ident in sorted(needed - included):
                definition = require(origin.definitions.get(ident), f"donor object {ident}")
                # A detached definition may itself contain definitions already scheduled.
                contained = {n.get("ID") for n in definition.iter("obj") if n.get("class")}
                if contained & included:
                    raise EditError(f"Overlapping donor definitions for object {ident}")
                copies.append(deepcopy(definition))
                included.update(contained)
        numbers = {}
        for ident in sorted(included):
            numbers[ident] = str(self.next_id)
            self.next_id += 1
        for copy in copies:
            for node in copy.iter():
                if node.tag == "obj" and node.get("ID") in numbers:
                    node.set("ID", numbers[node.get("ID")])
                    if node.get("class"):
                        self.definitions[node.get("ID")] = node
                if node.tag == "item" and node.get("value") in numbers:
                    node.set("value", numbers[node.get("value")])
        return copies[0], copies[1:]
