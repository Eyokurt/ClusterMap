<div align="center">

# ClusterMap

**See your disk down to the cluster. Put your files exactly where you want them.**

A transparent disk map, drag-and-drop file placer and defragmentation engine for Windows NTFS.

![Python](https://img.shields.io/badge/Python-3.12%20%7C%203.13-3776AB?logo=python&logoColor=white)
![PySide6](https://img.shields.io/badge/Qt-PySide6-41CD52?logo=qt&logoColor=white)
![Windows](https://img.shields.io/badge/Windows-10%20%7C%2011-0078D6?logo=windows&logoColor=white)
![Linux](https://img.shields.io/badge/Linux-simulation-FCC624?logo=linux&logoColor=black)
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
| Filesystems | NTFS | NTFS, ReFS (limited) | ext4 / XFS / Btrfs, each with its own tool |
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

> On Linux, ClusterMap currently runs in simulation mode only. It does not read or move files on ext4, XFS or Btrfs.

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

## Installation

**Requirements:** Windows 10/11 x64 (Linux: simulation only), Python 3.12 or 3.13, and [`uv`](https://docs.astral.sh/uv/) (recommended) or `pip`.

```powershell
git clone https://github.com/Eyokurt/ClusterMap.git
cd ClusterMap
uv venv --python 3.12
uv pip install -e ".[dev]"
```

| Command | What it does |
| --- | --- |
| `.\run.bat` | Start in simulation mode (no Administrator rights needed) |
| `.\run_as_admin.bat` | Start elevated, for real NTFS drives |
| `uv run pytest -v` | Run the test suite |

### Linux and macOS

The real-disk features depend on the Windows NTFS API. On other systems the app runs with the `SIM:` drive only: real drives are not listed and no device is opened.

```bash
uv sync --extra dev
uv run python -m clustermap
uv run pytest
```

Tests that need the Windows API are marked `windows_only`, and tests of the Linux fallback are marked `linux_only` (see `tests/conftest.py`). Each set is skipped on the other platform.

## Keyboard shortcuts

| Key | Action |
| --- | --- |
| `F5` | Scan the selected drive |
| `Esc` | Safely stop the running job |
| `Ctrl+F` | Jump to the file filter |
| Mouse wheel / right-drag | Zoom / pan the map |

## Contributors

- [@Eyokurt](https://github.com/Eyokurt)
- [@mertemr](https://github.com/mertemr): read-only mode, write safety, Linux simulation

## License

MIT. See [LICENSE](LICENSE).
