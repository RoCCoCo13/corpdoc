"""
Loading SVG files as ReportLab drawings.

CorpDoc sizes pictures with one convention: one pixel is one point. That is
what ReportLab does for bitmaps, and what SVGs got from svglib 1.x. svglib 2
follows CSS instead (one pixel is 0.75 pt), which would draw every SVG sized
in pixels a quarter smaller. `load_svg` scales those back, so an SVG keeps
the size it always had and matches a bitmap of the same pixel size.

SVGs sized in physical units (mm, cm, in, pt, pc) keep their real size.
"""

import re

from svglib.svglib import svg2rlg

# CSS reference pixel -> point, as applied by svglib 2.
_PX_TO_PT = 0.75

_PHYSICAL_UNITS = {"mm", "cm", "in", "pt", "pc", "q"}
_SVG_TAG_RE = re.compile(r"<svg\b[^>]*>", re.IGNORECASE | re.DOTALL)
_WIDTH_RE = re.compile(r"""\bwidth\s*=\s*["']\s*[-+0-9.eE]+\s*([a-zA-Z%]*)\s*["']""")


def _sized_in_pixels(path):
    """False when the root <svg> states its width in a physical unit."""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            head = f.read(65536)
    except OSError:
        return True
    tag = _SVG_TAG_RE.search(head)
    width = _WIDTH_RE.search(tag.group(0)) if tag else None
    return not (width and width.group(1).lower() in _PHYSICAL_UNITS)


def load_svg(path):
    """
    Return the SVG at `path` as a ReportLab Drawing whose `width` / `height`
    are its natural size in points (1 px = 1 pt).

    Raises ValueError when the file is not a usable SVG; svglib and lxml may
    raise their own errors for unreadable files.
    """
    drawing = svg2rlg(path)
    if drawing is None or drawing.width <= 0 or drawing.height <= 0:
        raise ValueError("not a valid SVG")
    if _sized_in_pixels(path):
        factor = 1 / _PX_TO_PT
        drawing.scale(factor, factor)
        drawing.width *= factor
        drawing.height *= factor
    return drawing
