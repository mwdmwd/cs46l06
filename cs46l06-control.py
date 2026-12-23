#!/usr/bin/env python3
"""CS46L06 EU mode switcher for the Apple USB-C headphone adapter (05ac:110a).

GNU/Linux recovery (stop playback first, leave the USB device connected):
    sudo python cs46l06-v2.py --detach repair

Termux (install python, store this file in your private home directory):
    python cs46l06-v2.py --su list
    python cs46l06-v2.py --su --detach --trace diag
    python cs46l06-v2.py --su --detach eu-off
    python cs46l06-v2.py --su --detach eu-on
    python cs46l06-v2.py --su --detach restore

An Android USB permission grant can also supply the device FD:
    termux-usb -l
    python cs46l06-v2.py --termux /dev/bus/usb/001/002 --detach diag

Static reconstruction from AppleUSBAudio 640.12.
"""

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

APPLE = (0x05AC, 0x110A)
ID, STATE, BOX = 0x4944, 0x554C, 0x4843
CHIP, LOCKED, READY = b"EJVTDMDG", b"HMEMLOCK", b"HMEMUNLK"
AUDIO = "snd-usb-audio"
USB_PATH = re.compile(r"/dev/bus/usb/[0-9]{3}/[0-9]{3}")
SWITCH = {"eu-on": 1, "eu-off": 0, "restore": None}
SETUP = struct.Struct("<BBHHH")
# Android/Linux usbdevice_fs.h. Native pointer alignment matters on 64-bit.
CTRL = struct.Struct("@BBHHHIP")
NESTED = struct.Struct("@iiP")
DRIVER = struct.Struct("@I256s")
DC = struct.Struct("@II256s")


def ioc(direction, number, size=0):
    return direction << 30 | size << 16 | ord("U") << 8 | number


CONTROL = ioc(3, 0, CTRL.size)
SETCONFIG = ioc(2, 5, 4)
GETDRIVER = ioc(1, 8, DRIVER.size)
CLAIM = ioc(2, 15, 4)
RELEASE = ioc(2, 16, 4)
IOCTL = ioc(3, 18, NESTED.size)
CONNECT = ioc(0, 23)
DISCONNECT_CLAIM = ioc(2, 27, DC.size)


class Error(Exception):
    pass


def note(message):
    print("# " + str(message), flush=True)


def warn(message):
    print("# " + str(message), file=sys.stderr, flush=True)


def word(data, pos=0):
    return struct.unpack_from("<H", data, pos)[0]


def describe(data):
    if len(data) != 18 or data[:2] != b"\x12\x01":
        raise Error("Invalid USB device descriptor.")
    if struct.unpack_from("<HH", data, 8) != APPLE:
        raise Error("Only Apple 05ac:110a is supported. Refusing this device.")
    if not 1 <= data[17] <= 8:
        raise Error("Unexpected configuration count.")
    return f"05ac:110a bcdDevice={data[13]:02x}.{data[12]:02x} configurations={data[17]}"


def node(path, flags):
    if not USB_PATH.fullmatch(path):
        raise Error("Expected a USB node such as /dev/bus/usb/001/002.")
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        verify_fd(fd)
    except BaseException:
        os.close(fd)
        raise
    return fd


def verify_fd(fd):
    st = os.fstat(fd)
    if not stat.S_ISCHR(st.st_mode) or os.major(st.st_rdev) != 189:
        raise Error("Expected a Linux usbfs device FD (major 189).")


def discover(list_only):
    found, denied = [], 0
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
        if len(desc) == 18 and struct.unpack_from("<HH", desc, 8) == APPLE:
            found.append(path)
            note(f"{path}  {describe(desc)}")
    if denied:
        note(f"{denied} USB nodes inaccessible.")
    if not found:
        raise Error(
            "No accessible 05ac:110a. Insert the 3.5 mm cable, reconnect USB, "
            "then try --su or termux-usb -l and --termux PATH."
        )
    if not list_only and len(found) != 1:
        raise Error("Multiple adapters. Select one with --device /dev/bus/usb/BBB/DDD.")
    return found[0]


class Config:
    def __init__(self, raw):
        if len(raw) < 9 or raw[:2] != b"\x09\x02" or word(raw, 2) != len(raw) or not raw[5]:
            raise Error("Bad configuration descriptor.")
        self.number = raw[5]
        self.classes = {}
        self.streams = set()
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
                # UAC2 FU2 playback controls. Only read channels advertising volume.
                elif self.protocol == 0x20 and d[2:4] == b"\x06\x02" and n >= 18 and d[4] == 1:
                    self.volume_channels = [c for c in (1, 2) if d[5 + 4 * c] & 4]
        if len(self.classes) != raw[4]:
            raise Error("Inconsistent interface count.")

    def check_audio(self):
        if self.ac is None or self.protocol not in (0x20, 0x30):
            raise Error(
                f"Configuration {self.number} lacks a UAC2/3 AudioControl interface. "
                "Insert the 3.5 mm cable before connecting USB."
            )


