"""Drive Cleaner window. Double-click to run."""
import ctypes
import os
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cleaner_core as core
from cleaner_core import human

BG, PANEL, LINE, TEXT, MUTED = "#16191d", "#1f242a", "#323a43", "#e8ebee", "#9aa5b1"
ACCENT, WARN, DANGER = "#4cc2a0", "#e8b04a", "#e5675f"

STATUS = {
    "unused": "Not used in 90+ days",
    "norecord": "No record of use",
    "missing": "Files already gone",
    "used": "Used recently",
    "new": "Recently installed",
    "component": "Needed by other software",
}
FILTERS = ["All apps", "Not used in 90+ days", "No record of use", "Games on Steam", "Include system parts"]


def date(t):
    return time.strftime("%d %b %Y", time.localtime(t)) if t else ""


class Table(ttk.Frame):
    """A sortable list. Rows map an id to the object behind them."""

    def __init__(self, parent, columns, select="browse"):
        super().__init__(parent)
        self.objects, self.keys, self.sorting = {}, {}, None
        self.tree = ttk.Treeview(self, columns=[c[0] for c in columns], show="headings", selectmode=select)
        for name, width, anchor in columns:
            self.tree.heading(name, text=name, anchor=anchor, command=lambda n=name: self.sort(n))
            self.tree.column(name, width=width, anchor=anchor, stretch=width >= 200)
        bar = ttk.Scrollbar(self, command=self.tree.yview)
        self.tree.configure(yscrollcommand=bar.set)
        bar.pack(side="right", fill="y")
        self.tree.pack(side="left", fill="both", expand=True)
        for tag, color in (("unused", WARN), ("missing", WARN), ("muted", MUTED), ("ok", TEXT)):
            self.tree.tag_configure(tag, foreground=color)

    def clear(self):
        self.tree.delete(*self.tree.get_children())
        self.objects.clear()
        self.keys.clear()

    def add(self, obj, values, keys, tag="ok"):
        row = self.tree.insert("", "end", values=values, tags=(tag,))
        self.objects[row], self.keys[row] = obj, keys

    def selected(self):
        return [self.objects[r] for r in self.tree.selection() if r in self.objects]

    def sort(self, column):
        i = list(self.tree["columns"]).index(column)
        reverse = not self.sorting[1] if self.sorting and self.sorting[0] == i else not isinstance(
            next(iter(self.keys.values()), [""] * 9)[i], str)
        self.sorting = (i, reverse)
        self.apply_sort()

    def apply_sort(self):
        if self.sorting:
            i, reverse = self.sorting
            for n, row in enumerate(sorted(self.keys, key=lambda r: self.keys[r][i], reverse=reverse)):
                self.tree.move(row, "", n)


