"""The publishing trial runs in the same image and through the same launcher as browser_task."""

import asyncio
import base64
import gzip
import os
from pathlib import Path

import pytest

from nous.a2ui.page_checks import Document, trial
from nous.a2ui.pages import PageContent, PageError


def run(html, folder, examples=None, asks=False):
    pytest.importorskip("playwright.async_api")
    doc = Document().parse(html)
    asyncio.run(
        trial(PageContent(html, 1, doc.hashes), {"value": 42}, doc.modules, folder, examples=examples, asks=asks)
    )


def test_trial_answers_page_question_locally(tmp_path):
    run(
        """<html><body><script>
        addEventListener('message', e=>{
          const m=e.data;
          if (m.type==='init' && m.can.includes('ask')) top.postMessage({type:'ask',id:7,text:'Example?'},'*');
          if (m.type==='answer' && m.id===7 && m.ok && m.data.text==='Example answer from Nous.' && !m.data.more)
            nous.ready();
        });
        </script></body></html>""",
        tmp_path,
        asks=True,
    )


def test_browser_trial(tmp_path):
    module = base64.b64encode(gzip.compress(b"\0asm\x01\0\0\0")).decode()
    folder = Path(os.environ.get("F130_CAPTURE", tmp_path))
    run(
        f"""<html><body><h1>Offline calculation</h1><output></output>
        <script type="application/wasm+base64">{module}</script>
        <script type="module">
        nous.onData(data=>{{
          document.querySelector('output').textContent = data.value;
          if(data.value === 42) nous.ready();
        }});
        </script></body></html>""",
        folder,
    )
    for width in (390, 1254):
        image = (folder / f"{width}.png").read_bytes()
        assert int.from_bytes(image[16:20], "big") == width


@pytest.mark.parametrize("code", ["throw Error('example');", "nous.ready(); throw Error('later');"])
def test_page_script_error(code, tmp_path):
    with pytest.raises(PageError, match="script error"):
        run(f"<html><script>{code}</script></html>", tmp_path)


def test_must_report_ready(tmp_path):
    with pytest.raises(PageError, match="ten seconds"):
        run("<html><body>Still waiting</body></html>", tmp_path)


def test_invalid_module(tmp_path):
    module = base64.b64encode(b"\0asm\x01\0\0\0\xff").decode()
    with pytest.raises(PageError, match="valid module"):
        run(
            f'<html><script type="application/wasm+base64">{module}</script><script>nous.ready()</script></html>',
            tmp_path,
        )


def test_before_init_with_and_without_query_support(tmp_path):
    run(
        """<html><script>nous.query('week').catch(e=>{
        if(e instanceof Error && e.code==='unavailable') nous.ready()
    })</script></html>""",
        tmp_path,
    )
    run(
        """<html><script>nous.query('week').then(data=>{
        if(data.count===3) nous.ready()
    })</script></html>""",
        tmp_path,
        {"week": {"count": 3}},
    )
