"""Reserve one of the image's private accounts until a keyed command and all its children stop."""

import os
import signal
import stat
import sys
import time
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from nous.utils import command_user

_current = ContextVar("key_account", default=None)
UNAVAILABLE = "Using keys requires the Linux image's isolated command users and a root launcher."


class KeyProblem(Exception):
    """A fixed diagnostic safe to return to the owner or model."""


def _accounts():
    if sys.platform != "linux" or os.geteuid() or not hasattr(os, "pidfd_open"):
        return ()
    import pwd

    try:
        ordinary = command_user()
        if not ordinary or ordinary.pw_uid in range(1020, 1028):
            return ()
        os.close(os.pidfd_open(os.getpid()))  # kernel and container policy must support safe cleanup
        group = pwd.getpwnam("claude-runner").pw_gid
        if not group or group != ordinary.pw_gid:
            return ()
        users = [pwd.getpwnam(f"nous-key-{i}") for i in range(8)]
        for uid, user in enumerate(users, 1020):
            if (user.pw_uid, user.pw_gid, user.pw_dir) != (uid, group, f"/home/{user.pw_name}"):
                return ()
            home = os.lstat(user.pw_dir)
            if home.st_uid != uid or not stat.S_ISDIR(home.st_mode) or home.st_mode & 0o777 != 0o700:
                return ()
        return users
    except (KeyError, OSError):
        return ()


def command_keys_isolated():
    return bool(_accounts())


def current_account():
    user = _current.get()
    if user is None:
        raise PermissionError(UNAVAILABLE)
    return user


def _stop_children(uid):
    """Cover detached sessions too. Pin the process before checking its real uid to avoid PID reuse."""
    deadline = time.monotonic() + 0.5
    while True:
        found = False
        for entry in Path("/proc").iterdir():
            if not entry.name.isdecimal():
                continue
            try:
                fd = os.pidfd_open(int(entry.name))
                try:
                    fields = (entry / "status").read_bytes().splitlines()
                    if any(line.startswith(b"State:") and line.split()[1] == b"Z" for line in fields):
                        continue
                    if any(line.startswith(b"Uid:") and int(line.split()[1]) == uid for line in fields):
                        signal.pidfd_send_signal(fd, signal.SIGKILL)
                        found = True
                finally:
                    os.close(fd)
            except (FileNotFoundError, ProcessLookupError):
                continue
        if not found:
            return
        if time.monotonic() >= deadline:
            raise KeyProblem("Could not finish cleaning an isolated command account. Try again later.")
        time.sleep(0.01)


@contextmanager
def command_account():
    """The home directory is stable under root-owned /home. flock also covers other app workers."""
    users = _accounts()
    if not users:
        raise KeyProblem(UNAVAILABLE)
    import fcntl

    for user in users:
        fd = os.open(user.pw_dir, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                continue
            _stop_children(user.pw_uid)  # also after a launcher crash or failed cleanup
            token = _current.set(user)
            try:
                yield user
            finally:
                _current.reset(token)
                _stop_children(user.pw_uid)
            return
        finally:
            os.close(fd)
    raise KeyProblem("All isolated command accounts are busy. Try again shortly.")
