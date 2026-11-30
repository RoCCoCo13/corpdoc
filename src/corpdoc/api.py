"""
Main CorpDoc API.

Usage:
    from corpdoc import CorpDoc

    # From config file
    doc = CorpDoc(config='corpdoc.yml')
    doc.render('input.md', output='output.pdf')

    # From explicit config
    doc = CorpDoc(config={
        'company': {'legal_name': 'Acme Inc.', 'tagline': 'acme | engineering'},
        'logo': {'svg': 'logo.svg', 'png': 'logo.png'},
        'footer': {'address': '...', 'fields': [...]},
    })
    doc.render('input.md', output='output.pdf')
"""

import html
import os
import re
from datetime import date
from pathlib import Path

from reportlab.lib.colors import HexColor, white
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import cm, mm
from reportlab.platypus import (
    BaseDocTemplate,
    Frame,
    NextPageTemplate,
    PageBreak,
    PageTemplate,
    Paragraph,
    Spacer,
    Table,
    TableStyle,
)
from reportlab.platypus.doctemplate import ActionFlowable
from reportlab.platypus.tableofcontents import TableOfContents

from corpdoc._util import as_bool, warn, xml_escape
from corpdoc.canvas import CorpCanvas
from corpdoc.colors import assign_roles, extract_colors_from_svg
from corpdoc.flowables import CoverPageFlowable, HRLine, guard_headings, pop_heading_run
from corpdoc.fonts import resolve_fonts, warn_unsupported
from corpdoc.i18n import t
from corpdoc.images import build_image_flowables
from corpdoc.logo import Logo
from corpdoc.mermaid import PNG_SCALE, MermaidRenderer
from corpdoc.parser import detect_language, parse_blocks, parse_frontmatter
from corpdoc.styles import build_styles

# Page margins shared by the portrait and landscape templates.
LEFT_MARGIN, RIGHT_MARGIN, TOP_MARGIN, BOTTOM_MARGIN = 2 * cm, 2 * cm, 2.2 * cm, 3.2 * cm
# ReportLab frames keep a 6 pt padding on every side.
FRAME_PADDING = 6


class RenderResult(str):
    """
    Return value of `CorpDoc.render`.

    It is the output path (a plain `str` subclass, so existing code that
    treats the result as a path keeps working) with the page counts of the
    generated PDF attached:

        total_pages: every page in the PDF.
        body_pages:  pages after cover / version history / table of contents.
        max_pages:   the body-page limit in effect, or None.
        over_limit:  True when `body_pages` exceeds `max_pages`.
    """

    def __new__(cls, path, total_pages=0, body_pages=0, max_pages=None):
        obj = super().__new__(cls, path)
        obj.total_pages = total_pages
        obj.body_pages = body_pages
        obj.max_pages = max_pages
        return obj

    @property
    def over_limit(self):
        return self.max_pages is not None and self.body_pages > self.max_pages


class _BodyStart(ActionFlowable):
    """Zero-size marker: records the page on which the document body starts."""

    def __init__(self, corp_data=None):
        ActionFlowable.__init__(self)
        self.corp_data = corp_data

    def apply(self, doc):
        doc.body_start_page = max(1, doc.page)
        if self.corp_data is not None:
            # Read by the canvas when it numbers the pages (front_numbering).
            self.corp_data["body_start_page"] = doc.body_start_page


class _RenderContext:
    """
    Everything that belongs to one `render()` call. It is passed along
    explicitly, so one CorpDoc object can render several documents at once.
    """

    def __init__(self, base_dir=None, mermaid=None):
        self.base_dir = base_dir or os.getcwd()
        self.mermaid = mermaid
        # Text that ends up in the PDF, by the font that draws it
        # ("regular", "bold", "italic", "mono"), for the missing-glyph warning.
        self.drawn = {}

    _INLINE_ROLES = (
        ("bold", re.compile(r"<b>(.*?)</b>", re.DOTALL)),
        ("italic", re.compile(r"<i>(.*?)</i>", re.DOTALL)),
        ("mono", re.compile(r"<font face=[^>]*>(.*?)</font>", re.DOTALL)),
    )

    def note(self, markup, role="regular"):
        """Record paragraph markup drawn with the `role` font."""
        if not markup:
            return
        self.note_plain(_markup_to_text(markup), role)
        for inline_role, pattern in self._INLINE_ROLES:
            for inner in pattern.findall(markup):
                self.note_plain(_markup_to_text(inner), inline_role)

    def note_plain(self, text, role="regular"):
        """Record plain text drawn with the `role` font."""
        if text:
            self.drawn.setdefault(role, []).append(str(text))


