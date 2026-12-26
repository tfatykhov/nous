"""Sign in on this PC and hand the session directly to your Nous container over SSH.

Run python3 nous-chatgpt.py user@server (on Windows py instead of python3). Requires Python 3 and a verified SSH host.
This file is standalone. It does not read or write any credentials on the PC.
"""

import argparse
import base64
import hashlib
import hmac
import json
import re
import secrets
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer

AUTH = "https://auth.openai.com/api/accounts"
RESOURCE = "https://api.openai.com/v1"
SCOPE = "openid profile email offline_access resource.invoke chatgpt.tokens.use.direct"
PATH = "/auth/callback"


def remote(host, body):
    if not re.fullmatch(r"(?:[\w.-]+@)?[a-zA-Z0-9][a-zA-Z0-9.-]*", host):
        raise ValueError()
    proc = subprocess.run(
        [
            "ssh",
            "-T",
            "-o",
            "StrictHostKeyChecking=yes",
            "--",
            host,
            "docker exec -i nous-agent python -m nous.llm.plan_session",
        ],
        input=json.dumps(body).encode(),
        stdout=subprocess.PIPE,
        timeout=90,
        check=True,
    )
    return json.loads(proc.stdout)


class Listener(HTTPServer):
    result = None

    def get_request(self):
        client, addr = super().get_request()
        client.settimeout(3)
        return client, addr

    def handle_error(self, request, client_address):
        # A client disconnected before the local response was complete.
        pass


class Callback(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        url = urllib.parse.urlsplit(self.path)
        fields = urllib.parse.parse_qs(url.query, keep_blank_values=True)
        state = fields.get("state", [""])[0]
        if (
            self.headers.get_all("Host") != [self.server.authority]
            or url.path != PATH
            or url.scheme
            or url.netloc
            or url.fragment
            or any(len(v) != 1 for v in fields.values())
            or not state.isascii()
            or not hmac.compare_digest(state, self.server.state)
        ):
            self.send_error(400)
            return
        self.server.result = {k: v[0] for k, v in fields.items()}
        self.send_response(200)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(b"Return to the Nous helper to check the result. You can close this tab.")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def exchange(form):
    client = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    with client.open(AUTH + "/oauth/token", urllib.parse.urlencode(form).encode(), timeout=30) as response:
        return json.loads(response.read(131072))


def connect(host, account=None):
    nonce = secrets.token_urlsafe(32)
    pending = remote(host, {"action": "prepare", "nonce": nonce, "account": account})
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    with Listener(("127.0.0.1", 0), Callback) as listener:
        listener.authority = "127.0.0.1:" + str(listener.server_port)
        listener.state = secrets.token_urlsafe(32)
        redirect = "http://" + listener.authority + PATH
        params = dict(
            response_type="code",
            client_id=pending["client"] or "dynamic_agent_client",
            # Distinct, reproducible PC ID scoped to this server. No PC identifier leaves the host.
            ext_agent_host_id=uuid.uuid5(uuid.UUID(pending["host"]), str(uuid.getnode())).urn,
            scope=SCOPE,
            resource=RESOURCE,
            redirect_uri=redirect,
            state=listener.state,
            nonce=nonce,
            code_challenge=challenge,
            code_challenge_method="S256",
        )
        if not pending["client"]:
            params["agent_name_hint"] = "Nous"
        elif pending["consent"]:
            params["prompt"] = "consent"
        if not webbrowser.open(AUTH + "/authorize?" + urllib.parse.urlencode(params)):
            raise RuntimeError()
        deadline = time.monotonic() + 300
        while listener.result is None and time.monotonic() < deadline:
            listener.timeout = min(2, max(0, deadline - time.monotonic()))
            listener.handle_request()
        answer = listener.result or {}
    issued = answer.get("client_id", pending["client"])
    if (
        answer.get("error")
        or not answer.get("code")
        or not issued
        or issued == "dynamic_agent_client"
        or pending["client"]
        and issued != pending["client"]
    ):
        raise ValueError()
    record = exchange(
        dict(
            grant_type="authorization_code",
            client_id=issued,
            code=answer["code"],
            code_verifier=verifier,
            redirect_uri=redirect,
            resource=RESOURCE,
        )
    )
    return remote(host, {"action": "import", "client": issued, "ticket": pending["ticket"], "record": record})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("host", help="SSH destination, for example user@server")
    parser.add_argument("--account", help="Account reference shown by Nous for a returning sign-in")
    args = parser.parse_args()
    try:
        result = connect(args.host, args.account)
    except (Exception, KeyboardInterrupt):
        sys.exit("Sign-in did not finish. Check SSH access, the Nous container and your browser, then try again.")
    if result.get("enabled"):
        print("Connected. Reload Models in Nous to choose a model.")
    else:
        print("Signed in. Plan access was not granted. Check Models in Nous.")
