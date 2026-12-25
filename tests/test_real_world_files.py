"""One test per bug that real-world files used to trigger."""
import io
import logging
import time
import zipfile
from urllib.parse import quote

import openpyxl
import pytest
from fastapi.testclient import TestClient

from server import main
from server.dataset_store import store

client = TestClient(main.app)


def post(raw, name="data.csv"):
    raw = raw if isinstance(raw, bytes) else raw.encode()
    return client.post("/api/upload", files={"file": (name, raw)})


def upload(raw, name="data.csv"):
    res = post(raw, name)
    assert res.status_code == 200, res.text
    return res.json()


def profile(body, column):
    return client.get(f"/api/column/{body['upload_id']}", params={"name": column})


def export(body, options=""):
    res = client.get(f"/api/download/cleaned/{body['upload_id']}{options}")
    assert res.status_code == 200
    return res.content.decode("utf-8-sig").splitlines()


# ---------- reading files ----------


def test_trailing_delimiter_does_not_shift_columns():
    body = upload("id,name,amt\n101,Asha,5,\n102,Ravi,7,\n")
    assert body["preview"][0] == {"id": "101", "name": "Asha", "amt": "5"}
    assert export(body) == ["id,name,amt", "101,Asha,5", "102,Ravi,7"]


@pytest.mark.parametrize(
    "text", ["Q1 export\nregion,amount\nNorth,100\n", "item,price\nA,1,200\nB,3,400\n"],
    ids=["title", "unquoted-thousands"],
)
def test_misaligned_rows_are_refused_not_guessed(text):
    res = post(text)
    assert res.status_code == 400
    assert "Data row 1 has" in res.json()["detail"]


def test_export_keeps_codes_markers_and_spacing():
    lines = ["zip,qty,code,n", "02134,3,NA,1.50", "00501,,None, x ", "10001,5,x,+7"]
    assert export(upload("\n".join(lines) + "\n")) == lines


def test_codes_with_leading_zeros_are_not_numbers():
    body = upload("area,n\n02134,1\n10001,2\n")
    assert body["overview"]["categorical_cols"] == ["area"]


@pytest.mark.parametrize(
    "value", ["1" * 5000, "1" * 200_000 + "x", "+" + " " * 200_000 + "x"],
    ids=["number", "digits-then-letter", "spaces"],
)
def test_enormous_values_are_quick_and_harmless(value):
    start = time.monotonic()
    body = upload(f"a,b\n{value},1\n{value},2\n")
    assert time.monotonic() - start < 5
    assert body["overview"]["categorical_cols"] == ["a"]
    assert profile(body, "a").status_code == 200


def test_enormous_column_name_is_refused():
    assert "column name is longer" in post("a" * 5000 + ",b\n1,2\n").json()["detail"]


def test_long_numbers_keep_every_digit():
    body = upload("acct,v\n9007199254740993,1\n,2\n9007199254740995,3\n")
    assert body["preview"][0]["acct"] == "9007199254740993"
    assert export(body)[1] == "9007199254740993,1"
    assert profile(body, "acct").json()["top_values"][0]["value"].startswith("90071992547409")

    body = upload('[{"a": 1234567890123456789}, {"a": null}]', "d.json")
    assert body["preview"][0]["a"] == "1234567890123456789"
    assert export(body)[1] == "1234567890123456789"


def test_excel_text_codes_stay_text():
    book = openpyxl.Workbook()
    for row in (["code", "n"], ["007", 7], ["NA", 8], ["x", None]):
        book.active.append(row)
    out = io.BytesIO()
    book.save(out)
    assert export(upload(out.getvalue(), "d.xlsx")) == ["code,n", "007,7", "NA,8", "x,"]


@pytest.mark.parametrize("delimiter", [";", "\t", "|"])
def test_other_delimiters(delimiter):
    body = upload(f"name{delimiter}n\na{delimiter}1\nb{delimiter}2\n")
    assert body["columns"] == ["name", "n"]
    assert body["overview"]["numeric_cols"] == ["n"]


def test_semicolons_with_decimal_commas():
    assert upload("name;price\nn0;0,5\nn1;1,5\n")["columns"] == ["name", "price"]


@pytest.mark.parametrize("encoding, warned", [("utf-8", False), ("utf-16", False), ("cp1252", True)])
def test_encodings(encoding, warned):
    body = upload("name,b\ncafé,2\n".encode(encoding))
    assert body["preview"][0]["name"] == "café"
    assert any("Accented" in f["title"] for f in body["findings"]) is warned


