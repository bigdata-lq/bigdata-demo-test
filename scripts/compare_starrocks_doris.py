#!/usr/bin/env python3
"""
Compare data consistency between StarRocks and Doris tables.
- Validates total row counts (overall and per-partition for partitioned tables)
- Randomly samples N rows from each side and compares full-row equality
- Assumes identical schemas and primary key/order keys across both sides

Usage:
  python compare_starrocks_doris.py \
    --sr-host localhost --sr-port 9030 --sr-user root --sr-password pwd --sr-db db --sr-table tbl \
    --do-host localhost --do-port 9030 --do-user root --do-password pwd --do-db db --do-table tbl \
    --sample-rows 10

Partition awareness:
- For partitioned tables, the script detects partitions and compares counts per partition.
- Sampling can be done per-partition to increase coverage if --sample-per-partition is set.

Notes:
- Requires MySQL protocol access to both StarRocks and Doris (MySQL wire compatible).
- Provide optional --where to constrain the scope (e.g., a date range) identically on both sides.
- For sampling equality, specify --key-columns (comma-separated) to use deterministic ORDER BY for sampling; otherwise RAND() sampling is used.
"""

from __future__ import annotations

import argparse
import random
import sys
from typing import Dict, List, Optional, Sequence, Tuple

import pymysql


def connect_mysql(host: str, port: int, user: str, password: str, database: Optional[str] = None):
    return pymysql.connect(
        host=host,
        port=port,
        user=user,
        password=password,
        database=database,
        charset="utf8mb4",
        cursorclass=pymysql.cursors.DictCursor,
        autocommit=True,
        read_timeout=60,
        write_timeout=60,
        connect_timeout=10,
    )


def fetch_one(conn, sql: str, params: Optional[Sequence] = None) -> Optional[Dict]:
    with conn.cursor() as cur:
        cur.execute(sql, params or ())
        return cur.fetchone()


def fetch_all(conn, sql: str, params: Optional[Sequence] = None) -> List[Dict]:
    with conn.cursor() as cur:
        cur.execute(sql, params or ())
        return list(cur.fetchall())


def quote_ident(name: str) -> str:
    # Simple identifier quoting with backticks
    return f"`{name.replace('`', '``')}`"


def detect_partitions(conn, db: str, table: str) -> List[str]:
    """Return list of partition names if table is partitioned, else empty list.
    Works for StarRocks/Doris via information_schema.PARTITIONS if available.
    """
    sql = (
        "SELECT PARTITION_NAME FROM information_schema.PARTITIONS "
        "WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s AND PARTITION_NAME IS NOT NULL"
    )
    rows = fetch_all(conn, sql, (db, table))
    partitions = [r["PARTITION_NAME"] for r in rows if r.get("PARTITION_NAME")]
    # Deduplicate and sort for stability
    return sorted(set(partitions))


def get_columns(conn, db: str, table: str) -> List[str]:
    sql = (
        "SELECT COLUMN_NAME FROM information_schema.COLUMNS "
        "WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s ORDER BY ORDINAL_POSITION"
    )
    rows = fetch_all(conn, sql, (db, table))
    return [r["COLUMN_NAME"] for r in rows]


def get_row_count(conn, db: str, table: str, where: Optional[str]) -> int:
    sql = f"SELECT COUNT(*) AS cnt FROM {quote_ident(db)}.{quote_ident(table)}"
    if where:
        sql += f" WHERE {where}"
    row = fetch_one(conn, sql)
    return int(row["cnt"]) if row else 0


def get_row_count_partition(conn, db: str, table: str, partition: str, where: Optional[str]) -> int:
    # Partition hint using PARTITION syntax supported by MySQL dialect in StarRocks/Doris
    sql = (
        f"SELECT COUNT(*) AS cnt FROM {quote_ident(db)}.{quote_ident(table)} PARTITION ({quote_ident(partition)})"
    )
    if where:
        sql += f" WHERE {where}"
    row = fetch_one(conn, sql)
    return int(row["cnt"]) if row else 0


