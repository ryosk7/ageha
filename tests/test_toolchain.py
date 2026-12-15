"""agentkit/toolchain.py: the toolchain found from version files and PATH (environment/S2), in a fake $HOME."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentkit import runtimes, toolchain  # noqa: E402


def _exe(p: Path) -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("#!/bin/sh\n")
    p.chmod(0o755)
    return p


class DetectTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(os.path.realpath(self.tmp.name))
        self.home = self.base / "home"
        self.home.mkdir()
        self.repo = self.base / "repo"
        self.repo.mkdir()
        self.empty = self.base / "emptybin"
        self.empty.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def _detect(self, *path_dirs):
        env = {"HOME": str(self.home), "PATH": os.pathsep.join(map(str, path_dirs or (self.empty,)))}
        return toolchain.detect(self.repo, env)

    def _assert_safe(self, tc):  # G3 and the Must-not lines
        for p in map(Path, tc.read):
            self.assertTrue(p.is_relative_to(self.home) and p != self.home, p)
            for s in (".config", ".ssh", ".aws", ".gnupg"):
                self.assertFalse(p.is_relative_to(self.home / s), p)

    def test_g1_ruby_from_version_file_not_on_path(self):
        ruby = self.home / ".local/share/rv/rubies/ruby-4.0.7"
        _exe(ruby / "bin/ruby")
        (self.repo / ".ruby-version").write_text("4.0.7\n")
        (self.repo / "Gemfile").write_text("")
        (self.home / ".gem").mkdir()
        tc = self._detect()
        self.assertEqual(tc.read, (str(ruby), str(self.home / ".gem")))
        self.assertEqual(tc.path, (str(ruby / "bin"),))

    def test_version_prefixes_and_first_layout_wins(self):
        a = self.home / ".rbenv/versions/3.3.1"
        b = self.home / ".asdf/installs/ruby/3.3.1"
        a.mkdir(parents=True)
        b.mkdir(parents=True)
        (self.repo / ".ruby-version").write_text("ruby-3.3.1\n")
        self.assertEqual(self._detect().read, (str(a),))

    def test_tool_versions_mise_nvmrc_and_uv_glob(self):
        node = self.home / ".nvm/versions/node/v20.1.0"
        py = self.home / ".local/share/uv/python/cpython-3.12.4-linux-x86_64-gnu"
        ruby = self.home / ".local/share/mise/installs/ruby/3.4.0"
        for d in (node, py, ruby):
            (d / "bin").mkdir(parents=True)
        (self.repo / ".nvmrc").write_text("v20.1.0\n")
        (self.repo / ".tool-versions").write_text("# c\nnodejs 20.1.0 18.0.0\npython 3.12\n")
        (self.repo / "mise.toml").write_text('[tools]\nruby = "3.4.0"\n')
        tc = self._detect()
        self.assertEqual(tc.read, (str(node), str(py), str(ruby)))
        self.assertEqual(tc.path, (str(node / "bin"), str(py / "bin"), str(ruby / "bin")))

    def test_each_version_file_form_alone(self):
        node = self.home / ".nvm/versions/node/v20.1.0"
        ruby = self.home / ".rbenv/versions/3.3.1"
        py = self.home / ".pyenv/versions/3.12.1"
        for d in (node, ruby, py):
            (d / "bin").mkdir(parents=True)
        cases = (
            (".nvmrc", "v20.1.0\n", node),
            (".node-version", "20.1.0", node),
            (".ruby-version", "# pinned\n\n3.3.1\n", ruby),
            (".python-version", "3.12.1\n", py),
            (".tool-versions", "golang 1.22\nterraform 1.5\nnodejs v20.1.0\n", node),
            (".tool-versions", "ruby 3.3.1 3.2.0  # newest first\n", ruby),
            ("mise.toml", '[tools]\ngo = "1.22"\nnode = ["20.1.0", "18"]\n', node),
            (".mise.toml", '[tools]\npython = { version = "3.12.1" }\n', py),
        )
        for name, text, want in cases:
            with self.subTest(name=name, text=text):
                (self.repo / name).write_text(text)
                try:
                    tc = self._detect()
                finally:
                    (self.repo / name).unlink()
                self.assertEqual(tc, toolchain.Toolchain((str(want),), (str(want / "bin"),)))

    def test_unknown_tools_alone_give_nothing(self):
        (self.repo / ".tool-versions").write_text("golang 1.22\nterraform 1.5\n")
        (self.repo / "mise.toml").write_text('[tools]\ngo = "1.22"\n')
        self.assertEqual(self._detect(), toolchain.Toolchain())

    def test_an_install_without_bin_adds_no_path_entry(self):
        ruby = self.home / ".rbenv/versions/3.3.1"
        ruby.mkdir(parents=True)
        (self.repo / ".ruby-version").write_text("3.3.1")
        self.assertEqual(self._detect(), toolchain.Toolchain((str(ruby),), ()))

    def test_toolchain_is_frozen(self):
        with self.assertRaises(AttributeError):
            toolchain.Toolchain().read = ("x",)  # type: ignore[misc]

    def test_a_bin_outside_home_never_goes_ahead_of_one_that_resolved_first(self):
        system = self.base / "usr/bin"
        _exe(system / "ruby")
        _exe(system / "node")
        nvm = _exe(self.home / ".nvm/versions/node/v20.1.0/bin/node").parent
        (self.repo / "Gemfile").write_text("")
        (self.repo / "package.json").write_text("{}")
        tc = self._detect(nvm, system)
        self.assertEqual(tc.path, (str(nvm),))
        self.assertEqual(tc.read, (str(nvm.parent),))

    def test_path_bins_keep_the_order_of_their_path_entries(self):
        node = _exe(self.home / ".nvm/versions/node/v20.1.0/bin/node").parent
        ruby = _exe(self.home / ".rubies/ruby-3.3.1/bin/ruby").parent
        (self.repo / "Gemfile").write_text("")
        (self.repo / "package.json").write_text("{}")
        self.assertEqual(self._detect(node, ruby).path, (str(node), str(ruby)))

    def test_a_version_naming_a_path_is_ignored(self):
        (self.home / ".config").mkdir()
        (self.home / ".rbenv/versions").mkdir(parents=True)
        for v in ("../../.config", "../..", "/etc", "*"):
            with self.subTest(v=v):
                (self.repo / ".ruby-version").write_text(v)
                self.assertEqual(self._detect(), toolchain.Toolchain())

    def test_g2_node_on_path_resolving_into_local_node(self):
        real = _exe(self.home / ".local/node/bin/node")
        link = self.base / "links"
        link.mkdir()
        (link / "node").symlink_to(real)
        (self.repo / "package.json").write_text("{}")
        (self.home / ".npm").mkdir()
        tc = self._detect(link)
        self.assertEqual(tc.read, (str(self.home / ".local/node"), str(self.home / ".npm")))
        self.assertEqual(tc.path, (str(self.home / ".local/node/bin"),))

    def test_g3_outside_home_home_and_secrets_never_read(self):
        (self.repo / "package.json").write_text("{}")
        (self.repo / "go.mod").write_text("")
        (self.repo / "Cargo.toml").write_text("")
        outside = _exe(self.base / "usr/bin/node").parent
        home_bin = _exe(self.home / "bin/go").parent
        secret = _exe(self.home / ".config/tools/bin/cargo").parent
        tc = self._detect(outside, home_bin, secret)
        self.assertEqual(tc, toolchain.Toolchain())  # and no unreadable bin is prepended to PATH
        self._assert_safe(tc)

    def test_an_executable_not_in_a_bin_dir_contributes_nothing(self):
        shims = _exe(self.home / ".rbenv/shims/ruby").parent
        (self.repo / "Gemfile").write_text("")
        self.assertEqual(self._detect(shims), toolchain.Toolchain())

    def test_g6_shims_and_local_bin_never_open_local(self):
        mise = _exe(self.home / ".local/bin/mise")
        shims = self.home / ".local/share/mise/shims"
        shims.mkdir(parents=True)
        (shims / "node").symlink_to(mise)
        _exe(self.home / ".local/bin/go")
        (self.repo / "package.json").write_text("{}")
        (self.repo / "go.mod").write_text("")
        for path_dirs in ((shims,), (self.home / ".local/bin",)):
            with self.subTest(path=path_dirs):
                tc = self._detect(*path_dirs)
                self.assertEqual(tc.read, (str(self.home / ".local/bin"),))
                self.assertEqual(tc.path, (str(self.home / ".local/bin"),))
                self._assert_safe(tc)

    def test_prefixes_under_local_share_or_state_from_path_are_dropped(self):
        uv = _exe(self.home / ".local/share/uv/python/cpython-3.12.4-linux-x86_64-gnu/bin/python3.12")
        (self.home / ".local/bin").mkdir(parents=True)
        (self.home / ".local/bin/python3").symlink_to(uv)
        fnm = _exe(self.home / ".local/state/fnm_multishells/1/bin/node")
        (self.repo / "pyproject.toml").write_text("")
        (self.repo / "package.json").write_text("{}")
        self.assertEqual(self._detect(self.home / ".local/bin", fnm.parent), toolchain.Toolchain())

    def test_symlinked_home_is_named_under_home(self):
        real = self.base / "realhome"
        _exe(real / ".local/node/bin/node")
        os.rmdir(self.home)
        self.home.symlink_to(real)
        (self.repo / "package.json").write_text("{}")
        tc = self._detect(self.home / ".local/node/bin")
        self.assertEqual(tc.read, (str(self.home / ".local/node"),))

    def test_nothing_signalled_gives_nothing(self):
        _exe(self.home / ".local/node/bin/node")
        self.assertEqual(self._detect(self.home / ".local/node/bin"), toolchain.Toolchain())


class SandboxUsesToolchainTest(unittest.TestCase):
    """G4 and the PATH of a call that runs commands."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(os.path.realpath(self.tmp.name))
        self.home = self.base / "home"
        self.repo = self.base / "repo"
        self.repo.mkdir(parents=True)
        self.ruby = self.home / ".rbenv/versions/3.3.1"
        (self.ruby / "bin").mkdir(parents=True)
        self.env = {"HOME": str(self.home), "PATH": "/usr/bin", "AGEHA_VENV": str(self.base / "venv")}

    def tearDown(self):
        self.tmp.cleanup()

    def _req(self, access="edit"):
        return runtimes.Request("hi", self.repo, self.base / "x.log", access=access)

    def _allow(self):
        with mock.patch.dict(os.environ, self.env, clear=True):
            return runtimes.sandbox_settings(self._req())["sandbox"]["filesystem"]["allowRead"]

    def test_g4_detected_dirs_join_and_nothing_detected_is_today(self):
        self.assertEqual(self._allow(), [str(self.repo), *runtimes.TOOLCHAIN_READ, str(self.base / "venv")])
        (self.repo / ".ruby-version").write_text("3.3.1")
        self.assertEqual(self._allow(),
                         [str(self.repo), *runtimes.TOOLCHAIN_READ, str(self.base / "venv"), str(self.ruby)])

    def test_path_gets_the_bins_first_for_edit_and_probe_only(self):
        (self.repo / ".ruby-version").write_text("3.3.1")
        for access, want in (("edit", f"{self.ruby / 'bin'}{os.pathsep}/usr/bin"),
                             ("probe", f"{self.ruby / 'bin'}{os.pathsep}/usr/bin"), ("read", "/usr/bin")):
            with self.subTest(access=access):
                self.assertEqual(runtimes.with_toolchain_path(dict(self.env), self._req(access))["PATH"], want)
        (self.repo / ".ruby-version").unlink()
        self.assertEqual(runtimes.with_toolchain_path(dict(self.env), self._req())["PATH"], "/usr/bin")


if __name__ == "__main__":
    unittest.main()
