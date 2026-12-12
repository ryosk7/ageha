"""agentkit/modelfacts.py record(): the lock covers the write and flush; fsync runs after it is released (G16)."""

import fcntl
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from agentkit import modelfacts as mf  # noqa: E402


def _obs(scope="s", at=1.0):
    return mf.Observation(scope=scope, at=at, ok=True, input_tokens=None, output_tokens=5, elapsed_s=1.0,
                          stated_context_window=None, stated_max_output_tokens=None, overflow=False,
                          error_n_ctx=None, error_prompt_tokens=None, rate_limited=False, concurrent=0)


class FsyncAfterUnlockTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = mock.patch.dict(os.environ, {"AGEHA_FACTS_DIR": self.tmp.name})
        env.start()
        self.addCleanup(env.stop)

    def test_lock_is_free_when_fsync_runs_and_fsync_still_runs(self):
        scope = "lock scope"
        path = mf._file(scope)
        real_fsync = os.fsync
        seen: list[bool] = []

        def fsync(fd):
            with open(path, "ab") as other:  # a second, separate open file description
                try:
                    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    seen.append(False)
                else:
                    seen.append(True)
                    fcntl.flock(other, fcntl.LOCK_UN)
            real_fsync(fd)

        with mock.patch("agentkit.modelfacts.os.fsync", side_effect=fsync) as patched:
            mf.record(_obs(scope, 1.0))
            self.assertEqual(patched.call_count, 1)
            mf.record(_obs(scope, 2.0))
            self.assertEqual(patched.call_count, 2)
        self.assertEqual(seen, [True, True])
        self.assertEqual([o.at for o in mf.load(scope)], [1.0, 2.0])
        self.assertEqual([o.output_tokens for o in mf.load(scope)], [5, 5])


if __name__ == "__main__":
    unittest.main()
