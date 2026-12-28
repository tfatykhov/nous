"""The separate box in docker-compose.yml: what its containers may have, and what the application's service gains."""

import importlib.util
import re
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
TEXT = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
COMPOSE = yaml.safe_load(TEXT)
SERVICES = COMPOSE["services"]
BOXES = ["nous-box1", "nous-box2"]
SMALL = ["nous-gate", "nous-keeper", "nous-relay"]
BOX = BOXES + SMALL
READ = "ro,nocopy"  # a reader: a new volume gets its owner from the image of its writer


def environment(name):
    return dict(line.split("=", 1) for line in SERVICES[name].get("environment", []))


def mounts(name):
    """{target: (source, mode)}; the source may hold a variable with a default."""
    out = {}
    for line in SERVICES[name]["volumes"]:
        line = line.replace("${NOUS_COMMAND_USER:+member-shares:}", "member-shares:")
        source, target, mode = re.fullmatch(r"(\$\{[^}]*\}|[^:]+):([^:]+)(?::(ro(?:,nocopy)?))?", line).groups()
        out[target] = (source, mode or "rw")
    return out


# -- every container of the box --


@pytest.mark.parametrize("name", BOX)
def test_a_container_of_the_box_runs_only_with_its_profile_and_has_no_more_rights_than_it_needs(name):
    s = SERVICES[name]
    assert s["profiles"] == ["box"]
    assert s["read_only"] is True and s["init"] is True
    assert s["cap_drop"] == ["ALL"]
    rights = ["SETUID", "SETGID", "KILL", "CHOWN"] if name in BOXES else ["SETUID", "SETGID", "CHOWN", "KILL"]
    assert s.get("cap_add", []) == (rights if name in [*BOXES, "nous-keeper"] else [])
    assert s["security_opt"] == ["no-new-privileges:true"]
    assert s["mem_limit"] == s["memswap_limit"]
    assert s["pids_limit"] == (512 if name in BOXES else 128)
    assert s["restart"] == "unless-stopped"
    assert s["logging"] == {"driver": "json-file", "options": {"max-size": "10m", "max-file": "2"}}
    assert s["container_name"] == name
    common = """profiles read_only init cap_drop security_opt mem_limit memswap_limit pids_limit restart logging
    container_name build image pull_policy environment volumes""".split()
    own = {
        "nous-box1": "cap_add cpus cpu_shares oom_score_adj shm_size sysctls tmpfs networks",
        "nous-gate": "command user networks sysctls",
        "nous-keeper": "command user network_mode cap_add",
        "nous-relay": "command user networks sysctls",
    }
    assert set(s) == {*common, *own["nous-box1" if name in BOXES else name].split()}


def test_the_file_and_the_applications_service_have_no_other_keys():
    assert set(COMPOSE) == {"x-box", "x-box-logging", "x-box-small", "services", "networks", "volumes"}
    assert set(SERVICES["nous"]) == set(
        "build container_name init stop_grace_period cap_add ports environment volumes depends_on restart".split()
    )
    assert SERVICES["nous"]["cap_add"] == ["NET_ADMIN"]
    assert SERVICES["nous"]["ports"] == ["${NOUS_PORT:-8000}:8000"]


@pytest.mark.parametrize("name", SERVICES)
def test_no_service_gets_a_file_of_values_more_rights_or_another_services_volumes(name):
    assert not {"env_file", "privileged", "pid", "ipc", "uts", "volumes_from", "extends", "devices"} & set(
        SERVICES[name]
    )
    assert SERVICES[name].get("profiles", []) == (
        ["box"] if name in BOX else ["eval"] if name == "nous-eval-db" else []
    )


@pytest.mark.parametrize("name", BOX)
def test_the_images_come_from_the_box_folder_alone_under_the_deployed_commit(name):
    s = SERVICES[name]
    target = "box" if name in BOXES else "small"
    assert s["build"] == {"context": "./box", "target": target}
    assert s["image"] == f"{name if target == 'box' else 'nous-box-' + name[5:]}:${{NOUS_BUILD_COMMIT:-local}}"
    assert [x.get("image") for x in SERVICES.values()].count(s["image"]) == 1
    assert s["pull_policy"] == "never"


