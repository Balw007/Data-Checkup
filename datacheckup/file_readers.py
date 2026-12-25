"""Reads uploaded files into dataframes and prepares them for analysis.

Two frames matter here. The *original* keeps every value as it was uploaded and
is what people download. The *typed* frame, made by prepare_for_analysis, has
numbers, dates and blanks recognised and is what gets analysed.

Limits are enforced while reading, because a tiny file can describe a huge table.
"""
from __future__ import annotations

import csv
import io
import json
import re
import zipfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import PurePath
from typing import Any, BinaryIO, Iterable

import numpy as np
import openpyxl
import pandas as pd
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from datacheckup.config import MAX_CELLS, MAX_COLUMNS, MAX_EXPANDED_MB
from datacheckup.findings import Finding

SUPPORTED_EXTENSIONS = (".csv", ".tsv", ".xlsx", ".json", ".parquet")
MAX_EXPANDED_BYTES = MAX_EXPANDED_MB * 1024 * 1024
EXCEL_MAX_ROWS = 1_048_576
# Beyond this, floats (and JavaScript) can no longer tell neighbouring integers apart.
MAX_EXACT_INT = 2**53 - 1
TEXT = "string[pyarrow]"  # several times smaller than Python strings
pd.options.mode.string_storage = "pyarrow"  # the same for text that pandas reads itself
# Arrow's own allocator keeps freed memory for itself, too much for a small server.
pa.set_memory_pool(pa.system_memory_pool())
MAX_NAME_CHARS = 1000
# Real numbers and dates are short. Matching patterns against longer text could
# take minutes, and Python refuses to convert numbers of thousands of digits.
MAX_PATTERN_CHARS = 64

# Text people type for "no value". Blank cells always count as empty; these do so
# only inside number and date columns, since "NA" or "None" can be real text.
EMPTY_MARKERS = frozenset(
    "na n/a #n/a nan null none nil - -- ? unknown missing tbd #div/0! #ref! #value! #name? #num! #null!".split()
)


class InvalidFileError(ValueError):
    """Raised when an uploaded file cannot be read as a usable table."""


@dataclass
class LoadedTable:
    df: pd.DataFrame
    sheets: list[str] = field(default_factory=list)
    sheet: str | None = None
    findings: list[Finding] = field(default_factory=list)


def _extension(filename: str) -> str:
    return PurePath(filename).suffix.lower()


def is_supported(filename: str) -> bool:
    return _extension(filename) in SUPPORTED_EXTENSIONS


def load_table(file_like: BinaryIO, filename: str, sheet: str | None = None) -> LoadedTable:
    """Load any supported file, choosing the reader from its extension."""
    ext = _extension(filename)
    if ext == ".csv":
        table = _load_text(file_like, ",;\t|")
    elif ext == ".tsv":
        table = _load_text(file_like, "\t,;|")
    elif ext == ".xlsx":
        table = _load_excel(file_like, sheet)
    elif ext == ".json":
        table = LoadedTable(_load_json(file_like))
    elif ext == ".parquet":
        table = LoadedTable(_load_parquet(file_like))
    else:
        raise InvalidFileError(f"Unsupported file type: {ext or 'none'}.")
    _check_shape(*table.df.shape)
    table.df = _normalise(table.df)
    if any(len(name) > MAX_NAME_CHARS for name in table.df.columns):
        raise InvalidFileError(
            f"A column name is longer than {MAX_NAME_CHARS:,} characters. "
            "Check that the first row holds the column names."
        )
    return table


# ---------- limits ----------


def _check_shape(n_rows: int, n_cols: int) -> None:
    if n_cols > MAX_COLUMNS:
        raise InvalidFileError(f"This table has more than {MAX_COLUMNS} columns.")
    if n_rows * n_cols > MAX_CELLS:
        raise InvalidFileError(
            f"This table has more than {MAX_CELLS:,} cells (rows x columns). "
            "Try a smaller part of it."
        )


def _check_expanded_size(n_bytes: int) -> None:
    if n_bytes > MAX_EXPANDED_BYTES:
        raise InvalidFileError("This file is too large to analyze once opened.")


# ---------- CSV and TSV ----------


