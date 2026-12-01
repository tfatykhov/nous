"""The sandbox guard (scripts/ops/nous-sbx-guard) and its systemd units.

Two layers: the script with stand-ins for the firewall commands (any Linux user), and the script with the real commands
in a network namespace of its own (root with iptables; skipped otherwise).
"""

import configparser
import ipaddress
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

OPS = Path(__file__).resolve().parents[1] / "scripts" / "ops"
GUARD = OPS / "nous-sbx-guard"
linux_only = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="runs the guard script")

HOME = "192.0.2.0/24"
PRIVATE = ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16", "100.64.0.0/10"]
NEVER = [f"-A NOUS-BOX -m addrtype --dst-type {t} -j DROP" for t in ("LOCAL", "BROADCAST", "MULTICAST")]
INNER = ["-A NOUS-BOX -i nous-sbx+ -j RETURN"]
PASS_HOME = [f"-A NOUS-BOX -d {HOME} -i nous-gate0 -j RETURN"]
REST = [f"-A NOUS-BOX -d {n} -j DROP" for n in PRIVATE]
WITH_HOME = NEVER + INNER + PASS_HOME + REST
WITHOUT_HOME = NEVER + INNER + REST
JUMPS = [f"-A PREROUTING -i {b} -j NOUS-BOX" for b in ("nous-sbx+", "nous-gate0")]
INSERTS = [f"-I PREROUTING {n} -i {b} -j NOUS-BOX" for n, b in enumerate(("nous-sbx+", "nous-gate0"), 1)]
V6 = ["-A NOUS-BOX -j DROP"]

IPTABLES = r"""#!/bin/sh
echo "${0##*/} $*" >>"$STATE/calls"
[ "$1 $2 $3 $4" = "-w -t raw -S" ] || exit 9
cat "$STATE/${0##*/}.$5" 2>/dev/null && exit 0
[ "$5" = PREROUTING ] && echo "-P PREROUTING ACCEPT"
"""
RESTORE = r"""#!/bin/sh
echo "${0##*/} $*" >>"$STATE/calls"
cat >"$STATE/${0##*/}.in"
if [ -e "$STATE/once.${0##*/}" ]; then rm "$STATE/once.${0##*/}"; exit 1; fi
if [ -e "$STATE/refuses" ] && grep -q -f "$STATE/refuses" "$STATE/${0##*/}.in"; then exit 1; fi
sleep "$(cat "$STATE/slow" 2>/dev/null || echo 0)"
[ ! -e "$STATE/${0##*/}.fails" ]
"""


class Stub:
    """The script with stand-ins that record what they are given."""

    def __init__(self, tmp_path):
        self.state = tmp_path / "state"
        self.bin = tmp_path / "bin"
        self.conf = tmp_path / "guard.conf"
        self.lock = tmp_path / "lock"
        self.state.mkdir()
        self.bin.mkdir()
        for name, text in (("iptables", IPTABLES), ("ip6tables", IPTABLES)):
            self.tool(name, text)
            self.tool(name + "-restore", RESTORE)
        self.tool("ip", '#!/bin/sh\ncat "$STATE/ip" 2>/dev/null\n')
        self.env = {
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "STATE": str(self.state),
            "NOUS_SBX_GUARD_CONF": str(self.conf),
            "NOUS_SBX_GUARD_LOCK": str(self.lock),
        }

    def tool(self, name, text):
        (self.bin / name).write_text(text)
        (self.bin / name).chmod(0o755)

    def run(self, action):
        (self.state / "calls").unlink(missing_ok=True)
        return subprocess.run(["sh", str(GUARD), action], env=self.env, capture_output=True, text=True, timeout=30)

    def given(self, tool):
        """The lines one restore command was given, without the frame of a transaction."""
        lines = (self.state / f"{tool}.in").read_text().splitlines()
        assert lines[0] == "*raw" and lines[-1] == "COMMIT" and lines.count("COMMIT") == 1
        return lines[1:-1]

    def chain(self, tool="iptables-restore"):
        return [line for line in self.given(tool) if line.startswith("-A NOUS-BOX")]

    def calls(self):
        return (self.state / "calls").read_text().splitlines()

    def has(self, *, prerouting=None, v6=None, chain=None, chain6=None):
        for name, lines in (
            ("iptables.PREROUTING", prerouting and ["-P PREROUTING ACCEPT", *prerouting]),
            ("ip6tables.PREROUTING", v6 and ["-P PREROUTING ACCEPT", *v6]),
            ("iptables.NOUS-BOX", chain and ["-N NOUS-BOX", *chain]),
            ("ip6tables.NOUS-BOX", chain6 and ["-N NOUS-BOX", *chain6]),
        ):
            if lines:
                (self.state / name).write_text("\n".join(lines) + "\n")


