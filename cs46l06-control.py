#!/usr/bin/env python3
"""CS46L06 EU mode switcher and DFU recovery helper for the Apple USB-C headphone adapter.

GNU/Linux recovery (stop playback first, leave the USB device connected):
    sudo python cs46l06-control.py --detach repair
    sudo python cs46l06-control.py dfu-status
    sudo python cs46l06-control.py dfu-exit

Termux (install python, store cs46l06-control.py and cs46l06_eq.py in your home directory):
    python cs46l06-control.py --su list
    python cs46l06-control.py --su --detach --trace diag
    python cs46l06-control.py --su --detach eu-off
    python cs46l06-control.py --su --detach eu-on
    python cs46l06-control.py --su --detach restore
    python cs46l06-control.py --su --detach eq-peq --eq-preamp -4 --eq-peq ls:105:+3.5:0.71 pk:3000:-4:2
    python cs46l06-control.py --su --detach eq-file --eq-file headphone-autoeq.txt
    python cs46l06-control.py --su --detach eq-preset --eq-preset 4
    python cs46l06-control.py --su --detach eq-flat

An Android USB permission grant can also supply the device FD:
    termux-usb -l
    python cs46l06-control.py --termux /dev/bus/usb/001/002 --detach diag

Static reconstruction from AppleUSBAudio 640.12, usbaudiod 750.4 and
UARPUpdaterServiceDFU 1207.140.2 (macOS 15.6.1).
"""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import errno
import fcntl
import glob
import os
import re
import shlex
import signal
import stat
import struct
import sys
import time
from collections.abc import Generator, Mapping, Sequence
from typing import TYPE_CHECKING, Protocol, TypedDict

if TYPE_CHECKING:
    import cs46l06_eq as eq_dsp_mod

APPLE = (0x05AC, 0x110A)
APPLE_DFU = (0x05AC, 0xF01A)
DFU_ACTIONS = {"dfu-status", "dfu-exit"}
EQ_ACTIONS = {"eq-flat", "disable-eq", "eq-preset", "eq-peq", "eq-file"}
EQ_SLOTS = ("48k", "192k", "mic", "slot4")
DISABLE_EQ = bytes.fromhex("01 0c 00 00 00 00 08 00  00 01 00 01 00 01 00 00") + bytes(48)
# UAC MEM selectors: 'ID' (chip ID), 'UL' (mailbox lock), 'HC' (HVCI command mailbox).
ID, STATE, BOX = 0x4944, 0x554C, 0x4843
CHIP, LOCKED, READY = b"EJVTDMDG", b"HMEMLOCK", b"HMEMUNLK"
DFU_STATES = {
    0: "appIDLE",
    1: "appDETACH",
    2: "dfuIDLE",
    3: "dfuDNLOAD-SYNC",
    4: "dfuDNBUSY",
    5: "dfuDNLOAD-IDLE",
    6: "dfuMANIFEST-SYNC",
    7: "dfuMANIFEST",
    8: "dfuMANIFEST-WAIT-RESET",
    9: "dfuUPLOAD-IDLE",
    10: "dfuERROR",
}
DFU_STATUSES = {
    0: "OK",
    1: "errTARGET",
    2: "errFILE",
    3: "errWRITE",
    4: "errERASE",
    5: "errCHECK_ERASED",
    6: "errPROG",
    7: "errVERIFY",
    8: "errADDRESS",
    9: "errNOTDONE",
    10: "errFIRMWARE",
    11: "errVENDOR",
    12: "errUSBR",
    13: "errPOR",
    14: "errUNKNOWN",
    15: "errSTALLEDPKT",
}
AUDIO = "snd-usb-audio"
USB_PATH = re.compile(r"/dev/bus/usb/[0-9]{3}/[0-9]{3}")
SWITCH = {"eu-on": 1, "eu-off": 0, "restore": None}
SETUP = struct.Struct("<BBHHH")
# Android/Linux usbdevice_fs.h. Native pointer alignment matters on 64-bit.
CTRL = struct.Struct("@BBHHHIP")
NESTED = struct.Struct("@iiP")
DRIVER = struct.Struct("@I256s")
DC = struct.Struct("@II256s")


def ioc(direction: int, number: int, size: int = 0) -> int:
    return direction << 30 | size << 16 | ord("U") << 8 | number


CONTROL = ioc(3, 0, CTRL.size)
SETCONFIG = ioc(2, 5, 4)
GETDRIVER = ioc(1, 8, DRIVER.size)
CLAIM = ioc(2, 15, 4)
RELEASE = ioc(2, 16, 4)
IOCTL = ioc(3, 18, NESTED.size)
CONNECT = ioc(0, 23)
DISCONNECT_CLAIM = ioc(2, 27, DC.size)


class _EqDsp(Protocol):
    SLOTS: dict[str, tuple[int, int, int, bool]]

    def max_gain_db(self, words: Sequence[int], fs: float = ...) -> float: ...
    def build_preset_frame(self, slot: str, preset_id: int) -> bytes: ...
    def build_load_frames(self, slot: str, words: Sequence[int]) -> list[bytes]: ...
    def build_mode_frame(self, slot: str, mode: int) -> bytes: ...


class _EqOptsRequired(TypedDict):
    eq_dsp: _EqDsp
    slot: str


class EqOpts(_EqOptsRequired, total=False):
    preset: int
    specs: list[eq_dsp_mod.FilterSpec]
    words: list[int]
    preamp: float
    rate: float


class _ControlArgs(argparse.Namespace):
    action: str = "list"
    device: str | None = None
    termux: str | None = None
    fd: int | None = None
    su: bool = False
    detach: bool = False
    config3: bool = False
    eq_slot: str = "48k"
    eq_preset: int | None = None
    eq_peq: list[str] | None = None
    eq_file: str | None = None
    eq_preamp: float | None = None
    eq_rate: float | None = None
    trace: bool = False


