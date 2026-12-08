"""A team's brief and input files may name a variable, a placeholder, a commit hash or a labelled digest (T1); every
form of a key or password the redaction knows is still refused, and the redaction itself is unchanged."""

from __future__ import annotations

import pytest

from nous.cognitive.ledger_store import redact_output
from nous.goals.team_tools import holds_secret

DIGEST = "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08"
COMMIT = "1d347744e8292cc36d8f5ce9b33cd806ace3bc3a"
AWS = "AKIA" + "IOSFODNN7EXAMPLE"


@pytest.mark.parametrize(
    "text",
    [
        "Call the relay with GEMINI_API_KEY=$GEMINI_API_KEY and GOOGLE_GEMINI_BASE_URL=${GOOGLE_GEMINI_BASE_URL}.",
        "Send the header x-goog-api-key: $GEMINI_API_KEY with each request.",
        "api_key: <key> stays on the host.",
        "Run with BUILD_MODE=preview VOICE=Charon OUT=out/voice.wav WIDTH=1280.",
        f"The script is at commit {COMMIT} (short {COMMIT[:8]}).",
        f"voice.wav, sha256: {DIGEST}",
        f"Kept file digest {DIGEST}.",
    ],
)
def test_names_placeholders_hashes_and_digests_pass(text):
    assert redact_output(text) != text  # the log redaction still masks it
    assert not holds_secret(text)


@pytest.mark.parametrize(
    "text",
    [
        f"key {AWS}",
        "use sk-" + "a" * 24,
        "token ghp_" + "A1b2C3d4E5" * 4,
        "Authorization: Bearer abc.def.ghi",
        "password: hunter2",
        "DB_PASSWORD=hunter2",
        "TOKEN=abc123def456ghi789",
        "SESSION_ID=Zx9Qw8Er7Ty6Ui5Op4",
        f"an id {DIGEST}",
        "an id " + "0123456789abcdef" * 2,
        "COMMIT_A=" + COMMIT.upper(),
        "https://user:pass@example.com/x",
        "blob QWxhZGRpbjpvcGVuIHNlc2FtZQ9876543210abcdefXYZ",
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0In0.c2lnbmF0dXJl",
        "x-api-key: plainvalue",
        "api_key=$NOT_A_REFERENCE_BUT_NEXT plainvalue2 api_key=realvalue",
    ],
)
def test_every_secret_form_is_still_refused(text):
    assert holds_secret(text)


def test_a_digest_without_its_label_is_refused_and_with_it_passes():
    assert holds_secret(f"see {DIGEST}")
    assert not holds_secret(f"see sha256 {DIGEST}")


def test_a_key_the_cut_of_what_is_handed_on_would_split_is_seen_whole(tmp_path):
    from uuid import uuid4

    from nous import team_task

    root = uuid4()
    out = tmp_path / "intentions" / str(root) / "tasks" / "1" / "out"
    out.mkdir(parents=True)
    key = "sk-" + "a" * 24
    (out / "a.md").write_text("x" * 990 + " " + key)
    read = team_task.outputs_of(str(tmp_path), root, 1, "", 1000)
    [cut] = (file.text for file in team_task.handed_files(read, 1, 1000, 100))
    assert key not in cut and holds_secret(read)