@pytest.fixture
def stub(tmp_path):
    return Stub(tmp_path)


# -- start: the rules --


@linux_only
def test_start_replaces_the_chain_and_sets_the_jumps_in_one_transaction_per_family(stub):
    stub.conf.write_text(f"HOME_SUBNET={HOME}\n")
    done = stub.run("start")
    assert done.returncode == 0, done.stderr
    assert stub.given("iptables-restore") == [":NOUS-BOX - [0:0]", *WITH_HOME, *INSERTS]
    assert stub.given("ip6tables-restore") == [":NOUS-BOX - [0:0]", *V6, *INSERTS]
    restores = [c for c in stub.calls() if "restore" in c]
    assert restores == ["iptables-restore -w --noflush", "ip6tables-restore -w --noflush"]


@linux_only
@pytest.mark.parametrize("conf", [None, "", "HOME_SUBNET=\n", "# HOME_SUBNET=192.0.2.0/24\n"])
def test_without_a_home_subnet_the_server_rule_the_ipv6_drop_and_all_private_ranges_hold(stub, conf):
    if conf is not None:
        stub.conf.write_text(conf)
    assert stub.run("start").returncode == 0
    assert stub.chain() == WITHOUT_HOME
    assert stub.chain("ip6tables-restore") == V6


@linux_only
@pytest.mark.parametrize(
    "subnet",
    [
        "0.0.0.0/0",
        "0.0.0.0/1",
        "128.0.0.0/1",
        str(ipaddress.IPv4Network(HOME).supernet(new_prefix=15)),
        "192.0.2.0",
        "192.0.2.0/",
        "192.0.2.0/33",
        "192.0.2.0/31",
        "192.0.2.0/024",
        "192.0.2.5/24",
        "192.0.02.0/24",
        "192.0.2/24",
        "192.0.2.0.0/24",
        "192.0.2.256/24",
        "192.0.2.0/24/24",
        "192.0.2.0/24 -j ACCEPT",
        "$(reboot)/24",
        "home.example",
        "192.0.2.0./24",
        ".192.0.2.0/24",
        "192.0.2..0/24",
        "192.0.2.0/24 ; x",
        "192.0.2.0/24#x",
        *PRIVATE,
        "10.0.0.0/16",
        "10.0.7.0/24",
        "10.0.255.0/30",
        "10.0.0.0/24",
        *(f"172.{i}.0.0/16" for i in range(17, 32)),
        *(f"192.168.{i}.0/20" for i in range(0, 256, 16)),
        "192.168.0.0/19",
        "169.254.7.0/24",
    ],
)
def test_a_home_subnet_that_is_malformed_too_wide_or_holds_dockers_ranges_is_refused_and_the_rest_holds(stub, subnet):
    stub.conf.write_text(f"HOME_SUBNET={subnet}\n")
    done = stub.run("start")
    assert done.returncode == 1
    assert "home subnet refused" in done.stderr or "line refused" in done.stderr
    assert stub.given("iptables-restore") == [":NOUS-BOX - [0:0]", *WITHOUT_HOME, *INSERTS]
    assert stub.chain("ip6tables-restore") == V6