class Error(Exception):
    pass


def note(message: object) -> None:
    print("# " + str(message), flush=True)


def warn(message: object) -> None:
    print("# " + str(message), file=sys.stderr, flush=True)


def word(data: bytes, pos: int = 0) -> int:
    return int(struct.unpack_from("<H", data, pos)[0])


def describe(data: bytes, allowed: Sequence[tuple[int, int]] = (APPLE,)) -> str:
    if len(data) != 18 or data[:2] != b"\x12\x01":
        raise Error("Invalid USB device descriptor.")
    vid, pid = struct.unpack_from("<HH", data, 8)
    ids = (int(vid), int(pid))
    if ids not in allowed:
        expected = " or ".join(f"{v:04x}:{p:04x}" for v, p in allowed)
        raise Error(f"Only Apple {expected} is supported. Refusing {ids[0]:04x}:{ids[1]:04x}.")
    if not 1 <= data[17] <= 8:
        raise Error("Unexpected configuration count.")
    tag = " (DFU)" if ids == APPLE_DFU else ""
    return f"{ids[0]:04x}:{ids[1]:04x}{tag} bcdDevice={data[13]:02x}.{data[12]:02x} configurations={data[17]}"


def node(path: str, flags: int) -> int:
    if not USB_PATH.fullmatch(path):
        raise Error("Expected a USB node such as /dev/bus/usb/001/002.")
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        verify_fd(fd)
    except BaseException:
        os.close(fd)
        raise
    return fd


def verify_fd(fd: int) -> None:
    st = os.fstat(fd)
    if not stat.S_ISCHR(st.st_mode) or os.major(st.st_rdev) != 189:
        raise Error("Expected a Linux usbfs device FD (major 189).")


def discover(list_only: bool, target_ids: Sequence[tuple[int, int]] = (APPLE,)) -> str:
    found: list[str] = []
    denied = 0
    # Reading a usbfs file obtains cached descriptors, without detaching drivers.
    for path in sorted(glob.glob("/dev/bus/usb/[0-9]*/*")):
        if not USB_PATH.fullmatch(path):
            continue
        try:
            fd = node(path, os.O_RDONLY)
            try:
                desc = os.read(fd, 18)
            finally:
                os.close(fd)
        except PermissionError:
            denied += 1
            continue
        except (OSError, Error):
            continue
        if len(desc) == 18:
            vid, pid = struct.unpack_from("<HH", desc, 8)
            if (int(vid), int(pid)) in target_ids:
                found.append(path)
                note(f"{path}  {describe(desc, target_ids)}")
    if denied:
        note(f"{denied} USB nodes inaccessible.")
    if not found:
        if tuple(target_ids) == (APPLE_DFU,):
            raise Error("No accessible 05ac:f01a DFU device found.")
        raise Error(
            "No accessible 05ac:110a. Insert the 3.5 mm cable, reconnect USB, "
            "then try --su or termux-usb -l and --termux PATH."
        )
    if not list_only and len(found) != 1:
        raise Error("Multiple adapters. Select one with --device /dev/bus/usb/BBB/DDD.")
    return found[0]


class Config:
    number: int
    classes: dict[int, int]
    streams: set[int]
    dfu: int | None
    ac: int | None
    protocol: int | None
    category: int | None
    volume_channels: list[int]

    def __init__(self, raw: bytes) -> None:
        if len(raw) < 9 or raw[:2] != b"\x09\x02" or word(raw, 2) != len(raw) or not raw[5]:
            raise Error("Bad configuration descriptor.")
        self.number = raw[5]
        self.classes = {}
        self.streams = set()
        self.dfu = None
        self.ac = self.protocol = self.category = None
        self.volume_channels = []
        p, control = 0, False
        while p < len(raw):
            n = raw[p]
            if n < 2 or p + n > len(raw):
                raise Error("Truncated USB descriptor.")
            d = raw[p : p + n]
            p += n
            if d[1] == 4:
                if n < 9:
                    raise Error("Short interface descriptor.")
                num, alt, cls, sub, proto = d[2], d[3], d[5], d[6], d[7]
                control = alt == 0 and (cls, sub) == (1, 1)
                if alt == 0:
                    if num in self.classes:
                        raise Error("Duplicate interface.")
                    self.classes[num] = cls
                    if (cls, sub) == (1, 2):
                        self.streams.add(num)
                    if (cls, sub, proto) == (0xFE, 1, 2):
                        self.dfu = num
                if control:
                    if self.ac is not None:
                        raise Error("Multiple AudioControl interfaces.")
                    self.ac, self.protocol = num, proto
            elif control and d[1] == 0x24 and n >= 4:
                if d[2] == 1:
                    if self.protocol == 0x30:
                        self.category = d[3]
                    elif self.protocol == 0x20 and n >= 6:
                        self.category = d[5]
                # UAC2 FU2 playback controls (bSourceID 1 for TRS headphones, 8 for TRRS
                # headset via sidetone Mixer Unit 8). Only read channels advertising volume.
                elif self.protocol == 0x20 and d[2:4] == b"\x06\x02" and n >= 18 and d[4] in (1, 8):
                    self.volume_channels = [c for c in (1, 2) if d[5 + 4 * c] & 4]
        if len(self.classes) != raw[4]:
            raise Error("Inconsistent interface count.")

    def check_audio(self) -> int:
        if self.ac is None or self.protocol not in (0x20, 0x30):
            raise Error(
                f"Configuration {self.number} lacks a UAC2/3 AudioControl interface. "
                "Insert the 3.5 mm cable before connecting USB."
            )
        return self.ac


