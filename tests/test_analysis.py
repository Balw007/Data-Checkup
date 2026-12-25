"""Exact, hand-worked expectations for every statistic shown to users."""
import numpy as np
import pandas as pd
import pytest

from datacheckup.analysis import (
    clean_dataset,
    column_kind,
    count_repeated_ids,
    get_categorical_summary,
    get_chart,
    get_correlations,
    get_data_quality,
    get_numeric_summary,
    get_overview,
    get_top_correlated_pairs,
    has_id_name,
    percent,
    profile_column,
    tidy,
)

# 1..9 has quartiles 3 and 7, so the outlier fences are -3 and 13.
BASE = [1, 2, 3, 4, 5, 6, 7, 8, 9]


def outliers(values):
    return get_data_quality(pd.DataFrame({"v": values})).outliers_by_col.get("v")


def test_no_outliers_inside_the_fences():
    assert outliers(BASE) is None


def test_high_outlier():
    # 1..9 plus 14: quartiles 3.25 and 7.75, fences -3.5 and 14.5, so 14 is ordinary.
    assert outliers(BASE + [14]) is None
    found = outliers(BASE + [15])
    assert (found.count, found.lowest, found.highest) == (1, None, 15)
    assert (found.usual_low, found.usual_high) == (1, 9)
    assert found.extreme_row == 10
    assert not found.is_extreme  # the far fence is 7.75 + 3 x 4.5 = 21.25


def test_low_outlier_just_past_the_fence():
    assert outliers([-4] + BASE) is None
    assert outliers([-5] + BASE).lowest == -5


def test_low_and_extreme_outliers():
    found = outliers([-100] + BASE)
    assert (found.count, found.lowest, found.highest) == (1, -100, None)
    assert found.extreme_row == 1
    assert found.is_extreme


def test_repetitive_column_is_reported_not_called_clean():
    quality = get_data_quality(pd.DataFrame({"v": [10] * 50 + [1_000_000, 30]}))
    assert quality.outliers_by_col == {}
    assert quality.mostly_same == {"v": (10, 10, 1_000_000)}


def test_missing_and_duplicates():
    df = pd.DataFrame(
        {
            "a": [1, 1, 1, 2],
            "few": ["x", "x", "x", None],
            "many": [None, None, None, "y"],
        }
    )
    quality = get_data_quality(df)
    assert quality.missing_by_col["missing_count"].to_dict() == {"many": 3, "few": 1, "a": 0}
    assert list(quality.missing_by_col.index) == ["many", "few", "a"]
    assert quality.missing_by_col["missing_pct"].to_dict() == {"many": 75.0, "few": 25.0, "a": 0.0}
    assert (quality.duplicate_rows, quality.duplicate_pct) == (2, 50.0)


@pytest.mark.parametrize(
    "count, total, expected",
    [(0, 5, 0.0), (5, 5, 100.0), (1, 3, 33.33), (1, 30_001, 0.01), (29_999, 30_000, 99.99), (0, 0, 0.0)],
)
def test_percent_never_hides_a_problem(count, total, expected):
    assert percent(count, total) == expected


@pytest.mark.parametrize(
    "value, expected", [(1234567.8914, 1234567.891), (0.00012344, 0.0001234), (0, 0), (-2.5, -2.5)]
)
def test_tidy_keeps_small_numbers(value, expected):
    assert tidy(value) == expected


def test_constant_and_empty_columns():
    df = pd.DataFrame({"same": [1, 1], "empty": [None, None], "gap": [1, None], "ok": [1, 2]})
    quality = get_data_quality(df)
    assert quality.constant_cols == ["same"]
    assert quality.empty_cols == ["empty"]
    assert get_data_quality(df.head(1)).constant_cols == []


