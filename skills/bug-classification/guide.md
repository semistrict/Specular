# Bug Classification and Findings Summary

Read the complete confirmation record at the input path in the task prompt. Older runs may use `confirmed-bugs.md` for this record. Write the two internal files below in order. Specular combines these records with the evidence in `confirmed-bugs.md`, the public bug report.

1. Classify every entry by external impact in `.bug-severity.md`, and rate how easily each reproduced bug can be hit.
2. Write a concise, human-readable findings fragment in `.summary-findings.md`.

Finish and validate the severity classification before starting the findings fragment. Do not weaken, abbreviate, or otherwise change the classification task to make room for the second output.

## Scope

- **Input**: `<work_dir>/.confirmed-bugs.md` — every entry already has a Phase 4 Status and supporting evidence.
- **Outputs**:
  - `<work_dir>/.bug-severity.md` — a single table with one row per input entry.
  - `<work_dir>/.summary-findings.md` — a short result narrative consumed by the user-facing `summary.md`.
- **You do not**: write new bug analysis, change reproduction status, reject bugs, re-do investigation, or modify `.confirmed-bugs.md`.

Classify each status exactly as follows:

| Phase 4 status | Class | Phase 4b action |
|---|---|---|
| `REPRODUCED` | bug | Assign a severity of `Critical` / `High` / `Medium` / `Low` and a likelihood of `High` / `Medium` / `Low`. |
| `ENV_LIMITED`, `MASKED` | finding | Assign `Critical` / `High` / `Medium` / `Low` from the argued or masked consequence. Preserve the finding status; do not call it reproduced. Assign no likelihood (`—`). |
| `FALSE POSITIVE`, `NEEDS MORE INFO`, `DROPPED`, `PENDING REPAIR`, `DEFERRED`, `INCOMPLETE` | disposition | Assign no severity or likelihood (`—`). Record the disposition without turning it into a bug or finding. |

## Severity rubric

Rate the most serious consequence supported by the evidence under realistic conditions. Consider who is affected, how long the harm lasts and how recovery works. None of these factors alone sets a threshold. A single lost acknowledged write can be Critical even if it affects one client. An incorrect result that stays on record can be High if the harm is confined to one task.

| Tier | When to assign | Examples |
|---|---|---|
| **Critical** | Severe loss of core correctness, data integrity or availability. | Losing committed data, committing conflicting decisions, or a service-wide deadlock that requires a restart. |
| **High** | Substantial but bounded harm to users or callers. | A failed request that the caller can retry, an incorrect evaluation for one run, or an unintended duplicate operation with limited effects. |
| **Medium** | Limited functional or performance impact, or an internal defect with a concrete downstream risk. | Incorrect retry pacing that adds measurable delay, or a stale internal value with an identified path to a downstream reader. |
| **Low** | Negligible practical impact on normal use. | A small rounding discrepancy that leaves scheduling decisions and results unchanged. |

A defect type, trigger, novelty, likelihood or ease of reproduction never sets the tier. If the evidence leaves room for doubt, explain the uncertainty in Reasoning. Ignore any rating in a historical input and omit comparisons with earlier ratings.

## Severity is independent of reproduction status

For `ENV_LIMITED`, use the supported production consequence and name the environment limit. For `MASKED`, assess the consequence without the demonstrated mask and name that mask. Preserve both statuses.

## Likelihood rubric

Severity says how bad the bug is. Likelihood says how easily a user can hit it. Decide the severity of every entry first, using only the severity rubric. Then rate likelihood without going back to change a severity. Rate only `REPRODUCED` entries.

Use the confirmation record to judge what it would take to hit the bug in real use of this system. What matters differs between codebases. It may be setup, input, how an API is called, workload, timing, faults or something else.

| Likelihood | When to assign |
|---|---|
| **High** | Normal use can hit it. A common setup and at most one ordinary event are enough, without special timing. |
| **Medium** | Something more is needed, such as an optional feature, a specific fault, a narrow race, or several events together. |
| **Low** | An unusual combination is needed, such as a rare setup or input, or several events that must also hit a narrow race. |

To choose between Medium and Low, look at what the bug needs beyond normal use. A narrow race with at most one other event, several events with a wide window, or an optional feature with one fault is usually Medium. Use Low when the setup or input is itself rare, or when several events must also hit a narrow race.

The likelihood examples do not cover every system. If a bug does not fit them well, choose the level that best matches how easily a real user would hit it, and give the deciding reason in Conditions. This applies to likelihood only. Use the severity rubric as written.

- Routine actions can still need unlikely timing. If one must land in a short gap between two steps, treat that as a narrow race. A window that stays open for a whole request or timeout is not narrow.
- A fault and its recovery usually count as one event. Steady use is not an event.
- Judge what is typical from the evidence, such as defaults, documentation, examples or real callers. Not every system has settings or defaults. Missing information alone does not decide the level. If it leaves real doubt, say so in Conditions.
- Rate each bug on its own, never relative to the other entries.
- This is not a probability. Trial counts and the reproduction method describe the test, not real use. A test may control the timing of a wide window, or trigger a rare setup every time.
- A severe consequence does not raise the likelihood, and a low likelihood does not reduce the severity.