@linux_only
@pytest.mark.parametrize("conf", [f"HOME_SUBNET={HOME}\nHOME_SUBNET=198.51.100.0/24\n"])
def test_two_home_subnets_are_refused(stub, conf):
    stub.conf.write_text(conf)
    assert stub.run("start").returncode == 1
    assert stub.chain() == WITHOUT_HOME


@linux_only
@pytest.mark.parametrize("subnet", [HOME, "198.51.100.128/25", "203.0.113.4/30", "198.51.0.0/16"])
def test_an_ordinary_subnet_is_accepted(stub, subnet):
    stub.conf.write_text(f'HOME_SUBNET="{subnet}"\r\n')
    done = stub.run("start")
    assert (done.returncode, done.stderr) == (0, "")
    assert f"-A NOUS-BOX -d {subnet} -i nous-gate0 -j RETURN" in stub.chain()


SPELLINGS = [
    " HOME_SUBNET={}",
    "\tHOME_SUBNET={}",
    "HOME_SUBNET= {}",
    "HOME_SUBNET = {}",
    "HOME_SUBNET={}  ",
    "HOME_SUBNET={} # the house",
    "HOME_SUBNET='{}'",
    'HOME_SUBNET=" {} "\r',
    "# a comment\n\n   # another\nHOME_SUBNET={}",
]


@linux_only
@pytest.mark.parametrize("end", ["", "\n"])
@pytest.mark.parametrize("line", SPELLINGS)
def test_spaces_quotes_and_comments_do_not_matter(stub, line, end):
    stub.conf.write_text(line.format(HOME) + end)
    done = stub.run("start")
    assert (done.returncode, done.stderr) == (0, "")
    assert stub.chain() == WITH_HOME


@linux_only
@pytest.mark.parametrize(
    "line", ["export NEVER=192.0.2.7", "never=192.0.2.7", "NEVER 192.0.2.7", "NEVERS=192.0.2.7", "x", "\ufeffNEVER="]
)
def test_any_other_line_is_refused_aloud_and_closes_home(stub, line):
    stub.conf.write_text(f"HOME_SUBNET={HOME}\n{line}\n", encoding="utf-8")
    done = stub.run("start")
    assert done.returncode == 1
    assert "line refused" in done.stderr
    assert stub.chain() == WITHOUT_HOME


@linux_only
def test_a_settings_path_that_is_not_a_file_is_refused_aloud(stub):
    stub.conf.mkdir()
    done = stub.run("start")
    assert done.returncode == 1
    assert "file refused" in done.stderr
    assert stub.chain() == WITHOUT_HOME


@linux_only
def test_a_private_subnet_beside_dockers_ranges_is_accepted(stub):
    for n in (ipaddress.IPv4Network(p) for p in PRIVATE[:3]):
        inside = list(n.subnets(new_prefix=24))[-1]
        stub.conf.write_text(f"HOME_SUBNET={inside}\n")
        assert stub.run("start").returncode == 0, inside


@linux_only
@pytest.mark.parametrize(
    ("name", "address", "code"),
    [
        ("docker0", "192.0.2.1/24", 1),
        ("br-0123456789ab", "192.0.2.65/26", 1),
        ("docker_gwbridge", "192.0.0.1/16", 1),
        ("nous-gate0", "192.0.2.129/25", 1),
        ("eth0", "192.0.2.2/24", 0),
        ("docker0", "198.51.100.1/24", 0),
    ],
)
def test_a_home_subnet_that_a_docker_bridge_of_the_server_lies_in_is_refused(stub, name, address, code):
    stub.conf.write_text(f"HOME_SUBNET={HOME}\n")
    (stub.state / "ip").write_text(f"5: {name}    inet {address} scope global {name}\\       valid_lft forever\n")
    assert stub.run("start").returncode == code
    assert stub.chain() == (WITHOUT_HOME if code else WITH_HOME)


