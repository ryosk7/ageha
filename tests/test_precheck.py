"""A light model pre-checks each spec before the contract reviewer is spent on it (roadmap team/S3, D-0055)."""

import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from agentkit import events, fit, registry, store, task  # noqa: E402
from agentkit.registry import Model  # noqa: E402
from test_task import RepoFixture  # noqa: E402

ROOT = HERE.parent
LIMIT = json.dumps({"type": "result", "is_error": True, "result": "You've hit your usage limit. Try again at 2:12 PM."})
NO_OUTPUT = json.dumps({"type": "result", "is_error": False, "result": "", "structured_output": None})
BROKEN = json.dumps({"type": "result", "is_error": True, "result": "something broke"})
REJECT = {"agree": False, "issues": ["allowed_paths lacks the test file the spec asks for"]}


def _load(registry_file: Path, overlay: dict | None = None) -> dict[str, Model]:
    with tempfile.TemporaryDirectory() as d:
        o = Path(d) / "overlay.json"
        if overlay is not None:
            o.write_text(json.dumps(overlay))
        with mock.patch.dict(os.environ, {"AGEHA_REGISTRY": str(registry_file), "AGEHA_MODELS_OVERLAY": str(o)}):
            return registry.load()


def _without_trial(models: dict[str, Model]) -> dict[str, Model]:
    return {k: m for k, m in models.items() if not m.trial}


def _names(ms) -> list[str]:
    return [m.name if m else None for m in ms]


def _cast(models: dict[str, Model]) -> tuple:
    t = fit.team(models)
    return (_names([t.implementer, t.contract, t.reviewer, t.architect]), _names(fit.council(models)),
            fit.judge("judge", models).name, fit.judge("propose", models).name)


def _m(name: str, **kw) -> Model:
    base = dict(runtime="claude-code", family=name, reasoning=2, calibration=2, structured=2, tool_use=2, cost=1)
    return Model(name=name, **{**base, **kw})


class TrialAndCastTest(unittest.TestCase):

    def test_the_trial_field_is_read_and_defaults_to_false(self):
        models = _load(ROOT / "models.json")
        trial = [m for m in models.values() if m.trial]
        self.assertEqual(len(trial), 1)
        self.assertEqual((trial[0].cost, trial[0].reasoning, trial[0].runtime), (1, 2, "claude-code"))
        self.assertTrue(any(not m.trial for m in models.values()))
        cleared = _load(ROOT / "models.json", {"models": {trial[0].name: {"trial": False}}})
        self.assertFalse(cleared[trial[0].name].trial)  # an overlay may set it like any other key

    def test_g1_the_cast_of_the_shipped_registry_is_unchanged(self):
        models = _load(ROOT / "models.json")
        self.assertEqual(_cast(models), _cast(_without_trial(models)))

    def test_g9_an_overlay_that_disables_the_cost_0_profile_keeps_the_cast(self):
        shipped = _load(ROOT / "models.json")
        free = [m.name for m in shipped.values() if m.cost == 0]
        self.assertEqual(len(free), 1)
        models = _load(ROOT / "models.json", {"models": {free[0]: {"disabled": True}}})
        self.assertNotIn(free[0], models)
        self.assertEqual(_cast(models), _cast(_without_trial(models)))
        self.assertEqual(fit.team(models).implementer.cost, 2)

    def test_able_leaves_out_trial_models_for_every_role_but_a_pin_still_gives_one(self):
        strong = _m("strong", reasoning=3, calibration=3, structured=3, tool_use=3, trial=True)
        for role in fit.NEEDS:
            self.assertEqual(fit.able(role, {"strong": strong}), [], role)
        other = _m("other", reasoning=3, cost=2)
        models = {"strong": strong, "other": other}
        self.assertEqual(fit.team(models, {"contract": "strong"}).contract.name, "strong")
        self.assertEqual(fit.team(models).contract.name, "other")


