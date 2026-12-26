"""Drive Cleaner engine: scanning, installed apps, usage dates, and guarded deletion.

Scanning is read-only. Everything that deletes goes through recycle() (Recycle Bin,
guarded by why_protected) or clean_category() (fixed list of cache folders).
"""
import codecs
import ctypes
import glob
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
import winreg
from ctypes import wintypes
from dataclasses import dataclass, field

HERE = os.path.dirname(os.path.abspath(__file__))
LOG_FILE = os.path.join(HERE, "deleted.log")
NO_WINDOW = 0x08000000
DAY = 86400
UNUSED_DAYS = 90
BIG_FILE = 200 * 1024 * 1024
CLOUD_ONLY = 0x1000 | 0x40000 | 0x400000  # offline / recall-on-open / recall-on-access


def env(name, default=""):
    return os.environ.get(name, default)


HOME = os.path.expanduser("~")
LOCAL = env("LOCALAPPDATA", os.path.join(HOME, "AppData", "Local"))
ROAMING = env("APPDATA", os.path.join(HOME, "AppData", "Roaming"))
WINDIR = env("SystemRoot", r"C:\Windows")
PROGRAM_DIRS = [p for p in {env("ProgramFiles"), env("ProgramFiles(x86)"), env("ProgramW6432")} if p]


def norm(path):
    path = path.strip().strip('"').replace("/", "\\")
    return os.path.normcase(os.path.normpath(path)) if path else ""


def inside(path, folder):
    """True if path is folder itself or anything below it."""
    path, folder = norm(path), norm(folder)
    return bool(folder) and (path == folder or path.startswith(folder.rstrip("\\") + "\\"))


def human(n):
    if n is None:
        return "Unknown"
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.1f} {unit}" if unit == "GB" else f"{n:.0f} {unit}"
        n /= 1024


def log(action, path, size=None):
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')}\t{action}\t{human(size)}\t{path}\n")


# ---------------------------------------------------------------- drive scan

_ondisk = ctypes.WinDLL("kernel32").GetCompressedFileSizeW
_ondisk.argtypes, _ondisk.restype = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD)], wintypes.DWORD


def size_on_disk(path, claimed):
    """Unfinished downloads and compressed files take less space than they claim."""
    high = wintypes.DWORD(0)
    low = _ondisk(path, ctypes.byref(high))
    real = (high.value << 32) + low
    return real if low != 0xFFFFFFFF and real < claimed else claimed


class Scan:
    def __init__(self):
        self.dirs = {}       # normalized folder -> (bytes, newest file time)
        self.big = []        # (bytes, mtime, path)
        self.files = 0
        self.denied = 0
        self.stop = False
        self.current = ""

    def walk(self, path):
        """Measure a folder tree. Links are not followed; cloud-only files count as 0."""
        total, newest, subdirs = 0, 0, []
        now = time.time()
        self.current = path
        try:
            with os.scandir(path) as entries:
                for e in entries:
                    try:
                        if e.is_symlink() or e.is_junction():
                            continue
                        if e.is_dir(follow_symlinks=False):
                            subdirs.append(e.path)
                            continue
                        st = e.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    self.files += 1
                    if st.st_file_attributes & CLOUD_ONLY:
                        continue
                    size = st.st_size
                    if st.st_file_attributes & 0xA00 and size > 1 << 20:    # sparse or compressed
                        size = size_on_disk(e.path, size)
                    total += size
                    if newest < st.st_mtime <= now:
                        newest = st.st_mtime
                    if size >= BIG_FILE:
                        self.big.append((size, st.st_mtime, e.path))
        except OSError:
            self.denied += 1
        for d in subdirs:
            if self.stop:
                break
            size, new = self.walk(d)
            total += size
            newest = max(newest, new)
        self.dirs[norm(path)] = (total, newest)
        return total, newest

    def measure(self, path):
        """Size of a folder, from the scan if we have it, otherwise measured now."""
        found = self.dirs.get(norm(path))
        if found and found[0]:
            return found
        return self.walk(path) if os.path.isdir(path) else (0, 0)


def drives():
    out = []
    for letter in "CDEFGHIJKLMNOPQRSTUVWXYZ":
        root = letter + ":\\"
        if ctypes.windll.kernel32.GetDriveTypeW(root) == 3:
            try:
                u = shutil.disk_usage(root)
            except OSError:
                continue
            out.append((root, u.total, u.free))
    return out


