from __future__ import annotations

import multiprocessing
import os
from pathlib import Path
import runpy
import sys


def _configure_frozen_env() -> None:
    if not getattr(sys, "frozen", False):
        return
    exe_dir = Path(sys.executable).resolve().parent
    internal_dir = exe_dir / "_internal"
    extra_paths = [str(exe_dir)]
    if internal_dir.is_dir():
        extra_paths.append(str(internal_dir))
    current_path = os.environ.get("PATH", "")
    os.environ["PATH"] = os.pathsep.join(extra_paths + ([current_path] if current_path else []))


def main() -> int:
    _configure_frozen_env()

    args = list(sys.argv[1:])
    if args and args[0] == "-u":
        args = args[1:]
        for stream in (sys.stdout, sys.stderr):
            if stream is not None and hasattr(stream, "reconfigure"):
                try:
                    stream.reconfigure(line_buffering=True)
                except Exception:
                    pass

    if len(args) >= 2 and args[0] == "-m":
        module_name = args[1]
        sys.argv = [module_name, *args[2:]]
        runpy.run_module(module_name, run_name="__main__", alter_sys=True)
        return 0

    if args and Path(args[0]).name.lower() == "main.py":
        import main as _cli_main  # noqa: F401  (PyInstaller 번들 포함용)

        sys.argv = ["main.py", *args[1:]]
        runpy.run_module("main", run_name="__main__", alter_sys=True)
        return 0

    from gui.__main__ import main as gui_main

    return int(gui_main() or 0)


if __name__ == "__main__":
    multiprocessing.freeze_support()
    raise SystemExit(main())