class USB:
    def __init__(self, fd, trace=False):
        self.fd = fd
        self.trace = trace

    def ioctl(self, code, payload):
        return fcntl.ioctl(self.fd, code, bytearray(payload), True)

    def transfer(self, bm, req, value, index, length, data=None):
        read = bool(bm & 128)
        if read != (data is None) or (data is not None and len(data) != length):
            raise Error("Bad control transfer parameters.")
        buf = ctypes.create_string_buffer(length)
        if not read:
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

    def configurations(self):
        dev = self.transfer(0x80, 6, 0x0100, 0, 18)
        note(describe(dev))
        result = {}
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

    def current(self):
        return self.transfer(0x80, 8, 0, 0, 1)[0]

    def driver(self, iface):
        d = bytearray(DRIVER.pack(iface, b""))
        try:
            fcntl.ioctl(self.fd, GETDRIVER, d, True)
        except OSError as exc:
            if exc.errno == errno.ENODATA:
                return None
            raise
        return DRIVER.unpack(d)[1].split(b"\0", 1)[0].decode("ascii", "replace")

    def claim(self, iface, owner):
        if owner is None:
            self.ioctl(CLAIM, struct.pack("@I", iface))
        else:
            # Atomic compare-and-claim prevents disconnecting a different driver.
            self.ioctl(DISCONNECT_CLAIM, DC.pack(iface, 1, owner.encode("ascii")))

    def release(self, iface):
        self.ioctl(RELEASE, struct.pack("@I", iface))

    def reconnect(self, iface):
        self.ioctl(IOCTL, NESTED.pack(iface, CONNECT, 0))

    def select(self, number):
        self.ioctl(SETCONFIG, struct.pack("@I", number))


def owners(usb, cfg):
    return {i: usb.driver(i) for i in sorted(cfg.classes)}


def rebind(usb, saved):
    # Probing AC may bind the other interfaces in the entire audio function.
    missing = []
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


def change_configuration(usb, src, dest):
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


def check_pcm(fd, cfg):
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
def session(usb, original, target, detach):
    original.check_audio()
    target.check_audio()
    switch = original.number != target.number
    saved = owners(usb, original)
    if not detach and (saved[original.ac] or switch):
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
    if saved[original.ac] not in (None, AUDIO):
        raise Error(f"Refusing to detach {saved[original.ac]} on the AudioControl interface.")
    claimed = False
    try:
        if switch:
            change_configuration(usb, original, target)
        owner = usb.driver(target.ac)
        if owner not in (None, AUDIO) or (owner and not detach):
            raise Error(f"Refusing to take AudioControl from {owner}.")
        if owner:
            note(f"Temporarily detaching {owner} at interface {target.ac}.")
        usb.claim(target.ac, owner)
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
        problems = []
        if claimed:
            try:
                usb.release(target.ac)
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
            if switch or saved[original.ac] == AUDIO:
                rebind(usb, saved)
                if saved[original.ac] == AUDIO:
                    check_pcm(usb.fd, original)
        except (Error, OSError) as exc:
            problems.append(f"restore: {exc}")
        if problems:
            text = "USB cleanup incomplete. Replug the adapter. " + " / ".join(problems)
            if sys.exc_info()[0]:
                warn(text)
            else:
                raise Error(text)