# ------------------------------------------------------------ installed apps

@dataclass
class App:
    name: str
    source: str                 # "desktop", "steam" or "store"
    publisher: str = ""
    location: str = ""
    size: int | None = None
    measured: bool = False      # False: the size is only what the installer claimed
    last_used: float = 0
    files_changed: float = 0
    installed: float = 0
    component: bool = False
    missing: bool = False       # still listed, but its folder is gone
    running: bool = False
    uninstall: str = ""
    reg: tuple | None = None    # (hive, key path, view flag)
    package: str = ""
    family: str = ""
    note: str = ""

    @property
    def drive(self):
        return self.location[:2].upper() if self.location[1:2] == ":" else ""

    @property
    def status(self):
        if self.component:
            return "component"
        if self.missing:
            return "missing"
        if self.running:
            return "used"
        if self.last_used:
            return "unused" if time.time() - self.last_used > UNUSED_DAYS * DAY else "used"
        if self.installed and time.time() - self.installed < 30 * DAY:
            return "new"
        return "norecord"


COMPONENT = re.compile(
    r"redistributable|\.net (host|runtime)|desktop runtime|webview2|graphics driver|physx|frameview|"
    r"gameinput|compatibility fix|epic online services|setup (configuration|wmi)|senetfilter|"
    r"vantage service|xbox service|python launcher|visual studio installer|video ?extension|"
    r"image ?extension|media ?extension", re.I)


def reg_values(key):
    out = {}
    for i in range(winreg.QueryInfoKey(key)[1]):
        name, value, _ = winreg.EnumValue(key, i)
        out[name] = value
    return out


UNINSTALL = r"Software\Microsoft\Windows\CurrentVersion\Uninstall"


def split_command(cmd):
    """Split an uninstall command into (exe, args), handling unquoted paths with spaces."""
    cmd = os.path.expandvars(cmd.strip())
    if cmd.startswith('"'):
        exe, _, args = cmd[1:].partition('"')
        return exe, args.strip()
    for m in re.finditer(r"\.exe(?=\s|$)", cmd, re.I):
        if os.path.isfile(cmd[:m.end()]):
            return cmd[:m.end()], cmd[m.end():].strip()
    exe, _, args = cmd.partition(" ")
    return exe, args.strip()


def guess_location(v):
    """Work out the install folder when the registry doesn't give one."""
    for raw in (v.get("DisplayIcon", ""), v.get("UninstallString", "")):
        if not isinstance(raw, str) or not raw:
            continue
        path = split_command(re.sub(r",-?\d+$", "", raw))[0]
        p = norm(path)
        if not os.path.isfile(path) or "package cache" in p or inside(p, WINDIR):
            continue
        for base in PROGRAM_DIRS + [os.path.join(LOCAL, "Programs")]:
            if inside(p, base):
                parts = p[len(norm(base)) + 1:].split("\\")
                shared = parts[0] in ("common files", "microsoft", "lenovo", "nvidia corporation", "installshield installation information")
                depth = 2 if shared else 1
                if len(parts) > depth and parts[0] not in ("common files", "installshield installation information"):
                    return os.path.join(base, *path[len(base) + 1:].replace("/", "\\").split("\\")[:depth])
    return ""


