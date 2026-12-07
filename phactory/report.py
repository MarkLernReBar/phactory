"""Self-contained browser view of an offline policy simulation."""
from __future__ import annotations

from html import escape
from pathlib import Path

from .artifacts import write_new_file
from .simulation import Simulation


_STYLE = """
:root{color-scheme:light dark;--paper:#f7f6f2;--ink:#192724;--muted:#53605b;--line:#c7cdc7;--accent:#146345;--wash:#e0ece3;--warn:#895012}
@media(prefers-color-scheme:dark){:root{--paper:#151e1b;--ink:#eaf1eb;--muted:#afbeb3;--line:#435349;--accent:#94dbb0;--wash:#293b31;--warn:#f0bf82}}
*{box-sizing:border-box}body{margin:0;background:var(--paper);color:var(--ink);font:1rem/1.52 "Source Sans 3",system-ui,sans-serif}
main{max-width:74rem;margin:0 auto;padding:2rem clamp(1rem,4vw,4rem) 5rem}h1,h2,p{margin:0}
h1{font:500 clamp(2.1rem,5vw,4rem)/1.1 "STIX Two Text",Georgia,serif;margin:.45rem 0 .8rem;overflow-wrap:anywhere}
h2{font-size:1.2rem;margin:0 0 .7rem}small,.meta,.muted{color:var(--muted)}code,.count{font-family:"IBM Plex Mono",ui-monospace,monospace}
code{overflow-wrap:anywhere}header{border-top:4px solid var(--accent);padding-top:1rem}.meta{font-size:.87rem}
.metrics,.panels{display:grid;gap:1rem}.metrics{grid-template-columns:repeat(3,1fr);margin:1.8rem 0 2rem}
.metric{padding:.5rem 0 .65rem;border-block:1px solid var(--line)}.metric b{font-size:2.2rem;display:block;font-weight:550}.panels{grid-template-columns:1fr 1fr;margin:2rem 0}
ul{list-style:none;padding:0;margin:0}.row{display:flex;align-items:baseline;justify-content:space-between;gap:.7rem;border-bottom:1px solid var(--line);padding:.35rem 0}.row code{min-width:0}
section{margin-bottom:2rem}.filters{display:flex;align-items:end;gap:.6rem;flex-wrap:wrap;margin:.7rem 0}
label{display:grid;gap:.2rem;color:var(--muted);font-size:.85rem}input,select,button{font:inherit;padding:.5rem .7rem;border:1px solid var(--line);border-radius:.3rem;background:var(--paper);color:var(--ink)}
input{width:min(26rem,80vw)}button{cursor:pointer}button:hover{background:var(--wash)}:focus-visible{outline:3px solid var(--accent);outline-offset:2px}
details{border-bottom:1px solid var(--line);padding:.75rem 0}summary{cursor:pointer;overflow-wrap:anywhere}summary code{color:var(--muted);font-size:.85rem;margin-right:.45rem}
.flag{display:inline-block;margin-left:.45rem;font-size:.78rem;color:var(--accent)}.gap{color:var(--warn)}
.body{padding:.65rem 0 .1rem 1.2rem}.body p{margin:.25rem 0}.body code{font-size:.86rem}
#result-count{margin:.6rem 0}.path{display:block}.empty{font-style:italic;color:var(--muted)}
@media(max-width:600px){.panels{grid-template-columns:1fr}.metrics{gap:.6rem}.metric b{font-size:1.65rem}.metric{font-size:.85rem}.body{padding-left:0}}
@media print{.filters,#result-count{display:none}main{padding:.5rem}}
"""

_FILTER = """
const search = document.getElementById("query"), group = document.getElementById("group");
const changes = Array.from(document.querySelectorAll("details.change"), item => ({
  item, terms: Array.from(item.querySelectorAll("code, .subject"), el => el.textContent).join(" ").toLowerCase()
}));
function filter() {
  const needle = search.value.toLowerCase().trim();
  let count = 0;
  for (const {item, terms} of changes) {
    const matches = (!needle || terms.includes(needle))
      && (!group.value || item.dataset[group.value] === "yes");
    item.hidden = !matches;
    if (matches) count++;
  }
  document.getElementById("result-count").textContent = count + " of " + changes.length + " changes shown";
}
search.addEventListener("input", filter);
group.addEventListener("change", filter);
document.getElementById("clear").addEventListener("click", () => {search.value = ""; group.value = ""; filter(); search.focus();});
"""


