"""Unit tests for the Geneo Cloud Runner modular refactor (Wave 3 QA).

Covers the split of the 4,018-line monolith into config.py, prompts.py,
ai_router.py, browser.py and the thin orchestrator geneo_runner.py.

Stdlib only (unittest, os, re, sys, io, ast, importlib, shutil, tempfile,
contextlib, urllib.parse, unittest.mock). No network access required.
PyYAML is optional: test_workflow_yaml_hygiene falls back to text assertions
when it is not installed.

Run from the repo root:
    python -m unittest discover -s tests -v
"""

import ast
import contextlib
import importlib
import io
import os
import re
import shutil
import sys
import tempfile
import unittest
import urllib.parse
from unittest import mock

# Make the repo root importable regardless of how this file is invoked.
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

import ai_router  # noqa: E402
import browser  # noqa: E402
import config  # noqa: E402
import geneo_runner  # noqa: E402
import prompts  # noqa: E402

WORKFLOWS_DIR = os.path.join(REPO_ROOT, ".github", "workflows")
REFACTOR_MODULES = ("config", "prompts", "ai_router", "browser", "geneo_runner")


def _read_source(module_name: str) -> str:
    path = os.path.join(REPO_ROOT, module_name + ".py")
    with open(path, "r", encoding="utf-8") as fh:
        return fh.read()


def _imported_top_names(source: str) -> set:
    """Top-level module names imported by a source file (ast-based, docstring-safe)."""
    tree = ast.parse(source)
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                names.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                names.add(node.module.split(".")[0])
    return names


def _forbidden_import_line(src: str, forbidden) -> re.Match:
    """Matches real ``import <name>`` / ``from <name> ...`` lines only.

    Docstring/comment mentions are allowed (e.g. config.py's docstring explains
    why ai_router/browser may import it), so the check is on import statements,
    not bare substring occurrences.
    """
    pat = re.compile(r"^\s*(?:import|from)\s+(?:" + "|".join(forbidden) + r")\b", re.M)
    return pat.search(src)


