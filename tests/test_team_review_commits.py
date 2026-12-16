"""The commits a team's candidate names (review option 3): the harness checks them in the goal's box before the first
role starts and freezes what git printed, which the reviewer reads and cites; a role runs no command. A box that cannot
check them holds the review."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from f099_support import env_factory, runner_env  # noqa: F401
from goals_support import reset_goal_report_channel  # noqa: F401
from sqlalchemy import select, update
from test_goal_teams_assign import assign, tools, world
from test_team_review_ready import SUMMARY, finish_runs, out_file, passed, stale
from test_team_review_runs import SKILL_TEXT, TEXT, answer, cycle_now, ready, reviews, step, turns

from nous import team_task
from nous.api import box_tools
from nous.box import protocol
from nous.box.client import BoxRefused
from nous.goals import review_flow, review_runs
from nous.goals.team_work import register_goal_file_tool
from nous.heart.schemas import ProcedureInput
from nous.storage.models import Goal, GoalReviewItem, TeamTask

BASE, HEAD = "a" * 40, "b" * 40
COMMITS = [{"repo": "me/site", "base": BASE, "head": HEAD}]
NAME = "COMMITS/1-me-site.txt"
MISSING = (
    f"Commit {HEAD}: MISSING. The code host has no such commit: it was not pushed (push the work branch, not a merge,"
    " then call ready_for_review again) or the SHA is wrong."
)


async def collect(w) -> str | None:
    return await review_runs.collect(w.db, w.env.settings, w.env.heart, w.store, w.goal.id)


async def with_commits(runner_env, tmp_path, monkeypatch, check, *, only_commits=False):  # noqa: F811
    """The prices.csv candidate of ``ready`` with one commit range of the goal's repository, ``check`` as the box
    (``only_commits``: the commits and no file)."""
    w = await world(runner_env, tmp_path)
    w.env.settings._worker_models = ("claude-sonnet-5-5", "claude-opus-5-5", "claude-background")
    await w.env.heart.store_procedure(
        ProcedureInput(name=review_runs.SKILL, description=SKILL_TEXT, core_patterns=["Cite"], tags=["skill"])
    )
    async with w.db.session() as s:
        await s.execute(update(Goal).where(Goal.id == w.goal.id).values(sandbox_repositories=["me/site"]))
        await s.commit()
    monkeypatch.setattr(team_task, "_commit_evidence", check)
    said, error = await assign(w)
    assert not error, said
    w.rel = out_file(w, 1, "prices.csv", TEXT)
    await finish_runs(w)
    w.outputs = [] if only_commits else [w.rel]
    w.said, error = await tools(w).ready_for_review(summary=SUMMARY, outputs=w.outputs, commits=COMMITS)
    assert not error, w.said
    return w


async def test_the_reviewer_waits_for_the_check_then_reads_and_cites_a_missing_commit(
    runner_env, tmp_path, monkeypatch  # noqa: F811
):
    asked = []

    async def check(goal, commits):
        asked.append((goal.id, list(commits)))
        return [f"The harness checked me/site.\nCommit {BASE}: found on the code host.\n{MISSING}\n"]

    w = await with_commits(runner_env, tmp_path, monkeypatch, check)
    assert await turns(w) == []  # no role before the check
    assert await step(w) is None and not asked  # advance never calls the box
    assert await collect(w) == "checked the commits" and asked == [(w.goal.id, COMMITS)]
    assert await collect(w) is None  # once
    row = (await reviews(w))[-1]
    async with w.db.session() as s:
        [item] = (
            await s.scalars(
                select(GoalReviewItem).where(GoalReviewItem.review_id == row.id, GoalReviewItem.role == "source")
            )
        ).all()
    assert item.name == NAME and item.original_path is None
    assert item.snapshot_path.startswith(f"{review_flow.REVIEWS_DIR}/{w.goal.id}/{row.id}/commits-")
    assert await step(w) == "started the reviewer, exchange 1"  # not stale: the check is not a named output
    [r1] = await turns(w)
    registered = {}

    class Dispatcher:
        def register(self, name, fn, schema):
            registered[name] = fn

    register_goal_file_tool(Dispatcher(), w.env.settings, w.db)
    async with w.db.session() as s:
        task = await s.get(TeamTask, r1.task_id)
    stamp = team_task.TeamTask(task.id, task.root_id, task.n, task.token_cap)
    got = (await registered["read_goal_file"](path=NAME, _task=stamp, _review=True))["content"][0]["text"]
    assert "3| " + MISSING in got
    cite = {"file": NAME, "line": 3, "quote": MISSING}
    finding = {"id": "F1", "severity": "P1", "claim": "the head commit was never pushed", **cite}
    assert await answer(w, {"verdict": "findings", "findings": [finding]}) == "started the critic, exchange 1"


async def test_a_box_that_cannot_check_the_commits_holds_the_review(runner_env, tmp_path, monkeypatch):  # noqa: F811
    async def check(goal, commits):
        raise team_task.EvidenceUnavailable("the sandbox was not reached")

    w = await with_commits(runner_env, tmp_path, monkeypatch, check)
    assert await collect(w) == "held: reviewer_unavailable"
    cycle = await cycle_now(w)
    assert (cycle.state, cycle.hold_reason) == ("held", "reviewer_unavailable")
    assert "not reached" in (await reviews(w))[-1].verdict["why"]


async def test_no_sandbox_holds_and_a_busy_box_waits_for_the_next_tick(runner_env, tmp_path, monkeypatch):  # noqa: F811
    async def busy(goal, commits):
        raise BoxRefused("busy")

    w = await with_commits(runner_env, tmp_path, monkeypatch, busy)
    with pytest.raises(BoxRefused):
        await collect(w)
    assert (await cycle_now(w)).state != "held"
    monkeypatch.setattr(team_task, "_commit_evidence", None)
    assert await collect(w) == "held: reviewer_unavailable"
    assert "no sandbox" in (await reviews(w))[-1].verdict["why"]


async def test_a_candidate_without_commits_never_asks_the_box(runner_env, tmp_path, monkeypatch):  # noqa: F811
    async def check(goal, commits):
        raise AssertionError("asked")

    monkeypatch.setattr(team_task, "_commit_evidence", check)
    w = await ready(runner_env, tmp_path)
    assert await collect(w) is None
    assert [t.state for t in await turns(w)] == ["running"]


def test_only_a_repository_name_and_full_shas_go_into_the_command():
    for repo, base, head in [("me/site; rm -rf /", BASE, HEAD), ("me/site", "main", HEAD), ("me/site", BASE, "B" * 40)]:
        with pytest.raises(ValueError):
            box_tools.evidence_command(repo, base, head)


def test_the_text_marks_what_the_box_left_out():
    out = protocol.Stream("first part", "last part", 5000)
    result = protocol.RunResult(0, None, out, protocol.Stream("", "", 0))
    text = box_tools.evidence_text(COMMITS[0], result)
    assert "first part\n[TRUNCATED: 5000 bytes" in text and text.endswith("last part")


BASH = os.environ.get("NOUS_TEST_BASH") or shutil.which("bash")  # on Windows, Git's bash: the PATH's is WSL's


@pytest.mark.skipif(
    BASH is None or shutil.which("git") is None or (sys.platform == "win32" and "NOUS_TEST_BASH" not in os.environ),
    reason="needs a POSIX bash and git, as the box has",
)
def test_the_check_says_found_missing_and_truncated_and_fails_for_no_repository(tmp_path, monkeypatch):
    src = tmp_path / "src"

    def git(*args: str) -> str:
        done = subprocess.run(["git", "-C", str(src), *args], check=True, capture_output=True, text=True)
        return done.stdout.strip()

    src.mkdir()
    git("init", "-q")
    (src / "f.txt").write_text("a\n", newline="\n")
    git("add", "f.txt")
    git("-c", "user.email=a@b", "-c", "user.name=A", "commit", "-qm", "one")
    base = git("rev-parse", "HEAD")
    (src / "f.txt").write_text("a\n" + "b" * 400 + "\n", newline="\n")
    git("-c", "user.email=a@b", "-c", "user.name=A", "commit", "-qam", "two")
    head = git("rev-parse", "HEAD")
    git("config", "uploadpack.allowFilter", "true")
    git("config", "uploadpack.allowAnySHA1InWant", "true")
    url = src.as_uri()

    def run(head_sha: str, where: str = url) -> subprocess.CompletedProcess:
        command = box_tools.evidence_command("me/site", base, head_sha, url=where)
        return subprocess.run([BASH, "-c", command], capture_output=True, text=True, cwd=tmp_path)

    monkeypatch.setattr(box_tools, "EVIDENCE_CAP", 400)
    found = run(head)
    assert found.returncode == 0, found.stderr
    assert f"Commit {head}: found" in found.stdout and "+" + "b" * 50 in found.stdout
    assert "[TRUNCATED: the first 300 of" in found.stdout  # the diff, cut at its share of the cap
    missing = run("f" * 40)
    assert missing.returncode == 0 and f"Commit {'f' * 40}: MISSING" in missing.stdout and "$ git" not in missing.stdout
    assert run(head, (tmp_path / "nothing").as_uri()).returncode == box_tools.NO_REPOSITORY


async def found(goal, commits):
    return [f"The harness checked me/site.\nCommit {BASE}: found on the code host.\n"]


async def evidence_copy(w) -> Path:
    row = (await reviews(w))[-1]
    async with w.db.session() as s:
        item = await s.scalar(
            select(GoalReviewItem).where(GoalReviewItem.review_id == row.id, GoalReviewItem.role == "source")
        )
    return Path(w.env.settings.workspace_dir, *item.snapshot_path.split("/"))


def harm(copy: Path, how: str) -> None:
    if how == "change":
        copy.write_bytes(b"Commit: found, and nothing else.\n")
    else:
        copy.unlink()


@pytest.mark.parametrize(("how", "only_commits"), [("change", False), ("remove", False), ("change", True)])
async def test_damaged_evidence_makes_the_review_stale_never_held(
    runner_env, tmp_path, monkeypatch, how, only_commits  # noqa: F811
):
    w = await with_commits(runner_env, tmp_path, monkeypatch, found, only_commits=only_commits)
    assert await collect(w) == "checked the commits"
    harm(await evidence_copy(w), how)
    said = await step(w)
    assert said.startswith("stale: ") and "1-me-site.txt" in said, said
    assert (await reviews(w))[-1].state == "stale" and (await cycle_now(w)).state == "open"


@pytest.mark.parametrize(("how", "only_commits"), [("change", False), ("remove", True), ("change", True)])
async def test_damaged_evidence_voids_a_pass(runner_env, tmp_path, monkeypatch, how, only_commits):  # noqa: F811
    w = await with_commits(runner_env, tmp_path, monkeypatch, found, only_commits=only_commits)
    assert await collect(w) == "checked the commits"
    assert await step(w) == "started the reviewer, exchange 1"
    await passed(w)
    harm(await evidence_copy(w), how)
    first = (await reviews(w))[-1]
    assert await stale(w, first) is not None
    deliver = {"on": tools(w, arrival_n=2), "member": "Uploader", "title": "Upload it", "purpose": "delivery"}
    said, error = await assign(w, **deliver)
    assert error and "the work that passed its review changed" in said, said
    said, error = await tools(w, arrival_n=3).ready_for_review(summary=SUMMARY, outputs=w.outputs, commits=COMMITS)
    assert not error and "Candidate 2 is frozen" in said, said
