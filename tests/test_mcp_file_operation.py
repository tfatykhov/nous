"""Fixed file-operation arguments, request limits, and digest-only service receipts."""

from __future__ import annotations

import base64
import hashlib
import json
from unittest.mock import AsyncMock

import pytest
from mcp.types import CallToolResult, TextContent

from nous.api.call_outcome import ArtifactAccess
from nous.mcp_client.config import FileOperation
from nous.mcp_client.team_files import prepare_file_operation, verify_file_receipt
from nous.team_task import TeamTaskError

PATH = "intentions/test/tasks/1/out/clip.bin"
REFERENCE = {"file": f"nous-artifact:{PATH}"}
DATA = bytes(range(256))
DIGEST = hashlib.sha256(DATA).hexdigest()
OPERATION = FileOperation(
    name="digest", tool="process", arguments={"fixed": ["before {{file_base64}} after"], "format": "sha256"}
)


@pytest.mark.asyncio
async def test_only_file_bytes_enter_the_fixed_slot_and_the_digest_names_those_bytes():
    reader = AsyncMock(return_value={PATH: DATA})
    wire, digest = await prepare_file_operation(OPERATION, REFERENCE, ArtifactAccess(reader, lambda: True), 4096)
    assert wire == {"fixed": [f"before {base64.b64encode(DATA).decode('ascii')} after"], "format": "sha256"}
    assert OPERATION.arguments["fixed"] == ["before {{file_base64}} after"]
    assert digest == DIGEST
    assert reader.await_args.args[0] == [PATH]


@pytest.mark.parametrize(
    "args", [{}, {"file": "other"}, {"file": "nous-artifact:"}, {"file": 5}, {**REFERENCE, "extra": "unexpected"}]
)
async def test_file_operations_refuse_other_member_arguments_before_reading(args):
    reader = AsyncMock()
    with pytest.raises(TeamTaskError):
        await prepare_file_operation(OPERATION, args, ArtifactAccess(reader, lambda: True), 4096)
    reader.assert_not_awaited()


async def test_limit_includes_fixed_arguments_envelope_and_base64_padding():
    operation = FileOperation(name="digest", tool="process", arguments={"data": "{{file_base64}}", "name": "caf\u00e9"})
    wire = {
        "jsonrpc": "2.0",
        "id": 10**32,
        "method": "tools/call",
        "params": {"name": "process", "arguments": {"data": "YQ==", "name": "caf\u00e9"}},
    }
    byte_limit = len(json.dumps(wire, ensure_ascii=True).encode("ascii"))
    access = ArtifactAccess(AsyncMock(return_value={PATH: b"a"}), lambda: True)
    assert (await prepare_file_operation(operation, REFERENCE, access, byte_limit))[0] == wire["params"]["arguments"]
    with pytest.raises(TeamTaskError):
        await prepare_file_operation(operation, REFERENCE, access, byte_limit - 1)
    assert access.read.await_args.args[1] == 0


@pytest.mark.parametrize(("limit", "allowed"), [(0, True), (4096, False), (1, True)])
async def test_disabled_revoked_or_too_small_to_fit_template_never_reads(limit, allowed):
    reader = AsyncMock()
    with pytest.raises(TeamTaskError):
        await prepare_file_operation(OPERATION, REFERENCE, ArtifactAccess(reader, lambda: allowed), limit)
    reader.assert_not_awaited()


async def test_revocation_while_the_file_is_read_returns_no_arguments():
    granted = True

    async def read(paths, limit):
        nonlocal granted
        granted = False
        return {PATH: DATA}

    with pytest.raises(TeamTaskError, match="no longer granted"):
        await prepare_file_operation(OPERATION, REFERENCE, ArtifactAccess(read, lambda: granted), 4096)


def receipt(*texts, structured=None, error=False):
    return CallToolResult(
        content=[TextContent(type="text", text=t) for t in texts], structuredContent=structured, isError=error
    )


@pytest.mark.parametrize(
    "raw",
    [
        receipt(DIGEST + "\n"),
        receipt(json.dumps({"sha256": DIGEST})),
        receipt(structured={"sha256": DIGEST}),
        receipt(json.dumps({"sha256": DIGEST}), structured={"sha256": DIGEST}),
    ],
)
def test_matching_receipt_forms(raw):
    assert verify_file_receipt(raw, DIGEST)


@pytest.mark.parametrize(
    "raw",
    [
        receipt(),
        receipt("success"),
        receipt("0" * 64),
        receipt(DIGEST, error=True),
        receipt(DIGEST, DIGEST),
        receipt(structured={"sha256": DIGEST, "extra": "internal"}),
        receipt("other", structured={"sha256": DIGEST}),
        receipt(DIGEST, structured={"sha256": "0" * 64}),
        receipt('{"sha256":"wrong","sha256":"' + DIGEST + '"}'),
        receipt(json.dumps([["sha256", DIGEST]])),
    ],
)
def test_unverified_extra_or_conflicting_content_is_refused(raw):
    assert not verify_file_receipt(raw, DIGEST)
