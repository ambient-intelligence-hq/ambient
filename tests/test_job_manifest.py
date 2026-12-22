"""Job manifests: loading, checking, step order, step hashes, filters, output
checks and code steps. No database, video or model is needed."""
from __future__ import annotations

import asyncio
import os
import unittest
from pathlib import Path

import yaml

from ambient.jobs.manifest import (
    CodeStepError,
    FilterError,
    ManifestError,
    OutputError,
    check_row_output,
    load_manifest,
    matches,
    parse_filter,
    read_folder,
    run_code_step,
)
from ambient.jobs.manifest.filters import to_text

EGO = Path(__file__).parent / "fixtures" / "manifests" / "ego-coach"


def ego_files() -> dict[str, str]:
    return read_folder(EGO)


def edit(files: dict[str, str], change) -> dict[str, str]:
    """A copy of the files with manifest.yaml changed by `change(doc)`."""
    doc = yaml.safe_load(files["manifest.yaml"])
    change(doc)
    return {**files, "manifest.yaml": yaml.safe_dump(doc, sort_keys=False)}


def problems(files: dict[str, str]) -> list[tuple[str, str]]:
    with unittest.TestCase().assertRaises(ManifestError) as ctx:
        load_manifest(files)
    return ctx.exception.problems


class LoadTest(unittest.TestCase):
    def test_ego_manifest_loads_in_order(self):
        m = load_manifest(ego_files())
        self.assertEqual([s.id for s in m.steps],
                         ["see", "check", "recover", "status", "follow", "decision", "reword", "coach"])
        self.assertEqual(m.source_layer, "decisions")
        self.assertEqual([s.id for s in m.published], ["coach"])
        check = m.step("check")
        self.assertEqual((check.frames.fps, check.frames.before, check.frames.after), (2.0, 8.0, 8.0))
        self.assertEqual(m.step("see").frames.after, 0.0)          # from defaults
        self.assertEqual(m.step("see").model, "qwen4-35b-a3b")     # from defaults
        self.assertEqual(m.step("recover").model, "second-model")
        self.assertIsNone(m.step("status").frames)                 # code steps only get frames when asked
        self.assertEqual(m.step("reword").max_rows, 80)
        self.assertEqual(m.step("decision").depends_on, ["status", "follow"])

    def test_order_follows_reads_not_listing(self):
        files = edit(ego_files(), lambda d: d.update(steps=dict(reversed(list(d["steps"].items())))))
        order = [s.id for s in load_manifest(files).steps]
        for before, after in [("see", "check"), ("check", "recover"), ("recover", "status"),
                              ("status", "follow"), ("follow", "decision"), ("decision", "reword"),
                              ("reword", "coach")]:
            self.assertLess(order.index(before), order.index(after), (before, after))

    def test_folder_skips_hidden_and_cache_files(self):
        files = ego_files()
        self.assertIn("steps/logic.py", files)
        self.assertFalse(any(p.startswith(".") or "__pycache__" in p for p in files))