def sample_rows(
    conn,
    db: str,
    table: str,
    columns: List[str],
    sample_rows: int,
    where: Optional[str],
    key_columns: Optional[List[str]] = None,
    partition: Optional[str] = None,
) -> List[Tuple]:
    cols = ",".join(quote_ident(c) for c in columns)
    base = f"SELECT {cols} FROM {quote_ident(db)}.{quote_ident(table)}"
    if partition:
        base += f" PARTITION ({quote_ident(partition)})"
    if where:
        base += f" WHERE {where}"
    if key_columns:
        order_by = ",".join(quote_ident(c) for c in key_columns)
        sql = f"{base} ORDER BY {order_by} LIMIT %s"
        params = (sample_rows,)
    else:
        # Use RAND() for random sampling
        sql = f"{base} ORDER BY RAND() LIMIT %s"
        params = (sample_rows,)
    rows = fetch_all(conn, sql, params)
    # Return tuples for easy set comparison
    return [tuple(row[c] for c in columns) for row in rows]


def compare_counts(
    sr_conn,
    do_conn,
    db: str,
    table: str,
    where: Optional[str],
) -> Tuple[bool, str]:
    sr_cnt = get_row_count(sr_conn, db, table, where)
    do_cnt = get_row_count(do_conn, db, table, where)
    ok = sr_cnt == do_cnt
    msg = f"row_count: starrocks={sr_cnt}, doris={do_cnt} -> {'OK' if ok else 'MISMATCH'}"
    return ok, msg


def compare_counts_by_partition(
    sr_conn,
    do_conn,
    db: str,
    table: str,
    where: Optional[str],
    partitions: List[str],
) -> Tuple[bool, List[str]]:
    details = []
    all_ok = True
    for p in partitions:
        sr_cnt = get_row_count_partition(sr_conn, db, table, p, where)
        do_cnt = get_row_count_partition(do_conn, db, table, p, where)
        ok = sr_cnt == do_cnt
        details.append(
            f"partition={p} row_count: starrocks={sr_cnt}, doris={do_cnt} -> {'OK' if ok else 'MISMATCH'}"
        )
        if not ok:
            all_ok = False
    return all_ok, details


def compare_samples(
    sr_conn,
    do_conn,
    db: str,
    table: str,
    sample_n: int,
    where: Optional[str],
    key_columns: Optional[List[str]] = None,
    sample_per_partition: bool = False,
) -> Tuple[bool, List[str]]:
    columns = get_columns(sr_conn, db, table)
    sr_partitions = detect_partitions(sr_conn, db, table)
    do_partitions = detect_partitions(do_conn, db, table)

    if set(sr_partitions) != set(do_partitions):
        return False, [
            "Partition sets differ between StarRocks and Doris:",
            f"starrocks={sr_partitions}",
            f"doris={do_partitions}",
        ]

    messages: List[str] = []
    overall_ok = True

    if sample_per_partition and sr_partitions:
        for p in sr_partitions:
            sr_rows = sample_rows(sr_conn, db, table, columns, sample_n, where, key_columns, partition=p)
            do_rows = sample_rows(do_conn, db, table, columns, sample_n, where, key_columns, partition=p)
            ok = set(sr_rows) == set(do_rows)
            messages.append(
                f"partition={p} sample_compare({len(sr_rows)} vs {len(do_rows)} rows) -> {'OK' if ok else 'MISMATCH'}"
            )
            if not ok:
                # Provide up to 3 diff examples
                diff_sr = [r for r in sr_rows if r not in set(do_rows)]
                diff_do = [r for r in do_rows if r not in set(sr_rows)]
                messages.append(f"  only_in_starrocks (up to 3): {diff_sr[:3]}")
                messages.append(f"  only_in_doris    (up to 3): {diff_do[:3]}")
                overall_ok = False
    else:
        sr_rows = sample_rows(sr_conn, db, table, columns, sample_n, where, key_columns)
        do_rows = sample_rows(do_conn, db, table, columns, sample_n, where, key_columns)
        ok = set(sr_rows) == set(do_rows)
        messages.append(
            f"global sample_compare({len(sr_rows)} vs {len(do_rows)} rows) -> {'OK' if ok else 'MISMATCH'}"
        )
        if not ok:
            diff_sr = [r for r in sr_rows if r not in set(do_rows)]
            diff_do = [r for r in do_rows if r not in set(sr_rows)]
            messages.append(f"  only_in_starrocks (up to 3): {diff_sr[:3]}")
            messages.append(f"  only_in_doris    (up to 3): {diff_do[:3]}")
            overall_ok = False

    return overall_ok, messages