def test_the_users_and_limits():
    assert [SERVICES[n].get("user") for n in BOX] == [None, None, "65534:65534", "0:0", "65534:65534"]
    assert [SERVICES[n]["mem_limit"] for n in BOX] == [*["${BOX_MEMORY:-768m}"] * 2, "128m", "192m", "128m"]
    box = SERVICES["nous-box1"]
    assert (box["cpus"], box["cpu_shares"], box["oom_score_adj"], box["shm_size"]) == ("${BOX_CPUS:-1.5}", 256, 500, "1m")
    assert box["sysctls"] == {
        "kernel.shmall": 256,
        "kernel.shmmax": 1048576,
        "kernel.msgmni": 16,
        "kernel.sem": "32 1024 32 32",
    }
    for name in ("nous-gate", "nous-relay"):  # an address of one network is not answered for on another
        assert SERVICES[name]["sysctls"] == {"net.ipv4.conf.all.arp_ignore": 1, "net.ipv4.ip_forward": 0}
    assert box["tmpfs"] == ["/tmp:size=512m,mode=1777,exec"]
    assert [SERVICES[n].get("command") for n in SMALL] == [["python", f"/srv/{n[5:]}.py"] for n in SMALL]
    assert "command" not in box


def test_the_boxes_differ_in_their_number_alone():
    text = [repr(SERVICES[name]) for name in BOXES]
    assert text[0] != text[1]
    for a, b in (("nous-box1", "nous-box2"), ("box1-in", "box2-in"), ("BOX_NUMBER=1", "BOX_NUMBER=2")):
        text[0] = text[0].replace(a, b)
    assert text[0] == text[1]


PLACES = {f"/boxes/{n}": (f"nous-box{n}-status", READ) for n in (1, 2)}


def test_the_mounts_are_exactly_these():
    assert mounts("nous-box1") == {
        "/work": ("${BOX_WORK_DIR:-nous-box-work}", "rw"),
        "/run/nous-box": ("nous-box1-sock", "rw"),
        "/status": ("nous-box1-status", "rw"),
        "/keeper": ("nous-keeper-status", READ),
    }
    conf = {"/conf": ("nous-box-conf", READ), **PLACES}
    assert mounts("nous-gate") == {**conf, "/status-gate": ("nous-gate-status", "rw")}
    assert mounts("nous-keeper") == {
        **conf,
        "/work": ("${BOX_WORK_DIR:-nous-box-work}", "rw"),
        "/store": ("${BOX_STORE_DIR:-nous-box-store}", "rw"),
        "/status-keeper": ("nous-keeper-status", "rw"),
    }
    assert mounts("nous-relay") == {**conf, "/status-relay": ("nous-relay-status", "rw")}


def test_the_networks_are_exactly_these():
    for n, name in enumerate(BOXES, 1):
        assert SERVICES[name]["networks"] == [f"box{n}-in"]  # no other box is on it
    inner = ("box1-in", "box2-in")
    assert SERVICES["nous-gate"]["networks"] == {**{n: {"aliases": ["gate"]} for n in inner}, "box-out": {}}
    assert SERVICES["nous-relay"]["networks"] == {**{n: {"aliases": ["relay"]} for n in inner}, "relay-out": {}}
    assert SERVICES["nous-keeper"]["network_mode"] == "none" and "networks" not in SERVICES["nous-keeper"]
    bridge = "com.docker.network.bridge.name"
    assert COMPOSE["networks"] == {
        "box1-in": {"internal": True, "enable_ipv6": False, "driver_opts": {bridge: "nous-sbx1"}},
        "box2-in": {"internal": True, "enable_ipv6": False, "driver_opts": {bridge: "nous-sbx2"}},
        "box-out": {"enable_ipv6": False, "driver_opts": {bridge: "nous-gate0"}},
        "relay-out": {"enable_ipv6": False, "driver_opts": {bridge: "nous-rel0"}},
    }
    assert all(len(n["driver_opts"][bridge]) <= 15 for n in COMPOSE["networks"].values())


@pytest.mark.parametrize("name", [n for n in SERVICES if n not in BOX])
def test_no_other_service_is_on_a_network_of_the_box(name):
    assert "networks" not in SERVICES[name] and "network_mode" not in SERVICES[name]


