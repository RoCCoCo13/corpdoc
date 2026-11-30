"""Tests for stranded headings, the footer page label and front-page numbering."""

import pytest
from reportlab.platypus import Paragraph, Spacer
from test_render import MINIMAL_CONFIG

from corpdoc._util import to_roman
from corpdoc.api import CorpDoc
from corpdoc.flowables import HeadingGuard, HRLine, guard_headings

pypdf = pytest.importorskip("pypdf")

NO_FRONT = {"cover": False, "version_history": False, "toc": False}
LONG_BODY = "\n\n".join(f"Paragraph {i}. " + "word " * 120 for i in range(40))


def _pages(pdf):
    return [page.extract_text() for page in pypdf.PdfReader(str(pdf)).pages]


def _render(tmp_path, md, **config):
    out = tmp_path / "out.pdf"
    result = CorpDoc(config={**MINIMAL_CONFIG, **config}).render(md, output=str(out))
    return result, _pages(out)


def _filler(lines):
    return "\n\n".join(f"Filler line {i}." for i in range(lines))


def _table(rows):
    cell = "cell text " * 12
    return "| A | B |\n|---|---|\n" + "\n".join(f"| {cell} | {cell} |" for _ in range(rows))


# ── Stranded headings ──────────────────────────────────────────────────────


def test_guard_is_inserted_once_per_run_of_headings():
    doc = CorpDoc(config=MINIMAL_CONFIG)
    S = doc.styles
    h1, rule, h2 = Paragraph("One", S["CH1"]), HRLine(), Paragraph("Two", S["CH2"])
    text, h3 = Paragraph("Body", S["CBody"]), Paragraph("Three", S["CH3"])
    out = guard_headings([h1, rule, h2, text, Spacer(1, 2), h3])

    guards = [f for f in out if isinstance(f, HeadingGuard)]
    assert len(guards) == 2
    assert guards[0].run == [h1, rule, h2] and guards[0].following is text
    assert guards[1].run == [h3] and guards[1].following is None
    assert [f for f in out if not isinstance(f, HeadingGuard)] == [h1, rule, h2, text, out[-3], h3]


@pytest.mark.parametrize("after", ["table", "paragraph"])
def test_heading_is_never_the_last_thing_on_a_page(tmp_path, after):
    block, marker = (
        (_table(12), "cell text") if after == "table" else ("Following. " * 300, "Following.")
    )
    for lines in range(20, 44):
        md = f"{_filler(lines)}\n\n## Lonely heading\n\n{block}\n"
        _, pages = _render(tmp_path, md, sections=NO_FRONT)
        page = next(text for text in pages if "Lonely heading" in text)
        assert marker in page.split("Lonely heading", 1)[1], f"stranded with {lines} filler lines"


def test_heading_chain_moves_together(tmp_path):
    for lines in range(28, 44):
        md = f"{_filler(lines)}\n\n# Chapter\n\n## Section\n\n### Detail\n\n{_table(10)}\n"
        _, pages = _render(tmp_path, md, sections=NO_FRONT)
        page = next(text for text in pages if "Chapter" in text)
        assert "Section" in page and "Detail" in page and "cell text" in page


def test_heading_at_top_of_page_adds_no_blank_page(tmp_path):
    result, pages = _render(tmp_path, "# Title\n\n" + _table(60), sections=NO_FRONT)
    assert "Title" in pages[0] and "cell text" in pages[0]
    assert all(text.strip() for text in pages)
    assert result.total_pages == len(pages)


# ── Page label ─────────────────────────────────────────────────────────────


def test_no_page_label_by_default(tmp_path):
    _, pages = _render(tmp_path, "# T\n\nText.\n", sections=NO_FRONT)
    assert "Page 1 of 1" in pages[0]
    assert "·" not in pages[0]


def test_page_label_from_frontmatter(tmp_path):
    md = '---\npage_label: "Annex A"\n---\n# T\n\nText.\n'
    _, pages = _render(tmp_path, md, sections=NO_FRONT)
    assert "Annex A · Page 1 of 1" in pages[0]


def test_page_label_from_config_and_frontmatter_wins(tmp_path):
    cfg = {"defaults": {**MINIMAL_CONFIG["defaults"], "page_label": "Annex"}, "sections": NO_FRONT}
    _, pages = _render(tmp_path, "# T\n\nText.\n", **cfg)
    assert "Annex · Page 1 of 1" in pages[0]

    md = "---\npage_label: Anexo B, referencia 2\n---\n# T\n\nText.\n"
    _, pages = _render(tmp_path, md, **cfg)
    assert "Anexo B, referencia 2 · Page 1 of 1" in pages[0]


# ── Front-page numbering ───────────────────────────────────────────────────


def test_to_roman():
    assert [to_roman(n) for n in (1, 2, 3, 4, 5, 6, 9, 14, 40, 90, 400, 1994)] == [
        "i",
        "ii",
        "iii",
        "iv",
        "v",
        "vi",
        "ix",
        "xiv",
        "xl",
        "xc",
        "cd",
        "mcmxciv",
    ]


def test_default_numbering_is_one_sequence(tmp_path):
    result, pages = _render(tmp_path, "# Heading\n\n" + LONG_BODY)
    counted = result.total_pages - 2
    assert f"Page 1 of {counted}" in pages[2]  # the contents page
    assert f"Page 2 of {counted}" in pages[3]  # first body page


