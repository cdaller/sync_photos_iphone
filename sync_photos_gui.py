#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = []
# ///
"""Simple window for sync_photos.py: pick the archive folder and options, then sync.

Runs sync_photos.py as a subprocess (through uv) and shows its output.
"""
from datetime import datetime
import json
import os
from pathlib import Path
import queue
import shutil
import signal
import subprocess
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from tkinter.scrolledtext import ScrolledText

SCRIPT = Path(__file__).resolve().with_name("sync_photos.py")
SETTINGS_FILE = Path.home() / "Library" / "Application Support" / "sync_photos" / "gui_settings.json"
DEFAULT_DEST_DIR = Path.home() / "Pictures" / "iPhone_Archive"
FOLDER_FORMATS = [
    ("Year / Month  (2026/12)", "%Y/%m"),
    ("Year / Month / Day  (2026/12/24)", "%Y/%m/%d"),
    ("All in one folder", ""),
]
EXIT_STOPPED = 130
# Line printed by sync_photos.py after connecting, followed by the iPhone's name, model and iOS version.
CONNECTED_PREFIX = "Connected to "


def load_settings() -> dict:
    try:
        return json.loads(SETTINGS_FILE.read_text())
    except (OSError, ValueError):
        return {}


def save_settings(settings: dict) -> None:
    SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
    SETTINGS_FILE.write_text(json.dumps(settings, indent=2))


def parse_date(value: str) -> datetime | None:
    try:
        return datetime.strptime(value.strip(), "%Y-%m-%d")
    except ValueError:
        return None


