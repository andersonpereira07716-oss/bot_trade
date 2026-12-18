import sqlite3
from pathlib import Path

DB = Path("bot_trade.db")
LOGS = Path("logs")

def main():
    print("=== AUDITORIA BOT_TRADE ===")
    if not DB.exists():
        print("DB: ausente (bot_trade.db ainda não criado)")
    else:
        with sqlite3.connect(DB) as conn:
            ok = conn.execute("PRAGMA integrity_check;").fetchone()[0]
            tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
            print(f"DB integrity_check: {ok} | tabelas: {', '.join(tables)}")
            for t in ("state", "fills", "backtest_runs", "walk_forward_runs"):
                if t in tables:
                    cnt = conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                    print(f"  - {t}: {cnt} registros")
            if "state" in tables:
                st = conn.execute("SELECT * FROM state WHERE id=1").fetchone()
                print(f"  - state(1): {st}")

    if LOGS.exists():
        for p in sorted(LOGS.glob("*.log")):
            lines = p.read_text(errors="replace").splitlines()
            errs = [l for l in lines if "error" in l.lower() or "traceback" in l.lower() or "erro" in l.lower()]
            print(f"LOG {p.name}: {len(lines)} linhas | erros/traces: {len(errs)}")
            for e in errs[-3:]:
                print(f"    ! {e[:160]}")

if __name__ == "__main__":
    main()