class USB:
    fd: int
    trace: bool

    def __init__(self, fd: int, trace: bool = False) -> None:
        self.fd = fd
        self.trace = trace

    def ioctl(self, code: int, payload: bytes) -> int:
        return int(fcntl.ioctl(self.fd, code, bytearray(payload), True))

    def transfer(
        self,
        bm: int,
        req: int,
        value: int,
        index: int,
        length: int,
        data: bytes | None = None,
    ) -> bytes:
        read = bool(bm & 128)
        if read != (data is None) or (data is not None and len(data) != length):
            raise Error("Bad control transfer parameters.")
        buf = ctypes.create_string_buffer(length)
        if data is not None:
            buf.raw = data
        header = SETUP.pack(bm, req, value, index, length)
        ctrl = CTRL.pack(bm, req, value, index, length, 1500, ctypes.addressof(buf))
        try:
            n = self.ioctl(CONTROL, ctrl)
        except OSError as exc:
            detail = f"SETUP {header.hex(' ')} failed ({exc})"
            if exc.errno == errno.EPIPE and req == 3:
                detail += ". MEM stalled. Check the active configuration and chip ID."
            raise Error(detail) from exc
        if n < 0 or n > length:
            raise Error(f"Invalid USB byte count {n}.")
        result = buf.raw[:n]
        if self.trace and (bm & 0x60) == 0x20:
            # One SETUP + data per line, compatible with cs46l06_decode.py.
            print(header.hex(" "), result.hex(" "), flush=True)
        # A control IN can terminate early after the complete reply. In that
        # case command() still validates the header and the full known payload.
        if n != length and not (bm == 0xA1 and req == 3 and value == BOX and n >= 8):
            raise Error(f"Short transfer {header.hex(' ')}: {n}/{length}, got {result.hex()}")
        return result

    def configurations(self, allowed: Sequence[tuple[int, int]] = (APPLE,)) -> dict[int, Config]:
        dev = self.transfer(0x80, 6, 0x0100, 0, 18)
        note(describe(dev, allowed))
        result: dict[int, Config] = {}
        for i in range(dev[17]):
            hdr = self.transfer(0x80, 6, 0x0200 + i, 0, 9)
            total = word(hdr, 2)
            if hdr[:2] != b"\x09\x02" or not 9 <= total <= 4096:
                raise Error(f"Invalid configuration header at index {i}.")
            cfg = Config(self.transfer(0x80, 6, 0x0200 + i, 0, total))
            if cfg.number in result:
                raise Error("Duplicate configuration value.")
            result[cfg.number] = cfg
        return result

    def current(self) -> int:
        return self.transfer(0x80, 8, 0, 0, 1)[0]

    def driver(self, iface: int) -> str | None:
        d = bytearray(DRIVER.pack(iface, b""))
        try:
            fcntl.ioctl(self.fd, GETDRIVER, d, True)
        except OSError as exc:
            if exc.errno == errno.ENODATA:
                return None
            raise
        raw_name = bytes(DRIVER.unpack(d)[1])
        return raw_name.split(b"\0", 1)[0].decode("ascii", "replace")

    def claim(self, iface: int, owner: str | None) -> None:
        if owner is None:
            self.ioctl(CLAIM, struct.pack("@I", iface))
        else:
            # Atomic compare-and-claim prevents disconnecting a different driver.
            self.ioctl(DISCONNECT_CLAIM, DC.pack(iface, 1, owner.encode("ascii")))

    def release(self, iface: int) -> None:
        self.ioctl(RELEASE, struct.pack("@I", iface))

    def reconnect(self, iface: int) -> None:
        self.ioctl(IOCTL, NESTED.pack(iface, CONNECT, 0))

    def select(self, number: int) -> None:
        self.ioctl(SETCONFIG, struct.pack("@I", number))


def owners(usb: USB, cfg: Config) -> dict[int, str | None]:
    return {i: usb.driver(i) for i in sorted(cfg.classes)}


def rebind(usb: USB, saved: Mapping[int, str | None]) -> None:
    # Probing AC may bind the other interfaces in the entire audio function.
    missing: list[str] = []
    for iface, driver in saved.items():
        if not driver:
            continue
        try:
            if usb.driver(iface) is None:
                usb.reconnect(iface)
        except OSError as exc:
            warn(f"Rebind interface {iface}: {exc}")
    for iface, driver in saved.items():
        if driver:
            actual = usb.driver(iface)
            if actual != driver:
                missing.append(f"{iface}: {actual or 'unbound'} (was {driver})")
    if missing:
        raise Error("Incomplete driver rebind: " + ", ".join(missing) + ". Replug the adapter.")
    if any(saved.values()):
        note("USB interface owners restored. Checking playback separately.")


def change_configuration(usb: USB, src: Config, dest: Config) -> None:
    """Linux rejects SETCONFIGURATION while any interface is claimed."""
    if usb.current() != src.number:
        raise Error("The active configuration changed unexpectedly.")
    before = owners(usb, src)
    for iface, owner in before.items():
        expected = {1: AUDIO, 3: "usbhid"}.get(src.classes[iface])
        if owner and owner != expected:
            raise Error(f"Refusing configuration change with {owner} on interface {iface}.")
    for iface, old in before.items():
        owner = usb.driver(iface)
        if not owner:
            continue
        if owner != old:
            raise Error(f"Interface {iface} changed owner.")
        usb.claim(iface, owner)
        usb.release(iface)
    note(f"Selecting USB configuration {dest.number}.")
    usb.select(dest.number)
    if usb.current() != dest.number:
        raise Error("USB configuration did not change as expected.")


