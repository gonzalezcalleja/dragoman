"""Local controls for TL-SG1024DE v2 settings. Preview unless explicitly applied."""

import argparse
import json
import os
from copy import deepcopy
from pathlib import Path

from tplink_v2 import PORTS, LegacySwitch, intent, layout, locked, require, snapshot


def edit(args, live, rows, protected):
    target = deepcopy(live)
    port = getattr(args, "port", None)
    mirror = live["mirror"]
    if args.command == "loop":
        target["loop"] = args.mode == "on"
    elif args.command == "limit":
        require(port in PORTS and port not in protected, "protected or invalid port")
        require(all(0 <= n <= 1000000 for n in (args.rx, args.tx)), "invalid rate")
        target["limits"][port - 1] = [args.rx, args.tx]
    elif args.command == "mirror":
        require(
            port in PORTS
            and args.source in PORTS
            and port != args.source
            and not protected.intersection({port, args.source}),
            "invalid mirror ports",
        )
        require(
            mirror == {"dest": None, "rx": [], "tx": []}
            and not rows[port - 1]["up"]
            and all(live["ports"][i - 1][0] for i in (port, args.source)),
            "mirror busy or port unavailable",
        )
        target["mirror"] = {"dest": port, "rx": [args.source], "tx": [args.source]}
    elif args.command == "clear-mirror":
        port = mirror["dest"]
        require(
            port in PORTS
            and mirror["rx"] == mirror["tx"]
            and len(mirror["rx"]) == 1
            and not protected.intersection([port, *mirror["rx"]]),
            "unsupported mirror",
        )
        target["mirror"] = {"dest": None, "rx": [], "tx": []}
    require(live != target, "no change")
    return port, target


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status")
    sub.add_parser("loop").add_argument("mode", choices=("on", "off"))
    limit = sub.add_parser("limit")
    for name in ("port", "rx", "tx"):
        limit.add_argument(name, type=int)
    mirror = sub.add_parser("mirror")
    mirror.add_argument("source", type=int)
    mirror.add_argument("port", type=int, metavar="DEST")
    sub.add_parser("clear-mirror")
    args = parser.parse_args()
    state = Path(os.environ.get("STATE_DIR", "/state"))
    if args.command == "status":
        data = json.loads((state / "sg1024de-v2/latest.json").read_text())
        print(json.dumps({k: data[k] for k in ("time", "ports", "peer")}, indent=2))
        return
    require(
        os.environ.get("DEVICE_BACKEND") == "tplink" and os.environ.get("TPLINK_DRIVER") == "sg1024de-v2",
        "wrong driver",
    )
    backend = LegacySwitch(str(state))
    with locked(backend.root), backend.web.visit() as get:
        rows, live = snapshot(get)
        layout(live, backend.uplink)
        port, target = edit(args, live, rows, backend.protect)
        print(json.dumps({k: v for k, v in target.items() if live[k] != v}))
        if args.apply:
            base = json.loads(backend.base.read_text())
            text = (state / "system_cfg.txt").read_text()
            require(
                backend.controller(text) == base["controller"]
                and base["switch"] == live
                and intent(text, live, backend.uplink) == base["intent"],
                "controller or switch drift",
            )
            require(not any(p[4] for p in base["intent"]), "remove controller mirror first")
            backend.transaction(get, base, port, target, base["intent"])


if __name__ == "__main__":
    main()
