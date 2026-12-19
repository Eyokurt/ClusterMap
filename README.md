<div align="center">

# ClusterMap

**See your disk down to the cluster. Put your files exactly where you want them.**

A transparent disk map, drag-and-drop file placer and defragmentation engine for Windows NTFS.

![Python](https://img.shields.io/badge/Python-3.12%20%7C%203.13-3776AB?logo=python&logoColor=white)
![PySide6](https://img.shields.io/badge/Qt-PySide6-41CD52?logo=qt&logoColor=white)
![Windows](https://img.shields.io/badge/Windows-10%20%7C%2011-0078D6?logo=windows&logoColor=white)
![Linux](https://img.shields.io/badge/Linux-ext4%20%7C%20XFS%20%7C%20btrfs%20view--only-FCC624?logo=linux&logoColor=black)
![License](https://img.shields.io/badge/license-MIT-green)

<img src="docs/img/main.png" alt="ClusterMap main window" width="100%">

</div>

---

## Why ClusterMap?

Most defragmenters are a black box: you press "Optimize", wait, and never see what happened.
ClusterMap projects **every cluster** of the volume onto a color-coded grid and shows, live, where each file sits, how fragmented it is and where it is being moved.

| Before | After (Smart 3-Phase optimization) |
| :---: | :---: |
| <img src="docs/img/map_before.png" width="100%"> | <img src="docs/img/map_after.png" width="100%"> |
| Scattered files, 40 fragmented | Laid out folder by folder, free space in one block |

> Colors are top-level folders (TreeSize style): blue Games, green Media, purple Design, red System & Locked, and so on.
> Map rows run from the outer ring of the platter (fast) to the inner ring (slow).

## ClusterMap vs. built-in defragmenters

Windows ships **Optimize Drives** (`defrag.exe`). Linux has per-filesystem tools such as `e4defrag` (ext4), `xfs_fsr` (XFS) and `btrfs filesystem defragment`. They are good at their main job, which is reducing fragmentation in the background. ClusterMap is built for a different job: **seeing and controlling where data lives on the disk.**

| | ClusterMap | Windows Optimize Drives | Linux (`e4defrag`, `xfs_fsr`, `btrfs defrag`) |
| --- | --- | --- | --- |
| Filesystems | NTFS (Linux: ext4 / XFS / btrfs, view only) | NTFS, ReFS (limited) | ext4 / XFS / Btrfs, each with its own tool |
| Visual cluster map | Yes, live, zoomable | No (removed after Windows XP) | No |
| See which file is where | Yes, per file and per folder | No | No (`filefrag` lists extents as text) |
| Choose where a file goes | Yes, drag and drop to any row | No | No |
| Put a folder on the fast outer ring | Yes | No | No |
| Group files by folder | Yes (Smart 3-Phase, Group & Zone) | No | No |
| Preview before writing | Yes, dry run shown on the map | Analyze only (fragmentation percentage) | `e4defrag -c` reports a score only |
| Read-speed estimate per position | Yes, plus a real unbuffered benchmark | No | No |
| Live view of other programs' writes | Yes (bitmap watcher) | No | No |
| Free space consolidation | Yes | Yes (`defrag /X`) | Depends on the filesystem |
| Scheduled background runs | No | Yes | Through cron or systemd timers |
| SSD handling | Warns and avoids needless writes | Sends TRIM (retrim) | `fstrim`, separate from defrag |
| Moves files with | `FSCTL_MOVE_FILE` (same API as Windows) | `FSCTL_MOVE_FILE` | Filesystem-specific ioctls |

**Use the built-in tool** when you just want the disk kept healthy on a schedule.
**Use ClusterMap** when you want to see the layout, put a game or a project folder on the fastest part of an HDD, or understand why a disk is slow.

> On Linux, ClusterMap shows the layout of ext4, XFS and btrfs volumes but never moves anything on them (see [Linux](#linux)).

## Features

- **Cluster map:** free space, MFT and system regions, locked and fragmented files, and folder or file-type groups on one screen, with zoom and pan.
- **Drag-and-drop placement:** drag a file from the table, or a whole folder from the legend, onto any row of the map.
  - **Evacuate and place:** movable files in the target area are moved aside; locked files are left alone.
  - **Nearest free gap:** files go into the closest free run without disturbing their neighbours.
- **Three optimization modes:**
  - **Smart 3-Phase:** large folders go to the outer ring, small files are packed by size toward the inner area.
  - **Group & Zone:** each top-level folder gets its own zone.
  - **Quick defrag:** only fragmented files are joined.
- **Preview:** the algorithm runs dry and the result is drawn on the map. Nothing is written to disk.
- **Read-speed estimate:** while you drag, the panel shows the expected MB/s at the drop position. You can also measure real unbuffered read speed.
- **Live watcher:** the NTFS bitmap is polled, so writes by other programs (for example Windows Defrag) show up on the map as they happen.
- **Simulation drive (`SIM:`):** needs no Administrator rights and never touches a real disk. Ideal for trying things out.

## How Smart 3-Phase optimization works

```mermaid
flowchart LR
    A[Scan] --> B[Plan<br/>compute the final<br/>layout up front]
    B --> C[Phase 1<br/>evacuate small files<br/>from the outer ring]
    C --> D[Phase 2<br/>lay out large folders<br/>in 64 MB slices]
    D --> E[Phase 3<br/>pack small files<br/>by size]
    E --> F[Fill the<br/>remaining gaps]
```

The algorithm is designed to avoid needless moves:

- **It leaves ordered data alone.** A file that is already in order stays in place, even if a few small files have slipped in between its pieces. Running the optimization a second time moves nothing.
- **It slides instead of parking.** A large file that has to shift by a few clusters is moved forward piece by piece into the free space in front of it, rather than being parked at the far end of the disk and brought back.
- **It works around locked files.** Files over 64 MB are placed slice by slice between locked system files.

## Safety

ClusterMap **never writes raw disk sectors**. Every query and every move goes through the official Windows NTFS defragmentation API (`kernel32.dll` → `DeviceIoControl`):

`FSCTL_GET_NTFS_VOLUME_DATA` · `FSCTL_GET_VOLUME_BITMAP` · `FSCTL_GET_RETRIEVAL_POINTERS` · `FSCTL_MOVE_FILE`

This is the same API that Windows Optimize Drives uses. The filesystem performs each move atomically, so a file is not corrupted even if a job is interrupted.

- **Read-only by default.** On real drives, scanning and viewing are always allowed. Optimizing, placing, packing and emptying the Recycle Bin stay blocked until you switch off **Read-only** in the top bar.
- **Confirmation before every write.**
- **SSD warning.** File position does not affect SSD speed, so a move only adds wear. You are warned before it happens.
- **Safe stop with `Esc`.** The current move finishes, then the job stops.

### Drive support

| Drive | Support |
| --- | --- |
| NTFS HDD | Full: scan, view, optimize, place files |
| NTFS SSD | Scan and view; warning before any move |
| NTFS, type unknown | Shown as unknown (common behind USB bridges and RAID drivers); warning before any move |
| FAT32 / exFAT / ReFS | Listed but disabled. Only NTFS is supported |
| ext4 / XFS / btrfs (Linux) | View only: scan, map, preview. Every write is refused |
| btrfs on several devices, RAID0/5/6/10 | Listed but disabled |

## Installation

**Requirements:** Windows 10/11 x64 (Linux: ext4/XFS/btrfs view only), Python 3.12 or 3.13, and [`uv`](https://docs.astral.sh/uv/) (recommended) or `pip`.

```powershell
git clone https://github.com/Eyokurt/ClusterMap.git
cd ClusterMap
uv venv --python 3.12
uv pip install -e ".[dev]"
```

| Command | What it does |
| --- | --- |
| `uv run clustermap` | Start the app (same as `uv run python -m clustermap`) |
| `.\run.bat` | Start in simulation mode (no Administrator rights needed) |
| `.\run_as_admin.bat` | Start elevated, for real NTFS drives |
| `uv run pytest -v` | Run the test suite |

### Linux

On Linux, mounted **ext4**, **XFS** and **btrfs** volumes appear in the drive list marked *view only*. ClusterMap reads each file's layout with the `FIEMAP` ioctl, which works on any file you can read. ext4 and XFS need no root access and no block device is opened; btrfs needs one read-only step as root (below). You get the cluster map, fragment counts, the folder legend and the dry-run preview. Optimize, drag-and-drop, packing and emptying the trash are disabled, and the backend refuses any move, because Linux has no safe interface for putting a file at a chosen physical position.

Limits:

- **ext4/XFS metadata is not drawn.** Inode tables, the journal and XFS allocation groups are not files, so they appear as free space. The log reports how much used space the map does not cover.
- **Unreadable files are skipped** (for example `lost+found` or other users' private files) and listed under *Problems & Locked*.
- **Virtual devices** (LVM, LUKS, RAID, loop) are marked as such: block numbers there are positions in the virtual device, not on the platter.
- **btrfs asks for your password.** FIEMAP returns btrfs logical addresses. To turn them into disk positions, ClusterMap reads the chunk tree once with `pkexec btrfs inspect-internal dump-tree -t chunk <device>` (read-only) and caches it until the filesystem allocates or frees a chunk. Metadata chunks are drawn as system areas.
- **btrfs limits.** Only single-device filesystems with the `single`, `DUP` or `RAID1` profile are supported (mirrored data is drawn at its first copy). Blocks shared by snapshots or reflinks are drawn once and reported in the log. Compressed files are drawn at their uncompressed size, so their footprint is approximate. When only subvolumes are mounted (for example `@` on `/` and `@home` on `/home`), every mounted subvolume is scanned, while unmounted nested subvolumes and snapshots are skipped so the same files are not listed many times. Mounting the top-level subvolume (`subvolid=5`) shows everything.
- The preview shows a hypothetical layout that can only be applied on Windows.

On macOS and other systems, the app runs with the `SIM:` drive only.

```bash
uv sync --extra dev
uv run clustermap
uv run pytest
```

Tests that need the Windows API are marked `windows_only`, and tests of the Linux backend and fallback are marked `linux_only` (see `tests/conftest.py`). Each set is skipped on the other platform.

### Checks and CI

CI (`.github/workflows/ci.yml`) runs on every push and pull request: ruff and ty, the test suite on Linux and Windows with Python 3.12 and 3.13, then a wheel build that is installed and imported in a clean environment. The same checks locally:

```bash
uv sync --locked --extra dev
uv run ruff check src tests
uv run ty check
uv run pytest
uv build
```

Workflow files are checked locally, not in CI, with actionlint, zizmor and pinact (every action must be pinned to a full commit SHA):

```bash
uvx --from actionlint-py actionlint
uvx zizmor .github/workflows
go run github.com/suzuki-shunsuke/pinact/v5/cmd/pinact@v5.0.2 run --check
```

## Keyboard shortcuts

| Key | Action |
| --- | --- |
| `F5` | Scan the selected drive |
| `Esc` | Safely stop the running job |
| `Ctrl+F` | Jump to the file filter |
| Mouse wheel / right-drag | Zoom / pan the map |

## Contributors

- [@Eyokurt](https://github.com/Eyokurt)
- [@mertemr](https://github.com/mertemr): read-only mode, write safety, Linux support (simulation, ext4/XFS/btrfs viewer), CI

## License

MIT. See [LICENSE](LICENSE).