def desktop_apps():
    apps = []
    for hive, view in ((winreg.HKEY_LOCAL_MACHINE, winreg.KEY_WOW64_64KEY),
                       (winreg.HKEY_LOCAL_MACHINE, winreg.KEY_WOW64_32KEY),
                       (winreg.HKEY_CURRENT_USER, 0)):
        try:
            root = winreg.OpenKey(hive, UNINSTALL, 0, winreg.KEY_READ | view)
        except OSError:
            continue
        with root:
            for i in range(winreg.QueryInfoKey(root)[0]):
                sub = winreg.EnumKey(root, i)
                try:
                    with winreg.OpenKey(root, sub) as k:
                        v = reg_values(k)
                except OSError:
                    continue
                name = str(v.get("DisplayName", "")).strip()
                if not name or v.get("ParentKeyName"):
                    continue
                loc = str(v.get("InstallLocation") or "").strip().strip('"')
                loc = os.path.normpath(loc.replace("/", "\\")) if loc else guess_location(v)
                gone = len(loc) > 3 and loc[1:2] == ":" and not os.path.exists(loc)
                if loc and (not os.path.isdir(loc) or len(norm(loc)) <= 3):
                    loc = ""
                app = App(name=name, source="desktop", publisher=str(v.get("Publisher", "")), location=loc,
                          uninstall=str(v.get("UninstallString", "")), reg=(hive, UNINSTALL + "\\" + sub, view),
                          component=v.get("SystemComponent") == 1 or bool(COMPONENT.search(name)))
                if gone:
                    app.size, app.measured, app.missing = 0, True, True
                    app.note = f"Its folder no longer exists: {v.get('InstallLocation')}"
                elif v.get("EstimatedSize"):
                    app.size = int(v["EstimatedSize"]) * 1024
                try:
                    app.installed = time.mktime(time.strptime(str(v.get("InstallDate", "")), "%Y%m%d"))
                except ValueError:
                    pass
                m = re.search(r"steam://uninstall/(\d+)", app.uninstall)
                if m:
                    app.source, app.package = "steam", m.group(1)
                apps.append(app)
    return apps


def steam_libraries():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as k:
            steam = winreg.QueryValueEx(k, "SteamPath")[0].replace("/", "\\")
    except OSError:
        return "", []
    libs = {norm(steam): steam}
    try:
        with open(os.path.join(steam, "steamapps", "libraryfolders.vdf"), encoding="utf-8", errors="replace") as f:
            for p in re.findall(r'"path"\s+"([^"]+)"', f.read()):
                p = p.replace("\\\\", "\\")
                libs[norm(p)] = p
    except OSError:
        pass
    return steam, list(libs.values())


def add_steam(apps):
    """Fill in Steam last-played dates, and add games Windows doesn't list."""
    steam, libs = steam_libraries()
    known = {a.package: a for a in apps if a.source == "steam"}
    for lib in libs:
        for manifest in glob.glob(os.path.join(glob.escape(lib), "steamapps", "appmanifest_*.acf")):
            try:
                with open(manifest, encoding="utf-8", errors="replace") as f:
                    v = dict(re.findall(r'"(\w+)"\s+"([^"]*)"', f.read()))
            except OSError:
                continue
            appid = v.get("appid", "")
            app = known.get(appid)
            if not app:
                app = App(name=v.get("name", appid), source="steam", package=appid,
                          uninstall=f'"{os.path.join(steam, "steam.exe")}" steam://uninstall/{appid}',
                          component="redistributable" in v.get("name", "").lower())
                apps.append(app)
            loc = os.path.join(lib, "steamapps", "common", v.get("installdir", ""))
            if v.get("installdir") and os.path.isdir(loc):
                app.location = loc
            app.last_used = max(app.last_used, float(v.get("LastPlayed") or 0))
            app.reg = app.reg or ("file", manifest, 0)


def powershell(script, timeout=90):
    r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                        "[Console]::OutputEncoding=[Text.Encoding]::UTF8; " + script],
                       capture_output=True, timeout=timeout, creationflags=NO_WINDOW)
    return r.returncode, r.stdout.decode("utf-8", "replace"), r.stderr.decode("utf-8", "replace")


def ps_json(script):
    try:
        data = json.loads(powershell(script + " | ConvertTo-Json -Compress")[1] or "[]")
    except (ValueError, subprocess.SubprocessError):
        return []
    return data if isinstance(data, list) else [data]


def store_apps(start):
    """Store apps. Ones without a Start menu entry are treated as components."""
    names = {}
    for s in start:
        family, bang, _ = str(s.get("AppID", "")).partition("!")
        if bang:
            names.setdefault(family.lower(), s["Name"])
    out = []
    for p in ps_json("Get-AppxPackage | Where-Object { -not $_.IsFramework -and -not $_.NonRemovable -and "
                     "$_.SignatureKind -ne 'System' } | Select-Object Name,PackageFullName,PackageFamilyName,InstallLocation"):
        family = p["PackageFamilyName"]
        name = names.get(family.lower())
        out.append(App(name=name or p["Name"], source="store", location=p.get("InstallLocation") or "",
                       package=p["PackageFullName"], family=family, uninstall="store", publisher="Microsoft Store",
                       component=not name or bool(COMPONENT.search(p["Name"]))))
    return out


