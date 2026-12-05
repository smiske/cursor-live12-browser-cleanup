"""Find identical audio files across one or more sample folders."""

from __future__ import annotations

import csv
import hashlib
import os
import shutil
import sys
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtGui import QAction
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSplitter,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

AUDIO_EXTENSIONS = {".wav", ".aiff", ".aif", ".flac", ".mp3"}
CHUNK_SIZE = 1024 * 1024


@dataclass(frozen=True)
class DuplicateGroup:
    digest: str
    size_bytes: int
    paths: tuple[Path, ...]

    @property
    def extra_bytes(self) -> int:
        return self.size_bytes * (len(self.paths) - 1)


def iter_audio_files(roots: list[Path]):
    seen: set[str] = set()
    for root in roots:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames.sort()
            for name in sorted(filenames):
                if Path(name).suffix.lower() not in AUDIO_EXTENSIONS:
                    continue
                path = Path(dirpath) / name
                key = str(path).lower()
                if key in seen:
                    continue
                seen.add(key)
                yield path


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(CHUNK_SIZE)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def find_duplicates(roots: list[Path], progress=None, cancelled=None):
    """Group files with identical SHA-256 hashes.

    Files whose size appears once cannot match, so only same-size files are hashed.
    """
    audio_files = list(iter_audio_files(roots))
    sizes: dict[int, list[Path]] = defaultdict(list)
    errors: list[tuple[Path, str]] = []

    for path in audio_files:
        if cancelled is not None and cancelled():
            return [], len(audio_files), 0, errors, True
        try:
            sizes[path.stat().st_size].append(path)
        except OSError as exc:
            errors.append((path, str(exc)))

    candidates = [path for group in sizes.values() if len(group) > 1 for path in group]
    total = len(candidates)
    by_hash: dict[str, list[tuple[Path, int]]] = defaultdict(list)

    for index, path in enumerate(candidates, start=1):
        if cancelled is not None and cancelled():
            return [], len(audio_files), index - 1, errors, True
        if progress is not None:
            progress(index, total, path)
        try:
            by_hash[sha256_file(path)].append((path, path.stat().st_size))
        except OSError as exc:
            errors.append((path, str(exc)))

    groups: list[DuplicateGroup] = []
    for digest, items in by_hash.items():
        if len(items) < 2:
            continue
        paths = tuple(sorted((path for path, _size in items), key=lambda item: str(item).lower()))
        groups.append(DuplicateGroup(digest, items[0][1], paths))

    groups.sort(key=lambda group: (-group.extra_bytes, group.digest))
    return groups, len(audio_files), total, errors, False


