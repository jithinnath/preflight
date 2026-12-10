import json
from typing import cast
from urllib.parse import unquote

from pydantic import BaseModel

MAX_TOOL_METADATA_BYTES = 32 * 1024
_MAX_METADATA_DEPTH = 24
_MAX_METADATA_NODES = 2048
_MAX_EXPANDED_SCHEMA_NODES = 256
_SCHEMA_DIALECTS = {
    "https://json-schema.org/draft/2020-12/schema",
    "https://json-schema.org/draft/2020-12/schema#",
}
_SCHEMA_MAPS = {"properties", "$defs"}
_SCHEMA_CHILDREN = {"items", "additionalProperties"}
_SCHEMA_KEYWORDS = (
    _SCHEMA_MAPS
    | _SCHEMA_CHILDREN
    | {
        "$schema",
        "$ref",
        "$comment",
        "type",
        "required",
        "enum",
        "const",
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "minLength",
        "maxLength",
        "minItems",
        "maxItems",
        "minProperties",
        "maxProperties",
        "title",
        "description",
        "default",
        "examples",
        "deprecated",
        "readOnly",
        "writeOnly",
    }
)


def metadata_size(value: object, limit: int) -> int:
    """Measure compact JSON metadata, stopping before large values are copied or encoded."""
    remaining = limit
    nodes = 0

    def charge(size: int) -> None:
        nonlocal remaining
        remaining -= size
        if remaining < 0:
            raise ValueError("MCP tool metadata exceeded its size limit")

    def visit(item: object, depth: int) -> None:
        nonlocal nodes
        nodes += 1
        if nodes > _MAX_METADATA_NODES or depth > _MAX_METADATA_DEPTH:
            raise ValueError("MCP tool metadata exceeded its complexity limit")
        if isinstance(item, BaseModel):
            item = dict(item)
        if isinstance(item, dict):
            mapping = cast(dict[str, object], item)
            charge(2 + max(0, len(mapping) - 1) + len(mapping))
            for key, child in mapping.items():
                visit(key, depth + 1)
                visit(child, depth + 1)
        elif isinstance(item, list):
            sequence = cast(list[object], item)
            charge(2 + max(0, len(sequence) - 1))
            for child in sequence:
                visit(child, depth + 1)
        else:
            if isinstance(item, str) and len(item) > remaining:
                raise ValueError("MCP tool metadata exceeded its size limit")
            charge(len(json.dumps(item, ensure_ascii=False, allow_nan=False).encode("utf-8")))

    visit(value, 0)
    return limit - remaining


def _pointer_segment(key: str) -> str:
    return key.replace("~", "~0").replace("/", "~1")


def check_schema_complexity(schema: dict[str, object]) -> None:
    """Accept a bounded subset of JSON Schema with acyclic document-local pointers."""
    edges: dict[str, list[str]] = {}

    def visit(value: object, path: str) -> None:
        children: list[str] = []
        edges[path] = children
        if isinstance(value, bool):
            return
        if not isinstance(value, dict):
            raise ValueError("Invalid MCP tool schema node")
        node = cast(dict[str, object], value)
        if node.keys() - _SCHEMA_KEYWORDS:
            raise ValueError("Unsupported MCP tool schema keyword")
        if "$schema" in node:
            dialect = node["$schema"]
            if path != "#" or not isinstance(dialect, str) or dialect not in _SCHEMA_DIALECTS:
                raise ValueError("Unsupported MCP tool schema dialect")
        if "$ref" in node:
            reference = node["$ref"]
            if not isinstance(reference, str) or not reference.startswith("#/"):
                raise ValueError("MCP tool schema references must be local JSON pointers")
            children.append(unquote(reference))
        for keyword in _SCHEMA_MAPS & node.keys():
            mapping = node[keyword]
            if not isinstance(mapping, dict):
                raise ValueError("Invalid MCP tool schema map")
            for key, child in cast(dict[str, object], mapping).items():
                child_path = f"{path}/{keyword}/{_pointer_segment(key)}"
                visit(child, child_path)
                if keyword == "properties":
                    children.append(child_path)
        for keyword in _SCHEMA_CHILDREN & node.keys():
            child_path = f"{path}/{keyword}"
            visit(node[keyword], child_path)
            children.append(child_path)
        enum = node.get("enum")
        if isinstance(enum, list):
            values = cast(list[object], enum)
            if len(values) > 32 or any(isinstance(v, dict | list) for v in values):
                raise ValueError("MCP tool schema enum must contain at most 32 scalars")
        if isinstance(node.get("const"), dict | list):
            raise ValueError("MCP tool schema const values must be scalars")

    visit(schema, "#")
    expanded: dict[str, tuple[int, int]] = {}
    visiting: set[str] = set()

    def expansion(path: str, depth: int) -> tuple[int, int]:
        if path in visiting or depth > _MAX_METADATA_DEPTH:
            raise ValueError("MCP tool schema has recursive or deeply nested references")
        if path in expanded:
            return expanded[path]
        if path not in edges:
            raise ValueError("MCP tool schema reference does not target a schema")
        visiting.add(path)
        nodes, height = 1, 1
        for child in edges[path]:
            child_nodes, child_height = expansion(child, depth + 1)
            nodes += child_nodes
            height = max(height, child_height + 1)
        if nodes > _MAX_EXPANDED_SCHEMA_NODES or height > _MAX_METADATA_DEPTH:
            raise ValueError("MCP tool schema exceeded its expansion limit")
        visiting.remove(path)
        expanded[path] = nodes, height
        return nodes, height

    for path in edges:
        expansion(path, 1)