# --------------------------------------------------------------- last used

KNOWN = {
    "{6D809377-6AF0-444B-8957-A3773F02200E}": env("ProgramW6432", r"C:\Program Files"),
    "{7C5A40EF-A0FB-4BFC-874A-C0F2E0B9FA8E}": env("ProgramFiles(x86)", r"C:\Program Files (x86)"),
    "{F38BF404-1D43-42F2-9305-67DE0B28FC23}": WINDIR,
    "{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}": os.path.join(WINDIR, "System32"),
}


def launch_history():
    """[(what was launched, when)] from Windows' own launch records."""
    out = []
    base = r"Software\Microsoft\Windows\CurrentVersion\Explorer\UserAssist"
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, base) as root:
            for i in range(winreg.QueryInfoKey(root)[0]):
                try:
                    with winreg.OpenKey(root, winreg.EnumKey(root, i) + r"\Count") as k:
                        for name, data in reg_values(k).items():
                            if not isinstance(data, bytes) or len(data) < 68:
                                continue
                            ft = int.from_bytes(data[60:68], "little")
                            if ft:
                                what = codecs.decode(name, "rot13")
                                for guid, folder in KNOWN.items():
                                    what = what.replace(guid, folder)
                                out.append((what, ft / 1e7 - 11644473600))
                except OSError:
                    continue
    except OSError:
        pass
    # Background Activity Moderator: also catches games started by a launcher. Often admin-only.
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Services\bam\State\UserSettings") as root:
            for i in range(winreg.QueryInfoKey(root)[0]):
                try:
                    with winreg.OpenKey(root, winreg.EnumKey(root, i)) as k:
                        for name, data in reg_values(k).items():
                            if isinstance(data, bytes) and len(data) >= 8:
                                ft = int.from_bytes(data[:8], "little")
                                m = re.match(r"\\Device\\HarddiskVolume\d+(\\.*)", name)
                                if ft:
                                    out.append((("?:" + m.group(1)) if m else name, ft / 1e7 - 11644473600))
                except OSError:
                    continue
    except OSError:
        pass
    return out


def plain(s):
    s = re.sub(r"\(.*?\)|\b\d+(\.\d+)+\b|\b(x64|x86|64-bit|64bit)\b", "", s.lower())
    return re.sub(r"[^a-z0-9]", "", s)


def add_usage(apps, start):
    history = launch_history()
    running = [p for p in ps_json("Get-Process | Where-Object Path | Select-Object -ExpandProperty Path -Unique "
                                  "| ForEach-Object { @{P=$_} }") if p.get("P")]
    running = [norm(p["P"]) for p in running]
    start_names = {str(s.get("AppID", "")).lower(): plain(s["Name"]) for s in start}
    prepared = []
    for what, when in history:
        low = what.lower()
        stem = plain(os.path.splitext(os.path.basename(low))[0]) if low.endswith(".lnk") else ""
        prepared.append((low, norm(low), stem, start_names.get(low, ""), when))
    for a in apps:
        loc, name = norm(a.location), plain(a.name)
        # A folder shared by a launcher and its games would credit the wrong app.
        nested = [norm(o.location) for o in apps if o is not a and o.location and loc
                  and norm(o.location) != loc and inside(o.location, loc)]
        for low, path, stem, start_name, when in prepared:
            hit = bool(name) and name in (stem, start_name)
            if a.family:
                hit = hit or low.startswith(a.family.lower() + "!")
            elif loc:
                p = loc[:1] + path[1:] if path.startswith("?") else path
                hit = hit or (inside(p, loc) and not any(inside(p, n) for n in nested)
                              and "unins" not in os.path.basename(p))
            if hit and when <= time.time():
                a.last_used = max(a.last_used, when)
        if loc:
            a.running = any(inside(p, loc) and not any(inside(p, n) for n in nested) for p in running)


