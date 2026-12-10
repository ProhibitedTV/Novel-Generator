# Unattended novel generation

Choose **Autonomous** on the project run form (the UI default), or send
`quality_profile: "autonomous"` when creating a run through the API. API callers
that omit the profile retain balanced behavior. Autonomous runs disable outline
approval and enable developmental rewriting automatically.

The workflow generates a story bible and, for books longer than four chapters,
first saves a compact plan for the entire book. Detailed batches of at most four
chapters follow this plan and the actual final chapter number, so a batch boundary
does not become another book ending. If a batch remains
invalid after its JSON repair, the planner divides it into smaller requests down
to a single chapter. Every accepted batch is saved immediately. Resume reuses
validated batches when the brief, canon, model, and preceding outline still match;
it does not regenerate the entire plot after a later interruption. An invalid
single chapter stops with its validation error, rather than substituting a plot.

Before drafting, a separate local editorial route reviews the entire ordered
outline, including reused plans. It checks for repeated irreversible decisions,
first events, discoveries, and resolutions. An independent verification pass
checks any allegations before requesting a replacement plan. Proposed agreements,
ratification, and enactment can be separate advances; collections and handbooks
can revisit structures without sharing fictional canon. Every replacement plan
must pass the same review. Spine, batch, and review checkpoints include the author
contract, source plan, and model controls in their cache identities.

To repair a saved plot, use the run's regeneration form and select **Rebuild the
outline from this chapter, preserving earlier completed chapters**. API callers
can set `source_run_id`, `resume_from_chapter`, and `rebuild_outline: true` on
`POST /api/runs`. This creates a new continuation with the same story bible,
preserved completed predecessor chapters, and a newly planned suffix. Completed
predecessors must have prose, summaries, and continuity checkpoints. Their outline
records are locked even during pacing repairs. The original run and repair history
remain available. A defect entirely within the preserved prefix requires an earlier
restart boundary; it cannot be corrected by silently changing its plan.

It then drafts each chapter
and reviews its actual prose against the author brief, canon, prior story state,
adjacent chapters, and assigned ending. Nearby prose or repetition defects with
unique, contiguous quotations can be repaired within their complete paragraphs
(up to 250 words), preserving surrounding text exactly. Other problems trigger
a complete chapter revision. Both paths require another review before generation
continues. Reviews must cover all
requested chapters, explicitly answer every required check, and quote real prose
for each problem; missing checks and invented quotations cannot count as passes.
Once general and length defects are resolved, a separate stable-identity audit
must also pass before the draft can feed later chapters. It compares complete
prose with established character and relationship canon, independently verifies
proposed defects, and rechecks any repairs. At final editing, unchanged identity
evidence can be reused; changed source or canon invalidates it. Previously
completed chapters still receive the final identity gate.

Cancellation checks refresh only cancellation/status controls. They preserve
pending prose, story-bible, and outline edits instead of expiring the source
after review context has been built. Externally saved cancellation remains
effective, and preserving a draft never grants it editorial acceptance.
New checkpoints and stage attempts also update the worker's loaded history
directly; reading fresh recovery evidence no longer requires a full run refresh.

Review prompts label the actual prose by chapter and paragraph. Reviewers can
cite `evidence_paragraphs` instead of copying dialogue: the application validates
the references and attaches the exact source paragraphs to the diagnosis.
Invalid, repeated, or reversed references are rejected. The stored manuscript
does not contain these review-only labels, and prose is not duplicated in the
review prompt. Direct quotations remain supported for unnumbered excerpts.
Omission markers in quotations are supported only when every retained excerpt
appears verbatim in the correct chapter and in order.
Dialogue quotation-mark formatting may differ; cited words and their order
must still match. This does not permit paraphrases or invented quotations.
Reviews have up to three validation-correction attempts with the source prose
retained. A chapter reviewer must judge the assigned stopping state and cannot
order a future chapter to supply the current chapter's payoff.

After the existing manuscript editing passes, the system reconstructs summaries
and continuity chronologically from the revised text. It reviews every final
chapter again and audits the book's structure, central promises, and ending.
Each chapter is checked in full; the whole-book audit uses a compact chapter map,
ending debt, and the full final chapter. Model context overflow stops the run
instead of silently discarding prose. Repairs invalidate affected review and
continuity caches. Final exports and completed status require all checks to pass,
chapter lengths to meet their ranges, and total length to fall within 10% of the
requested target. Impossible chapter-range/target combinations are rejected
before queueing.

No human approval or editing step is required in this workflow. Automatic checks
are still model judgments and cannot establish that every narrative defect has
been detected. Small local models may fail to produce an acceptable manuscript;
the software reports that failure rather than presenting it as a finished book.

## Local models and repair limits