def _markup_to_text(markup):
    return html.unescape(re.sub(r"<[^>]+>", "", markup))


def _strings(value):
    """Every string inside a (nested) frontmatter value."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _strings(item)
    elif value is not None and not isinstance(value, bool):
        yield str(value)


class CorpDocTemplate(BaseDocTemplate):
    """
    BaseDocTemplate subclass with two page templates (portrait A4 and
    landscape A4) so wide tables can auto-switch orientation mid-document.
    Heading paragraphs are fed into the real TableOfContents flowable via
    ReportLab's notify mechanism.
    """

    # Leading pages without a page number (cover, version history). The TOC
    # prints the same numbers as the page footers.
    unnumbered_pages = 0
    # "roman": the pages before the body are numbered apart and the body
    # starts at page 1 (see `sections.front_numbering`).
    front_numbering = "arabic"

    def afterFlowable(self, flowable):
        if not isinstance(flowable, Paragraph):
            return
        level = {"CH1": 0, "CH2": 1, "CH3": 2}.get(flowable.style.name)
        if level is not None:
            page = self.page - self.unnumbered_pages
            body_start = getattr(self, "body_start_page", None)
            if self.front_numbering == "roman" and body_start:
                page = self.page - (body_start - 1)
            # The TOC parses each entry as paragraph markup, so the plain
            # text has to be escaped again.
            self.notify("TOCEntry", (level, xml_escape(flowable.getPlainText()), page))


class CorpDoc:
    """
    Main entry point for rendering Markdown to corporate PDF.

    Args:
        config: Either a path to a YAML config file, or a dict with the
                same structure.

    The config must contain (at minimum):
        company:
          legal_name: str
          tagline: str              # shown in header
          brand_split: int          # chars to color in accent (default: 3)
        logo:
          svg: path                 # used for color extraction
          png: path                 # used for PDF embedding
          cover_scale: float        # default: 1.0
          header_scale: float       # default: 0.45
        footer:
          address: str
          fields:                   # list of {label, value} dicts
            - label: Director
              value: Name
        defaults:
          language: "auto"|en|es|de|fr   # default: auto
          version: "1.0"
          author: str
          max_pages: int            # optional body-page limit

    Optional blocks (see docs/configuration.md):
        sections: {cover, version_history, toc}   # front pages, default true
        fonts:    {family: helvetica|dejavu|{regular: path, ...}}
        mermaid:  {enabled, timeout, puppeteer_config}
        cover, tables, colors
    """

    def __init__(self, config):
        if isinstance(config, (str, Path)):
            import yaml

            with open(config, "r", encoding="utf-8") as f:
                self.cfg = yaml.safe_load(f)
        elif isinstance(config, dict):
            self.cfg = config
        else:
            raise TypeError(f"config must be a path or a dict, not {type(config).__name__}")

        # Extract colors from SVG logo, then let any explicit `colors:` block
        # in the config override the auto-derived values on a per-key basis.
        svg_path = self.cfg.get("logo", {}).get("svg")
        if svg_path and os.path.exists(svg_path):
            raw = extract_colors_from_svg(svg_path)
            self.colors = assign_roles(raw)
        else:
            self.colors = assign_roles(["#333333"])

        explicit = self.cfg.get("colors") or {}
        if explicit:
            self.colors = {**self.colors, **explicit}

        self.logo = Logo(self.cfg)

        # Warn early if a logo was configured but nothing resolved
        logo_cfg = self.cfg.get("logo", {}) or {}
        if (logo_cfg.get("png") or logo_cfg.get("svg")) and not self.logo:
            warn(
                "logo was configured but neither PNG nor SVG could be "
                "loaded — PDF will render without logo.",
            )

        self.fonts = resolve_fonts(self.cfg)
        self.styles = build_styles(self.colors, self.fonts)

        # Set for the duration of a render() call (see MermaidRenderer).

        # Page counts of the most recent render() call.
        self.total_pages = None
        self.body_pages = None

    def render(self, md_input, output="output.pdf", base_dir=None):
        """
        Render a Markdown file or string to PDF.

        Args:
            md_input: Path to .md file, or markdown text as string.
            output: Output PDF path.
            base_dir: Directory that relative image paths are resolved
                against. Defaults to the Markdown file's directory, or to
                the current directory when `md_input` is a string.

        Returns:
            Path to the generated PDF, as a `RenderResult`: a `str` that
            also carries `total_pages`, `body_pages`, `max_pages` and
            `over_limit`. The two counts are mirrored on this object as
            `self.total_pages` / `self.body_pages`.
        """
        if os.path.exists(str(md_input)):
            md_text = Path(md_input).read_text(encoding="utf-8")
            default_base = os.path.dirname(os.path.abspath(str(md_input)))
        else:
            md_text = str(md_input)
            default_base = os.getcwd()
        ctx = _RenderContext(str(base_dir) if base_dir else default_base)

        meta, body = parse_frontmatter(md_text)
        blocks = parse_blocks(body, mono_font=self.fonts["mono"])

        lang_cfg = self.cfg.get("defaults", {}).get("language", "auto")
        lang = detect_language(body) if lang_cfg == "auto" else lang_cfg

        title = self._extract_title(meta, blocks)
        subtitle = self._extract_subtitle(meta, blocks)

        left_m, right_m, top_m, bottom_m = LEFT_MARGIN, RIGHT_MARGIN, TOP_MARGIN, BOTTOM_MARGIN
        portrait_size = A4
        landscape_size = landscape(A4)

        doc = CorpDocTemplate(
            output,
            pagesize=portrait_size,
            leftMargin=left_m,
            rightMargin=right_m,
            topMargin=top_m,
            bottomMargin=bottom_m,
            title=title,
            author=meta.get("autor", meta.get("author", "")),
            # With an embedded family, keep pages from referencing Helvetica
            # as the canvas start-up font (None = ReportLab's default).
            initialFontName=None if self.fonts["builtin"] else self.fonts["regular"],
        )

        def _make_frame(pw, ph, frame_id):
            return Frame(
                left_m,
                bottom_m,
                pw - left_m - right_m,
                ph - top_m - bottom_m,
                id=frame_id,
            )

        doc.addPageTemplates(
            [
                PageTemplate(
                    id="portrait",
                    frames=[_make_frame(*portrait_size, "portrait_frame")],
                    pagesize=portrait_size,
                ),
                PageTemplate(
                    id="landscape",
                    frames=[_make_frame(*landscape_size, "landscape_frame")],
                    pagesize=landscape_size,
                ),
            ]
        )

        sections = self._resolve_sections(meta)

        elements = []
        if sections["cover"]:
            elements.extend(self._build_cover(title, subtitle, meta, lang))
        if sections["version_history"]:
            elements.extend(self._build_version_history(meta, lang))
        if sections["toc"]:
            elements.extend(self._build_toc(lang))
        corp_data = self._build_corp_data(lang)
        # Cover and version history carry no header/footer and no page number.
        corp_data["unnumbered_pages"] = int(sections["cover"]) + int(sections["version_history"])
        doc.unnumbered_pages = corp_data["unnumbered_pages"]
        corp_data["front_numbering"] = doc.front_numbering = self._resolve_front_numbering(meta)
        corp_data["page_label"] = self._resolve_page_label(meta)

        canvases = []

        def canvas_maker(filename, pagesize=A4, **kw):
            canvases.append(CorpCanvas(filename, pagesize=pagesize, _corp=corp_data, **kw))
            return canvases[-1]

        # Rendered Mermaid diagrams are temp files that ReportLab reads
        # during build(), so they are removed only once the build is over.
        ctx.mermaid = MermaidRenderer(self.cfg)
        try:
            body = self._build_body(blocks, ctx)
            ctx.note_plain(corp_data["page_label"])
            # One warning per render for characters that would come out as
            # boxes. Frontmatter values are drawn on the cover and the version
            # history, in the regular and the bold face.
            for text in _strings(meta):
                ctx.note_plain(text, "regular")
                ctx.note_plain(text, "bold")
            warn_unsupported(ctx.drawn, self.fonts)
            if body:
                body = self._open_body_in_landscape(doc, elements, body)
                elements.append(_BodyStart(corp_data))
                # A heading never stays alone at the bottom of a page.
                elements.extend(guard_headings(body))
            if sections["toc"]:
                # The TOC is filled from the headings found while laying out
                # the body, so it needs (at least) a second pass.
                doc.multiBuild(elements, canvasmaker=canvas_maker)
            else:
                doc.build(elements, canvasmaker=canvas_maker)
        finally:
            ctx.mermaid.cleanup()

        total = canvases[-1].page_count if canvases else 0
        body_start = getattr(doc, "body_start_page", None)
        body_pages = max(0, total - body_start + 1) if body_start else 0
        result = RenderResult(output, total, body_pages, self._resolve_max_pages(meta))
        self.total_pages, self.body_pages = total, body_pages
        if result.over_limit:
            warn(
                f"document body has {body_pages} pages, more than max_pages = {result.max_pages}.",
            )
        return result

    # ─────────────────────────────────────────────────
    # Helpers
    # ─────────────────────────────────────────────────

    @staticmethod
    def _plain(xml_text):
        """Strip ReportLab XML tags to get plain text (for PDF metadata, TOC)."""
        return re.sub(r"<[^>]+>", "", xml_text)

    def _extract_title(self, meta, blocks):
        t = meta.get("titulo", meta.get("title", ""))
        if t:
            return t
        for b in blocks:
            if b["type"] == "h" and b["level"] == 1:
                return self._plain(b["text"])
        for b in blocks:
            if b["type"] == "h":
                return self._plain(b["text"])
        return "Document"

    def _extract_subtitle(self, meta, blocks):
        s = meta.get("subtitulo", meta.get("subtitle", ""))
        if s:
            return s
        if (
            len(blocks) >= 2
            and blocks[0]["type"] == "h"
            and blocks[0]["level"] == 1
            and blocks[1]["type"] == "h"
            and blocks[1]["level"] == 2
        ):
            return self._plain(blocks[1]["text"])
        return ""

    @staticmethod
    def _open_body_in_landscape(doc, front, body):
        """
        Avoid a blank page when the body opens with a landscape table.

        A landscape table starts with "switch template + page break". As the
        first thing in the body that break would leave an empty portrait
        page, so the switch is moved to where the body's first page starts:
        before the page break that ends the front pages, or, without front
        pages, by making landscape the template of the first page.
        """
        opens_wide = (
            len(body) > 2
            and isinstance(body[0], NextPageTemplate)
            and isinstance(body[1], PageBreak)
        )
        if not opens_wide:
            return body
        if not front:
            doc.pageTemplates.reverse()
            return body[2:]
        if isinstance(front[-1], PageBreak):
            front.insert(len(front) - 1, body[0])
            return body[2:]
        return body

    SECTION_KEYS = ("cover", "version_history", "toc")

    def _resolve_sections(self, meta):
        """
        Which front pages to emit. Order of precedence: frontmatter
        (`sections:` block, or the same keys at top level) > config
        `sections:` > default (all enabled).
        """
        cfg_sections = self.cfg.get("sections")
        if cfg_sections is None:
            cfg_sections = {}
        elif not isinstance(cfg_sections, dict):
            warn(
                "config 'sections' must be a mapping of cover / version_history / toc "
                f"(got {cfg_sections!r}); using the defaults.",
            )
            cfg_sections = {}
        fm_sections = meta.get("sections")
        if not isinstance(fm_sections, dict):
            fm_sections = {}

        resolved = {}
        for key in self.SECTION_KEYS:
            value = True
            for source in (cfg_sections, meta, fm_sections):
                if key in source and not isinstance(source[key], (dict, list)):
                    value = as_bool(source[key], value)
            resolved[key] = value
        return resolved

    FRONT_NUMBERING = ("arabic", "roman")

    def _resolve_front_numbering(self, meta):
        """
        How the pages before the body (the table of contents) are numbered:
        "arabic" (default, one sequence for contents and body) or "roman"
        (contents i, ii, ...; the body starts at 1). Same precedence as the
        other `sections` keys: frontmatter > config > default.
        """
        cfg_sections = self.cfg.get("sections")
        fm_sections = meta.get("sections")
        sources = (
            ("config", cfg_sections if isinstance(cfg_sections, dict) else {}),
            ("frontmatter", meta),
            ("frontmatter", fm_sections if isinstance(fm_sections, dict) else {}),
        )
        value = self.FRONT_NUMBERING[0]
        for origin, source in sources:
            raw = source.get("front_numbering")
            if raw in (None, ""):
                continue
            choice = str(raw).strip().lower()
            if choice in self.FRONT_NUMBERING:
                value = choice
            else:
                warn(
                    f"front_numbering must be one of {', '.join(self.FRONT_NUMBERING)} "
                    f"(got {raw!r} in the {origin}); value ignored.",
                )
        return value

    def _resolve_page_label(self, meta):
        """Footer page label: frontmatter `page_label` > `defaults.page_label` > none."""
        for raw in (meta.get("page_label"), (self.cfg.get("defaults") or {}).get("page_label")):
            if raw not in (None, "") and not isinstance(raw, (dict, list, bool)):
                return str(raw).strip()
        return ""

    def _resolve_max_pages(self, meta):
        """
        Body-page limit: frontmatter `max_pages` > `defaults.max_pages` > None.

        An invalid value prints a warning and is skipped, so a typo in one
        document's frontmatter does not remove the limit set in the config.
        """
        sources = (
            ("frontmatter", meta.get("max_pages")),
            ("config defaults", (self.cfg.get("defaults") or {}).get("max_pages")),
        )
        for origin, raw in sources:
            if raw in (None, ""):
                continue
            limit = self._parse_max_pages(raw)
            if limit is not None:
                return limit
            warn(
                f"max_pages must be a positive whole number (got {raw!r} in the "
                f"{origin}); value ignored.",
            )
        return None

    @staticmethod
    def _parse_max_pages(raw):
        """Return `raw` as a positive int, or None. Accepts 12, "12" and 12.0."""
        if isinstance(raw, bool):
            return None
        try:
            number = float(str(raw).strip())
        except ValueError:
            return None
        if number < 1 or number != int(number):
            return None
        return int(number)

    def _build_corp_data(self, lang):
        company = self.cfg.get("company", {})
        footer = self.cfg.get("footer", {})
        logo = self.cfg.get("logo", {})

        data = dict(self.colors)
        data["logo"] = self.logo
        data["lang"] = lang
        data["brand_split"] = company.get("brand_split", 3)
        data["tagline"] = company.get("tagline", "")
        data["tagline_prefix"] = company.get("tagline_prefix", "")
        data["company_legal"] = company.get("legal_name", "")
        data["address"] = footer.get("address", "")
        data["fields"] = footer.get("fields", [])
        data["header_scale"] = logo.get("header_scale", 0.45)
        data["fonts"] = self.fonts
        return data

    # ─────────────────────────────────────────────────
    # Page builders
    # ─────────────────────────────────────────────────

    def _build_cover(self, title, subtitle, meta, lang):
        cover_cfg = self.cfg.get("cover", {}) or {}
        style = cover_cfg.get("style", "classic")
        if style not in CoverPageFlowable.STYLES:
            warn(
                f"unknown cover.style '{style}'. "
                f"Falling back to 'classic'. Valid: {', '.join(CoverPageFlowable.STYLES)}",
            )
            style = "classic"

        return [
            CoverPageFlowable(
                title=title,
                subtitle=subtitle,
                meta=meta,
                lang=lang,
                logo=self.logo,
                cover_scale=self.cfg.get("logo", {}).get("cover_scale", 1.0),
                colors=self.colors,
                company=self.cfg.get("company", {}),
                defaults=self.cfg.get("defaults", {}),
                style=style,
                cover_cfg=cover_cfg,
                fonts=self.fonts,
            ),
            PageBreak(),
        ]

    def _build_version_history(self, meta, lang):
        els = []
        c = self.colors
        S = self.styles

        h = t(lang, "version_history_headers")
        els.append(Paragraph(t(lang, "version_history_title"), S["VerH"]))

        defaults = self.cfg.get("defaults", {})
        ver = meta.get("version", defaults.get("version", "1.0"))
        fecha = meta.get("fecha", meta.get("date", str(date.today())))
        author = meta.get("autor", meta.get("author", defaults.get("author", "")))

        data = [
            [
                Paragraph(h[0], S["THead"]),
                Paragraph(h[1], S["THead"]),
                Paragraph(h[2], S["THead"]),
                Paragraph(h[3], S["THead"]),
            ],
            [
                Paragraph(ver, S["TCell"]),
                Paragraph(str(fecha), S["TCell"]),
                Paragraph(author or "—", S["TCell"]),
                Paragraph(t(lang, "initial_version"), S["TCell"]),
            ],
        ]
        for _ in range(3):
            data.append([Paragraph("", S["TCell"])] * 4)

        avail = A4[0] - 4 * cm
        tbl = Table(
            data, colWidths=[avail * 0.12, avail * 0.18, avail * 0.25, avail * 0.45], repeatRows=1
        )

        tbl.setStyle(
            TableStyle(
                [
                    ("FONTNAME", (0, 0), (-1, -1), self.fonts["regular"]),
                    ("BACKGROUND", (0, 0), (-1, 0), HexColor(c["primary"])),
                    ("TEXTCOLOR", (0, 0), (-1, 0), white),
                    ("GRID", (0, 0), (-1, -1), 0.5, HexColor("#cccccc")),
                    ("BOX", (0, 0), (-1, -1), 1, HexColor(c["secondary"])),
                    ("TOPPADDING", (0, 0), (-1, -1), 4),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
                    ("LEFTPADDING", (0, 0), (-1, -1), 6),
                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ]
            )
        )
        els.append(tbl)
        els.append(PageBreak())
        return els

    def _build_toc(self, lang):
        c = self.colors
        S = self.styles

        toc = TableOfContents()
        if not self.fonts["builtin"]:
            # The TOC lays itself out in an internal table with its own cell font.
            toc.tableStyle = TableStyle(
                [
                    *toc.tableStyle.getCommands(),
                    ("FONTNAME", (0, 0), (-1, -1), self.fonts["regular"]),
                ]
            )
        toc.levelStyles = [
            ParagraphStyle(
                "TOCEntry1",
                fontName=self.fonts["bold"],
                fontSize=11,
                textColor=HexColor(c["primary"]),
                leftIndent=0,
                firstLineIndent=0,
                spaceBefore=2 * mm,
                spaceAfter=1 * mm,
            ),
            ParagraphStyle(
                "TOCEntry2",
                fontName=self.fonts["regular"],
                fontSize=10,
                textColor=HexColor(c["text"]),
                leftIndent=8 * mm,
                firstLineIndent=0,
                spaceAfter=0.5 * mm,
            ),
            ParagraphStyle(
                "TOCEntry3",
                fontName=self.fonts["regular"],
                fontSize=9,
                textColor=HexColor("#666666"),
                leftIndent=16 * mm,
                firstLineIndent=0,
                spaceAfter=0.5 * mm,
            ),
        ]

        # Same look as a level-1 heading, under another style name so the
        # contents page does not list itself.
        title_style = ParagraphStyle("CTocTitle", parent=S["CH1"])

        return [
            Paragraph(t(lang, "toc_title"), title_style),
            Spacer(1, 4 * mm),
            toc,
            Spacer(1, 4 * mm),
            HRLine(100, 0.5, HexColor(c["secondary"]), 2 * mm, 4 * mm),
            PageBreak(),
        ]

    def _build_body(self, blocks, ctx=None):
        ctx = ctx or _RenderContext()
        els = []
        S = self.styles
        c = self.colors

        # All diagrams are rendered up front, several at a time.
        sources = [b["content"] for b in blocks if b["type"] == "mermaid"]
        diagrams = iter(ctx.mermaid.render_all(sources) if ctx.mermaid else [None] * len(sources))

        for b in blocks:
            tp = b["type"]
            if tp == "h":
                lvl = min(b["level"], 4)
                ctx.note(b["text"], "bold")
                els.append(Paragraph(b["text"], S[f"CH{lvl}"]))
                if lvl == 1:
                    els.append(HRLine(35, 2, HexColor(c["accent"]), 0, 3 * mm))
            elif tp == "p":
                ctx.note(b["text"])
                els.append(Paragraph(b["text"], S["CBody"]))
            elif tp == "list":
                for item in b["items"]:
                    text = item["text"] if isinstance(item, dict) else item
                    ctx.note(text)
                    level = item.get("level", 0) if isinstance(item, dict) else 0
                    style = S[("CBullet", "CBullet2", "CBullet3")[max(0, min(level, 2))]]
                    ordered = isinstance(item, dict) and item.get("ordered")
                    number = item.get("number") if ordered else None
                    if number is not None:
                        text = f"{number}.  {text}"
                    elif not ordered:
                        text = f"•  {text}"
                    # else: continuation paragraph of a numbered item, no marker
                    els.append(Paragraph(text, style))
                els.append(Spacer(1, 2 * mm))
            elif tp == "table":
                for ri, row in enumerate(b["rows"]):
                    for cell in row:
                        ctx.note(cell, "bold" if ri == 0 else "regular")
                if self._needs_landscape(b["rows"]):
                    # The headings right above a wide table go with it onto
                    # the landscape page instead of ending the page before.
                    headings = pop_heading_run(els)
                    els.append(NextPageTemplate("landscape"))
                    els.append(PageBreak())
                    els.extend(headings)
                    els.extend(self._build_table(b["rows"], page_width=landscape(A4)[0]))
                    els.append(NextPageTemplate("portrait"))
                    els.append(PageBreak())
                else:
                    els.extend(self._build_table(b["rows"]))
            elif tp == "mermaid":
                png = next(diagrams)
                if png:
                    els.extend(self._build_image(png, "", ctx, scale=1 / PNG_SCALE))
                    continue
                ctx.note_plain(b["content"], "mono")
                content = xml_escape(b["content"]).replace("\n", "<br/>")
                els.append(Paragraph(f"<b>[ Diagram ]</b><br/><br/>{content}", S["CMermaid"]))
            elif tp == "code":
                ctx.note_plain(b["content"], "mono")
                content = xml_escape(b["content"])
                content = content.replace("\n", "<br/>").replace(" ", "&nbsp;")
                els.append(Paragraph(content, S["CCode"]))
            elif tp == "hr":
                els.append(HRLine(100, 0.5, HexColor(c["secondary"]), 4 * mm, 4 * mm))
            elif tp == "image":
                ctx.note_plain(b.get("alt", ""), "italic")
                els.extend(self._build_image(b["src"], b.get("alt", ""), ctx))
        return els

    def _build_image(self, src, alt, ctx, scale=1.0):
        """Block image scaled to the portrait frame, with the alt text as caption."""
        max_w = A4[0] - LEFT_MARGIN - RIGHT_MARGIN - 2 * FRAME_PADDING
        max_h = A4[1] - TOP_MARGIN - BOTTOM_MARGIN - 2 * FRAME_PADDING
        return build_image_flowables(src, alt, ctx.base_dir, max_w, max_h, self.styles, scale=scale)

    def _needs_landscape(self, rows):
        """
        A table is rendered on a landscape page when its column count
        exceeds the configured threshold (default: 8).
        """
        threshold = self.cfg.get("tables", {}).get("landscape_threshold", 8)
        return bool(rows) and len(rows[0]) >= threshold

    def _build_table(self, rows, page_width=None):
        if not rows:
            return []
        S = self.styles
        c = self.colors
        n = len(rows[0])
        wide = n > 6
        cs = S["TCellSm" if wide else "TCell"]
        hs = S["THeadSm" if wide else "THead"]

        data = [
            [Paragraph(cell, hs if ri == 0 else cs) for cell in row] for ri, row in enumerate(rows)
        ]

        pw = page_width if page_width is not None else A4[0]
        avail = pw - 4 * cm
        tbl = Table(data, colWidths=[avail / n] * n, repeatRows=1)

        style = [
            # Cells are Paragraphs, but the table still selects its own cell font.
            ("FONTNAME", (0, 0), (-1, -1), self.fonts["regular"]),
            ("BACKGROUND", (0, 0), (-1, 0), HexColor(c["primary"])),
            ("TEXTCOLOR", (0, 0), (-1, 0), white),
            ("GRID", (0, 0), (-1, -1), 0.5, HexColor("#cccccc")),
            ("BOX", (0, 0), (-1, -1), 0.8, HexColor(c["secondary"])),
            ("TOPPADDING", (0, 0), (-1, -1), 3),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
            ("LEFTPADDING", (0, 0), (-1, -1), 4),
            ("RIGHTPADDING", (0, 0), (-1, -1), 4),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ]
        for i in range(1, len(data)):
            if i % 2 == 0:
                style.append(("BACKGROUND", (0, i), (-1, i), HexColor(c["lighter"])))
        tbl.setStyle(TableStyle(style))
        return [Spacer(1, 2 * mm), tbl, Spacer(1, 3 * mm)]
