import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import adb_migrator as am


class AdbMigratorTests(unittest.TestCase):
    def test_sh_quote(self) -> None:
        self.assertEqual(am.sh_quote("DCIM/Camera"), "'DCIM/Camera'")
        self.assertEqual(am.sh_quote("Bob's Photos"), "'Bob'\\''s Photos'")

    def test_safe_relative_paths(self) -> None:
        self.assertTrue(am.is_safe_relative("DCIM/Camera/IMG_001.jpg"))
        self.assertFalse(am.is_safe_relative("../secret"))
        self.assertFalse(am.is_safe_relative("/system/build.prop"))
        self.assertFalse(am.is_safe_relative("C:/Windows/win.ini"))
        self.assertFalse(am.is_safe_relative("DCIM/../../bad"))

    def test_parse_stat_lines_and_manifest_roundtrip(self) -> None:
        raw = (
            "1024|1735000000|/data/media/0/DCIM/Camera/IMG_1.jpg\n"
            "2048|1735000100|/data/media/0/Pictures/a.png\n"
            "badline\n"
            "50|1735000200|/data/media/0/../escape.jpg\n"
        )
        entries = am.parse_stat_lines(raw, "/data/media/0")
        self.assertEqual(len(entries), 2)
        mf = am.build_manifest("POCO X7 Pro", "rodin", "turbo-failsafe", ["DCIM/Camera", "Pictures"], entries, checksums=False)
        decoded = json.loads(json.dumps(mf))
        self.assertEqual(decoded["total_files"], 2)
        self.assertEqual(decoded["total_bytes"], 3072)
        self.assertEqual(decoded["entries"][0]["mtime"], 1735000000)

    def test_adb_devices_parser(self) -> None:
        out = (
            "List of devices attached\n"
            "ABC123\tdevice model:POCO_X7_Pro device:rodin\n"
            "XYZ\tunauthorized\n"
        )
        devs = am.parse_adb_devices(out)
        self.assertEqual(devs[0], ("ABC123", "device", "POCO X7 Pro"))
        self.assertEqual(devs[1][1], "unauthorized")

    def test_human_size(self) -> None:
        self.assertEqual(am.human_size(0), "0 B")
        self.assertEqual(am.human_size(1536), "1.5 KB")
        self.assertEqual(am.human_size(2 * 1024 * 1024), "2.0 MB")


if __name__ == "__main__":
    unittest.main()
