"""Random messy files must give a result or a clear refusal, never a crash.

FUZZ_ROUNDS and FUZZ_SEED run more or different cases than the default.
"""
import csv
import io
import json
import os
import random

import openpyxl
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from server.dataset_store import store
from server.main import app

ROUNDS = int(os.environ.get("FUZZ_ROUNDS", 150))
SEED = int(os.environ.get("FUZZ_SEED", 1))
client = TestClient(app)


@pytest.fixture(scope="module", autouse=True)
def one_event_loop():
    """Without this, every request opens new sockets, and Windows can stall after thousands."""
    with client:
        yield


CELLS = [
    "", " ", "0", "1", "-5", "3.14", "1e5", "1e400", "inf", "-inf", "nan", "NA", "N/A", "null", "007",
    "9007199254740993", "123456789012345678901234567890", "1,200", "₹500", "45%", "2024-01-01",
    "2024-02-30", "0001-01-01", "9999-12-31", "31/12/2024", "01/02/2024", "2024-01-01T10:00:00+05:30",
    "2024-01-01T10:00:00Z", "true", "False", "Total", "डेटा", "😀", "a\nb", 'q"uote', "a;b", "a\tb",
    "=1+1", "+91 98765", "<b>x</b>", "x" * 500, "\u202e", "1_000", "٣", "²", "--", "e5", ".", "-",
]
NAMES = ["a", "a", "count", "value", "index", "id", "x/y", "a b", "", "डेटा", "column", "level_0",
         "2024", "=x", "..", "?q=1", "#h", "%41", "<i>", "total", "name", "missing_count"]
PYTHON_CELLS = CELLS + [None, 0, 1, -7, 2.5, 1e300, 2**53 + 1, 10**30, True, False, [1, "a"], {"k": [1]}, {}]


def text_file(rng):
    n_cols = rng.randint(1, 6)
    pools = [rng.sample(CELLS, rng.randint(1, 6)) for _ in range(n_cols)]
    out = io.StringIO()
    delimiter = rng.choice(",,,;\t|")
    writer = csv.writer(out, delimiter=delimiter)
    writer.writerow([rng.choice(NAMES) for _ in range(n_cols)])
    for _ in range(rng.randint(0, 40)):
        row = [rng.choice(p) for p in pools]
        if rng.random() < 0.02:
            row = row[:-1] if rng.random() < 0.5 else row + ["extra"]
        writer.writerow(row)
    raw = out.getvalue().encode(rng.choice(["utf-8", "utf-8", "utf-8-sig", "utf-16"]))
    if rng.random() < 0.15:  # damage it
        position = rng.randrange(len(raw) + 1)
        raw = raw[:position] + rng.randbytes(3) + raw[position + rng.randint(0, 9):]
    return raw, rng.choice(["f.csv", "f.csv", "f.tsv"])


def json_file(rng):
    records = [
        {rng.choice(NAMES): rng.choice(PYTHON_CELLS) for _ in range(rng.randint(0, 5))}
        for _ in range(rng.randint(0, 25))
    ]
    raw = json.dumps(records, ensure_ascii=rng.random() < 0.5)
    if rng.random() < 0.1:
        raw = raw.replace("a", "\\ud83d", 1)
    return raw.encode("utf-8", "replace"), "f.json"


def excel_file(rng):
    book = openpyxl.Workbook()
    simple = [c for c in PYTHON_CELLS if not isinstance(c, (list, dict))]
    pools = [rng.sample(simple, 4) for _ in range(rng.randint(1, 5))]
    book.active.append([rng.choice(NAMES + [None, 2024]) for _ in pools])
    for _ in range(rng.randint(0, 25)):
        book.active.append([rng.choice(p) for p in pools])
    out = io.BytesIO()
    book.save(out)
    return out.getvalue(), "f.xlsx"


def parquet_file(rng):
    n = rng.randint(1, 30)
    makers = [
        lambda: pd.array([rng.choice([None, 1, 2**60]) for _ in range(n)], dtype="Int64"),
        lambda: [rng.choice([0.5, float("nan"), float("inf")]) for _ in range(n)],
        lambda: [rng.choice([None, "a", "A ", "7"]) for _ in range(n)],
        lambda: pd.Categorical([rng.choice(["u", "v"]) for _ in range(n)]),
        lambda: pd.to_timedelta([rng.choice([None, 5]) for _ in range(n)], unit="h"),
        lambda: pd.to_datetime([rng.choice([None, "2024-05-05"]) for _ in range(n)], utc=rng.random() < 0.5),
        lambda: [rng.choice([None, [1, 2], []]) for _ in range(n)],
        lambda: [rng.choice([b"\xff\x00", b"ok", None]) for _ in range(n)],
    ]
    names = rng.sample(sorted(set(NAMES)), rng.randint(1, 5))
    out = io.BytesIO()
    pd.DataFrame({name: rng.choice(makers)() for name in names}).to_parquet(out)
    return out.getvalue(), "f.parquet"


def check(raw, name):
    before = set(store._entries)
    res = client.post("/api/upload", files={"file": (name, raw)})
    assert res.status_code in (200, 400), res.text
    if res.status_code == 400:
        assert res.json()["detail"]
        assert set(store._entries) <= before, "a refused file must not be kept"
        return False
    body = res.json()
    upload_id = body["upload_id"]
    assert body["findings"]
    assert len(set(body["columns"])) == body["overview"]["n_cols"]
    for column in body["columns"]:
        res = client.get(f"/api/column/{upload_id}", params={"name": column})
        assert res.status_code == 200, (column, res.text)
        assert res.json()["description"]
    options = "?drop_duplicates=true&drop_constant_cols=true"
    for path in ("report/" + upload_id, "cleaned/" + upload_id, "cleaned/" + upload_id + options):
        assert client.get("/api/download/" + path).status_code == 200, path
    client.delete(f"/api/dataset/{upload_id}")
    return True


def test_random_files_never_crash():
    makers = [text_file, text_file, json_file, excel_file, parquet_file]
    accepted = 0
    for i in range(ROUNDS):
        rng = random.Random(SEED * 1_000_003 + i)
        raw, name = makers[i % len(makers)](rng)
        try:
            accepted += check(raw, name)
        except AssertionError as exc:
            raise AssertionError(f"round {i}, seed {SEED}, {name}: {exc}\n{raw[:600]!r}") from exc
    assert accepted > ROUNDS / 3  # otherwise this would only be testing refusals


def test_csv_values_survive_a_round_trip():
    for i in range(40):
        rng = random.Random(SEED * 7919 + i)
        width = rng.randint(1, 5)
        cells = [c for c in CELLS if c.strip() and not c.startswith("=")]
        rows = [[rng.choice(cells) for _ in range(width)] for _ in range(rng.randint(1, 20))]
        out = io.StringIO()
        csv.writer(out).writerows([[f"col{j}" for j in range(width)], *rows])
        res = client.post("/api/upload", files={"file": ("f.csv", out.getvalue().encode())})
        assert res.status_code == 200, res.text
        exported = client.get(f"/api/download/cleaned/{res.json()['upload_id']}").content.decode("utf-8-sig")
        assert list(csv.reader(io.StringIO(exported, newline="")))[1:] == rows