def _decode(raw: bytes) -> tuple[str, bool]:
    """Return the text, and whether its encoding had to be guessed."""
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        encodings = ["utf-16"]
    else:
        encodings = ["utf-8-sig", "cp1252"]
    for i, encoding in enumerate(encodings):
        try:
            text = raw.decode(encoding)
        except UnicodeDecodeError:
            continue
        if "\0" in text:
            break
        return text, i > 0
    raise InvalidFileError(
        "Could not read this file as text. In Excel, use File > Save As > CSV UTF-8."
    )


def _find_delimiter(text: str, candidates: str) -> str:
    """Pick the delimiter whose header is as wide as most of the rows below it."""
    sample = [line for line in text[:100_000].splitlines() if line.strip()][:50]
    fallback = None
    for delimiter in candidates:
        try:
            widths = [len(row) for row in csv.reader(sample, delimiter=delimiter)]
        except csv.Error:
            continue
        if not widths:
            continue
        usual = Counter(widths).most_common(1)[0][0]
        if usual > 1 and widths[0] == usual:
            return delimiter
        if usual > 1 and fallback is None:
            fallback = delimiter
    return fallback or candidates[0]


def _read_rows(text: str, delimiter: str, strict: bool) -> list[list[str]]:
    rows: list[list[str]] = []
    width = 0
    for row in csv.reader(io.StringIO(text, newline=""), delimiter=delimiter, strict=strict):
        if any(cell.strip() for cell in row):
            rows.append(row)
            width = max(width, len(row))
            _check_shape(len(rows) - 1, width)
    return rows


def _load_text(file_like: BinaryIO, delimiters: str) -> LoadedTable:
    raw = file_like.read()
    text, guessed = _decode(raw)
    if not text.strip():
        raise InvalidFileError("The file is empty.")
    csv.field_size_limit(max(csv.field_size_limit(), len(text)))
    delimiter = _find_delimiter(text, delimiters)
    try:
        try:
            rows = _read_rows(text, delimiter, strict=True)
        except csv.Error as exc:
            # Stray quotes inside a value are common and harmless; a quote that
            # never closes would swallow the rest of the file.
            if "unexpected end of data" in str(exc):
                raise InvalidFileError(
                    'A quotation mark (") is opened but never closed, so the rows cannot be separated.'
                ) from exc
            rows = _read_rows(text, delimiter, strict=False)
    except csv.Error as exc:
        raise InvalidFileError("Could not separate this file into rows and columns.") from exc

    if not rows:  # only blank or quoted-blank lines
        raise InvalidFileError("The file is empty.")
    header, body = rows[0], rows[1:]
    for n, row in enumerate(body, start=1):
        if any(cell.strip() for cell in row[len(header):]):
            raise InvalidFileError(
                f"Data row {n} has {len(row)} values, but the first row has only {len(header)}. "
                "Check for a title above the column names, or for commas inside values "
                "that are not in quotes."
            )
    df, findings = _rows_to_frame(header, body, blank="", dtype=TEXT)
    if guessed:
        findings.append(
            Finding(
                "check",
                "Accented letters may look wrong",
                "This file isn't saved as UTF-8, so it was read as Western European text.",
                "If any letters look odd, save the file as CSV UTF-8 and upload it again.",
            )
        )
    return LoadedTable(df, findings=findings)


def _rows_to_frame(
    header: list, body: list[list], blank: Any, dtype: Any
) -> tuple[pd.DataFrame, list[Finding]]:
    """Build a frame from raw rows, naming blank headers and dropping empty edge columns."""

    def is_blank(value: Any) -> bool:
        return value is None or (isinstance(value, str) and not value.strip())

    def used_width(row: list) -> int:
        n = len(row)
        while n and is_blank(row[n - 1]):
            n -= 1
        return n

    if not body:
        raise InvalidFileError("The file has headers but no data rows.")
    width = max(used_width(header), max(map(used_width, body)))
    _check_shape(len(body), width)
    names, n_blank = [], 0
    for i in range(width):
        name = header[i] if i < len(header) else None
        if is_blank(name):
            n_blank += 1
            name = f"Column {i + 1}"
        names.append(str(name).strip())

    names = _unique_names(names)
    columns = {
        name: pd.Series([row[i] if i < len(row) else blank for row in body], dtype=dtype)
        for i, name in enumerate(names)
    }
    findings = []
    # One blank first header is normal: it is how row labels are exported.
    if n_blank * 2 >= width and (n_blank > 1 or not is_blank(header[0])):
        findings.append(
            Finding(
                "fix",
                "The column names don't seem to be in the first row",
                f"{n_blank} of {width} columns have no name, so the results below may be wrong.",
                "Delete any title rows above the column names, then upload the file again.",
            )
        )
    return pd.DataFrame(columns), findings


