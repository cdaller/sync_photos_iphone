#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = [
#     "pillow",
#     "pillow-heif",
#     "pymobiledevice3",
# ]
# ///
import argparse
import asyncio
import contextlib
from collections import defaultdict
from datetime import datetime, time, timedelta
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import sys
import tempfile
import time as time_module

from PIL import ExifTags, Image
from pillow_heif import register_heif_opener
from pymobiledevice3.exceptions import (
    AfcException,
    AfcFileNotFoundError,
    ConnectionTerminatedError,
    NoDeviceConnectedError,
)
from pymobiledevice3.lockdown import create_using_usbmux
from pymobiledevice3.services.afc import AfcService

register_heif_opener()

DEFAULT_DEST_DIR = Path.home() / "Pictures" / "iPhone_Archive"
DEFAULT_FOLDER_FORMAT = "%Y/%m"
ALLOWED_EXTS = {
    ".heic", ".jpg", ".jpeg", ".png", ".gif",
    ".tif", ".tiff", ".dng", ".mov", ".mp4"
}
# Edits made in Photos or apps like Hipstamatic leave the original in /DCIM untouched and store the
# edited version as <MUTATIONS_ROOT>/<folder>/<stem>/Adjustments/FullSizeRender.<ext>.
MUTATIONS_ROOT = "/PhotoData/Mutations/DCIM"
EDITED_SUFFIX = "_edited"
STILL_EXTS = {".heic", ".jpg", ".jpeg", ".png", ".tif", ".tiff", ".dng"}
EXIF_DATE_TAGS = {"DateTimeOriginal", "DateTimeDigitized", "DateTime"}
# Attempts per request to the iPhone (list, stat, download) when the connection drops.
MAX_ATTEMPTS = 3
RECONNECT_DELAY_SECONDS = 2
# How long to wait for the iPhone to show up again after the USB connection dropped.
RECONNECT_TIMEOUT_SECONDS = 60
# Errors that mean the connection to the iPhone was lost during a transfer.
CONNECTION_LOST_ERRORS = (ConnectionTerminatedError, NoDeviceConnectedError, ConnectionError)
# Version of the .sync_state.json format. Increase it on format changes and add a migration in SyncState.load.
STATE_VERSION = 2
STATE_SAVE_INTERVAL_SECONDS = 10


def parse_cli_date(value: str, is_end: bool = False) -> datetime:
    try:
        parsed_date = datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"Invalid date '{value}'. Expected format: YYYY-MM-DD"
        ) from exc
    return datetime.combine(parsed_date, time.max if is_end else time.min)


class SyncState:
    """Imported files keyed by SHA-256 hash, with their archive path and the iPhone paths they came from."""

    def __init__(self, files: dict[str, dict], last_sync: str | None = None) -> None:
        self.files = files
        # Local time (ISO 8601) when the last sync from the iPhone completed.
        self.last_sync = last_sync
        # Index (device path, size) -> hash, to skip known files without downloading them.
        self.seen = {
            (d["path"], d["size"]): file_hash
            for file_hash, entry in files.items()
            for d in entry["device_paths"]
        }

    @classmethod
    def load(cls, state_file: Path) -> "SyncState":
        if not state_file.exists():
            return cls({})
        data = json.loads(state_file.read_text())
        version = data.get("version", 1)  # version 1 had no version field
        if version > STATE_VERSION:
            raise SystemExit(
                f"{state_file} has format version {version}, this script supports up to "
                f"{STATE_VERSION}. Please update the script."
            )
        if version == 1:
            # Version 1 stored hashes and "path:size" strings unlinked; the paths cannot be mapped to a hash.
            print(f"Converting {state_file} from format version 1 to {STATE_VERSION} "
                  "(device paths are dropped and re-checked).")
            data = {
                "version": 2,
                "files": {h: {"local_path": None, "device_paths": []} for h in data.get("hashes", [])},
            }
        return cls(data["files"], data.get("last_sync"))

    def save(self, state_file: Path) -> None:
        data = {
            "version": STATE_VERSION,
            "last_sync": self.last_sync,
            "files": dict(sorted(self.files.items())),
        }
        # Write to a temporary file and swap it in, so the state file is never left half-written.
        tmp_file = state_file.with_name(state_file.name + ".tmp")
        with tmp_file.open("w") as f:
            json.dump(data, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_file, state_file)

    def has_hash(self, file_hash: str) -> bool:
        return file_hash in self.files

    def add_file(self, file_hash: str, local_path: str) -> None:
        entry = self.files.setdefault(file_hash, {"local_path": None, "device_paths": []})
        entry["local_path"] = local_path

    def add_device_path(self, file_hash: str, path: str, size: int) -> None:
        entry = self.files.setdefault(file_hash, {"local_path": None, "device_paths": []})
        if (path, size) not in self.seen:
            entry["device_paths"].append({"path": path, "size": size})
            self.seen[(path, size)] = file_hash

    def remove(self, file_hash: str) -> None:
        entry = self.files.pop(file_hash)
        for d in entry["device_paths"]:
            self.seen.pop((d["path"], d["size"]), None)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def parse_mtime(info: dict) -> float:
    mtime = info.get("st_mtime")
    if mtime is not None:
        return mtime.timestamp() if hasattr(mtime, "timestamp") else float(mtime)
    return datetime.now().timestamp()


