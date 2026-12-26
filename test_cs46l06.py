from __future__ import annotations

import asyncio
import fcntl
import io
import struct
import tempfile
import unittest
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout
from importlib import import_module
from pathlib import Path
from typing import Protocol, cast
from unittest.mock import patch

import cs46l06
import cs46l06_eq as eq_dsp
import hid_descriptor as hid

try:
    import cs46l06_tui as tui
except ModuleNotFoundError:
    tui = None


class _ConfigProto(Protocol):
    number: int
    ac: int | None
    dfu: int | None
    classes: dict[int, int]
    volume_channels: list[int]


class _CS46Proto(Protocol):
    def command(self, op: int, argument: int = 0) -> bytes: ...
    def execute(self, action: str, eq_opts: dict[str, object] | None = None) -> None: ...


class _ControlModule(Protocol):
    CHIP: bytes
    LOCKED: bytes
    READY: bytes
    BOX: int
    Error: type[Exception]

    def Config(self, raw: bytes) -> _ConfigProto: ...
    def CS46(self, usb: _FakeUSB, cfg: _ConfigProto | _FakeConfig) -> _CS46Proto: ...
    def operate_dfu(self, usb: _FakeUSB, action: str) -> None: ...


def _control() -> _ControlModule:
    return cast("_ControlModule", import_module("cs46l06-control"))


class _FakeConfig:
    ac: int = 0
    volume_channels: list[int]

    def __init__(self, ac: int = 0) -> None:
        self.ac = ac
        self.volume_channels = []


class _FakeUSB:
    trace: bool

    def __init__(
        self,
        responses: Sequence[bytes | None] = (),
        *,
        configs: dict[int, _ConfigProto] | None = None,
        current_cfg: int = 1,
        trace: bool = False,
    ) -> None:
        self._responses = iter(responses)
        self._configs = configs or {}
        self._current = current_cfg
        self.trace = trace
        self.transfers: list[tuple[int, int, int, int, int, bytes | None]] = []
        self.claims: list[tuple[int, str | None]] = []
        self.releases: list[int] = []

    def transfer(
        self,
        bm: int,
        req: int,
        value: int,
        index: int,
        length: int,
        data: bytes | None = None,
    ) -> bytes:
        self.transfers.append((bm, req, value, index, length, data))
        resp = next(self._responses)
        return b"" if resp is None else resp

    def configurations(self, allowed: Sequence[tuple[int, int]] = ()) -> dict[int, _ConfigProto]:
        del allowed
        return self._configs

    def current(self) -> int:
        return self._current

    def driver(self, _iface: int) -> str | None:
        return None

    def claim(self, iface: int, owner: str | None) -> None:
        self.claims.append((iface, owner))

    def release(self, iface: int) -> None:
        self.releases.append(iface)


# The two HID interfaces on the A2155.
VENDOR = bytes.fromhex("""
    06 00 ff 09 01 a1 01 85 01 19 01 29 01 15 00 26
    ff 00 75 08 95 3f 91 02 85 02 19 01 29 01 15 00
    26 ff 00 75 08 95 3f 81 02 c0
""")
CONTROLS = bytes.fromhex("""
    05 0c 09 01 a1 01 85 01 15 00 25 01 09 cd 09 e9
    09 ea 09 cf 95 04 75 01 81 02 95 0c 81 05 c0
""")
# Same reports with the global items declared only once.
COMPACT = bytes.fromhex("""
    06 00 ff 09 01 a1 01 15 00 26 ff 00 75 08 95 3f
    85 01 09 01 91 02 85 02 09 01 81 02 c0
""")


class ParserTests(unittest.TestCase):
    def test_unnumbered_report(self) -> None:
        desc = bytes.fromhex("05 0c 09 01 a1 01 09 e0 15 00 25 7f 75 08 95 01 81 02 c0")
        (collection,) = hid.parse(desc).collections
        self.assertEqual(collection.inputs, {0: hid.Report(data_bits=8)})

    def test_collections_and_padding(self) -> None:
        controls, vendor = hid.parse(CONTROLS + VENDOR).collections
        self.assertEqual(controls.usage_page, 0x0C)
        self.assertEqual(controls.inputs, {1: hid.Report(data_bits=4, constant_bits=12)})
        self.assertEqual(vendor.kind, hid.APPLICATION)
        self.assertEqual((vendor.usage_page, vendor.usage), (0xFF00, 1))
        self.assertEqual(vendor.inputs, {2: hid.Report(data_bits=504)})
        self.assertEqual(vendor.outputs, {1: hid.Report(data_bits=504)})

    def test_features_are_separate(self) -> None:
        desc = COMPACT[:-1] + bytes.fromhex("95 01 09 01 b1 02 c0")
        (collection,) = hid.parse(desc).collections
        self.assertEqual(collection.features, {2: hid.Report(data_bits=8)})
        self.assertEqual(collection.inputs, {2: hid.Report(data_bits=504)})

    def test_equivalent_layout(self) -> None:
        # Extended usage, nested logical collection, input first, split output
        # and a push/pop around the first output field.
        desc = bytes.fromhex("""
            0b 01 00 00 ff a1 01 09 01 a1 02 75 08 96 3f 00
            85 02 09 01 81 02 85 01 95 20 a4 95 1f 09 01 91 02
            b4 09 01 91 02 c0 c0
        """)
        self.assertEqual(hid.parse(desc), hid.parse(VENDOR))
        self.assertEqual(hid.parse(COMPACT), hid.parse(VENDOR))

    def test_parse_errors(self) -> None:
        for desc in (b"", VENDOR[:-1], VENDOR + b"\xb4", VENDOR + b"\x76\x08"):
            with self.subTest(desc=desc), self.assertRaises(ValueError):
                hid.parse(desc)