class App:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.proc: subprocess.Popen | None = None
        self.output: queue.Queue[str | None] = queue.Queue()

        settings = load_settings()
        self.dest = tk.StringVar(value=settings.get("dest", str(DEFAULT_DEST_DIR)))
        self.use_dates = tk.BooleanVar(value=settings.get("use_dates", False))
        self.date_from = tk.StringVar(value=settings.get("date_from", ""))
        self.date_to = tk.StringVar(value=settings.get("date_to", ""))
        self.folder_format = tk.StringVar(value=settings.get("folder_format", "%Y/%m"))
        self.dry_run = tk.BooleanVar(value=False)
        self.status = tk.StringVar()
        self.last_sync = tk.StringVar()

        root.title("iPhone Photo Sync")
        root.minsize(620, 480)
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.build()
        self.dest.trace_add("write", lambda *_: self.update_last_sync())
        self.use_dates.trace_add("write", lambda *_: self.update_date_state())
        self.update_last_sync()
        self.update_date_state()
        self.set_idle("Connect your iPhone by USB, unlock it and tap \"Trust\" if asked.")

    def build(self) -> None:
        frame = ttk.Frame(self.root, padding=12)
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(1, weight=1)

        ttk.Label(frame, text="Save photos to:").grid(row=0, column=0, sticky="w")
        ttk.Entry(frame, textvariable=self.dest).grid(row=0, column=1, sticky="ew", padx=6)
        ttk.Button(frame, text="Choose…", command=self.choose_dest).grid(row=0, column=2)

        ttk.Checkbutton(frame, text="Only photos taken in this date range:",
                        variable=self.use_dates).grid(row=1, column=0, columnspan=3, sticky="w", pady=(10, 0))
        dates = ttk.Frame(frame)
        dates.grid(row=2, column=0, columnspan=3, sticky="w", padx=24)
        ttk.Label(dates, text="From").pack(side="left")
        self.from_entry = ttk.Entry(dates, textvariable=self.date_from, width=12)
        self.from_entry.pack(side="left", padx=(4, 12))
        ttk.Label(dates, text="To").pack(side="left")
        self.to_entry = ttk.Entry(dates, textvariable=self.date_to, width=12)
        self.to_entry.pack(side="left", padx=4)
        ttk.Label(dates, text="(YYYY-MM-DD, either may be empty)", foreground="gray").pack(side="left", padx=8)

        folders = ttk.Frame(frame)
        folders.grid(row=3, column=0, columnspan=3, sticky="w", pady=(10, 0))
        ttk.Label(folders, text="Folders:").pack(side="left")
        for label, fmt in FOLDER_FORMATS:
            ttk.Radiobutton(folders, text=label, value=fmt, variable=self.folder_format).pack(side="left", padx=6)

        ttk.Checkbutton(frame, text="Preview only (don't copy anything)",
                        variable=self.dry_run).grid(row=4, column=0, columnspan=3, sticky="w", pady=(10, 0))

        ttk.Label(frame, textvariable=self.status, wraplength=580).grid(
            row=5, column=0, columnspan=3, sticky="w", pady=(10, 4))
        self.log = ScrolledText(frame, height=14, state="disabled", font=("Menlo", 11))
        self.log.grid(row=6, column=0, columnspan=3, sticky="nsew")
        frame.rowconfigure(6, weight=1)

        bottom = ttk.Frame(frame)
        bottom.grid(row=7, column=0, columnspan=3, sticky="ew", pady=(8, 0))
        ttk.Label(bottom, textvariable=self.last_sync, foreground="gray").pack(side="left")
        self.sync_button = ttk.Button(bottom, text="Sync", command=self.start_sync, default="active")
        self.sync_button.pack(side="right")
        self.stop_button = ttk.Button(bottom, text="Stop", command=self.stop)
        self.stop_button.pack(side="right", padx=6)

        self.advanced_button = ttk.Button(frame, text="▸ Advanced", command=self.toggle_advanced)
        self.advanced_button.grid(row=8, column=0, sticky="w", pady=(8, 0))
        self.advanced = ttk.Frame(frame)
        self.rescan_button = ttk.Button(self.advanced, text="Update archive index",
                                        command=self.start_rescan)
        self.rescan_button.grid(row=0, column=0, sticky="w")
        ttk.Label(self.advanced, text="after adding, moving or deleting files in the archive folder",
                  foreground="gray").grid(row=0, column=1, sticky="w", padx=8)
        self.scan_button = ttk.Button(self.advanced, text="Mark another folder as imported…",
                                      command=self.start_scan_existing)
        self.scan_button.grid(row=1, column=0, sticky="w", pady=(4, 0))
        ttk.Label(self.advanced, text="photos found there are not imported from the iPhone again",
                  foreground="gray").grid(row=1, column=1, sticky="w", padx=8, pady=(4, 0))

    def toggle_advanced(self) -> None:
        if self.advanced.winfo_ismapped():
            self.advanced.grid_remove()
            self.advanced_button.config(text="▸ Advanced")
        else:
            self.advanced.grid(row=9, column=0, columnspan=3, sticky="w", pady=(4, 0))
            self.advanced_button.config(text="▾ Advanced")

    def choose_dest(self) -> None:
        folder = filedialog.askdirectory(initialdir=self.dest.get(), title="Folder for the photos")
        if folder:
            self.dest.set(folder)

    def update_date_state(self) -> None:
        state = "normal" if self.use_dates.get() else "disabled"
        self.from_entry.config(state=state)
        self.to_entry.config(state=state)

    def update_last_sync(self) -> None:
        state_file = Path(self.dest.get()).expanduser() / ".sync_state.json"
        try:
            last = json.loads(state_file.read_text()).get("last_sync")
        except (OSError, ValueError):
            last = None
        if last:
            last = datetime.fromisoformat(last).strftime("%Y-%m-%d %H:%M")
        self.last_sync.set(f"Last sync: {last}" if last else "Not synced yet")

    def common_args(self) -> list[str] | None:
        dest = self.dest.get().strip()
        if not dest:
            messagebox.showerror("Missing folder", "Please choose a folder for the photos.")
            return None
        args = ["--dest", dest]
        if self.dry_run.get():
            args.append("--dry-run")
        return args

    def start_sync(self) -> None:
        args = self.common_args()
        if args is None:
            return
        if self.use_dates.get():
            start, end = self.date_from.get().strip(), self.date_to.get().strip()
            for label, value in (("From", start), ("To", end)):
                if value and parse_date(value) is None:
                    messagebox.showerror("Invalid date", f"\"{label}\" must look like 2026-12-24.")
                    return
            if start and end and parse_date(start) > parse_date(end):
                messagebox.showerror("Invalid date range", "\"From\" is later than \"To\".")
                return
            if start:
                args += ["--date-from", start]
            if end:
                args += ["--date-to", end]
        args += ["--folder-format", self.folder_format.get()]
        verb = "Previewing" if self.dry_run.get() else "Syncing"
        self.run(args, f"{verb} from the iPhone…", syncing=True)

    def start_rescan(self) -> None:
        args = self.common_args()
        if args is not None:
            self.run(args + ["--rescan"], "Updating the archive index…")

    def start_scan_existing(self) -> None:
        args = self.common_args()
        if args is None:
            return
        folder = filedialog.askdirectory(title="Folder with photos that are already imported")
        if folder:
            self.run(args + ["--scan-existing", folder], f"Indexing {folder}…")

    def run(self, args: list[str], status: str, syncing: bool = False) -> None:
        uv = shutil.which("uv")
        if uv is None:
            messagebox.showerror("uv not found", "The program \"uv\" is needed but was not found.\n"
                                 "Install it from https://docs.astral.sh/uv/")
            return
        self.syncing = syncing
        self.preview = self.dry_run.get()
        self.device: str | None = None
        self.save()
        self.clear_log()
        self.set_running(status)
        # Own process group, so Stop can send SIGINT to uv and the script like Ctrl-C in a terminal.
        self.proc = subprocess.Popen(
            [uv, "run", "--script", str(SCRIPT), *args],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
            text=True, bufsize=1, start_new_session=True,
            env={**os.environ, "PYTHONUNBUFFERED": "1"},
        )
        threading.Thread(target=self.read_output, args=(self.proc,), daemon=True).start()
        self.root.after(100, self.poll_output)

    def read_output(self, proc: subprocess.Popen) -> None:
        for line in proc.stdout:
            self.output.put(line)
        self.output.put(None)

    def poll_output(self) -> None:
        while True:
            try:
                line = self.output.get_nowait()
            except queue.Empty:
                self.root.after(100, self.poll_output)
                return
            if line is None:
                self.finished(self.proc.wait())
                return
            self.append_log(line)
            if line.strip().startswith(CONNECTED_PREFIX):
                self.device = line.strip().removeprefix(CONNECTED_PREFIX)
                verb = "Previewing" if self.preview else "Syncing"
                self.status.set(f"{verb} from {self.device}…")

    def finished(self, code: int) -> None:
        self.proc = None
        if code == 0:
            verb = "Previewed" if self.preview else "Synced"
            self.set_idle(f"Done. {verb} from {self.device}." if self.device else "Done.")
        elif code in (EXIT_STOPPED, -signal.SIGINT):
            self.set_idle("Stopped. Everything copied so far is kept; the next sync continues from there.")
        else:
            hint = (" Is the iPhone connected, unlocked and trusting this computer?"
                    if self.syncing else "")
            self.set_idle(f"Something went wrong (exit code {code}). See the messages above.{hint}")
        self.update_last_sync()

    def stop(self) -> None:
        if self.proc is not None:
            self.status.set("Stopping…")
            try:
                os.killpg(self.proc.pid, signal.SIGINT)
            except ProcessLookupError:
                pass

    def set_running(self, status: str) -> None:
        self.status.set(status)
        for button in (self.sync_button, self.rescan_button, self.scan_button):
            button.config(state="disabled")
        self.stop_button.config(state="normal")

    def set_idle(self, status: str) -> None:
        self.status.set(status)
        for button in (self.sync_button, self.rescan_button, self.scan_button):
            button.config(state="normal")
        self.stop_button.config(state="disabled")

    def clear_log(self) -> None:
        self.log.config(state="normal")
        self.log.delete("1.0", "end")
        self.log.config(state="disabled")

    def append_log(self, line: str) -> None:
        self.log.config(state="normal")
        self.log.insert("end", line)
        self.log.see("end")
        self.log.config(state="disabled")

    def save(self) -> None:
        save_settings({
            "dest": self.dest.get().strip(),
            "use_dates": self.use_dates.get(),
            "date_from": self.date_from.get().strip(),
            "date_to": self.date_to.get().strip(),
            "folder_format": self.folder_format.get(),
        })

    def on_close(self) -> None:
        if self.proc is not None:
            if not messagebox.askyesno("Sync running", "Stop the sync and quit?"):
                return
            self.stop()
            try:
                self.proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                os.killpg(self.proc.pid, signal.SIGKILL)
        self.save()
        self.root.destroy()


def main() -> None:
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
