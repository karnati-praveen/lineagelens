from __future__ import annotations
"""CSV formula-injection guard shared by every CSV export route."""
CSV_FORMULA_PREFIXES = frozenset("=+-@\t\r")
def csv_safe_cell(value: object) -> str:
    """Return ``value`` as text that a spreadsheet will not execute."""
    text = "" if value is None else str(value)
    if text and text[0] in CSV_FORMULA_PREFIXES:
        return "'" + text
    return text
