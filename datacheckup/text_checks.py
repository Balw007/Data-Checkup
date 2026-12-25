"""Finds the everyday spreadsheet problems hiding inside text columns."""
from __future__ import annotations

import re
from collections import Counter

import pandas as pd

from datacheckup.analysis import get_kinds, has_id_name
from datacheckup.file_readers import EMPTY_MARKERS, MAX_PATTERN_CHARS
from datacheckup.findings import Finding, name_some, plural, share_text

MOSTLY = 0.8  # share of values that must fit before the rest are called exceptions
_CURRENCY = r"(?:[₹$€£¥]|rs\.?|inr|usd|eur|gbp)"
_NUMBER_AS_TEXT = re.compile(
    rf"\(?[+-]?\s*{_CURRENCY}?\s*[+-]?\d(?:[\d,]*(?:\.\d+)?|[\d.]*,\d+)\s*(?:%|{_CURRENCY})?(?:/-)?\)?",
    re.IGNORECASE,
)
_MONTH = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*"
_DATE_AS_TEXT = re.compile(
    rf"(?:\d{{4}}[-/.]\d{{1,2}}[-/.]\d{{1,2}}|\d{{1,2}}[-/.]\d{{1,2}}[-/.]\d{{2,4}}"
    rf"|\d{{1,2}}[ -]{_MONTH}[ ,-]*\d{{2,4}}|{_MONTH} \d{{1,2}},? \d{{4}})(?:[T ]\d{{1,2}}:\d{{2}}.*)?",
    re.IGNORECASE,
)
_TOTAL_WORDS = {"total", "totals", "grand total", "sub total", "subtotal", "sum"}


def _quote(values: list[str], limit: int = 4) -> str:
    return name_some([f"'{v if len(v) <= 40 else v[:39] + '…'}'" for v in values], limit)


def check_text(original: pd.DataFrame, typed: pd.DataFrame) -> list[Finding]:
    found = []
    kinds = get_kinds(typed)
    for col, kind in kinds.items():
        if kind in ("integer", "decimal", "date", "id", "boolean"):
            found += _markers_read_as_empty(col, original[col], typed[col])
        elif kind == "text":
            # Working with distinct values keeps this quick on long columns.
            counts = typed[col].value_counts(sort=False).to_dict()
            found += _numbers_as_text(col, counts) or _dates_as_text(col, counts)
            found += _possible_blanks(col, counts)
            if not has_id_name(col):
                found += _spelling_variants(col, counts)
    return found + _totals_row(typed, kinds)


def _markers_read_as_empty(col: str, original: pd.Series, typed: pd.Series) -> list[Finding]:
    hidden = original[typed.isna().to_numpy() & original.notna().to_numpy()]
    if not (hidden.dtype == object or isinstance(hidden.dtype, pd.StringDtype)):
        return []
    markers = Counter(str(v).strip() for v in hidden if str(v).strip())
    if not markers:
        return []
    return [Finding(
        "info",
        f"{col}: {plural(sum(markers.values()), 'cell')} counted as empty",
        f"They contain {_quote(list(markers))} instead of a value.",
        columns=[col],
    )]


def _split(counts: dict[str, int], pattern: re.Pattern) -> tuple[int, int, list[str]]:
    """How many values fit a pattern, how many there are, and which don't fit."""
    total = fits = 0
    exceptions = []
    for value, n in counts.items():
        text = value.strip()
        if text.lower() in EMPTY_MARKERS:
            exceptions.append(text)
            continue
        total += n
        if len(text) <= MAX_PATTERN_CHARS and pattern.fullmatch(text):
            fits += n
        else:
            exceptions.append(text)
    return fits, total, exceptions


def _numbers_as_text(col: str, counts: dict[str, int]) -> list[Finding]:
    if has_id_name(col):
        return []
    plain = [v.strip() for v in counts if v.strip().isdigit()]
    if any(len(v) > 15 or (len(v) > 1 and v[0] == "0") for v in plain):
        return []  # codes, deliberately kept as text
    fits, total, exceptions = _split(counts, _NUMBER_AS_TEXT)
    if not total or fits / total < MOSTLY:
        return []
    if exceptions:
        detail = f"{share_text(fits, total)} are numbers, but these aren't: {_quote(exceptions)}."
    else:
        detail = f"They include symbols or separators, for example {_quote(list(counts)[:2])}."
    return [Finding(
        "fix",
        f"{col}: numbers stored as text",
        f"{detail} So this column can't be added up or averaged.",
        "Remove currency signs, commas and words from these cells, then upload the file again.",
        columns=[col],
    )]


def _dates_as_text(col: str, counts: dict[str, int]) -> list[Finding]:
    fits, total, exceptions = _split(counts, _DATE_AS_TEXT)
    if not total or fits / total < MOSTLY:
        return []
    if exceptions:
        return [Finding(
            "check",
            f"{col}: some dates can't be read",
            f"{share_text(fits, total)} look like dates, but these don't: {_quote(exceptions)}.",
            "Correct those cells so that the column can be treated as dates.",
            columns=[col],
        )]
    return [Finding(
        "check",
        f"{col}: dates are unclear",
        f"Values such as {_quote(list(counts)[:2])} are mixed, impossible, or could be read as "
        "either day-first or month-first, so they were left as text.",
        "Write every date the same way, ideally as year-month-day, for example 2024-03-31.",
        columns=[col],
    )]


def _possible_blanks(col: str, counts: dict[str, int]) -> list[Finding]:
    markers = {v.strip(): n for v, n in counts.items() if v.strip().lower() in EMPTY_MARKERS}
    if not markers:
        return []
    return [Finding(
        "info",
        f"{col}: some values may mean 'empty'",
        f"{plural(sum(markers.values()), 'cell')} say {_quote(list(markers))}. "
        "They are counted as normal text.",
        "If they mean there is no value, leave those cells blank.",
        columns=[col],
    )]


def _spelling_variants(col: str, counts: dict[str, int]) -> list[Finding]:
    def simplify(value: str) -> str:
        return " ".join(value.split()).casefold()

    # Finding which simplified values repeat, before grouping any, keeps memory
    # low when a column holds a million different values.
    seen: set[int] = set()
    repeated: set[int] = set()
    for value in counts:
        key = hash(simplify(value))
        (repeated if key in seen else seen).add(key)
    if not repeated:
        return []

    groups: dict[str, list[str]] = {}
    for value in counts:
        simple = simplify(value)
        if hash(simple) in repeated:
            groups.setdefault(simple, []).append(value)
    variants = [sorted(g, key=lambda v: -counts[v]) for g in groups.values() if len(g) > 1]
    if not variants:
        return []
    variants.sort(key=lambda g: -sum(counts[v] for v in g))
    examples = "; ".join(_quote(g) for g in variants[:3])
    return [Finding(
        "fix",
        f"{col}: same value written differently",
        f"{examples}. They differ only in capitals or spaces, so they are counted separately.",
        "Choose one spelling for each and replace the others.",
        columns=[col],
    )]


def _totals_row(typed: pd.DataFrame, kinds: dict[str, str]) -> list[Finding]:
    last = typed.iloc[-1]
    words = [
        str(last[col]).strip() for col, kind in kinds.items()
        if kind == "text" and not pd.isna(last[col])
    ]
    if len(typed) < 3 or not any(w.lower().rstrip(":") in _TOTAL_WORDS for w in words):
        return []
    return [Finding(
        "fix",
        "The last row looks like a total",
        "It is being counted as an ordinary row, which distorts averages and unusual values.",
        "Delete the total row, then upload the file again.",
    )]
