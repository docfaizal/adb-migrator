import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from migrator.adb_transport import ID_STDIN, encode_v2_packet, parse_adb_devices
from migrator.engine import chunk_entries, parse_stat_entries
from migrator.naming import human_size, is_safe_relative, sh_quote, to_windows_rel
from migrator.state import ResumeState, build_manifest


class AdbMigratorV2Tests(unittest.TestCase):
    def test_sh_quote(self) -> None:
        self.assertEqual(sh_quote("DCIM/Camera"), "'DCIM/Camera'")
        self.assertEqual(sh_quote("Bob's Pics"), "'Bob'\\''s Pics'")

    def test_safe_relative_and_windows_mapping(self) -> None:
        self.assertTrue(is_safe_relative("DCIM/Camera/IMG_001.jpg"))
        self.assertFalse(is_safe_relative("../secret"))
        self.assertFalse(is_safe_relative("C:/Windows/win.ini"))
        seen = {}
        mapped1 = to_windows_rel("Download/a:b?.txt", seen)
        self.assertNotIn(":", mapped1)
        self.assertNotIn("?", mapped1)
        # Case collision resolution on Windows
        c1 = to_windows_rel("Pictures/Photo.JPG", seen)
        c2 = to_windows_rel("Pictures/photo.jpg", seen)
        self.assertNotEqual(c1.lower(), c2.lower())

    def test_v2_packet_encoding(self) -> None:
        pkt = encode_v2_packet(ID_STDIN, b"hello")
        self.assertEqual(pkt[0], ID_STDIN)
        self.assertEqual(int.from_bytes(pkt[1:5], "little"), 5)
        self.assertEqual(pkt[5:], b"hello")

    def test_parse_stat_and_chunking(self) -> None:
        raw = (
            "1024|1735000000|/data/media/0/DCIM/a.jpg\n"
            "2048|1735000100|/data/media/0/Pictures/b.png\n"
            "99|1735000200|/data/media/0/../escape.jpg\n"
        )
        entries = parse_stat_entries(raw, "/data/media/0")
        self.assertEqual(len(entries), 2)
        chunks = chunk_entries(entries, max_bytes=2500)
        self.assertEqual(len(chunks), 2)
        mf = build_manifest("POCO X7 Pro", "rodin", "tar-stream-v2", ["DCIM", "Pictures"], entries)
        self.assertEqual(mf["version"], 2)
        self.assertEqual(mf["total_bytes"], 3072)

    def test_resume_state_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            f = root / "a.jpg"
            f.write_bytes(b"12345")
            st_path = root / ".migrator-state.json"
            st = ResumeState(st_path)
            st.mark_done("DCIM/a.jpg", "DCIM/a.jpg", 5, 1735000000, sha256="abc")
            st.flush()
            st2 = ResumeState(st_path)
            self.assertTrue(st2.is_done("DCIM/a.jpg", 5, 1735000000, f))
            self.assertFalse(st2.is_done("DCIM/a.jpg", 9, 1735000000, f))

    def test_adb_devices_and_sizes(self) -> None:
        out = "List of devices attached\nABC123\tdevice model:POCO_X7_Pro device:rodin\n"
        devs = parse_adb_devices(out)
        self.assertEqual(devs[0], ("ABC123", "device", "POCO X7 Pro"))
        self.assertEqual(human_size(1024 * 1024), "1.0 MB")


if __name__ == "__main__":
    unittest.main()