class PrecheckSelectionTest(unittest.TestCase):

    def test_g2_the_lowest_cost_able_model_first_then_the_best_judge(self):
        contract = _m("contract", reasoning=3, cost=3)
        models = {"contract": contract,
                  "weak": _m("weak", reasoning=1, cost=0),                     # reasoning too low
                  "unstructured": _m("unstructured", structured=1, cost=0),    # structured too low
                  "dear": _m("dear", reasoning=3, cost=3),                     # no cheaper than the contract
                  "b": _m("b", cost=1, calibration=2),
                  "a": _m("a", cost=1, calibration=3),
                  "cheap": _m("cheap", cost=0, trial=True)}
        self.assertEqual(_names(fit.precheck(models, contract)), ["cheap", "a", "b"])

    def test_g10_the_shipped_trial_entry_is_the_first_candidate(self):
        models = _load(ROOT / "models.json")
        cands = fit.precheck(models, fit.team(models).contract)
        self.assertTrue(cands[0].trial)
        self.assertEqual(cands[0].cost, 1)
        self.assertNotIn(0, [m.cost for m in cands])  # the cost-0 profile reasons too weakly

    def test_g11_the_test_registry_has_no_candidate(self):
        models = _load(HERE / "models.test.json")
        self.assertEqual(fit.precheck(models, fit.team(models).contract), [])