class ProblemsTest(unittest.TestCase):
    def test_format_errors_say_where(self):
        files = edit(ego_files(), lambda d: d["steps"]["see"].update(colour="blue", uses="magic"))
        found = problems(files)
        self.assertTrue(any(w == "steps.see" and "colour" in m for w, m in found), found)
        self.assertTrue(any(w == "steps.see.uses" for w, _ in found), found)

    def test_unknown_layers_and_fields(self):
        def change(d):
            d["steps"]["check"]["read"].append("sea.line")
            d["steps"]["recover"]["read"].append("check.colour")
            d["steps"]["status"]["rows"] = "chek"
        found = problems(edit(ego_files(), change))
        msgs = " | ".join(f"{w}: {m}" for w, m in found)
        self.assertIn("steps.check.read[4]: 'sea' is neither `source`, `video` nor a step", msgs)
        self.assertIn("steps.status.rows: 'chek' is neither `source` nor a step", msgs)

    def test_one_pass_reports_every_problem(self):
        def change(d):
            d["steps"]["recover"]["read"] = ["see.lines", "check.status", "chek.reason"]
        msgs = " | ".join(f"{w}: {m}" for w, m in problems(edit(ego_files(), change)))
        self.assertIn("'chek' is neither", msgs)
        self.assertIn("see has no output field 'lines'", msgs)

    def test_read_field_must_be_in_the_schema(self):
        found = problems(edit(ego_files(), lambda d: d["steps"]["recover"]["read"].append("check.colour")))
        self.assertTrue(any(w == "steps.recover.read[3]" and "no output field 'colour'" in m for w, m in found), found)

    def test_filter_field_must_be_in_the_schema(self):
        found = problems(edit(ego_files(), lambda d: d["steps"]["recover"].update(rows="check where colour == red")))
        self.assertTrue(any(w == "steps.recover.rows" and "colour" in m for w, m in found), found)

    def test_loop_between_steps(self):
        found = problems(edit(ego_files(), lambda d: d["steps"]["see"].update(read=["coach.line"])))
        self.assertTrue(any("loop" in m for _, m in found), found)

    def test_missing_files_and_functions(self):
        files = ego_files()
        files.pop("prompts/see.md")
        files["steps/logic.py"] = files["steps/logic.py"].replace("def decision(", "def decided(")
        found = problems(files)
        msgs = " | ".join(f"{w}: {m}" for w, m in found)
        self.assertIn("no file 'prompts/see.md'", msgs)
        self.assertIn("has no top-level function 'decision'", msgs)

    def test_prompt_placeholders_must_be_read(self):
        files = {**ego_files(), "prompts/follow.md": "Was {status.status} right? Ignore {see.line}."}
        found = problems(files)
        self.assertTrue(any("{see.line}" in m for _, m in found), found)

    def test_bad_schema_and_bad_filter(self):
        files = {**ego_files(), "schemas/line.json": '{"type": "object", "properties": {"line": {"type": "strng"}}}'}
        files = edit(files, lambda d: d["steps"]["follow"].update(rows="status where status in [a, b"))
        msgs = " | ".join(f"{w}: {m}" for w, m in problems(files))
        self.assertIn("not a valid JSON Schema", msgs)
        self.assertIn("steps.follow.rows", msgs)

    def test_paths_cannot_leave_the_folder(self):
        files = {**ego_files(), "../secret.txt": "x"}
        self.assertTrue(any("inside the manifest folder" in m for _, m in problems(files)))

    def test_kind_specific_fields(self):
        def change(d):
            d["steps"]["see"]["entry"] = "steps/logic.py:status"
            d["steps"]["status"]["prompt"] = "prompts/see.md"
        msgs = " | ".join(f"{w}: {m}" for w, m in problems(edit(ego_files(), change)))
        self.assertIn("steps.see.entry: only code steps take this", msgs)
        self.assertIn("steps.status.prompt: only model steps take this", msgs)

    def test_cannot_publish_over_source_or_twice(self):
        def change(d):
            d["steps"]["see"]["publish"] = "decisions"
            d["steps"]["decision"]["publish"] = "coach"
        msgs = " | ".join(m for _, m in problems(edit(ego_files(), change)))
        self.assertIn("cannot publish over the source layer", msgs)
        self.assertIn("already publishes 'coach'", msgs)


class CallSettingsTest(unittest.TestCase):
    def test_defaults_are_filled_in_and_a_step_overrides_them(self):
        def change(doc):
            doc["defaults"].update({"max_tokens": 6000, "thinking": False})
            doc["steps"]["reword"].update({"max_tokens": 12000, "temperature": 0.2, "repair": True})
            doc["steps"]["see"]["frames"] = {"max": 6}
        m = load_manifest(edit(ego_files(), change))
        see, reword = m.step("see"), m.step("reword")
        self.assertEqual((see.max_tokens, see.thinking, see.repair, see.frames.max), (6000, False, False, 6))
        self.assertEqual((reword.max_tokens, reword.thinking, reword.temperature, reword.repair),
                         (12000, False, 0.2, True))
        self.assertEqual(reword.call_settings()["max_tokens"], 12000)
        plain = load_manifest(ego_files()).step("see")
        self.assertEqual((plain.max_tokens, plain.thinking, plain.frames.max), (4000, True, 64))
        self.assertTrue(plain.system.startswith("You annotate video"))

    def test_problems_with_settings_say_where(self):
        def change(doc):
            doc["steps"]["see"].update({"system": "prompts/nope.md", "params": {"max_tokens": 5, "top_p": 0.9}})
            doc["steps"]["status"]["max_tokens"] = 100
        found = dict(problems(edit(ego_files(), change)))
        self.assertIn("no file", found["steps.see.system"])
        self.assertIn("'max_tokens'", found["steps.see.params"])
        self.assertIn("only model steps", found["steps.status.max_tokens"])

    def test_a_setting_changes_the_hash_of_its_step_and_what_reads_it(self):
        before = {s.id: s.hash for s in load_manifest(ego_files()).steps}
        after = {s.id: s.hash for s in load_manifest(edit(
            ego_files(), lambda d: d["steps"]["follow"].update({"max_tokens": 9000}))).steps}
        self.assertEqual({k for k in before if before[k] != after[k]}, {"follow", "decision", "reword", "coach"})


