#!/usr/bin/env python3
"""Query and control the Apple USB-C headphone adapter via Linux hidraw.

Tested on A2155 (05ac:110a, bcdDevice 26.50) from a cold plug.

The adapter exposes a 64-byte HVCI (HID Vendor Command Interface?) mailbox
over vendor HID. It reports its factory default (0x33), while the runtime
setting (0x17) and hardware EQ state (0x0A-0x0D) reset on USB power loss.
Lower the playback volume before disabling EU mode.
"""

from __future__ import annotations

import argparse
import fcntl
import os
import select
import stat
import struct
import sys
import time
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import NamedTuple, cast

import cs46l06_eq as eq_dsp
import hid_descriptor as hid

# All requests include output report ID 1.
PROTOCOL_VERSION = bytes.fromhex("01 00") + bytes(62)
DEVICE_INFO = bytes.fromhex("01 07") + bytes(62)
DFU_IDS = bytes.fromhex("01 08") + bytes(62)
HEADSET_ID = bytes.fromhex("01 09") + bytes(62)
# AppleUSBAudio's DisableL06EQ sends an eight-byte payload at offset 8.
DISABLE_EQ = bytes.fromhex("01 0c 00 00 00 00 08 00  00 01 00 01 00 01 00 00") + bytes(48)
EQ_STATUS = bytes.fromhex("01 0d") + bytes(62)
JACK_PRESENCE = bytes.fromhex("01 1b") + bytes(62)
QUERY = bytes.fromhex("01 33") + bytes(62)
GAIN = {
    "eu-off": bytes.fromhex("01 17 00 00") + bytes(60),
    "eu-on": bytes.fromhex("01 17 01 00") + bytes(60),
}
REPLY_SIZES = {
    PROTOCOL_VERSION: 0,
    DEVICE_INFO: 40,
    DFU_IDS: 8,
    HEADSET_ID: 4,
    DISABLE_EQ: 4,
    EQ_STATUS: 20,
    JACK_PRESENCE: 1,
    QUERY: 3,
    GAIN["eu-off"]: 0,
    GAIN["eu-on"]: 0,
}
EQ_MODE_NAMES = {0: "default", 1: "flat", 2: "preset", 4: "custom"}
HIDROOT = Path("/sys/bus/hid/devices")
# linux/hidraw.h, asm-generic ioctl encoding (x86, ARM, arm64, etc.)
HIDIOCGRAWINFO = 0x80084803
HIDIOCGRDESCSIZE = 0x80044801
HIDIOCGRDESC = 0x90044802
HIDIOCGINPUT64 = 0xC040480A
HID_MAX_DESCRIPTOR_SIZE = 4096


class _CliArgs(argparse.Namespace):
    mode: str | None = None
    eq_preset: int | None = None
    eq_peq: list[str] | None = None
    eq_file: Path | None = None
    eq_slot: str = "48k"
    eq_preamp: float | None = None
    eq_rate: float | None = None
    device: Path | None = None
    verbose: bool = False
    seconds: int | None = None


class ReplyHeader(NamedTuple):
    report_id: int
    opcode: int
    argument: int
    status: int
    size: int

    @classmethod
    def unpack(cls, frame: bytes | bytearray) -> ReplyHeader:
        report_id, opcode, argument, status, size = struct.unpack_from("<BBHhH", frame)
        return cls(int(report_id), int(opcode), int(argument), int(status), int(size))

    def __str__(self) -> str:
        hint = (
            " ('CL', HVCI_APP_DETACH_TO_DFU)"
            if (self.opcode, self.argument) == (0x02, 0x434C)
            else ""
        )
        return (
            f"Command 0x{self.opcode:02X} with argument 0x{self.argument:04X}{hint} "
            f"returned status {self.status} (0x{self.status & 0xFFFF:04X})."
        )


def matches_descriptor(desc: bytes | bytearray) -> bool:
    """Require both 63-byte reports in the adapter's vendor application."""
    if len(desc) >= HID_MAX_DESCRIPTOR_SIZE:
        return False  # hidraw cannot fetch this descriptor for verification.
    try:
        descriptor = hid.parse(desc)
    except ValueError:
        return False

    payload = hid.Report(data_bits=63 * 8)
    matched = False
    for collection in descriptor.collections:
        vendor = (
            collection.kind == hid.APPLICATION
            and collection.usage_page == 0xFF00
            and collection.usage == 1
        )
        if vendor and matched:
            return False  # Ambiguous vendor application.
        output = collection.outputs.get(1)
        reply = collection.inputs.get(2)
        if output is None and reply is None:
            continue
        # Report IDs are shared across collections. Both must belong here in full.
        if not vendor or output != payload or reply != payload:
            return False
        matched = True
    return matched


