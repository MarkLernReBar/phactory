#!/bin/sh
# Repeat the pypa/packaging portability dry run. Read-only toward GitHub: one clone and one
# fetch of the public PR ref. Every write goes to $WORK (a disposable copy); nothing is pushed.
#
#   PHACTORY="python -m phactory" WORK=/tmp/pkg-trial sh examples/packaging/run.sh
#
# PHACTORY  command that runs the trusted Phactory CLI (default: phactory on PATH)
# WORK      new or empty scratch directory (default: a fresh mktemp directory)
# SOURCE    clone source (default: https://github.com/pypa/packaging.git)
set -eu

HERE=$(cd "$(dirname "$0")" && pwd)
PHACTORY=${PHACTORY:-phactory}
WORK=${WORK:-$(mktemp -d)}
SOURCE=${SOURCE:-https://github.com/pypa/packaging.git}
CASE_BASE=b34d12acb28c9ad3a6b0b3cc82f03a4b0b98c8c0   # merge-base of PR #1232 with main
CASE_HEAD=fa40f9db8582c146c3f6c5c55babad79eac224a0   # PR #1232 head (squash-merged as d8e08df1)
CTRL_BASE=6115033aa6469c0d0f78e53be5cc47b1fbd4b3e7
CTRL_HEAD=1ecb191ad00037cf4d2ae9d468ef1ac594521127   # #1272, docs/requirements.rst only
pf() { $PHACTORY "$@"; }
step() { printf '\n== %s\n' "$*"; }
refused() { if "$@"; then echo "UNEXPECTED: command succeeded"; exit 1; else echo "(refused as expected, exit $?)"; fi; }

mkdir -p "$WORK"
cd "$WORK"
if [ -n "$(ls -A)" ]; then
  echo "WORK must be a new or empty directory: $WORK" >&2
  exit 2
fi
git clone --quiet "$SOURCE" upstream
git -C upstream fetch --quiet origin refs/pull/1232/head:refs/remotes/pr/1232 2>/dev/null \
  || git -C upstream fetch --quiet origin refs/remotes/pr/1232:refs/remotes/pr/1232
for c in $CASE_BASE $CASE_HEAD $CTRL_BASE $CTRL_HEAD d8e08df11bfa50e987375546eda1f0ee3f27bd41; do
  git -C upstream cat-file -e "$c^{commit}"
done
echo "upstream objects present: $(git -C upstream remote get-url origin)"

# Disposable copy at the calibration revision. Identity stays pypa/packaging; pushing is disabled.
git clone --quiet --local --no-checkout upstream disposable
git -C disposable fetch --quiet ../upstream refs/remotes/pr/1232:refs/remotes/pr/1232
git -C disposable remote set-url origin https://github.com/pypa/packaging.git
git -C disposable remote set-url --push origin DISABLED-no-push
git -C disposable checkout --quiet --detach $CASE_BASE

step "discover (tracked objects at $CASE_BASE)"
pf discover --repo disposable --json > discovery.json
cmp discovery.json "$HERE/discovery.json"
echo "identical to recorded discovery.json"

step "calibrate (scripted operator answers) and validate"
pf calibrate --repo disposable --from discovery.json --out policy.json < "$HERE/calibrate-answers.txt" 2>calibrate.log >/dev/null
cmp policy.json "$HERE/policy.json"
echo "identical to recorded policy.json"
pf validate policy.json

step "replay pre-registered expectations (replay.json)"
pf replay "$HERE/replay.json" --repo upstream --repository-id pypa/packaging --policy policy.json > replay-result.json
echo "replay matched (exit 0)"

step "explain PR #1232 and the docs-only control"
pf explain --repo upstream --repository-id pypa/packaging --base $CASE_BASE --head $CASE_HEAD --policy policy.json
pf explain --repo upstream --repository-id pypa/packaging --base $CTRL_BASE --head $CTRL_HEAD --policy policy.json
refused pf brief eq-hash-consistency --repo upstream --repository-id pypa/packaging --base $CTRL_BASE --head $CTRL_HEAD --policy policy.json

step "discovered vs calibrated policy on the same cases"
python3 -c "import json,sys; json.dump(json.load(open(sys.argv[1]))['policy'], open(sys.argv[2],'w'))" \
  discovery.json discovered-policy.json
pf compare "$HERE/replay.json" --repo upstream --repository-id pypa/packaging --current discovered-policy.json --proposed policy.json --json > compare.json
summarize() { python3 -c "
import json, sys
for c in json.load(open(sys.argv[1]))['cases']:
    print(c['id'] + ':', '; '.join(k + ' ' + (', '.join(c[k]) or '-') for k in ('added', 'removed', 'reopened', 'preserved')))" "$1"; }
summarize compare.json

step "owner-only reassignment: check evidence carries over, the review reopens"
python3 - policy.json owner-reassigned.json <<'PY'
import json, sys
policy = json.load(open(sys.argv[1]))
core = next(s for s in policy["surfaces"] if s["id"] == "core")
core["owner"] = "operator-placeholder-core-successor"  # owner only; paths, expertise and rules unchanged
open(sys.argv[2], "w").write(json.dumps(policy, indent=2) + "\n")
PY
pf compare "$HERE/replay.json" --repo upstream --repository-id pypa/packaging --current policy.json --proposed owner-reassigned.json --json > compare-owner.json
summarize compare-owner.json

# Local task: policy commit + cherry-picked PR head, fixed dates so local IDs repeat.
step "local task on a cherry-pick of the PR head"
export GIT_AUTHOR_NAME=phactory-dry-run GIT_AUTHOR_EMAIL=dry-run@invalid
export GIT_COMMITTER_NAME=phactory-dry-run GIT_COMMITTER_EMAIL=dry-run@invalid
export GIT_AUTHOR_DATE=2026-12-05T00:00:00Z GIT_COMMITTER_DATE=2026-12-05T00:00:00Z
cd disposable
git checkout --quiet -b local/policy-base $CASE_BASE
mkdir -p .phactory && cp ../policy.json .phactory/policy.json
git add .phactory/policy.json && git commit --quiet -m "LOCAL ONLY: dry-run policy (not upstream)"
git checkout --quiet -b local/pr1232
git cherry-pick $CASE_HEAD >/dev/null
git diff --quiet $CASE_HEAD HEAD -- . ':!.phactory'
echo "candidate content identical to upstream PR head"
pf work start "Requirement equality and hashing agree for trailing-zero-equivalent specifiers (pypa/packaging#1232, dry run)" \
  --base local/policy-base --path src/packaging/requirements.py --path tests/test_requirements.py --path CHANGELOG.rst >/dev/null
H=$(git rev-parse HEAD)
fp() { pf brief "$1" --json | python3 -c "import json,sys; print(json.load(sys.stdin)['fingerprint'])"; }
pf brief eq-hash-consistency
F=$(fp eq-hash-consistency); FC=$(fp changelog-entry)
UF=$(pf brief eq-hash-consistency --repo ../upstream --repository-id pypa/packaging --base $CASE_BASE --head $CASE_HEAD --policy ../policy.json --json \
     | python3 -c "import json,sys; print(json.load(sys.stdin)['fingerprint'])")
[ "$F" = "$UF" ]
echo "task fingerprint equals upstream-commit fingerprint: $F"

step "refusals: wrong fingerprint, non-owner reviewer, wrong head"
refused pf record eq-hash-consistency --actor operator-placeholder-core --status passed --reviewed-head $H \
  --fingerprint 0000000000000000000000000000000000000000000000000000000000000000 --evidence x
refused pf record eq-hash-consistency --actor operator-placeholder-docs --status passed --reviewed-head $H --fingerprint $F --evidence x
refused pf record eq-hash-consistency --actor operator-placeholder-core --status passed --reviewed-head $CASE_BASE --fingerprint $F --evidence x

step "deterministic changelog check, then operator review attestation"
git diff -U0 local/policy-base HEAD -- CHANGELOG.rst | grep '^+.*:pull:`1232`'
pf record changelog-entry --actor dry-run-operator --status passed --reviewed-head $H --fingerprint $FC \
  --evidence 'Deterministic: added CHANGELOG.rst line "(:pull:`1232`)" under Fixes (git diff | grep, exit 0). Operator-run, not CI.' >/dev/null
pf record eq-hash-consistency --actor operator-placeholder-core --status passed --reviewed-head $H --fingerprint $F \
  --evidence 'OPERATOR ATTESTATION (dry run; not a pypa maintainer). __hash__ (requirements.py:138-152) hashes the components __eq__ compares (:154-164); SpecifierSet hash/eq both use _canonical_specs(). tests/test_requirements.py:694-705 asserts equal hashes for foo==1.0.0 vs foo==1.0.0.0. Not executed.'
pf explain | grep -E '^Merge|\[passed\]'

step "changelog-only revision reopens changelog-entry; the owner review stays valid"
export GIT_AUTHOR_DATE=2026-12-05T00:00:30Z GIT_COMMITTER_DATE=2026-12-05T00:00:30Z
python3 -c "
p='CHANGELOG.rst'; t=open(p).read(); old='deduplicate in\n  sets and dicts. (:pull:\`1232\`)'
assert t.count(old) == 1; open(p,'w').write(t.replace(old, 'are deduplicated\n  in sets and dicts. (:pull:\`1232\`)'))"
git commit --quiet -am "LOCAL ONLY: reword the changelog entry"
git diff --stat HEAD~1 HEAD
H=$(git rev-parse HEAD)
pf explain | grep -E '^Merge|eq-hash-consistency \(|changelog-entry \(|^Excluded|fingerprint_mismatch'
[ "$(fp eq-hash-consistency)" = "$F" ]
echo "eq-hash-consistency fingerprint unchanged: $F"
FC2=$(fp changelog-entry)
[ "$FC2" != "$FC" ]
echo "changelog-entry fingerprint changed: $FC -> $FC2"
git diff -U0 local/policy-base HEAD -- CHANGELOG.rst | grep '^+.*:pull:`1232`'
pf record changelog-entry --actor dry-run-operator --status passed --reviewed-head $H --fingerprint $FC2 \
  --evidence 'Deterministic: revised CHANGELOG.rst entry still ends "(:pull:`1232`)" (git diff | grep, exit 0). Operator-run, not CI.' >/dev/null
pf explain | grep -E '^Merge|\[passed\]'

step "held back: synthetic local regression reopens the passed evidence"
export GIT_AUTHOR_DATE=2026-12-05T00:01:00Z GIT_COMMITTER_DATE=2026-12-05T00:01:00Z
python3 -c "
import sys; p='src/packaging/requirements.py'; t=open(p).read()
old='                self.specifier,\n                self.url,'
assert t.count(old) == 1; open(p,'w').write(t.replace(old, '                str(self.specifier),\n                self.url,'))"
git commit --quiet -am "LOCAL ONLY synthetic regression: hash non-canonical str(self.specifier)"
H=$(git rev-parse HEAD)
pf explain | grep -E '^Merge|eq-hash-consistency \(|changelog-entry \(|^Excluded'
pf explain --json | python3 -c "import json,sys; [print('excluded:', r['observation']['rule_id'], r['reason']) for r in json.load(sys.stdin)['decision']['rejected_observations']]"

step "failed review and skipped destination"
pf record eq-hash-consistency --actor operator-placeholder-core --status failed --reviewed-head $H --fingerprint $(fp eq-hash-consistency) \
  --evidence 'OPERATOR ATTESTATION (dry run). requirements.py:148 hashes str(self.specifier) (non-canonical) while __eq__ (:161) compares canonical SpecifierSets; foo==1.0.0 and foo==1.0.0.0 compare equal but hash different inputs, so tests/test_requirements.py:704 should fail. Source reading only.' >/dev/null
pf record consumer-install --actor dry-run-operator --status skipped --reviewed-head $H --fingerprint $(fp consumer-install) \
  --evidence 'No release or PyPI install was observed in this read-only dry run.' >/dev/null
pf explain | grep -E '^Merge|\[(failed|skipped)\]'
refused pf work close
pf work abandon --reason "Dry run complete; local synthetic regression; no upstream action." >/dev/null
pf work history --json
printf "\nScratch kept at %s\n" "$WORK"
