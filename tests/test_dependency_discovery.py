"""Discovery reports local Cargo path dependencies as evidence, from tracked Git objects only."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pydantic import ValidationError

from phactory import setup
from phactory.dependencies import DeclaredDependency, declared_dependencies

ROOT = Path(__file__).resolve().parents[1]


def crate(name, body=""):
    return f'[package]\nname = "{name}"\nversion = "0.1.0"\nedition = "2021"\n\n{body}'


APP = crate("app", """[dependencies]
serde = "1"
core = { path = "../core" }
utils = { path = "../util-lib", package = "util" }
extra = { path = "../extra", optional = true }
plain = { path = "../plain/", optional = false, version = "0.1" }
remote = { git = "https://example.test/remote.git", path = "../remote" }
inherited = { workspace = true, path = "../core", package = "core" }
based = { base = "vendor", path = "../core", package = "core" }
wrong-name = { path = "../core" }
wrong-rename = { path = "../util-lib", package = "utils" }
missing = { path = "../missing", package = "core" }
escape = { path = "../../../core", package = "core" }
absolute = { path = "/tmp/core", package = "core" }
through-link = { path = "../link/../core", package = "core" }
through-missing = { path = "../ghost/../core", package = "core" }
through-file = { path = "../core/src/lib.rs/../../../core", package = "core" }
linked-dir = { path = "../linkdir", package = "core" }
link-manifest = { path = "../linked-manifest" }
bad-optional = { path = "../core", package = "core", optional = "yes" }
bad-path = { path = 5 }
bad-package = { path = "../core", package = 7 }
"" = { path = "../core", package = "core" }
self = { path = ".", package = "app" }

[dependencies.dotted]
path = "../dotted"

[features]
default = ["extra"]

[dev-dependencies]
dev-only = { path = "../dev-only" }

[build-dependencies]
build-only = { path = "../build-only" }

[target.'cfg(unix)'.dependencies]
unix-only = { path = "../unix-only" }
""")

ROOT_MANIFEST = crate("root", """[dependencies]
app = { path = "./crates/app/" }
roundabout = { path = "crates/app/../core", package = "core" }