def format_size(size_bytes: int) -> str:
    value = float(size_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            if unit == "B":
                return f"{int(value)} {unit}"
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{size_bytes} B"


_als_dir_cache: dict[str, bool] = {}


def directory_has_set(directory: Path) -> bool:
    key = str(directory).lower()
    cached = _als_dir_cache.get(key)
    if cached is not None:
        return cached
    found = False
    try:
        for child in directory.iterdir():
            if child.is_file() and child.suffix.lower() == ".als":
                found = True
                break
    except OSError:
        found = False
    _als_dir_cache[key] = found
    return found


def is_project_sample(path: Path) -> bool:
    if "samples" not in {part.lower() for part in path.parts}:
        return False
    return any(directory_has_set(parent) for parent in path.parents)


def keep_rank(path: Path) -> tuple[int, int]:
    text = str(path).lower()
    score = 0
    if f"{os.sep}user library{os.sep}" in text:
        score += 50
    if f"{os.sep}factory packs{os.sep}" in text:
        score += 40
    if f"{os.sep}downloads{os.sep}" not in text:
        score += 10
    return score, -len(text)


def plan_cleanup(groups: list[DuplicateGroup]) -> tuple[list[Path], list[Path]]:
    """Return paths to keep and extra copies that are safe to move.

    A file inside a Live project Samples folder is always kept. Each group also
    keeps one library copy when one exists outside a project.
    """
    keep: list[Path] = []
    move: list[Path] = []
    for group in groups:
        protected = [path for path in group.paths if is_project_sample(path)]
        loose = [path for path in group.paths if path not in protected]
        keep.extend(protected)
        if not loose:
            continue
        keeper = max(loose, key=keep_rank)
        keep.append(keeper)
        move.extend(path for path in loose if path != keeper)
    return keep, move


def relative_source(source: Path) -> Path:
    try:
        return source.relative_to(Path.home())
    except ValueError:
        drive = source.drive.rstrip(":\\") or "drive"
        return Path(drive).joinpath(*source.parts[1:])


def quarantine_destination(source: Path, digest: str, root: Path) -> Path:
    del digest
    folder = root / "from" / relative_source(source).parent
    folder.mkdir(parents=True, exist_ok=True)
    candidate = folder / source.name
    if not candidate.exists():
        return candidate
    stem = source.stem
    suffix = source.suffix
    number = 2
    while True:
        candidate = folder / f"{stem} ({number}){suffix}"
        if not candidate.exists():
            return candidate
        number += 1


def move_extras(groups: list[DuplicateGroup], quarantine: Path) -> tuple[int, Path]:
    _keep, extras = plan_cleanup(groups)
    extra_ids = {id(path) for path in extras}
    digest_by_path = {path: group.digest for group in groups for path in group.paths}
    kept_by_digest: dict[str, list[Path]] = {}
    for group in groups:
        kept_by_digest[group.digest] = [path for path in group.paths if id(path) not in extra_ids]
    quarantine.mkdir(parents=True, exist_ok=True)
    manifest = quarantine / "originated-from.csv"
    moved = 0
    new_file = not manifest.exists() or manifest.stat().st_size == 0
    with manifest.open("a", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        if new_file:
            writer.writerow(["file_name", "originated_from", "removed_from", "numbered_quarantine_folder"])
        for source in extras:
            if not source.exists():
                continue
            digest = digest_by_path[source]
            destination = quarantine_destination(source, digest, quarantine)
            shutil.move(source, destination)
            originated = " | ".join(str(path.parent) for path in kept_by_digest.get(digest, []))
            writer.writerow([source.name, originated, str(source.parent), str(destination.parent)])
            moved += 1
    return moved, manifest


class ScanThread(QThread):
    progress = Signal(int, int, str)
    succeeded = Signal(object)
    failed = Signal(str)

    def __init__(self, roots: list[Path]) -> None:
        super().__init__()
        self.roots = roots
        self._cancel = False

    def cancel(self) -> None:
        self._cancel = True

    def run(self) -> None:
        try:
            result = find_duplicates(
                self.roots,
                progress=lambda index, total, path: self.progress.emit(index, total, path.name),
                cancelled=lambda: self._cancel,
            )
        except Exception as exc:
            self.failed.emit(str(exc))
            return
        self.succeeded.emit(result)


class MainWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("Ableton Duplicate Finder")
        self.resize(980, 640)
        self.thread: ScanThread | None = None
        self.groups: list[DuplicateGroup] = []
        self.quarantine = Path.home() / "AbletonDuplicateQuarantine"

        self.folder_list = QListWidget()
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["Item", "Size", "Location"])
        self.tree.setColumnWidth(0, 220)
        self.tree.setColumnWidth(1, 100)
        self.progress = QProgressBar()
        self.status = QLabel("Add one or more sample folders, then scan.")
        self.status.setWordWrap(True)

        add_button = QPushButton("Add folder…")
        remove_button = QPushButton("Remove folder")
        self.scan_button = QPushButton("Scan")
        self.move_button = QPushButton("Move extra copies aside")
        self.move_button.setEnabled(False)
        add_button.clicked.connect(self.add_folder)
        remove_button.clicked.connect(self.remove_folder)
        self.scan_button.clicked.connect(self.toggle_scan)
        self.move_button.clicked.connect(self.move_extra_copies)

        folders = QWidget()
        folder_layout = QVBoxLayout(folders)
        folder_layout.setContentsMargins(0, 0, 0, 0)
        folder_buttons = QHBoxLayout()
        folder_buttons.addWidget(add_button)
        folder_buttons.addWidget(remove_button)
        folder_layout.addLayout(folder_buttons)
        folder_layout.addWidget(self.folder_list)

        results = QWidget()
        results_layout = QVBoxLayout(results)
        results_layout.setContentsMargins(0, 0, 0, 0)
        results_layout.addWidget(self.tree)
        results_layout.addWidget(self.progress)
        results_layout.addWidget(self.status)

        splitter = QSplitter()
        splitter.addWidget(folders)
        splitter.addWidget(results)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([280, 700])

        central = QWidget()
        layout = QVBoxLayout(central)
        actions = QHBoxLayout()
        actions.addWidget(self.scan_button)
        actions.addWidget(self.move_button)
        layout.addWidget(splitter)
        layout.addLayout(actions)
        self.setCentralWidget(central)

        quit_action = QAction("Exit", self)
        quit_action.triggered.connect(self.close)
        self.menuBar().addMenu("File").addAction(quit_action)

        self._add_default_folder()

    def _add_default_folder(self) -> None:
        candidate = Path.home() / "OneDrive" / "Documents" / "Ableton" / "User Library" / "Samples"
        if not candidate.is_dir():
            candidate = Path.home() / "Documents" / "Ableton" / "User Library" / "Samples"
        if candidate.is_dir():
            self.folder_list.addItem(str(candidate))

    def add_folder(self) -> None:
        selected = QFileDialog.getExistingDirectory(self, "Add sample folder")
        if not selected:
            return
        existing = {self.folder_list.item(index).text().lower() for index in range(self.folder_list.count())}
        if selected.lower() not in existing:
            self.folder_list.addItem(selected)

    def remove_folder(self) -> None:
        for item in self.folder_list.selectedItems():
            self.folder_list.takeItem(self.folder_list.row(item))

    def roots(self) -> list[Path]:
        paths: list[Path] = []
        for index in range(self.folder_list.count()):
            path = Path(self.folder_list.item(index).text())
            if path.is_dir():
                paths.append(path)
        return paths

    def toggle_scan(self) -> None:
        if self.thread is not None and self.thread.isRunning():
            self.thread.cancel()
            self.scan_button.setEnabled(False)
            self.status.setText("Cancelling…")
            return
        folders = self.roots()
        if not folders:
            QMessageBox.warning(self, "Ableton Duplicate Finder", "Add a folder that exists.")
            return
        self.groups = []
        self.move_button.setEnabled(False)
        self.tree.clear()
        self.progress.setRange(0, 1)
        self.progress.setValue(0)
        self.status.setText("Collecting audio files…")
        self.scan_button.setText("Cancel")
        self.thread = ScanThread(folders)
        self.thread.progress.connect(self.on_progress)
        self.thread.succeeded.connect(self.on_success)
        self.thread.failed.connect(self.on_failure)
        self.thread.start()

    def on_progress(self, index: int, total: int, name: str) -> None:
        maximum = max(total, 1)
        self.progress.setRange(0, maximum)
        self.progress.setValue(min(index, maximum))
        self.status.setText(f"Hashing {index} of {total}: {name}")

    def on_failure(self, message: str) -> None:
        self.scan_button.setText("Scan")
        self.scan_button.setEnabled(True)
        self.status.setText(message)
        QMessageBox.critical(self, "Ableton Duplicate Finder", message)

    def on_success(self, result: object) -> None:
        groups, seen, hashed, errors, cancelled = result
        self.groups = [] if cancelled else groups
        self.scan_button.setText("Scan")
        self.scan_button.setEnabled(True)
        self._fill_tree(self.groups)
        _keep, extras = plan_cleanup(self.groups)
        self.move_button.setEnabled(bool(extras))
        extra = sum(group.extra_bytes for group in self.groups)
        copies = sum(len(group.paths) - 1 for group in self.groups)
        error_note = f" {len(errors)} file(s) could not be read." if errors else ""
        if cancelled:
            self.status.setText("Scan cancelled.")
            return
        self.status.setText(
            f"{len(self.groups)} duplicate groups, {copies} extra files, {format_size(extra)} extra. "
            f"{len(extras)} copies can be moved aside. Project samples stay put. "
            f"Scanned {seen} audio files and hashed {hashed} same-size candidates.{error_note}"
        )

    def move_extra_copies(self) -> None:
        _keep, extras = plan_cleanup(self.groups)
        if not extras:
            QMessageBox.information(self, "Ableton Duplicate Finder", "No extra copies are safe to move.")
            return
        confirmed = QMessageBox.question(
            self,
            "Move extra copies",
            f"Move {len(extras)} extra copies to\n{self.quarantine}\n\n"
            "Samples stored inside a Live project stay where they are. "
            "Files are moved, not deleted. A CSV in that folder records the old path.",
        )
        if confirmed != QMessageBox.StandardButton.Yes:
            return
        try:
            moved, manifest = move_extras(self.groups, self.quarantine)
        except OSError as exc:
            QMessageBox.critical(self, "Ableton Duplicate Finder", f"Could not move files.\n{exc}")
            return
        self.groups = []
        self.move_button.setEnabled(False)
        self.tree.clear()
        self.status.setText(f"Moved {moved} copies to {self.quarantine}. List: {manifest}")

    def _fill_tree(self, groups: list[DuplicateGroup]) -> None:
        self.tree.clear()
        for index, group in enumerate(groups, start=1):
            parent = QTreeWidgetItem(
                [
                    f"Group {index} ({len(group.paths)} files)",
                    format_size(group.size_bytes),
                    group.digest,
                ]
            )
            parent.setData(0, Qt.ItemDataRole.UserRole, str(group.paths[0]))
            for path in group.paths:
                QTreeWidgetItem(parent, [path.name, format_size(group.size_bytes), str(path)])
            self.tree.addTopLevelItem(parent)
            parent.setExpanded(True)
        self.tree.resizeColumnToContents(1)


def main() -> None:
    application = QApplication(sys.argv)
    window = MainWindow()
    window.show()
    sys.exit(application.exec())


if __name__ == "__main__":
    main()
