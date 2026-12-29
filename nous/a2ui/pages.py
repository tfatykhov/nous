"""Versioned HTML documents, separate from the companion's card and event data."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from urllib.parse import quote, urlsplit

from sqlalchemy import delete, select
from starlette.responses import Response

from nous.storage.models import A2uiPage, A2uiSurface

from .page_frame import page_document, page_headers, script_hash, shell_document, shell_headers, supports_page

# The shell has no scripts. Only the companion (the top window) talks to this opaque frame.
HELPER = """
(() => {
  let nextId = 0, capabilities;
  const requests = new Map();
  function rejectRequest(reject, code) {
    reject(Object.assign(new Error(code), {code}));
  }
  function start(id, request) {
    if (!capabilities.includes(request.type)) return finish({id, code: 'unavailable'});
    send(request.type, {id, ...request.fields});
  }
  function finish({id, ok, data, code}) {
    const request = requests.get(id);
    if (!request) return;
    requests.delete(id);
    clearTimeout(request.timer);
    if (ok) request.resolve(data);
    else rejectRequest(request.reject, code);
  }
  const send = (type, fields = {}) => top.postMessage({type, ...fields}, '*');
  const callbacks = new Set();
  let data, errors = 0, viewport, measured;
  function height() {
    const root = document.documentElement;
    const h = root.scrollHeight > innerHeight ? root.scrollHeight : Math.ceil(root.getBoundingClientRect().height);
    // A resized frame can itself resize 100vh content. Record that layout without asking for another resize.
    const resized = viewport !== undefined && viewport !== innerHeight;
    viewport = innerHeight;
    if (measured === h) return;
    measured = h;
    if (!resized) send('height', {height: Math.min(4000, Math.max(120, h))});
  }
  addEventListener('resize', height);
  function report(message) {
    if (errors++ < 10) send('error', {message: String(message).slice(0, 300)});
  }
  addEventListener('error', e => report(e.message || 'Page error'));
  addEventListener('unhandledrejection', e => report(e.reason));
  addEventListener('DOMContentLoaded', () => new ResizeObserver(height).observe(document.body, {box: 'border-box'}));
  addEventListener('message', e => {
    if (e.source !== top || !e.data) return;
    const m = e.data;
    if (m.type === 'answer') finish(m);
    if (m.type === 'init' && capabilities === undefined) {
      capabilities = Array.isArray(m.can) ? m.can : [];
      for (const [id, request] of requests) start(id, request);
    }
    if (m.type === 'ping') send('pong');
    if (m.type === 'init' || m.type === 'theme') {
      for (const [name, value] of Object.entries(m.theme || {})) {
        if (name.startsWith('--')) document.documentElement.style.setProperty(name, value);
      }
    }
    if (m.type === 'init' || m.type === 'data') {
      data = m.data;
      for (const f of callbacks) f(data);
    }
    if (m.type === 'visible') document.documentElement.dataset.visible = String(m.visible);
  });
  function request(type, fields) {
    return new Promise((resolve, reject) => {
      const id = nextId++;
      const timer = type === 'query' ? setTimeout(() => finish({id, code: 'timeout'}), 30000) : undefined;
      const entry = {type, fields, resolve, reject, timer};
      requests.set(id, entry);
      if (capabilities !== undefined) start(id, entry);
    });
  }
  window.nous = Object.freeze({
    onData(f) { callbacks.add(f); if (data !== undefined) f(data); return () => callbacks.delete(f); },
    query(query, inputs = {}) { return request('query', {query, inputs}); },
    ask(text) {
      if (capabilities && !capabilities.includes('ask')) return request('ask', {});
      if (!navigator.userActivation?.isActive || typeof text !== 'string')
        return Promise.reject(Object.assign(new Error('refused'), {code:'refused'}));
      return request('ask', {text: text.replace(/\\r\\n?/g, '\\n')});
    },
    ready() { send('ready'); height(); },
    openLink(id) { if (typeof id === 'string') send('link', {id}); }
  });
})();
"""


class PageError(ValueError):
    """Only fixed, user-facing explanations may cross the tool boundary."""


class PageClosed(PageError):
    """The original page closed during a replacement."""


def validate_links(links: list) -> None:
    if not isinstance(links, list) or len(links) > 10:
        raise PageError("Give at most ten HTTPS links.")
    ids = set()
    for link in links:
        if (
            not isinstance(link, dict)
            or set(link) != {"id", "label", "url"}
            or not all(isinstance(v, str) and v.strip() for v in link.values())
        ):
            raise PageError("Each link needs an id, label and HTTPS url.")
        url = link["url"]
        try:
            parts = urlsplit(url)
            valid = parts.hostname and parts.username is None and parts.port != 0
        except ValueError:
            valid = False
        if not valid or not url.startswith("https://") or "\\" in url or any(c.isspace() or ord(c) < 32 for c in url):
            raise PageError("Give a complete HTTPS link without credentials.")
        if link["id"] in ids:
            raise PageError("Give every link a different id.")
        ids.add(link["id"])


@dataclass(frozen=True, repr=False)
class PageContent:
    html: str
    version: int
    hashes: list[str]
    previous: str | None = None

    @property
    def digest(self):
        return hashlib.sha256(self.html.encode()).hexdigest()

    def response(self):
        return page_headers([script_hash(HELPER), *self.hashes]), page_document(f"<script>{HELPER}</script>{self.html}")

    async def save(self, session, agent, sid):
        session.add(
            A2uiPage(
                surface_id=sid,
                agent_id=agent,
                version=self.version,
                html=self.html,
                sha256=self.digest,
                script_hashes=self.hashes,
                size_bytes=len(self.html.encode()),
            )
        )
        if self.version > 3:
            await session.execute(
                delete(A2uiPage).where(
                    A2uiPage.surface_id == sid, A2uiPage.agent_id == agent, A2uiPage.version <= self.version - 3
                )
            )


async def read_version(service, sid, version, *, kind="page"):
    a, p = A2uiSurface, A2uiPage
    agent = service._settings.agent_id
    async with service._db.session() as session:
        return await session.scalar(
            select(p)
            .join(a)
            .where(
                a.surface_id == sid,
                a.agent_id == agent,
                a.status == "live",
                a.kind == kind,
                p.agent_id == agent,
                p.version == version,
            )
        )


async def page_response(service, request):
    sid, version = request.path_params["surface_id"], request.path_params["version"]
    if not service._settings.a2ui_page_cards_enabled or not 0 < version < 2**31:
        return Response(status_code=404)
    row = await read_version(service, sid, version)
    if row is None or not service._settings.a2ui_page_cards_enabled:
        return Response(status_code=404)
    headers, body = PageContent(row.html, version, row.script_hashes).response()
    key = [row.sha256, script_hash(HELPER), headers]
    if not supports_page(request.headers.get("user-agent")):
        headers, body = {"Content-Type": "text/plain; charset=utf-8"}, "Open this in Chrome or Edge"
    elif request.url.path.endswith("/shell"):
        # TLS may end at the login proxy. Both addresses inherit the browser's scheme.
        host = request.url.netloc
        if not re.fullmatch(r"(?:[a-zA-Z0-9.-]+|\[[a-fA-F0-9:]+\])(?::[0-9]+)?", host):
            return Response(status_code=404)
        path = quote(request.url.path.removesuffix("/shell"), safe="/")
        headers, body = shell_headers(host + path), shell_document(path)
    key.extend([headers, hashlib.sha256(body.encode()).hexdigest()])
    tag = '"' + hashlib.sha256(json.dumps(key, sort_keys=True).encode()).hexdigest() + '"'
    headers.update({"Cache-Control": "private, no-cache", "ETag": tag, "Vary": "User-Agent"})
    if tag in [v.strip() for v in request.headers.get("if-none-match", "").split(",")]:
        return Response(status_code=304, headers=headers)
    return Response(body, headers=headers)