def devices() -> list[Path]:
    candidates: list[Path] = []
    for dev in HIDROOT.glob("0003:05AC:110A.*"):
        if matches_descriptor((dev / "report_descriptor").read_bytes()):
            for node in (dev / "hidraw").glob("hidraw[0-9]*"):
                candidates.append(Path("/dev") / node.name)
    return sorted(candidates)


def locate(candidates: Sequence[Path], device: Path | None) -> Path:
    if device is not None:
        if device not in candidates:
            raise RuntimeError(f"{device} is not a matching Apple adapter. Try --list.")
        return device
    if len(candidates) > 1:
        raise RuntimeError(
            "Multiple adapters found. Use --device with one of " + ", ".join(map(str, candidates))
        )
    if not candidates:
        raise RuntimeError(
            "No matching 05ac:110a vendor interface. "
            "Check hidraw support, permissions and connected adapters."
        )
    return candidates[0]


def verify(fd: int) -> None:
    # Re-check the opened device so a disconnect/reconnect race can't
    # redirect a report to the consumer controls or a different product.
    if not stat.S_ISCHR(os.fstat(fd).st_mode):
        raise RuntimeError("Not a character device")
    info = bytearray(8)
    fcntl.ioctl(fd, HIDIOCGRAWINFO, info, True)
    if struct.unpack("=IHH", info) != (3, 0x05AC, 0x110A):
        raise RuntimeError("Unexpected USB device")
    size = bytearray(4)
    fcntl.ioctl(fd, HIDIOCGRDESCSIZE, size, True)
    length = struct.unpack("=I", size)[0]
    if not 0 < length < HID_MAX_DESCRIPTOR_SIZE:
        raise RuntimeError("Unexpected report descriptor size")
    desc = size + bytearray(HID_MAX_DESCRIPTOR_SIZE)
    fcntl.ioctl(fd, HIDIOCGRDESC, desc, True)
    if not matches_descriptor(desc[4 : 4 + length]):
        raise RuntimeError("Unexpected report descriptor")


def receive(
    fd: int, seconds: float, label: str, verbose: bool, *, passive: bool = False
) -> Iterator[bytes]:
    end = time.monotonic() + seconds
    while True:
        remain = end - time.monotonic()
        if remain <= 0 or not select.select([fd], [], [], remain)[0]:
            return
        try:
            frame = os.read(fd, 4096)
        except BlockingIOError:
            continue
        if not frame:
            raise RuntimeError("Disconnected")
        if passive or verbose:
            print(
                f"{label} [{len(frame)}] {frame.hex(' ')}",
                file=sys.stdout if passive else sys.stderr,
                flush=True,
            )
        if passive and verbose and len(frame) == 64 and frame[0] == 2:
            print(ReplyHeader.unpack(frame), file=sys.stderr)
        yield frame


def exchange(
    fd: int,
    request: bytes,
    seconds: float,
    verbose: bool,
    *,
    expected_size: int | None = None,
    pre_wait: float = 0.2,
) -> tuple[ReplyHeader, bytes]:
    expected = REPLY_SIZES[request] if expected_size is None else expected_size
    # Numbered HID reports include their ID. Require the exact opcode and
    # argument echo, especially for EU-on, where an old EU-off ACK is invalid.
    # Opcode 0x00 replaces the echoed argument with the protocol version.
    pending = next(receive(fd, pre_wait, "PRE", verbose), None)
    if pending is not None:
        detail = f" {ReplyHeader.unpack(pending)}" if len(pending) == 64 and pending[0] == 2 else ""
        raise RuntimeError(f"Unsolicited report pending. Skipping write.{detail}")
    if verbose:
        print("OUT [64]", request.hex(" "), file=sys.stderr, flush=True)
    count = os.write(fd, request)
    if count != len(request):
        raise RuntimeError(f"Short write ({count} bytes), no retry")
    frame = next(receive(fd, seconds, "IN", verbose), None)
    if frame is None:
        raise RuntimeError(f"No reply to 0x{request[1]:02x} within {seconds} s.")
    if len(frame) != 64:
        raise RuntimeError(f"Expected 64 bytes, received {len(frame)}.")
    reply = ReplyHeader.unpack(frame)
    header_match = (
        frame[:2] == b"\x02\x00" if request[1] == 0x00 else frame[:4] == b"\x02" + request[1:4]
    )
    if not header_match:
        detail = f" {reply}" if reply.report_id == 2 else ""
        raise RuntimeError(f"Unexpected reply header {frame[:4].hex(' ')}.{detail}")
    if reply.status != 1:
        raise RuntimeError(str(reply))
    if verbose:
        print(reply, file=sys.stderr)
    if reply.size != expected:
        raise RuntimeError(f"Expected {expected} payload bytes, received {reply.size}.")
    return reply, frame