@linux_only
def test_the_guard_and_the_gate_refuse_the_same_docker_ranges():
    import importlib.util

    spec = importlib.util.spec_from_file_location("nous_box_gate_for_guard", OPS.parents[1] / "box" / "gate.py")
    gate = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = gate
    spec.loader.exec_module(gate)
    function = re.search(r"^docker_ranges\(\) \{.*?^\}", GUARD.read_text(), re.M | re.S)[0]
    got = subprocess.run(["sh", "-c", function + "\ndocker_ranges"], capture_output=True, text=True, check=True).stdout
    assert got.split() == [str(n) for n in gate.DOCKER_RANGES]


@linux_only
@pytest.mark.parametrize("line", ["", "NEVER=\n", 'NEVER=" "\n'])
def test_without_a_never_list_the_home_subnet_passes(stub, line):
    stub.conf.write_text(f"HOME_SUBNET={HOME}\n{line}")
    assert stub.run("start").returncode == 0
    assert stub.chain() == WITH_HOME


@linux_only
@pytest.mark.parametrize("home", [HOME, ""])
def test_the_never_list_is_dropped_after_the_server_rule_and_before_every_pass(stub, home):
    stub.conf.write_text(f'HOME_SUBNET={home}\nNEVER="192.0.2.7, 192.0.2.8 203.0.113.9"\r\n')
    assert stub.run("start").returncode == 0
    never = [f"-A NOUS-BOX -d {a}/32 -j DROP" for a in ("192.0.2.7", "192.0.2.8", "203.0.113.9")]
    assert stub.chain() == NEVER + never + INNER + (PASS_HOME if home else []) + REST
    stub.has(prerouting=JUMPS, v6=JUMPS, chain=stub.chain(), chain6=V6)
    done = stub.run("status")
    assert (done.returncode, done.stdout.splitlines()[-1]) == (
        0,
        f"in force, home subnet: {home or 'none'}, never: 3",
    )
    stub.has(chain=WITH_HOME)
    assert stub.run("status").returncode == 3


@linux_only
@pytest.mark.parametrize(
    "bad", ["device.example", "192.0.2", "192.0.2.256", "192.0.2.0/24", "192.0.02.7", "192.0.2.7.", "*"]
)
def test_a_never_list_that_cannot_be_kept_closes_home_and_the_readable_part_holds(stub, bad):
    stub.conf.write_text(f"HOME_SUBNET={HOME}\nNEVER=192.0.2.7 {bad} 203.0.113.9\n")
    done = stub.run("start")
    assert done.returncode == 1
    assert "NEVER refused" in done.stderr
    never = [f"-A NOUS-BOX -d {a}/32 -j DROP" for a in ("192.0.2.7", "203.0.113.9")]
    assert stub.chain() == NEVER + never + INNER + REST


@linux_only
def test_the_settings_are_read_and_not_executed(stub, tmp_path):
    stub.conf.write_text(f"HOME_SUBNET=$(touch {tmp_path}/ran)\ntouch {tmp_path}/ran\nBRIDGES=`touch {tmp_path}/ran`\n")
    assert stub.run("start").returncode == 1
    assert not (tmp_path / "ran").exists()
    assert stub.chain() == WITHOUT_HOME


@linux_only
def test_further_bridges_are_covered_without_the_home_subnet(stub):
    stub.conf.write_text(f"HOME_SUBNET={HOME}\nBRIDGES=nous-gate0 nous-sbx1 other0\n")
    assert stub.run("start").returncode == 0
    assert stub.chain() == WITH_HOME
    assert stub.given("iptables-restore")[-3:] == [*INSERTS, "-I PREROUTING 3 -i other0 -j NOUS-BOX"]
    assert stub.given("ip6tables-restore")[-1] == "-I PREROUTING 3 -i other0 -j NOUS-BOX"


@linux_only
@pytest.mark.parametrize("name", ["UPPER0", "a/b", "name-longer-than-15", "-x", "*"])
def test_a_bridge_name_that_is_not_one_is_refused_and_the_rest_holds(stub, name):
    stub.conf.write_text(f"HOME_SUBNET={HOME}\nBRIDGES={name}\n")
    assert stub.run("start").returncode == 1
    assert stub.given("iptables-restore") == [":NOUS-BOX - [0:0]", *WITH_HOME, *INSERTS]


