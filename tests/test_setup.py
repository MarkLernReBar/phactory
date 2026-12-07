import fcntl
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from phactory import setup
from phactory.core import Policy, decide, load_policy
from phactory.repository import make_change

ROOT = Path(__file__).resolve().parents[1]
LIBRARY = load_policy((ROOT / "examples/library/policy.json").read_bytes())

WORKFLOW = """name: CI
on:
  pull_request:
    paths:
      - 'web/**'
      - 'api/**'
  push:
    branches: [main]
jobs:
  unit:
    name: Unit tests
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - name: Test
        run: |
          pip install -e .
          pytest -q
  lint:
    runs-on: ubuntu-latest
    steps:
      - run: ruff check .
"""

RELEASE = """name: Release
on:
  push:
    tags: ['v*']
jobs:
  publish:
    runs-on: ubuntu-latest
    steps:
      - run: python -m build
"""

# Shaped like pypa/packaging .github/workflows/test.yml at b34d12ac: matrix jobs whose names are expressions, a
# concrete job, and an `All pass` aggregator with no test command of its own.
MATRIX_WORKFLOW = """name: Test
on:
  pull_request:
  push:
    branches:
      - main
jobs:
  test:
    name: ${{ matrix.os }} / ${{ matrix.python_version }}
    runs-on: ${{ matrix.os }}-latest
    strategy:
      fail-fast: false
      matrix:
        os: [Ubuntu, Windows]
        python_version: ["3.11", "3.12"]
    steps:
      - uses: actions/checkout@v4
      - name: Run nox
        run: pipx run nox -s tests
  musl:
    name: Alpine / musl
    runs-on: ubuntu-latest
    steps:
      - name: Run tests
        run: uv run --python python3 python -m pytest
  downstream:
    name: Downstream ${{ matrix.project }}
    runs-on: ubuntu-latest
    strategy:
      matrix:
        project: [build, pip]
    steps:
      - name: Run nox
        run: pipx run nox -s "downstream(project='$MATRIX_PROJECT')"
  pass:
    name: All pass
    if: always()

    needs:
      - test
      - musl

    runs-on: ubuntu-slim

    steps:
      - name: Decide whether the needed jobs succeeded or failed
        uses: re-actors/alls-green@05ac9388f0aebcb5727afa17fcccfecd6f8ec5fe  # v1.2.2
        with:
          jobs: ${{ toJSON(needs) }}
"""

# A matrix job with a literal name, an aggregator that fails open, and an ordinary dependent build job.
GATED_WORKFLOW = """name: Gated
on: [pull_request]
jobs:
  unit:
    name: Unit
    runs-on: ubuntu-latest
    strategy:
      matrix:
        python: ["3.11", "3.12"]
    steps:
      - run: pytest -q
  smoke:
    runs-on: ubuntu-latest
    steps:
      - run: pytest tests/smoke
  gate:
    name: Gate
    needs: [unit, smoke]
    runs-on: ubuntu-latest
    steps:
      - run: test "${{ needs.unit.result }}" = success
  build:
    name: Build sdist and wheel
    needs: smoke
    runs-on: ubuntu-latest
    steps:
      - run: uv build
"""