def main():
    parser = argparse.ArgumentParser(description="Compare StarRocks and Doris data consistency")

    # StarRocks connection
    parser.add_argument("--sr-host", required=True)
    parser.add_argument("--sr-port", type=int, default=9030)
    parser.add_argument("--sr-user", required=True)
    parser.add_argument("--sr-password", required=True)
    parser.add_argument("--sr-db", required=True)
    parser.add_argument("--sr-table", required=True)

    # Doris connection
    parser.add_argument("--do-host", required=True)
    parser.add_argument("--do-port", type=int, default=9030)
    parser.add_argument("--do-user", required=True)
    parser.add_argument("--do-password", required=True)
    parser.add_argument("--do-db", required=True)
    parser.add_argument("--do-table", required=True)

    # Options
    parser.add_argument("--sample-rows", type=int, default=10, help="Number of rows to sample")
    parser.add_argument(
        "--sample-per-partition",
        action="store_true",
        help="Sample and compare rows for each partition separately",
    )
    parser.add_argument(
        "--key-columns",
        type=str,
        default=None,
        help="Comma-separated key columns to order by for deterministic sampling",
    )
    parser.add_argument(
        "--where",
        type=str,
        default=None,
        help="Optional WHERE predicate applied identically to both sides",
    )

    args = parser.parse_args()

    key_columns: Optional[List[str]] = None
    if args.key_columns:
        key_columns = [c.strip() for c in args.key_columns.split(",") if c.strip()]

    # Connect
    try:
        sr_conn = connect_mysql(args.sr_host, args.sr_port, args.sr_user, args.sr_password, args.sr_db)
        do_conn = connect_mysql(args.do_host, args.do_port, args.do_user, args.do_password, args.do_db)
    except Exception as e:
        print(f"Connection error: {e}", file=sys.stderr)
        sys.exit(2)

    # Detect partitions
    sr_partitions = detect_partitions(sr_conn, args.sr_db, args.sr_table)

    print("== Count Check ==")
    ok_global, msg_global = compare_counts(sr_conn, do_conn, args.sr_db, args.sr_table, args.where)
    print(msg_global)

    if sr_partitions:
        print("== Partition Count Check ==")
        ok_p, details = compare_counts_by_partition(
            sr_conn, do_conn, args.sr_db, args.sr_table, args.where, sr_partitions
        )
        for line in details:
            print(line)
    else:
        ok_p = True
        print("Table is non-partitioned or PARTITIONS metadata unavailable.")

    print("== Sample Check ==")
    ok_sample, sample_msgs = compare_samples(
        sr_conn,
        do_conn,
        args.sr_db,
        args.sr_table,
        args.sample_rows,
        args.where,
        key_columns=key_columns,
        sample_per_partition=args.sample_per_partition,
    )
    for line in sample_msgs:
        print(line)

    all_ok = ok_global and ok_p and ok_sample
    print(f"RESULT: {'CONSISTENT' if all_ok else 'INCONSISTENT'}")
    sys.exit(0 if all_ok else 1)


if __name__ == "__main__":
    main()
