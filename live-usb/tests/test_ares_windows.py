"""Pruebas de ares-windows (solo biblioteca estándar).

    python3 -m unittest discover -s live-usb/tests
"""

import importlib.machinery
import importlib.util
import json
import sys

sys.dont_write_bytecode = True
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "config/includes.chroot/usr/lib/ares/ares-windows"
loader = importlib.machinery.SourceFileLoader("ares_windows", str(SCRIPT))
spec = importlib.util.spec_from_loader("ares_windows", loader)
aw = importlib.util.module_from_spec(spec)
sys.modules["ares_windows"] = aw
loader.exec_module(aw)

LSBLK = {
    "blockdevices": [
        {"name": "nvme0n1", "path": "/dev/nvme0n1", "type": "disk", "fstype": None,
         "size": 512110190592, "mountpoints": [None], "model": "Samsung SSD 980 ",
         "rm": False, "tran": "nvme", "children": [
             {"name": "nvme0n1p1", "path": "/dev/nvme0n1p1", "type": "part", "fstype": "vfat",
              "label": "SYSTEM", "size": 272629760, "mountpoints": [None],
              "parttypename": "EFI System"},
             {"name": "nvme0n1p2", "path": "/dev/nvme0n1p2", "type": "part", "fstype": None,
              "size": 16777216, "mountpoints": [None], "parttypename": "Microsoft reserved"},
             {"name": "nvme0n1p3", "path": "/dev/nvme0n1p3", "type": "part",
              "fstype": "BitLocker", "size": 510000000000, "mountpoints": [None],
              "parttypename": "Microsoft basic data"},
             {"name": "nvme0n1p4", "path": "/dev/nvme0n1p4", "type": "part", "fstype": "ntfs",
              "label": "WinRE", "size": 1000000000, "mountpoints": [None],
              "parttypename": "Windows recovery environment"},
         ]},
        {"name": "sda", "path": "/dev/sda", "type": "disk", "fstype": "iso9660",
         "label": "ARES_USB", "size": 16000000000, "mountpoints": ["/run/live/medium"],
         "model": "USB Flash", "rm": True, "children": []},
    ]
}


class ParseTest(unittest.TestCase):
    def test_kinds_and_parent_disk(self):
        parts = {p.name: p for p in aw.parse_lsblk(json.dumps(LSBLK))}
        self.assertEqual(parts["nvme0n1p1"].kind, "efi")
        self.assertEqual(parts["nvme0n1p2"].kind, "reservada")
        self.assertEqual(parts["nvme0n1p3"].kind, "bitlocker")
        self.assertEqual(parts["nvme0n1p4"].kind, "ntfs")
        self.assertEqual(parts["nvme0n1p3"].disk, "/dev/nvme0n1")
        self.assertEqual(parts["nvme0n1p3"].disk_model, "Samsung SSD 980")
        self.assertTrue(parts["sda"].is_live_usb)
        self.assertEqual(parts["nvme0n1p1"].mountpoints, [])

    def test_old_lsblk_mountpoint_field(self):
        data = {"blockdevices": [{"name": "sdb1", "type": "part", "fstype": "ntfs",
                                  "size": "100", "mountpoint": "/media/x"}]}
        part = aw.parse_lsblk(json.dumps(data))[0]
        self.assertEqual(part.mountpoints, ["/media/x"])
        self.assertEqual(part.path, "/dev/sdb1")


class InspectTest(unittest.TestCase):
    def test_windows_tree(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "Windows/System32").mkdir(parents=True)
            for user in ("Ana", "Public", "Default", "Luis"):
                (root / "Users" / user).mkdir(parents=True)
            (root / "hiberfil.sys").write_bytes(b"")
            info = aw.inspect_windows(root)
            self.assertTrue(info.is_windows)
            self.assertTrue(info.hibernation)
            self.assertEqual(info.users, ["Ana", "Luis"])

    def test_data_partition(self):
        with tempfile.TemporaryDirectory() as tmp:
            info = aw.inspect_windows(Path(tmp))
            self.assertFalse(info.is_windows)
            self.assertEqual(info.users, [])


class BackupCheckTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.wroot = base / "windows"
        self.src = self.wroot / "nvme0n1p3/Users/Ana"
        self.src.mkdir(parents=True)
        self.dst = base / "media/respaldo"
        self.dst.mkdir(parents=True)

    def tearDown(self):
        self.tmp.cleanup()

    def test_ok(self):
        self.assertIsNone(aw.check_backup(self.src, self.dst, self.wroot))

    def test_source_outside_windows(self):
        self.assertIn("dentro de", aw.check_backup(self.dst, self.dst / "x", self.wroot))

    def test_destination_on_windows(self):
        error = aw.check_backup(self.src, self.wroot / "nvme0n1p3", self.wroot)
        self.assertIn("disco de Windows", error)

    def test_missing_destination(self):
        self.assertIn("no existe", aw.check_backup(self.src, self.dst / "nada", self.wroot))

    def test_missing_source(self):
        self.assertIn("No existe", aw.check_backup(self.src / "nada", self.dst, self.wroot))

    def test_tree_size(self):
        (self.src / "a.txt").write_bytes(b"x" * 1000)
        (self.src / "sub").mkdir()
        (self.src / "sub/b.txt").write_bytes(b"y" * 24)
        self.assertEqual(aw.tree_size(self.src), 1024)


class CliTest(unittest.TestCase):
    def test_help(self):
        with self.assertRaises(SystemExit) as cm:
            aw.main(["--help"])
        self.assertEqual(cm.exception.code, 0)


if __name__ == "__main__":
    unittest.main()
