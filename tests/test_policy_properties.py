"""Property tests of the merge policy (agentkit.policy.human_review_reasons) on generated change sets.

The expected value of each property comes from the generator, never from policy.match: every path piece is
tagged with its category when it is built, and "inside allowed_paths" is decided by directory prefix."""

import random
import sys
import unittest
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from agentkit import policy  # noqa: E402
from agentkit.gitutil import Change  # noqa: E402

SEEDS = range(500)
EXTRA_GLOBS = policy.parse_extra_globs((ROOT / policy.POLICY_FILE).read_text())
# Every glob whose match alone must keep a change from merging by itself.
GATED_GLOBS = (policy.JUDGE_GLOBS + policy.DECISION_GLOBS + policy.DEPENDENCY_GLOBS
               + policy.IRREVERSIBLE_GLOBS + tuple(EXTRA_GLOBS))
# Ordinary code and test locations: none is a judge, decision, dependency, hard-to-reverse or repository-policy
# path (no auth/, security/, migrations/, schema., secret, credential, conftest.py, noxfile.py, verify, fake_).
ORDINARY_DIRS = ("src", "src/app", "lib/util", "pkg/core", "tests", "src/app/tests", "agentkit", "ageha")
ORDINARY_NAMES = ("core.py", "util.py", "handler.py", "io_helpers.py", "test_core.py", "test_util.py")


@dataclass(frozen=True)
class Piece:
    path: str
    gated: bool  # built from a gated glob


def gated_sample(glob: str, rng: random.Random) -> str:
    """A concrete path that `glob` matches by construction: a leading '**/' becomes nothing or one directory
    (policy.match lets '**/' match nothing), a trailing '/**' a file below it, every other '*' a short string
    without '/'. A glob without '/' matches the file name at any depth, so it is placed at the root or under
    an ordinary directory."""
    g = glob
    head = ""
    if g.startswith("**/"):
        head, g = rng.choice(("", "pkg/", "src/app/")), g[3:]
    tail = ""
    if g.endswith("/**"):
        tail, g = "/" + rng.choice(("x.py", "sub/notes.md")), g[:-3]
    body = "".join(part + rng.choice(("", "x", "_dev")) for part in g.split("*")[:-1]) + g.split("*")[-1]
    path = head + body + tail
    if "/" not in glob and rng.random() < 0.5:
        path = rng.choice(ORDINARY_DIRS) + "/" + path
    return path


def ordinary_piece(rng: random.Random) -> Piece:
    return Piece(f"{rng.choice(ORDINARY_DIRS)}/{rng.choice(ORDINARY_NAMES)}", False)


def any_piece(rng: random.Random) -> Piece:
    if rng.random() < 0.3:
        return Piece(gated_sample(rng.choice(GATED_GLOBS), rng), True)
    return ordinary_piece(rng)


def added_test_diff(path: str, new: bool, n: int) -> str:
    """A unified diff that only adds test lines (no removal, skip marker or trivially true assertion)."""
    head = f"diff --git a/{path} b/{path}\n" + ("new file mode 100644\n--- /dev/null\n" if new
                                                 else f"--- a/{path}\n")
    body = "".join(f"+    def test_case_{n}_{i}(self):\n+        self.assertEqual(add(1, {i}), {i} + 1)\n"
                   for i in range(2))
    return head + f"+++ b/{path}\n@@ -1,0 +1,4 @@\n" + body


@dataclass
class Case:
    changes: list
    pieces: list  # (Piece, Piece | None) per change: path and old_path
    diff: str


def gen_case(rng: random.Random, piece=any_piece, statuses=("A", "M", "D", "R")) -> Case:
    changes, pieces, diffs = [], [], []
    for i in range(rng.randint(1, 6)):
        status = rng.choice(statuses)
        new = piece(rng)
        old = piece(rng) if status == "R" else None
        changes.append(Change(status, new.path, old.path if old else None))
        pieces.append((new, old))
        if status in ("A", "M") and "test_" in new.path and rng.random() < 0.7:
            diffs.append(added_test_diff(new.path, status == "A", i))
    return Case(changes, pieces, "".join(diffs))


def all_pieces(case: Case) -> list:
    return [p for new, old in case.pieces for p in (new, old) if p]


