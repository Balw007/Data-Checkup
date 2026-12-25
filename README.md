<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/logo-dark.svg">
    <img src="docs/logo-light.svg" alt="DataCheckup" width="440">
  </picture>
</p>

<p align="center"><b>Know what's in your data, and what's wrong with it.</b></p>

<p align="center"><a href="https://data-checkup.onrender.com"><b>Try the live demo</b></a><br>It runs on a free server, so the first visit can take a minute. Don't upload confidential files.</p>

<p align="center">
  <a href="https://github.com/Balw007/Data-Checkup/actions/workflows/tests.yml"><img src="https://github.com/Balw007/Data-Checkup/actions/workflows/tests.yml/badge.svg" alt="Tests"></a>
</p>

![The results page: what to fix first, a map of every column, and each problem explained](docs/results.jpg)

Upload a CSV, TSV, Excel, JSON or Parquet file and get a ranked list of problems
in plain English, each with what to do about it. No code and no sign-up.

Before you can trust a spreadsheet, someone has to look for blanks, repeated
rows, typing mistakes and inconsistent spelling. DataCheckup does that first pass.

On the included sample it finds, among other things:

- **city: same value written differently.** 'Delhi', 'delhi' and 'Delhi ' are counted separately.
- **units: 1 unusual value.** The highest is 400, while most values are between 1 and 40.
- **3 duplicate rows**, and a **shipping** column whose numbers are stored as text.

![The start page, with a map showing where the problems are in the sample file](docs/start.jpg)

## What it does

- **Findings**, ranked *Fix first*, *Check* and *Good to know*: empty cells, duplicate rows,
  unusual values, inconsistent spelling, numbers and dates stored as text, total rows,
  misplaced headers, repeated IDs, skewed averages and correlations
- **Column map**: the whole table at a glance, one strip per column, with gaps and problems marked
- **Explore**: a chart and a one-sentence description for each column, plus correlations
- **Clean**: download the data without duplicate rows or useless columns
- **Export**: a standalone HTML report to email to someone

## Decisions I made

- **Values are never changed behind your back.** The upload is kept as it was and types are
  recognised on a separate copy, so codes like `00123` and `NA` survive a download. The one
  exception: cells that a spreadsheet would run as a formula get a leading `'`.
- **It refuses to guess.** Dates such as `03/04/2024` stay as text if the whole column could be
  day-first or month-first. A file with misaligned rows is rejected with the row number.
- **It avoids false confidence.** No correlation claims from fewer than 20 rows, no averages
  of ID columns, and no hint that correlation means causation.
- **Every sentence is a template filled with calculated numbers.** The same file always gives
  the same findings.
- **Limits apply while a file is being read**, since a tiny file can describe a huge table.

## Run it

On Windows, double-click `start.bat`. On a Mac, run `chmod +x start.command` once in this folder,
then double-click `start.command`. Or run it by hand:

```bash
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
uvicorn server.main:app --reload
```

Open `http://localhost:8000` and choose **Try the sample** (made-up sales with deliberate
problems). Run the tests with `pytest -q`. Needs Python 3.9 or newer.

## Supported files

| Format | Notes |
|---|---|
| `.csv`, `.tsv` | Separated by commas, semicolons, tabs or `\|`. UTF-8, UTF-16 or Western European text |
| `.xlsx` | Opens the first sheet with data; switch sheets from the top bar |
| `.json` | A list of records, one record per line, or an object holding one list of records. Nested objects become `parent.child` columns |
| `.parquet` | Column types are kept |

Completely blank rows are skipped. In number and date columns, markers such as `N/A` count as
empty, and the findings say so.

## Deploy

```bash
docker build -t datacheckup .
docker run -p 8000:8000 datacheckup
```

The container listens on `$PORT` if the host sets it, otherwise 8000. Run a single instance:
datasets live in that process's memory. `constraints.txt` pins the tested versions. For Hugging
Face Spaces, add `sdk: docker` and `app_port: 8000` to the front matter of the Space's README.

The defaults suit a server with 512 MB of memory. Raise them together with the memory.

| Variable | Default | Meaning |
|---|---|---|
| `MAX_UPLOAD_MB` | 5 | Largest upload |
| `MAX_CELLS` | 1000000 | Largest table (rows x columns) |
| `MAX_COLUMNS` | 500 | Most columns |
| `MAX_EXPANDED_MB` | 50 | Largest size of a compressed file once opened |
| `MAX_STORED_MB` | 60 | Memory for all stored datasets; the oldest are dropped first |
| `MAX_DATASETS` | 20 | Most datasets stored at once |
| `RETENTION_MINUTES` | 60 | How long a dataset is kept |
| `ANALYSIS_WORKERS` | 1 | Uploads and downloads processed at once |
| `MAX_PENDING` | 6 | Uploads and downloads running or waiting before others are asked to retry |

## Known limits

- There is no sign-in or per-visitor rate limit, so one person can keep a public demo busy, or
  push other visitors' datasets out of memory early.
- Restarting the server clears all data.
- It can say that a value looks unusual, not whether it is true.
- Left out on purpose: accounts, saved history, forecasting and automatic filling of blanks.

## How it's built

FastAPI, pandas, openpyxl and PyArrow behind a small HTML, CSS and JavaScript frontend with no
build step. Nothing loads from other sites: Plotly.js (MIT), Lucide icons (ISC) and the Archivo
typeface (OFL) are served from `static`.

```
datacheckup/          # the analysis, independent of the website
  config.py           # limits, set by environment variables
  file_readers.py     # reads each file type and recognises numbers, dates and blanks
  analysis.py         # data quality, statistics, correlations, charts, cleaning
  text_checks.py      # inconsistent spelling, numbers and dates stored as text, total rows
  findings.py         # turns the results into ranked findings in plain English
  report.py           # standalone HTML report
server/               # the website and API (FastAPI)
  main.py             # routes
  work_queue.py       # limits how much heavy work runs at once
  dataset_store.py    # holds uploads in memory until they expire
  serialize.py        # JSON output and safe CSV
static/               # frontend
tests/
```

**Privacy:** datasets are held in memory until the visitor deletes them, they expire, or newer
uploads need the space. While an upload is being received, the server may buffer it in a
temporary file. Errors are logged without cell values.

## Author

Balwinder Singh. © 2026 Balwinder Singh. All rights reserved. The bundled Plotly.js, Lucide icons and
Archivo typeface remain under their own licences.