# -- start: the jumps --

FOREIGN = "-A PREROUTING -d 198.51.100.9/32 ! -i nous-gate0 -j DROP"


@linux_only
def test_jumps_that_are_in_force_are_not_touched(stub):
    stub.has(prerouting=[*JUMPS, FOREIGN], v6=JUMPS)
    assert stub.run("start").returncode == 0
    assert stub.given("iptables-restore") == [":NOUS-BOX - [0:0]", *WITHOUT_HOME]
    assert stub.given("ip6tables-restore") == [":NOUS-BOX - [0:0]", *V6]


@linux_only
@pytest.mark.parametrize(
    "rules",
    [
        [JUMPS[0]],
        [JUMPS[1], JUMPS[0]],
        [*JUMPS, JUMPS[0]],
        [FOREIGN, *JUMPS],
        [JUMPS[0], FOREIGN, JUMPS[1]],
        [*JUMPS, "-A PREROUTING -i gone0 -j NOUS-BOX"],
    ],
)
def test_jumps_that_are_missing_doubled_or_not_first_are_set_in_the_same_transaction(stub, rules):
    stub.has(prerouting=rules)
    assert stub.run("start").returncode == 0
    deletes = [r.replace("-A ", "-D ", 1) for r in rules if r.endswith("NOUS-BOX")]
    assert stub.given("iptables-restore") == [":NOUS-BOX - [0:0]", *WITHOUT_HOME, *deletes, *INSERTS]


OTHER = "-I PREROUTING 3 -i other0 -j NOUS-BOX"
NEVER_ONE = ["-A NOUS-BOX -d 192.0.2.7/32 -j DROP"]
FEWER = {
    "once": NEVER + NEVER_ONE + INNER + REST + [*INSERTS, OTHER],
    HOME: NEVER + NEVER_ONE + INNER + REST + [*INSERTS, OTHER],
    "192.0.2.7/32": WITHOUT_HOME + [*INSERTS, OTHER],
    "other0": WITHOUT_HOME + INSERTS,
}


@linux_only
@pytest.mark.parametrize("refused", FEWER)
def test_when_the_rules_with_the_values_of_the_file_cannot_be_set_as_few_as_needed_are_left_out(stub, refused):
    stub.conf.write_text(f"HOME_SUBNET={HOME}\nNEVER=192.0.2.7\nBRIDGES=other0\n")
    if refused == "once":
        (stub.state / "once.iptables-restore").touch()
    else:
        (stub.state / "refuses").write_text(refused + "\n")
    done = stub.run("start")
    assert done.returncode == 1
    assert "start: iptables failed" in done.stderr
    assert stub.given("iptables-restore") == [":NOUS-BOX - [0:0]", *FEWER[refused]]
    assert stub.given("ip6tables-restore")[-1] == (INSERTS[-1] if refused == "other0" else OTHER)


@linux_only
@pytest.mark.parametrize(
    ("chain", "jumps", "kept"),
    [
        (WITH_HOME, [*JUMPS, "-A PREROUTING -i other0 -j NOUS-BOX"], True),
        (WITH_HOME[1:], JUMPS, False),
        ([], JUMPS, False),
        (WITH_HOME, JUMPS[:1], False),
        (WITH_HOME, ["-A PREROUTING -j ACCEPT", *JUMPS], False),
    ],
)
def test_the_two_fixed_bridges_alone_are_set_only_when_no_rules_are_in_force(stub, chain, jumps, kept):
    stub.conf.write_text(f"HOME_SUBNET={HOME}\nBRIDGES=other0\n")
    stub.has(prerouting=jumps, chain=chain)
    (stub.state / "refuses").write_text("^COMMIT\n")
    assert stub.run("start").returncode == 1
    tried = [c for c in stub.calls() if c.startswith("iptables-restore")]
    assert len(tried) == (3 if kept else 4)


