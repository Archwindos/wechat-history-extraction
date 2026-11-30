"""Parse local attachment identifiers from message metadata."""
import re


def _fields(blob):
    """Read bounded protobuf fields without interpreting unrelated payloads."""
    offset = 0

    def varint():
        nonlocal offset
        value = 0
        for shift in range(0, 70, 7):
            if offset >= len(blob):
                raise ValueError('truncated protobuf')
            byte = blob[offset]
            offset += 1
            value |= (byte & 127) << shift
            if byte < 128:
                return value
        raise ValueError('oversized protobuf integer')

    result = []
    while offset < len(blob):
        key = varint()
        field, wire = key >> 3, key & 7
        if not field:
            raise ValueError('invalid protobuf field')
        if wire == 0:
            value = varint()
        elif wire in (1, 2, 5):
            length = varint() if wire == 2 else 8 if wire == 1 else 4
            value = blob[offset:offset + length]
            offset += length
            if len(value) != length:
                raise ValueError('truncated protobuf value')
        else:
            raise ValueError('unsupported protobuf wire type')
        result.append((field, wire, value))
    return result


def _image_resource_id(packed_hex):
    # Verified macOS v4 profile: MessageResourceInfo.packed_info field 2.1
    # names the hardlink file identifier, not the image XML's content MD5.
    try:
        blob = bytes.fromhex(packed_hex or '')
        if len(blob) > 4096:
            return None
        outer = [v for f, w, v in _fields(blob) if f == 2 and w == 2]
        if len(outer) != 1:
            return None
        inner = [v for f, w, v in _fields(outer[0]) if f == 1 and w == 2]
        if len(inner) == 1 and re.fullmatch(rb'[0-9a-fA-F]{32}', inner[0]):
            return inner[0].decode('ascii').lower()
    except (ValueError, TypeError):
        pass
    return None
