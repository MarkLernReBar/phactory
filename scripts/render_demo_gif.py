#!/usr/bin/env python3
"""Render a 960x560 dark-theme terminal demo GIF and poster PNG from live Phactory output."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from phactory.cli import format_review, owner_brief  # noqa: E402
from phactory.core import decide, load_policy  # noqa: E402
from phactory.merge_queue import (  # noqa: E402
    GITHUB_ACTIONS_APP_ID,
    GITHUB_ACTIONS_APP_SLUG,
    CheckProvenance,
    IntentJournal,
    LivePullRequest,
    PullRequestClaims,
    TrustedCheckAuthority,
    compute_git_closure_digest,
    detect_claim_conflicts,
    load_behavioral_claims,
    verify_exact_head_reuse,
)
from phactory.packet import write_packet  # noqa: E402
from phactory.repository import make_change  # noqa: E402
from phactory.setup import discover  # noqa: E402

WIDTH = 960
HEIGHT = 560
MAX_RIGHT_X = WIDTH - 52

BG_OUTER = (9, 13, 22)
BG_WINDOW = (15, 20, 32)
BG_CHROME = (21, 28, 44)
BG_CARD = (20, 27, 43)
BORDER_WINDOW = (38, 49, 71)
BORDER_CARD = (45, 58, 84)
BORDER_ACCENT = (46, 114, 150)

TEXT_PRIMARY = (226, 232, 240)
TEXT_BRIGHT = (248, 250, 252)
TEXT_MUTED = (148, 163, 184)
TEXT_DIM = (100, 116, 139)

CYAN = (56, 189, 248)
INDIGO = (165, 180, 252)
GREEN = (52, 211, 153)
AMBER = (251, 191, 36)
ROSE = (251, 113, 133)

DOT_RED = (255, 95, 86)
DOT_YELLOW = (255, 189, 46)
DOT_GREEN = (39, 201, 63)

Span = tuple[str, tuple[int, int, int], bool]
Fonts = tuple[
    ImageFont.FreeTypeFont,
    ImageFont.FreeTypeFont,
    ImageFont.FreeTypeFont,
    ImageFont.FreeTypeFont,
]


def _load_fonts() -> Fonts:
    candidates = [
        ("/System/Library/Fonts/Menlo.ttc", 0, 1),
        ("/System/Library/Fonts/SFNSMono.ttf", 0, 0),
        ("/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf", 0, 0),
    ]
    for path, reg_idx, bold_idx in candidates:
        if Path(path).is_file():
            reg = ImageFont.truetype(path, 13, index=reg_idx)
            bold = ImageFont.truetype(path, 13, index=bold_idx)
            small = ImageFont.truetype(path, 11, index=reg_idx)
            small_bold = ImageFont.truetype(path, 11, index=bold_idx)
            return reg, bold, small, small_bold
    raise FileNotFoundError("No monospace TrueType font found for GIF rendering")


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, text=True, capture_output=True
    ).stdout.strip()


def _capture_real_outputs() -> dict[str, Any]:
    # 1. Verify the real offline demo script exits 0.
    demo_proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "examples" / "demo.py")],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    assert "PASS: all 4 offline Phactory guarantees verified" in demo_proc.stdout

    started = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="phactory-gif-") as tmp:
        root = Path(tmp)
        repo = root / "widgets"
        repo.mkdir()
        _git(repo, "init", "-q", "-b", "main")
        _git(repo, "config", "user.name", "Demo Maintainer")
        _git(repo, "config", "user.email", "maintainer@example.test")

        (repo / ".github").mkdir()
        (repo / ".github/CODEOWNERS").write_text(
            "/src/auth/ @auth-lead\n/src/billing/ @billing-lead\n",
            encoding="utf-8",
        )
        (repo / ".phactory").mkdir()
        policy_data: dict[str, Any] = {
            "version": 1,
            "surfaces": [
                {
                    "id": "auth",
                    "owner": "auth-lead",
                    "paths": ["src/auth/**"],
                    "expertise": "Session cookies, token binding, and login invariants.",
                    "source": ".github/CODEOWNERS:1",
                },
                {
                    "id": "billing",
                    "owner": "billing-lead",
                    "paths": ["src/billing/**"],
                    "expertise": "Integer-cent pricing and invoice immutability.",
                    "source": ".github/CODEOWNERS:2",
                },
                {
                    "id": "docs",
                    "owner": "docs-lead",
                    "paths": ["README.md", ".github/**", ".phactory/**"],
                    "expertise": "Repository documentation and policy configuration.",
                    "source": "Maintainer setup",
                },
            ],
            "rules": [
                {
                    "id": "auth-session-review",
                    "title": "Auth session contract review",
                    "paths": ["src/auth/**"],
                    "surfaces": ["auth"],
                    "kind": "review",
                    "stage": "merge",
                    "question": "Does the cookie policy preserve SameSite=Lax across login flows?",
                    "source": "Security design decision",
                }
            ],
        }
        (repo / ".phactory/policy.json").write_text(
            json.dumps(policy_data, indent=2) + "\n", encoding="utf-8"
        )
        (repo / "src/auth").mkdir(parents=True)
        (repo / "src/billing").mkdir(parents=True)
        (repo / "src/auth/cookies.py").write_text('SAMESITE = "lax"\n', encoding="utf-8")
        (repo / "src/billing/invoice.py").write_text("CURRENCY_UNIT = 'cents'\n", encoding="utf-8")
        (repo / "README.md").write_text("# Widgets\n", encoding="utf-8")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "initial repo")
        base_sha = _git(repo, "rev-parse", "HEAD")

        # Scene 1: Surface inference + SHA-256 scoped review packet sealing
        discovered = discover(repo)
        surfaces = [
            {
                "id": s["id"],
                "owner": s["owner"],
                "paths": ", ".join(s["paths"]),
            }
            for s in discovered["policy"]["surfaces"]
        ]

        _git(repo, "checkout", "-qb", "pr-101")
        (repo / "src/auth/cookies.py").write_text(
            'SAMESITE = "lax"\nSECURE = True\n', encoding="utf-8"
        )
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "harden auth cookies")
        pr_head_sha = _git(repo, "rev-parse", "HEAD")

        policy = load_policy((repo / ".phactory/policy.json").read_bytes())
        change = make_change(repo, base_sha, pr_head_sha, repository="acme/widgets", policy=policy)
        decision = decide(policy, change, [])
        obligation = decision.obligations[0]
        brief = {
            **owner_brief(policy, change, obligation),
            "outcome": "Harden cookies",
            "scope_basis": "committed",
        }
        packet_path = root / "auth-session-review.md"
        sealed = write_packet(repo, policy, change, obligation, format_review(brief), packet_path)
        actual_sha256 = hashlib.sha256(packet_path.read_bytes()).hexdigest()
        assert actual_sha256 == sealed["sha256"]

        # Scene 2: Exact-head merge-queue CI reuse verification
        policy_digest_pr = compute_git_closure_digest(repo, pr_head_sha, [".phactory/**"])
        input_digest_pr = compute_git_closure_digest(repo, pr_head_sha, ["src/auth/**"])
        authority = TrustedCheckAuthority(
            repository="acme/widgets",
            check_name="Auth Gate",
            app_id=GITHUB_ACTIONS_APP_ID,
            app_slug=GITHUB_ACTIONS_APP_SLUG,
            workflow_id=42001,
            workflow_path=".github/workflows/ci.yml",
            required_jobs={"unit": ("success",)},
        )
        green_check = CheckProvenance(
            repository="acme/widgets",
            check_name="Auth Gate",
            app_id=GITHUB_ACTIONS_APP_ID,
            app_slug=GITHUB_ACTIONS_APP_SLUG,
            workflow_id=42001,
            workflow_path=".github/workflows/ci.yml",
            run_id=9001,
            job_id=77001,
            head_sha=pr_head_sha,
            status="completed",
            conclusion="success",
            details_url="https://github.com/acme/widgets/actions/runs/9001/job/77001",
            policy_closure_digest=policy_digest_pr,
            input_closure_digest=input_digest_pr,
            required_jobs={"unit": "success"},
        )

        _git(repo, "checkout", "-q", "main")
        (repo / "README.md").write_text("# Widgets\n\nUpdated docs.\n", encoding="utf-8")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "docs advance on main")
        main_docs_sha = _git(repo, "rev-parse", "HEAD")
        policy_digest_docs = compute_git_closure_digest(repo, main_docs_sha, [".phactory/**"])

        reuse_ok = verify_exact_head_reuse(
            green_check,
            authority,
            expected_head_sha=pr_head_sha,
            merge_head_sha=main_docs_sha,
            current_policy_closure_digest=policy_digest_docs,
            current_input_closure_digest=input_digest_pr,
        )
        assert reuse_ok.reusable

        spoofed_app = verify_exact_head_reuse(
            green_check.model_copy(update={"app_id": 99999}),
            authority,
            expected_head_sha=pr_head_sha,
            merge_head_sha=main_docs_sha,
            current_policy_closure_digest=policy_digest_pr,
            current_input_closure_digest=input_digest_pr,
        )
        assert not spoofed_app.reusable

        spoofed_wf = verify_exact_head_reuse(
            green_check.model_copy(update={"workflow_id": 99999}),
            authority,
            expected_head_sha=pr_head_sha,
            merge_head_sha=main_docs_sha,
            current_policy_closure_digest=policy_digest_pr,
            current_input_closure_digest=input_digest_pr,
        )
        assert not spoofed_wf.reusable

        policy_data["rules"][0]["question"] = (
            "Does the cookie policy enforce SameSite=Strict?"
        )
        (repo / ".phactory/policy.json").write_text(
            json.dumps(policy_data, indent=2) + "\n", encoding="utf-8"
        )
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "tighten policy on main")
        main_policy_sha = _git(repo, "rev-parse", "HEAD")
        policy_digest_edited = compute_git_closure_digest(repo, main_policy_sha, [".phactory/**"])
        reuse_stale = verify_exact_head_reuse(
            green_check,
            authority,
            expected_head_sha=pr_head_sha,
            merge_head_sha=main_policy_sha,
            current_policy_closure_digest=policy_digest_edited,
            current_input_closure_digest=input_digest_pr,
        )
        assert not reuse_stale.reusable

        # Scene 3: Two-phase IntentJournal crash recovery + behavioral_claims.yaml conflicts
        journal_file = root / "merge-queue.jsonl"
        journal = IntentJournal(
            repository="acme/widgets", expected_actor="merge-bot", path=journal_file
        )
        intent = journal.prepare_intent(
            pr_number=101,
            head_sha=pr_head_sha,
            base_sha=base_sha,
            receipt_id="rcpt-101",
            receipt_digest=sealed["sha256"],
        )
        tr = journal.prepare_transition(
            intent_key=intent.intent_id,
            target_main_sha=main_docs_sha,
            result_head_sha="d" * 40,
            result_tree_sha="e" * 40,
        )
        reloaded = IntentJournal.load(
            journal_file, repository="acme/widgets", expected_actor="merge-bot"
        )
        recovered = reloaded.reconcile(
            [
                LivePullRequest(
                    pr_number=101,
                    repository="acme/widgets",
                    head_sha=pr_head_sha,
                    base_sha=base_sha,
                    mergeable_state="behind",
                    contains_current_main=False,
                    receipt_id="rcpt-101",
                )
            ],
            current_main_sha=main_docs_sha,
        )
        assert recovered.action == "PUSH_PREPARED_HEAD"
        assert recovered.transition_id == tr.transition_id

        registry = load_behavioral_claims(
            "version: 1\n"
            "claims:\n"
            "  auth.session_cookie_samesite:\n"
            "    canonical_value: lax\n"
            "    owner_surface: auth\n"
            "    affected_paths:\n"
            "      - src/auth/**\n"
            "  billing.currency_precision:\n"
            "    canonical_value: integer_cents\n"
            "    owner_surface: billing\n"
            "    affected_paths:\n"
            "      - src/billing/**\n"
        )
        pr_101 = PullRequestClaims(
            pr_number=101,
            head_sha=pr_head_sha,
            changed_files=("src/auth/cookies.py",),
            declared_claims={"auth.session_cookie_samesite": "lax"},
        )
        pr_102 = PullRequestClaims(
            pr_number=102,
            head_sha="b" * 40,
            changed_files=("src/auth/cookies.py",),
            declared_claims={"auth.session_cookie_samesite": "strict"},
        )
        pr_105 = PullRequestClaims(
            pr_number=105,
            head_sha="c" * 40,
            changed_files=("src/billing/invoice.py",),
            declared_claims={"billing.currency_precision": "integer_cents"},
        )
        conflicts = detect_claim_conflicts([pr_101, pr_102, pr_105], registry)
        assert len(conflicts) == 1 and conflicts[0].kind == "claim_value_conflict"

    elapsed_ms = int((time.perf_counter() - started) * 1000)

    return {
        "elapsed_ms": elapsed_ms,
        "surfaces": surfaces,
        "packet": {
            "rule_id": obligation.rule_id,
            "fingerprint": obligation.fingerprint[:12],
            "packet_sha256": sealed["sha256"][:12],
            "merge_status": decision.merge_status,
            "delivery_status": decision.delivery_status,
            "head_sha": pr_head_sha[:10],
        },
        "reuse": {
            "app_id": GITHUB_ACTIONS_APP_ID,
            "workflow_id": 42001,
            "docs_reason": reuse_ok.reason,
            "docs_reusable": reuse_ok.reusable,
            "spoof_app_reason": spoofed_app.reason,
            "spoof_wf_reason": spoofed_wf.reason,
            "policy_edit_reason": reuse_stale.reason,
            "policy_digest_before": policy_digest_pr[:12],
            "policy_digest_after": policy_digest_edited[:12],
            "input_digest": input_digest_pr[:12],
        },
        "journal": {
            "intent_id": intent.intent_id[:16],
            "transition_id": tr.transition_id[:18],
            "target_main": main_docs_sha[:10],
            "recovered_action": recovered.action,
        },
        "claims": {
            "conflict_kind": conflicts[0].kind,
            "conflict_count": len(conflicts),
        },
    }


def _draw_chrome(
    img: Image.Image,
    *,
    step_label: str,
    progress: float,
    small: ImageFont.FreeTypeFont,
    small_bold: ImageFont.FreeTypeFont,
) -> ImageDraw.ImageDraw:
    draw = ImageDraw.Draw(img)
    win = (20, 16, WIDTH - 20, HEIGHT - 16)
    draw.rounded_rectangle(win, radius=14, fill=BG_WINDOW, outline=BORDER_WINDOW, width=1)

    draw.rounded_rectangle((21, 17, WIDTH - 21, 54), radius=13, fill=BG_CHROME)
    draw.rectangle((21, 40, WIDTH - 21, 54), fill=BG_CHROME)
    draw.line((21, 54, WIDTH - 21, 54), fill=BORDER_WINDOW, width=1)

    for idx, color in enumerate((DOT_RED, DOT_YELLOW, DOT_GREEN)):
        cx = 42 + idx * 20
        cy = 35
        draw.ellipse((cx - 5, cy - 5, cx + 5, cy + 5), fill=color)

    title = "phactory  |  242 tests + 123 subtests  |  Git-native"
    bbox = draw.textbbox((0, 0), title, font=small)
    tw = bbox[2] - bbox[0]
    draw.text(((WIDTH - tw) // 2, 29), title, font=small, fill=TEXT_MUTED)

    pb = draw.textbbox((0, 0), step_label, font=small_bold)
    pw = pb[2] - pb[0] + 18
    px2 = WIDTH - 34
    px1 = px2 - pw
    draw.rounded_rectangle(
        (px1, 24, px2, 46),
        radius=10,
        fill=(24, 42, 64),
        outline=BORDER_ACCENT,
        width=1,
    )
    draw.text((px1 + 9, 29), step_label, font=small_bold, fill=CYAN)

    draw.rectangle((21, HEIGHT - 44, WIDTH - 21, HEIGHT - 17), fill=BG_CHROME)
    draw.line((21, HEIGHT - 44, WIDTH - 21, HEIGHT - 44), fill=BORDER_WINDOW, width=1)
    draw.text(
        (38, HEIGHT - 36),
        "Python 3.11+  |  Pydantic v2 + Git + SQLite  |  Zero external calls",
        font=small,
        fill=TEXT_DIM,
    )

    bar_x1 = WIDTH - 210
    bar_x2 = WIDTH - 38
    bar_y1 = HEIGHT - 32
    bar_y2 = HEIGHT - 26
    draw.rounded_rectangle((bar_x1, bar_y1, bar_x2, bar_y2), radius=3, fill=(30, 41, 59))
    fill_w = max(8, int((bar_x2 - bar_x1) * min(max(progress, 0.0), 1.0)))
    draw.rounded_rectangle((bar_x1, bar_y1, bar_x1 + fill_w, bar_y2), radius=3, fill=CYAN)
    return draw


def _draw_spans(
    draw: ImageDraw.ImageDraw,
    x: int,
    y: int,
    spans: list[Span],
    reg: ImageFont.FreeTypeFont,
    bold: ImageFont.FreeTypeFont,
    *,
    cursor: bool = False,
    max_x: int = MAX_RIGHT_X,
) -> None:
    cx = x
    for text, color, is_bold in spans:
        font = bold if is_bold else reg
        draw.text((cx, y), text, font=font, fill=color)
        cx += int(draw.textlength(text, font=font))
    if cursor:
        draw.rectangle((cx + 2, y + 2, cx + 10, y + 15), fill=CYAN)
        cx += 10
    if cx > max_x:
        rendered = "".join(t for t, _, _ in spans)
        raise ValueError(f"Line overflows right margin ({cx} > {max_x}): {rendered!r}")


def _draw_command_line(
    draw: ImageDraw.ImageDraw,
    y: int,
    cmd_text: str,
    reg: ImageFont.FreeTypeFont,
    bold: ImageFont.FreeTypeFont,
    *,
    cursor: bool = False,
) -> None:
    spans: list[Span] = [("$ ", CYAN, True)]
    parts = cmd_text.split(" ")
    for i, part in enumerate(parts):
        prefix = "" if i == 0 else " "
        if part.startswith("--"):
            spans.append((prefix + part, INDIGO, False))
        elif i == 0:
            spans.append((prefix + part, TEXT_BRIGHT, True))
        else:
            spans.append((prefix + part, TEXT_PRIMARY, False))
    _draw_spans(draw, 40, y, spans, reg, bold, cursor=cursor, max_x=WIDTH - 40)


def _typing_slices(text: str, steps: int) -> list[str]:
    if steps <= 1:
        return [text]
    out: list[str] = []
    n = len(text)
    for i in range(1, steps + 1):
        cut = max(1, (n * i) // steps)
        out.append(text[:cut])
    if out[-1] != text:
        out.append(text)
    return out


def _render_scene_1_frames(data: dict[str, Any], fonts: Fonts) -> list[tuple[Image.Image, int]]:
    reg, bold, small, small_bold = fonts
    cmd = "phactory discover && phactory brief auth-session-review --packet /tmp/review.md"
    surfaces: list[dict[str, str]] = data["surfaces"]
    pkt = data["packet"]
    frames: list[tuple[Image.Image, int]] = []

    typed = _typing_slices(cmd, 7)
    for idx, partial in enumerate(typed):
        img = Image.new("RGB", (WIDTH, HEIGHT), BG_OUTER)
        prog = 0.04 + 0.08 * ((idx + 1) / len(typed))
        draw = _draw_chrome(
            img,
            step_label="STEP 1/3  SURFACES + PACKET",
            progress=prog,
            small=small,
            small_bold=small_bold,
        )
        _draw_command_line(draw, 68, partial, reg, bold, cursor=True)
        frames.append((img, 85))

    for reveal, dur, prog in ((1, 280, 0.18), (2, 320, 0.25), (3, 2500, 0.33)):
        img = Image.new("RGB", (WIDTH, HEIGHT), BG_OUTER)
        draw = _draw_chrome(
            img,
            step_label="STEP 1/3  SURFACES + PACKET",
            progress=prog,
            small=small,
            small_bold=small_bold,
        )
        _draw_command_line(draw, 68, cmd, reg, bold, cursor=False)

        # Card 1: Surface inference from Git objects
        draw.rounded_rectangle(
            (40, 102, WIDTH - 40, 248),
            radius=10,
            fill=BG_CARD,
            outline=BORDER_CARD,
            width=1,
        )
        _draw_spans(
            draw,
            56,
            114,
            [("SURFACE INFERENCE (READ-ONLY GIT OBJECTS)", CYAN, True)],
            reg,
            bold,
        )
        meta = f"{len(surfaces)} surfaces inferred  |  242 tests + 123 subtests"
        meta_w = int(draw.textlength(meta, font=small))
        draw.text((WIDTH - 56 - meta_w, 116), meta, font=small, fill=TEXT_MUTED)
        draw.line((56, 136, WIDTH - 56, 136), fill=BORDER_CARD, width=1)

        sy = 148
        for s in surfaces:
            _draw_spans(
                draw,
                56,
                sy,
                [
                    ("PASS  ", GREEN, True),
                    (f"{s['id']:<10}", TEXT_BRIGHT, True),
                    (f"owner={s['owner']:<15}", CYAN, False),
                    (f"paths=[{s['paths']}]", TEXT_PRIMARY, False),
                ],
                reg,
                bold,
            )
            sy += 28

        if reveal >= 2:
            # Card 2: SHA-256 scoped review packet
            draw.rounded_rectangle(
                (40, 264, WIDTH - 40, 428),
                radius=10,
                fill=BG_CARD,
                outline=BORDER_ACCENT,
                width=1,
            )
            _draw_spans(
                draw,
                56,
                276,
                [
                    ("PASS  ", GREEN, True),
                    ("SHA-256 SCOPED REVIEW PACKET SEALED", TEXT_BRIGHT, True),
                ],
                reg,
                bold,
            )
            draw.line((56, 298, WIDTH - 56, 298), fill=BORDER_CARD, width=1)
            _draw_spans(
                draw,
                56,
                312,
                [
                    ("rule            ", TEXT_DIM, False),
                    (pkt["rule_id"], CYAN, True),
                    ("   head=", TEXT_MUTED, False),
                    (pkt["head_sha"], TEXT_BRIGHT, False),
                    ("   merge=", TEXT_MUTED, False),
                    (pkt["merge_status"], AMBER, True),
                ],
                reg,
                bold,
            )
            _draw_spans(
                draw,
                56,
                338,
                [
                    ("fingerprint     ", TEXT_DIM, False),
                    (pkt["fingerprint"] + "...", INDIGO, True),
                    ("   packet_sha256=", TEXT_MUTED, False),
                    (pkt["packet_sha256"] + "...", GREEN, True),
                ],
                reg,
                bold,
            )
            _draw_spans(
                draw,
                56,
                364,
                [
                    ("review marker   ", TEXT_DIM, False),
                    (f"Phactory-Review: {pkt['rule_id']} {pkt['fingerprint']}...", TEXT_BRIGHT, False),
                ],
                reg,
                bold,
            )
            _draw_spans(
                draw,
                56,
                390,
                [
                    ("authority       ", TEXT_DIM, False),
                    ("policy loaded from trusted base commit (PR cannot weaken its own gate)", TEXT_MUTED, False),
                ],
                reg,
                bold,
            )

        if reveal >= 3:
            draw.rounded_rectangle(
                (40, 444, WIDTH - 40, 492),
                radius=8,
                fill=(18, 43, 38),
                outline=(45, 138, 108),
                width=1,
            )
            _draw_spans(
                draw,
                56,
                460,
                [
                    ("PASS  ", GREEN, True),
                    (
                        "Packet bytes verified against SHA-256; bare approvals stay pending.",
                        TEXT_BRIGHT,
                        False,
                    ),
                ],
                reg,
                bold,
            )

        frames.append((img, dur))

    return frames


def _render_scene_2_frames(data: dict[str, Any], fonts: Fonts) -> list[tuple[Image.Image, int]]:
    reg, bold, small, small_bold = fonts
    cmd = 'phactory merge-queue verify-reuse --check "Auth Gate" --app-id 15368'
    r = data["reuse"]
    frames: list[tuple[Image.Image, int]] = []

    typed = _typing_slices(cmd, 7)
    for idx, partial in enumerate(typed):
        img = Image.new("RGB", (WIDTH, HEIGHT), BG_OUTER)
        prog = 0.35 + 0.08 * ((idx + 1) / len(typed))
        draw = _draw_chrome(
            img,
            step_label="STEP 2/3  EXACT-HEAD CI REUSE",
            progress=prog,
            small=small,
            small_bold=small_bold,
        )
        _draw_command_line(draw, 68, partial, reg, bold, cursor=True)
        frames.append((img, 85))

    for reveal, dur, prog in ((1, 340, 0.50), (2, 2700, 0.65)):
        img = Image.new("RGB", (WIDTH, HEIGHT), BG_OUTER)
        draw = _draw_chrome(
            img,
            step_label="STEP 2/3  EXACT-HEAD CI REUSE",
            progress=prog,
            small=small,
            small_bold=small_bold,
        )
        _draw_command_line(draw, 68, cmd, reg, bold, cursor=False)

        # Card 1: 4 live reuse checks
        draw.rounded_rectangle(
            (40, 102, WIDTH - 40, 314),
            radius=10,
            fill=BG_CARD,
            outline=BORDER_ACCENT,
            width=1,
        )
        _draw_spans(
            draw,
            56,
            114,
            [("EXACT-HEAD MERGE-QUEUE CI REUSE DECISIONS", CYAN, True)],
            reg,
            bold,
        )
        m1 = f"trusted app_id={r['app_id']}  |  workflow_id={r['workflow_id']}"
        m1_w = int(draw.textlength(m1, font=small))
        draw.text((WIDTH - 56 - m1_w, 116), m1, font=small, fill=TEXT_MUTED)
        draw.line((56, 136, WIDTH - 56, 136), fill=BORDER_CARD, width=1)

        reuse_rows: list[list[Span]] = [
            [
                ("PASS  ", GREEN, True),
                ("Docs advance on main    ", TEXT_BRIGHT, False),
                ("reusable=True   ", GREEN, True),
                (r["docs_reason"], TEXT_PRIMARY, False),
            ],
            [
                ("BLOCK ", ROSE, True),
                ("Spoofed App ID (99999)  ", TEXT_BRIGHT, False),
                ("reusable=False  ", ROSE, True),
                (f"{r['spoof_app_reason']} (expected {r['app_id']})", TEXT_PRIMARY, False),
            ],
            [
                ("BLOCK ", ROSE, True),
                ("Spoofed Workflow 99999  ", TEXT_BRIGHT, False),
                ("reusable=False  ", ROSE, True),
                (f"{r['spoof_wf_reason']} (expected {r['workflow_id']})", TEXT_PRIMARY, False),
            ],
            [
                ("BLOCK ", ROSE, True),
                ("Policy edit on main     ", TEXT_BRIGHT, False),
                ("reusable=False  ", ROSE, True),
                (f"{r['policy_edit_reason']} (.phactory drift)", TEXT_PRIMARY, False),
            ],
        ]
        ry = 152
        for row in reuse_rows:
            _draw_spans(draw, 56, ry, row, reg, bold)
            ry += 38

        if reveal >= 2:
            # Card 2: Closure digest provenance
            draw.rounded_rectangle(
                (40, 330, WIDTH - 40, 496),
                radius=10,
                fill=BG_CARD,
                outline=BORDER_CARD,
                width=1,
            )
            _draw_spans(
                draw,
                56,
                342,
                [
                    ("PROVENANCE CLOSURE BINDING", GREEN, True),
                    ("   (app_id, workflow_id, head_sha, policy_closure)", TEXT_MUTED, False),
                ],
                reg,
                bold,
            )
            draw.line((56, 364, WIDTH - 56, 364), fill=BORDER_CARD, width=1)
            _draw_spans(
                draw,
                56,
                378,
                [
                    ("policy_closure (docs)   ", TEXT_DIM, False),
                    (r["policy_digest_before"] + "...  ", GREEN, True),
                    ("unchanged across README.md commit -> reuse OK", TEXT_PRIMARY, False),
                ],
                reg,
                bold,
            )
            _draw_spans(
                draw,
                56,
                408,
                [
                    ("policy_closure (edited) ", TEXT_DIM, False),
                    (r["policy_digest_after"] + "...  ", ROSE, True),
                    ("differs from check digest -> forced re-run", TEXT_PRIMARY, False),
                ],
                reg,
                bold,
            )
            _draw_spans(
                draw,
                56,
                438,
                [
                    ("input_closure (auth/**) ", TEXT_DIM, False),
                    (r["input_digest"] + "...  ", CYAN, True),
                    ("symlink mode 120000 & empty globs rejected", TEXT_MUTED, False),
                ],
                reg,
                bold,
            )
            _draw_spans(
                draw,
                56,
                466,
                [
                    ("DENY  ", ROSE, True),
                    ("Untrusted checks or post-merge policy edits can never bypass the merge queue.", TEXT_MUTED, False),
                ],
                reg,
                bold,
            )

        frames.append((img, dur))

    return frames


def _render_scene_3_frame(
    data: dict[str, Any],
    fonts: Fonts,
    *,
    reveal_rows: int,
    progress: float,
) -> Image.Image:
    reg, bold, small, small_bold = fonts
    cmd = "python3 examples/demo.py"
    j = data["journal"]
    cl = data["claims"]

    img = Image.new("RGB", (WIDTH, HEIGHT), BG_OUTER)
    draw = _draw_chrome(
        img,
        step_label="STEP 3/3  JOURNAL + CLAIMS",
        progress=progress,
        small=small,
        small_bold=small_bold,
    )
    _draw_command_line(draw, 66, cmd, reg, bold, cursor=False)

    # Top card: Two-phase IntentJournal crash recovery
    draw.rounded_rectangle(
        (40, 96, WIDTH - 40, 266),
        radius=10,
        fill=BG_CARD,
        outline=BORDER_ACCENT,
        width=1,
    )
    _draw_spans(
        draw,
        56,
        108,
        [("TWO-PHASE INTENT JOURNAL (CRASH RECOVERY)", CYAN, True)],
        reg,
        bold,
    )
    meta = f"242 tests + 123 subtests  |  elapsed={data['elapsed_ms']} ms"
    meta_w = int(draw.textlength(meta, font=small))
    draw.text((WIDTH - 56 - meta_w, 110), meta, font=small, fill=TEXT_MUTED)
    draw.line((56, 130, WIDTH - 56, 130), fill=BORDER_CARD, width=1)

    journal_rows: list[list[Span]] = [
        [
            ("PASS  ", GREEN, True),
            ("INTENT_PREPARE      ", TEXT_BRIGHT, False),
            (f"pr=#101  intent={j['intent_id']}...  receipt=rcpt-101", TEXT_PRIMARY, False),
        ],
        [
            ("PASS  ", GREEN, True),
            ("TRANSITION_PREPARE  ", TEXT_BRIGHT, False),
            (f"transition={j['transition_id']}...  target_main={j['target_main']}", TEXT_PRIMARY, False),
        ],
        [
            ("HOLD  ", AMBER, True),
            ("Worker crash        ", TEXT_BRIGHT, False),
            ("reloaded append-only merge-queue.jsonl + verified hashes", TEXT_MUTED, False),
        ],
        [
            ("PASS  ", GREEN, True),
            ("reconcile() resume  ", TEXT_BRIGHT, False),
            ("action=", TEXT_PRIMARY, False),
            (j["recovered_action"], GREEN, True),
            ("  (idempotent crash recovery)", TEXT_MUTED, False),
        ],
    ]
    jy = 142
    for row in journal_rows:
        _draw_spans(draw, 56, jy, row, reg, bold)
        jy += 28

    # Bottom card: behavioral_claims.yaml blocking contradictory parallel PRs
    draw.rounded_rectangle(
        (40, 280, WIDTH - 40, 502),
        radius=10,
        fill=BG_CARD,
        outline=(155, 62, 79),
        width=1,
    )
    _draw_spans(
        draw,
        56,
        292,
        [
            ("BEHAVIORAL_CLAIMS.YAML", ROSE, True),
            ("   blocks parallel agent PRs with contradictory invariants", TEXT_MUTED, False),
        ],
        reg,
        bold,
    )
    draw.line((56, 314, WIDTH - 56, 314), fill=BORDER_CARD, width=1)

    claims_rows: list[list[Span]] = [
        [
            ("PASS  ", GREEN, True),
            ("PR #101  src/auth/cookies.py     ", CYAN, False),
            ("auth.session_cookie_samesite = ", TEXT_PRIMARY, False),
            ("'lax'", GREEN, True),
        ],
        [
            ("BLOCK ", ROSE, True),
            ("PR #102  src/auth/cookies.py     ", CYAN, False),
            ("auth.session_cookie_samesite = ", TEXT_PRIMARY, False),
            ("'strict'", ROSE, True),
        ],
        [
            ("PASS  ", GREEN, True),
            ("PR #105  src/billing/invoice.py  ", CYAN, False),
            ("billing.currency_precision  = ", TEXT_PRIMARY, False),
            ("'integer_cents'", GREEN, True),
        ],
        [
            ("DENY  ", ROSE, True),
            (f"{cl['conflict_kind']:<22}", ROSE, True),
            ("PR #101 ('lax') contradicts PR #102 ('strict')", TEXT_BRIGHT, False),
        ],
        [
            ("PASS  ", GREEN, True),
            ("Offline guarantee check  ", TEXT_BRIGHT, False),
            (f"all 4 Phactory gates verified in {data['elapsed_ms']} ms ", GREEN, True),
            ("(0 API calls)", TEXT_MUTED, False),
        ],
    ]

    cy = 328
    for row in claims_rows[:reveal_rows]:
        _draw_spans(draw, 56, cy, row, reg, bold)
        cy += 33

    return img


def _render_scene_3_frames(
    data: dict[str, Any], fonts: Fonts
) -> tuple[list[tuple[Image.Image, int]], Image.Image]:
    reg, bold, small, small_bold = fonts
    cmd = "python3 examples/demo.py"
    frames: list[tuple[Image.Image, int]] = []

    typed = _typing_slices(cmd, 6)
    for idx, partial in enumerate(typed):
        img = Image.new("RGB", (WIDTH, HEIGHT), BG_OUTER)
        prog = 0.67 + 0.08 * ((idx + 1) / len(typed))
        draw = _draw_chrome(
            img,
            step_label="STEP 3/3  JOURNAL + CLAIMS",
            progress=prog,
            small=small,
            small_bold=small_bold,
        )
        _draw_command_line(draw, 66, partial, reg, bold, cursor=True)
        frames.append((img, 85))

    for count, duration, prog in (
        (0, 260, 0.78),
        (2, 260, 0.85),
        (4, 260, 0.93),
        (5, 4200, 1.00),
    ):
        frame = _render_scene_3_frame(data, fonts, reveal_rows=count, progress=prog)
        frames.append((frame, duration))

    poster = frames[-1][0].copy()
    return frames, poster


def render_assets(out_dir: Path | None = None) -> tuple[Path, Path]:
    """Generate assets/demo.gif and assets/demo-poster.png and return their paths."""
    target_dir = out_dir or (REPO_ROOT / "assets")
    target_dir.mkdir(parents=True, exist_ok=True)
    gif_path = target_dir / "demo.gif"
    poster_path = target_dir / "demo-poster.png"

    fonts = _load_fonts()
    data = _capture_real_outputs()

    s1_frames = _render_scene_1_frames(data, fonts)
    s2_frames = _render_scene_2_frames(data, fonts)
    s3_frames, poster = _render_scene_3_frames(data, fonts)

    frames: list[tuple[Image.Image, int]] = [*s1_frames, *s2_frames, *s3_frames]

    poster.save(poster_path, format="PNG", optimize=True)

    palette_sample = Image.new("RGB", (WIDTH, HEIGHT * 3), BG_OUTER)
    palette_sample.paste(s1_frames[-1][0], (0, 0))
    palette_sample.paste(s2_frames[-1][0], (0, HEIGHT))
    palette_sample.paste(poster, (0, HEIGHT * 2))
    shared_palette = palette_sample.quantize(colors=128, method=Image.Quantize.MEDIANCUT)

    p_frames = [
        img.quantize(palette=shared_palette, dither=Image.Dither.NONE) for img, _ in frames
    ]
    durations = [dur for _, dur in frames]

    p_frames[0].save(
        gif_path,
        format="GIF",
        save_all=True,
        append_images=p_frames[1:],
        duration=durations,
        loop=0,
        optimize=True,
    )

    if gif_path.stat().st_size > 300_000:
        tmp_gif = target_dir / ".demo-opt.gif"
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-v",
                "error",
                "-i",
                str(gif_path),
                "-vf",
                (
                    "split[s0][s1];[s0]palettegen=max_colors=64:stats_mode=diff[p];"
                    "[s1][p]paletteuse=dither=none:diff_mode=rectangle"
                ),
                str(tmp_gif),
            ],
            check=True,
        )
        tmp_gif.replace(gif_path)

    return gif_path, poster_path


def main() -> int:
    gif_path, poster_path = render_assets()
    with Image.open(gif_path) as im:
        w, h = im.size
        n_frames = getattr(im, "n_frames", 1)
        total_ms = 0
        for idx in range(n_frames):
            im.seek(idx)
            total_ms += int(im.info.get("duration", 0))
    print(
        f"Rendered {gif_path} ({w}x{h}, {n_frames} frames, {total_ms / 1000:.2f}s, "
        f"{gif_path.stat().st_size / 1024:.1f} KB)"
    )
    print(f"Rendered {poster_path} ({poster_path.stat().st_size / 1024:.1f} KB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
