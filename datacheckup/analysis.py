"""Core, UI-independent analysis functions for DataCheckup.

Kept separate from the web layer so they can be unit tested without
spinning up the API or frontend.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

import numpy as np
import pandas as pd

# Below this many rows, patterns such as correlation are mostly chance.
MIN_ROWS_FOR_PATTERNS = 20

KIND_LABELS = {
    "integer": "Whole number",
    "decimal": "Decimal number",
    "id": "ID or code",
    "date": "Date",
    "boolean": "Yes/No",
    "text": "Text",
    "empty": "Empty",
}
MEASURES = ("integer", "decimal")

_ID_WORDS = frozenset(
    "id ids no code sku pin pincode zip zipcode postcode postal phone mobile account index serial uuid".split()
)


# ---------- kinds of column ----------


def has_id_name(name: str) -> bool:
    """Whether a column name says it holds identifiers, e.g. order_id or PhoneNo."""
    words = re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+", str(name))
    if not words:
        return False
    last = words[-1].lower()
    return last in _ID_WORDS or (last == "number" and len(words) > 1)


def _is_row_counter(values: pd.Series) -> bool:
    return (
        len(values) >= MIN_ROWS_FOR_PATTERNS
        and values.iloc[0] in (0, 1)
        and bool((values.diff().iloc[1:] == 1).all())
    )


def column_kind(name: str, series: pd.Series) -> str:
    values = series.dropna()
    if values.empty:
        return "empty"
    if pd.api.types.is_bool_dtype(series):
        return "boolean"
    if pd.api.types.is_datetime64_any_dtype(series):
        return "date"
    if not pd.api.types.is_numeric_dtype(series):
        return "text"
    if not (np.isfinite(values).all() and (values % 1 == 0).all()):
        return "decimal"
    return "id" if has_id_name(name) or _is_row_counter(values) else "integer"


def get_kinds(df: pd.DataFrame) -> dict[str, str]:
    return {name: column_kind(name, series) for name, series in df.items()}


def _measures(df: pd.DataFrame) -> pd.DataFrame:
    """Columns worth doing arithmetic on, with infinities blanked."""
    names = [name for name, kind in get_kinds(df).items() if kind in MEASURES]
    return df[names].astype("float64").replace([np.inf, -np.inf], np.nan)


# ---------- numbers for people ----------


def percent(count: int, total: int) -> float:
    """A percentage that never rounds a real problem down to 0 or up to 100."""
    if not total or not count:
        return 0.0
    value = round(count / total * 100, 2)
    if count < total:
        value = min(value, 99.99)
    return max(value, 0.01)


def tidy(value: float) -> float:
    """Round for display without turning small numbers into zero."""
    value = float(value)
    if not np.isfinite(value) or abs(value) >= 1:
        return round(value, 3)
    return float(f"{value:.4g}")


# ---------- overview ----------


@dataclass
class DatasetOverview:
    n_rows: int
    n_cols: int
    kinds: dict[str, str]

    def columns_of(self, *kinds: str) -> list[str]:
        return [name for name, kind in self.kinds.items() if kind in kinds]

    @property
    def numeric_cols(self) -> list[str]:
        return self.columns_of(*MEASURES)

    @property
    def id_cols(self) -> list[str]:
        return self.columns_of("id")

    @property
    def datetime_cols(self) -> list[str]:
        return self.columns_of("date")

    @property
    def categorical_cols(self) -> list[str]:
        return self.columns_of("text", "boolean", "empty")


def get_overview(df: pd.DataFrame) -> DatasetOverview:
    return DatasetOverview(n_rows=len(df), n_cols=df.shape[1], kinds=get_kinds(df))


# ---------- data quality ----------


@dataclass
class Outliers:
    """Values outside 1.5x the interquartile range, and how extreme they get."""

    count: int
    lowest: float | None  # most extreme low outlier
    highest: float | None  # most extreme high outlier
    usual_low: float  # range of the values that are not outliers
    usual_high: float
    extreme_row: int  # data row, counted from 1, of the most extreme value
    is_extreme: bool  # beyond 3x the interquartile range
    is_rare: bool  # few enough to look at one by one
    apart_count: int = 0  # values cut off from all the others by a wide gap
    apart_value: float | None = None  # the furthest of them
    apart_row: int | None = None


@dataclass
class DataQualityReport:
    missing_by_col: pd.DataFrame
    duplicate_rows: int
    duplicate_pct: float
    outliers_by_col: dict[str, Outliers]
    constant_cols: list[str]
    empty_cols: list[str]
    high_cardinality_cols: list[str]
    infinite_by_col: dict[str, int] = field(default_factory=dict)
    # Too repetitive for the outlier rule; their full range is given instead.
    mostly_same: dict[str, tuple[float, float, float]] = field(default_factory=dict)
    # Zeros where every other value is well above zero: (count, typical low value).
    odd_zeros: dict[str, tuple[int, float]] = field(default_factory=dict)


def _rare_limit(n_values: int) -> float:
    """Above this many, unusual values are just how the column is spread."""
    return max(10, n_values / 100)


def _apart(series: pd.Series, edge: float, iqr: float, side: int) -> pd.Series:
    """Values past a gap wider than the middle half, walking out from the usual range."""
    steps = np.unique(series[series * side >= edge * side].to_numpy(dtype=float) * side)
    wide = np.flatnonzero(np.diff(steps) > iqr)
    if not len(wide):
        return series.iloc[:0]
    return series[series * side >= steps[wide[0] + 1]]


def _find_outliers(series: pd.Series) -> Outliers | None:
    q1, q3 = series.quantile(0.25), series.quantile(0.75)
    iqr = q3 - q1
    low, high = q1 - 1.5 * iqr, q3 + 1.5 * iqr
    mask = (series < low) | (series > high)
    if not mask.any():
        return None
    outside, usual = series[mask], series[~mask]
    distance = pd.concat([q1 - outside, outside - q3], axis=1).max(axis=1)
    lows, highs = outside[outside < low], outside[outside > high]
    apart = pd.Series(dtype=float)
    if len(usual):
        ends = [_apart(series, usual.max(), iqr, 1), _apart(series, usual.min(), iqr, -1)]
        apart = pd.concat([e for e in ends if len(e) <= _rare_limit(len(series))])
    furthest = distance.loc[apart.index].idxmax() if len(apart) else None
    return Outliers(
        is_rare=bool(mask.sum() <= _rare_limit(len(series))),
        apart_count=len(apart),
        apart_value=None if furthest is None else float(series[furthest]),
        apart_row=None if furthest is None else int(furthest) + 1,
        count=int(mask.sum()),
        lowest=float(lows.min()) if len(lows) else None,
        highest=float(highs.max()) if len(highs) else None,
        usual_low=float(usual.min()),
        usual_high=float(usual.max()),
        extreme_row=int(distance.idxmax()) + 1,
        is_extreme=bool(distance.max() > 3 * iqr),
    )


def _constant_columns(df: pd.DataFrame) -> list[str]:
    """Columns with one value throughout. A single row says nothing about that."""
    if len(df) < 2:
        return []
    return [c for c in df.columns if df[c].notna().any() and df[c].nunique(dropna=False) == 1]


def _empty_columns(df: pd.DataFrame) -> list[str]:
    return [c for c in df.columns if df[c].isna().all()]


def _looks_like_codes(series: pd.Series) -> bool:
    """Mostly unique short text without spaces, rather than names or comments."""
    values = series.dropna()
    if len(values) < MIN_ROWS_FOR_PATTERNS or values.nunique() / len(values) <= 0.9:
        return False
    return not values.astype(object).str.contains(r"\s|^\d+[:/.-]\d+").mean() > 0.1


def _odd_zeros(series: pd.Series) -> tuple[int, float] | None:
    """A few zeros in a size or price, say, usually stand for a missing value."""
    values = series.dropna()
    zeros = int((values == 0).sum())
    if len(values) < MIN_ROWS_FOR_PATTERNS or not zeros or zeros > len(values) / 100 or (values < 0).any():
        return None
    positive = values[values > 0]
    typical_low = float(positive.quantile(0.01))
    return (zeros, typical_low) if typical_low >= 0.25 * float(positive.median()) else None


def get_data_quality(df: pd.DataFrame) -> DataQualityReport:
    n_rows = len(df)
    kinds = get_kinds(df)
    missing = df.isna().sum()
    missing_by_col = pd.DataFrame(
        {"missing_count": missing, "missing_pct": [percent(n, n_rows) for n in missing]}
    ).sort_values("missing_count", ascending=False, kind="stable")
    duplicate_rows = int(df.duplicated().sum())

    outliers_by_col: dict[str, Outliers] = {}
    infinite_by_col: dict[str, int] = {}
    mostly_same: dict[str, tuple[float, float, float]] = {}
    odd_zeros: dict[str, tuple[int, float]] = {}
    for col, series in _measures(df).items():
        zeros = _odd_zeros(series)
        if zeros:
            odd_zeros[col] = zeros
        n_infinite = int(series.isna().sum() - missing[col])
        if n_infinite:
            infinite_by_col[col] = n_infinite
        series = series.dropna()
        if len(series) < 4 or series.nunique() <= 2:
            continue
        if series.quantile(0.25) == series.quantile(0.75):
            usual = float(series.mode().iloc[0])
            mostly_same[col] = (usual, float(series.min()), float(series.max()))
        else:
            found = _find_outliers(series)
            if found:
                outliers_by_col[col] = found

    return DataQualityReport(
        missing_by_col=missing_by_col,
        duplicate_rows=duplicate_rows,
        duplicate_pct=percent(duplicate_rows, n_rows),
        outliers_by_col=outliers_by_col,
        constant_cols=_constant_columns(df),
        empty_cols=_empty_columns(df),
        high_cardinality_cols=[
            c for c in df.columns if kinds[c] == "text" and _looks_like_codes(df[c])
        ],
        infinite_by_col=infinite_by_col,
        mostly_same=mostly_same,
        odd_zeros=odd_zeros,
    )


def count_repeated_ids(df: pd.DataFrame, column: str) -> int:
    """Repeats in a nearly unique ID column, beyond rows that are exact copies."""
    values = df.drop_duplicates()[column].dropna()
    repeats = int(values.duplicated().sum())
    if len(values) < MIN_ROWS_FOR_PATTERNS or repeats / len(values) > 0.05:
        return 0  # repeats are normal here, e.g. a customer id in a list of orders
    return repeats


# ---------- statistics ----------


def get_numeric_summary(df: pd.DataFrame) -> pd.DataFrame:
    numeric_df = _measures(df)
    if numeric_df.empty:
        return pd.DataFrame()
    summary = numeric_df.describe().T
    summary["skew"] = numeric_df.skew()
    summary["missing"] = df[numeric_df.columns].isna().sum()
    return summary.apply(lambda col: col.map(tidy))


def get_categorical_summary(df: pd.DataFrame, max_categories: int = 10) -> dict[str, pd.DataFrame]:
    return {
        col: _value_counts(df[col], max_categories) for col in get_overview(df).categorical_cols
    }


def _value_counts(series: pd.Series, limit: int) -> pd.DataFrame:
    """Top values under fixed column names, so no source column name can clash."""
    counts = series.value_counts(dropna=False).head(limit)
    return pd.DataFrame({"value": counts.index.astype(object), "count": counts.to_numpy()})


def get_correlations(df: pd.DataFrame) -> pd.DataFrame:
    numeric_df = _measures(df)
    if numeric_df.shape[1] < 2:
        return pd.DataFrame()
    exact = numeric_df.corr(min_periods=3)
    rounded = exact.round(3)
    # Show 1.0 only for a perfect match.
    nearly = (rounded.abs() == 1) & (exact.abs() < 1 - 1e-12)
    return rounded.mask(nearly, rounded * 0.999)


def get_top_correlated_pairs(corr: pd.DataFrame, top_n: int = 10) -> pd.DataFrame:
    if corr.empty:
        return pd.DataFrame(columns=["col_a", "col_b", "correlation"])
    first, second = np.triu_indices(len(corr), k=1)
    values = corr.to_numpy()[first, second]
    known = ~np.isnan(values)  # undefined for constant columns
    first, second, values = first[known], second[known], values[known]
    order = np.argsort(-np.abs(values), kind="stable")[:top_n]
    return pd.DataFrame(
        {
            "col_a": corr.columns[first[order]],
            "col_b": corr.columns[second[order]],
            "correlation": values[order],
        }
    )


# ---------- one column ----------


@dataclass
class ColumnProfile:
    name: str
    kind: str
    missing_count: int
    missing_pct: float
    unique_count: int
    stats: dict[str, Any] = field(default_factory=dict)
    top_values: pd.DataFrame | None = None
    infinite_count: int = 0

    @property
    def is_numeric(self) -> bool:
        return self.kind in MEASURES


def profile_column(df: pd.DataFrame, column: str) -> ColumnProfile:
    series = df[column]
    kind = column_kind(column, series)
    missing_count = int(series.isna().sum())
    stats: dict[str, Any] = {}
    top_values = None
    infinite_count = 0

    if kind in MEASURES:
        values = _measures(df[[column]])[column].dropna()
        infinite_count = len(series) - missing_count - len(values)
        if len(values):
            stats = {
                "mean": tidy(values.mean()),
                "median": tidy(values.median()),
                "std": tidy(values.std()) if len(values) > 1 else 0.0,
                "min": tidy(values.min()),
                "max": tidy(values.max()),
                "skew": tidy(values.skew()) if len(values) > 2 else 0.0,
            }
    elif kind == "date":
        stats = {"min": series.min(), "max": series.max()}
    elif kind in ("text", "boolean"):
        top_values = _value_counts(series, 15)

    return ColumnProfile(
        name=column,
        kind=kind,
        missing_count=missing_count,
        missing_pct=percent(missing_count, len(series)),
        unique_count=int(series.nunique(dropna=True)),
        stats=stats,
        top_values=top_values,
        infinite_count=infinite_count,
    )


def get_chart(df: pd.DataFrame, column: str, bins: int = 20) -> dict[str, Any] | None:
    """Bars describing one column, or None if a chart would say nothing."""
    kind = column_kind(column, df[column])
    if kind in ("empty", "id"):
        return None
    if kind == "date":
        return _date_chart(df[column].dropna())
    if kind in ("text", "boolean"):
        counts = _value_counts(df[column], 15)
        return {"axis": "category", "x": counts["value"].tolist(), "y": counts["count"].tolist(),
                "title": "Most common values"}

    values = _measures(df[[column]])[column].dropna()
    if values.empty:
        return None
    if kind == "integer" and values.nunique() <= bins:
        counts = values.value_counts().sort_index()
        return {"axis": "category", "x": [int(v) for v in counts.index], "y": counts.tolist(),
                "title": "How often each value appears"}
    if not float(values.max()) - float(values.min()) < 1e300:
        return None  # too far apart to split into bins
    try:
        if kind == "integer":
            # Every bar covers the same number of whole numbers. Otherwise evenly
            # spread values would look uneven.
            low, high = int(values.min()), int(values.max())
            width = -(-(high - low + 1) // bins)
            n_bars = -(-(high - low + 1) // width)
            heights, edges = np.histogram(values, bins=low - 0.5 + width * np.arange(n_bars + 1))
        else:
            heights, edges = np.histogram(values, bins=bins)
    except (ValueError, IndexError):  # older numpy raises IndexError
        return None  # too close together to split into bins
    centers = (edges[:-1] + edges[1:]) / 2
    return {"axis": "linear", "x": centers.tolist(), "y": heights.tolist(),
            "title": "How the values are spread"}


def _date_chart(dates: pd.Series) -> dict[str, Any]:
    days = (dates.max() - dates.min()).days
    freq, unit = ("D", "day") if days <= 60 else ("M", "month") if days <= 365 * 5 else ("Y", "year")
    if dates.dt.tz is not None:
        dates = dates.dt.tz_localize(None)
    counts = dates.dt.to_period(freq).value_counts().sort_index()
    if len(counts) and (counts.index[-1] - counts.index[0]).n < 400:
        # Show gaps as zero rather than hiding them.
        counts = counts.reindex(pd.period_range(counts.index[0], counts.index[-1], freq=freq), fill_value=0)
    counts = counts.tail(400)
    return {"axis": "category", "x": [str(p) for p in counts.index], "y": counts.tolist(),
            "title": f"Rows per {unit}"}


# ---------- cleaning ----------


def clean_dataset(
    original: pd.DataFrame,
    drop_duplicates: bool = False,
    drop_constant_cols: bool = False,
    typed: pd.DataFrame | None = None,
) -> pd.DataFrame:
    """Return the original without unwanted rows and columns; values never change.

    What counts as a duplicate or constant is decided on the typed frame, so the
    result always matches what the report says.
    """
    typed = original if typed is None else typed
    rows = ~typed.duplicated() if drop_duplicates else pd.Series(True, index=typed.index)
    unwanted: set[str] = set()
    if drop_constant_cols:
        unwanted = {*_constant_columns(typed), *_empty_columns(typed)}
    keep = [c for c in original.columns if c not in unwanted]
    return original.loc[rows.to_numpy(), keep]
