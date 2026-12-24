# sync_photos

Copies photos and videos from an iPhone over USB into a local archive sorted into `YYYY/MM` folders. Live Photos (the still image and its video) stay together under the same name, and files that were already imported are skipped.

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

# Index an existing photo collection so its files are not imported again (no iPhone needed)
./sync_photos.py --scan-existing ~/Pictures/OldPhotos --offline-only

# Forget files that were deleted from the archive, so they can be imported again
./sync_photos.py --prune-state --offline-only
```

## Options

| Option | Description |
|---|---|
| `--dest DIR` | Archive folder. Default: `~/Pictures/iPhone_Archive`. |
| `--date-from YYYY-MM-DD` | Only import photos taken on or after this date. |
| `--date-to YYYY-MM-DD` | Only import photos taken on or before this date. |
| `--dry-run` | Show what would be done without writing any files or the state file. |
| `--scan-existing [DIR]` | Hash the files in `DIR` (default: `--dest`) and record them as already imported. |
| `--prune-state` | Remove hashes of files that are no longer in `--dest` from the state file. |
| `--offline-only` | Run only `--scan-existing` and/or `--prune-state`, without connecting to the iPhone. |

## How it works

1. **Find files.** Walks `/DCIM` on the iPhone and keeps these file types: `.heic .jpg .jpeg .png .gif .tif .tiff .dng .mov .mp4`.
2. **Group Live Photos.** Files in the same folder with the same base name (e.g. `IMG_0001.HEIC` + `IMG_0001.MOV`) form one group. The still image is the group's primary file.
3. **Skip duplicates.** Each file is first looked up by its device path and size. If that is unknown, the file is downloaded and its SHA-256 hash is compared with the hashes of all files imported before.
4. **Find the date.** The capture date comes from the EXIF data of the primary file (`DateTimeOriginal`, `DateTimeDigitized`, `DateTime`). If there is none, the file's modification time on the device is used. With a date filter, groups whose modification time is more than 2 days outside the range are skipped before downloading.
5. **Save.** Files go to `<dest>/YYYY/MM/` with their original names and modification times. If a name already exists, all files of the group get the same suffix (`IMG_0001_1.HEIC`, `IMG_0001_1.MOV`).

## State file

`<dest>/.sync_state.json` records what has been imported:

- `hashes`: SHA-256 hashes of imported files
- `seen_paths`: device paths with file size (`/DCIM/100APPLE/IMG_0001.HEIC:123456`) for fast skipping without downloading

Deleting the state file causes all files on the iPhone to be downloaded and hashed again. Without it, files that are already in the archive are imported a second time, unless you run `--scan-existing` first.
`--prune-state` also clears `seen_paths`, so the next sync re-checks every file by hash.