def check_pcm(fd: int, cfg: Config) -> None:
    # Match the usbfs fd, even if ALSA assigned a different card number.
    dev = os.fstat(fd).st_rdev
    root = os.path.realpath(f"/sys/dev/char/{os.major(dev)}:{os.minor(dev)}")
    name = os.path.basename(root)
    sound = os.path.join(root, f"{name}:{cfg.number}.{cfg.ac}", "sound")
    for attempt in range(16):
        pcms = glob.glob(os.path.join(sound, "card[0-9]*", "pcmC*D*p"))
        if pcms:
            note("Playback PCM registered: " + ", ".join(map(os.path.basename, pcms)))
            return
        if attempt != 15:
            time.sleep(0.1)
    if glob.glob(os.path.join(sound, "card[0-9]*")):
        raise Error(
            "ALSA card present but no playback PCM found. Check /proc/asound/pcm and dmesg."
        )
    warn("Cannot verify playback via sysfs. Check /proc/asound/pcm and aplay -l.")


@contextlib.contextmanager
def session(
    usb: USB, original: Config, target: Config, detach: bool
) -> Generator[None, None, None]:
    orig_ac = original.check_audio()
    target_ac = target.check_audio()
    switch = original.number != target.number
    saved = owners(usb, original)
    if not detach and (saved[orig_ac] or switch):
        raise Error(
            "Interface is in use or configuration change requested. Stop audio "
            "and add --detach to allow temporary driver detachment."
        )
    if switch:
        if (
            target.number != 3
            or target.protocol != 0x30
            or target.category not in (4, 15)
            or (set(original.classes.values()) | set(target.classes.values())) - {1, 3}
        ):
            raise Error("Expected an Apple USB Audio 3 headset/adapter in configuration 3.")
        note("Configuration 3 experiment. Returning to the original config can reset EU mode.")
    if usb.current() != original.number:
        raise Error("Device configuration changed. Retry with playback stopped.")
    if saved[orig_ac] not in (None, AUDIO):
        raise Error(f"Refusing to detach {saved[orig_ac]} on the AudioControl interface.")
    claimed = False
    try:
        if switch:
            change_configuration(usb, original, target)
        owner = usb.driver(target_ac)
        if owner not in (None, AUDIO) or (owner and not detach):
            raise Error(f"Refusing to take AudioControl from {owner}.")
        if owner:
            note(f"Temporarily detaching {owner} at interface {target_ac}.")
        usb.claim(target_ac, owner)
        claimed = True
        # A stale AudioStreaming claim makes snd-usb-audio skip PCM creation.
        # Release those claims while AC is still held by usbfs.
        if not switch and owner == AUDIO:
            for iface in sorted(target.streams):
                stream_owner = usb.driver(iface)
                if stream_owner is None:
                    continue
                if stream_owner != AUDIO or saved[iface] != AUDIO:
                    raise Error(f"Unexpected owner on streaming interface {iface}.")
                note(f"Releasing stale AudioStreaming binding on interface {iface}.")
                usb.claim(iface, AUDIO)
                usb.release(iface)
        if usb.current() != target.number:
            raise Error("Device configuration changed during claim.")
        yield
    finally:
        problems: list[str] = []
        if claimed:
            try:
                usb.release(target_ac)
            except OSError as exc:
                problems.append(f"release: {exc}")
        try:
            if switch:
                current = usb.current()
                if current == target.number:
                    change_configuration(usb, target, original)
                elif current == 0:
                    usb.select(original.number)
                if usb.current() != original.number:
                    raise Error("Original configuration could not be restored.")
            if switch or saved[orig_ac] == AUDIO:
                rebind(usb, saved)
                if saved[orig_ac] == AUDIO:
                    check_pcm(usb.fd, original)
        except (Error, OSError) as exc:
            problems.append(f"restore: {exc}")
        if problems:
            text = "USB cleanup incomplete. Replug the adapter. " + " / ".join(problems)
            if sys.exc_info()[0]:
                warn(text)
            else:
                raise Error(text)


def _prepare_eq(opts: _ControlArgs) -> EqOpts | None:
    """Validate EQ arguments and return a dict ready for CS46.execute()."""
    if opts.action not in EQ_ACTIONS:
        return None
    try:
        import cs46l06_eq as eq_dsp
    except ModuleNotFoundError as exc:
        raise Error("EQ commands require cs46l06_eq.py alongside cs46l06-control.py.") from exc
    slot = opts.eq_slot
    rate = eq_dsp.DEFAULT_DSP_RATE if opts.eq_rate is None else opts.eq_rate
    preamp = opts.eq_preamp or 0.0
    try:
        if opts.action == "eq-preset":
            assert opts.eq_preset is not None
            eq_dsp.build_preset_frame(slot, opts.eq_preset)
            return {"eq_dsp": eq_dsp, "slot": slot, "preset": opts.eq_preset}
        if opts.action == "eq-peq":
            assert opts.eq_peq is not None
            specs = [eq_dsp.parse_filter_spec(s) for s in opts.eq_peq]
            _, _, stages, _ = eq_dsp.SLOTS[slot]
            words = eq_dsp.encode_bank(specs, stages=stages, preamp_db=preamp, fs=rate)
            return {
                "eq_dsp": eq_dsp,
                "slot": slot,
                "specs": specs,
                "words": words,
                "preamp": preamp,
                "rate": rate,
            }
        if opts.action == "eq-file":
            assert opts.eq_file is not None
            with open(opts.eq_file, encoding="utf-8") as f:
                file_preamp, specs = eq_dsp.parse_apo_text(f.read())
            preamp += file_preamp
            _, _, stages, _ = eq_dsp.SLOTS[slot]
            words = eq_dsp.encode_bank(specs, stages=stages, preamp_db=preamp, fs=rate)
            return {
                "eq_dsp": eq_dsp,
                "slot": slot,
                "specs": specs,
                "words": words,
                "preamp": preamp,
                "rate": rate,
            }
        return {"eq_dsp": eq_dsp, "slot": slot}
    except ValueError as exc:
        raise Error(str(exc)) from exc