@linux_only
def test_a_transaction_that_fails_is_reported_and_the_other_family_is_still_done(stub):
    (stub.state / "iptables-restore.fails").touch()
    done = stub.run("start")
    assert done.returncode == 1
    assert "start: iptables failed" in done.stderr
    assert stub.chain("ip6tables-restore") == V6
    (stub.state / "iptables-restore.fails").unlink()
    (stub.state / "ip6tables-restore.fails").touch()
    assert stub.run("start").returncode == 1


@linux_only
def test_two_starts_at_once_run_one_after_the_other(stub):
    (stub.state / "slow").write_text("0.6")
    args = ["sh", str(GUARD), "start"]
    began = time.monotonic()
    both = [subprocess.Popen(args, env=stub.env) for _ in range(2)]
    assert [p.wait(30) for p in both] == [0, 0]
    assert time.monotonic() - began >= 2.3  # two starts, two transactions each
    order = [c.split("-")[0] for c in stub.calls() if "restore" in c]
    assert order == ["iptables", "ip6tables"] * 2


# -- stop and status --


@linux_only
def test_stop_removes_our_jumps_and_our_chain_and_nothing_else(stub):
    stub.has(prerouting=[*JUMPS, FOREIGN, JUMPS[0]], v6=JUMPS, chain=WITH_HOME, chain6=V6)
    assert stub.run("stop").returncode == 0
    deletes = [j.replace("-A ", "-D ", 1) for j in [*JUMPS, JUMPS[0]]]
    assert stub.given("iptables-restore") == [*deletes, "-F NOUS-BOX", "-X NOUS-BOX"]
    assert stub.given("ip6tables-restore") == [*deletes[:2], "-F NOUS-BOX", "-X NOUS-BOX"]


@linux_only
def test_stop_with_nothing_there_changes_nothing(stub):
    stub.has(prerouting=[FOREIGN])
    assert stub.run("stop").returncode == 0
    assert not [c for c in stub.calls() if "restore" in c]


@linux_only
def test_status_is_0_only_when_exactly_the_rules_are_in_force(stub):
    stub.conf.write_text(f"HOME_SUBNET={HOME}\n")
    good = {"prerouting": [*JUMPS, FOREIGN], "v6": JUMPS, "chain": WITH_HOME, "chain6": V6}
    stub.has(**good)
    done = stub.run("status")
    assert done.returncode == 0
    assert done.stdout.endswith(f"in force, home subnet: {HOME}, never: 0\n")
    assert all(f"  {line}\n" in done.stdout for line in [*WITH_HOME, *JUMPS, *V6])
    assert FOREIGN not in done.stdout
    for change in (
        {"prerouting": [JUMPS[0]]},
        {"prerouting": [FOREIGN, *JUMPS]},
        {"prerouting": [*JUMPS, JUMPS[0]]},
        {"v6": [JUMPS[1]]},
        {"chain": WITH_HOME[1:]},
        {"chain": WITHOUT_HOME},
        {"chain": [*WITH_HOME[3:], *WITH_HOME[:3]]},
        {"chain": ["-A NOUS-BOX -j RETURN", *WITH_HOME]},
        {"chain6": ["-A NOUS-BOX -j RETURN", *V6]},
    ):
        stub.has(**good | change)
        done = stub.run("status")
        assert (done.returncode, "NOT in force" in done.stdout) == (3, True), change
    assert not [c for c in stub.calls() if "restore" in c]


@linux_only
@pytest.mark.parametrize("args", [[], ["restart"], ["-S"]])
def test_anything_else_is_a_usage_error(stub, args):
    done = subprocess.run(["sh", str(GUARD), *args], env=stub.env, capture_output=True, text=True)
    assert done.returncode == 2
    assert not (stub.state / "calls").exists()


# -- the real commands, in a network namespace of their own --


def _can_run_live():
    if not sys.platform.startswith("linux") or os.geteuid() != 0 or not shutil.which("iptables-restore"):
        return False
    return subprocess.run(["unshare", "-n", "iptables", "-t", "raw", "-S"], capture_output=True).returncode == 0


live = pytest.mark.skipif(not _can_run_live(), reason="needs root, iptables and a network namespace of its own")


