"""Tables and queue operations for jobs.

  job_recipes   one row per (name, version); a version is never changed.
  job_samples   a named, fixed list of item ids, with optional expected answers.
  job_runs      one recipe version over one list of items, with its limits.
  job_items     one row per item of a run: the queue and the record of results.
  job_step_rows one row per (manifest step, row): what the step answered for
                that row. Keyed by the step's hash, so a later version of a
                manifest finds the rows its unchanged steps already made.
  job_calls     what was sent to a model and what came back, one record a call.
  job_probes    one step tried on one video (try_step), kept so its caller can
                follow it, stop it and read how it ended. Its rows and calls
                are not kept as step rows: a run never reuses a probe.

Every table carries `owner`: '' for the shared work admins and the operator
do, else the id of the user (from Studio) whose recipes, samples, runs, rows
and call records they are. Names are unique per owner, and a row is reused
only by a run of the same owner, so a user's rows (which their own relay may
have made up) never reach anyone else's runs, and no one else's reach theirs.

All timing uses the database clock, and every claim for a run takes that run's
row lock first, so the concurrency limit and the budget hold across any number
of worker processes.
"""
from __future__ import annotations

import json
import math
import uuid
from typing import Any, Optional

import asyncpg

from ambient.config import settings

SCHEMA = """
CREATE TABLE IF NOT EXISTS job_recipes (
    name TEXT NOT NULL,
    version INTEGER NOT NULL,
    spec JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (name, version)
);
CREATE TABLE IF NOT EXISTS job_samples (
    name TEXT PRIMARY KEY,
    items JSONB NOT NULL,
    expected JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS job_runs (
    id TEXT PRIMARY KEY,
    recipe_name TEXT NOT NULL,
    recipe_version INTEGER NOT NULL,
    kind TEXT NOT NULL DEFAULT 'trial',
    source TEXT,
    status TEXT NOT NULL DEFAULT 'running',
    pause_reason TEXT,
    concurrency INTEGER NOT NULL,
    current_limit DOUBLE PRECISION NOT NULL,
    budget_usd DOUBLE PRECISION NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 3,
    lease_seconds DOUBLE PRECISION NOT NULL DEFAULT 120,
    retry_seconds DOUBLE PRECISION NOT NULL DEFAULT 2,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS job_items (
    run_id TEXT NOT NULL REFERENCES job_runs(id) ON DELETE CASCADE,
    item_id TEXT NOT NULL,
    position INTEGER NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    not_before TIMESTAMPTZ NOT NULL DEFAULT now(),
    lease_until TIMESTAMPTZ,
    worker TEXT,
    output JSONB,
    error_kind TEXT,
    error TEXT,
    cost_usd DOUBLE PRECISION NOT NULL DEFAULT 0,
    seconds DOUBLE PRECISION,
    reused_from TEXT,
    started_at TIMESTAMPTZ,
    finished_at TIMESTAMPTZ,
    PRIMARY KEY (run_id, item_id)
);
CREATE INDEX IF NOT EXISTS job_items_claim_idx ON job_items(run_id, state, position);
CREATE TABLE IF NOT EXISTS job_step_rows (
    step_hash TEXT NOT NULL,
    row_id TEXT NOT NULL,
    video_id TEXT NOT NULL,
    start_s DOUBLE PRECISION,
    end_s DOUBLE PRECISION,
    step TEXT NOT NULL,
    manifest TEXT NOT NULL,
    state TEXT NOT NULL,
    output JSONB,
    error_kind TEXT,
    error TEXT,
    attempts INTEGER NOT NULL DEFAULT 1,
    cost_usd DOUBLE PRECISION NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (step_hash, row_id)
);
CREATE INDEX IF NOT EXISTS job_step_rows_video_idx ON job_step_rows(step_hash, video_id);
ALTER TABLE job_step_rows ADD COLUMN IF NOT EXISTS start_s DOUBLE PRECISION;
ALTER TABLE job_step_rows ADD COLUMN IF NOT EXISTS end_s DOUBLE PRECISION;
ALTER TABLE job_step_rows ADD COLUMN IF NOT EXISTS call_ids JSONB NOT NULL DEFAULT '[]'::jsonb;
-- Set when the run's model calls go through a user's relay (on their key).
ALTER TABLE job_runs ADD COLUMN IF NOT EXISTS relay_id TEXT;
CREATE TABLE IF NOT EXISTS job_calls (
    call_id TEXT PRIMARY KEY,
    step_hash TEXT NOT NULL,
    step TEXT NOT NULL,
    manifest TEXT NOT NULL,
    video_id TEXT NOT NULL,
    row_ids JSONB NOT NULL DEFAULT '[]'::jsonb,
    model TEXT,
    request JSONB,
    response JSONB,
    error JSONB,
    checks JSONB NOT NULL DEFAULT '[]'::jsonb,
    cost_usd DOUBLE PRECISION NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS job_calls_step_idx ON job_calls(step_hash, video_id);
CREATE INDEX IF NOT EXISTS job_calls_created_idx ON job_calls(created_at);
-- Owners: '' is the shared space (admins, the operator); anything else is a user's.
ALTER TABLE job_recipes ADD COLUMN IF NOT EXISTS owner TEXT NOT NULL DEFAULT '';
ALTER TABLE job_samples ADD COLUMN IF NOT EXISTS owner TEXT NOT NULL DEFAULT '';
ALTER TABLE job_runs ADD COLUMN IF NOT EXISTS owner TEXT NOT NULL DEFAULT '';
ALTER TABLE job_step_rows ADD COLUMN IF NOT EXISTS owner TEXT NOT NULL DEFAULT '';
ALTER TABLE job_calls ADD COLUMN IF NOT EXISTS owner TEXT NOT NULL DEFAULT '';
CREATE INDEX IF NOT EXISTS job_runs_owner_idx ON job_runs(owner, created_at);
CREATE TABLE IF NOT EXISTS job_probes (
    id TEXT PRIMARY KEY,
    owner TEXT NOT NULL DEFAULT '',
    manifest TEXT,
    step TEXT NOT NULL,
    uses TEXT,
    model TEXT,
    video_id TEXT NOT NULL,
    relay_id TEXT,
    provider TEXT,
    status TEXT NOT NULL DEFAULT 'running',
    stop_requested BOOLEAN NOT NULL DEFAULT false,
    progress JSONB NOT NULL DEFAULT '{}'::jsonb,
    result JSONB,
    error JSONB,
    cost_usd DOUBLE PRECISION NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    heartbeat_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS job_probes_owner_idx ON job_probes(owner, created_at);
DO $$
DECLARE t text; cols text;
BEGIN
  FOREACH t IN ARRAY ARRAY['job_recipes', 'job_samples', 'job_step_rows'] LOOP
    IF NOT EXISTS (
        SELECT 1 FROM pg_index i JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY(i.indkey)
        WHERE i.indrelid = t::regclass AND i.indisprimary AND a.attname = 'owner') THEN
      cols := CASE t WHEN 'job_recipes' THEN 'owner, name, version'
                     WHEN 'job_samples' THEN 'owner, name'
                     ELSE 'owner, step_hash, row_id' END;
      EXECUTE format('ALTER TABLE %I DROP CONSTRAINT %I', t, t || '_pkey');
      EXECUTE format('ALTER TABLE %I ADD PRIMARY KEY (%s)', t, cols);
    END IF;
  END LOOP;
END $$;
"""