def get_capture_date(file_path: Path, fallback_ts: float) -> datetime:
    try:
        with Image.open(file_path) as img:
            exif = img.getexif()
            if exif:
                tag_sources = [exif]
                if 0x8769 in exif:
                    tag_sources.insert(0, exif.get_ifd(0x8769))

                for source in tag_sources:
                    for tag_id, value in source.items():
                        tag_name = ExifTags.TAGS.get(tag_id, "")
                        if tag_name in EXIF_DATE_TAGS and isinstance(value, str):
                            clean_val = value.strip().split("\x00")[0]
                            return datetime.strptime(clean_val, "%Y:%m:%d %H:%M:%S")
    except Exception:
        pass
    return datetime.fromtimestamp(fallback_ts)


def find_identical_file(target_dir: Path, stem: str, ext: str, file_hash: str) -> Path | None:
    """Return an existing file named stem.ext, stem_1.ext, ... in target_dir with the same hash."""
    candidate = target_dir / f"{stem}{ext}"
    counter = 1
    while candidate.exists():
        if sha256_file(candidate) == file_hash:
            return candidate
        candidate = target_dir / f"{stem}_{counter}{ext}"
        counter += 1
    return None


def unique_group_stem(
    target_dir: Path, stem: str, exts: list[str], planned_paths: set[Path]
) -> str:
    candidate_stem = stem
    counter = 1
    while any(
        (target_dir / f"{candidate_stem}{ext}").exists()
        or (target_dir / f"{candidate_stem}{ext}") in planned_paths
        for ext in exts
    ):
        candidate_stem = f"{stem}_{counter}"
        counter += 1
    return candidate_stem


async def walk_dcim(conn: "AfcConnection", remote_dir: str = "/DCIM"):
    for entry in await conn.listdir(remote_dir):
        if entry in (".", ".."):
            continue
        full_path = f"{remote_dir}/{entry}"
        try:
            info = await conn.stat(full_path)
        except AfcFileNotFoundError:
            continue  # deleted on the iPhone (or moved to iCloud) since the listing
        if info.get("st_ifmt") == "S_IFDIR":
            async for item in walk_dcim(conn, full_path):
                yield item
        else:
            yield full_path, info


async def walk_edits(conn: "AfcConnection"):
    """Yield (original folder, original stem, remote path, info) for each edited version on the device."""
    try:
        folders = await conn.listdir(MUTATIONS_ROOT)
    except AfcException:
        return
    for folder in folders:
        for stem in await conn.listdir(f"{MUTATIONS_ROOT}/{folder}"):
            adjustments_dir = f"{MUTATIONS_ROOT}/{folder}/{stem}/Adjustments"
            try:
                names = await conn.listdir(adjustments_dir)
            except AfcException:
                continue
            for name in names:
                if Path(name).stem == "FullSizeRender" and Path(name).suffix.lower() in ALLOWED_EXTS:
                    remote_path = f"{adjustments_dir}/{name}"
                    try:
                        info = await conn.stat(remote_path)
                    except AfcFileNotFoundError:
                        continue
                    yield f"/DCIM/{folder}", stem, remote_path, info