class DescriptorTests(unittest.TestCase):
    def test_adapter(self) -> None:
        self.assertTrue(cs46l06.matches_descriptor(VENDOR))
        self.assertFalse(cs46l06.matches_descriptor(CONTROLS))
        self.assertTrue(cs46l06.matches_descriptor(COMPACT))
        self.assertTrue(cs46l06.matches_descriptor(CONTROLS + VENDOR))

    def test_usage_page_at_collection_start(self) -> None:
        body = COMPACT[5:]
        self.assertTrue(cs46l06.matches_descriptor(bytes.fromhex("09 01 06 00 ff") + body))
        self.assertFalse(cs46l06.matches_descriptor(bytes.fromhex("06 00 ff 09 01 05 0c") + body))

    def test_wrong_properties(self) -> None:
        for old, new in [
            ("06 00 ff", "06 01 ff"),
            ("09 01 a1", "09 02 a1"),
            ("a1 01", "a1 02"),
            ("85 01", "85 03"),
            ("85 02", "85 01"),
            ("75 08", "75 07"),
            ("95 3f", "95 40"),
            ("91 02", "81 02"),
            ("81 02", "b1 02"),
            ("91 02", "91 03"),
            ("81 02", "81 02 95 01 81 02"),
        ]:
            with self.subTest(old=old, new=new):
                desc = COMPACT.replace(bytes.fromhex(old), bytes.fromhex(new))
                self.assertFalse(cs46l06.matches_descriptor(desc))

    def test_reports_must_share_an_application(self) -> None:
        separate = COMPACT.replace(b"\x85\x02", bytes.fromhex("c0 09 01 a1 01 85 02"))
        self.assertEqual(len(hid.parse(separate).collections), 2)
        self.assertFalse(cs46l06.matches_descriptor(separate))
        self.assertFalse(cs46l06.matches_descriptor(VENDOR + COMPACT))
        conflict = CONTROLS.replace(b"\x85\x01", b"\x85\x02")
        self.assertFalse(cs46l06.matches_descriptor(VENDOR + conflict))

    def test_malformed(self) -> None:
        for n in range(len(VENDOR)):
            self.assertFalse(cs46l06.matches_descriptor(VENDOR[:n]))
        for suffix in ("c0", "b4", "a4", "a5 01", "fe 01", "76 08"):
            self.assertFalse(cs46l06.matches_descriptor(VENDOR + bytes.fromhex(suffix)))

    def test_discovery(self) -> None:
        with tempfile.TemporaryDirectory() as root, patch.object(cs46l06, "HIDROOT", Path(root)):
            for i, desc in enumerate((CONTROLS, COMPACT)):
                dev = Path(root) / f"0003:05AC:110A.{i:04X}"
                (dev / "hidraw" / f"hidraw{i}").mkdir(parents=True)
                (dev / "report_descriptor").write_bytes(desc)
            self.assertEqual(cs46l06.devices(), [Path("/dev/hidraw1")])

    def test_verify_open_node(self) -> None:
        def ioctl(_fd: int, request: int, buf: bytearray, _mutate: bool) -> None:
            if request == cs46l06.HIDIOCGRAWINFO:
                struct.pack_into("=IHH", buf, 0, 3, 0x05AC, product)
            elif request == cs46l06.HIDIOCGRDESCSIZE:
                struct.pack_into("=I", buf, 0, len(desc))
            else:
                self.assertEqual(request, cs46l06.HIDIOCGRDESC)
                self.assertEqual(struct.unpack_from("=I", buf)[0], len(desc))
                buf[4 : 4 + len(desc)] = desc

        with open("/dev/null", "rb") as dev, patch.object(fcntl, "ioctl", ioctl):
            product = 0x110A
            desc = COMPACT
            cs46l06.verify(dev.fileno())
            desc = CONTROLS
            with self.assertRaisesRegex(RuntimeError, "Unexpected report descriptor"):
                cs46l06.verify(dev.fileno())
            for desc in (b"", bytes(cs46l06.HID_MAX_DESCRIPTOR_SIZE)):
                with self.assertRaisesRegex(RuntimeError, "Unexpected report descriptor size"):
                    cs46l06.verify(dev.fileno())
            product = 0x110B
            desc = COMPACT
            with self.assertRaisesRegex(RuntimeError, "Unexpected USB device"):
                cs46l06.verify(dev.fileno())


