"""Load standalone scripts moved out of the production package into backend/tools."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

_TOOLS_DIR = Path(__file__).resolve().parents[2] / "tools"


def load_backend_tool(name: str) -> ModuleType:
    module_name = f"hc_backend_tools.{name}"
    existing = sys.modules.get(module_name)
    if existing is not None:
        return existing
    path = _TOOLS_DIR / f"{name}.py"
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load backend tool {name!r} from {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module