def _counts(items: dict[str, int], empty: str) -> str:
    rows = (f'<li class="row"><code>{escape(key)}</code><span class="count">{count}</span></li>'
            for key, count in sorted(items.items(), key=lambda item: (-item[1], item[0])))
    return '<ul>' + ''.join(rows) + '</ul>' if items else f'<p class="empty">{empty}</p>'


def _codes(values: list[str]) -> str:
    return ', '.join(f'<code>{escape(v)}</code>' for v in values) or 'None'


def write_report(report: Simulation, output: Path) -> None:
    changes = []
    for change in report.changes:
        flags = []
        if change.reviews:
            flags.append('<span class="flag">Review required</span>')
        if change.unowned:
            flags.append('<span class="flag gap">Unowned paths</span>')
        paths = ''.join(f'<code class="path">{escape(p)}</code>' for p in change.paths)
        changes.append(
            f'<details class="change" data-review="{"yes" if change.reviews else "no"}" '
            f'data-gap="{"yes" if change.unowned else "no"}"><summary><code>{escape(change.head[:12])}</code>'
            f' <span class="subject">{escape(change.subject)}</span> {" ".join(flags)}</summary><div class="body">'
            f'<p>Parent <code>{escape(change.base)}</code><br>Head <code>{escape(change.head)}</code></p>'
            f'<p>Triggered rules · {_codes(change.rules)}</p><p>Review rules · {_codes(change.reviews)}</p>'
            f'<p>Reviewers · {_codes(change.reviewers)}</p>'
            f'<p>Unowned paths · {_codes(change.unowned)}</p><p>Changed paths</p>{paths}</div></details>'
        )
    exclusions = ''.join(f'<li><code>{escape(item.head[:12])}</code> · {escape(item.detail)}</li>'
                         for item in report.excluded)
    coverage = (f'<p>{report.walked} commits examined. {report.sampled} had a first-parent comparison.</p>'
                f'<ul>{exclusions}</ul>' if exclusions else
                f'<p>{report.sampled} first-parent comparisons, newest first.</p>')
    if report.history_end == "limit":
        coverage += "<p class=\"meta\">Older commits exist beyond this sample.</p>"
    page = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="light dark"><title>Policy simulation · {escape(report.repository)}</title>
<style>{_STYLE}</style></head><body><main>
<header><p class="meta">Phactory / Policy simulation</p><h1>{escape(report.repository)}</h1>
<p>One proposed policy applied to historical first-parent changes. Counts show the reviews the policy would request.</p>
{coverage}<p class="meta">Ending at <code>{escape(report.ref)}</code><br>Canonical policy SHA-256 <code>{escape(report.policy_digest)}</code></p></header>
<div class="metrics">
<div class="metric"><b>{report.sampled}</b>Changes sampled</div>
<div class="metric"><b>{report.review_changes}</b>Changes needing review</div>
<div class="metric"><b>{report.unowned_changes}</b>Changes with unowned paths</div>
</div><div class="panels">
<section><h2>Changes per rule</h2>{_counts(report.rule_hits, "No rules in this policy.")}</section>
<section><h2>Changes per reviewer</h2>{_counts(report.owner_reviews, "No reviews requested.")}</section></div>
<section><h2>Inspect changes</h2>
<div class="filters"><label>Search commits, rules and paths<input id="query" type="search"></label>
<label>Show<select id="group"><option value="">All changes</option><option value="review">Review required</option>
<option value="gap">Unowned paths</option></select></label><button type="button" id="clear">Clear</button></div>
<p class="meta" role="status" id="result-count">{report.sampled} of {report.sampled} changes shown</p>
{''.join(changes)}</section><footer class="meta">Each comparison uses a commit and its first parent.
A change can reach several reviewers or rules. Actual review time and verdicts require observations.<br>
Simulation <code>{escape(report.simulation_id)}</code></footer>
</main><script>{_FILTER}</script></body></html>"""
    write_new_file(output, page.encode("utf-8"))