def collect_apps(scan):
    start = ps_json("Get-StartApps | Select-Object Name,AppID")
    apps = desktop_apps()
    add_steam(apps)
    apps += store_apps(start)
    unique = {}
    for a in apps:
        unique.setdefault((a.name, a.source, norm(a.location), a.uninstall if a.source != "store" else a.package), a)
    apps = list(unique.values())
    add_usage(apps, start)
    by_location = {}
    for a in apps:
        if a.location:
            size, newest = scan.measure(a.location)
            if size:
                a.size, a.measured, a.files_changed = size, True, newest
                by_location.setdefault(norm(a.location), []).append(a)
        if a.family:
            data = os.path.join(LOCAL, "Packages", a.family)
            if os.path.isdir(data):
                a.size = (a.size or 0) + scan.measure(data)[0]
    # Don't count a game twice when it sits inside its launcher's folder.
    for loc, group in by_location.items():
        children = [c for c in by_location if c != loc and inside(c, loc)]
        top = [c for c in children if not any(c != d and inside(c, d) for d in children)]
        for a in group:
            a.size -= sum(scan.measure(c)[0] for c in top)
            if len(group) > 1:
                a.note = "Shares its folder with " + ", ".join(o.name for o in group if o is not a)
    apps.sort(key=lambda a: a.size or 0, reverse=True)
    return apps


def still_installed(app):
    if app.source == "store":
        out = ps_json("Get-AppxPackage | Where-Object PackageFullName -eq '" + app.package.replace("'", "''") +
                      "' | Select-Object Name")
        return bool(out)
    hive, path, view = app.reg
    if hive == "file":
        return os.path.exists(path)
    try:
        winreg.OpenKey(hive, path, 0, winreg.KEY_READ | view).Close()
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return True


def start_uninstall(app):
    """Start the app's own uninstaller. Windows asks for admin rights if it needs them."""
    log("uninstall started", app.name, app.size)
    if app.source == "store":
        code, _, err = powershell("Remove-AppxPackage -Package '" + app.package.replace("'", "''") +
                                  "' -ErrorAction Stop", timeout=300)
        if code:
            raise OSError(err.strip().splitlines()[0] if err.strip() else "Windows refused to remove it.")
        return
    exe, args = split_command(app.uninstall)
    if os.path.basename(exe).lower() in ("msiexec.exe", "msiexec"):
        args = re.sub(r"/I\s*(?=\{)", "/X", args, flags=re.I)  # /I would open repair/modify instead
    cwd = os.path.dirname(exe)
    os.startfile(exe, "open", args, cwd if os.path.isdir(cwd) else WINDIR)


# ----------------------------------------------------------- safety guard

