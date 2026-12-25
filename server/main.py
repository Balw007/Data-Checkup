"""DataCheckup FastAPI backend.

Serves the analysis API and the static frontend. Run with:
    uvicorn server.main:app --reload
"""
from __future__ import annotations

import asyncio
import io
import uuid
from contextlib import asynccontextmanager
from dataclasses import asdict
from pathlib import Path
from typing import BinaryIO, Optional
from urllib.parse import quote

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from datacheckup.analysis import (
    KIND_LABELS,
    ColumnProfile,
    clean_dataset,
    get_categorical_summary,
    get_chart,
    get_correlations,
    get_data_quality,
    get_numeric_summary,
    get_overview,
    get_top_correlated_pairs,
    profile_column,
)
from datacheckup.config import ANALYSIS_WORKERS, MAX_PENDING, MAX_UPLOAD_MB, RETENTION_MINUTES
from datacheckup.file_readers import InvalidFileError, is_supported, load_table, prepare_for_analysis
from datacheckup.findings import Finding, build_findings, number, plural
from datacheckup.report import build_html_report
from datacheckup.text_checks import check_text
from server.dataset_store import DatasetTooLargeError, Entry, store
from server.serialize import (
    categorical_summary_to_dict,
    clean_value,
    correlations_to_dict,
    df_to_records,
    numeric_summary_to_dict,
    overview_to_dict,
    quality_to_dict,
    to_safe_csv,
)
from server.work_queue import WorkQueue

MAX_UPLOAD_BYTES = MAX_UPLOAD_MB * 1024 * 1024
MULTIPART_OVERHEAD_BYTES = 64 * 1024
TOO_LARGE = f"This file is larger than the {MAX_UPLOAD_MB} MB limit."
SWEEP_SECONDS = 60
PREVIEW_ROWS = 10

# Uploads and downloads can each need a lot of memory, so they share one queue.
# Column views are light and have their own, so they stay quick meanwhile.
heavy_work = WorkQueue(ANALYSIS_WORKERS, MAX_PENDING, "heavy")
light_work = WorkQueue(2, 30, "light")