def transact(
    fd: int,
    request: bytes,
    seconds: float,
    verbose: bool,
    *,
    expected_size: int | None = None,
    pre_wait: float = 0.2,
) -> bytes:
    reply, frame = exchange(
        fd, request, seconds, verbose, expected_size=expected_size, pre_wait=pre_wait
    )
    return frame[8 : 8 + reply.size]


def resolve_default_mode(explicit_mode: str | None, *, is_tty: bool) -> str:
    """Default to the interactive TUI on a TTY, or passive listen otherwise."""
    if explicit_mode is not None:
        return explicit_mode
    return "tui" if is_tty else "listen"


def format_eq_slot(name: str, slot: bytes) -> str:
    mode = slot[0]
    preset = int.from_bytes(slot[1:5], "little")
    label = EQ_MODE_NAMES.get(mode, "unknown")
    if mode == 2:
        detail = f"preset {preset}"
    elif preset:
        detail = f"{label}, last preset {preset}"
    else:
        detail = label
    return f"{name}={mode} ({detail})"


def format_headset_id(data: bytes) -> str:
    headset = int.from_bytes(data, "little")
    # A headset with a detected microphone can still report zero.
    if headset & 0xFFFF:
        tones = [(headset >> shift) & 7 for shift in (0, 3, 6, 9)]
        return f"iPHS ID 0x{headset:08x}, tones {tones}, bit 12 {(headset >> 12) & 1}."
    return f"iPHS ID 0x{headset:08x}, no headset ID in the low word."


