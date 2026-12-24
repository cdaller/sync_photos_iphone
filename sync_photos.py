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
import tempfile

from PIL import ExifTags, Image
from pillow_heif import register_heif_opener
from pymobiledevice3.exceptions import ConnectionTerminatedError
from pymobiledevice3.lockdown import create_using_usbmux
from pymobiledevice3.services.afc import AfcService

register_heif_opener()

DEFAULT_DEST_DIR = Path.home() / "Pictures" / "iPhone_Archive"
DEFAULT_FOLDER_FORMAT = "%Y/%m"
ALLOWED_EXTS = {
    ".heic", ".jpg", ".jpeg", ".png", ".gif",
    ".tif", ".tiff", ".dng", ".mov", ".mp4"
}
STILL_EXTS = {".heic", ".jpg", ".jpeg", ".png", ".tif", ".tiff", ".dng"}
EXIF_DATE_TAGS = {"DateTimeOriginal", "DateTimeDigitized", "DateTime"}
MAX_PULL_ATTEMPTS = 3
RECONNECT_DELAY_SECONDS = 2


def parse_cli_date(value: str, is_end: bool = False) -> datetime:
    try:
        parsed_date = datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"Invalid date '{value}'. Expected format: YYYY-MM-DD"
        ) from exc
    return datetime.combine(parsed_date, time.max if is_end else time.min)


def load_state(state_file: Path) -> dict:
    if state_file.exists():
        return json.loads(state_file.read_text())
    return {"hashes": [], "seen_paths": []}


def save_state(state_file: Path, state: dict) -> None:
    state_file.write_text(json.dumps(state, indent=2))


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


async def walk_dcim(afc: AfcService, remote_dir: str = "/DCIM"):
    for entry in await afc.listdir(remote_dir):
        if entry in (".", ".."):
            continue
        full_path = f"{remote_dir}/{entry}"
        info = await afc.stat(full_path)
        if info.get("st_ifmt") == "S_IFDIR":
            async for item in walk_dcim(afc, full_path):
                yield item
        else:
            yield full_path, info


class AfcConnection:
    """AFC connection to the iPhone that can be re-established after the device drops it."""

    def __init__(self) -> None:
        self.afc: AfcService | None = None

    async def connect(self) -> None:
        lockdown = await create_using_usbmux()
        afc = AfcService(lockdown)
        await afc.__aenter__()
        self.afc = afc

    async def close(self) -> None:
        if self.afc is not None:
            with contextlib.suppress(Exception):
                await self.afc.aclose()
            self.afc = None

    async def reconnect(self) -> None:
        await self.close()
        await asyncio.sleep(RECONNECT_DELAY_SECONDS)
        await self.connect()


async def pull_remote_file(conn: AfcConnection, remote_path: str, local_path: Path) -> None:
    for attempt in range(1, MAX_PULL_ATTEMPTS + 1):
        try:
            await conn.afc.pull(remote_path, str(local_path), progress_bar=False)
            return
        except ConnectionTerminatedError:
            if attempt == MAX_PULL_ATTEMPTS:
                raise
            print(
                f"  Connection lost while reading {remote_path}, "
                f"reconnecting (attempt {attempt + 1}/{MAX_PULL_ATTEMPTS})..."
            )
            await conn.reconnect()


def collect_local_hashes(scan_dir: Path) -> set[str]:
    if not scan_dir.exists():
        raise FileNotFoundError(f"Directory does not exist: {scan_dir}")

    found_hashes = set()
    count = 0
    for file_path in scan_dir.rglob("*"):
        if not file_path.is_file() or file_path.name.startswith("."):
            continue
        if file_path.suffix.lower() not in ALLOWED_EXTS:
            continue

        found_hashes.add(sha256_file(file_path))
        count += 1
        if count % 250 == 0:
            print(f"  Hashed {count} local files...")
    return found_hashes


def scan_existing_archive(scan_dir: Path, known_hashes: set[str], dry_run: bool) -> int:
    print(f"Scanning existing archive at {scan_dir}...")
    found_hashes = collect_local_hashes(scan_dir)
    new_hashes = found_hashes - known_hashes
    known_hashes.update(new_hashes)

    prefix = "[DRY RUN] Would index" if dry_run else "Indexed"
    print(f"{prefix} {len(new_hashes)} new unique files from {scan_dir}.")
    return len(new_hashes)