## Classification process

For each entry in `.confirmed-bugs.md`:

1. Read the entry's Status and the available impact, trigger scenario, root cause, reproduction, suggested fix and supporting evidence, including any earlier report format.
2. If its status is `REPRODUCED`, `ENV_LIMITED`, or `MASKED`, identify the **worst observable consequence** the defect enables under realistic conditions. "Realistic" means: code path is reachable from the system's public interface, faults assumed are within the system's stated fault model, attacker capability (if Byzantine) is within the model's threat model.
3. For those bugs/findings, explain in 1–2 sentences what triggers the consequence and why its impact warrants this tier. Include the scope or recovery behavior when it affects the decision. For `ENV_LIMITED`, cite the production-impact argument; for `MASKED`, name the mask.
4. For every other status, use Severity `—` and briefly state that the Phase 4 disposition is not severity-bearing. Do not re-decide it.

When every severity is decided, go through the `REPRODUCED` entries again. Apply the likelihood rubric to each one and record what the bug needs in Conditions.

Do not re-do Phase 4a's investigation. If you find that Phase 4a's Status is wrong, do not change it — note the concern in the Reasoning and leave the Status alone. Phase 4a is the authority on Status; Phase 4b is the authority on Severity and Likelihood.

## Severity output schema

Write to `<work_dir>/.bug-severity.md` with exactly this structure:

```markdown
# Severity Classification — <case>

## Summary

- Total entries: N
- Reproduced bugs: N
- Severity-bearing findings: N
- Critical: N
- High: N
- Medium: N
- Low: N
- No-severity dispositions: N

## Per-entry classification

| Entry | Finding | Status | Severity | Reasoning | Likelihood | Conditions |
|-------|---------|--------|----------|-----------|------------|------------|
| 1     | MC-1 | REPRODUCED | High | <worst consequence + reachability> | Medium | <what the bug needs> |
| 2     | MC-2 | ENV_LIMITED | Critical | <production consequence + named environment limit> | — | — |
| 3     | MC-3 | MASKED | Medium | <consequence + named mask> | — | — |
| 4     | MC-4 | FALSE POSITIVE | — | <non-severity disposition> | — | — |
```

- **Entry** column: integer matching `## Entry N:` headers in `.confirmed-bugs.md`. One row per entry, no merging, no skipping.
- **Finding** column: copy the stable finding id from the matching `Finding` table row or `- **Finding ID**:` field.
- **Status** column: copy the entry's `Status` field verbatim, including an RR suffix or defer reason when present. Categorize it by its leading canonical status token.
- **Severity** column: one of `Critical` / `High` / `Medium` / `Low` for `REPRODUCED`, `ENV_LIMITED`, and `MASKED`; exactly `—` for every disposition status.
- **Reasoning** column: for a bug/finding, name the consequence and trigger surface; for a disposition, briefly state why it has no severity. Keep the reason within 50 words and explain why the impact warrants this rating. Omit internal IDs, workflow steps, discovery methods and trial counts from the explanation. Avoid restating the entry verbatim.
- **Likelihood** column: one of `High` / `Medium` / `Low` for `REPRODUCED`; exactly `—` for every other status.
- **Conditions** column: for `REPRODUCED`, one plain sentence of at most 30 words saying what the bug needs in real use and what decides the level, in terms that fit the system. For example, "Needs the optional parallel mode and two writers committing at the same time." Do not repeat the consequence. If normal use is enough, say so in a sentence; a placeholder such as `None` or `N/A` is rejected. Use `—` for every other status.

Use the exact field names and table columns above. Escape any literal pipe in Reasoning or Conditions as `\|`. For zero entries, keep the table header and separator and set all counts to zero.

The Summary section at the top is mandatory. `Total entries = Reproduced bugs + Severity-bearing findings + No-severity dispositions`, and `Critical + High + Medium + Low = Reproduced bugs + Severity-bearing findings`.

## Classification boundaries

- **Do not modify `.confirmed-bugs.md`.** It is read-only input.
- **Do not add entries** that are not already in `.confirmed-bugs.md`. If you notice a bug Phase 4a missed, note it in a separate file or skip it — classifier is not the place to introduce new findings.
- **Do not change `Status`**, even if you disagree. Note the concern in Reasoning if you must.
- **Do not write Phase 4a-style content** (no code audit, no developer-intent investigation, no reproduction scripts). Classification is a fast read-and-judge pass.
- **Do not invent intermediate tiers** (no "High-but-edge-case" or "Critical-only-under-attack"). Pick one of the four severity tiers and one of the three likelihood tiers; capture the nuance in Reasoning and Conditions. Do not combine the two into a single rating.
- **Do not lower severity because an impact-bearing finding is unreproduced or masked.** See "Severity is independent of reproduction status".

## Edge cases