def run(
    fd: int,
    mode: str,
    seconds: float,
    verbose: bool,
    *,
    eq_slot: str = "48k",
    eq_preset: int | None = None,
    eq_specs: Sequence[eq_dsp.FilterSpec] = (),
    eq_preamp: float = 0.0,
    eq_rate: float = eq_dsp.DEFAULT_DSP_RATE,
) -> None:
    if mode == "listen":
        print(f"Listening for {seconds:g} s. No output reports.", file=sys.stderr, flush=True)
        for _ in receive(fd, seconds, "IN", verbose, passive=True):
            pass
        return
    if mode == "get-input":
        # Separate diagnostic only. This could be stale data. Never gate a gain
        # change on a control-pipe read or on data from a previous invocation.
        buf = bytearray(64)
        buf[0] = 2
        n = int(fcntl.ioctl(fd, HIDIOCGINPUT64, buf, True))
        if not 0 < n <= 64:
            raise RuntimeError(f"Unexpected GET_REPORT length {n}")
        print(f"GET_REPORT [{n}], possibly stale:", buf[:n].hex(" "))
        if verbose and n == 64 and buf[0] == 2:
            print("Possibly stale.", ReplyHeader.unpack(buf), file=sys.stderr)
        return
    if mode == "info":
        ver_reply, _ = exchange(fd, PROTOCOL_VERSION, seconds, verbose)
        dev_info = transact(fd, DEVICE_INFO, seconds, verbose)
        _, dfu_frame = exchange(fd, DFU_IDS, seconds, verbose)
        jack = transact(fd, JACK_PRESENCE, seconds, verbose)
        factory = transact(fd, QUERY, seconds, verbose)
        eq = transact(fd, EQ_STATUS, seconds, verbose)
        headset = transact(fd, HEADSET_ID, seconds, verbose)
        # Offsets 32-35 hold build, release, minor, major (reversed bcdDevice nibbles).
        fw = ".".join(str(b) for b in reversed(dev_info[32:36]))
        dfu_vid, dfu_pid = struct.unpack_from("<II", dfu_frame, 8)
        tail_bcd = int(struct.unpack_from("<H", dfu_frame, 16)[0])
        bcd_note = (
            f", trailing bcdDevice {tail_bcd >> 8:02x}.{tail_bcd & 0xFF:02x}" if tail_bcd else ""
        )
        jack_val = jack[0]
        jack_state = {0: "unplugged", 1: "plugged"}.get(jack_val, "unknown")
        state = "ON" if factory[0] & 1 else "OFF"
        slots = ", ".join(
            format_eq_slot(name, eq[off : off + 5])
            for name, off in (("EQ48Flat", 0), ("EQ192Flat", 5), ("EQMicFlat", 10), ("Slot4", 15))
        )
        print(f"HVCI version (0x00): 0x{ver_reply.argument:04x}")
        print(f"Firmware version (0x07[32..35]): {fw}")
        print(f"DFU IDs (0x08): {dfu_vid:04x}:{dfu_pid:04x}{bcd_note}")
        print(f"Jack (0x1B): {jack_state} (0x{jack_val:02x})")
        print(f"Factory EU mode (0x33): {state} ({factory.hex(' ')})")
        print(f"EQ status (0x0D): {slots}")
        print(format_headset_id(headset))
        return
    if mode == "headset-id":
        data = transact(fd, HEADSET_ID, seconds, verbose)
        print(format_headset_id(data))
        return
    if mode == "eq-preset":
        assert eq_preset is not None
        stage_req = eq_dsp.build_preset_frame(eq_slot, eq_preset)
        commit_req = eq_dsp.build_mode_frame(eq_slot, 2)
        transact(fd, stage_req, seconds, verbose, expected_size=0)
        transact(fd, commit_req, seconds, verbose, expected_size=4)
        eq = transact(fd, EQ_STATUS, seconds, verbose)
        _, pair_idx, _, _ = eq_dsp.SLOTS[eq_slot]
        slot_bytes = eq[pair_idx * 5 : pair_idx * 5 + 5]
        active_mode = slot_bytes[0]
        active_preset = int.from_bytes(slot_bytes[1:5], "little")
        if active_mode != 2 or active_preset != eq_preset:
            raise RuntimeError(
                f"EQ readback mismatch on {eq_slot}: mode={active_mode}, preset={active_preset}."
            )
        print(f"Slot {eq_slot}: activated built-in EQ preset {eq_preset} (mode 2).")
        return
    if mode in ("eq-peq", "eq-file"):
        _, pair_idx, stages, _ = eq_dsp.SLOTS[eq_slot]
        words = eq_dsp.encode_bank(eq_specs, stages=stages, preamp_db=eq_preamp, fs=eq_rate)
        peak = eq_dsp.max_gain_db(words, fs=eq_rate)
        if peak > 0.5:
            print(
                f"Warning: peak EQ gain is {peak:+.2f} dB; consider --eq-preamp {-peak:.1f} "
                "to avoid digital clipping.",
                file=sys.stderr,
                flush=True,
            )
        if verbose:
            for idx in range(stages):
                chunk = words[5 * idx : 5 * idx + 5]
                hex_words = " ".join(f"{w & 0xFFFFFFFF:08x}" for w in chunk)
                print(f"EQ stage {idx}: {hex_words}", file=sys.stderr, flush=True)
        for req in eq_dsp.build_load_frames(eq_slot, words):
            transact(fd, req, seconds, verbose, expected_size=0)
        transact(fd, eq_dsp.build_mode_frame(eq_slot, 4), seconds, verbose, expected_size=4)
        eq = transact(fd, EQ_STATUS, seconds, verbose)
        active_mode = eq[pair_idx * 5]
        if active_mode != 4:
            raise RuntimeError(
                f"EQ readback mismatch on {eq_slot}: mode={active_mode}, expected 4."
            )
        summary = ", ".join(spec.describe() for spec in eq_specs) or "flat"
        preamp_note = f", preamp {eq_preamp:+g} dB" if eq_preamp else ""
        print(
            f"Slot {eq_slot}: loaded {len(eq_specs)}/{stages} biquads @ {eq_rate:g} Hz"
            f"{preamp_note} (mode 4): {summary}."
        )
        return
    if mode == "eq-status":
        data = transact(fd, EQ_STATUS, seconds, verbose)
        # Apple names the first three EQ slots; slot 4 at offset 15 has 3 custom
        # biquads (15 words via 0x0B) vs 7 (35 words) and is likely sidetone.
        # Modes are 0 (default), 1 (flat), 2 (preset via 0x0A), 4 (custom via 0x0B).
        print(f"EQ48Flat={data[0]}, EQ192Flat={data[5]}, EQMicFlat={data[10]}")
        return
    data = transact(fd, QUERY, seconds, verbose)
    if mode == "query":
        state = "ON" if data[0] & 1 else "OFF"
        print(f"Factory EU mode: {state} ({data.hex(' ')})")
        return
    if data != bytes.fromhex("01 00 00"):
        raise RuntimeError(f"Unrecognised factory profile {data.hex(' ')}. Settings unchanged.")
    if mode == "disable-eq":
        try:
            data = transact(fd, DISABLE_EQ, seconds, verbose)
        except (OSError, RuntimeError) as exc:
            raise RuntimeError(f"{exc} EQ state unconfirmed.") from exc
        # Even a single selector returned 01 01 01 01. Only 0x0d tracked the changes.
        print(f"Flat EQ request acknowledged ({data.hex(' ')}). Read back with --eq-status.")
        return
    try:
        transact(fd, GAIN[mode], seconds, verbose)
    except (OSError, RuntimeError) as exc:
        raise RuntimeError(f"{exc} Runtime gain unconfirmed.") from exc
    if mode == "eu-off":
        print("EU mode OFF (full gain).")
    else:
        print("EU mode ON (-6 dB, A2155 factory setting).")


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        allow_abbrev=False,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    actions = parser.add_mutually_exclusive_group()
    parser.set_defaults(mode=None)
    for name, help_text in [
        ("tui", "launch interactive EQ and EU-mode TUI (default on a TTY)"),
        ("list", "list matching vendor HID nodes"),
        ("info", "read HVCI version, firmware, DFU IDs, jack, EU, EQ and headset status"),
        ("query", "show factory EU mode (independent of current gain)"),
        ("headset-id", "read the iPHS headset ID (zero is possible with a headset attached)"),
        ("eq-status", "read active EQ modes for 48k, 192k, and mic"),
        ("disable-eq", "request flat EQ for playback and microphone (0x0C mode 1)"),
        ("eu-off", "disable EU mode for this session (+6 dB)"),
        ("eu-on", "restore factory gain on the A2155"),
        ("listen", "listen passively for input reports (default when non-interactive)"),
        ("get-input", "read the last input report via GET_REPORT (can be stale)"),
    ]:
        actions.add_argument(
            "--" + name, dest="mode", action="store_const", const=name, help=help_text
        )
    actions.add_argument(
        "--eq-preset",
        type=int,
        choices=range(5),
        metavar="0..4",
        help="activate a built-in ROM EQ preset (0-4) via 0x0A + mode 2",
    )
    actions.add_argument(
        "--eq-peq",
        nargs="+",
        metavar="SPEC",
        help="load custom hardware biquads via 0x0B + mode 4 "
        "(e.g. pk:1000:-6:2 ls:105:+3.5:0.71 hs:8000:-2:0.71 lp:12000 hp:40 no:3000:4 q30:...)",
    )
    actions.add_argument(
        "--eq-file",
        type=Path,
        metavar="FILE",
        help="load an EqualizerAPO / AutoEq text preset via 0x0B + mode 4",
    )
    parser.add_argument(
        "--eq-slot",
        choices=tuple(eq_dsp.SLOTS),
        default="48k",
        help="target EQ slot for --eq-preset/--eq-peq/--eq-file (default 48k)",
    )
    parser.add_argument(
        "--eq-preamp",
        type=float,
        default=None,
        metavar="DB",
        help="preamp gain in dB for --eq-peq/--eq-file (adds to Preamp: in --eq-file)",
    )
    parser.add_argument(
        "--eq-rate",
        type=float,
        default=None,
        metavar="HZ",
        help=f"internal DSP sample rate in Hz (default {eq_dsp.DEFAULT_DSP_RATE:g}; "
        "measured 48660-48980 Hz across two A2155 units)",
    )
    parser.add_argument(
        "--device",
        type=Path,
        metavar="/dev/hidrawN",
        help="select one of the nodes shown by --list",
    )
    parser.add_argument(
        "-v", "--verbose", action="store_true", help="show device, HID reports and reply status"
    )
    parser.add_argument(
        "--seconds",
        type=int,
        choices=range(1, 61),
        metavar="N",
        help="listen time per reply, 1-60 seconds (default 5 passive, 2 active)",
    )
    args = parser.parse_args(namespace=_CliArgs())
    if args.eq_preset is not None:
        args.mode = "eq-preset"
    elif args.eq_peq is not None:
        args.mode = "eq-peq"
    elif args.eq_file is not None:
        args.mode = "eq-file"
    is_tty = sys.stdin.isatty() and sys.stdout.isatty()
    mode = resolve_default_mode(args.mode, is_tty=is_tty)

    eq_mode = mode in ("eq-preset", "eq-peq", "eq-file", "tui")
    if args.eq_slot != "48k" and not eq_mode:
        parser.error("--eq-slot requires --eq-preset, --eq-peq, --eq-file, or --tui")
    if args.eq_preamp is not None and mode not in ("eq-peq", "eq-file"):
        parser.error("--eq-preamp requires --eq-peq or --eq-file")
    if args.eq_rate is not None and mode not in ("eq-peq", "eq-file", "tui"):
        parser.error("--eq-rate requires --eq-peq, --eq-file, or --tui")
    if mode == "tui" and not is_tty:
        raise RuntimeError("--tui requires an interactive terminal (TTY).")

    eq_specs: list[eq_dsp.FilterSpec] = []
    eq_preamp = args.eq_preamp or 0.0
    eq_rate = eq_dsp.DEFAULT_DSP_RATE if args.eq_rate is None else args.eq_rate
    try:
        if mode == "eq-preset":
            assert args.eq_preset is not None
            eq_dsp.build_preset_frame(args.eq_slot, args.eq_preset)
        elif mode == "eq-peq":
            assert args.eq_peq is not None
            eq_specs = [eq_dsp.parse_filter_spec(s) for s in args.eq_peq]
            _, _, stages, _ = eq_dsp.SLOTS[args.eq_slot]
            eq_dsp.encode_bank(eq_specs, stages=stages, preamp_db=eq_preamp, fs=eq_rate)
        elif mode == "eq-file":
            assert args.eq_file is not None
            file_preamp, eq_specs = eq_dsp.parse_apo_text(args.eq_file.read_text(encoding="utf-8"))
            eq_preamp += file_preamp
            _, _, stages, _ = eq_dsp.SLOTS[args.eq_slot]
            eq_dsp.encode_bank(eq_specs, stages=stages, preamp_db=eq_preamp, fs=eq_rate)
        elif mode == "tui" and not 8000.0 <= eq_rate <= 192000.0:
            raise ValueError("DSP sample rate must be in [8000, 192000] Hz")
    except ValueError as exc:
        raise RuntimeError(str(exc)) from exc

    candidates = devices()
    if mode == "list":
        if args.device:
            parser.error("--list cannot be combined with --device")
        for path in candidates:
            print(path)
        return 0 if candidates else 1
    node = locate(candidates, args.device)
    flags = os.O_RDONLY if mode in ("listen", "get-input") else os.O_RDWR
    fd = os.open(node, flags | os.O_NONBLOCK | os.O_CLOEXEC | os.O_NOFOLLOW)
    try:
        verify(fd)
        if mode == "tui":
            try:
                import cs46l06_tui
            except ModuleNotFoundError as exc:
                if exc.name in ("textual", "rich"):
                    raise RuntimeError(
                        "Interactive TUI requires 'textual' (see requirements.txt or your "
                        "distro package). Use --info, --eq-peq, --eu-off, or --listen for CLI mode."
                    ) from exc
                raise

            cs46l06_tui.run_tui(
                cast("cs46l06_tui.HidProtocol", sys.modules[__name__]),
                fd,
                node,
                seconds=args.seconds or 2,
                initial_slot=args.eq_slot,
                initial_rate=eq_rate,
            )
            return 0
        if args.verbose:
            print(f"{node}: 05ac:110a vendor HID", file=sys.stderr, flush=True)
        run(
            fd,
            mode,
            args.seconds or (5 if mode == "listen" else 2),
            args.verbose,
            eq_slot=args.eq_slot,
            eq_preset=args.eq_preset,
            eq_specs=eq_specs,
            eq_preamp=eq_preamp,
            eq_rate=eq_rate,
        )
    finally:
        os.close(fd)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, RuntimeError) as exc:
        sys.exit(f"Error: {exc}")
    except KeyboardInterrupt:
        sys.exit(130)