class CommandTests(unittest.TestCase):
    # Captured A2155 input reports, including the report ID.
    FACTORY = bytes.fromhex("02 33 00 00 01 00 03 00 01 00 00") + bytes(53)
    HEADSET = bytes.fromhex("02 09 00 00 01 00 04 00 00 00 00 00") + bytes(52)
    EQ = bytes.fromhex("02 0c 00 00 01 00 04 00 01 01 01 01") + bytes(52)

    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.sent: list[bytes] = []

    def command(self, mode: str, *replies: bytes) -> str:
        self.sent = []

        def write(_fd: int, data: bytes) -> int:
            self.sent.append(data)
            return len(data)

        # Each transaction checks for pending reports before writing.
        reads = [it for frame in replies for it in (iter(()), iter([frame]))]
        with (
            patch.object(cs46l06, "receive", side_effect=reads),
            patch("cs46l06.os.write", write),
            redirect_stdout(io.StringIO()) as output,
        ):
            cs46l06.run(42, mode, 2, False)
        return output.getvalue()

    def test_headset_id(self) -> None:
        output = self.command("headset-id", self.HEADSET)
        self.assertEqual(self.sent, [bytes.fromhex("01 09") + bytes(62)])
        self.assertIn("iPHS ID 0x00000000, no headset ID in the low word", output)

    def test_headset_fields(self) -> None:
        word = 1 | (2 << 3) | (3 << 6) | (4 << 9) | (1 << 12)
        reply = self.HEADSET[:8] + struct.pack("<HH", word, 0xABCD) + bytes(52)
        output = self.command("headset-id", reply)
        self.assertIn("0xabcd18d1, tones [1, 2, 3, 4], bit 12 1", output)

    def test_disable_eq(self) -> None:
        output = self.command("disable-eq", self.FACTORY, self.EQ)
        self.assertEqual(
            self.sent,
            [
                cs46l06.QUERY,
                bytes.fromhex("01 0c 00 00 00 00 08 00 00 01 00 01 00 01 00 00") + bytes(48),
            ],
        )
        self.assertIn("acknowledged (01 01 01 01)", output)
        self.assertNotIn("EQ48Flat", output)

    def test_eq_status(self) -> None:
        # Readbacks at power-on and after selecting the three paths individually.
        for flags in ((0, 0, 0), (0, 1, 0), (0, 1, 1), (1, 1, 1)):
            with self.subTest(flags=flags):
                reply = bytearray(bytes.fromhex("02 0d 00 00 01 00 14 00") + bytes(56))
                reply[8], reply[13], reply[18] = flags
                output = self.command("eq-status", bytes(reply))
                self.assertEqual(self.sent, [bytes.fromhex("01 0d") + bytes(62)])
                self.assertEqual(
                    output.strip(),
                    f"EQ48Flat={flags[0]}, EQ192Flat={flags[1]}, EQMicFlat={flags[2]}",
                )

    def test_eq_status_requires_full_payload(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "Expected 20 payload bytes"):
            self.command("eq-status", bytes.fromhex("02 0d") + self.EQ[2:])

    def test_signed_status_diagnostics(self) -> None:
        control = _control()
        for raw, status in ((0xFFFF, -1), (0xFFFE, -2), (0xFFFD, -3), (0x8000, -32768), (0, 0)):
            with self.subTest(raw=raw):
                reply = self.FACTORY[:4] + struct.pack("<H", raw) + bytes(58)
                expected = rf"status {status} \(0x{raw:04X}\)"
                with self.assertRaisesRegex(RuntimeError, expected):
                    self.command("query", reply)
                self.assertEqual(self.sent, [cs46l06.QUERY])

                usb = _FakeUSB([control.CHIP, None, reply[:8]])
                with self.assertRaisesRegex(control.Error, expected):
                    control.CS46(usb, _FakeConfig(ac=0)).command(0x33)

    def test_only_status_is_signed(self) -> None:
        header = cs46l06.ReplyHeader.unpack(bytes.fromhex("02 19 ff ff fe ff 00 80"))
        self.assertEqual((header.argument, header.status, header.size), (65535, -2, 32768))

    def test_cl_diagnostic(self) -> None:
        reply = bytes.fromhex("02 02 4c 43 01 00 00 00") + bytes(56)
        with (
            patch("cs46l06.select.select", side_effect=[([42], [], []), ([], [], [])]),
            patch("cs46l06.os.read", return_value=reply),
            redirect_stdout(io.StringIO()) as raw,
            redirect_stderr(io.StringIO()) as diagnostic,
        ):
            cs46l06.run(42, "listen", 2, True)
        self.assertEqual(raw.getvalue(), f"IN [64] {reply.hex(' ')}\n")
        self.assertIn("0x434C ('CL', HVCI_APP_DETACH_TO_DFU)", diagnostic.getvalue())
        self.assertIn("status 1 (0x0001)", diagnostic.getvalue())
        for prefix in ("02 02 43 4c", "02 09 4c 43"):
            header = cs46l06.ReplyHeader.unpack(bytes.fromhex(prefix) + reply[4:])
            self.assertNotIn("'CL'", str(header))

    def test_info_read_only_summary(self) -> None:
        ver = bytes.fromhex("02 00 06 01 01 00 00 00") + bytes(56)
        info_payload = bytes([0xAA] * 32) + bytes.fromhex("00 05 06 02 de ad be ef")
        dev_info = bytes.fromhex("02 07 00 00 01 00 28 00") + info_payload + bytes(16)
        dfu_ids = bytes.fromhex("02 08 00 00 01 00 08 00 ac 05 00 00 1a f0 00 00 50 26") + bytes(46)
        jack = bytes.fromhex("02 1b 00 00 01 00 01 00 01") + bytes(55)
        eq = bytearray(bytes.fromhex("02 0d 00 00 01 00 14 00") + bytes(56))
        eq[8], eq[9] = (2, 3)  # Slot 0: mode 2, preset 3
        eq[13] = 4  # Slot 1: mode 4 (custom)
        eq[18] = 1  # Slot 2: mode 1 (flat)
        eq[23] = 0  # Slot 3: mode 0 (default)
        output = self.command(
            "info", ver, dev_info, dfu_ids, jack, self.FACTORY, bytes(eq), self.HEADSET
        )
        self.assertEqual(
            self.sent,
            [
                cs46l06.PROTOCOL_VERSION,
                cs46l06.DEVICE_INFO,
                cs46l06.DFU_IDS,
                cs46l06.JACK_PRESENCE,
                cs46l06.QUERY,
                cs46l06.EQ_STATUS,
                cs46l06.HEADSET_ID,
            ],
        )
        self.assertIn("HVCI version (0x00): 0x0106", output)
        self.assertIn("Firmware version (0x07[32..35]): 2.6.5.0", output)
        self.assertIn("DFU IDs (0x08): 05ac:f01a, trailing bcdDevice 26.50", output)
        self.assertIn("Jack (0x1B): plugged (0x01)", output)
        self.assertIn("Factory EU mode (0x33): ON (01 00 00)", output)
        self.assertIn(
            "EQ48Flat=2 (preset 3), EQ192Flat=4 (custom), EQMicFlat=1 (flat), Slot4=0 (default)",
            output,
        )
        self.assertNotIn("aa aa", output)
        self.assertNotIn("deadbeef", output)

    def test_uac2_trrs_fu2_volume_channels(self) -> None:
        control = _control()
        # UAC2 config with FU2 sourced from Mixer Unit 8 (TRRS headset sidetone topology).
        ac_if = bytes.fromhex("09 04 00 00 01 01 01 20 00")
        ac_hdr = bytes.fromhex("09 24 01 00 02 04 20 00 00")
        fu2_trrs = bytes.fromhex("12 24 06 02 08 03 00 00 00 0c 00 00 00 0c 00 00 00 00")
        body = ac_if + ac_hdr + fu2_trrs
        cfg_hdr = struct.pack("<BBHBBBBB", 9, 2, 9 + len(body), 1, 1, 0, 0xA0, 150)
        cfg = control.Config(cfg_hdr + body)
        self.assertEqual(cfg.volume_channels, [1, 2])

    def test_dfu_control_helpers(self) -> None:
        control = _control()
        dfu_cfg = control.Config(
            bytes.fromhex(
                "09 02 1b 00 01 01 00 80 32 09 04 00 00 00 fe 01 02 00 09 21 0f 64 00 00 10 01 01"
            )
        )
        self.assertEqual(dfu_cfg.dfu, 0)

        usb = _FakeUSB([b"\x02", bytes.fromhex("00 fa 00 00 02 00")], configs={1: dfu_cfg})
        with redirect_stdout(io.StringIO()) as out:
            control.operate_dfu(usb, "dfu-status")
        self.assertIn("DFU_GETSTATE: dfuIDLE (2)", out.getvalue())
        self.assertIn("status=OK (0), state=dfuIDLE (2), poll=250 ms", out.getvalue())
        self.assertEqual(usb.claims, [(0, None)])
        self.assertEqual(usb.releases, [0])

        usb_exit = _FakeUSB([b"\x02", b""], configs={1: dfu_cfg})
        with redirect_stdout(io.StringIO()) as out:
            control.operate_dfu(usb_exit, "dfu-exit")
        self.assertEqual(usb_exit.transfers[-1], (0x21, 7, 0, 0, 0, b""))
        self.assertIn("DFU_DETACH_TO_APP acknowledged", out.getvalue())

        usb_err = _FakeUSB([b"\x0a"], configs={1: dfu_cfg})
        with self.assertRaisesRegex(control.Error, "dfuERROR.*Refusing DFU_DETACH_TO_APP"):
            control.operate_dfu(usb_err, "dfu-exit")

    def test_control_eq_commands_over_uac_mem(self) -> None:
        control = _control()
        ack_0b = bytes.fromhex("02 0b 00 00 01 00 00 00") + bytes(56)
        ack_0a = bytes.fromhex("02 0a 00 00 01 00 00 00") + bytes(56)
        ack_0c = bytes.fromhex("02 0c 00 00 01 00 04 00 01 01 01 01") + bytes(52)
        status_custom = bytearray(bytes.fromhex("02 0d 00 00 01 00 14 00") + bytes(56))
        status_custom[8] = 4
        status_preset = bytearray(bytes.fromhex("02 0d 00 00 01 00 14 00") + bytes(56))
        status_preset[8], status_preset[9] = (2, 4)
        status_flat = bytearray(bytes.fromhex("02 0d 00 00 01 00 14 00") + bytes(56))
        status_flat[8] = 1

        # 1. eq-peq sends 3x 0x0B + 0x0C (mode 4) + 0x0D readback over UAC MEM 'HC'.
        spec = eq_dsp.parse_filter_spec("pk:1000:-12:2")
        words = eq_dsp.encode_bank([spec], stages=7, preamp_db=0.0, fs=48980.0)
        eq_opts: dict[str, object] = {
            "eq_dsp": eq_dsp,
            "slot": "48k",
            "specs": [spec],
            "words": words,
            "preamp": 0.0,
            "rate": 48980.0,
        }
        usb = _FakeUSB(
            [
                control.CHIP,
                control.LOCKED,
                None,
                control.READY,
                control.CHIP,
                None,
                ack_0b,
                control.CHIP,
                None,
                ack_0b,
                control.CHIP,
                None,
                ack_0b,
                control.CHIP,
                None,
                ack_0c,
                control.CHIP,
                None,
                bytes(status_custom),
            ]
        )
        with redirect_stdout(io.StringIO()) as out:
            control.CS46(usb, _FakeConfig(ac=0)).execute("eq-peq", eq_opts=eq_opts)
        self.assertIn("Slot 48k: loaded 1/7 biquads @ 48980 Hz (mode 4)", out.getvalue())
        box_writes = [
            data
            for bm, req, val, _, _, data in usb.transfers
            if (bm, req, val) == (0x21, 3, control.BOX) and data is not None
        ]
        self.assertEqual([f[1] for f in box_writes], [0x0B, 0x0B, 0x0B, 0x0C, 0x0D])

        # 2. eq-preset stages 0x0A + commits mode 2 + verifies 0x0D.
        usb_p = _FakeUSB(
            [
                control.CHIP,
                control.READY,
                None,
                control.READY,
                control.CHIP,
                None,
                ack_0a,
                control.CHIP,
                None,
                ack_0c,
                control.CHIP,
                None,
                bytes(status_preset),
            ]
        )
        with redirect_stdout(io.StringIO()) as out:
            control.CS46(usb_p, _FakeConfig(ac=0)).execute(
                "eq-preset", eq_opts={"eq_dsp": eq_dsp, "slot": "48k", "preset": 4}
            )
        self.assertIn("Slot 48k: activated built-in EQ preset 4 (mode 2)", out.getvalue())

        # 3. eq-flat commits mode 1 + verifies 0x0D.
        usb_f = _FakeUSB(
            [
                control.CHIP,
                control.READY,
                None,
                control.READY,
                control.CHIP,
                None,
                ack_0c,
                control.CHIP,
                None,
                bytes(status_flat),
            ]
        )
        with redirect_stdout(io.StringIO()) as out:
            control.CS46(usb_f, _FakeConfig(ac=0)).execute(
                "eq-flat", eq_opts={"eq_dsp": eq_dsp, "slot": "48k"}
            )
        self.assertIn("Slot 48k: set to flat EQ (mode 1)", out.getvalue())

    def test_pending_cl_reply_blocks_write(self) -> None:
        reply = bytes.fromhex("02 02 4c 43 01 00 00 00") + bytes(56)
        with (
            patch.object(cs46l06, "receive", return_value=iter([reply])),
            patch("cs46l06.os.write") as write,
            self.assertRaisesRegex(RuntimeError, "Skipping write.*'CL'"),
        ):
            cs46l06.transact(42, cs46l06.QUERY, 2, False)
        write.assert_not_called()

    def test_unknown_profile_blocks_settings(self) -> None:
        for mode in ("disable-eq", "eu-on", "eu-off"):
            with self.subTest(mode=mode), self.assertRaisesRegex(RuntimeError, "factory profile"):
                self.command(mode, self.FACTORY[:8] + bytes(56))
            self.assertEqual(self.sent, [cs46l06.QUERY])

    def test_invalid_eq_ack_is_not_retried(self) -> None:
        for reply in (
            self.HEADSET,
            self.EQ[:-1],
            self.EQ[:4] + bytes(60),
            self.EQ[:6] + b"\x03" + self.EQ[7:],
        ):
            with (
                self.subTest(reply=reply),
                self.assertRaisesRegex(RuntimeError, "EQ state unconfirmed"),
            ):
                self.command("disable-eq", self.FACTORY, reply)
            self.assertEqual(self.sent, [cs46l06.QUERY, cs46l06.DISABLE_EQ])

    def test_gain_ack_still_has_no_payload(self) -> None:
        ack = bytes.fromhex("02 17 01 00 01 00 00 00") + bytes(56)
        self.assertIn("EU mode ON", self.command("eu-on", self.FACTORY, ack))
        with self.assertRaisesRegex(RuntimeError, "Expected 0 payload bytes"):
            self.command("eu-on", self.FACTORY, ack[:6] + b"\x04" + ack[7:])