class AfcConnection:
    """AFC connection to the iPhone that can be re-established after the device drops it."""

    def __init__(self) -> None:
        self.afc: AfcService | None = None
        self.device_label = ""

    async def connect(self) -> None:
        lockdown = await create_using_usbmux()
        name = lockdown.short_info.get("DeviceName") or "iPhone"
        model = lockdown.display_name or lockdown.short_info.get("ProductType")
        details = ", ".join(filter(None, [model, f"iOS {lockdown.product_version}"]))
        self.device_label = f'"{name}" ({details})'
        afc = AfcService(lockdown)
        await afc.__aenter__()
        self.afc = afc

    async def close(self) -> None:
        if self.afc is not None:
            with contextlib.suppress(Exception):
                await self.afc.aclose()
            self.afc = None

    async def reconnect(self) -> None:
        """Connect again; waits while the iPhone is gone from USB (e.g. after a USB reset)."""
        await self.close()
        deadline = time_module.monotonic() + RECONNECT_TIMEOUT_SECONDS
        while True:
            await asyncio.sleep(RECONNECT_DELAY_SECONDS)
            try:
                await self.connect()
                return
            except NoDeviceConnectedError:
                if time_module.monotonic() >= deadline:
                    raise

    async def _retry(self, operation, remote_path: str):
        """Run operation(afc); if the connection drops, reconnect and run it again."""
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                return await operation(self.afc)
            except CONNECTION_LOST_ERRORS:
                if attempt == MAX_ATTEMPTS:
                    raise
                print(
                    f"  Connection lost while reading {remote_path}, waiting up to "
                    f"{RECONNECT_TIMEOUT_SECONDS} s for the iPhone to reconnect "
                    f"(attempt {attempt + 1}/{MAX_ATTEMPTS})..."
                )
                await self.reconnect()

    async def listdir(self, remote_path: str) -> list[str]:
        return await self._retry(lambda afc: afc.listdir(remote_path), remote_path)

    async def stat(self, remote_path: str) -> dict:
        return await self._retry(lambda afc: afc.stat(remote_path), remote_path)

    async def pull(self, remote_path: str, local_path: Path) -> bool:
        """Download a file; False if it is no longer on the iPhone."""
        try:
            await self._retry(
                lambda afc: afc.pull(remote_path, str(local_path), progress_bar=False), remote_path
            )
        except AfcFileNotFoundError:
            print(f"Skipped, no longer on the iPhone: {remote_path}")
            return False
        return True


def collect_local_hashes(scan_dir: Path) -> dict[str, Path]:
    if not scan_dir.exists():
        raise FileNotFoundError(f"Directory does not exist: {scan_dir}")

    found_hashes: dict[str, Path] = {}
    count = 0
    for file_path in scan_dir.rglob("*"):
        if not file_path.is_file() or file_path.name.startswith("."):
            continue
        if file_path.suffix.lower() not in ALLOWED_EXTS:
            continue

        found_hashes.setdefault(sha256_file(file_path), file_path)
        count += 1
        if count % 250 == 0:
            print(f"  Hashed {count} local files...")
    return found_hashes


def archive_path(file_path: Path, dest_dir: Path) -> str:
    """Path relative to the archive, or absolute for files outside of it."""
    if file_path.is_relative_to(dest_dir):
        return str(file_path.relative_to(dest_dir))
    return str(file_path)


def scan_existing_folder(scan_dir: Path, state: SyncState, dry_run: bool) -> int:
    """Record files from a folder outside the archive, so they are not imported from the iPhone."""
    print(f"Scanning {scan_dir}...")
    found_hashes = collect_local_hashes(scan_dir)
    new_hashes = {h: path for h, path in found_hashes.items() if not state.has_hash(h)}
    if not dry_run:
        for file_hash, file_path in new_hashes.items():
            state.add_file(file_hash, str(file_path))

    prefix = "[DRY RUN] Would index" if dry_run else "Indexed"
    print(f"{prefix} {len(new_hashes)} new unique files from {scan_dir}.")
    return len(new_hashes)


def rescan_archive(dest_dir: Path, state: SyncState, dry_run: bool) -> None:
    """Bring the state in line with the files currently in the archive."""
    print(f"Rescanning archive at {dest_dir}...")
    active_hashes = collect_local_hashes(dest_dir)

    added = [h for h in active_hashes if not state.has_hash(h)]
    moved = []
    removed = []
    for file_hash, entry in state.files.items():
        if file_hash in active_hashes:
            if entry["local_path"] != archive_path(active_hashes[file_hash], dest_dir):
                moved.append(file_hash)
            continue
        local_path = entry["local_path"]
        # Entries from --scan-existing point outside the archive: keep them while the file exists.
        if local_path is not None and Path(local_path).is_absolute() and Path(local_path).exists():
            continue
        removed.append(file_hash)

    if not dry_run:
        for file_hash in removed:
            state.remove(file_hash)
        for file_hash in added + moved:
            state.add_file(file_hash, archive_path(active_hashes[file_hash], dest_dir))

    counts = f"{len(added)} new, {len(removed)} deleted, {len(moved)} moved files"
    print(f"[DRY RUN] Would update state: {counts}." if dry_run else f"Updated state: {counts}.")


