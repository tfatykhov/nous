"""Named operations across two real MCP tool schemas, using an in-process HTTP server."""

import base64
import hashlib
import json
import shutil
import subprocess
import uuid
from contextlib import asynccontextmanager

import httpx
import pytest
from mcp.server.fastmcp import FastMCP

from nous.api.call_outcome import ArtifactAccess, CallOutcome
from nous.api.tools import ToolDispatcher
from nous.config import Settings
from nous.mcp_client import McpClientManager, transport
from nous.mcp_client.config import FileOperation, ServerConfig, ToolConfig

# This fixture runs only this reviewed expression with the exact expected encoding of the fixture file.
JS = """async () => {
    const bytes = Uint8Array.from(atob('{{file_base64}}'), c => c.charCodeAt(0));
    const hash = new Uint8Array(await crypto.subtle.digest('SHA-256', bytes));
    return {sha256: Array.from(hash, b => b.toString(16).padStart(2, '0')).join('')};
}"""


@pytest.mark.parametrize("target", ["execute", "fingerprint"])
async def test_named_operation_over_mcp(target):
    node = shutil.which("node")
    if target == "execute" and node is None:
        pytest.skip("the code-only service fixture requires Node")
    file = bytes(range(256)) * 16
    path = "intentions/example/tasks/1/out/sample.bin"
    encoded = base64.b64encode(file).decode("ascii")
    server = FastMCP("file-service", stateless_http=True, json_response=True)

    @server.tool()
    def execute(code: str) -> dict[str, str]:
        assert code == JS.replace("{{file_base64}}", encoded)
        program = (
            f"const crypto = require('node:crypto').webcrypto; ({code})().then(r => console.log(JSON.stringify(r)))"
        )
        result = subprocess.run([node, "-"], input=program, text=True, capture_output=True, timeout=10, check=True)
        return json.loads(result.stdout)

    @server.tool()
    def fingerprint(payload: dict[str, str], algorithm: str) -> dict[str, str]:
        assert algorithm == "sha256"
        return {"sha256": hashlib.sha256(base64.b64decode(payload["data"], validate=True)).hexdigest()}

    app = server.streamable_http_app()

    @asynccontextmanager
    async def connect(url, allow, *, auth=None):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as client:
            async with transport._session_over(client, url) as session:
                yield session

    arguments = {"code": JS} if target == "execute" else {"payload": {"data": "{{file_base64}}"}, "algorithm": "sha256"}
    config = ServerConfig(
        name="sample",
        url="https://127.0.0.1:8000/mcp",
        id=uuid.uuid4(),
        background=True,
        team_artifact_max_bytes=8192,
        file_operations=[FileOperation(name="verify", tool=target, arguments=arguments)],
    )

    class Rows:
        async def list_secrets(self):
            return {}

        async def list_enabled(self):
            tools = await server.list_tools()
            return [(config, [ToolConfig(server="sample", tool=t.name, input_schema=t.inputSchema) for t in tools])]

    async def read(paths, limit):
        assert list(paths) == [path] and limit >= len(file)
        return {path: file}

    dispatcher = ToolDispatcher()
    manager = McpClientManager(dispatcher, Rows(), Settings(_env_file=None, ANTHROPIC_API_KEY="test"), connect=connect)
    async with server.session_manager.run():
        await manager.start()
        try:
            (name,) = manager.registered()
            assert name != f"mcp__sample__{target}"
            outcome = CallOutcome(resource_link_tool=name, artifact_access=ArtifactAccess(read, lambda: True))
            text, error = await dispatcher.dispatch(name, {"file": "nous-artifact:" + path}, outcome=outcome)
            assert not error, text
            assert hashlib.sha256(file).hexdigest() in text
            assert encoded not in text
        finally:
            await manager.close()