def onedrive_roots():
    roots = {env(v) for v in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial")}
    roots |= set(glob.glob(os.path.join(glob.escape(HOME), "OneDrive*")))
    return [r for r in roots if r]


PERSONAL = [HOME] + [os.path.join(HOME, d) for d in
                     ("Desktop", "Documents", "Downloads", "Pictures", "Music", "Videos", "Saved Games")]


def why_protected(path, apps=()):
    """Reason this path must not be deleted, or '' if the user may recycle it."""
    try:
        p = norm(os.path.realpath(path))
    except OSError:
        return "Locked by Windows"
    if len(p) <= 3 or p.startswith("\\\\"):
        return "Whole drive or network path"
    if p.count("\\") == 1 and os.path.basename(p) in ("pagefile.sys", "hiberfil.sys", "swapfile.sys", "dumpstack.log.tmp"):
        return "Windows system file"
    parts = p.split("\\")
    if parts[1] in ("windows", "$recycle.bin", "system volume information", "recovery", "boot", "$windows.~bt",
                    "windowsapps", "wpsystem", "programdata", "windows.old", "drivers", "$sysreset", "perflogs",
                    "msocache"):
        return "Belongs to Windows"
    if parts[1] in ("program files", "program files (x86)"):
        return "Program folder"
    if inside(p, os.path.join(HOME, "AppData")) or "appdata" in parts:
        return "App data"
    if any(inside(p, r) for r in onedrive_roots()):
        return "Synced with OneDrive"
    keep = PERSONAL + onedrive_roots() + PROGRAM_DIRS + [WINDIR, HERE, sys.prefix]
    if any(inside(k, p) for k in keep):
        return "Contains important folders"
    if inside(p, sys.prefix):
        return "Part of Python, which runs this app"
    if inside(p, HERE):
        return "This app"
    for lib in steam_libraries()[1]:
        if inside(p, os.path.join(lib, "steamapps")) or inside(lib, p):
            if not inside(p, os.path.join(lib, "steamapps", "common")):
                return "Managed by Steam"
    for a in apps:
        if a.location and (inside(p, a.location) or inside(a.location, p)):
            return f"Part of {a.name}"
    return ""


class SHFILEOPSTRUCT(ctypes.Structure):
    _fields_ = [("hwnd", wintypes.HWND), ("wFunc", wintypes.UINT), ("pFrom", wintypes.LPCWSTR),
                ("pTo", wintypes.LPCWSTR), ("fFlags", ctypes.c_ushort), ("fAnyOperationsAborted", wintypes.BOOL),
                ("hNameMappings", ctypes.c_void_p), ("lpszProgressTitle", wintypes.LPCWSTR)]


def recycle(path, apps=(), size=None, hwnd=None):
    """Send one file or folder to the Recycle Bin. Windows warns if it would not fit."""
    reason = why_protected(path, apps)
    if reason:
        raise PermissionError(f"Protected: {reason}")
    if not os.path.lexists(path):
        raise FileNotFoundError(path)
    # DELETE; ALLOWUNDO | NOCONFIRMATION | WANTNUKEWARNING (ask before anything permanent)
    op = SHFILEOPSTRUCT(hwnd, 3, os.path.abspath(path) + "\0", None, 0x40 | 0x10 | 0x4000, False, None, None)
    code = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
    if code or op.fAnyOperationsAborted or os.path.lexists(path):
        raise OSError("Cancelled, or the file is in use")
    log("recycled", path, size)


# ----------------------------------------------------------------- cleanup

@dataclass
class Category:
    name: str
    detail: str
    roots: list = field(default_factory=list)
    min_age_days: float = 0
    blocked_by: str = ""        # process that must be closed first
    checked: bool = True
    size: int = 0
    count: int = 0
    recycle_bin: bool = False


def is_link(path):
    try:
        st = os.lstat(path)
    except OSError:
        return True
    return stat.S_ISLNK(st.st_mode) or os.path.isjunction(path)


def browser_caches(user_data):
    out = []
    for profile in glob.glob(os.path.join(glob.escape(user_data), "*")):
        for c in ("Cache", "Code Cache", "GPUCache"):
            p = os.path.join(profile, c)
            if os.path.isdir(p):
                out.append(p)
    return out


def categories():
    j = os.path.join
    cats = [
        Category("Temporary files", "Left behind by apps, older than 7 days", [j(LOCAL, "Temp")], 7),
        Category("Google Chrome cache", "Copies of web pages. Keeps logins, history and passwords",
                 browser_caches(j(LOCAL, "Google", "Chrome", "User Data")), 0, "chrome.exe"),
        Category("Microsoft Edge cache", "Copies of web pages. Keeps logins, history and passwords",
                 browser_caches(j(LOCAL, "Microsoft", "Edge", "User Data")), 0, "msedge.exe"),
        Category("Discord cache", "Images and videos Discord can download again",
                 [j(ROAMING, "discord", c) for c in ("Cache", "Code Cache", "GPUCache")], 0, "discord.exe"),
        Category("Crash reports", "Saved when an app crashed", [j(LOCAL, "CrashDumps")]),
        Category("Graphics shader cache", "Games rebuild it, so the first launch may be slower",
                 [j(LOCAL, "NVIDIA", "DXCache"), j(LOCAL, "NVIDIA", "GLCache"), j(LOCAL, "D3DSCache"),
                  j(LOCAL, "AMD", "DxCache")], checked=False),
        Category("Developer download cache", "pip and npm downloads, fetched again when needed",
                 [j(LOCAL, "pip", "cache"), j(LOCAL, "npm-cache")], checked=False),
    ]
    for c in cats:
        c.roots = [r for r in c.roots if os.path.isdir(r) and not is_link(r)]
    return cats


def old_files(cat):
    cutoff = time.time() - cat.min_age_days * DAY
    for root in cat.roots:
        for folder, dirs, files in os.walk(root, topdown=True):
            dirs[:] = [d for d in dirs if not is_link(os.path.join(folder, d))]
            for name in files:
                p = os.path.join(folder, name)
                try:
                    st = os.lstat(p)
                except OSError:
                    continue
                if stat.S_ISLNK(st.st_mode):
                    continue
                if cat.min_age_days and max(st.st_mtime, st.st_ctime) > cutoff:
                    continue
                yield p, st.st_size


class SHQUERYRBINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("i64Size", ctypes.c_longlong), ("i64NumItems", ctypes.c_longlong)]


