"""F130: the app's check of its web view uses the rules that a page of Nous really comes with."""

import re
from pathlib import Path

import pytest

from nous.a2ui.page_frame import page_headers, shell_headers

SOURCE = (
    Path(__file__).resolve().parents[1]
    / "android/app/src/main/kotlin/us/fatykhov/nous/companion/ui/PageWeb.kt"
)


def test_the_check_uses_the_headers_of_the_server():
    if not SOURCE.is_file():
        pytest.skip("android sources not present")
    rules = dict(re.findall(r'const val (\w+_RULES) = "([^"]+)"', SOURCE.read_text(encoding="utf-8")))
    page, shell = page_headers(["HASHES"]), shell_headers("ADDRESS")
    assert rules == {
        "PAGE_RULES": page["Content-Security-Policy"],
        "SHELL_RULES": shell["Content-Security-Policy"],
    }
    # What the app asks of each document before it shows it (Served.guards).
    assert page["Connection-Allowlist"] == "()"
    assert page["Content-Security-Policy"].startswith("sandbox allow-scripts;")
    assert all("default-src 'none'" in h["Content-Security-Policy"] for h in (page, shell))
