"""python -m sensora_indexer.v3 --host 127.0.0.1 --port 8295 --file index.db"""
import argparse
import sys
import threading
import time

from . import api, prober
from .registry import Registry


def main() -> None:
    parser = argparse.ArgumentParser(prog="sensora_indexer.v3")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8295)
    parser.add_argument("--file", default="sensora_index_v3.db")
    parser.add_argument("--every", type=int, default=600, help="seconds between tests of all sensors")
    args = parser.parse_args()
    registry = Registry(args.file)
    web = api.make_server(args.host, args.port, api.Api(registry))
    threading.Thread(target=web.serve_forever, daemon=True).start()
    print(f"Listing sensors at {args.host}, port {args.port}", flush=True)
    while True:
        try:
            print(f"Tests: {prober.test_all(registry)}", flush=True)
        except Exception as error:  # the list must stay up when a round of tests fails
            print(f"Tests failed: {type(error).__name__}: {error}", file=sys.stderr, flush=True)
        time.sleep(args.every)


if __name__ == "__main__":
    main()