class EqDspTests(unittest.TestCase):
    def test_q30_word_order_and_signs(self) -> None:
        # Standard RBJ peaking filter: verify [+b0, +b1, -a1, -a2, +b2] in signed Q2.30.
        spec = eq_dsp.parse_filter_spec("pk:1000:-12:2")
        b0, b1, b2, a1, a2 = eq_dsp.biquad_coeffs(spec, fs=48000.0)
        words = eq_dsp.encode_bank([spec], stages=7, fs=48000.0)
        self.assertEqual(len(words), 35)
        self.assertEqual(words[0], round(b0 * eq_dsp.Q30))
        self.assertEqual(words[1], round(b1 * eq_dsp.Q30))
        self.assertEqual(words[2], round(-a1 * eq_dsp.Q30))
        self.assertEqual(words[3], round(-a2 * eq_dsp.Q30))
        self.assertEqual(words[4], round(b2 * eq_dsp.Q30))
        # Unused stages 1..6 must be unity bypass [0x40000000, 0, 0, 0, 0].
        for s in range(1, 7):
            self.assertEqual(words[5 * s : 5 * s + 5], [eq_dsp.Q30, 0, 0, 0, 0])

    def test_apo_parser_and_preamp(self) -> None:
        apo = """
        # AutoEq example
        Preamp: -4.2 dB
        Filter 1: ON LSC Fc 105 Hz Gain 3.5 dB Q 0.71
        Filter 2: OFF PK Fc 500 Hz Gain 10 dB Q 2.0
        Filter 3: ON PK Fc 3000 Hz Gain -6.0 dB Q 2.5
        Filter 4: ON HSC Fc 10000 Hz Gain -2.0 dB Q 0.71
        Filter 5: ON HPQ Fc 30 Hz Q 0.707
        """
        preamp, specs = eq_dsp.parse_apo_text(apo)
        self.assertAlmostEqual(preamp, -4.2)
        self.assertEqual([s.kind for s in specs], ["ls", "pk", "hs", "hp"])
        words = eq_dsp.encode_bank(specs, stages=7, preamp_db=preamp, fs=48800.0)
        self.assertEqual(len(words), 35)
        self.assertLessEqual(eq_dsp.max_gain_db(words, fs=48800.0), 0.2)

    def test_validation_guards(self) -> None:
        with self.assertRaisesRegex(ValueError, "at most 3"):
            eq_dsp.encode_bank([eq_dsp.parse_filter_spec("pk:1000:-3:1")] * 4, stages=3)
        with self.assertRaisesRegex(ValueError, "Frequency"):
            eq_dsp.biquad_coeffs(eq_dsp.parse_filter_spec("pk:25000:-3:1"), fs=48000.0)
        with self.assertRaisesRegex(ValueError, "Unstable"):
            eq_dsp.parse_filter_spec("q30:0x40000000,0,0x7fffffff,0,0")
        with self.assertRaisesRegex(ValueError, "192k"):
            eq_dsp.build_preset_frame("192k", 0)
        with self.assertRaisesRegex(ValueError, "0..4"):
            eq_dsp.build_preset_frame("48k", 5)

    def test_frame_chunking_and_run_peq(self) -> None:
        words = eq_dsp.encode_bank([eq_dsp.parse_filter_spec("pk:1000:-6:2")], stages=7, fs=48800.0)
        frames = eq_dsp.build_load_frames("48k", words)
        self.assertEqual(len(frames), 3)
        # Offsets and counts: (0, 13), (13, 13), (26, 9) -> 35 words total.
        self.assertEqual([(f[10], f[11]) for f in frames], [(0, 13), (13, 13), (26, 9)])
        self.assertEqual(
            [f[10:12] for f in eq_dsp.build_load_frames("slot4", [eq_dsp.Q30, 0, 0, 0, 0] * 3)],
            [b"\x00\x0d", b"\x0d\x02"],
        )

        ack_0b = bytes.fromhex("02 0b 00 00 01 00 00 00") + bytes(56)
        ack_0c = bytes.fromhex("02 0c 00 00 01 00 04 00 01 01 01 01") + bytes(52)
        status_0d = bytearray(bytes.fromhex("02 0d 00 00 01 00 14 00") + bytes(56))
        status_0d[8] = 4
        replies = [ack_0b, ack_0b, ack_0b, ack_0c, bytes(status_0d)]
        sent: list[bytes] = []

        def write(_fd: int, data: bytes) -> int:
            sent.append(data)
            return len(data)

        reads = [it for frame in replies for it in (iter(()), iter([frame]))]
        with (
            patch.object(cs46l06, "receive", side_effect=reads),
            patch("cs46l06.os.write", write),
            redirect_stdout(io.StringIO()) as out,
        ):
            cs46l06.run(
                42,
                "eq-peq",
                2,
                False,
                eq_slot="48k",
                eq_specs=[eq_dsp.parse_filter_spec("pk:1000:-6:2")],
                eq_rate=48800.0,
            )
        self.assertEqual([f[1] for f in sent], [0x0B, 0x0B, 0x0B, 0x0C, 0x0D])
        self.assertEqual(sent[3][8:16], bytes.fromhex("00 04 00 00 00 00 00 00"))
        self.assertIn("loaded 1/7 biquads @ 48800 Hz (mode 4)", out.getvalue())

    def test_run_eq_preset(self) -> None:
        ack_0a = bytes.fromhex("02 0a 00 00 01 00 00 00") + bytes(56)
        ack_0c = bytes.fromhex("02 0c 00 00 01 00 04 00 01 01 01 01") + bytes(52)
        status_0d = bytearray(bytes.fromhex("02 0d 00 00 01 00 14 00") + bytes(56))
        status_0d[8], status_0d[9] = (2, 4)
        sent: list[bytes] = []

        def write(_fd: int, data: bytes) -> int:
            sent.append(data)
            return len(data)

        reads = [
            it for frame in (ack_0a, ack_0c, bytes(status_0d)) for it in (iter(()), iter([frame]))
        ]
        with (
            patch.object(cs46l06, "receive", side_effect=reads),
            patch("cs46l06.os.write", write),
            redirect_stdout(io.StringIO()) as out,
        ):
            cs46l06.run(42, "eq-preset", 2, False, eq_slot="48k", eq_preset=4)
        self.assertEqual([f[1] for f in sent], [0x0A, 0x0C, 0x0D])
        self.assertEqual(sent[0][8:14], struct.pack("<HI", 1, 4))
        self.assertEqual(sent[1][8:16], bytes.fromhex("00 02 00 00 00 00 00 00"))
        self.assertIn("built-in EQ preset 4 (mode 2)", out.getvalue())

    def test_high_shelf_q30_gain_redistribution_and_apo_roundtrip(self) -> None:
        # +10 dB high shelf has b0 > 2.0 before attenuation; preamp must prevent Q2.30 overflow.
        specs = [
            eq_dsp.parse_filter_spec("pk:1000:-3:1.5"),
            eq_dsp.parse_filter_spec("hs:4000:+10:0.71"),
        ]
        preamp = eq_dsp.recommended_preamp_db(specs, fs=48800.0)
        self.assertLessEqual(preamp, -10.0)
        words = eq_dsp.encode_bank(specs, stages=7, preamp_db=preamp, fs=48800.0)
        freqs = [100.0, 1000.0, 4000.0, 12000.0]
        quant = eq_dsp.frequency_response_db(words, freqs, fs=48800.0)
        exact = eq_dsp.float_frequency_response_db(specs, freqs, preamp_db=preamp, fs=48800.0)
        for q_db, e_db in zip(quant, exact, strict=True):
            self.assertAlmostEqual(q_db, e_db, places=4)

        entries = [(True, specs[0]), (False, specs[1])]
        text = eq_dsp.format_apo_text(preamp, entries)
        parsed_pre, parsed_entries = eq_dsp.parse_apo_entries(text, include_off=True)
        self.assertAlmostEqual(parsed_pre, preamp, places=2)
        self.assertEqual([(on, s.kind) for on, s in parsed_entries], [(True, "pk"), (False, "hs")])
        self.assertAlmostEqual(parsed_entries[0][1].gain_db, -3.0, places=2)


