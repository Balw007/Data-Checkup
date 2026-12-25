"""Limits, concurrency and data deletion."""
import asyncio
import io
import json
import threading
import time
import zipfile
from pathlib import Path

import httpx
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from datacheckup import config
from server import main
from server import work_queue
from server.dataset_store import DatasetStore, DatasetTooLargeError, store

client = TestClient(main.app)


def post(raw, name="d.csv"):
    return client.post("/api/upload", files={"file": (name, raw)})


def test_upload_over_limit_is_rejected(monkeypatch):
    monkeypatch.setattr(main, "MAX_UPLOAD_BYTES", 1000)
    assert post(b"a\n" + b"1\n" * 600).status_code == 413  # caught by file size
    assert post(b"a\n" + b"1\n" * 60_000).status_code == 413  # caught by Content-Length


def test_upload_without_content_length_is_rejected():
    res = client.post("/api/upload", content=iter([b"x"]))
    assert res.status_code == 411


def test_too_many_columns():
    header = ",".join(f"c{i}" for i in range(501))
    res = post(f"{header}\n{','.join('1' * 501)}\n".encode())
    assert res.status_code == 400
    assert "500 columns" in res.json()["detail"]


def test_json_with_a_new_key_in_every_record():
    raw = json.dumps([{f"k{i}": 1} for i in range(20_000)]).encode()
    assert post(raw, "d.json").status_code == 400


def test_excel_zip_bomb():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        with z.open("xl/worksheets/sheet1.xml", "w") as f:
            for _ in range(51):
                f.write(bytes(1024 * 1024))
    res = post(buf.getvalue(), "bomb.xlsx")
    assert res.status_code == 400
    assert "too large" in res.json()["detail"]


def test_parquet_with_huge_row_count():
    buf = io.BytesIO()
    pd.DataFrame({c: [0] * 250_001 for c in "abcd"}).to_parquet(buf)
    res = post(buf.getvalue(), "big.parquet")
    assert res.status_code == 400
    assert "cells" in res.json()["detail"]


FRAME = pd.DataFrame({"a": range(1000)})


def test_store_drops_oldest_when_full():
    by_count = DatasetStore(max_datasets=2)
    ids = [by_count.put(FRAME, FRAME, "f") for _ in range(3)]
    with pytest.raises(KeyError):
        by_count.get(ids[0])
    assert by_count.get(ids[1]) and by_count.get(ids[2])

    by_size = DatasetStore(max_bytes=40_000)  # each entry is about 16 KB
    ids = [by_size.put(FRAME, FRAME, "f") for _ in range(3)]
    with pytest.raises(KeyError):
        by_size.get(ids[0])
    assert by_size.get(ids[1]) and by_size.get(ids[2])


def test_store_rejects_dataset_larger_than_itself_without_evicting():
    store = DatasetStore(max_bytes=20_000)
    kept = store.put(FRAME, FRAME, "f")
    big = pd.DataFrame({"a": range(5000)})
    with pytest.raises(DatasetTooLargeError):
        store.put(big, big, "f")
    assert store.get(kept)


def test_store_expires_data():
    store = DatasetStore(expiry_seconds=0)
    store.put(FRAME, FRAME, "f")
    store.evict_expired()
    assert len(store) == 0
    assert main.store.expiry_seconds == 60 * 60


def test_delete_removes_data_everywhere():
    upload_id = post(b"a,b\n1,2\n3,4\n").json()["upload_id"]
    assert client.get(f"/api/column/{upload_id}?name=a").status_code == 200
    assert client.delete(f"/api/dataset/{upload_id}").status_code == 204
    for path in ("column/{}/a", "download/cleaned/{}", "download/report/{}"):
        assert client.get("/api/" + path.format(upload_id)).status_code == 404
    assert client.delete(f"/api/dataset/{upload_id}").status_code == 204


