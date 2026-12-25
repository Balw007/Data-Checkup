"""Turns computed statistics into a ranked, plain-English list of findings.

No numbers are invented here: every sentence is a template filled from values
produced by datacheckup.analysis and datacheckup.text_checks.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable

import numpy as np
import pandas as pd

from datacheckup.analysis import (
    MIN_ROWS_FOR_PATTERNS,
    DataQualityReport,
    DatasetOverview,
    Outliers,
    count_repeated_ids,
    has_id_name,
    percent,
    tidy,
)

MANY_MISSING_PCT = 5  # from this share of empty cells, a column needs fixing first
SEVERITIES = {"fix": "Fix first", "check": "Check", "info": "Good to know"}


@dataclass
class Finding:
    severity: str  # a key of SEVERITIES
    title: str
    detail: str
    action: str = ""
    columns: list[str] = field(default_factory=list)  # the columns it is about


def number(value: float) -> str:
    """Format a number for a sentence, e.g. 359,600 or 0.0004."""
    value = float(value)
    return f"{int(value):,}" if value.is_integer() else f"{tidy(value):,}"


def plural(count: int, one: str, many: str | None = None) -> str:
    return f"{count:,} {one if count == 1 else many or one + 's'}"


def name_some(names: Iterable[str], limit: int = 5) -> str:
    names = list(names)
    shown = ", ".join(names[:limit])
    return shown + (f" and {len(names) - limit} more" if len(names) > limit else "")


def _outlier_text(o: Outliers) -> str:
    ends = []
    if o.highest is not None:
        ends.append(f"The highest is {number(o.highest)}")
    if o.lowest is not None:
        ends.append(f"{'the' if ends else 'The'} lowest is {number(o.lowest)}")
    return (
        f"{' and '.join(ends)}, while most values are between {number(o.usual_low)} and "
        f"{number(o.usual_high)}. The most unusual one is in data row {o.extreme_row:,}, "
        "not counting the header or blank rows."
    )


def build_findings(
    df: pd.DataFrame,
    overview: DatasetOverview,
    quality: DataQualityReport,
    numeric_summary: pd.DataFrame,
    top_pairs: pd.DataFrame,
    extra: Iterable[Finding] = (),
) -> list[Finding]:
    """Everything worth telling the user, most important first."""
    found = list(extra)
    n_rows = overview.n_rows

    if quality.duplicate_rows:
        found.append(Finding(
            # In a list of one or two columns, equal rows are often just equal values.
            "fix" if overview.n_cols > 2 else "check",
            f"{plural(quality.duplicate_rows, 'duplicate row')}",
            f"{quality.duplicate_pct}% of rows are exact copies of an earlier row.",
            "Remove them on the Data Quality tab, unless repeats are expected.",
        ))

    if quality.empty_cols:
        found.append(Finding(
            "check",
            f"{plural(len(quality.empty_cols), 'completely empty column')}",
            f"No values in: {name_some(quality.empty_cols)}.",
            "Remove them, or check whether data was lost when the file was made.",
            columns=quality.empty_cols,
        ))

    missing = quality.missing_by_col
    missing = missing[(missing["missing_count"] > 0) & ~missing.index.isin(quality.empty_cols)]
    many = missing["missing_pct"] >= MANY_MISSING_PCT
    for severity, title, group in (
        ("fix", "Empty cells in", missing[many]),
        ("check", "A few empty cells in", missing[~many]),
    ):
        if group.empty:
            continue
        cells = [
            f"{col} ({int(row.missing_count):,} empty, {row.missing_pct}%)"
            for col, row in group.iterrows()
        ]
        found.append(Finding(
            severity,
            f"{title} {plural(len(group), 'column')}",
            f"{name_some(cells)}.",
            "Fill them in at the source if you can, and take care with totals and averages.",
            columns=list(group.index),
        ))

    for col in df.columns:
        if has_id_name(col) and overview.kinds[col] in ("id", "text"):
            repeats = count_repeated_ids(df, col)
            if repeats:
                found.append(Finding(
                    "check",
                    f"{col}: {plural(repeats, 'repeated value')}",
                    "Nearly every value in this column is different, so repeats may be mistakes.",
                    "Check that two different records don't share the same code.",
                    columns=[col],
                ))

    for col, count in quality.infinite_by_col.items():
        found.append(Finding(
            "check",
            f"{col}: {plural(count, 'infinite value')}",
            "These are left out of its statistics. They usually come from dividing by zero.",
            "Correct the calculation that produced them.",
            columns=[col],
        ))

    enough_rows = n_rows >= MIN_ROWS_FOR_PATTERNS
    for col, (count, typical_low) in quality.odd_zeros.items():
        found.append(Finding(
            "check",
            f"{col}: {plural(count, 'zero')}",
            f"Almost all other values are {number(typical_low)} or more, "
            "so a zero may mean the value is missing.",
            "Find these rows and check what the zero stands for.",
            columns=[col],
        ))

    ordinary, wide = [], []
    for col, outliers in quality.outliers_by_col.items():
        if outliers.is_extreme and outliers.is_rare:  # worth a look however small the table is
            what = "it is a typing mistake" if outliers.count == 1 else "they are typing mistakes"
            found.append(Finding(
                "check",
                f"{col}: {plural(outliers.count, 'unusual value')}",
                _outlier_text(outliers),
                f"Check whether {what} or genuinely different.",
                columns=[col],
            ))
        elif outliers.is_extreme and outliers.apart_count:
            found.append(Finding(
                "check",
                f"{col}: {plural(outliers.apart_count, 'value')} far from the rest",
                f"The furthest is {number(outliers.apart_value)}, in data row "
                f"{outliers.apart_row:,}, not counting the header or blank rows.",
                "Check whether it is a typing mistake or genuinely different.",
                columns=[col],
            ))
        elif outliers.is_extreme:
            wide.append(f"{col} ({outliers.count:,})")
        else:
            ordinary.append(f"{col} ({outliers.count:,})")
    if wide:
        found.append(Finding(
            "info",
            "Some columns have a wide spread",
            f"In {name_some(wide)}, many values lie outside the usual range, without a clear break. "
            "This is common for things like prices and incomes.",
        ))
    if enough_rows:
        if ordinary:
            found.append(Finding(
                "info",
                "Some values are a little higher or lower than usual",
                f"{name_some(ordinary)}. This is often normal.",
            ))
        for col, (usual, low, high) in quality.mostly_same.items():
            found.append(Finding(
                "check",
                f"{col}: mostly the same value",
                f"Most rows are {number(usual)}, but values run from {number(low)} to {number(high)}.",
                "Check that the few different values are right.",
                columns=[col],
            ))

    if quality.constant_cols:
        found.append(Finding(
            "info",
            f"{plural(len(quality.constant_cols), 'column')} with the same value in every row",
            f"{name_some(quality.constant_cols)}.",
            "You can remove them on the Data Quality tab if they aren't useful.",
        ))

    if enough_rows and not numeric_summary.empty:
        found.extend(_skew_findings(df, numeric_summary))
    if enough_rows:
        found.extend(_correlation_findings(df, top_pairs))

    if overview.id_cols:
        found.append(Finding(
            "info",
            "Averages are skipped for ID columns",
            f"{name_some(overview.id_cols)}: the average of an ID or code has no meaning.",
        ))

    if not any(f.severity in ("fix", "check") for f in found):
        found.append(Finding(
            "info",
            "No obvious problems found",
            "We looked for empty cells, duplicate rows, unusual values, inconsistent spelling, "
            "and numbers or dates stored as text. Other kinds of mistake are still possible.",
        ))
    if not enough_rows:
        found.append(Finding(
            "info",
            "This is a small table",
            f"With only {plural(n_rows, 'row')}, unusual values and patterns can't be judged reliably.",
        ))

    order = list(SEVERITIES)
    return sorted(found, key=lambda f: order.index(f.severity))


def _skew_findings(df: pd.DataFrame, summary: pd.DataFrame) -> list[Finding]:
    found = []
    for col, row in summary.iterrows():
        mean, median, skew = row["mean"], row["50%"], row["skew"]
        # Only when the average really is pulled noticeably that way, and it isn't a simple flag.
        pulled = (mean - median) * np.sign(skew) > 0.15 * row["std"]
        if not (abs(skew) > 1 and pulled and df[col].nunique() > 10):
            continue
        kind, direction = ("high", "up") if skew > 0 else ("low", "down")
        found.append(Finding(
            "info",
            f"{col}: the average may mislead",
            f"A few {kind} values pull the average {direction} to {number(mean)}. "
            f"The middle value is {number(median)}.",
            "Use the middle value (median) to describe a typical row.",
            columns=[col],
        ))
    return found[:3]


def _correlation_findings(df: pd.DataFrame, top_pairs: pd.DataFrame) -> list[Finding]:
    for pair in top_pairs.itertuples():
        if abs(pair.correlation) <= 0.5:
            break
        both = df[[pair.col_a, pair.col_b]].dropna()
        if len(both) < MIN_ROWS_FOR_PATTERNS or both.nunique().min() <= 2:
            continue
        strength = "strong" if abs(pair.correlation) > 0.75 else "moderate"
        together = "rise and fall together" if pair.correlation > 0 else "move in opposite directions"
        return [Finding(
            "info",
            f"{pair.col_a} and {pair.col_b} {together}",
            f"This is a {strength} link (correlation {pair.correlation}, from {len(both):,} rows). "
            "It doesn't show that one causes the other.",
        )]
    return []


def share_text(count: int, total: int) -> str:
    return f"{count:,} of {total:,} values ({percent(count, total)}%)"
