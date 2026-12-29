"""Publication checks for self-contained documents. Browser policy lives in page_frame."""

from __future__ import annotations

import asyncio
import base64
import gzip
import io
import json
import re
from html.parser import HTMLParser
from pathlib import Path

from .page_frame import script_hash, shell_document, shell_headers
from .pages import PageContent, PageError


class Document(HTMLParser):
    def __init__(self):
        super().__init__()
        self.roots = self.ends = 0
        self.block = None
        self.hashes = []
        self.visible = []
        self.modules = []
        self.has_data = False

    @staticmethod
    def style(css):
        if re.search(r"""@import\b|url\(\s*['"]?(?!data:|#)[^'"\s]""", css, re.I):
            raise PageError("Embed styles, fonts and pictures in the file using data URLs.")

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "html":
            self.roots += 1
        if self.roots != 1 or self.ends:
            raise PageError("Supply one complete HTML document, including <html> and </html>.")
        if any(k.startswith("on") for k in attrs):
            raise PageError("Use addEventListener inside a script instead of onclick or another event attribute.")
        if tag in {"base", "iframe", "embed", "object", "frame"} or (tag == "meta" and "http-equiv" in attrs):
            raise PageError("Keep the whole page in this document without other frames or redirects.")
        if tag == "script" and "src" in attrs:
            raise PageError("Put script code inline in the file.")
        for name in ("src", "poster", "href", "xlink:href", "action", "formaction"):
            if name in attrs and not (attrs[name] or "").lower().startswith(("data:", "#")):
                raise PageError("Embed resources using data URLs. Use nous.openLink(id) for declared links.")
        if "srcset" in attrs:
            raise PageError("Use a single embedded picture instead of srcset.")
        self.style(attrs.get("style") or "")
        if tag == "script":
            self.has_data = False
            self.block = (attrs.get("type") or "").strip().lower()
            if self.block not in {
                "",
                "text/javascript",
                "application/javascript",
                "module",
                "application/json",
                "application/wasm+base64",
            }:
                raise PageError("Choose a classic script, module, application/json or application/wasm+base64.")
        elif tag == "style":
            self.block = "style"
        for key in ("alt", "title", "aria-label", "placeholder"):
            if attrs.get(key):
                self.visible.append(attrs[key])

    def handle_endtag(self, tag):
        if tag == "html":
            self.ends += 1
        if tag == "script" and self.block in ("application/wasm+base64", "application/json") and not self.has_data:
            raise PageError("Supply data inside each JSON or WebAssembly block.")
        if tag in ("script", "style"):
            self.block = None

    def handle_data(self, text):
        self.has_data = True
        if self.block is None:
            if text.strip() and (not self.roots or self.ends):
                raise PageError("Put all content inside a single html element.")
            if text.strip():
                self.visible.append(" ".join(text.split()))
        elif self.block == "style":
            self.style(text)
        elif self.block == "application/wasm+base64":
            try:
                data = base64.b64decode("".join(text.split()), validate=True)
                if data.startswith(b"\x1f\x8b"):
                    with gzip.GzipFile(fileobj=io.BytesIO(data)) as stream:
                        data = stream.read(20_000_001)
                if not data.startswith(b"\0asm\x01\0\0\0") or len(data) > 20_000_000:
                    raise ValueError
            except (OSError, ValueError, EOFError):
                raise PageError("Supply a valid base64 WebAssembly module, plain or gzip.") from None
            self.modules.append(base64.b64encode(data).decode())
        elif self.block == "application/json":
            try:
                json.loads(text)
            except ValueError:
                raise PageError("Supply valid JSON in application/json blocks.") from None
        else:
            if re.search(r"\beval\s*\(|\bnew\s+Function\s*\(", text):
                raise PageError("Use ordinary script functions. eval and new Function are disabled.")
            self.hashes.append(script_hash(text))

    def parse(self, text):
        self.feed(text)
        self.close()
        if self.roots != 1 or self.ends != 1 or self.block is not None:
            raise PageError("Supply a single complete HTML document including <html> and </html>.")
        return self


