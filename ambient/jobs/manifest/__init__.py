"""Manifests: a folder of files that says how to annotate videos, step by step.

A step reads rows (from the source layer or an earlier step), runs one model
call or one Python function per row, and writes its own rows. See
`docs/jobs.md` for the format.
"""
from ambient.jobs.manifest.code import CodeStepError, run_code_step
from ambient.jobs.manifest.filters import FilterError, matches, parse_filter
from ambient.jobs.manifest.spec import (
    FORMAT,
    MANIFEST_SCHEMA,
    SOURCE,
    VIDEO,
    Frames,
    Manifest,
    ManifestError,
    Step,
    load_manifest,
    read_folder,
    recipe_spec,
)
from ambient.jobs.manifest.validate import OutputError, check_row_output

__all__ = [
    "FORMAT", "MANIFEST_SCHEMA", "SOURCE", "CodeStepError", "FilterError", "Frames", "Manifest",
    "ManifestError", "OutputError", "Step", "check_row_output", "load_manifest", "matches",
    "parse_filter", "read_folder", "recipe_spec", "run_code_step", "VIDEO",
]
