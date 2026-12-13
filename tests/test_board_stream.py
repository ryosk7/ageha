"""board.stream_actions: a runtime's stream file read into actions for every vendor, from its head line and a
bounded tail (chat/S7, part 2). Each case is checked against a forward parse of the whole file written here."""

import builtins
import json
import os
import random
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from ageha import board  # noqa: E402
from ageha.board import Action  # noqa: E402
from agentkit.text import say  # noqa: E402

WHO = "model-x"


# ---------------------------------------------------------------- the reference: a forward parse of the whole file

def _ref_short(v, wt):
    s = str(v)
    if wt:
        s = s.replace(wt + "/", "").replace(wt, ".")
    return s.replace("\n", " ")


def _ref_reply(ts, who, text, seq):
    t = str(text or "").strip()
    first = t.splitlines()[0] if t else ""
    return Action(ts, who, "💬 " + first, t, seq)


def _ref_line(raw: bytes):
    """(ts, seq, dict) or None for a line that is not "ts\\tseq\\tjson"."""
    parts = raw.split(b"\t", 2)
    if len(parts) != 3:
        return None
    try:
        ts, seq = float(parts[0]), int(parts[1])
        d = json.loads(parts[2].decode("utf-8"))  # invalid UTF-8 is invalid JSON
    except ValueError:
        return None
    return (ts, seq, d) if isinstance(d, dict) else None


def reference(path: Path, wt: str, limit: int = 400) -> list[Action]:
    try:
        data = path.read_bytes()
    except OSError:
        return []
    lines = data.split(b"\n")[:-1]  # the last piece is not followed by "\n"
    if not lines or not lines[0].startswith(b"#who\t"):
        return []
    who = lines[0][5:].decode("utf-8", errors="replace")
    out: list[Action] = []
    group = None  # [key, text, ts, seq]

    def end_group():
        nonlocal group
        if group and group[1]:  # the joined text exactly, as the body; its first line as the preview
            out.append(Action(group[2], who, "💬 " + group[1].splitlines()[0] if group[1].splitlines() else "💬 ",
                              group[1], group[3]))
        group = None

    for raw in lines[1:]:
        p = _ref_line(raw)
        su = p[2].get("step_update") if p else None
        if (p and p[2].get("event") == "step_update" and isinstance(su, dict)
                and su.get("step_type") == "agent_response" and isinstance(su.get("text_delta"), str)):
            key = json.dumps(su.get("step_index"))
            if group and group[0] == key:
                group[1] += su["text_delta"]
                group[2], group[3] = p[0], p[1]
            else:
                end_group()
                group = [key, su["text_delta"], p[0], p[1]]
            continue
        end_group()
        if not p:
            continue
        ts, seq, d = p
        if d.get("type") == "assistant":
            content = (d.get("message") or {}).get("content")
            for c in content if isinstance(content, list) else []:
                t = c.get("type") if isinstance(c, dict) else None
                if t == "tool_use":
                    i = c.get("input") or {}
                    arg = i.get("file_path") or i.get("command") or i.get("pattern") or i.get("description") or ""
                    out.append(Action(ts, who, f"{c.get('name')} {_ref_short(arg, wt)}".strip(), "", seq))
                elif t == "thinking":
                    out.append(Action(ts, who, say("thinking…"), str(c.get("thinking") or "").strip(), seq))
                elif t == "text":
                    out.append(_ref_reply(ts, who, c.get("text"), seq))
        elif d.get("type") in ("item.started", "item.completed") and isinstance(d.get("item"), dict):
            it, started = d["item"], d["type"] == "item.started"
            code = it.get("exit_code")
            if it.get("type") == "command_execution":
                if started:
                    out.append(Action(ts, who, "$ " + _ref_short(it.get("command") or "", wt), "", seq))
                elif type(code) is int and code != 0:
                    out.append(Action(ts, who, f"$ {_ref_short(it.get('command') or '', wt)} (exit {code})", "", seq))
            elif it.get("type") == "file_change":
                paths = " ".join(_ref_short(c["path"], wt) for c in it.get("changes") or [] if "path" in c)
                out.append(Action(ts, who, f"edit {paths}".strip(), "", seq))
            elif it.get("type") == "reasoning":
                out.append(Action(ts, who, say("thinking…"), str(it.get("text") or "").strip(), seq))
            elif it.get("type") == "agent_message" and not started:
                out.append(_ref_reply(ts, who, it.get("text"), seq))
        elif d.get("event") == "step_update" and isinstance(su, dict):
            if su.get("step_type") == "tool" and su.get("state") == "ACTIVE":
                prm = (su.get("tool_info") or {}).get("parameters") or {}
                arg = next((prm[k] for k in ("Path", "CommandLine", "Command", "Query", "Pattern") if prm.get(k)), "")
                out.append(Action(ts, who, f"{su.get('tool_name')} {_ref_short(arg, wt)}".strip(), "", seq))
    end_group()
    return out[-limit:]


