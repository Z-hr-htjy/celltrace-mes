"""Local commands for the synthetic shift and user-supplied JSONL events."""

import argparse
import json
from contextlib import closing
from pathlib import Path

from .delivery import deliver_local
from .demo import load_demo
from .store import connect, ingest


def read_jsonl(path):
    with path.open(encoding="utf-8-sig") as stream:
        for line in stream:
            if not line.strip():
                continue
            try:
                yield json.loads(line)
            except (ValueError, RecursionError):
                yield {"malformed_line": line.rstrip()}


def main():
    parser = argparse.ArgumentParser(description="CellTrace • local two-station lab")
    parser.add_argument("--data", type=Path, default=Path(".local"))
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("demo", "serve"):
        cmd = commands.add_parser(name)
        cmd.add_argument("--port", type=int, default=8765)
        if name == "demo":
            cmd.add_argument("--no-serve", action="store_true")
    commands.add_parser("ingest").add_argument("input", type=Path)
    commands.add_parser("deliver").add_argument("--lose-ack", action="store_true")
    args = parser.parse_args()
    args.data.mkdir(exist_ok=True, parents=True)
    path = args.data / "line.db"
    receiver = args.data / "mes.db"
    with closing(connect(path)) as db:
        if args.command == "ingest":
            print(ingest(db, read_jsonl(args.input), "JSONL"))
            return
        if args.command == "deliver":
            print(deliver_local(db, str(receiver), lose_ack=args.lose_ack))
            return
        if args.command == "demo":
            load_demo(db, receiver)
            if args.no_serve:
                return
    from .web import create_app

    create_app(path).run(host="127.0.0.1", port=args.port, debug=False)


if __name__ == "__main__":
    main()
