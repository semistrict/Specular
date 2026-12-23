# Bug Confirmation and Reproduction

Confirm that ONE finding — from model checking or code review — is a real bug, then reproduce it in the actual system. This skill is **single-finding**: it is the methodology for the one finding you are handed. Confirming a whole batch — consolidate the sources, apply this skill to each finding, then aggregate — is a thin loop the pipeline wraps around it (the parallel mode does it in code; the single-agent mode via an orchestration prompt). This file adds no batch logic.

## Flow

The finding goes through two phases in order: investigation (Phase 1) and reproduction (Phase 2). **Phase 1 only gathers evidence** (into `investigation.md`) and makes NO verdict — with one exception, the single pre-filter below. **The verdict is decided after Phase 2**, from the investigation record plus the reproduction result, per the decision table.

**The only pre-filter (a Phase-1 drop): code-review × known.** For previously unconfirmed candidates, drop before Phase 2 **only** if the finding is code-review-sourced **AND its novelty is `KNOWN`**: an existing issue / PR / CVE / advisory (or a prior Specular dataset entry) already reports this defect, whether it is open, fixed, or closed without a fix (an already-reported bug is not a *new* bug). It is a duplicate of an existing report, not a new find. Mark `Status: DROPPED (code-review × known, cite: <URL/dataset-id>)`, write no `repro/` test. A `PARTIALLY KNOWN` finding is never dropped: its new part still needs confirmation. The novelty classes are defined in Step 3 of [Phase 1](phases/01-investigation.md). Everything else proceeds to Phase 2 unfiltered: MC-found *with an actual counterexample* (whatever its novelty), or any code-review finding that is `NEW` or `PARTIALLY KNOWN`. A model-checking run that returned **no violation** is code-review-sourced (not MC-found); a `Scenario`/`MC` label alone never exempts a finding.

| # | Phase | When it runs | Output it adds |
|---|-------|---|---|
| 1 | [Investigation](phases/01-investigation.md) | Always | `investigation.md` — evidence only (code audit, reachability, developer knowledge, known-status). No verdict, except a code-review × known drop. |
| 2 | [Reproduction](phases/02-reproduction.md) | Unless dropped (code-review × known) | `repro/test_bug*` + **the verdict** (decided here from the investigation record + reproduction result), or a semantic repair-request draft for a cited artifact |