class CS46:
    usb: USB
    cfg: Config
    _ac: int

    def __init__(self, usb: USB, cfg: Config) -> None:
        self.usb, self.cfg = usb, cfg
        assert cfg.ac is not None
        self._ac = cfg.ac

    def read(self, offset: int) -> bytes:
        size = 64 if offset == BOX else 8
        return self.usb.transfer(0xA1, 3, offset, self._ac, size)

    def write(self, offset: int, payload: bytes) -> None:
        self.usb.transfer(0x21, 3, offset, self._ac, len(payload), payload)

    def identify(self) -> bytes:
        value = self.read(ID)
        if value != CHIP:
            raise Error(f"Unexpected chip response {value!r}. No mailbox write allowed.")
        return value

    def send_frame(self, frame: bytes, expected_size: int | None = None) -> bytes:
        if len(frame) != 64:
            raise Error(f"Expected 64-byte HVCI frame, got {len(frame)}.")
        op = frame[1]
        self.identify()  # Apple's Mac driver repeats the ID test before each command.
        self.write(BOX, frame)
        reply = self.read(BOX)
        if len(reply) < 8:
            raise Error(f"Unexpected response for {op:#04x}: {reply.hex(' ')}")
        _, opcode, arg, status, size = struct.unpack_from("<BBHhH", reply)
        hint = " ('CL', HVCI_APP_DETACH_TO_DFU)" if (opcode, arg) == (0x02, 0x434C) else ""
        summary = (
            f"Command 0x{opcode:02X} with argument 0x{arg:04X}{hint} "
            f"returned status {status} (0x{status & 0xFFFF:04X})."
        )
        if opcode != op:
            raise Error(f"Unexpected response for {op:#04x}: {reply.hex(' ')}. {summary}")
        if status != 1:
            raise Error(summary)
        if self.usb.trace:
            warn(summary)
        n = (
            {0x09: 4, 0x0C: 4, 0x0D: 20, 0x1B: 1, 0x33: 3}.get(op)
            if expected_size is None
            else expected_size
        )
        if n is not None and (size != n or len(reply) < 8 + n):
            raise Error(f"Invalid response length for {op:#04x}: {reply.hex(' ')}")
        return reply[8:]

    def command(self, op: int, argument: int = 0) -> bytes:
        frame = struct.pack("<BBH", 1, op, argument).ljust(64, b"\0")
        return self.send_frame(frame)

    def levels(self) -> None:
        if not self.cfg.volume_channels:
            note("No recognized UAC2 FU2 playback volume in this configuration.")
        for ch in self.cfg.volume_channels:
            selector, unit = 0x200 | ch, 0x200 | self._ac
            try:
                raw = self.usb.transfer(0xA1, 1, selector, unit, 2)
                level = int(struct.unpack("<h", raw)[0])
                value = "-inf" if level == -32768 else f"{level / 256:.3f}"
                note(f"FU2 ch{ch} playback gain {value} dB.")
            except (OSError, Error) as exc:
                warn(f"Optional volume read failed: {exc}")
            try:
                # UAC2 GET_RANGE, first subrange. No SET_CUR is sent.
                data = self.usb.transfer(0xA1, 2, selector, unit, 8)
                count, low, high, step = struct.unpack("<HhhH", data)
                if count:
                    note(
                        f"FU2 ch{ch} range 1/{count}: {low / 256:g} to {high / 256:g} dB, "
                        f"step {step / 256:g} dB."
                    )
            except (OSError, Error) as exc:
                warn(f"Optional volume range read failed: {exc}")

    def _execute_eq(self, action: str, eq_opts: EqOpts) -> None:
        eq_dsp = eq_opts["eq_dsp"]
        slot = eq_opts["slot"]
        _, pair_idx, stages, _ = eq_dsp.SLOTS[slot]

        if action == "disable-eq":
            result = self.command(0x33)
            if result[0] not in (0, 1):
                raise Error("Ambiguous default flags. Not issuing 0x0C.")
            ack = self.send_frame(DISABLE_EQ, expected_size=4)
            note(f"Flat EQ request acknowledged ({ack[:4].hex(' ')}).")
            return

        if action == "eq-flat":
            self.send_frame(eq_dsp.build_mode_frame(slot, 1), expected_size=4)
            eq = self.command(0x0D)
            if eq[pair_idx * 5] != 1:
                raise Error(f"EQ readback mismatch on {slot}: mode={eq[pair_idx * 5]}, expected 1.")
            note(f"Slot {slot}: set to flat EQ (mode 1).")
            return

        if action == "eq-preset":
            assert "preset" in eq_opts
            preset = eq_opts["preset"]
            self.send_frame(eq_dsp.build_preset_frame(slot, preset), expected_size=0)
            self.send_frame(eq_dsp.build_mode_frame(slot, 2), expected_size=4)
            eq = self.command(0x0D)
            off = pair_idx * 5
            active_mode = eq[off]
            active_preset = int.from_bytes(eq[off + 1 : off + 5], "little")
            if active_mode != 2 or active_preset != preset:
                raise Error(
                    f"EQ readback mismatch on {slot}: mode={active_mode}, preset={active_preset}."
                )
            note(f"Slot {slot}: activated built-in EQ preset {preset} (mode 2).")
            return

        assert (
            "specs" in eq_opts and "words" in eq_opts and "preamp" in eq_opts and "rate" in eq_opts
        )
        specs = eq_opts["specs"]
        words = eq_opts["words"]
        preamp = eq_opts["preamp"]
        rate = eq_opts["rate"]
        peak = eq_dsp.max_gain_db(words, fs=rate)
        if peak > 0.5:
            warn(
                f"Warning: peak EQ gain is {peak:+.2f} dB; consider --eq-preamp {-peak:.1f} "
                "to avoid digital clipping."
            )
        for frame in eq_dsp.build_load_frames(slot, words):
            self.send_frame(frame, expected_size=0)
        self.send_frame(eq_dsp.build_mode_frame(slot, 4), expected_size=4)
        eq = self.command(0x0D)
        active_mode = eq[pair_idx * 5]
        if active_mode != 4:
            raise Error(f"EQ readback mismatch on {slot}: mode={active_mode}, expected 4.")
        summary = ", ".join(spec.describe() for spec in specs) or "flat"
        preamp_note = f", preamp {preamp:+g} dB" if preamp else ""
        note(
            f"Slot {slot}: loaded {len(specs)}/{stages} biquads @ {rate:g} Hz"
            f"{preamp_note} (mode 4): {summary}."
        )

    def execute(self, action: str, eq_opts: EqOpts | None = None) -> None:
        if action in ("probe", "diag"):
            self.levels()
        note(f"CS46L06 ID {self.identify()!r}.")
        state = self.read(STATE)
        note(f"Mailbox state {state!r}.")
        if state not in (LOCKED, READY):
            raise Error("Unknown mailbox state. No mailbox write allowed.")
        if action == "probe":
            note("Probe complete. No MEM writes. Use diag for the factory EU setting.")
            return

        self.write(STATE, READY)
        if self.read(STATE) != READY:
            raise Error("Mailbox did not enter the expected state.")
        if action in EQ_ACTIONS:
            assert eq_opts is not None
            self._execute_eq(action, eq_opts)
            return
        if action == "diag":
            try:
                jack = self.command(0x1B)[0]
                label = {0: "unplugged", 1: "plugged"}.get(jack, "unknown")
                note(f"Jack presence (0x1B): {label} (0x{jack:02x}).")
            except Error as exc:
                warn(f"Optional jack query failed: {exc}")
            try:
                eq = self.command(0x0D)
                modes = {0: "default", 1: "flat", 2: "preset", 4: "custom"}
                parts: list[str] = []
                for name, off in (
                    ("EQ48Flat", 0),
                    ("EQ192Flat", 5),
                    ("EQMicFlat", 10),
                    ("Slot4", 15),
                ):
                    m = eq[off]
                    pid = int.from_bytes(eq[off + 1 : off + 5], "little")
                    tag = f"preset {pid}" if m == 2 else modes.get(m, "unknown")
                    parts.append(f"{name}={m} ({tag})")
                note("EQ status (0x0D): " + ", ".join(parts) + ".")
            except Error as exc:
                warn(f"Optional EQ query failed: {exc}")
            try:
                result = self.command(0x09)
                headset = int.from_bytes(result[:4], "little")
                info = [headset >> s & 7 for s in (0, 3, 6, 9)] + [headset >> 12 & 1]
                note(
                    f"iPHS ID 0x{headset:08x}, tones {info}."
                    if headset & 65535
                    else f"iPHS ID 0x{headset:08x}, no headset ID in the low word."
                )
            except Error as exc:
                warn(f"Optional headset query failed: {exc}")

        result = self.command(0x33)
        default = result[0] & 1
        note(f"Factory EU mode {'ON' if default else 'OFF'} (0x33 data {result[:3].hex(' ')}).")
        note("Current EU mode is unknown. The factory query cannot verify a change.")
        if action not in SWITCH:
            return
        if result[0] not in (0, 1):
            raise Error("Ambiguous default flags. Not issuing 0x17.")
        requested = default if action == "restore" else SWITCH[action]
        assert requested is not None
        label = "ON" if requested else "OFF"
        note(f"Requesting EU mode {label}.")
        try:
            self.command(0x17, requested)
        except (OSError, Error):
            warn("EU mode unconfirmed. No retry. Keep headphones disconnected.")
            raise
        note(f"0x17 acknowledged for EU mode {label}. Verify analogue output separately.")


