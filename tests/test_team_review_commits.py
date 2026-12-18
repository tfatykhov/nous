"""The commits a team's candidate names (review option 3): the harness checks them in the goal's box before the first
role starts and freezes what git printed, which the reviewer reads and cites; a role runs no command. What the check
found of each SHA is kept apart from that text: a commit it did not find is a finding no reviewer or critic can drop. A
box that cannot check them holds the review."""

from __future__ import annotations

import asyncio
import functools
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from f099_support import env_factory, runner_env  # noqa: F401
from goals_support import reset_goal_report_channel  # noqa: F401
from sqlalchemy import func, select, text, update
from team_support import team_session
from test_goal_teams_assign import assign, tools, world
from test_team_review_ready import SUMMARY, finish_runs, out_file, passed, stale
from test_team_review_runs import BUG, SKILL_TEXT, TEXT, answer, cycle_now, goal_now, ready, reviews, step, turns

from nous import team_task
from nous.api import box_tools
from nous.box import protocol
from nous.brain import continuation, intentions
from nous.config import Settings
from nous.goals import review_flow, review_runs
from nous.goals.team_tools import TeamTools
from nous.goals.team_work import register_goal_file_tool
from nous.heart.schemas import ProcedureInput
from nous.storage.models import (
    Goal,
    GoalJournal,
    GoalReview,
    GoalReviewCycle,
    GoalReviewItem,
    GoalSession,
    Intention,
    ResultInbox,
    Subtask,
    TeamTask,
)

BASE, HEAD = "a" * 40, "b" * 40
COMMITS = [{"repo": "me/site", "base": BASE, "head": HEAD}]
NAME = "COMMITS/1-me-site.txt"
MISSING = f"Commit {HEAD}: {box_tools.FOUND_WORDS['missing']}"


def result(out: str, exit: int | None = 0, dropped: int = 0, tail: str = "") -> protocol.RunResult:
    return protocol.RunResult(exit, None, protocol.Stream(out, tail, dropped), protocol.Stream("", "", 0))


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


