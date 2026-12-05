"""Hide folders from the Ableton Live 12 browser without deleting them."""

from __future__ import annotations

import csv
import html
import os
import re
import shutil
import subprocess
import tkinter as tk
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
import xml.etree.ElementTree as ET

USER_FOLDER_RE = re.compile(r'<UserFolderInfo\b[^>]*\bPath="([^"]*)"')


@dataclass(frozen=True)
class BrowserEntry:
    kind: str
    name: str
    path: str
    status: str
    group: str
    line_key: str


def live_preferences_dirs() -> list[Path]:
    root = Path(os.environ["APPDATA"]) / "Ableton"
    if not root.is_dir():
        return []
    found: list[tuple[tuple[int, ...], Path]] = []
    for child in root.iterdir():
        if not child.is_dir() or not child.name.startswith("Live 12"):
            continue
        config = child / "Preferences" / "Library.cfg"
        if not config.is_file():
            continue
        numbers = tuple(int(piece) for piece in re.findall(r"\d+", child.name))
        found.append((numbers, child))
    found.sort()
    return [path for _key, path in found]


def newest_library_config() -> Path | None:
    folders = live_preferences_dirs()
    if not folders:
        return None
    return folders[-1] / "Preferences" / "Library.cfg"


def group_for(path: Path) -> str:
    markers = ("Cymatics", "MusicProd", "Downloads", "Desktop", "BLKOct")
    for marker in markers:
        if marker in path.parts:
            return marker
    return path.anchor or "Other"


def status_for(path: Path) -> str:
    if path.name.lower() == "desktop" or path.parts[-1:] == ("Desktop",):
        return "Whole Desktop is in the browser"
    if not path.exists():
        return "Missing"
    return "In browser"


def load_entries(config_path: Path) -> list[BrowserEntry]:
    root = ET.parse(config_path).getroot()
    entries: list[BrowserEntry] = []
    for element in root.iter("UserFolderInfo"):
        raw_path = element.get("Path") or ""
        path = Path(raw_path)
        name = element.get("DisplayName") or path.name
        entries.append(
            BrowserEntry(
                kind="place",
                name=name,
                path=raw_path,
                status=status_for(path),
                group=group_for(path),
                line_key=raw_path,
            )
        )

    for element in root.iter("LabelInfo"):
        uri = element.get("Uri") or ""
        name = element.get("DisplayName") or ""
        settings = element.get("Settings") or ""
        if not name or not uri.startswith("view:"):
            continue
        sample = ""
        match = re.search(r'similarity-base-sample"\s*:\s*"([^"]+)"', settings)
        if match:
            sample = match.group(1)
        entries.append(
            BrowserEntry(
                kind="search",
                name=name,
                path=sample or uri,
                status="Pinned search",
                group="Pinned searches",
                line_key=uri,
            )
        )

    entries.sort(key=lambda entry: (entry.group.lower(), entry.name.lower()))
    return entries