def operate_dfu(usb: USB, action: str) -> None:
    configs = usb.configurations(allowed=(APPLE_DFU,))
    active = usb.current()
    if active not in configs:
        raise Error("No recognized active DFU configuration.")
    cfg = configs[active]
    if cfg.dfu is None or len(cfg.classes) != 1:
        raise Error(f"Configuration {cfg.number} is not a single-interface USB DFU device.")
    owner = usb.driver(cfg.dfu)
    if owner is not None:
        raise Error(f"Refusing to access DFU interface {cfg.dfu} owned by {owner}.")
    usb.claim(cfg.dfu, None)
    try:
        state = usb.transfer(0xA1, 5, 0, cfg.dfu, 1)[0]
        state_name = DFU_STATES.get(state, f"unknown({state})")
        if action == "dfu-status":
            raw = usb.transfer(0xA1, 3, 0, cfg.dfu, 6)
            status_code = raw[0]
            poll_ms = raw[1] | (raw[2] << 8) | (raw[3] << 16)
            st_state = raw[4]
            status_name = DFU_STATUSES.get(status_code, f"unknown({status_code})")
            st_name = DFU_STATES.get(st_state, f"unknown({st_state})")
            note(f"DFU_GETSTATE: {state_name} ({state}).")
            note(
                f"DFU_GETSTATUS: status={status_name} ({status_code}), "
                f"state={st_name} ({st_state}), poll={poll_ms} ms."
            )
            return
        # UARPUpdaterServiceDFU's -[USBDFUUpdater dfuSetState:0] requires dfuIDLE (2)
        # before issuing DFU_DETACH_TO_APP (bmRequestType=0x21, bRequest=0x07).
        if state != 2:
            raise Error(
                f"DFU state is {state_name} ({state}), expected dfuIDLE (2). "
                "Refusing DFU_DETACH_TO_APP."
            )
        note("Sending DFU_DETACH_TO_APP (0x21 / bRequest 0x07).")
        usb.transfer(0x21, 7, 0, cfg.dfu, 0, b"")
        note("DFU_DETACH_TO_APP acknowledged. Adapter should re-enumerate as 05ac:110a.")
    finally:
        try:
            usb.release(cfg.dfu)
        except OSError:
            pass


