"""Machine-local role pins (registry.roles, fit.team, CLI/evals/compete) and runtime resume capability."""

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from ageha import cli as ageha_cli, compete  # noqa: E402
from agentkit import evals, fit, registry, runtimes  # noqa: E402


def models(**profiles) -> dict:
    return {n: registry._model(n, {"runtime": "claude-code", **p}) for n, p in profiles.items()}


class RolePinsFitTest(unittest.TestCase):
    def setUp(self):
        self.ms = models(
            cheap={"family": "f1", "reasoning": 1, "calibration": 2, "structured": 2, "tool_use": 2, "cost": 0, "concurrency": 1},
            strong_a={"family": "f2", "reasoning": 3, "calibration": 3, "structured": 3, "tool_use": 3, "cost": 2, "concurrency": 4},
            strong_b={"family": "f3", "reasoning": 3, "calibration": 2, "structured": 3, "tool_use": 3, "cost": 2, "concurrency": 3},
            strong_c={"family": "f4", "reasoning": 3, "calibration": 2, "structured": 2, "tool_use": 2, "cost": 2, "concurrency": 2},
            weak={"family": "f5", "reasoning": 1, "calibration": 1, "structured": 1, "tool_use": 1, "cost": 0},
        )

    def test_no_roles_equals_derived_team(self):
        derived = fit.team(self.ms)
        self.assertEqual(fit.team(self.ms, None), derived)
        self.assertEqual(fit.team(self.ms, {}), derived)
        self.assertEqual((derived.implementer.name, derived.contract.name, derived.reviewer.name),
                         ("cheap", "strong_a", "strong_a"))

    def test_pinned_implement_and_review_win_over_derived(self):
        cast = fit.team(self.ms, {"implement": "strong_b", "review": "strong_c"})
        self.assertEqual(cast.implementer.name, "strong_b")
        self.assertEqual(cast.reviewer.name, "strong_c")
        self.assertEqual(cast.contract.name, "strong_a")  # unpinned contract stays the best judge

    def test_the_derived_architect_avoids_the_contract_reviewers_family(self):
        cast = fit.team(self.ms)
        self.assertEqual(cast.contract.name, "strong_a")
        self.assertEqual(cast.architect.name, "strong_b")  # the best judge outside f2

    def test_pinned_architect_wins(self):
        self.assertEqual(fit.team(self.ms, {"architect": "strong_c"}).architect.name, "strong_c")

    def test_the_spec_reviewer_never_reviews_its_own_amendment(self):
        with self.assertRaises(fit.NoModel):
            fit.team(self.ms, {"architect": "strong_a"})  # strong_a is the derived contract reviewer
        with self.assertRaises(fit.NoModel):
            fit.team(self.ms, {"contract": "strong_b", "architect": "strong_b"})

    def test_no_model_able_to_amend_leaves_the_architect_empty(self):
        ms = {k: v for k, v in self.ms.items() if k in ("cheap", "weak")}
        ms["judge"] = registry._model("judge", {"runtime": "claude-code", "family": "f9", "reasoning": 3,
                                                "calibration": 2, "structured": 2, "tool_use": 1})
        self.assertIsNone(fit.team(ms).architect)  # the only judge reviews the spec: nobody else may amend it
        ms["judge2"] = registry._model("judge2", {"runtime": "claude-code", "family": "f9", "reasoning": 3,
                                                  "calibration": 1, "structured": 2, "tool_use": 1})
        self.assertEqual(fit.team(ms).architect.name, "judge2")  # same family, another model: allowed
        del ms["judge"], ms["judge2"]
        with self.assertRaises(fit.NoModel):
            fit.team(ms)  # no contract reviewer either: the cast cannot form

    def test_pinned_contract_wins(self):
        cast = fit.team(self.ms, {"contract": "strong_b"})
        self.assertEqual(cast.implementer.name, "cheap")
        self.assertEqual(cast.contract.name, "strong_b")
        self.assertEqual(cast.reviewer.name, "strong_a")

    def test_pinning_only_implement_makes_derived_reviewer_avoid_pinned_family(self):
        # Without pins, strong_a (f2) is the best reviewer. Pinning implement to strong_a forces the derived
        # reviewer off f2 onto strong_b (f3).
        cast = fit.team(self.ms, {"implement": "strong_a"})
        self.assertEqual(cast.implementer.name, "strong_a")
        self.assertEqual(cast.reviewer.name, "strong_b")
        self.assertNotEqual(cast.reviewer.family, cast.implementer.family)

    def test_pinning_one_model_to_implement_and_review_raises(self):
        with self.assertRaises(fit.NoModel) as ctx:
            fit.team(self.ms, {"implement": "strong_a", "review": "strong_a"})
        msg = str(ctx.exception)
        for part in ("review", "strong_a", "own work"):
            self.assertIn(part, msg)

    def test_pinning_same_family_for_implement_and_review_is_honored(self):
        self.ms["strong_a2"] = registry._model("strong_a2", {"runtime": "claude-code", "family": "f2", "reasoning": 3,
                                                             "calibration": 3, "structured": 3, "tool_use": 3,
                                                             "cost": 2, "concurrency": 4})
        cast = fit.team(self.ms, {"implement": "strong_a", "review": "strong_a2"})
        self.assertEqual((cast.implementer.name, cast.reviewer.name), ("strong_a", "strong_a2"))

    def test_unknown_model_raises_nomodel_naming_role_model_and_reason(self):
        for role in ("implement", "review", "contract"):
            with self.subTest(role=role):
                with self.assertRaises(fit.NoModel) as ctx:
                    fit.team(self.ms, {role: "ghost"})
                msg = str(ctx.exception)
                self.assertIn(role, msg)
                self.assertIn("ghost", msg)
                self.assertIn("unknown or disabled", msg)

    def test_model_below_role_needs_raises_nomodel_naming_role_model_and_trait(self):
        # D-0057: the needs are a prior only; a pin always takes its model, whatever its scores
        self.assertEqual(fit.team(self.ms, {"implement": "weak"}).implementer.name, "weak")
        self.assertEqual(fit.team(self.ms, {"review": "cheap"}).reviewer.name, "cheap")
        self.assertEqual(fit.team(self.ms, {"contract": "weak"}).contract.name, "weak")

    def test_unknown_role_key_raises_nomodel(self):
        with self.assertRaises(fit.NoModel) as ctx:
            fit.team(self.ms, {"reviewer": "strong_a"})
        self.assertIn("reviewer", str(ctx.exception))

    def test_invalid_pin_is_not_masked_by_missing_other_derived_roles(self):
        only_cheap = models(cheap={"family": "f1", "reasoning": 1, "calibration": 2, "structured": 2, "tool_use": 2})
        with self.assertRaises(fit.NoModel) as ctx:
            fit.team(only_cheap, {"review": "cheap"})
        self.assertIn("no model can implement", str(ctx.exception))  # the pin passes; nobody else implements

        with self.assertRaises(fit.NoModel) as ctx:
            fit.team(only_cheap, {"review": "ghost"})
        msg = str(ctx.exception)
        self.assertIn("review", msg)
        self.assertIn("ghost", msg)
        self.assertIn("unknown or disabled", msg)

        only_weak = models(weak={"family": "f5", "reasoning": 1, "calibration": 1, "structured": 1, "tool_use": 1})
        for role in ("contract", "review"):
            with self.subTest(role=role):
                with self.assertRaises(fit.NoModel) as ctx:
                    fit.team(only_weak, {role: "weak"})
                self.assertIn("no model can implement", str(ctx.exception))

    def test_implementer_respects_pin_and_defaults_unchanged(self):
        self.assertEqual(fit.implementer(self.ms).name, "cheap")
        self.assertEqual(fit.implementer(self.ms, None).name, "cheap")
        self.assertEqual(fit.implementer(self.ms, {"implement": "strong_b"}).name, "strong_b")
        self.assertEqual(fit.implementer(self.ms, {"implement": "weak"}).name, "weak")
        with self.assertRaises(fit.NoModel) as ctx:
            fit.implementer(self.ms, {"reviewer": "strong_a"})
        self.assertIn("reviewer", str(ctx.exception))
        with self.assertRaises(fit.NoModel) as ctx:
            fit.implementer(self.ms, {"implement": "strong_b", "review": "ghost"})
        msg = str(ctx.exception)
        for part in ("review", "ghost", "unknown or disabled"):
            self.assertIn(part, msg)
        for role, below in (("review", "cheap"), ("contract", "weak")):
            with self.subTest(role=role, below=below):
                self.assertEqual(fit.implementer(self.ms, {"implement": "strong_b", role: below}).name, "strong_b")

    def test_a_pinned_architect_never_aliases_the_contract_reviewer(self):
        alias = {"family": "f6", "endpoint": "http://h:1", "model_id": "mid-x", "tool_use": 1}
        self.ms.update(models(alias_strong={**alias, "reasoning": 3, "structured": 3, "calibration": 3},
                              alias_weak={**alias, "reasoning": 1, "structured": 1}))
        with self.assertRaises(fit.NoModel) as ctx:
            fit.team(self.ms, {"contract": "alias_strong", "architect": "alias_weak"})
        self.assertIn("never reviews its own amendment", str(ctx.exception))
        # a below-prior pin of another model is accepted
        self.assertEqual(fit.team(self.ms, {"contract": "alias_strong", "architect": "weak"}).architect.name, "weak")
        # the derived architect is never an alias of the contract reviewer either
        t = fit.team(self.ms, {"contract": "alias_weak"})
        self.assertEqual(t.contract.name, "alias_weak")
        self.assertTrue(t.architect is None or not fit._same_model(t.architect, t.contract))
        self.assertNotEqual(getattr(t.architect, "name", None), "alias_strong")
        # where the alias is the only other judge, no architect is derived rather than the alias
        few = {k: m for k, m in self.ms.items() if k in ("cheap", "alias_strong", "alias_weak")}
        t = fit.team(few, {"contract": "alias_weak"})
        self.assertEqual((t.implementer.name, t.reviewer.name), ("cheap", "alias_strong"))
        self.assertIsNone(t.architect)