class StepHashTest(unittest.TestCase):
    def hashes(self, files):
        return {s.id: s.hash for s in load_manifest(files).steps}

    def changed(self, files) -> set[str]:
        a, b = self.hashes(ego_files()), self.hashes(files)
        return {k for k in a if a[k] != b[k]}

    def test_editing_a_prompt_reruns_that_step_and_what_reads_it(self):
        files = {**ego_files(), "prompts/reword.md": "Reword each line, shorter."}
        self.assertEqual(self.changed(files), {"reword", "coach"})

    def test_changing_a_model_reruns_everything_downstream(self):
        files = edit(ego_files(), lambda d: d["steps"]["check"].update(model="another-model"))
        self.assertEqual(self.changed(files),
                         {"check", "recover", "status", "follow", "decision", "reword", "coach"})

    def test_editing_code_reruns_the_code_steps_and_downstream(self):
        files = dict(ego_files())
        files["steps/logic.py"] = files["steps/logic.py"].replace(">= 0.4", ">= 0.5")
        # Every code step's hash covers the whole steps/ folder.
        self.assertEqual(self.changed(files), {"status", "follow", "decision", "reword", "coach"})

    def test_changing_a_filter_reruns_that_step(self):
        files = edit(ego_files(), lambda d: d["steps"]["follow"].update(rows="status where status == not_yet"))
        self.assertEqual(self.changed(files), {"follow", "decision", "reword", "coach"})

    def test_renaming_a_prompt_file_or_bumping_the_version_changes_nothing(self):
        files = dict(ego_files())
        files["prompts/looking.md"] = files.pop("prompts/see.md")
        files = edit(files, lambda d: (d["steps"]["see"].update(prompt="prompts/looking.md"),
                                       d.update(version=6, description="new words")))
        self.assertEqual(self.changed(files), set())

    def test_writing_the_same_filter_differently_changes_nothing(self):
        files = edit(ego_files(), lambda d: d["steps"]["recover"].update(rows='check where status=="not_followed"'))
        self.assertEqual(self.changed(files), set())

    def test_manifest_hash_covers_every_file(self):
        a = load_manifest(ego_files()).hash
        b = load_manifest({**ego_files(), "prompts/see.md": "Different."}).hash
        self.assertNotEqual(a, b)


class FilterTest(unittest.TestCase):
    def check(self, text, row, expected):
        def get(f):
            return row[f]
        self.assertEqual(matches(parse_filter(text), get), expected, text)

    def test_comparisons(self):
        row = {"status": "not_followed", "source.origin": "model", "confidence": 0.4, "flag": True}
        self.check("status == not_followed", row, True)
        self.check('status == "not_followed"', row, True)
        self.check("status != not_followed", row, False)
        self.check("status in [not_yet, not_followed]", row, True)
        self.check("status not in [not_yet, not_followed]", row, False)
        self.check("source.origin == model and status == not_followed", row, True)
        self.check("source.origin == dataset or confidence < 0.6", row, True)
        self.check("confidence >= 0.6", row, False)
        self.check("flag == true and (status == followed or confidence < 0.5)", row, True)

    def test_missing_fields(self):
        row = {"status": "followed"}
        self.check("recover.status == followed", row, False)
        self.check("recover.status != followed", row, True)
        self.check("recover.status not in [a]", row, True)
        self.check("recover.status in [a]", row, False)
        self.check("recover.score < 3", row, False)

    def test_numbers_only_compare_with_numbers(self):
        self.check("status < 3", {"status": "followed"}, False)
        self.check("flag > 0", {"flag": True}, False)

    def test_bad_filters(self):
        for text in ["", "status ==", "status in [a, b", "== a", "status = a", "status == a and", "(status == a"]:
            with self.assertRaises(FilterError, msg=text):
                parse_filter(text)

    def test_normal_form(self):
        a = to_text(parse_filter("status in [a, 'b']  and  x == 1"))
        b = to_text(parse_filter('status in ["a", b] and x == 1'))
        self.assertEqual(a, b)


