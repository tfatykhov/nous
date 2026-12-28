"""CI workflow sanity: shell-level mistakes in ``run:`` steps."""

from __future__ import annotations

import json
import re
import subprocess
import sys
import textwrap
import zipfile
from pathlib import Path
from unittest.mock import Mock

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parent.parent / ".github" / "workflows"
RULESET = Path(__file__).resolve().parent.parent / "scripts" / "ops" / "main-ruleset.json"
GITHUB_ACTIONS_APP_ID = 15368


def _step(name: str) -> str:
    """The text of one step of ci.yml, from its name to the next step."""
    text = (WORKFLOWS / "ci.yml").read_text()
    return text.split(f"- name: {name}\n", 1)[1].split("- name:", 1)[0]


def test_pip_version_specifiers_are_quoted() -> None:
    # An unquoted `pip install ruff>=0.8` is `pip install ruff` with stdout
    # redirected to a file named `=0.8`: the constraint is silently dropped.
    bad = []
    for workflow in sorted(WORKFLOWS.glob("*.yml")):
        for lineno, line in enumerate(workflow.read_text().splitlines(), 1):
            if "pip install" not in line:
                continue
            unquoted = re.sub(r"\"[^\"]*\"|'[^']*'", "", line)
            if "<" in unquoted or ">" in unquoted:
                bad.append(f"{workflow.name}:{lineno}: {line.strip()}")
    assert not bad, bad


def test_the_application_role_job_deselects_the_modules_that_write_scores() -> None:
    # The DB roles job connects as nous_app, which may not write scoring.*; the modules that do carry the marker.
    step = _step("Run the tests as the application role")
    assert re.search(r"^\s+DB_USER: nous_app$", step, re.M), step
    run = re.search(r"^\s+run: (pytest .*)$", step, re.M)
    assert run, step
    assert '-m "not scoring_writer"' in run.group(1), run.group(1)


def test_the_qualified_probe_step_fails_unless_the_probe_was_applied() -> None:
    # apply_migrations.py exits 0 and prints "applied []" when the directory holds nothing new.
    step = _step("Probe, qualified DDL applies under the application role")
    assert "9998_qualified_ddl" in step, step


def test_the_roles_step_runs_the_runbook_form_through_the_database_containers_socket() -> None:
    # db_roles.sql logs in as nous_admin (no password) before it locks the bootstrap role; over TCP from the runner
    # that login meets scram-sha-256 and fails, so both scripts go through the container's local socket.
    step = _step("Create the database roles and check them")
    container = "${{ job.services.postgres.id }}"
    roles = re.search(rf"docker exec -i [^\n]*{re.escape(container)} psql -U nous -d nous [^\n]*-f - < (\S+)", step)
    check = re.search(rf"docker exec -i {re.escape(container)} psql -U nous_admin -d nous [^\n]*-f - < (\S+)", step)
    assert roles and roles.group(1) == "scripts/ops/db_roles.sql", step
    assert check and check.group(1) == "scripts/ops/verify_db_roles.sql", step
    assert roles.start() < check.start(), step
    assert "-e NOUS_APP_DB_PASSWORD -e NOUS_SCORER_DB_PASSWORD" in roles.group(0), roles.group(0)
    assert "ON_ERROR_STOP=1" in roles.group(0) and "ON_ERROR_STOP=1" in check.group(0), step


def test_the_roles_step_passes_the_reader_password() -> None:
    # db_roles.sql refuses a first run without NOUS_READER_DB_PASSWORD (the db_query login)
    step = _step("Create the database roles and check them")
    assert re.search(r"^\s+NOUS_READER_DB_PASSWORD: \w+$", step, re.M), step
    assert "-e NOUS_APP_DB_PASSWORD -e NOUS_SCORER_DB_PASSWORD -e NOUS_READER_DB_PASSWORD " in step, step


def test_the_application_role_test_step_requires_the_reader_role() -> None:
    # tests/test_db_query_live.py logs in as nous_reader and proves its limits there; NOUS_REQUIRE_READER_ROLE turns
    # a missing role into a failure instead of a skip. The main job has no reader role and must not require one.
    step = _step("Run the tests as the application role")
    assert re.search(r"^\s+NOUS_READER_DB_PASSWORD: \w+$", step, re.M), step
    assert re.search(r'^\s+NOUS_REQUIRE_READER_ROLE: "1"$', step, re.M), step
    roles = _step("Create the database roles and check them")
    password = re.search(r"NOUS_READER_DB_PASSWORD: (\w+)", roles).group(1)
    assert f"NOUS_READER_DB_PASSWORD: {password}" in step, "the tests must log in with the password the roles step set"
    assert "NOUS_REQUIRE_READER_ROLE" not in _step("Run tests"), _step("Run tests")