# ---------- Excel ----------


def _load_excel(file_like: BinaryIO, sheet: str | None) -> LoadedTable:
    # openpyxl raises many unrelated exception types for damaged workbooks.
    try:
        with zipfile.ZipFile(file_like) as archive:
            _check_expanded_size(sum(info.file_size for info in archive.infolist()))
        file_like.seek(0)
        workbook = openpyxl.load_workbook(file_like, read_only=True, data_only=True)
        worksheets = {ws.title: ws for ws in workbook.worksheets}
    except InvalidFileError:
        raise
    except Exception as exc:
        raise InvalidFileError(
            "Could not open this Excel file. It may be damaged or password-protected."
        ) from exc

    sheets = list(worksheets)
    if sheet is not None and sheet not in worksheets:
        raise InvalidFileError(f"Sheet '{sheet}' was not found in this workbook.")
    try:
        for name in [sheet] if sheet is not None else sheets:
            try:
                rows = _read_sheet(worksheets[name])
            except InvalidFileError:
                raise
            except Exception as exc:
                raise InvalidFileError(f"Could not read sheet '{name}'.") from exc
            if len(rows) > 1:
                df, findings = _rows_to_frame(rows[0], rows[1:], blank=None, dtype=object)
                return LoadedTable(df, sheets=sheets, sheet=name, findings=findings)
    finally:
        workbook.close()

    if sheet is not None:
        raise InvalidFileError(f"Sheet '{sheet}' has no data rows.")
    raise InvalidFileError("No sheet in this workbook has data rows.")


def _read_sheet(worksheet: Any) -> list[tuple]:
    """Read the non-empty rows, never trusting the size the file claims to have."""
    worksheet.reset_dimensions()
    rows: list[tuple] = []
    width = n_chars = 0
    for n, row in enumerate(worksheet.iter_rows(values_only=True), start=1):
        if n > EXCEL_MAX_ROWS:
            raise InvalidFileError("This sheet has more rows than Excel allows.")
        used = len(row)
        while used and row[used - 1] is None:
            used -= 1
        if not used:
            continue
        rows.append(row[:used])
        width = max(width, used)
        _check_shape(len(rows) - 1, width)
        # Repeated text is stored once in the file but written out for every cell.
        n_chars += sum(len(v) for v in row if isinstance(v, str))
        _check_expanded_size(n_chars)
    return rows


# ---------- JSON ----------


def _load_json(file_like: BinaryIO) -> pd.DataFrame:
    try:
        text = file_like.read().decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise InvalidFileError(
            "Could not read the file's text encoding. Try saving it as UTF-8."
        ) from exc
    if not text.strip():
        raise InvalidFileError("The file is empty.")

    try:
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            lines = [line for line in text.split("\n") if line.strip()]
            try:
                data = [json.loads(line) for line in lines]
            except json.JSONDecodeError:
                raise InvalidFileError(
                    f"This file isn't valid JSON. The problem is near line {exc.lineno}, "
                    f"character {exc.colno}."
                ) from exc
        columns = _find_columns(data)
    except RecursionError as exc:
        raise InvalidFileError("This JSON is nested too deeply to read as a table.") from exc
    except InvalidFileError:
        raise
    except ValueError as exc:  # Python refuses integers of thousands of digits
        raise InvalidFileError("This JSON contains a number that is too long to read.") from exc

    if not columns:
        raise InvalidFileError("No columns found in the file.")
    # Object columns keep long integers exact, even next to missing values.
    names = _unique_names(columns)
    return pd.DataFrame(
        {name: pd.Series(values, dtype=object) for name, values in zip(names, columns.values())}
    )


def _is_records(value: Any) -> bool:
    return isinstance(value, list) and bool(value) and all(isinstance(v, dict) for v in value)