def gen_allowed(rng: random.Random, case: Case) -> tuple:
    dirs = sorted({p.path.rsplit("/", 1)[0] for p in all_pieces(case) if "/" in p.path})
    return tuple(f"{d}/**" for d in dirs if rng.random() < 0.5)


def inside(path: str, allowed: tuple) -> bool:
    return any(path.startswith(a[:-len("**")]) for a in allowed)


def reasons(case: Case, allowed: tuple) -> list:
    return policy.human_review_reasons(case.changes, case.diff, allowed, EXTRA_GLOBS)


class PolicyPropertyTest(unittest.TestCase):
    def test_generator_gives_concrete_paths_and_every_status(self):
        seen_status = set()
        for seed in SEEDS:
            rng = random.Random(seed)
            for g in GATED_GLOBS:
                self.assertNotIn("*", gated_sample(g, rng), g)
            seen_status |= {c.status for c in gen_case(random.Random(seed)).changes}
        self.assertEqual(seen_status, {"A", "M", "D", "R"})

    def test_p1_gated_path_never_merges_by_itself(self):
        hits = 0
        for seed in SEEDS:
            rng = random.Random(seed)
            case = gen_case(rng)
            if not any(p.gated for p in all_pieces(case)):
                continue
            hits += 1
            # With every path in scope only the gated globs can give the reason; then with a random scope.
            for allowed in (("**",), gen_allowed(rng, case)):
                if not reasons(case, allowed):
                    self.fail(f"seed {seed}: gated path merges by itself: {case.changes} allowed={allowed}")
        self.assertGreater(hits, 100)

    def test_p1_each_gated_glob_alone_in_scope(self):
        for seed in SEEDS:
            rng = random.Random(seed)
            glob = GATED_GLOBS[seed % len(GATED_GLOBS)]
            status = rng.choice(("A", "M"))
            case = Case([Change(status, gated_sample(glob, rng))], [], "")
            if not reasons(case, ("**",)):
                self.fail(f"seed {seed}: {glob} sample {case.changes[0].path} merges by itself")

    def test_p2_path_outside_allowed_paths_never_merges_by_itself(self):
        hits = 0
        for seed in SEEDS:
            rng = random.Random(seed)
            case = gen_case(rng)
            allowed = gen_allowed(rng, case)
            outside = [p.path for p in all_pieces(case) if not inside(p.path, allowed)]
            if not outside:
                continue
            hits += 1
            if not reasons(case, allowed):
                self.fail(f"seed {seed}: {outside} outside {allowed} merges by itself: {case.changes}")
        self.assertGreater(hits, 100)

    def test_p3_deletion_always_gives_a_reason(self):
        hits = 0
        for seed in SEEDS:
            rng = random.Random(seed)
            case = gen_case(rng, piece=ordinary_piece)
            if not any(c.status == "D" for c in case.changes):
                continue
            hits += 1
            # Every path in scope and ordinary: only the deletion itself can give the reason.
            if not reasons(case, ("**",)):
                self.fail(f"seed {seed}: deletion merges by itself: {case.changes}")
        self.assertGreater(hits, 100)

    def test_p4_more_changes_never_empty_a_non_empty_result(self):
        hits = 0
        for seed in SEEDS:
            rng = random.Random(seed)
            a = gen_case(rng)
            allowed = gen_allowed(rng, a)
            if not reasons(a, allowed):
                continue
            hits += 1
            b = gen_case(random.Random(seed + 100_000))
            ab = Case(a.changes + b.changes, a.pieces + b.pieces, a.diff + b.diff)
            if not reasons(ab, allowed):
                self.fail(f"seed {seed}: adding {b.changes} emptied {reasons(a, allowed)}")
        self.assertGreater(hits, 100)

    def test_p5_ordinary_in_scope_additions_merge_by_themselves(self):
        with_diff = 0
        for seed in SEEDS:
            rng = random.Random(seed)
            case = gen_case(rng, piece=ordinary_piece, statuses=("A", "M"))
            with_diff += bool(case.diff)
            dirs = sorted({c.path.rsplit("/", 1)[0] for c in case.changes})
            allowed = tuple(f"{d}/**" for d in dirs)
            self.assertTrue(all(inside(c.path, allowed) for c in case.changes))
            got = reasons(case, allowed)
            if got:
                self.fail(f"seed {seed}: ordinary in-scope change set needs a human: {got}: {case.changes}")
        self.assertGreater(with_diff, 100)


if __name__ == "__main__":
    unittest.main()