def test_the_roles_are_checked_again_after_the_later_migrations() -> None:
    # A migration applied as nous_app can undo what the checks rely on (row security on a scorer input, say).
    text = (WORKFLOWS / "ci.yml").read_text()
    later = text.index("- name: Apply every later migration as the application role\n")
    again = text.index("- name: Check the database roles again after the later migrations\n")
    assert later < again, "the second check must run after the later migrations"
    step = _step("Check the database roles again after the later migrations")
    assert "psql -U nous_admin -d nous" in step and "-f - < scripts/ops/verify_db_roles.sql" in step, step


def test_the_role_script_runs_again_after_the_later_migrations() -> None:
    # db_roles.sql's reader grant stops on a listed table a later migration made unsafe (a credential-named column,
    # a view, a renamed excluded column): running it on the full schema fails the pull request, not the deploy.
    text = (WORKFLOWS / "ci.yml").read_text()
    later = text.index("- name: Apply every later migration as the application role\n")
    rerun = text.index("- name: Re-run the role script after the later migrations\n")
    again = text.index("- name: Check the database roles again after the later migrations\n")
    assert later < rerun < again
    step = _step("Re-run the role script after the later migrations")
    container = "${{ job.services.postgres.id }}"
    command = (
        f"docker exec -i {container} psql -U nous_admin -d nous -X -v ON_ERROR_STOP=1 -f - < scripts/ops/db_roles.sql"
    )
    assert command in step, step


def _jobs_running_on_every_pull_request() -> set[str]:
    """Names of the jobs whose workflow runs on every pull request: no path filter and only unconditional jobs."""
    names = set()
    for workflow in sorted(WORKFLOWS.glob("*.yml")):
        text = workflow.read_text()
        on = re.search(r"^on:\n(.*?)^\S", text, re.M | re.S).group(1)
        if not re.search(r"^  pull_request(_target)?:", on, re.M) or "paths" in on:
            continue
        for body in re.split(r"^  [\w-]+:[ \t]*\n", text.split("\njobs:\n", 1)[1], flags=re.M)[1:]:
            name = re.search(r"^    name: (.+)$", body, re.M)
            condition = re.search(r"^    if:[ \t]*(.*)$", body, re.M)
            if name and (not condition or condition.group(1) == "always()"):
                names.add(name.group(1).strip().strip("\"'"))
    return names


def test_every_required_check_runs_on_every_pull_request_and_comes_from_actions() -> None:
    # A required check that skips some pull request (a path filter, a job-level if:) leaves it waiting forever; one
    # not pinned to GitHub Actions is satisfied by a commit status of the same name posted by any Write account.
    names = _jobs_running_on_every_pull_request()
    assert "Tests" in names and ":core (JVM)" not in names, names  # the reader tells the two kinds apart
    rules = json.loads(RULESET.read_text())["rules"]
    checks = next(r for r in rules if r["type"] == "required_status_checks")["parameters"]["required_status_checks"]
    assert {c["context"] for c in checks} <= names, checks
    assert all(c.get("integration_id") == GITHUB_ACTIONS_APP_ID for c in checks), checks


def test_web_check_covers_shared_inputs_and_skips_only_known_unrelated_changes(tmp_path, monkeypatch):
    assert "Web" in _jobs_running_on_every_pull_request()
    web = yaml.safe_load((WORKFLOWS / "ci.yml").read_text())["jobs"]["web"]
    assert web["permissions"] == {"contents": "read"}
    checkout, changes, *work = web["steps"]
    assert checkout["with"]["persist-credentials"] is False
    assert changes["shell"] == "python"
    assert changes["env"]["BASE"] == "${{ github.event.pull_request.base.sha || github.event.before }}"
    assert all(step["if"] == "steps.changes.outputs.skip != 'true'" for step in work)
    setup, install, _ = work
    node = setup["with"]["node-version"]
    assert f"FROM node:{node}-slim AS dashboard" in (WORKFLOWS.parents[1] / "Dockerfile").read_text()
    assert setup["with"]["cache-dependency-path"] == "dashboard-app/package-lock.json"
    assert install["working-directory"] == "dashboard-app" and install["run"] == "npm ci"

    monkeypatch.chdir(tmp_path)

    def git(*args):
        return subprocess.check_output(["git", *args], text=True).strip()

    git("init", "-q")
    git("-c", "user.name=test", "-c", "user.email=test@example.org", "commit", "--allow-empty", "-qm", "base")
    output = tmp_path / "result"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))

    def skips(base):
        output.write_text("")
        monkeypatch.setenv("BASE", base)
        exec(changes["run"], {})
        return output.read_text().strip() == "skip=true"

    assert not skips("0" * 40)  # a push without a reachable previous tip
    unrelated = ("nous/other.py", "docs/reference/example.md", "android/app/src/main/Example.kt")
    for name in (
        "dashboard-app/src/lib/new.test.ts",
        "tests/fixtures/chat/case.json",
        "tests/fixtures/a2ui/examples/case.json",
        "nous/a2ui/catalogs/basic/catalog.json",
        "android/app/src/main/res/drawable/ic_launcher_foreground.xml",
        ".github/workflows/ci.yml",
        *unrelated,
    ):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
        git("add", name)
        assert skips(git("write-tree")) == (name in unrelated)
        git("reset", "-q")


