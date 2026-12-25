"""Findings: right wording, right order, and silence when there is nothing to say."""
import io

import pandas as pd
import pytest

from datacheckup.analysis import (
    get_correlations,
    get_data_quality,
    get_numeric_summary,
    get_overview,
    get_top_correlated_pairs,
)
from datacheckup.file_readers import load_table, prepare_for_analysis
from datacheckup.findings import SEVERITIES, Finding, build_findings, number
from datacheckup.text_checks import check_text


def findings(text):
    table = load_table(io.BytesIO(text.encode()), "d.csv")
    df = prepare_for_analysis(table.df)
    return build_findings(
        df, get_overview(df), get_data_quality(df), get_numeric_summary(df),
        get_top_correlated_pairs(get_correlations(df)), table.findings + check_text(table.df, df),
    )


def column(name, values):
    return f"{name}\n" + "".join(f'"{v}"\n' for v in values)


def find(text, title):
    return next((f for f in findings(text) if title in f.title), None)


def test_most_important_findings_come_first():
    rows = "".join(f"{i % 7},{'Pune' if i % 3 else 'pune'},{i * i % 11}\n" for i in range(40))
    order = [f.severity for f in findings("a,city,b\n" + rows + "0,pune,0\n")]
    assert order == sorted(order, key=list(SEVERITIES).index)
    assert order[0] == "fix"


def test_findings_are_sorted_whatever_order_they_were_found_in():
    df = pd.DataFrame({"a": [1, 1], "b": [None, None], "c": ["x", "x"]})
    early = [Finding("info", "noted", ""), Finding("check", "look", "")]
    found = build_findings(
        df, get_overview(df), get_data_quality(df), get_numeric_summary(df),
        get_top_correlated_pairs(get_correlations(df)), early,
    )
    assert [f.severity for f in found[:3]] == ["fix", "check", "check"]
    assert found[-1].severity == "info"


def test_clean_data_says_so_without_overpromising():
    found = findings("name,x\n" + "".join(f"person {chr(97 + i)},{(i * 7) % 23}\n" for i in range(23)))
    assert [f.title for f in found] == ["No obvious problems found"]


def test_spelling_variants():
    found = find(column("city", ["Delhi"] * 3 + ["delhi", "Delhi ", "Pune"]), "written differently")
    assert found.severity == "fix"
    assert "'Delhi', 'delhi', 'Delhi '" in found.detail or "'Delhi', 'Delhi ', 'delhi'" in found.detail
    assert "Pune" not in found.detail


@pytest.mark.parametrize(
    "values",
    [["₹1,200", "₹300"], ["Rs 950", "Rs. 1,200"], ["45%", "3%"], ["1,23,456", "9,000"],
     ["1.234,56", "2,50"], ["$5", "(200)"], ["500/-", "20/-"]],
)
def test_numbers_stored_as_text(values):
    assert find(column("amount", values * 3), "numbers stored as text").severity == "fix"


def test_numbers_stored_as_text_names_the_exceptions():
    found = find(column("amount", list(range(9)) + ["free"]), "numbers stored as text")
    assert "9 of 10 values (90.0%)" in found.detail and "'free'" in found.detail


@pytest.mark.parametrize(
    "name, values",
    [("zip", ["02134", "10001"]), ("v", ["02134", "10001"]), ("phone", ["98765 43210", "+91 98765"]),
     ("size", ["10", "12", "S", "M", "L"]), ("v", ["9007199254740993", "9007199254740995"])],
)
def test_codes_are_not_called_numbers(name, values):
    assert find(column(name, values), "numbers stored as text") is None


def test_dates_with_exceptions_and_ambiguity():
    found = find(column("when", ["2024-01-01"] * 9 + ["not known"]), "some dates can't be read")
    assert "'not known'" in found.detail
    assert find(column("when", ["03/04/2024", "05/06/2024"]), "dates are unclear")
    assert find(column("when", ["2024-01-01", "2024-01-02"]), "date") is None


def test_markers():
    found = find(column("v", [1, 2, 3, "N/A"]), "counted as empty")
    assert "'N/A'" in found.detail
    found = find(column("country", ["NA", "IN", "US"]), "may mean 'empty'")
    assert "counted as normal text" in found.detail


def test_total_row():
    assert find("item,n\na,1\nb,2\nTotal,3\n", "last row looks like a total").severity == "fix"
    assert find("item,n\na,1\ntotal,2\nb,3\n", "total") is None


def test_unusual_value_names_the_row():
    found = find(column("units", list(range(1, 25)) + [400]), "units: 1 unusual value")
    assert found.severity == "check"
    assert "The highest is 400, while most values are between 1 and 24." in found.detail
    assert "data row 25" in found.detail


@pytest.mark.parametrize(
    "values, text",
    [
        ([i * i * i for i in range(1, 31)], "A few high values pull the average up"),
        ([-(i * i * i) for i in range(1, 31)], "A few low values pull the average down"),
    ],
)
def test_skew_direction(values, text):
    assert text in find(column("v", values), "average may mislead").detail