def test_the_bridge_names_are_the_guards():
    guard = (ROOT / "scripts" / "ops" / "nous-sbx-guard").read_text(encoding="utf-8")
    assert "\nINNER=nous-sbx+  #" in guard and "\nOUTER=nous-gate0\n" in guard


# -- what they are told --


def test_the_environment_is_exactly_this_and_only_the_relay_has_a_key():
    for n, name in enumerate(BOXES, 1):
        assert environment(name).pop("BOX_NUMBER") == str(n)
    assert environment("nous-box1") == {
        "BOX_NUMBER": "1",
        "BOX_WORK_MAX_GB": "${BOX_WORK_MAX_GB:-}",
        "BOX_CANARY_PORT": "${BOX_CANARY:-}",
        "BOX_SERVER": "${BOX_SERVER:-}",
        "BOX_PROBE_PUBLIC": "${BOX_PROBE_PUBLIC:-}",
        "BOX_PROBE_NAME": "${BOX_PROBE_NAME:-}",
        "BOX_CODE_HOST": "${BOX_RELAY_HOST:-}",
    }
    assert environment("nous-gate") == {
        "GATE_HOME": "${BOX_HOME_SUBNET:-}",
        "GATE_SERVER": "${BOX_SERVER_ALL:-${BOX_SERVER:-}}",
        "GATE_CANARY": "${BOX_CANARY:-}",
        "GATE_NEVER": "${BOX_NEVER:-}",
        "GATE_STATUS": "/status-gate/gate.json",
        "GATE_LOG": "/status-gate/gate.log",
    }
    assert environment("nous-keeper") == {"KEEPER_STATUS": "/status-keeper", "KEEPER_BOXES": "/boxes"}
    assert environment("nous-relay") == {
        "RELAY_HOST": "${BOX_RELAY_HOST:-}",
        "RELAY_KEY": "${BOX_RELAY_KEY:-}",
        "RELAY_CANARY": "${BOX_CANARY:-}",
        "RELAY_API_HOST": "${BOX_RELAY_API_HOST:-}",
        "RELAY_NO_MERGE": "${BOX_RELAY_NO_MERGE:-tfatykhov/nous}",
        "RELAY_STATUS": "/status-relay/relay.json",
        "RELAY_LOG": "/status-relay/relay.log",
    }
    assert TEXT.count("BOX_RELAY_KEY") == 1


def test_no_value_of_the_box_is_required_and_none_but_a_size_and_a_folder_has_a_default():
    used = re.findall(r"\$\{(BOX_[A-Z_]+)(:?[-?+])(?=([^}]*))", TEXT)
    assert len(used) == len(re.findall(r"\$\{?BOX_", TEXT))
    assert {op for _, op, _ in used} == {":-"}
    assert {(n, d) for n, _, d in used if d} == {
        ("BOX_MEMORY", "768m"),
        ("BOX_CPUS", "1.5"),
        ("BOX_RELAY_NO_MERGE", "tfatykhov/nous"),  # also when it is empty: the relay's backstop
        ("BOX_SERVER_ALL", "${BOX_SERVER:-"),
        ("BOX_WORK_DIR", "nous-box-work"),
        ("BOX_STORE_DIR", "nous-box-store"),
    }


def test_every_value_of_the_box_is_named_and_empty_in_the_example_file_and_described_in_the_reference():
    example = (ROOT / ".env.example").read_text(encoding="utf-8")
    reference = (ROOT / "docs" / "reference" / "sandbox.md").read_text(encoding="utf-8")
    names = set(re.findall(r"\$\{(BOX_[A-Z_]+)", TEXT))
    assert set(re.findall(r"^#? ?(BOX_[A-Z_]+)=$", example, re.M)) == names
    assert not re.search(r"^#? ?BOX_[A-Z_]+=.", example, re.M)
    assert all(f"`{n}`" in reference for n in names)