class OutputCheckTest(unittest.TestCase):
    schema = yaml.safe_load((EGO / "schemas" / "decision.json").read_text())

    def test_good_and_bad_answers(self):
        self.assertEqual(check_row_output({"row_id": "r1", "status": "followed", "reason": "ok"}, self.schema),
                         {"status": "followed", "reason": "ok"})
        with self.assertRaises(OutputError) as ctx:
            check_row_output({"status": "maybe", "reason": "x" * 300}, self.schema)
        self.assertIn("status", str(ctx.exception))
        self.assertIn("reason", str(ctx.exception))
        with self.assertRaises(OutputError):
            check_row_output(["followed"], self.schema)


class CodeStepTest(unittest.IsolatedAsyncioTestCase):
    def run_step(self, function, rows, files=None, seconds=20.0):
        return run_code_step(files or ego_files(), "steps/logic.py", function, rows, seconds=seconds, memory_mb=512)

    async def test_status_keeps_and_drops_rows(self):
        rows = [
            {"row_id": "a", "check.status": "followed", "check.reason": "did it"},
            {"row_id": "b", "check.status": "not_followed", "check.reason": "no",
             "recover.status": "underway", "recover.reason": "started late"},
            {"row_id": "c", "check.status": "not_followed", "check.reason": "no",
             "source.origin": "model", "source.reference_status": "followed"},
        ]
        out = await self.run_step("status", rows)
        self.assertEqual(out, [{"row_id": "a", "status": "followed", "reason": "did it"},
                               {"row_id": "b", "status": "underway", "reason": "started late"}])

    async def test_coach_keeps_the_source_line_when_the_rewrite_drifts(self):
        rows = [{"row_id": "a", "source.line": "Put the lid on the pot", "reword.line": "Put the lid on the pot now",
                 "decision.status": "not_yet", "decision.reason": "lid in hand"},
                {"row_id": "b", "source.line": "Put the lid on the pot", "reword.line": "Great! Nice! Perfect work!",
                 "decision.status": "followed", "decision.reason": "done"}]
        out = await self.run_step("coach", rows)
        self.assertEqual([r["line"] for r in out], ["Put the lid on the pot now", "Put the lid on the pot"])

    async def test_failures(self):
        files = {**ego_files(), "steps/logic.py": "\n".join([
            "import os, time",
            "def boom(rows): raise RuntimeError('bad row')",
            "def slow(rows): time.sleep(30)",
            "def stranger(rows): return [{'row_id': 'zzz'}]",
            "def twice(rows): return rows + rows",
            "def notalist(rows): return {'row_id': 'a'}",
            "def chatty(rows):",
            "    print('hello')",
            "    return rows",
            "def secrets(rows): return [{'row_id': r['row_id'], 'env': sorted(os.environ)} for r in rows]",
        ])}
        rows = [{"row_id": "a"}]
        for function, kind in [("boom", "error"), ("stranger", "bad_output"), ("twice", "bad_output"),
                               ("notalist", "bad_output")]:
            with self.assertRaises(CodeStepError, msg=function) as ctx:
                await self.run_step(function, rows, files)
            self.assertEqual(ctx.exception.kind, kind, function)
        with self.assertRaises(CodeStepError) as ctx:
            await self.run_step("slow", rows, files, seconds=1)
        self.assertEqual(ctx.exception.kind, "timeout")
        self.assertIn("RuntimeError: bad row", str(await self._error(files, "boom", rows)))
        self.assertEqual(await self.run_step("chatty", rows, files), rows)     # prints don't break the answer
        os.environ["AMBIENT_TEST_SECRET"] = "s3cret"
        try:
            env = (await self.run_step("secrets", rows, files))[0]["env"]
        finally:
            del os.environ["AMBIENT_TEST_SECRET"]
        self.assertNotIn("AMBIENT_TEST_SECRET", env)
        self.assertFalse(any(k.endswith("_KEY") or k == "DATABASE_URL" for k in env), env)

    async def _error(self, files, function, rows):
        try:
            await self.run_step(function, rows, files)
        except CodeStepError as exc:
            return exc
        return None


if __name__ == "__main__":
    unittest.main()