Select an installed Ollama model for the run. Task routing exposes separate
**Automatic editorial review** and **Automatic editorial repair** stages, so a
different local model can review and revise the draft. Leave all stage providers
on Ollama to keep manuscript processing local. Configure sufficient context for
the full chapter plus canon and adjacent prose.

Environment settings bound the extra work:

- `AUTONOMOUS_CHAPTER_REPAIR_ATTEMPTS=12`: repair attempts per chapter during drafting.
- `AUTONOMOUS_PROSE_REPAIR_ATTEMPTS=12`: separate prose/repetition repair attempts per chapter in each draft/final phase.
- `AUTONOMOUS_MANUSCRIPT_REPAIR_ROUNDS=24`: maximum full-chapter final repair attempts per chapter. The book-wide sweep ceiling is this value times the number of chapters; separate targeted/prose limits still apply.
- `AUTONOMOUS_OUTLINE_REPAIR_ATTEMPTS=4`: whole-book planning rounds, accepting values from 1 through 24.

The chapter and manuscript limits accept values from 1 through 100. These are work budgets, not time limits;
a run may take multiple days. Attempts are persisted before generation;
restarting or resuming does not erase the used budget. A final-stage checkpoint
resumes acceptance checks without repeating earlier drafting and editing. An unchanged or empty
revision stops with diagnostics. A provider interruption can be resumed using
the remaining budget. A chapter that exhausts its budget requires a new run or
an explicitly increased configured limit, ideally with a more capable local
model. Restart the worker after configuration changes.

The draft editor also saves a handoff checkpoint. Once automatic editing starts,
resume skips the earlier drafting and general revision passes and rechecks the
latest saved prose directly. Existing repair history supplies this checkpoint
for older runs. Historical prose-only repairs count toward the prose budget;
other repairs count toward the chapter budget. Neither counter is reset.

Repeated evidence phrases are mapped to every matching paragraph instead of
forcing a whole-chapter rewrite. Numbered paragraph references also support
separate edits even when the evidence uses omission markers. One occurrence may
remain unchanged while the redundant occurrences are revised; an entirely
unchanged chapter is still rejected, and all accepted edits receive fresh reviews.

Repairs address structure, causality, character, and ending defects first, then
length, then prose and repetition. Deferred issues remain in diagnostics and the
next review checks the revised text again; deferral never counts as acceptance.
Up to eight separate passages can be edited in one attempt. Overlapping reports
are combined, intervening prose stays unchanged, and a failed passage leaves the
saved chapter untouched. Returning to an earlier rejected version stops the run
with a cycle diagnostic instead of spending days alternating between drafts.

If a whole-chapter revision still ignores a compression target, the editor
compresses ordered passages with measured word budgets. Each passage has at most
two attempts, and a chapter has at most 32 compression passages. Text is never
mechanically clipped to pass the count. The assembled chapter must pass fresh
continuity and editorial checks. Rejected review JSON is retained in diagnostics.

## Outputs and verification

Successful runs export Markdown, DOCX, QA, and an
`autonomous-quality-report.json` containing the manuscript hash, review history,
and repair attempts. Failed runs retain this diagnostic report and all saved
chapter work, without generating final manuscript exports. Previous chapter
versions live under the run's `editorial-history` artifact directory.

Run a real local smoke test in its own database:

```powershell
.\.venv\Scripts\python.exe -m novel_generator.services.local_verification --model gemma4:latest --profile autonomous
```

For a 60,000-word target, add `--chapters 24 --words-per-chapter 2500`.
This can take many hours. A short smoke test verifies execution of the workflow;
it does not qualify a model for an entire novel.

For your own book, use the project UI or pass a JSON file containing the same
fields accepted by the project API:

```powershell
.\.venv\Scripts\python.exe -m novel_generator.services.local_verification --model qwen2.5:7b --review-model gemma4:latest --revision-model qwen2.5:7b --project-file examples/novels/fantasy.json
```

`--project-file` replaces the sample premise, author brief, chapter count, and
word targets. Its provider routing is replaced with Ollama routing; the model
flags control the installed local models used for this run. Examples for
fantasy, romance, and horror live in `examples/novels`. They are starting briefs,
not claims that these models have passed full-novel qualification in those genres.
The command keeps its own database and artifacts in the printed output directory.

For ordinary multi-day use, create the project in the web UI and keep the worker
running. Closing the browser does not cancel generation. Keep Windows awake;
after a worker interruption, use the run's recovery controls to resume saved
work. A final-stage resume rechecks the manuscript instead of drafting it again.
Increasing the work budget cannot compensate for a model that repeatedly fails
the same requirements; the diagnostic report shows the repairs and model routes.