def test_odd_value_in_a_repetitive_column_is_not_called_clean():
    found = findings(column("v", [10] * 50 + [1_000_000, 30]))
    odd = next(f for f in found if "mostly the same" in f.title)
    assert odd.severity == "check"
    assert "from 10 to 1,000,000" in odd.detail


def test_flags_are_not_called_skewed():
    assert find(column("claim", [0] * 29 + [1]), "average") is None


def pair(n, slope=1, wobble=0):
    return "x,y\n" + "".join(f"{i},{slope * i + wobble * (i * 7 % 5)}\n" for i in range(5, 5 + n))


def test_correlation_wording():
    found = find(pair(30, slope=-1), "opposite directions")
    assert "strong link (correlation -1.0, from 30 rows)" in found.detail
    assert "doesn't show that one causes" in found.detail
    assert "strong link" in find(pair(30, wobble=2), "rise and fall together").detail
    found = find(pair(30, wobble=6), "rise and fall together")
    assert "moderate link" in found.detail


def test_no_patterns_claimed_from_few_rows():
    titles = " ".join(f.title for f in findings(pair(19)))
    assert "together" not in titles
    assert "small table" in titles


def test_missing_and_empty_columns_are_separate():
    text = "a,b,c\n" + "".join(f"{i},,{'' if i == 3 else 'x' + str(i)}\n" for i in range(25))
    assert "c (1 empty, 4.0%)" in find(text, "A few empty cells in 1 column").detail
    assert "b" in find(text, "1 completely empty column").detail


def test_repeated_id():
    ids = [100 + 3 * i for i in range(30)] + [100]
    text = "emp_id,v\n" + "".join(f"{v},{i}\n" for i, v in enumerate(ids))
    assert find(text, "emp_id: 1 repeated value")


def test_misplaced_header():
    found = findings("Report 2024,,\n,,\nregion,amount,x\nNorth,1,2\n")[0]
    assert found.title == "The column names don't seem to be in the first row"
    assert find(",a\nx,1\ny,2\n", "first row") is None  # exported row labels


@pytest.mark.parametrize("value, text", [(359600, "359,600"), (0.0004, "0.0004"), (2.5, "2.5"), (-3, "-3")])
def test_number_format(value, text):
    assert number(value) == text


# ---------- mistakes found by reviewing the logic ----------


def test_extreme_value_in_a_small_table_is_not_called_clean():
    found = findings(column("price", [10, 11, 12, 13, 14, 15, 16, 17, 9000]))
    titles = [f.title for f in found]
    assert "price: 1 unusual value" in titles
    assert "No obvious problems found" not in titles
    assert "This is a small table" in titles


def test_a_nearly_full_column_is_not_blamed_for_an_emptier_one():
    rows = "".join(f"{'' if i % 4 == 0 else i * 7 % 50},{'' if i == 5 else i * 3 % 41},w{i % 9}\n" for i in range(100))
    by_severity = {f.severity: f.columns for f in findings("half,nearly,c\n" + rows) if "mpty cell" in f.title}
    assert by_severity == {"fix": ["half"], "check": ["nearly"]}


def test_repeats_in_a_one_column_list_are_not_an_error():
    found = find(column("colour", ["red", "blue", "red", "blue", "green"]), "duplicate row")
    assert found.severity == "check"
    assert find("a,b,c\n1,2,3\n1,2,3\n4,5,6\n", "duplicate row").severity == "fix"


def test_advice_matches_how_many_values_there_are():
    assert "whether it is" in find(column("v", [*range(30), 900]), "unusual value").action
    assert "whether they are" in find(column("v", [*range(30), 900, 901]), "unusual value").action


# ---------- found by trying a large real dataset ----------

# Steadily thinning values, like prices: many are "unusual" but none stands alone.
LONG_TAIL = [round(1.05**i) for i in range(20, 220)]


def test_a_long_tail_is_not_reported_as_a_problem():
    found = findings(column("price", LONG_TAIL))
    assert not [f for f in found if f.severity != "info" and "price" in f.title]
    assert "price" in find(column("price", LONG_TAIL), "wide spread").detail


def test_one_value_far_beyond_a_long_tail_is_still_reported():
    found = find(column("price", [*LONG_TAIL, 900_000]), "price: 1 value far from the rest")
    assert found.severity == "check"
    assert "900,000" in found.detail and "row 201" in found.detail


def test_a_few_zeros_in_a_measurement_are_flagged():
    found = find(column("width", [*range(40, 80)] * 6 + [0, 0]), "width: 2 zeros")
    assert found.severity == "check"
    assert found.columns == ["width"]


@pytest.mark.parametrize("values", [
    [0] * 50 + [*range(1, 51)],          # zero is common, as with discounts
    [*range(0, 40)] * 6,                 # counting that starts at zero
    [*range(-20, 60)] * 4,               # values that cross zero, as temperatures do
])
def test_ordinary_zeros_are_left_alone(values):
    assert not [f for f in findings(column("v", values)) if "zero" in f.title]

