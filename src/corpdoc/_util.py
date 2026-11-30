"""Small helpers shared by the CorpDoc modules."""

import sys

_TRUE_WORDS = {"true", "yes", "on", "1"}
_FALSE_WORDS = {"false", "no", "off", "0"}


def as_bool(value, default):
    """Read a config / frontmatter flag. Unrecognised values keep `default`."""
    if isinstance(value, bool):
        return value
    word = str(value).strip().lower()
    if word in _TRUE_WORDS:
        return True
    if word in _FALSE_WORDS:
        return False
    return default


def warn(message):
    """Print a warning on stderr. A render never fails because of a warning."""
    print(f"Warning: {message}", file=sys.stderr)


def xml_escape(text):
    """Escape text for ReportLab paragraph markup."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def to_roman(number):
    """Lower-case roman numeral for a positive whole number (4 -> "iv")."""
    number = int(number)
    if number < 1:
        return str(number)
    out = []
    for value, digit in (
        (1000, "m"),
        (900, "cm"),
        (500, "d"),
        (400, "cd"),
        (100, "c"),
        (90, "xc"),
        (50, "l"),
        (40, "xl"),
        (10, "x"),
        (9, "ix"),
        (5, "v"),
        (4, "iv"),
        (1, "i"),
    ):
        while number >= value:
            out.append(digit)
            number -= value
    return "".join(out)
