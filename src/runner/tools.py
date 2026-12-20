"""Launch the standalone Tkinter tools from the main CLI.

The tools live in scripts/ and stay runnable on their own; this module just
gives them a discoverable `python -m src.runner.main <name>` entry point so
the help output lists them alongside the pipeline commands.

Each launcher rewrites sys.argv and calls the script's main(), so the script's
own argparse still owns flag parsing — no duplicated option definitions to
drift out of sync.
"""

from __future__ import annotations

import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
VAULT = SCRIPTS.parent / "vault"


def _load(name: str, directory: Path | None = None):
    """Import a script as a module without requiring scripts/ on sys.path."""
    import importlib.util

    path = (directory or SCRIPTS) / f"{name}.py"
    if not path.exists():
        raise FileNotFoundError(f"{path} not found")
    spec = importlib.util.spec_from_file_location(f"_tool_{name}", path)
    if spec is None or spec.loader is None:  # pragma: no cover
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def launch(name: str, argv: list[str], *, directory: Path | None = None) -> None:
    """Run scripts/<name>.py (or vault/<name>.py) with the given CLI arguments."""
    # Ensure `import src...` works from inside the scripts.
    root = str(SCRIPTS.parent)
    added = root not in sys.path
    if added:
        sys.path.insert(0, root)

    # The Tkinter tools own the whole terminal, so library logging would print
    # startup chatter over the window. Silence structlog to warnings-or-worse.
    try:
        import logging

        import structlog

        structlog.configure(
            wrapper_class=structlog.make_filtering_bound_logger(logging.WARNING))
    except Exception:  # pragma: no cover - logging is best-effort
        pass

    saved = sys.argv
    sys.argv = [f"{name}.py", *argv]
    try:
        module = _load(name, directory)
        module.main()
    except ModuleNotFoundError as exc:
        if "tkinter" in str(exc):
            sys.exit("tkinter is not available. "
                     "On Fedora: sudo dnf install python3-tkinter")
        raise
    finally:
        sys.argv = saved
        if added:
            try:
                sys.path.remove(root)
            except ValueError:
                pass


def flags(**kwargs) -> list[str]:
    """Build a CLI flag list from keyword arguments, skipping None/False."""
    out: list[str] = []
    for key, value in kwargs.items():
        flag = "--" + key.replace("_", "-")
        if value is None or value is False:
            continue
        if value is True:
            out.append(flag)
        else:
            out.extend([flag, str(value)])
    return out