def in_namespace(tmp_path, script, home=HOME, more=""):
    conf = tmp_path / "conf"
    conf.write_text((f"HOME_SUBNET={home}\n" if home else "") + more)
    (tmp_path / "g").write_text(f'#!/bin/sh\nexec sh "{GUARD}" "$@"\n')
    (tmp_path / "g").chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "NOUS_SBX_GUARD_CONF": str(conf),
        "NOUS_SBX_GUARD_LOCK": str(tmp_path / "lock"),
    }
    done = subprocess.run(
        ["unshare", "-n", "sh", "-c", script], env=env, capture_output=True, text=True, timeout=120, cwd=tmp_path
    )
    assert done.returncode == 0, done.stdout + done.stderr
    return done.stdout


@live
@pytest.mark.parametrize("home", [HOME, None])
def test_live_start_three_times_status_and_stop_leave_a_foreign_rule_as_it_was(tmp_path, home):
    out = in_namespace(
        tmp_path,
        f"""
        iptables -t raw {FOREIGN}
        ip6tables -t raw -A PREROUTING -i nous-sbx0 -j ACCEPT
        save() {{ {{ iptables -t raw -S; ip6tables -t raw -S; }}; }}
        save >before
        g status >/dev/null; echo "status before: $?"
        g start; g start; g start; echo "start: $?"
        g status >/dev/null; echo "status: $?"
        save; echo "--"
        g stop; echo "stop: $?"; g stop; echo "stop: $?"
        save | cmp - before && echo same
        """,
        home,
    )
    chain = WITH_HOME if home else WITHOUT_HOME
    v4 = ["-N NOUS-BOX", *JUMPS, FOREIGN, *chain]
    v6 = ["-N NOUS-BOX", *JUMPS, "-A PREROUTING -i nous-sbx0 -j ACCEPT", *V6]
    policies = ["-P PREROUTING ACCEPT", "-P OUTPUT ACCEPT"]
    assert out.splitlines() == [
        "status before: 3",
        "start: 0",
        "status: 0",
        *policies,
        *v4,
        *policies,
        *v6,
        "--",
        "stop: 0",
        "stop: 0",
        "same",
    ]


@live
def test_live_the_never_list_is_in_force_as_the_status_expects_it(tmp_path):
    out = in_namespace(
        tmp_path,
        "g start; g status >/dev/null; echo $?; iptables -t raw -S NOUS-BOX; "
        'sed -i /NEVER/d "$NOUS_SBX_GUARD_CONF"; g status >/dev/null; echo $?',
        more="NEVER=192.0.2.7\n",
    )
    never = ["-A NOUS-BOX -d 192.0.2.7/32 -j DROP"]
    assert out.splitlines() == ["0", "-N NOUS-BOX", *NEVER, *never, *INNER, *PASS_HOME, *REST, "3"]


@live
def test_live_a_transaction_with_a_bad_line_changes_nothing(tmp_path):
    out = in_namespace(
        tmp_path,
        """
        g start && iptables -t raw -S >before
        sed 's/LOCAL BROADCAST MULTICAST/LOCAL NOSUCHTYPE/' "@GUARD@" >bad
        sh bad start; echo "start: $?"
        iptables -t raw -S | cmp - before && echo same
        """.replace("@GUARD@", str(GUARD)),
    )
    assert out.splitlines() == ["start: 1", "same"]


@live
def test_live_a_home_subnet_that_the_firewall_refuses_leaves_the_other_rules_also_from_an_empty_table(tmp_path):
    (tmp_path / "iptables-restore").write_text(
        f"#!/bin/sh\nsed 's#-d {HOME} #-d {HOME}x #' | {shutil.which('iptables-restore')} \"$@\"\n"
    )
    (tmp_path / "iptables-restore").chmod(0o755)
    out = in_namespace(
        tmp_path,
        "g start 2>/dev/null; echo $?; iptables -t raw -S | grep NOUS; g status >/dev/null; echo $?",
        more="BRIDGES=other0\n",
    )
    jumps = [*JUMPS, "-A PREROUTING -i other0 -j NOUS-BOX"]
    assert out.splitlines() == ["1", "-N NOUS-BOX", *jumps, *WITHOUT_HOME, "3"]


