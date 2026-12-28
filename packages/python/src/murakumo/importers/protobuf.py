"""Protobuf: read a .proto file, and make each message type a raw table.

    murakumo import protobuf events/orders.proto --source events
    murakumo import protobuf events/orders.proto --source events --message Order --message Refund
    murakumo import protobuf protos/ --source events      # every .proto file in the folder

Each field becomes a column, its type from the protobuf type: integers and floats as numbers,
``google.protobuf.Timestamp`` as a timestamp, enums as text, and nested messages, maps and
repeated messages as JSON (repeated scalars as arrays). The extract code decodes the messages
with the protobuf library and lands them as JSON lines, one record per message, keeping the
fields' names as the .proto file writes them.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from murakumo.importers.base import SourceImport, safe_name
from murakumo.ir.model import Attribute, Entity, LoadPattern, SourceSystem, SourceType

SCALARS = {
    "double": "double",
    "float": "float",
    "int32": "integer",
    "sint32": "integer",
    "sfixed32": "integer",
    "uint32": "bigint",
    "fixed32": "bigint",
    "int64": "bigint",
    "sint64": "bigint",
    "sfixed64": "bigint",
    "uint64": "decimal(20,0)",
    "fixed64": "decimal(20,0)",
    "bool": "boolean",
    "string": "string",
    "bytes": "binary",
}
WELL_KNOWN = {
    "google.protobuf.Timestamp": "timestamp_tz",
    "google.protobuf.Duration": "string",
    "google.protobuf.StringValue": "string",
    "google.protobuf.Int64Value": "bigint",
    "google.protobuf.Int32Value": "integer",
    "google.protobuf.BoolValue": "boolean",
    "google.protobuf.DoubleValue": "double",
    "google.protobuf.Struct": "json",
}


@dataclass
class ProtoField:
    name: str
    type: str
    repeated: bool = False
    comment: str | None = None
    oneof: str | None = None  # the oneof it is one choice of


@dataclass
class ProtoMessage:
    name: str  # as written, Outer.Inner for nested ones
    fields: list[ProtoField] = field(default_factory=list)
    comment: str | None = None


_TOKEN = re.compile(r'//[^\n]*|/\*.*?\*/|"(?:\\.|[^"\\])*"|[A-Za-z_][\w.]*|\d+|[{}<>;=,\[\]()]|\S', re.S)


def parse(text: str) -> dict[str, ProtoMessage]:
    """The message types in a .proto file, by name (nested ones as Outer.Inner), and their enums
    folded into text."""
    # A comment after a field, on its line, describes that field: put it before the field instead.
    text = re.sub(r"^([ \t]*)([^/\n]*;)[ \t]*//[ \t]*(.*)$", r"\1// \3\n\1\2", text, flags=re.M)
    tokens = _TOKEN.findall(text)
    messages: dict[str, ProtoMessage] = {}
    enums: set[str] = set()
    stack: list[str | None] = []  # the open blocks: a message's name, "" for others, None for a oneof
    oneofs: list[str] = []  # the open oneofs' names
    package = ""
    comment: str | None = None
    i = 0

    def scope() -> str:
        return ".".join(s for s in stack if s)

    def in_message() -> str | None:
        """The message whose fields are being read, or None outside one (in a service, say)."""
        for entry in reversed(stack):
            if entry is None:
                continue
            return scope() if entry else None
        return None

    while i < len(tokens):
        token = tokens[i]
        if token.startswith("//") or token.startswith("/*"):
            comment = token.lstrip("/*").rstrip("*/").strip()
            i += 1
            continue
        if token in {"message", "enum"} and i + 2 < len(tokens) and tokens[i + 2] == "{":
            name = tokens[i + 1]
            full = f"{scope()}.{name}" if scope() else name
            if token == "message":
                messages[full] = ProtoMessage(full, comment=comment)
                stack.append(name)
            else:
                enums.update({full, name})
                stack.append("")
                # skip the enum's body
                depth, i = 1, i + 3
                while i < len(tokens) and depth:
                    depth += {"{": 1, "}": -1}.get(tokens[i], 0)
                    i += 1
                stack.pop()
                comment = None
                continue
            i += 3
            comment = None
            continue
        if token in {"oneof", "service", "extend"} and i + 2 < len(tokens) and tokens[i + 2] == "{":
            stack.append(None if token == "oneof" else "")
            if token == "oneof":
                oneofs.append(tokens[i + 1])
            i += 3
            continue
        if token == "{":
            stack.append("")
            i += 1
            continue
        if token == "}":
            if stack and stack.pop() is None and oneofs:
                oneofs.pop()
            i += 1
            continue
        current = in_message()
        if current in messages and token not in {"option", "reserved", "extensions", ";"}:
            # [repeated|optional] type name = number [options];   or   map<key, value> name = number;
            repeated = token == "repeated"
            if token in {"repeated", "optional", "required"}:
                i += 1
            kind = tokens[i]
            if kind == "map":
                close = tokens.index(">", i)
                kind, i = "map", close + 1
            else:
                i += 1
            if i + 1 < len(tokens) and tokens[i + 1] == "=":
                choice = oneofs[-1] if stack and stack[-1] is None and oneofs else None
                messages[current].fields.append(ProtoField(tokens[i], kind, repeated, comment, choice))
            while i < len(tokens) and tokens[i] != ";":
                i += 1
            i += 1
            comment = None
            continue
        if token == "package" and i + 1 < len(tokens):
            package = tokens[i + 1]
        if token in {"option", "reserved", "extensions", "syntax", "package", "import"}:
            while i < len(tokens) and tokens[i] != ";":
                i += 1
        i += 1
        comment = None
    for message in messages.values():
        for f in message.fields:
            f.type = _resolve(f.type, message.name, messages, package)
            if f.type in enums or f.type.split(".")[-1] in {e.split(".")[-1] for e in enums}:
                f.type = "enum"
    return messages


def _resolve(kind: str, scope: str, messages: dict[str, ProtoMessage], package: str) -> str:
    """A field's message type as the file's full name (Outer.Inner), looked up the way protobuf does:
    from the innermost scope outwards. Other types are left as written."""
    name = kind.lstrip(".")
    if package and name.startswith(package + "."):
        name = name[len(package) + 1 :]
    parts = scope.split(".")
    for depth in range(len(parts), -1, -1):
        candidate = ".".join([*parts[:depth], name])
        if candidate in messages:
            return candidate
    return kind


def envelope(message: ProtoMessage, messages: dict[str, ProtoMessage]) -> tuple[list[ProtoField], list[ProtoField]]:
    """A versioned envelope's (choices, shared fields): a message with one oneof whose every choice
    is a message of its own (``oneof body { OrderV1 order_v1 = 1; OrderV2 order_v2 = 2; }``), and
    the fields outside it that every choice shares (an idempotency key, a timestamp). Two empty
    lists for any other message."""
    groups = {f.oneof for f in message.fields if f.oneof}
    if len(groups) != 1:
        return [], []
    choices = [f for f in message.fields if f.oneof]
    if any(f.repeated or f.type not in messages for f in choices):
        return [], []
    return choices, [f for f in message.fields if not f.oneof]


def logical(f: ProtoField, messages: dict[str, ProtoMessage]) -> str:
    if f.type == "map":
        return "json"
    base = SCALARS.get(f.type) or WELL_KNOWN.get(f.type.lstrip(".")) or ("string" if f.type == "enum" else "json")
    if f.repeated:
        return f"array<{base}>" if base not in {"json"} else "json"
    return base


def _table_name(name: str) -> str:
    return safe_name(re.sub(r"(?<!^)(?=[A-Z])", "_", name.split(".")[-1]).lower(), "table")


def _attributes(message: ProtoMessage, messages: dict[str, ProtoMessage]) -> list[Attribute]:
    return [
        Attribute(name=safe_name(f.name), type=logical(f, messages), nullable=True, description=f.comment)
        for f in message.fields
    ]


def proto_files(location: str) -> list[Path]:
    """The .proto file, or every .proto file in a folder and the folders below it."""
    path = Path(location)
    if path.is_dir():
        found = sorted(p for p in path.rglob("*.proto") if p.is_file())
        if not found:
            raise ValueError(f"no .proto files in {location}")
        return found
    if not path.is_file():
        raise ValueError(f"no .proto file at {location}")
    return [path]


def import_proto(location: str, source: str, only: list[str] | None = None, root: Path | None = None) -> SourceImport:
    """A raw table per message type (or the ones named), for a protobuf source. ``location`` is a
    .proto file or a folder of them.

    A versioned envelope (a message that is only a oneof of other messages) becomes a table per
    choice, named as the choice, with that message's fields as columns: ``AccountDocument { oneof
    body { AccountDocumentV1 account_document_v1 = 1; } }`` becomes ``account_document_v1``. The
    table's ``variant`` property says which choice; the extract code keeps only those messages. Fields
    outside the oneof (an idempotency key, say) come first in every choice's table.

    With the project's ``root``, a relative ``location`` may be from there too, and the tables
    keep their .proto file's path from the project, which the extract code reads it by."""
    if root is not None and not Path(location).exists() and (root / location).exists():
        location = str(root / location)
    result = SourceImport(source=SourceSystem(name=source, type=SourceType.STREAM), partial=bool(only))
    wanted = set(only or [])
    matched: set[str] = set()
    for path in proto_files(location):
        messages = parse(path.read_text(encoding="utf-8"))
        kept = str(path)
        if root is not None:
            try:
                kept = path.resolve().relative_to(root.resolve()).as_posix()
            except ValueError:
                kept = str(path.resolve())
        # Top-level messages are tables, except those other messages use as a field's type: those
        # are parts of a message (or an envelope's choices), not messages of their own.
        used = {f.type for m in messages.values() for f in m.fields if f.type != m.name}
        tops = [m for name, m in messages.items() if "." not in name and name not in used]
        for message in tops:
            choices, shared = envelope(message, messages)
            for choice in choices:
                inner = messages[choice.type]
                own = {f.name for f in inner.fields}
                columns = ProtoMessage(inner.name, [f for f in shared if f.name not in own] + inner.fields)
                names = {message.name, choice.name, inner.name, inner.name.split(".")[-1]}
                if wanted and not names & wanted:
                    continue
                matched |= names & wanted
                result.entities.append(
                    Entity(
                        name=safe_name(choice.name, "table"),
                        source=source,
                        load=LoadPattern.APPEND,
                        description=choice.comment or inner.comment or message.comment,
                        attributes=_attributes(columns, messages),
                        properties={"proto": kept, "message": message.name, "variant": choice.name},
                    )
                )
            if choices:
                continue
            if wanted and message.name not in wanted:
                continue
            matched.add(message.name)
            result.entities.append(
                Entity(
                    name=_table_name(message.name),
                    source=source,
                    load=LoadPattern.APPEND,  # each fetch brings new messages
                    description=message.comment,
                    attributes=_attributes(message, messages),
                    properties={"proto": kept, "message": message.name},
                )
            )
        # a nested message named on its own (--message Order.Line, or just Line)
        for name in sorted(wanted - matched):
            message = messages.get(name) or next(
                (m for k, m in messages.items() if "." in k and k.split(".")[-1] == name), None
            )
            if message is None:
                continue
            matched.add(name)
            result.entities.append(
                Entity(
                    name=_table_name(message.name),
                    source=source,
                    load=LoadPattern.APPEND,  # each fetch brings new messages
                    description=message.comment,
                    attributes=_attributes(message, messages),
                    properties={"proto": kept, "message": message.name},
                )
            )
    if wanted - matched:
        raise ValueError(f"{location} has no message {', '.join(sorted(wanted - matched))}")
    if not result.entities:
        raise ValueError(f"{location} has no message types")
    names = [e.name for e in result.entities]
    twice = sorted({n for n in names if names.count(n) > 1})
    if twice:
        raise ValueError(f"two messages would both be table {', '.join(twice)}; import them with --message")
    return result


__all__ = ["ProtoField", "ProtoMessage", "envelope", "import_proto", "logical", "parse", "proto_files"]
