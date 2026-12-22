import fcntl
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import cs46l06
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
