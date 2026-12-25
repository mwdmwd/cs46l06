import fcntl
import io
import struct
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from importlib import import_module
from pathlib import Path
from unittest.mock import Mock, patch

import cs46l06
import cs46l06_eq as eq_dsp
import hid_descriptor as hid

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
        def ioctl(fd: int, request: int, buf: bytearray, mutate: bool) -> None:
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

    def command(self, mode: str, *replies: bytes) -> str:
        self.sent: list[bytes] = []

        def write(fd: int, data: bytes) -> int:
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
        control = import_module("cs46l06-control")
        for raw, status in ((0xFFFF, -1), (0xFFFE, -2), (0xFFFD, -3), (0x8000, -32768), (0, 0)):
            with self.subTest(raw=raw):
                reply = self.FACTORY[:4] + struct.pack("<H", raw) + bytes(58)
                expected = rf"status {status} \(0x{raw:04X}\)"
                with self.assertRaisesRegex(RuntimeError, expected):
                    self.command("query", reply)
                self.assertEqual(self.sent, [cs46l06.QUERY])

                usb = Mock(trace=False)
                usb.transfer.side_effect = [control.CHIP, None, reply[:8]]
                with self.assertRaisesRegex(control.Error, expected):
                    control.CS46(usb, Mock(ac=0)).command(0x33)

    def test_only_status_is_signed(self) -> None:
        header = cs46l06.ReplyHeader.unpack(bytes.fromhex("02 19 ff ff fe ff 00 80"))
        self.assertEqual((header.argument, header.status, header.size), (65535, -2, 32768))

    def test_cl_diagnostic(self) -> None:
        reply = bytes.fromhex("02 02 4c 43 01 00 00 00") + bytes(56)
        with (
            patch.object(cs46l06.select, "select", side_effect=[([42], [], []), ([], [], [])]),
            patch.object(cs46l06.os, "read", return_value=reply),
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
        control = import_module("cs46l06-control")
        # UAC2 config with FU2 sourced from Mixer Unit 8 (TRRS headset sidetone topology).
        ac_if = bytes.fromhex("09 04 00 00 01 01 01 20 00")
        ac_hdr = bytes.fromhex("09 24 01 00 02 04 20 00 00")
        fu2_trrs = bytes.fromhex("12 24 06 02 08 03 00 00 00 0c 00 00 00 0c 00 00 00 00")
        body = ac_if + ac_hdr + fu2_trrs
        cfg_hdr = struct.pack("<BBHBBBBB", 9, 2, 9 + len(body), 1, 1, 0, 0xA0, 150)
        cfg = control.Config(cfg_hdr + body)
        self.assertEqual(cfg.volume_channels, [1, 2])

    def test_dfu_control_helpers(self) -> None:
        control = import_module("cs46l06-control")
        dfu_cfg = control.Config(
            bytes.fromhex(
                "09 02 1b 00 01 01 00 80 32 09 04 00 00 00 fe 01 02 00 09 21 0f 64 00 00 10 01 01"
            )
        )
        self.assertEqual(dfu_cfg.dfu, 0)

        usb = Mock()
        usb.configurations.return_value = {1: dfu_cfg}
        usb.current.return_value = 1
        usb.driver.return_value = None
        usb.transfer.side_effect = [b"\x02", bytes.fromhex("00 fa 00 00 02 00")]
        with redirect_stdout(io.StringIO()) as out:
            control.operate_dfu(usb, "dfu-status")
        self.assertIn("DFU_GETSTATE: dfuIDLE (2)", out.getvalue())
        self.assertIn("status=OK (0), state=dfuIDLE (2), poll=250 ms", out.getvalue())
        usb.claim.assert_called_once_with(0, None)
        usb.release.assert_called_once_with(0)

        usb_exit = Mock()
        usb_exit.configurations.return_value = {1: dfu_cfg}
        usb_exit.current.return_value = 1
        usb_exit.driver.return_value = None
        usb_exit.transfer.side_effect = [b"\x02", b""]
        with redirect_stdout(io.StringIO()) as out:
            control.operate_dfu(usb_exit, "dfu-exit")
        self.assertEqual(usb_exit.transfer.call_args_list[-1].args, (0x21, 7, 0, 0, 0, b""))
        self.assertIn("DFU_DETACH_TO_APP acknowledged", out.getvalue())

        usb_err = Mock()
        usb_err.configurations.return_value = {1: dfu_cfg}
        usb_err.current.return_value = 1
        usb_err.driver.return_value = None
        usb_err.transfer.side_effect = [b"\x0a"]
        with self.assertRaisesRegex(control.Error, "dfuERROR.*Refusing DFU_DETACH_TO_APP"):
            control.operate_dfu(usb_err, "dfu-exit")

    def test_pending_cl_reply_blocks_write(self) -> None:
        reply = bytes.fromhex("02 02 4c 43 01 00 00 00") + bytes(56)
        with (
            patch.object(cs46l06, "receive", return_value=iter([reply])),
            patch.object(cs46l06.os, "write") as write,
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

        def write(fd: int, data: bytes) -> int:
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

        def write(fd: int, data: bytes) -> int:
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