def operate(fd: int, opts: _ControlArgs, eq_opts: EqOpts | None = None) -> None:
    usb = USB(fd, opts.trace)
    if opts.action in DFU_ACTIONS:
        operate_dfu(usb, opts.action)
        return
    allowed: Sequence[tuple[int, int]] = (APPLE, APPLE_DFU) if opts.action == "list" else (APPLE,)
    configs = usb.configurations(allowed=allowed)
    active = usb.current()
    for num, cfg in configs.items():
        proto = "none" if cfg.protocol is None else f"0x{cfg.protocol:02x}"
        dfu = f" DFU={cfg.dfu}" if cfg.dfu is not None else ""
        note(
            f"{'*' if num == active else ' '} cfg={num} AC={cfg.ac} "
            f"protocol={proto} category={cfg.category}{dfu}"
        )
    if opts.action == "list":
        if active in configs:
            note(f"Current driver bindings: {owners(usb, configs[active])}")
        return
    if active not in configs:
        raise Error("No recognized active configuration. Reconnect with the cable inserted.")
    original = configs[active]
    orig_ac = original.check_audio()
    note(f"Current driver bindings: {owners(usb, original)}")
    if opts.config3 and 3 not in configs:
        raise Error("This device has no configuration 3.")
    target = configs[3] if opts.config3 else original
    if opts.action == "repair":
        if not opts.detach or opts.config3:
            raise Error("Use --detach repair without --config3.")
        if usb.driver(orig_ac) != AUDIO or not original.streams:
            raise Error("Repair requires bound AudioControl and AudioStreaming descriptors.")
        with session(usb, original, original, True):
            note("Reprobing audio only. No mailbox commands.")
        return
    with session(usb, original, target, opts.detach):
        CS46(usb, target).execute(opts.action, eq_opts=eq_opts)


def launch(opts: _ControlArgs) -> None:
    """Re-exec under root or termux-usb. Never elevate implicitly."""
    argv = [os.path.abspath(sys.executable), os.path.abspath(__file__), opts.action]
    for name in ("config3", "detach", "trace"):
        if getattr(opts, name):
            argv.append("--" + name)
    if opts.action in EQ_ACTIONS:
        if opts.eq_slot != "48k":
            argv += ["--eq-slot", opts.eq_slot]
        if opts.eq_preset is not None:
            argv += ["--eq-preset", str(opts.eq_preset)]
        if opts.eq_preamp is not None:
            argv += ["--eq-preamp", str(opts.eq_preamp)]
        if opts.eq_rate is not None:
            argv += ["--eq-rate", str(opts.eq_rate)]
        if opts.eq_peq is not None:
            argv += ["--eq-peq", *opts.eq_peq]
        if opts.eq_file is not None:
            argv += ["--eq-file", os.path.abspath(opts.eq_file)]
    if opts.termux:
        # termux-callback expands $TERMUX_CALLBACK by shell word splitting.
        # Supply only validated single words, with the numeric fd appended by the API.
        if not all(re.fullmatch(r"[a-zA-Z0-9._/+:,-]+", arg) for arg in argv):
            raise Error(
                "For --termux use simple paths and filter specs with no spaces, "
                "such as ~/cs46l06-control.py."
            )
        os.environ.pop("TERMUX_EXPORT_FD", None)
        os.environ.pop("TERMUX_USB_FD", None)
        os.execvp("termux-usb", ["termux-usb", "-r", "-e", " ".join(argv + ["--fd"]), opts.termux])
    if opts.su and os.geteuid() != 0:
        if opts.device:
            argv += ["--device", opts.device]
        prefix = os.path.dirname(os.path.dirname(argv[0]))
        command = shlex.join(argv)
        if prefix.startswith("/data/"):
            command = "LD_LIBRARY_PATH=" + shlex.quote(prefix + "/lib") + " " + command
        os.execvp("su", ["su", "-c", command])


