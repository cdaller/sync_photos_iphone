# sync_photos

Copies photos and videos from an iPhone over USB into a local archive sorted into date folders (`YYYY/MM` by default). Live Photos (the still image and its video) stay together under the same name, edited versions (Photos app, Hipstamatic, …) are saved next to their original, and files that were already imported are skipped.

## Requirements

- [uv](https://docs.astral.sh/uv/). It installs Python and all dependencies (`pillow`, `pillow-heif`, `pymobiledevice3`) automatically from the script header.
- An iPhone connected by USB, **unlocked**, and set to trust this computer ("Trust This Computer" prompt).

## Usage

```sh
uv run sync_photos.py [options]
# or
./sync_photos.py [options]
```

Examples:

```sh
# Preview what would be imported
./sync_photos.py --dry-run

# Import everything into the default archive (~/Pictures/iPhone_Archive)
./sync_photos.py

# Import only photos taken in 2026 into a custom folder
./sync_photos.py --dest /Volumes/Photos/iPhone --date-from 2026-01-01 --date-to 2026-12-31

# Use one folder per day: 2026/11/24/
./sync_photos.py --folder-format "%Y/%m/%d"

# Index an existing photo collection so its files are not imported again (no iPhone needed)
./sync_photos.py --scan-existing ~/Pictures/OldPhotos

# Update the state after adding, moving or deleting files in the archive
# (deleted files can then be imported again)
./sync_photos.py --rescan
```

## Window

For use without a terminal, double-click **`Sync iPhone Photos.command`** in Finder (or run `./sync_photos_gui.py`). The window lets you pick the archive folder, an optional date range, the folder structure and a preview mode, shows the progress, and has a Stop button. The maintenance runs (`--rescan`, `--scan-existing`) are under "Advanced". The last settings are remembered in `~/Library/Application Support/sync_photos/gui_settings.json`.

## Options

| Option | Description |
|---|---|
| `--dest DIR` | Archive folder. Default: `~/Pictures/iPhone_Archive`. |
| `--date-from YYYY-MM-DD` | Only import photos taken on or after this date. |
| `--date-to YYYY-MM-DD` | Only import photos taken on or before this date. |
| `--folder-format FMT` | Folder structure below `--dest`, built from the capture date. Default: `%Y/%m`. See [Folder format](#folder-format). |
| `--dry-run` | Show what would be done without writing any files or the state file. |
| `--rescan` | Bring the state file in line with the files in `--dest`: add new files, remove deleted ones, update moved ones. Does not sync. |
| `--scan-existing DIR` | Record the photos in `DIR`, a folder outside `--dest`, so they are not imported from the iPhone. Does not sync. |

`--rescan` and `--scan-existing` are maintenance runs: they work without the iPhone and exit afterwards. Run the script again without them to sync.

## How it works

1. **Find files.** Walks `/DCIM` on the iPhone and keeps these file types: `.heic .jpg .jpeg .png .gif .tif .tiff .dng .mov .mp4`.
2. **Group Live Photos.** Files in the same folder with the same base name (e.g. `IMG_0001.HEIC` + `IMG_0001.MOV`) form one group. The still image is the group's primary file.
3. **Skip duplicates.** Each file is first looked up by its device path and size. If that is unknown, the file is downloaded and its SHA-256 hash is compared with the hashes of all files imported before.
4. **Find the date.** The capture date comes from the EXIF data of the primary file (`DateTimeOriginal`, `DateTimeDigitized`, `DateTime`). If there is none, the file's modification time on the device is used. With a date filter, groups whose modification time is more than 2 days outside the range are skipped before downloading.
5. **Save.** Files go to `<dest>/<folder-format>/` with their original names and modification times. If a file with the same name (or a `_1`, `_2`, … variant) already exists and has the same content, the file is not copied again, only recorded in the state. If a name exists with different content, all files of the group get the same suffix (`IMG_0001_1.HEIC`, `IMG_0001_1.MOV`).

## Edited photos

Edits made in the Photos app or in apps like Hipstamatic do not change the file in `/DCIM`. The original stays untouched, and iOS stores the edited version separately in `/PhotoData/Mutations/DCIM/<folder>/<name>/Adjustments/FullSizeRender.<ext>`.

The script copies both: the original under its own name and the edited version next to it with `_edited` added:

```
2026/12/IMG_9885.JPG          original
2026/12/IMG_9885_edited.jpg   with Hipstamatic filter
```

- Edited Live Photos also get their edited video (`IMG_xxxx_edited.mov`).
- The edited version always goes into the folder of its original, also when the photo was edited after the original was synced, or when the original got a `_1` name.
- If a photo is edited again after a sync, the next sync replaces `_edited` with the new version.
- Reverting an edit on the iPhone does not delete `_edited` from the archive.
- The edit settings (`Adjustments.plist`) are not copied; only the editing app can read them.

## Stopping a sync

A sync can be stopped at any time:

- **Ctrl-C, `kill`, closing the terminal** (SIGINT, SIGTERM, SIGHUP): the script stops cleanly and saves the state of all files imported so far.
- **`kill -9`, crash, power loss**: the state is also saved every 10 seconds during the sync, so at most the last few seconds are missing. On the next run those files are recognised as already in the archive by their content.

The state file is written to a temporary file first and then swapped in, so it is never left half-written.

## Folder format

`--folder-format` takes a Python [`strftime`](https://docs.python.org/3/library/datetime.html#strftime-and-strptime-format-codes) format string that is filled in with the capture date. A `/` creates subfolders below `--dest`.

| `--folder-format` | Example folder |
|---|---|
| `%Y/%m` *(default)* | `2026/11/` |
| `%Y/%m/%d` | `2026/11/24/` |
| `%Y/%Y-%m` | `2026/2026-11/` |
| `%Y-%m-%d` | `2026-11-24/` |
| `fotos_%Y-%m` | `fotos_2026-11/` |
| `%Y/fotos_%Y-%m` | `2026/fotos_2026-11/` |
| `%Y/%m - %B` | `2026/11 - November/` (month name follows the system language) |
| `""` | all files directly in `--dest` |

Text that is not a placeholder is copied as is; write `%%` for a literal `%`.

Common placeholders: `%Y` year, `%m` month (01–12), `%d` day, `%B`/`%b` full/short month name, `%j` day of the year, `%V` ISO week number.

Absolute paths and `..` are rejected, so files always stay inside `--dest`. Changing the format later does not move files that are already in the archive. The duplicate check uses file hashes, not paths, so nothing is imported twice.

## State file

`<dest>/.sync_state.json` records what has been imported, keyed by the SHA-256 hash of each file:

```json
{
  "version": 2,
  "last_sync": "2026-12-24T12:45:41+01:00",
  "files": {
    "3f9a…c21e": {
      "local_path": "2026/11/IMG_9803.HEIC",
      "device_paths": [
        { "path": "/DCIM/100APPLE/IMG_9803.HEIC", "size": 3143362 }
      ]
    }
  }
}
```

- `last_sync`: local time when the last sync from the iPhone completed. Dry runs, interrupted syncs and maintenance runs (`--rescan`, `--scan-existing`) do not change it.
- `local_path`: where the file is in the archive, relative to `--dest`. Files indexed by `--scan-existing` from outside `--dest` have an absolute path. `null` means unknown (hashes converted from the old format).
- `device_paths`: the iPhone files with this hash and their size in bytes. Files whose path and size are listed here are skipped without downloading. A duplicate on the iPhone adds its path to the existing entry.

Deleting the state file causes all files on the iPhone to be downloaded and hashed again. Files that are already in the archive under their original name are recognised by their content and not copied again. Files that were renamed or moved in the archive are imported a second time, unless you run `--rescan` first.

`--rescan` adds files in `--dest` that are not in the state yet, removes the entries (with their device paths) of files that are no longer in `--dest`, and updates `local_path` for files that were moved within `--dest`. Entries from `--scan-existing` (absolute paths outside `--dest`) are kept as long as their file exists.

`version` is the format version of the file. An older version is converted automatically; a newer one (written by a newer script) stops the script with an error instead of being overwritten.

A state file in the old format (version 1: `hashes` and `seen_paths` lists, no `version` field) is converted automatically. The old device paths cannot be linked to a hash and are dropped, so those files are downloaded and hashed once more on the next sync; no duplicates are created.
