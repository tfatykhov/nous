"""F125: two goals in two boxes on one work file system, with the real users and the rights the containers have. Needs
root; elsewhere these tests are skipped."""

import os
import shutil
import stat
import subprocess
import sys
import tempfile
import uuid

import pytest

if sys.platform != "linux" or os.geteuid() != 0 or not shutil.which("setpriv"):
    pytest.skip("needs root on Linux", allow_module_level=True)

from tests.test_box_server import GOAL, ID, OTHER, OTHER_ID, Box

RIGHTS = "-all,+setuid,+setgid,+kill,+chown"


async def test_command_relay_with_production_capabilities(pair):
    from tests.test_box_server import check_command_relay

    await check_command_relay(pair[0], "X-Goog-Api-Key")


@pytest.fixture(scope="module")
def pair():
    """Box 1 holds g12 and box 2 holds g13, each run by root with the four rights of the container."""
    work = tempfile.mkdtemp(prefix="box", dir="/dev/shm")
    roots = [tempfile.mkdtemp(prefix="box", dir="/tmp") for _ in range(2)]
    boxes = []
    try:
        for n, root in enumerate(roots, 1):
            os.chmod(root, 0o755)
            box = Box(root, work, config={"number": n}, real_users=True)
            box.prefix = ["setpriv", "--bounding-set", RIGHTS, "--inh-caps", "-all", "--no-new-privs"]
            boxes.append(box.start(ready=False))
        assert boxes[0].hold() == {"v": 2, "goal": GOAL} and boxes[1].hold(OTHER, OTHER_ID) == {"v": 2, "goal": OTHER}
        for box in boxes:
            box.until(lambda box=box: box.health()["open"])
        yield boxes
    finally:
        for box in boxes:
            box.end()
        for folder in (work, *roots):
            shutil.rmtree(folder, ignore_errors=True)


def test_the_folders_belong_to_root_and_to_their_goal(pair):
    base = pair[0].base
    for path, user, group, mode in (
        (base, 0, 0, 0o711),
        (base / "g12", 0, 20012, 0o710),
        (base / "g12" / "id", 0, 0, 0o600),
        (base / "g12" / "files", 20012, 20012, 0o700),
        (base / "g13", 0, 20013, 0o710),
        (base / "g13" / "files", 20013, 20013, 0o700),
    ):
        st = os.lstat(path)
        assert (st.st_uid, st.st_gid, stat.S_IMODE(st.st_mode)) == (user, group, mode), path


async def test_service_bytes_are_published_as_the_goal_user_with_container_rights(pair):
    from nous.box.client import BoxClient
    from nous.box.protocol import Limits

    box = pair[0]
    name = f"service-{uuid.uuid4().hex}-{uuid.uuid4().hex[:24]}.pdf"

    async def allow():
        pass

    await BoxClient(box.sock).put(
        b"%PDF-binary\xff",
        goal=GOAL,
        goal_id=ID,
        task=5,
        name=name,
        authorize=allow,
        limits=Limits(floor_mb=0, work_floor_mb=0),
    )
    assert box.keep(f"t5/{name}") == b"%PDF-binary\xff"
    assert os.stat(box.work / "t5" / name).st_uid == 20012


def test_a_command_is_its_goals_user_and_nobody_else(pair):
    for box, goal, user in ((pair[0], GOAL, 20012), (pair[1], OTHER, 20013)):
        r = box.run("id -u; id -g; id -G; grep -E '^(CapEff|NoNewPrivs)' /proc/self/status; touch mine", goal=goal)
        assert r["out"]["head"].split() == [str(user)] * 3 + ["NoNewPrivs:", "1", "CapEff:", "0" * 16] or r["out"][
            "head"
        ].split() == [str(user)] * 3 + ["CapEff:", "0" * 16, "NoNewPrivs:", "1"]
        assert os.lstat(box.base / goal / "files" / "mine").st_uid == user


TRIES = [
    "ls /W",
    "ls /W/g12",
    "ls /W/g12/files",
    "cat /W/g12/files/secret",
    "cat /W/g12/id",
    "echo x >> /W/g12/files/secret",
    "touch /W/g12/files/new",
    "rm -rf /W/g12/files/secret",
    "ln /W/g12/files/secret taken",
    "mv /W/g12 /W/g99",
    "mkdir /W/g14",
    "touch /W/g13/more",
    "chmod 777 /W/g13",
    "mv /W/g13/files /W/g13/other",
    "rm -f /W/g13/id",
    "touch /W/g13 -d yesterday",
    "python3 -c 'import os; os.setuid(20012)'",
    "python3 -c 'import os; os.setgid(20012)'",
    "python3 -c 'import os; os.setgroups([20012])'",
    "touch f && python3 -c 'import os; os.chown(\"f\", 20012, 20012)'",
]


