"""Starts box/relay.py as a plain process for tests/test_box_relay.py: ``python box_relay_runner.py <json>``.

The JSON names the stand-ins. What a test process cannot have (the container's two networks, a public address) is
replaced here, never by a setting of the relay.
"""

import importlib.util
import ipaddress
import json
import socket
import sys
import time
from pathlib import Path

PROGRAM = Path(__file__).resolve().parents[1] / "box" / "relay.py"


def load():
    spec = importlib.util.spec_from_file_location("nous_box_relay", PROGRAM)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def main() -> None:
    told = json.loads(sys.argv[1])
    relay = load()
    public = ipaddress.IPv4Network("203.0.113.0/24")
    folder = Path(told["folder"])

    def dial(ip, port, timeout):
        if ip.startswith("198.51.100."):  # a check: the file says how it ends
            while (word := (folder / "check").read_text()) == "wait":
                time.sleep(0.05)
            if word == "timeout":
                raise TimeoutError
            if word == "refused":
                raise ConnectionRefusedError
            return socket.socket()
        with open(folder / "dialled", "a") as f:
            f.write(f"{ip} {port}\n")
        while (folder / "hold").exists():
            time.sleep(0.05)
        return socket.create_connection(("127.0.0.1", told["host_port"]), timeout)

    relay.dial_ipv4 = dial
    relay.resolve_ipv4 = lambda host: told.get("answers", ["203.0.113.7"])
    relay.ordinary_public = lambda a: a in public
    relay.check_targets = lambda config: {} if config is None else {"outward_gateway": ("198.51.100.1", 22)}
    relay.listeners = lambda port: [
        (socket.create_server((address, 0)), ipaddress.IPv4Network(network))
        for address, network in (("127.0.0.1", "127.0.0.0/24"), ("127.0.2.1", "127.0.2.0/24"))
    ]
    for name, value in {"CHECK_EVERY_S": 0.1, "CHECK_RETRY_S": 0.1, **told.get("numbers", {})}.items():
        setattr(relay, name, value)
    relay.main()


if __name__ == "__main__":
    main()
