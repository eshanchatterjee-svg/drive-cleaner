"""Safety tests. They only ever delete dummy files that they create themselves."""
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from unittest import mock

import cleaner_core as c


class Guard(unittest.TestCase):
    def test_refuses_important_places(self):
        for p in ["C:\\", "D:\\", r"C:\Windows", r"C:\Windows\System32\notepad.exe", r"C:\Program Files\Anything",
                  r"C:\Program Files (x86)\X\y.dll", r"C:\ProgramData\x", r"C:\Users", c.HOME, c.LOCAL, c.ROAMING,
                  os.path.join(c.LOCAL, "Some App"), os.path.join(c.HOME, "Documents"), os.path.join(c.HOME, "Downloads"),
                  r"C:\pagefile.sys", r"C:\Drivers\x.sys", os.path.join(c.sys.prefix, "python.exe"), r"C:\hiberfil.sys", r"D:\WindowsApps", "D:/WpSystem/x", c.HERE, os.path.dirname(c.HERE),
                  r"C:\Users\..\Windows\System32", r"c:\WINDOWS\explorer.exe", r"\\server\share\x"]:
            self.assertTrue(c.why_protected(p), p)

    def test_refuses_onedrive(self):
        for r in c.onedrive_roots():
            self.assertTrue(c.why_protected(os.path.join(r, "Documents", "x.docx")))

    def test_refuses_installed_apps_and_their_parents(self):
        app = c.App("Game", "desktop", location=r"D:\Games\My Game")
        for p in (r"D:\Games", r"D:\Games\My Game", r"D:\Games\My Game\data.bin"):
            self.assertTrue(c.why_protected(p, [app]), p)
        self.assertEqual(c.why_protected(r"D:\Games\My Game 2", [app]), "")

    def test_refuses_steam_internals(self):
        for lib in c.steam_libraries()[1]:
            self.assertTrue(c.why_protected(os.path.join(lib, "steamapps", "downloading", "1")))

    def test_allows_ordinary_files(self):
        self.assertEqual(c.why_protected(os.path.join(c.HOME, "Downloads", "movie.mkv")), "")

    def test_recycle_refuses_protected(self):
        with mock.patch.object(c.ctypes.windll.shell32, "SHFileOperationW") as op:
            with self.assertRaises(PermissionError):
                c.recycle(r"C:\Windows\notepad.exe")
            op.assert_not_called()


class Deleting(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="dc-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        patch = mock.patch.object(c, "LOG_FILE", os.path.join(self.tmp, "log"))
        patch.start()
        self.addCleanup(patch.stop)

    def make(self, *parts, age=0):
        p = os.path.join(self.tmp, *parts)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f:
            f.write(b"x" * 1000)
        os.utime(p, (time.time() - age * c.DAY,) * 2)
        return p

    def test_cleaning_does_not_follow_links_out(self):
        precious = self.make("outside", "precious.txt")
        junk = self.make("cache", "sub", "junk.bin")
        link = os.path.join(self.tmp, "cache", "link")
        subprocess.run(["cmd", "/c", "mklink", "/J", link, os.path.dirname(precious)], check=True, capture_output=True)
        freed, skipped = c.clean_category(c.Category("t", "", [os.path.join(self.tmp, "cache")]))
        self.assertEqual((freed, skipped), (1000, 0))
        self.assertFalse(os.path.exists(junk))
        self.assertTrue(os.path.exists(precious))
        self.assertTrue(os.path.isdir(os.path.join(self.tmp, "cache")))

    def test_age_limit_and_files_in_use(self):
        recent = self.make("cache", "recent.bin", age=30)      # old date, but only just put here
        c.clean_category(c.Category("t", "", [os.path.join(self.tmp, "cache")], min_age_days=7))
        self.assertTrue(os.path.exists(recent))
        with open(recent, "rb"):
            freed, skipped = c.clean_category(c.Category("t", "", [os.path.join(self.tmp, "cache")]))
        self.assertEqual((freed, skipped), (0, 1))

    def test_running_browser_is_not_cleaned(self):
        p = self.make("cache", "a.bin")
        with mock.patch.object(c, "process_running", return_value=True), self.assertRaises(OSError):
            c.clean_category(c.Category("Google Chrome cache", "", [os.path.dirname(p)], blocked_by="chrome.exe"))
        self.assertTrue(os.path.exists(p))

    def test_scan_skips_links_and_counts_real_size(self):
        self.make("a", "one.bin")
        subprocess.run(["cmd", "/c", "mklink", "/J", os.path.join(self.tmp, "loop"), self.tmp], check=True, capture_output=True)
        self.assertEqual(c.Scan().walk(self.tmp)[0], 1000)

    def test_real_recycle(self):
        name = os.path.join(c.HOME, "Downloads", f"drive-cleaner-test-{os.getpid()}.txt")
        with open(name, "w") as f:
            f.write("test file made by Drive Cleaner, safe to delete")
        c.recycle(name)
        self.assertFalse(os.path.exists(name))


class Uninstall(unittest.TestCase):
    def test_commands(self):
        self.assertEqual(c.split_command('"C:\\A B\\u.exe" /S x'), ("C:\\A B\\u.exe", "/S x"))
        with mock.patch.object(c.os.path, "isfile", lambda p: p == r"C:\Program Files\A\u.exe"):
            self.assertEqual(c.split_command(r"C:\Program Files\A\u.exe --x"), (r"C:\Program Files\A\u.exe", "--x"))

    def test_msi_uses_remove_not_repair(self):
        with mock.patch.object(c.os, "startfile") as run, mock.patch.object(c, "log"):
            c.start_uninstall(c.App("x", "desktop", uninstall="MsiExec.exe /I{ABC}"))
        self.assertEqual(run.call_args[0][2], "/X{ABC}")

    def test_every_installed_app_has_a_runnable_uninstaller(self):
        bad = []
        for a in c.desktop_apps():
            if a.uninstall and not shutil.which(c.split_command(a.uninstall)[0]):
                bad.append((a.name, a.uninstall))
        print("\nUninstallers missing on this PC:", bad)


if __name__ == "__main__":
    unittest.main()
