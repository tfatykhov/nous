"""A team's brief and input files may name a variable, a placeholder, a commit hash, a file's digest or a path (T1);
every form of a key or password the redaction knows is still refused, and the redaction itself is unchanged."""

from __future__ import annotations

import random
import string

import pytest

from nous.cognitive.ledger_store import redact_output
from nous.goals.team_tools import _is_path, holds_secret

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


def test_a_digest_with_context_needs_no_specific_label():
    assert not holds_secret(f"see {DIGEST}")
    assert not holds_secret(f"see sha256 {DIGEST}")


UUID = "3f2a9c1e-77aa-4b0c-8def-0123456789ab"


@pytest.mark.parametrize(
    "text",
    [
        "NOUS_CHECKOUT=/work/g33/t2/nous-bed76f5f python run.py",
        'FX="/work/g33/t8/fixtures-v2"; ls "$FX"',
        "FX='t8/fixtures/run2/data'",
        'FX="/work/g33/tasks/t3/fx/d"',  # the shapes of the first false alarms, the names changed
        "it ran in `NOUS_CHECKOUT=/work/g33/tasks/t22/code`, with no change",
        f"NOUS_CHECKOUT=/work/g33/tasks/t22/code @ {COMMIT}",
        "(ROOT=/work/g33/tasks/t22/code).",
        f"OUT=intentions/{UUID}/tasks/12/out",
        "PYTHONPATH=/work/g33/t2/nous:/work/g33/t3/lib2 pytest",
        "DATA=$HOME/runs2026/s1b-data/x.jsonl",
        "SRC=./src/TeamTasks2/s5a_run.py.",
        "OUT='/Some_Long_Project_Name_2026/Notes_On_The_Run'",  # the redaction's base64 rule takes it too
    ],
)
def test_a_file_path_passes(text):
    assert redact_output(text) != text
    assert not holds_secret(text)


@pytest.mark.parametrize(
    "text",
    [
        "AWS=wJalrXUtnFEMI/K7MDENG/bPxRfiCY" + "EXAMPLEKEY",
        "SIGNING=/9j/4AAQSkZJRgABAQ" + "AAAQABAAD",
        "VAL=/a8KdQ/92kXqP/ZpQ77v/LmN0pR",
        "DIR=/work/9f86d081884c7d659a2f/x",  # a part that is a long hexadecimal string
        "LOGIN=admin/Winter2026x",  # one slash and no root
        "SITE=https://user:pass12@example.com/a/b",
        "DB_PASSWORD=/work/g33/t2/abc1",  # a secret's name: whatever the value looks like
        "SSH_KEY=/home/worker/.ssh/id_ed25519",
        "FX=/work/g33/t2 sk-" + "a" * 24,  # a path beside a key
    ],
)
def test_a_key_with_slashes_and_a_path_under_a_secrets_name_are_refused(text):
    assert holds_secret(text)


def test_random_keys_with_slashes_are_no_paths():
    rng = random.Random(7)
    letters = string.ascii_letters + string.digits + "+/"
    keys = ["".join(rng.choice(letters) for _ in range(rng.choice((24, 32, 40, 44, 64)))) for _ in range(20_000)]
    keys = [key for key in keys if "/" in key]
    assert len(keys) > 5_000 and [key for key in keys if _is_path(key) or _is_path(f"/{key}")] == []


@pytest.mark.parametrize(
    "text",
    [
        f"{DIGEST}  medical.py",
        f"The files:\n{DIGEST}  data/train.jsonl\n{DIGEST} *LICENSE\nand no more",
        f"- medical.py (389 bytes, sha256 {DIGEST})",
        f"sha256 of medical.py: {DIGEST}",
        f"SHA256 (medical.py) = {DIGEST}",
        f"DATA_SHA256={DIGEST}",
        f'{{"freeze": "{DIGEST}"}}',
        f'{{"config": "{DIGEST}"}}',
        f'{{"hash": "{DIGEST.upper()}"}}',
        f"frozen {DIGEST}",
        f'{{"input_sha256": {{\n  "out/fixture.csv": "{DIGEST}"\n}}}}',
        f"an id {DIGEST}",
        f"use {DIGEST}  medical.py",
        f"sha256 of the file is below\nand this: {DIGEST}",
        f"the frozen inputs are not these: '{DIGEST}'",
    ],
)
def test_a_files_hash_passes(text):
    assert not holds_secret(text)
    assert redact_output(text) != text


@pytest.mark.parametrize(
    "text",
    [
        f"{DIGEST}",
        f"an id\n{DIGEST}\n",
        f"{DIGEST} medical.py",  # one space: no line of sha256sum
        f"{DIGEST}  is the signing value",
        f"{DIGEST}  password",
        f"api_key {DIGEST}",
        f'"secret": "{DIGEST}"',
        f"token={DIGEST}",
        f"HMAC_KEY={DIGEST}",
        f'"privateKey": "{DIGEST}"',
        f'"private": "{DIGEST}"',
        f"signingKey {DIGEST}",
        f"APIKey {DIGEST}",
        f"APISecret {DIGEST}",
        f"APIkey {DIGEST}",
        f"sha256 {DIGEST}, APIKey {DIGEST}",
        f"password {DIGEST}, {DIGEST}",
        f"seed: {DIGEST}",
        f"wallet {DIGEST}",
        f'"name": "API_KEY",\n "value": "{DIGEST}"',
        f"the key file, digest {DIGEST}",
        f"password {'x ' * 100}hash {DIGEST}",
        f"hash {DIGEST}1",
        f"hash {DIGEST[:-1]}",
        f"sha256 signing key for the relay: x {DIGEST}",
        f"digest\n{DIGEST}",
        f"PASSWORD_SHA256={DIGEST}",
    ],
)
def test_a_hash_that_is_not_plainly_a_files_is_refused(text):
    assert holds_secret(text)


@pytest.mark.parametrize(
    "text", ["No secret: do it openly.", "secret: no", "secret = ''", '"secret": ""', "password: no\nx"]
)
def test_a_value_of_at_most_three_characters_is_none(text):
    assert redact_output(text) != text
    assert not holds_secret(text)


@pytest.mark.parametrize(
    "text",
    [
        "secret: abcd",
        "password: ab,cdefgh",  # the pattern takes only its first two characters
        "secret=ab&x=1",
        "secret: 9f 86 d0 81",
        "the secret: is " + "Zq7Xk2M9pV4rT8wN",  # a word, then the key
        "secret: ab " + "QwErTyUiOpAsDfGh",
        "passphrase: on top of old smoky",
        "password: my dog ate 3 hats",
    ],
)
def test_the_short_start_of_a_longer_secret_is_refused(text):
    assert holds_secret(text)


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


def test_a_long_line_of_hashes_is_quick():
    from time import perf_counter

    text = "sha256: [" + ", ".join([DIGEST] * 5000) + "] " + ", ".join([f"sha256: {DIGEST}"] * 5000)
    start = perf_counter()
    assert not holds_secret(text)
    assert perf_counter() - start < 10
