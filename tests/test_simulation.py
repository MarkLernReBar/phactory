import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from phactory.core import Policy, policy_digest
from phactory.simulation import MAX_LIMIT, Simulation, format_simulation, simulate


def make_policy(rules=None, surfaces=None):
    return Policy.model_validate({
        "version": 1,
        "surfaces": surfaces or [
            {"id": "core", "owner": "Core Owner", "paths": ["src/**"],
             "expertise": "Core library behavior.", "source": "MAINTAINERS"},
            {"id": "docs", "owner": "Docs Owner", "paths": ["docs/**"],
             "expertise": "Published documentation.", "source": "MAINTAINERS"},
        ],
        "rules": rules if rules is not None else [
            {"id": "core-review", "title": "Core behavior", "paths": ["src/**"], "surfaces": ["core"],
             "kind": "review", "stage": "merge", "question": "Does behavior stay compatible?",
             "source": "Release policy"},
            {"id": "docs-build", "title": "Docs build", "paths": ["docs/**"], "surfaces": ["docs"],
             "kind": "check", "stage": "merge", "question": "Do the docs build?", "source": "CI"},
            {"id": "schema-review", "title": "Schema", "paths": ["schema/**"], "surfaces": ["core"],
             "kind": "review", "stage": "merge", "question": "Is the schema migration safe?",
             "source": "Incident 12"},
        ],
    })