# ---------------------------------------------------------------- writing stream files

def line(ts: float, seq: int, obj) -> bytes:
    body = obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False)
    return f"{ts:.3f}\t{seq}\t{body}\n".encode()


def assistant(*blocks) -> dict:
    return {"type": "assistant", "message": {"content": list(blocks)}}


def text(t: str) -> dict:
    return {"type": "text", "text": t}


def delta(step, t: str) -> dict:
    return {"event": "step_update", "step_update": {"step_index": step, "state": "ACTIVE",
                                                     "step_type": "agent_response", "text_delta": t}}


class Counting:
    """A file object that counts the bytes its reads return."""

    def __init__(self, f, counter):
        self._f, self._n = f, counter

    def read(self, *a):
        b = self._f.read(*a)
        self._n[0] += len(b)
        return b

    def readline(self, *a):
        b = self._f.readline(*a)
        self._n[0] += len(b)
        return b

    def __getattr__(self, name):
        return getattr(self._f, name)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._f.close()


def counted(path: Path, wt: str = "", limit: int = 400):
    """stream_actions' result and the bytes it read."""
    n = [0]
    real = builtins.open

    def opener(*a, **k):
        return Counting(real(*a, **k), n)

    with mock.patch.object(board, "open", opener, create=True):
        res = board.stream_actions(path, wt, limit)
    return res, n[0]


class StreamActionsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def write(self, name: str, *lines: bytes, who: str = WHO) -> Path:
        p = self.dir / name
        p.write_bytes((f"#who\t{who}\n".encode() if who is not None else b"") + b"".join(lines))
        return p

    def agree(self, p: Path, limit: int = 400, wt: str = "") -> list[Action]:
        got = board.stream_actions(p, wt, limit)
        self.assertEqual(got, reference(p, wt, limit))
        for block in (1, 2, 7, 64):  # tails read in tiny blocks cut every line and group
            with mock.patch.object(board, "_STREAM_BLOCK", block):
                self.assertEqual(board.stream_actions(p, wt, limit), got, f"block {block}")
        return got

    # G1
    def test_g1_claude_samples(self):
        p = self.write(
            "c.stream",
            line(1.0, 1, {"type": "system", "subtype": "init"}),
            line(2.0, 2, assistant({"type": "tool_use", "name": "Read", "input": {"file_path": "/w/a.txt"}})),
            line(3.0, 3, {"type": "user"}),
            line(4.0, 4, assistant({"type": "thinking", "thinking": " pondering \n more "})),
            line(5.0, 5, assistant(text("hello\nworld"))),
            line(6.0, 6, {"type": "result", "subtype": "success", "is_error": False}),
        )
        self.assertEqual(self.agree(p, wt="/w"), [
            Action(2.0, WHO, "Read a.txt", "", 2),
            Action(4.0, WHO, say("thinking…"), "pondering \n more", 4),
            Action(5.0, WHO, "💬 hello", "hello\nworld", 5),
        ])
        self.assertEqual(board.stream_actions(p, "")[0].text, "Read /w/a.txt")

    def test_g1_codex_samples(self):
        cmd = "/bin/bash -lc 'cat /w/a.txt'"
        p = self.write(
            "x.stream",
            line(1.0, 1, {"type": "thread.started"}),
            line(2.0, 2, {"type": "item.completed", "item": {"type": "agent_message", "text": "I'll read a.txt."}}),
            line(3.0, 3, {"type": "item.started", "item": {"type": "command_execution", "command": cmd,
                                                           "exit_code": None}}),
            line(4.0, 4, {"type": "item.completed", "item": {"type": "command_execution", "command": cmd,
                                                             "exit_code": 0}}),
            line(5.0, 5, {"type": "item.completed", "item": {"type": "command_execution", "command": cmd,
                                                             "exit_code": 2}}),
            line(6.0, 6, {"type": "item.completed", "item": {"type": "file_change",
                                                             "changes": [{"path": "/w/a.txt"}, {"path": "/w/b"}]}}),
            line(7.0, 7, {"type": "item.completed", "item": {"type": "reasoning", "text": "**Plan**"}}),
            line(8.0, 8, {"type": "item.started", "item": {"type": "agent_message", "text": "partial"}}),
            line(9.0, 9, {"type": "turn.completed"}),
            line(10.0, 10, {}),
        )
        self.assertEqual(self.agree(p, wt="/w"), [
            Action(2.0, WHO, "💬 I'll read a.txt.", "I'll read a.txt.", 2),
            Action(3.0, WHO, "$ /bin/bash -lc 'cat a.txt'", "", 3),
            Action(5.0, WHO, "$ /bin/bash -lc 'cat a.txt' (exit 2)", "", 5),
            Action(6.0, WHO, "edit a.txt b", "", 6),
            Action(7.0, WHO, say("thinking…"), "**Plan**", 7),
        ])

    def test_g1_agy_samples(self):
        tool = {"event": "step_update", "step_update": {"step_index": 2, "state": "ACTIVE", "step_type": "tool",
                                                        "tool_name": "read_file",
                                                        "tool_info": {"parameters": {"Path": "/w/a.txt"}}}}
        done = json.loads(json.dumps(tool))
        done["step_update"]["state"] = "DONE"
        cmd = {"event": "step_update", "step_update": {"step_index": 4, "state": "ACTIVE", "step_type": "tool",
                                                       "tool_name": "run", "tool_info": {"parameters": {
                                                           "Query": "q", "CommandLine": "ls /w"}}}}
        p = self.write(
            "a.stream",
            line(1.0, 1, {"event": "init"}),
            line(2.0, 2, tool),
            line(2.5, 3, done),
            line(3.0, 4, delta(3, "hello")),
            line(4.0, 5, cmd),
            line(5.0, 6, {"event": "result", "result": {"status": "SUCCESS"}}),
        )
        self.assertEqual(self.agree(p, wt="/w"), [
            Action(2.0, WHO, "read_file a.txt", "", 2),
            Action(3.0, WHO, "💬 hello", "hello", 4),
            Action(4.0, WHO, "run ls .", "", 5),
        ])

    # G2
    def test_g2_deltas_of_one_step_form_one_action(self):
        p = self.write(
            "d.stream",
            line(1.0, 1, delta(3, "hel")),
            line(2.0, 2, delta(3, "")),
            line(3.0, 3, delta(3, "lo\nthere")),
            line(4.0, 4, delta(5, "")),
            line(5.0, 5, delta(5, "")),
            line(6.0, 6, delta(6, "next")),
        )
        self.assertEqual(self.agree(p), [
            Action(3.0, WHO, "💬 hello", "hello\nthere", 3),
            Action(6.0, WHO, "💬 next", "next", 6),
        ])

    def test_g2_joined_deltas_keep_their_whitespace(self):
        p = self.write("ws.stream", line(1.0, 1, delta(3, "\n  he")), line(2.0, 2, delta(3, "llo \nthere\n")),
                       line(3.0, 3, delta(4, "  ")))
        self.assertEqual(self.agree(p), [
            Action(2.0, WHO, "💬 ", "\n  hello \nthere\n", 2),  # the first line of the joined text is empty
            Action(3.0, WHO, "💬   ", "  ", 3),
        ])

    # G3
    def test_g3_skipped_lines_and_unreadable_files(self):
        p = self.write(
            "m.stream",
            line(1.0, 1, text("x")),  # not an event dict of a known kind: skipped
            b"no tabs here\n",
            b"1.0\t2\n",
            b"abc\t3\t" + json.dumps(assistant(text("bad ts"))).encode() + b"\n",
            b"1.0\t4.5\t" + json.dumps(assistant(text("bad seq"))).encode() + b"\n",
            b"1.0\t5\t{not json\n",
            b"1.0\t6\t[1, 2]\n",
            b"\n",
            line(6.5, 6, assistant(text("bad utf-8 X"))).replace(b"X", b"\xff\xfe"),
            line(7.0, 7, assistant(text("kept"))),
            line(8.0, 8, assistant(text("fragment")))[:-1],
        )
        self.assertEqual(self.agree(p), [Action(7.0, WHO, "💬 kept", "kept", 7)])
        self.assertEqual(board.stream_actions(self.dir / "missing.stream", ""), [])
        self.assertEqual(board.stream_actions(self.dir, ""), [])  # a directory: unreadable
        body = line(1.0, 1, assistant(text("hi")))
        self.assertEqual(board.stream_actions(self.write("nowho.stream", body, who=None), ""), [])
        self.assertEqual(board.stream_actions(self.write("badwho.stream", b"#whom\tx\n" + body, who=None), ""), [])
        self.assertEqual(board.stream_actions(self.write("cutwho.stream", b"#who\tmodel", who=None), ""), [])
        self.assertEqual(board.stream_actions(self.write("onlywho.stream"), ""), [])
        if os.geteuid() != 0:
            locked = self.write("locked.stream", body)
            locked.chmod(0)
            self.addCleanup(locked.chmod, 0o600)
            self.assertEqual(board.stream_actions(locked, ""), [])

    # G4, G6
    def test_g4_g6_large_streams_read_only_a_bounded_tail(self):
        suffix = b"".join(line(1000.0 + i, 100 + i, assistant(text(f"reply {i}"))) for i in range(500))
        self.assertTrue(all(len(x) < 200 for x in suffix.splitlines()))
        # valid skipped `{}` events, ~1 KB each (a long ts), so the reference parse stays light next to other tests
        filler_line = b"1." + b"0" * 1000 + b"\t1\t{}\n"
        chunk = filler_line * (1024 * 1024 // len(filler_line) + 1)  # just over 1 MB
        reads = []
        for name, chunks in (("small.stream", 1), ("big.stream", 51)):
            p = self.dir / name
            with p.open("wb") as f:
                f.write(f"#who\t{WHO}\n".encode())
                for _ in range(chunks):
                    f.write(chunk)
                f.write(suffix)
            size = p.stat().st_size
            self.assertGreater(size, 50 * 1000 * 1000 if chunks > 1 else 1024 * 1024)
            got, n = counted(p)
            self.assertEqual(len(got), 400)
            self.assertEqual(got, reference(p, ""))
            self.assertEqual(got[0], Action(1100.0, WHO, "💬 reply 100", "reply 100", 200))
            self.assertLessEqual(n, 512 * 1024)
            reads.append(n)
        self.assertEqual(reads[0], reads[1])

    def test_g3_invalid_utf8_in_an_agy_delta_ends_the_group(self):
        p = self.write("u8.stream", line(1.0, 1, delta(3, "hel")),
                       line(2.0, 2, delta(3, "X")).replace(b"X", b"\xc3"), line(3.0, 3, delta(3, "lo")))
        self.assertEqual([a.body for a in self.agree(p)], ["hel", "lo"])

    def test_g4_the_head_read_is_not_read_again_by_the_tail(self):
        # a small stream whose one tail block reaches into the bytes the head read already holds
        filler = line(1.0, 1, {}) * 300
        p = self.write("small.stream", filler,
                       *[line(10.0 + i, 10 + i, assistant(text(f"r{i}"))) for i in range(500)])
        got, n = counted(p)
        self.assertEqual(got, reference(p, ""))
        self.assertEqual(len(got), 400)
        self.assertLessEqual(n, p.stat().st_size)

    # G5
    def test_g5_transcript_actions_keep_seq_zero(self):
        p = self.dir / "t.jsonl"
        p.write_text(json.dumps({"timestamp": "2026-12-11T00:00:00Z", "message": {"role": "assistant", "content": [
            {"type": "tool_use", "name": "Read", "input": {"file_path": "/w/a.txt"}}, text("hi")]}}) + "\n")
        acts = board.transcript_actions(p, WHO, "/w")
        self.assertEqual([(a.text, a.seq) for a in acts], [("Read a.txt", 0), ("💬 hi", 0)])
        self.assertEqual(Action(1.0, WHO, "x").seq, 0)

    # G7
    def test_g7_sparse_streams_read_back_to_the_head(self):
        filler = line(1.0, 1, {}) * 20000
        tail = b"".join(line(500.0 + i, 500 + i, assistant(text(f"r{i}"))) for i in range(399))
        early = line(2.0, 2, assistant(text("early")))
        with_early = self.write("s1.stream", early, filler, tail)
        without = self.write("s2.stream", filler, tail)
        got = board.stream_actions(with_early, "")
        self.assertEqual(got, reference(with_early, ""))
        self.assertEqual(len(got), 400)
        self.assertEqual(got[0].text, "💬 early")
        got = board.stream_actions(without, "")
        self.assertEqual(got, reference(without, ""))
        self.assertEqual(len(got), 399)

    # G8
    def test_g8_delta_group_split_across_blocks_is_whole(self):
        long = "x" * 100_000 + "hel"
        p = self.write("g8.stream", line(1.0, 1, assistant(text("before"))),
                       line(2.0, 2, delta(3, long)), line(3.0, 3, delta(3, "lo")))
        got = self.agree(p, limit=1)
        self.assertEqual(got, [Action(3.0, WHO, "💬 " + long + "lo", long + "lo", 3)])

    # G9
    def test_g9_limit_counts_actions_not_lines(self):
        p = self.write("g9.stream", line(1.0, 1, assistant(text("old"))),
                       line(2.0, 2, assistant({"type": "thinking", "thinking": "t"},
                                              {"type": "tool_use", "name": "Bash", "input": {"command": "ls"}},
                                              text("done"))))
        self.assertEqual(self.agree(p, limit=2), [Action(2.0, WHO, "Bash ls", "", 2),
                                                  Action(2.0, WHO, "💬 done", "done", 2)])
        self.assertEqual(len(self.agree(p, limit=4)), 4)

    # G10
    def test_g10_a_non_delta_line_ends_a_group(self):
        no_delta = {"event": "step_update", "step_update": {"step_index": 3, "state": "DONE",
                                                            "step_type": "agent_response"}}
        middles = {"update without text_delta": line(2.0, 2, no_delta), "malformed": b"garbage\n",
                   "invalid json": b"2.0\t2\t{oops\n", "skipped event": line(2.0, 2, {"type": "turn.completed"})}
        for name, mid in middles.items():
            with self.subTest(name):
                p = self.write("g10.stream", line(1.0, 1, delta(3, "hel")), mid, line(3.0, 3, delta(3, "lo")))
                self.assertEqual(self.agree(p), [Action(1.0, WHO, "💬 hel", "hel", 1),
                                                 Action(3.0, WHO, "💬 lo", "lo", 3)])
                self.assertEqual(self.agree(p, limit=1), [Action(3.0, WHO, "💬 lo", "lo", 3)])
        p = self.write("g10b.stream", line(1.0, 1, delta(3, "hel")), line(3.0, 3, delta(4, "lo")))
        self.assertEqual([a.text for a in self.agree(p)], ["💬 hel", "💬 lo"])

    # G11
    def test_g11_only_supported_claude_blocks_count(self):
        for other in ({"type": "redacted_thinking"}, {}):
            p = self.write("g11.stream", line(1.0, 1, assistant(text("older"))),
                           line(5.0, 9, assistant(text("hello"), other)))
            self.assertEqual(self.agree(p, limit=1), [Action(5.0, WHO, "💬 hello", "hello", 9)])
        p = self.write("g11b.stream", line(5.0, 9, assistant({"type": "redacted_thinking"}, text("a"), {}, text("b"))))
        self.assertEqual(self.agree(p, limit=2), [Action(5.0, WHO, "💬 a", "a", 9), Action(5.0, WHO, "💬 b", "b", 9)])

    def test_random_streams_agree_with_the_forward_parse(self):
        rnd = random.Random(7)
        kinds = [
            lambda i: line(i, i, assistant(*[rnd.choice([text(f"t{i}"), {}, {"type": "redacted_thinking"},
                                                         {"type": "thinking", "thinking": "th"}])
                                             for _ in range(rnd.randint(0, 3))])),
            lambda i: line(i, i, delta(rnd.choice([1, 2]), rnd.choice(["", "a", "b\n", "\n c ", " ", "x" * 30]))),
            lambda i: line(i, i, {}),
            lambda i: b"junk\n",
            lambda i: line(i, i, {"type": "item.completed", "item": {"type": "agent_message", "text": f"m{i}"}}),
        ]
        for case in range(60):
            body = b"".join(rnd.choice(kinds)(i) for i in range(rnd.randint(0, 40)))
            if rnd.random() < 0.3:
                body += b"1.0\t1\t{\"type\""  # a final fragment
            p = self.write(f"r{case}.stream", body)
            for limit in (1, 3, 10, 400):
                self.agree(p, limit=limit)


if __name__ == "__main__":
    unittest.main()
