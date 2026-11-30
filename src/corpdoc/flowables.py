"""
Custom ReportLab Flowables for CorpDoc.

Provides:
- HRLine: horizontal rule with width percentage
- HeadingGuard / guard_headings: keep a heading with the block that follows it
- CoverPageFlowable: full cover page with pluggable styles.

Cover styles
------------
The cover is selected per-document via `cover.style` in corpdoc.yml. The
following styles ship out of the box:

- `classic`   — Logo centered top, accent band on the bottom 40% with the
                title and subtitle in white. (Default.)
- `minimal`   — Logo small, top-left. Title large and centered, with a thin
                accent rule underneath. Everything in primary color on a
                clean white page.
- `bold-band` — Pastel-tinted primary background covers the full page. The
                logo sits on a white card (so the wordmark stays readable
                regardless of which colors the logo uses); title + subtitle
                in primary stack centered below it.
- `split`     — Top half filled with a pastel-tinted primary (logo on a
                white card), bottom half white with the title in primary.
                Corporate-modern look popular in consulting decks.

Edge-to-edge color blocks overshoot the frame's drawing area on every side
(see `EDGE_OVERSHOOT`) so default Frame padding can never produce a thin
white strip along the page edge.
"""

from datetime import date

from reportlab.lib.colors import HexColor, white
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import cm, mm
from reportlab.platypus import (
    CondPageBreak,
    Flowable,
    KeepTogether,
    PageBreak,
    Paragraph,
    Spacer,
    Table,
)
from reportlab.platypus.doctemplate import ActionFlowable

from corpdoc.colors import lighten
from corpdoc.fonts import BUILTIN_FONTS


class HRLine(Flowable):
    """Horizontal rule with width as a percentage of available width."""

    def __init__(self, width_pct=100, thickness=1, color=None, space_before=0, space_after=0):
        Flowable.__init__(self)
        self.wpct = width_pct / 100
        self.thickness = thickness
        self.color = color if color is not None else HexColor("#333333")
        self.spaceBefore = space_before
        self.spaceAfter = space_after

    def wrap(self, aW, aH):
        self._w = aW * self.wpct
        return (self._w, self.thickness + self.spaceBefore + self.spaceAfter)

    def draw(self):
        self.canv.setStrokeColor(self.color)
        self.canv.setLineWidth(self.thickness)
        y = self.spaceAfter + self.thickness / 2
        self.canv.line(0, y, self._w, y)


# Paragraph style names of the body headings (H1 to H4).
HEADING_STYLES = ("CH1", "CH2", "CH3", "CH4")


def _is_heading(flowable):
    style = getattr(flowable, "style", None)
    return isinstance(flowable, Paragraph) and getattr(style, "name", None) in HEADING_STYLES


class HeadingGuard(CondPageBreak):
    """
    Zero-size flowable placed before a run of headings. It breaks the page
    unless the run and the start of the block after it fit in what is left
    of the page, so a heading never ends a page on its own.

    "The start of the block" is: the header and first row of a table, up to
    three lines of a paragraph, a whole figure (image and caption), and at
    most 40 mm of anything else.
    """

    # The frame must treat the guard as not being there: the space between
    # the previous block and the heading collapses as usual, and a heading
    # at the top of a page still starts at the top.
    _ZEROSIZE = True
    _SPACETRANSFER = True

    MAX_OTHER = 40 * mm
    PARAGRAPH_LINES = 3
    TABLE_ROWS = 2

    def __init__(self, run, following=None):
        CondPageBreak.__init__(self, 0)
        self.run = list(run)
        self.following = following

    def _height(self, flowable, aW):
        return flowable.wrapOn(self.canv, aW, 100000)[1]

    def _needed(self, aW):
        need = 0
        for flowable in self.run:
            need += self._height(flowable, aW)
            if not isinstance(flowable, HRLine):  # HRLine.wrap includes its spacing
                need += flowable.getSpaceBefore() + flowable.getSpaceAfter()
        nxt = self.following
        if nxt is None or isinstance(nxt, (ActionFlowable, PageBreak, CondPageBreak)):
            return need
        if isinstance(nxt, Table):
            self._height(nxt, aW)
            return need + sum(nxt._rowHeights[: self.TABLE_ROWS])
        if isinstance(nxt, Paragraph):
            lines = self.PARAGRAPH_LINES * nxt.style.leading
            return need + min(self._height(nxt, aW), lines)
        if isinstance(nxt, KeepTogether):
            return need + sum(self._height(child, aW) for child in nxt._content)
        return need + min(self._height(nxt, aW), self.MAX_OTHER)

    def wrap(self, aW, aH):
        frame = self._doctemplateAttr("frame")
        if frame is not None and getattr(frame, "_atTop", False):
            # Nothing above on this page: a break would only add a blank page.
            return 0, 0
        self.height = self._needed(aW)
        return CondPageBreak.wrap(self, aW, aH)


