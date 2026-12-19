"""Shared platform markers: tests that only make sense on one operating system."""

from __future__ import annotations

import sys

import pytest

IS_WINDOWS = sys.platform == "win32"
IS_LINUX = sys.platform.startswith("linux")

windows_only = pytest.mark.skipif(not IS_WINDOWS, reason="needs the Windows API and real NTFS drives")
linux_only = pytest.mark.skipif(not IS_LINUX, reason="checks the Linux (simulation-only) behaviour")
