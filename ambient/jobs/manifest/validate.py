"""Check one row a step produced against the step's output schema."""
from __future__ import annotations

from functools import lru_cache
import json
from typing import Any

from jsonschema import Draft202012Validator


class OutputError(ValueError):
    """The answer does not match the schema. The message says where and how,
    so it can be sent back to the model for one more try."""


@lru_cache(maxsize=256)
def _validator(schema_json: str) -> Draft202012Validator:
    return Draft202012Validator(json.loads(schema_json))


def check_row_output(output: Any, schema: dict[str, Any]) -> dict[str, Any]:
    """Return `output` if it matches `schema`, else raise OutputError listing
    up to five problems. `row_id` is not part of the output and is ignored."""
    if not isinstance(output, dict):
        raise OutputError(f"the answer must be a JSON object, not {type(output).__name__}")
    body = {k: v for k, v in output.items() if k != "row_id"}
    if not schema:
        return body
    validator = _validator(json.dumps(schema, sort_keys=True))
    errors = sorted(validator.iter_errors(body), key=lambda e: list(e.absolute_path))
    if errors:
        lines = []
        for err in errors[:5]:
            where = "/".join(str(p) for p in err.absolute_path) or "(the object)"
            lines.append(f"{where}: {err.message}")
        raise OutputError("; ".join(lines))
    return body