async def test_a_missing_commit_is_a_finding_an_approving_reviewer_and_critic_cannot_pass(
    runner_env,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    asked = []

    async def check(goal, commits):
        asked.append((goal.id, list(commits)))
        text = f"The harness checked me/site.\nCommit {BASE}: found on the code host.\n{MISSING}\n"
        return [team_task.CommitCheck(text, {BASE: "found", HEAD: "missing"})]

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
    assert item.producer == {"commits": {BASE: "found", HEAD: "missing"}, "cut": 0}  # apart from git's text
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
    assert await answer(w, {"verdict": "approve"}) == "started the critic, exchange 1"
    assert await answer(w, {"verdicts": [{"id": "approval", "verdict": "AGREE"}]}) == "findings"
    row = (await reviews(w))[-1]
    [upheld] = row.verdict["upheld"]
    assert (upheld["id"], upheld["file"], upheld["line"], upheld["quote"]) == ("H1", NAME, 3, MISSING)
    assert row.state == "findings" and HEAD in upheld["claim"]
    [woke] = await lead_results(w, row)  # the lead can fix and resubmit in one turn: the quote and the ranges
    assert 'Quote: "Commit ' in woke.body and f'{box_tools.FOUND_WORDS["missing"]}"' in woke.body  # SHA masked there
    said = woke.body.split("\nThe commits of this review: ", 1)[1].split("\n", 1)[0]
    assert json.loads(said) == COMMITS  # whole SHAs, never masked
    assert woke.body.endswith("Call ready_for_review again with the same ranges, each head the fixed head.")


async def test_a_missing_commit_at_the_run_cap_is_findings_never_unresolved(runner_env, tmp_path, monkeypatch):  # noqa: F811
    async def check(goal, commits):
        return [team_task.CommitCheck(f"Commit {BASE}: found.\n{MISSING}\n", {BASE: "found", HEAD: "missing"})]

    w = await with_commits(runner_env, tmp_path, monkeypatch, check)
    assert await collect(w) == "checked the commits"
    assert await step(w) == "started the reviewer, exchange 1"
    finding = {"id": "F1", "severity": "P1", "claim": "the teapot price is wrong", **{**BUG, "file": w.rel}}
    keep = [{"id": "F1", "action": "maintain", "why": "it is wrong", "cite": {**BUG, "file": w.rel}}]
    doubt = {"verdicts": [{"id": "F1", "verdict": "DISAGREE_CONCERN", "why": "I am not sure"}]}
    assert await answer(w, {"verdict": "findings", "findings": [finding]}) == "started the critic, exchange 1"
    assert await answer(w, doubt) == "started the reviewer, exchange 2"
    assert await answer(w, {"verdict": "findings", "responses": keep}) == "started the critic, exchange 2"
    assert await answer(w, doubt) == "started the reviewer, exchange 3"
    assert await answer(w, None) == "started the reviewer, exchange 3"  # the retry: the sixth role run
    assert await answer(w, {"verdict": "findings", "responses": keep}) == "findings"  # the cap, H1 still upheld
    assert len(await turns(w)) == 6 and (await reviews(w))[-1].state == "findings"
    assert (await cycle_now(w)).hold_reason != "unresolved"


async def test_a_found_commit_needs_no_finding(runner_env, tmp_path, monkeypatch):  # noqa: F811
    async def check(goal, commits):
        text = f"The harness checked me/site.\nCommit {BASE}: found.\nCommit {HEAD}: found.\n"
        return [team_task.CommitCheck(text, {BASE: "found", HEAD: "found"})]

    w = await with_commits(runner_env, tmp_path, monkeypatch, check)
    assert await collect(w) == "checked the commits"
    assert await step(w) == "started the reviewer, exchange 1"
    assert await answer(w, {"verdict": "approve"}) == "started the critic, exchange 1"
    assert await answer(w, {"verdicts": [{"id": "approval", "verdict": "AGREE"}]}) == "pass"


async def test_a_check_whose_finds_were_not_kept_holds_never_passes(runner_env, tmp_path, monkeypatch):  # noqa: F811
    async def check(goal, commits):
        return [team_task.CommitCheck(f"Commit {BASE}: found.\nCommit {HEAD}: found.\n", {BASE: "found"})]

    w = await with_commits(runner_env, tmp_path, monkeypatch, check)
    assert await collect(w) == "checked the commits"
    assert await step(w) == "held: reviewer_unavailable"  # the head's result is not kept: never judged without it
    assert "was not kept" in (await reviews(w))[-1].verdict["why"]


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
        raise team_task.EvidenceBusy()

    w = await with_commits(runner_env, tmp_path, monkeypatch, busy)
    with pytest.raises(team_task.EvidenceBusy):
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


def test_a_head_the_base_is_no_ancestor_of_and_an_empty_range_are_the_harnesss_findings():
    row = SimpleNamespace(request={"commits": COMMITS})
    line = f"Commit {HEAD}: {box_tools.FOUND_WORDS['unrelated']}"
    frozen = {NAME: ["The harness checked me/site.", f"Commit {BASE}: found.", line]}
    [finding] = review_runs.harness_findings(row, {NAME: {BASE: "found", HEAD: "unrelated"}}, frozen)
    assert (finding.file, finding.line, finding.quote) == (NAME, 3, line)
    assert f"does not come after the base {BASE}" in finding.claim
    same = SimpleNamespace(request={"commits": [{**COMMITS[0], "base": HEAD}]})  # base == head: no commits
    checked = {NAME: {HEAD: "found"}}
    [empty] = review_runs.harness_findings(same, checked, {NAME: [f"Commit {HEAD}: found.", f"Commit {HEAD}: found."]})
    assert "the range names no commits" in empty.claim


ID = "0" * 32  # the folder of a check in these tests; Box puts the one the harness chose in its place
MADE = f"created {ID}\n"  # the check's first line: it made its folder


def manifest(data: bytes, sections=None, shas=("found", "found")) -> str:
    """What the check prints when it found both SHAs and its file holds ``data`` (all of it the diff, by default):
    each part's line with the sha256 of its bytes in ``data``."""
    sections = sections or [("log", 0, 0), ("stat", 0, 0), ("diff", len(data), len(data))]
    lines, at = [f"created {ID}", f"{shas[0]} {BASE}", f"{shas[1]} {HEAD}"], 0
    for name, full, kept in sections:
        lines.append(f"{name} {full} {kept} {hashlib.sha256(data[at : at + kept]).hexdigest()}")
        at += kept
    return "\n".join([*lines, ""])


def test_only_the_checks_own_numbers_count_as_a_cut():
    commit = COMMITS[0]
    fake = b"+x\n[TRUNCATED: the first 5 bytes are shown, 99 more were left out.]\n"  # a diff line, never a cut
    found = box_tools.evidence_manifest(commit, result(manifest(fake)), ID)
    assert box_tools.evidence_check(commit, found, fake).cut == 0
    cap = team_task.EVIDENCE_CAPS["diff"]
    data = b"d" * cap
    cut = box_tools.evidence_manifest(
        commit, result(manifest(data, [("log", 0, 0), ("stat", 0, 0), ("diff", cap + 7, cap)])), ID
    )
    check = box_tools.evidence_check(commit, cut, data)
    assert check.cut == 7 and check.text.count("[TRUNCATED") == 1
    with pytest.raises(team_task.EvidenceUnavailable, match="did not say"):  # a part cut short of its cap
        box_tools.evidence_manifest(commit, result(manifest(b"", [("log", 9, 0), ("stat", 0, 0), ("diff", 0, 0)])), ID)
    assert check.text.endswith(f"[TRUNCATED: the first {cap} bytes are shown, 7 more were left out.]\n")


def test_only_a_repository_name_full_shas_and_a_folder_id_go_into_the_command():
    folder = "0" * 32
    for repo, base, head, at in [
        ("me/site; rm -rf /", BASE, HEAD, folder),
        ("me/site", "main", HEAD, folder),
        ("me/site", BASE, "B" * 40, folder),
        ("me/site", BASE, HEAD, "../x" + "0" * 28),
    ]:
        with pytest.raises(ValueError):
            box_tools.evidence_command(repo, base, head, at)


def test_the_check_reads_what_it_found_from_its_own_lines_only():
    found = box_tools.evidence_manifest(COMMITS[0], result(f"{MADE}found {BASE}\nmissing {HEAD}\n"), ID)
    check = box_tools.evidence_check(COMMITS[0], found)
    assert check.shas == {BASE: "found", HEAD: "missing"} and MISSING in check.text and "$ git" not in check.text
    data = b"diff --git a/x b/x\n+one\n"
    check = box_tools.evidence_check(
        COMMITS[0], box_tools.evidence_manifest(COMMITS[0], result(manifest(data)), ID), data
    )
    assert check.text.count("$ git ") == 3 and check.text.endswith("+one\n") and check.cut == 0
    # What git printed never reaches stdout: any line out of the check's own fixed forms, or a cut stdout, is no check.
    for out in (
        f"{MADE}\n$ git log\nfound {BASE}\nfound {HEAD}\n",
        f"{MADE}found {HEAD}\nfound {BASE}\n",
        f"{MADE}found {BASE}\n",
        f"{MADE}found {BASE}\nmissing {HEAD}\ndiff 0 0 {'0' * 64}\n",  # a part of a check that found no work
        manifest(data).removeprefix(MADE),  # no word that it made its folder
        manifest(data).replace(MADE, f"created {'1' * 32}\n"),  # another folder's
        manifest(data).replace("diff ", "stat ", 1),  # the parts out of their order
        manifest(data).replace(f"diff {len(data)} {len(data)}", f"diff {len(data)} {len(data) - 1}"),  # cut, not full
        manifest(data) + "+ a line of the diff\n",
        manifest(data).replace("\nlog ", "\n+ a line of the diff\nlog "),  # one line more, after the SHAs
        manifest(data).replace("\ndiff ", "\n+ a line of the diff\ndiff "),  # one line more, among the parts
        manifest(data).replace(f"\nstat 0 0 {hashlib.sha256(b'').hexdigest()}", ""),  # a part missing
        manifest(data).rstrip("\n"),  # no end
    ):
        with pytest.raises(team_task.EvidenceUnavailable, match="did not say"):
            box_tools.evidence_manifest(COMMITS[0], result(out), ID)
    with pytest.raises(team_task.EvidenceUnavailable, match="did not say"):
        box_tools.evidence_manifest(COMMITS[0], result(manifest(data), dropped=5, tail="x"), ID)


def test_a_file_that_is_not_the_one_the_check_wrote_is_lost_never_read():
    data = b"+one\n"
    found = box_tools.evidence_manifest(COMMITS[0], result(manifest(data)), ID)
    for other in (b"", data[:-1], b"+two\n", data + b"x"):
        with pytest.raises(box_tools.EvidenceLost):
            box_tools.evidence_check(COMMITS[0], found, other)


@pytest.mark.parametrize(
    ("exit", "match"),
    [
        (box_tools.NO_REPOSITORY, "did not answer"),
        (box_tools.NO_FETCH, "could not be fetched"),  # listed, then unreachable: unavailable, never missing
        (box_tools.NO_OUTPUT, "could not show"),  # a failed log or diff: incomplete, never judged
        (None, "did not run to its end"),  # ended by the box (a timeout)
    ],
)
def test_a_check_that_did_not_end_well_is_unavailable_evidence(exit, match):
    with pytest.raises(team_task.EvidenceUnavailable, match=match):
        box_tools.evidence_manifest(COMMITS[0], result(f"{MADE}found {BASE}\nfound {HEAD}\n", exit), ID)


BASH = os.environ.get("NOUS_TEST_BASH") or shutil.which("bash")  # on Windows, Git's bash: the PATH's is WSL's


NEEDS_BASH = pytest.mark.skipif(
    BASH is None or shutil.which("git") is None or (sys.platform == "win32" and "NOUS_TEST_BASH" not in os.environ),
    reason="needs a POSIX bash and git, as the box has",
)
GOAL = SimpleNamespace(id=uuid.uuid4(), short_id=1, sandbox=True, team=True, state="active", mix_private_web=False)


class Box:
    """The goal's box for the check: ``out`` and ``keeps`` answer its calls in order (an exception is raised), or
    with ``folder`` the commands run in Git's bash there and a keep reads the file. ``calls``: what was asked."""

    def __init__(self, folder: Path | None = None, out=(), keeps=(), env=None, keep_wait=0.0):
        self.folder, self.out, self.keeps, self.calls = folder, list(out), list(keeps), []
        self.env, self.keep_wait = env, keep_wait

    async def held(self, name, goal_id):
        return self

    async def run(self, command, *, task, timeout, cwd="."):
        assert task == box_tools.EVIDENCE_TASK and cwd == "." and 1 <= timeout <= box_tools.EVIDENCE_SECONDS
        removal = command.startswith("drop() {")
        if not removal:
            await asyncio.sleep(getattr(self, "run_wait", 0.0))
        self.calls.append(("rm", command) if removal else ("check", command))
        if self.folder is not None:
            done = subprocess.run([BASH, "-c", command], capture_output=True, text=True, cwd=self.folder, env=self.env)
            return result(done.stdout.replace("\r\n", "\n"), done.returncode)
        if removal:
            return result("")
        got = self.out.pop(0)  # its "created" line names the folder the harness chose
        made = f"created {re.search(r'/[.]nous-evidence-([0-9a-f]{32})', command)[1]}\n"
        return replace(got, out=replace(got.out, head=got.out.head.replace(MADE, made)))

    async def keep(self, path, *, task, sink=None):
        self.calls.append(("keep", path))
        await asyncio.sleep(self.keep_wait)
        if self.folder is not None:
            return (self.folder / path).read_bytes()
        got = self.keeps.pop(0)
        if isinstance(got, Exception):
            raise got
        return got


async def checked_by(box: Box, commits=COMMITS, wait: float = 0.0) -> list[team_task.CommitCheck]:
    tools = box_tools.BoxTools(None, SimpleNamespace(box_mode="on"), box)
    box.run_wait = wait
    return await tools.commit_evidence(GOAL, commits)


def folders(box: Box) -> list[str]:
    """The folder of each try of the check, from its command."""
    return [re.search(r'/\.nous-evidence-([0-9a-f]{32})"', c)[1] for kind, c in box.calls if kind == "check"]


async def test_a_lost_or_changed_file_is_checked_again_from_the_start_then_unavailable():
    data = b"+" + b"x" * 150_000 + b"\n"
    lost = box_tools.BoxLost("IncompleteReadError")
    box = Box(out=[result(manifest(data))] * 2, keeps=[lost, data])
    [check] = await checked_by(box)
    assert check.text.endswith(data.decode()) and check.cut == 0
    first, second = folders(box)
    assert first != second  # a new folder each try
    kinds = [kind for kind, _ in box.calls]
    assert kinds == ["check", "keep", "rm", "check", "keep", "rm"]  # each try's folder removed, lost or not
    assert [c for kind, c in box.calls if kind == "rm"] == [
        box_tools.drop_command(first),
        box_tools.drop_command(second),
    ]
    for wrong in ([data[:-1], data[:-1]], [b"+" + b"y" * 150_000 + b"\n", box_tools.BoxRefused("no_file")]):
        box = Box(out=[result(manifest(data))] * 2, keeps=wrong)
        with pytest.raises(team_task.EvidenceUnavailable, match="did not arrive whole"):
            await checked_by(box)
        assert [kind for kind, _ in box.calls] == ["check", "keep", "rm", "check", "keep", "rm"]


async def test_a_check_that_fails_or_finds_no_work_keeps_nothing_and_still_removes_its_folder():
    box = Box(out=[result(f"{MADE}found {BASE}\nmissing {HEAD}\n")])
    [check] = await checked_by(box)
    assert check.shas[HEAD] == "missing" and [kind for kind, _ in box.calls] == ["check", "rm"]
    box = Box(out=[result(MADE, box_tools.NO_FETCH)])
    with pytest.raises(team_task.EvidenceUnavailable, match="could not be fetched"):
        await checked_by(box)
    assert [kind for kind, _ in box.calls] == ["check", "rm"]
    box = Box(out=[result(manifest(b"+x\n"))], keeps=[box_tools.BoxRefused("busy")])
    with pytest.raises(team_task.EvidenceBusy):
        await checked_by(box)
    assert [kind for kind, _ in box.calls] == ["check", "keep", "rm"]


async def test_the_checks_of_all_ranges_share_one_time_bound_that_covers_the_whole_check(monkeypatch):
    monkeypatch.setattr(box_tools, "EVIDENCE_TOTAL_SECONDS", 3)
    box = Box(out=[result(f"{MADE}found {BASE}\nmissing {HEAD}\n")] * 3)
    began = time.monotonic()
    with pytest.raises(team_task.EvidenceUnavailable, match="more than 3 s"):
        await checked_by(box, [COMMITS[0]] * 3, wait=1.2)  # the box answers each check after 1.2 s
    assert time.monotonic() - began < 4
    # The second check's removal and the third check found no time left: a later check's sweep removes the folder.
    assert [kind for kind, _ in box.calls] == ["check", "rm", "check"]
    # A keep that never ends is ended by the same bound.
    box = Box(out=[result(manifest(b"+x\n"))], keep_wait=30)
    began = time.monotonic()
    with pytest.raises(team_task.EvidenceUnavailable, match="more than 3 s"):
        await checked_by(box)
    assert time.monotonic() - began < 4 and [kind for kind, _ in box.calls] == ["check", "keep"]


async def test_a_diff_over_100_kb_is_frozen_whole_and_the_brief_says_how_many_reads_take_it(
    runner_env,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    diff = "".join(f"+line {n}: {'x' * 60}\n" for n in range(2500)).encode()  # about 175 KB
    box = Box(out=[result(manifest(diff))], keeps=[diff])

    async def check(goal, commits):
        return await checked_by(box, commits)

    w = await with_commits(runner_env, tmp_path, monkeypatch, check)
    assert await collect(w) == "checked the commits"
    lines = (await evidence_copy(w)).read_text(encoding="utf-8").splitlines()
    assert len(diff) > 100_000 and lines[-2500:] == diff.decode().splitlines()  # all of it, nothing cut
    assert await step(w) == "started the reviewer, exchange 1"
    [r1] = await turns(w)
    async with w.db.session() as s:
        task = await s.get(TeamTask, r1.task_id)
    pages = review_runs.pages(lines)
    assert pages > 5 and f"- {NAME}\n  ({len(lines):,} lines, {pages} pages of read_goal_file)" in task.brief
    registered = {}

    class Dispatcher:
        def register(self, name, fn, schema):
            registered[name] = fn

    register_goal_file_tool(Dispatcher(), w.env.settings, w.db)
    stamp = team_task.TeamTask(task.id, task.root_id, task.n, task.token_cap)
    read, after, calls = {}, "0", 0
    while after is not None:
        got = (await registered["read_goal_file"](path=NAME, after=after, _task=stamp, _review=True))["content"][0]
        calls += 1
        for m in re.finditer(rf"^{re.escape(team_task.LINE_PREFIX)}\s*(\d+)\| (.*)$", got["text"], re.M):
            read[int(m[1])] = m[2]
        more = re.search(r'with after "([\d:]+)"', got["text"])
        after = more[1] if more else None
    assert calls == pages and [read[n] for n in range(1, len(lines) + 1)] == lines


async def test_a_cut_check_tells_the_roles_how_much_the_check_keeps(runner_env, tmp_path, monkeypatch):  # noqa: F811
    async def check(goal, commits):
        text = f"The harness checked me/site.\nCommit {BASE}: found on the code host.\nCommit {HEAD}: found.\n"
        return [team_task.CommitCheck(text, {BASE: "found", HEAD: "found"}, 5)]

    w = await with_commits(runner_env, tmp_path, monkeypatch, check)
    assert await collect(w) == "checked the commits"
    assert await step(w) == "started the reviewer, exchange 1"
    [r1] = await turns(w)
    async with w.db.session() as s:
        brief = (await s.get(TeamTask, r1.task_id)).brief
    assert f"Note: the check in {NAME} was cut: 5 bytes" in brief
    assert "it keeps at most 1,000,000 bytes of the diff and 100,000 each of the log and the stat" in brief


async def test_a_file_that_never_arrives_whole_holds_the_review_and_keeps_nothing(runner_env, tmp_path, monkeypatch):  # noqa: F811
    diff = b"+one\n" * 30_000
    box = Box(out=[result(manifest(diff))] * 2, keeps=[diff[:-1], box_tools.BoxLost("IncompleteReadError")])

    async def check(goal, commits):
        return await checked_by(box, commits)

    w = await with_commits(runner_env, tmp_path, monkeypatch, check)
    assert await collect(w) == "held: reviewer_unavailable"
    assert "did not arrive whole" in (await reviews(w))[-1].verdict["why"]
    assert [kind for kind, _ in box.calls] == ["check", "keep", "rm", "check", "keep", "rm"]
    row = (await reviews(w))[-1]
    async with w.db.session() as s:
        sources = (
            await s.scalars(
                select(GoalReviewItem).where(GoalReviewItem.review_id == row.id, GoalReviewItem.role == "source")
            )
        ).all()
    assert sources == []
    snapshot = Path(w.env.settings.workspace_dir, *review_flow.snapshot_dir(row.goal_id, row.id).split("/"))
    assert not list(snapshot.glob("commits-*"))  # nothing half frozen


@NEEDS_BASH
async def test_the_check_says_found_missing_unpushed_and_cut_and_fails_for_no_repository_or_no_fetch(
    tmp_path, monkeypatch
):
    src = tmp_path / "src"

    def git(*args: str, where=src) -> str:
        done = subprocess.run(["git", "-C", str(where), *args], check=True, capture_output=True, text=True)
        return done.stdout.strip()

    src.mkdir()
    git("init", "-q", "-b", "main")
    (src / "f.txt").write_text("a\n", newline="\n")
    git("add", "f.txt")
    git("-c", "user.email=a@b", "-c", "user.name=A", "commit", "-qm", "one")
    base = git("rev-parse", "HEAD")
    big = "".join(f"line {n}: {'b' * 60}\n" for n in range(2500))  # a diff of about 170 KB
    (src / "f.txt").write_text("a\n" + big, newline="\n")
    git("-c", "user.email=a@b", "-c", "user.name=A", "commit", "-qam", "two")
    head = git("rev-parse", "HEAD")
    git("branch", "nous-box/g1/work", head)
    tree = git("rev-parse", f"{head}^{{tree}}")
    orphan = git("-c", "user.email=a@b", "-c", "user.name=A", "commit-tree", tree, "-m", "no parent")
    git("branch", "nous-box/g1/other", orphan)  # pushed, but the base is not its ancestor
    git("-c", "user.email=a@b", "-c", "user.name=A", "commit", "-q", "--allow-empty", "-m", "three, on main only")
    main_only = git("rev-parse", "HEAD")
    git("config", "uploadpack.allowFilter", "true")  # what a code host allows; no fetch of any SHA by name
    url = src.as_uri()
    goal = tmp_path / "goal"  # the goal's folder, where the box runs the check
    goal.mkdir()
    monkeypatch.setattr(box_tools, "evidence_command", functools.partial(box_tools.evidence_command, url=url))

    def run(head_sha: str, where: str = url, before: str = "") -> subprocess.CompletedProcess:
        command = before + box_tools.evidence_command("me/site", base, head_sha, "0" * 32, url=where)
        return subprocess.run([BASH, "-c", command], capture_output=True, text=True, cwd=goal)

    async def checked(head_sha: str, env=None) -> team_task.CommitCheck:
        box = Box(goal, env=env)
        [check] = await checked_by(box, [{"repo": "me/site", "base": base, "head": head_sha}])
        assert [kind for kind, _ in box.calls] in (["check", "rm"], ["check", "keep", "rm"])
        [made] = folders(box)
        assert not (goal / f"{box_tools.EVIDENCE_DIR}{made}").exists()  # the folder it made is removed
        return check

    found = await checked(head)
    assert found.shas == {base: "found", head: "found"} and found.cut == 0 and "[TRUNCATED" not in found.text
    diff = git("diff", base, head) + "\n"
    assert len(diff) > 100_000 and found.text.endswith(
        "\n$ git diff --no-ext-diff --no-textconv " + f"{base} {head}\n" + diff
    )
    assert found.text.count("$ git ") == 3  # each command once
    monkeypatch.setitem(team_task.EVIDENCE_CAPS, "diff", 400)
    cut = await checked(head)
    assert cut.cut == len(diff.encode()) - 400 and cut.text.endswith(
        diff.encode()[:400].decode() + f"\n[TRUNCATED: the first 400 bytes are shown, {cut.cut} more were left out.]\n"
    )
    unpushed = await checked(main_only)
    assert unpushed.shas[main_only] == "unpushed" and "$ git" not in unpushed.text
    unrelated = await checked(orphan)
    assert unrelated.shas == {base: "found", orphan: "unrelated"} and "$ git" not in unrelated.text
    missing = await checked("f" * 40)
    assert missing.shas["f" * 40] == "missing" and "$ git" not in missing.text
    assert run(head, (tmp_path / "nothing").as_uri()).returncode == box_tools.NO_REPOSITORY
    assert list(goal.iterdir()) == []  # a check that failed removes its own folder
    # Listed, then the fetch fails (an object the code host cannot send): unavailable, not missing.
    broken = tmp_path / "broken"
    shutil.copytree(src, broken)
    tree = git("rev-parse", f"{base}^{{tree}}", where=broken)
    lost = broken / ".git" / "objects" / tree[:2] / tree[2:]
    lost.chmod(0o644)  # git makes its objects read-only
    lost.unlink()
    assert run(head, broken.as_uri()).returncode == box_tools.NO_FETCH
    git("branch", "-D", "nous-box/g1/work")  # no work branch at all: unpushed, not a failed check
    assert (await checked(head)).shas[head] == "unpushed"
    git("branch", "nous-box/g1/work", head)
    # Every stage of a part counts: a copy that took all of git's output and then failed is no whole part.
    for broken_stage in ("dd() { cat; return 1; }\n", 'wc() { command wc "$@"; return 1; }\n'):
        assert run(head, before=broken_stage).returncode == box_tools.NO_OUTPUT
        assert list(goal.iterdir()) == []  # nothing kept to fetch
    # A goal process that changes the file after the check wrote a part is found out: each part was hashed on its way
    # into the file, never read back from it.
    swap = 'tee() { command tee "$@"; s=$?; [ "$1" = -a ] && printf "+ swapped in\\n" >>"$2"; return $s; }\n'
    done = run(head, before=swap)
    assert done.returncode == 0, done.stderr
    commit = {"repo": "me/site", "base": base, "head": head}
    said = box_tools.evidence_manifest(commit, result(done.stdout.replace("\r\n", "\n")), ID)
    staged = goal / f"{box_tools.EVIDENCE_DIR}{'0' * 32}"
    assert b"+ swapped in" in (staged / "evidence").read_bytes()
    with pytest.raises(box_tools.EvidenceLost):
        box_tools.evidence_check(commit, said, (staged / "evidence").read_bytes())
    shutil.rmtree(staged)
    # The goal's own git preferences do not change the diff: its HOME and XDG config mark the file binary.
    home, xdg = goal / ".home", goal / ".xdg"
    for attributes in (home / ".config" / "git" / "attributes", xdg / "git" / "attributes"):
        attributes.parent.mkdir(parents=True)
        attributes.write_text("*.txt binary\n", newline="\n")
    env = {**os.environ, "HOME": str(home), "XDG_CONFIG_HOME": str(xdg)}
    plain = subprocess.run(["git", "-C", str(src), "diff", base, head], capture_output=True, text=True, env=env)
    assert "Binary files" in plain.stdout  # what they would do to a check that read them
    assert (await checked(head, env)).text == cut.text  # the same patch, cut at the same 400 bytes
    shutil.rmtree(home), shutil.rmtree(xdg)
    # Only a folder a check made is removed (its exact name and its mark), only its own files, and only when old.
    evidence = box_tools.EVIDENCE_DIR

    def folder(name: str, files: dict[str, str], old: bool = True) -> Path:
        made = goal / f"{evidence}{name}"
        made.mkdir()
        for file, content in files.items():
            (made / file).write_text(content)
            if old:
                os.utime(made / file, (1, 1))
        if old:
            os.utime(made, (1, 1))
        return made

    notes = folder("notes", {})  # not a check's name: kept, whatever is in it
    (notes / "n.txt").write_text("fresh")
    mark = box_tools.EVIDENCE_MARK
    done_one = folder("3" * 32, {mark: "3" * 32 + "\n", "evidence": "x"})  # a check's own, old: removed
    shared = folder("4" * 32, {mark: "4" * 32 + "\n", "evidence": "x", "keep.txt": "mine"})  # its files only
    unmarked = folder("5" * 32, {"x": "mine"})  # no mark: never the harness's
    empty = folder("8" * 32, {})  # no mark, nothing in it: still not the harness's
    young = folder("6" * 32, {mark: "6" * 32 + "\n"})
    os.utime(young / mark, None)  # changed just now: a check may still be using it
    linked = folder("9" * 32, {"evidence": "x"})  # its mark a link to a file that holds the right id: not trusted
    (goal / "id.txt").write_text("9" * 32 + "\n")
    try:
        os.symlink(goal / "id.txt", linked / mark)
    except OSError:  # no symbolic links for this user on Windows: the Linux run covers it
        linked = None
    (goal / "work").mkdir()
    await checked(head)  # the whole call: the check's sweep, then its own folder removed
    assert not done_one.exists() and (notes / "n.txt").is_file() and (unmarked / "x").is_file() and empty.is_dir()
    assert sorted(p.name for p in shared.iterdir()) == ["keep.txt"] and (young / mark).is_file()
    assert linked is None or (linked / "evidence").is_file()
    # A folder that was there before the check, marked as a check's and with a file in use, is left as it was: the
    # check could not make it, so the harness has no proof it is this check's own and removes nothing at once.
    collision = folder("7" * 32, {mark: "7" * 32 + "\n", "evidence": "in use"}, old=False)
    monkeypatch.setattr(box_tools, "uuid4", lambda: uuid.UUID("7" * 32))
    box = Box(goal)
    with pytest.raises(team_task.EvidenceUnavailable, match="could not set up"):
        await checked_by(box, [{"repo": "me/site", "base": base, "head": head}])
    assert [kind for kind, _ in box.calls] == ["check"]
    assert (collision / "evidence").read_text() == "in use" and (collision / mark).is_file()


async def found(goal, commits):
    text = f"The harness checked me/site.\nCommit {BASE}: found on the code host.\nCommit {HEAD}: found.\n"
    return [team_task.CommitCheck(text, {BASE: "found", HEAD: "found"})]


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
    runner_env,  # noqa: F811
    tmp_path,
    monkeypatch,
    how,
    only_commits,
):
    w = await with_commits(runner_env, tmp_path, monkeypatch, found, only_commits=only_commits)
    assert await collect(w) == "checked the commits"
    harm(await evidence_copy(w), how)
    said = await step(w)
    assert said.startswith("stale: ") and "the frozen check of commit range 1" in said, said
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


# ---- the slice (b) review (Codex, 2026-12-16) --------------------------------------------------------------------


async def test_a_late_failed_check_never_holds_the_candidate_that_came_after(runner_env, tmp_path, monkeypatch):  # noqa: F811
    async def check(goal, commits):  # while A's commits are checked, B replaces it; then A's check fails
        out_file(w, 1, "prices.csv", "kettle,1.00\n")
        said, error = await tools(w, arrival_n=2).ready_for_review(summary=SUMMARY, outputs=[w.rel], commits=COMMITS)
        assert not error and "Candidate 2" in said, said
        raise team_task.EvidenceUnavailable("the sandbox was not reached")

    w = await with_commits(runner_env, tmp_path, monkeypatch, found)
    monkeypatch.setattr(team_task, "_commit_evidence", check)
    said = await collect(w)
    assert said and not said.startswith("held"), said
    a, b = await reviews(w)
    assert (a.state, b.state, (await cycle_now(w)).state) == ("stale", "queued", "open")


async def test_switched_off_during_the_check_keeps_nothing(runner_env, tmp_path, monkeypatch):  # noqa: F811
    async def check(goal, commits):
        w.env.settings._goal_review_enabled = False
        return await found(goal, commits)

    w = await with_commits(runner_env, tmp_path, monkeypatch, found)
    monkeypatch.setattr(team_task, "_commit_evidence", check)
    assert "went on meanwhile" in await collect(w)
    row = (await reviews(w))[-1]
    async with w.db.session() as s:
        mine = GoalReviewItem.review_id == row.id
        assert (await s.scalars(select(GoalReviewItem).where(mine, GoalReviewItem.role == "source"))).all() == []
    folder = Path(w.env.settings.workspace_dir, *review_flow.snapshot_dir(w.goal.id, row.id).split("/"))
    assert not [p for p in folder.iterdir() if p.name.startswith("commits-")]  # the try's own folder is gone


async def test_a_busy_box_waits_through_ticks_and_is_never_a_failure(runner_env, tmp_path, monkeypatch):  # noqa: F811
    calls = []

    async def busy(goal, commits):
        calls.append(1)
        raise team_task.EvidenceBusy()

    w = await with_commits(runner_env, tmp_path, monkeypatch, busy)
    for _ in range(4):
        await w.driver.advance_reviews()
    assert len(calls) == 4 and (await cycle_now(w)).state == "open" and (await reviews(w))[-1].state == "queued"
    monkeypatch.setattr(team_task, "_commit_evidence", found)
    await w.driver.advance_reviews()
    assert [t.role for t in await turns(w)] == ["reviewer"]  # checked, then the reviewer started


async def settle_root(w) -> None:
    """Everything of the session's root but the review's own intention is settled: only the review keeps it open."""
    async with w.db.session() as s:
        await s.execute(
            update(Intention)
            .where(
                Intention.agent_id == w.agent,
                Intention.root_id == w.root.id,
                Intention.source_kind != intentions.SOURCE_REVIEW,
            )
            .values(state="closed", close_reason="resolved")
        )
        await s.commit()


async def lead_results(w, review) -> list[ResultInbox]:
    async with w.db.session() as s:
        return list(await s.scalars(select(ResultInbox).where(ResultInbox.correlation_id == str(review.id))))


async def review_intention(w, review) -> Intention:
    async with w.db.session() as s:
        return await s.scalar(
            select(Intention).where(
                Intention.source_kind == intentions.SOURCE_REVIEW, Intention.source_id == str(review.id)
            )
        )


async def open_session(w) -> bool:
    async with w.db.session() as s:
        return (await s.get(GoalSession, w.row.id, populate_existing=True)).ended_at is None


async def test_a_queued_review_keeps_its_session_open_through_a_busy_box(runner_env, tmp_path, monkeypatch):  # noqa: F811
    async def busy(goal, commits):
        raise team_task.EvidenceBusy()

    w = await with_commits(runner_env, tmp_path, monkeypatch, busy)
    await settle_root(w)
    await w.driver.advance_reviews()
    assert w.row.id not in await w.driver._sessions_to_close()
    assert not await w.driver._close(w.row.id) and await open_session(w)
    monkeypatch.setattr(team_task, "_commit_evidence", found)
    await w.driver.advance_reviews()
    assert [t.role for t in await turns(w)] == ["reviewer"] and await open_session(w)


async def test_a_hold_before_the_first_role_tells_the_lead_once(runner_env, tmp_path, monkeypatch):  # noqa: F811
    w = await with_commits(runner_env, tmp_path, monkeypatch, found)

    async def spent(*args):
        return SimpleNamespace(left=0, goal_left=0)

    monkeypatch.setattr(TeamTools, "_numbers", spent)
    await settle_root(w)
    await w.driver.advance_reviews()
    row = (await reviews(w))[-1]
    cycle = await cycle_now(w)
    assert cycle.hold_reason == "no_capacity" and await turns(w) == []
    await w.driver.advance_reviews()  # a replay writes nothing more
    [result] = await lead_results(w, row)
    assert "held" in result.title and (await review_intention(w, row)).state == "result_ready"
    async with w.db.session() as s:  # and the owner has the hold's one notice
        told = (await s.scalars(select(ResultInbox).where(ResultInbox.source_id == cycle.notice_key))).all()
    assert len(told) == 1


async def test_stale_before_the_first_role_tells_the_lead_once_and_it_resubmits(runner_env, tmp_path, monkeypatch):  # noqa: F811
    w = await with_commits(runner_env, tmp_path, monkeypatch, found)
    out_file(w, 1, "prices.csv", "kettle,1.00\n")
    await settle_root(w)
    assert w.row.id not in await w.driver._sessions_to_close()  # the queued review keeps it open
    await w.driver.advance_reviews()
    row = (await reviews(w))[-1]
    assert row.state == "stale" and await turns(w) == []
    assert (await cycle_now(w)).state == "open" and (await goal_now(w)).state == "active"
    await w.driver.advance_reviews()
    await review_runs.settle(w.db, w.env.settings, w.env.heart, w.store)  # a replay, as after a restart
    [result] = await lead_results(w, row)
    assert "ready_for_review again" in result.body
    async with w.db.session() as s:  # and the journal says so, for a lead that never reads it (a rollback)
        said = list(await s.scalars(select(GoalJournal.text).where(GoalJournal.goal_id == w.goal.id)))
    assert any(t.startswith(f"Review of candidate {row.generation}: stale") for t in said), said
    assert (await review_intention(w, row)).state == "result_ready"  # the lead wakes to it
    assert w.row.id not in await w.driver._sessions_to_close()
    said, error = await tools(w, arrival_n=2).ready_for_review(summary=SUMMARY, outputs=w.outputs, commits=COMMITS)
    assert not error and "Candidate 2" in said, said


async def test_a_task_given_out_before_the_first_role_tells_the_lead_once(runner_env, tmp_path, monkeypatch):  # noqa: F811
    async def busy(goal, commits):
        raise team_task.EvidenceBusy()

    w = await with_commits(runner_env, tmp_path, monkeypatch, busy)
    row = (await reviews(w))[-1]
    said, error = await assign(w, on=tools(w, arrival_n=2), member="Reader 2", title="One more thing")
    assert not error, said
    assert (await reviews(w))[-1].state == "stale"
    await w.driver.advance_reviews()
    await w.driver.advance_reviews()
    [result] = await lead_results(w, row)
    assert "stale" in result.title
    off = Settings(_env_file=None, agent_id=w.agent, telegram_bot_token="", telegram_chat_id="")
    await continuation.rollback_at_startup(w.db, off, telegram_push=None)  # before the lead read it
    [result] = await lead_results(w, row)
    assert result.delivered_session_id == continuation.ROLLBACK_UNDELIVERABLE_ID
    async with w.db.session() as s:
        mine = GoalJournal.goal_id == w.goal.id
        said = (await s.execute(select(GoalJournal.text, GoalJournal.evidence).where(mine))).all()
    assert [t for t, e in said if "ready_for_review again" in t and e == [f"review:{row.id}"]], said


async def test_the_first_role_takes_over_the_reviews_intention(runner_env, tmp_path, monkeypatch):  # noqa: F811
    w = await with_commits(runner_env, tmp_path, monkeypatch, found)
    row = (await reviews(w))[-1]
    assert (await review_intention(w, row)).state == "pending"
    await w.driver.advance_reviews()
    assert [t.role for t in await turns(w)] == ["reviewer"]
    assert (await review_intention(w, row)).state == "closed" and await lead_results(w, row) == []


async def two_goals(runner_env, tmp_path, monkeypatch) -> tuple[SimpleNamespace, dict]:  # noqa: F811
    """Two goals of one agent, each with a queued candidate that names commits: the world (on the second) and the
    review id of each goal."""
    w = await with_commits(runner_env, tmp_path, monkeypatch, found)
    w.goal, w.root, w.row = await team_session(w)
    async with w.db.session() as s:
        await s.execute(update(Goal).where(Goal.id == w.goal.id).values(sandbox_repositories=["me/site"]))
        await s.execute(update(Subtask).where(Subtask.agent_id == w.agent).values(status="completed"))
        await s.commit()
    said, error = await assign(w)
    assert not error, said
    out_file(w, 1, "prices.csv", TEXT)
    await finish_runs(w)
    said, error = await tools(w).ready_for_review(summary=SUMMARY, outputs=[], commits=COMMITS)
    assert not error, said
    async with w.db.session() as s:
        ids = {r.goal_id: r.id for r in await s.scalars(select(GoalReview).where(GoalReview.agent_id == w.agent))}
    return w, ids


async def test_one_busy_goal_never_starves_another(runner_env, tmp_path, monkeypatch):  # noqa: F811
    w, ids = await two_goals(runner_env, tmp_path, monkeypatch)
    stuck = min(ids, key=lambda g: ids[g])  # the one an unrotated scan tries first, every tick
    asked = []

    async def check(goal, commits):
        asked.append(goal.id)
        if goal.id == stuck:
            raise team_task.EvidenceBusy()
        return await found(goal, commits)

    monkeypatch.setattr(team_task, "_commit_evidence", check)
    for _ in range(2):
        await w.driver.advance_reviews()
    assert set(asked) == set(ids), asked


async def test_a_queued_review_past_its_roots_deadline_ends_with_its_session(runner_env, tmp_path, monkeypatch):  # noqa: F811
    asked = []

    async def busy(goal, commits):
        asked.append(goal.id)
        raise team_task.EvidenceBusy()

    w = await with_commits(runner_env, tmp_path, monkeypatch, busy)
    await settle_root(w)
    async with w.db.session() as s:  # no expiry marker: only the deadline has passed
        past = func.now() - text("interval '1 minute'")
        await s.execute(update(Intention).where(Intention.id == w.root.id).values(deadline=past))
        await s.commit()
    await w.driver.advance_reviews()
    assert asked == []  # past its deadline: the box is not asked
    assert await w.driver.close_finished() == 1 and not await open_session(w)
    row = (await reviews(w))[-1]
    assert (row.state, row.verdict["why"]) == ("invalid", "its session ran out of time")
    assert (await review_intention(w, row)).state == "closed"


async def test_a_session_that_ends_under_a_queued_review_ends_it(runner_env, tmp_path, monkeypatch):  # noqa: F811
    async def busy(goal, commits):
        raise team_task.EvidenceBusy()

    w = await with_commits(runner_env, tmp_path, monkeypatch, busy)
    async with w.db.session() as s:  # the owner cancelled the session's root
        await s.execute(update(Intention).where(Intention.id == w.root.id).values(root_cancelled_at=func.now()))
        await s.commit()
    assert await w.driver._close(w.row.id) and not await open_session(w)
    row = (await reviews(w))[-1]
    assert (row.state, row.verdict["why"]) == ("invalid", "its session ended")


async def test_a_failing_check_keeps_its_count_while_another_goal_waits_on_the_box(runner_env, tmp_path, monkeypatch):  # noqa: F811
    w, ids = await two_goals(runner_env, tmp_path, monkeypatch)
    broken, busy = sorted(ids, key=lambda g: ids[g])
    tries = []

    async def check(goal, commits):
        tries.append(goal.id)
        if goal.id == busy:
            raise team_task.EvidenceBusy()
        raise RuntimeError("the check broke")

    monkeypatch.setattr(team_task, "_commit_evidence", check)
    for _ in range(6):
        await w.driver.advance_reviews()
    assert tries.count(broken) == 3, tries  # the slot went round: three real tries of the broken one
    async with w.db.session() as s:
        states = {r.goal_id: r.state for r in await s.scalars(select(GoalReview).where(GoalReview.agent_id == w.agent))}
        held = await s.scalar(
            select(GoalReviewCycle.hold_reason).where(GoalReviewCycle.goal_id == broken, GoalReviewCycle.current)
        )
    assert (states[broken], held, states[busy]) == ("failed", "reviewer_unavailable", "queued")


async def test_settle_never_wakes_a_candidate_replaced_while_it_was_read(runner_env, tmp_path, monkeypatch):  # noqa: F811
    async def busy(goal, commits):
        raise team_task.EvidenceBusy()

    w = await with_commits(runner_env, tmp_path, monkeypatch, busy)
    first = (await reviews(w))[-1]
    said, error = await assign(w, on=tools(w, arrival_n=2), member="Reader 2", title="One more thing")
    assert not error, said
    await finish_runs(w)
    lock, froze = review_runs._lock, []

    async def replaced(*args, **kwargs):  # candidate 2 commits after settle read candidate 1, before it decides
        if not froze:
            again = tools(w, arrival_n=3).ready_for_review(summary=SUMMARY, outputs=w.outputs, commits=COMMITS)
            froze.append(await again)
        return await lock(*args, **kwargs)

    monkeypatch.setattr(review_runs, "_lock", replaced)
    await review_runs.settle(w.db, w.env.settings, w.env.heart, w.store)
    assert froze and "Candidate 2" in froze[0][0], froze
    second = (await reviews(w))[-1]
    assert await lead_results(w, first) == []  # no resubmit request while candidate 2 is queued
    assert (await review_intention(w, first)).state == "closed"
    assert (await review_intention(w, second)).state == "pending"


@pytest.mark.parametrize("inbox_on", [True, False])
@pytest.mark.parametrize("how", ["held before the reviewer", "passed by the critic"])
async def test_a_restart_with_continuation_off_never_sends_the_leads_review_result_to_the_owner(
    runner_env,  # noqa: F811
    tmp_path,
    monkeypatch,
    how,
    inbox_on,
):
    w = await with_commits(runner_env, tmp_path, monkeypatch, found)
    if how == "held before the reviewer":

        async def spent(*args):
            return SimpleNamespace(left=0, goal_left=0)

        monkeypatch.setattr(TeamTools, "_numbers", spent)
        await w.driver.advance_reviews()
    else:
        await w.driver.advance_reviews()
        await answer(w, {"verdict": "approve"})
        assert await answer(w, {"verdicts": [{"id": "approval", "verdict": "AGREE"}]}) == "pass"
    row = (await reviews(w))[-1]
    [result] = await lead_results(w, row)
    assert result.delivered_at is None  # the lead has not read it when the process stops
    async with w.db.session() as s:  # other work whose correlation happens to be the review's id
        stray = ResultInbox(
            agent_id=w.agent,
            source_kind=intentions.SOURCE_SUBTASK,
            source_id=uuid.uuid4(),
            msg_type=result.msg_type,
            correlation_id=str(row.id),
            title="Unrelated work",
            body="done",
            intention_id=result.intention_id,
        )
        s.add(stray)
        await s.commit()
    pushed = []

    async def push(text):
        pushed.append(text)
        return True

    off = Settings(
        _env_file=None, agent_id=w.agent, telegram_bot_token="", telegram_chat_id="1", result_inbox_enabled=inbox_on
    )
    await continuation.rollback_at_startup(w.db, off, telegram_push=push)
    async with w.db.session() as s:
        stray = await s.get(ResultInbox, stray.id)
    assert stray.delivered_session_id != continuation.ROLLBACK_UNDELIVERABLE_ID  # pushed, or re-routed to the owner
    assert (stray.channel is not None, any("Unrelated work" in t for t in pushed)) == (inbox_on, not inbox_on)
    [result] = [r for r in await lead_results(w, row) if r.id != stray.id]
    assert not [t for t in pushed if "Review of candidate" in t], pushed
    assert (result.channel, result.delivered_session_id) == (None, continuation.ROLLBACK_UNDELIVERABLE_ID)
    async with w.db.session() as s:  # the outcome stays on the goal's journal
        said = list(await s.scalars(select(GoalJournal.text).where(GoalJournal.goal_id == w.goal.id)))
    assert any(f"review of candidate {row.generation}" in t.lower() for t in said), said
    if how == "held before the reviewer":  # the owner has exactly one notice of the hold, the harness's own
        cycle = await cycle_now(w)
        async with w.db.session() as s:
            told = list(await s.scalars(select(ResultInbox).where(ResultInbox.agent_id == w.agent)))
        assert [m.source_id for m in told if m.source_id == cycle.notice_key] == [cycle.notice_key]
        assert len([m for m in told if "is held" in (m.body or "")]) == 1
        assert len([text for text in pushed if "is held" in text]) <= 1


async def hold_the_goal(w, call):
    """``call`` waits on the goal's row, held by a second transaction, while the root's deadline passes."""
    async with w.db.session() as s:
        soon = func.clock_timestamp() + text("interval '1 second'")
        await s.execute(update(Intention).where(Intention.id == w.root.id).values(deadline=soon))
        await s.commit()
    async with w.db.session() as s:
        await s.execute(select(Goal.id).where(Goal.id == w.goal.id).with_for_update())
        waiting = asyncio.create_task(call())
        await asyncio.sleep(1.5)
        assert not waiting.done()
        await s.commit()
    return await waiting


@pytest.mark.parametrize("how", ["collect", "advance", "give_up"])
async def test_a_deadline_that_passes_while_a_step_waits_on_the_goal_publishes_nothing(
    runner_env,  # noqa: F811
    tmp_path,
    monkeypatch,
    how,
):
    w = await with_commits(runner_env, tmp_path, monkeypatch, found)
    row = (await reviews(w))[-1]
    if how != "collect":
        assert await collect(w) == "checked the commits"
    args = (w.db, w.env.settings, w.env.heart, w.store, w.goal.id)
    calls = {
        "collect": lambda: collect(w),
        "advance": lambda: review_runs.advance(*args),
        "give_up": lambda: review_runs.give_up(*args, "the box broke", review_id=row.id, run_id=None),
    }
    await hold_the_goal(w, calls[how])
    row = (await reviews(w))[-1]
    assert (row.state, (await cycle_now(w)).hold_reason, await turns(w)) == ("queued", None, [])
    async with w.db.session() as s:
        mine = GoalReviewItem.review_id == row.id
        kept = (await s.scalars(select(GoalReviewItem).where(mine, GoalReviewItem.role == "source"))).all()
    assert bool(kept) == (how != "collect")
    await settle_root(w)
    assert await w.driver.close_finished() == 1
    row = (await reviews(w))[-1]
    assert (row.state, row.verdict["why"]) == ("invalid", "its session ran out of time")


async def test_a_check_that_works_after_two_failures_ends_its_streak(runner_env, tmp_path, monkeypatch):  # noqa: F811
    w = await with_commits(runner_env, tmp_path, monkeypatch, found)
    tries = []

    async def flaky(goal, commits):
        tries.append(1)
        if len(tries) < 3:
            raise RuntimeError("the check broke")
        return await found(goal, commits)

    async def broken(*args, **kwargs):
        raise RuntimeError("the step broke")

    monkeypatch.setattr(team_task, "_commit_evidence", flaky)
    monkeypatch.setattr(review_runs, "advance", broken)
    for _ in range(3):
        await w.driver.advance_reviews()
    row = (await reviews(w))[-1]
    assert len(tries) == 3 and w.driver._review_errors == {row.id: 1}  # the step's one failure, a new streak
    assert (row.state, (await cycle_now(w)).hold_reason) == ("queued", None)


@pytest.mark.parametrize("how", ["collect", "advance", "give_up"])
async def test_switched_off_during_the_last_root_read_commits_nothing(runner_env, tmp_path, monkeypatch, how):  # noqa: F811
    w = await with_commits(runner_env, tmp_path, monkeypatch, found)
    row = (await reviews(w))[-1]
    if how == "advance":  # up to the critic's verdict, which would pass
        assert await collect(w) == "checked the commits"
        await w.driver.advance_reviews()
        assert await answer(w, {"verdict": "approve"}) is not None
    elif how == "give_up":
        assert await collect(w) == "checked the commits"
    reads, root_ended = [], review_runs._root_ended

    async def off_in_the_last_read(*args):  # the root lives; the switch goes off while its last read waits
        reads.append(1)
        if len(reads) == 2:
            w.env.settings._goal_review_enabled = False
            return False
        return await root_ended(*args)

    monkeypatch.setattr(review_runs, "_root_ended", off_in_the_last_read)
    woke = []

    async def emit(recorded):
        woke.append(recorded)

    monkeypatch.setattr(w.env.heart.result_inbox, "_emit_result_ready", emit)
    if how == "collect":
        assert "went on meanwhile" in await collect(w)
    elif how == "advance":
        assert await answer(w, {"verdicts": [{"id": "approval", "verdict": "AGREE"}]}) is None
    else:
        args = (w.db, w.env.settings, w.env.heart, w.store, w.goal.id, "the box broke")
        assert await review_runs.give_up(*args, review_id=row.id, run_id=None) is None
    assert len(reads) == 2 and woke == []
    row = (await reviews(w))[-1]
    assert (row.verdict, (await cycle_now(w)).state, (await goal_now(w)).state) == (None, "open", "active")
    async with w.db.session() as s:
        mine = GoalReviewItem.review_id == row.id
        kept = (await s.scalars(select(GoalReviewItem).where(mine, GoalReviewItem.role == "source"))).all()
    assert bool(kept) == (how != "collect")
    folder = Path(w.env.settings.workspace_dir, *review_flow.snapshot_dir(w.goal.id, row.id).split("/"))
    assert how != "collect" or not [p for p in folder.iterdir() if p.name.startswith("commits-")]


async def test_a_review_chore_that_fails_never_skips_the_rest_of_the_tick(runner_env, tmp_path, monkeypatch):  # noqa: F811
    w = await with_commits(runner_env, tmp_path, monkeypatch, found)
    ran = []

    async def broken(*args):
        raise RuntimeError("retire broke")

    def spy(name):
        async def chore(*args):
            ran.append(name)

        return chore

    monkeypatch.setattr(review_runs, "retire", broken)
    for name in ("sweep_late", "settle", "send_notices", "close_past_days"):
        monkeypatch.setattr(review_runs, name, spy(name))
    await w.driver.advance_reviews()
    assert ran == ["sweep_late", "settle", "send_notices", "close_past_days"]
