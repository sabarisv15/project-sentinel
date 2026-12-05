"""Run one demo service: python -m services.run <gateway|orders|payments|inventory|dbproxy>"""
from __future__ import annotations

import sys

import uvicorn

from .apps import build
from .common import HOST, SERVICES, port_of


def main(argv: list[str] | None = None) -> None:
    argv = argv if argv is not None else sys.argv[1:]
    if not argv or argv[0] not in SERVICES:
        raise SystemExit(f"usage: python -m services.run <{'|'.join(SERVICES)}>")
    name = argv[0]
    uvicorn.run(build(name), host=HOST, port=port_of(name), log_level="warning", access_log=False)


if __name__ == "__main__":
    main()