**Confirmation loop.** When reproduction concludes — with a citation — that a counterexample is a spec / fault-model / invariant **artifact** rather than a real bug, it does not drop the finding. It emits a semantic repair-request draft (`PENDING REPAIR`) that hands the finding back to Phase 3 for a scoped repair. A per-finding worker never allocates an RR id or writes the shared queue: the invoking dispatcher validates the draft, stamps lifecycle fields (including the immutable candidate `finding_id`), and publishes the final request. `bug_id: Bug N` is only a report label, never request identity. Phase 3 and the orchestrator then follow `references/repair-request-format.md`; a scoped confirmation worker continues the existing evidence it is given instead of starting from scratch. The orchestrator caps the loop at a fixed number of rounds and files any still-open repair request under `repair-requests/deferred/` for a developer (the `DEFERRED` disposition is the orchestrator's, never your verdict).

## Per-bug output schema

**Confirmation bar.** A finding is a confirmed bug only if it is (1) **reachable** — the triggering state is reached through the real interface or an admissible model-counterexample step, never a fabricated/unreachable pre-condition — and (2) has a **consequence** — a real consumer/caller experiences a wrong outcome. `REPRODUCED` = consequence demonstrated. A real-but-here-untriggerable consequence may be confirmed by a sound argument that production exhibits it (name the env limitation) as `ENV_LIMITED` — never as `REPRODUCED`. When a bar fails, split the "no live harm" cases — do not lump them all into FALSE POSITIVE: (a) **not a defect at all** (documented/intended/nothing-reads/fabricated) → `FALSE POSITIVE`; (b) a **real defect whose consequence is currently masked** by a safeguard / downstream mechanism (sync/loopback/resend/guard) / a discarded output / a *separate* bug → `MASKED` (a *finding*, see below), naming the mask; (c) an **MC counterexample that flags a benign state** the correct code never treats as bad → hand back to repair (`INVARIANT`); and an unreachable-trigger MC finding → repair (`FAULT_MODEL`/`SPEC_REPAIR`) as `PENDING REPAIR`. WIP status and "maybe intended" are never part of this judgment — developer intent counts only as evidence about whether a consequence exists.

**Update findings.** For a finding attributed to a source update (incremental CI), a cost that users pay under the new revision and not under the old one (added latency, lost availability, stalled progress, wrong or lost data) is a consequence even when no single call returns a wrong value. Such a difference is intended only when the update's purpose plainly requires that cost; tests, comments, or documentation that the update changed to match the new behavior do not show intent. If you cannot settle whether it is intended, decide on the demonstrated cost, not on presumed intent.

**The finding tier.** `REPRODUCED` is a confirmed **bug** (live consequence demonstrated). `ENV_LIMITED` (real defect, argued but untriggerable here) and `MASKED` (real defect, consequence masked today) are **findings** — real anomalies that are not confirmed live bugs but could bite if the mask is removed or the env allows the trigger. Findings are surfaced separately, never discarded as false positives.

**Decision table — settle top-down.** A brief recap of each verdict's bar.

| Verdict | Tier | Settle here when |
|---|---|---|
| `REPRODUCED` | bug | You triggered the live harm through a real interface / an admissible CE step, and a real consumer/caller observes the wrong outcome. |
| `MASKED` | finding | Real defect, but you PROVED a safeguard / downstream mechanism (sync / loopback / resend / guard) / a discarded output / a *separate* bug currently masks the consequence — name the mask. |
| `ENV_LIMITED` | finding | Real defect with a SOUND argument production exhibits it, but this environment cannot trigger it (needs a real cluster / hardware / timing) — name the env limit. |
| `PENDING REPAIR` | MC → repair | (MC only) the counterexample needs a state the code cannot reach, or flags a benign state — a spec / fault-model / invariant artifact. Cite it and emit an RR (`SPEC_REPAIR` / `FAULT_MODEL` / `INVARIANT`). |
| `DROPPED` | pre-filter | Code-review-sourced AND `KNOWN`: an existing issue / PR / CVE already reports this defect (decided in Phase 1, before reproduction). Cite it. |
| `FALSE POSITIVE` | not a bug | Not a defect at all — documented / intended (for an update finding, only as the update-findings rule above allows), nothing reads the value, or a fabricated / unreachable trigger. |
| `NEEDS MORE INFO` | fallback | You genuinely cannot decide even after investigation + reproduction. The last resort — never a shortcut past a row above. |

### Write a report a maintainer can use

Start a single-finding response with `- **Title**: <what goes wrong and when>`. Use a single plain-text line. In a batch report use this title directly in the Entry heading. Do not repeat the title in the body. Keep the following metadata short. Put search history and extended evidence at the end.

- **Source**: `MC` only if model checking produced an actual counterexample (a violation trace) for this finding; otherwise `Code Review`. A finding whose model-checking run returned *no violation* is **not** MC-sourced even if it was checked under a named `Scenario`/`MC` config — record it as `Code Review` (cite the issue/Scenario), noting the no-violation result.
- **Novelty**: `NEW`, `PARTIALLY KNOWN`, or `KNOWN` — the determination the Phase 1 prior-report search and novelty check (Steps 2–3) already make; just record the outcome here. A `KNOWN` value MUST carry a citation and fix-status: `KNOWN (cite: <URL or dataset-id>; fix-status: unfixed|fixed)`; `fixed` only when a fix is merged, so an open PR or an issue closed without a fix is `unfixed`. A `PARTIALLY KNOWN` value MUST carry a citation and say which part is already known and which part is new: `PARTIALLY KNOWN (cite: <URL, dataset-id, or file:line>; known: <what is already reported>; new: <what is not>)`.
- **Status**: REPRODUCED / ENV_LIMITED / MASKED / FALSE POSITIVE / NEEDS MORE INFO / PENDING REPAIR (`DEFERRED` is set by the orchestrator, not you, when the repair loop is exhausted)
- **Repair request**: RR-NNN if this finding was handed back to Phase 3 (omit otherwise)
- **Location**: file:line

Specular keeps the full record for follow-up and publishes only confirmed bugs. Use the internal ID and discovery method only in the required metadata and exact file paths or captured output. Use the observable symptom for the title and for references to related bugs.

For a defect, write these sections in order. Each entry must stand on its own.

1. **Impact**. Lead with the outcome for a real caller, what is affected and whether it recovers. Separate observed harm from conditional consequences. Name the mask or environment limit where applicable.
2. **Trigger scenario**. Give the shortest faithful sequence, starting with the required configuration, version, topology or fault. Describe what it would take to hit this in real use, in whatever terms fit this system, such as setup, input, workload, timing or faults. Where the source shows whether that is typical, say so. If it is unclear, say that instead of guessing. Use a numbered list or a timeline table for interacting threads or nodes.
3. **Root cause**. Connect the relevant code at `file:line` to the observed behavior. Explain why the expected protection fails.
4. **Reproduction**. Give the test path, exact command, method, any source modification, and the key lines of actual output. Contrast the observed behavior with the expected behavior. Report a control separately when available.
5. **Suggested fix**. Give the narrow correction or mitigation supported by the evidence. Say whether it was tested.
6. **Supporting evidence**. This section stays in the internal record. Put all conditions required to understand and reproduce the bug in the sections above. Keep the developer-intent investigation, cited prior-report search and its limits, reachability checklist, escalation levels, attempts, controls and full logs here. Link captured logs by path when available. Preserve any output that is not saved separately. Record the engineering principle used when there is no developer commentary.

For `REPRODUCED` include this two-column table directly under **Reproduction**, with one row per measured batch on the affected code. The exact method names for levels 0 through 3 are `Public API`, `Controlled timing`, `State injection` and `Source timing hook`. Report observed triggers over total trials, including unsuccessful batches. Use `Yes` only when a trigger was observed but no trial count was recorded. Never invent counts or include negative controls in this table.

```markdown
| Method | Reproduced |
|---|---|
| Public API | 0/20 |
| Controlled timing | 3/5 |
```

For other dispositions, lead with the decision and the evidence or blocker. Include relevant attempts and repair references. Omit inapplicable sections. Never present an unconfirmed scenario as a reproduction.

For an unresolved real defect, also write `issue.json` in your finding work directory using the [Persistent Findings format](references/persistent-findings.md).

## Batch Mode Constraints (CRITICAL)

This pipeline runs `claude --print` (non-interactive batch). The harness exits at `end_turn`; any timer/wakeup registered before that is silently dropped along with it. Reproduction tests, build steps, and TLC runs that need waiting must block in the same turn.

- ❌ **Do NOT use `ScheduleWakeup`, `CronCreate`,** or any tool whose semantics is "schedule me to be re-invoked later." The phase will appear to succeed (exit 0) but reproduction will be left half-done.
- ❌ **Do NOT end your turn** while a reproduction test, compile step, or TLC run is unfinished and unobserved.
- ❌ **Do NOT run a reproduction test or build without an outer `timeout -k`.** Reproduction tests deliberately exercise concurrent / racy code paths — they can and do deadlock, and some build tools ignore `SIGTERM`. Always wrap with a kill grace and closed stdin: `timeout -k 10s 5m cargo test ... < /dev/null`, `timeout -k 10s 10m ./repro.sh < /dev/null`, etc. A fired timeout is a finding (likely the bug you're chasing), not a failure to retry.
- ❌ **Do NOT leave PTY stdin open or background daemons/tasks alive.** In harnesses that run shell commands in a PTY (such as `agy`), build tools like `./gradlew` can hang after `BUILD SUCCESSFUL` waiting on terminal stdin EOF or leave a persistent daemon holding the PTY open, which blocks the CLI from exiting even after you write your final response. Always redirect `< /dev/null` (and pass `--no-daemon --console=plain` for Gradle), set a notification timeout on backgrounded shell commands, and stop/cancel any lingering background tasks before ending your turn.
- ❌ **Do NOT block on a log marker.** A subprocess killed by SIGTERM (e.g., its own `-t` budget hit, OOM) exits without writing any natural-termination marker, so any wait that watches for a log token can spin forever on a static file. Use a PID-based wait instead.
- ✅ **Block in the same turn**: `Bash` with `wait $PID`, `timeout 30m ...`, or — for any backgrounded long-running job launched via `scripts/infra/start_background.sh` — `scripts/infra/wait_for_pid.sh --pid-file out.log.pid --timeout 1h --log out.log` (blocks on PID, immune to SIGTERM-without-marker).

See `../tla-checking-workflow/guide.md` Phase 2 "Batch Mode Constraints" for full rationale.

## Additional References

For examples beyond the built-in ones, see the [Specular case-studies repository](https://github.com/specular-org/specular-case-studies) which contains 60+ completed case studies across distributed systems, consensus protocols, and concurrent data structures.
