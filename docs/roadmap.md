# Roadmap and acceptance evidence

The first priority is a coherent complete manuscript generated with local models.
Illustrations follow text acceptance. Completing individual chapters or passing
model controls does not establish that a novel is publishable.

## Manuscript reliability

| Work | State | Required evidence |
| --- | --- | --- |
| Persistent chapter recovery, source-grounded editorial checks, automatic editing, and complete exports | Implemented | Continue regression checks and independent inspection of generated books. |
| Exclusive local worker restart recovery, [#87](https://github.com/ProhibitedTV/Novel-Generator/issues/87) | Implemented | OS-held SQLite worker ownership permits immediate recovery of fresh interrupted checkpoints without stealing another exclusive worker's work. See [ownership and validation](worker-recovery.md). |
| Multi-day provider outages, [#96](https://github.com/ProhibitedTV/Novel-Generator/issues/96) | Implemented; persisted recovery controls tested | Successful inference resets consecutive-outage backoff and allowance; unsuccessful calls and other books cannot reset them. Autonomous transport waits indefinitely by default, with an optional explicit retry cap. See [automatic recovery](autonomous-editing.md). |
| Model revision changes, [#90](https://github.com/ProhibitedTV/Novel-Generator/issues/90) | Implemented; cache/routing controls tested | Bind review evidence to installed reviewer/verifier digests and runtime defaults, discard mid-review changes, and persist dedicated model roles. The larger model did not demonstrate superior quality in the recorded controls. See [model evidence and limits](model-review-identity.md). |
| Unintended production text, [#94](https://github.com/ProhibitedTV/Novel-Generator/issues/94) | Implemented; narrow live controls and isolated repair passed | A real chapter synopsis defect was blocked and automatically repaired in a private copy. Intentional metafiction and nonfiction controls passed; selected phrase detection is not exhaustive. Existing chapters are rechecked in final editing. See [scope and qualification](output-artifacts.md). |
| Fresh unattended local pipeline | Qualified for one small custom-fiction sample | The Apricot Boundary completed at 1,375 words on October 11, with matching saved prose and Markdown/Word exports. See [model qualification](current-local-models.md). |
| Whole-book progression across outline batches and continuations, [#75](https://github.com/ProhibitedTV/Novel-Generator/issues/75) | Implemented; live controls and 24-chapter planning qualification passed | Detected the saved repeated resolutions, accepted staged agreements and independent collections, and generated a reviewed replacement plan with an unchanged completed prefix. See [qualification evidence](whole-outline-qualification-2026-10-11.md). |
| Novel-length completion | Pipeline completed; prior editorial acceptance proved insufficient | The Orchard of Borrowed Winters completed at 24 chapters and 59,604 prose words with intact exports. The October 14 independent review identified deed and family-role inconsistencies still present despite the earlier pass. Preserve the original as revision evidence; it is not publication-qualified. See [book-wide acceptance and reconstruction](bookwide-editorial.md). |
| Whole-manuscript editorial coverage | Expanded gate implemented; revised edition required | Separate stable-identity and developmental checks, 253 distant pairs plus 23 neighboring pairs for a 24-chapter book, and independently routed defect verification. Real local-model tests retained the deed and sibling-role defects and accepted distinct documents/partial progress. See [live qualification](bookwide-editorial-qualification-2026-10-14.md). Broader literary quality remains unqualified. |
| Literary quality and variety | Needs broader qualification | Inspect character agency, dialogue and voice variation, scene variety, repetition, pacing, and causal consequences in actual completed prose. Test more than one genre and premise with fresh databases and no human prose edits. |
| Source references and automatic recovery in pair audits | Implemented; failed pair and seven live controls qualified | The original chapter-16/17 contradiction remained blocking; six automatic repair rounds passed the full pair. Final checks accepted coherent travel, corrected beliefs, and document aliases while retaining genuine contradictions. See [local qualification](pair-editorial-qualification-2026-10-12.md). All 23 neighboring pairs subsequently passed for the completed novel. |
| Recovery when structural revisions copy source | Implemented; saved chapter-9 failure qualified | Two automatic repair rounds removed the premature scene and restored chapter length. The resulting 2,490-word chapter and both complete neighboring pairs passed fresh local-model reviews. Other chapters and production prose remained untouched during qualification. See [October 13 evidence](structural-repair-qualification-2026-10-13.md). |
| General book forms | Implemented with limited live evidence | Custom fiction has a fresh small-book completion; the source-aware handbook sample used development checkpoint resumes. Collections and other forms still need their own full pipeline qualifications. |

The global planner and review distinguish repeated endings from legitimate
aftermath, staged decisions, motifs, and independent collection pieces. An
unsupported review cannot require a rewrite. An unresolved required defect
cannot be turned into a completion flag by increasing a budget or skipping a check.

## Literary production engine: next qualification sequence

[Issue #129](https://github.com/ProhibitedTV/Novel-Generator/issues/129) is the
release gate. Keep the original 24-chapter, 59,604-word Orchard edition immutable.
Evaluate future editions by independent review of their actual prose, not by
agreement between prompts or the number of automatically approved chapters.

1. **Current-source continuity first.** Derive facts from actual prose, bind
   events to the chapter digest and an exact passage, and keep objective events
   separate from character beliefs. Rebuild the accepted prefix after revision.
   The version-1 reducer covers object identity/destruction and explicit
   knowledge acquisition. It accepts only adjudicated forward-story events;
   approved events can now be saved as revision-bound references in the run's
   existing event history. The qualification report exposes stale chapters and
   conflicts without copying their prose. The opt-in adjudication service uses
   two distinct installed model digests and discards unsupported or ambiguous
   proposals. It is not enabled in drafting. Real two-model accuracy and
   performance qualification is still open.
   Use the synthetic [local continuity screen](../examples/qualification/continuity_screen.py)
   to measure matched cases, false clears, false escalations, token use and
   latency before adding model calls. Use the separate 32/64-chapter
   [retrieval benchmark](longform-benchmark.md) to test whether the source is
   retrieved in the first place.
2. **Resume a production worker, not a prompt demo.** Run a fresh three-chapter
   autonomous job in an isolated database with an installed local model. Keep the
   same brief and model for baseline and candidate. Include an explicit object
   state change, a legitimate discovery, and a later callback that must preserve
   both. Log token and VRAM usage, retries, repair count, restart/resume results,
   completion within the agreed word band, and matching DOCX/Markdown prose.
3. **Plan in layers without re-planning the past.** Persist scene/beat goals and
   unresolved obligations as work products beneath the existing book/chapter
   plan. Replan only the unwritten suffix. Add chronology and relationships to
   the narrative state only after measuring contradictions and false alarms for
   those event types. Outlines and retrieved summaries are hints, not facts.
4. **Improve the reading experience.** Compare blinded excerpts for character
   voice, scene purpose, consequence, pacing and payoff. Report findings with
   citations and preserve intentional stylistic choices. Keep independent
   review and bounded passage repair; add a new model role only when it beats
   the baseline at a measured cost. Track quality on private manuscript copies.
5. **Qualify Orchard, then a different book.** Require 24 chapters, 54,000–66,000
   prose words, source-current editorial evidence and clean exports. Independently
   inspect the original failure locations and sample intact callbacks, distinct
   voices, scene changes and the ending. Test a second premise before claiming
   broad literary quality or scaling to 80,000–160,000 words.

Use an activated development environment on Anubis with the installed model:

```powershell
python examples/qualification/continuity_screen.py --model qwen3.5:9b --context-tokens 8192
```

This command only sends synthetic passages to loopback Ollama. It does not load
a manuscript, change a database, pull a model or qualify a release.

## Optional illustrations

The image settings and text-only metadata foundations are implemented. Continue
with rendering and its outputs in this dependency order:

1. [#38: Local image generation settings](https://github.com/ProhibitedTV/Novel-Generator/issues/38) and [#39: Extract chapter IMAGE PACK metadata](https://github.com/ProhibitedTV/Novel-Generator/issues/39): implemented with disabled defaults, explicit connection testing, source-bound metadata, downloadable extraction evidence, and warnings for absent/malformed packs. See [setup and qualification](local-images.md).
2. [#40: Post-text image rendering](https://github.com/ProhibitedTV/Novel-Generator/issues/40) and [#41: Rendered image artifacts](https://github.com/ProhibitedTV/Novel-Generator/issues/41): implemented with sequential requests, persisted seeds/model and per-image checkpoints, explicit timeouts, verified image/sidecar artifacts, and accepted manuscript input.
3. [#42: Image manifest export](https://github.com/ProhibitedTV/Novel-Generator/issues/42) and [#43: Run image gallery](https://github.com/ProhibitedTV/Novel-Generator/issues/43): implemented with source/settings fingerprints, successful/failed/skipped requests, resolving artifact downloads, grouped thumbnails, and stale-output warnings. See [qualification](image-rendering-qualification-2026-10-14.md).

[#44: Cover prompt pack](https://github.com/ProhibitedTV/Novel-Generator/issues/44)
is implemented independently of rendering. The local qualification produced
three source-grounded concepts for the accepted small book and reused the pack
without changing prose or text exports. See [setup and qualification](cover-prompts.md).

An image-provider failure must preserve the accepted text and completed exports.
Protocol, persistence, pipeline integration, and browser gallery checks are
qualified with synthetic image fixtures. Actual image-model/GPU qualification and
illustration quality remain outstanding; images stay disabled for the revised novel.