def tone() -> None:
    """Create (but never play) a 30-second stereo, half-scale reference signal."""
    import math
    import wave

    filename = "cs46l06-1k.wav"
    block = b"".join(
        struct.pack("<hh", *([round(16384 * math.sin(math.tau * i / 48))] * 2)) for i in range(48)
    )
    with open(filename, "xb") as f, wave.open(f, "wb") as w:
        w.setparams((2, 2, 48000, 0, "NONE", "not compressed"))
        for _ in range(30):
            w.writeframesraw(block * 1000)
    note(f"Created {filename} (1 kHz, -6.02 dBFS stereo, 30 s). No playback started.")


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__,
        allow_abbrev=False,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "action",
        choices=[
            "repair",
            "list",
            "probe",
            "diag",
            *SWITCH,
            "eq-flat",
            "disable-eq",
            "eq-preset",
            "eq-peq",
            "eq-file",
            "dfu-status",
            "dfu-exit",
            "tone",
        ],
        nargs="?",
        default="list",
        help="repair audio bindings (--detach), list devices, probe ID (no MEM writes), "
        "diag (query mailbox), request EU mode, restore the factory flag, "
        "program onboard DSP EQ (eq-flat/disable-eq/eq-preset/eq-peq/eq-file), "
        "inspect or exit 05ac:f01a DFU mode (dfu-status/dfu-exit), "
        "or generate a test WAV in the current directory",
    )
    select = parser.add_mutually_exclusive_group()
    select.add_argument("--device", metavar="PATH", help="choose /dev/bus/usb/BBB/DDD")
    select.add_argument("--termux", metavar="PATH", help="ask termux-usb for a device FD")
    select.add_argument("--fd", type=int, help="already-open usbfs file descriptor")
    parser.add_argument("--su", action="store_true", help="explicitly run via su -c")
    parser.add_argument(
        "--detach", action="store_true", help="allow temporary audio driver detachment"
    )
    parser.add_argument(
        "--config3",
        action="store_true",
        help="try config 3, then restore (requires --detach, may also detach USB HID)",
    )
    parser.add_argument(
        "--eq-slot",
        choices=EQ_SLOTS,
        default="48k",
        help="target EQ slot for eq-flat/eq-preset/eq-peq/eq-file (default 48k)",
    )
    parser.add_argument(
        "--eq-preset",
        type=int,
        choices=range(5),
        metavar="0..4",
        help="built-in ROM EQ preset ID (0-4) for eq-preset",
    )
    parser.add_argument(
        "--eq-peq",
        nargs="+",
        metavar="SPEC",
        help="custom biquad filter specs for eq-peq (e.g. pk:1000:-6:2 ls:105:+3.5:0.71)",
    )
    parser.add_argument(
        "--eq-file",
        metavar="FILE",
        help="EqualizerAPO / AutoEq text preset file for eq-file",
    )
    parser.add_argument(
        "--eq-preamp",
        type=float,
        default=None,
        metavar="DB",
        help="preamp gain in dB for eq-peq/eq-file (adds to Preamp: in eq-file)",
    )
    parser.add_argument(
        "--eq-rate",
        type=float,
        default=None,
        metavar="HZ",
        help="internal DSP sample rate in Hz for eq-peq/eq-file (default 48800)",
    )
    parser.add_argument(
        "-v",
        "--trace",
        action="store_true",
        help="print class transfers in wire order and decoded mailbox status on stderr",
    )
    opts = parser.parse_args(namespace=_ControlArgs())
    if opts.action == "tone":
        if (
            opts.su
            or opts.termux
            or opts.device
            or opts.fd is not None
            or opts.config3
            or opts.detach
            or opts.eq_slot != "48k"
            or opts.eq_preset is not None
            or opts.eq_peq is not None
            or opts.eq_file is not None
            or opts.eq_preamp is not None
            or opts.eq_rate is not None
        ):
            parser.error("Use tone alone, without device, EQ, or root options.")
        tone()
        return
    if opts.eq_slot != "48k" and opts.action not in ("eq-flat", "eq-preset", "eq-peq", "eq-file"):
        parser.error("--eq-slot requires eq-flat, eq-preset, eq-peq, or eq-file")
    if opts.action == "eq-preset" and opts.eq_preset is None:
        parser.error("eq-preset requires --eq-preset 0..4")
    if opts.eq_preset is not None and opts.action != "eq-preset":
        parser.error("--eq-preset requires the eq-preset action")
    if opts.action == "eq-peq" and not opts.eq_peq:
        parser.error("eq-peq requires --eq-peq SPEC ...")
    if opts.eq_peq is not None and opts.action != "eq-peq":
        parser.error("--eq-peq requires the eq-peq action")
    if opts.action == "eq-file" and not opts.eq_file:
        parser.error("eq-file requires --eq-file FILE")
    if opts.eq_file is not None and opts.action != "eq-file":
        parser.error("--eq-file requires the eq-file action")
    if (opts.eq_preamp is not None or opts.eq_rate is not None) and opts.action not in (
        "eq-peq",
        "eq-file",
    ):
        parser.error("--eq-preamp and --eq-rate require eq-peq or eq-file")
    eq_opts = _prepare_eq(opts)
    if opts.config3 and (not opts.detach or opts.action in ("list", *DFU_ACTIONS)):
        parser.error("--config3 requires --detach and an audio device action")
    if opts.su and (opts.termux or opts.fd is not None):
        parser.error("Use --su or an Android-granted file descriptor, not both.")
    if opts.fd is not None and opts.fd < 0:
        parser.error("Invalid file descriptor.")
    if any(p is not None and not USB_PATH.fullmatch(p) for p in (opts.device, opts.termux)):
        parser.error("Device paths must have the form /dev/bus/usb/BBB/DDD")
    if sys.byteorder != "little" or os.uname().machine.lower() not in {
        "arm64",
        "arm64e",
        "aarch64",
        "armv7l",
        "armv8l",
        "x86_64",
        "i686",
        "i386",
    }:
        raise Error("This usbfs ABI implementation supports little-endian ARM and x86 Linux.")
    launch(opts)
    if opts.fd is not None:
        verify_fd(opts.fd)
        fd = os.dup(opts.fd)
    else:
        target_ids: Sequence[tuple[int, int]]
        if opts.action == "list":
            target_ids = (APPLE, APPLE_DFU)
        elif opts.action in DFU_ACTIONS:
            target_ids = (APPLE_DFU,)
        else:
            target_ids = (APPLE,)
        path = opts.device or discover(opts.action == "list", target_ids=target_ids)
        if opts.action == "list" and not opts.device:
            return
        fd = node(path, os.O_RDWR)
    try:
        # Delay ordinary termination signals until after interface release and rebind.
        mask = {signal.SIGINT, signal.SIGTERM, signal.SIGHUP}
        old = signal.pthread_sigmask(signal.SIG_BLOCK, mask)
        try:
            operate(fd, opts, eq_opts=eq_opts)
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, old)
    finally:
        os.close(fd)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        raise SystemExit(130)
    except (OSError, Error) as exc:
        warn(f"Error: {exc}")
        cause = exc.__cause__ or exc
        if isinstance(cause, PermissionError):
            warn("USB access denied. Try --su in Termux. Android may still restrict this ioctl.")
        if getattr(cause, "errno", None) == errno.EBUSY:
            warn("USB interface busy. Stop playback and other USB apps before retrying.")
        raise SystemExit(1)