def prune_state_hashes(
    dest_dir: Path, known_hashes: set[str], seen_paths: set[str], dry_run: bool
) -> int:
    print(f"Pruning state against files currently in {dest_dir}...")
    active_hashes = collect_local_hashes(dest_dir)
    stale_hashes = known_hashes - active_hashes

    prefix = "[DRY RUN] Would prune" if dry_run else "Pruned"
    print(
        f"{prefix} {len(stale_hashes)} deleted file hashes "
        f"(keeping {len(known_hashes & active_hashes)} active hashes)."
    )

    if not dry_run:
        known_hashes.intersection_update(active_hashes)
        seen_paths.clear()

    return len(stale_hashes)


async def sync_from_device(
    args: argparse.Namespace,
    dest_dir: Path,
    state_file: Path,
    state: dict,
    known_hashes: set[str],
    seen_paths: set[str],
) -> None:
    print("1. Connecting to iPhone over USB...")
    conn = AfcConnection()
    await conn.connect()
    try:
        groups = defaultdict(list)
        async for remote_path, info in walk_dcim(conn.afc, "/DCIM"):
            p = Path(remote_path)
            if p.suffix.lower() not in ALLOWED_EXTS:
                continue
            group_key = (str(p.parent), p.stem.upper())
            groups[group_key].append((remote_path, info))

        new_count = 0
        dup_count = 0
        date_skipped_count = 0
        planned_paths: set[Path] = set()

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
                    path_key = f"{remote_path}:{info.get('st_size', 0)}"
                    if path_key in seen_paths:
                        dup_count += 1
                        continue

                    filename = Path(remote_path).name
                    tmp_file = tmp_root / filename
                    await pull_remote_file(conn, remote_path, tmp_file)

                    file_hash = sha256_file(tmp_file)
                    if file_hash in known_hashes:
                        seen_paths.add(path_key)
                        tmp_file.unlink()
                        dup_count += 1
                        continue

                    ts = parse_mtime(info)
                    os.utime(tmp_file, (ts, ts))
                    staged_items.append((tmp_file, filename, ts, file_hash, path_key))

                if not staged_items:
                    continue

                primary_file, primary_name, primary_ts, _, _ = staged_items[0]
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

                base_stem = Path(primary_name).stem
                group_exts = [Path(fn).suffix for _, fn, _, _, _ in staged_items]
                shared_stem = unique_group_stem(target_dir, base_stem, group_exts, planned_paths)

                for tmp_file, orig_name, ts, file_hash, path_key in staged_items:
                    ext = Path(orig_name).suffix
                    final_path = target_dir / f"{shared_stem}{ext}"
                    display_path = os.path.join(args.dest, final_path.relative_to(dest_dir))
                    planned_paths.add(final_path)

                    if args.dry_run:
                        tmp_file.unlink()
                        print(f"[DRY RUN] Would save: {display_path}")
                    else:
                        shutil.move(str(tmp_file), str(final_path))
                        os.utime(final_path, (ts, ts))
                        known_hashes.add(file_hash)
                        seen_paths.add(path_key)
                        print(f"Saved: {display_path}")

                    new_count += 1
    finally:
        await conn.close()
        # Save even after an error, so files already imported are not imported again.
        if not args.dry_run:
            state["hashes"] = sorted(known_hashes)
            state["seen_paths"] = sorted(seen_paths)
            save_state(state_file, state)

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
        "--scan-existing",
        type=Path,
        nargs="?",
        const=DEFAULT_DEST_DIR,
        help="Hash existing local photos (defaults to --dest if no path given) to prevent re-importing.",
    )
    parser.add_argument(
        "--prune-state",
        action="store_true",
        help="Remove hashes from .sync_state.json for files no longer present in --dest.",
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
    parser.add_argument(
        "--offline-only",
        action="store_true",
        help="Run --scan-existing and/or --prune-state without connecting to an iPhone.",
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

    state = load_state(state_file)
    known_hashes = set(state["hashes"])
    seen_paths = set(state["seen_paths"])

    if args.prune_state:
        prune_state_hashes(dest_dir, known_hashes, seen_paths, args.dry_run)

    if args.scan_existing is not None:
        scan_target = (
            dest_dir
            if args.scan_existing == DEFAULT_DEST_DIR
            else args.scan_existing.expanduser().resolve()
        )
        scan_existing_archive(scan_target, known_hashes, args.dry_run)

    if (args.prune_state or args.scan_existing is not None) and not args.dry_run:
        state["hashes"] = sorted(known_hashes)
        state["seen_paths"] = sorted(seen_paths)
        save_state(state_file, state)

    if args.offline_only:
        return

    asyncio.run(
        sync_from_device(args, dest_dir, state_file, state, known_hashes, seen_paths)
    )


if __name__ == "__main__":
    main()