def test_web_check_requires_each_command(monkeypatch):
    web = yaml.safe_load((WORKFLOWS / "ci.yml").read_text())["jobs"]["web"]
    step = web["steps"][-1]
    assert step["working-directory"] == "dashboard-app"
    assert step["shell"] == "python"
    commands = ["npm test", "npm run check", "npm run build"]
    jobs = {cmd: Mock() for cmd in commands}
    monkeypatch.setattr(subprocess, "Popen", lambda args: jobs[" ".join(args)])
    for job in jobs.values():
        job.wait.return_value = 0
    exec(step["run"], {})
    for job in jobs.values():
        job.wait.assert_called_once()
    for cmd, job in jobs.items():
        job.wait.return_value = 1
        with pytest.raises(SystemExit, match=cmd):
            exec(step["run"], {})
        job.wait.return_value = 0


@pytest.mark.parametrize("job", ["test", "db-roles"])
def test_required_check_needs_every_group_even_after_a_failure(job, monkeypatch):
    jobs = yaml.safe_load((WORKFLOWS / "ci.yml").read_text())["jobs"]
    gate = jobs[job]
    assert gate["needs"] == f"{job}-shards"
    groups = jobs[gate["needs"]]
    assert gate["if"] == "always()"
    assert groups["strategy"] == {"matrix": {"shard": [0, 1, 2, 3]}, "fail-fast": False}
    last = groups["steps"][-1]
    assert last["id"] == "done" and "if" not in last
    assert last["run"] == 'echo "group${{ matrix.shard }}=passed" >> "$GITHUB_OUTPUT"'
    expected = {f"group{i}": "passed" for i in range(4)}
    assert groups["outputs"] == {name: "${{ steps.done.outputs." + name + " }}" for name in expected}
    (step,) = gate["steps"]
    assert step["env"] == {"RESULTS": "${{ toJSON(needs) }}"}
    assert step["shell"] == "python"

    def check(result, outputs):
        monkeypatch.setenv("RESULTS", json.dumps({gate["needs"]: {"result": result, "outputs": outputs}}))
        exec(step["run"], {})

    check("success", expected)
    for status in ("failure", "cancelled", "skipped"):
        with pytest.raises(SystemExit) as error:
            check(status, expected)
        assert error.value.code
    # A missing group cannot be hidden behind an otherwise successful matrix result.
    for missing in expected:
        with pytest.raises(SystemExit) as error:
            check("success", {k: v for k, v in expected.items() if k != missing})
        assert error.value.code


def test_new_test_files_are_collected_once_across_the_workflow_groups(tmp_path):
    jobs = yaml.safe_load((WORKFLOWS / "ci.yml").read_text())["jobs"]
    groups = jobs["test-shards"]["strategy"]["matrix"]["shard"]
    for job in ("test-shards", "db-roles-shards"):
        (command,) = [s["run"] for s in jobs[job]["steps"] if s.get("run", "").startswith("pytest ")]
        assert "pytest tests/ " in command and "-p scripts.ci.shard --ci-shard ${{ matrix.shard }}" in command
    # Run real pytest discovery in a new subdirectory. Every group should have at least one file.
    folder = tmp_path / "new"
    folder.mkdir()
    files = [f"test_example_{i}.py" for i in range(16)]
    for name in files:
        (folder / name).write_text("def test_example(): pass\n")

    found = []
    for group in groups:
        output = subprocess.check_output(
            [
                sys.executable,
                "-m",
                "pytest",
                "-q",
                "--collect-only",
                "-p",
                "scripts.ci.shard",
                "--ci-shard",
                str(group),
                "--rootdir",
                str(tmp_path),
                str(folder),
            ],
            cwd=WORKFLOWS.parents[1],
            text=True,
        )
        found.extend(Path(line.split("::")[0]).name for line in output.splitlines() if "::test_example" in line)
    assert sorted(found) == sorted(files)


