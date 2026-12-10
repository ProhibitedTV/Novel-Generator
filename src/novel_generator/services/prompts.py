from __future__ import annotations

import json
import math
import re
from typing import Any

from pydantic import TypeAdapter, ValidationError

from ..models import ChapterDraft, GenerationRun, Project
from ..schemas import (
    ALLOWED_CHAPTER_MODES,
    ChapterContinuityUpdate,
    ChapterCritique,
    ChapterPlan,
    ContinuityLedger,
    DevelopmentalChapterAction,
    DevelopmentalRewritePlan,
    ManuscriptQaReport,
    StoryBible,
    StructuredOutlineEntry,
)
from .genre_profiles import GenreProfile, genre_profile
from .book_specs import book_form_prompt, uses_book_contract


def _chapter_mode_options() -> str:
    return "|".join(sorted(ALLOWED_CHAPTER_MODES))


def _project_genre_profile(project: Project) -> GenreProfile:
    brief = project.story_brief or {}
    return genre_profile(brief.get("genre_profile"))


def _story_bible_genre_profile(story_bible: StoryBible | dict[str, Any]) -> GenreProfile:
    bible = story_bible if isinstance(story_bible, dict) else story_bible.model_dump()
    return genre_profile(bible.get("genre_profile"))


def _genre_profile_payload(profile: GenreProfile) -> dict[str, Any]:
    return {
        "id": profile.id,
        "label": profile.label,
        "description": profile.description,
        "story_bible_focus": profile.story_bible_focus,
        "outline_focus": profile.outline_focus,
        "drafting_focus": profile.drafting_focus,
        "continuity_focus": profile.continuity_focus,
        "lint_focus": profile.lint_focus,
        "qa_focus": profile.qa_focus,
        "genre_contract": profile.genre_contract,
        "default_genre_state": profile.default_genre_state,
    }


def _genre_profile_block(profile: GenreProfile) -> str:
    return json.dumps(_genre_profile_payload(profile), indent=2)


def _quality_profile_value(run: GenerationRun) -> str:
    return str(getattr(run, "quality_profile", "balanced") or "balanced").strip().lower()


def _is_publication_profile(run: GenerationRun) -> bool:
    return _quality_profile_value(run) == "publication"


def _publication_draft_range(run: GenerationRun) -> tuple[int, int]:
    return (max(1, math.ceil(run.min_words_per_chapter * 1.15)), max(1, math.ceil(run.max_words_per_chapter * 1.15)))


def _publication_story_bible_requirements(run: GenerationRun) -> str:
    if not _is_publication_profile(run):
        return ""
    return (
        "- publication profile: define private wants, fears, resentments, tenderness, irrational choices, ordinary relationship friction, and voice contrast for every major character\n"
        "- publication profile: do not let characters function only as disciplines, ideologies, jobs, or exposition engines; each major character needs a non-thematic personal want\n"
        "- publication profile: give the imagery palette a motif budget by naming overused motifs to ration and alternative textures to rotate in later chapters\n"
    )


def _publication_outline_requirements(run: GenerationRun) -> str:
    if not _is_publication_profile(run):
        return ""
    long_book_note = (
        "- publication profile for long books: across 32+ or 64+ chapters, force quiet relationship scenes, political/social scenes, civilian aftermath, and moments of beauty or absurdity between crisis chapters\n"
        if run.requested_chapters >= 32
        else ""
    )
    return (
        "- publication profile: include scene variety as a structural requirement, not garnish; avoid repeating enter-location -> debate-system -> deeper-flaw -> authority-intervenes -> crisis -> breakthrough loops\n"
        "- publication profile: no more than 2 of any 6 adjacent chapters may use the same infrastructure or system-crisis pattern\n"
        "- publication profile: each act must include at least one chapter driven primarily by relationship friction, one by civic/political consequence, and one by aftermath or daily life texture when chapter count allows\n"
        f"{long_book_note}"
    )


def _publication_draft_requirements(run: GenerationRun) -> str:
    if not _is_publication_profile(run):
        return ""
    draft_min, draft_max = _publication_draft_range(run)
    return (
        f"- publication profile draft-long-then-cut target: draft about 115% of the final range now ({draft_min}-{draft_max} words) so a later compression pass can cut repeated explanation and filler back toward {run.min_words_per_chapter}-{run.max_words_per_chapter}\n"
        "- publication profile motif budget: do not lean repeatedly on the same atmosphere words; ration damp, brine, pressure, resonance, structural, truth, memory, guilt, wet stone, copper, and similar signature motifs\n"
        "- publication profile character rule: every major scene must include one ordinary human beat such as fear, jealousy, tenderness, shame, humor, fatigue, private desire, resentment, or contradiction that is not merely thematic exposition\n"
    )


NOVELIST_PROCESS_REQUIREMENTS = (
    "- novelist process: begin with the reader promise, protagonist pressure, and ending promise before adding plot machinery\n"
    "- novelist process: make external events challenge the protagonist's backstory wound, misbelief, desire, and fear instead of treating plot and character as separate tracks\n"
    "- novelist process: build from simple to complex: logline, act pressure, chapter map, scene purpose, draft, then revision\n"
    "- novelist process: every scene needs a purpose, a high moment, an altered state, and a reason it cannot be removed without damaging the book\n"
    "- novelist process: dialogue is not neutral information exchange; each speaker should try to accomplish something under social, emotional, or power pressure\n"
    "- novelist process: developmental structure comes before line polish; diagnose story, character, pacing, continuity, and scene order before treating prose style as the main fix\n"
)


def _chapter_continuity_payload(chapter: ChapterDraft) -> dict[str, Any]:
    payload = chapter.continuity_update or {}
    if isinstance(payload, dict):
        return payload
    return getattr(payload, "model_dump", lambda: {})()


def _story_brief_lines(project: Project) -> str:
    brief = project.story_brief or {}
    profile = genre_profile(brief.get("genre_profile"))
    style_reference = str(brief.get("style_reference", "") or "").strip()
    if len(style_reference) > 1600:
        style_reference = style_reference[:1600].rstrip() + "..."
    approved_canon = []
    for entity in brief.get("approved_canon", []) or []:
        name = str(entity.get("name", "")).strip()
        if not name:
            continue
        kind = str(entity.get("kind", "")).strip() or "entity"
        aliases = ", ".join(str(alias).strip() for alias in entity.get("aliases", []) if str(alias).strip())
        locked = " locked" if entity.get("locked") else ""
        alias_text = f"; aliases: {aliases}" if aliases else ""
        approved_canon.append(f"{name} ({kind}{locked}){alias_text}")
    lines = [
        f"Premise: {project.premise}",
        f"Notes: {project.notes or 'None provided.'}",
        f"Genre profile: {profile.label} ({profile.id})",
        f"Setting: {brief.get('setting') or 'Not specified.'}",
        f"Tone: {brief.get('tone') or 'Not specified.'}",
        f"Reader promise: {brief.get('reader_promise') or 'Not specified.'}",
        f"Protagonist: {brief.get('protagonist') or 'Not specified.'}",
        f"Protagonist backstory: {brief.get('protagonist_backstory') or 'Not specified.'}",
        f"Protagonist misbelief: {brief.get('protagonist_misbelief') or 'Not specified.'}",
        f"Supporting cast: {', '.join(brief.get('supporting_cast', [])) or 'Not specified.'}",
        f"Antagonist: {brief.get('antagonist') or 'Not specified.'}",
        f"Core conflict: {brief.get('core_conflict') or 'Not specified.'}",
        f"Ending target: {brief.get('ending_target') or 'Not specified.'}",
        f"World rules: {', '.join(brief.get('world_rules', [])) or 'Not specified.'}",
        f"Must include: {', '.join(brief.get('must_include', [])) or 'Not specified.'}",
        f"Avoid: {', '.join(brief.get('avoid', [])) or 'Not specified.'}",
        f"Style targets: {', '.join(brief.get('style_targets', [])) or 'Not specified.'}",
        f"Dialogue targets: {', '.join(brief.get('dialogue_targets', [])) or 'Not specified.'}",
        f"Style avoid: {', '.join(brief.get('style_avoid', [])) or 'Not specified.'}",
        f"Revision priorities: {', '.join(brief.get('revision_priorities', [])) or 'Not specified.'}",
        f"Style reference: {style_reference or 'Not specified.'}",
        f"Approved canon: {'; '.join(approved_canon) if approved_canon else 'None approved yet.'}",
    ]
    return "\n".join(lines)


def _flatten_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, dict):
        return " ".join(_flatten_text(item) for item in value.values())
    if isinstance(value, list):
        return " ".join(_flatten_text(item) for item in value)
    return str(value)


def _normalized_terms(text: str) -> list[str]:
    return re.findall(r"[a-z0-9][a-z0-9\-']*", text.lower())


