"""Builds a self-contained HTML report that needs no other files."""
from __future__ import annotations

import html
from datetime import datetime, timezone
from typing import Iterable

import pandas as pd

from datacheckup.analysis import KIND_LABELS, MIN_ROWS_FOR_PATTERNS, DataQualityReport, DatasetOverview
from datacheckup.findings import SEVERITIES, Finding, number

MAX_TABLE_ROWS = 100
_SEVERITY_NOTES = {
    "fix": "Likely to give wrong results if left alone.",
    "check": "May be fine, but worth a look.",
    "info": "Useful background.",
}


def _table(headings: list[str], rows: Iterable[Iterable], empty: str) -> str:
    rows = list(rows)
    if not rows:
        return f"<p>{html.escape(empty)}</p>"
    head = "".join(f'<th scope="col">{html.escape(h)}</th>' for h in headings)
    body = "".join(
        "<tr>" + "".join(f"<td>{html.escape(str(v))}</td>" for v in row) + "</tr>"
        for row in rows[:MAX_TABLE_ROWS]
    )
    note = (
        f"<p class='meta'>Showing {MAX_TABLE_ROWS} of {len(rows):,}.</p>"
        if len(rows) > MAX_TABLE_ROWS
        else ""
    )
    return (
        f'<div class="wrap"><table><thead><tr>{head}</tr></thead>'
        f"<tbody>{body}</tbody></table></div>{note}"
    )


def _findings(findings: list[Finding]) -> str:
    sections = []
    for severity, label in SEVERITIES.items():
        items = [f for f in findings if f.severity == severity]
        if not items:
            continue
        cards = "".join(
            f"<li><strong>{html.escape(f.title)}</strong><br>{html.escape(f.detail)}"
            + (f"<br><em>What to do: {html.escape(f.action)}</em>" if f.action else "")
            + "</li>"
            for f in items
        )
        sections.append(
            f'<section class="{severity}"><h3>{label} ({len(items)})</h3>'
            f'<p class="meta">{_SEVERITY_NOTES[severity]}</p><ul>{cards}</ul></section>'
        )
    return "".join(sections)


def _number_or_dash(value: float) -> str:
    return "–" if pd.isna(value) else number(value)


def build_html_report(
    filename: str,
    overview: DatasetOverview,
    quality: DataQualityReport,
    numeric_summary: pd.DataFrame,
    top_pairs: pd.DataFrame,
    findings: list[Finding],
) -> str:
    generated = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    name = html.escape(filename)

    missing = quality.missing_by_col
    missing = missing[missing["missing_count"] > 0]
    missing_table = _table(
        ["Column", "Empty cells", "% empty"],
        ((col, f"{int(r.missing_count):,}", f"{r.missing_pct}%") for col, r in missing.iterrows()),
        "No empty cells were found.",
    )
    outlier_table = _table(
        ["Column", "Unusual values", "Lowest unusual", "Highest unusual", "Most values are between"],
        (
            (
                col,
                f"{o.count:,}",
                "–" if o.lowest is None else number(o.lowest),
                "–" if o.highest is None else number(o.highest),
                f"{number(o.usual_low)} and {number(o.usual_high)}",
            )
            for col, o in quality.outliers_by_col.items()
        ),
        "None were found by this check.",
    )
    numeric_table = _table(
        ["Column", "Values", "Average", "Middle value", "Lowest", "Highest"],
        (
            [col, *(_number_or_dash(r[key]) for key in ("count", "mean", "50%", "min", "max"))]
            for col, r in numeric_summary.iterrows()
        ),
        "There are no number columns.",
    )
    type_table = _table(
        ["Column", "Type"],
        ((col, KIND_LABELS[kind]) for col, kind in overview.kinds.items()),
        "None",
    )
    if overview.n_rows >= MIN_ROWS_FOR_PATTERNS and len(top_pairs):
        pairs = _table(
            ["Column", "Column", "Correlation"],
            top_pairs.itertuples(index=False),
            "None",
        )
        relationships = (
            "<h2>Columns that move together</h2><p class='meta'>1 or -1 is a perfect match and "
            f"0 is none. This doesn't show that one causes the other.</p>{pairs}"
        )
    else:
        relationships = ""

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>DataCheckup report: {name}</title>
<style>
body {{ font-family: -apple-system, Segoe UI, Helvetica, Arial, sans-serif; max-width: 960px;
  margin: 40px auto; padding: 0 20px; color: #13293d; line-height: 1.5; }}
h1 {{ font-size: 24px; }}
h2 {{ font-size: 18px; margin-top: 36px; border-bottom: 1px solid #c3d3ca; padding-bottom: 4px; }}
h3 {{ font-size: 15px; margin: 0; }}
.meta {{ color: #4a5f6b; font-size: 13px; margin: 4px 0; }}
.wrap {{ overflow-x: auto; }}
table {{ border-collapse: collapse; font-size: 13px; width: 100%; margin-top: 8px; }}
th, td {{ padding: 6px 10px; border-bottom: 1px solid #dbe5df; text-align: left; }}
th {{ background: #e9f1ec; }}
section {{ border-left: 4px solid #8fa79c; padding: 4px 16px; margin: 16px 0; }}
section.fix {{ border-color: #a3271a; }}
section.check {{ border-color: #e0b800; }}
li {{ margin: 10px 0; }}
</style>
</head>
<body>
<h1>Data checkup: {name}</h1>
<p class="meta">{overview.n_rows:,} rows and {overview.n_cols:,} columns. Created {generated}.</p>
<p>DataCheckup reads a table and lists what may be wrong with it. Every number here was calculated
from the file. It can't tell whether a value is true, only whether it looks unusual.</p>

<h2>What we found</h2>
{_findings(findings)}

<h2>Empty cells</h2>
{missing_table}

<h2>Unusually high or low values</h2>
<p class="meta">Values far outside the middle half of the column (more than 1.5 times its width).</p>
{outlier_table}

<h2>Number columns</h2>
{numeric_table}
{relationships}
<h2>Column types</h2>
{type_table}
</body>
</html>
"""
