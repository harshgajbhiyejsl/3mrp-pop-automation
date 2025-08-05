"""
MRP Excel → Postgres wide-table loader

• One table per forecast month  : <mon><YYYY>_wide  (jul2025_wide, oct2025_wide…)
• Three rolling buckets/upload  : b<n>m0_DDMMYYYY, b<n>m1_DDMMYYYY, b<n>m2_DDMMYYYY
• Idempotent UPSERT keyed on 10 identifier columns
"""

from __future__ import annotations

import datetime as dt
import os
import re
from functools import lru_cache
from pathlib import Path
from typing import List

import pandas as pd
from dotenv import load_dotenv
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

from utils.config import MRP_UPLOAD_DIR
from utils.file_hash import sha256

# ────────────────────── ENV & ENGINE ──────────────────────
load_dotenv()                                           # reads DB_* from .env


@lru_cache(maxsize=1)
def get_engine() -> Engine:
    return create_engine(
        f"postgresql+psycopg2://"
        f"{os.getenv('DB_USER')}:{os.getenv('DB_PASSWORD')}"
        f"@{os.getenv('DB_HOST')}:{os.getenv('DB_PORT')}/{os.getenv('DB_NAME')}",
        pool_pre_ping=True,
    )


# ────────────────────── CONSTANTS ────────────────────────
_RE_YYYYMM    = re.compile(r"(\d{6})")                  # 202507
_RE_DDMMYYYY  = re.compile(r"(\d{8})")                  # 01072025

ID_COLS: List[str] = [
    "segment", "plant", "deptt", "product", "product_2",
    "sub_product", "grade", "finish", "series", "series_2",
]


# ────────────────────── HELPERS ──────────────────────────
def first_of_month(d: dt.date, offset: int = 0) -> dt.date:
    y = d.year + (d.month - 1 + offset) // 12
    m = (d.month - 1 + offset) % 12 + 1
    return dt.date(y, m, 1)


def bucket_labels(upload_dt: dt.date, nth_upload: int) -> list[str]:
    suffix = upload_dt.strftime("%d%m%Y")
    return [f"b{nth_upload}m{i}_{suffix}" for i in range(3)]


def month_table_name(anchor_yyyymm: str) -> str:
    yr = anchor_yyyymm[:4];  mo = int(anchor_yyyymm[4:])
    mon_txt = dt.date(1900, mo, 1).strftime("%b").lower()
    return f"{mon_txt}{yr}_wide"


# ────────────────────── INGEST ONE FILE ─────────────────
def ingest_one_file(path: Path | str) -> None:
    p = Path(path).resolve()
    if not p.exists():
        raise FileNotFoundError(p)

    # 1️⃣ parse filename parts
    m_yyyymm, m_ddmmyyyy = _RE_YYYYMM.search(p.stem), _RE_DDMMYYYY.search(p.stem)
    if not (m_yyyymm and m_ddmmyyyy):
        raise ValueError("Filename must contain YYYYMM and DDMMYYYY parts")

    anchor     = m_yyyymm.group(1)                              # 202507
    upload_dt  = dt.datetime.strptime(m_ddmmyyyy.group(1), "%d%m%Y").date()
    tbl        = month_table_name(anchor)                       # jul2025_wide
    file_hash  = sha256(p)
    eng        = get_engine()

    # 2️⃣ duplicate guard (Python side)
    with eng.begin() as c:
        if c.execute(
            text(
                "SELECT 1 FROM upload_versions "
                "WHERE table_name = :t AND upload_date = :d"
            ),
            {"t": tbl, "d": upload_dt},
        ).first():
            print(f"[SKIP] {p.name} already ingested for {upload_dt}")
            return

        nth_upload = (
            c.execute(
                text("SELECT COUNT(*) FROM upload_versions WHERE table_name = :t"),
                {"t": tbl},
            ).scalar()
            or 0
        )
        buckets = bucket_labels(upload_dt, nth_upload)

        # 3️⃣ create/extend forecast-month table
        c.exec_driver_sql(
            f"""
            CREATE TABLE IF NOT EXISTS {tbl} (
                segment      text,
                plant        text,
                deptt        text,
                product      text,
                product_2    text,
                sub_product  text,
                grade        text,
                finish       text,
                series       text,
                series_2     text,
                upload_date  date,
                file_hash    char(64),
                PRIMARY KEY (
                    segment, plant, deptt, product, product_2,
                    sub_product, grade, finish, series, series_2
                )
            );
            """
        )
        c.exec_driver_sql(
            f'CREATE INDEX IF NOT EXISTS idx_{tbl}_ul_dt ON {tbl}(upload_date);'
        )
        for col in buckets:
            c.exec_driver_sql(
                f'ALTER TABLE {tbl} ADD COLUMN IF NOT EXISTS "{col}" numeric;'
            )

    # 4️⃣ read & reshape Excel
    df = pd.read_excel(p)

    sheet_months = [first_of_month(upload_dt, i).strftime("%b") for i in range(3)]
    df = df.rename(columns=dict(zip(sheet_months, buckets)), errors="ignore")

    for col in buckets:
        if col not in df.columns:
            df[col] = None

    df.drop(columns=[m for m in ("Jul", "Aug", "Sep") if m in df.columns],
            inplace=True)

    df.rename(
        columns={
            "Segment": "segment", "PLANT": "plant", "Deptt": "deptt",
            "Product": "product", "Product 2": "product_2",
            "Sub-Product": "sub_product", "Grade": "grade",
            "Finish": "finish", "Series": "series", "Series2": "series_2",
        },
        inplace=True,
    )

    # 5️⃣ add unforeseen columns on the fly
    with eng.begin() as c:
        for col in df.columns:
            if col in ID_COLS or col in buckets:
                continue
            sql_type = "text" if df[col].dtype == object else "numeric"
            c.exec_driver_sql(
                f'ALTER TABLE {tbl} ADD COLUMN IF NOT EXISTS "{col}" {sql_type};'
            )

    # 6️⃣ UPSERT
    df["upload_date"] = upload_dt
    df["file_hash"]   = file_hash

    cols          = list(df.columns)
    col_list      = ", ".join(f'"{c}"' for c in cols)
    placeholders  = ", ".join(f':{c}' for c in cols)
    update_clause = ", ".join(
        f'"{c}" = EXCLUDED."{c}"' for c in cols if c not in ID_COLS
    )

    with eng.begin() as c:
        c.execute(
            text(
                f"""
                INSERT INTO {tbl} ({col_list})
                VALUES ({placeholders})
                ON CONFLICT ({", ".join(ID_COLS)})
                DO UPDATE SET {update_clause};
                """
            ),
            df.to_dict(orient="records"),
        )

    # 7️⃣ lineage log (UNIQUE enforced by uq_tbl_date)
    with eng.begin() as c:
        c.execute(
            text(
                "INSERT INTO upload_versions "
                "(file_hash, table_name, upload_date, row_count) "
                "VALUES (:h, :t, :d, :n)"
            ),
            {"h": file_hash, "t": tbl, "d": upload_dt, "n": len(df)},
        )

    print(
        f"[OK] {p.name} → {len(df):,} rows (upserted) → {tbl} "
        f"({', '.join(buckets)})"
    )


# ────────────────────── BATCH ENTRYPOINT ─────────────────
def batch_ingest(folder: Path | str = MRP_UPLOAD_DIR) -> None:
    for fp in Path(folder).glob("*.xlsx"):
        try:
            ingest_one_file(fp)
        except Exception as exc:
            print(f"[ERROR] {fp.name}: {exc}")


if __name__ == "__main__":
    batch_ingest()