class Scratch(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.outside = Path(tmp.name) / "outside"
        self.outside.mkdir()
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
        return self.git("rev-parse", "HEAD")

    def snapshot(self):
        """Every file under the checkout including Git metadata, by content."""
        return {p.relative_to(self.repo).as_posix(): p.read_bytes() for p in sorted(self.repo.rglob("*"))
                if p.is_file() and not p.is_symlink()}

    def actions(self, result):
        return {f["path"]: f["action"] for f in result["files"]}


class Discovery(Scratch):
    def build_monorepo(self):
        self.write(
            ".github/CODEOWNERS",
            "# owners\n"
            "*            @alice\n"
            "/web/        @bob\n"
            "/api/        @org/backend\n"
            "/shared/     @carol @dave\n"
            "/web/        @erin\n"
            "/docs/[a-z]* @frank\n"
            "*.md         @gina\n",
        )
        self.write("web/app.ts", "export {}\n")
        self.write("web/README.md", "web\n")
        self.write("web/app.test.ts", "test\n")
        self.write("api/server.py", "pass\n")
        self.write("api/tests/test_server.py", "def test(): pass\n")
        self.write("shared/util.py", "pass\n")
        self.write("README.md", "repo\n")
        self.write("pyproject.toml", '[project]\nname = "mono"\nrequires-python = ">=3.11"\n')
        self.write("packages/sdk/package.json", json.dumps({"name": "@mono/sdk", "scripts": {"test": "vitest"}}))
        self.write("packages/sdk/index.js", "module.exports = {}\n")
        self.write(".github/workflows/ci.yml", WORKFLOW)
        self.write(".github/workflows/release.yml", RELEASE)
        self.commit("initial")
        os.symlink("/etc/hosts", self.repo / "hosts-link")
        self.commit("tracked symlink")
        self.write("untracked.py", "secret = 1\n")

    def test_proposal_cites_tracked_evidence_and_writes_nothing(self):
        self.build_monorepo()
        before = self.snapshot()
        result = setup.discover(self.repo)
        self.assertEqual(self.snapshot(), before, "discovery must not write")
        self.assertEqual(result["reads"]["writes"], "none")
        self.assertTrue(result["basis"].startswith("HEAD "))
        policy = Policy.model_validate(result["policy"])
        self.assertTrue(result["policy_valid"])
        surfaces = {s.id: s for s in policy.surfaces}

        # A single individual CODEOWNERS owner becomes the owner, with its line as the source.
        web = next(s for s in policy.surfaces if s.paths == ["web/**"])
        self.assertEqual(web.owner, "erin")  # later duplicate line wins, as on GitHub
        self.assertIn(".github/CODEOWNERS:6", web.source)
        self.assertEqual(surfaces["default"].owner, "alice")
        self.assertEqual(surfaces["default"].paths, ["**"])

        # Teams and co-owners are never resolved silently.
        api = next(s for s in policy.surfaces if s.paths == ["api/**"])
        shared = next(s for s in policy.surfaces if s.paths == ["shared/**"])
        self.assertEqual(api.owner, setup.UNASSIGNED)
        self.assertEqual(shared.owner, setup.UNASSIGNED)
        owner_questions = [q for q in result["questions"] if q["topic"] == "owner"]
        self.assertTrue(any("@org/backend" in q["question"] for q in owner_questions))
        self.assertTrue(any("@carol @dave" in q["question"] for q in owner_questions))
        self.assertIn(f"surface {api.id!r} has no accountable owner", result["activation_blockers"])

        # A package no CODEOWNERS line covers is proposed, unowned, with its manifest as the source.
        # Here `*` covers everything, so no separate package surface appears.
        self.assertFalse(any(s.paths == ["packages/sdk/**"] for s in policy.surfaces))
        self.assertTrue(any(e["source"] == "packages/sdk/package.json" and "@mono/sdk" in e["detail"]
                            for e in result["evidence"]))

        # Conflicts: duplicate pattern, and order semantics that differ from Phactory's specificity.
        conflicts = " ".join(c["detail"] for c in result["conflicts"])
        self.assertIn("GitHub applies the later line", conflicts)
        self.assertIn("web/README.md", conflicts)  # `*.md` is last on GitHub; `/web/` is more specific here
        unknowns = " ".join(u["detail"] for u in result["unknowns"])
        self.assertIn("'/docs/[a-z]*'", unknowns)

        # The only rule is sourced from CI that already runs on pull requests; it names its check binding.
        self.assertEqual([r.id for r in policy.rules], ["ci-ci-unit"])
        rule = policy.rules[0]
        self.assertEqual((rule.kind, rule.stage, rule.paths), ("check", "merge", ["web/**", "api/**"]))
        self.assertIn(".github/workflows/ci.yml:18", rule.source)
        self.assertEqual(sorted(rule.surfaces), sorted({web.id, api.id}))
        binding = next(q["proposed"] for q in result["questions"] if q["subject"] == "rule:ci-ci-unit")
        self.assertEqual(binding["github_binding"]["check_name"], "Unit tests")
        self.assertFalse(any(r.kind == "review" for r in policy.rules), "no review rule without a decision")
        self.assertTrue(all(r.source for r in policy.rules))

        # Delivery is a question, never an invented rule; the release workflow is cited.
        destination = [q for q in result["questions"] if q["topic"] == "destination"]
        self.assertTrue(destination and "release.yml" in destination[0]["question"])

        # Untracked files and tracked symbolic links are not read.
        everything = json.dumps(result)
        self.assertNotIn("untracked.py", everything)
        self.assertTrue(any("hosts-link" in e["detail"] and "not read" in e["detail"] for e in result["evidence"]))

        # Factory bookkeeping has its own owner, so policy-only changes do not pull in product owners.
        self.assertEqual(surfaces["phactory"].paths, setup._FACTORY_PATHS)

    def test_repository_without_ownership_evidence_asks_instead_of_guessing(self):
        self.write("lib/core.py", "pass\n")
        self.write("pyproject.toml", '[project]\nname = "solo-lib"\n')
        self.commit("initial")
        result = setup.discover(self.repo)
        policy = Policy.model_validate(result["policy"])
        solo = next(s for s in policy.surfaces if s.id == "solo-lib")
        self.assertEqual((solo.owner, solo.paths), (setup.UNASSIGNED, ["**"]))
        self.assertIn("pyproject.toml", solo.source)
        self.assertEqual(policy.rules, [])
        self.assertTrue(any("Alice Example" in e["detail"] for e in result["evidence"] if e["kind"] == "history"))
        self.assertTrue(any(u["detail"] == "No CODEOWNERS file is tracked." for u in result["unknowns"]))

    def test_unborn_repository_reads_the_index(self):
        self.write("CODEOWNERS", "/src/ @alice\n")
        self.write("src/a.py", "pass\n")
        self.git("add", "-A")
        result = setup.discover(self.repo)
        self.assertTrue(result["basis"].startswith("index"))
        self.assertEqual(result["policy"]["surfaces"][0]["owner"], "alice")

    def test_existing_approved_policy_is_kept_as_the_proposal(self):
        self.write(".phactory/policy.json", json.dumps(LIBRARY.model_dump(mode="json")))
        self.write("src/record.py", "pass\n")
        self.write("CODEOWNERS", "/src/ @alice\n")
        self.commit("approved")
        result = setup.discover(self.repo)
        self.assertEqual(load_policy(json.dumps(result["policy"])), LIBRARY)
        self.assertIsNotNone(result["inferred_policy"])
        self.assertTrue(any(q["subject"] == "policy" for q in result["questions"]))


    def test_check_names_are_the_names_github_reports(self):
        """Regression (pypa/packaging trial): matrix templates were proposed as literal check names."""
        self.write("pyproject.toml", '[project]\nname = "packaging"\n')
        self.write("src/packaging/requirements.py", "pass\n")
        self.write(".github/workflows/test.yml", MATRIX_WORKFLOW)
        self.write(".github/workflows/gated.yml", GATED_WORKFLOW)
        self.commit("initial")
        result = setup.discover(self.repo)
        policy = Policy.model_validate(result["policy"])
        rules = {r.id: r for r in policy.rules}
        bindings = {q["subject"]: q["proposed"] for q in result["questions"] if q["proposed"]}
        questions = {q["subject"]: q["question"] for q in result["questions"]}

        # No proposed rule or binding carries an unresolved expression or a matrix job's bare name.
        self.assertFalse([r.id for r in policy.rules if "${{" in r.title + r.question])
        names = [b["github_binding"]["check_name"] for b in bindings.values() if "github_binding" in b]
        self.assertFalse([n for n in names if "${{" in n])
        self.assertEqual(sorted(rules), ["ci-gated-smoke", "ci-test-musl", "ci-test-pass"])

        # The aggregator is a concrete check, sourced to the job and the step that reads `needs`.
        aggregate = rules["ci-test-pass"]
        self.assertEqual((aggregate.title, aggregate.kind, aggregate.stage, aggregate.paths),
                         ("CI: Test / All pass", "check", "merge", ["**"]))
        self.assertIn(".github/workflows/test.yml:35-49", aggregate.source)
        self.assertIn("aggregates test, musl", aggregate.source)
        self.assertEqual(bindings["rule:ci-test-pass"]["github_binding"]["check_name"], "All pass")
        self.assertIn("`All pass` also aggregates it", questions["rule:ci-test-musl"])

        # Matrix jobs are flagged as needing resolved names, with the aggregate named when one covers them.
        test = bindings["check:.github/workflows/test.yml:test"]["unresolved_check"]
        self.assertEqual((test["check_name"], test["requires"], test["aggregated_by"]),
                         ("${{ matrix.os }} / ${{ matrix.python_version }}", "resolved check names", ["All pass"]))
        downstream = bindings["check:.github/workflows/test.yml:downstream"]["unresolved_check"]
        self.assertEqual(downstream["aggregated_by"], [])
        self.assertIn("one rule per resolved check name", questions["check:.github/workflows/test.yml:downstream"])
        unit = questions["check:.github/workflows/gated.yml:unit"]
        self.assertIn("GitHub appends the matrix values to `Unit`", unit)

        # An aggregator that does not run after a failure is only a reviewable candidate.
        gate = bindings["check:.github/workflows/gated.yml:gate"]
        self.assertNotIn("ci-gated-gate", rules)
        self.assertEqual(gate["rule"]["id"], "ci-gated-gate")
        self.assertIn("does not run with `if: always()`", questions["check:.github/workflows/gated.yml:gate"])
        # A job that merely depends on a test job is not an aggregate.
        self.assertFalse(any("gated.yml:build" in s for s in questions))


class Installation(Scratch):
    def setUp(self):
        super().setUp()
        self.write("src/record.py", "version = 1\n")
        self.write("README.md", "library\n")
        self.base = self.commit("initial")

    def test_preview_is_read_only_and_names_services_and_paths(self):
        before = self.snapshot()
        preview = setup.configure(self.repo, LIBRARY)
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(preview["applied"])
        actions = self.actions(preview)
        self.assertEqual(actions[".phactory/policy.json"], "create")
        self.assertEqual(actions[setup.WORKFLOW_PATH], "create")
        self.assertEqual(actions[setup.MANIFEST_PATH], "create")
        for module in setup.RUNTIME_MODULES:
            self.assertEqual(actions[f"{setup.RUNTIME_DIR}/{module}"], "create")
        for skill in ("phactory-coordinator", "phactory-format", "phactory-docs"):
            self.assertEqual(actions[f".bb/skills/{skill}/SKILL.md"], "create")
        services = " ".join(s["service"] for s in preview["services"])
        self.assertIn("GitHub Actions", services)
        self.assertIn("PyPI", services)
        self.assertIn("BB agent threads", services)
        self.assertTrue(any("pydantic==" in s["receives"] for s in preview["services"]))
        self.assertTrue(any("pull request" in a for a in preview["authority"]))
        self.assertEqual(preview["conflicts"], [])

    def test_apply_installs_a_working_factory_and_rerun_is_idempotent(self):
        result = setup.configure(self.repo, LIBRARY, apply=True)
        self.assertTrue(result["applied"])
        self.assertEqual(load_policy((self.repo / ".phactory/policy.json").read_bytes()), LIBRARY)
        self.assertEqual((self.repo / setup.WORKFLOW_PATH).read_bytes(), setup.GATE_ASSET.read_bytes())
        self.assertEqual((self.repo / setup.REVIEW_NOTICE_PATH).read_text(), setup.REVIEW_NOTICE_WORKFLOW)
        for module in setup.RUNTIME_MODULES:
            self.assertEqual((self.repo / setup.RUNTIME_DIR / module).read_bytes(),
                             (ROOT / "phactory" / module).read_bytes())
        manifest = json.loads((self.repo / setup.MANIFEST_PATH).read_text())
        self.assertEqual({f["path"] for f in manifest["files"]},
                         {setup.WORKFLOW_PATH, setup.REVIEW_NOTICE_PATH, *[f"{setup.RUNTIME_DIR}/{m}" for m in setup.RUNTIME_MODULES],
                          *[f".bb/skills/{n}/SKILL.md" for n in ("phactory-coordinator", "phactory-format",
                                                                 "phactory-docs")]})

        coordinator = (self.repo / ".bb/skills/phactory-coordinator/SKILL.md").read_text()
        self.assertTrue(coordinator.startswith("---\nname: phactory-coordinator\ndescription: "))
        for command in ("phactory work start", "--base", "--head", "--path", "phactory work status",
                        "phactory work next", "phactory explain", "phactory brief --surface", "phactory brief <rule>",
                        "phactory record <rule> --actor", "--reviewed-head", "--fingerprint", "phactory work close",
                        "phactory work scope --path", "outside_plan", "bb thread spawn", "--parent-self",
                        "Never merge"):
            self.assertIn(command, coordinator)
        self.assertIn("`/phactory-format`", coordinator)
        self.assertNotIn("file://", coordinator, "no machine-local path in a tracked file")
        self.assertIn("Phactory coordinator - repo", coordinator)
        self.assertIn("compatibility", coordinator)
        specialist = (self.repo / ".bb/skills/phactory-format/SKILL.md").read_text()
        self.assertIn("format-maintainer", specialist)
        self.assertIn("Existing records may omit optional fields", specialist)
        self.assertIn("`install`", specialist)
        self.assertNotIn("`compatibility`", (self.repo / ".bb/skills/phactory-docs/SKILL.md").read_text())

        installed = self.snapshot()
        again = setup.configure(self.repo, LIBRARY, apply=True)
        self.assertEqual(set(self.actions(again).values()), {"unchanged"})
        self.assertEqual(self.snapshot(), installed)

        # The vendored runtime imports with only Pydantic, as the workflow runs it.
        probe = subprocess.run([sys.executable, "-P", "-s", "-c",
                                "import phactory.github, phactory.core; print(phactory.github.__file__)"],
                               cwd=self.repo, env={**os.environ, "PYTHONPATH": ".phactory/runtime"},
                               capture_output=True, text=True, check=False)
        self.assertEqual(probe.returncode, 0, probe.stderr)
        self.assertIn(".phactory/runtime/phactory/github.py", probe.stdout)

        # The committed installation is a bookkeeping-only change: no product owner is pulled in.
        head = self.commit("activate")
        decision = decide(LIBRARY, make_change(self.repo, self.base, head, "example/library"), [])
        self.assertEqual(decision.obligations, [])

    def test_unassigned_owner_blocks_activation(self):
        draft = LIBRARY.model_copy(update={"surfaces": [LIBRARY.surfaces[0].model_copy(
            update={"owner": setup.UNASSIGNED}), LIBRARY.surfaces[1]]})
        preview = setup.configure(self.repo, draft)
        self.assertEqual(preview["blockers"], ["surface 'format' has no accountable owner"])
        before = self.snapshot()
        with self.assertRaisesRegex(ValueError, "no accountable owner"):
            setup.configure(self.repo, draft, apply=True)
        self.assertEqual(self.snapshot(), before)

    def test_maintainer_text_survives_updates_and_disable(self):
        setup.configure(self.repo, LIBRARY, apply=True)
        skill = self.repo / ".bb/skills/phactory-format/SKILL.md"
        skill.write_text(skill.read_text() + "\n## Team notes\nAlways run the 2019 fixture.\n")
        revised = LIBRARY.model_copy(update={"surfaces": [LIBRARY.surfaces[0].model_copy(
            update={"expertise": "Owns the record format; v1 readers must keep working."}), LIBRARY.surfaces[1]]})
        preview = setup.configure(self.repo, revised)
        self.assertEqual(preview["policy_changes"], ["surface format changes expertise"])
        self.assertEqual(self.actions(preview)[".phactory/policy.json"], "update")
        setup.configure(self.repo, revised, apply=True)
        text = skill.read_text()
        self.assertIn("v1 readers must keep working", text)
        self.assertIn("Always run the 2019 fixture.", text)
        self.assertEqual(text.count(setup.BEGIN_MARKER), 1)

        result = setup.configure(self.repo, None, apply=True, disable=True)
        actions = self.actions(result)
        self.assertEqual(actions[".bb/skills/phactory-format/SKILL.md"], "strip")
        self.assertEqual(actions[setup.WORKFLOW_PATH], "remove")
        self.assertNotIn(setup.BEGIN_MARKER, skill.read_text())
        self.assertIn("Always run the 2019 fixture.", skill.read_text())
        self.assertFalse((self.repo / ".bb/skills/phactory-coordinator").exists())
        self.assertFalse((self.repo / ".phactory/runtime").exists())
        self.assertFalse((self.repo / ".github").exists())
        self.assertFalse((self.repo / setup.MANIFEST_PATH).exists())
        self.assertTrue((self.repo / ".phactory/policy.json").exists(), "authored policy is kept")

    def test_preexisting_skill_instructions_are_preserved(self):
        self.write(".bb/skills/phactory-coordinator/SKILL.md",
                   "---\nname: phactory-coordinator\ndescription: ours\n---\n\nPing #eng-release before merging.\n")
        preview = setup.configure(self.repo, LIBRARY)
        self.assertEqual(self.actions(preview)[".bb/skills/phactory-coordinator/SKILL.md"], "update")
        setup.configure(self.repo, LIBRARY, apply=True)
        text = (self.repo / ".bb/skills/phactory-coordinator/SKILL.md").read_text()
        self.assertTrue(text.startswith("---\nname: phactory-coordinator\ndescription: ours\n---\n"))
        self.assertIn("Ping #eng-release before merging.", text)
        self.assertIn("phactory work start", text)
        setup.configure(self.repo, None, apply=True, disable=True)
        text = (self.repo / ".bb/skills/phactory-coordinator/SKILL.md").read_text()
        self.assertIn("Ping #eng-release before merging.", text)
        self.assertNotIn("phactory work start", text)

    def test_collision_blocks_the_whole_install(self):
        self.write(setup.WORKFLOW_PATH, "name: someone else's workflow\n")
        before = self.snapshot()
        preview = setup.configure(self.repo, LIBRARY)
        self.assertEqual(self.actions(preview)[setup.WORKFLOW_PATH], "conflict")
        self.assertIn("did not generate", preview["conflicts"][0])
        with self.assertRaisesRegex(ValueError, "Nothing was written"):
            setup.configure(self.repo, LIBRARY, apply=True)
        self.assertEqual(self.snapshot(), before)

    def test_drift_is_detected_and_disable_keeps_edited_files(self):
        setup.configure(self.repo, LIBRARY, apply=True)
        workflow = self.repo / setup.WORKFLOW_PATH
        workflow.write_text(workflow.read_text() + "# local tweak\n")
        preview = setup.configure(self.repo, LIBRARY)
        self.assertEqual(self.actions(preview)[setup.WORKFLOW_PATH], "conflict")
        self.assertIn("edited after installation", preview["conflicts"][0])
        with self.assertRaises(ValueError):
            setup.configure(self.repo, LIBRARY, apply=True)

        result = setup.configure(self.repo, None, apply=True, disable=True)
        actions = self.actions(result)
        self.assertEqual(actions[setup.WORKFLOW_PATH], "keep")
        self.assertEqual(actions[f"{setup.RUNTIME_DIR}/github.py"], "keep")  # the kept workflow still runs it
        self.assertEqual(actions[".bb/skills/phactory-coordinator/SKILL.md"], "remove")
        self.assertIn("# local tweak", workflow.read_text())
        manifest = json.loads((self.repo / setup.MANIFEST_PATH).read_text())
        self.assertIn(setup.WORKFLOW_PATH, {f["path"] for f in manifest["files"]})

    def test_removed_surface_retires_its_skill(self):
        setup.configure(self.repo, LIBRARY, apply=True)
        smaller = LIBRARY.model_copy(update={"surfaces": [LIBRARY.surfaces[0]]})
        preview = setup.configure(self.repo, smaller)
        self.assertEqual(self.actions(preview)[".bb/skills/phactory-docs/SKILL.md"], "remove")
        setup.configure(self.repo, smaller, apply=True)
        self.assertFalse((self.repo / ".bb/skills/phactory-docs").exists())

    def test_symlinked_destination_is_refused(self):
        os.symlink(self.outside, self.repo / ".bb")
        with self.assertRaisesRegex(ValueError, "symbolic link .bb"):
            setup.configure(self.repo, LIBRARY)
        self.assertEqual(list(self.outside.iterdir()), [])

    def test_concurrent_run_is_refused(self):
        lock_dir = self.repo / ".git/phactory"
        lock_dir.mkdir(parents=True, exist_ok=True)
        with open(lock_dir / "install.lock", "a+") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            with self.assertRaisesRegex(ValueError, "Another `phactory activate`"):
                setup.configure(self.repo, LIBRARY, apply=True)
        self.assertFalse((self.repo / setup.WORKFLOW_PATH).exists())

    def test_failure_mid_install_rolls_back_every_file(self):
        setup.configure(self.repo, LIBRARY, apply=True)
        installed = self.snapshot()
        revised = LIBRARY.model_copy(update={"rules": LIBRARY.rules[:1]})
        real_replace, calls = os.replace, []

        def flaky(src, dst):
            calls.append(dst)
            if len(calls) == 3:
                raise OSError("disk full")
            return real_replace(src, dst)

        with mock.patch.object(setup.os, "replace", flaky), self.assertRaisesRegex(OSError, "disk full"):
            setup.configure(self.repo, revised, apply=True)
        after = {k: v for k, v in self.snapshot().items() if not k.startswith(".git/")}
        self.assertEqual(after, {k: v for k, v in installed.items() if not k.startswith(".git/")})

    def test_manifest_only_accepts_known_generated_paths(self):
        setup.configure(self.repo, LIBRARY, apply=True)
        path = self.repo / setup.MANIFEST_PATH
        manifest = json.loads(path.read_text())
        manifest["files"][0]["path"] = "docs/team-handbook.md"
        path.write_text(json.dumps(manifest))
        with self.assertRaisesRegex(ValueError, "unexpected or duplicate managed path"):
            setup.configure(self.repo, None, apply=True, disable=True)
        self.assertTrue((self.repo / setup.WORKFLOW_PATH).is_file())

    def test_lost_manifest_recovers_without_conflicts(self):
        setup.configure(self.repo, LIBRARY, apply=True)
        (self.repo / setup.MANIFEST_PATH).unlink()
        preview = setup.configure(self.repo, LIBRARY)
        self.assertEqual(preview["conflicts"], [])
        self.assertEqual(self.actions(preview)[setup.MANIFEST_PATH], "create")
        setup.configure(self.repo, LIBRARY, apply=True)
        self.assertTrue((self.repo / setup.MANIFEST_PATH).exists())

    def test_subdirectory_is_not_a_valid_root(self):
        with self.assertRaisesRegex(ValueError, "not the top level"):
            setup.configure(self.repo / "src", LIBRARY)


class RefreshWorkflows(Scratch):
    """`.phactory/github.json` "refresh_workflows" renders the gate's workflow_run list."""

    # sha256 of phactory 0.2.0's packaged gate, as recorded in that release's install manifest.
    GATE_0_2_0_SHA256 = "1c410fc739264d5b738a505692396260e1bbad3bfa4428a3aed06bb37d2d6749"
    GATE_0_2_0_COMMENT = ("  # Review notice from the companion workflow. To recalculate when a declared\n"
                          "  # GitHub Actions check finishes, add that workflow's name to this list.\n")

    def setUp(self):
        super().setUp()
        self.write("src/record.py", "version = 1\n")
        self.base = self.commit("initial")

    def config(self, **extra):
        self.write(".phactory/github.json", json.dumps({"version": 1, **extra}, indent=2) + "\n")

    def gate(self):
        return (self.repo / setup.WORKFLOW_PATH).read_text()

    def listed(self):
        [line] = [row for row in self.gate().splitlines() if row.startswith("    workflows: ")]
        return json.loads(line.removeprefix("    workflows: "))

    def changed(self, result):
        return {path for path, action in self.actions(result).items() if action != "unchanged"}

    def test_github_bindings_must_match_the_proposed_policy_before_activation(self):
        check = LIBRARY.rules[0].model_copy(update={"id": "format-tests", "kind": "check"})
        policy = LIBRARY.model_copy(update={"rules": [*LIBRARY.rules, check]})
        binding = {"rule_id": "format-tests", "app_id": setup.ACTIONS_APP_ID, "check_name": "Unit tests"}

        for config, diagnostic in [
            ({"checks": [dict(binding, rule_id="missing")]}, "binds unknown rule 'missing'"),
            ({"checks": [dict(binding, rule_id="compatibility")]}, "only check rules take check runs"),
            ({"reviewers": {"old-owner": "octocat"}}, "maps reviewer role 'old-owner'"),
        ]:
            with self.subTest(config=config):
                self.config(**config)
                before = self.snapshot()
                for apply in (False, True):
                    with self.assertRaisesRegex(ValueError, diagnostic):
                        setup.configure(self.repo, policy, apply=apply)
                    self.assertEqual(self.snapshot(), before)

        self.config(checks=[binding], reviewers={"format-maintainer": "octocat"})
        setup.configure(self.repo, policy, apply=True)
        self.assertFalse(self.changed(setup.configure(self.repo, policy, apply=True)))

        # Removing the bound rule from the policy must preserve the previous installation.
        before = self.snapshot()
        for apply in (False, True):
            with self.assertRaisesRegex(ValueError, "binds unknown rule 'format-tests'"):
                setup.configure(self.repo, LIBRARY, apply=apply)
            self.assertEqual(self.snapshot(), before)
        setup.configure(self.repo, None, apply=True, disable=True)
        self.assertFalse((self.repo / setup.WORKFLOW_PATH).exists())

    def test_absent_or_empty_list_keeps_the_packaged_gate(self):
        setup.configure(self.repo, LIBRARY, apply=True)
        self.assertEqual((self.repo / setup.WORKFLOW_PATH).read_bytes(), setup.GATE_ASSET.read_bytes())
        self.config(mode="advisory", refresh_workflows=[])
        self.assertEqual(set(self.actions(setup.configure(self.repo, LIBRARY)).values()), {"unchanged"})

    def test_names_render_in_preview_and_apply_and_revisions_regenerate_only_the_gate(self):
        names = ["CI", "Lint & type-check", 'Nightly "full" run: #1', "Prüfung"]
        self.config(refresh_workflows=names)
        before = self.snapshot()
        preview = setup.configure(self.repo, LIBRARY)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.actions(preview)[setup.WORKFLOW_PATH], "create")
        setup.configure(self.repo, LIBRARY, apply=True)
        self.assertEqual(self.listed(), ["Phactory review notice", *names])
        # Only the workflows line differs from the packaged gate; triggers, permissions and jobs are untouched.
        packaged = setup.GATE_ASSET.read_text().splitlines()
        rendered = self.gate().splitlines()
        self.assertEqual([i for i, (a, b) in enumerate(zip(packaged, rendered, strict=True)) if a != b],
                         [packaged.index('    workflows: ["Phactory review notice"]')])
        self.assertEqual(len(packaged), len(rendered))
        self.assertEqual(set(self.actions(setup.configure(self.repo, LIBRARY, apply=True)).values()), {"unchanged"})
        self.commit("activate")

        self.config(refresh_workflows=["CI", "Docs"])
        revised = setup.configure(self.repo, LIBRARY)
        self.assertEqual(self.changed(revised), {setup.WORKFLOW_PATH, setup.MANIFEST_PATH})
        self.assertEqual(self.actions(revised)[setup.WORKFLOW_PATH], "update")
        setup.configure(self.repo, LIBRARY, apply=True)
        self.assertEqual(self.listed(), ["Phactory review notice", "CI", "Docs"])

        (self.repo / ".phactory/github.json").unlink()
        self.assertEqual(self.changed(setup.configure(self.repo, LIBRARY, apply=True)),
                         {setup.WORKFLOW_PATH, setup.MANIFEST_PATH})
        self.assertEqual((self.repo / setup.WORKFLOW_PATH).read_bytes(), setup.GATE_ASSET.read_bytes())

        # A hand edit on top of a rendered list is still a conflict, never overwritten.
        self.config(refresh_workflows=["CI"])
        setup.configure(self.repo, LIBRARY, apply=True)
        workflow = self.repo / setup.WORKFLOW_PATH
        workflow.write_text(self.gate().replace('"CI"]', '"CI", "Extra"]'))
        edited = workflow.read_bytes()
        with self.assertRaisesRegex(ValueError, "Nothing was written"):
            setup.configure(self.repo, LIBRARY, apply=True)
        self.assertEqual(workflow.read_bytes(), edited)

    def test_invalid_names_or_config_are_rejected_without_writes_and_disable_still_works(self):
        setup.configure(self.repo, LIBRARY, apply=True)
        installed = self.snapshot()
        bad = ["", "   ", " CI", "CI ", "CI\nname: x", "CI\r", "C\tI", "C\u2028I", "C\u0085I", "C\u200bI",
               "${{ github.event.workflow_run.name }}", "CI*", "C?", "Build [linux]", "!CI", "C++", "a\\b",
               "Phactory", "phactory", "Phactory review notice"]
        for name in bad:
            with self.subTest(name=name):
                self.config(refresh_workflows=[name])
                current = self.snapshot()
                for apply in (False, True):
                    with self.assertRaisesRegex(ValueError, r"(?s)\.phactory/github\.json is invalid.*Nothing was written"):
                        setup.configure(self.repo, LIBRARY, apply=apply)
                self.assertEqual(self.snapshot(), current)
        for raw in ('{"version": 1, "refresh_workflows": ["CI", "CI"]}',
                    '{"version": 1, "refresh_workflows": ["CI", "ci"]}',
                    '{"version": 1, "refresh_workflows": "CI"}',
                    '{"version": 1, "refresh_workflows": [7]}',
                    '{"version": 1, "refresh_workflows": [], "refresh_workflows": ["CI"]}',
                    '{"version": 1, "refresh_workflow": ["CI"]}',
                    "not json"):
            with self.subTest(raw=raw):
                self.write(".phactory/github.json", raw)
                current = self.snapshot()
                with self.assertRaisesRegex(ValueError, "is invalid"):
                    setup.configure(self.repo, LIBRARY, apply=True)
                self.assertEqual(self.snapshot(), current)
        self.assertEqual({k: v for k, v in self.snapshot().items() if k != ".phactory/github.json"},
                         {k: v for k, v in installed.items() if k != ".phactory/github.json"})

        # Disable never reads the config: an installation with an invalid config can still be removed.
        result = setup.configure(self.repo, None, apply=True, disable=True)
        self.assertEqual(self.actions(result)[setup.WORKFLOW_PATH], "remove")
        self.assertFalse((self.repo / setup.WORKFLOW_PATH).exists())
        self.assertFalse((self.repo / setup.MANIFEST_PATH).exists())
        self.assertTrue((self.repo / ".phactory/github.json").exists(), "maintainer-owned config is kept")

    def test_symlinked_config_is_refused(self):
        self.outside.joinpath("github.json").write_text(json.dumps({"version": 1, "refresh_workflows": ["CI"]}))
        (self.repo / ".phactory").mkdir()
        os.symlink(self.outside / "github.json", self.repo / ".phactory/github.json")
        with self.assertRaisesRegex(ValueError, "symbolic link .phactory/github.json"):
            setup.configure(self.repo, LIBRARY)

    def install_0_2_0_with_hand_edit(self, names='"CI"', tail=""):
        """Install with phactory 0.2.0's exact gate bytes, then edit the list by hand as its README said."""
        old = setup.GATE_ASSET.read_text()
        current_comment = old[old.index("  # Review notice"):old.index("  workflow_run:\n")]
        old = old.replace(current_comment, self.GATE_0_2_0_COMMENT)
        self.assertEqual(setup._sha(old), self.GATE_0_2_0_SHA256)
        legacy = self.outside / "github-gate-0.2.0.yml"
        legacy.write_text(old)
        with mock.patch.object(setup, "GATE_ASSET", legacy):
            setup.configure(self.repo, LIBRARY, apply=True)
        manifest = json.loads((self.repo / setup.MANIFEST_PATH).read_text())
        self.assertIn({"path": setup.WORKFLOW_PATH, "kind": "workflow", "sha256": self.GATE_0_2_0_SHA256,
                       "frontmatter_sha256": None}, manifest["files"])
        workflow = self.repo / setup.WORKFLOW_PATH
        workflow.write_text(old.replace('    workflows: ["Phactory review notice"]\n',
                                        f'    workflows: ["Phactory review notice", {names}]\n') + tail)
        self.config(checks=[])
        self.commit("activate with 0.2.0 and add CI to workflow_run by hand")
        return workflow

    def test_hand_edited_0_2_0_gate_is_adopted_once_its_names_move_to_config(self):
        workflow = self.install_0_2_0_with_hand_edit()
        edited = workflow.read_bytes()
        preview = setup.configure(self.repo, LIBRARY)
        self.assertEqual(self.actions(preview)[setup.WORKFLOW_PATH], "conflict")
        self.assertIn('["CI"] not declared', preview["conflicts"][0])
        self.assertIn('"refresh_workflows"', preview["conflicts"][0])
        with self.assertRaisesRegex(ValueError, "Nothing was written"):
            setup.configure(self.repo, LIBRARY, apply=True)
        self.assertEqual(workflow.read_bytes(), edited)

        self.config(refresh_workflows=["CI"])
        preview = setup.configure(self.repo, LIBRARY)
        self.assertEqual(preview["conflicts"], [])
        self.assertEqual(self.actions(preview)[setup.WORKFLOW_PATH], "update")
        setup.configure(self.repo, LIBRARY, apply=True)
        self.assertEqual(self.listed(), ["Phactory review notice", "CI"])
        self.assertIn("refresh_workflows", self.gate())
        self.assertEqual(set(self.actions(setup.configure(self.repo, LIBRARY)).values()), {"unchanged"})
        self.commit("adopt")

        # Later policy revisions need no YAML edits: names change or go, and only the gate is regenerated.
        self.config(refresh_workflows=["CI", "Integration"])
        self.assertEqual(self.changed(setup.configure(self.repo, LIBRARY, apply=True)),
                         {setup.WORKFLOW_PATH, setup.MANIFEST_PATH})
        self.assertEqual(self.listed(), ["Phactory review notice", "CI", "Integration"])
        self.config()
        setup.configure(self.repo, LIBRARY, apply=True)
        self.assertEqual((self.repo / setup.WORKFLOW_PATH).read_bytes(), setup.GATE_ASSET.read_bytes())

    def test_hand_edits_beyond_the_declared_list_still_conflict(self):
        for names, tail, reason in (('"CI"', "# local tweak\n", "edited after installation"),
                                    ('"CI", "Extra"', "", '["Extra"] not declared'),
                                    ("CI", "", "cannot read")):
            with self.subTest(names=names, tail=tail):
                self.setUp()  # a fresh repository per case
                workflow = self.install_0_2_0_with_hand_edit(names, tail)
                self.config(refresh_workflows=["CI"])
                edited = workflow.read_bytes()
                preview = setup.configure(self.repo, LIBRARY)
                self.assertEqual(self.actions(preview)[setup.WORKFLOW_PATH], "conflict")
                self.assertIn(reason, " ".join(preview["conflicts"]))
                with self.assertRaisesRegex(ValueError, "Nothing was written"):
                    setup.configure(self.repo, LIBRARY, apply=True)
                self.assertEqual(workflow.read_bytes(), edited)

    def test_disable_keeps_a_hand_edited_0_2_0_gate(self):
        workflow = self.install_0_2_0_with_hand_edit()
        self.config(refresh_workflows=["CI"])
        result = setup.configure(self.repo, None, apply=True, disable=True)
        self.assertEqual(self.actions(result)[setup.WORKFLOW_PATH], "keep")
        self.assertIn('"CI"]', workflow.read_text())


if __name__ == "__main__":
    unittest.main()
