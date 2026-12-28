"""python -m sensora_indexer.v3 run      start the list
python -m sensora_indexer.v3 invite WALLET_KEY NAME     let this owner list sensors, under this name
python -m sensora_indexer.v3 checked SENSOR_ID NOTE     this sensor was compared with a reference sensor
"""
import argparse
import sys
import threading
import time

from sensora_core.documents import Refused

from . import api, gateway, paylink, prober
from .registry import Registry


def main() -> None:
    parser = argparse.ArgumentParser(prog="sensora_indexer.v3", description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    parser.add_argument("--file", default="sensora_index_v3.db")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run")
    run.add_argument("--host", default="127.0.0.1")
    run.add_argument("--port", type=int, default=8295)
    run.add_argument("--every", type=int, default=600, help="seconds between tests of all sensors")
    run.add_argument("--open", action="store_true", help="also list sensors of owners who were not invited")
    run.add_argument("--gateway", action="store_true", help="also pass requests on to listed sensors, for buyers without IPv6")
    run.add_argument("--pay-links", metavar="URL", help="also make payment links for people's wallets, which reach them at this https address, "
                                                        "such as https://market.example/api/pay; needs --gateway")
    for name, text in (("invite", "NAME"), ("checked", "NOTE")):
        command = commands.add_parser(name)
        command.add_argument("key")
        command.add_argument("text", metavar=text)
    args = parser.parse_args()
    if args.command != "run":
        registry = Registry(args.file)
        act = registry.invite if args.command == "invite" else registry.mark_checked
        try:
            return act(args.key, args.text, int(time.time()))
        except Refused as reason:
            sys.exit(f"Not done: {reason}")
    if args.pay_links and not (args.gateway and args.pay_links.startswith("https://")):
        sys.exit("Payment links need --gateway and an address that starts with https://")
    registry = Registry(args.file, open_to_all=args.open)
    way = gateway.Gateway(registry) if args.gateway else None
    links = paylink.PayLinks(registry, way, args.pay_links) if args.pay_links else None
    web = api.make_server(args.host, args.port, api.Api(registry, way, links))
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