def test_file_of_blank_lines_is_refused():
    assert post('""\r\n \r\n').json()["detail"] == "The file is empty."


def test_unclosed_quote_is_refused():
    res = post('a,b\n1,"oops\n2,3\n4,5\n')
    assert res.status_code == 400
    assert "never closed" in res.json()["detail"]


def test_mixed_column_is_counted_once_per_value():
    body = upload("code\n" + "".join(f"{i % 5}\n" for i in range(50_000)) + "x\n")
    assert profile(body, "code").json()["unique_count"] == 6


# ---------- analysis ----------


def test_constant_numeric_column():
    body = upload("a,b,k\n1,2,1\n3,4,1\n5,7,1\n")
    assert body["quality"]["constant_cols"] == ["k"]
    assert body["correlations"]["matrix"][0][2] is None
    assert [(p["col_a"], p["col_b"]) for p in body["top_correlated_pairs"]] == [("a", "b")]


def test_empty_column():
    body = upload("a,b,k\n1,2,\n3,4,\n5,7,\n")
    assert body["quality"]["empty_cols"] == ["k"]
    assert profile(body, "k").json()["description"] == "Every cell in this column is empty."


def test_text_column_named_count():
    body = upload("count,b\nx,2\ny,4\nx,5\n")
    expected = [{"value": "x", "count": 2}, {"value": "y", "count": 1}]
    assert body["categorical_summary"]["count"] == expected
    assert profile(body, "count").json()["top_values"] == expected


@pytest.mark.parametrize("name", ["km/h", "..", "%41", "a&b=c", "#", "?", "a+b"])
def test_column_names_with_special_characters(name):
    res = profile(upload(f"{name},b\n1,2\n3,4\n"), name)
    assert res.status_code == 200
    assert res.json()["name"] == name


def test_infinite_values_are_excluded_and_reported():
    body = upload("a,b\n1,2\ninf,4\n3,5\n")
    assert body["quality"]["infinite_by_col"] == {"a": 1}
    assert any("a: 1 infinite value" in f["title"] for f in body["findings"])
    res = profile(body, "a").json()
    assert (res["stats"]["mean"], res["infinite_count"]) == (2.0, 1)
    assert sum(res["chart"]["y"]) == 2


@pytest.mark.parametrize(
    "values, first",
    [
        (["2024-01-31", "2024-02-01"], "2024-01-31"),
        (["2024-01-31T10:30:00", "2024-02-01T00:00:00"], "2024-01-31 10:30:00"),
        (["31/01/2024", "01/02/2024"], "2024-01-31"),
        (["01/31/2024", "02/01/2024"], "2024-01-31"),
    ],
    ids=["iso", "iso-time", "day-first", "month-first"],
)
def test_dates_are_detected(values, first):
    body = upload("when,b\n" + "".join(f"{v},1\n" for v in values))
    assert body["overview"]["datetime_cols"] == ["when"]
    assert body["preview"][0]["when"] == values[0]
    assert profile(body, "when").json()["stats"]["min"] == first


@pytest.mark.parametrize(
    "values",
    [["03/04/2024", "05/06/2024"], ["2024-01-01", "soon"], ["2024-01-01", "2024-13-45"]],
    ids=["ambiguous", "mixed-text", "impossible-date"],
)
def test_uncertain_dates_stay_text(values):
    body = upload("when,b\n" + "".join(f"{v},1\n" for v in values))
    assert body["overview"]["datetime_cols"] == []


def test_reported_duplicates_are_the_ones_removed():
    body = upload("d,v\n2024-01-05,1\n2024-01-05 00:00,1\n2024-01-06,1\n")
    assert body["quality"]["duplicate_rows"] == 1
    assert export(body, "?drop_duplicates=true") == ["d,v", "2024-01-05,1", "2024-01-06,1"]
    assert export(body, "?drop_constant_cols=true")[0] == "d"


# ---------- downloads and safety ----------


@pytest.mark.parametrize("kind", ["cleaned", "report"])
def test_download_with_non_english_filename(kind):
    body = upload("a,b\n1,2\n3,4\n", name="डेटा.csv")
    res = client.get(f"/api/download/{kind}/{body['upload_id']}")
    assert res.status_code == 200
    assert quote("डेटा") in res.headers["content-disposition"]


