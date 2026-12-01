"""Starts box/server.py as a plain process for tests/test_box_server.py: ``python box_server_runner.py <json>``.

The JSON names the folders and the replaced parts. What a test process cannot have (another user, a read-only mount,
the networks of the container) is replaced here, never by a setting of the server.
"""

import importlib.util
import json
import os
import sys
import time
from pathlib import Path

PROGRAM = Path(__file__).resolve().parents[1] / "box" / "server.py"


def load():
    spec = importlib.util.spec_from_file_location("box_server", PROGRAM)
    module = importlib.util.module_from_spec(spec)
    sys.modules["box_server"] = module
    spec.loader.exec_module(module)
    return module


def main() -> None:
    told = json.loads(sys.argv[1])
    server = load()
    server.become = lambda uid, gid: None
    server.read_only = lambda path: told.get("read_only", True)

    def network_problems(cfg):
        wait = told.get("wait_for")
        while wait and not os.path.exists(wait):
            time.sleep(0.05)
        if "breaks_after" in told and os.path.exists(told["breaks_after"]):
            os._exit(1)
        return told.get("network", [])

    server.network_problems = network_problems
    for name, value in told.get("numbers", {}).items():
        setattr(server, name, value)
    if told.get("never_clean"):
        server.sweep = lambda *a: False
    if told.get("changes_when_counted"):
        write = server.Server.write_activity

        def write_activity(self, starting=0):
            done = write(self, starting)
            if starting:
                Path(told["config"]["keeper"], "goal.json").write_text(told["changes_when_counted"])
            return done

        server.Server.write_activity = write_activity
    if told.get("copy_before_start"):
        start = server.Server.start

        def copy_and_start(self, *a):
            text = Path(told["config"]["status"], "activity.json").read_bytes()
            Path(told["copy_before_start"]).write_bytes(text)
            start(self, *a)

        server.Server.start = copy_and_start
    if told.get("log_not_traceable"):
        server.not_traceable = lambda: Path(told["log_not_traceable"]).open("a").write("x") and None
    if told.get("supervisor_fails"):

        def fails(*a):
            raise OSError

        server.sweep = fails
    if told.get("cannot_fork"):
        server.Server.fork = lambda self, conn: -1
    server.main(server.Config(**told["config"]))


if __name__ == "__main__":
    main()