def test_roman_front_numbering_restarts_the_body_at_one(tmp_path):
    md = "# Heading\n\n" + LONG_BODY + "\n\n# Last chapter\n\nEnd.\n"
    result, pages = _render(tmp_path, md, sections={"front_numbering": "roman"})
    body = result.body_pages
    assert body >= 2
    assert "Page i of i" in pages[2]
    assert f"Page 1 of {body}" in pages[3]
    assert f"Page {body} of {body}" in pages[-1]
    # The contents page prints the same numbers as the body footers.
    toc = pages[2].replace("Page i of i", "")
    assert "Last chapter" in pages[-1]
    # pypdf yields each entry's page number before its title.
    assert toc.split("Heading", 1)[0].split()[-1] == "1"
    assert toc.split("Last chapter", 1)[0].split()[-1] == str(body)


def test_roman_front_numbering_from_frontmatter_and_long_contents(tmp_path):
    chapters = "\n\n".join(f"# Chapter {i}\n\nText {i}." for i in range(1, 90))
    md = "---\nsections:\n  front_numbering: roman\n---\n" + chapters
    result, pages = _render(tmp_path, md)
    front = result.total_pages - result.body_pages - 2
    assert front >= 2
    assert f"Page i of {to_roman(front)}" in pages[2]
    assert f"Page {to_roman(front)} of {to_roman(front)}" in pages[1 + front]
    assert f"Page 1 of {result.body_pages}" in pages[2 + front]


def test_roman_front_numbering_without_contents_changes_nothing(tmp_path):
    cfg = {"sections": {"toc": False, "front_numbering": "roman"}}
    result, pages = _render(tmp_path, "# T\n\nText.\n", **cfg)
    assert (result.total_pages, result.body_pages) == (3, 1)
    assert "Page 1 of 1" in pages[2]


def test_unknown_front_numbering_warns_and_keeps_default(tmp_path, capsys):
    cfg = {"sections": {"front_numbering": "greek"}}
    result, pages = _render(tmp_path, "# T\n\nText.\n", **cfg)
    assert "front_numbering" in capsys.readouterr().err
    assert f"Page 1 of {result.total_pages - 2}" in pages[2]


# ── Review fixes ──────────────────────────────────────────────────────────


def _positions(pdf, wanted):
    """Vertical position of each wanted line, as (page, y)."""
    found = {}
    for number, page in enumerate(pypdf.PdfReader(str(pdf)).pages, 1):

        def visit(text, cm, tm, font_dict, font_size, number=number):
            key = text.strip()
            if key in wanted:
                found[key] = (number, round(cm[1] * tm[4] + cm[3] * tm[5] + cm[5], 1))

        page.extract_text(visitor_text=visit)
    return found


def test_guard_does_not_change_the_space_above_headings(tmp_path, monkeypatch):
    from corpdoc import api

    md = (
        "# First\n\nIntro paragraph.\n\n## Second level\n\nText after.\n\n"
        "### Third level\n\n- item\n\n#### Fourth level\n\nMore.\n\n| A | B |\n|---|---|\n| 1 | 2 |\n\n"
        "## After table\n\nEnd.\n"
    )
    wanted = {"First", "Second level", "Third level", "Fourth level", "After table", "End."}
    config = {**MINIMAL_CONFIG, "sections": NO_FRONT}

    CorpDoc(config=config).render(md, output=str(tmp_path / "guarded.pdf"))
    monkeypatch.setattr(api, "guard_headings", lambda flowables: flowables)
    CorpDoc(config=config).render(md, output=str(tmp_path / "plain.pdf"))

    guarded = _positions(tmp_path / "guarded.pdf", wanted)
    assert set(guarded) == wanted
    assert guarded == _positions(tmp_path / "plain.pdf", wanted)


WIDE = "| " + " | ".join("ABCDEFGHI") + " |\n|" + "---|" * 9 + "\n|" + " 1 |" * 9 + "\n"


def test_heading_goes_onto_the_landscape_page_of_its_wide_table(tmp_path):
    for lines in (3, 12, 24):
        md = f"# T\n\n{_filler(lines)}\n\n## Wide heading\n\n### Sub heading\n\n{WIDE}\nEnd.\n"
        out = tmp_path / "out.pdf"
        CorpDoc(config={**MINIMAL_CONFIG, "sections": NO_FRONT}).render(md, output=str(out))

        reader = pypdf.PdfReader(str(out))
        texts = [" ".join(p.extract_text().split()) for p in reader.pages]
        (page,) = [i for i, t in enumerate(texts) if "Wide heading" in t]
        assert "Sub heading" in texts[page] and "A B C D" in texts[page], lines
        box = reader.pages[page].mediabox
        assert box.width > box.height, lines
        assert "Filler line" not in texts[page], lines


def test_body_opening_with_heading_and_wide_table_has_no_blank_page(tmp_path):
    out = tmp_path / "out.pdf"
    result = CorpDoc(config={**MINIMAL_CONFIG, "sections": NO_FRONT}).render(
        f"## Wide heading\n\n{WIDE}\nEnd.\n", output=str(out)
    )

    reader = pypdf.PdfReader(str(out))
    first = " ".join(reader.pages[0].extract_text().split())
    assert "Wide heading" in first and "A B C D" in first
    assert reader.pages[0].mediabox.width > reader.pages[0].mediabox.height
    assert result.total_pages == result.body_pages == 2
