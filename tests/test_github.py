"""GitHub gate: evidence from reviews and check runs, against a real local Git origin.

No network: the API is a recorded fake transport confined to one repository, and the
candidate is fetched from a bare repository on disk exactly as CI fetches from GitHub.
"""

import contextlib
import io
import json
import os
import re
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

from phactory import github
from phactory.core import decide
from phactory.github import (
    GATE_CHECK_NAME,
    GITHUB_ACTIONS_APP_ID,
    REVIEW_NOTICE_NAME,
    REVIEW_NOTICE_WORKFLOW,
    GateError,
    GitHubClient,
    GitHubConfig,
    Trigger,
    check_run_payloads,
    evaluate_pull_request,
    gate,
    resolve_trigger,
    review_marker,
)
from phactory.repository import make_change, read_policy

ROOT = Path(__file__).resolve().parents[1]
REPO = "acme/widgets"
CI_APP = 4242
POLICY = {
    "version": 1,
    "surfaces": [
        {"id": "ui", "owner": "OctoLogin", "paths": ["ui/**"], "expertise": "Owns the UI.", "source": "test"},
        {"id": "core", "owner": "corelead", "paths": ["src/**", ".github/**", ".phactory/**"],
         "expertise": "Owns the engine.", "source": "test"},
    ],
    "rules": [
        {"id": "ui-review", "title": "UI review", "paths": ["ui/**"], "surfaces": ["ui"], "kind": "review",
         "stage": "merge", "question": "Does the screen still load saved state?", "source": "test"},
        {"id": "unit", "title": "Unit tests", "paths": ["src/**", ".github/**"], "surfaces": ["core"],
         "kind": "check", "stage": "merge", "question": "Do the unit tests pass?", "source": "test"},
        {"id": "staging", "title": "Staging", "paths": ["src/**"], "surfaces": ["core"], "kind": "destination",
         "stage": "delivery", "question": "Does staging read back the saved record?", "source": "test"},
    ],
}
CONFIG = {"version": 1, "mode": "enforce", "checks": [{"rule_id": "unit", "app_id": CI_APP, "check_name": "tests"}]}
MAIN = "refs/heads/main"


class FakeGitHub:
    """Serves GET requests for one repository and GraphQL queries; anything else is a test failure."""

    def __init__(self, test):
        self.test = test
        self.routes: dict[str, list] = {}
        self.calls: list[str] = []
        self.edits: dict[str, dict] = {}  # review node id -> GraphQL edit record; absent = never edited

    def set(self, path, *pages):
        self.routes[path] = list(pages)

    def __call__(self, method, url, headers, body):
        if url == "https://api.github.com/graphql":
            self.test.assertEqual(method, "POST")
            request = json.loads(body)
            self.test.assertTrue(request["query"].lstrip().startswith("query"))
            self.calls.append(url)
            nodes = [self.edits.get(i, {"id": i, "lastEditedAt": None, "editor": None, "author": None})
                     for i in request["variables"]["ids"]]
            return 200, {}, json.dumps({"data": {"nodes": nodes}}).encode()
        self.test.assertEqual(method, "GET")
        self.test.assertIsNone(body)
        prefix = f"https://api.github.com/repos/{REPO}/"
        self.test.assertTrue(url.startswith(prefix), url)
        self.test.assertEqual(headers["Authorization"], "Bearer test-token")
        self.calls.append(url)
        path, _, query = url[len(prefix) - 1:].partition("?")
        params = dict(p.split("=", 1) for p in query.split("&") if p)
        if path not in self.routes:
            return 404, {}, b'{"message":"Not Found"}'
        pages = self.routes[path]
        if "page" not in params:
            return 200, {}, json.dumps(pages[0]).encode()
        index = int(params["page"]) - 1
        link = {"link": f'<{prefix}x?page={index + 2}>; rel="next"'} if index + 1 < len(pages) else {}
        return 200, link, json.dumps(pages[index]).encode()


def review(rid, login, state, commit, when, body=""):
    return {"id": rid, "node_id": f"PRR_{rid}", "user": {"login": login}, "state": state, "commit_id": commit,
            "submitted_at": f"2026-12-05T10:{when:02d}:00Z", "body": body}


def run(rid, head, conclusion, *, status="completed", app=CI_APP, name="tests", suite=1):
    return {"id": rid, "name": name, "head_sha": head, "status": status, "conclusion": conclusion,
            "app": {"id": app}, "check_suite": {"id": suite}}


class GateTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.origin = self.tmp / "origin.git"
        self.sh("git", "init", "-q", "--bare", "-b", "main", str(self.origin))
        self.sh("git", "-C", str(self.origin), "config", "uploadpack.allowAnySHA1InWant", "true")
        self.dev = self.tmp / "dev"
        self.sh("git", "init", "-q", "-b", "main", str(self.dev))
        self.git("config", "user.name", "Contributor")
        self.git("config", "user.email", "c@example.test")
        self.git("remote", "add", "origin", str(self.origin))
        self.write(".phactory/policy.json", json.dumps(POLICY))
        self.write(".phactory/github.json", json.dumps(CONFIG))
        self.write("ui/app.ts", "export const app = 1\n")
        self.write("src/engine.py", "VALUE = 1\n")
        self.base = self.commit("base")
        self.git("push", "-q", "origin", "main")
        self.git("checkout", "-q", "-b", "feature")
        # The trusted checkout CI makes: base branch, full history, nothing from the candidate.
        self.ci = self.tmp / "ci"
        self.sh("git", "clone", "-q", "--branch", "main", str(self.origin), str(self.ci))
        self.api = FakeGitHub(self)
        self.client = GitHubClient(REPO, "test-token", transport=self.api)

    # ------------------------------------------------------------------ helpers

    def sh(self, *args, cwd=None):
        return subprocess.run(args, cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()

    def git(self, *args):
        return self.sh("git", "-C", str(self.dev), *args)

    def write(self, path, text):
        target = self.dev / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-qm", message)
        return self.git("rev-parse", "HEAD")

    def push_pr(self, number=7, *, author="contributor", fork=False):
        if self.git("status", "--porcelain"):
            self.commit("candidate")
        head = self.git("rev-parse", "HEAD")
        self.git("push", "-q", "-f", "origin", f"HEAD:refs/pull/{number}/head")
        commits = self.git("rev-list", "--reverse", f"{self.base}..HEAD").split()
        self.api.set(f"/pulls/{number}", {
            "number": number, "state": "open", "commits": len(commits), "user": {"login": author},
            "head": {"sha": head, "repo": {"full_name": "someone/widgets" if fork else REPO}},
            "base": {"ref": "main", "sha": self.base, "repo": {"full_name": REPO}},
        })
        self.api.set(f"/pulls/{number}/commits", [
            {"sha": c, "author": {"login": author}, "committer": {"login": "web-flow"}} for c in commits])
        self.api.set(f"/pulls/{number}/reviews", [])
        self.api.set(f"/commits/{head}/check-runs", {"total_count": 0, "check_runs": []})
        return head

    def reviews(self, *items, number=7):
        self.api.set(f"/pulls/{number}/reviews", list(items))

    def fingerprint(self, rule, commit):
        """The rule's fingerprint at ``commit`` under the current base policy, as `phactory brief` prints it."""
        policy = read_policy(self.dev, self.base)
        change = make_change(self.dev, self.base, commit, REPO.lower(), policy=policy)
        decision = decide(policy, change, [])
        return next(o.fingerprint for o in decision.obligations if o.rule_id == rule)

    def approval(self, rid, login, commit, when, *rules, text="Looks right."):
        markers = [review_marker(rule, self.fingerprint(rule, commit)) for rule in rules]
        return review(rid, login, "APPROVED", commit, when, "\n".join([text, *markers]))

    def update_base(self, policy=None, config=None, *, keep_candidate=False):
        """Land a maintainer change on main. The feature branch restarts from it unless ``keep_candidate``."""
        self.git("checkout", "-q", "-B", "main", self.base)
        if policy is not None:
            self.write(".phactory/policy.json", json.dumps(policy))
        if config is not None:
            self.write(".phactory/github.json", json.dumps(config))
        self.base = self.commit("maintainer change")
        self.git("push", "-q", "origin", "HEAD:main")
        self.sh("git", "-C", str(self.ci), "pull", "-q", "origin", "main")
        self.git("checkout", "-q", "feature") if keep_candidate else self.git("checkout", "-q", "-B", "feature")

    def checks(self, head, *runs):
        self.api.set(f"/commits/{head}/check-runs", {"total_count": len(runs), "check_runs": list(runs)})

    def evaluate(self, number=7):
        result = evaluate_pull_request(self.ci, self.client, number)
        self.assertIsNone(result.error)
        return result

    def obligation(self, result, rule_id):
        return next(o for o in result.decision.obligations if o.rule_id == rule_id)

    def payload(self, result):
        trigger = Trigger(reason="test")
        [body] = check_run_payloads([result], trigger, "https://github.com/acme/widgets/actions/runs/1")
        self.assertEqual(body["name"], GATE_CHECK_NAME)
        self.assertEqual(body["head_sha"], result.head)
        return body

    # ------------------------------------------------------------------ pass / blocked

    def test_owner_approval_and_trusted_check_on_exact_head_pass(self):
        self.write("ui/app.ts", "export const app = 2\n")
        self.write("src/engine.py", "VALUE = 2\n")
        self.commit("change ui and engine")
        head = self.push_pr()
        self.reviews(self.approval(1, "octologin", head, 1, "ui-review"))  # login case differs from policy
        self.checks(head, run(10, head, "success"))
        result = self.evaluate()
        self.assertEqual(self.obligation(result, "ui-review").status, "passed")
        self.assertEqual(self.obligation(result, "unit").status, "passed")
        self.assertEqual(self.obligation(result, "staging").status, "pending")
        self.assertEqual(result.decision.merge_status, "ready")
        self.assertEqual(result.decision.delivery_status, "pending")
        self.assertEqual(result.decision.head, head)
        body = self.payload(result)
        self.assertEqual(body["conclusion"], "success")
        self.assertIn("Delivery: pending", body["output"]["summary"])
        self.assertIn("Recalculated because: test", body["output"]["summary"])

    def test_change_request_and_failed_check_block(self):
        self.write("ui/app.ts", "export const app = 2\n")
        self.write("src/engine.py", "VALUE = 2\n")
        self.commit("change")
        head = self.push_pr()
        self.reviews(review(1, "OctoLogin", "CHANGES_REQUESTED", head, 1))
        self.checks(head, run(10, head, "failure"))
        result = self.evaluate()
        self.assertEqual(self.obligation(result, "ui-review").status, "failed")
        self.assertEqual(self.obligation(result, "unit").status, "failed")
        self.assertEqual(result.decision.merge_status, "blocked")
        self.assertEqual(self.payload(result)["conclusion"], "failure")

    def test_advisory_mode_reports_blocked_but_never_blocks(self):
        self.write(".phactory/github.json", json.dumps({**CONFIG, "mode": "advisory"}))
        self.commit("advisory")
        self.git("push", "-q", "origin", "HEAD:main")
        self.sh("git", "-C", str(self.ci), "pull", "-q", "origin", "main")
        self.base = self.git("rev-parse", "HEAD")
        self.write("src/engine.py", "VALUE = 2\n")
        head = self.push_pr()
        self.checks(head, run(10, head, "failure"))
        result = self.evaluate()
        self.assertEqual(result.mode, "advisory")
        self.assertEqual(result.decision.merge_status, "blocked")
        body = self.payload(result)
        self.assertEqual(body["conclusion"], "neutral")
        self.assertTrue(body["output"]["title"].startswith("Advisory · Merge blocked"))
        self.assertIn("| **failed** | `unit`", body["output"]["summary"])

    # ------------------------------------------------------------------ stale, re-review, carry forward

    def test_changing_only_a_supporting_document_reopens_hosted_review(self):
        policy = {**POLICY, "rules": [{**POLICY["rules"][0], "evidence_paths": ["spec.md"]}, *POLICY["rules"][1:]]}
        self.update_base(policy=policy)
        self.write("ui/app.ts", "export const app = 2\n")
        first = self.push_pr()
        approval = self.approval(1, "OctoLogin", first, 1, "ui-review")
        self.reviews(approval)
        self.assertEqual(self.obligation(self.evaluate(), "ui-review").status, "passed")
        self.write("spec.md", "Use the revised saved state format.\n")
        self.push_pr()
        self.reviews(approval)
        self.assertEqual(self.obligation(self.evaluate(), "ui-review").status, "pending")

    def test_approval_of_earlier_commit_is_stale_when_reviewed_files_change(self):
        self.write("ui/app.ts", "export const app = 2\n")
        first = self.commit("ui v2")
        self.write("ui/app.ts", "export const app = 3\n")
        self.commit("ui v3")
        self.push_pr()
        self.reviews(self.approval(1, "OctoLogin", first, 1, "ui-review"))
        result = self.evaluate()
        ob = self.obligation(result, "ui-review")
        self.assertEqual(ob.status, "pending")
        self.assertEqual(result.decision.merge_status, "pending")
        self.assertIn("re-review at head is needed", " ".join(result.notes["ui-review"]))
        self.assertEqual([r.reason for r in result.decision.rejected_observations], ["fingerprint_mismatch"])
        self.assertEqual(self.payload(result)["conclusion"], "action_required")

    def test_approval_carries_forward_across_an_unrelated_commit(self):
        self.write("ui/app.ts", "export const app = 2\n")
        reviewed = self.commit("ui v2")
        self.write("README.md", "docs\n")  # unowned; touches no ui rule input
        self.commit("readme")
        self.push_pr()
        self.reviews(self.approval(1, "OctoLogin", reviewed, 1, "ui-review"))
        result = self.evaluate()
        ob = self.obligation(result, "ui-review")
        self.assertEqual(ob.status, "passed")
        self.assertTrue(ob.evidence[0].carried_forward)
        self.assertEqual(ob.evidence[0].head, reviewed)
        self.assertEqual(result.decision.merge_status, "pending")  # README.md is unowned
        self.assertEqual(result.decision.unowned_paths, ["README.md"])

    def test_latest_verdict_wins_and_comments_or_dismissals_do_not_approve(self):
        self.write("ui/app.ts", "export const app = 2\n")
        self.commit("ui")
        head = self.push_pr()
        cases = [
            ([("CHANGES_REQUESTED", 1), ("APPROVED", 2)], "passed"),
            ([("APPROVED", 1), ("CHANGES_REQUESTED", 2)], "failed"),
            ([("APPROVED", 1), ("COMMENTED", 2)], "passed"),
            ([("APPROVED", 1), ("DISMISSED", 2)], "pending"),
            ([("COMMENTED", 1)], "pending"),
            ([], "pending"),
        ]
        body = review_marker("ui-review", self.fingerprint("ui-review", head))
        for states, expected in cases:
            with self.subTest(states=states):
                self.reviews(*[review(i, "OctoLogin", s, head, t, body) for i, (s, t) in enumerate(states, 1)])
                self.assertEqual(self.obligation(self.evaluate(), "ui-review").status, expected)

    def test_approval_from_non_owner_or_in_another_repo_does_not_count(self):
        self.write("ui/app.ts", "export const app = 2\n")
        self.commit("ui")
        head = self.push_pr()
        self.reviews(self.approval(1, "corelead", head, 1, "ui-review"),
                     self.approval(2, "octologin-bot", head, 2, "ui-review"))
        self.assertEqual(self.obligation(self.evaluate(), "ui-review").status, "pending")
        pr = self.client.get("/pulls/7")
        pr["base"]["repo"]["full_name"] = "evil/widgets"
        self.api.set("/pulls/7", pr)
        with self.assertRaises(GateError):
            evaluate_pull_request(self.ci, self.client, 7)

    def test_self_approval_is_rejected_for_author_and_committers(self):
        self.write("ui/app.ts", "export const app = 2\n")
        self.commit("ui")
        head = self.push_pr(author="OctoLogin")
        self.reviews(self.approval(1, "OctoLogin", head, 1, "ui-review"))
        result = self.evaluate()
        self.assertEqual(self.obligation(result, "ui-review").status, "pending")
        self.assertIn("cannot approve", " ".join(result.notes["ui-review"]))
        self.api.set("/pulls/7/commits", [{"sha": head, "author": {"login": "someone"},
                                           "committer": {"login": "octologin"}}])
        pr = self.client.get("/pulls/7")
        pr["user"] = {"login": "someone"}
        self.api.set("/pulls/7", pr)
        self.assertEqual(self.obligation(self.evaluate(), "ui-review").status, "pending")

    # ------------------------------------------------------------------ review binding to rule and fingerprint

    def test_policy_question_change_at_same_head_needs_a_new_marked_approval(self):
        self.write("ui/app.ts", "export const app = 2\n")
        head = self.push_pr()
        old_marker = review_marker("ui-review", self.fingerprint("ui-review", head))
        self.reviews(review(1, "OctoLogin", "APPROVED", head, 1, old_marker))
        self.assertEqual(self.obligation(self.evaluate(), "ui-review").status, "passed")
        # A maintainer sharpens the question on main; the candidate head does not move.
        revised = json.loads(json.dumps(POLICY))
        revised["rules"][0]["question"] = "Does the screen load saved state written by the previous release?"
        self.update_base(policy=revised, keep_candidate=True)
        result = self.evaluate()
        ob = self.obligation(result, "ui-review")
        self.assertEqual((result.head, ob.status), (head, "pending"))
        self.assertIn("does not match the question", " ".join(result.notes["ui-review"]))
        new_marker = review_marker("ui-review", ob.fingerprint)
        self.assertNotEqual(new_marker, old_marker)
        self.assertEqual(result.review_requests["ui-review"], (new_marker, ["@OctoLogin"]))
        self.assertIn(new_marker, self.payload(result)["output"]["summary"])
        self.reviews(review(1, "OctoLogin", "APPROVED", head, 1, old_marker),
                     review(2, "OctoLogin", "APPROVED", head, 2, "Re-checked.\n" + new_marker))
        self.assertEqual(self.obligation(self.evaluate(), "ui-review").status, "passed")

    def test_approval_counts_only_for_the_rules_it_names(self):
        extra = json.loads(json.dumps(POLICY))
        extra["rules"].append({"id": "ui-a11y", "title": "Accessibility", "paths": ["ui/**"], "surfaces": ["ui"],
                               "kind": "review", "stage": "merge", "question": "Can it be used by keyboard?",
                               "source": "test"})
        self.update_base(policy=extra)
        self.write("ui/app.ts", "export const app = 2\n")
        head = self.push_pr()
        def status():
            return {o.rule_id: o.status for o in self.evaluate().decision.obligations}
        cases = [
            ([review(1, "OctoLogin", "APPROVED", head, 1, "LGTM")], "pending", "pending"),
            ([self.approval(1, "OctoLogin", head, 1, "ui-review")], "passed", "pending"),
            ([self.approval(1, "OctoLogin", head, 1, "ui-review"), self.approval(2, "OctoLogin", head, 2, "ui-a11y")],
             "passed", "passed"),
            ([self.approval(1, "OctoLogin", head, 1, "ui-review", "ui-a11y")], "passed", "passed"),
            # A change request ends the run of approvals and fails every rule its author answers for.
            ([self.approval(1, "OctoLogin", head, 1, "ui-review", "ui-a11y"),
              review(2, "OctoLogin", "CHANGES_REQUESTED", head, 2, "Focus is lost.")], "failed", "failed"),
            ([review(1, "OctoLogin", "CHANGES_REQUESTED", head, 1),
              self.approval(2, "OctoLogin", head, 2, "ui-a11y")], "pending", "passed"),
        ]
        for reviews, ui, a11y in cases:
            with self.subTest(bodies=[r["body"][:20] for r in reviews], states=[r["state"] for r in reviews]):
                self.reviews(*reviews)
                self.assertEqual(status(), {"ui-review": ui, "ui-a11y": a11y})
        self.reviews(review(1, "OctoLogin", "APPROVED", head, 1, "LGTM"))
        self.assertIn("approved without a marker", " ".join(self.evaluate().notes["ui-a11y"]))

    def test_marker_copied_from_another_revision_does_not_count(self):
        self.write("ui/app.ts", "export const app = 2\n")
        first = self.commit("ui v2")
        self.write("ui/app.ts", "export const app = 3\n")
        head = self.push_pr()
        # Reviewed `first` in GitHub but pasted the marker for `head`.
        self.reviews(review(1, "OctoLogin", "APPROVED", first, 1,
                            review_marker("ui-review", self.fingerprint("ui-review", head))))
        result = self.evaluate()
        self.assertEqual(self.obligation(result, "ui-review").status, "pending")
        self.assertIn("does not match", " ".join(result.notes["ui-review"]))

    def test_role_mapping_and_at_login_preserve_the_policy_role(self):
        roles = json.loads(json.dumps(POLICY))
        roles["surfaces"][0]["owner"] = "ui-maintainer"
        roles["surfaces"][1]["owner"] = "@CoreLead"
        roles["rules"][0]["surfaces"] = ["ui", "core"]
        self.update_base(policy=roles, config={**CONFIG, "reviewers": {"ui-maintainer": "@octo-reviewer"}})
        self.write("ui/app.ts", "export const app = 2\n")
        head = self.push_pr()
        self.reviews(self.approval(1, "octo-reviewer", head, 1, "ui-review"),
                     self.approval(2, "corelead", head, 2, "ui-review"))
        result = self.evaluate()
        ob = self.obligation(result, "ui-review")
        self.assertEqual(ob.status, "passed")
        self.assertEqual(sorted(e.actor for e in ob.evidence), ["@CoreLead", "ui-maintainer"])
        self.assertTrue(any("by @octo-reviewer" in e.evidence for e in ob.evidence))
        # The mapped login cannot approve its own PR; the role stays pending.
        self.push_pr(author="Octo-Reviewer")
        result = self.evaluate()
        self.assertEqual(self.obligation(result, "ui-review").status, "pending")
        self.assertIn("@octo-reviewer (ui-maintainer) authored or committed", " ".join(result.notes["ui-review"]))

    def test_role_without_a_login_mapping_is_reported_and_bad_mappings_fail(self):
        roles = json.loads(json.dumps(POLICY))
        roles["surfaces"][0]["owner"] = "UI maintainer"
        self.update_base(policy=roles)
        self.write("ui/app.ts", "export const app = 2\n")
        self.push_pr()
        result = self.evaluate()
        self.assertEqual(self.obligation(result, "ui-review").status, "pending")
        self.assertIn("is not a GitHub login", " ".join(result.notes["ui-review"]))
        for reviewers in ({"UI maintainer": "two logins"}, {"UI maintainer": "@org/team"}):
            with self.subTest(reviewers=reviewers), self.assertRaises(ValueError):
                GitHubConfig.model_validate({**CONFIG, "reviewers": reviewers})
        self.update_base(config={**CONFIG, "reviewers": {"nobody": "octocat"}})
        self.write("ui/app.ts", "export const app = 3\n")
        self.push_pr()
        self.assertIn("no surface in the policy names", evaluate_pull_request(self.ci, self.client, 7).error)

    def test_approval_body_edited_by_someone_else_does_not_count(self):
        self.write("ui/app.ts", "export const app = 2\n")
        head = self.push_pr()
        self.reviews(self.approval(1, "OctoLogin", head, 1, "ui-review"))
        edit = {"id": "PRR_1", "lastEditedAt": "2026-12-05T11:00:00Z", "author": {"login": "OctoLogin"}}
        self.api.edits["PRR_1"] = {**edit, "editor": {"login": "contributor"}}
        result = self.evaluate()
        self.assertEqual(self.obligation(result, "ui-review").status, "pending")
        self.assertIn("edited by someone else", " ".join(result.notes["ui-review"]))
        self.api.edits["PRR_1"] = {**edit, "editor": {"login": "octologin"}}
        self.assertEqual(self.obligation(self.evaluate(), "ui-review").status, "passed")

    def test_reviews_are_read_across_pages(self):
        self.write("ui/app.ts", "export const app = 2\n")
        self.commit("ui")
        head = self.push_pr()
        noise = [review(i, f"user{i}", "COMMENTED", head, 1) for i in range(1, 101)]
        self.api.set("/pulls/7/reviews", noise, [self.approval(500, "OctoLogin", head, 5, "ui-review")])
        self.assertEqual(self.obligation(self.evaluate(), "ui-review").status, "passed")
        self.assertTrue(any("page=2" in c and "/reviews" in c for c in self.api.calls))

    def test_truncated_commit_list_fails_honestly(self):
        self.write("ui/app.ts", "export const app = 2\n")
        self.commit("ui")
        self.push_pr()
        pr = self.client.get("/pulls/7")
        pr["commits"] = 300
        self.api.set("/pulls/7", pr)
        result = evaluate_pull_request(self.ci, self.client, 7)
        self.assertIsNone(result.decision)
        self.assertIn("cannot verify who authored", result.error)
        self.assertEqual(self.payload(result)["conclusion"], "failure")

    # ------------------------------------------------------------------ checks: skip, cancel, missing, spoof

    def test_check_states_skip_cancel_missing_and_running_never_pass(self):
        self.write("src/engine.py", "VALUE = 2\n")
        head = self.push_pr()
        cases = [
            ([run(10, head, "skipped")], "skipped", "pending"),
            ([run(10, head, "neutral")], "skipped", "pending"),
            ([run(10, head, "cancelled")], "pending", "pending"),
            ([run(10, head, None, status="in_progress")], "pending", "pending"),
            ([], "pending", "pending"),
            ([run(10, head, "timed_out")], "failed", "blocked"),
            ([run(10, head, "failure"), run(11, head, "success")], "passed", "ready"),  # re-run supersedes
            ([run(10, head, "success", suite=1), run(11, head, "failure", suite=2)], "failed", "blocked"),
        ]
        for runs, status, merge in cases:
            with self.subTest(runs=[(r["conclusion"], r["status"]) for r in runs]):
                self.checks(head, *runs)
                result = self.evaluate()
                self.assertEqual(self.obligation(result, "unit").status, status)
                self.assertEqual(result.decision.merge_status, merge)
        self.checks(head, run(10, head, "cancelled"))
        self.assertIn("cancelled; awaiting a completed run", " ".join(self.evaluate().notes["unit"]))

    def test_check_from_wrong_app_name_or_head_is_ignored(self):
        self.write("src/engine.py", "VALUE = 2\n")
        head = self.push_pr()
        self.checks(head, run(10, head, "success", app=999), run(11, head, "success", name="Tests"),
                    run(12, self.base, "success"))
        result = self.evaluate()
        self.assertEqual(self.obligation(result, "unit").status, "pending")
        self.assertIn("not reported", " ".join(result.notes["unit"]))

    def test_actions_check_is_not_evidence_when_the_candidate_edits_workflows(self):
        actions = {"version": 1, "mode": "enforce",
                   "checks": [{"rule_id": "unit", "app_id": GITHUB_ACTIONS_APP_ID, "check_name": "tests"}]}
        self.write(".phactory/github.json", json.dumps(actions))
        self.commit("bind actions")
        self.git("push", "-q", "origin", "HEAD:main")
        self.sh("git", "-C", str(self.ci), "pull", "-q", "origin", "main")
        self.base = self.git("rev-parse", "HEAD")
        self.write(".github/workflows/ci.yml", "jobs: {tests: {steps: [{run: 'true'}]}}\n")
        head = self.push_pr()
        self.checks(head, run(10, head, "success", app=GITHUB_ACTIONS_APP_ID))
        result = self.evaluate()
        self.assertEqual(self.obligation(result, "unit").status, "pending")
        self.assertIn("edits workflow definitions", " ".join(result.notes["unit"]))

    # ------------------------------------------------------------------ trust boundary

    def test_candidate_cannot_weaken_policy_or_config_and_is_never_checked_out(self):
        weakened = {**POLICY, "rules": []}
        self.write(".phactory/policy.json", json.dumps(weakened))
        self.write(".phactory/github.json", json.dumps({"version": 1, "mode": "advisory", "checks": []}))
        marker = self.tmp / "executed"
        self.write(".phactory/runtime/phactory/core.py", f"open({str(marker)!r}, 'w').write('x')\n")
        self.write("src/engine.py", "VALUE = 2\n")
        head = self.push_pr()
        before = self.sh("git", "-C", str(self.ci), "rev-parse", "HEAD")
        result = self.evaluate()
        self.assertEqual(result.mode, "enforce")
        self.assertEqual(self.obligation(result, "unit").status, "pending")
        self.assertEqual(result.decision.merge_status, "pending")
        self.assertFalse(marker.exists())
        self.assertEqual(self.sh("git", "-C", str(self.ci), "rev-parse", "HEAD"), before)
        self.assertEqual(self.sh("git", "-C", str(self.ci), "status", "--porcelain"), "")
        self.assertFalse((self.ci / "src/engine.py").read_text().endswith("2\n"))
        self.assertEqual(result.decision.head, head)

    def test_config_contract_is_strict(self):
        bad = [
            {"version": 1, "checks": [{"rule_id": "unit", "app_id": CI_APP, "check_name": GATE_CHECK_NAME}]},
            {"version": 1, "checks": [{"rule_id": "unit", "app_id": "4242", "check_name": "tests"}]},
            {"version": 1, "mode": "strict"},
            {"version": 1, "mode": "enforce", "extra": True},
            *({"version": 1, "refresh_workflows": names} for names in (
                "CI", [""], [" CI"], ["CI\n"], ["C\u2028I"], ["${{ github.actor }}"], ["CI*"], ["!CI"], ["Phactory"],
                [REVIEW_NOTICE_NAME], ["CI", "ci"], [1])),
        ]
        for data in bad:
            with self.subTest(data=data), self.assertRaises(ValueError):
                GitHubConfig.model_validate(data)
        # A refresh workflow only requests recalculation; it never makes that workflow's checks evidence.
        config = GitHubConfig.model_validate({"version": 1, "refresh_workflows": ["CI", "Lint & type-check"]})
        self.assertEqual(config.refresh_workflows, ["CI", "Lint & type-check"])
        self.assertEqual(config.checks, [])
        self.assertFalse(config.watches(CI_APP, "CI"))
        for data, message in (
            ({"version": 1, "mode": "enforce", "checks": [{"rule_id": "nope", "app_id": 1, "check_name": "x"}]},
             "unknown rule"),
            ({"version": 1, "mode": "enforce", "checks": [{"rule_id": "ui-review", "app_id": 1, "check_name": "x"}]},
             "kind 'review'"),
        ):
            with self.subTest(message=message):
                self.write(".phactory/github.json", json.dumps(data))
                self.commit("config")
                self.git("push", "-q", "-f", "origin", "HEAD:main")
                self.write("src/engine.py", f"VALUE = {message!r}\n")
                self.commit("candidate")
                self.push_pr()
                result = evaluate_pull_request(self.ci, self.client, 7)
                self.assertIn(message, result.error)
                self.assertEqual(self.payload(result)["conclusion"], "failure")

    def test_refresh_workflows_on_the_base_do_not_change_evidence(self):
        self.update_base(config={**CONFIG, "refresh_workflows": ["CI", "tests"]})
        self.write("src/engine.py", "VALUE = 2\n")
        head = self.push_pr()
        # Only the declared binding counts; a check from a refresh workflow, or named like one, is not evidence.
        self.checks(head, run(10, head, "success", app=GITHUB_ACTIONS_APP_ID, name="tests"),
                    run(11, head, "success", name="CI"))
        result = self.evaluate()
        self.assertEqual(self.obligation(result, "unit").status, "pending")
        self.checks(head, run(12, head, "success"))
        self.assertEqual(self.obligation(self.evaluate(), "unit").status, "passed")

    def test_missing_config_means_advisory_without_check_sources(self):
        self.git("rm", "-q", ".phactory/github.json")
        self.commit("no config")
        self.git("push", "-q", "origin", "HEAD:main")
        self.write("src/engine.py", "VALUE = 2\n")
        head = self.push_pr()
        self.checks(head, run(10, head, "success"))
        result = self.evaluate()
        self.assertEqual(result.mode, "advisory")
        self.assertEqual(self.obligation(result, "unit").status, "pending")
        self.assertIn("No trusted check source", " ".join(result.notes["unit"]))
        self.assertEqual(self.payload(result)["conclusion"], "neutral")

    def test_unreadable_pr_publishes_failure_on_the_event_head(self):
        self.write("src/engine.py", "VALUE = 2\n")
        head = self.push_pr()
        del self.api.routes["/pulls/7"]
        event = self.event(action="synchronize",
                           pull_request={"number": 7, "head": {"sha": head, "repo": {"full_name": REPO}}})
        _trigger, [result], [payload] = gate(self.ci, "pull_request_target", event, self.client, github_ref=MAIN)
        self.assertIn("404", result.error)
        self.assertEqual((payload["head_sha"], payload["conclusion"]), (head, "failure"))

    def test_api_failure_is_an_error_never_a_pass(self):
        self.write("src/engine.py", "VALUE = 2\n")
        head = self.push_pr()
        del self.api.routes[f"/commits/{head}/check-runs"]
        result = evaluate_pull_request(self.ci, self.client, 7)
        self.assertIn("404", result.error)
        self.assertEqual(self.payload(result)["conclusion"], "failure")
        with self.assertRaises(GateError):
            self.client.get("/../../orgs/acme")
        with self.assertRaises(GateError):
            GitHubClient("acme/widgets/../x", "t")

    # ------------------------------------------------------------------ triggers

    def event(self, **extra):
        return {"repository": {"full_name": REPO, "default_branch": "main"}, **extra}

    def test_triggers_resolve_to_prs_and_only_default_branch_definitions_publish(self):
        self.write("src/engine.py", "VALUE = 2\n")
        head = self.push_pr()
        self.api.set("/pulls", [{"number": 7, "head": {"sha": head}}, {"number": 8, "head": {"sha": self.base}}])
        config = GitHubConfig.model_validate(CONFIG)
        pr = {"number": 7, "head": {"sha": head, "repo": {"full_name": REPO}}}
        fork = {"number": 7, "head": {"sha": head, "repo": {"full_name": "someone/widgets"}}}
        notice = {"name": REVIEW_NOTICE_NAME, "event": "pull_request_review", "head_sha": head}
        cases = [
            ("pull_request_target", MAIN, self.event(action="synchronize", pull_request=fork), [7], True),
            ("pull_request_target", "refs/heads/release", self.event(action="opened", pull_request=pr), [7], False),
            ("workflow_run", MAIN, self.event(workflow_run=notice), [7], True),
            ("workflow_dispatch", MAIN, self.event(inputs={"pull_request": "7"}), [7], True),
            ("workflow_dispatch", "refs/heads/feature", self.event(inputs={"pull_request": "7"}), [7], False),
            ("check_run", MAIN, self.event(check_run={"name": "tests", "app": {"id": CI_APP}, "head_sha": head}),
             [7], True),
            ("check_run", MAIN, self.event(check_run={"name": "lint", "app": {"id": CI_APP}, "head_sha": head}),
             [], True),
            ("check_run", MAIN, self.event(check_run={"name": GATE_CHECK_NAME, "app": {"id": GITHUB_ACTIONS_APP_ID},
                                                      "head_sha": head}), [], True),
            # Review events run the PR's copy of a workflow (refs/pull/N/merge): evaluate, never publish.
            ("pull_request_review", "refs/pull/7/merge", self.event(action="submitted", pull_request=pr), [7], False),
            ("pull_request_review", MAIN, self.event(action="submitted", pull_request=pr), [7], False),
        ]
        for name, ref, event, numbers, can_publish in cases:
            with self.subTest(event=name, ref=ref, numbers=numbers):
                trigger = resolve_trigger(name, event, self.client, config, github_ref=ref)
                self.assertEqual(trigger.numbers, numbers)
                self.assertEqual(trigger.can_publish, can_publish, trigger.untrusted)
        with self.assertRaises(GateError):
            resolve_trigger("pull_request_target", {"repository": {"full_name": "evil/widgets", "default_branch": "main"},
                                                    "pull_request": pr}, self.client, config, github_ref=MAIN)
        with self.assertRaises(GateError):  # no default branch named: nothing to compare the ref with
            resolve_trigger("workflow_dispatch", {"repository": {"full_name": REPO}, "inputs": {"pull_request": "7"}},
                            self.client, config, github_ref=MAIN)
        with self.assertRaises(GateError):
            resolve_trigger("workflow_dispatch", self.event(inputs={"pull_request": "7; rm"}), self.client, config,
                            github_ref=MAIN)
        with self.assertRaises(GateError):
            resolve_trigger("push", self.event(), self.client, config, github_ref=MAIN)

    def test_review_event_or_untrusted_ref_evaluates_but_never_publishes(self):
        self.write("ui/app.ts", "export const app = 2\n")
        head = self.push_pr()
        self.reviews(self.approval(1, "OctoLogin", head, 1, "ui-review"))
        pr = {"number": 7, "head": {"sha": head, "repo": {"full_name": REPO}}}
        for name, ref, event in (
            ("pull_request_review", "refs/pull/7/merge", self.event(action="submitted", pull_request=pr)),
            ("workflow_dispatch", "refs/heads/feature", self.event(inputs={"pull_request": "7"})),
        ):
            with self.subTest(event=name):
                trigger, [result], payloads = gate(self.ci, name, event, self.client, github_ref=ref)
                self.assertEqual(payloads, [])
                self.assertEqual(result.decision.merge_status, "ready")
                self.assertIn("Check not updated", github.render(result, trigger))
        # The same approval reaches the check through the notice workflow's workflow_run.
        event = self.event(workflow_run={"name": REVIEW_NOTICE_NAME, "event": "pull_request_review", "head_sha": head})
        self.api.set("/pulls", [{"number": 7, "head": {"sha": head}}])
        _, _, [payload] = gate(self.ci, "workflow_run", event, self.client, github_ref=MAIN)
        self.assertEqual((payload["head_sha"], payload["conclusion"]), (head, "success"))

    def test_superseded_head_and_other_base_branches_are_left_to_their_own_run(self):
        self.write("src/engine.py", "VALUE = 2\n")
        old = self.push_pr()
        self.write("src/engine.py", "VALUE = 3\n")
        new = self.push_pr()
        stale = self.event(action="synchronize", pull_request={"number": 7, "head": {"sha": old}})
        _, [result], payloads = gate(self.ci, "pull_request_target", stale, self.client, github_ref=MAIN)
        self.assertEqual(payloads, [])
        self.assertIsNone(result.decision)
        self.assertIn(f"moved from `{old[:12]}` to `{new[:12]}`", result.not_published)
        pr = self.client.get("/pulls/7")
        pr["base"]["ref"] = "release"
        self.api.set("/pulls/7", pr)
        current = self.event(action="edited", pull_request={"number": 7, "head": {"sha": new}})
        _, [result], payloads = gate(self.ci, "pull_request_target", current, self.client, github_ref=MAIN)
        self.assertEqual(payloads, [])
        self.assertIn("only pull requests into the default branch `main`", result.not_published)

    def test_main_writes_summary_and_check_run_payload(self):
        self.write("ui/app.ts", "export const app = 2\n")
        self.commit("ui")
        head = self.push_pr()
        self.reviews(self.approval(1, "OctoLogin", head, 1, "ui-review"))
        event_path, output, summary = self.tmp / "event.json", self.tmp / "out", self.tmp / "summary"
        event_path.write_text(json.dumps(self.event(action="synchronize", number=7,
                                                    pull_request={"number": 7, "head": {"repo": {"full_name": REPO}}})))
        env = {"GITHUB_REPOSITORY": REPO, "GITHUB_TOKEN": "test-token", "GITHUB_EVENT_NAME": "pull_request_target",
               "GITHUB_REF": MAIN,
               "GITHUB_EVENT_PATH": str(event_path), "GITHUB_OUTPUT": str(output),
               "GITHUB_STEP_SUMMARY": str(summary), "GITHUB_RUN_ID": "99"}
        with mock.patch.dict(os.environ, env), mock.patch.object(github, "urllib_transport", self.api), \
                contextlib.redirect_stdout(io.StringIO()) as stdout:
            self.assertEqual(github.main(["gate", "--root", str(self.ci)]), 0)
        self.assertIn("merge ready", stdout.getvalue())
        match = re.fullmatch(r"check_runs<<(phactory_[0-9a-f]{32})\n(.*)\n\1\n", output.read_text(), re.DOTALL)
        [payload] = json.loads(match.group(2))
        self.assertEqual((payload["head_sha"], payload["conclusion"]), (head, "success"))
        self.assertEqual(payload["details_url"], f"https://github.com/{REPO}/actions/runs/99")
        self.assertIn("**Merge: ready**", summary.read_text())


class WorkflowTemplate(unittest.TestCase):
    """The asset is static YAML; check the properties the trust model depends on."""

    text = (ROOT / "phactory/assets/github-gate.yml").read_text()

    def triggers(self):
        return re.findall(r"^  ([a-z_]+):$", self.text.split("\npermissions:")[0].split("\non:\n")[1], re.MULTILINE)

    def test_runs_default_branch_code_and_never_the_candidate(self):
        self.assertEqual(self.triggers(), ["pull_request_target", "workflow_run", "check_run", "workflow_dispatch"])
        self.assertIn(f'workflows: ["{REVIEW_NOTICE_NAME}"]', self.text)
        self.assertIn("ref: ${{ github.event.repository.default_branch }}", self.text)
        jobs = self.text.split("\njobs:\n")[1]
        self.assertNotIn("head.sha", jobs)
        self.assertNotIn("head.ref", self.text)
        self.assertIn("PYTHONPATH: .phactory/runtime", self.text)
        self.assertIn("-P -s -m phactory.github gate", self.text)

    def test_only_trusted_events_on_the_default_branch_reach_the_publisher(self):
        condition = self.text.split("\n  publish:\n")[1].split("runs-on:")[0]
        self.assertIn("""contains(fromJSON('["pull_request_target","workflow_run","check_run","workflow_dispatch"]'), """
                      "github.event_name)", condition)
        self.assertIn("github.ref == format('refs/heads/{0}', github.event.repository.default_branch)", condition)
        self.assertEqual(github.TRUSTED_EVENTS, ("pull_request_target", "workflow_run", "check_run", "workflow_dispatch"))

    def test_results_for_one_head_are_serialized(self):
        [group] = re.findall(r"^  group: (.*)$", self.text, re.MULTILINE)
        for source in ("pull_request.head.sha", "check_run.head_sha", "workflow_run.head_sha"):
            self.assertIn(source, group)
        self.assertIn("cancel-in-progress: false", self.text)

    def test_review_notice_has_no_permissions_and_reads_nothing(self):
        notice = REVIEW_NOTICE_WORKFLOW
        self.assertIn(f"name: {REVIEW_NOTICE_NAME}\n", notice)
        self.assertRegex(notice, r"\non:\n  pull_request_review:\n    types: \[submitted, dismissed\]\n")
        self.assertIn("\npermissions: {}\n", notice)
        self.assertNotIn("${{", notice)
        self.assertNotIn("uses:", notice)
        self.assertEqual(re.findall(r"^\s+- name: .*\n\s+run: (.*)$", notice, re.MULTILINE), ["'true'"])

    def test_permissions_are_read_only_except_one_named_check(self):
        self.assertIn("\npermissions: {}\n", self.text)
        evaluate, publish = self.text.split("\n  publish:\n")
        self.assertNotIn("write", evaluate.split("jobs:")[1])
        self.assertEqual(re.findall(r"^\s+([a-z-]+): write$", publish, re.MULTILINE), ["checks"])
        self.assertIn('"repos/$REPOSITORY/check-runs"', publish)
        self.assertNotIn("${{", publish.split("run: |")[1])  # values reach the shell only via env

    def test_publish_step_posts_each_payload_to_the_named_check_endpoint(self):
        script = textwrap.dedent(self.text.split("\n  publish:\n")[1].split("run: |\n")[1])
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp = Path(tmp_dir)
            log = tmp / "gh.log"
            (tmp / "gh").write_text(f'#!/bin/bash\necho "$*" >> {log}\ncat >> {log}\n')
            (tmp / "gh").chmod(0o755)
            payloads = [{"name": GATE_CHECK_NAME, "head_sha": "a" * 40, "output": {"summary": "x | `$(id)`"}},
                        {"name": GATE_CHECK_NAME, "head_sha": "b" * 40}]
            env = {**os.environ, "PATH": f"{tmp}:{os.environ['PATH']}", "RUNNER_TEMP": str(tmp),
                   "PAYLOADS": json.dumps(payloads), "REPOSITORY": REPO, "GH_TOKEN": "t"}
            subprocess.run(["bash", "-eo", "pipefail", "-c", script], env=env, check=True)
            calls = log.read_text().strip().split("\n")
        self.assertEqual(calls[0::2], [f"api --method POST repos/{REPO}/check-runs --input -"] * 2)
        self.assertEqual([json.loads(c) for c in calls[1::2]], payloads)


if __name__ == "__main__":
    unittest.main()
