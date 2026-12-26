import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from migrator.adb_transport import ID_STDIN, encode_v2_packet, parse_adb_devices
from migrator.engine import fast_local_dir_stats, list_local_backup_folders
from migrator.fzf_picker import list_candidate_local_dirs
from migrator.naming import human_size, is_safe_relative, sh_quote, to_windows_rel


class AdbMigratorV4Tests(unittest.TestCase):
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

    def test_fast_local_dir_stats_and_backup_listing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            (p / "Telegram").mkdir()
            (p / "Telegram" / "a.bin").write_bytes(b"x" * 100)
            (p / "Android" / "media" / "com.whatsapp").mkdir(parents=True)
            (p / "Android" / "media" / "com.whatsapp" / "b.jpg").write_bytes(b"y" * 250)
            fc, sz = fast_local_dir_stats(p)
            self.assertEqual((fc, sz), (2, 350))
            listed = list_local_backup_folders(p)
            rels = {r[0] for r in listed}
            self.assertIn("Telegram", rels)
            self.assertIn("Android/media/com.whatsapp", rels)
            # fzf candidate scan finds nested dirs cleanly
            cands = list_candidate_local_dirs([p], max_depth=2)
            self.assertTrue(any(c.endswith("Telegram") for c in cands))

    def test_adb_devices_and_sizes(self) -> None:
        out = "List of devices attached\nABC123\tdevice model:POCO_X7_Pro device:rodin\n"
        self.assertEqual(parse_adb_devices(out)[0], ("ABC123", "device", "POCO X7 Pro"))
        self.assertEqual(human_size(1024 * 1024), "1.0 MB")


if __name__ == "__main__":
    unittest.main()