def _program(name):
    spec = importlib.util.spec_from_file_location(f"box_{name}_for_compose", ROOT / "box" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_the_programs_read_every_variable_they_are_given():
    for name, program in (
        ("nous-gate", "gate"),
        ("nous-relay", "relay"),
        ("nous-keeper", "keeper"),
        ("nous-box1", "server"),
    ):
        text = (ROOT / "box" / f"{program}.py").read_text(encoding="utf-8")
        for variable in environment(name):
            assert variable in text, (name, variable)


def test_the_gate_takes_the_server_address_with_and_without_further_ones():
    host = _program("gate").Host
    assert len(host.parse("192.0.2.0/24", "192.0.2.2", "22").server) == 1
    assert len(host.parse("192.0.2.0/24", "192.0.2.2" + "," + "203.0.113.1", "22").server) == 2


# -- the application --


def test_the_application_gains_eight_mounts_and_nothing_else_of_the_boxes():
    assert mounts("nous") == {
        "/root/.cache/huggingface": ("huggingface_cache", "rw"),
        "/tmp/nous-workspace": ("nous-workspace", "rw"),
        "/var/lib/nous/chat-files": ("nous-chat-files", "rw"),
        "/var/lib/nous/owner": ("nous-owner", "rw"),
        "/var/lib/nous/sharing": ("member-shares", "rw"),
        "/run/nous-boxes/1": ("nous-box1-sock", READ),
        "/run/nous-boxes/2": ("nous-box2-sock", READ),
        "/run/nous-boxes-conf": ("nous-box-conf", "rw"),
        "/run/nous-boxes-status/box1": ("nous-box1-status", READ),
        "/run/nous-boxes-status/box2": ("nous-box2-status", READ),
        "/run/nous-boxes-status/gate": ("nous-gate-status", READ),
        "/run/nous-boxes-status/keeper": ("nous-keeper-status", READ),
        "/run/nous-boxes-status/relay": ("nous-relay-status", READ),
    }
    assert "${BOX_" not in "\n".join(SERVICES["nous"]["environment"])
    assert list(SERVICES["nous"]["depends_on"]) == ["postgres"]


def test_the_keepers_folder_is_roots_alone_in_the_image():
    assert "install -d -m 0700 /status-keeper" in (ROOT / "box" / "Dockerfile").read_text(encoding="utf-8")


@pytest.mark.parametrize("name", SERVICES)
def test_no_service_has_the_docker_socket_and_only_the_boxes_and_the_keeper_have_the_work_folder(name):
    if "volumes" not in SERVICES[name]:
        return
    sources = [s for s, _ in mounts(name).values()]
    assert not [s for s in sources if "docker.sock" in s]
    assert ("member-shares" in sources) == (name == "nous")
    assert ("nous-owner" in sources) == (name == "nous")
    assert any("BOX_WORK_DIR" in s for s in sources) == (name in (*BOXES, "nous-keeper"))
    assert any("BOX_STORE_DIR" in s for s in sources) == (name == "nous-keeper")
    if name != "nous" and name not in BOX:
        assert not [s for s in sources if re.match(r"nous-(box[12]?|gate|keeper|relay)-", s)]


def test_the_first_boot_scripts_are_read_only_and_ordered_after_the_seed():
    init = mounts("postgres")
    assert init["/docker-entrypoint-initdb.d/004-browser-setup.sql"] == (
        "./sql/migrations/172_browser_setup.sql", "ro"
    )
    assert init["/docker-entrypoint-initdb.d/005-first-boot.sql"] == ("./sql/first_boot.sql", "ro")


def test_every_named_volume_is_declared_and_none_is_anything_but_a_plain_one():
    named = set()
    for name in SERVICES:
        for source, _ in mounts(name).values() if "volumes" in SERVICES[name] else ():
            source = re.sub(r"^\$\{[A-Z_]+:-([^}]*)\}$", r"\1", source)
            if not source.startswith("."):
                named.add(source)
    assert named == set(COMPOSE["volumes"])
    assert set(COMPOSE["volumes"].values()) == {None}


# -- the host steps --


def test_every_documented_start_of_the_box_uses_the_images_of_the_build():
    reference = (ROOT / "docs" / "reference" / "sandbox.md").read_text(encoding="utf-8")
    starts = re.findall(r"docker compose --profile box up -d(.*)", reference)
    assert len(starts) == 4 and all(s.startswith(" --no-build nous-") for s in starts)
    builds = re.findall(r"^(.*)docker compose --profile box build (.*)$", reference, re.M)
    assert len(builds) == 2 and all(names.split() == BOX for _, names in builds)
    assert not [before for before, _ in builds if "NOUS_BUILD_COMMIT" in before]