def _filter_canon_registry(
    story_bible: StoryBible | dict[str, Any],
    outline_entry: StructuredOutlineEntry | dict[str, Any],
    continuity_ledger: ContinuityLedger | dict[str, Any],
    plan: ChapterPlan | dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    bible = story_bible if isinstance(story_bible, dict) else story_bible.model_dump()
    entry = outline_entry if isinstance(outline_entry, dict) else outline_entry.model_dump()
    ledger = continuity_ledger if isinstance(continuity_ledger, dict) else continuity_ledger.model_dump()
    chapter_plan = plan if isinstance(plan, dict) or plan is None else plan.model_dump()

    canon = list(bible.get("canon_registry") or [])
    if not canon:
        return []

    context = " ".join(
        part
        for part in [
            _flatten_text(entry),
            _flatten_text(chapter_plan),
            _flatten_text(ledger.get("open_threads")),
            _flatten_text(ledger.get("active_entities")),
            _flatten_text(ledger.get("open_promises_by_name")),
            _flatten_text(ledger.get("world_state")),
        ]
        if part
    ).lower()
    relevant: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    for entity in canon:
        names = [entity.get("name", ""), *(entity.get("aliases") or [])]
        if any(name and name.lower() in context for name in names):
            entity_name = str(entity.get("name", "")).strip().lower()
            if entity_name and entity_name not in seen_names:
                relevant.append(entity)
                seen_names.add(entity_name)

    if relevant:
        return relevant

    active_entities = ledger.get("active_entities") or []
    if active_entities:
        return active_entities[: min(12, len(active_entities))]

    return canon[: min(12, len(canon))]


def outline_summary_from_entry(entry: StructuredOutlineEntry | dict[str, Any]) -> str:
    item = entry if isinstance(entry, dict) else entry.model_dump()
    parts = [
        item.get("objective", "").strip(),
        f"Mode: {item.get('chapter_mode', '').strip()}",
        f"Obstacle: {item.get('primary_obstacle', '').strip()}",
        f"Conflict turn: {item.get('conflict_turn', '').strip()}",
        f"Reveal: {item.get('reveal', '').strip()}",
        f"Cost if success: {item.get('cost_if_success', '').strip()}",
        f"Ending state: {item.get('ending_state', '').strip()}",
        f"Genre state: {item.get('genre_state_change', '').strip()}",
    ]
    return " ".join(part for part in parts if part and not part.endswith(":")).strip()


@book_form_prompt
def build_story_bible_messages(project: Project, run: GenerationRun) -> list[dict[str, str]]:
    profile = _project_genre_profile(project)
    return [
        {
            "role": "system",
            "content": (
                "You are a senior developmental editor building a durable story engine for a full novel. "
                "Return valid JSON only with no markdown fences, commentary, or prose outside the JSON object."
            ),
        },
        {
            "role": "user",
            "content": (
                f"Design a story bible for the novel '{project.title}'.\n"
                f"Total target words: {run.target_word_count}. Requested chapters: {run.requested_chapters}.\n"
                f"{_story_brief_lines(project)}\n\n"
                f"Selected genre profile:\n{_genre_profile_block(profile)}\n\n"
                "Return a JSON object with exactly these keys:\n"
                "{\n"
                f'  "genre_profile": "{profile.id}",\n'
                '  "logline": "string",\n'
                '  "theme": "string",\n'
                '  "act_plan": ["Act I purpose", "Act II purpose", "Act III purpose"],\n'
                '  "cast": [{"name": "string", "role": "string", "desire": "string", "risk": "string"}],\n'
                '  "character_agendas": [\n'
                "    {\n"
                '      "name": "string",\n'
                '      "want": "string",\n'
                '      "fear": "string",\n'
                '      "line_in_sand": "string",\n'
                '      "stance_on_core_conflict": "string",\n'
                '      "relationship_to_protagonist": "string",\n'
                '      "public_belief": "string",\n'
                '      "private_pressure": "string",\n'
                '      "stress_response": "string"\n'
                "    }\n"
                "  ],\n"
                '  "canon_registry": [\n'
                "    {\n"
                '      "name": "string",\n'
                '      "kind": "person|faction|system|project|location|artifact",\n'
                '      "role": "string",\n'
                '      "aliases": ["string"]\n'
                "    }\n"
                "  ],\n"
                '  "conflict_ladder": ["escalation beat 1", "escalation beat 2", "escalation beat 3"],\n'
                '  "world_rules": ["rule 1", "rule 2"],\n'
                '  "core_system_rules": ["system rule 1", "system rule 2"],\n'
                '  "prose_guardrails": ["specific warning 1", "specific warning 2"],\n'
                '  "genre_contract": ["profile-specific promise 1", "profile-specific promise 2"],\n'
                '  "style_profile": {\n'
                '    "narrative_voice": "string",\n'
                '    "sentence_rhythm": "string",\n'
                '    "imagery_palette": ["sensory image or texture rule"],\n'
                '    "dialogue_rules": ["dialogue rule"],\n'
                '    "character_voice_map": {"Character": "voice rule"},\n'
                '    "avoid": ["prose habit to avoid"]\n'
                "  },\n"
                '  "ending_promise": "string"\n'
                "}\n\n"
                "Requirements:\n"
                f"- set genre_profile to '{profile.id}'\n"
                "- genre_contract must adapt the selected genre profile into concrete promises for this specific book\n"
                "- make the protagonist, antagonist, and supporting cast distinct in goal, fear, and moral boundary\n"
                "- each major character agenda must include a stable ideological belief, a private pressure point, and a predictable stress response\n"
                "- include only recurring canonical entities in canon_registry and keep names stable\n"
                "- build a clean escalation ladder toward one primary ending, not multiple competing finales\n"
                + NOVELIST_PROCESS_REQUIREMENTS
                + "- use reader_promise to define what emotional, genre, and intellectual experience the book must repeatedly pay off\n"
                "- if protagonist_backstory or protagonist_misbelief is provided, make it the engine for the protagonist's reactions, bad choices, and final change\n"
                "- include profile-specific story bible focus: "
                + "; ".join(profile.story_bible_focus)
                + "\n"
                "- prose_guardrails must explicitly discourage repeated atmospheric phrasing, thesis-statement endings, zero-cost technical wins, and nonstop alarm escalation without breathers\n"
                "- style_profile must translate the user's tone, style targets, dialogue targets, and style avoid list into reusable rules for later chapters\n"
                "- if a style reference is provided, infer durable craft guidance from it without copying its exact sentences, imagery, names, or distinctive phrasing\n"
                "- character_voice_map must give each major character a distinct pressure behavior, dialogue texture, and default verbal rhythm\n"
                "- style_profile.avoid must include the user's style avoid items plus any generic prose habits that would make the draft sound flat\n"
                "- fold revision_priorities into prose_guardrails, conflict_ladder, and genre_contract so later QA can judge them\n"
                + _publication_story_bible_requirements(run)
                + "- keep the tone and world rules specific enough to govern later chapters"
            ),
        },
    ]


@book_form_prompt
def build_outline_messages(project: Project, run: GenerationRun, story_bible: StoryBible | dict[str, Any]) -> list[dict[str, str]]:
    bible = story_bible if isinstance(story_bible, dict) else story_bible.model_dump()
    profile = _story_bible_genre_profile(bible)
    chapter_mode_options = _chapter_mode_options()
    minimum_setbacks = max(1, math.ceil(run.requested_chapters * 0.3))
    midpoint_start = max(2, math.ceil(run.requested_chapters * 0.4))
    midpoint_end = max(midpoint_start, math.floor(run.requested_chapters * 0.7))
    midpoint_rule = (
        f"- place one major midpoint reversal between chapters {midpoint_start} and {midpoint_end}\n"
        if run.requested_chapters >= 3
        else ""
    )
    return [
        {
            "role": "system",
            "content": (
                "You are a meticulous fiction outliner. Return valid JSON only and make each chapter advance the plot. "
                "Do not repeat the inciting incident, and do not create multiple endings for the book."
            ),
        },
        {
            "role": "user",
            "content": (
                f"Create a {run.requested_chapters}-chapter outline for '{project.title}'.\n"
                f"{_story_brief_lines(project)}\n\n"
                f"Story bible:\n{json.dumps(bible, indent=2)}\n\n"
                f"Selected genre profile:\n{_genre_profile_block(profile)}\n\n"
                "Return a JSON object in this shape:\n"
                "{\n"
                '  "chapters": [\n'
                "    {\n"
                '      "chapter_number": 1,\n'
                '      "act": "Act I",\n'
                '      "title": "string",\n'
                '      "objective": "string",\n'
                '      "conflict_turn": "string",\n'
                '      "character_turn": "string",\n'
                '      "reveal": "string",\n'
                '      "ending_state": "string",\n'
                '      "outcome_type": "win|setback|reversal|compromise",\n'
                '      "primary_obstacle": "string",\n'
                '      "cost_if_success": "string",\n'
                '      "side_character_friction": "string",\n'
                '      "independent_side_character_move": "string",\n'
                '      "concrete_ending_hook": {\n'
                '        "trigger": "string",\n'
                '        "visible_object_or_actor": "string",\n'
                '        "next_problem": "string"\n'
                "      },\n"
                f'      "chapter_mode": "{chapter_mode_options}",\n'
                '      "civilian_life_detail": "string",\n'
                '      "emotional_reveal": "string",\n'
                '      "ideology_pressure": "string",\n'
                '      "genre_specific_beats": ["profile-specific beat 1", "profile-specific beat 2"],\n'
                '      "genre_state_change": "string"\n'
                "    }\n"
                "  ]\n"
                "}\n\n"
                "Rules:\n"
                f"- return exactly {run.requested_chapters} chapters numbered 1 through {run.requested_chapters}\n"
                "- chapter 1 should contain the true inciting incident once and only once as the main discovery beat\n"
                + NOVELIST_PROCESS_REQUIREMENTS
                + "- treat this as a novelist's scene list: every chapter must open, complicate, or close a clear story promise rather than merely visit a premise element\n"
                "- track the dominant story driver in each chapter: place/world pressure, inquiry/clue pressure, character-change pressure, or event/disruption pressure\n"
                "- every chapter must test the protagonist's stated or inferred misbelief through a concrete obstacle, relationship pressure, or consequence\n"
                "- no chapter after chapter 1 may rediscover or restate the inciting incident as its primary motion\n"
                "- each later chapter must change the external situation and at least one character state\n"
                f"- at least {minimum_setbacks} chapters must have outcome_type set to setback or reversal\n"
                "- no more than 2 consecutive clean wins are allowed\n"
                f"{midpoint_rule}"
                "- every block of 4 chapters must contain at least 1 chapter_mode of breather or aftermath\n"
                "- choose chapter_mode as the dominant dramatic mode, not just the location or prop used in the scene\n"
                f"- use only these chapter_mode values: {chapter_mode_options}\n"
                "- build an intentional distribution of chapter_mode values across the whole book\n"
                "- no chapter may repeat the same chapter_mode used by either of the previous 2 chapters unless the story is in one continuous unavoidable sequence\n"
                "- side_character_friction must name who pushes back on the protagonist and why\n"
                "- independent_side_character_move must name a side character action that changes the protagonist's options through cost, reveal, betrayal, rescue, escalation, public consequence, or political constraint\n"
                "- cost_if_success must describe the price of progress, not just the risk of failure\n"
                "- concrete_ending_hook must end on a specific actor, object, interruption, alarm, arrival, discovery, or reversal\n"
                "- breather and aftermath chapters must center face-to-face conflict, civilian-life texture, and ideology pressure rather than another terminal emergency\n"
                "- civilian_life_detail must name one concrete detail of ordinary life in the world\n"
                "- emotional_reveal must expose a vulnerable truth, memory consequence, or personal motive\n"
                "- ideology_pressure must state which belief gets tested in the chapter\n"
                "- genre_specific_beats must show how this chapter serves the selected genre contract\n"
                "- genre_state_change must update one tracked genre pressure, such as clue state, relationship trust, dread level, community trust, or hook pressure\n"
                "- include profile-specific outline focus: "
                + "; ".join(profile.outline_focus)
                + "\n"
                + _publication_outline_requirements(run)
                + "- preserve one clean climax and one primary ending in the final chapter"
            ),
        },
    ]


@book_form_prompt
def build_outline_chunk_messages(
    project: Project,
    run: GenerationRun,
    story_bible: StoryBible | dict[str, Any],
    *,
    start_chapter: int,
    end_chapter: int,
    prior_outline: list[dict[str, Any]],
    book_spine: list[dict[str, Any]] | None = None,
    progression_repairs: list[dict[str, Any]] | None = None,
) -> list[dict[str, str]]:
    bible = story_bible if isinstance(story_bible, dict) else story_bible.model_dump()
    profile = _story_bible_genre_profile(bible)
    chapter_mode_options = _chapter_mode_options()
    chapter_count = end_chapter - start_chapter + 1
    minimum_local_setbacks = max(1, math.ceil(chapter_count * 0.3))
    midpoint_start = max(2, math.ceil(run.requested_chapters * 0.4))
    midpoint_end = max(midpoint_start, math.floor(run.requested_chapters * 0.7))
    midpoint_rule = (
        f"- this chunk intersects the midpoint window; include at least one outcome_type reversal between chapters {midpoint_start} and {midpoint_end}\n"
        if start_chapter <= midpoint_end and end_chapter >= midpoint_start
        else ""
    )
    return [
        {
            "role": "system",
            "content": (
                "You are a meticulous fiction outliner. Return valid JSON only. "
                "Generate only the requested contiguous chapter slice, not the whole book."
            ),
        },
        {
            "role": "user",
            "content": (
                f"Create chapters {start_chapter} through {end_chapter} for a {run.requested_chapters}-chapter outline of '{project.title}'.\n"
                f"Return exactly {chapter_count} chapters, numbered {start_chapter} through {end_chapter}; do not restart at chapter 1.\n"
                f"{_story_brief_lines(project)}\n\n"
                f"Story bible:\n{json.dumps(bible, indent=2)}\n\n"
                f"Selected genre profile:\n{_genre_profile_block(profile)}\n\n"
                f"Prior outline chapters already accepted:\n{json.dumps(prior_outline[-12:], indent=2)}\n\n"
                f"Complete book progression spine (follow these assigned outcomes):\n{json.dumps(book_spine, ensure_ascii=False)}\n"
                f"Confirmed progression corrections:\n{json.dumps(progression_repairs, ensure_ascii=False)}\n"
                f"The book ends at chapter {run.requested_chapters}, not at this request's chapter {end_chapter}. "
                "This batch is part of the same book. Do not restart completed discoveries, irreversible sacrifices, "
                "ratifications, or first events. Preserve the global spine and distinguish new consequences from repetitions.\n\n"
                "Return a JSON object in this shape:\n"
                "{\n"
                '  "chapters": [\n'
                "    {\n"
                f'      "chapter_number": {start_chapter},\n'
                '      "act": "Act I|Act II|Act III",\n'
                '      "title": "string",\n'
                '      "objective": "string",\n'
                '      "conflict_turn": "string",\n'
                '      "character_turn": "string",\n'
                '      "reveal": "string",\n'
                '      "ending_state": "string",\n'
                '      "outcome_type": "win|setback|reversal|compromise",\n'
                '      "primary_obstacle": "string",\n'
                '      "cost_if_success": "string",\n'
                '      "side_character_friction": "string",\n'
                '      "independent_side_character_move": "string",\n'
                '      "concrete_ending_hook": {\n'
                '        "trigger": "string",\n'
                '        "visible_object_or_actor": "string",\n'
                '        "next_problem": "string"\n'
                "      },\n"
                f'      "chapter_mode": "{chapter_mode_options}",\n'
                '      "civilian_life_detail": "string",\n'
                '      "emotional_reveal": "string",\n'
                '      "ideology_pressure": "string",\n'
                '      "genre_specific_beats": ["profile-specific beat 1", "profile-specific beat 2"],\n'
                '      "genre_state_change": "string"\n'
                "    }\n"
                "  ]\n"
                "}\n\n"
                "Rules:\n"
                f"- return exactly chapters {start_chapter} through {end_chapter}, no missing chapters and no extra chapters\n"
                "- continue the prior outline instead of repeating its inciting incident, discovery, midpoint, or climax\n"
                + NOVELIST_PROCESS_REQUIREMENTS
                + "- continue the same promise/pressure map from the accepted chapters, and do not open new major threads unless they can be paid off before the ending\n"
                "- every chapter in this slice must test the protagonist's stated or inferred misbelief through a concrete obstacle, relationship pressure, or consequence\n"
                "- each chapter must change the external situation and at least one character state\n"
                f"- at least {minimum_local_setbacks} chapters in this chunk must have outcome_type set to setback or reversal\n"
                "- distribute those setbacks/reversals across the chunk instead of clustering them all at the end\n"
                f"{midpoint_rule}"
                "- every local block of 4 chapters should include at least 1 chapter_mode of breather or aftermath when possible\n"
                "- do not repeat any chapter_mode used by either of the previous 2 accepted chapters\n"
                f"- use only these chapter_mode values: {chapter_mode_options}\n"
                "- side_character_friction must name who pushes back on the protagonist and why\n"
                "- independent_side_character_move must name a side character action that changes the protagonist's options\n"
                "- cost_if_success must describe the price of progress, not just the risk of failure\n"
                "- concrete_ending_hook must end on a specific actor, object, interruption, arrival, discovery, or reversal\n"
                "- civilian_life_detail, emotional_reveal, ideology_pressure, genre_specific_beats, and genre_state_change must be filled for every chapter\n"
                + _publication_outline_requirements(run)
                + "- preserve one clean climax and one primary ending in the final chapter only"
            ),
        },
    ]


def rolling_context(chapters: list[ChapterDraft], window: int) -> str:
    completed = [chapter for chapter in chapters if chapter.summary]
    recent = completed[-window:]
    if not recent:
        return "No previous chapters yet."
    return "\n".join(
        f"Chapter {chapter.chapter_number}: {chapter.summary}"
        for chapter in recent
    )


@book_form_prompt
def build_chapter_plan_messages(
    project: Project,
    run: GenerationRun,
    chapter: ChapterDraft,
    outline_entry: StructuredOutlineEntry | dict[str, Any],
    story_bible: StoryBible | dict[str, Any],
    continuity_ledger: ContinuityLedger | dict[str, Any],
    prior_context: str,
) -> list[dict[str, str]]:
    entry = outline_entry if isinstance(outline_entry, dict) else outline_entry.model_dump()
    bible = story_bible if isinstance(story_bible, dict) else story_bible.model_dump()
    ledger = continuity_ledger if isinstance(continuity_ledger, dict) else continuity_ledger.model_dump()
    profile = _story_bible_genre_profile(bible)
    relevant_canon = _filter_canon_registry(bible, entry, ledger)
    genre_state = ledger.get("genre_state") or {}
    recent_chapter_modes = str(genre_state.get("recent_chapter_modes", "") or "").strip()
    chapter_mode_options = _chapter_mode_options()
    return [
        {
            "role": "system",
            "content": (
                "You plan fiction scenes. Return valid JSON only. Every chapter plan must visibly advance the story, "
                "must not restate the book premise, and must force the protagonist to pay a real price."
            ),
        },
        {
            "role": "user",
            "content": (
                f"Novel title: {project.title}\n"
                f"Chapter target: {run.min_words_per_chapter}-{run.max_words_per_chapter} words\n"
                f"Recent prose summary:\n{prior_context}\n\n"
                f"Story bible:\n{json.dumps(bible, indent=2)}\n\n"
                f"Selected genre profile:\n{_genre_profile_block(profile)}\n\n"
                f"Relevant canon registry for this chapter:\n{json.dumps(relevant_canon, indent=2)}\n\n"
                f"Continuity ledger:\n{json.dumps(ledger, indent=2)}\n\n"
                f"Recent chapter modes to avoid repeating:\n{recent_chapter_modes or 'No recent chapter modes tracked yet.'}\n\n"
                f"Current chapter outline:\n{json.dumps(entry, indent=2)}\n\n"
                "Return a JSON object with exactly these keys:\n"
                "{\n"
                f'  "chapter_mode": "{chapter_mode_options}",\n'
                '  "opening_state": "string",\n'
                '  "character_goal": "string",\n'
                '  "scene_beats": ["beat 1", "beat 2", "beat 3", "beat 4"],\n'
                '  "conflict_turn": "string",\n'
                '  "ending_hook": "string",\n'
                '  "attempt": "string",\n'
                '  "complication": "string",\n'
                '  "price_paid": "string",\n'
                '  "partial_failure_mode": "string",\n'
                '  "ending_hook_delivery": "string",\n'
                '  "emotional_anchor": "string",\n'
                '  "civilian_texture": "string",\n'
                '  "ideology_clash": "string",\n'
                '  "primary_interpersonal_conflict": "string",\n'
                '  "independent_side_character_move": "string",\n'
                '  "genre_specific_focus": "string",\n'
                '  "genre_specific_beats": ["profile-specific beat 1", "profile-specific beat 2"],\n'
                '  "story_turn": {\n'
                '    "irreversible_change": "string",\n'
                '    "protagonist_choice": "string",\n'
                '    "choice_alternatives": ["credible path not taken"],\n'
                '    "permanent_consequence": "string",\n'
                '    "why_this_chapter_cannot_be_cut": "string",\n'
                '    "state_before": "string",\n'
                '    "state_after": "string"\n'
                "  }\n"
                "}\n\n"
                "Rules:\n"
                f"- use only these chapter_mode values: {chapter_mode_options}\n"
                "- set chapter_mode to the current outline chapter_mode unless that would repeat a mode from the previous 2 chapters; if it would repeat, choose the closest non-repeating dramatic mode that preserves the same plot outcome\n"
                "- chapter_mode must describe the dominant dramatic mode of the planned scene, not the presence of a console, alarm, drone, or system prop\n"
                "- include 4 to 6 concrete scene beats\n"
                + NOVELIST_PROCESS_REQUIREMENTS
                + "- scene_beats must follow a readable scene progression: action, reaction, processing under pressure, decision, and new action or changed state\n"
                "- define what each important speaker wants from the conversation before using dialogue for exposition\n"
                "- at least one beat must materially worsen or transform the conflict\n"
                "- define story_turn before drafting; it must name what permanently changes, what the protagonist chooses, what credible alternatives they rejected, and what consequence cannot be undone\n"
                "- story_turn.why_this_chapter_cannot_be_cut must explain the structural damage caused if the chapter were removed, not just say it advances the plot\n"
                "- story_turn.state_before and story_turn.state_after must differ in concrete plot state, leverage, relationship, public consequence, system state, or belief position\n"
                "- do not use generic story_turn language such as 'stakes rise', 'the story moves forward', 'things change', or 'the next problem becomes clear'\n"
                "- if the protagonist uses a technical solution, the plan must include a visible cost or exposure\n"
                "- side characters must exert pressure from their own agendas, not merely help or warn\n"
                "- independent_side_character_move must name what a non-protagonist does on purpose to change the plot, not just what they say or explain\n"
                "- if chapter_mode is breather or aftermath, do not make hacking or console work the primary action\n"
                "- emotional_anchor must describe the human feeling the chapter lingers on\n"
                "- civilian_texture must surface a specific detail of lived daily life\n"
                "- ideology_clash must name the belief conflict driving the chapter\n"
                "- genre_specific_focus must state the selected genre contract this chapter is paying off or complicating\n"
                "- genre_specific_beats must be concrete scene beats, not labels\n"
                "- include profile-specific planning focus: "
                + "; ".join(profile.drafting_focus)
                + "\n"
                + _publication_draft_requirements(run)
                + "- the ending_hook_delivery must describe the specific final beat that lands the outline's concrete_ending_hook"
            ),
        },
    ]


@book_form_prompt
def build_chapter_draft_messages(
    project: Project,
    run: GenerationRun,
    chapter: ChapterDraft,
    outline_entry: StructuredOutlineEntry | dict[str, Any],
    story_bible: StoryBible | dict[str, Any],
    continuity_ledger: ContinuityLedger | dict[str, Any],
    prior_context: str,
    plan: ChapterPlan | dict[str, Any],
) -> list[dict[str, str]]:
    entry = outline_entry if isinstance(outline_entry, dict) else outline_entry.model_dump()
    bible = story_bible if isinstance(story_bible, dict) else story_bible.model_dump()
    ledger = continuity_ledger if isinstance(continuity_ledger, dict) else continuity_ledger.model_dump()
    chapter_plan = plan if isinstance(plan, dict) else plan.model_dump()
    profile = _story_bible_genre_profile(bible)
    style_profile = bible.get("style_profile") or {}
    relevant_canon = _filter_canon_registry(bible, entry, ledger, chapter_plan)
    return [
        {
            "role": "system",
            "content": (
                "You write vivid, coherent fiction chapters. Return prose only with no markdown fences and no chapter heading. "
                "Advance the story, vary sentence openings, and avoid repeated abstract phrasing. "
                "Write as a novelist experiencing a scene from inside the character's perspective, not as an editor "
                "ticking off a plan. Let each action change what another character can do next; make readers infer "
                "meaning through choices, reactions and subtext. Do not explain the literary function of a scene."
            ),
        },
        {
            "role": "user",
            "content": (
                f"Title: {project.title}\n"
                f"Write chapter {chapter.chapter_number} titled '{chapter.title}'.\n"
                f"Target word range: {run.min_words_per_chapter}-{run.max_words_per_chapter}\n\n"
                f"Story bible:\n{json.dumps(bible, indent=2)}\n\n"
                f"Selected genre profile:\n{_genre_profile_block(profile)}\n\n"
                f"Prose style profile:\n{json.dumps(style_profile, indent=2)}\n\n"
                f"Relevant canon registry:\n{json.dumps(relevant_canon, indent=2)}\n\n"
                f"Continuity ledger:\n{json.dumps(ledger, indent=2)}\n\n"
                f"Recent prose summary:\n{prior_context}\n\n"
                f"Chapter outline:\n{json.dumps(entry, indent=2)}\n\n"
                f"Chapter plan:\n{json.dumps(chapter_plan, indent=2)}\n\n"
                "Hard rules:\n"
                "- do not include a chapter heading or title line\n"
                + NOVELIST_PROCESS_REQUIREMENTS
                + "- draft for read-aloud rhythm: vary sentence length, paragraph weight, silence, interruption, and the pressure of the final beat\n"
                "- do not repeat the inciting incident unless the situation has materially changed\n"
                "- the chapter must change the external situation and at least one character state\n"
                "- enact chapter_plan.story_turn on the page: the irreversible_change, protagonist_choice, rejected alternatives, permanent_consequence, and state_after must be visible in scene action or dialogue\n"
                "- do not substitute repeated technical activity for the unique choice/consequence promised by chapter_plan.story_turn\n"
                "- if a technical solution works, show the concrete cost, fallout, or exposure on the page\n"
                "- use at most one primary system-crisis mechanic; avoid stacking lockdown, quarantine, reboot, alarm, warning banner, reserve drain, core temperature, critical failure, drone breach, override, and countdown beats in the same chapter\n"
                "- when technical pressure appears, translate it into human-visible consequences: changed options, endangered civilians, fractured trust, physical danger, political constraint, or emotional cost\n"
                "- if the recent context already used alarms, lockdowns, quarantine, countdowns, reserve percentages, or warning banners, make the next major obstacle interpersonal, political, physical, civilian, or emotional\n"
                "- if side_character_friction exists, the side character must push back from their own agenda\n"
                "- if independent_side_character_move exists, put that side character's concrete action on the page and make it alter the protagonist's options\n"
                "- side characters who appear must pursue their own want through action, not only warn, explain, oppose, or validate the protagonist\n"
                "- honor chapter_plan.chapter_mode as the dominant dramatic mode; do not let a non-technical mode collapse back into console -> alarm -> drone machinery\n"
                "- keep names, aliases, systems, projects, and locations consistent with the canon registry\n"
                "- if chapter_mode is breather or aftermath, make face-to-face emotional conflict the primary motion instead of another terminal emergency\n"
                "- include the civilian_life_detail and emotional_reveal explicitly on the page\n"
                "- make the ideology_pressure visible in dialogue, argument, or a choice under pressure\n"
                "- if the continuity ledger shows memory damage or trust fractures, carry those consequences into behavior and dialogue\n"
                "- pay off the chapter plan's genre_specific_focus and genre_specific_beats on the page\n"
                "- obey the prose style profile's narrative_voice, sentence_rhythm, imagery_palette, dialogue_rules, character_voice_map, and avoid list\n"
                "- make dialogue carry tension through subtext, disagreement, withheld information, or asymmetrical goals rather than neutral exposition\n"
                "- in dialogue, ask what each speaker needs to accomplish, not what information the author needs to deliver\n"
                "- vary sentence length and paragraph shape enough that action, reflection, and dialogue do not share one default cadence\n"
                "- use concrete sensory anchors that belong to this setting instead of generic atmosphere\n"
                "- honor profile-specific drafting focus: "
                + "; ".join(profile.drafting_focus)
                + "\n"
                + _publication_draft_requirements(run)
                + "- limit new system acronyms in breather or aftermath chapters unless absolutely necessary\n"
                "- do not include meta-drafting or outline language in the prose, including phrases like 'The chapter ends on', 'This lays the groundwork for', 'pushing the story forward', or 'in the next chapter'\n"
                "- do not introduce abstract chapter endings about destiny, choices, or the future hanging in the balance\n"
                "- the final paragraph must include a concrete external action, visible consequence, irreversible decision, reveal, reversal, or state change\n"
                "- do not end with planning-language such as 'the next problem', 'the next step', 'the choice ahead', or equivalent outline-summary language\n"
                "- quiet or emotional chapters may end softly, but the emotion must be paired with a tangible event a reader can visualize\n"
                "- end in the exact story state promised by ending_state and land the concrete ending hook with a visible actor, object, or event\n"
                "- keep each named character's voice and priorities distinct\n\n"
                "Return the chapter prose only."
            ),
        },
    ]


@book_form_prompt
def build_chapter_critique_messages(
    project: Project,
    chapter: ChapterDraft,
    outline_entry: StructuredOutlineEntry | dict[str, Any],
    story_bible: StoryBible | dict[str, Any],
    continuity_ledger: ContinuityLedger | dict[str, Any],
    plan: ChapterPlan | dict[str, Any],
    lint_findings: list[str],
) -> list[dict[str, str]]:
    entry = outline_entry if isinstance(outline_entry, dict) else outline_entry.model_dump()
    bible = story_bible if isinstance(story_bible, dict) else story_bible.model_dump()
    ledger = continuity_ledger if isinstance(continuity_ledger, dict) else continuity_ledger.model_dump()
    chapter_plan = plan if isinstance(plan, dict) else plan.model_dump()
    profile = _story_bible_genre_profile(bible)
    style_profile = bible.get("style_profile") or {}
    return [
        {
            "role": "system",
            "content": (
                "You are a developmental fiction editor. Return valid JSON only with blunt but useful revision feedback."
            ),
        },
        {
            "role": "user",
            "content": (
                f"Review chapter {chapter.chapter_number} of '{project.title}'.\n\n"
                f"Story bible:\n{json.dumps(bible, indent=2)}\n\n"
                f"Selected genre profile:\n{_genre_profile_block(profile)}\n\n"
                f"Prose style profile:\n{json.dumps(style_profile, indent=2)}\n\n"
                f"Continuity ledger before update:\n{json.dumps(ledger, indent=2)}\n\n"
                f"Chapter outline:\n{json.dumps(entry, indent=2)}\n\n"
                f"Chapter plan:\n{json.dumps(chapter_plan, indent=2)}\n\n"
                f"Deterministic lint findings:\n{json.dumps(lint_findings, indent=2)}\n\n"
                f"Chapter draft:\n{chapter.content or ''}\n\n"
                "Return a JSON object with exactly these keys:\n"
                "{\n"
                '  "strengths": ["string"],\n'
                '  "warnings": ["string"],\n'
                '  "revision_required": true,\n'
                '  "focus": ["string"],\n'
                '  "ending_hook_type": "concrete_action_hook|resolved_scene_turn|abstract_cliffhanger|image_or_feeling_beat|outline_summary",\n'
                '  "forward_motion_score": 0,\n'
                '  "ending_concreteness_score": 0,\n'
                '  "scene_turn_resolution_score": 0,\n'
                '  "cost_consequence_realism_score": 0,\n'
                '  "side_character_independence_score": 0,\n'
                '  "proper_noun_continuity_score": 0,\n'
                '  "repetition_risk_score": 0,\n'
                '  "emotional_depth_score": 0,\n'
                '  "ideology_clarity_score": 0,\n'
                '  "civilian_texture_score": 0,\n'
                '  "genre_contract_score": 0,\n'
                '  "style_alignment_score": 0,\n'
                '  "voice_distinctness_score": 0,\n'
                '  "sentence_rhythm_score": 0,\n'
                '  "sensory_specificity_score": 0,\n'
                '  "dialogue_tension_score": 0,\n'
                '  "technical_escalation_fatigue_score": 0,\n'
                '  "irreversibility_score": 0,\n'
                '  "choice_clarity_score": 0,\n'
                '  "cuttable_chapter_risk_score": 0,\n'
                '  "blocking_issues": ["string"],\n'
                '  "soft_warnings": ["string"],\n'
                '  "genre_contract_findings": ["string"],\n'
                '  "repair_scope": "none|voice_and_texture|targeted_scene_and_ending|full_chapter"\n'
                "}\n\n"
                "Rules:\n"
                "- classify ending_hook_type as concrete_action_hook when the final beat is a visible event/action/reversal, resolved_scene_turn when it quietly completes the scene turn with a tangible decision or state change, abstract_cliffhanger when it only gestures at future stakes, image_or_feeling_beat when it ends on mood/image without external consequence, or outline_summary when it uses planning language such as 'next problem' or 'next step'\n"
                + NOVELIST_PROCESS_REQUIREMENTS
                + "- judge whether the chapter pays off the reader promise, tests the protagonist's misbelief, and changes the book's promise map\n"
                "- judge dialogue by agenda, subtext, conflict, and character-specific rhythm rather than by information completeness\n"
                "- set revision_required to true if any draft prose contains meta/outlining language such as 'The chapter ends on', 'This lays the groundwork for', 'pushing the story forward', 'The story was not finished', 'the decision would shape the next chapter', or 'in the next chapter'\n"
                "- set revision_required to true if the chapter has an abstract ending, outline-summary ending, image/feeling-only ending, unresolved immediate scene turn, zero-cost major solution, repeated emergency mechanics, repeated premise beat, side character who only helps or warns, proper-noun inconsistency, emotional fallout that disappears, blurred ideology positions, or weak style/voice delivery\n"
                "- set revision_required to true if the chapter lacks the planned irreversible story_turn, if protagonist_choice is unclear, if the permanent_consequence is reversible or abstract, or if the chapter could be cut without changing the manuscript state\n"
                "- use repair_scope 'voice_and_texture' when the main problem is flat prose, samey dialogue, repeated sentence rhythm, weak sensory specificity, or poor style-profile alignment\n"
                "- use repair_scope 'targeted_scene_and_ending' for ending, cost, repetition-fatigue, or side-character pressure problems\n"
                "- use repair_scope 'full_chapter' only when continuity or premise repetition is severe\n"
                "- all score fields must be whole numbers from 0 to 10, not percentages\n"
                "- forward_motion_score, ending_concreteness_score, scene_turn_resolution_score, cost_consequence_realism_score, side_character_independence_score, and proper_noun_continuity_score should be higher when the draft is stronger\n"
                "- side_character_independence_score should be 5 or lower when a named side character appears only to warn, explain, ask questions, block, or validate without making an independent choice that changes the plot\n"
                "- set revision_required to true if side_character_independence_score is 5 or lower\n"
                "- scene_turn_resolution_score should be low if the ending opens a cliffhanger without resolving the chapter's immediate objective or scene tension\n"
                "- set revision_required to true if ending_hook_type is abstract_cliffhanger, image_or_feeling_beat, or outline_summary, or if scene_turn_resolution_score is 5 or lower\n"
                "- emotional_depth_score, ideology_clarity_score, and civilian_texture_score should be higher when the chapter creates human texture and belief conflict\n"
                "- genre_contract_score should be higher when the chapter clearly serves the selected genre contract\n"
                "- style_alignment_score, voice_distinctness_score, sentence_rhythm_score, sensory_specificity_score, and dialogue_tension_score should be higher when the prose obeys the style profile\n"
                "- set revision_required to true if any style score is 5 or lower\n"
                "- technical_escalation_fatigue_score should be higher when the chapter stacks or repeats lockdowns, quarantines, reboots, alarms, warning banners, reserve percentages, core temperature spikes, critical failures, drone breaches, overrides, or countdowns\n"
                "- set revision_required to true if technical_escalation_fatigue_score is 6 or higher, especially when the technical stakes are not translated into interpersonal, political, physical, civilian, or emotional consequences\n"
                "- irreversibility_score and choice_clarity_score should be higher when the story_turn is concrete, visible, and decision-driven\n"
                "- cuttable_chapter_risk_score should be higher when the chapter can be removed or reordered without damaging plot state, character state, leverage, or consequence\n"
                "- set revision_required to true if irreversibility_score or choice_clarity_score is 5 or lower, or if cuttable_chapter_risk_score is 6 or higher\n"
                "- genre_contract_findings must call out any missing or especially strong profile-specific expectations\n"
                "- include profile-specific lint focus: "
                + "; ".join(profile.lint_focus)
                + "\n"
                "- repetition_risk_score should be higher when repetition risk is worse"
            ),
        },
    ]


@book_form_prompt
def build_chapter_revision_messages(
    project: Project,
    chapter: ChapterDraft,
    outline_entry: StructuredOutlineEntry | dict[str, Any],
    story_bible: StoryBible | dict[str, Any],
    continuity_ledger: ContinuityLedger | dict[str, Any],
    plan: ChapterPlan | dict[str, Any],
    critique: ChapterCritique | dict[str, Any],
    lint_findings: list[str],
) -> list[dict[str, str]]:
    entry = outline_entry if isinstance(outline_entry, dict) else outline_entry.model_dump()
    bible = story_bible if isinstance(story_bible, dict) else story_bible.model_dump()
    ledger = continuity_ledger if isinstance(continuity_ledger, dict) else continuity_ledger.model_dump()
    chapter_plan = plan if isinstance(plan, dict) else plan.model_dump()
    notes = critique if isinstance(critique, dict) else critique.model_dump()
    profile = _story_bible_genre_profile(bible)
    style_profile = bible.get("style_profile") or {}
    return [
        {
            "role": "system",
            "content": (
                "You revise fiction chapters. Return prose only with no chapter heading and incorporate the critique faithfully."
            ),
        },
        {
            "role": "user",
            "content": (
                f"Revise chapter {chapter.chapter_number} of '{project.title}'.\n\n"
                f"Story bible:\n{json.dumps(bible, indent=2)}\n\n"
                f"Selected genre profile:\n{_genre_profile_block(profile)}\n\n"
                f"Prose style profile:\n{json.dumps(style_profile, indent=2)}\n\n"
                f"Continuity ledger:\n{json.dumps(ledger, indent=2)}\n\n"
                f"Chapter outline:\n{json.dumps(entry, indent=2)}\n\n"
                f"Chapter plan:\n{json.dumps(chapter_plan, indent=2)}\n\n"
                f"Critique to fix:\n{json.dumps(notes, indent=2)}\n\n"
                f"Deterministic lint findings to fix:\n{json.dumps(lint_findings, indent=2)}\n\n"
                f"Current draft:\n{chapter.content or ''}\n\n"
                "Revision instructions:\n"
                "- if repair_scope is 'voice_and_texture', preserve the plot beats and rewrite for stronger style-profile alignment, sharper character voices, more concrete sensory anchors, and more varied sentence rhythm\n"
                "- if repair_scope is 'targeted_scene_and_ending', preserve the good material and rewrite only the weakest scene plus the final 2 to 3 paragraphs\n"
                "- if repair_scope is 'full_chapter', rebuild the chapter so it stops repeating the premise and restores continuity\n"
                "- if ending_hook_type is abstract_cliffhanger, image_or_feeling_beat, or outline_summary, replace the final beat with a concrete external action, visible consequence, irreversible decision, reveal, reversal, or state change\n"
                "- if the chapter lacks a strong story_turn, replace repeated technical activity with one unique protagonist choice and one permanent consequence that makes the chapter non-cuttable\n"
                "- make the revised chapter deliver chapter_plan.story_turn, especially irreversible_change, protagonist_choice, permanent_consequence, why_this_chapter_cannot_be_cut, state_before, and state_after\n"
                "- make the revised ending resolve the chapter's immediate scene tension while opening the next problem through something visible on the page\n"
                "- remove meta/outlining language such as 'The chapter ends on', 'This lays the groundwork for', 'The next problem', 'pushing the story forward', 'The story was not finished', 'the decision would shape the next chapter', or 'in the next chapter' while preserving the actual scene event\n"
                "- do not end with planning-language such as 'the next problem', 'the next step', 'the choice ahead', or equivalent outline-summary language\n"
                "- follow the prose style profile's narrative_voice, sentence_rhythm, imagery_palette, dialogue_rules, character_voice_map, and avoid list\n"
                "- do not copy exact language from any user-provided style reference\n"
                "- show a real price or fallout if a technical solution succeeds\n"
                "- if technical_escalation_fatigue_score is 6 or higher, remove repeated alarm-console escalation and replace it with interpersonal, political, physical, civilian, or emotional pressure while preserving the plot outcome\n"
                "- avoid repeating lockdown, quarantine, reboot, alarm, warning banner, reserve percentage, core temperature, critical failure, drone breach, override, or countdown mechanics from adjacent chapters unless the story bible marks one continuous act-level sequence\n"
                "- translate any remaining technical stakes into a visible human consequence on the page\n"
                "- make side characters push back from their own agendas rather than existing only to help or warn\n"
                "- if side_character_independence_score is 5 or lower, add or sharpen the planned independent_side_character_move so a side character takes a concrete action that changes the protagonist's options\n"
                "- side-character action should create a cost, reveal, betrayal, rescue, escalation, public consequence, or political constraint and should follow that character's want/fear from the story bible\n"
                "- restore any missing emotional fallout, civilian texture, or ideology clash that the plan called for\n"
                "- fix any genre_contract_findings and preserve the chapter's genre_specific_focus\n"
                "- honor profile-specific drafting focus: "
                + "; ".join(profile.drafting_focus)
                + "\n"
                "- if this is a breather or aftermath chapter, ensure the chapter breathes and does not become another pure console sequence\n"
                "- end on a concrete event or decision that creates the next problem, not a thesis sentence about the future or a choice\n"
                "- keep names and roles consistent with the canon registry and continuity ledger\n"
                "- do not add a heading\n\n"
                "Return revised chapter prose only."
            ),
        },
    ]


@book_form_prompt
def build_chapter_expansion_messages(
    project: Project,
    run: GenerationRun,
    chapter: ChapterDraft,
    outline_entry: StructuredOutlineEntry | dict[str, Any],
    story_bible: StoryBible | dict[str, Any],
    continuity_ledger: ContinuityLedger | dict[str, Any],
    plan: ChapterPlan | dict[str, Any],
) -> list[dict[str, str]]:
    entry = outline_entry if isinstance(outline_entry, dict) else outline_entry.model_dump()
    bible = story_bible if isinstance(story_bible, dict) else story_bible.model_dump()
    ledger = continuity_ledger if isinstance(continuity_ledger, dict) else continuity_ledger.model_dump()
    chapter_plan = plan if isinstance(plan, dict) else plan.model_dump()
    profile = _story_bible_genre_profile(bible)
    style_profile = bible.get("style_profile") or {}
    current_word_count = len((chapter.content or "").split())
    target_floor = max(run.min_words_per_chapter, current_word_count + 250)
    return [
        {
            "role": "system",
            "content": (
                "You expand under-length fiction chapters into fuller finished scenes. "
                "Return the complete revised chapter prose only, with no heading, markdown, or notes."
            ),
        },
        {
            "role": "user",
            "content": (
                f"Expand chapter {chapter.chapter_number} of '{project.title}' from {current_word_count} words "
                f"to at least {target_floor} words, staying within the target range "
                f"{run.min_words_per_chapter}-{run.max_words_per_chapter} when possible.\n\n"
                f"Story bible:\n{json.dumps(bible, indent=2)}\n\n"
                f"Selected genre profile:\n{_genre_profile_block(profile)}\n\n"
                f"Prose style profile:\n{json.dumps(style_profile, indent=2)}\n\n"
                f"Continuity ledger:\n{json.dumps(ledger, indent=2)}\n\n"
                f"Chapter outline:\n{json.dumps(entry, indent=2)}\n\n"
                f"Chapter plan:\n{json.dumps(chapter_plan, indent=2)}\n\n"
                f"Current under-length chapter:\n{chapter.content or ''}\n\n"
                "Expansion rules:\n"
                "- return the full expanded chapter, not only added passages\n"
                "- preserve the existing plot outcome, continuity facts, ending_state, and concrete ending hook\n"
                "- add missing dramatized scene work: action, dialogue, sensory detail, emotional reaction, civilian texture, and consequence\n"
                "- do not pad with recap, repeated exposition, abstract reflection, or summary of what will happen later\n"
                "- make the chapter_plan.story_turn more visible through decisions, rejected alternatives, and fallout\n"
                "- deepen side-character agency and ideological pressure through concrete behavior or dialogue\n"
                "- preserve names, roles, systems, locations, and the canon registry\n"
                "- obey the prose style profile and profile-specific drafting focus: "
                + "; ".join(profile.drafting_focus)
                + "\n"
                "- keep the final beat concrete and consistent with the chapter's ending hook\n\n"
                "Return complete expanded chapter prose only."
            ),
        },
    ]


@book_form_prompt
def build_summary_messages(chapter: ChapterDraft, outline_entry: StructuredOutlineEntry | dict[str, Any], project: Project | None = None,
                           story_bible: StoryBible | dict[str, Any] | None = None) -> list[dict[str, str]]:
    entry = outline_entry if isinstance(outline_entry, dict) else outline_entry.model_dump()
    return [
        {
            "role": "system",
            "content": "You summarize fiction chapters for continuity memory. Return plain text only.",
        },
        {
            "role": "user",
            "content": (
                f"Summarize chapter {chapter.chapter_number} in 3 to 5 sentences.\n"
                f"Make sure the summary captures the external change, the character turn, the price paid, the emotional consequence, and the new ending state.\n"
                "This is a reverse outline of the prose actually written, not a recap of the author's plan. "
                "If an intended event never occurs, a choice is not made, or a promised payoff remains unresolved, state that plainly; "
                "do not report it as completed because it appears in the outline. Distinguish observed facts from intentions and inference.\n\n"
                f"Chapter outline:\n{json.dumps(entry, indent=2)}\n\n"
                f"{chapter.content or ''}"
            ),
        },
    ]


@book_form_prompt
def build_continuity_update_messages(
    project: Project,
    chapter: ChapterDraft,
    current_ledger: ContinuityLedger | dict[str, Any],
    story_bible: StoryBible | dict[str, Any],
    *,
    summary_override: str | None = None,
) -> list[dict[str, str]]:
    ledger = current_ledger if isinstance(current_ledger, dict) else current_ledger.model_dump()
    bible = story_bible if isinstance(story_bible, dict) else story_bible.model_dump()
    profile = _story_bible_genre_profile(bible)
    relevant_canon = _filter_canon_registry(
        bible,
        {"outline_summary": chapter.outline_summary, "chapter_number": chapter.chapter_number},
        ledger,
    )
    return [
        {
            "role": "system",
            "content": (
                "You maintain continuity for a book. Return valid JSON only with a concise chapter update, not a rewritten copy of the historical ledger."
            ),
        },
        {
            "role": "user",
            "content": (
                f"Update the continuity ledger for chapter {chapter.chapter_number} of '{project.title}'.\n\n"
                f"Current ledger:\n{json.dumps(ledger, indent=2)}\n\n"
                f"Selected genre profile:\n{_genre_profile_block(profile)}\n\n"
                f"Relevant canon registry:\n{json.dumps(relevant_canon, indent=2)}\n\n"
                f"Chapter summary:\n{(chapter.summary if summary_override is None else summary_override) or ''}\n\n"
                f"Actual chapter prose (source of truth):\n{chapter.content or ''}\n\n"
                "Return a JSON object with these keys (source_evidence may be omitted):\n"
                "{\n"
                '  "chapter_outcome": "string",\n'
                '  "current_patch_status": "string",\n'
                '  "character_states": {"Character": "state"},\n'
                '  "world_state": "string",\n'
                '  "open_threads": ["string"],\n'
                '  "resolved_threads": ["string"],\n'
                '  "timeline_entry": "string",\n'
                '  "timeline": [],\n'
                '  "new_entities_introduced": [\n'
                "    {\n"
                '      "name": "string",\n'
                '      "kind": "person|faction|system|project|location|artifact",\n'
                '      "role": "string",\n'
                '      "aliases": ["string"]\n'
                "    }\n"
                "  ],\n"
                '  "entity_state_changes": {"Entity Name": "what changed"},\n'
                '  "source_evidence": [{"kind": "object|relationship|knowledge", "subject": "specific name", "claim": "what the passage establishes", "excerpt": "exact prose quote"}],\n'
                '  "open_promises_by_name": {"promise label": "why it is still live"},\n'
                '  "ideology_state_by_character": {"Character": "current belief state"},\n'
                '  "ideology_shift_notes": {"Character": "intentional shift or consistency note"},\n'
                '  "memory_damage": {"Character": "what memory or cognition was damaged"},\n'
                '  "trust_fractures": {"Relationship": "what trust was damaged"},\n'
                '  "civilian_pressure_points": ["concrete civilian consequence"],\n'
                '  "emotional_open_loops": {"Character": "unresolved emotional burden"},\n'
                '  "side_character_decisions": {"Character": ["independent action that changed the plot"]},\n'
                '  "story_turn": {\n'
                '    "irreversible_change": "what permanently changed in this completed chapter",\n'
                '    "protagonist_choice": "what the protagonist chose on the page",\n'
                '    "choice_alternatives": ["credible alternative not chosen"],\n'
                '    "permanent_consequence": "consequence that cannot simply be undone next chapter",\n'
                '    "why_this_chapter_cannot_be_cut": "specific state, leverage, relationship, or consequence the manuscript loses if cut",\n'
                '    "state_before": "concrete state before the chapter",\n'
                '    "state_after": "concrete state after the chapter"\n'
                "  },\n"
                '  "genre_state": {"profile state key": "current state after this chapter"},\n'
                '  "system_state_transitions": [\n'
                "    {\n"
                '      "system_name": "core system or project name",\n'
                '      "previous_state": "state before this chapter",\n'
                '      "new_state": "state after this chapter",\n'
                '      "cause": "on-page cause of the state change",\n'
                '      "chapter_number": 1\n'
                "    }\n"
                "  ]\n"
                "}\n\n"
                "Rules:\n"
                "- keep unresolved threads alive unless the chapter truly resolves them\n"
                "- update character states only where the chapter created a real change\n"
                "- timeline_entry describes this chapter only in one concise sentence; timeline must be [] because the application appends the entry to preserved history\n"
                "- resolved_threads, side_character_decisions, ideology_shift_notes, entity_state_changes, and system_state_transitions contain only NEW resolutions or changes from this chapter; do not repeat or paraphrase historical entries\n"
                "- open_threads, open_promises_by_name, memory_damage, trust_fractures, civilian_pressure_points, and emotional_open_loops are complete current live snapshots; explicit empty lists or objects retire resolved state\n"
                "- derive changes from actual chapter prose; the summary and prior ledger are context, not permission to invent events\n"
                "- optionally record up to eight material facts for future chapters: named object ownership or destruction, established relationships, or who learns a secret. Copy a short contiguous excerpt verbatim from actual prose, not the summary. Omit inference, hearsay, and future plans. Return [] if no fact needs carrying forward.\n"
                "- keep descriptions concise; omit historical exposition and repeated moral commentary, while retaining every still-live fact\n"
                "- only list intentionally new canonical entities in new_entities_introduced\n"
                "- explicitly track which named entities changed state and which open promises are still live\n"
                "- if a character's belief is contradicted, mark whether that contradiction is intentional in ideology_shift_notes\n"
                "- preserve memory damage, trust fractures, civilian harm, and unresolved emotional fallout unless the chapter truly heals them\n"
                "- track major side-character decisions when a non-protagonist takes an independent action that changes the protagonist's options\n"
                "- story_turn must summarize the actual irreversible change, protagonist choice, rejected alternatives, permanent consequence, and before/after manuscript state created by this chapter\n"
                "- update genre_state using the selected profile's continuity focus and default_genre_state\n"
                "- for every major system or project state change, add one system_state_transitions item with previous_state matching the current ledger when known, a new_state, and an on-page cause\n"
                "- do not hide system removals, dormancy, reactivation, compromise, or governance changes in prose-only summaries\n"
                "- include profile-specific continuity focus: "
                + "; ".join(profile.continuity_focus)
            ),
        },
    ]


@book_form_prompt
def build_manuscript_qa_messages(
    project: Project,
    story_bible: StoryBible | dict[str, Any],
    lint_findings: list[str],
    chapters: list[ChapterDraft],
) -> list[dict[str, str]]:
    bible = story_bible if isinstance(story_bible, dict) else story_bible.model_dump()
    profile = _story_bible_genre_profile(bible)
    chapter_payload = [
        {
            "chapter_number": chapter.chapter_number,
            "title": chapter.title,
            "summary": chapter.summary or "",
            "word_count": chapter.word_count,
            "continuity_update": _chapter_continuity_payload(chapter),
            "story_turn": _chapter_continuity_payload(chapter).get("story_turn", {}),
            "qa_notes": chapter.qa_notes or {},
        }
        for chapter in chapters
    ]
    return [
        {
            "role": "system",
            "content": (
                "You are an editorial QA reviewer for AI-generated fiction. Return valid JSON only with concise, actionable assessment."
            ),
        },
        {
            "role": "user",
            "content": (
                f"Review the manuscript for '{project.title}'.\n\n"
                f"Story bible:\n{json.dumps(bible, indent=2)}\n\n"
                f"Selected genre profile:\n{_genre_profile_block(profile)}\n\n"
                f"Deterministic lint findings:\n{json.dumps(lint_findings, indent=2)}\n\n"
                f"Chapter summaries and QA notes:\n{json.dumps(chapter_payload, indent=2)}\n\n"
                "Return a JSON object with exactly these keys:\n"
                "{\n"
                '  "overall_verdict": "string",\n'
                '  "strengths": ["string"],\n'
                '  "warnings": ["string"],\n'
                '  "continuity_risks": ["string"],\n'
                '  "repetition_risks": ["string"],\n'
                '  "ending_coherence_notes": ["string"],\n'
                '  "lint_findings": ["string"],\n'
                '  "chapter_ending_quality_notes": ["string"],\n'
                '  "easy_win_warnings": ["string"],\n'
                '  "proper_noun_continuity_findings": ["string"],\n'
                '  "side_character_agency_notes": ["string"],\n'
                '  "atmospheric_repetition_findings": ["string"],\n'
                '  "emotional_pacing_notes": ["string"],\n'
                '  "ideology_consistency_findings": ["string"],\n'
                '  "civilian_texture_findings": ["string"],\n'
                '  "technical_escalation_fatigue_findings": ["string"],\n'
                '  "crisis_loop_findings": ["string"],\n'
                '  "scene_mode_distribution_notes": ["string"],\n'
                '  "story_turn_quality_notes": ["string"],\n'
                '  "genre_contract_notes": ["string"],\n'
                '  "continuity_bible_findings": ["inconsistent character facts, similar names, missing system transitions, or canon fixes"],\n'
                '  "continuity_bible_table": [\n'
                "    {\n"
                '      "item_type": "character|system",\n'
                '      "name": "canon name",\n'
                '      "canon_status": "role or starting state from the bible",\n'
                '      "observed_status": "latest manuscript state",\n'
                '      "notes": "pronoun, role, name, or state-machine note"\n'
                "    }\n"
                "  ],\n"
                '  "revision_pass_plan": ["developmental pass, character pass, scene pass, line pass, copy/proof pass, or handoff action"],\n'
                '  "beta_reader_questions": ["specific reader-facing question that cannot be answered yes/no"]\n'
                "}\n\n"
                + NOVELIST_PROCESS_REQUIREMENTS
                + "Be specific about repeated setups, duplicated endings, abstract or outline-summary endings, continuity instability, easy technical wins, side-character flatness, "
                "meta/outlining language in chapter prose, chapter_mode distribution and adjacent mode repetition, story_turn quality, cuttable chapters, duplicated irreversible turns, proper-noun drift, emotional pacing, ideology blur, civilian-life absence, repeated crisis loops with chapter numbers, exact beat patterns, representative phrases, severity, and suggested structural fixes, repeated emergency mechanics such as lockdown, quarantine, reboot, alarm, warning banner, reserve drain, core temperature, critical failure, drone breach, override, or countdown, continuity-bible risks such as character pronoun or role drift, confusingly similar names with suggested renames, and unexplained core-system state transitions, and whether the manuscript delivers on the ending promise. "
                "revision_pass_plan must order fixes like a real manuscript workflow: developmental structure before chapter rewrites, then scene/character passes, then line/copy/proof cleanup. "
                "beta_reader_questions must focus on reader experience, confusion, boredom, belief, character investment, ending meaning, and genre promise rather than asking readers how they would rewrite the book. "
                "Genre contract notes must judge the selected profile: "
                + "; ".join(profile.qa_focus or profile.genre_contract)
            ),
        },
    ]


@book_form_prompt
def build_developmental_rewrite_messages(
    project: Project,
    story_bible: StoryBible | dict[str, Any],
    continuity_ledger: ContinuityLedger | dict[str, Any] | None,
    qa_report: ManuscriptQaReport,
    chapters: list[ChapterDraft],
) -> list[dict[str, str]]:
    bible = story_bible if isinstance(story_bible, dict) else story_bible.model_dump()
    ledger = continuity_ledger if isinstance(continuity_ledger, dict) else (continuity_ledger.model_dump() if continuity_ledger else {})
    profile = _story_bible_genre_profile(bible)
    chapter_payload = [
        {
            "chapter_number": chapter.chapter_number,
            "title": chapter.title,
            "outline_summary": chapter.outline_summary,
            "summary": chapter.summary or "",
            "word_count": chapter.word_count,
            "story_turn": _chapter_continuity_payload(chapter).get("story_turn", {}),
            "qa_notes": chapter.qa_notes or {},
            "content": sanitize_chapter_content(chapter.content or ""),
        }
        for chapter in chapters
    ]
    return [
        {
            "role": "system",
            "content": (
                "You are a developmental editor planning structural rewrites for AI-generated fiction. "
                "Return valid JSON only. Do not rewrite prose; diagnose structure and produce actionable chapter-map changes. "
                "Compare the intended story with the story actually told. Preserve effective scenes, distinctive voices and deliberate ambiguity. "
                "Prioritize changes by reader impact and causal dependencies; never force every chapter to be rewritten."
            ),
        },
        {
            "role": "user",
            "content": (
                f"Create a developmental rewrite plan for '{project.title}'.\n\n"
                f"Story bible:\n{json.dumps(bible, indent=2)}\n\n"
                f"Continuity ledger:\n{json.dumps(ledger, indent=2)}\n\n"
                f"Selected genre profile:\n{_genre_profile_block(profile)}\n\n"
                f"Pre-rewrite manuscript QA report:\n{json.dumps(qa_report.model_dump(), indent=2)}\n\n"
                f"Full manuscript chapters:\n{json.dumps(chapter_payload, indent=2)}\n\n"
                "Return a JSON object with exactly these keys:\n"
                "{\n"
                '  "overall_diagnosis": "string",\n'
                '  "act_structure_notes": ["string"],\n'
                '  "chapter_actions": [\n'
                "    {\n"
                '      "chapter_numbers": [1],\n'
                '      "action": "keep|merge|cut|rewrite|bridge|reorder",\n'
                '      "reason": "string",\n'
                '      "required_story_change": "string",\n'
                '      "permanent_consequence": "string"\n'
                "    }\n"
                "  ],\n"
                '  "merge_candidates": ["string"],\n'
                '  "cut_candidates": ["string"],\n'
                '  "continuity_repairs": ["string"],\n'
                '  "theme_arc_repairs": ["string"],\n'
                '  "prose_pattern_repairs": ["string"],\n'
                '  "pre_rewrite_risks": ["string"],\n'
                '  "post_rewrite_risk_targets": ["string"]\n'
                "}\n\n"
                "Every chapter must appear in chapter_actions. Identify chapters that do not permanently change the story. "
                "Use keep when there is no supported structural change. A summary describes the draft, while an outline describes intention; "
                "neither proves an omitted event occurred. Treat missing evidence as an investigation need, not a confirmed defect. "
                "If given excerpts or capsules instead of full text, limit conclusions to the available evidence. "
                + NOVELIST_PROCESS_REQUIREMENTS
                + "Prioritize structural diagnosis before prose polish: act order, scene causality, character arc, reader promise, tension, pacing, and continuity must be solved before line-level repairs. "
                "Use merge or cut only when the story can preserve the permanent consequence elsewhere. "
                "The post_rewrite_risk_targets field should compare the current QA risks with what the revised outline must prove has improved."
            ),
        },
    ]


def _developmental_action_for_chapter(plan: DevelopmentalRewritePlan | dict[str, Any] | None, chapter_number: int) -> dict[str, Any]:
    if plan is None:
        return {}
    payload = plan if isinstance(plan, dict) else plan.model_dump()
    for action in payload.get("chapter_actions", []) or []:
        chapter_numbers = action.get("chapter_numbers", []) if isinstance(action, dict) else []
        if chapter_number in [int(number) for number in chapter_numbers if str(number).isdigit()]:
            return action
    return {}


def _qa_editing_context(qa_report: ManuscriptQaReport) -> dict[str, Any]:
    payload = qa_report.model_dump()
    keys = [
        "overall_verdict",
        "warnings",
        "continuity_risks",
        "repetition_risks",
        "ending_coherence_notes",
        "lint_findings",
        "chapter_ending_quality_notes",
        "easy_win_warnings",
        "proper_noun_continuity_findings",
        "side_character_agency_notes",
        "atmospheric_repetition_findings",
        "emotional_pacing_notes",
        "ideology_consistency_findings",
        "civilian_texture_findings",
        "technical_escalation_fatigue_findings",
        "crisis_loop_findings",
        "scene_mode_distribution_notes",
        "story_turn_quality_notes",
        "genre_contract_notes",
        "revision_pass_plan",
        "beta_reader_questions",
    ]
    return {key: payload.get(key) for key in keys if payload.get(key)}


@book_form_prompt
def build_chapter_edit_messages(
    project: Project,
    chapter: ChapterDraft,
    outline_entry: StructuredOutlineEntry | dict[str, Any],
    story_bible: StoryBible | dict[str, Any],
    continuity_ledger: ContinuityLedger | dict[str, Any],
    qa_report: ManuscriptQaReport,
    developmental_plan: DevelopmentalRewritePlan | dict[str, Any] | None = None,
) -> list[dict[str, str]]:
    entry = outline_entry if isinstance(outline_entry, dict) else outline_entry.model_dump()
    bible = story_bible if isinstance(story_bible, dict) else story_bible.model_dump()
    ledger = continuity_ledger if isinstance(continuity_ledger, dict) else continuity_ledger.model_dump()
    profile = _story_bible_genre_profile(bible)
    style_profile = bible.get("style_profile") or {}
    continuity_payload = _chapter_continuity_payload(chapter)
    developmental_action = _developmental_action_for_chapter(developmental_plan, chapter.chapter_number)
    return [
        {
            "role": "system",
            "content": (
                "You are a senior line editor and continuity-safe copy editor for fiction. "
                "Return polished chapter prose only, with no heading, notes, JSON, or markdown fences."
            ),
        },
        {
            "role": "user",
            "content": (
                f"Final-edit chapter {chapter.chapter_number} of '{project.title}'.\n\n"
                f"Story bible:\n{json.dumps(bible, indent=2)}\n\n"
                f"Selected genre profile:\n{_genre_profile_block(profile)}\n\n"
                f"Prose style profile:\n{json.dumps(style_profile, indent=2)}\n\n"
                f"Chapter outline:\n{json.dumps(entry, indent=2)}\n\n"
                f"Chapter continuity state:\n{json.dumps(continuity_payload, indent=2)}\n\n"
                f"Current continuity ledger:\n{json.dumps(ledger, indent=2)}\n\n"
                f"Manuscript QA editing context:\n{json.dumps(_qa_editing_context(qa_report), indent=2)}\n\n"
                f"Developmental action for this chapter:\n{json.dumps(developmental_action, indent=2)}\n\n"
                f"Current word count: {chapter.word_count}. Target word range: "
                f"{chapter.run.min_words_per_chapter if chapter.run else 'configured minimum'}-"
                f"{chapter.run.max_words_per_chapter if chapter.run else 'configured maximum'}.\n\n"
                f"Current chapter prose:\n{chapter.content or ''}\n\n"
                "Final editing instructions:\n"
                "- preserve the same plot events, order of events, POV, named entities, relationship state, and continuity outcome\n"
                + NOVELIST_PROCESS_REQUIREMENTS
                + "- treat this as a line-edit after structural work: improve clarity, rhythm, subtext, and precision without changing the approved manuscript architecture\n"
                "- do not add a new scene, new twist, new system rule, new character, chapter heading, author note, or outline summary\n"
                "- edit the existing words with restraint; preserve intentional sentence fragments, idiosyncratic speech, narrative distance, recurring motifs, and effective passages\n"
                "- do not invent a structural fix during line editing: unresolved plot or canon issues belong to developmental review\n"
                "- polish sentence rhythm, paragraph flow, transitions, sensory specificity, and dialogue subtext\n"
                "- remove repeated phrasing, filler explanation, and meta/outlining language such as 'the next problem', 'the chapter ends', 'pushing the story forward', or 'sets up'\n"
                "- replace vague emotional labels with concrete gesture, image, choice, or fallout where the existing scene supports it\n"
                "- make technical stakes legible through visible human cost and on-page consequence\n"
                "- sharpen side-character agency without changing the continuity outcome\n"
                "- keep the ending concrete: a visible action, irreversible choice, reveal, reversal, or state change, not a thesis about what comes next\n"
                "- honor the style profile and selected genre profile without imitating any protected style reference\n"
                "- preserve or gently increase the chapter length when it is near the lower target; do not compress it below the configured minimum word count\n"
                "- keep roughly the same length unless trimming improves repetition or clarity and the chapter remains within the target range\n\n"
                "Return final edited chapter prose only."
            ),
        },
    ]


@book_form_prompt
def build_developmental_revision_messages(
    project: Project,
    chapter: ChapterDraft,
    outline_entry: StructuredOutlineEntry | dict[str, Any],
    story_bible: StoryBible | dict[str, Any],
    continuity_ledger: ContinuityLedger | dict[str, Any],
    qa_report: ManuscriptQaReport,
    developmental_action: DevelopmentalChapterAction | dict[str, Any],
) -> list[dict[str, str]]:
    entry = outline_entry if isinstance(outline_entry, dict) else outline_entry.model_dump()
    bible = story_bible if isinstance(story_bible, dict) else story_bible.model_dump()
    ledger = continuity_ledger if isinstance(continuity_ledger, dict) else continuity_ledger.model_dump()
    action = developmental_action if isinstance(developmental_action, dict) else developmental_action.model_dump()
    profile = _story_bible_genre_profile(bible)
    continuity_payload = _chapter_continuity_payload(chapter)
    return [
        {
            "role": "system",
            "content": (
                "You are a structural fiction reviser applying a developmental editor's chapter action. "
                "Return revised chapter prose only, with no heading, notes, JSON, markdown fences, or explanation."
            ),
        },
        {
            "role": "user",
            "content": (
                f"Apply the developmental revision action to chapter {chapter.chapter_number} of '{project.title}'.\n\n"
                f"Story bible:\n{json.dumps(bible, indent=2)}\n\n"
                f"Selected genre profile:\n{_genre_profile_block(profile)}\n\n"
                f"Chapter outline:\n{json.dumps(entry, indent=2)}\n\n"
                f"Chapter continuity state:\n{json.dumps(continuity_payload, indent=2)}\n\n"
                f"Current continuity ledger:\n{json.dumps(ledger, indent=2)}\n\n"
                f"Developmental action:\n{json.dumps(action, indent=2)}\n\n"
                f"Manuscript QA context:\n{json.dumps(_qa_editing_context(qa_report), indent=2)}\n\n"
                f"Current chapter prose:\n{chapter.content or ''}\n\n"
                "Developmental revision rules:\n"
                "- preserve the approved chapter number, POV, named entities, canon, and the core continuity outcome unless the action explicitly requires a sharper consequence\n"
                "- if action is rewrite, rebuild the weakest structural beats so required_story_change and permanent_consequence happen visibly on the page\n"
                "- if action is bridge, add connective motivation, causality, or aftermath inside the existing chapter rather than adding a detached scene\n"
                "- if action is merge or cut, compress repeated material and make the chapter carry only the permanent consequence that must survive\n"
                "- if action is reorder, clarify causality and before/after state without changing the approved outline order\n"
                "- make the chapter less cuttable by adding one irreversible protagonist choice, cost, reveal, relationship fracture, or world-state change\n"
                "- keep continuity stable with the chapter continuity state and current ledger\n"
                "- do not include an editorial memo, diff, heading, outline summary, or future-planning language\n\n"
                "Return revised chapter prose only."
            ),
        },
    ]


@book_form_prompt
def build_publication_humanization_messages(
    project: Project,
    chapter: ChapterDraft,
    outline_entry: StructuredOutlineEntry | dict[str, Any],
    story_bible: StoryBible | dict[str, Any],
    continuity_ledger: ContinuityLedger | dict[str, Any],
    qa_report: ManuscriptQaReport,
) -> list[dict[str, str]]:
    entry = outline_entry if isinstance(outline_entry, dict) else outline_entry.model_dump()
    bible = story_bible if isinstance(story_bible, dict) else story_bible.model_dump()
    ledger = continuity_ledger if isinstance(continuity_ledger, dict) else continuity_ledger.model_dump()
    profile = _story_bible_genre_profile(bible)
    style_profile = bible.get("style_profile") or {}
    return [
        {
            "role": "system",
            "content": (
                "You are a fiction editor specializing in human character texture. "
                "Return revised chapter prose only, with no heading, notes, JSON, or markdown fences."
            ),
        },
        {
            "role": "user",
            "content": (
                f"Humanize chapter {chapter.chapter_number} of '{project.title}' for publication-quality fiction.\n\n"
                f"Story bible:\n{json.dumps(bible, indent=2)}\n\n"
                f"Selected genre profile:\n{_genre_profile_block(profile)}\n\n"
                f"Prose style profile:\n{json.dumps(style_profile, indent=2)}\n\n"
                f"Chapter outline:\n{json.dumps(entry, indent=2)}\n\n"
                f"Continuity ledger:\n{json.dumps(ledger, indent=2)}\n\n"
                f"Manuscript QA context:\n{json.dumps(_qa_editing_context(qa_report), indent=2)}\n\n"
                f"Current chapter prose:\n{chapter.content or ''}\n\n"
                "Humanization rules:\n"
                "- preserve plot events, continuity outcome, chapter order, POV, and named canon\n"
                "- keep the same basic scene but make characters sound like people, not embodiments of disciplines, job titles, or ideologies\n"
                "- add or sharpen one ordinary human beat where the scene supports it: fear, jealousy, tenderness, humor, fatigue, shame, resentment, private desire, or contradiction\n"
                "- replace neutral explanation with subtext, disagreement, evasion, memory, embarrassment, care, or irritation when it can carry the same information\n"
                "- give any major side character on page one independent want or friction that is not only warning, calculating, validating, or explaining\n"
                "- do not add a new subplot, new canon entity, new scene break, author note, or chapter heading\n"
                "- avoid melodrama; the human beat should feel specific, small enough to believe, and consequential enough to change how the reader understands the character\n\n"
                "Return revised chapter prose only."
            ),
        },
    ]


@book_form_prompt
def build_publication_compression_messages(
    project: Project,
    chapter: ChapterDraft,
    outline_entry: StructuredOutlineEntry | dict[str, Any],
    story_bible: StoryBible | dict[str, Any],
    continuity_ledger: ContinuityLedger | dict[str, Any],
    qa_report: ManuscriptQaReport,
) -> list[dict[str, str]]:
    entry = outline_entry if isinstance(outline_entry, dict) else outline_entry.model_dump()
    bible = story_bible if isinstance(story_bible, dict) else story_bible.model_dump()
    ledger = continuity_ledger if isinstance(continuity_ledger, dict) else continuity_ledger.model_dump()
    profile = _story_bible_genre_profile(bible)
    style_profile = bible.get("style_profile") or {}
    target_min = chapter.run.min_words_per_chapter if chapter.run else "configured minimum"
    target_max = chapter.run.max_words_per_chapter if chapter.run else "configured maximum"
    return [
        {
            "role": "system",
            "content": (
                "You are a publication line editor doing a ruthless but continuity-safe prose compression pass. "
                "Return revised chapter prose only, with no heading, notes, JSON, or markdown fences."
            ),
        },
        {
            "role": "user",
            "content": (
                f"Compress chapter {chapter.chapter_number} of '{project.title}' after the long-draft pass.\n\n"
                f"Story bible:\n{json.dumps(bible, indent=2)}\n\n"
                f"Selected genre profile:\n{_genre_profile_block(profile)}\n\n"
                f"Prose style profile:\n{json.dumps(style_profile, indent=2)}\n\n"
                f"Chapter outline:\n{json.dumps(entry, indent=2)}\n\n"
                f"Continuity ledger:\n{json.dumps(ledger, indent=2)}\n\n"
                f"Manuscript QA context:\n{json.dumps(_qa_editing_context(qa_report), indent=2)}\n\n"
                f"Current word count: {chapter.word_count}. Final target range: {target_min}-{target_max}.\n\n"
                f"Current chapter prose:\n{chapter.content or ''}\n\n"
                "Compression rules:\n"
                "- preserve plot events, continuity outcome, chapter order, POV, named canon, and the final concrete story state\n"
                "- trim 15-25% when the chapter is bloated, but do not cut below the final target range if the chapter is already short\n"
                "- cut repeated explanation, thesis statements, duplicated emotional labeling, and repeated atmospheric setup before cutting action or dialogue\n"
                "- reduce repeated motifs and generated-feeling clusters such as damp, brine, pressure, resonance, structural, truth, memory, guilt, wet stone, copper, and similar signature terms\n"
                "- vary paragraph shape and keep only the sensory details that reveal character, conflict, or world state\n"
                "- keep the ending concrete and visible; do not replace it with a summary of theme or future stakes\n"
                "- do not add a new scene, new twist, new system rule, new character, chapter heading, author note, or outline summary\n\n"
                "Return compressed chapter prose only."
            ),
        },
    ]


def build_json_repair_messages(raw_text: str, label: str, issue: str | None = None) -> list[dict[str, str]]:
    issue_text = f"\nParser or schema error:\n{issue}\n\n" if issue else "\n"
    return [
        {
            "role": "system",
            "content": (
                "Repair malformed or schema-invalid JSON. Return valid JSON only with no markdown fences or commentary."
            ),
        },
        {
            "role": "user",
            "content": (
                f"The following {label} output should have been valid JSON matching the requested schema.\n"
                "Repair it into schema-valid JSON while preserving the original meaning as closely as possible."
                f"{issue_text}"
                f"{raw_text}"
            ),
        },
    ]


def extract_json_payload(text: str) -> Any:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\s*```$", "", cleaned)
        cleaned = cleaned.strip()

    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        pass

    # Inspect top-level spans only. A truncated object must not turn into its
    # first complete child array/dict (or a string containing a JSON example).
    index = 0
    decoder = json.JSONDecoder()
    while index < len(cleaned):
        if cleaned[index] not in "[{":
            index += 1
            continue
        start = index
        stack = []
        quoted = escaped = False
        while index < len(cleaned):
            char = cleaned[index]
            if quoted:
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == '"':
                    quoted = False
            elif char == '"':
                quoted = True
            elif char in "[{":
                stack.append(char)
            elif char in "]}":
                if not stack or (stack[-1], char) not in {("[", "]"), ("{", "}")}:
                    raise ValueError("Structured model output contained an invalid top-level JSON container.")
                stack.pop()
                if not stack:
                    break
            index += 1
        if stack:
            raise ValueError("Structured model output contained an incomplete top-level JSON container.")
        candidate = cleaned[start:index + 1]
        try:
            payload, _ = decoder.raw_decode(candidate)
            return payload
        except json.JSONDecodeError:
            # Prose may contain balanced bracketed labels before its JSON.
            # Never search inside the rejected span for a usable child value.
            if start == 0:
                raise ValueError("Structured model output contained invalid top-level JSON.")
        index += 1
    raise ValueError("Structured model output was not valid JSON.")


def parse_story_bible(text: str) -> StoryBible:
    payload = extract_json_payload(text)
    if isinstance(payload, dict) and "story_bible" in payload:
        payload = payload["story_bible"]
    return StoryBible.model_validate(payload)


def _normalize_outline_payload(payload: Any) -> Any:
    if isinstance(payload, dict):
        for key in ("chapters", "outline", "chapter_outline"):
            if key in payload:
                payload = payload[key]
                break

    if isinstance(payload, dict):
        chapter_field_names = {
            "chapter_number",
            "act",
            "title",
            "objective",
            "conflict_turn",
            "character_turn",
            "reveal",
            "ending_state",
        }
        if chapter_field_names & set(payload.keys()):
            return [payload]

        if payload and all(str(key).strip().isdigit() for key in payload.keys()):
            return [payload[key] for key in sorted(payload.keys(), key=lambda item: int(str(item).strip()))]

    return payload


def parse_outline_chunk(text: str, start_chapter: int, end_chapter: int, book_spec=None) -> list[dict[str, Any]]:
    payload = _normalize_outline_payload(extract_json_payload(text))
    try:
        outline = TypeAdapter(list[StructuredOutlineEntry]).validate_python(payload)
    except ValidationError as exc:
        raise ValueError(f"Outline chunk JSON was invalid: {exc}") from exc

    expected_numbers = list(range(start_chapter, end_chapter + 1))
    actual_numbers = [item.chapter_number for item in outline]
    if actual_numbers != expected_numbers:
        raise ValueError(
            "Outline chunk returned chapter numbers "
            + ", ".join(str(number) for number in actual_numbers)
            + f", but expected {start_chapter} through {end_chapter}."
        )

    if uses_book_contract(book_spec):
        return _book_outline_payload(outline, book_spec)
    if any(not item.chapter_mode.strip() for item in outline):
        raise ValueError("Outline chunk entries must include a chapter_mode for every chapter.")

    invalid_modes = sorted({item.chapter_mode for item in outline if item.chapter_mode not in ALLOWED_CHAPTER_MODES})
    if invalid_modes:
        raise ValueError(
            "Outline chunk entries use unsupported chapter_mode values: "
            + ", ".join(invalid_modes)
            + "."
        )

    for item in outline:
        if item.chapter_mode.lower() in {"breather", "aftermath"}:
            if not item.civilian_life_detail.strip():
                raise ValueError(
                    f"Breather or aftermath chapter {item.chapter_number} is missing civilian_life_detail."
                )
            if not item.emotional_reveal.strip():
                raise ValueError(
                    f"Breather or aftermath chapter {item.chapter_number} is missing emotional_reveal."
                )
            if not item.ideology_pressure.strip():
                raise ValueError(
                    f"Breather or aftermath chapter {item.chapter_number} is missing ideology_pressure."
                )

    return [item.model_dump() for item in outline]


def _book_outline_payload(outline, spec):
    # Mode is descriptive metadata for arbitrary forms, not a prescribed list
    # of thriller scene types. Structural coverage/numbering remain mandatory.
    default = {"nonfiction": "essay", "poetry": "poem", "drama": "dramatic_scene"}.get(spec.get("content_kind"), "narrative")
    return [item.model_copy(update={"chapter_mode": item.chapter_mode or default}).model_dump() for item in outline]


def parse_outline(text: str, requested_chapters: int, book_spec=None) -> list[dict[str, Any]]:
    payload = _normalize_outline_payload(extract_json_payload(text))
    try:
        outline = TypeAdapter(list[StructuredOutlineEntry]).validate_python(payload)
    except ValidationError as exc:
        raise ValueError(f"Outline JSON was invalid: {exc}") from exc

    if len(outline) != requested_chapters:
        raise ValueError(
            f"Outline returned {len(outline)} chapters, but {requested_chapters} were required."
        )

    expected_numbers = list(range(1, requested_chapters + 1))
    actual_numbers = [item.chapter_number for item in outline]
    if actual_numbers != expected_numbers:
        raise ValueError("Outline chapter numbers must run sequentially from 1 to the requested chapter count.")

    if uses_book_contract(book_spec):
        return _book_outline_payload(outline, book_spec)

    if any(not item.chapter_mode.strip() for item in outline):
        raise ValueError("Outline entries must include a chapter_mode for every chapter.")

    invalid_modes = sorted({item.chapter_mode for item in outline if item.chapter_mode not in ALLOWED_CHAPTER_MODES})
    if invalid_modes:
        raise ValueError(
            "Outline entries use unsupported chapter_mode values: "
            + ", ".join(invalid_modes)
            + "."
        )

    minimum_setbacks = max(1, math.ceil(requested_chapters * 0.3))
    setback_count = sum(1 for item in outline if item.outcome_type.lower() in {"setback", "reversal"})
    if setback_count < minimum_setbacks:
        raise ValueError(
            f"Outline must contain at least {minimum_setbacks} setback or reversal chapters, but only {setback_count} were provided."
        )

    clean_win_streak = 0
    for item in outline:
        if item.outcome_type.lower() == "win":
            clean_win_streak += 1
        else:
            clean_win_streak = 0
        if clean_win_streak > 2:
            raise ValueError("Outline contains more than two consecutive clean wins.")

        if item.chapter_mode.lower() in {"breather", "aftermath"}:
            if not item.civilian_life_detail.strip():
                raise ValueError(
                    f"Breather or aftermath chapter {item.chapter_number} is missing civilian_life_detail."
                )
            if not item.emotional_reveal.strip():
                raise ValueError(
                    f"Breather or aftermath chapter {item.chapter_number} is missing emotional_reveal."
                )
            if not item.ideology_pressure.strip():
                raise ValueError(
                    f"Breather or aftermath chapter {item.chapter_number} is missing ideology_pressure."
                )

    if requested_chapters >= 3:
        midpoint_start = max(2, math.ceil(requested_chapters * 0.4))
        midpoint_end = max(midpoint_start, math.floor(requested_chapters * 0.7))
        midpoint_has_reversal = any(
            midpoint_start <= item.chapter_number <= midpoint_end and item.outcome_type.lower() == "reversal"
            for item in outline
        )
        if not midpoint_has_reversal:
            raise ValueError(
                f"Outline must include a midpoint reversal between chapters {midpoint_start} and {midpoint_end}."
            )

    if requested_chapters >= 4:
        for chunk_start in range(0, requested_chapters, 4):
            chunk = outline[chunk_start : chunk_start + 4]
            if not any(item.chapter_mode.lower() in {"breather", "aftermath"} for item in chunk):
                start_number = chunk[0].chapter_number
                end_number = chunk[-1].chapter_number
                raise ValueError(
                    f"Outline must include a breather or aftermath chapter between chapters {start_number} and {end_number}."
                )

    for index, item in enumerate(outline):
        recent_modes = {previous.chapter_mode for previous in outline[max(0, index - 2) : index]}
        if item.chapter_mode in recent_modes:
            raise ValueError(
                f"Chapter {item.chapter_number} repeats chapter_mode '{item.chapter_mode}' from one of the previous 2 chapters."
            )

    return [item.model_dump() for item in outline]


def parse_chapter_plan(text: str, book_spec=None) -> ChapterPlan:
    payload = extract_json_payload(text)
    if isinstance(payload, dict) and "plan" in payload:
        payload = payload["plan"]
    plan = ChapterPlan.model_validate(payload)
    if uses_book_contract(book_spec):
        if not plan.scene_beats or not plan.ending_hook.strip():
            raise ValueError("Book chapter plan requires concrete beats/sections and an assigned ending state.")
        return plan
    required_story_turn_fields = [
        "irreversible_change",
        "protagonist_choice",
        "permanent_consequence",
        "why_this_chapter_cannot_be_cut",
        "state_before",
        "state_after",
    ]
    missing_fields = [
        field_name
        for field_name in required_story_turn_fields
        if not getattr(plan.story_turn, field_name).strip()
    ]
    if not plan.story_turn.choice_alternatives:
        missing_fields.append("choice_alternatives")
    if missing_fields:
        raise ValueError("Chapter plan must include a complete story_turn: " + ", ".join(missing_fields) + ".")
    return plan


def parse_chapter_critique(text: str) -> ChapterCritique:
    payload = extract_json_payload(text)
    if isinstance(payload, dict) and "critique" in payload:
        payload = payload["critique"]
    return ChapterCritique.model_validate(payload)


def parse_continuity_update(text: str, *, source_text: str | None = None) -> ChapterContinuityUpdate:
    from .continuity_evidence import bind_source_evidence

    payload = extract_json_payload(text)
    if isinstance(payload, dict) and "continuity_update" in payload:
        payload = payload["continuity_update"]
    return ChapterContinuityUpdate.model_validate(bind_source_evidence(payload, source_text))


def parse_manuscript_qa_report(text: str) -> ManuscriptQaReport:
    payload = extract_json_payload(text)
    if isinstance(payload, dict) and "qa_report" in payload:
        payload = payload["qa_report"]
    return ManuscriptQaReport.model_validate(payload)


def parse_developmental_rewrite_plan(text: str) -> DevelopmentalRewritePlan:
    payload = extract_json_payload(text)
    if isinstance(payload, dict):
        for key in ("developmental_rewrite_plan", "rewrite_plan", "plan"):
            if key in payload:
                payload = payload[key]
                break
    return DevelopmentalRewritePlan.model_validate(payload)


def sanitize_chapter_content(content: str) -> str:
    cleaned = content.strip()
    cleaned = re.sub(
        r"^\s*(?:#{1,6}\s*)?chapter\s+\d+\s*[:\-\u2014]?\s*[^\n]*\n+",
        "",
        cleaned,
        flags=re.IGNORECASE,
    )
    return cleaned.strip()
