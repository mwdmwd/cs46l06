"""Parse report layouts from HID short-item descriptors."""

from __future__ import annotations

from dataclasses import dataclass, field

# HID short item prefixes without the two size bits.
INPUT, OUTPUT, COLLECTION, FEATURE, END_COLLECTION = 0x80, 0x90, 0xA0, 0xB0, 0xC0
APPLICATION = 1  # Collection type


@dataclass
class Report:
    """Fields contributed by one top-level collection, excluding the report ID."""

    data_bits: int = 0
    constant_bits: int = 0


@dataclass
class Collection:
    """Top-level collection with reports keyed by ID (0 for unnumbered reports)."""

    kind: int
    usage_page: int
    usage: int
    inputs: dict[int, Report] = field(default_factory=dict)
    outputs: dict[int, Report] = field(default_factory=dict)
    features: dict[int, Report] = field(default_factory=dict)


@dataclass
class Descriptor:
    collections: list[Collection] = field(default_factory=list)


def parse(desc: bytes | bytearray) -> Descriptor:
    """Parse the full descriptor, raising ValueError for malformed or unsupported items."""
    descriptor = Descriptor()
    page = report_id = size = count = 0
    stack: list[tuple[int, int, int, int]] = []
    local_usage: tuple[int, int] | None = None
    depth = 0
    pos = 0
    while pos < len(desc):
        prefix = desc[pos]
        pos += 1
        n = (0, 1, 2, 4)[prefix & 3]
        if pos + n > len(desc):
            raise ValueError("Truncated HID item")
        if prefix & 0x0C == 0x0C:
            raise ValueError("Reserved or long HID item")
        value = int.from_bytes(desc[pos : pos + n], "little")
        pos += n
        tag = prefix & 0xFC

        # Global items persist across reports, including changes of Report ID.
        if tag == 0x04:  # Usage Page
            page = value
        elif tag == 0x74:  # Report Size (bits)
            size = value
        elif tag == 0x84:  # Report ID
            if not 1 <= value <= 255:
                raise ValueError("Invalid report ID")
            report_id = value
        elif tag == 0x94:  # Report Count
            count = value
        elif tag == 0xA4:  # Push
            if n:
                raise ValueError("Invalid global Push")
            stack.append((page, report_id, size, count))
        elif tag == 0xB4:  # Pop
            if n or not stack:
                raise ValueError("Invalid global Pop")
            page, report_id, size, count = stack.pop()
        elif tag == 0x08 and local_usage is None:  # Usage
            local_usage = (value, n)

        if tag & 0x0C:  # Only Main items consume local state.
            continue
        if tag == COLLECTION:
            if depth == 0:
                if local_usage is None:
                    raise ValueError("Top-level collection has no usage")
                usage, width = local_usage
                usage_page = usage >> 16 if width == 4 else page
                descriptor.collections.append(Collection(value, usage_page, usage & 0xFFFF))
            elif value == APPLICATION:
                raise ValueError("Nested Application collection")
            depth += 1
        elif tag == END_COLLECTION:
            if not depth or n:
                raise ValueError("Invalid End Collection")
            depth -= 1
        elif tag in (INPUT, OUTPUT, FEATURE):
            if not depth or not n or not size or not count:
                raise ValueError("Invalid report field")
            collection = descriptor.collections[-1]
            if tag == INPUT:
                reports = collection.inputs
            elif tag == OUTPUT:
                reports = collection.outputs
            else:
                reports = collection.features
            report = reports.setdefault(report_id, Report())
            if value & 1:
                report.constant_bits += size * count
            else:
                report.data_bits += size * count
        else:
            raise ValueError(f"Unknown HID main item {tag:#x}")
        local_usage = None

    if depth or stack:
        raise ValueError("Unclosed collection or global Push")
    if not descriptor.collections:
        raise ValueError("No HID collections")
    return descriptor
