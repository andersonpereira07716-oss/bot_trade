from __future__ import annotations

import argparse
import os
import re
import sqlite3
import time
from typing import Optional, Tuple

KNOWN_INTERVALS = {"1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "6h", "8h", "12h", "1d", "3d", "1w", "1M"}


def parse_legacy_key(raw: str) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """
    Tenta extrair (symbol, strategy, interval) de chaves com sufixo, ex.:
    - SOLUSDT_1d_ma_cross -> ('SOLUSDT', 'ma_cross', '1d')
    - BTCUSDT-4h-ema_rsi  -> ('BTCUSDT', 'ema_rsi', '4h')
    """
    text = (raw or "").strip()
    if not text:
        return None, None, None

    parts = re.split(r"[_-]+", text)
    symbol = parts[0].upper() if parts and re.fullmatch(r"[A-Z0-9]{4,20}", parts[0].upper()) else None

    interval: Optional[str] = None
    interval_idx: Optional[int] = None
    for i, tok in enumerate(parts[1:], start=1):
        norm = tok if tok == "1M" else tok.lower()
        if norm in KNOWN_INTERVALS:
            interval = norm
            interval_idx = i
            break

    strategy: Optional[str] = None
    if interval_idx is not None and interval_idx + 1 < len(parts):
        strategy = "_".join(parts[interval_idx + 1 :]).lower() or None
    elif len(parts) >= 2:
        strategy = "_".join(parts[1:]).lower() or None

    return symbol, strategy, interval


def backup_sqlite(src_path: str, backup_dir: str) -> str:
    os.makedirs(backup_dir, exist_ok=True)
    ts = time.strftime("%Y%m%d_%H%M%S")
    dst_path = os.path.join(backup_dir, f"{os.path.basename(src_path)}.pre_wf_mig_{ts}.bak")
    src = sqlite3.connect(src_path, timeout=10.0)
    dst = sqlite3.connect(dst_path)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    return dst_path


def table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    rows = conn.execute(f"PRAGMA table_info({table});").fetchall()
    return {r[1] for r in rows}


def migrate(db_path: str, source_col: str = "run_key", dry_run: bool = True) -> None:
    conn = sqlite3.connect(db_path, timeout=10.0)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA busy_timeout=5000;")

    obj = conn.execute(
        "SELECT type FROM sqlite_master WHERE name='walk_forward_runs';"
    ).fetchone()
    if not obj:
        raise RuntimeError("Tabela/view walk_forward_runs nao encontrada.")

    cols = table_columns(conn, "walk_forward_runs")
    if source_col not in cols:
        raise RuntimeError(f"Coluna de origem '{source_col}' nao existe. Colunas: {sorted(cols)}")

    added = []
    for col in ("symbol", "strategy", "interval"):
        if col not in cols:
            added.append(col)
            if not dry_run:
                conn.execute(f"ALTER TABLE walk_forward_runs ADD COLUMN {col} TEXT;")

    select_cols = ["rowid", source_col] + [c for c in ("symbol", "strategy", "interval") if c in cols]
    rows = conn.execute(f"SELECT {', '.join(select_cols)} FROM walk_forward_runs;").fetchall()

    updates = 0
    unresolved = 0
    for row in rows:
        rowid = row[0]
        raw_val = row[1]
        existing_map = dict(zip(select_cols[2:], row[2:]))
        p_sym, p_strat, p_int = parse_legacy_key(str(raw_val or ""))

        new_sym = existing_map.get("symbol") or p_sym
        new_strat = existing_map.get("strategy") or p_strat
        new_int = existing_map.get("interval") or p_int

        if not (new_sym and new_strat and new_int):
            unresolved += 1

        if (new_sym, new_strat, new_int) != (
            existing_map.get("symbol"),
            existing_map.get("strategy"),
            existing_map.get("interval"),
        ):
            updates += 1
            if not dry_run:
                conn.execute(
                    """
                    UPDATE walk_forward_runs
                    SET symbol = COALESCE(symbol, ?),
                        strategy = COALESCE(strategy, ?),
                        interval = COALESCE(interval, ?)
                    WHERE rowid = ?;
                    """,
                    (new_sym, new_strat, new_int, rowid),
                )

    if not dry_run:
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_wf_runs_triple
            ON walk_forward_runs (symbol, strategy, interval);
            """
        )
        conn.commit()

    integrity = conn.execute("PRAGMA integrity_check;").fetchone()[0]
    conn.close()

    print(
        f"mode={'DRY_RUN' if dry_run else 'APPLIED'} total_rows={len(rows)} "
        f"added_cols={added} updates={updates} unresolved={unresolved} integrity={integrity}"
    )


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="bot_trade.db")
    ap.add_argument("--source-col", default="run_key")
    ap.add_argument("--backup-dir", default="backups")
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    if args.apply:
        bak = backup_sqlite(args.db, args.backup_dir)
        print(f"[OK] backup criado: {bak}")

    migrate(args.db, source_col=args.source_col, dry_run=not args.apply)


if __name__ == "__main__":
    main()
