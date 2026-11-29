"""A TestCase with a per-test temporary directory and attribute patching."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock


class TmpCase(unittest.TestCase):
    """`self.tmp_path`, removed after the test; `self.patch`, undone after it."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp_path = Path(tmp.name)

    def patch(self, target: str, value: object = mock.DEFAULT, **kw: Any) -> None:
        """Patch `target` (dotted path) with `value`, or a Mock built from `kw`."""
        patcher = mock.patch(target, value, **kw)
        patcher.start()
        self.addCleanup(patcher.stop)
