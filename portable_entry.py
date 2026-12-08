"""CxKitty Windows 便携版统一入口。"""

from __future__ import annotations

import os
import runpy
import sys
from pathlib import Path


def _application_root() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def _prepare_runtime() -> None:
    root = _application_root()
    os.chdir(root)
    os.environ.setdefault("CXKITTY_CONFIG", str(root / "config.yml"))
    os.environ.setdefault("PYTHONUTF8", "1")
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")


def _run_worker() -> None:
    # 去掉便携版分派参数，让原 CLI 参数解析器只接收任务参数。
    del sys.argv[1]
    runpy.run_module("main", run_name="__main__", alter_sys=True)


def _run_webui() -> None:
    from webui import parse_args, serve

    arguments = parse_args()
    serve(arguments.host, arguments.port, open_browser=arguments.open, token=arguments.token)


if __name__ == "__main__":
    _prepare_runtime()
    if len(sys.argv) > 1 and sys.argv[1] in {"--worker", "--cli"}:
        _run_worker()
    else:
        _run_webui()