[workspace]
members = ["crates/*"]
""")

EXPECTED = [
    {"consumer_manifest": "Cargo.toml", "provider_manifest": "crates/app/Cargo.toml", "dependency_key": "app",
     "optional": False},
    {"consumer_manifest": "Cargo.toml", "provider_manifest": "crates/core/Cargo.toml",
     "dependency_key": "roundabout", "optional": False},
    {"consumer_manifest": "crates/app/Cargo.toml", "provider_manifest": "crates/core/Cargo.toml",
     "dependency_key": "core", "optional": False},
    {"consumer_manifest": "crates/app/Cargo.toml", "provider_manifest": "crates/dotted/Cargo.toml",
     "dependency_key": "dotted", "optional": False},
    {"consumer_manifest": "crates/app/Cargo.toml", "provider_manifest": "crates/extra/Cargo.toml",
     "dependency_key": "extra", "optional": True},
    {"consumer_manifest": "crates/app/Cargo.toml", "provider_manifest": "crates/plain/Cargo.toml",
     "dependency_key": "plain", "optional": False},
    {"consumer_manifest": "crates/app/Cargo.toml", "provider_manifest": "crates/util-lib/Cargo.toml",
     "dependency_key": "utils", "optional": False},
]


class Repo(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name) / "repo"
        self.repo.mkdir()
        self.git("init", "-q")
        self.git("config", "user.name", "Alice Example")
        self.git("config", "user.email", "alice@example.test")

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.repo, check=True, text=True,
                              capture_output=True).stdout.strip()

    def write(self, rel, text):
        path = self.repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def commit(self, message="change"):
        self.git("add", "-A")
        self.git("commit", "-qm", message)

    def cli_discover(self):
        proc = subprocess.run([sys.executable, "-m", "phactory", "discover", "--repo", str(self.repo), "--json"],
                              env={**os.environ, "PYTHONPATH": str(ROOT)}, capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def build_workspace(self):
        self.write("Cargo.toml", ROOT_MANIFEST)
        self.write("crates/app/Cargo.toml", APP)
        self.write("crates/app/src/lib.rs", "")
        for name, directory in [("core", "core"), ("util", "util-lib"), ("extra", "extra"), ("plain", "plain"),
                                ("dotted", "dotted"), ("remote", "remote"),
                                ("dev-only", "dev-only"), ("build-only", "build-only"),
                                ("unix-only", "unix-only")]:
            self.write(f"crates/{directory}/Cargo.toml", crate(name))
        self.write("crates/core/src/lib.rs", "")
        self.write("vendor/core/Cargo.toml", crate("based"))
        # Tracked symlinks: `link/..` lexically collapses to crates/ but really is vendor/; `linkdir` is a
        # real crate directory reached through a link; and a symlink standing in for a manifest.
        os.symlink("../vendor/core", self.repo / "crates/link")
        os.symlink("core", self.repo / "crates/linkdir")
        self.write("elsewhere/Cargo.toml", crate("link-manifest"))
        (self.repo / "crates/linked-manifest").mkdir()
        os.symlink("../../elsewhere/Cargo.toml", self.repo / "crates/linked-manifest/Cargo.toml")
        self.commit("workspace")


class DependencyDiscovery(Repo):
    def test_cli_reports_exactly_the_declared_local_edges(self):
        self.build_workspace()
        result = self.cli_discover()
        self.assertEqual(result["dependencies"], EXPECTED)
        self.assertEqual(list(result)[-1], "dependencies")
        # Evidence only: the proposal is the same as without the edges, and no rule or surface refers to them.
        self.assertFalse(any("crates/core/Cargo.toml" in json.dumps(r) for r in result["policy"]["rules"]))
        self.assertEqual(result["reads"]["working_tree"], "not read")

    def test_controls_and_working_tree_drift_are_not_reported(self):
        self.build_workspace()
        before = setup.discover(self.repo)
        # Working tree and index drift: a new path dependency, a new crate and a rewritten provider name.
        self.write("crates/app/Cargo.toml", APP.replace("[dependencies]\n", '[dependencies]\nnew = { path = "../new" }\n'))
        self.write("crates/new/Cargo.toml", crate("new"))
        self.write("crates/core/Cargo.toml", crate("renamed"))
        self.git("add", "crates/new/Cargo.toml")
        after = setup.discover(self.repo)
        self.assertEqual(after, before)
        keys = {(d["consumer_manifest"], d["dependency_key"]) for d in after["dependencies"]}
        for control in ["serde", "remote", "inherited", "based", "wrong-name", "wrong-rename", "missing", "escape",
                        "absolute", "through-link", "through-missing", "through-file", "linked-dir",
                        "link-manifest", "bad-optional", "bad-path", "bad-package", "", "self", "dev-only",
                        "build-only", "unix-only", "new"]:
            self.assertNotIn(("crates/app/Cargo.toml", control), keys, control)

    def test_unparseable_or_virtual_manifests_contribute_nothing(self):
        self.write("crates/core/Cargo.toml", crate("core"))
        self.write("crates/dup/Cargo.toml",
                   crate("dup", '[dependencies]\ncore = { path = "../core" }\ncore = { path = "../core" }\n'))
        self.write("crates/twice/Cargo.toml", crate("twice", '[dependencies.core]\npath = "../core"\n\n'
                                                             '[dependencies.core]\noptional = true\n'))
        self.write("Cargo.toml", '[workspace]\nmembers = ["crates/*"]\n\n[dependencies]\ncore = { path = "crates/core" }\n')
        self.write("crates/user/Cargo.toml", crate("user", '[dependencies]\nbroken = { path = "../broken" }\n'))
        self.write("crates/broken/Cargo.toml", '[package]\nname = "broken"\nname = "again"\n')
        self.commit()
        result = setup.discover(self.repo)
        self.assertNotIn("dependencies", result)
        parsed = {e["source"]: e["detail"] for e in result["evidence"] if e["kind"] == "manifest"}
        self.assertIn("could not be parsed", parsed["crates/dup/Cargo.toml"])
        self.assertIn("could not be parsed", parsed["crates/twice/Cargo.toml"])

    def test_unborn_repository_reads_the_index(self):
        self.write("a/Cargo.toml", crate("a", '[dependencies]\nb = { path = "../b", optional = true }\n'))
        self.write("b/Cargo.toml", crate("b"))
        self.git("add", "-A")
        self.write("a/Cargo.toml", crate("a"))  # unstaged edit is not read
        result = setup.discover(self.repo)
        self.assertTrue(result["basis"].startswith("index"))
        self.assertEqual(result["dependencies"], [{"consumer_manifest": "a/Cargo.toml",
                                                   "provider_manifest": "b/Cargo.toml",
                                                   "dependency_key": "b", "optional": True}])

    def test_each_manifest_blob_is_read_once(self):
        self.build_workspace()
        reads = []
        real = setup.git

        def counting(root, *args):
            if args[:2] == ("cat-file", "blob"):
                reads.append(args[2])
            return real(root, *args)

        with mock.patch.object(setup, "git", counting):
            result = setup.discover(self.repo)
        self.assertEqual(result["dependencies"], EXPECTED)
        self.assertEqual(len(reads), len(set(reads)), "a blob was read more than once")

    def test_repository_without_cargo_edges_keeps_the_previous_shape(self):
        self.write("pyproject.toml", '[project]\nname = "solo"\n')
        self.write("lib/core.py", "pass\n")
        self.write("solo/Cargo.toml", crate("solo", '[dependencies]\nserde = "1"\n'))
        self.commit()
        result = self.cli_discover()
        self.assertEqual(list(result), ["repository", "basis", "policy", "policy_valid", "policy_error",
                                        "activation_blockers", "evidence", "questions", "conflicts", "unknowns",
                                        "inferred_policy", "reads"])


class Contract(unittest.TestCase):
    def test_record_is_strict(self):
        good = {"consumer_manifest": "a/Cargo.toml", "provider_manifest": "Cargo.toml", "dependency_key": "root",
                "optional": False}
        self.assertEqual(DeclaredDependency.model_validate(good).model_dump(), good)
        for change in [{"optional": "false"}, {"optional": 0}, {"dependency_key": ""}, {"dependency_key": "two\nlines"},
                       {"provider_manifest": "a/../Cargo.toml"}, {"provider_manifest": "b/cargo.toml"},
                       {"provider_manifest": "/b/Cargo.toml"}, {"provider_manifest": "a/Cargo.toml"},
                       {"consumer_manifest": "a//Cargo.toml"}, {"extra": "field"}]:
            with self.subTest(change=change), self.assertRaises(ValidationError):
                DeclaredDependency.model_validate({**good, **change})
        with self.assertRaises(ValidationError):
            DeclaredDependency.model_validate({k: v for k, v in good.items() if k != "optional"})

    def test_function_only_follows_tracked_directories(self):
        entries = {"a/Cargo.toml": ("100644", "0" * 40), "b/Cargo.toml": ("100644", "1" * 40),
                   "s": ("120000", "2" * 40), "m": ("160000", "3" * 40)}
        manifests = {"a/Cargo.toml": {"package": {"name": "a"},
                                      "dependencies": {"b": {"path": "../b"}, "x": {"path": "../s/../b", "package": "b"},
                                                       "y": {"path": "../m/../b", "package": "b"}}},
                     "b/Cargo.toml": {"package": {"name": "b"}}}
        self.assertEqual([d.dependency_key for d in declared_dependencies(manifests, entries)], ["b"])


if __name__ == "__main__":
    unittest.main()
