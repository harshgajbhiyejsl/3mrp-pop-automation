"""
POP Excel → Postgres loader (one table per file)

• Table name pattern  : pop_<DDMMYYYY>  (e.g. pop_01072025)
• Header clean-up, duplicate suffixes, ≤60 chars
• Auto-detects date columns → timestamp; numbers → numeric
• Bulk load with COPY FROM STDIN
• Duplicate-file guard keyed on table + file_hash
"""

from __future__ import annotations

import datetime as dt
import io
import re
from collections import defaultdict
from pathlib import Path

import numpy as np
import pandas as pd
from sqlalchemy import text
from sqlalchemy.engine import Engine

from data_intake.mrp_loader import get_engine
from utils.config import POP_UPLOAD_DIR, DATE_FMT_DMY
from utils.file_hash import sha256

MAX_LEN = 60
DATE_HINTS = ("date", "delv", "due")

# ────────────── header helpers ──────────────
def normalize(col: str) -> str:
    col = col.strip().lower()
    col = re.sub(r"[ .]+", "_", col)
    col = re.sub(r"[^a-z0-9_]", "", col)
    col = re.sub(r"_+", "_", col).rstrip("_")
    return col[:MAX_LEN]


def make_unique(cols: list[str]) -> list[str]:
    cnt = defaultdict(int)
    out = []
    for c in cols:
        n = cnt[c]
        out.append(c if n == 0 else f"{c}_{n}")
        cnt[c] += 1
    return out


# ────────────── data cleaners ──────────────
def strip_strings(df: pd.DataFrame) -> None:
    for col in df.select_dtypes(include=["object"]).columns:
        df[col] = df[col].astype(str).str.strip()


def coerce_dates(df: pd.DataFrame) -> None:
    for col in df.columns:
        if any(k in col.lower() for k in DATE_HINTS):
            df[col] = pd.to_datetime(df[col], errors="coerce")


def sql_type(dtype) -> str:
    if np.issubdtype(dtype, np.datetime64):
        return "timestamp"
    if np.issubdtype(dtype, np.number):
        return "numeric"
    return "text"


# ────────────── INGEST ONE FILE ──────────────
def ingest_one_file(path: Path | str) -> None:
    p = Path(path).resolve()
    if not p.exists():
        raise FileNotFoundError(p)

    m = re.search(r"(\d{8})", p.stem)           # DDMMYYYY
    if not m:
        raise ValueError("Filename must contain date in DDMMYYYY")

    d8        = m.group(1)
    tbl       = f"pop_{d8}"
    txn_date  = dt.datetime.strptime(d8, DATE_FMT_DMY).date()
    file_hash = sha256(p)
    eng: Engine = get_engine()

    with eng.begin() as c:
        if c.execute(
            text("SELECT 1 FROM upload_versions "
                 "WHERE file_hash = :h AND table_name = :t"),
            {"h": file_hash, "t": tbl},
        ).first():
            print(f"[SKIP] {p.name} already ingested")
            return

        df = pd.read_excel(p)
        df.columns = make_unique([normalize(col) for col in df.columns])
        strip_strings(df)
        coerce_dates(df)

        c.exec_driver_sql(
            f"CREATE TABLE IF NOT EXISTS {tbl} ("
            "txn_date date, file_hash char(64));"
        )
        for col in df.columns:
            c.exec_driver_sql(
                f'ALTER TABLE {tbl} ADD COLUMN IF NOT EXISTS "{col}" '
                f"{sql_type(df[col].dtype)};"
            )

    # COPY bulk load
    df["txn_date"]  = txn_date
    df["file_hash"] = file_hash

    buf = io.StringIO()
    df.to_csv(buf, index=False, header=False)
    buf.seek(0)

    raw = eng.raw_connection()
    try:
        cur = raw.cursor()
        try:
            cur.copy_expert(
                sql=f"COPY {tbl} ({', '.join(df.columns)}) FROM STDIN WITH CSV",
                file=buf,
            )
        finally:
            cur.close()
        raw.commit()
    finally:
        raw.close()

    # lineage log
    with eng.begin() as c:
        c.execute(
            text(
                "INSERT INTO upload_versions "
                "(file_hash, table_name, upload_date, row_count) "
                "VALUES (:h, :t, :d, :n)"
            ),
            {"h": file_hash, "t": tbl, "d": txn_date, "n": len(df)},
        )

    print(f"[OK] {p.name} → {len(df):,} rows → {tbl}")


# ────────────── BATCH ENTRYPOINT ──────────────
def batch_ingest(folder: Path | str = POP_UPLOAD_DIR) -> None:
    for fp in Path(folder).glob("*.xlsx"):
        try:
            ingest_one_file(fp)
        except Exception as exc:
            print(f"[ERROR] {fp.name}: {exc}")


if __name__ == "__main__":
    batch_ingest()