class TrustedTest(unittest.TestCase):
    """G8: the record decides authority; G14: it belongs to the model identity."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._root = store.ROOT
        store.ROOT = Path(self.tmp.name) / "state"
        env = mock.patch.dict(os.environ, {"AGEHA_FACTS_DIR": str(Path(self.tmp.name) / "facts")})
        env.start()
        self.addCleanup(env.stop)
        self.model = _m("light", model_id="m-1")
        self.n = 0

    def tearDown(self):
        store.ROOT = self._root
        self.tmp.cleanup()

    def ident(self, m: Model | None = None) -> dict:
        m = m or self.model
        return {"model": m.name, "runtime": m.runtime, "model_id": m.model_id, "endpoint": m.endpoint}

    def pair(self, confirmed: bool, **pre):
        self.n += 1
        tid = f"t{self.n}"
        events.append(tid, "prechecked", **{**self.ident(), "agree": False, "issues": 1, "blocking": False, **pre})
        events.append(tid, "contract_reviewed", agree=not confirmed, issues=[], advice=[], passes=1)

    def test_below_the_pair_count_is_not_trusted_at_it_is(self):
        for _ in range(4):
            self.pair(True)
        self.assertFalse(task._precheck_trusted(self.model))
        self.pair(True)
        self.assertTrue(task._precheck_trusted(self.model))

    def test_below_the_precision_is_not_trusted(self):
        for i in range(10):
            self.pair(i != 0)  # 9 of 10 confirmed: exactly 0.9 is enough
        self.assertTrue(task._precheck_trusted(self.model))
        self.pair(False)  # 9 of 11
        self.assertFalse(task._precheck_trusted(self.model))

    def test_blocking_agreeing_or_erroring_prechecks_are_not_pairs(self):
        for pre in ({"blocking": True}, {"agree": True}, {"agree": None, "error": "agent_error"}):
            for _ in range(5):
                self.pair(True, **pre)
        self.assertFalse(task._precheck_trusted(self.model))

    def test_only_the_first_pair_of_a_task_and_only_a_first_pass_verdict_count(self):
        for i in range(4):
            self.pair(True)
        events.append("t1", "prechecked", **self.ident(), agree=False, issues=1, blocking=False)
        events.append("t1", "contract_reviewed", agree=False, issues=[], advice=[], passes=1)
        events.append("later", "prechecked", **self.ident(), agree=False, issues=1, blocking=False)
        events.append("later", "contract_reviewed", agree=False, issues=[], advice=[], passes=2)
        self.assertFalse(task._precheck_trusted(self.model))

    def test_the_record_belongs_to_the_model_identity(self):
        for _ in range(5):
            self.pair(True)
        self.assertTrue(task._precheck_trusted(self.model))
        for change in ({"model_id": "m-2"}, {"endpoint": "http://x"}, {"runtime": "codex-cli"}, {"name": "renamed"}):
            self.assertFalse(task._precheck_trusted(_m(**{"name": "light", "model_id": "m-1", **change})), change)

    def test_events_without_the_identity_fields_are_not_pairs(self):
        for _ in range(5):
            self.n += 1
            events.append(f"t{self.n}", "prechecked", model="light", agree=False, issues=1, blocking=False)
            events.append(f"t{self.n}", "contract_reviewed", agree=False, issues=[], advice=[], passes=1)
        self.assertFalse(task._precheck_trusted(_m("light")))


class PrecheckPipelineTest(RepoFixture):
    """Two trial candidates with their own fakes: `cheap` (cost 0) is tried before `second` (cost 1); the contract
    reviewer (cost 2) counts its calls in the usual FAKE_DIR."""

    def setUp(self):
        super().setUp()
        base = Path(self.tmp.name)
        self.env["AGEHA_FACTS_DIR"] = str(base / "facts")
        reg = json.loads((HERE / "models.test.json").read_text())
        self.dirs = {}
        for name, cost in (("cheap", 0), ("second", 1)):
            d = base / f"fake-{name}"
            d.mkdir()
            self.dirs[name] = d
            w = base / "bin" / name
            w.write_text(f"#!/bin/sh\nFAKE_ROLE=claude FAKE_DIR={d} exec {sys.executable} {HERE / 'fake_agent.py'} \"$@\"\n")
            w.chmod(0o755)
            env = f"AGENTKIT_PRECHECK_{name.upper()}"
            self.env[env] = str(w)
            reg["models"][name] = {"runtime": "claude-code", "command_env": env, "family": f"f-{name}",
                                   "reasoning": 2, "calibration": 2, "structured": 2, "tool_use": 2, "cost": cost,
                                   "trial": True}
        self.registry = base / "models.precheck.json"
        self.registry.write_text(json.dumps(reg))
        self.env["AGEHA_REGISTRY"] = str(self.registry)

    def pre(self, name, file, body):
        (self.dirs[name] / file).write_text(body if isinstance(body, str) else json.dumps(body))

    def pre_calls(self, name):
        f = self.dirs[name] / "count-contract"
        return int(f.read_text()) if f.exists() else 0

    def events_of(self, r):
        con = sqlite3.connect(self.state / "events.db")
        rows = con.execute("SELECT type, payload FROM events WHERE task_id = ? ORDER BY seq", (r["task"],)).fetchall()
        return [(t, json.loads(p)) for t, p in rows]

    def kinds(self, evs, *types):
        return [t for t, _ in evs if t in types]

    def seed(self, model_id="", n=5):
        self.state.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(self.state / "events.db")
        con.execute(events.SCHEMA)
        for i in range(n):
            pre = {"model": "cheap", "runtime": "claude-code", "model_id": model_id, "endpoint": "", "agree": False,
                   "issues": 1, "blocking": False}
            con.execute("INSERT INTO events VALUES (?, 1, ?, 'prechecked', ?)", (f"seed{i}", time.time(), json.dumps(pre)))
            con.execute("INSERT INTO events VALUES (?, 2, ?, 'contract_reviewed', ?)",
                        (f"seed{i}", time.time(), json.dumps({"agree": False, "issues": ["x"], "passes": 1})))
        con.commit()
        con.close()

    def implement(self):
        self.script("implement-1.sh", "echo 'x = 1' >> calc.py\n")

    def test_g4_an_accepting_precheck_goes_on_to_the_contract_review(self):
        self.implement()
        rc, r = self.run_task()
        self.assertEqual(r["status"], "merged", r)
        self.assertEqual((self.pre_calls("cheap"), self.pre_calls("second"), self.calls("contract")), (1, 0, 1))
        evs = self.events_of(r)
        self.assertEqual(self.kinds(evs, "prechecked", "contract_reviewed"), ["prechecked", "contract_reviewed"])
        pre = next(p for t, p in evs if t == "prechecked")
        self.assertEqual((pre["model"], pre["agree"], pre["issues"], pre["blocking"]), ("cheap", True, 0, False))
        self.assertEqual((pre["runtime"], pre["model_id"], pre["endpoint"]), ("claude-code", "", ""))
        argv = json.loads((self.dirs["cheap"] / "argv-contract-1.json").read_text())
        self.assertIn("--json-schema", argv)  # the contract prompt and schema

    def test_g7_an_untrusted_rejection_only_runs_beside_the_contract_review(self):
        self.implement()
        self.pre("cheap", "contract-1.json", REJECT)
        rc, r = self.run_task()
        self.assertEqual(r["status"], "merged", r)
        self.assertEqual(self.calls("contract"), 1)
        self.assertNotIn("allowed_paths lacks", (self.fake / "prompt-contract-1.txt").read_text())
        evs = self.events_of(r)
        self.assertEqual(self.kinds(evs, "prechecked", "contract_reviewed"), ["prechecked", "contract_reviewed"])
        pre = next(p for t, p in evs if t == "prechecked")
        self.assertEqual((pre["agree"], pre["blocking"], pre["issues"]), (False, False, 1))

    def test_g7_too_few_or_unconfirmed_pairs_do_not_give_authority(self):
        self.seed(n=4)
        self.implement()
        self.pre("cheap", "contract-1.json", REJECT)
        rc, r = self.run_task()
        self.assertEqual(r["status"], "merged", r)
        self.assertEqual(self.calls("contract"), 1)

    def test_g3_a_trusted_rejection_stops_the_task_without_the_contract_reviewer(self):
        self.seed()
        self.pre("cheap", "contract-1.json", REJECT)
        rc, r = self.run_task()
        self.assertEqual((rc, r["status"], r["stop_reason"]), (4, "escalated", "contract_rejected"), r)
        self.assertTrue(r["message"].startswith("precheck: revise the spec (the precheck found blocking issues): "),
                        r["message"])
        self.assertIn("allowed_paths lacks", r["message"])
        self.assertEqual(self.calls("contract"), 0)
        st = self.task_state(r)
        self.assertEqual((st["contract"]["agree"], st["contract"]["precheck"]), (False, "cheap"))
        pre = [p for t, p in self.events_of(r) if t == "prechecked"]
        self.assertEqual([(p["agree"], p["blocking"]) for p in pre], [(False, True)])

    def test_g3_a_trusted_acceptance_goes_on_to_the_contract_review(self):
        self.seed()
        self.implement()
        rc, r = self.run_task()
        self.assertEqual(r["status"], "merged", r)
        self.assertEqual(self.calls("contract"), 1)

    def test_g14_another_model_behind_the_same_profile_starts_with_no_record(self):
        self.seed()  # earned with model_id ""
        Path(self.env["AGEHA_MODELS_OVERLAY"]).write_text(json.dumps({"models": {"cheap": {"model_id": "m-new"}}}))
        self.implement()
        self.pre("cheap", "contract-1.json", REJECT)
        rc, r = self.run_task()
        self.assertEqual(r["status"], "merged", r)
        self.assertEqual(self.calls("contract"), 1)
        pre = [p for t, p in self.events_of(r) if t == "prechecked"]
        self.assertEqual([(p["blocking"], p["model_id"]) for p in pre], [(False, "m-new")])

    def test_g12_g13_a_resting_candidate_is_never_called_the_next_one_is(self):
        self.state.mkdir(parents=True, exist_ok=True)
        (self.state / "resting.json").write_text(json.dumps({"cheap": time.time() + 3600}))
        self.implement()
        rc, r = self.run_task()
        self.assertEqual(r["status"], "merged", r)
        self.assertEqual((self.pre_calls("cheap"), self.pre_calls("second"), self.calls("contract")), (0, 1, 1))
        evs = self.events_of(r)
        self.assertEqual(self.kinds(evs, "prechecked", "contract_reviewed", "model_unavailable"),
                         ["prechecked", "contract_reviewed"])
        self.assertEqual(next(p for t, p in evs if t == "prechecked")["model"], "second")

    def transient(self, kind, body):
        self.implement()
        self.pre("cheap", "contract-1.result.json", body)
        rc, r = self.run_task()
        self.assertEqual(r["status"], "merged", r)
        self.assertEqual((self.pre_calls("cheap"), self.pre_calls("second"), self.calls("contract")), (1, 1, 1))
        evs = self.events_of(r)
        self.assertEqual(self.kinds(evs, "model_unavailable", "prechecked", "contract_reviewed"),
                         ["model_unavailable", "prechecked", "contract_reviewed"])
        gone = next(p for t, p in evs if t == "model_unavailable")
        self.assertEqual((gone["role"], gone["model"], gone["kind"], gone["replaced"]),
                         ("precheck", "cheap", kind, True))
        self.assertEqual(next(p for t, p in evs if t == "prechecked")["model"], "second")
        self.assertIn("cheap", self.task_state(r)["context"]["unavailable"])
        f = self.state / "resting.json"
        return json.loads(f.read_text()) if f.exists() else {}

    def test_g12_g13_a_rate_limited_candidate_rests_and_the_next_one_is_called(self):
        self.assertIn("cheap", self.transient("rate_limited", LIMIT))

    def test_g12_g13_an_unavailable_candidate_is_replaced_without_resting(self):
        self.assertNotIn("cheap", self.transient("unavailable", NO_OUTPUT))

    def test_g5_g12_with_every_candidate_out_of_service_the_contract_review_runs(self):
        self.state.mkdir(parents=True, exist_ok=True)
        (self.state / "resting.json").write_text(json.dumps({"cheap": time.time() + 3600,
                                                             "second": time.time() + 3600}))
        self.implement()
        rc, r = self.run_task()
        self.assertEqual(r["status"], "merged", r)
        self.assertEqual((self.pre_calls("cheap"), self.pre_calls("second"), self.calls("contract")), (0, 0, 1))
        evs = self.events_of(r)
        self.assertEqual(self.kinds(evs, "prechecked", "model_unavailable"), [])
        self.assertNotIn("precheck", [p.get("kind") for t, p in evs if t == "step"])

    def test_g15_a_non_transient_error_ends_the_precheck(self):
        self.implement()
        self.pre("cheap", "contract-1.result.json", BROKEN)
        rc, r = self.run_task()
        self.assertEqual(r["status"], "merged", r)
        self.assertEqual((self.pre_calls("cheap"), self.pre_calls("second"), self.calls("contract")), (1, 0, 1))
        evs = self.events_of(r)
        self.assertEqual(self.kinds(evs, "prechecked", "contract_reviewed", "model_unavailable"),
                         ["prechecked", "contract_reviewed"])
        pre = next(p for t, p in evs if t == "prechecked")
        self.assertEqual((pre["model"], pre["agree"], pre["error"]), ("cheap", None, "agent_error"))
        self.assertNotIn("cheap", self.task_state(r)["context"].get("unavailable", []))
        self.assertFalse((self.state / "resting.json").exists()
                         and "cheap" in json.loads((self.state / "resting.json").read_text()))


class NoCandidatePipelineTest(RepoFixture):

    def test_g5_with_no_able_precheck_model_the_task_goes_straight_to_the_contract_review(self):
        self.script("implement-1.sh", "echo 'x = 1' >> calc.py\n")
        self.env["AGEHA_FACTS_DIR"] = str(Path(self.tmp.name) / "facts")
        rc, r = self.run_task()
        self.assertEqual(r["status"], "merged", r)
        con = sqlite3.connect(self.state / "events.db")
        types = [t for (t,) in con.execute("SELECT type FROM events WHERE task_id = ?", (r["task"],))]
        self.assertNotIn("prechecked", types)
        self.assertIn("contract_reviewed", types)


if __name__ == "__main__":
    unittest.main()
