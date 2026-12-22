#  Project:   scalo
#  File:      src/scalo/_loguru_guard.py
#  Purpose:   Turn off loguru's default diagnose when loguru loads, without loading it
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""Run :mod:`scalo._loguru` as soon as loguru is imported, by scalo or by the app.

loguru's default sink prints every local variable of a logged traceback, secrets
included. ``scalo.config`` turns that off for the whole process, and loading loguru to do
it would double what a small app waits for at start.
"""

import importlib
import sys
from collections.abc import Sequence
from importlib.abc import MetaPathFinder
from importlib.machinery import ModuleSpec
from types import ModuleType


class _LoguruFinder(MetaPathFinder):
    """Find loguru as the other finders do, and import ``scalo._loguru`` after it has run."""

    def find_spec(
        self, fullname: str, path: Sequence[str] | None, target: ModuleType | None = None
    ) -> ModuleSpec | None:
        if fullname != "loguru":
            return None
        others = (finder for finder in sys.meta_path if not isinstance(finder, _LoguruFinder))
        spec = next(filter(None, (finder.find_spec(fullname, path, target) for finder in others)), None)
        if spec is None or spec.loader is None:
            return spec
        run = spec.loader.exec_module

        def exec_module(module: ModuleType) -> None:
            run(module)
            importlib.import_module("scalo._loguru")

        spec.loader.exec_module = exec_module
        return spec


def install() -> None:
    """Guard loguru now when it is loaded, else when it loads."""
    if "loguru" in sys.modules:
        importlib.import_module("scalo._loguru")
    elif not any(isinstance(finder, _LoguruFinder) for finder in sys.meta_path):
        sys.meta_path.insert(0, _LoguruFinder())