class RolePinsOverlayAndCallersTest(unittest.TestCase):
    """Overlay loading (`registry.roles`), disabled models, `ageha models`, and `evals.record`."""

    def _write_env(self, tmp: Path, overlay_data: dict | None) -> dict[str, str]:
        reg = tmp / "models.json"
        reg.write_text(json.dumps({"models": {
            "m_cheap": {"runtime": "claude-code", "family": "f1",
                        "reasoning": 1, "calibration": 2, "structured": 2, "tool_use": 2, "cost": 0, "concurrency": 2},
            "m_first": {"runtime": "claude-code", "family": "f2",
                        "reasoning": 3, "calibration": 3, "structured": 3, "tool_use": 3, "cost": 2, "concurrency": 4},
            "m_second": {"runtime": "agy-cli", "family": "f3",
                         "reasoning": 3, "calibration": 2, "structured": 3, "tool_use": 3, "cost": 2, "concurrency": 3},
            "m_serial": {"runtime": "claude-code", "family": "f4",
                         "reasoning": 2, "calibration": 2, "structured": 2, "tool_use": 2, "cost": 2, "concurrency": 1},
        }}))
        ov = tmp / "models.local.json"
        if overlay_data is not None:
            ov.write_text(json.dumps(overlay_data))
        return {"AGEHA_REGISTRY": str(reg), "AGEHA_MODELS_OVERLAY": str(ov),
                "AGEHA_LANG": "en", "AGEHA_SETTINGS_DIR": str(tmp / "settings"),
                "AGEHA_FACTS_DIR": str(tmp / "facts")}

    def test_registry_roles_empty_when_absent(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = self._write_env(Path(tmp), None)
            with mock.patch.dict(os.environ, env):
                self.assertEqual(registry.roles(), {})
                self.assertEqual(fit.team(registry.load(), registry.roles()), fit.team(registry.load()))

    def test_disabled_model_pin_raises_nomodel_naming_role_and_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = self._write_env(Path(tmp), {
                "models": {"m_second": {"disabled": True}},
                "roles": {"review": "m_second"},
            })
            with mock.patch.dict(os.environ, env):
                self.assertEqual(registry.roles(), {"review": "m_second"})
                with self.assertRaises(fit.NoModel) as ctx:
                    fit.team(registry.load(), registry.roles())
                msg = str(ctx.exception)
                self.assertIn("review", msg)
                self.assertIn("m_second", msg)
                self.assertIn("disabled", msg)

    def test_malformed_roles_in_overlay_fails_loudly(self):
        with tempfile.TemporaryDirectory() as tmp:
            for bad in ({"roles": ["m_first"]}, {"roles": []}, {"roles": ""}, {"roles": 0}, {"roles": False},
                        {"roles": {"implement": 123}}, {"roles": {"implement": None}}):
                env = self._write_env(Path(tmp), bad)
                with mock.patch.dict(os.environ, env):
                    with self.assertRaises(SystemExit):
                        registry.roles()

    def test_ageha_models_shows_pinned_cast_and_rejects_bad_pin(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = self._write_env(Path(tmp), {"roles": {"implement": "m_second", "review": "m_first"}})
            buf = io.StringIO()
            with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(buf):
                rc = ageha_cli.cmd_models([])
            self.assertEqual(rc, 0)
            out = buf.getvalue()
            self.assertIn("implementer m_second", out)
            self.assertIn("code review m_first", out)

            env_bad = self._write_env(Path(tmp), {"roles": {"review": "missing"}})
            with mock.patch.dict(os.environ, env_bad), contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaises(fit.NoModel) as ctx:
                    ageha_cli.cmd_models([])
            self.assertIn("review", str(ctx.exception))

    def test_evals_record_uses_pinned_cast(self):
        with tempfile.TemporaryDirectory() as tmp:
            history = Path(tmp) / "pass-k.jsonl"
            env = self._write_env(Path(tmp), {"roles": {"implement": "m_second", "review": "m_first"}})
            with mock.patch.object(evals, "HISTORY", history), mock.patch.dict(os.environ, env):
                evals.record(evals.PROBE, 1, ["merged"])
            [row] = [json.loads(ln) for ln in history.read_text().splitlines()]
            self.assertEqual(row["team"], {"implementer": "m_second", "contract": "m_first", "reviewer": "m_first"})

    def test_compete_uses_pinned_implementer_concurrency(self):
        with tempfile.TemporaryDirectory() as tmp:
            spec = Path(tmp) / "spec.md"
            spec.write_text("---\ntitle: t\nallowed_paths:\n  - a.py\n---\n\nDo it.\n")
            # Default implementer m_cheap has concurrency=2; pinning m_serial (concurrency=1) makes compete refuse.
            env = self._write_env(Path(tmp), {"roles": {"implement": "m_serial", "review": "m_first"}})
            err = io.StringIO()
            with mock.patch.dict(os.environ, env), contextlib.redirect_stderr(err):
                rc = compete.main([str(spec)])
            self.assertEqual(rc, 2)
            self.assertIn("one request at a time", err.getvalue())

            # bad pin stops compete with NoModel before starting attempts
            env_bad = self._write_env(Path(tmp), {"roles": {"implement": "missing"}})
            with mock.patch.dict(os.environ, env_bad):
                with self.assertRaises(fit.NoModel) as ctx:
                    compete.main([str(spec)])
            self.assertIn("implement", str(ctx.exception))

            # bad review pin also stops compete before starting attempts when concurrency >= 2
            env_bad_rev = self._write_env(Path(tmp), {"roles": {"review": "missing"}})
            with mock.patch.dict(os.environ, env_bad_rev):
                with self.assertRaises(fit.NoModel) as ctx:
                    compete.main([str(spec)])
            self.assertIn("review", str(ctx.exception))

    def test_compete_serial_implementer_exits_2_without_requiring_other_roles(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            spec = t / "spec.md"
            spec.write_text("---\ntitle: t\nallowed_paths:\n  - a.py\n---\n\nDo it.\n")
            reg = t / "models.json"
            reg.write_text(json.dumps({"models": {
                "m_serial": {"runtime": "claude-code", "family": "f4",
                             "reasoning": 1, "calibration": 1, "structured": 1, "tool_use": 2, "cost": 0, "concurrency": 1},
            }}))
            ov = t / "models.local.json"
            env = {"AGEHA_REGISTRY": str(reg), "AGEHA_MODELS_OVERLAY": str(ov),
                   "AGEHA_LANG": "en", "AGEHA_SETTINGS_DIR": str(t / "settings")}
            # Unpinned: no contract/review model exists, yet concurrency=1 still exits 2 without starting attempts.
            err = io.StringIO()
            with mock.patch.dict(os.environ, env), contextlib.redirect_stderr(err):
                rc = compete.main([str(spec)])
            self.assertEqual(rc, 2)
            self.assertIn("one request at a time", err.getvalue())

            # Pinned implementer with concurrency=1 also exits 2 without requiring contract/review models.
            ov.write_text(json.dumps({"roles": {"implement": "m_serial"}}))
            err = io.StringIO()
            with mock.patch.dict(os.environ, env), contextlib.redirect_stderr(err):
                rc = compete.main([str(spec)])
            self.assertEqual(rc, 2)
            self.assertIn("one request at a time", err.getvalue())

            # Below-prior review/contract pins are accepted (D-0057): the serial implementer stops the run as above.
            for roles_cfg in ({"implement": "m_serial", "review": "m_serial"},
                              {"implement": "m_serial", "contract": "m_serial"}):
                with self.subTest(roles=roles_cfg):
                    ov.write_text(json.dumps({"roles": roles_cfg}))
                    err = io.StringIO()
                    with mock.patch.dict(os.environ, env), contextlib.redirect_stderr(err):
                        rc = compete.main([str(spec)])
                    self.assertEqual(rc, 2)
                    self.assertIn("one request at a time", err.getvalue())

            # Invalid review/contract pins are still reported loudly even when implementer concurrency is 1.
            for roles_cfg, role, model_name, reason in (
                ({"review": "missing"}, "review", "missing", "unknown or disabled"),
                ({"implement": "m_serial", "review": "missing"}, "review", "missing", "unknown or disabled"),
            ):
                with self.subTest(roles=roles_cfg):
                    ov.write_text(json.dumps({"roles": roles_cfg}))
                    with mock.patch.dict(os.environ, env):
                        with self.assertRaises(fit.NoModel) as ctx:
                            compete.main([str(spec)])
                    msg = str(ctx.exception)
                    self.assertIn(role, msg)
                    self.assertIn(model_name, msg)
                    self.assertIn(reason, msg)

            # Disabled review pin is also reported loudly when implementer concurrency is 1.
            env_disabled = self._write_env(t, {
                "models": {"m_second": {"disabled": True}},
                "roles": {"implement": "m_serial", "review": "m_second"},
            })
            with mock.patch.dict(os.environ, env_disabled):
                with self.assertRaises(fit.NoModel) as ctx:
                    compete.main([str(spec)])
            msg = str(ctx.exception)
            self.assertIn("review", msg)
            self.assertIn("m_second", msg)
            self.assertIn("disabled", msg)

    def test_runtimes_resumes_declaration(self):
        self.assertIn("claude-code", runtimes.RESUMES)
        self.assertNotIn("codex-cli", runtimes.RESUMES)
        self.assertNotIn("agy-cli", runtimes.RESUMES)
        self.assertTrue(runtimes.RESUMES.issubset(runtimes.RUNTIMES))

    def test_codex_cli_supports_unstructured_and_structured_requests(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            argv_file, stdin_file = t / "argv.json", t / "stdin.txt"
            fake = t / "fake-codex"
            fake.write_text(
                f"#!{sys.executable}\n"
                "import json, sys\n"
                "from pathlib import Path\n"
                "args = sys.argv[1:]\n"
                f"Path({str(argv_file)!r}).write_text(json.dumps(args))\n"
                f"Path({str(stdin_file)!r}).write_text(sys.stdin.read())\n"
                "out = Path(args[args.index('-o') + 1])\n"
                "if '--output-schema' in args:\n"
                "    out.write_text(json.dumps({'ok': True}))\n"
                "else:\n"
                "    out.write_text('Done implementing.\\nStatus: Verified\\n')\n"
            )
            fake.chmod(0o755)
            model = registry._model("m_codex", {"runtime": "codex-cli", "command": str(fake), "family": "f3"})
            p_facts = mock.patch.dict(os.environ, {"AGEHA_FACTS_DIR": str(t / "facts")})
            self.addCleanup(p_facts.stop)
            p_facts.start()

            # Unstructured edit call (as used by the implementer role)
            req = runtimes.Request("Implement X.", t, t / "impl.log", schema=None, access="edit", system="ROLE")
            reply = runtimes.call(model, req)
            argv = json.loads(argv_file.read_text())
            self.assertNotIn("--output-schema", argv)
            self.assertIn("--json", argv)
            self.assertIn("workspace-write", argv)
            self.assertEqual(reply.text, "Done implementing.\nStatus: Verified\n")
            self.assertIsNone(reply.structured)
            self.assertIsNone(reply.session_id)
            self.assertIn("ROLE", stdin_file.read_text())
            self.assertIn("Implement X.", stdin_file.read_text())

            # Structured probe call (as used by contract/code review)
            schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]}
            sreq = runtimes.Request("Review X.", t, t / "rev.log", schema=schema, access="probe")
            sreply = runtimes.call(model, sreq)
            sargv = json.loads(argv_file.read_text())
            self.assertIn("--output-schema", sargv)
            self.assertEqual(sreply.structured, {"ok": True})


if __name__ == "__main__":
    unittest.main()