def pop_heading_run(flowables):
    """
    Remove and return the run of headings (with their rules and spacers) at
    the end of `flowables`, or an empty list when it does not end with one.
    """
    start = len(flowables)
    while start > 0 and (
        _is_heading(flowables[start - 1]) or isinstance(flowables[start - 1], (HRLine, Spacer))
    ):
        start -= 1
    # A run starts at a heading; leading rules and spacers belong to the text before.
    while start < len(flowables) and not _is_heading(flowables[start]):
        start += 1
    run = flowables[start:]
    del flowables[start:]
    return run


def guard_headings(flowables):
    """
    Return `flowables` with a `HeadingGuard` before each run of headings.

    A run is one or more consecutive headings together with the rules and
    spacers between and after them.
    """
    out = []
    i, n = 0, len(flowables)
    while i < n:
        if not _is_heading(flowables[i]):
            out.append(flowables[i])
            i += 1
            continue
        j = i
        while j < n and (_is_heading(flowables[j]) or isinstance(flowables[j], (HRLine, Spacer))):
            j += 1
        out.append(HeadingGuard(flowables[i:j], flowables[j] if j < n else None))
        out.extend(flowables[i:j])
        i = j
    return out


class CoverPageFlowable(Flowable):
    """
    Full-page cover. The concrete look is chosen via `style`.

    Draws relative to its containing frame (frame at (2 cm, 3.2 cm) with
    width page_w - 4 cm and height page_h - 5.4 cm), but uses negative
    offsets to paint past the frame edges when a style asks for
    edge-to-edge color (classic, bold-band, split).
    """

    # Canonical list of shipped styles. `CorpDoc.render` validates against this.
    STYLES = ("classic", "minimal", "bold-band", "split")

    # ReportLab's default Frame leaves a 6pt padding on every side, which
    # would otherwise leave a thin white strip along the bottom-left of any
    # edge-to-edge color block. Overshooting by 1 cm on every side covers the
    # padding on left/bottom and lets the rect bleed safely past the right/top
    # edge of the page.
    EDGE_OVERSHOOT = 1 * cm

    def __init__(
        self,
        title,
        subtitle,
        meta,
        lang,
        logo,
        cover_scale,
        colors,
        company,
        defaults,
        style="classic",
        cover_cfg=None,
        fonts=None,
    ):
        Flowable.__init__(self)
        self.title = title
        self.subtitle = subtitle
        self.meta = meta
        self.lang = lang
        self.logo = logo
        self.cover_scale = cover_scale
        self.C = colors
        self.company = company
        self.defaults = defaults
        self.style = style if style in self.STYLES else "classic"
        self.cover_cfg = cover_cfg or {}
        self.F = fonts or BUILTIN_FONTS

    def wrap(self, aW, aH):
        return (aW, aH)

    def draw(self):
        dispatch = {
            "classic": self._draw_classic,
            "minimal": self._draw_minimal,
            "bold-band": self._draw_bold_band,
            "split": self._draw_split,
        }
        dispatch[self.style]()

    # ─────────────────────────────────────────────────────────────
    # Shared helpers
    # ─────────────────────────────────────────────────────────────

    def _meta_line(self):
        """Return the 'vX.Y  |  YYYY-MM-DD' string, or '' if both missing."""
        ver = self.meta.get("version", self.defaults.get("version", ""))
        fecha = self.meta.get("fecha", self.meta.get("date", str(date.today())))
        parts = []
        if ver:
            parts.append(f"v{ver}")
        if fecha:
            parts.append(str(fecha))
        return "  |  ".join(parts)

    def _draw_logo(self, canv, cx, cy, max_w, on_card=False):
        """
        Draw the logo centered on (cx, cy) with max width max_w, preserving
        aspect ratio. When `on_card` is True, paint a white rounded rectangle
        behind the logo first so the wordmark stays readable on top of any
        colored background. Returns (draw_w, draw_h) actually used.
        """
        if not self.logo:
            return (0, 0)
        iw, ih = self.logo.width, self.logo.height
        if iw <= 0 or ih <= 0:
            return (0, 0)
        sc = min(max_w / iw, 1)
        dw, dh = iw * sc, ih * sc
        if on_card:
            pad_x, pad_y = 18, 14
            canv.setFillColor(white)
            canv.roundRect(
                cx - dw / 2 - pad_x,
                cy - dh / 2 - pad_y,
                dw + 2 * pad_x,
                dh + 2 * pad_y,
                10,
                fill=1,
                stroke=0,
            )
        self.logo.draw(canv, cx - dw / 2, cy - dh / 2, dw, dh)
        return (dw, dh)

    def _bleed_rect(self, canv, frame_x, frame_y, x, y, w, h):
        """
        Paint a rectangle that bleeds past the page edges by EDGE_OVERSHOOT on
        every side, regardless of where the requested rect sits inside the
        frame. Used by every edge-to-edge color block so the default frame
        padding (6 pt) never causes a thin white strip on left/bottom.

        `(x, y, w, h)` describes the rect in frame-local coordinates,
        treating (-frame_x, -frame_y) as the page's bottom-left corner.
        """
        o = self.EDGE_OVERSHOOT
        canv.rect(x - o, y - o, w + 2 * o, h + 2 * o, fill=1, stroke=0)

    def _wrap_subtitle(self, text, max_chars=60):
        """Split subtitle into 1 or 2 lines by word boundary."""
        if len(text) <= max_chars:
            return [text]
        words, line1, line2 = text.split(), [], []
        for w in words:
            if len(" ".join(line1 + [w])) <= max_chars:
                line1.append(w)
            else:
                line2.append(w)
        return [" ".join(line1), " ".join(line2)] if line2 else [" ".join(line1)]

    # ─────────────────────────────────────────────────────────────
    # Style: classic
    # ─────────────────────────────────────────────────────────────

    def _draw_classic(self):
        canv = self.canv
        page_w, page_h = A4
        accent = HexColor(self.C["accent"])

        frame_x = 2 * cm
        frame_y = 3.2 * cm

        block_h = page_h * 0.40
        block_bottom_y = -frame_y
        block_top_y = block_bottom_y + block_h

        canv.setFillColor(accent)
        self._bleed_rect(canv, frame_x, frame_y, -frame_x, block_bottom_y, page_w, block_h)

        avail_w = page_w - 4 * cm
        cx = avail_w / 2

        # Logo centered in top portion (above the accent band).
        logo_y = block_top_y + (page_h - block_h) * 0.35 - frame_y
        self._draw_logo(canv, cx, logo_y, 200 * self.cover_scale)

        # Title (white on accent band).
        title_y = block_top_y - 50
        canv.setFont(self.F["bold"], 24)
        canv.setFillColor(white)
        canv.drawCentredString(cx, title_y, self.title)

        if self.subtitle:
            canv.setFont(self.F["regular"], 13)
            canv.setFillColor(white)
            for i, ln in enumerate(self._wrap_subtitle(self.subtitle)):
                canv.drawCentredString(cx, title_y - 28 - i * 16, ln)

        meta = self._meta_line()
        if meta:
            canv.setFont(self.F["regular"], 8)
            canv.setFillColor(HexColor("#ffffffcc"))
            canv.drawCentredString(cx, block_bottom_y + 30, meta)

    # ─────────────────────────────────────────────────────────────
    # Style: minimal
    # ─────────────────────────────────────────────────────────────

    def _draw_minimal(self):
        canv = self.canv
        page_w, page_h = A4
        primary = HexColor(self.C["primary"])
        accent = HexColor(self.C["accent"])

        frame_y = 3.2 * cm
        avail_w = page_w - 4 * cm

        # Small logo top-left. Translate to frame-relative coordinates:
        # top of page is at frame_inner_top = page_h - 2.2*cm - frame_y.
        logo_top_y = page_h - 2.2 * cm - frame_y - 10
        if self.logo:
            iw, ih = self.logo.width, self.logo.height
            max_w = 100 * self.cover_scale
            sc = min(max_w / iw, 1) if iw > 0 else 1
            dw, dh = iw * sc, ih * sc
            self.logo.draw(canv, 0, logo_top_y - dh, dw, dh)

        # Title: large, centered, vertical ~60% of page.
        cx = avail_w / 2
        title_y = page_h * 0.55 - frame_y
        canv.setFont(self.F["bold"], 32)
        canv.setFillColor(primary)
        canv.drawCentredString(cx, title_y, self.title)

        # Accent rule under title.
        rule_y = title_y - 16
        canv.setStrokeColor(accent)
        canv.setLineWidth(1.5)
        canv.line(cx - 60, rule_y, cx + 60, rule_y)

        if self.subtitle:
            canv.setFont(self.F["regular"], 14)
            canv.setFillColor(HexColor("#555555"))
            for i, ln in enumerate(self._wrap_subtitle(self.subtitle)):
                canv.drawCentredString(cx, rule_y - 26 - i * 18, ln)

        meta = self._meta_line()
        if meta:
            canv.setFont(self.F["regular"], 9)
            canv.setFillColor(HexColor("#888888"))
            canv.drawCentredString(cx, -frame_y + 30, meta)

    # ─────────────────────────────────────────────────────────────
    # Style: bold-band
    # ─────────────────────────────────────────────────────────────

    def _draw_bold_band(self):
        canv = self.canv
        page_w, page_h = A4
        primary_hex = self.C["primary"]
        primary = HexColor(primary_hex)
        # Pastel tint of the primary so the cover doesn't drown the page in a
        # saturated brand color. The full-saturation primary is reserved for
        # the title text on top of the tint.
        pastel = HexColor(lighten(primary_hex, 0.78))

        frame_x = 2 * cm
        frame_y = 3.2 * cm
        avail_w = page_w - 4 * cm
        cx = avail_w / 2

        # Full page in pastel primary.
        canv.setFillColor(pastel)
        self._bleed_rect(canv, frame_x, frame_y, -frame_x, -frame_y, page_w, page_h)

        # Logo on a white card so the wordmark stays readable regardless of
        # whether its glyphs share the primary hue.
        self._draw_logo(
            canv,
            cx,
            page_h * 0.68 - frame_y,
            220 * self.cover_scale,
            on_card=True,
        )

        # Title in primary, centered. Pastel + dark primary keeps strong
        # contrast without the heaviness of white-on-saturated.
        title_y = page_h * 0.42 - frame_y
        canv.setFont(self.F["bold"], 30)
        canv.setFillColor(primary)
        canv.drawCentredString(cx, title_y, self.title)

        if self.subtitle:
            canv.setFont(self.F["regular"], 14)
            canv.setFillColor(HexColor(lighten(primary_hex, 0.15)))
            for i, ln in enumerate(self._wrap_subtitle(self.subtitle)):
                canv.drawCentredString(cx, title_y - 32 - i * 18, ln)

        meta = self._meta_line()
        if meta:
            canv.setFont(self.F["regular"], 9)
            canv.setFillColor(HexColor(lighten(primary_hex, 0.25)))
            canv.drawCentredString(cx, -frame_y + 30, meta)

    # ─────────────────────────────────────────────────────────────
    # Style: split
    # ─────────────────────────────────────────────────────────────

    def _draw_split(self):
        canv = self.canv
        page_w, page_h = A4
        primary_hex = self.C["primary"]
        primary = HexColor(primary_hex)
        pastel = HexColor(lighten(primary_hex, 0.78))
        highlight = HexColor(self.C.get("highlight", self.C["accent"]))

        frame_x = 2 * cm
        frame_y = 3.2 * cm
        avail_w = page_w - 4 * cm
        cx = avail_w / 2

        # Top half filled with pastel primary.
        top_h = page_h * 0.55
        canv.setFillColor(pastel)
        # Overshoot only on left/right/top so the split line stays sharp at
        # the bottom edge of the colored half.
        o = self.EDGE_OVERSHOOT
        canv.rect(
            -frame_x - o,
            page_h - top_h - frame_y,
            page_w + 2 * o,
            top_h + o,
            fill=1,
            stroke=0,
        )

        # Thin rule at the split line. Uses highlight so the split style
        # visibly exercises the 4th color role when the palette provides one.
        split_y = page_h - top_h - frame_y
        canv.setStrokeColor(highlight)
        canv.setLineWidth(3)
        canv.line(-frame_x - o, split_y, page_w - frame_x + o, split_y)

        # Logo on a white card centered in the colored upper half.
        self._draw_logo(
            canv,
            cx,
            page_h - top_h * 0.5 - frame_y,
            200 * self.cover_scale,
            on_card=True,
        )

        # Title in primary, centered in lower (white) half.
        title_y = split_y - 60
        canv.setFont(self.F["bold"], 26)
        canv.setFillColor(primary)
        canv.drawCentredString(cx, title_y, self.title)

        if self.subtitle:
            canv.setFont(self.F["regular"], 13)
            canv.setFillColor(HexColor("#444444"))
            for i, ln in enumerate(self._wrap_subtitle(self.subtitle)):
                canv.drawCentredString(cx, title_y - 26 - i * 16, ln)

        meta = self._meta_line()
        if meta:
            canv.setFont(self.F["regular"], 9)
            canv.setFillColor(HexColor("#888888"))
            canv.drawCentredString(cx, -frame_y + 30, meta)
