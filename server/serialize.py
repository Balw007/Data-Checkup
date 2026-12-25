"""Converts analysis results into JSON-serializable values and safe CSV."""
from __future__ import annotations

import io
import math
import re
from dataclasses import asdict
from datetime import datetime

import numpy as np
import pandas as pd

from datacheckup.analysis import KIND_LABELS, DataQualityReport, DatasetOverview
from datacheckup.file_readers import MAX_EXACT_INT

MAX_CELL_CHARS = 200  # enough for a preview; downloads keep the full text


def clean_value(v):
    """Convert one cell to something strict JSON, and JavaScript, can represent."""
    if v is None or v is pd.NaT or v is pd.NA:
        return None
    if isinstance(v, np.generic):
        v = v.item()
    if isinstance(v, float):
        return v if math.isfinite(v) else None
    if isinstance(v, bool):
        return v
    if isinstance(v, int):
        return v if abs(v) <= MAX_EXACT_INT else str(v)
    if isinstance(v, datetime):  # includes pd.Timestamp
        return str(v).removesuffix(" 00:00:00")
    text = str(v)
    return text if len(text) <= MAX_CELL_CHARS else text[: MAX_CELL_CHARS - 1] + "…"


def df_to_records(df: pd.DataFrame, max_rows: int | None = None) -> list[dict]:
    frame = df.head(max_rows) if max_rows else df
    records = frame.to_dict(orient="records")
    return [{k: clean_value(v) for k, v in row.items()} for row in records]


def overview_to_dict(overview: DatasetOverview) -> dict:
    return {
        "n_rows": overview.n_rows,
        "n_cols": overview.n_cols,
        "types": {col: KIND_LABELS[kind] for col, kind in overview.kinds.items()},
        "numeric_cols": overview.numeric_cols,
        "id_cols": overview.id_cols,
        "categorical_cols": overview.categorical_cols,
        "datetime_cols": overview.datetime_cols,
    }


def quality_to_dict(quality: DataQualityReport) -> dict:
    return {
        "missing_by_col": [
            {"column": col, "missing_count": int(row.missing_count), "missing_pct": row.missing_pct}
            for col, row in quality.missing_by_col.iterrows()
        ],
        "duplicate_rows": quality.duplicate_rows,
        "duplicate_pct": quality.duplicate_pct,
        "outliers": [{"column": col, **asdict(o)} for col, o in quality.outliers_by_col.items()],
        "mostly_same": [
            {"column": col, "usual": usual, "lowest": low, "highest": high}
            for col, (usual, low, high) in quality.mostly_same.items()
        ],
        "constant_cols": quality.constant_cols,
        "empty_cols": quality.empty_cols,
        "high_cardinality_cols": quality.high_cardinality_cols,
        "infinite_by_col": quality.infinite_by_col,
    }


def numeric_summary_to_dict(summary: pd.DataFrame) -> list[dict]:
    if summary.empty:
        return []
    return df_to_records(summary.rename_axis("column").reset_index())


def categorical_summary_to_dict(summaries: dict[str, pd.DataFrame]) -> dict[str, list[dict]]:
    return {col: df_to_records(counts) for col, counts in summaries.items()}


def correlations_to_dict(corr: pd.DataFrame) -> dict:
    if corr.empty:
        return {"columns": [], "matrix": []}
    return {
        "columns": corr.columns.tolist(),
        "matrix": [[clean_value(v) for v in row] for row in corr.values.tolist()],
    }


# What a spreadsheet would run as a formula. Ordinary text that merely starts
# with + or -, such as phone numbers and "- note", is left alone.
_FORMULA = re.compile(r"\s*(?:[=@]|[+-].*[(|!])", re.DOTALL)


def _defuse(value):
    return f"'{value}" if isinstance(value, str) and _FORMULA.match(value) else value


def to_safe_csv(df: pd.DataFrame) -> bytes:
    """A CSV file in which no cell or header can run as a spreadsheet formula."""
    safe = {}
    for name, series in df.items():
        if series.dtype == object or isinstance(series.dtype, pd.StringDtype):
            # Not series.map, which would write 3 as 3.0 in columns with blanks.
            series = pd.Series([_defuse(v) for v in series], index=series.index, dtype=object)
        safe[_defuse(name)] = series
    out = io.BytesIO()
    # The marker that utf-8-sig adds makes Excel read accented letters correctly.
    pd.DataFrame(safe, index=df.index).to_csv(
        out, index=False, lineterminator="\r\n", encoding="utf-8-sig"
    )
    return out.getvalue()