class TestRefactor(unittest.TestCase):

    # ------------------------------------------------------------------
    # 1. No circular imports; orchestrator re-exports identity.
    # ------------------------------------------------------------------
    def test_no_circular_imports_and_reexports(self):
        sources = {m: _read_source(m) for m in REFACTOR_MODULES}
        imports = {m: _imported_top_names(sources[m]) for m in REFACTOR_MODULES}

        # config.py: stdlib only. Must not import ai_router, browser or geneo_runner.
        self.assertEqual(imports["config"] & {"ai_router", "browser", "geneo_runner"}, set(),
                         "config.py must not import ai_router/browser/geneo_runner, got: %s"
                         % sorted(imports["config"]))
        self.assertIsNone(_forbidden_import_line(sources["config"], ["ai_router", "browser", "geneo_runner"]))

        # prompts.py: pure string constants. Must not import anything from the refactor.
        self.assertEqual(imports["prompts"] & {"ai_router", "browser", "geneo_runner", "config"}, set(),
                         "prompts.py must not import refactor modules, got: %s"
                         % sorted(imports["prompts"]))
        self.assertIsNone(_forbidden_import_line(sources["prompts"], ["ai_router", "browser", "geneo_runner", "config"]))

        # ai_router.py: imports config + prompts (+ google-genai/stdlib). Must NOT import
        # browser or geneo_runner (no cycle: browser -> config only, ai_router -> config/prompts).
        self.assertFalse(imports["ai_router"] & {"browser", "geneo_runner"},
                         "ai_router.py must not import browser/geneo_runner")
        self.assertIsNone(_forbidden_import_line(sources["ai_router"], ["browser", "geneo_runner"]))
        self.assertIn("config", imports["ai_router"])
        self.assertIn("prompts", imports["ai_router"])

        # browser.py: imports config (+ playwright/stdlib). Must NOT import ai_router/geneo_runner.
        self.assertFalse(imports["browser"] & {"ai_router", "geneo_runner"},
                         "browser.py must not import ai_router/geneo_runner")
        self.assertIsNone(_forbidden_import_line(sources["browser"], ["ai_router", "geneo_runner"]))
        self.assertIn("config", imports["browser"])

        # geneo_runner.py (orchestrator) imports all four modules.
        self.assertTrue({"config", "prompts", "ai_router", "browser"} <= imports["geneo_runner"],
                        "geneo_runner.py must import config/prompts/ai_router/browser, got: %s"
                        % sorted(imports["geneo_runner"]))

        # `import geneo_runner` succeeds and legacy re-exports are the SAME objects
        # as the source-module versions.
        gr = importlib.import_module("geneo_runner")  # succeeds (already imported above)
        self.assertIs(gr.parse_geneo_accounts, config.parse_geneo_accounts)
        self.assertIs(gr.safe_account_slug, config.safe_account_slug)
        self.assertIs(gr._build_daily_runs_url, ai_router._build_daily_runs_url)
        self.assertIs(gr.solve_text_with_deepseek_verified, ai_router.solve_text_with_deepseek_verified)
        self.assertIs(gr._pick_aligned_badge_column, browser._pick_aligned_badge_column)
        self.assertIs(gr.is_subject_list_url, browser.is_subject_list_url)
        self.assertIs(gr.AUDIT_PROMPT_3_TEMPLATE, prompts.AUDIT_PROMPT_3_TEMPLATE)

        for name in ("parse_geneo_accounts", "safe_account_slug", "_build_daily_runs_url",
                     "solve_text_with_deepseek_verified", "_pick_aligned_badge_column",
                     "is_subject_list_url"):
            self.assertTrue(callable(getattr(gr, name)), "geneo_runner.%s must be callable" % name)
        self.assertIsInstance(gr.AUDIT_PROMPT_3_TEMPLATE, str)
        # Orchestrator entry points still exist.
        for name in ("solve_active_subject", "run_cycle", "run_all_accounts", "main"):
            self.assertTrue(callable(getattr(gr, name)), "geneo_runner.%s must exist" % name)

    # ------------------------------------------------------------------
    # 2. Daily-runs guard URL is percent-encoded.
    # ------------------------------------------------------------------
    def test_daily_runs_url_encoding(self):
        since = "2026-01-01T00:00:00Z"
        url = ai_router._build_daily_runs_url("owner/geneo-cloud-runner", since)

        self.assertTrue(url.startswith("https://"), "url must be https: %s" % url)
        self.assertIn("created=%3E%3D", url)
        self.assertNotIn("created>=", url)
        self.assertNotIn(">=", url)  # the whole query must be encoded, not just the key

        parsed = urllib.parse.urlsplit(url)
        self.assertEqual(parsed.scheme, "https")
        self.assertEqual(parsed.netloc, "api.github.com")
        self.assertEqual(parsed.path, "/repos/owner/geneo-cloud-runner/actions/runs")

        # Round-trip: the decoded query carries the exact filter GitHub needs.
        qs = urllib.parse.parse_qs(parsed.query)
        self.assertEqual(qs.get("created"), [">=" + since])
        self.assertEqual(qs.get("per_page"), ["1"])

    # ------------------------------------------------------------------
    # 3. parse_geneo_accounts: supported formats + env read timing.
    # ------------------------------------------------------------------
    def test_parse_geneo_accounts_formats(self):
        pga = config.parse_geneo_accounts

        # (a) JSON list of {"user","password"} objects (GENEO_ACCOUNTS_JSON style).
        out = pga('[{"user": "id1", "password": "pw1"}, {"user": "id2", "pass": "pw2"}]')
        self.assertEqual(out, [("id1", "pw1"), ("id2", "pw2")])
        self.assertIsInstance(out, list)
        self.assertIsInstance(out[0], tuple)

        # Alias keys: username/geneo_id/id/email for the user, password for the pass.
        out = pga('[{"username": "u2", "password": "p2"}, {"geneo_id": "u3", "pass": "p3"},'
                  ' {"email": "u4", "pass": "p4"}, {"id": "u5", "password": "p5"}]')
        self.assertEqual(out, [("u2", "p2"), ("u3", "p3"), ("u4", "p4"), ("u5", "p5")])

        # JSON list of [user, pass] pairs.
        out = pga('[["li", "lp"], ["lj", "lp2"]]')
        self.assertEqual(out, [("li", "lp"), ("lj", "lp2")])

        # (b) JSON object map {"id": "pass"}.
        out = pga('{"id1": "pw1", "id2": "pw2"}')
        self.assertEqual(out, [("id1", "pw1"), ("id2", "pw2")])

        # Single JSON object with user/pass keys is treated as one account.
        out = pga('{"user": "solo", "pass": "pw"}')
        self.assertEqual(out, [("solo", "pw")])

        # (c) Newline-separated "user:pass" block; # comments and blank lines skipped.
        out = pga("alice:pw1\nbob:pw2\n# comment line\n\n")
        self.assertEqual(out, [("alice", "pw1"), ("bob", "pw2")])

        # (d) Comma-separated "user,pass" lines.
        out = pga("carol,pw3\ndave,pw4")
        self.assertEqual(out, [("carol", "pw3"), ("dave", "pw4")])

        # Tab-separated form (also supported by the line parser).
        out = pga("eve\tpw5")
        self.assertEqual(out, [("eve", "pw5")])

        # Duplicate user IDs: first entry wins (case-insensitive dedup).
        with contextlib.redirect_stdout(io.StringIO()):
            out = pga('[{"user": "dup", "pass": "p1"}, {"user": "DUP", "pass": "p2"}]')
        self.assertEqual(out, [("dup", "p1")])

        # Empty input -> empty list.
        self.assertEqual(pga(""), [])
        self.assertEqual(pga("   \n  \n"), [])

        # Malformed JSON raises ValueError with the source name.
        with self.assertRaises(ValueError) as ctx:
            pga('[{"user": "x", "pass": "y"', source_name="GENEO_ACCOUNTS_JSON")
        self.assertIn("GENEO_ACCOUNTS_JSON", str(ctx.exception))

        # (e) Env vars are read at MODULE IMPORT time (not at call time): the
        # function parses its `raw` argument, while config.GENEO_ACCOUNTS is
        # computed once at import. Verify with env patching + reload.
        saved_accounts = config.GENEO_ACCOUNTS
        try:
            with mock.patch.dict(os.environ, {"GENEO_ACCOUNTS_JSON": '[{"user": "envu", "pass": "envp"}]'}):
                importlib.reload(config)
                self.assertEqual(config.GENEO_ACCOUNTS, [("envu", "envp")])
                # The function itself still parses its argument at call time.
                self.assertEqual(config.parse_geneo_accounts('[{"user": "a", "pass": "b"}]'),
                                 [("a", "b")])
        finally:
            importlib.reload(config)        # restore module state from the real environment
            importlib.reload(geneo_runner)  # rebind geneo_runner's from-imports to the reloaded config
            self.assertEqual(config.GENEO_ACCOUNTS, saved_accounts)
            self.assertIs(geneo_runner.parse_geneo_accounts, config.parse_geneo_accounts)

    # ------------------------------------------------------------------
    # 4. safe_account_slug + active_debug_dir reflect config.DEBUG_SUBDIR.
    # ------------------------------------------------------------------
    def test_safe_account_slug_and_debug_dir(self):
        slug = config.safe_account_slug("some.user@x.com")
        self.assertEqual(slug, "some_user")
        self.assertNotIn("@", slug)
        self.assertNotIn(" ", slug)
        self.assertTrue(slug.islower())
        self.assertRegex(slug, r"^[a-z0-9_-]+$")  # Windows-folder-safe

        self.assertEqual(config.safe_account_slug(""), "account")
        self.assertEqual(config.safe_account_slug("  @  "), "account")
        self.assertEqual(config.safe_account_slug("User Name!@#$"), "user_name")
        self.assertEqual(config.safe_account_slug("abcdefghijklmnop", max_len=5), "abcde")
        self.assertLessEqual(len(config.safe_account_slug("x" * 100)), 24)

        # active_debug_dir() must follow config.DEBUG_SUBDIR at call time.
        original_subdir = config.DEBUG_SUBDIR
        tmp = tempfile.mkdtemp(prefix="geneo_qa_")
        try:
            config.DEBUG_SUBDIR = "qa_test_subdir"
            out = config.active_debug_dir(tmp)
            self.assertEqual(os.path.basename(out), "qa_test_subdir")
            self.assertTrue(out.endswith(config.DEBUG_SUBDIR))
            self.assertTrue(out.startswith(tmp))
            self.assertTrue(os.path.isdir(out))

            config.DEBUG_SUBDIR = ""
            out2 = config.active_debug_dir(tmp)
            self.assertEqual(out2, tmp)
        finally:
            config.DEBUG_SUBDIR = original_subdir
            shutil.rmtree(tmp, ignore_errors=True)

    # ------------------------------------------------------------------
    # 5. Prompt placeholders format cleanly.
    # ------------------------------------------------------------------
    def test_prompt_placeholders(self):
        formatter = __import__("string").Formatter()

        # AUDIT_PROMPT_3_TEMPLATE uses exactly these 8 keys; conf1/conf2 are :.2f.
        fields = {}
        for (_lit, field_name, spec, _conv) in formatter.parse(prompts.AUDIT_PROMPT_3_TEMPLATE):
            if field_name:
                fields[field_name] = spec
        self.assertEqual(set(fields), {"ans1", "txt1", "conf1", "reason1",
                                       "ans2", "txt2", "conf2", "reason2"})
        self.assertEqual(fields["conf1"], ".2f")
        self.assertEqual(fields["conf2"], ".2f")

        formatted = prompts.AUDIT_PROMPT_3_TEMPLATE.format(
            ans1='["1"]', txt1='["True"]', conf1=0.95, reason1="reason one",
            ans2='["2"]', txt2='["False"]', conf2=0.9, reason2="reason two",
        )
        self.assertIn('answers=["1"]', formatted)
        self.assertIn('texts=["True"]', formatted)
        self.assertIn("confidence=0.95", formatted)
        self.assertIn("confidence=0.90", formatted)
        self.assertIn("reasoning=reason one", formatted)
        self.assertIn("reasoning=reason two", formatted)
        # Escaped {{ }} JSON braces must render as literal single braces.
        self.assertIn('{\n  "reasoning"', formatted)
        self.assertNotIn("{{", formatted)

        # A missing required key raises KeyError.
        with self.assertRaises(KeyError):
            prompts.AUDIT_PROMPT_3_TEMPLATE.format(
                ans1="x", txt1="y", conf1=0.9, reason1="r", ans2="x", txt2="y", conf2=0.9,
            )  # reason2 missing

        # DEEPSEEK_SOLVER_PROMPT uses exactly {ui_type} and {question_text}.
        dfields = {f for (_lit, f, _spec, _conv) in formatter.parse(prompts.DEEPSEEK_SOLVER_PROMPT) if f}
        self.assertEqual(dfields, {"ui_type", "question_text"})
        d = prompts.DEEPSEEK_SOLVER_PROMPT.format(ui_type="mcq_single", question_text="What is 2+2?")
        self.assertIn("mcq_single", d)
        self.assertIn("What is 2+2?", d)
        self.assertIn('{"need_vision": true}', d)
        with self.assertRaises(KeyError):
            prompts.DEEPSEEK_SOLVER_PROMPT.format(ui_type="mcq_single")

        # SOLVER_PROMPT / RECHECK_PROMPT_2 / TIEBREAK_PROMPT_4 are raw strings
        # used WITHOUT .format() (ai_router passes them verbatim with the screenshot);
        # assert their structural relationships instead.
        self.assertTrue(prompts.SOLVER_PROMPT.strip())
        self.assertTrue(prompts.RECHECK_PROMPT_2.strip())
        self.assertTrue(prompts.TIEBREAK_PROMPT_4.startswith(prompts.RECHECK_PROMPT_2))
        self.assertIn("tie-breaker", prompts.TIEBREAK_PROMPT_4)
        self.assertIn("Gemini Vision", prompts.ROUTER_VISION_FALLBACK_MSG)

    # ------------------------------------------------------------------
    # 6. _pick_aligned_badge_column column selection.
    # ------------------------------------------------------------------
    def test_pick_aligned_badge_column(self):
        pick = browser._pick_aligned_badge_column

        # Positive case: an aligned 1-2-3-4 column at x=100 (y 300/360/420/480)
        # versus a decoy "1" digit inside the question stem at (400, 50) and a
        # "2" candidate above it that does not extend the decoy's column.
        candidates = {
            "1": [{"x": 400.0, "y": 50.0}, {"x": 100.0, "y": 300.0}],
            "2": [{"x": 100.0, "y": 360.0}, {"x": 100.0, "y": 110.0}],
            "3": [{"x": 100.0, "y": 420.0}],
            "4": [{"x": 100.0, "y": 480.0}],
        }
        result = pick(candidates, ("1", "2", "3", "4"))
        self.assertEqual(set(result.keys()), {"1", "2", "3", "4"})
        self.assertEqual(result["1"], {"x": 100.0, "y": 300.0})
        self.assertEqual(result["2"], {"x": 100.0, "y": 360.0})
        self.assertEqual(result["3"], {"x": 100.0, "y": 420.0})
        self.assertEqual(result["4"], {"x": 100.0, "y": 480.0})
        ys = [result[k]["y"] for k in ("1", "2", "3", "4")]
        self.assertEqual(ys, sorted(ys))  # strictly increasing top-to-bottom

        # Misaligned case: "2" sits 150px right of the "1" anchor (> 32px tolerance)
        # so no column of >= 2 badges can be built -> empty result.
        misaligned = {
            "1": [{"x": 100.0, "y": 300.0}],
            "2": [{"x": 250.0, "y": 360.0}],
            "3": [{"x": 100.0, "y": 420.0}],
            "4": [{"x": 100.0, "y": 480.0}],
        }
        self.assertEqual(pick(misaligned, ("1", "2", "3", "4")), {})

        # Two full columns: the LOWER one wins (score prefers greater anchor Y).
        two_columns = {
            "1": [{"x": 100.0, "y": 300.0}, {"x": 200.0, "y": 100.0}],
            "2": [{"x": 100.0, "y": 360.0}, {"x": 200.0, "y": 160.0}],
            "3": [{"x": 100.0, "y": 420.0}, {"x": 200.0, "y": 220.0}],
            "4": [{"x": 100.0, "y": 480.0}, {"x": 200.0, "y": 280.0}],
        }
        result = pick(two_columns, ("1", "2", "3", "4"))
        self.assertEqual(result["1"], {"x": 100.0, "y": 300.0})
        self.assertEqual(result["4"], {"x": 100.0, "y": 480.0})

        # Degenerate/empty case: no candidates at all -> empty dict.
        self.assertEqual(pick({}, ("1", "2", "3", "4")), {})

        # Partial column (only labels 1 and 2 present, >= 2 matched) is accepted.
        partial = {"1": [{"x": 100.0, "y": 300.0}], "2": [{"x": 100.0, "y": 360.0}]}
        result = pick(partial, ("1", "2", "3", "4"))
        self.assertEqual(set(result.keys()), {"1", "2"})

    # ------------------------------------------------------------------
    # 7. solve_text_with_deepseek_verified control flow (mocked, no API key).
    # ------------------------------------------------------------------
    def test_deepseek_verified_router(self):
        fn = ai_router.solve_text_with_deepseek_verified

        def mk(answers, conf, need_vision=False):
            return {
                "reasoning": "test reasoning",
                "type": "mcq_single",
                "answers": list(answers),
                "answer_texts": ["option text"] * len(answers),
                "confidence": conf,
                "need_vision": need_vision,
            }

        # (a) DeepSeek unavailable (None) -> (None, "vision_fallback"); one call only.
        with mock.patch.object(ai_router, "solve_with_deepseek", return_value=None) as m, \
                mock.patch.object(config, "MAX_EFFORT", True), \
                mock.patch.object(config, "SURE_CONFIDENCE", 0.90):
            result, status = fn("What is 2+2?", "mcq_single")
        self.assertIsInstance(result, (dict, type(None)))
        self.assertIsInstance(status, str)
        self.assertEqual(status, "vision_fallback")
        self.assertIsNone(result)
        self.assertEqual(m.call_count, 1)

        # (b) need_vision answer -> vision_fallback path; no second pass.
        with mock.patch.object(ai_router, "solve_with_deepseek",
                               return_value={"need_vision": True}) as m, \
                mock.patch.object(config, "MAX_EFFORT", True), \
                mock.patch.object(config, "SURE_CONFIDENCE", 0.90):
            result, status = fn("Solve the figure.", "mcq_single")
        self.assertEqual(status, "vision_fallback")
        self.assertEqual(result, {"need_vision": True})
        self.assertEqual(m.call_count, 1)

        # (c) 2-pass accept path: both passes agree on ("1",) and both >= 0.90.
        #     The higher-confidence pass is chosen and carries _verify_meta.
        ds1 = mk(["1"], 0.95)
        ds2 = mk(["1"], 0.96)
        with mock.patch.object(ai_router, "solve_with_deepseek", side_effect=[ds1, ds2]) as m, \
                mock.patch.object(config, "MAX_EFFORT", True), \
                mock.patch.object(config, "SURE_CONFIDENCE", 0.90):
            result, status = fn("What is 2+2?", "mcq_single")
        self.assertEqual(status, "deepseek")
        self.assertIsInstance(result, dict)
        self.assertIs(result, ds2)  # c2 > c1 -> pass 2 chosen
        self.assertEqual(result["answers"], ["1"])
        self.assertIn("_verify_meta", result)
        meta = result["_verify_meta"]
        self.assertEqual(meta["checks"], 2)
        self.assertEqual(meta["status"], "deepseek_2/2")
        self.assertEqual(meta["confidence"], round((0.95 + 0.96) / 2.0, 2))
        self.assertEqual(m.call_count, 2)
        # Pass 1 uses plain positional args; pass 2 is the independent recheck.
        first_call = m.call_args_list[0]
        self.assertEqual(first_call.args, ("What is 2+2?", "mcq_single"))
        second_call = m.call_args_list[1]
        self.assertTrue(second_call.kwargs.get("recheck"))
        self.assertEqual(second_call.kwargs.get("temperature"), 0.15)

        # (d) Disagreement -> (None, "vision_fallback") after two passes.
        ds1 = mk(["1"], 0.95)
        ds2 = mk(["2"], 0.95)
        with mock.patch.object(ai_router, "solve_with_deepseek", side_effect=[ds1, ds2]) as m, \
                mock.patch.object(config, "MAX_EFFORT", True), \
                mock.patch.object(config, "SURE_CONFIDENCE", 0.90):
            result, status = fn("What is 2+2?", "mcq_single")
        self.assertEqual(status, "vision_fallback")
        self.assertIsNone(result)
        self.assertEqual(m.call_count, 2)

        # (e) Agreement but both below SURE_CONFIDENCE -> (None, "vision_fallback").
        ds1 = mk(["1"], 0.50)
        ds2 = mk(["1"], 0.50)
        with mock.patch.object(ai_router, "solve_with_deepseek", side_effect=[ds1, ds2]) as m, \
                mock.patch.object(config, "MAX_EFFORT", True), \
                mock.patch.object(config, "SURE_CONFIDENCE", 0.90):
            result, status = fn("What is 2+2?", "mcq_single")
        self.assertEqual(status, "vision_fallback")
        self.assertIsNone(result)
        self.assertEqual(m.call_count, 2)

    # ------------------------------------------------------------------
    # 8. Workflow YAML hygiene (tabs, gate wiring, cron, mobile commands).
    # ------------------------------------------------------------------
    def test_workflow_yaml_hygiene(self):
        geneo_path = os.path.join(WORKFLOWS_DIR, "geneo.yml")
        mobile_path = os.path.join(WORKFLOWS_DIR, "mobile-control.yml")
        with open(geneo_path, "r", encoding="utf-8") as fh:
            geneo_text = fh.read()
        with open(mobile_path, "r", encoding="utf-8") as fh:
            mobile_text = fh.read()

        # (a) No tab characters in either file.
        self.assertNotIn("\t", geneo_text, "geneo.yml contains a tab character")
        self.assertNotIn("\t", mobile_text, "mobile-control.yml contains a tab character")

        # (b) geneo.yml structure: a "gate" step id, gated steps referencing
        #     steps.gate.outputs.should_run, and cron schedule entries.
        self.assertRegex(geneo_text, r"(?m)^\s*id:\s*gate\s*$", "geneo.yml must define id: gate")
        self.assertIn("Pre-gate", geneo_text)
        gate_refs = re.findall(r"steps\.gate\.outputs\.should_run", geneo_text)
        self.assertGreaterEqual(len(gate_refs), 3,
                                "gated steps must reference steps.gate.outputs.should_run")
        self.assertRegex(geneo_text, r"(?m)^\s*-\s*cron:", "geneo.yml must keep cron schedule entries")
        self.assertIn("schedule:", geneo_text)
        self.assertIn("workflow_dispatch", geneo_text)

        # (c) mobile-control.yml handles /run, /cancel and /logs.
        for cmd in ("/run", "/cancel", "/logs"):
            self.assertIn(cmd, mobile_text, "mobile-control.yml must handle %s" % cmd)
        for case in ("/run)", "/cancel)", "/logs)"):
            self.assertIn(case, mobile_text, "mobile-control.yml case block %s missing" % case)

        # PyYAML structural validation when available; text assertions above
        # are the fallback when it is not installed.
        try:
            import yaml
        except ImportError:
            yaml = None
        if yaml is not None:
            geneo_doc = yaml.safe_load(geneo_text)
            mobile_doc = yaml.safe_load(mobile_text)
            self.assertIsInstance(geneo_doc, dict)
            self.assertIsInstance(mobile_doc, dict)
            # PyYAML (YAML 1.1) parses the `on:` trigger key as the boolean True.
            on_section = geneo_doc.get(True, geneo_doc.get("on"))
            self.assertIsNotNone(on_section, "geneo.yml must keep its trigger section")
            self.assertIn("schedule", on_section)
            geneo_steps = geneo_doc["jobs"]["check-and-solve"]["steps"]
            gate_ids = [s.get("id") for s in geneo_steps if isinstance(s, dict)]
            self.assertIn("gate", gate_ids)
            gated = [s for s in geneo_steps
                     if isinstance(s, dict) and "should_run" in str(s.get("if", ""))]
            self.assertGreaterEqual(len(gated), 3)
            self.assertEqual(mobile_doc["jobs"]["control"]["steps"][0]["name"],
                             "Handle mobile command")


if __name__ == "__main__":
    unittest.main()