def live_is_running() -> bool:
    try:
        completed = subprocess.run(
            ["tasklist", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except OSError:
        return False
    output = completed.stdout.lower()
    return "ableton" in output or "live.exe" in output


def _matches_place(line: str, paths: set[str]) -> bool:
    match = USER_FOLDER_RE.search(line)
    if match is None:
        return False
    return html.unescape(match.group(1)) in paths


def _matches_search(line: str, uris: set[str]) -> bool:
    if "<LabelInfo " not in line:
        return False
    match = re.search(r'\bUri="([^"]*)"', line)
    if match is None:
        return False
    return html.unescape(match.group(1)) in uris


def remove_entries(config_path: Path, selected: list[BrowserEntry]) -> Path:
    places = {entry.line_key for entry in selected if entry.kind == "place"}
    searches = {entry.line_key for entry in selected if entry.kind == "search"}
    original = config_path.read_bytes()
    newline = "\r\n" if b"\r\n" in original else "\n"
    text = original.decode("utf-8")
    kept: list[str] = []
    removed = 0
    for line in text.splitlines():
        drop = _matches_place(line, places) or _matches_search(line, searches)
        if drop:
            removed += 1
            continue
        kept.append(line)

    if removed != len(selected):
        raise RuntimeError(
            f"Expected to remove {len(selected)} browser entries, but matched {removed}. Nothing was changed."
        )

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = config_path.with_name(f"Library.cfg.backup-{stamp}")
    shutil.copy2(config_path, backup)

    payload = newline.join(kept)
    if text.endswith(("\r\n", "\n")):
        payload += newline
    temporary = config_path.with_suffix(".cfg.tmp")
    temporary.write_bytes(payload.encode("utf-8"))
    temporary.replace(config_path)
    return backup


def export_csv(path: Path, entries: list[BrowserEntry]) -> None:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["group", "kind", "name", "status", "path"])
        for entry in entries:
            writer.writerow([entry.group, entry.kind, entry.name, entry.status, entry.path])


class BrowserCleanupApp(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("Ableton Live 12 Browser Cleanup")
        self.geometry("1040x680")
        self.minsize(820, 520)
        self.config_path = newest_library_config()
        self.entries: list[BrowserEntry] = []
        self.row_by_id: dict[str, BrowserEntry] = {}
        self.status_var = tk.StringVar()
        self.summary_var = tk.StringVar(value="Places in the Live 12 browser. Removing one hides it. Files stay on disk.")
        self._build()
        self.reload()

    def _build(self) -> None:
        frame = ttk.Frame(self, padding=12)
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(2, weight=1)

        ttk.Label(frame, textvariable=self.summary_var, wraplength=980).grid(row=0, column=0, sticky="w")

        actions = ttk.Frame(frame)
        actions.grid(row=1, column=0, sticky="ew", pady=8)
        ttk.Button(actions, text="Reload", command=self.reload).pack(side="left")
        ttk.Button(actions, text="Select missing", command=self.select_missing).pack(side="left", padx=(8, 0))
        ttk.Button(actions, text="Remove selected from browser", command=self.remove_selected).pack(side="left", padx=(8, 0))
        ttk.Button(actions, text="Export CSV…", command=self.export).pack(side="left", padx=(8, 0))

        columns = ("status", "path")
        self.tree = ttk.Treeview(frame, columns=columns, show="tree headings", selectmode="extended")
        self.tree.grid(row=2, column=0, sticky="nsew")
        self.tree.heading("#0", text="Browser item")
        self.tree.heading("status", text="Status")
        self.tree.heading("path", text="Path")
        self.tree.column("#0", width=320, stretch=False)
        self.tree.column("status", width=220, stretch=False)
        self.tree.column("path", width=460, stretch=True)

        scroll = ttk.Scrollbar(frame, orient="vertical", command=self.tree.yview)
        scroll.grid(row=2, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.bind("<Double-1>", self.open_selected)

        ttk.Label(frame, textvariable=self.status_var, wraplength=980).grid(row=3, column=0, sticky="w", pady=(8, 0))

    def reload(self) -> None:
        self.config_path = newest_library_config()
        self.tree.delete(*self.tree.get_children())
        self.row_by_id.clear()
        if self.config_path is None:
            self.entries = []
            self.summary_var.set("No Ableton Live 12 Library.cfg was found.")
            self.status_var.set("Install Live 12 or open it once so it can write preferences.")
            return

        self.entries = load_entries(self.config_path)
        groups: dict[str, str] = {}
        for entry in self.entries:
            if entry.group not in groups:
                groups[entry.group] = self.tree.insert("", "end", text=entry.group, open=True)
            item = self.tree.insert(
                groups[entry.group],
                "end",
                text=entry.name,
                values=(entry.status, entry.path),
            )
            self.row_by_id[item] = entry

        missing = sum(1 for entry in self.entries if entry.status == "Missing")
        version = self.config_path.parents[1].name
        self.summary_var.set(
            f"{version}: {len(self.entries)} browser items. Select rows and remove them from the sidebar. Files stay on disk."
        )
        self.status_var.set(f"Read {self.config_path}. {missing} missing. Double-click a row to open it.")

    def selected_entries(self) -> list[BrowserEntry]:
        chosen: list[BrowserEntry] = []
        for item in self.tree.selection():
            entry = self.row_by_id.get(item)
            if entry is not None:
                chosen.append(entry)
        return chosen

    def select_missing(self) -> None:
        self.tree.selection_remove(*self.tree.selection())
        missing_ids = [item for item, entry in self.row_by_id.items() if entry.status == "Missing"]
        if missing_ids:
            self.tree.selection_set(missing_ids)
            self.tree.see(missing_ids[0])
        self.status_var.set(f"Selected {len(missing_ids)} missing browser items.")

    def open_selected(self, _event: tk.Event) -> None:
        chosen = self.selected_entries()
        if len(chosen) != 1:
            return
        path = Path(chosen[0].path)
        target = path if path.exists() else path.parent
        if target.exists():
            os.startfile(target)  # type: ignore[attr-defined]

    def remove_selected(self) -> None:
        chosen = self.selected_entries()
        if not chosen or self.config_path is None:
            messagebox.showinfo("Browser cleanup", "Select one or more browser items first.")
            return
        if live_is_running():
            messagebox.showwarning(
                "Browser cleanup",
                "Ableton Live is running. Close it first, otherwise it will write the old browser list back when it quits.",
            )
            return

        names = "\n".join(f"• {entry.name}" for entry in chosen[:12])
        extra = "" if len(chosen) <= 12 else f"\n• …and {len(chosen) - 12} more"
        confirmed = messagebox.askyesno(
            "Remove from the browser",
            f"Hide {len(chosen)} item(s) from the Live 12 browser?\n\n{names}{extra}\n\nThe folders and files stay where they are.",
        )
        if not confirmed:
            return

        try:
            backup = remove_entries(self.config_path, chosen)
        except Exception as exc:
            messagebox.showerror("Browser cleanup", str(exc))
            return
        self.reload()
        self.status_var.set(f"Removed {len(chosen)} from the browser. Backup: {backup}")

    def export(self) -> None:
        if not self.entries:
            return
        destination = filedialog.asksaveasfilename(
            title="Export browser list",
            defaultextension=".csv",
            filetypes=[("CSV", "*.csv")],
            initialfile="live12-browser-places.csv",
        )
        if not destination:
            return
        try:
            export_csv(Path(destination), self.entries)
        except OSError as exc:
            messagebox.showerror("Browser cleanup", f"Could not write CSV.\n{exc}")
            return
        self.status_var.set(f"Exported {len(self.entries)} items to {destination}")


def main() -> None:
    try:
        from ctypes import windll

        windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    app = BrowserCleanupApp()
    app.mainloop()


if __name__ == "__main__":
    main()