SECURITY_HEADERS = {
    # Plotly adds inline styles. Hugging Face Spaces shows apps inside a frame.
    "Content-Security-Policy": (
        "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; "
        "object-src 'none'; base-uri 'none'; form-action 'none'; "
        "frame-ancestors 'self' https://huggingface.co"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}


async def _sweep_expired() -> None:
    while True:
        await asyncio.sleep(SWEEP_SECONDS)
        store.evict_expired()


@asynccontextmanager
async def lifespan(_: FastAPI):
    # Without this, expired data would linger until the next request.
    task = asyncio.create_task(_sweep_expired())
    yield
    task.cancel()


STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
app = FastAPI(
    title="DataCheckup API", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None
)


def _oversized(request: Request) -> Response | None:
    """Refuse large uploads from their headers, before receiving the body."""
    if request.method != "POST":
        return None
    length = request.headers.get("content-length", "")
    if not length.isdecimal():
        return JSONResponse({"detail": "Content-Length is required."}, 411)
    if int(length) > MAX_UPLOAD_BYTES + MULTIPART_OVERHEAD_BYTES:
        return JSONResponse({"detail": TOO_LARGE}, 413)
    return None


@app.middleware("http")
async def protect(request: Request, call_next):
    response = _oversized(request) or await call_next(request)
    response.headers.update(SECURITY_HEADERS)
    if request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    else:
        response.headers["Cache-Control"] = "no-cache"  # so a new version shows at once
    return response


@app.get("/api/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/api/config")
async def public_config() -> dict[str, int]:
    return {"max_upload_mb": MAX_UPLOAD_MB, "retention_minutes": RETENTION_MINUTES}


@app.post("/api/upload")
async def upload_file(
    file: UploadFile = File(...), sheet: Optional[str] = Form(None)
) -> Response:
    if not is_supported(file.filename):
        raise HTTPException(400, "Please upload a CSV, TSV, Excel (.xlsx), JSON or Parquet file.")
    if file.size > MAX_UPLOAD_BYTES:
        raise HTTPException(413, TOO_LARGE)
    return await heavy_work.run(_analyze_upload, file.file, file.filename, sheet)


def _analyze_upload(file_like: BinaryIO, filename: str, sheet: str | None) -> Response:
    try:
        # Copied here, in the worker, so only files being analysed are in memory.
        table = load_table(io.BytesIO(file_like.read()), filename, sheet=sheet)
        df = prepare_for_analysis(table.df)
        store.check_fits(df, table.df)
    except InvalidFileError as exc:
        raise HTTPException(400, str(exc)) from exc
    except DatasetTooLargeError as exc:
        raise HTTPException(413, str(exc)) from exc

    load_findings = table.findings + check_text(table.df, df)
    overview = get_overview(df)
    quality = get_data_quality(df)
    numeric_summary = get_numeric_summary(df)
    corr = get_correlations(df)
    top_pairs = get_top_correlated_pairs(corr)
    findings = build_findings(df, overview, quality, numeric_summary, top_pairs, load_findings)

    upload_id = uuid.uuid4().hex
    response = JSONResponse(
        {
            "upload_id": upload_id,
            "filename": filename,
            "sheets": table.sheets,
            "sheet": table.sheet,
            "columns": df.columns.tolist(),
            "findings": [asdict(f) for f in findings],
            "preview": df_to_records(table.df, max_rows=PREVIEW_ROWS),
            "overview": overview_to_dict(overview),
            "quality": quality_to_dict(quality),
            "numeric_summary": numeric_summary_to_dict(numeric_summary),
            "categorical_summary": categorical_summary_to_dict(get_categorical_summary(df)),
            "correlations": correlations_to_dict(corr),
            "top_correlated_pairs": df_to_records(top_pairs),
        }
    )
    # Stored only once the response exists: data must never be kept without the
    # visitor receiving the id they need to delete it.
    store.put(df, table.df, filename, load_findings, upload_id)
    return response


def _attachment(filename: str) -> dict[str, str]:
    """Content-Disposition for any filename; headers alone only allow Latin-1."""
    fallback = "".join(
        ch if ch.isascii() and ch.isprintable() and ch not in '"\\' else "_" for ch in filename
    )
    encoded = quote(filename, safe="", errors="replace")
    return {
        "Content-Disposition": f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{encoded}"
    }


def _get_entry(upload_id: str) -> Entry:
    """Call this inside the worker: a queued request must not keep dropped data alive."""
    try:
        return store.get(upload_id)
    except KeyError:
        raise HTTPException(404, "Your data has expired. Please upload the file again.") from None


@app.delete("/api/dataset/{upload_id}", status_code=204)
async def delete_dataset(upload_id: str) -> Response:
    """Remove a dataset now. Succeeds if it is already gone."""
    store.delete(upload_id)
    return Response(status_code=204)


# The name is a query parameter because "/", ".." and "%" are not safe inside a path.
@app.get("/api/column/{upload_id}")
async def column_profile(upload_id: str, name: str) -> Response:
    return await light_work.run(_profile, upload_id, name)


def _profile(upload_id: str, column: str) -> Response:
    df = _get_entry(upload_id).df
    if column not in df.columns:
        raise HTTPException(404, "That column was not found.")
    profile = profile_column(df, column)
    chart = get_chart(df, column)
    if chart:
        chart["x"] = [clean_value(v) for v in chart["x"]]
    return JSONResponse(
        {
            "name": profile.name,
            "type": KIND_LABELS[profile.kind],
            "is_numeric": profile.is_numeric,
            "missing_count": profile.missing_count,
            "missing_pct": profile.missing_pct,
            "unique_count": profile.unique_count,
            "infinite_count": profile.infinite_count,
            "stats": {k: clean_value(v) for k, v in profile.stats.items()},
            "top_values": (
                df_to_records(profile.top_values) if profile.top_values is not None else None
            ),
            "chart": chart,
            "description": _describe(profile),
        }
    )


def _describe(profile: ColumnProfile) -> str:
    """One sentence that says in words what the chart shows."""
    stats = profile.stats
    if profile.kind == "empty":
        return "Every cell in this column is empty."
    if profile.kind == "id":
        return (
            f"This looks like an ID or code, with {plural(profile.unique_count, 'different value')}, "
            "so averages and a chart would have no meaning."
        )
    if profile.kind == "date":
        return f"Dates run from {clean_value(stats['min'])} to {clean_value(stats['max'])}."
    if profile.is_numeric:
        if not stats:
            return "There are no ordinary numbers to describe in this column."
        return (
            f"Values run from {number(stats['min'])} to {number(stats['max'])}. "
            f"The middle value is {number(stats['median'])} and the average is {number(stats['mean'])}."
        )
    top = profile.top_values.dropna().iloc[0]
    return (
        f"The most common value is '{clean_value(top['value'])}', in {plural(int(top['count']), 'row')}. "
        f"There {'is' if profile.unique_count == 1 else 'are'} "
        f"{plural(profile.unique_count, 'different value')}."
    )


@app.get("/api/download/cleaned/{upload_id}")
async def download_cleaned(
    upload_id: str, drop_duplicates: bool = False, drop_constant_cols: bool = False
) -> Response:
    return await heavy_work.run(_cleaned_csv, upload_id, drop_duplicates, drop_constant_cols)


def _cleaned_csv(upload_id: str, drop_duplicates: bool, drop_constant_cols: bool) -> Response:
    entry = _get_entry(upload_id)
    cleaned = clean_dataset(entry.original, drop_duplicates, drop_constant_cols, typed=entry.df)
    filename = f"cleaned_{entry.filename.rsplit('.', 1)[0]}.csv"
    return Response(
        content=to_safe_csv(cleaned),
        media_type="text/csv",
        headers=_attachment(filename),
    )


@app.get("/api/download/report/{upload_id}")
async def download_report(upload_id: str) -> Response:
    return await heavy_work.run(_report, upload_id)


def _report(upload_id: str) -> Response:
    entry = _get_entry(upload_id)
    df = entry.df
    overview = get_overview(df)
    quality = get_data_quality(df)
    numeric_summary = get_numeric_summary(df)
    top_pairs = get_top_correlated_pairs(get_correlations(df))
    findings: list[Finding] = build_findings(
        df, overview, quality, numeric_summary, top_pairs, entry.load_findings
    )
    report_html = build_html_report(
        entry.filename, overview, quality, numeric_summary, top_pairs, findings
    )
    report_filename = f"datacheckup_report_{entry.filename.rsplit('.', 1)[0]}.html"
    return HTMLResponse(content=report_html, headers=_attachment(report_filename))


app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")