- **Composition bugs**: a bug whose impact only manifests when combined with another bug. Use the combined impact only if the evidence supports the entire sequence under realistic conditions. Name the dependency in Reasoning.
- **Documented design vs bug**: if Phase 4a set `FALSE POSITIVE`, use `—`; if Phase 4a kept it `REPRODUCED`, classify on its actual impact and let Reasoning note the disagreement.
- **Entry count mismatch**: if `.confirmed-bugs.md` has 8 `## Entry N:` headers, the output table must have 8 rows. Preserve the input identifiers; do not silently repair the Phase 4 report.

## Severity validation checklist

Before finishing, verify:

- One row per `## Entry N:` header in `.confirmed-bugs.md` (no missing, no extra).
- Every Severity is one of `Critical` / `High` / `Medium` / `Low` / `—`.
- Every `REPRODUCED`, `ENV_LIMITED`, or `MASKED` row has a four-tier Severity.
- Every `FALSE POSITIVE`, `NEEDS MORE INFO`, `DROPPED`, `PENDING REPAIR`, `DEFERRED`, or `INCOMPLETE` row has Severity `—`.
- Every non-`—` Reasoning names at least one consequence (what goes wrong) and one surface (where it's triggerable from).
- Every `REPRODUCED` row has a Likelihood of `High` / `Medium` / `Low` and a Conditions sentence that supports it. Every other row has `—` in both columns.
- Summary entry classes add up to Total entries, and severity counts add up to reproduced bugs plus masked or environment-limited findings.
- `.confirmed-bugs.md` is unchanged (mtime not bumped, content not edited).

Only after every check above passes, write `.summary-findings.md`.

## Findings summary

The findings fragment lets a developer see in seconds what broke, how, and how solid each result is. Specular prints the counts, severities, links, and prior reports itself; the fragment supplies only the words. Base it only on statements explicitly supported by `.confirmed-bugs.md`. Do not use `.bug-severity.md` as a source for this fragment.

Include every entry whose leading canonical Status is `REPRODUCED`, `MASKED`, or `ENV_LIMITED`. For each entry, provide:

- the stable finding ID;
- a short, plain title naming the observable effect and trigger. Prefer about 10 words. Keep conditions that determine who is affected, even if the title needs more words. For example, "A leader stepping down can crash clusters of five or more nodes". Leave code identifiers to the detailed report.
- the canonical Status, and
- a `Caveat:` when needed. Prefer about 15 words. Preserve material limits such as configuration, timing, rarity, modifications, incomplete searches and named masks. The Reproduction column links the least assisted successful method to its test. Trial counts belong in the detailed evidence. Keep the conditions that determine applicability in the short title. Omit the caveat if nothing needs qualification.

Do not list or describe other dispositions; Specular lists them from the report.

Use plain language. Keep stable IDs only in the required ID field. Omit discovery methods, candidate counts and internal status breakdowns from titles, conclusions and caveats. Describe how to reproduce the symptom and retain important limits on the evidence.

### Findings fragment schema

Write `.summary-findings.md` with exactly this section order:

```markdown
<one or two sentences on what breaks in practice and when, without repeating counts or listing findings one by one>

## Findings

- **<ID> — <short title>** — Status: `<REPRODUCED | MASKED | ENV_LIMITED>`. Caveat: <short phrase>.

## Validation limits

- <limitation recorded in .confirmed-bugs.md that applies to the run as a whole, not to one finding>
```

When there are no impact-bearing entries, write `No bugs were confirmed.` under `## Findings`. When the input records no run-wide validation limits, write `No run-wide validation limits were recorded.` under `## Validation limits`. A limitation that concerns one finding is that finding's caveat, not a validation limit.

The validation-limits section may summarize unavailable dependencies or tools, component-only validation, and similar conditions already recorded in the input. Do not inspect logs or modeling artifacts to infer additional limitations.

### Findings fragment boundaries

- Do not include Severity labels, likelihood labels, severity counts, or the reasoning for either rating.
- Do not include internal reproduction tiers or levels.
- Do not include URLs, Markdown links, source paths, or heading anchors.
- Do not add trigger steps, code locations, repair advice, or new technical analysis.
- Do not choose only the most important findings; include every `REPRODUCED`, `MASKED`, and `ENV_LIMITED` entry.
- Do not soften `MASKED` or `ENV_LIMITED` into `REPRODUCED`; preserve the canonical Status.
- Do not restate a finding's caveat as a validation limit.

## Findings summary validation checklist

Before finishing, verify:

- One or two sentences on what breaks appear before `## Findings`, without counts.
- `## Findings` appears before `## Validation limits`.
- Every `REPRODUCED`, `MASKED`, and `ENV_LIMITED` input entry appears exactly once with its ID, a concise title that preserves applicability, and its Status.
- Every caveat and validation limit is explicitly supported by `.confirmed-bugs.md`, and no limitation appears both as a caveat and as a validation limit.
- No other disposition is listed or counted.
- No Severity, Likelihood, internal reproduction level, URL, or Markdown link appears in the fragment.
- `.bug-severity.md` remains complete and unchanged after its validation.
- `.confirmed-bugs.md` remains unchanged.