class GitRepo(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Maintainer")
        self.git("config", "user.email", "maintainer@example.test")
        self.git("config", "commit.gpgsign", "false")

    def git(self, *args, cwd=None):
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        return subprocess.run(["git", *args], cwd=cwd or self.repo, check=True, text=True,
                              capture_output=True, env=env).stdout.strip()

    def commit(self, message, files):
        for name, text in files.items():
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        self.git("add", "-A")
        self.git("commit", "-qm", message)
        return self.git("rev-parse", "HEAD")


class FirstParentSemantics(GitRepo):
    def test_merge_is_one_first_parent_diff_and_branch_commits_are_not_sampled(self):
        root = self.commit("initial", {"README.md": "x\n"})
        b = self.commit("core change", {"src/a.py": "1\n"})
        self.git("checkout", "-qb", "feature")
        c = self.commit("feature docs", {"docs/guide.md": "g\n"})
        d = self.commit("feature core", {"src/b.py": "2\n"})
        self.git("checkout", "-q", "main")
        e = self.commit("readme", {"README.md": "y\n"})
        self.git("merge", "-q", "--no-ff", "feature", "-m", "Merge feature")
        m = self.git("rev-parse", "HEAD")

        report = simulate(self.repo, make_policy(), "main", 30)

        self.assertEqual(report.ref, m)
        self.assertEqual([x.head for x in report.changes], [m, e, b])
        self.assertNotIn(c, json.dumps(report.model_dump()))
        self.assertNotIn(d, [x.head for x in report.changes])
        merge = report.changes[0]
        self.assertEqual(merge.base, e)
        self.assertEqual(merge.paths, ["docs/guide.md", "src/b.py"])
        self.assertEqual(merge.reviews, ["core-review"])
        self.assertEqual(merge.rules, ["core-review", "docs-build"])
        self.assertEqual([(x.head, x.reason) for x in report.excluded], [(root, "root")])
        self.assertEqual((report.walked, report.sampled, report.history_end), (4, 3, "root"))
        self.assertEqual(report.review_changes, 2)
        self.assertEqual(report.owner_reviews, {"Core Owner": 2, "Docs Owner": 0})


class CountsAndGaps(GitRepo):
    def test_unowned_paths_and_rules_that_never_trigger_are_reported(self):
        self.commit("initial", {"README.md": "x\n"})
        unowned = self.commit("tooling", {"tools/build.sh": "echo\n", "README.md": "y\n"})
        self.commit("core", {"src/a.py": "1\n"})
        self.commit("tooling again", {"tools/build.sh": "echo 2\n"})

        report = simulate(self.repo, make_policy(), "HEAD", 30)

        self.assertEqual(report.rule_hits, {"core-review": 1, "docs-build": 0, "schema-review": 0})
        self.assertEqual(report.unowned_changes, 2)
        self.assertEqual(report.unowned_paths, {"tools/build.sh": 2, "README.md": 1})
        tooling = next(c for c in report.changes if c.head == unowned)
        self.assertEqual((tooling.unowned, tooling.reviews, tooling.rules), (["README.md", "tools/build.sh"], [], []))
        text = format_simulation(report)
        self.assertIn("Never triggered: docs-build, schema-review", text)
        self.assertIn("Human review: 1 of 3 (33%) changes", text)
        self.assertIn("Ownership unresolved: 2 of 3 (66%) changes", text)

    def test_overlapping_rules_and_co_owners_count_each_change_once(self):
        surfaces = [
            {"id": "api", "owner": "Shared Owner", "paths": ["src/**"], "expertise": "API.", "source": "S"},
            {"id": "store", "owner": "Shared Owner", "paths": ["src/**"], "expertise": "Storage.", "source": "S"},
            {"id": "sec", "owner": "Security", "paths": ["src/auth/**"], "expertise": "Auth.", "source": "S"},
        ]
        rules = [
            {"id": "api-review", "title": "API", "paths": ["src/**"], "surfaces": ["api", "store"],
             "kind": "review", "stage": "merge", "question": "API compatible?", "source": "S"},
            {"id": "auth-review", "title": "Auth", "paths": ["src/auth/**", "src/**"], "surfaces": ["sec", "api"],
             "kind": "review", "stage": "merge", "question": "Auth safe?", "source": "S"},
        ]
        self.commit("initial", {"README.md": "x\n"})
        self.commit("auth", {"src/auth/login.py": "1\n", "src/auth/token.py": "2\n", "src/util.py": "3\n"})

        report = simulate(self.repo, make_policy(rules, surfaces), "HEAD", 1)

        change = report.changes[0]
        self.assertEqual(change.reviews, ["api-review", "auth-review"])
        self.assertEqual(change.reviewers, ["Security", "Shared Owner"])
        self.assertEqual(report.rule_hits, {"api-review": 1, "auth-review": 1})
        self.assertEqual(report.owner_reviews, {"Security": 1, "Shared Owner": 1})
        self.assertEqual((report.review_changes, report.sampled), (1, 1))


class LimitsAndBoundaries(GitRepo):
    def test_limit_is_bounded_and_explained(self):
        self.commit("initial", {"README.md": "x\n"})
        for bad in (0, -1, MAX_LIMIT + 1, True, 2.0):
            with self.assertRaisesRegex(ValueError, f"1-{MAX_LIMIT}"):
                simulate(self.repo, make_policy(), "HEAD", bad)

    def test_limit_stops_before_root_and_says_older_history_exists(self):
        self.commit("initial", {"README.md": "x\n"})
        self.commit("one", {"src/a.py": "1\n"})
        top = self.commit("two", {"src/a.py": "2\n"})
        report = simulate(self.repo, make_policy(), "HEAD", 2)
        self.assertEqual((report.walked, report.sampled, report.history_end), (2, 2, "limit"))
        self.assertEqual(report.excluded, [])
        self.assertEqual(report.changes[0].head, top)
        self.assertIn("older history exists beyond the limit", format_simulation(report))

    def test_single_root_commit_yields_no_sample(self):
        root = self.commit("initial", {"src/a.py": "1\n"})
        report = simulate(self.repo, make_policy(), "HEAD", 30)
        self.assertEqual((report.sampled, report.history_end), (0, "root"))
        self.assertEqual(report.excluded[0].head, root)
        self.assertIn("Human review: 0 of 0 changes", format_simulation(report))

    def test_shallow_boundary_is_excluded_and_not_called_root(self):
        self.commit("initial", {"README.md": "x\n"})
        self.commit("one", {"src/a.py": "1\n"})
        boundary = self.commit("two", {"src/a.py": "2\n"})
        top = self.commit("three", {"docs/x.md": "3\n"})
        clone = self.tmp / "shallow"
        self.git("clone", "-q", "--depth", "2", self.repo.resolve().as_uri(), str(clone), cwd=self.tmp)
        self.assertEqual(self.git("rev-parse", "--is-shallow-repository", cwd=clone), "true")

        report = simulate(clone, make_policy(), "HEAD", 30)

        self.assertEqual([c.head for c in report.changes], [top])
        self.assertEqual([(e.head, e.reason) for e in report.excluded], [(boundary, "shallow_boundary")])
        self.assertEqual(report.history_end, "shallow_boundary")
        text = format_simulation(report)
        self.assertIn("shallow-clone boundary", text)
        self.assertNotIn("root commit", text)
        self.assertNotIn("repository root", text)
        self.git("fetch", "--unshallow", cwd=clone)
        full = simulate(clone, make_policy(), "HEAD", 30)
        self.assertEqual(full.ref, report.ref)
        self.assertGreater(full.sampled, report.sampled)
        self.assertNotEqual(full.simulation_id, report.simulation_id)


class FrozenPolicyAndDeterminism(GitRepo):
    def test_committed_policies_in_history_are_ignored_and_ids_are_stable(self):
        historical = make_policy(rules=[
            {"id": "everything", "title": "All", "paths": ["**"], "surfaces": ["core"], "kind": "review",
             "stage": "merge", "question": "Anything?", "source": "Old"}])
        self.commit("initial", {"README.md": "x\n"})
        self.commit("old policy", {".phactory/policy.json": historical.model_dump_json(), "src/a.py": "1\n"})
        head = self.commit("docs", {"docs/a.md": "a\n"})
        status = self.git("status", "--porcelain")

        policy = make_policy()
        first = simulate(self.repo, policy, "main", 30)
        second = simulate(self.repo, policy, head, 30)

        self.assertNotIn("everything", first.rule_hits)
        self.assertEqual([c.rules for c in first.changes], [["docs-build"], ["core-review"]])
        self.assertEqual(first.unowned_paths, {".phactory/policy.json": 1})
        self.assertEqual(first.policy_digest, policy_digest(policy))
        self.assertEqual(first.ref, head)
        self.assertEqual(first.model_dump(exclude={"requested_ref"}), second.model_dump(exclude={"requested_ref"}))
        self.assertEqual(first.simulation_id, second.simulation_id)
        self.assertNotEqual(first.simulation_id, simulate(self.repo, historical, head, 30).simulation_id)
        self.assertEqual(self.git("status", "--porcelain"), status)
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        Simulation.model_validate_json(first.model_dump_json())

    def test_subjects_are_kept_verbatim_but_escaped_for_terminals(self):
        self.commit("initial", {"README.md": "x\n"})
        hostile = "fix \x1b[31mred\x1b[0m \u202etxt.exe\u202c bell\x07"
        self.commit(hostile, {"src/a.py": "1\n"})
        report = simulate(self.repo, make_policy(), "HEAD", 30)
        self.assertEqual(report.changes[0].subject, hostile)
        text = format_simulation(report)
        for raw in ("\x1b", "\u202e", "\u202c", "\x07"):
            self.assertNotIn(raw, text)
        self.assertIn("fix \\x1b[31mred\\x1b[0m \\u202etxt.exe\\u202c bell\\x07", text)

    def test_unknown_ref_fails(self):
        self.commit("initial", {"README.md": "x\n"})
        with self.assertRaises(ValueError):
            simulate(self.repo, make_policy(), "no-such-branch", 30)


if __name__ == "__main__":
    unittest.main()