def measure_categories():
    cats = categories()
    for c in cats:
        for _, size in old_files(c):
            c.size += size
            c.count += 1
    info = SHQUERYRBINFO(ctypes.sizeof(SHQUERYRBINFO), 0, 0)
    ctypes.windll.shell32.SHQueryRecycleBinW(None, ctypes.byref(info))
    cats.append(Category("Recycle Bin", "Files you deleted earlier. Emptying it can't be undone",
                         size=info.i64Size, count=info.i64NumItems, checked=False, recycle_bin=True))
    return cats


def process_running(exe):
    out = subprocess.run(["tasklist", "/FI", f"IMAGENAME eq {exe}", "/NH", "/FO", "CSV"],
                         capture_output=True, text=True, errors="replace", creationflags=NO_WINDOW).stdout
    return exe.lower() in out.lower()


def clean_category(cat):
    """Permanently delete a cache category. Returns (bytes freed, files skipped)."""
    if cat.recycle_bin:
        code = ctypes.windll.shell32.SHEmptyRecycleBinW(None, None, 0x1 | 0x4)
        if code:
            raise OSError("Windows couldn't empty the Recycle Bin")
        log("emptied", "Recycle Bin", cat.size)
        return cat.size, 0
    if cat.blocked_by and process_running(cat.blocked_by):
        raise OSError(f"Close {cat.name.removesuffix(' cache')} first")
    freed = skipped = 0
    for path, size in list(old_files(cat)):
        try:
            os.remove(path)
            freed += size
        except OSError:
            skipped += 1        # in use, leave it
    for root in cat.roots:
        cutoff = time.time() - cat.min_age_days * DAY
        folders = []
        for folder, dirs, _ in os.walk(root):
            dirs[:] = [d for d in dirs if not is_link(os.path.join(folder, d))]
            folders += [os.path.join(folder, d) for d in dirs]
        for d in reversed(folders):
            try:
                if not cat.min_age_days or os.lstat(d).st_ctime < cutoff:
                    os.rmdir(d)     # only succeeds when empty
            except OSError:
                pass
    log("cleaned", cat.name, freed)
    return freed, skipped


# ---------------------------------------------------------------- leftovers

def leftovers(scan, apps):
    """Program and game folders that no installed app claims: (size, newest, path)."""
    parents = list(PROGRAM_DIRS)
    for root, _, _ in drives():
        parents += [root + d for d in ("Games", "Program Files", "Program Files (x86)")]
        if norm(root) != norm(WINDIR[:3]):
            parents.append(root)
    for lib in steam_libraries()[1] + [r + "SteamLibrary" for r, _, _ in drives()]:
        parents.append(os.path.join(lib, "steamapps", "common"))
    skip = {"games", "program files", "program files (x86)", "programdata", "$recycle.bin", "steamlibrary",
            "system volume information", "windowsapps", "wpsystem", "common files", "modifiablewindowsapps"}
    claimed = [norm(a.location) for a in apps if a.location]
    steam = [norm(p) for p in steam_libraries()[1]]
    out, seen = [], set()
    for parent in parents:
        try:
            entries = list(os.scandir(parent))
        except OSError:
            continue
        for e in entries:
            p = norm(e.path)
            if p in seen or not e.is_dir(follow_symlinks=False) or e.is_junction() or e.name.lower() in skip:
                continue
            seen.add(p)
            if e.name.lower().startswith("windows") or any(inside(c, p) or inside(p, c) for c in claimed + steam):
                continue
            size, newest = scan.dirs.get(p, (0, 0))
            if size > 20 * 1024 * 1024:
                out.append((size, newest, e.path))
    return sorted(out, reverse=True)


def full_scan(scan, progress=lambda text: None):
    for root, _, _ in drives():
        progress(f"Measuring {root[:2]}")
        scan.walk(root)
        if scan.stop:
            return None
    progress("Reading installed apps")
    apps = collect_apps(scan)
    progress("Checking what can be cleaned")
    cats = measure_categories()
    left = leftovers(scan, apps)
    # Store packages can be measured twice, so keep each large file once.
    scan.big = sorted({norm(b[2]): b for b in scan.big}.values(), reverse=True)
    return apps, cats, left