def read_html(workspace, name, limit):
    try:
        root = Path(workspace).resolve()
        path = (root / name).resolve(strict=True)
        if not path.is_relative_to(root) or not path.is_file():
            raise ValueError
        with path.open("rb") as f:
            raw = f.read(limit + 1)
    except (ValueError, OSError, RuntimeError):
        raise PageError("Choose an HTML file inside the workspace.") from None
    if len(raw) > limit:
        raise PageError(f"The file is too large. Limit: {limit} bytes.")
    try:
        return raw.decode("utf-8-sig")
    except UnicodeError:
        raise PageError("Save the HTML as UTF-8.") from None


async def trial(content: PageContent, data: dict, modules: list[str], folder: Path, *, examples=None, asks=False):
    """Hand the browser three in-memory responses. No server or workspace file access."""
    from playwright.async_api import async_playwright

    from nous.browser.session import CHROMIUM_ARGS, _browser_user_launch

    origin = "https://companion.invalid/"
    url = origin + "page"
    host = """<!doctype html><style>*{margin:0;border:0}iframe{width:100%;height:100vh}</style>
    <iframe src="/shell"></iframe><script>
      const frame=document.querySelector('iframe');
      window.flags={ready:false,error:false};
      window.onmessage=e=>{
        if (e.source!==frame.contentWindow.frames[0]) return;
        if (e.data?.type==='ask' && window.asks)
          e.source.postMessage({type:'answer',id:e.data.id,ok:true,
            data:{text:'Example answer from Nous.',more:false}},'*');
        if (e.data?.type==='query' && Object.hasOwn(window.examples || {}, e.data.query))
          e.source.postMessage({type:'answer',id:e.data.id,ok:true,data:examples[e.data.query]},'*');
        if (e.data?.type==='ready') flags.ready=true;
        if (e.data?.type==='error') flags.error=true;
      };
    </script>"""
    responses = {
        origin: ({"Content-Type": "text/html"}, host),
        url: content.response(),
        origin + "shell": (shell_headers("companion.invalid/page"), shell_document("/page")),
    }

    async def serve(route):
        if route.request.url not in responses:
            await route.abort()
            return
        headers, body = responses[route.request.url]
        await route.fulfill(headers=headers, body=body)

    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, args=CHROMIUM_ARGS, **_browser_user_launch(p))
        try:
            if int(browser.version.split(".")[0]) < 156:
                raise PageError("The publishing check requires Chromium 156 or newer.")
            for width in (390, 1254):
                tab = await browser.new_page(
                    viewport={"width": width, "height": 850}, service_workers="block", accept_downloads=False
                )
                await tab.route("**/*", serve)
                errors = []
                tab.on("pageerror", lambda _: errors.append(True))
                try:
                    async with asyncio.timeout(10):
                        await tab.goto(origin)
                        await tab.evaluate(
                            """([data,examples,asks])=>{
                            window.examples=examples; window.asks=asks;
                            const can=Object.keys(examples).length?['query']:[];
                            if (asks) can.push('ask');
                            document.querySelector('iframe').contentWindow.frames[0]
                              .postMessage({type:'init',data,theme:{},...(can.length?{can}:{})},'*')}""",
                            [data, examples or {}, asks],
                        )
                        await tab.wait_for_function("flags.ready || flags.error", timeout=0)
                except TimeoutError:
                    raise PageError("Call nous.ready() within ten seconds and check for script errors.") from None
                if width == 390:
                    for module in modules:
                        if not await tab.evaluate(
                            "s=>WebAssembly.validate(Uint8Array.from(atob(s), c=>c.charCodeAt(0)))", module
                        ):
                            raise PageError("The WebAssembly data block is not a valid module.")
                await tab.screenshot(path=folder / f"{width}.png")
                if errors or await tab.evaluate("flags.error"):
                    raise PageError(f"Fix the page script error at {width} px before publishing.")
                await tab.close()
        finally:
            await browser.close()