async def sync_from_device(
    args: argparse.Namespace,
    dest_dir: Path,
    state_file: Path,
    state: SyncState,
) -> None:
    print("1. Connecting to iPhone over USB...")
    # Stop on SIGTERM/SIGHUP the same way as on Ctrl-C, so the state is saved.
    loop = asyncio.get_running_loop()
    main_task = asyncio.current_task()
    for sig in (signal.SIGTERM, signal.SIGHUP):
        loop.add_signal_handler(sig, main_task.cancel)

    conn = AfcConnection()
    await conn.connect()
    print(f"   Connected to {conn.device_label}")
    last_save = time_module.monotonic()
    try:
        groups = defaultdict(list)
        async for remote_path, info in walk_dcim(conn, "/DCIM"):
            p = Path(remote_path)
            if p.suffix.lower() not in ALLOWED_EXTS:
                continue
            group_key = (str(p.parent), p.stem.upper())
            groups[group_key].append((remote_path, info))

        edits = defaultdict(list)
        async for folder, stem, remote_path, info in walk_edits(conn):
            edits[(folder, stem.upper())].append((remote_path, info))

        new_count = 0
        dup_count = 0
        date_skipped_count = 0
        planned_paths: set[Path] = set()
        # Device path of an original -> its file in the archive (or planned file in a dry run) from this run.
        original_locations: dict[str, Path] = {}

        mtime_min = (args.date_from - timedelta(days=2)).timestamp() if args.date_from else None
        mtime_max = (args.date_to + timedelta(days=2)).timestamp() if args.date_to else None

        mode_label = "[DRY RUN] " if args.dry_run else ""
        print(f"2. {mode_label}Checking duplicates and processing Live Photo pairs...")

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_root = Path(tmp_dir)

            for (_, _), items in sorted(groups.items()):
                items.sort(key=lambda x: (Path(x[0]).suffix.lower() not in STILL_EXTS, x[0]))

                if mtime_min is not None or mtime_max is not None:
                    group_mtimes = [parse_mtime(info) for _, info in items]
                    if mtime_min is not None and max(group_mtimes) < mtime_min:
                        date_skipped_count += len(items)
                        continue
                    if mtime_max is not None and min(group_mtimes) > mtime_max:
                        date_skipped_count += len(items)
                        continue

                staged_items = []
                for remote_path, info in items:
                    size = int(info.get("st_size", 0))
                    if (remote_path, size) in state.seen:
                        dup_count += 1
                        continue

                    filename = Path(remote_path).name
                    tmp_file = tmp_root / filename
                    if not await conn.pull(remote_path, tmp_file):
                        continue

                    file_hash = sha256_file(tmp_file)
                    if state.has_hash(file_hash):
                        state.add_device_path(file_hash, remote_path, size)
                        tmp_file.unlink()
                        dup_count += 1
                        continue

                    ts = parse_mtime(info)
                    os.utime(tmp_file, (ts, ts))
                    staged_items.append((tmp_file, remote_path, ts, file_hash, size))

                if not staged_items:
                    continue

                primary_file, primary_remote, primary_ts, _, _ = staged_items[0]
                capture_dt = get_capture_date(primary_file, primary_ts)

                if (args.date_from and capture_dt < args.date_from) or (
                    args.date_to and capture_dt > args.date_to
                ):
                    for tmp_file, _, _, _, _ in staged_items:
                        tmp_file.unlink()
                    date_skipped_count += len(staged_items)
                    continue

                target_dir = dest_dir / capture_dt.strftime(args.folder_format)
                if not args.dry_run:
                    target_dir.mkdir(parents=True, exist_ok=True)

                base_stem = Path(primary_remote).stem

                # Files already in the archive under the same name (or a _N variant) are not copied again.
                matched_stem = None
                remaining_items = []
                for item in staged_items:
                    tmp_file, remote_path, _, file_hash, size = item
                    ext = Path(remote_path).suffix
                    existing = find_identical_file(target_dir, base_stem, ext, file_hash)
                    if existing is None:
                        remaining_items.append(item)
                        continue
                    tmp_file.unlink()
                    if not args.dry_run:
                        state.add_file(file_hash, archive_path(existing, dest_dir))
                        state.add_device_path(file_hash, remote_path, size)
                    print(f"Already in archive: {os.path.join(args.dest, existing.relative_to(dest_dir))}")
                    original_locations[remote_path] = existing
                    matched_stem = existing.stem
                    dup_count += 1
                staged_items = remaining_items
                if not staged_items:
                    continue

                group_exts = [Path(fn).suffix for _, fn, _, _, _ in staged_items]
                # Keep the remaining files of a Live Photo next to the matched one, if that name is free.
                if matched_stem is not None and unique_group_stem(
                    target_dir, matched_stem, group_exts, planned_paths
                ) == matched_stem:
                    shared_stem = matched_stem
                else:
                    shared_stem = unique_group_stem(target_dir, base_stem, group_exts, planned_paths)

                for tmp_file, remote_path, ts, file_hash, size in staged_items:
                    ext = Path(remote_path).suffix
                    final_path = target_dir / f"{shared_stem}{ext}"
                    display_path = os.path.join(args.dest, final_path.relative_to(dest_dir))
                    planned_paths.add(final_path)
                    original_locations[remote_path] = final_path

                    if args.dry_run:
                        tmp_file.unlink()
                        print(f"[DRY RUN] Would save: {display_path}")
                    else:
                        shutil.move(str(tmp_file), str(final_path))
                        os.utime(final_path, (ts, ts))
                        state.add_file(file_hash, archive_path(final_path, dest_dir))
                        state.add_device_path(file_hash, remote_path, size)
                        print(f"Saved: {display_path}")

                    new_count += 1

                if not args.dry_run and time_module.monotonic() - last_save >= STATE_SAVE_INTERVAL_SECONDS:
                    state.save(state_file)
                    last_save = time_module.monotonic()

            print(f"3. {mode_label}Processing edited versions (Photos, Hipstamatic, ...)...")

            def locate_original(remote_path: str, info: dict) -> Path | None:
                if remote_path in original_locations:
                    return original_locations[remote_path]
                file_hash = state.seen.get((remote_path, int(info.get("st_size", 0))))
                local_path = state.files[file_hash]["local_path"] if file_hash else None
                if local_path is None or Path(local_path).is_absolute():
                    return None  # unknown, or outside the archive (--scan-existing)
                path = dest_dir / local_path
                return path if path.exists() else None

            for group_key, edit_items in sorted(edits.items()):
                originals = sorted(
                    groups.get(group_key, []),
                    key=lambda x: (Path(x[0]).suffix.lower() not in STILL_EXTS, x[0]),
                )
                original = next(
                    (loc for loc in (locate_original(r, i) for r, i in originals) if loc), None
                )
                if original is None:
                    continue  # original not imported (outside date range, or not on the device)

                if (args.date_from or args.date_to) and original.exists():
                    capture_dt = get_capture_date(original, original.stat().st_mtime)
                    if (args.date_from and capture_dt < args.date_from) or (
                        args.date_to and capture_dt > args.date_to
                    ):
                        date_skipped_count += len(edit_items)
                        continue

                for remote_path, info in edit_items:
                    size = int(info.get("st_size", 0))
                    if (remote_path, size) in state.seen:
                        dup_count += 1
                        continue

                    ext = Path(remote_path).suffix
                    final_path = original.parent / f"{original.stem}{EDITED_SUFFIX}{ext}"
                    display_path = os.path.join(args.dest, final_path.relative_to(dest_dir))
                    tmp_file = tmp_root / final_path.name
                    if not await conn.pull(remote_path, tmp_file):
                        continue
                    file_hash = sha256_file(tmp_file)

                    if state.has_hash(file_hash) or (
                        final_path.exists() and sha256_file(final_path) == file_hash
                    ):
                        tmp_file.unlink()
                        if not args.dry_run:
                            if not state.has_hash(file_hash):
                                state.add_file(file_hash, archive_path(final_path, dest_dir))
                            state.add_device_path(file_hash, remote_path, size)
                        dup_count += 1
                        continue

                    replacing = final_path.exists()
                    if args.dry_run:
                        tmp_file.unlink()
                        print(f"[DRY RUN] Would {'replace' if replacing else 'save'}: {display_path}")
                    else:
                        # A re-edit replaces the previous edited version and its state entry.
                        old_local_path = archive_path(final_path, dest_dir)
                        for old_hash in [
                            h for h, e in state.files.items() if e["local_path"] == old_local_path
                        ]:
                            state.remove(old_hash)
                        final_path.parent.mkdir(parents=True, exist_ok=True)
                        shutil.move(str(tmp_file), str(final_path))
                        ts = parse_mtime(info)
                        os.utime(final_path, (ts, ts))
                        state.add_file(file_hash, old_local_path)
                        state.add_device_path(file_hash, remote_path, size)
                        print(f"{'Replaced' if replacing else 'Saved'}: {display_path}")

                    new_count += 1

                if not args.dry_run and time_module.monotonic() - last_save >= STATE_SAVE_INTERVAL_SECONDS:
                    state.save(state_file)
                    last_save = time_module.monotonic()

        if not args.dry_run:
            state.last_sync = datetime.now().astimezone().isoformat(timespec="seconds")
    finally:
        await conn.close()
        # Save even after an error, so files already imported are not imported again.
        if not args.dry_run:
            state.save(state_file)

    action_word = "Would import" if args.dry_run else "Imported"
    print(
        f"Done! {action_word} {new_count} new files, "
        f"skipped {dup_count} duplicates, skipped {date_skipped_count} outside date range."
    )


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Sync iPhone photos & Live Photos over USB into date folders."
    )
    parser.add_argument(
        "--dest",
        default=str(DEFAULT_DEST_DIR),
        help=f"Destination archive directory (default: {DEFAULT_DEST_DIR})",
    )
    parser.add_argument(
        "--date-from",
        type=lambda s: parse_cli_date(s, is_end=False),
        default=None,
        help="Only sync photos taken on or after this date (YYYY-MM-DD).",
    )
    parser.add_argument(
        "--date-to",
        type=lambda s: parse_cli_date(s, is_end=True),
        default=None,
        help="Only sync photos taken on or before this date (YYYY-MM-DD).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview changes without modifying files or .sync_state.json.",
    )
    parser.add_argument(
        "--rescan",
        action="store_true",
        help=(
            "Bring .sync_state.json in line with the files in --dest: add new files, remove "
            "deleted ones, update moved ones. Does not connect to the iPhone."
        ),
    )
    parser.add_argument(
        "--scan-existing",
        type=Path,
        metavar="DIR",
        help=(
            "Record the photos in DIR, a folder outside --dest, so they are not imported "
            "from the iPhone. Does not connect to the iPhone."
        ),
    )
    parser.add_argument(
        "--folder-format",
        default=DEFAULT_FOLDER_FORMAT,
        help=(
            "strftime format for the folders below --dest, built from the capture date; "
            "'/' creates subfolders, an empty string stores all files directly in --dest "
            f"(default: {DEFAULT_FOLDER_FORMAT.replace('%', '%%')})."
        ),
    )
    args = parser.parse_args()

    if args.date_from and args.date_to and args.date_from > args.date_to:
        parser.error("--date-from cannot be later than --date-to.")

    sample_folder = Path(datetime(2000, 1, 1).strftime(args.folder_format))
    if sample_folder.is_absolute() or ".." in sample_folder.parts:
        parser.error("--folder-format must be a relative path without '..'.")

    dest_dir: Path = Path(args.dest).expanduser().resolve()
    state_file = dest_dir / ".sync_state.json"

    if not args.dry_run:
        dest_dir.mkdir(parents=True, exist_ok=True)

    scan_dir = args.scan_existing.expanduser().resolve() if args.scan_existing else None
    if scan_dir is not None and scan_dir.is_relative_to(dest_dir):
        parser.error("--scan-existing is for folders outside --dest; use --rescan for --dest.")

    state = SyncState.load(state_file)

    if args.rescan:
        rescan_archive(dest_dir, state, args.dry_run)

    if scan_dir is not None:
        scan_existing_folder(scan_dir, state, args.dry_run)

    # --rescan and --scan-existing are maintenance runs and do not sync from the iPhone.
    if args.rescan or scan_dir is not None:
        if not args.dry_run:
            state.save(state_file)
        return

    try:
        asyncio.run(sync_from_device(args, dest_dir, state_file, state))
    except (KeyboardInterrupt, asyncio.CancelledError):
        saved = "" if args.dry_run else " The state of all files imported so far was saved."
        print(f"\nSync stopped.{saved}")
        sys.exit(130)
    except CONNECTION_LOST_ERRORS as exc:
        problem = (
            "No iPhone found." if isinstance(exc, NoDeviceConnectedError)
            else "The connection to the iPhone was lost."
        )
        saved = "" if args.dry_run else " Files imported so far are saved."
        print(
            f"\n{problem}{saved} Connect the iPhone by USB, unlock it, "
            "tap \"Trust\" if asked and start the sync again."
        )
        sys.exit(1)


if __name__ == "__main__":
    main()
