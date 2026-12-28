"""Public phone handoff. The fragment stays in the browser until the user opens the app."""

import base64
import hashlib

from starlette.responses import HTMLResponse

_SCRIPT = r"""
const fragment = location.hash.slice(1);
history.replaceState(null, "", "/connect");
const fields = new URLSearchParams(fragment);
const code = fields.get("c") || "";
const name = fields.get("n") || "";
const address = location.origin;
document.getElementById("address").textContent = address;
if (/^[23456789ABCDEFGHJKMNPQRSTVWXYZ]{4}-[23456789ABCDEFGHJKMNPQRSTVWXYZ]{4}$/.test(code)
    && /^[\p{L}\p{N} _'()-]{0,60}$/u.test(name)) {
  document.getElementById("instructions").textContent = name ? "Connect as " + name + "?" : "Connect this phone?";
  document.getElementById("code").textContent = code;
  const open = document.getElementById("open");
  open.hidden = false;
  open.onclick = () => {
    location.href = "intent://connect?a=" + encodeURIComponent(address) + "&c=" + encodeURIComponent(code)
      + "&n=" + encodeURIComponent(name) + "#Intent;scheme=nouscompanion;package=us.fatykhov.nous.companion;end";
  };
}
"""
_STYLE = """
:root { color-scheme: light dark; font: 1rem/1.5 system-ui, sans-serif }
main { margin: 12vh auto 0; max-width: 26rem; padding: 1rem; overflow-wrap: anywhere }
button { font: inherit; padding: .75rem 1rem; border-radius: .5rem; border: 0; background: #14634c; color: white }
strong { display: block; font: bold 1.5rem/2 monospace; letter-spacing: .08em }
"""


def _source(text: str) -> str:
    return "'sha256-" + base64.b64encode(hashlib.sha256(text.encode()).digest()).decode() + "'"


async def connect(request):
    return HTMLResponse(
        f"""<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Connect to Nous</title><style>{_STYLE}</style>
<main><h1>Connect to Nous</h1>
<p id="instructions">Open a new pairing link from Devices in the Nous dashboard.</p>
<button id="open" hidden>Open in the Nous app</button>
<p>To connect manually, enter the address and pairing code in the app.</p>
<span id="address"></span><strong id="code"></strong></main>
<script>{_SCRIPT}</script></html>""",
        headers={
            "Content-Security-Policy": (
                "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'; "
                f"script-src {_source(_SCRIPT)}; style-src {_source(_STYLE)}"
            ),
            "Referrer-Policy": "no-referrer",
            "Cache-Control": "no-store",
        },
    )