def _find_columns(data: Any) -> dict[str, list]:
    """Find the table inside parsed JSON, refusing to guess when it is ambiguous."""
    if _is_records(data):
        return _records_to_columns(data)
    if data == []:
        raise InvalidFileError("The file has no data rows.")
    if isinstance(data, dict) and data:
        values = list(data.values())
        record_lists = [v for v in values if _is_records(v)]
        if len(record_lists) == 1:
            return _records_to_columns(record_lists[0])
        if len(record_lists) > 1:
            names = ", ".join([k for k, v in data.items() if _is_records(v)][:5])
            raise InvalidFileError(
                f"This JSON holds several tables ({names}). Please upload one at a time."
            )
        # {"col": [1, 2]}
        if all(isinstance(v, list) and v for v in values) and len({len(v) for v in values}) == 1:
            _check_shape(len(values[0]), len(values))
            return data
        # {"col": {"0": 1, "1": 2}}, the default output of DataFrame.to_json()
        if all(isinstance(v, dict) and v for v in values):
            keys = list(values[0])
            if all(k.isdigit() for k in keys) and all(list(v) == keys for v in values):
                _check_shape(len(keys), len(values))
                return {col: list(v.values()) for col, v in data.items()}
        if not any(isinstance(v, (list, dict)) for v in values):
            return _records_to_columns([data])
    raise InvalidFileError("This JSON is not a table. Expected a list of records.")


def _records_to_columns(records: list[dict]) -> dict[str, list]:
    """Turn records into columns, naming nested values parent.child."""
    columns: dict[str, list] = {}

    def add(record: dict, prefix: str, row: int) -> None:
        for key, value in record.items():
            name = f"{prefix}{key}"
            if isinstance(value, dict) and value:
                add(value, f"{name}.", row)
                continue
            if name not in columns:
                _check_shape(len(records), len(columns) + 1)
                columns[name] = [None] * len(records)
            columns[name][row] = value

    for row, record in enumerate(records):
        add(record, "", row)
    return columns


# ---------- Parquet ----------


def _load_parquet(file_like: BinaryIO) -> pd.DataFrame:
    # pyarrow raises several unrelated exception types for damaged files.
    try:
        meta = pq.ParquetFile(file_like).metadata
        _check_shape(meta.num_rows, meta.num_columns)
        _check_expanded_size(
            sum(meta.row_group(i).total_byte_size for i in range(meta.num_row_groups))
        )
        _check_decoded_size(file_like, meta)
        file_like.seek(0)
        df = pd.read_parquet(file_like, engine="pyarrow", dtype_backend="numpy_nullable")
    except InvalidFileError:
        raise
    except Exception as exc:
        raise InvalidFileError("Could not read this Parquet file. It may be damaged.") from exc
    # pandas stores a meaningful index separately; keep it as ordinary columns.
    df = df.reset_index(drop=isinstance(df.index, pd.RangeIndex))
    if df.shape[1] == 0:
        raise InvalidFileError("No columns found in the file.")
    if df.shape[0] == 0:
        raise InvalidFileError("The file has headers but no data rows.")
    return df


def _check_decoded_size(file_like: BinaryIO, meta: Any) -> None:
    """Measure the real size of repeated text without ever expanding it."""
    schema = meta.schema
    leaves = [schema.column(i) for i in range(len(schema))]
    text_paths = [c.path for c in leaves if c.physical_type == "BYTE_ARRAY"]
    file_like.seek(0)
    total = 0
    parquet = pq.ParquetFile(file_like, read_dictionary=text_paths)
    for batch in parquet.iter_batches(batch_size=10_000):
        for column in batch.columns:
            total += _decoded_bytes(column)
            _check_expanded_size(total)


def _decoded_bytes(array: pa.Array) -> int:
    kind = array.type
    if pa.types.is_dictionary(kind):
        values = array.dictionary
        if len(values) == 0:
            return array.nbytes
        if pa.types.is_string(values.type) or pa.types.is_binary(values.type) \
                or pa.types.is_large_string(values.type) or pa.types.is_large_binary(values.type):
            lengths = pc.binary_length(values).cast(pa.int64())
            return array.nbytes + (pc.sum(lengths.take(array.indices)).as_py() or 0)
        return array.nbytes
    if pa.types.is_map(kind):
        return _decoded_bytes(array.keys) + _decoded_bytes(array.items)
    if pa.types.is_list(kind) or pa.types.is_large_list(kind) or pa.types.is_fixed_size_list(kind):
        return array.nbytes + _decoded_bytes(array.flatten())
    if pa.types.is_struct(kind):
        return sum(_decoded_bytes(child) for child in array.flatten())
    return array.nbytes


