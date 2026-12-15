"""Run a code step's function on a batch of rows, in a separate Python process.

The contract is the whole interface:

    def status(rows: list[dict]) -> list[dict]:
        # each row: {"row_id": ..., plus the fields the step reads, as
        #            "<layer>.<field>"}; a field from a step that did not run
        #            on that row is absent
        # return: one dict per row to keep, with "row_id" and the step's
        #         output fields; a row left out is dropped

This runs it as a local subprocess: the manifest's files are written to a
fresh folder, the rows go in as a JSON file, the answer comes back as one. The
process gets no environment from the engine (no keys, no database address),
a time limit, and on Linux a memory limit. That is enough for the operator's own
manifests; code from other people needs the E2B sandbox instead, behind the
same contract.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

# What runs inside the child process. It loads the entry file by path (so the
# manifest folder needs no package layout), calls the function and writes its
# answer. Anything it prints goes to stderr, never into the answer.
_RUNNER = r"""
import importlib.util, json, sys, traceback
folder, rel, func, src, dst = sys.argv[1:6]
sys.path.insert(0, folder)
stdout, sys.stdout = sys.stdout, sys.stderr
try:
    spec = importlib.util.spec_from_file_location("manifest_step", f"{folder}/{rel}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    with open(src) as f:
        rows = json.load(f)
    out = getattr(mod, func)(rows)
    with open(dst, "w") as f:
        json.dump(out, f)
except Exception:
    traceback.print_exc()
    sys.exit(3)
"""


class CodeStepError(Exception):
    """`kind` is "timeout", "error" (the function raised or the process died)
    or "bad_output" (it returned something that is not rows)."""

    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        self.kind = kind


def _limit_memory(megabytes: int):
    def apply() -> None:
        try:
            import resource
            limit = megabytes * 1024 * 1024
            resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
        except (ImportError, ValueError, OSError):
            pass  # not every platform enforces it (macOS does not)
    return apply


def _check_answer(answer: Any, row_ids: list[str]) -> list[dict[str, Any]]:
    if not isinstance(answer, list):
        raise CodeStepError("bad_output", f"the function returned {type(answer).__name__}, not a list of rows")
    wanted = set(row_ids)
    seen: set[str] = set()
    for i, row in enumerate(answer):
        if not isinstance(row, dict):
            raise CodeStepError("bad_output", f"row {i} is {type(row).__name__}, not a dict")
        rid = row.get("row_id")
        if rid not in wanted:
            raise CodeStepError("bad_output", f"row {i} has row_id {rid!r}, which was not given to the function")
        if rid in seen:
            raise CodeStepError("bad_output", f"row_id {rid!r} is returned twice")
        seen.add(rid)
    return answer


async def run_code_step(files: dict[str, str], entry_path: str, function: str, rows: list[dict[str, Any]], *,
                        seconds: float, memory_mb: int, python: str | None = None) -> list[dict[str, Any]]:
    """Call `function` in `entry_path` with `rows`; return the rows it kept."""
    with tempfile.TemporaryDirectory(prefix="ambient-step-") as tmp:
        folder = Path(tmp) / "manifest"
        for rel, text in files.items():
            path = folder / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        src, dst = Path(tmp) / "rows.json", Path(tmp) / "out.json"
        src.write_text(json.dumps(rows), encoding="utf-8")
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "PYTHONDONTWRITEBYTECODE": "1",
               "HOME": tmp, "TMPDIR": tmp}
        proc = await asyncio.create_subprocess_exec(
            python or sys.executable, "-I", "-c", _RUNNER, str(folder), entry_path, function, str(src), str(dst),
            cwd=tmp, env=env, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
            preexec_fn=_limit_memory(memory_mb) if sys.platform.startswith("linux") else None)
        try:
            _, err = await asyncio.wait_for(proc.communicate(), timeout=seconds)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise CodeStepError("timeout", f"{entry_path}:{function} took longer than {seconds:g} s") from None
        if proc.returncode != 0:
            tail = (err or b"").decode(errors="replace").strip().splitlines()[-12:]
            raise CodeStepError("error", f"{entry_path}:{function} failed:\n" + "\n".join(tail))
        try:
            answer = json.loads(dst.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise CodeStepError("bad_output", f"{entry_path}:{function} returned something that is not JSON: {exc}") from None
    return _check_answer(answer, [r["row_id"] for r in rows])
