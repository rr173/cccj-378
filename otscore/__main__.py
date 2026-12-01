"""Run the local score-editor text backend.

    python3 -m otscore --port 8765 --text "score title"

No IME client is included; devices talk to this service over HTTP/JSON.
"""

from __future__ import annotations

import argparse
import sys

from .server import Server


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="otscore", description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--text", default="", help="initial document text")
    parser.add_argument("--state-file", default=None,
                        help="JSON file used to persist named scores and "
                             "shared segments across restarts")
    args = parser.parse_args(argv)

    server = Server(host=args.host, port=args.port, text=args.text,
                    state_file=args.state_file).start()
    print(f"otscore listening on {server.base_url}", flush=True)
    print("press Ctrl-C to stop", flush=True)
    try:
        server.thread.join()
    except KeyboardInterrupt:
        pass
    finally:
        server.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