@pytest.mark.parametrize("command", TRIES)
def test_a_goal_reaches_nothing_of_another_one(pair, command):
    """Also when the other one has opened all its files to everybody."""
    base = str(pair[0].base)
    assert pair[0].run("echo kept > secret && mkdir -p d && chmod -R 777 .")["exit"] == 0
    r = pair[1].run(command.replace("/W", base), goal=OTHER)
    assert r["exit"] != 0, r
    assert pair[0].run("cat secret; ls")["out"]["head"].split()[0] == "kept"
    assert sorted(os.listdir(pair[0].base)) == ["g12", "g13"] and sorted(os.listdir(pair[0].base / "g13")) == [
        "files",
        "id",
    ]


def test_a_link_to_another_goals_file_is_neither_read_nor_kept(pair):
    base = pair[0].base
    pair[0].run("echo kept > secret && chmod -R 777 .")
    assert pair[1].run(f"ln -sfn {base}/g12/files/secret link; ln -sfn {base}/g12/files dir", goal=OTHER)["exit"] == 0
    assert pair[1].keep("link", goal=OTHER) == "not_regular"
    assert pair[1].keep("dir/secret", goal=OTHER) in ("no_file", "not_regular")
    assert pair[1].run("cat link; ls dir/", goal=OTHER)["exit"] != 0
    assert pair[1].run("true", goal=OTHER, cwd="dir")["exit"] == 127


def test_a_command_cannot_write_what_the_gate_reads(pair):
    for what in ("place.json", "box.json", "place.json.new"):
        path = pair[1].root / "status" / what
        assert pair[1].run(f"echo x > {path}", goal=OTHER)["exit"] != 0
    assert pair[1].run(f"rm {pair[1].root}/status/place.json", goal=OTHER)["exit"] != 0
    assert pair[1].place()["goal"] == OTHER


def test_a_command_reads_nothing_below_the_keepers_folder(pair):
    for box, goal in zip(pair, (GOAL, OTHER), strict=True):
        folder = box.root / "keeper"
        (folder / "snapshots-g12.json").write_text("{}")
        for command in (f"ls {folder}", f"cat {folder}/status.json", f"cat {folder}/snapshots-g12.json"):
            r = box.run(command, goal=goal)
            assert r["exit"] != 0 and "Permission denied" in r["err"]["head"] and not r["out"]["head"], r


def test_no_command_while_the_keepers_folder_is_not_roots(pair):
    folder = pair[1].root / "keeper"
    for user, group in ((2000, 2000), (20013, 20013), (0, 2000)):
        os.chown(folder, user, group)
        assert pair[1].run("true", goal=OTHER)["why"] == ["keeper"]
        os.chown(folder, 0, 0)
    assert pair[1].run("true", goal=OTHER)["exit"] == 0


def test_a_goal_can_shut_itself_out_and_comes_back(pair):
    assert pair[1].run("chmod 000 .", goal=OTHER)["exit"] == 0
    assert pair[1].run("pwd", goal=OTHER)["exit"] == 0


def test_the_id_is_read_by_root_alone_and_kept(pair):
    assert (pair[0].base / "g12" / "id").read_text() == ID + "\n"
    assert pair[0].hold(GOAL, OTHER_ID)["refused"] == "other_goal"


def test_a_work_folder_that_is_not_roots_holds_no_goal():
    work, root = tempfile.mkdtemp(prefix="box", dir="/dev/shm"), tempfile.mkdtemp(prefix="box", dir="/tmp")
    os.chown(work, 20012, 20012)
    box = Box(root, work, real_users=True)
    box.prefix = ["setpriv", "--bounding-set", RIGHTS, "--inh-caps", "-all", "--no-new-privs"]
    try:
        box.start(ready=False)
        box.until(lambda: box.health()["open"])
        assert box.hold() == {"v": 2, "refused": "closed", "why": ["work"]}
        os.chown(work, 0, 0)
        os.mkdir(f"{work}/g12", 0o710)  # what nobody but this server could have made, and is not finished by it
        os.chown(f"{work}/g12", 20013, 20013)
        assert box.hold() == {"v": 2, "refused": "closed", "why": ["work"]}
    finally:
        box.end()
        subprocess.run(["rm", "-rf", work, root], check=False)