Temporary provider transport failures schedule an automatic retry after the
request-level retries are exhausted. The saved cooldown starts at 30 seconds and
increases to 15 minutes, survives worker restarts, and leaves other queued jobs
eligible to run. `PROVIDER_RECOVERY_ATTEMPTS=-1` (default) keeps waiting for
transport recovery without requiring a manual resume, even after multi-day
outages. A positive value caps consecutive recoveries since the last successful
saved model call; 0 disables them. Existing `.env` values are honored, so change
a previously configured value of 96 to -1 before starting the worker if indefinite
waiting is desired. Cancel remains available during cooldown. Useful
inference resets the cooldown and retry allowance for a later outage; scattered
outages over a multi-day book do not consume a lifetime allowance. Failed,
interrupted, or unfinished calls do not reset it, and all retry history remains
saved. Cancel remains available while waiting. Missing models,
invalid output, and editorial failures do not trigger transport recovery. An
unsaved automatic revision interrupted by transport does not consume an editorial
repair attempt; the interruption still counts toward the transport recovery limit.

Evidence-anchored causal repairs now edit only cited paragraphs, using the chapter context as read-only input. These repairs have a persistent, separate `AUTONOMOUS_TARGETED_REPAIR_ATTEMPTS` budget (default 12 per chapter per phase). Historical full-chapter attempts remain counted; no budgets are reset. Every candidate still receives a full review, and ungrounded or oversized repairs fall back to the existing chapter budget. Quotation formatting and omitted excerpts can map to separate source paragraphs without changing intervening prose.

Coupled defects now use one coordinated JSON edit set for all grounded non-length issues. This prevents causal revisions from starving repetition repairs and lets the editor remove a wholly redundant passage. Every selected id must appear exactly once, all replacements are validated before saving, and text outside selected spans is unchanged. Coordinated attempts have their own persisted strategy bucket using the existing targeted limit; historical attempts and cycle checks remain intact. Missing ids, duplicate ids, oversized responses, and deleting every selected passage fail validation, with two correction retries. This is a new edit strategy, not automatic manuscript acceptance.


## Overnight qualification

For a shorter end-to-end fiction qualification, using an already installed local
model and a new output directory, run:

```powershell
python -m novel_generator.services.local_verification --model gemma4:latest --chapters 8 --words-per-chapter 1500 --output-dir artifacts/overnight-fiction
```

For a full novel qualification, use 24 chapters at 2500 words instead and a
different output directory. These are target lengths, not time estimates.
The isolated driver now follows the same persisted transport cooldown and
automatically reclaims the run when the provider returns. It prints a waiting
diagnostic rather than terminating during an outage. Start with the chosen
models installed and the provider reachable. A process or host restart still
requires restarting the CLI with its original arguments plus `--resume`;
use the supervised Compose worker for automatic process-restart recovery.
A terminal editorial failure is reported rather than silently accepted. Inspect
`report.json` and the manuscript directory after the command settles.
Do not run competing GPU-intensive qualification and production jobs.

During final editorial sweeps, a changed supporting passage defers only the
stale diagnosis group. Other source-current groups remain eligible. Every
subsequent sweep refreshes the ledger and rechecks affected source/context
fingerprints. This avoids spending a single global 24-sweep allowance on a
24-chapter book where an edit may invalidate book-wide evidence after just one
chapter. Individual strategy budgets remain persisted and bounded; no review
is waived.

The completed qualification report includes `qualification_evidence`: elapsed
wall time across resumes, stage/provider/model attempt counts and recorded
inference duration, token counts where both provider counters exist, recovery
and repair event counts, observed editorial model identities, and the last
recorded failure. These are historical observations, not inferred throughput or
proof of literary quality. Missing timings and unverified model identities are
not treated as successful evidence. Review diagnostics for private text before
sharing them.

Final editorial sweeps stage local chapter, identity, artifact/source and length
checks before developmental book-context audits, followed by the complete pair
and whole-book audits. Repairs run before advancing to the next expensive tier
when a preceding tier fails; all required reviews still have to pass on the
final source. This avoids spending pairwise inference on a version already
known to require revision.

### Checking callbacks before accepting a chapter

When verified continuity notes point to an earlier chapter, the editor can check
one pair before accepting a newly drafted chapter. With an Ollama review route,
it reads both complete passages and asks for one short quotation from each
chapter before returning a verdict. A `consistent` response with two verified
quotes skips only the detailed early check for that pair. An exact quote
proves provenance, not semantic correctness.
`contradiction`, `unclear`, and malformed answers go to the detailed reviewer.
The fast check cannot request edits: a correction still needs independently
adjudicated source references from both chapters and can change only the new
chapter. After a repair, the check reads the revised prose. Final manuscript
audits and non-Ollama review routes are unchanged.