class CS46:
    def __init__(self, usb, cfg):
        self.usb, self.cfg = usb, cfg

    def read(self, offset):
        size = 64 if offset == BOX else 8
        return self.usb.transfer(0xA1, 3, offset, self.cfg.ac, size)

    def write(self, offset, payload):
        self.usb.transfer(0x21, 3, offset, self.cfg.ac, len(payload), payload)

    def identify(self):
        value = self.read(ID)
        if value != CHIP:
            raise Error(f"Unexpected chip response {value!r}. No mailbox write allowed.")
        return value

    def command(self, op, argument=0):
        self.identify()  # Apple's Mac driver repeats the ID test before each command.
        frame = struct.pack("<BBH", 1, op, argument).ljust(64, b"\0")
        self.write(BOX, frame)
        reply = self.read(BOX)
        if len(reply) < 8:
            raise Error(f"Unexpected response for {op:#04x}: {reply.hex(' ')}")
        _, opcode, arg, status, size = struct.unpack_from("<BBHhH", reply)
        hint = " ('CL', likely DFU)" if (opcode, arg) == (0x02, 0x434C) else ""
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
        n = {0x09: 4, 0x33: 3}.get(op)
        if n is not None and (size != n or len(reply) < 8 + n):
            raise Error(f"Invalid response length for {op:#04x}: {reply.hex(' ')}")
        return reply[8:]

    def levels(self):
        if not self.cfg.volume_channels:
            note("No recognized UAC2 FU2 playback volume in this configuration.")
        for ch in self.cfg.volume_channels:
            selector, unit = 0x200 | ch, 0x200 | self.cfg.ac
            try:
                raw = self.usb.transfer(0xA1, 1, selector, unit, 2)
                level = struct.unpack("<h", raw)[0]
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

    def execute(self, action):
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
        if action == "diag":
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
        label = "ON" if requested else "OFF"
        note(f"Requesting EU mode {label}.")
        try:
            self.command(0x17, requested)
        except (OSError, Error):
            warn("EU mode unconfirmed. No retry. Keep headphones disconnected.")
            raise
        note(f"0x17 acknowledged for EU mode {label}. Verify analogue output separately.")


def operate(fd, opts):
    usb = USB(fd, opts.trace)
    configs = usb.configurations()
    active = usb.current()
    for num, cfg in configs.items():
        proto = "none" if cfg.protocol is None else f"0x{cfg.protocol:02x}"
        note(
            f"{'*' if num == active else ' '} cfg={num} AC={cfg.ac} "
            f"protocol={proto} category={cfg.category}"
        )
    if active not in configs:
        raise Error("No recognized active configuration. Reconnect with the cable inserted.")
    original = configs[active]
    original.check_audio()
    note(f"Current driver bindings: {owners(usb, original)}")
    if opts.action == "list":
        return
    if opts.config3 and 3 not in configs:
        raise Error("This device has no configuration 3.")
    target = configs[3] if opts.config3 else original
    if opts.action == "repair":
        if not opts.detach or opts.config3:
            raise Error("Use --detach repair without --config3.")
        if usb.driver(original.ac) != AUDIO or not original.streams:
            raise Error("Repair requires bound AudioControl and AudioStreaming descriptors.")
        with session(usb, original, original, True):
            note("Reprobing audio only. No mailbox commands.")
        return
    with session(usb, original, target, opts.detach):
        CS46(usb, target).execute(opts.action)


def launch(opts):
    """Re-exec under root or termux-usb. Never elevate implicitly."""
    argv = [os.path.abspath(sys.executable), os.path.abspath(__file__), opts.action]
    for name in ("config3", "detach", "trace"):
        if getattr(opts, name):
            argv.append("--" + name)
    if opts.termux:
        # termux-callback expands $TERMUX_CALLBACK by shell word splitting.
        # Supply only validated single words, with the numeric fd appended by the API.
        if not all(re.fullmatch(r"[a-zA-Z0-9._/+-]+", arg) for arg in argv):
            raise Error("For --termux use a simple path with no spaces, such as ~/cs46l06-v2.py.")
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


def tone():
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


def main():
    parser = argparse.ArgumentParser(
        description=__doc__,
        allow_abbrev=False,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "action",
        choices=["repair", "list", "probe", "diag", *SWITCH, "tone"],
        nargs="?",
        default="list",
        help="repair audio bindings (--detach), list devices, probe ID (no MEM writes), "
        "diag (query mailbox), request EU mode, restore the factory flag, "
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
        "-v",
        "--trace",
        action="store_true",
        help="print class transfers in wire order and decoded mailbox status on stderr",
    )
    opts = parser.parse_args()
    if opts.action == "tone":
        if (
            opts.su
            or opts.termux
            or opts.device
            or opts.fd is not None
            or opts.config3
            or opts.detach
        ):
            parser.error("Use tone alone, without device or root options.")
        tone()
        return
    if opts.config3 and (not opts.detach or opts.action == "list"):
        parser.error("--config3 requires --detach and a device action other than list")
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
        path = opts.device or discover(opts.action == "list")
        if opts.action == "list" and not opts.device:
            return
        fd = node(path, os.O_RDWR)
    try:
        # Delay ordinary termination signals until after interface release and rebind.
        mask = {signal.SIGINT, signal.SIGTERM, signal.SIGHUP}
        old = signal.pthread_sigmask(signal.SIG_BLOCK, mask)
        try:
            operate(fd, opts)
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