def test_migrations_099_to_106_are_applied_again_as_the_application_role() -> None:
    # db_roles.sql names tables of 099, 100 and 101, and verify reads the turn-log columns of 106, so they go in as
    # the superuser before the roles exist (102 to 106 ride along: the migrator applies every version up to the cap);
    # the job undoes them all as the administrator and lets the application role apply them, as a deployment does.
    text = (WORKFLOWS / "ci.yml").read_text()
    assert "run: python scripts/ci/apply_migrations.py --max-version 106\n" in _step(
        "Apply the migrations up to 106 (as the superuser, with the application's migrator)"
    )
    roles = text.index("- name: Create the database roles and check them\n")
    undo = text.index("- name: Undo migrations 099 to 106 so the application role applies them\n")
    later = text.index("- name: Apply every later migration as the application role\n")
    assert roles < undo < later
    step = _step("Undo migrations 099 to 106 so the application role applies them")
    assert "psql -U nous_admin -d nous -X -v ON_ERROR_STOP=1" in step, step
    assert "DROP TABLE nous_system.memory_write_health_daily" in step, step
    assert "DELETE FROM nous_system.schema_migrations WHERE version = '099'" in step, step
    # every table 100 creates, so nous_app applies all of it again (CREATE TABLE IF NOT EXISTS skips a leftover)
    assert "DROP TABLE nous_system.tool_call_log" in step, step
    assert "DROP TABLE nous_system.agent_turn_log" in step, step
    assert "DELETE FROM nous_system.schema_migrations WHERE version = '100'" in step, step
    # every table 101 creates, the attempts first: they reference the calls
    attempts = step.index("DROP TABLE nous_system.model_call_attempt")
    assert attempts < step.index("DROP TABLE nous_system.model_call_log"), step
    assert "DELETE FROM nous_system.schema_migrations WHERE version = '101'" in step, step
    # 102 to 104: the text refs before the blocks they reference (foreign key), then the notes; 104 adds a column
    # to tool_call_log, which the drop of 100 above already removed
    refs = step.index("DROP TABLE nous_system.model_call_block_ref")
    # the refs also reference model_call_log (ON DELETE CASCADE foreign key): they go before the calls and the attempts
    assert refs < step.index("DROP TABLE nous_system.model_call_log"), step
    assert refs < attempts, step
    assert refs < step.index("DROP TABLE nous_system.model_text_block"), step
    assert "DROP TABLE nous_system.tool_note" in step, step
    # 105 updates a row of nous_system.frames (guarded, so applying it again changes nothing); 106 adds columns to
    # agent_turn_log, which the drop of 100 above removed: without its record deleted they would never come back
    redo = "DELETE FROM nous_system.schema_migrations WHERE version IN ('102', '103', '104', '105', '106')"
    assert redo in step, step


def test_the_android_release_stops_when_the_apk_holds_something_private(tmp_path: Path) -> None:
    # The step runs only after a merge to main, so a pattern that stopped working would go unnoticed.
    text = (WORKFLOWS / "android.yml").read_text(encoding="utf-8")
    script = textwrap.dedent(text.split("        shell: python\n        run: |\n", 1)[1].split("\n      - ", 1)[0])
    apk = tmp_path / "nous-companion.apk"

    def search(data: bytes, name: str = "classes.dex") -> subprocess.CompletedProcess[str]:
        with zipfile.ZipFile(apk, "w") as archive:
            archive.writestr(name, data)
        return run()

    def run() -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, "-"], input=script, cwd=tmp_path, capture_output=True, text=True)

    private = {
        "a Google API key": "AIza" + "x" * 35,
        "a Firebase app id": "1:123456789012:android:0a1b2c3d",
        "a private IP address": "10.1.2.3",
        "a Tailscale address": "100.64.1.2",
        "a ts.net host name": "box.example.ts.net",
        "a home folder": "/home/somebody/app",
        "a private key": "BEGIN " + "PRIVATE KEY",
    }
    planted = "\n".join(private.values())
    # 8-bit as in code, 16-bit as in Android's XML, at an even and at an odd place
    for data in (planted.encode(), planted.encode("utf-16-le"), b"x" + planted.encode("utf-16-le")):
        result = search(data)
        assert result.returncode == 1, result.stderr
        assert result.stderr.strip() == "The APK contains " + ", ".join(sorted(private))  # and no value

    harmless = search(b"10.0.2.2 .ts.net 172.32.0.1 100.128.0.1 BEGIN TRANSACTION")
    assert harmless.returncode == 0, harmless.stderr
    assert search(b"x.ts.net", name="assets/PublicSuffixDatabase.list").returncode == 0
    apk.write_bytes(b"not an archive")
    assert run().returncode != 0
