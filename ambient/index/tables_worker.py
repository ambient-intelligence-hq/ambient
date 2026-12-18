"""Runs one request against a collection's tables file. Started as its own
process with an empty environment (see ``ambient.index.tables``), so the SQL it
runs has no credentials to find. Standalone on purpose: imports only duckdb.

stdin:  {"db": path, "op": "describe" | "query", "sql": str, "max_rows": int,
         "timeout_s": float, "memory_mb": int}
stdout: one JSON object, ``{"error": ...}`` on failure.
"""
import json
import sys
import threading


def _open(req):
    import duckdb
    db = duckdb.connect(req["db"], read_only=True)
    db.execute(f"SET memory_limit='{int(req.get('memory_mb') or 256)}MB'")
    db.execute("SET threads=2")
    db.execute("SET enable_progress_bar=false")
    # No files, no network, no extensions; then the settings can't be changed back.
    db.execute("SET enable_external_access=false")
    db.execute("SET lock_configuration=true")
    return db


def describe(db) -> dict:
    notes = dict(db.execute("SELECT table_name, note FROM _about").fetchall())
    names = [r[0] for r in db.execute(
        "SELECT table_name FROM information_schema.tables WHERE table_schema = 'main' ORDER BY 1").fetchall()]
    tables = []
    for name in names:
        if name.startswith("_"):
            continue
        cols = db.execute(f'DESCRIBE "{name}"').fetchall()
        rows = db.execute(f'SELECT count(*) FROM "{name}"').fetchall()[0][0]
        cur = db.execute(f'SELECT * FROM "{name}" LIMIT 2')
        tables.append({"name": name, "note": notes.get(name), "rows": rows,
                       "columns": [{"name": c[0], "type": c[1]} for c in cols],
                       "sample": [dict(zip([d[0] for d in cur.description], r)) for r in cur.fetchall()]})
    return {"tables": tables}


def query(db, req) -> dict:
    max_rows = int(req.get("max_rows") or 500)
    timed_out = threading.Event()

    def stop():
        timed_out.set()
        db.interrupt()

    timer = threading.Timer(float(req.get("timeout_s") or 5.0), stop)
    timer.start()
    try:
        cur = db.execute(req["sql"])
        if cur.description is None:
            return {"columns": [], "rows": [], "truncated": False}
        rows = cur.fetchmany(max_rows + 1)
    except Exception:
        if timed_out.is_set():
            return {"error": "the query took too long and was stopped", "code": "timeout"}
        raise
    finally:
        timer.cancel()
    return {"columns": [d[0] for d in cur.description], "rows": [list(r) for r in rows[:max_rows]],
            "truncated": len(rows) > max_rows}


def main() -> None:
    try:
        req = json.load(sys.stdin)
        db = _open(req)
        out = describe(db) if req.get("op") == "describe" else query(db, req)
    except Exception as exc:  # noqa: BLE001 - every failure goes back as JSON
        first = (str(exc).strip().splitlines() or [""])[0]
        out = {"error": f"{type(exc).__name__}: {first}"[:500], "code": "query_failed"}
    json.dump(out, sys.stdout, default=str)


if __name__ == "__main__":
    main()
