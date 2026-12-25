import io
import json
from datetime import date, datetime
from decimal import Decimal

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from server.main import app

client = TestClient(app)

DF = pd.DataFrame(
    {
        "city": ["Pune", "Delhi", "Pune"],
        "sales": [10, 20, 35],
        "when": pd.to_datetime(["2024-01-01", "2024-01-02", "2024-01-03"]),
    }
)


def excel(**sheets):
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as writer:
        for name, df in sheets.items():
            df.to_excel(writer, sheet_name=name, index=False)
    return buf.getvalue()


def parquet(df):
    buf = io.BytesIO()
    df.to_parquet(buf, engine="pyarrow")
    return buf.getvalue()


def post(raw, name, **data):
    if isinstance(raw, str):
        raw = raw.encode()
    return client.post("/api/upload", files={"file": (name, raw)}, data=data)


def ok(raw, name, **data):
    res = post(raw, name, **data)
    assert res.status_code == 200, res.text
    return res.json()


@pytest.mark.parametrize(
    "raw, name",
    [
        (DF.to_csv(index=False), "d.csv"),
        (DF.to_csv(index=False, sep="\t"), "d.tsv"),
        (excel(S=DF), "D.XLSX"),
        (DF.to_json(orient="records", date_format="iso"), "d.json"),
        (parquet(DF), "d.parquet"),
    ],
    ids=["csv", "tsv", "xlsx", "json", "parquet"],
)
def test_every_format_gives_the_same_analysis(raw, name):
    body = ok(raw, name)
    assert body["columns"] == ["city", "sales", "when"]
    assert body["overview"]["n_rows"] == 3
    assert body["overview"]["numeric_cols"] == ["sales"]
    assert body["overview"]["datetime_cols"] == ["when"]
    assert body["preview"][1]["city"] == "Delhi"
    assert str(body["preview"][1]["sales"]) == "20"

    for column in body["columns"]:
        assert client.get(f"/api/column/{body['upload_id']}", params={"name": column}).status_code == 200
    assert client.get(f"/api/download/report/{body['upload_id']}").status_code == 200
    res = client.get(f"/api/download/cleaned/{body['upload_id']}")
    assert res.text.startswith("\ufeffcity,sales,when")
    assert res.headers["content-disposition"].split(";")[1].endswith('.csv"')


@pytest.mark.parametrize("name", ["d.csv", "d.tsv", "d.xlsx", "d.json", "d.parquet"])
@pytest.mark.parametrize("raw", [b"", b"\xff\xfe\x00broken\x81"], ids=["empty", "garbage"])
def test_broken_files_get_a_clear_error(raw, name):
    res = post(raw, name)
    assert res.status_code == 400
    assert res.json()["detail"]


def test_excel_opens_first_sheet_with_data_and_can_switch():
    other = pd.DataFrame({"x": [1, 2]})
    raw = excel(Blank=pd.DataFrame(), Sales=DF, Other=other)
    body = ok(raw, "book.xlsx")
    assert body["sheets"] == ["Blank", "Sales", "Other"]
    assert body["sheet"] == "Sales"

    body = ok(raw, "book.xlsx", sheet="Other")
    assert body["sheet"] == "Other"
    assert body["columns"] == ["x"]

    assert post(raw, "book.xlsx", sheet="Blank").status_code == 400
    assert post(raw, "book.xlsx", sheet="Nope").status_code == 400


def test_excel_non_text_headers():
    body = ok(excel(S=pd.DataFrame({2023: [1, 2], 2024: [3, 5]})), "years.xlsx")
    assert body["columns"] == ["2023", "2024"]
    assert client.get(f"/api/column/{body['upload_id']}?name=2024").status_code == 200


@pytest.mark.parametrize(
    "data",
    [
        [{"a": 1, "b": "x"}, {"a": 2, "b": "y"}],
        {"total": 2, "rows": [{"a": 1, "b": "x"}, {"a": 2, "b": "y"}]},
        {"a": [1, 2], "b": ["x", "y"]},
        {"a": {"0": 1, "1": 2}, "b": {"0": "x", "1": "y"}},
    ],
    ids=["records", "wrapped", "columns", "pandas-default"],
)
def test_json_layouts(data):
    body = ok(json.dumps(data), "d.json")
    assert body["preview"] == [{"a": 1, "b": "x"}, {"a": 2, "b": "y"}]


def test_json_lines():
    assert ok('{"a": 1}\n{"a": 2}\n', "d.json")["overview"]["n_rows"] == 2


def test_json_nested_values():
    data = [{"user": {"name": "A"}, "tags": ["x", "y"]}, {"user": {"name": "B"}, "tags": []}]
    body = ok(json.dumps(data), "d.json")
    assert set(body["columns"]) == {"user.name", "tags"}
    assert body["preview"][0]["tags"] == '["x", "y"]'


@pytest.mark.parametrize(
    "data",
    [[], {}, 5, [1, 2], {"a": [{"x": 1}], "b": [{"y": 1}]}],
    ids=["empty-list", "empty-object", "number", "scalars", "two-tables"],
)
def test_json_that_is_not_one_table(data):
    assert post(json.dumps(data), "d.json").status_code == 400


def test_parquet_special_types():
    df = pd.DataFrame(
        {
            "price": [Decimal("1.10"), Decimal("2.50"), None],
            "day": [date(2024, 1, 1), date(2024, 1, 2), None],
            "at": pd.to_datetime(["2024-01-01", "2024-01-02", None], utc=True),
            "n": pd.array([1, None, 3], dtype="Int64"),
            "ok": pd.array([True, None, False], dtype="boolean"),
            "grade": pd.Categorical(["a", "b", "a"]),
            "items": [[1, 2], [3], None],
            "span": pd.to_timedelta([1, 2, None], unit="h"),
        }
    )
    body = ok(parquet(df), "d.parquet")
    assert body["overview"]["numeric_cols"] == ["price", "n"]
    assert body["overview"]["datetime_cols"] == ["day", "at"]
    assert body["preview"][0]["items"] == "[1, 2]"
    for column in body["columns"]:
        assert client.get(f"/api/column/{body['upload_id']}", params={"name": column}).status_code == 200
    csv = client.get(f"/api/download/cleaned/{body['upload_id']}").text
    assert "\n1.10,2024-01-01," in csv  # exports keep the uploaded precision


def test_parquet_keeps_named_index():
    df = DF.set_index("city")
    assert ok(parquet(df), "d.parquet")["columns"] == ["city", "sales", "when"]


def test_excel_dates_with_times():
    df = pd.DataFrame({"t": [datetime(2024, 1, 1, 9, 30), datetime(2024, 1, 2)]})
    assert ok(excel(S=df), "d.xlsx")["preview"][0]["t"] == "2024-01-01 09:30:00"


def test_unsupported_extension():
    res = post(b"x", "old.xls")
    assert res.status_code == 400
    assert "Excel (.xlsx)" in res.json()["detail"]