class Window:
    def __init__(self, root):
        self.root = root
        self.scan = None
        self.apps, self.cats, self.left = [], [], []
        self.busy = False
        self.jobs = queue.Queue()
        self.scale = root.winfo_fpixels("1i") / 96
        root.title("Drive Cleaner")
        root.configure(bg=BG)
        root.geometry(f"{self.px(1120)}x{self.px(740)}")
        root.minsize(self.px(900), self.px(560))
        self.style()
        self.build()
        self.draw_drives()
        root.after(80, self.pump)

    def px(self, n):
        return round(n * self.scale)

    # ---- look

    def style(self):
        s = ttk.Style(self.root)
        s.theme_use("clam")
        base = ("Segoe UI", 10)
        s.configure(".", background=BG, foreground=TEXT, font=base, bordercolor=LINE, lightcolor=PANEL,
                    darkcolor=PANEL, troughcolor=BG, focuscolor=ACCENT)
        s.configure("Muted.TLabel", foreground=MUTED)
        s.configure("Title.TLabel", font=("Segoe UI Semibold", 17))
        s.configure("TNotebook", background=BG, borderwidth=0, tabmargins=0)
        s.configure("TNotebook.Tab", background=BG, foreground=MUTED, padding=(self.px(14), self.px(8)), borderwidth=0)
        s.map("TNotebook.Tab", background=[("selected", PANEL)], foreground=[("selected", TEXT)],
              padding=[("selected", (self.px(14), self.px(8)))])
        s.configure("Treeview", background=PANEL, fieldbackground=PANEL, foreground=TEXT, borderwidth=0,
                    rowheight=self.px(30))
        s.map("Treeview", background=[("selected", "#2f4a48")], foreground=[("selected", TEXT)])
        s.configure("Treeview.Heading", background=BG, foreground=MUTED, relief="flat", padding=self.px(6))
        s.map("Treeview.Heading", background=[("active", LINE)])
        for name, color, ink in (("TButton", LINE, TEXT), ("Go.TButton", ACCENT, "#0d1a16"),
                                 ("Danger.TButton", DANGER, "#1c0b0a")):
            s.configure(name, background=color, foreground=ink, borderwidth=0, padding=(self.px(14), self.px(7)))
            s.map(name, background=[("disabled", PANEL), ("active", color)], foreground=[("disabled", MUTED)])
        s.configure("TEntry", fieldbackground=PANEL, foreground=TEXT, insertcolor=TEXT, padding=self.px(6))
        s.configure("TCombobox", fieldbackground=PANEL, background=LINE, foreground=TEXT, arrowcolor=TEXT,
                    padding=self.px(6))
        s.map("TCombobox", fieldbackground=[("readonly", PANEL)], foreground=[("readonly", TEXT)],
              selectbackground=[("readonly", PANEL)], selectforeground=[("readonly", TEXT)])
        for k, v in (("background", PANEL), ("foreground", TEXT), ("selectBackground", "#2f4a48"),
                     ("selectForeground", TEXT)):
            self.root.option_add("*TCombobox*Listbox." + k, v)
        s.configure("TScrollbar", background=LINE, arrowcolor=MUTED, borderwidth=0)
        s.map("TScrollbar", background=[("disabled", PANEL)], arrowcolor=[("disabled", PANEL)])
        s.configure("TCheckbutton", background=PANEL, foreground=TEXT, indicatorbackground=BG,
                    indicatorforeground=ACCENT)
        s.map("TCheckbutton", background=[("active", PANEL)])
        s.configure("Panel.TFrame", background=PANEL)
        s.configure("Panel.TLabel", background=PANEL)
        s.configure("PanelMuted.TLabel", background=PANEL, foreground=MUTED)

    def build(self):
        pad = self.px(18)
        top = ttk.Frame(self.root)
        top.pack(fill="x", padx=pad, pady=(pad, self.px(8)))
        ttk.Label(top, text="Drive Cleaner", style="Title.TLabel").pack(side="left")
        self.scan_button = ttk.Button(top, text="Scan drives", style="Go.TButton", command=self.start_scan)
        self.scan_button.pack(side="right")
        self.drive_bar = tk.Canvas(self.root, bg=BG, highlightthickness=0, height=self.px(52))
        self.drive_bar.pack(fill="x", padx=pad, pady=(0, self.px(8)))
        self.drive_bar.bind("<Configure>", lambda e: self.draw_drives())

        self.status = tk.StringVar(value="Scan to see what is using your space. Scanning never deletes anything.")
        ttk.Label(self.root, textvariable=self.status, style="Muted.TLabel").pack(
            side="bottom", fill="x", padx=pad, pady=self.px(10))

        self.tabs = ttk.Notebook(self.root)
        self.tabs.pack(fill="both", expand=True, padx=pad)
        self.build_apps()
        self.build_cleanup()
        self.left_table, _ = self.build_files_tab(
            "Leftover folders", "Program and game folders that no installed app claims. Check what's inside before "
            "you delete: portable apps and files you made yourself can show up here.")
        self.big_table, _ = self.build_files_tab(
            "Large files", "Every file over 200 MB. Files that belong to an app are greyed out: uninstall the app instead.")
        self.build_folders()

    def tab(self, title, hint):
        frame = ttk.Frame(self.tabs, style="Panel.TFrame", padding=self.px(12))
        self.tabs.add(frame, text=title)
        if hint:
            ttk.Label(frame, text=hint, style="PanelMuted.TLabel", wraplength=self.px(1040)).pack(
                anchor="w", pady=(0, self.px(8)))
        return frame

    def build_apps(self):
        f = self.tab("Apps", "")
        bar = ttk.Frame(f, style="Panel.TFrame")
        bar.pack(fill="x", pady=(0, self.px(8)))
        self.filter = tk.StringVar(value=FILTERS[0])
        box = ttk.Combobox(bar, textvariable=self.filter, values=FILTERS, state="readonly", width=24)
        box.pack(side="left")
        box.bind("<<ComboboxSelected>>", lambda e: (box.selection_clear(), self.show_apps()))
        self.search = tk.StringVar()
        ttk.Label(bar, text="Find", style="PanelMuted.TLabel").pack(side="left", padx=(self.px(14), self.px(6)))
        ttk.Entry(bar, textvariable=self.search, width=24).pack(side="left")
        self.search.trace_add("write", lambda *a: self.show_apps())
        self.uninstall_button = ttk.Button(bar, text="Uninstall", style="Danger.TButton", command=self.uninstall,
                                           state="disabled")
        self.uninstall_button.pack(side="right")
        ttk.Button(bar, text="Open folder", command=self.open_app).pack(side="right", padx=self.px(8))
        self.app_table = Table(f, [("Name", self.px(300), "w"), ("Size", self.px(90), "e"), ("Drive", self.px(60), "center"),
                                   ("Status", self.px(190), "w"), ("Last opened", self.px(120), "w"),
                                   ("Files changed", self.px(120), "w")])
        self.detail = tk.StringVar()
        ttk.Label(f, textvariable=self.detail, style="PanelMuted.TLabel").pack(side="bottom", anchor="w", pady=(self.px(8), 0))
        self.app_table.pack(fill="both", expand=True)
        self.app_table.tree.bind("<<TreeviewSelect>>", lambda e: self.app_selected())

    def build_cleanup(self):
        f = self.tab("Clean up", "Safe to remove: apps create these again when they need them. Files in use are skipped.")
        self.clean_box = ttk.Frame(f, style="Panel.TFrame")
        self.clean_box.pack(fill="x")
        bar = ttk.Frame(f, style="Panel.TFrame")
        bar.pack(fill="x", pady=self.px(14))
        self.clean_button = ttk.Button(bar, text="Clean selected", style="Danger.TButton", command=self.clean, state="disabled")
        self.clean_button.pack(side="left")
        ttk.Button(bar, text="Windows' own leftovers", command=lambda: os.startfile("ms-settings:storagerecommendations")
                   ).pack(side="left", padx=self.px(8))
        ttk.Label(bar, text="Old updates and previous Windows versions are removed in Settings.",
                  style="PanelMuted.TLabel").pack(side="left")

    def build_files_tab(self, title, hint):
        f = self.tab(title, hint)
        bar = ttk.Frame(f, style="Panel.TFrame")
        bar.pack(side="bottom", fill="x", pady=(self.px(8), 0))
        table = Table(f, [("Name", self.px(280), "w"), ("Size", self.px(90), "e"), ("Changed", self.px(110), "w"),
                          ("Can I delete it?", self.px(210), "w"), ("Location", self.px(340), "w")], "extended")
        table.pack(fill="both", expand=True)
        delete = ttk.Button(bar, text="Move to Recycle Bin", style="Danger.TButton", state="disabled",
                            command=lambda: self.recycle(table))
        delete.pack(side="right")
        ttk.Button(bar, text="Show in File Explorer", command=lambda: self.reveal(table)).pack(side="right", padx=self.px(8))
        info = tk.StringVar()
        ttk.Label(bar, textvariable=info, style="PanelMuted.TLabel").pack(side="left")

        def changed(_):
            rows = table.selected()
            ok = [r for r in rows if not r["why"]]
            delete.configure(state="normal" if ok and not self.busy else "disabled")
            info.set(f"{len(ok)} selected, {human(sum(r['size'] for r in ok))}" if ok else
                     (f"Protected: {rows[0]['why']}" if rows else ""))
        table.tree.bind("<<TreeviewSelect>>", changed)
        return table, delete

    def build_folders(self):
        f = self.tab("Folder sizes", "Everything on each drive, largest first. Click an arrow to look inside. "
                     "Folders that need admin rights show less than their real size.")
        box = ttk.Frame(f)
        box.pack(fill="both", expand=True)
        t = self.folders = ttk.Treeview(box, columns=("Size", "Share"), selectmode="browse")
        t.heading("#0", text="Folder", anchor="w")
        t.column("#0", width=self.px(620))
        for c in ("Size", "Share"):
            t.heading(c, text=c, anchor="e")
            t.column(c, width=self.px(130), anchor="e", stretch=False)
        bar = ttk.Scrollbar(box, command=t.yview)
        t.configure(yscrollcommand=bar.set)
        bar.pack(side="right", fill="y")
        t.pack(fill="both", expand=True)
        t.bind("<<TreeviewOpen>>", lambda e: self.expand(t.focus()))
        t.bind("<Double-1>", lambda e: None)
        ttk.Button(f, text="Open folder", command=self.open_folder).pack(side="bottom", anchor="e", pady=(self.px(8), 0),
                                                                        before=box)

    def draw_drives(self):
        c = self.drive_bar
        c.delete("all")
        ds = core.drives()
        width, gap = max(c.winfo_width(), 200), self.px(24)
        each = (width - gap * (len(ds) - 1)) / max(len(ds), 1)
        for i, (root, total, free) in enumerate(ds):
            x, used = i * (each + gap), (total - free) / total
            c.create_text(x, self.px(4), anchor="nw", fill=TEXT, font=("Segoe UI Semibold", 11), text=root[:2])
            c.create_text(x + each, self.px(6), anchor="ne", fill=MUTED, font=("Segoe UI", 10),
                          text=f"{human(free)} free of {human(total)}")
            y, h = self.px(32), self.px(10)
            c.create_rectangle(x, y, x + each, y + h, fill=LINE, width=0)
            c.create_rectangle(x, y, x + each * used, y + h, width=0,
                               fill=DANGER if used > .92 else WARN if used > .85 else ACCENT)

    # ---- background work

    def pump(self):
        try:
            while True:
                self.jobs.get_nowait()()
        except queue.Empty:
            pass
        if self.busy == "scan" and self.scan:
            self.status.set(f"{self.step}: {self.scan.files:,} files checked")
        self.root.after(80, self.pump)

    def work(self, fn):
        """Run fn off the window's thread. Results come back through self.jobs."""
        threading.Thread(target=fn, daemon=True).start()

    def set_busy(self, what):
        self.busy = what
        self.scan_button.configure(state="disabled" if what else "normal",
                                   text="Scanning" if what == "scan" else "Scan again" if self.apps else "Scan drives")
        self.clean_button.configure(state="disabled" if what or not self.cats else "normal")
        self.app_selected()
        for table in (self.left_table, self.big_table):
            table.tree.event_generate("<<TreeviewSelect>>")

    def start_scan(self):
        self.scan, self.step = core.Scan(), "Starting"
        self.set_busy("scan")

        def run():
            try:
                result = core.full_scan(self.scan, lambda t: setattr(self, "step", t))
                self.jobs.put(lambda: self.loaded(result))
            except Exception as e:
                message = str(e)
                self.jobs.put(lambda: (self.set_busy(False), self.status.set(f"The scan stopped: {message}")))
        self.work(run)

    def loaded(self, result):
        self.apps, self.cats, self.left = result
        self.set_busy(False)
        self.show_all()
        idle = [a for a in self.apps if a.status == "unused"]
        note = f" {self.scan.denied} folders couldn't be read without admin rights." if self.scan.denied else ""
        self.status.set(f"{self.scan.files:,} files checked. {len(idle)} apps not used in 90+ days "
                        f"({human(sum(a.size or 0 for a in idle))}).{note}")

    def show_all(self):
        self.draw_drives()
        self.show_apps()
        self.show_cleanup()
        self.fill(self.left_table, self.left)
        self.fill(self.big_table, self.scan.big)
        self.folders.delete(*self.folders.get_children())
        for root, total, _ in core.drives():
            size = self.scan.dirs.get(core.norm(root), (0, 0))[0]
            self.folders.insert("", "end", iid=root, text=root[:2], values=(human(size), ""))
            self.folders.insert(root, "end", text="")

    # ---- apps

    def show_apps(self):
        which, find = self.filter.get(), self.search.get().lower().strip()
        t = self.app_table
        t.clear()
        for a in self.apps:
            s = a.status
            if s == "component" and which != FILTERS[4]:
                continue
            if (which == FILTERS[1] and s != "unused") or (which == FILTERS[2] and s != "norecord") or \
                    (which == FILTERS[3] and a.source != "steam") or (find and find not in a.name.lower()):
                continue
            size = human(a.size) if a.measured or a.size is None else "~" + human(a.size)
            last = "Running now" if a.running else date(a.last_used)
            t.add(a, (a.name, size, a.drive, STATUS[s], last, date(a.files_changed)),
                  (a.name.lower(), a.size or 0, a.drive, STATUS[s], time.time() if a.running else a.last_used, a.files_changed),
                  s if s in ("unused", "missing") else "muted" if s == "component" else "ok")
        t.apply_sort()
        self.app_selected()

    def app_selected(self):
        rows = self.app_table.selected()
        a = rows[0] if rows else None
        self.uninstall_button.configure(state="normal" if a and a.uninstall and not self.busy else "disabled")
        if not a:
            self.detail.set("“No record of use” means Windows has no launch date. It may still be in use. "
                            "A ~ marks a size the app reported itself.")
        else:
            self.detail.set("   ".join(x for x in (a.location, a.note, "" if a.uninstall else "Has no uninstaller of its own") if x))

    def open_app(self):
        for a in self.app_table.selected():
            if os.path.isdir(a.location):
                os.startfile(a.location)
            else:
                self.status.set(f"{a.name} doesn't say where it is installed.")

    def uninstall(self):
        a = self.app_table.selected()[0]
        text = f"Uninstall {a.name}?\n\n"
        text += f"This frees about {human(a.size)}. " if a.size else ""
        text += ("Windows will remove it straight away." if a.source == "store" else "Its own uninstaller will open next.")
        text += "\n\nThis can also remove its settings, and saved games that aren't backed up."
        if a.component:
            text += "\n\nWarning: other apps or your hardware may need this. Removing it can stop them working."
        if a.running:
            text += f"\n\n{a.name} is running. Close it first."
        if not messagebox.askyesno("Uninstall", text, icon="warning", default="no", parent=self.root):
            return
        self.status.set(f"Uninstalling {a.name}")

        def run():
            try:
                core.start_uninstall(a)
            except Exception as e:
                message = "Cancelled." if getattr(e, "winerror", 0) == 1223 else str(e)
                self.jobs.put(lambda: self.status.set(f"{a.name} was not uninstalled. {message}"))
                return
            self.jobs.put(lambda: self.status.set(f"Waiting for {a.name}'s uninstaller to finish"))
            for _ in range(400):                      # watch for up to 20 minutes
                if not core.still_installed(a):
                    self.jobs.put(lambda: self.removed(a))
                    return
                time.sleep(3)
            self.jobs.put(lambda: self.status.set(f"{a.name} is still installed."))
        self.work(run)

    def removed(self, a):
        self.apps = [x for x in self.apps if x is not a]
        core.log("uninstalled", a.name, a.size)
        self.show_apps()
        self.draw_drives()
        self.status.set(f"{a.name} is uninstalled. Scan again to check for leftover files.")

    # ---- cleanup

    def show_cleanup(self):
        for w in self.clean_box.winfo_children():
            w.destroy()
        self.checks = []
        for i, c in enumerate(self.cats):
            v = tk.BooleanVar(value=c.checked and c.size > 0)
            v.trace_add("write", lambda *a: self.clean_total())
            self.checks.append((v, c))
            pad = {"pady": self.px(7)}
            ttk.Checkbutton(self.clean_box, text=c.name, variable=v, state="normal" if c.size else "disabled").grid(
                row=i, column=0, sticky="w", **pad)
            ttk.Label(self.clean_box, text=human(c.size), style="Panel.TLabel", anchor="e", width=10).grid(
                row=i, column=1, sticky="e", padx=self.px(18), **pad)
            ttk.Label(self.clean_box, text=c.detail, style="PanelMuted.TLabel").grid(row=i, column=2, sticky="w", **pad)
        self.clean_total()

    def clean_total(self):
        size = sum(c.size for v, c in self.checks if v.get())
        self.clean_button.configure(text=f"Clean {human(size)}" if size else "Clean selected",
                                    state="normal" if size and not self.busy else "disabled")

    def clean(self):
        chosen = [c for v, c in self.checks if v.get()]
        names = "\n".join(f"  •  {c.name}: {human(c.size)}" for c in chosen)
        if not messagebox.askyesno("Clean up", f"Permanently delete these?\n\n{names}\n\nThis can't be undone.",
                                   icon="warning", default="no", parent=self.root):
            return
        self.set_busy("clean")
        self.status.set("Cleaning")

        def run():
            freed, skipped, problems = 0, 0, []
            for c in chosen:
                try:
                    f, s = core.clean_category(c)
                    freed, skipped = freed + f, skipped + s
                except OSError as e:
                    problems.append(str(e))
            cats = core.measure_categories()

            def done():
                self.cats = cats
                self.set_busy(False)
                self.show_cleanup()
                self.draw_drives()
                self.status.set(" ".join(x for x in (
                    f"Freed {human(freed)}.", f"{skipped} files in use were skipped." if skipped else "",
                    ". ".join(problems) + " to clean its cache." if problems else "") if x))
            self.jobs.put(done)
        self.work(run)

    # ---- files and folders

    def fill(self, table, rows):
        table.clear()
        for size, changed, path in rows:
            why = core.why_protected(path, self.apps)
            table.add({"path": path, "size": size, "why": why},
                      (os.path.basename(path), human(size), date(changed), why or "Yes, if you don't need it", os.path.dirname(path)),
                      (os.path.basename(path).lower(), size, changed, why, path.lower()), "muted" if why else "ok")
        table.apply_sort()

    def reveal(self, table):
        for r in table.selected()[:1]:
            subprocess.Popen(f'explorer /select,"{r["path"]}"')

    def recycle(self, table):
        rows = [r for r in table.selected() if not r["why"]]
        names = "\n".join("  •  " + r["path"] for r in rows[:8]) + (f"\n  and {len(rows) - 8} more" if len(rows) > 8 else "")
        if not messagebox.askyesno("Move to Recycle Bin", f"Move {human(sum(r['size'] for r in rows))} to the Recycle Bin?\n\n"
                                   f"{names}\n\nThe space is freed once you empty the Recycle Bin. If something is too big "
                                   "for it, Windows asks before deleting permanently.",
                                   icon="warning", default="no", parent=self.root):
            return
        hwnd = self.root.winfo_id()
        self.set_busy("recycle")
        self.status.set("Moving to the Recycle Bin")

        def run():
            gone, problems = [], []
            for r in rows:
                try:
                    core.recycle(r["path"], self.apps, r["size"], hwnd)
                    gone.append(r)
                except OSError as e:
                    problems.append(f"{os.path.basename(r['path'])}: {e}")
            cats = core.measure_categories() if gone else self.cats

            def done():
                paths = [r["path"] for r in gone]
                alive = lambda row: not any(core.inside(row[2], p) for p in paths)
                self.left, self.scan.big = [x for x in self.left if alive(x)], [x for x in self.scan.big if alive(x)]
                self.cats = cats
                self.set_busy(False)
                self.fill(self.left_table, self.left)
                self.fill(self.big_table, self.scan.big)
                self.show_cleanup()
                self.draw_drives()
                self.status.set(f"Moved {human(sum(r['size'] for r in gone))} to the Recycle Bin. " + "; ".join(problems[:3]))
            self.jobs.put(done)
        self.work(run)

    def expand(self, node):
        t = self.folders
        kids = t.get_children(node)
        if len(kids) != 1 or t.item(kids[0], "text"):
            return
        t.delete(kids[0])
        total = self.scan.dirs.get(core.norm(node), (1, 0))[0] or 1
        rows, files = [], 0
        try:
            for e in os.scandir(node):
                try:
                    if e.is_symlink() or e.is_junction():
                        continue
                    if e.is_dir(follow_symlinks=False):
                        rows.append((self.scan.dirs.get(core.norm(e.path), (0, 0))[0], e.path))
                except OSError:
                    continue
        except OSError:
            t.insert(node, "end", text="Needs admin rights to open")
            return
        files = total - sum(r[0] for r in rows)
        for size, path in sorted(rows, reverse=True)[:300]:
            t.insert(node, "end", iid=path, text=os.path.basename(path), values=(human(size), f"{size / total:.0%}"))
            t.insert(path, "end", text="")
        if files > 1024 * 1024:
            t.insert(node, "end", text="Files directly in this folder", values=(human(files), f"{files / total:.0%}"))

    def open_folder(self):
        node = self.folders.focus()
        if node and os.path.isdir(node):
            os.startfile(node)


def main():
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except OSError:
        pass
    root = tk.Tk()
    Window(root)
    root.mainloop()


if __name__ == "__main__":
    main()