def test_other_requests_are_served_during_a_slow_upload(monkeypatch):
    started, release = threading.Event(), threading.Event()
    real = main.load_table

    def slow(*args, **kwargs):
        started.set()
        assert release.wait(10)
        return real(*args, **kwargs)

    monkeypatch.setattr(main, "load_table", slow)

    async def scenario():
        transport = httpx.ASGITransport(app=main.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            upload = asyncio.create_task(c.post("/api/upload", files={"file": ("d.csv", b"a\n1\n")}))
            try:
                while not started.is_set():
                    await asyncio.sleep(0.01)
                res = await asyncio.wait_for(c.get("/api/config"), 5)
                assert res.status_code == 200
                assert not upload.done()
            finally:
                release.set()
            assert (await upload).status_code == 200

    asyncio.run(scenario())


def test_sample_data_shows_off_the_checks():
    raw = Path("static/sample/sample_sales.csv").read_bytes()
    body = post(raw).json()
    assert body["overview"]["datetime_cols"] == ["order_date"]
    assert body["quality"]["duplicate_rows"] == 3
    assert body["quality"]["constant_cols"] == ["currency"]
    units = next(o for o in body["quality"]["outliers"] if o["column"] == "units")
    assert (units["highest"], units["extreme_row"]) == (400, 51)
    assert [f["severity"] for f in body["findings"][:4]] == ["fix"] * 4
    titles = " ".join(f["title"] for f in body["findings"])
    assert "city: same value written differently" in titles
    assert "shipping: numbers stored as text" in titles


def test_column_oriented_json_is_measured_before_it_is_expanded():
    raw = json.dumps({"a": [0] * 1_000_001}).encode()
    assert post(raw, "d.json").status_code == 400
    raw = json.dumps({"a": {str(i): 0 for i in range(501)}, **{f"c{j}": {str(i): 0 for i in range(501)} for j in range(500)}})
    assert post(raw.encode(), "d.json").status_code == 400


def test_parquet_with_one_long_value_repeated():
    for column in (["x" * 100_000] * 600, [["x" * 100_000]] * 600):
        buf = io.BytesIO()
        pd.DataFrame({"a": column}).to_parquet(buf)
        assert len(buf.getvalue()) < 300_000
        res = post(buf.getvalue(), "d.parquet")
        assert res.status_code == 400
        assert "too large" in res.json()["detail"]


def test_table_at_the_cell_limit_is_accepted():
    n = config.MAX_CELLS // 5
    res = post(b"a,b,c,d,e\n" + b"x,y,z,x,y\n" * n)
    assert res.status_code == 200, res.text
    client.delete(f"/api/dataset/{res.json()['upload_id']}")


def test_table_larger_than_the_store_is_refused_clearly(monkeypatch):
    monkeypatch.setattr(store, "_max_bytes", 10)
    res = post(b"a,b\n1,2\n")
    assert res.status_code == 413
    assert "too large" in res.json()["detail"]


def test_expired_data_is_not_served_even_before_the_sweep():
    short = DatasetStore(expiry_seconds=0)
    with pytest.raises(KeyError):
        short.get(short.put(FRAME, FRAME, "f"))


def test_background_sweep_removes_expired_data(monkeypatch):
    monkeypatch.setattr(main, "SWEEP_SECONDS", 0.01)
    monkeypatch.setattr(store, "expiry_seconds", 0)
    store.put(FRAME, FRAME, "f")
    with TestClient(main.app):
        deadline = time.monotonic() + 5
        while len(store) and time.monotonic() < deadline:
            time.sleep(0.01)
    assert len(store) == 0


def test_queue_refuses_work_when_full_and_recovers():
    async def scenario():
        queue = work_queue.WorkQueue(1, 2, "test")
        release = threading.Event()
        jobs = [asyncio.create_task(queue.run(release.wait, 10)) for _ in range(2)]
        await asyncio.sleep(0)
        with pytest.raises(work_queue.HTTPException) as refused:
            await queue.run(int)
        assert refused.value.status_code == 503
        release.set()
        await asyncio.gather(*jobs)
        assert await queue.run(int) == 0

    asyncio.run(scenario())


def test_security_headers_and_hidden_docs():
    res = client.get("/")
    assert "default-src 'self'" in res.headers["content-security-policy"]
    assert res.headers["x-content-type-options"] == "nosniff"
    assert "http" not in res.text.split("<body>")[0], "the page must not load anything from elsewhere"
    assert client.get("/api/health").headers["cache-control"] == "no-store"
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(path).status_code == 404