def test_download_filename_cannot_break_the_header():
    header = main._attachment('a"b\\c\r\nX: y.csv')["Content-Disposition"]
    assert header.startswith('attachment; filename="a_b_c__X: y.csv";')
    assert "\r" not in header and "\n" not in header


def test_formulas_cannot_run_but_ordinary_text_is_untouched():
    lines = ["=1+1,phone,note", '"=HYPERLINK(""x"")",+91 98765,- milk', "@SUM(1),-5,+cmd|x!A0"]
    out = export(upload("\n".join(lines) + "\n"))
    assert out == ["'=1+1,phone,note", '"\'=HYPERLINK(""x"")",+91 98765,- milk', "'@SUM(1),-5,'+cmd|x!A0"]


def test_report_escapes_everything_from_the_file():
    bad = "<script>alert(1)</script>"
    rows = "".join(f"{bad},{i % 5}\n{bad.upper()},\n" for i in range(15))
    body = upload(f"{bad},n\n{rows}", name=f"{bad}.csv".replace("/", ""))
    html = client.get(f"/api/download/report/{body['upload_id']}").text
    assert "&lt;script&gt;" in html
    assert "<script" not in html.lower()


def test_report_contains_the_same_findings():
    body = upload("city,n\n" + "".join(f"{'Pune' if i % 2 else 'pune'},{i % 9}\n" for i in range(30)))
    html = client.get(f"/api/download/report/{body['upload_id']}").text
    assert "same value written differently" in html
    assert all(f["title"] in html for f in body["findings"] if "'" not in f["title"])


def test_half_an_emoji():
    body = upload('[{"a": "\\ud83d", "\\ud83d": 1}, {"a": "x"}]', "d.json")
    assert body["preview"][0]["a"] == "?"


def test_unexpected_error_is_clear_private_and_leaves_nothing_behind(monkeypatch, caplog):
    def broken(*_):
        raise RuntimeError("secret-cell-value")

    before = len(store)
    monkeypatch.setattr(main, "get_correlations", broken)
    with caplog.at_level(logging.ERROR):
        res = post("a,b\n1,2\n")
    assert res.status_code == 500
    assert "It has not been kept" in res.json()["detail"]
    assert len(store) == before
    assert "RuntimeError" in caplog.text
    assert "secret-cell-value" not in caplog.text


# ---------- small files that describe huge tables ----------


def sparse_workbook(cell):
    book = openpyxl.Workbook()
    book.active["A1"], book.active["A2"], book.active[cell] = "h", 1, 2
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


def test_sparse_excel_sheets_are_cheap():
    assert upload(sparse_workbook("A1000000"), "d.xlsx")["overview"]["n_rows"] == 2
    assert post(sparse_workbook("ZZZ3"), "d.xlsx").status_code == 400


def rewrite(workbook, change, extra=None):
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(workbook)) as old, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as new:
        for item in old.namelist():
            new.writestr(item, change(item, old.read(item)))
        for item, data in (extra or {}).items():
            new.writestr(item, data)
    return out.getvalue()


def test_excel_repeated_long_text():
    """Excel stores repeated text once, so the opened file itself looks small."""
    cells = "".join(f'<row r="{r}"><c r="A{r}" t="s"><v>0</v></c></row>' for r in range(1, 1800))

    def change(item, data):
        if item.endswith("sheet1.xml"):
            start, end = data.index(b"<sheetData>") + 11, data.index(b"</sheetData>")
            return data[:start] + cells.encode() + data[end:]
        if item == "[Content_Types].xml":
            kind = b"application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"
            part = b'<Override PartName="/xl/sharedStrings.xml" ContentType="' + kind + b'"/></Types>'
            return data.replace(b"</Types>", part)
        return data

    space = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    text = f'<sst xmlns="{space}"><si><t>{"x" * 32_000}</t></si></sst>'
    raw = rewrite(sparse_workbook("A3"), change, {"xl/sharedStrings.xml": text})
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        assert sum(info.file_size for info in archive.infolist()) < 1_000_000
    res = post(raw, "d.xlsx")
    assert res.status_code == 400  # refused while reading, not afterwards
    assert "too large" in res.json()["detail"]


def test_excel_ignores_a_wrong_declared_size():
    def change(item, data):
        return data.replace(b'ref="A1:A3"', b'ref="A1:A1"') if item.endswith("sheet1.xml") else data

    raw = rewrite(sparse_workbook("A3"), change)
    assert raw != sparse_workbook("A3")
    assert upload(raw, "d.xlsx")["overview"]["n_rows"] == 2
