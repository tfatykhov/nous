"""tables_to_lists: tables become lists, everything else stays as written."""

import time

import pytest

from nous.tables_to_lists import tables_to_lists

T = "| Name | Age |\n|------|-----|\n| Ann | 30 |\n| Bob | 25 |"


def test_ordinary_table():
    assert tables_to_lists(T) == "**Name — Age**\n- Ann — 30\n- Bob — 25"


def test_alignment_colons():
    assert tables_to_lists("| a | b |\n|:--|--:|\n| 1 | 2 |") == "**a — b**\n- 1 — 2"
    assert tables_to_lists("a | b\n:-: | -\n1 | 2") == "**a — b**\n- 1 — 2"


def test_empty_cells():
    assert tables_to_lists("| a | b | c |\n|-|-|-|\n| 1 |  | 3 |\n|  |  |  |") == "**a — b — c**\n- 1 — – — 3"
    assert tables_to_lists("| | A | B |\n|-|-|-|\n| x | 1 | |") == "**– — A — B**\n- x — 1 — –"


def test_a_row_shorter_or_longer_than_the_header():
    assert tables_to_lists("| a | b |\n|-|-|\n| 1 |\n|  | 2 | 3 |") == "**a — b**\n- 1\n- – — 2 — 3"


def test_an_empty_header_leaves_no_line():
    assert tables_to_lists("Costs:\n| | |\n|---|---|\n| Rent | 900 |") == "Costs:\n- Rent — 900"


def test_escaped_pipe():
    assert tables_to_lists("| a | b |\n|---|---|\n| x \\| y | z |") == "**a — b**\n- x | y — z"


def test_one_column():
    assert tables_to_lists("| a |\n|---|\n| 1 |\n| 2 |") == "**a**\n- 1\n- 2"


def test_table_after_paragraph_and_text_after():
    out = tables_to_lists("Intro **bold** [l](http://x)\n" + T + "\n\n# Head\n- item")
    assert out == "Intro **bold** [l](http://x)\n**Name — Age**\n- Ann — 30\n- Bob — 25\n\n# Head\n- item"


def test_two_tables():
    out = tables_to_lists(T + "\n\ntext\n\n| x |\n|---|\n| 1 |")
    assert out == "**Name — Age**\n- Ann — 30\n- Bob — 25\n\ntext\n\n**x**\n- 1"


def test_table_in_code_block_unchanged():
    s = "```\n" + T + "\n```\n" + T
    assert tables_to_lists(s) == "```\n" + T + "\n```\n**Name — Age**\n- Ann — 30\n- Bob — 25"


def test_a_fence_line_with_a_further_backtick_is_text():
    assert tables_to_lists("```npm i```\n" + T) == "```npm i```\n**Name — Age**\n- Ann — 30\n- Bob — 25"
    s = "````md\n" + T + "\n````"  # four backticks are one fence
    assert tables_to_lists(s) == s


def test_unclosed_code_block_unchanged():
    s = "text\n```py\n" + T
    assert tables_to_lists(s) == s


@pytest.mark.parametrize("s", ["no table", "a | b in prose\nnext line", "", "```\ncode\n```\n- x", "# H\n\n**b**"])
def test_no_table_returned_as_is(s):
    assert tables_to_lists(s) == s


def test_half_written_table_at_each_character():
    for n in range(len(T) + 1):
        assert "|------|-----|" not in tables_to_lists(T[:n])  # a complete separator row is never shown


def test_half_written_stages():
    assert tables_to_lists("| Name | Age |") == "| Name | Age |"  # header alone is plain text
    assert tables_to_lists("| Name | Age |\n") == "| Name | Age |\n"
    assert tables_to_lists("| Name | Age |\n|---|") == "| Name | Age |\n|---|"  # separator not complete
    assert tables_to_lists("| Name | Age |\n|---|---|") == "**Name — Age**"
    assert tables_to_lists("| Name | Age |\n|---|---|\n| Ann") == "**Name — Age**\n- Ann"  # a row grows like text
    assert tables_to_lists("| Name | Age |\n|---|---|\n| Ann | 3") == "**Name — Age**\n- Ann — 3"
    assert tables_to_lists("| Name | Age |\n|---|---|\n| Ann | 30 |") == "**Name — Age**\n- Ann — 30"
    assert tables_to_lists("| Name | Age |\n|---|---|\n| Ann | 30 |\n") == "**Name — Age**\n- Ann — 30\n"


def test_a_last_row_without_a_closing_pipe_is_kept():
    assert tables_to_lists("Name | Age\n---|---\nAnn | 30\nBo | 7") == "**Name — Age**\n- Ann — 30\n- Bo — 7"
    assert tables_to_lists("| Name | Age |\n|---|---|\n| Ann | 30") == "**Name — Age**\n- Ann — 30"


def test_a_header_that_is_bold_already_stays_bold_once():
    assert tables_to_lists("| **Name** | Age |\n|---|---|\n| **Ann** | 30 |") == "**Name — Age**\n- **Ann** — 30"


def test_words_of_a_header_do_not_run_together():
    assert tables_to_lists("| x**y | **a b** |\n|---|---|\n| 1 | 2 |") == "**x y — a b**\n- 1 — 2"


def test_long_text_is_fast():
    for s in (
        "|" * 50_000,
        "| a " * 12_500,
        "\\|" * 25_000,
        "a|b\n" * 12_500,
        ("| a |\n|---|\n| " + "x" * 90 + " |\n") * 400,
    ):
        t = time.perf_counter()
        tables_to_lists(s)
        assert time.perf_counter() - t < 5
