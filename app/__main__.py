"""Run the service: `python -m app [--host 127.0.0.1] [--port 8000] [--reload]`.

Same as `uvicorn app.main:app`, but works on Windows too: it selects the
event loop psycopg needs before uvicorn creates one (see app/eventloop.py).
"""
from __future__ import annotations

import argparse

import uvicorn

from .eventloop import use_compatible_loop


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m app", description=__doc__.splitlines()[0])
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--reload", action="store_true", help="restart on code changes (development)")
    args = parser.parse_args()
    use_compatible_loop()
    # loop="none": uvicorn keeps the loop policy chosen above.
    uvicorn.run("app.main:app", host=args.host, port=args.port, reload=args.reload, loop="none")


if __name__ == "__main__":
    main()
