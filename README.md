# ClusterMap

**ClusterMap** is an interactive Windows NTFS disk cluster visualizer, drag-and-drop file placement tool, and transparent defragmentation engine built with Python and PySide6.

Instead of treating defragmentation as an opaque black box, ClusterMap projects every cluster on your volume into a color-coded 2D sector grid, exposes exact file extents and Win32 lock diagnostics, and lets you drag files or entire file groups directly onto specific platter rows and regions with a live sequential read-speed estimator.

## Features

- **2D Cluster & Sector Map**: Visualizes free space, MFT/system regions, locked files, fragmented files, and extension-based file groups (`Executables`, `Games & Archives`, `Video & Media`, `Images & Design`, `Documents & Code`).
- **Direct Drag-and-Drop Placement**: Drag files from the table, entire groups from the legend, or blocks directly on the map to any target row and column.
  - **Evacuate & Place**: Automatically relocates movable files out of the target window while safely skipping locked or system files.
  - **Nearest Free Gap**: Places files into the closest contiguous free run without disturbing neighboring files.
- **CAV Read-Speed Estimator & Benchmark**: Estimates outer-to-inner platter sequential throughput (MB/s), seek penalties, and read duration live during drag-over, paired with an unbuffered (`FILE_FLAG_NO_BUFFERING`) real read-speed benchmark.
- **Transparent Defragmentation**: Defragments selected files or all fragmented files with live source/target LCN telemetry, MB/s, ETA, pause/resume/stop controls, and explicit Win32 error reporting for locked/unmovable files.
- **Live Bitmap Watcher**: Polls the NTFS volume bitmap to highlight external cluster allocations and frees in real time (for example, while Windows Defrag runs).
- **Safe Simulation Mode**: Includes a deterministic `SIM:` HDD backend for testing and exploration without Administrator privileges or modifying real disks.
- **Read-Only by Default**: On real drives the app starts in read-only mode: scanning and viewing work, while optimize, drag-and-drop placement, packing and emptying the Recycle Bin are blocked until you switch read-only off. Every move on a real drive then asks for confirmation first.

## Keyboard Shortcuts

| Key | Action |
| --- | --- |
| `F5` | Scan the selected drive |
| `Esc` | Safely stop the running job (finishes the current move first) |
| `Ctrl+F` | Jump to the file filter |
| Mouse wheel / right-drag | Zoom / pan the cluster map |

## Technical Safety

ClusterMap **never performs raw disk sector writes**. All volume queries and file relocations use official Windows NTFS `DeviceIoControl` FSCTLs via `kernel32.dll`:

- `FSCTL_GET_NTFS_VOLUME_DATA`
- `FSCTL_GET_VOLUME_BITMAP`
- `FSCTL_GET_RETRIEVAL_POINTERS`
- `FSCTL_MOVE_FILE`

## Drive Support

| Drive | Behaviour |
| --- | --- |
| NTFS HDD | Full support: scan, view, optimize and place files. |
| NTFS SSD | Scan and view work. Before any move, ClusterMap warns that file placement does not make an SSD faster and only adds write wear. |
| NTFS, type unknown | Shown as "Tür bilinmiyor" when the device does not report SSD/HDD (common behind USB bridges and RAID drivers), with the same warning before moves. |
| FAT32 / exFAT / ReFS | Listed but disabled: ClusterMap only supports NTFS. |

### Linux and macOS

The real-disk features rely on Windows NTFS FSCTLs and are Windows-only. On Linux (and other non-Windows systems) the app runs in simulation-only mode: the `SIM:` drive works, real drives are not listed, and no device is opened.

```bash
uv sync --extra dev
uv run python -m clustermap
uv run pytest
```

Tests that need the Windows API are marked `windows_only`, and tests of the Linux fallback are marked `linux_only` (see `tests/conftest.py`); each set is skipped on the other platform.

## Requirements

- Windows 10 / 11 (x64) for real NTFS drives; Linux for simulation mode only
- Python 3.12 or 3.13
- [`uv`](https://docs.astral.sh/uv/) (recommended) or `pip`

## Quickstart

```powershell
git clone https://github.com/Eyokurt/ClusterMap.git
cd ClusterMap
uv venv --python 3.12
uv pip install -e ".[dev]"
```

Run in Simulation Mode (no Administrator privileges required):

```powershell
.\run.bat
```

Run with UAC Administrator elevation (required for scanning and moving files on real NTFS drives):

```powershell
.\run_as_admin.bat
```

Run the automated test suite:

```powershell
uv run pytest -v
```

## License

MIT License. See [LICENSE](LICENSE).