def test_codes_are_told_apart_from_prose():
    n = 30
    df = pd.DataFrame(
        {
            "ref": [f"AB{i}X" for i in range(n)],
            "note": [f"comment number {i}" for i in range(n)],
            "city": ["Pune", "Delhi"] * (n // 2),
        }
    )
    assert get_data_quality(df).high_cardinality_cols == ["ref"]
    assert get_data_quality(df.head(10)).high_cardinality_cols == []


def test_infinite_values_are_counted_apart_from_missing():
    df = pd.DataFrame({"v": [1, 2, 3, np.inf, None]})
    assert get_data_quality(df).infinite_by_col == {"v": 1}
    assert get_numeric_summary(df).loc["v", "mean"] == 2


def test_numeric_summary():
    summary = get_numeric_summary(pd.DataFrame({"v": [1, 2, 3, 10, None], "t": list("abcde")}))
    assert list(summary.index) == ["v"]
    row = summary.loc["v"]
    assert (row["count"], row["mean"], row["50%"], row["min"], row["max"]) == (4, 4, 2.5, 1, 10)
    assert row["std"] == 4.082  # square root of 50/3
    assert row["missing"] == 1
    assert row["skew"] > 1


def test_categorical_summary():
    summary = get_categorical_summary(pd.DataFrame({"c": ["x", "y", "x", None]}))["c"]
    assert summary["value"].tolist()[0] == "x"
    assert sorted(summary["count"]) == [1, 1, 2]


def test_correlations():
    df = pd.DataFrame(
        {"up": [1, 2, 3, 4], "down": [8, 6, 4, 2], "mixed": [1, 3, 2, 4], "flat": [5, 5, 5, 5]}
    )
    corr = get_correlations(df)
    assert corr.loc["up", "down"] == -1
    assert corr.loc["up", "mixed"] == 0.8
    pairs = get_top_correlated_pairs(corr)
    assert pairs.values.tolist() == [
        ["up", "down", -1.0], ["up", "mixed", 0.8], ["down", "mixed", -0.8]
    ]
    assert len(get_top_correlated_pairs(corr, top_n=1)) == 1


def test_strong_negative_link_ranks_above_weaker_positive_one():
    corr = pd.DataFrame([[1, 0.5, -0.9], [0.5, 1, 0.1], [-0.9, 0.1, 1]], columns=list("abc"), index=list("abc"))
    assert get_top_correlated_pairs(corr)["correlation"].tolist() == [-0.9, 0.5, 0.1]


def test_correlation_of_one_is_only_shown_when_exact():
    n = 10_000
    a = np.arange(n, dtype=float) * 2
    b = a.copy()
    b[5] = 7
    assert get_correlations(pd.DataFrame({"a": a, "b": b})).loc["a", "b"] == 0.999


def test_correlations_need_two_number_columns():
    assert get_correlations(pd.DataFrame({"a": [1, 2, 3], "b": list("xyz")})).empty


@pytest.mark.parametrize(
    "name, expected",
    [("id", True), ("order_id", True), ("customerId", True), ("Phone No", True), ("PIN", True),
     ("phone number", True), ("paid", False), ("number", False), ("humid", False), ("amount", False),
     ("notes", False), ("", False)],
)
def test_id_names(name, expected):
    assert has_id_name(name) is expected


@pytest.mark.parametrize(
    "name, values, kind",
    [
        ("order_id", [5, 9, 2], "id"),
        ("order_id", [5.5, 9, 2], "decimal"),
        ("n", range(1, 21), "id"),  # a row counter
        ("n", range(1, 20), "integer"),  # too short to tell
        ("n", [1.0, 2.0, None], "integer"),
        ("b", [True, False], "boolean"),
        ("d", pd.to_datetime(["2024-01-01"]), "date"),
        ("t", ["a"], "text"),
        ("e", [None, None], "empty"),
    ],
)
def test_column_kind(name, values, kind):
    assert column_kind(name, pd.Series(list(values))) == kind


def test_overview_keeps_ids_out_of_numbers():
    overview = get_overview(pd.DataFrame({"user_id": [4, 9], "age": [30, 40], "c": ["a", "b"]}))
    assert (overview.n_rows, overview.n_cols) == (2, 3)
    assert overview.id_cols == ["user_id"]
    assert overview.numeric_cols == ["age"]
    assert overview.categorical_cols == ["c"]


def test_repeated_ids():
    ids = list(range(100, 140))
    df = pd.DataFrame({"id": ids + [100], "v": range(41)})
    assert count_repeated_ids(df, "id") == 1
    exact_copy = pd.DataFrame({"id": ids + [100], "v": list(range(40)) + [0]})
    assert count_repeated_ids(exact_copy, "id") == 0
    assert count_repeated_ids(pd.DataFrame({"id": [1, 2] * 30, "v": range(60)}), "id") == 0


def test_profile_number():
    profile = profile_column(pd.DataFrame({"v": [1, 2, 3, 10, None]}), "v")
    assert profile.stats["mean"] == 4
    assert profile.stats["median"] == 2.5
    assert profile.stats["std"] == 4.082
    assert (profile.missing_count, profile.missing_pct, profile.unique_count) == (1, 20.0, 4)


def test_profile_text():
    profile = profile_column(pd.DataFrame({"v": ["a", "b", "a"]}), "v")
    assert profile.top_values.values.tolist() == [["a", 2], ["b", 1]]


def test_chart_for_few_whole_numbers_has_a_bar_each():
    chart = get_chart(pd.DataFrame({"v": [2, 5, 5]}), "v")
    assert (chart["x"], chart["y"]) == ([2, 5], [1, 2])


def test_chart_for_many_numbers_is_binned():
    chart = get_chart(pd.DataFrame({"v": np.linspace(0, 20, 201)}), "v")
    assert len(chart["x"]) == 20
    assert sum(chart["y"]) == 201
    assert chart["x"][0] == 0.5


def test_chart_for_dates_shows_gaps():
    chart = get_chart(pd.DataFrame({"d": pd.to_datetime(["2024-01-01", "2024-01-01", "2024-01-03"])}), "d")
    assert (chart["x"], chart["y"]) == (["2024-01-01", "2024-01-02", "2024-01-03"], [2, 0, 1])
    monthly = get_chart(pd.DataFrame({"d": pd.to_datetime(["2024-01-01", "2024-12-01"])}), "d")
    assert monthly["x"][:2] == ["2024-01", "2024-02"]


@pytest.mark.parametrize("values", [[1.0, 1.0000000000000002], [1e308, -1e308, 0.5], [2.0**53, np.inf], [1e300, 0.5]])
def test_chart_survives_unbinnable_numbers(values):
    get_chart(pd.DataFrame({"v": values}), "v")


def test_clean_dataset_keeps_first_copy_and_exact_values():
    original = pd.DataFrame({"d": ["2024-01-05", "2024-01-05 00:00", "2024-01-06"], "k": ["01", "01", "01"]})
    typed = pd.DataFrame({"d": pd.to_datetime(original["d"], format="ISO8601"), "k": original["k"]})
    cleaned = clean_dataset(original, drop_duplicates=True, drop_constant_cols=True, typed=typed)
    assert cleaned.to_dict("list") == {"d": ["2024-01-05", "2024-01-06"]}
    assert clean_dataset(original, typed=typed).equals(original)


@pytest.mark.parametrize("top", [30, 47, 50, 100, 365])
def test_even_whole_numbers_give_an_even_chart(top):
    """Bars must cover the same number of whole numbers, or an even spread looks uneven."""
    chart = get_chart(pd.DataFrame({"v": [*range(5, 5 + top)] * 3}), "v")
    assert len(chart["x"]) <= 20
    assert sum(chart["y"]) == top * 3
    assert len(set(chart["y"][:-1])) == 1  # only the last bar may be cut short
