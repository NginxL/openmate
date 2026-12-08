"""Build the Feishu protocol subset in a short-lived Python process."""

import ast
import json
import os
from pathlib import Path
import sys
import tempfile

from google.protobuf import descriptor_pb2


def serialized_descriptor(path):
    marker = b"AddSerializedFile(b'"
    source = Path(path).read_bytes()
    if source.count(marker) != 1:
        raise ValueError("expected one AddSerializedFile bytes literal")
    start = source.index(marker) + len(marker) - 2
    end = source.find(b"\n", start)
    literal = source[start:] if end == -1 else source[start:end]
    if not literal.endswith(b"')"):
        raise ValueError("unexpected AddSerializedFile line ending")
    value = ast.literal_eval(literal[:-1].decode("ascii"))
    if not isinstance(value, bytes):
        raise ValueError("expected a serialized descriptor in bytes")
    return value


def _namespace(message):
    return not (message.field or message.oneof_decl or message.extension or message.extension_range)


def closure(fd, roots):
    """Return fully retained names. A partial top-level namespace is implicit in its children."""
    prefix = fd.package + "." if fd.package else ""
    messages = {}
    enums = set()

    def index(message, name):
        messages[name] = message
        enums.update(name + "." + enum.name for enum in message.enum_type)
        for nested in message.nested_type:
            index(nested, name + "." + nested.name)

    enums.update(prefix + enum.name for enum in fd.enum_type)
    for message in fd.message_type:
        index(message, prefix + message.name)

    need = set()
    pending = list(roots)

    def retain(name):
        if name in need:
            return
        need.add(name)
        message = messages.get(name)
        if message is None:
            return
        for field in (*message.field, *message.extension):
            if field.type_name:
                pending.append(field.type_name.lstrip("."))
            if field.extendee:
                pending.append(field.extendee.lstrip("."))
        need.update(name + "." + enum.name for enum in message.enum_type)
        for nested in message.nested_type:
            retain(name + "." + nested.name)

    while pending:
        name = pending.pop()
        if name not in messages and name not in enums:
            raise KeyError(name)
        parts = name[len(prefix):].split(".")
        if len(parts) > 1:
            top = prefix + parts[0]
            # The outermost message below a namespace must be retained whole, including map entries and enums.
            name = prefix + ".".join(parts[:2]) if _namespace(messages[top]) else top
        retain(name)
    return need


def pruned(fd, need):
    if fd.dependency or fd.service or fd.extension:
        raise ValueError("expected a self-contained message descriptor")
    prefix = fd.package + "." if fd.package else ""
    out = descriptor_pb2.FileDescriptorProto()
    for field in ("name", "package", "syntax", "edition"):
        if fd.HasField(field):
            setattr(out, field, getattr(fd, field))
    if fd.HasField("options"):
        out.options.CopyFrom(fd.options)
    for message in fd.message_type:
        name = prefix + message.name
        if name in need:
            out.message_type.add().CopyFrom(message)
            continue
        children = [child for child in message.nested_type if name + "." + child.name in need]
        enums = [enum for enum in message.enum_type if name + "." + enum.name in need]
        if children or enums:
            if not _namespace(message):
                raise ValueError("cannot partially retain " + name)
            target = out.message_type.add()
            target.CopyFrom(message)
            target.ClearField("nested_type")
            target.ClearField("enum_type")
            target.nested_type.extend(children)
            target.enum_type.extend(enums)
    for enum in fd.enum_type:
        if prefix + enum.name in need:
            out.enum_type.add().CopyFrom(enum)
    return out


def main(argv):
    source, cmd_map, root_manifest, output = argv
    direct, requests = json.loads(root_manifest)
    commands = json.loads(Path(cmd_map).read_bytes())["by_req"]
    roots = direct + requests + [commands[name]["resp"] for name in requests]
    fd = descriptor_pb2.FileDescriptorProto.FromString(serialized_descriptor(source))
    need = closure(fd, [fd.package + "." + name for name in roots])
    blob = pruned(fd, need).SerializeToString(deterministic=True)

    tmp = tempfile.NamedTemporaryFile(dir=Path(output).parent, prefix=".lark_all-", delete=False)
    try:
        with tmp:
            tmp.write(blob)
        os.replace(tmp.name, output)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


if __name__ == "__main__":
    main(sys.argv[1:])
