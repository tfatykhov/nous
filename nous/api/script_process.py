"""The process of one run_python script (``create_programmatic_tools`` in nous/api/tools.py starts it).

Run by path, with the standard library only, so that it starts fast. stdin and stdout carry the messages between the
script and Nous, each a 4-byte length and its bytes: JSON from here, pickle to here, because the results of the script
functions keep their Python types (UUID, date). Only the captured ``print`` output is returned.
"""

import builtins
import collections
import ctypes
import datetime
import decimal
import functools
import io
import itertools
import json
import math
import os
import pickle
import re
import statistics
import struct
import sys
import threading
import types
from concurrent.futures import Future
from typing import Any, BinaryIO

HEADER = struct.Struct(">I")
MAX_APP_BYTES = 256 * 1024


def _receive(source: BinaryIO) -> Any:
    header = source.read(HEADER.size)
    if len(header) < HEADER.size:
        os._exit(1)  # Nous has gone: nobody waits for this script
    return pickle.loads(source.read(HEADER.unpack(header)[0]))  # noqa: S301 - written by Nous


class _Memory:
    """The script functions: each call is sent to Nous and waits for its answer, also from several threads."""

    def __init__(self, source: BinaryIO, sink: BinaryIO) -> None:
        self._source, self._sink = source, sink
        self._lock = threading.Lock()
        self._waiting: dict[int, Future] = {}
        self._ids = itertools.count()

    def send(self, message: dict[str, Any]) -> None:
        data = json.dumps(message, default=str, allow_nan=False).encode()
        with self._lock:
            self._sink.write(HEADER.pack(len(data)) + data)
            self._sink.flush()

    def answers(self) -> None:
        while True:
            call, ok, value = _receive(self._source)
            waiting = self._waiting.pop(call)
            if ok:
                waiting.set_result(value)
                continue
            name, text = value
            kind = getattr(builtins, name, None)
            known = isinstance(kind, type) and issubclass(kind, Exception)
            try:
                error = kind(text) if known else RuntimeError(f"{name}: {text}")
            except TypeError:  # one that takes more than a text, such as UnicodeDecodeError
                error = RuntimeError(f"{name}: {text}")
            waiting.set_exception(error)

    def call(self, name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "publish_app":
            try:
                if len(json.dumps([args, kwargs], allow_nan=False)) > MAX_APP_BYTES:
                    return {"published": False, "error": "app exceeds 256 KiB"}
            except (ValueError, TypeError, RecursionError):
                return {"published": False, "error": "app must contain only JSON values"}
        call, waiting = next(self._ids), Future()
        self._waiting[call] = waiting
        self.send({"call": call, "name": name, "args": args, "kwargs": kwargs})
        # Read here, not in the thread of the answers: a value this process cannot read is an error of this call.
        return pickle.loads(waiting.result())  # noqa: S301 - written by Nous


def _number_or_text(value: Any) -> Any:
    """A number stays a number (a chart takes nothing else); every other type is its text."""
    return float(value) if isinstance(value, decimal.Decimal) else str(value)


def _run(job: dict[str, Any], memory: _Memory) -> dict[str, Any]:
    """The script's outcome: ``output`` and ``text`` or ``json``, or ``error``."""
    output = io.StringIO()

    def _print(*args: object) -> None:
        output.write(" ".join(str(a) for a in args) + "\n")

    functions = {name: functools.partial(memory.call, name) for name in job["functions"]}
    module = types.ModuleType("nous_tools")
    vars(module).update(functions)
    sys.modules[module.__name__] = module
    namespace: dict[str, Any] = {
        "__builtins__": builtins,
        **functions,
        "print": _print,
        "result": None,
        # Pre-injected for convenience: `import` also works.
        "json": json,
        "re": re,
        "math": math,
        "datetime": datetime,
        "collections": collections,
        "itertools": itertools,
        "functools": functools,
        "statistics": statistics,
    }
    if job.get("inputs") is not None:
        namespace["inputs"] = job["inputs"]
    try:
        exec(compile(job["code"], "<nous_script>", "exec"), namespace)  # noqa: S102 - the purpose of this process
        result = namespace.get("result")
        if job["structured"]:
            # allow_nan=False: NaN and Infinity are not JSON, and Postgres refuses them.
            encoded = json.JSONEncoder(default=_number_or_text, allow_nan=False).encode(result)
            return {"output": output.getvalue(), "json": encoded}
        if printed := output.getvalue():  # comes before the result, which is then not needed as text
            return {"output": printed}
        return {"output": "", "text": None if result is None else str(result)}
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"}
    except BaseException as e:  # SystemExit, KeyboardInterrupt
        return {"error": f"script raised {type(e).__name__}: {e}"}


def main() -> None:
    if sys.platform == "linux":
        if ctypes.CDLL(None).prctl(4, 0) != 0:  # PR_SET_DUMPABLE protects the pipes from other scripts
            sys.exit(1)
    source, sink = os.fdopen(os.dup(0), "rb"), os.fdopen(os.dup(1), "wb")
    os.dup2(os.open(os.devnull, os.O_RDONLY), 0)
    os.dup2(2, 1)
    job = _receive(source)
    memory = _Memory(source, sink)
    threading.Thread(target=memory.answers, daemon=True).start()
    outcome = _run(job, memory)
    sys.stdout.flush()
    sys.stderr.flush()
    memory.send(outcome)
    os._exit(0)  # a thread the script left does not hold the answer


if __name__ == "__main__":
    main()