# ---------- tidying ----------


def _clean_text(value: str) -> str:
    """Replace halves of broken emoji, which cannot be written to any file."""
    return value.encode("utf-8", "replace").decode("utf-8")


def _unique_names(raw_names: Iterable) -> list[str]:
    names: list[str] = []
    seen: set[str] = set()
    next_suffix: Counter = Counter()
    for raw in raw_names:
        base = name = _clean_text(str(raw))
        while name in seen:
            next_suffix[base] += 1
            name = f"{base}.{next_suffix[base]}"
        seen.add(name)
        names.append(name)
    return names


def _normalise(df: pd.DataFrame) -> pd.DataFrame:
    """Give every column a unique text name and only simple, writable cells."""
    columns = {}
    for name, (_, series) in zip(_unique_names(df.columns), df.items()):
        if isinstance(series.dtype, pd.CategoricalDtype):
            series = pd.Series(np.asarray(series), index=series.index)
        if series.dtype == object:
            # Not series.map, which turns whole numbers next to blanks into decimals.
            series = pd.Series([_simple_cell(v) for v in series], index=series.index, dtype=object)
            if pd.api.types.infer_dtype(series, skipna=True) == "string":
                series = series.astype(TEXT)
            elif pd.api.types.infer_dtype(series, skipna=False) in ("integer", "floating", "boolean"):
                series = series.infer_objects()  # no blanks, so nothing changes but the memory used
        elif isinstance(series.dtype, pd.StringDtype):
            series = series.astype(TEXT)
        columns[name] = series
    return pd.DataFrame(columns)


def _simple_cell(value: Any) -> Any:
    if isinstance(value, np.ndarray):
        value = value.tolist()
    elif isinstance(value, (set, frozenset)):
        value = sorted(value, key=str)
    if isinstance(value, (list, dict, tuple)):
        value = json.dumps(value, ensure_ascii=False, default=str)
    if isinstance(value, bytes):
        value = value.decode("utf-8", "replace")
    if isinstance(value, str):
        return _clean_text(value)
    return value


# ---------- recognising types ----------

_NUMBER = re.compile(r"[+-]?(?:(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?|inf|infinity)", re.IGNORECASE)
_INTEGER = re.compile(r"[+-]?\d+")
_LEADING_ZERO = re.compile(r"[+-]?0\d+")
_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}.*)?")
_NUMERIC_DATE = re.compile(r"\d{1,2}([/.-])\d{1,2}\1\d{4}")


def prepare_for_analysis(original: pd.DataFrame) -> pd.DataFrame:
    """Return a copy with numbers, dates, yes/no values and blanks recognised.

    A column is converted only if every value fits. Codes with leading zeros and
    numbers too long to be held exactly stay as text.
    """
    typed = {}
    for name, series in original.items():
        dtype = series.dtype
        if isinstance(dtype, pd.StringDtype):
            series = _recognise_text(series)
        elif dtype == object:
            series = _recognise_objects(series)
        elif pd.api.types.is_bool_dtype(dtype):
            series = series.astype("boolean")
        elif pd.api.types.is_integer_dtype(dtype):
            series = _exact_integers(series)
        elif pd.api.types.is_float_dtype(dtype):
            series = pd.Series(series.to_numpy(dtype="float64", na_value=np.nan), index=series.index)
        elif not pd.api.types.is_datetime64_any_dtype(dtype):
            series = series.astype(object).map(str, na_action="ignore").astype(TEXT)
        typed[name] = series
    return pd.DataFrame(typed)


def _exact_integers(series: pd.Series) -> pd.Series:
    """Numbers for arithmetic, or text if converting would change their digits."""
    present = series.dropna()
    if len(present) and max(abs(int(present.max())), abs(int(present.min()))) > MAX_EXACT_INT:
        return series.astype(object).map(str, na_action="ignore").astype(TEXT)
    if len(present) == len(series):
        return series.astype("int64")
    return pd.Series(pd.to_numeric(series, errors="coerce").to_numpy("float64", na_value=np.nan))


