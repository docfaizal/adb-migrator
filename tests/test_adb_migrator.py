import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from migrator.adb_transport import ID_STDIN, encode_v2_packet, parse_adb_devices
from migrator.engine import fast_local_dir_bytes, parse_stat_entries
from migrator.naming import human_size, is_safe_relative, sh_quote, to_windows_rel
from migrator.state import build_manifest


class AdbMigratorV3Tests(unittest.TestCase):
    def test_sh_quote(self) -> None:
        self.assertEqual(sh_quote("DCIM/Camera"), "'DCIM/Camera'")
        self.assertEqual(sh_quote("Bob's Pics"), "'Bob'\\''s Pics'")

    def test_safe_relative_and_windows_mapping(self) -> None:
        self.assertTrue(is_safe_relative("DCIM/Camera/IMG_001.jpg"))
        self.assertFalse(is_safe_relative("../secret"))
        self.assertFalse(is_safe_relative("C:/Windows/win.ini"))
        seen = {}
        mapped = to_windows_rel("Download/a:b?.txt", seen)
        self.assertNotIn(":", mapped)
        self.assertNotIn("?", mapped)

    def test_v2_packet_encoding(self) -> None:
        pkt = encode_v2_packet(ID_STDIN, b"hello")
        self.assertEqual(pkt[0], ID_STDIN)
        self.assertEqual(int.from_bytes(pkt[1:5], "little"), 5)
        self.assertEqual(pkt[5:], b"hello")

    def test_parse_stat_and_manifest(self) -> None:
        raw = (
            "1024|1735000000|/data/media/0/DCIM/a.jpg\n"
            "2048|1735000100|/data/media/0/Pictures/b.png\n"
            "99|1735000200|/data/media/0/../escape.jpg\n"
        )
        entries = parse_stat_entries(raw, "/data/media/0")
        self.assertEqual(len(entries), 2)
        mf = build_manifest("POCO X7 Pro", "rodin", "native-adb-pull-a", ["DCIM", "Pictures"], entries)
        self.assertEqual(mf["total_bytes"], 3072)

    def test_fast_local_dir_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            (p / "sub").mkdir()
            (p / "a.bin").write_bytes(b"x" * 100)
            (p / "sub" / "b.bin").write_bytes(b"y" * 250)
            self.assertEqual(fast_local_dir_bytes(p), 350)

    def test_adb_devices_and_sizes(self) -> None:
        out = "List of devices attached\nABC123\tdevice model:POCO_X7_Pro device:rodin\n"
        devs = parse_adb_devices(out)
        self.assertEqual(devs[0], ("ABC123", "device", "POCO X7 Pro"))
        self.assertEqual(human_size(1024 * 1024), "1.0 MB")


if __name__ == "__main__":
    unittest.main()
