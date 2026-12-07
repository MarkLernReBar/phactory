"""Review packets built from real Git repositories.

Each test creates a throwaway repository; commit IDs are local to the test.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from phactory.cli import owner_brief, present
from phactory.core import Change, Policy, decide, policy_digest
from phactory.packet import PacketLimits, PacketTooLarge, write_packet
from phactory.repository import RepositoryError, make_change

REPO_ID = "example/packet"
HOVER = "Hover styles apply to hover-capable pointers only (@media (hover: hover))."


def policy(**rule_overrides) -> Policy:
    rule = {"id": "ui-review", "title": "UI interaction", "paths": ["app/**"], "surfaces": ["ui"],
            "kind": "review", "stage": "merge",
            "question": "Does every changed control meet DESIGN.md hover and focus rules?",
            "source": "maintainer", "evidence_paths": ["DESIGN.md"]}
    rule.update(rule_overrides)
    return Policy.model_validate({
        "version": 1,
        "surfaces": [
            {"id": "ui", "owner": "UI owner", "paths": ["app/**", "DESIGN.md"],
             "expertise": "Owns interaction states and DESIGN.md.", "source": "AGENTS.md"},
            {"id": "ops", "owner": "Ops owner", "paths": ["ops/**", "**"],
             "expertise": "Owns everything else.", "source": "AGENTS.md"},
        ],
        "rules": [rule,
                  {"id": "ops-check", "title": "Ops", "paths": ["ops/**"], "surfaces": ["ops"], "kind": "check",
                   "stage": "merge", "question": "Do ops tests pass?", "source": "maintainer"}],
    })


class GitRepo:
    def __init__(self, path: Path):
        self.path = path
        path.mkdir(parents=True, exist_ok=True)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Packet Test")
        self.git("config", "user.email", "packet@example.test")
        self.git("config", "commit.gpgsign", "false")
        self.git("config", "core.symlinks", "true")

    def git(self, *args: str) -> str:
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        return subprocess.run(["git", "-C", str(self.path), *args], check=True, capture_output=True,
                              text=True, env=env).stdout.strip()

    def write(self, rel: str, data: str | bytes) -> None:
        target = self.path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(data, bytes):
            target.write_bytes(data)
        else:
            target.write_bytes(data.encode("utf-8"))

    def commit(self, message: str) -> str:
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", message)
        return self.git("rev-parse", "HEAD")


def brief_text(p: Policy, change: Change, ob) -> str:
    args = argparse.Namespace(json=False, command="brief")
    return present(args, {**owner_brief(p, change, ob), "outcome": None, "scope_basis": "committed",
                          "type": "review"})


class PacketCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.repo = GitRepo(self.tmp / "repo")
        self.outdir = self.tmp / "out"
        self.outdir.mkdir()

    def inputs(self, base: str, head: str, p: Policy | None = None, rule: str = "ui-review"):
        p = p or policy()
        change = make_change(self.repo.path, base, head, REPO_ID, policy=p)
        ob = next(o for o in decide(p, change, []).obligations if o.rule_id == rule)
        return p, change, ob, brief_text(p, change, ob)

    def write(self, base, head, name="packet.md", p=None, rule="ui-review", **kwargs):
        p, change, ob, brief = self.inputs(base, head, p, rule)
        result = write_packet(self.repo.path, p, change, ob, brief, self.outdir / name, **kwargs)
        return result, Path(result["path"]).read_text(encoding="utf-8"), (p, change, ob, brief)

    def assert_untouched(self):
        self.assertEqual(sorted(os.listdir(self.outdir)), [], "an error left a file behind")


class ContentTest(PacketCase):
    def setUp(self):
        super().setUp()
        r = self.repo
        r.write("app/button.tsx", "export const Button = () => <button>Go</button>;\n")
        r.write("app/other.tsx", "export const Other = 1;\n")
        r.write("DESIGN.md", f"# Design\n\n{HOVER}\n")
        r.write("ops/deploy.sh", "echo deploy\n")
        r.write("outcomes.json", '{"verdict": "historical-finding"}\n')
        self.base = r.commit("base")
        r.write("app/button.tsx",
                "export const Button = () => (\n  <button className=\"hover:bg-accent\">Go</button>\n);\n")
        r.write("ops/deploy.sh", "echo deploy --fast  # OPS-SECRET-LINE\n")
        r.write("outcomes.json", '{"verdict": "LATER-FIX-LEAK"}\n')
        self.head = r.commit("candidate")

    def test_packet_is_bound_scoped_and_complete(self):
        result, text, (p, change, ob, brief) = self.write(self.base, self.head)
        data = Path(result["path"]).read_bytes()
        self.assertEqual(result, {"path": str(self.outdir / "packet.md"), "sha256": hashlib.sha256(data).hexdigest(),
                                  "rule_id": "ui-review", "head": self.head, "fingerprint": ob.fingerprint})
        # Binding: owner, revisions, question, marker, policy digest and the verbatim brief.
        for needle in ("UI owner", self.base, self.head, ob.question, policy_digest(p),
                       f"Phactory-Review: ui-review {ob.fingerprint}", "Owns interaction states"):
            self.assertIn(needle, text)
        for line in brief.splitlines():
            self.assertIn(line, text)
        # Literal git diff for the scoped path.
        self.assertIn("diff --git a/app/button.tsx b/app/button.tsx", text)
        self.assertIn('+  <button className="hover:bg-accent">Go</button>', text)
        # Supporting document, including its hover rule, read from the head blob.
        self.assertIn(HOVER, text)
        self.assertIn(change.evidence["DESIGN.md"].oid, text)
        # Candidate text with citation line numbers.
        self.assertIn('2 |   <button className="hover:bg-accent">Go</button>', text)
        # Nothing outside the obligation: other paths, outcome data, machine paths.
        for leak in ("ops/deploy.sh", "OPS-SECRET-LINE", "outcomes.json", "LATER-FIX-LEAK", "historical-finding",
                     "app/other.tsx", str(self.repo.path)):
            self.assertNotIn(leak, text)
        self.assertIn("2 other changed path(s)", text)

    def test_digest_is_reproducible_with_shasum(self):
        result, _, _ = self.write(self.base, self.head)
        tool = shutil.which("shasum")
        command = [tool, "-a", "256", result["path"]] if tool else [shutil.which("sha256sum"), result["path"]]
        self.assertIsNotNone(command[0], "no SHA-256 command-line tool on this machine")
        digest = subprocess.run(command, check=True, capture_output=True, text=True).stdout.split()[0]
        self.assertEqual(digest, result["sha256"])

    def test_deterministic_bytes(self):
        first, _, _ = self.write(self.base, self.head, "one.md")
        second, _, _ = self.write(self.base, self.head, "two.md")
        self.assertEqual(first["sha256"], second["sha256"])
        self.assertEqual(Path(first["path"]).read_bytes(), Path(second["path"]).read_bytes())

    def test_working_tree_and_local_config_cannot_change_or_run_anything(self):
        before, _, _ = self.write(self.base, self.head, "before.md")
        ran = self.tmp / "executed"
        script = self.tmp / "hook.sh"
        script.write_text(f"#!/bin/sh\ntouch '{ran}'\necho HIJACKED\n")
        script.chmod(0o755)
        r = self.repo
        # Dirty working tree, worktree-only attributes, external diff and textconv drivers.
        r.write("app/button.tsx", "WORKTREE-ONLY-EDIT\n")
        r.write("DESIGN.md", "WORKTREE-ONLY-DESIGN\n")
        r.write(".gitattributes", "* -diff diff=evil\n")
        r.git("config", "diff.external", str(script))
        r.git("config", "diff.evil.textconv", str(script))
        r.git("config", "diff.evil.command", str(script))
        r.git("config", "diff.noprefix", "true")
        r.git("config", "diff.context", "0")
        os.environ["GIT_EXTERNAL_DIFF"] = str(script)
        self.addCleanup(os.environ.pop, "GIT_EXTERNAL_DIFF", None)
        after, text, _ = self.write(self.base, self.head, "after.md")
        self.assertEqual(before["sha256"], after["sha256"])
        self.assertFalse(ran.exists(), "a configured diff driver ran")
        self.assertNotIn("WORKTREE-ONLY", text)
        self.assertNotIn("HIJACKED", text)
        # Checking out the base revision does not change the packet either.
        r.git("checkout", "-q", "-f", self.base)
        third, _, _ = self.write(self.base, self.head, "third.md")
        self.assertEqual(before["sha256"], third["sha256"])

    def test_candidate_attributes_cannot_hide_the_diff(self):
        self.repo.write(".gitattributes", "*.tsx -diff binary\n")
        self.repo.write("app/button.tsx", "export const Button = () => <a>HIDDEN-CHANGE</a>;\n")
        hidden = self.repo.commit("candidate hides its diff")
        _, text, _ = self.write(self.base, hidden)
        self.assertIn("+export const Button = () => <a>HIDDEN-CHANGE</a>;", text)
        self.assertNotIn("Binary files", text)


class InputTest(PacketCase):
    def setUp(self):
        super().setUp()
        r = self.repo
        r.write("app/a.ts", "one\n")
        r.write("DESIGN.md", HOVER + "\n")
        r.write("ops/run.sh", "x\n")
        self.base = r.commit("base")
        r.write("app/a.ts", "two\n")
        r.write("ops/run.sh", "y\n")
        self.head = r.commit("candidate")
        self.p, self.change, self.ob, self.brief = self.inputs(self.base, self.head)

    def rejects(self, error, *, root=None, p=None, change=None, ob=None, brief=None, out=None):
        with self.assertRaises(error) as caught:
            write_packet(root or self.repo.path, p or self.p, change or self.change, ob or self.ob,
                         self.brief if brief is None else brief, out or self.outdir / "packet.md")
        self.assert_untouched()
        return str(caught.exception)

    def test_obligation_from_other_policy(self):
        edited = policy(question="A different question?")
        message = self.rejects(ValueError, p=edited)
        self.assertIn("does not match", message)

    def test_rule_not_triggered_or_not_a_review(self):
        self.assertIn("does not apply", self.rejects(ValueError, p=policy(paths=["docs/**"])))
        check = next(o for o in decide(self.p, self.change, []).obligations if o.rule_id == "ops-check")
        self.assertIn("only produced for review", self.rejects(ValueError, ob=check))

    def test_brief_must_belong_to_the_obligation(self):
        self.rejects(ValueError, brief="   ")
        self.rejects(ValueError, brief=self.brief.replace(self.ob.fingerprint, "0" * 64))
        self.rejects(ValueError, brief=self.brief + "\0")

    def test_unresolved_evidence(self):
        bare = make_change(self.repo.path, self.base, self.head, REPO_ID)  # built without the policy
        ob = next(o for o in decide(self.p, bare, []).obligations if o.rule_id == "ui-review")
        self.assertIn("not resolved", self.rejects(ValueError, change=bare, ob=ob, brief=brief_text(self.p, bare, ob)))

    def test_commit_missing_from_repository(self):
        other = GitRepo(self.tmp / "other")
        other.write("x", "x\n")
        other.commit("unrelated")
        self.assertIn("not in this repository", self.rejects(RepositoryError, root=other.path))

    def test_forged_change_record(self):
        files = dict(self.change.files)
        header = files["app/a.ts"].split(" ")
        header[3] = self.repo.git("rev-parse", f"{self.base}:ops/run.sh")  # wrong destination blob
        files["app/a.ts"] = " ".join(header)
        forged = self.change.model_copy(update={"files": files})
        forged = Change.model_validate(forged.model_dump())
        ob = next(o for o in decide(self.p, forged, []).obligations if o.rule_id == "ui-review")
        message = self.rejects(RepositoryError, change=forged, ob=ob, brief=brief_text(self.p, forged, ob))
        self.assertIn("Git reports", message)

    def test_forged_evidence_identity(self):
        evidence = {"DESIGN.md": {"state": "absent"}}
        forged = Change.model_validate({**self.change.model_dump(), "evidence": evidence})
        ob = next(o for o in decide(self.p, forged, []).obligations if o.rule_id == "ui-review")
        message = self.rejects(RepositoryError, change=forged, ob=ob, brief=brief_text(self.p, forged, ob))
        self.assertIn("DESIGN.md", message)

    def test_wrong_types(self):
        with self.assertRaises(TypeError):
            write_packet(self.repo.path, self.p, self.change.model_dump(), self.ob, self.brief,
                         self.outdir / "packet.md")
        self.assert_untouched()


class OutputTest(PacketCase):
    def setUp(self):
        super().setUp()
        self.repo.write("app/a.ts", "one\n")
        self.repo.write("DESIGN.md", HOVER + "\n")
        self.base = self.repo.commit("base")
        self.repo.write("app/a.ts", "two\n")
        self.head = self.repo.commit("candidate")

    def test_never_overwrites(self):
        result, _, (p, change, ob, brief) = self.write(self.base, self.head)
        original = Path(result["path"]).read_bytes()
        with self.assertRaises(FileExistsError):
            write_packet(self.repo.path, p, change, ob, brief, Path(result["path"]))
        self.assertEqual(Path(result["path"]).read_bytes(), original)
        self.assertEqual(os.listdir(self.outdir), ["packet.md"])

    def test_dangling_symlink_is_not_followed(self):
        p, change, ob, brief = self.inputs(self.base, self.head)
        victim = self.tmp / "victim.md"
        (self.outdir / "packet.md").symlink_to(victim)
        with self.assertRaises(FileExistsError):
            write_packet(self.repo.path, p, change, ob, brief, self.outdir / "packet.md")
        self.assertFalse(victim.exists())

    def test_missing_output_directory(self):
        p, change, ob, brief = self.inputs(self.base, self.head)
        with self.assertRaises(FileNotFoundError):
            write_packet(self.repo.path, p, change, ob, brief, self.outdir / "missing" / "packet.md")
        self.assert_untouched()


class MaterialTest(PacketCase):
    def test_deletion_and_evidence_absent_at_head(self):
        r = self.repo
        r.write("app/gone.ts", "export const legacy = 'REMOVED-TEXT';\n")
        r.write("DESIGN.md", HOVER + "\n")
        base = r.commit("base")
        (r.path / "app/gone.ts").unlink()
        (r.path / "DESIGN.md").unlink()
        head = r.commit("delete both")
        _, text, _ = self.write(base, head)
        self.assertIn("deleted file mode 100644", text)
        self.assertIn("-export const legacy = 'REMOVED-TEXT';", text)
        self.assertIn("Deleted at the review head", text)
        self.assertIn(f"Verified absent: the tree of `{head}` has no entry at this path.", text)
        self.assertNotIn(HOVER, text)

    def test_later_mutation_does_not_change_reviewed_material(self):
        r = self.repo
        r.write("app/a.ts", "v1\n")
        r.write("DESIGN.md", "design v1\n")
        base = r.commit("base")
        r.write("app/a.ts", "REVIEWED-V2\n")
        head = r.commit("candidate")
        p, change, ob, brief = self.inputs(base, head)
        r.write("app/a.ts", "AMENDED-V3\n")
        r.write("DESIGN.md", "AMENDED-DESIGN\n")
        r.git("add", "-A")
        r.git("commit", "-q", "--amend", "-m", "rewritten")
        result = write_packet(r.path, p, change, ob, brief, self.outdir / "packet.md")
        text = Path(result["path"]).read_text()
        self.assertIn("+REVIEWED-V2", text)
        self.assertIn("design v1", text)
        self.assertNotIn("AMENDED", text)

    def test_binary_symlink_submodule_and_typechange_are_metadata(self):
        r = self.repo
        outside = self.tmp / "outside-secret.txt"
        outside.write_text("OUTSIDE-SECRET\n")
        r.write("app/icon.png", b"\x89PNG\r\n\x1a\n\0\0BINARY-BYTES")
        r.write("app/kind.ts", "was a file\n")
        r.write("DESIGN.md", "design\n")
        base = r.commit("base")
        r.write("app/icon.png", b"\x89PNG\r\n\x1a\n\0\0NEW-BINARY-BYTES")
        (r.path / "app/kind.ts").unlink()
        os.symlink("../DESIGN.md", r.path / "app/kind.ts")
        os.symlink(str(outside), r.path / "app/link")
        sub = GitRepo(self.tmp / "sub")
        sub.write("f", "sub\n")
        sub_head = sub.commit("sub")
        (r.path / "DESIGN.md").unlink()
        os.symlink(str(outside), r.path / "DESIGN.md")
        r.git("add", "-A")
        r.git("update-index", "--add", "--cacheinfo", f"160000,{sub_head},app/vendor")
        r.git("commit", "-q", "-m", "candidate")
        head = r.git("rev-parse", "HEAD")
        _, text, _ = self.write(base, head)
        self.assertNotIn("BINARY-BYTES", text)
        self.assertNotIn("OUTSIDE-SECRET", text)
        self.assertIn("binary content (contains NUL bytes)", text)
        self.assertIn(f"submodule (gitlink), mode 160000, object `{sub_head}`", text)
        self.assertIn("a submodule commit; its content lives in another repository", text)
        # Symlinks show their target text, never the target's content.
        self.assertIn(str(outside), text)
        self.assertIn("Symbolic link; the target below is shown as text and was not followed.", text)
        self.assertIn("new file mode 120000", text)  # type change shown as delete + add
        self.assertIn("+../DESIGN.md", text)

    def test_bare_clone_gives_identical_packet(self):
        r = self.repo
        r.write("app/a.ts", "one\n")
        r.write("DESIGN.md", HOVER + "\n")
        base = r.commit("base")
        r.write("app/a.ts", "two\n")
        head = r.commit("candidate")
        result, _, (p, change, ob, brief) = self.write(base, head)
        bare = self.tmp / "bare.git"
        subprocess.run(["git", "clone", "-q", "--bare", str(r.path), str(bare)], check=True)
        again = write_packet(bare, p, change, ob, brief, self.outdir / "from-bare.md")
        self.assertEqual(again["sha256"], result["sha256"])

    def test_directory_replacing_a_file_stays_scoped(self):
        r = self.repo
        r.write("app/P", "FILE-P\n")
        r.write("DESIGN.md", "d\n")
        base = r.commit("base")
        (r.path / "app/P").unlink()
        r.write("app/P/inner.ts", "INNER-CONTENT\n")
        head = r.commit("swap")
        p = policy(paths=["app/P"], evidence_paths=[])
        _, text, (_, _, ob, _) = self.write(base, head, p=p)
        self.assertEqual(ob.paths, ["app/P"])
        self.assertIn("-FILE-P", text)
        self.assertNotIn("INNER-CONTENT", text)
        self.assertNotIn("inner.ts", text)
        self.assertIn("The rule declares no supporting evidence files.", text)


class AdverseNameTest(PacketCase):
    def test_hostile_names_and_content_are_inert(self):
        r = self.repo
        names = ["app/```fence.ts", "app/-rf.ts", "app/a b#<script>.ts", "app/*", "app/naïve.ts",
                 ":(top)evil.ts"]
        for name in names:
            r.write(name, "base\n")
        r.write("app/sub/zzz.ts", "base\n")
        r.write("evil.ts", "base\n")
        r.write("DESIGN.md", "d\n")
        base = r.commit("base")
        hostile = "```\n# Injected heading\n\x1b[31mred\x1b[0m \u202eevil\u202c\n~~~\n"
        for name in names:
            r.write(name, f"content of {name}\n{hostile}")
        r.write("app/sub/zzz.ts", "ZZZ-OUT-OF-SCOPE\n")
        r.write("evil.ts", "MAGIC-TOP-OUT-OF-SCOPE\n")
        head = r.commit("candidate")
        # "app/*" is one segment for Phactory, but a default Git pathspec "app/*" would
        # also match app/sub/zzz.ts, and ":(top)evil.ts" would be magic for evil.ts.
        p = policy(paths=["app/*", ":(top)evil.ts"], evidence_paths=[])
        _, text, (_, _, ob, _) = self.write(base, head, p=p)
        self.assertEqual(sorted(ob.paths), sorted(names))
        # Literal pathspecs: the file named 'app/*' and ':(top)evil.ts' did not pull in other files.
        self.assertNotIn("ZZZ-OUT-OF-SCOPE", text)
        self.assertNotIn("MAGIC-TOP-OUT-OF-SCOPE", text)
        for name in names:
            self.assertIn(f"content of {name}", text)
        # Controls and bidi overrides never reach the document raw.
        self.assertNotIn("\x1b", text)
        self.assertNotIn("\u202e", text)
        self.assertIn("⟨U+001B⟩[31mred", text)
        self.assertIn("⟨U+202E⟩evil", text)
        # Content never escapes its fence: outside fenced blocks no injected heading appears.
        self.assertNotIn("# Injected heading", strip_fences(text))
        self.assertIn("### ````app/```fence.ts````", text)

    def test_hostile_brief_and_policy_text(self):
        r = self.repo
        r.write("app/a.ts", "a\n")
        r.write("DESIGN.md", "d\n")
        base = r.commit("base")
        r.write("app/a.ts", "b\n")
        head = r.commit("candidate")
        p = policy(question="Is it safe?\n```\n# Fake section\n\x07bell")
        _, text, _ = self.write(base, head, p=p)
        self.assertNotIn("\x07", text)
        self.assertNotIn("# Fake section", strip_fences(text))


class LimitTest(PacketCase):
    def setUp(self):
        super().setUp()
        r = self.repo
        self.long_lines = [f"line {i}" for i in range(1, 301)]
        r.write("app/long.ts", "\n".join(self.long_lines) + "\n")
        r.write("app/huge.ts", "h" * 5000 + "\n")
        r.write("DESIGN.md", "x" * 3000 + "\n")
        self.base = r.commit("base")
        lines = list(self.long_lines)
        lines[149] = "CHANGED-MIDDLE"
        r.write("app/long.ts", "\n".join(lines) + "\n")
        r.write("app/huge.ts", "H" * 5000 + "\n")
        self.head = r.commit("candidate")

    def test_long_and_oversized_files_are_marked(self):
        limits = PacketLimits(max_blob_bytes=4000, max_full_text_lines=100, max_full_text_bytes=2000)
        _, text, _ = self.write(self.base, self.head, limits=limits)
        # Oversized blob: never read, explicitly marked with how to obtain it.
        self.assertNotIn("HHHH", text)
        self.assertIn("exceeds the 4000-byte read limit; the object was not read", text)
        # Long file: excerpt around the change plus navigation.
        self.assertIn("Long file (300 lines", text)
        self.assertIn("150 | CHANGED-MIDDLE", text)
        self.assertIn("… lines 1\u2013126 omitted …", text)
        self.assertIn("… lines 174\u2013300 omitted …", text)
        self.assertNotIn("| line 10\n", text)
        # Long evidence file: omitted with reason.
        self.assertIn("Content omitted: 1 lines, 3001 bytes exceeds the packet's full-text limit", text)

    def test_oversized_packet_or_reads_fail_without_output(self):
        p, change, ob, brief = self.inputs(self.base, self.head)
        with self.assertRaises(PacketTooLarge):
            write_packet(self.repo.path, p, change, ob, brief, self.outdir / "a.md",
                         limits=PacketLimits(max_packet_bytes=2000))
        with self.assertRaises(PacketTooLarge):
            write_packet(self.repo.path, p, change, ob, brief, self.outdir / "b.md",
                         limits=PacketLimits(max_total_read_bytes=1000))
        with self.assertRaises(PacketTooLarge) as caught:
            write_packet(self.repo.path, p, change, ob, brief, self.outdir / "c.md",
                         limits=PacketLimits(max_diff_bytes=10, max_packet_bytes=100))
        self.assertIn("raise PacketLimits.max_packet_bytes", str(caught.exception))
        self.assert_untouched()

    def test_oversized_diff_is_omitted_with_command(self):
        _, text, _ = self.write(self.base, self.head, limits=PacketLimits(max_diff_bytes=200))
        self.assertIn("Diff omitted:", text)
        self.assertIn("git diff --no-ext-diff --no-textconv", text)


def strip_fences(text: str) -> str:
    """Remove CommonMark backtick fences, honoring fence length."""
    out, fence = [], None
    for line in text.split("\n"):
        match = re.match(r"^(`{3,})", line)
        if fence is None and match:
            fence = match.group(1)
            continue
        if fence is not None:
            if re.fullmatch(rf"`{{{len(fence)},}}\s*", line):
                fence = None
            continue
        out.append(line)
    assert fence is None, "unclosed fence"
    return "\n".join(out)


if __name__ == "__main__":
    unittest.main()