def _recognise_objects(series: pd.Series) -> pd.Series:
    """Type a column of mixed Python values, as found in Excel and JSON files."""
    blank = series.map(lambda v: isinstance(v, str) and not v.strip()).astype(bool)
    series = series.mask(blank | series.isna(), None)
    marker = series.map(lambda v: isinstance(v, str) and v.strip().lower() in EMPTY_MARKERS)
    values = series[~(marker.astype(bool) | series.isna())]
    kind = pd.api.types.infer_dtype(values, skipna=True)

    if kind == "integer":
        # Not via float, so that long numbers next to blanks keep every digit.
        if max(abs(v) for v in values) > MAX_EXACT_INT:
            return values.map(str).reindex(series.index).astype(TEXT)
        return pd.to_numeric(values.astype("int64")).reindex(series.index)
    if kind in ("floating", "mixed-integer-float", "decimal"):
        try:
            return values.astype("float64").reindex(series.index)
        except OverflowError:
            pass
    elif kind == "boolean":
        return values.astype("boolean").reindex(series.index)
    elif kind in ("date", "datetime"):
        try:
            dates = pd.to_datetime(values, errors="coerce")
        except (ValueError, TypeError):  # e.g. mixed time zones
            dates = None
        if dates is not None and pd.api.types.is_datetime64_any_dtype(dates) and dates.notna().all():
            return dates.reindex(series.index)
    return series.map(str, na_action="ignore").astype(TEXT)


def _recognise_text(series: pd.Series) -> pd.Series:
    # Only distinct values are examined. A tiny file can repeat one long value a
    # million times, but it cannot hold more distinct text than its own size.
    codes, distinct = pd.factorize(series)
    distinct = pd.Series(np.asarray(distinct, dtype=object), dtype=object)
    stripped = distinct.map(str.strip)
    present = stripped[stripped != ""]
    values = present[~present.str.lower().isin(EMPTY_MARKERS)] if len(present) else present

    if len(values):
        converted = _numbers_from_text(values)
        if converted is None and values.str.lower().isin(["true", "false"]).all():
            converted = (values.str.lower() == "true").astype("boolean")
        if converted is None:
            converted = _dates_from_text(values)
        if converted is not None:
            if len(values) < len(distinct) or (codes < 0).any():
                # One extra, empty entry at the end for the cells without a value.
                converted = converted.reindex(range(len(distinct) + 1))
                codes = np.where(codes < 0, len(distinct), codes)
            return converted.take(codes).set_axis(series.index)
    if len(present) == len(distinct):
        return series
    blank = distinct.index[stripped == ""]
    return series.mask(np.isin(codes, blank))


def _all_match(pattern: re.Pattern, values: pd.Series) -> bool:
    return all(len(v) <= MAX_PATTERN_CHARS and pattern.fullmatch(v) for v in values)


def _numbers_from_text(values: pd.Series) -> pd.Series | None:
    if not _all_match(_NUMBER, values) or any(_LEADING_ZERO.fullmatch(v) for v in values):
        return None
    if _all_match(_INTEGER, values):
        if max(len(v) for v in values) > 15 and any(abs(int(v)) > MAX_EXACT_INT for v in values):
            return None
        return values.astype("int64")
    return values.astype("float64")


def _dates_from_text(values: pd.Series) -> pd.Series | None:
    """Parse dates only if every value fits one unambiguous format."""
    if _all_match(_ISO_DATE, values):
        formats = ["ISO8601"]
    elif _all_match(_NUMERIC_DATE, values):
        sep = _NUMERIC_DATE.fullmatch(values.iloc[0]).group(1)
        formats = [f"%d{sep}%m{sep}%Y", f"%m{sep}%d{sep}%Y"]
    else:
        return None

    matches = []
    for fmt in formats:
        try:
            parsed = pd.to_datetime(values, format=fmt, errors="coerce")
        except ValueError:  # e.g. mixed time zones
            continue
        if pd.api.types.is_datetime64_any_dtype(parsed) and parsed.notna().all():
            matches.append(parsed)
    if not matches or not all(m.equals(matches[0]) for m in matches):
        return None
    return matches[0]