class TuiTests(unittest.TestCase):
    def test_default_mode_resolution(self) -> None:
        self.assertEqual(cs46l06.resolve_default_mode(None, is_tty=True), "tui")
        self.assertEqual(cs46l06.resolve_default_mode(None, is_tty=False), "listen")
        self.assertEqual(cs46l06.resolve_default_mode("info", is_tty=True), "info")
        self.assertEqual(cs46l06.resolve_default_mode("listen", is_tty=True), "listen")

    @unittest.skipIf(tui is None, "textual not installed")
    def test_tui_state_editing_and_slots(self) -> None:
        assert tui is not None
        state = tui.TuiState()
        self.assertEqual(state.active_slot, "48k")
        self.assertEqual(len(state.current.bands), 7)
        # Nudge Gain up on band 1 -> auto-enables band 1 and marks slot dirty.
        self.assertTrue(state.nudge_band("gain", 1, "coarse"))
        self.assertTrue(state.current.bands[0].enabled)
        self.assertAlmostEqual(state.current.bands[0].gain_db, 2.0)
        self.assertTrue(state.current.dirty)

        # Auto-preamp cancels the +2 dB shelf boost.
        rec = state.auto_preamp()
        self.assertLessEqual(rec, -2.0)
        self.assertLessEqual(state.current.peak_gain_db(), 0.05)

        # Switching to slot4 enforces 3 stages and remembers 48k state separately.
        state.select_slot("slot4")
        self.assertEqual(len(state.current.bands), 3)
        self.assertFalse(state.current.dirty)
        state.select_slot("48k")
        self.assertAlmostEqual(state.current.bands[0].gain_db, 2.0)

        # APO dump/load round-trip preserves ON and OFF bands.
        apo_in = (
            "Preamp: -3.5 dB\n"
            "Filter 1: ON PK Fc 1200 Hz Gain -5 dB Q 2.0\n"
            "Filter 2: OFF HS Fc 8000 Hz Gain 2 dB Q 0.71\n"
        )
        active_cnt = state.load_apo_text(apo_in, source="test.txt")
        self.assertEqual(active_cnt, 1)
        self.assertAlmostEqual(state.current.preamp_db, -3.5)
        self.assertTrue(state.current.bands[0].enabled)
        self.assertFalse(state.current.bands[1].enabled)
        self.assertIn("Filter 1: ON PK Fc 1200 Hz", state.dump_apo_text())

        # Reject APO file with > 3 active filters on slot4.
        state.select_slot("slot4")
        too_many = "\n".join(
            f"Filter {i}: ON PK Fc {100 * i} Hz Gain -2 dB Q 1.0" for i in range(1, 5)
        )
        with self.assertRaisesRegex(ValueError, "at most 3"):
            state.load_apo_text(too_many, source="big.txt")

    @unittest.skipIf(tui is None, "textual not installed")
    def test_plot_renderer_braille_and_clipping(self) -> None:
        assert tui is not None
        specs = [eq_dsp.parse_filter_spec("pk:1000:+6:2")]
        grid_hi, _, _, peak_hi = tui.render_response_plot(
            specs, 40, 8, preamp_db=0.0, fs=48800.0, selected_freq=1000.0
        )
        self.assertEqual((len(grid_hi), len(grid_hi[0])), (8, 40))
        self.assertGreater(peak_hi, 5.5)
        styles_hi = {style for row in grid_hi for _, style in row}
        self.assertIn("clip", styles_hi)
        self.assertIn("zero", styles_hi)

        grid_lo, _, _, peak_lo = tui.render_response_plot(
            specs, 40, 8, preamp_db=-6.5, fs=48800.0, selected_freq=1000.0
        )
        self.assertLess(peak_lo, 0.0)
        styles_lo = {style for row in grid_lo for _, style in row}
        self.assertIn("curve", styles_lo)
        self.assertNotIn("clip", styles_lo)

    @unittest.skipIf(tui is None, "textual not installed")
    def test_adapter_session_and_textual_pilot(self) -> None:
        assert tui is not None
        ver = bytes.fromhex("02 00 06 01 01 00 00 00") + bytes(56)
        info_payload = bytes(32) + bytes.fromhex("00 05 06 02 00 00 00 00")
        dev_info = bytes.fromhex("02 07 00 00 01 00 28 00") + info_payload + bytes(16)
        dfu_ids = bytes.fromhex("02 08 00 00 01 00 08 00 ac 05 00 00 1a f0 00 00 50 26") + bytes(46)
        jack = bytes.fromhex("02 1b 00 00 01 00 01 00 01") + bytes(55)
        factory = bytes.fromhex("02 33 00 00 01 00 03 00 01 00 00") + bytes(53)
        eq_flat = bytearray(bytes.fromhex("02 0d 00 00 01 00 14 00") + bytes(56))
        eq_flat[8] = 1
        headset = bytes.fromhex("02 09 00 00 01 00 04 00 00 00 00 00") + bytes(52)
        eu_off_ack = bytes.fromhex("02 17 00 00 01 00 00 00") + bytes(56)
        bad_factory = bytes.fromhex("02 33 00 00 01 00 03 00 00 00 00") + bytes(53)

        replies = [
            ver,
            dev_info,
            dfu_ids,
            jack,
            factory,
            bytes(eq_flat),
            headset,
            factory,
            eu_off_ack,
            bad_factory,
        ]
        sent: list[bytes] = []

        def write(_fd: int, data: bytes) -> int:
            sent.append(data)
            return len(data)

        reads = [it for frame in replies for it in (iter(()), iter([frame]))]
        session = tui.AdapterSession(cs46l06, 42, "/dev/hidraw99")
        with (
            patch.object(cs46l06, "receive", side_effect=reads),
            patch("cs46l06.os.write", write),
        ):
            info = session.refresh(initial=True)
            self.assertEqual(info.firmware, "2.6.5.0")
            self.assertEqual(info.jack_label, "PLUGGED")
            self.assertIsNone(info.session_eu)

            # Exercise real Textual mouse clicks & EU confirmation modal via pilot.
            state = tui.TuiState(info)

            async def exercise_app() -> None:
                assert tui is not None
                async with tui.CS46L06App(session, state).run_test(size=(100, 28)) as pilot:
                    await pilot.click("#gain-inc")
                    await pilot.click("#btn-auto-pre")
                    await pilot.click("#slot-slot4")
                    self.assertEqual(state.active_slot, "slot4")
                    await pilot.click("#slot-48k")
                    await pilot.click("#btn-eu-off")
                    await pilot.click("#eu-off")
                    await pilot.pause()

            asyncio.run(exercise_app())
            self.assertTrue(state.current.bands[0].enabled)
            self.assertAlmostEqual(state.current.bands[0].gain_db, 0.5)
            self.assertLessEqual(state.current.preamp_db, -0.5)
            self.assertIs(info.session_eu, False)
            with self.assertRaisesRegex(RuntimeError, "factory profile"):
                session.set_eu_mode(True)
        self.assertEqual(sent[-2], cs46l06.GAIN["eu-off"])
        self.assertEqual(sent[-1], cs46l06.QUERY)

    @unittest.skipIf(tui is None, "textual not installed")
    def test_curve_direct_mouse_editing(self) -> None:
        assert tui is not None
        from textual import events

        info = tui.AdapterInfo(device_path="/dev/hidraw99", firmware="2.6.5.0", jack_raw=1)
        session = tui.AdapterSession(cs46l06, 42, "/dev/hidraw99")
        session.info = info
        state = tui.TuiState(info)
        state.current.bands[0].enabled = True
        state.current.bands[0].freq_hz = 100.0
        state.current.bands[0].gain_db = 4.0

        async def exercise_curve() -> None:
            assert tui is not None
            async with tui.CS46L06App(session, state).run_test(size=(120, 32)) as pilot:
                await pilot.pause()
                plot = pilot.app.query_one("#plot", tui.FrequencyPlot)
                # 1. Drag open curve space -> moves selected band 0 without text selection.
                await pilot.mouse_down("#plot", offset=(45, 7))
                await pilot.hover("#plot", offset=(52, 9))
                self.assertEqual(pilot.app.screen.selections, {})
                await pilot.mouse_up("#plot", offset=(52, 9))
                await pilot.pause()
                self.assertGreater(state.current.bands[0].freq_hz, 500.0)
                self.assertLess(state.current.bands[0].gain_db, 0.0)
                self.assertIsNone(plot.drag_y_range)

                # 2. Ctrl+click open space -> spawns next free band (index 1) as PK at high freq.
                await pilot.mouse_down("#plot", offset=(22, 3), control=True)
                await pilot.mouse_up("#plot", offset=(22, 3))
                await pilot.pause()
                self.assertEqual(state.selected_index, 1)
                self.assertTrue(state.current.bands[1].enabled)
                self.assertEqual(state.current.bands[1].kind, "pk")
                self.assertGreater(state.current.bands[1].gain_db, 0.0)

                # 3. Scroll wheel over plot -> raises Q; Shift+Scroll -> fine-nudges Gain +0.1 dB.
                q_before = state.current.bands[1].q
                g_before = state.current.bands[1].gain_db
                plot.post_message(events.MouseScrollUp(plot, 22, 3, 0, 0, 0, False, False, False))
                await pilot.pause()
                self.assertGreater(state.current.bands[1].q, q_before)
                plot.post_message(events.MouseScrollUp(plot, 22, 3, 0, 0, 0, True, False, False))
                await pilot.pause()
                self.assertAlmostEqual(state.current.bands[1].gain_db, g_before + 0.1, places=2)

                # 4. Right-click band 1 -> toggles it OFF; Shift+Right-click -> cycles type & enables.
                await pilot.click("#plot", offset=(22, 3), button=3)
                await pilot.pause()
                self.assertFalse(state.current.bands[1].enabled)
                await pilot.click("#plot", offset=(22, 3), button=3, shift=True)
                await pilot.pause()
                self.assertTrue(state.current.bands[1].enabled)
                self.assertEqual(state.current.bands[1].kind, "ls")

        asyncio.run(exercise_curve())