@live
def test_live_jumps_to_an_empty_or_flushed_chain_are_repaired(tmp_path):
    out = in_namespace(
        tmp_path,
        """
        g start; iptables -t raw -F NOUS-BOX; g status >/dev/null; echo $?; g start; g status >/dev/null; echo $?
        iptables -t raw -F; g status >/dev/null; echo $?; g start; g status >/dev/null; echo $?
        ip6tables -t raw -F; g status >/dev/null; echo $?; g start; g status >/dev/null; echo $?
        iptables -t raw -I PREROUTING -j ACCEPT; g status >/dev/null; echo $?; g start; g status >/dev/null; echo $?
        """,
    )
    assert out.split() == ["3", "0"] * 4


@live
def test_live_thirty_pairs_of_starts_end_right_and_no_sample_is_without_the_first_rule(tmp_path):
    out = in_namespace(
        tmp_path,
        """
        g start
        ( for i in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20 21 22 23 24 25 26 27 28 29 30; do
            g start & g start & wait; g status >/dev/null || echo "wrong after pair $i"; done; touch done ) &
        n=0; open=0
        while [ ! -e done ]; do
          s=$(iptables-save -t raw); n=$((n + 1))
          for r in "-A PREROUTING -i nous-sbx+ -j NOUS-BOX" "-A PREROUTING -i nous-gate0 -j NOUS-BOX" \
                   "-A NOUS-BOX -m addrtype --dst-type LOCAL -j DROP"; do
            case "$s" in *"$r"*) ;; *) open=$((open + 1)) ;; esac
          done
        done
        wait
        [ $n -ge 20 ] && echo "enough samples, open $open"
        """,
    )
    assert out.splitlines() == ["enough samples, open 0"]


# -- units and text --


def _unit(name):
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    parser.optionxform = str
    parser.read_string((OPS / name).read_text(encoding="utf-8"))
    return parser


def test_the_boot_unit_runs_before_docker_stays_active_and_removes_nothing():
    unit = _unit("nous-sbx-guard.service")
    assert unit["Unit"]["Before"] == "docker.service"
    service = unit["Service"]
    assert (service["Type"], service["RemainAfterExit"]) == ("oneshot", "yes")
    assert service["ExecStart"] == "/usr/local/sbin/nous-sbx-guard start"
    assert service["ExecReload"] == "/usr/local/sbin/nous-sbx-guard start"
    assert not {"ExecStop", "ExecStopPost"} & set(service)
    assert unit["Install"]["WantedBy"] == "multi-user.target"


def test_the_timer_starts_a_unit_that_ends_after_each_run_and_stops_nothing():
    timer = _unit("nous-sbx-guard-check.timer")
    assert timer["Timer"]["OnCalendar"] == "minutely"
    assert timer["Timer"]["Unit"] == "nous-sbx-guard-check.service"
    service = _unit("nous-sbx-guard-check.service")["Service"]
    assert service["Type"] == "oneshot"
    assert service["ExecStart"] == "/usr/local/sbin/nous-sbx-guard start"
    assert not {"RemainAfterExit", "ExecStop", "ExecStopPost"} & set(service)


def test_the_files_have_unix_line_ends_and_name_no_address_of_a_host():
    allowed = [ipaddress.IPv4Network(n) for n in (HOME, "198.51.100.0/24", "203.0.113.0/24")]
    constants = {p.split("/")[0] for p in PRIVATE}
    for path in sorted(OPS.glob("nous-sbx-guard*")):
        raw = path.read_bytes()
        assert b"\r\n" not in raw, path.name
        for found in re.findall(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", raw.decode("ascii")):
            assert found in constants or any(ipaddress.IPv4Address(found) in n for n in allowed), (path.name, found)
    assert len(list(OPS.glob("nous-sbx-guard*"))) == 4