_LOCK_ID = 7426002
MAX_BACKOFF_SECONDS = 60.0


def _run_id() -> str:
    return f"run_{uuid.uuid4().hex[:12]}"


async def _init_conn(conn: asyncpg.Connection) -> None:
    await conn.set_type_codec("jsonb", encoder=json.dumps, decoder=json.loads, schema="pg_catalog")


class JobStore:
    """`schema` puts the tables in their own Postgres schema (used by the tests)."""

    def __init__(self, dsn: Optional[str] = None, schema: Optional[str] = None) -> None:
        self.dsn = dsn or settings.database_url
        self.schema = schema
        self._pool: Optional[asyncpg.Pool] = None

    async def connect(self) -> None:
        opts: dict[str, Any] = {}
        if self.schema:
            conn = await asyncpg.connect(self.dsn)
            try:
                await conn.execute(f'CREATE SCHEMA IF NOT EXISTS "{self.schema}"')
            finally:
                await conn.close()
            opts["server_settings"] = {"search_path": self.schema}
        self._pool = await asyncpg.create_pool(self.dsn, min_size=1, max_size=10, command_timeout=60,
                                               init=_init_conn, **opts)
        async with self._pool.acquire() as conn, conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock($1)", _LOCK_ID)
            await conn.execute(SCHEMA)

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    # --- recipes and samples ---------------------------------------------

    async def save_recipe(self, name: str, spec: dict[str, Any], owner: str = "") -> int:
        """Store `spec` as the next version of `name` (in `owner`'s space). Saving
        the latest spec again returns its version."""
        async with self._pool.acquire() as conn, conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", f"job_recipe:{owner}:{name}")
            last = await conn.fetchrow(
                "SELECT version, spec FROM job_recipes WHERE owner=$1 AND name=$2 ORDER BY version DESC LIMIT 1",
                owner, name)
            if last and last["spec"] == spec:
                return last["version"]
            version = (last["version"] if last else 0) + 1
            await conn.execute("INSERT INTO job_recipes(owner, name, version, spec) VALUES ($1, $2, $3, $4)",
                               owner, name, version, spec)
            return version

    async def get_recipe(self, name: str, version: Optional[int] = None, owner: str = "") -> Optional[dict[str, Any]]:
        if version is None:
            row = await self._pool.fetchrow(
                "SELECT * FROM job_recipes WHERE owner=$1 AND name=$2 ORDER BY version DESC LIMIT 1", owner, name)
        else:
            row = await self._pool.fetchrow(
                "SELECT * FROM job_recipes WHERE owner=$1 AND name=$2 AND version=$3", owner, name, version)
        return dict(row) if row else None

    # --- step rows (manifests) ---------------------------------------------

    async def get_step_rows(self, step_hash: str, row_ids: list[str], owner: str = "") -> dict[str, dict[str, Any]]:
        """The recorded rows of a step, by row id, for the ids asked: `owner`'s only."""
        if not row_ids:
            return {}
        rows = await self._pool.fetch(
            "SELECT * FROM job_step_rows WHERE owner=$3 AND step_hash=$1 AND row_id = ANY($2::text[])",
            step_hash, list(row_ids), owner)
        return {r["row_id"]: dict(r) for r in rows}

    async def put_step_rows(self, rows: list[dict[str, Any]]) -> None:
        """Record what a step gave for some rows. Each dict: step_hash, row_id,
        video_id, step, manifest, state ("ok", "dropped" or "failed"), output,
        error_kind, error, cost_usd, call_ids. A row already recorded as ok or
        dropped is never changed; a failed one is replaced, its attempts counted
        and its calls added to the ones before."""
        if not rows:
            return
        await self._pool.executemany(
            """
            INSERT INTO job_step_rows(step_hash, row_id, video_id, step, manifest, state, output,
                                      error_kind, error, cost_usd, start_s, end_s, call_ids, owner)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14)
            ON CONFLICT (owner, step_hash, row_id) DO UPDATE
               SET state=EXCLUDED.state, output=EXCLUDED.output, error_kind=EXCLUDED.error_kind,
                   error=EXCLUDED.error, cost_usd=job_step_rows.cost_usd + EXCLUDED.cost_usd,
                   attempts=job_step_rows.attempts + 1, updated_at=now(),
                   call_ids=job_step_rows.call_ids || EXCLUDED.call_ids
             WHERE job_step_rows.state = 'failed'
            """,
            [(r["step_hash"], r["row_id"], r["video_id"], r["step"], r["manifest"], r["state"],
              r.get("output"), r.get("error_kind"), r.get("error"), float(r.get("cost_usd") or 0.0),
              r.get("start"), r.get("end"), list(r.get("call_ids") or []), r.get("owner") or "")
             for r in rows])

    async def put_calls(self, calls: list[dict[str, Any]]) -> None:
        """Keep what was sent to a model and what came back, one record a call."""
        if not calls:
            return
        await self._pool.executemany(
            """
            INSERT INTO job_calls(call_id, step_hash, step, manifest, video_id, row_ids, model, request,
                                  response, error, checks, cost_usd, owner)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13)
            ON CONFLICT (call_id) DO NOTHING
            """,
            [(c["call_id"], c["step_hash"], c["step"], c["manifest"], c["video_id"], list(c.get("row_ids") or []),
              c.get("model"), c.get("request"), c.get("response"), c.get("error"), list(c.get("checks") or []),
              float(c.get("cost_usd") or 0.0), c.get("owner") or "") for c in calls])

    async def get_call(self, call_id: str, owner: Optional[str] = None) -> Optional[dict[str, Any]]:
        """`owner` None: any owner's (admins); else only that owner's."""
        row = await self._pool.fetchrow(
            "SELECT * FROM job_calls WHERE call_id=$1 AND ($2::text IS NULL OR owner=$2)", call_id, owner)
        return dict(row) if row else None

    async def get_calls(self, call_ids: list[str], owner: Optional[str] = None) -> dict[str, dict[str, Any]]:
        if not call_ids:
            return {}
        rows = await self._pool.fetch(
            "SELECT * FROM job_calls WHERE call_id = ANY($1::text[]) AND ($2::text IS NULL OR owner=$2)",
            list(call_ids), owner)
        return {r["call_id"]: dict(r) for r in rows}

    async def prune_calls(self, days: float) -> int:
        """Delete call records older than `days`. Rows keep their answers; only
        the record of the request and the raw reply goes."""
        if days <= 0:
            return 0
        done = await self._pool.execute(
            "DELETE FROM job_calls WHERE created_at < now() - make_interval(secs => $1)", float(days) * 86400.0)
        return int(done.split()[-1])

    # Step rows of one run: rows of the run's videos under the given step hashes.
    # The same rows may have been made by an earlier run (and reused here).
    # Only rows of the run's owner: the ones that run made or reused.
    _IN_RUN = ("video_id IN (SELECT item_id FROM job_items WHERE run_id=$2)"
               " AND owner = (SELECT owner FROM job_runs WHERE id=$2)")

    async def run_step_counts(self, run_id: str, step_hashes: list[str]) -> dict[str, dict[str, Any]]:
        """step hash -> {state: rows, ..., "new": rows made or retried during this
        run, "reused": rows an earlier run made, "cost_usd": what the new rows cost,
        "reused_cost_usd": what the reused ones cost when they were made}."""
        rows = await self._pool.fetch(
            f"SELECT step_hash, state, updated_at >= (SELECT created_at FROM job_runs WHERE id=$2) AS new,"
            f" COUNT(*) AS n, COALESCE(SUM(cost_usd), 0) AS cost FROM job_step_rows"
            f" WHERE step_hash = ANY($1::text[]) AND {self._IN_RUN} GROUP BY step_hash, state, new",
            list(step_hashes), run_id)
        out: dict[str, dict[str, Any]] = {}
        for r in rows:
            entry = out.setdefault(r["step_hash"], {"new": 0, "reused": 0, "cost_usd": 0.0, "reused_cost_usd": 0.0})
            entry[r["state"]] = entry.get(r["state"], 0) + int(r["n"])
            made, cost = ("new", "cost_usd") if r["new"] else ("reused", "reused_cost_usd")
            entry[made] += int(r["n"])
            entry[cost] = round(entry[cost] + float(r["cost"]), 6)
        return out

    async def run_step_rows(self, run_id: str, step_hash: str, *, state: Optional[str] = None,
                            video_id: Optional[str] = None, offset: int = 0,
                            limit: int = 100) -> list[dict[str, Any]]:
        where, args = ["step_hash=$1", self._IN_RUN], [step_hash, run_id]
        if state:
            args.append(state)
            where.append(f"state=${len(args)}")
        if video_id:
            args.append(video_id)
            where.append(f"video_id=${len(args)}")
        args += [int(limit), int(offset)]
        rows = await self._pool.fetch(
            f"SELECT * FROM job_step_rows WHERE {' AND '.join(where)}"
            f" ORDER BY video_id, start_s NULLS FIRST, row_id LIMIT ${len(args) - 1} OFFSET ${len(args)}", *args)
        return [dict(r) for r in rows]

    async def list_step_rows(self, step_hash: str, *, video_id: Optional[str] = None,
                             state: Optional[str] = None, limit: int = 500, owner: str = "") -> list[dict[str, Any]]:
        where, args = ["step_hash=$1", "owner=$2"], [step_hash, owner]
        if video_id:
            args.append(video_id)
            where.append(f"video_id=${len(args)}")
        if state:
            args.append(state)
            where.append(f"state=${len(args)}")
        args.append(int(limit))
        rows = await self._pool.fetch(
            f"SELECT * FROM job_step_rows WHERE {' AND '.join(where)} ORDER BY video_id, row_id LIMIT ${len(args)}",
            *args)
        return [dict(r) for r in rows]

    async def step_row_counts(self, step_hashes: list[str], owner: str = "") -> dict[str, dict[str, int]]:
        """step hash -> state -> rows, of `owner`'s rows."""
        rows = await self._pool.fetch(
            "SELECT step_hash, state, COUNT(*) AS n FROM job_step_rows WHERE step_hash = ANY($1::text[])"
            " AND owner=$2 GROUP BY step_hash, state", list(step_hashes), owner)
        out: dict[str, dict[str, int]] = {}
        for r in rows:
            out.setdefault(r["step_hash"], {})[r["state"]] = int(r["n"])
        return out

    async def save_sample(self, name: str, items: list[str], expected: Optional[dict[str, Any]] = None,
                          owner: str = "") -> None:
        """A sample's items are fixed once saved: versions are only comparable on the same items."""
        items = list(dict.fromkeys(items))
        if not items:
            raise ValueError("a sample needs at least one item")
        old = await self.get_sample(name, owner)
        if old and old["items"] != items:
            raise ValueError(f"sample {name!r} already exists with different items; use a new name")
        await self._pool.execute(
            "INSERT INTO job_samples(owner, name, items, expected) VALUES ($1, $2, $3, $4) "
            "ON CONFLICT (owner, name) DO UPDATE SET expected = EXCLUDED.expected",
            owner, name, items, expected if expected is not None else (old or {}).get("expected") or {})

    async def get_sample(self, name: str, owner: str = "") -> Optional[dict[str, Any]]:
        row = await self._pool.fetchrow("SELECT * FROM job_samples WHERE owner=$1 AND name=$2", owner, name)
        return dict(row) if row else None

    # --- probes ----------------------------------------------------------

    async def create_probe(self, probe_id: str, *, owner: str, manifest: Optional[str], step: str,
                           uses: Optional[str], model: Optional[str], video_id: str,
                           relay_id: Optional[str], provider: Optional[str]) -> None:
        await self._pool.execute(
            "INSERT INTO job_probes (id, owner, manifest, step, uses, model, video_id, relay_id, provider)"
            " VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)",
            probe_id, owner, manifest, step, uses, model, video_id, relay_id, provider)

    async def get_probe(self, probe_id: str, owner: Optional[str] = None) -> Optional[dict[str, Any]]:
        """`owner` None: any owner's probe (admins); else only that owner's. Adds
        `heartbeat_age`: seconds since the worker running it last said so."""
        row = await self._pool.fetchrow(
            "SELECT *, EXTRACT(EPOCH FROM now() - heartbeat_at) AS heartbeat_age,"
            " EXTRACT(EPOCH FROM coalesce(finished_at, now()) - created_at) AS seconds"
            " FROM job_probes WHERE id=$1 AND ($2::text IS NULL OR owner=$2)", probe_id, owner)
        return dict(row) if row else None

    async def probe_progress(self, probe_id: str, progress: dict[str, Any], cost_usd: float) -> bool:
        """Record how a running probe is doing; also its heartbeat. Returns
        whether a stop was asked for."""
        stop = await self._pool.fetchval(
            "UPDATE job_probes SET progress=$2, cost_usd=GREATEST(cost_usd, $3), heartbeat_at=now()"
            " WHERE id=$1 AND finished_at IS NULL RETURNING stop_requested", probe_id, progress, float(cost_usd))
        return bool(stop)

    async def finish_probe(self, probe_id: str, status: str, *, result: Optional[dict[str, Any]] = None,
                           error: Optional[dict[str, Any]] = None, cost_usd: float = 0.0,
                           progress: Optional[dict[str, Any]] = None) -> None:
        await self._pool.execute(
            "UPDATE job_probes SET status=$2, result=$3, error=$4, cost_usd=GREATEST(cost_usd, $5),"
            " progress=coalesce($6, progress), finished_at=now(), heartbeat_at=now()"
            " WHERE id=$1 AND finished_at IS NULL",
            probe_id, status, result, error, float(cost_usd), progress)

    async def request_probe_stop(self, probe_id: str, owner: Optional[str] = None) -> Optional[dict[str, Any]]:
        row = await self._pool.fetchrow(
            "UPDATE job_probes SET stop_requested=true WHERE id=$1 AND ($2::text IS NULL OR owner=$2)"
            " RETURNING *", probe_id, owner)
        return dict(row) if row else None

    async def prune_probes(self, days: float) -> int:
        if days <= 0:
            return 0
        done = await self._pool.execute(
            "DELETE FROM job_probes WHERE created_at < now() - make_interval(secs => $1)", float(days) * 86400.0)
        return int(done.split()[-1])

    # --- runs -------------------------------------------------------------

    async def create_run(self, recipe_name: str, recipe_version: int, items: list[str], *,
                         concurrency: int = 4, budget_usd: float = 0.0, kind: str = "trial",
                         source: Optional[str] = None, max_attempts: int = 3,
                         lease_seconds: float = 120, retry_seconds: float = 2,
                         reuse: bool = True, relay_id: Optional[str] = None, owner: str = "") -> str:
        """Start a run over `items`. The list is frozen here.

        With `reuse`, an item this recipe version already finished in an earlier
        run is copied over at no cost, so repeating a trial only pays for the rest.
        """
        items = list(dict.fromkeys(items))
        if not items:
            raise ValueError("a run needs at least one item")
        if concurrency < 1:
            raise ValueError("concurrency must be at least 1")
        run_id = _run_id()
        async with self._pool.acquire() as conn, conn.transaction():
            await conn.execute(
                "INSERT INTO job_runs(id, recipe_name, recipe_version, kind, source, concurrency, current_limit,"
                " budget_usd, max_attempts, lease_seconds, retry_seconds, relay_id, owner)"
                " VALUES ($1,$2,$3,$4,$5,$6,$6::int,$7,$8,$9,$10,$11,$12)",
                run_id, recipe_name, recipe_version, kind, source, concurrency, float(budget_usd),
                max_attempts, float(lease_seconds), float(retry_seconds), relay_id, owner)
            await conn.executemany(
                "INSERT INTO job_items(run_id, item_id, position) VALUES ($1, $2, $3)",
                [(run_id, item, i) for i, item in enumerate(items)])
            if reuse:
                await conn.execute(
                    """
                    UPDATE job_items i SET state='done', output=p.output, seconds=p.seconds,
                           reused_from=p.run_id, finished_at=now()
                    FROM (
                        SELECT DISTINCT ON (pi.item_id) pi.item_id, pi.output, pi.seconds, pi.run_id
                        FROM job_items pi JOIN job_runs pr ON pr.id = pi.run_id
                        WHERE pr.recipe_name=$2 AND pr.recipe_version=$3 AND pr.owner=$4
                          AND pi.state='done' AND pi.run_id <> $1
                        ORDER BY pi.item_id, pi.finished_at DESC
                    ) p
                    WHERE i.run_id=$1 AND i.item_id = p.item_id
                    """, run_id, recipe_name, recipe_version, owner)
        return run_id

    async def get_run(self, run_id: str, owner: Optional[str] = None) -> Optional[dict[str, Any]]:
        """`owner` None: any owner's run (admins, the worker); else only that owner's."""
        row = await self._pool.fetchrow(
            "SELECT * FROM job_runs WHERE id=$1 AND ($2::text IS NULL OR owner=$2)", run_id, owner)
        return dict(row) if row else None

    async def set_status(self, run_id: str, status: str, reason: Optional[str] = None) -> bool:
        """pause / resume / cancel. A finished or cancelled run stays as it is."""
        if status not in ("running", "paused", "cancelled"):
            raise ValueError(f"unknown status {status!r}")
        done = await self._pool.execute(
            "UPDATE job_runs SET status=$2, pause_reason=$3, updated_at=now()"
            " WHERE id=$1 AND status IN ('running','paused')",
            run_id, status, reason if status == "paused" else None)
        return done.endswith("1")

    async def set_budget(self, run_id: str, budget_usd: float) -> None:
        await self._pool.execute("UPDATE job_runs SET budget_usd=$2, updated_at=now() WHERE id=$1",
                                 run_id, float(budget_usd))

    # --- the queue --------------------------------------------------------

    async def claim(self, run_id: str, worker: str) -> tuple[str, Optional[dict[str, Any]]]:
        """Take the next item of a run for `worker`.

        Returns ("item", row), or one of:
          "wait"    nothing to take right now (at the limit, or items backing off)
          "paused"  the run is paused (by hand, or because it reached its budget)
          "done"    every item is finished, or the run was cancelled or doesn't exist
        """
        async with self._pool.acquire() as conn, conn.transaction():
            run = await conn.fetchrow("SELECT * FROM job_runs WHERE id=$1 FOR UPDATE", run_id)
            if run is None or run["status"] in ("done", "cancelled"):
                return "done", None
            # Items whose worker stopped renewing the lease go back in the queue.
            await conn.execute(
                """
                UPDATE job_items SET
                    state = CASE WHEN attempts >= $2 THEN 'failed' ELSE 'pending' END,
                    finished_at = CASE WHEN attempts >= $2 THEN now() ELSE NULL END,
                    error_kind='worker_lost', error='the worker stopped before finishing this item',
                    lease_until=NULL, worker=NULL
                WHERE run_id=$1 AND state='running' AND lease_until < now()
                """, run_id, run["max_attempts"])
            if run["status"] == "paused":
                return "paused", None
            tot = await conn.fetchrow(
                "SELECT count(*) FILTER (WHERE state='running') AS running,"
                " count(*) FILTER (WHERE state='pending') AS pending,"
                " coalesce(sum(cost_usd), 0) AS spent FROM job_items WHERE run_id=$1", run_id)
            if tot["pending"] == 0 and tot["running"] == 0:
                await conn.execute("UPDATE job_runs SET status='done', updated_at=now() WHERE id=$1", run_id)
                return "done", None
            if tot["pending"] == 0:
                return "wait", None
            if run["budget_usd"] > 0 and tot["spent"] >= run["budget_usd"]:
                await conn.execute(
                    "UPDATE job_runs SET status='paused', pause_reason='budget', updated_at=now() WHERE id=$1",
                    run_id)
                return "paused", None
            if tot["running"] >= max(1, math.floor(run["current_limit"])):
                return "wait", None
            row = await conn.fetchrow(
                """
                UPDATE job_items SET state='running', attempts=attempts+1, worker=$2, started_at=now(),
                       lease_until = now() + make_interval(secs => $3)
                WHERE run_id=$1 AND item_id = (
                    SELECT item_id FROM job_items WHERE run_id=$1 AND state='pending' AND not_before <= now()
                    ORDER BY position LIMIT 1)
                RETURNING *
                """, run_id, worker, run["lease_seconds"])
            return ("item", dict(row)) if row else ("wait", None)

    async def heartbeat(self, run_id: str, item_id: str, worker: str) -> bool:
        """Extend the lease. False means the item is no longer this worker's."""
        done = await self._pool.execute(
            """
            UPDATE job_items i SET lease_until = now() + make_interval(secs => r.lease_seconds)
            FROM job_runs r WHERE r.id = i.run_id AND i.run_id=$1 AND i.item_id=$2
              AND i.state='running' AND i.worker=$3
            """, run_id, item_id, worker)
        return done.endswith("1")

    async def complete(self, run_id: str, item_id: str, worker: str, output: Any, cost_usd: float) -> bool:
        """Record a result. Ignored (False) if the item was handed to another worker meanwhile."""
        async with self._pool.acquire() as conn, conn.transaction():
            done = await conn.execute(
                """
                UPDATE job_items SET state='done', output=$4, cost_usd=cost_usd+$5, error_kind=NULL, error=NULL,
                       lease_until=NULL, finished_at=now(),
                       seconds=extract(epoch FROM now() - started_at)
                WHERE run_id=$1 AND item_id=$2 AND state='running' AND worker=$3
                """, run_id, item_id, worker, output, float(cost_usd))
            if not done.endswith("1"):
                return False
            # Climb back slowly after a rate-limit cut.
            await conn.execute(
                "UPDATE job_runs SET current_limit = LEAST(concurrency, current_limit + 0.25), updated_at=now()"
                " WHERE id=$1 AND current_limit < concurrency", run_id)
            return True

    async def fail(self, run_id: str, item_id: str, worker: str, kind: str, message: str, *,
                   retryable: bool, cost_usd: float = 0.0) -> Optional[str]:
        """Record a failed attempt. Returns the item's new state, or None if it wasn't this worker's."""
        async with self._pool.acquire() as conn, conn.transaction():
            state = await conn.fetchval(
                """
                UPDATE job_items i SET
                    state = CASE WHEN $6 AND i.attempts < r.max_attempts THEN 'pending' ELSE 'failed' END,
                    finished_at = CASE WHEN $6 AND i.attempts < r.max_attempts THEN NULL ELSE now() END,
                    not_before = now() + make_interval(
                        secs => LEAST($7::float8, r.retry_seconds * power(2, i.attempts - 1))),
                    error_kind=$4, error=$5, cost_usd=i.cost_usd+$8, lease_until=NULL, worker=NULL
                FROM job_runs r
                WHERE r.id = i.run_id AND i.run_id=$1 AND i.item_id=$2 AND i.state='running' AND i.worker=$3
                RETURNING i.state
                """, run_id, item_id, worker, kind, message[:2000], retryable, MAX_BACKOFF_SECONDS,
                float(cost_usd))
            if state and kind == "rate_limit":
                await conn.execute(
                    "UPDATE job_runs SET current_limit = GREATEST(1, current_limit / 2), updated_at=now()"
                    " WHERE id=$1", run_id)
            return state

    async def release(self, run_id: str, item_id: str, worker: str, cost_usd: float = 0.0) -> None:
        """Put an item back: the attempt is not counted, but what its calls cost
        before the run had to stop is."""
        await self._pool.execute(
            "UPDATE job_items SET state='pending', attempts=GREATEST(0, attempts-1), lease_until=NULL,"
            " worker=NULL, not_before=now(), cost_usd=cost_usd+$4"
            " WHERE run_id=$1 AND item_id=$2 AND state='running' AND worker=$3",
            run_id, item_id, worker, float(cost_usd))

    async def add_cost(self, run_id: str, item_id: str, cost_usd: float, *, owner: str = "") -> bool:
        """Add a cost that arrived after its call was given up on (a relay's late
        answer) to the item, whatever state it is in, so the run's spend and its
        budget count it. Only for a run of `owner` (the session or run that made
        the call); False when there is no such item."""
        tag = await self._pool.execute(
            "UPDATE job_items i SET cost_usd = i.cost_usd + $3 FROM job_runs r"
            " WHERE r.id = i.run_id AND i.run_id=$1 AND i.item_id=$2 AND r.owner=$4",
            run_id, item_id, float(cost_usd), owner)
        return tag.endswith("1")

    # --- reading ----------------------------------------------------------

    async def list_runs(self, status: Optional[str] = None, limit: int = 50,
                        owner: Optional[str] = None) -> list[dict[str, Any]]:
        """`owner` None: every owner's runs (admins, the worker); else only that owner's."""
        rows = await self._pool.fetch(
            "SELECT * FROM job_runs WHERE ($1::text IS NULL OR status=$1) AND ($3::text IS NULL OR owner=$3)"
            " ORDER BY created_at DESC LIMIT $2", status, limit, owner)
        return [dict(r) for r in rows]

    async def page_items(self, run_id: str, state: Optional[str] = None, after: int = -1,
                         limit: int = 100) -> list[dict[str, Any]]:
        rows = await self._pool.fetch(
            "SELECT * FROM job_items WHERE run_id=$1 AND position > $2 AND ($3::text IS NULL OR state=$3)"
            " ORDER BY position LIMIT $4", run_id, after, state, limit)
        return [dict(r) for r in rows]

    async def list_items(self, run_id: str) -> list[dict[str, Any]]:
        rows = await self._pool.fetch("SELECT * FROM job_items WHERE run_id=$1 ORDER BY position", run_id)
        return [dict(r) for r in rows]

    async def progress(self, run_id: str, owner: Optional[str] = None) -> Optional[dict[str, Any]]:
        run = await self.get_run(run_id, owner)
        if run is None:
            return None
        row = await self._pool.fetchrow(
            """
            SELECT count(*) AS total,
                   count(*) FILTER (WHERE state='pending') AS pending,
                   count(*) FILTER (WHERE state='running') AS running,
                   count(*) FILTER (WHERE state='done') AS done,
                   count(*) FILTER (WHERE state='failed') AS failed,
                   count(*) FILTER (WHERE reused_from IS NOT NULL) AS reused,
                   coalesce(sum(cost_usd), 0) AS spent,
                   avg(cost_usd) FILTER (WHERE state='done' AND reused_from IS NULL) AS cost_per_item,
                   avg(seconds) FILTER (WHERE state='done' AND reused_from IS NULL) AS seconds_per_item
            FROM job_items WHERE run_id=$1
            """, run_id)
        kinds = await self._pool.fetch(
            "SELECT error_kind, count(*) AS n FROM job_items WHERE run_id=$1 AND state='failed'"
            " GROUP BY error_kind ORDER BY n DESC", run_id)
        out = {**run, **dict(row), "failed_by_kind": {k["error_kind"]: k["n"] for k in kinds}}
        left = out["pending"] + out["running"]
        out["projected_remaining_usd"] = (out["cost_per_item"] or 0.0) * left
        return out
