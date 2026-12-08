from __future__ import annotations

import argparse
from collections.abc import Sequence

import uvicorn

from .app import create_app
from .config import Settings


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="wa2signal",
        description="Local web utility to migrate WhatsApp stickers to Signal.",
    )
    parser.add_argument(
        "--host",
        default=None,
        help="Bind host (default: $WA2SIGNAL_HOST or 127.0.0.1).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="Bind port (default: $WA2SIGNAL_PORT or 8742).",
    )
    parser.add_argument(
        "--workspace",
        default=None,
        help=(
            "Workspace directory for raw/optimized stickers and state.json (default: ./workspace)."
        ),
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    settings = Settings.from_env(host=args.host, port=args.port, workspace=args.workspace)
    app = create_app(settings)
    uvicorn.run(app, host=settings.host, port=settings.port, log_level="info")
    return 0
