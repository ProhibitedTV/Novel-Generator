from __future__ import annotations

import json
import re
from types import SimpleNamespace

import pytest

from novel_generator.dependencies import get_session_factory
from novel_generator.models import ChapterStatus, RunStatus
from novel_generator.repositories import create_chapters_from_outline, create_project, create_run, ensure_provider_configs
from novel_generator.schemas import ChapterContinuityUpdate, ManuscriptQaReport, ProjectCreate, RunCreate
from novel_generator.services import autonomous_editorial as editor, pipeline
from novel_generator.services.autonomous_contracts import EditorialReview
from novel_generator.services.prompts import parse_story_bible
from novel_generator.services.providers import ProviderManager
from novel_generator.services.structured_schema_runtime import response_schema_for_stage
from novel_generator.settings import get_settings
from test_pipeline import _story_bible_json, _outline_json


PROSE = "Mara kept the paper ledger. Ivo waited beside the old ferry."
REPAIRED = "Mara locked the paper ledger. Ivo waited beside the old ferry."


def clean_review(numbers):
    return {"reviewed_chapters": numbers, "plot_coherent": True, "canon_consistent": True,
            "prose_clean": True, "ending_complete": True, "issues": []}


def issue(number=1, evidence=PROSE):
    return {"chapter_number": number, "category": "continuity", "problem": "The ledger must be secured.",
            "evidence": evidence, "repair_instruction": "Lock the ledger away."}


def make_run(session, chapters=1):
    project = create_project(session, ProjectCreate(
        title="Test book", premise="Keep the ledger safe.", desired_word_count=11 * chapters,
        requested_chapters=chapters, min_words_per_chapter=8, max_words_per_chapter=16,
        preferred_model="test-model",
    ))
    run = create_run(session, project, RunCreate(project_id=project.id, quality_profile="autonomous"))
    run.story_bible = json.loads(_story_bible_json())
    run.outline = json.loads(_outline_json(chapters))["chapters"]
    create_chapters_from_outline(session, run)
    session.flush()
    session.refresh(run, attribute_names=["chapters"])
    for chapter in run.chapters:
        chapter.content = PROSE
        chapter.word_count = 11
        chapter.summary = "The ledger is safe."
        chapter.status = ChapterStatus.COMPLETED
    run.status = RunStatus.RUNNING
    session.commit()
    return run


def install_fake_provider(monkeypatch, *, review_fn=None, revision=REPAIRED, screen_fn=None):
    calls = []

    def generate(session, run, client, provider, model, build_messages, parser, label, stage, chapter_number=None):
        calls.append((stage, chapter_number))
        if stage == "continuity_update":
            output = ChapterContinuityUpdate(
                chapter_outcome="The ledger is safe.", current_patch_status="Safe", world_state="Safe",
                timeline_entry=f"Chapter {chapter_number}: ledger secured.", open_threads=[],
                open_promises_by_name={}, memory_damage={}, trust_fractures={}, civilian_pressure_points=[],
                emotional_open_loops={},
            ).model_dump()
        else:
            assert stage == "autonomous_review"
            context = json.loads(build_messages()[-1]["content"])
            for field in ("actual_prose", "final_chapter_actual_prose"):
                if field in context:
                    context[field] = re.sub(r"^\[Chapter \d+, paragraph \d+\]\n", "", context[field], flags=re.MULTILINE)
            if context["scope"] in editor.PAIR_SCOPES:
                numbers = [item["chapter_number"] for item in context["actual_chapters"]]
            elif context["scope"] == "whole_book":
                numbers = [item["chapter_number"] for item in context["chapter_map"]]
            else:
                numbers = [context["chapter_number"]]
            output = review_fn(context, numbers) if review_fn else clean_review(numbers)
        return parser(json.dumps(output))

    def chat(session, run, client, provider, model, messages, *, stage, chapter_number=None, **kwargs):
        calls.append((stage, chapter_number))
        if stage == "early_recall_screen":
            if screen_fn:
                return screen_fn(json.loads(messages[-1]["content"]))
            return '{}'  # Malformed screens route to detailed review.
        return revision if stage == "autonomous_revision" else "The ledger is secured beside the ferry."

    monkeypatch.setattr(pipeline, "_generate_structured_output", generate)
    monkeypatch.setattr(pipeline, "_supervised_provider_chat", chat)
    return calls


def test_review_requires_real_prose_evidence_and_exact_coverage():
    chapters = [SimpleNamespace(chapter_number=1, content=PROSE)]
    assert editor.validate_review(json.dumps(clean_review([1])), chapters).passed
    for numbers in ([], [2], [1, 1]):
        with pytest.raises(ValueError):
            editor.validate_review(json.dumps(clean_review(numbers)), chapters)
    review = clean_review([1])
    review["issues"] = [issue(evidence="This never happened in the manuscript.")]
    with pytest.raises(ValueError, match="actual prose"):
        editor.validate_review(json.dumps(review), chapters)
    review["issues"] = [issue(evidence="   ")]
    with pytest.raises(ValueError):
        editor.validate_review(json.dumps(review), chapters)


def test_advisory_preferences_cannot_excuse_failed_required_checks():
    review = clean_review([1])
    review['optional_suggestions'] = [dict(issue(), category='prose', problem='I prefer longer descriptions.')]
    assert EditorialReview.model_validate(review).passed
    review['ending_complete'] = False
    with pytest.raises(ValueError, match='failed check needs an evidenced issue'):
        EditorialReview.model_validate(review)


@pytest.mark.parametrize('optional', [[dict(issue(), evidence='Invented quotation')], [{'not': 'a valid suggestion'}], None, 'not a list'])
def test_unsupported_advice_is_discarded_without_invalidating_required_checks(optional):
    review = clean_review([1])
    review['optional_suggestions'] = optional
    parsed = editor.validate_review(json.dumps(review), [SimpleNamespace(chapter_number=1, content=PROSE)])
    assert parsed.passed and not parsed.optional_suggestions
    assert len(parsed._rejected_optional_suggestions) == 1
    # Optional advice can never supply a missing required check's defect.
    review['ending_complete'] = False
    with pytest.raises(ValueError, match='failed check needs an evidenced issue'):
        editor.validate_review(json.dumps(review), [SimpleNamespace(chapter_number=1, content=PROSE)])


def test_unsupported_advice_is_logged_without_blocking_manuscript_acceptance(configured_environment, monkeypatch):
    def review(context, numbers):
        output = clean_review(numbers)
        output['optional_suggestions'] = [dict(issue(evidence='Invented quotation'), category='prose')]
        return output
    install_fake_provider(monkeypatch, review_fn=review)
    with get_session_factory()() as session:
        run = make_run(session)
        editor.finish_manuscript(session, run, run.chapters, get_settings(), object(), ManuscriptQaReport())
        assert not editor._events(run, 'autonomous_repair_started')
        assert editor._events(run, 'autonomous_advisory_rejected')
        assert not editor._events(run, 'autonomous_review_rejected')
        assert editor._events(run, 'autonomous_quality_passed')


def test_final_gate_accepts_advisory_preferences_without_rewriting(configured_environment, monkeypatch):
    def review(context, numbers):
        output = clean_review(numbers)
        evidence = context.get('actual_prose') or context['final_chapter_actual_prose']
        if context['scope'] != 'canon_identity':
            output['optional_suggestions'] = [dict(issue(evidence=evidence), category='prose',
                problem='I prefer a longer description of the ferry.', repair_instruction='Consider adding more imagery.')]
        return output
    calls = install_fake_provider(monkeypatch, review_fn=review)
    with get_session_factory()() as session:
        run = make_run(session)
        result = editor.finish_manuscript(session, run, run.chapters, get_settings(), object(), ManuscriptQaReport())
        assert result.publication_readiness_label == 'automated checks passed'
        assert run.chapters[0].content == PROSE
        assert not editor._events(run, 'autonomous_repair_started')
        assert editor._events(run, 'autonomous_quality_passed')
        assert all(item['review']['optional_suggestions'] for item in editor._events(run, 'autonomous_review_completed')
                   if item['scope'] != 'canon_identity')
        assert ('autonomous_revision', 1) not in calls


def test_required_defect_is_repaired_while_preferences_remain_advisory(configured_environment, monkeypatch):
    def review(context, numbers):
        output = clean_review(numbers)
        if context['scope'] == 'canon_identity':
            return output
        prose = context['actual_prose']
        output['optional_suggestions'] = [dict(issue(evidence=prose), category='prose',
            problem='I prefer more imagery.', repair_instruction='Consider describing the ferry.')]
        if 'kept' in prose:
            output['issues'] = [issue(evidence=prose)]
            output['canon_consistent'] = False
        return output
    install_fake_provider(monkeypatch, review_fn=review)
    with get_session_factory()() as session:
        run = make_run(session)
        ledger = pipeline._build_initial_ledger(parse_story_bible(_story_bible_json()))
        editor.ensure_chapter(session, run, run.chapters[0], ledger, get_settings(), object())
        assert run.chapters[0].content == REPAIRED
        assert len(editor._events(run, 'autonomous_repair_started')) == 1
        assert [e for e in editor._events(run, 'autonomous_review_completed') if e['scope']=='chapter'][-1]['review']['optional_suggestions']


def test_full_adjacent_review_repairs_a_fact_outside_boundary_excerpts(configured_environment, monkeypatch):
    contradiction = 'Mara signed the same survey months ago.'
    audited = []
    def review(context, numbers):
        output = clean_review(numbers)
        if context['scope'] == 'adjacent_chapters':
            first, second = context['actual_chapters']
            assert 'Mara signed the survey two days ago.' in first['actual_prose']
            assert first['actual_prose'].endswith('Mara reached the dock.')
            audited.append(second['actual_prose'])
            if contradiction in second['actual_prose']:
                output['canon_consistent'] = False
                output['issues'] = [dict(issue(number=2, evidence=contradiction),
                    source_references=[{'chapter_number': 1, 'paragraph_number': 1},
                                       {'chapter_number': 2, 'paragraph_number': 1}],
                    problem='The same survey is signed at contradictory times.', repair_instruction='Align the signature date with Chapter 1.')]
        return output
    calls = install_fake_provider(monkeypatch, review_fn=review)
    with get_session_factory()() as session:
        run = make_run(session, chapters=2)
        first, second = run.chapters
        first.content = 'Mara signed the survey two days ago.\n\n' + 'Ordinary action. ' * 1500 + '\n\nMara reached the dock.'
        second.content = contradiction + '\n\nIvo waited at the ferry.'
        run.min_words_per_chapter = 8
        run.max_words_per_chapter = 4000
        run.target_word_count = sum(len(ch.content.split()) for ch in run.chapters)
        session.commit()
        editor.finish_manuscript(session, run, run.chapters, get_settings(), object(), ManuscriptQaReport())
        assert len(first.content) > 3000
        assert contradiction not in second.content
        assert len(audited) == 3  # Initial allegation, verification, repaired pair.
        assert calls.count(('autonomous_revision', 2)) == 1
        reviews = editor._events(run, 'autonomous_review_completed')
        assert any(item['scope'] == 'adjacent_chapters' and item['review']['issues'] for item in reviews)
        assert editor._events(run, 'autonomous_quality_passed')


def test_invalid_review_retry_retains_source_prose_and_editorial_contract(monkeypatch):
    messages = [{"role": "system", "content": "Editorial contract"},
                {"role": "user", "content": PROSE}]
    invalid = clean_review([1])
    invalid["issues"] = [issue(evidence="Invented quotation")]
    calls = []
    def chat(*args, **kwargs):
        calls.append(args[5])
        return json.dumps(invalid if len(calls) == 1 else clean_review([1]))
    monkeypatch.setattr(pipeline, "_supervised_provider_chat", chat)
    review = pipeline._generate_structured_output(
        None, None, object(), "ollama", "test", lambda: messages,
        lambda raw: editor.validate_review(raw, [SimpleNamespace(chapter_number=1, content=PROSE)]),
        "editorial review", "autonomous_review", 1,
    )
    assert review.passed
    assert calls[1][:2] == messages
    assert "actual prose" in calls[1][-1]["content"]
    assert not any(message["role"] == "assistant" for message in calls[1])
    assert "Invented quotation" not in json.dumps(calls[1])


@pytest.mark.parametrize("genuine_defect", [False, True])
def test_invalid_failed_verdict_is_rejudged_without_promoting_optional_advice(monkeypatch, genuine_defect):
    source = "They promised to lock the ledger. It stayed on the quay."
    messages = [{"role": "system", "content": "Judge whether the promised final action occurs."},
                {"role": "user", "content": source}]
    invalid = {**clean_review([1]), "ending_complete": False,
        "optional_suggestions": [dict(issue(evidence=source), category="prose", problem="Prefer a drier tone.")]}
    verdict = clean_review([1])
    if genuine_defect:
        verdict["ending_complete"] = False
        verdict["issues"] = [dict(issue(evidence=source), category="unresolved_payoff",
            problem="The promised locking never happens.", repair_instruction="Depict the ledger being locked away.")]
    calls = []
    def chat(*args, **kwargs):
        calls.append(args[5])
        return json.dumps(invalid if len(calls) == 1 else verdict)
    monkeypatch.setattr(pipeline, "_supervised_provider_chat", chat)
    review = pipeline._generate_structured_output(None, None, object(), "ollama", "test", lambda: messages,
        lambda raw: editor.validate_review(raw, [SimpleNamespace(chapter_number=1, content=source)]),
        "editorial review", "autonomous_review", 1)
    assert len(calls) == 2
    assert calls[1][:2] == messages
    assert "Prefer a drier tone" not in json.dumps(calls[1])
    assert "input_value" not in calls[1][-1]["content"]
    assert review.passed is not genuine_defect
    assert bool(review.issues) is genuine_defect


def test_review_validation_retry_finalizes_evidence_without_restarting_thinking(monkeypatch):
    from novel_generator.services.provider_controls import make_ollama_controls_marker, extract_ollama_controls_marker
    messages = [make_ollama_controls_marker(think=True, temperature=1.0),
        {'role':'system','content':'Editorial contract'}, {'role':'user','content':PROSE}]
    invalid = clean_review([1]); invalid['issues'] = [issue(evidence='Invented quotation')]
    calls = []
    def chat(*args, **kwargs):
        calls.append(args[5])
        return json.dumps(invalid if len(calls)==1 else clean_review([1]))
    monkeypatch.setattr(pipeline, '_supervised_provider_chat', chat)
    review = pipeline._generate_structured_output(None, None, object(), 'ollama', 'editor', lambda:messages,
        lambda raw:editor.validate_review(raw, [SimpleNamespace(chapter_number=1, content=PROSE)]),
        'editorial review', 'autonomous_review', 1)
    assert review.passed
    assert extract_ollama_controls_marker(calls[0])[1]['think'] is True
    corrected, controls = extract_ollama_controls_marker(calls[1])
    assert controls == {'think':False, 'temperature':1.0}
    assert corrected[:2] == messages[1:]


def test_continuity_controls_are_scoped_and_invalidate_cached_pair_audits(configured_environment, monkeypatch):
    from novel_generator.services.provider_controls import extract_ollama_controls_marker
    from novel_generator.schemas import ContinuityLedger
    config = get_settings()
    monkeypatch.setattr(config, 'ollama_continuity_think', True)
    monkeypatch.setattr(config, 'ollama_continuity_temperature', 1.0)
    captured = []
    def generate(session, run, client, provider, model, build_messages, parser, label, stage, chapter_number=None):
        clean, controls = extract_ollama_controls_marker(build_messages())
        captured.append((clean, controls))
        numbers = [ch.chapter_number for ch in run.chapters] if 'actual_chapters' in json.loads(clean[-1]['content']) else [1]
        return parser(json.dumps(clean_review(numbers)))
    monkeypatch.setattr(pipeline, '_generate_structured_output', generate)
    with get_session_factory()() as session:
        run = make_run(session, chapters=2)
        ledger = ContinuityLedger(current_patch_status='Opening', world_state='Opening')
        context = editor._adjacent_context(run, run.chapters, ledger)
        assert context['premise'] == run.project.premise
        editor._review(session, run, run.chapters, context, object(), 'adjacent_chapters')
        editor._review(session, run, run.chapters, context, object(), 'adjacent_chapters')
        assert len(captured)==1
        config.ollama_continuity_temperature=0.7
        editor._review(session, run, run.chapters, context, object(), 'adjacent_chapters')
        assert len(captured)==2 and captured[1][1]['temperature']==0.7
        editor._review(session, run, [run.chapters[0]], editor._context(run, run.chapters[0], ledger), object(), 'chapter')
        assert captured[0][1]=={'think':True, 'temperature':1.0}
        assert captured[-1][1]=={}
        assert 'Only continuity, character, or causality issues' in captured[0][0][0]['content']
        assert all(ch.content in re.sub(r'^\[Chapter \d+, paragraph \d+\]\n', '', item['actual_prose'], flags=re.MULTILINE)
            for ch,item in zip(run.chapters, context['actual_chapters']))


def test_missing_boolean_checks_and_unevidenced_failures_are_not_passes():
    with pytest.raises(ValueError):
        EditorialReview.model_validate({"reviewed_chapters": [1], "issues": []})
    review = clean_review([1])
    review["plot_coherent"] = False
    with pytest.raises(ValueError, match="evidenced issue"):
        EditorialReview.model_validate(review)
    review = clean_review([1])
    review["ending_complete"] = False
    review["issues"] = [dict(issue(), category="prose")]
    result = EditorialReview.model_validate(review)
    assert result.ending_complete is False and not result.passed
    schema = response_schema_for_stage("autonomous_review")
    assert set(clean_review([1])) <= set(schema["required"])


def test_evidence_accepts_ordered_excerpts_but_not_fabricated_or_reordered_segments():
    source = "Mara kept the paper ledger. Ivo waited beside the old ferry."
    assert editor._grounded_evidence("Mara kept the paper […] Ivo waited beside the old ferry...", source)
    assert not editor._grounded_evidence("Mara burned the paper […] Ivo waited beside the old ferry", source)
    assert not editor._grounded_evidence("Ivo waited beside the old ferry […] Mara kept the paper", source)
    assert not editor._grounded_evidence("Mara ... the", source)


def test_evidence_tolerates_dialogue_quote_formatting_but_not_changed_facts():
    source = 'Mara said, “The land is protected. The records cannot be altered.”'
    assert editor._grounded_evidence("Mara said, 'The land is protected.'", source)
    assert editor._grounded_evidence("'The land is protected.' ... 'The records cannot be altered.'", source)
    assert not editor._grounded_evidence("Mara said, 'The land is condemned.'", source)
    assert not editor._grounded_evidence("'The records can be altered.'", source)
    assert not editor._grounded_evidence("\"'\u201c\u201d", source)


def test_short_opening_excerpt_with_long_grounded_remainder_is_valid():
    source = "These records from the archive detail the initial agreements between the two valleys."
    assert editor._grounded_evidence("These records... detail the initial agreements between the two valleys.", source)
    assert not editor._grounded_evidence("These records... erase the initial agreements between the two valleys.", source)


def test_chapter_review_cannot_order_a_future_chapter_to_supply_its_payoff():
    data = clean_review([1])
    data["issues"] = [dict(issue(), repair_instruction="The next chapter must resolve the treaty.")]
    with pytest.raises(ValueError, match="future chapter"):
        editor.validate_chapter_repair_scope(EditorialReview.model_validate(data))


def test_paragraph_evidence_is_attached_from_source_not_model_text():
    chapters = [SimpleNamespace(chapter_number=1, content="Yes.\n\nShe closed the ledger.\n\nNo.")]
    data = clean_review([1])
    data["issues"] = [dict(issue(evidence="Model text is ignored for valid paragraph references."), evidence_paragraphs=[1, 3])]
    review = editor.validate_review(json.dumps(data), chapters)
    assert review.issues[0].evidence == "Yes. [...] No."
    assert editor._numbered_prose(chapters[0].content, 1).count("She closed the ledger.") == 1


def test_repeated_definition_hints_preserve_source_numbers_across_section_headings():
    definition = 'The Loan Record contains the item ID and borrower ID, checkout and return dates, agreed due date, checkout and return conditions, and volunteer initials. These fields describe one specific transaction and keep its history intact.'
    text = 'Introduction.\n\n### The Loan Record\n' + definition + '\n\nIntervening information.\n\n' + definition
    assert editor._repeated_passages(text) == [{'source_paragraphs': [2, 4], 'actual_excerpt': definition}]
    assert editor._repeated_passages('A refrain.\n\nA refrain.') == []


def test_repeat_hints_do_not_alter_prose_or_automatically_reject_poetic_repetition(configured_environment):
    from novel_generator.schemas import ContinuityLedger
    with get_session_factory()() as session:
        run = make_run(session)
        repeated = ' '.join(['refrain'] * 30)
        run.chapters[0].content = repeated + '\n\n' + repeated
        run.story_bible = {**run.story_bible, 'book_spec': {'content_kind': 'poetry', 'book_type': 'refrain sequence'}}
        context = editor._context(run, run.chapters[0], ContinuityLedger(current_patch_status='Opening', world_state='Opening'))
        assert context['repeated_passages_to_verify'][0]['source_paragraphs'] == [1, 2]
        assert context['actual_prose'] == run.chapters[0].content
        assert editor.validate_review(json.dumps(clean_review([1])), run.chapters).passed


def test_book_repeat_hints_identify_nonadjacent_source_paragraphs_without_inventing_content():
    repeated = ' '.join(f'word{i}' for i in range(35))
    chapters = [SimpleNamespace(chapter_number=1, content='Opening.\n\n' + repeated),
        SimpleNamespace(chapter_number=2, content='Independent middle.'),
        SimpleNamespace(chapter_number=3, content=repeated + '\n\nEnding.')]
    assert editor._book_repeated_passages(chapters) == [{
        'source_locations': [{'chapter_number': 1, 'paragraph': 2}, {'chapter_number': 3, 'paragraph': 1}],
        'actual_excerpt': repeated}]


def test_book_coverage_is_constrained_in_provider_schema_without_accepting_incomplete_reviews():
    from novel_generator.services.structured_schema_runtime import extract_schema_marker, make_schema_marker
    numbers = list(range(1, 25))
    clean, schema, name = extract_schema_marker([make_schema_marker("autonomous_review"), editor._coverage_marker(numbers)])
    assert clean == []
    assert schema["properties"]["reviewed_chapters"]["const"] == numbers
    assert schema["$defs"]["EditorialIssue"]["properties"]["chapter_number"]["enum"] == numbers
    chapters = [SimpleNamespace(chapter_number=n, content=PROSE) for n in numbers]
    with pytest.raises(ValueError, match="exactly chapters"):
        editor.validate_review(json.dumps(clean_review([24])), chapters)
    assert editor.validate_review(json.dumps(clean_review(numbers)), chapters).passed


def test_pair_schema_matches_its_factual_scope_and_keeps_actual_conflicts_blocking():
    from novel_generator.services.structured_schema_runtime import extract_schema_marker
    _, schema, _ = extract_schema_marker([editor._coverage_marker([1, 2], "adjacent_chapters")])
    assert schema["properties"]["prose_clean"]["const"] is True
    assert schema["properties"]["ending_complete"]["const"] is True
    assert schema["$defs"]["EditorialIssue"]["properties"]["category"]["enum"] == ["continuity", "character", "causality"]
    assert schema["properties"]["optional_suggestions"]["maxItems"] == 0
    data = clean_review([1, 2])
    data["canon_consistent"] = False
    data["issues"] = [issue(number=2)]
    assert not editor.validate_review(json.dumps(data), [
        SimpleNamespace(chapter_number=1, content=PROSE), SimpleNamespace(chapter_number=2, content=PROSE)]).passed


@pytest.mark.parametrize('scope', ['chapter', 'final_chapter', 'source_accuracy'])
def test_numbered_audits_require_actual_references_instead_of_quoting_absent_rules(scope):
    from novel_generator.services.structured_schema_runtime import extract_schema_marker
    _, schema, _ = extract_schema_marker([editor._coverage_marker([1], scope, paragraph_count=2)])
    required = schema['$defs']['EditorialIssue']
    assert 'evidence_paragraphs' in required['required']
    assert required['properties']['evidence']['const'] == 'Source paragraphs'
    assert required['properties']['evidence_paragraphs']['minItems'] == 1
    assert required['properties']['evidence_paragraphs']['items']['enum'] == [1, 2]
    data = clean_review([1])
    data['issues'] = [dict(issue(evidence='Source paragraphs'), evidence_paragraphs=[2],
                         problem='The card description omits the privacy rule.')]
    review = editor.validate_review(json.dumps(data), [SimpleNamespace(chapter_number=1,
        content='Setup.\n\nThe Borrower Card stores contact details.')])
    assert review.issues[0].evidence == 'The Borrower Card stores contact details.'


@pytest.mark.parametrize('content_kind', ['fiction', 'nonfiction', 'poetry', 'drama'])
def test_structural_repairs_rewrite_the_chapter_in_its_book_form(configured_environment, monkeypatch, content_kind):
    from novel_generator.services.autonomous_contracts import EditorialIssue
    with get_session_factory()() as session:
        run = make_run(session)
        run.story_bible = {**run.story_bible, 'book_spec': {
            'genre_profile': 'custom', 'book_type': 'requested form', 'content_kind': content_kind,
            'source_material': 'Procedure: a card contains an ID and contact detail.'}}
        session.commit()
        ledger = pipeline._build_initial_ledger(parse_story_bible(_story_bible_json()))
        diagnosis = EditorialIssue.model_validate(dict(issue(), repair_scope='chapter'))
        captured = []
        def chat(*args, **kwargs):
            captured.append((args[5], kwargs['metadata']['repair_mode']))
            return REPAIRED
        monkeypatch.setattr(pipeline, '_supervised_provider_chat', chat)
        editor._repair(session, run, run.chapters[0], ledger, [diagnosis], get_settings(), object(), 'draft')
        assert captured[0][1] == 'chapter'
        assert 'content: ' + content_kind in captured[0][0][0]['content']
        assert 'restore missing assigned sections' in captured[0][0][0]['content']
        assert editor._events(run, 'autonomous_repair_started')[-1]['repair_kind'] == 'chapter'
        assert run.chapters[0].content == REPAIRED


@pytest.mark.parametrize("evidence", [
    "The channel collapsed. (Para 1) ... Not all of it. (Para 3)",
    "The channel collapsed. (Para. 1) ... Not all of it. [Paragraph 3]",
    "[Chapter 10, paragraph 1] ... [Chapter 10, paragraph 3]",
    "Paragraph 1: First statement ... Paragraph 3: Second statement",
    "Paragraph 1 and Paragraph 3",
    "(P1) ... [P3]",
])
def test_local_model_inline_source_labels_attach_exact_paragraphs(evidence):
    data = clean_review([10])
    data["issues"] = [issue(number=10, evidence=evidence)]
    review = editor.validate_review(json.dumps(data), [SimpleNamespace(chapter_number=10,
        content="The feeder channel collapsed three days ago.\n\nShe inspected the ruin.\n\nPart of its arch remained suspended.")])
    assert review.issues[0].evidence_paragraphs == [1, 3]
    assert review.issues[0].evidence == "The feeder channel collapsed three days ago. [...] Part of its arch remained suspended."


@pytest.mark.parametrize("evidence", ["(Para 4)", "(Para 3) ... (Para 1)", "[Chapter 9, paragraph 1]"])
def test_inline_source_labels_cannot_invent_or_reorder_source(evidence):
    data = clean_review([10])
    data["issues"] = [issue(number=10, evidence=evidence)]
    with pytest.raises(ValueError, match="paragraph"):
        editor.validate_review(json.dumps(data), [SimpleNamespace(chapter_number=10, content="One.\n\nTwo.\n\nThree.")])


def test_actual_prose_mentions_of_paragraph_numbers_are_not_navigation_labels():
    prose = "The instruction says to read Paragraph 40 before filing."
    data = clean_review([1])
    data["issues"] = [issue(evidence=prose)]
    review = editor.validate_review(json.dumps(data), [SimpleNamespace(chapter_number=1, content=prose)])
    assert review.issues[0].evidence == prose
    assert review.issues[0].evidence_paragraphs == []


@pytest.mark.parametrize("references", [[0], [4], [2, 1], [1, 1]])
def test_invalid_paragraph_references_are_rejected(references):
    data = clean_review([1])
    data["issues"] = [dict(issue(), evidence_paragraphs=references)]
    with pytest.raises(ValueError, match="paragraph references"):
        editor.validate_review(json.dumps(data), [SimpleNamespace(chapter_number=1, content=PROSE)])


def test_review_validation_retries_are_bounded_and_keep_source(monkeypatch):
    calls = []
    def chat(*args, **kwargs):
        calls.append(args[5])
        return "invalid"
    monkeypatch.setattr(pipeline, "_supervised_provider_chat", chat)
    with pytest.raises(ValueError):
        pipeline._generate_structured_output(None, None, object(), "ollama", "test",
            lambda: [{"role": "user", "content": PROSE}], json.loads, "review", "autonomous_review")
    assert len(calls) == 4
    assert all(messages[0]["content"] == PROSE for messages in calls)


def test_autonomous_mode_skips_approval_and_requires_feasible_length(configured_environment):
    with get_session_factory()() as session:
        run = make_run(session)
        assert not run.pause_after_outline
        assert run.developmental_rewrite_enabled
        with pytest.raises(ValueError, match="reachable"):
            create_run(session, run.project, RunCreate(project_id=run.project_id, quality_profile="autonomous", target_word_count=1000))


def test_chapter_repairs_are_rereviewed_and_checkpointed(configured_environment, monkeypatch):
    def review(context, numbers):
        output = clean_review(numbers)
        if "kept" in context["actual_prose"]:
            output["issues"] = [issue()]
        return output

    calls = install_fake_provider(monkeypatch, review_fn=review)
    with get_session_factory()() as session:
        run = make_run(session)
        ledger = pipeline._build_initial_ledger(parse_story_bible(_story_bible_json()))
        editor.ensure_chapter(session, run, run.chapters[0], ledger, get_settings(), object())
        assert run.chapters[0].content == REPAIRED
        assert run.chapters[0].summary is None
        assert run.chapters[0].continuity_update is None
        assert calls.count(("autonomous_review", 1)) == 3  # Repair recheck plus identity audit.
        assert len(editor._events(run, "autonomous_repair_started")) == 1
        assert list((get_settings().artifacts_dir / run.id / "editorial-history").glob("*.md"))
        # Resume on exactly the accepted prose reuses the audit without additional model calls.
        before = len(calls)
        session.expire_all()
        editor.ensure_chapter(session, run, run.chapters[0], ledger, get_settings(), object())
        assert len(calls) == before
        # Any prose change invalidates that audit.
        run.chapters[0].content = REPAIRED + " Now."
        editor.ensure_chapter(session, run, run.chapters[0], ledger, get_settings(), object())
        assert len(calls) == before + 2  # Both general and identity evidence are source-bound.
        assert run.chapters[0].content == REPAIRED + " Now."
        assert editor._events(run, "autonomous_review_completed")[-1]["source_hashes"] == {"1": editor._hash(REPAIRED + " Now.")}


def test_local_repair_preserves_neighbors_and_requires_fresh_review(configured_environment, monkeypatch):
    original = "Mara arrived.\n\nIvo nodded. Ivo nodded.\n\nThe ledger stayed safe."
    def review(context, numbers):
        output = clean_review(numbers)
        if "Ivo nodded. Ivo nodded." in context["actual_prose"]:
            output["issues"] = [dict(issue(evidence="Ivo nodded. Ivo nodded."), category="repetition")]
        return output
    calls = install_fake_provider(monkeypatch, review_fn=review, revision="Ivo nodded.")
    with get_session_factory()() as session:
        run = make_run(session)
        chapter = run.chapters[0]
        chapter.content = original
        session.commit()
        ledger = pipeline._build_initial_ledger(parse_story_bible(_story_bible_json()))
        editor.ensure_chapter(session, run, chapter, ledger, get_settings(), object())
        assert chapter.content == "Mara arrived.\n\nIvo nodded.\n\nThe ledger stayed safe."
        assert chapter.summary is None and chapter.continuity_update is None
        assert calls.count(("autonomous_review", 1)) == 3
        assert len(editor._events(run, "autonomous_repair_started")) == 1


def test_repair_budget_survives_resume_and_rejects_no_progress(configured_environment, monkeypatch):
    monkeypatch.setattr("novel_generator.services.local_prose_repair.repair_plan", lambda *args, **kwargs: None)
    def review(context, numbers):
        output = clean_review(numbers)
        output["issues"] = [issue(evidence=context["actual_prose"])]
        return output

    calls = install_fake_provider(monkeypatch, review_fn=review, revision=PROSE)
    with get_session_factory()() as session:
        run = make_run(session)
        settings = get_settings().model_copy(update={"autonomous_chapter_repair_attempts": 1})
        ledger = pipeline._build_initial_ledger(parse_story_bible(_story_bible_json()))
        with pytest.raises(editor.AutonomousQualityError, match="no usable change"):
            editor.ensure_chapter(session, run, run.chapters[0], ledger, settings, object())
        session.expire_all()
        with pytest.raises(editor.AutonomousQualityError, match="exhausted"):
            editor.ensure_chapter(session, run, run.chapters[0], ledger, settings, object())
        assert calls.count(("autonomous_revision", 1)) == 5  # Two rewrites, then three source-range proposals.


def test_final_gate_cannot_accept_short_book_even_if_reviewer_approves(configured_environment, monkeypatch):
    install_fake_provider(monkeypatch, revision=PROSE)
    with get_session_factory()() as session:
        run = make_run(session)
        run.target_word_count = 16  # Still feasible, but current 11-word manuscript misses the target.
        session.commit()
        with pytest.raises(editor.AutonomousQualityError):
            editor.finish_manuscript(session, run, run.chapters, get_settings(), object(), ManuscriptQaReport())
        assert not editor._events(run, "autonomous_quality_passed")
        report = json.loads((get_settings().artifacts_dir / run.id / "autonomous-quality-report.json").read_text())
        assert report["status"] == "not_passed"


def test_final_gate_repairs_and_rebuilds_metadata_before_acceptance(configured_environment, monkeypatch):
    def review(context, numbers):
        output = clean_review(numbers)
        if context["scope"] == "whole_book" and "kept" in context["final_chapter_actual_prose"]:
            output["issues"] = [issue()]
        return output

    calls = install_fake_provider(monkeypatch, review_fn=review)
    with get_session_factory()() as session:
        run = make_run(session)
        result = editor.finish_manuscript(session, run, run.chapters, get_settings(), object(), ManuscriptQaReport())
        assert run.chapters[0].content == REPAIRED
        assert calls.count(("continuity_update", 1)) == 2
        assert calls.count(("chapter_summary", 1)) == 2
        assert len(editor._events(run, "autonomous_quality_passed")) == 1
        assert result.publication_readiness_label == "automated checks passed"
        assert len(editor._events(run, "autonomous_review_completed")) == 8


def test_revision_can_progress_beyond_three_attempts(configured_environment, monkeypatch):
    def review(context, numbers):
        output = clean_review(numbers)
        if "version4" not in context["actual_prose"]:
            output["issues"] = [issue(evidence=context["actual_prose"])]
        return output
    install_fake_provider(monkeypatch, review_fn=review)
    count = 0
    def chat(*args, **kwargs):
        nonlocal count
        count += 1
        return REPAIRED + f" version{count}"
    monkeypatch.setattr(pipeline, "_supervised_provider_chat", chat)
    with get_session_factory()() as session:
        run = make_run(session)
        ledger = pipeline._build_initial_ledger(parse_story_bible(_story_bible_json()))
        editor.ensure_chapter(session, run, run.chapters[0], ledger, get_settings(), object())
        assert count == 4
        assert len(editor._events(run, "autonomous_repair_started")) == 4


def test_repair_cycle_preserves_latest_saved_version(configured_environment, monkeypatch):
    from novel_generator.services.autonomous_contracts import EditorialIssue
    install_fake_provider(monkeypatch)
    with get_session_factory()() as session:
        run = make_run(session)
        chapter = run.chapters[0]
        ledger = pipeline._build_initial_ledger(parse_story_bible(_story_bible_json()))
        issues = [EditorialIssue.model_validate(issue())]
        editor._repair(session, run, chapter, ledger, issues, get_settings(), object(), "draft")
        monkeypatch.setattr(pipeline, "_supervised_provider_chat", lambda *a, **kw: PROSE)
        with pytest.raises(editor.AutonomousQualityError, match="earlier rejected"):
            editor._repair(session, run, chapter, ledger, issues, get_settings(), object(), "draft")
        assert chapter.content == REPAIRED


def test_structural_issues_precede_polish_and_length(configured_environment, monkeypatch):
    from novel_generator.services.autonomous_contracts import EditorialIssue
    captured = []
    def chat(*args, **kwargs):
        captured.append(json.loads(args[5][1]["content"]))
        return REPAIRED
    monkeypatch.setattr(pipeline, "_supervised_provider_chat", chat)
    with get_session_factory()() as session:
        run = make_run(session)
        ledger = pipeline._build_initial_ledger(parse_story_bible(_story_bible_json()))
        issues = [EditorialIssue.model_validate(dict(issue(), category=category)) for category in ("prose", "length", "continuity")]
        editor._repair(session, run, run.chapters[0], ledger, issues, get_settings(), object(), "final")
        assert [i["category"] for i in captured[0]["diagnoses"]] == ["continuity"]
        saved = editor._events(run, "autonomous_repair_started")[-1]
        assert len(saved["deferred_issues"]) == 2


def test_coordinated_repairs_do_not_starve_repetition_and_keep_budget(configured_environment, monkeypatch):
    from novel_generator.services.autonomous_contracts import EditorialIssue
    with get_session_factory()() as session:
        run = make_run(session)
        run.chapters[0].content = 'The pump broke.\n\nUntouched action.\n\nThe pump broke again.'
        session.commit()
        ledger = pipeline._build_initial_ledger(parse_story_bible(_story_bible_json()))
        diagnoses = [EditorialIssue.model_validate(dict(issue(), category=category,
            evidence='Source paragraphs', evidence_paragraphs=[1, 3])) for category in ('causality', 'repetition')]
        def chat(*args, **kwargs):
            request = json.loads(args[5][1]['content'])
            assert {d['category'] for d in request['diagnoses']} == {'causality', 'repetition'}
            return json.dumps({'edits': [{'id': 1, 'text': 'Gate vibration broke the pump.'}, {'id': 2, 'text': ''}]})
        monkeypatch.setattr(pipeline, '_supervised_provider_chat', chat)
        settings = get_settings().model_copy(update={'autonomous_targeted_repair_attempts': 1})
        editor._repair(session, run, run.chapters[0], ledger, diagnoses, settings, object(), 'draft')
        assert run.chapters[0].content == 'Gate vibration broke the pump.\n\nUntouched action.\n\n'
        event = editor._events(run, 'autonomous_repair_started')[-1]
        assert event['repair_kind'] == 'coordinated' and not event['deferred_issues']
        session.expire_all()
        for diagnosis in diagnoses:
            diagnosis.evidence_paragraphs = [1]
        def rewrite(*args, **kwargs):
            request = json.loads(args[5][1]['content'])
            assert {d['category'] for d in request['repairs']} == {'causality', 'repetition'}
            assert kwargs['metadata']['repair_mode'] == 'chapter'
            return 'The broken gate shook the foundation. The pump failed. She shut the intake.'
        monkeypatch.setattr(pipeline, '_supervised_provider_chat', rewrite)
        editor._repair(session, run, run.chapters[0], ledger, diagnoses, settings, object(), 'draft')
        event = editor._events(run, 'autonomous_repair_started')[-1]
        assert event['repair_kind'] == 'chapter' and event['escalated_from'] == 'coordinated'
        assert len(editor._events(run, 'autonomous_repair_escalated')) == 1


def test_prose_budget_is_separate_and_counts_historical_prose_attempts(configured_environment, monkeypatch):
    from novel_generator.services.autonomous_contracts import EditorialIssue
    install_fake_provider(monkeypatch)
    with get_session_factory()() as session:
        run = make_run(session)
        settings = get_settings().model_copy(update={"autonomous_chapter_repair_attempts": 1, "autonomous_prose_repair_attempts": 1})
        ledger = pipeline._build_initial_ledger(parse_story_bible(_story_bible_json()))
        editor._record(session, run, "autonomous_repair_started", {
            "chapter_number": 1, "phase": "draft", "issues": [issue()], "before_hash": "old-version"})
        diagnosis = EditorialIssue.model_validate(dict(issue(), category="prose"))
        editor._repair(session, run, run.chapters[0], ledger, [diagnosis], settings, object(), "draft")
        assert run.chapters[0].content == REPAIRED
        session.expire_all()
        with pytest.raises(editor.AutonomousQualityError, match="prose repair budget"):
            editor._repair(session, run, run.chapters[0], ledger, [diagnosis], settings, object(), "draft")


@pytest.mark.parametrize("categories", [("causality",), ("character", "causality"), ("continuity",)])
def test_targeted_budget_survives_resume_after_chapter_budget_exhausted(configured_environment, monkeypatch, categories):
    from novel_generator.services.autonomous_contracts import EditorialIssue
    install_fake_provider(monkeypatch)
    with get_session_factory()() as session:
        run = make_run(session)
        settings = get_settings().model_copy(update={"autonomous_chapter_repair_attempts": 1, "autonomous_targeted_repair_attempts": 1})
        ledger = pipeline._build_initial_ledger(parse_story_bible(_story_bible_json()))
        editor._record(session, run, "autonomous_repair_started", {
            "chapter_number": 1, "phase": "draft", "issues": [issue()], "before_hash": "old"})
        diagnoses = [EditorialIssue.model_validate(dict(issue(), category=category, evidence=PROSE)) for category in categories]
        editor._repair(session, run, run.chapters[0], ledger, diagnoses, settings, object(), "draft")
        assert editor._events(run, "autonomous_repair_started")[-1]["repair_kind"] == "targeted"
        session.expire_all()
        for diagnosis in diagnoses:
            diagnosis.evidence = REPAIRED
        with pytest.raises(editor.AutonomousQualityError, match="targeted repair budget"):
            editor._repair(session, run, run.chapters[0], ledger, diagnoses, settings, object(), "draft")


def test_draft_resume_skips_legacy_rewrite_and_rechecks_latest_prose(configured_environment, monkeypatch):
    class ReachedReview(Exception):
        pass
    monkeypatch.setattr(pipeline, "_checkpointed_plan", lambda chapter: object())
    def unexpected(*args, **kwargs):
        pytest.fail("Resume repeated a pre-editorial generation stage")
    monkeypatch.setattr(pipeline, "_supervised_provider_chat", unexpected)
    def review(session, run, chapter, *args):
        assert chapter.content == REPAIRED
        raise ReachedReview
    monkeypatch.setattr(editor, "ensure_chapter", review)
    with get_session_factory()() as session:
        run = make_run(session)
        chapter = run.chapters[0]
        chapter.content = REPAIRED
        run.continuity_ledger = pipeline._build_initial_ledger(pipeline._story_bible_from_run(run)).model_dump()
        editor._record(session, run, "autonomous_repair_started", {
            "chapter_number": 1, "phase": "draft", "issues": [issue()]})
        assert editor.draft_checkpoint(run, chapter)
        with pytest.raises(ReachedReview):
            pipeline._draft_chapter(session, run, chapter, pipeline._outline_entry(run, 1),
                pipeline._story_bible_from_run(run), get_settings(), object())


def test_whole_book_context_does_not_duplicate_final_prose(configured_environment):
    with get_session_factory()() as session:
        run = make_run(session)
        context = editor._book_context(run, run.chapters, ManuscriptQaReport())
        assert context['premise'] == run.project.premise
        assert json.dumps(context).count(PROSE) == 1
        assert context["chapter_map"][0]["actual_prose_supplied_in_final_chapter_field"]


def test_metadata_refresh_invalidates_affected_suffix(configured_environment, monkeypatch):
    calls = install_fake_provider(monkeypatch)
    with get_session_factory()() as session:
        run = make_run(session, chapters=2)
        editor._refresh_metadata(session, run, run.chapters, object())
        first_count = len(calls)
        editor._refresh_metadata(session, run, run.chapters, object())
        assert len(calls) == first_count
        run.chapters[0].content = REPAIRED
        session.commit()
        # A new preceding outcome must force re-extraction of downstream continuity too.
        original = pipeline._generate_structured_output
        def changed(*args, **kwargs):
            result = original(*args, **kwargs)
            if args[8] == "continuity_update" and args[9] == 1:
                result.world_state = "The locked ledger is now in the ferry cabin."
            return result
        monkeypatch.setattr(pipeline, "_generate_structured_output", changed)
        editor._refresh_metadata(session, run, run.chapters, object())
        assert calls.count(("continuity_update", 2)) == 2


def test_unknown_context_capacity_failure_does_not_silently_truncate():
    with pytest.raises(editor.AutonomousQualityError, match="context"):
        editor._check_context([{"content": "x" * 9000}], SimpleNamespace(num_ctx=2048), "ollama")


def test_length_repair_overrides_loose_range_with_concrete_budget(configured_environment, monkeypatch):
    captured = []
    def chat(*args, **kwargs):
        captured.extend(args[5])
        return REPAIRED
    monkeypatch.setattr(pipeline, "_supervised_provider_chat", chat)
    with get_session_factory()() as session:
        run = make_run(session)
        chapter = run.chapters[0]
        chapter.content = PROSE + " " + PROSE
        session.commit()
        ledger = pipeline._build_initial_ledger(pipeline._story_bible_from_run(run))
        editor._repair(session, run, chapter, ledger, editor._length_issues(run, chapter), get_settings(), object(), "final")
        assert json.loads(captured[1]["content"])["context"]["chapter_word_range"] == [11, 11]
        assert "current text is 22 words" in captured[0]["content"]
        assert "Keeping every existing sentence is not required" in captured[0]["content"]


def test_final_checkpoint_resume_skips_prior_edits_and_rechecks_before_export(configured_environment, monkeypatch):
    install_fake_provider(monkeypatch)
    def forbidden(*args, **kwargs):
        raise AssertionError("Final checkpoint resume must not redraft or repeat earlier edits.")
    for name in ("_draft_chapter", "_run_manuscript_qa", "_run_developmental_rewrite", "_run_final_editing_pass"):
        monkeypatch.setattr(pipeline, name, forbidden)
    with get_session_factory()() as session:
        run = make_run(session)
        editor.checkpoint_final_stage(session, run, ManuscriptQaReport(), rewrite_markdown="Saved editorial plan")
        run.chapters[0].status = ChapterStatus.FAILED
        run.chapters[0].error_message = "Provider interruption during final review"
        session.commit()
        pipeline.process_run_safe(session, run, get_settings(), object())
        session.refresh(run)
        assert run.status == RunStatus.COMPLETED
        assert run.chapters[0].status == ChapterStatus.COMPLETED
        assert run.chapters[0].error_message is None
        assert editor._events(run, "autonomous_quality_passed")
        assert {"markdown", "docx"} <= {artifact.kind for artifact in run.artifacts}


@pytest.mark.parametrize("reject", [False, True])
def test_real_pipeline_withholds_manuscript_exports_until_gate_passes(configured_environment, monkeypatch, reject):
    def review(context, numbers):
        output = clean_review(numbers)
        if reject:
            output["issues"] = [issue(evidence=PROSE)]
        return output

    install_fake_provider(monkeypatch, review_fn=review, revision=PROSE)
    monkeypatch.setattr(pipeline, "_run_manuscript_qa", lambda *args: (ManuscriptQaReport(), "QA"))
    monkeypatch.setattr(pipeline, "_run_developmental_rewrite", lambda *args: (
        pipeline.DevelopmentalRewritePlan(), "Test memo", "Test outline", "Test comparison"))
    for name in ("_run_developmental_revision_waves", "_run_publication_humanization_pass",
                 "_run_publication_compression_pass", "_run_final_editing_pass"):
        monkeypatch.setattr(pipeline, name, lambda *args: None)
    with get_session_factory()() as session:
        run = make_run(session)
        run.chapters[0].continuity_update = ChapterContinuityUpdate(
            chapter_outcome="The ledger is safe.", current_patch_status="Safe", world_state="Safe",
            timeline_entry="The ledger was secured.",
        ).model_dump()
        session.commit()
        pipeline.process_run_safe(session, run, get_settings(), object())
        session.refresh(run)
        kinds = {artifact.kind for artifact in run.artifacts}
        assert "autonomous-quality-report" in kinds
        assert run.status == (RunStatus.FAILED if reject else RunStatus.COMPLETED)
        if reject:
            assert not {"markdown", "docx"} & kinds
        else:
            assert {"markdown", "docx", "qa-report"} <= kinds


@pytest.mark.parametrize('label,invalid', [
    ('Paragraph 2: paraphrased by reviewer', 'Paragraph 9: missing source'),
    ('Paraphrased dialogue (P2)', 'Missing dialogue (P9)'),
    ('Paraphrased dialogue [P2]', 'Missing dialogue [P0]'),
])
def test_explicit_paragraph_labels_are_resolved_and_range_checked(label, invalid):
    chapter = SimpleNamespace(chapter_number=1, content="Original first.\n\nOriginal second.")
    review = clean_review([1])
    review['issues'] = [issue(evidence=label)]
    parsed = editor.validate_review(json.dumps(review), [chapter])
    assert parsed.issues[0].evidence == 'Original second.'
    assert parsed.issues[0].evidence_paragraphs == [2]
    review['issues'][0]['evidence'] = invalid
    with pytest.raises(ValueError, match='valid, unique'):
        editor.validate_review(json.dumps(review), [chapter])


def test_repeated_reviews_are_adjudicated_without_automatic_acceptance(configured_environment, monkeypatch):
    def review(context, numbers):
        result = clean_review(numbers)
        if 'proposed_review_to_verify' not in context:
            result['issues'] = [issue()]
        return result
    calls = install_fake_provider(monkeypatch, review_fn=review)
    with get_session_factory()() as session:
        run = make_run(session)
        for n in range(2):
            editor._record(session, run, 'autonomous_repair_started', {'chapter_number': 1, 'phase': 'draft'})
        ledger = pipeline._build_initial_ledger(parse_story_bible(_story_bible_json()))
        editor.ensure_chapter(session, run, run.chapters[0], ledger, get_settings(), object())
        assert run.chapters[0].content == PROSE
        assert calls.count(('autonomous_review', 1)) == 4  # General and identity allegations each need verification.
        saved = editor._events(run, 'autonomous_review_adjudicated')[-1]
        assert saved['proposed_review']['issues'] and not saved['review']['issues']


def test_adjudication_receives_allegations_without_answer_flags_or_stale_diagnoses():
    proposed = EditorialReview.model_validate({**clean_review([1]), 'ending_complete': False,
        'issues': [dict(issue(), category='unresolved_payoff')],
        'optional_suggestions': [dict(issue(), problem='Aesthetic preference')]})
    context = {'author_brief': {'ending_target': 'Keep the ledger safe.'}, 'final_chapter_actual_prose': PROSE,
        'chapter_map': [{'chapter_number': 1}], 'legacy_qa_concerns_to_verify_against_evidence': {'warnings': ['Stale']},
        'ending_debt_to_verify_against_actual_prose': {'old': 'diagnosis'}}
    messages = editor._adjudication_messages('whole_book', context, proposed, {})
    payload = json.loads(messages[-1]['content'])
    assert payload['final_chapter_actual_prose'] == PROSE
    assert payload['author_brief'] == context['author_brief']
    assert 'legacy_qa_concerns_to_verify_against_evidence' not in payload
    assert 'ending_debt_to_verify_against_actual_prose' not in payload
    assert isinstance(payload['proposed_review_to_verify'], list)
    allegation = payload['proposed_review_to_verify'][0]
    assert allegation['problem'] == proposed.issues[0].problem
    assert 'repair_instruction' not in allegation
    assert 'ending_complete' not in payload and 'optional_suggestions' not in payload


def test_adjudication_controls_are_scoped_and_invalidate_cache(configured_environment, monkeypatch):
    from novel_generator.services.provider_controls import extract_ollama_controls_marker
    from novel_generator.schemas import ContinuityLedger
    config = get_settings()
    monkeypatch.setattr(config, 'ollama_adjudication_think', True)
    monkeypatch.setattr(config, 'ollama_adjudication_temperature', 1.0)
    captured = []
    def generate(session, run, client, provider, model, build_messages, parser, label, stage, chapter_number=None):
        messages, controls = extract_ollama_controls_marker(build_messages())
        context = json.loads(messages[-1]['content']);captured.append(controls)
        result = clean_review([1])
        if 'proposed_review_to_verify' not in context:result['issues'] = [issue()]
        return parser(json.dumps(result))
    monkeypatch.setattr(pipeline, '_generate_structured_output', generate)
    with get_session_factory()() as session:
        run = make_run(session)
        for n in range(2):editor._record(session, run, 'autonomous_repair_started', {'chapter_number':1,'phase':'draft'})
        context = editor._context(run, run.chapters[0], ContinuityLedger(current_patch_status='Opening', world_state='Opening'))
        editor._review(session, run, run.chapters, context, object(), 'chapter')
        editor._review(session, run, run.chapters, context, object(), 'chapter')
        assert captured == [{}, {'think':True, 'temperature':1.0}]
        config.ollama_adjudication_temperature=0.7
        editor._review(session, run, run.chapters, context, object(), 'chapter')
        assert captured[-2:] == [{}, {'think':True, 'temperature':0.7}]
        assert run.chapters[0].content == PROSE


def test_repeated_pair_diagnosis_is_independently_verified(configured_environment, monkeypatch):
    from novel_generator.schemas import ContinuityLedger
    def review(context, numbers):
        result = clean_review(numbers)
        if 'proposed_review_to_verify' not in context:
            result['issues'] = [dict(issue(2), source_references=[{'chapter_number': 2, 'paragraph_number': 1}])]
        return result
    calls = install_fake_provider(monkeypatch, review_fn=review)
    with get_session_factory()() as session:
        run = make_run(session, chapters=2)
        for n in range(2):editor._record(session, run, 'autonomous_repair_started', {'chapter_number':2,'phase':'draft'})
        result = editor._review(session, run, run.chapters,
            editor._adjacent_context(run, run.chapters, ContinuityLedger(current_patch_status='Opening', world_state='Opening')), object(), 'adjacent_chapters')
        assert result.passed
        assert calls == [('autonomous_review', None), ('autonomous_review', None)]


@pytest.mark.parametrize('confirmed', [False, True])
def test_first_pair_allegation_is_verified_before_any_prose_change(configured_environment, monkeypatch, confirmed):
    from novel_generator.schemas import ContinuityLedger
    def review(context, numbers):
        result = clean_review(numbers)
        if 'proposed_review_to_verify' not in context or confirmed:
            result['canon_consistent'] = False
            result['issues'] = [dict(issue(2), source_references=[{'chapter_number': 2, 'paragraph_number': 1}])]
        return result
    calls = install_fake_provider(monkeypatch, review_fn=review)
    with get_session_factory()() as session:
        run = make_run(session, chapters=2)
        context = editor._adjacent_context(run, run.chapters, ContinuityLedger(current_patch_status='Opening', world_state='Opening'))
        result = editor._review(session, run, run.chapters, context, object(), 'adjacent_chapters')
        assert result.passed is not confirmed
        assert bool(result.issues) is confirmed
        assert all(ch.content == PROSE for ch in run.chapters)
        assert not editor._events(run, 'autonomous_repair_started')
        assert len(editor._events(run, 'autonomous_review_adjudicated')) == 1
        assert calls == [('autonomous_review', None), ('autonomous_review', None)]


@pytest.mark.parametrize('confirmed', [False, True])
def test_repeated_whole_book_diagnoses_are_verified_and_genuine_failures_remain(configured_environment, monkeypatch, confirmed):
    def review(context, numbers):
        result = clean_review(numbers)
        if 'proposed_review_to_verify' not in context or confirmed:
            result['ending_complete'] = False
            result['issues'] = [dict(issue(), category='unresolved_payoff')]
        return result
    calls = install_fake_provider(monkeypatch, review_fn=review)
    with get_session_factory()() as session:
        run = make_run(session)
        for n in range(2):
            editor._record(session, run, 'autonomous_repair_started', {'chapter_number':1,'phase':'final'})
        result = editor._review(session, run, run.chapters,
            editor._book_context(run, run.chapters, ManuscriptQaReport()), object(), 'whole_book')
        assert result.passed is not confirmed
        assert bool(result.issues) is confirmed
        assert run.chapters[0].content == PROSE
        assert calls.count(('autonomous_review', 1)) == 2
        event = editor._events(run, 'autonomous_review_adjudicated')[-1]
        assert event['scope']=='whole_book' and event['reviewed_chapters']==[1]


@pytest.mark.parametrize('second_words', [10, 26])
def test_book_length_repair_preserves_chapters_already_within_target_band(configured_environment, monkeypatch, second_words):
    install_fake_provider(monkeypatch)
    fake_chat = pipeline._supervised_provider_chat
    revised = []
    first_text = ' '.join(['First'] * 20)
    second_target = ' '.join(['Second'] * 20)
    def chat(session, run, client, provider, model, messages, *, stage, chapter_number=None, **kwargs):
        if stage=='autonomous_revision':
            revised.append(chapter_number)
            # Rewriting a chapter already within its requested range would
            # return unchanged text, reproducing the live no-change stop.
            return first_text if chapter_number==1 else second_target
        return fake_chat(session, run, client, provider, model, messages,
            stage=stage, chapter_number=chapter_number, **kwargs)
    monkeypatch.setattr(pipeline, '_supervised_provider_chat', chat)
    with get_session_factory()() as session:
        run = make_run(session, chapters=2)
        run.target_word_count=40;run.min_words_per_chapter=10;run.max_words_per_chapter=30
        run.chapters[0].content=first_text
        run.chapters[1].content=' '.join(['Second'] * second_words)
        session.commit()
        editor.finish_manuscript(session, run, run.chapters, get_settings(), object(), ManuscriptQaReport())
        assert revised==[2]
        assert run.chapters[0].content==first_text
        assert sum(len(ch.content.split()) for ch in run.chapters)==40
        assert editor._events(run, 'autonomous_quality_passed')


@pytest.mark.parametrize('phase', ['draft', 'final'])
@pytest.mark.parametrize('kind,category', [('targeted', 'continuity'), ('prose', 'prose')])
def test_exhausted_local_strategy_escalates_with_persisted_chapter_limit(configured_environment, monkeypatch, phase, kind, category):
    from novel_generator.services.autonomous_contracts import EditorialIssue
    calls = install_fake_provider(monkeypatch)
    with get_session_factory()() as session:
        run = make_run(session)
        ledger = pipeline._build_initial_ledger(parse_story_bible(_story_bible_json()))
        settings = get_settings().model_copy(update={
            'autonomous_targeted_repair_attempts': 1, 'autonomous_prose_repair_attempts': 1,
            'autonomous_chapter_repair_attempts': 1, 'autonomous_manuscript_repair_rounds': 1})
        diagnosis = EditorialIssue.model_validate(dict(issue(), category=category))
        editor._record(session, run, 'autonomous_repair_started', {
            'chapter_number': 1, 'phase': phase, 'repair_kind': kind,
            'issues': [diagnosis.model_dump()], 'before_hash': 'older'})
        editor._repair(session, run, run.chapters[0], ledger, [diagnosis], settings, object(), phase)
        assert run.chapters[0].content == REPAIRED
        saved = editor._events(run, 'autonomous_repair_started')[-1]
        assert saved['repair_kind'] == 'chapter' and saved['escalated_from'] == kind
        # A prose-only whole-chapter rewrite must remain in the chapter bucket.
        assert editor._repair_kind(saved) == 'chapter'
        session.expire_all()
        diagnosis.evidence = REPAIRED
        with pytest.raises(editor.AutonomousQualityError, match='chapter rewrite budget is exhausted'):
            editor._repair(session, run, run.chapters[0], ledger, [diagnosis], settings, object(), phase)
        assert calls.count(('autonomous_revision', 1)) == 1
        assert run.chapters[0].content == REPAIRED


def test_malformed_joint_edits_escalate_without_saving_partial_prose(configured_environment, monkeypatch):
    from novel_generator.services.autonomous_contracts import EditorialIssue
    calls = []
    with get_session_factory()() as session:
        run = make_run(session)
        original = 'The pump broke.\n\nUntouched action.\n\nThe pump broke again.'
        run.chapters[0].content = original
        session.commit()
        ledger = pipeline._build_initial_ledger(parse_story_bible(_story_bible_json()))
        diagnosis = EditorialIssue.model_validate(dict(issue(), category='repetition', evidence='Source paragraphs', evidence_paragraphs=[1, 3]))
        def chat(*args, **kwargs):
            calls.append(kwargs['metadata']['repair_mode'])
            assert run.chapters[0].content == original
            if calls[-1] == 'coordinated':
                return json.dumps({'edits': [{'id': 1, 'text': 'Partial edit must not be saved.'}]})
            return REPAIRED
        monkeypatch.setattr(pipeline, '_supervised_provider_chat', chat)
        editor._repair(session, run, run.chapters[0], ledger, [diagnosis], get_settings(), object(), 'draft')
        assert calls == ['coordinated'] * 3 + ['chapter']
        assert run.chapters[0].content == REPAIRED
        assert len(editor._events(run, 'autonomous_repair_completed')) == 1
        assert 'Required edit ids' in editor._events(run, 'autonomous_repair_rejected')[-1]['reason']


@pytest.mark.parametrize('strategy', ['coordinated', 'escalated'])
@pytest.mark.parametrize('explicit_editor', [False, True])
def test_demanding_repairs_honor_the_selected_editor_route(configured_environment, monkeypatch, strategy, explicit_editor):
    from novel_generator.services.autonomous_contracts import EditorialIssue
    with get_session_factory()() as session:
        run = make_run(session)
        run.task_routing = {'chapter_draft': {'provider_name': 'ollama', 'model_name': 'draft-model'}}
        if explicit_editor:
            run.task_routing['autonomous_revision'] = {'provider_name': 'ollama', 'model_name': 'editor-model'}
        run.chapters[0].content = 'The pump broke.\n\nUntouched action.\n\nThe pump broke again.'
        session.commit()
        client = ProviderManager(get_settings(), ensure_provider_configs(session, get_settings()))
        ledger = pipeline._build_initial_ledger(parse_story_bible(_story_bible_json()))
        diagnosis = EditorialIssue.model_validate(dict(issue(), category='repetition', evidence='Source paragraphs', evidence_paragraphs=[1, 3]))
        models = []
        def chat(session, run, client, provider, model, messages, **kwargs):
            models.append(model)
            if strategy == 'coordinated':
                return json.dumps({'edits': [{'id': 1, 'text': 'Gate vibration broke the pump.'}, {'id': 2, 'text': ''}]})
            return REPAIRED
        monkeypatch.setattr(pipeline, '_supervised_provider_chat', chat)
        editor._repair(session, run, run.chapters[0], ledger, [diagnosis], get_settings(), client, 'draft',
                       escalate_from='targeted' if strategy == 'escalated' else None)
        assert models == ['editor-model' if explicit_editor else 'draft-model']
        assert run.chapters[0].content != 'The pump broke.\n\nUntouched action.\n\nThe pump broke again.'


def test_escalated_rewrite_still_requires_successful_review(configured_environment, monkeypatch):
    def review(context, numbers):
        result = clean_review(numbers)
        result['issues'] = [issue(evidence=context['actual_prose'])]
        return result
    install_fake_provider(monkeypatch, review_fn=review)
    with get_session_factory()() as session:
        run = make_run(session)
        ledger = pipeline._build_initial_ledger(parse_story_bible(_story_bible_json()))
        editor._record(session, run, 'autonomous_repair_started', {
            'chapter_number': 1, 'phase': 'draft', 'repair_kind': 'targeted', 'before_hash': 'old'})
        settings = get_settings().model_copy(update={'autonomous_targeted_repair_attempts': 1, 'autonomous_chapter_repair_attempts': 1})
        with pytest.raises(editor.AutonomousQualityError, match='chapter rewrite budget is exhausted'):
            editor.ensure_chapter(session, run, run.chapters[0], ledger, settings, object())
        assert run.chapters[0].content == REPAIRED
        assert not editor._events(run, 'autonomous_quality_passed')


@pytest.mark.parametrize("category,scope,ratio,rejected", [
    ("continuity", "passage", 0.40, True),
    ("prose", "passage", 1.60, True),
    ("character", "passage", 0.95, False),
    ("continuity", "chapter", 0.40, False),
    ("length", "passage", 1.60, False),
])
def test_localized_repair_size_guard(category, scope, ratio, rejected):
    from novel_generator.services.autonomous_contracts import EditorialIssue
    diagnosis = EditorialIssue.model_validate(dict(issue(), category=category, repair_scope=scope))
    source = "word " * 1000
    candidate = "word " * int(1000 * ratio)
    assert bool(editor._repair_size_regression(source, candidate, [diagnosis])) is rejected


def test_destructive_rewrite_is_retried_without_losing_source(configured_environment, monkeypatch):
    from novel_generator.services.autonomous_contracts import EditorialIssue
    monkeypatch.setattr("novel_generator.services.local_prose_repair.repair_plan", lambda *a, **kw: None)
    with get_session_factory()() as session:
        run = make_run(session)
        chapter = run.chapters[0]
        source = ("The deed was burned. " + "She walked across the silent orchard. " * 100).strip()
        expected = source.replace("The deed was burned.", "The deed was sealed.", 1)
        chapter.content = source
        chapter.word_count = len(source.split())
        session.commit()
        ledger = pipeline._build_initial_ledger(parse_story_bible(_story_bible_json()))
        diagnosis = EditorialIssue.model_validate(dict(issue(), category="continuity", evidence="The deed was burned."))
        responses = iter(["The deed was sealed.", expected])
        prompts = []
        def chat(*args, **kwargs):
            assert chapter.content == source
            prompts.append(args[5])
            return next(responses)
        monkeypatch.setattr(pipeline, "_supervised_provider_chat", chat)
        editor._repair(session, run, chapter, ledger, [diagnosis], get_settings(), object(), "final")
        assert chapter.content == expected
        assert len(prompts) == 2
        assert "Localized repair changed chapter length" in prompts[1][-1]["content"]
        assert len(editor._events(run, "autonomous_repair_candidate_rejected")) == 1


def test_destructive_range_fallback_leaves_saved_chapter_unchanged(configured_environment, monkeypatch):
    from novel_generator.services.autonomous_contracts import EditorialIssue
    monkeypatch.setattr("novel_generator.services.local_prose_repair.repair_plan", lambda *a, **kw: None)
    monkeypatch.setattr("novel_generator.services.chapter_range_repair.repair", lambda *a, **kw: "The deed was sealed.")
    monkeypatch.setattr(pipeline, "_supervised_provider_chat", lambda *a, **kw: "The deed was sealed.")
    with get_session_factory()() as session:
        run = make_run(session)
        chapter = run.chapters[0]
        source = ("The deed was burned. " + "She walked across the silent orchard. " * 100).strip()
        chapter.content = source
        chapter.word_count = len(source.split())
        session.commit()
        ledger = pipeline._build_initial_ledger(parse_story_bible(_story_bible_json()))
        diagnosis = EditorialIssue.model_validate(dict(issue(), category="continuity", evidence="The deed was burned."))
        with pytest.raises(editor.AutonomousQualityError, match="Localized repair changed chapter length"):
            editor._repair(session, run, chapter, ledger, [diagnosis], get_settings(), object(), "final")
        session.refresh(chapter)
        assert chapter.content == source
        assert chapter.word_count == len(source.split())
        assert not editor._events(run, "autonomous_repair_completed")


def test_final_sweep_skips_stale_group_but_repairs_independent_later_chapter(monkeypatch):
    from types import SimpleNamespace
    from novel_generator.services.autonomous_contracts import EditorialIssue
    chapters = [SimpleNamespace(chapter_number=n, content=f"Original prose {n}.") for n in (1, 2, 3)]
    diagnoses = [EditorialIssue.model_validate(issue(number=n)) for n in (1, 2, 3)]
    diagnoses[0]._reviewed_source_hashes = {1: editor._hash(chapters[0].content)}
    diagnoses[1]._reviewed_source_hashes = {1: editor._hash(chapters[0].content), 2: editor._hash(chapters[1].content)}
    diagnoses[2]._reviewed_source_hashes = {3: editor._hash(chapters[2].content)}
    repaired, deferred = [], []
    def repair(session, run, chapter, ledger, issues, settings, client, phase):
        repaired.append(chapter.chapter_number)
        chapter.content += " Corrected."
    monkeypatch.setattr(editor, "_repair", repair)
    monkeypatch.setattr(editor, "_record", lambda session, run, kind, payload: deferred.append(payload["chapter_number"]))
    settings = SimpleNamespace(autonomous_manuscript_repair_rounds=1)
    editor._apply_final_repairs(None, None, chapters, {n: {} for n in (1, 2, 3)}, diagnoses, settings, None, 0)
    assert repaired == [1, 3]
    assert deferred == [2]
    assert chapters[1].content == "Original prose 2."


def test_bookwide_sweep_budget_scales_with_chapters_without_waiving_limit(monkeypatch):
    from types import SimpleNamespace
    settings = SimpleNamespace(autonomous_manuscript_repair_rounds=2)
    chapters = [SimpleNamespace(chapter_number=n, content="Original.") for n in range(1, 25)]
    assert editor._final_sweep_budget(settings, chapters) == 48
    assert editor._final_sweep_budget(settings, chapters[:1]) == 2
    with pytest.raises(editor.AutonomousQualityError, match="bounded automatic editorial rounds"):
        editor._apply_final_repairs(None, None, chapters, {}, [], settings, None, 48)


def test_final_reconciliation_retries_canon_collision_before_checkpoint(configured_environment, monkeypatch):
    calls = []
    def chat(session, run, client, provider, model, messages, *, stage, **kwargs):
        if stage == "chapter_summary":
            return "The ledger is safe."
        assert stage == "continuity_update"
        calls.append(messages)
        update = ChapterContinuityUpdate(
            chapter_outcome="Ledger secured", current_patch_status="Safe", world_state="Safe",
            timeline_entry="Ledger secured", open_threads=[], open_promises_by_name={},
            memory_damage={}, trust_fractures={}, civilian_pressure_points=[], emotional_open_loops={},
        ).model_dump()
        if len(calls) == 1:
            update["new_entities_introduced"] = [{"name": "Conflicting claimant", "kind": "person", "aliases": ["Iris"]}]
        return json.dumps(update)
    monkeypatch.setattr(pipeline, "_supervised_provider_chat", chat)
    with get_session_factory()() as session:
        run = make_run(session)
        run.story_bible = {**run.story_bible, "canon_registry": [
            {"name": "Iris", "kind": "person"}]}
        session.commit()
        editor._refresh_metadata(session, run, run.chapters, object())
        assert len(calls) == 2
        assert "Canonical entity collision" in calls[1][-1]["content"]
        assert run.chapters[0].continuity_update["new_entities_introduced"] == []
        assert len(editor._events(run, "autonomous_metadata_refreshed")) == 1
        assert len(editor._events(run, "continuity_output_rejected")) == 1


def test_legacy_invalid_metadata_checkpoint_is_reextracted(configured_environment, monkeypatch):
    calls = install_fake_provider(monkeypatch)
    with get_session_factory()() as session:
        run = make_run(session)
        run.story_bible = {**run.story_bible, "canon_registry": [
            {"name": "Iris", "kind": "person"}]}
        session.commit()
        chapter = run.chapters[0]
        ledger = pipeline._build_initial_ledger(pipeline._story_bible_from_run(run))
        chapter.continuity_update = ChapterContinuityUpdate(
            chapter_outcome="Ledger secured", current_patch_status="Safe", world_state="Safe",
            timeline_entry="Ledger secured", open_threads=[], open_promises_by_name={},
            memory_damage={}, trust_fractures={}, civilian_pressure_points=[], emotional_open_loops={},
            new_entities_introduced=[{"name": "Conflicting claimant", "kind": "person", "aliases": ["Iris"]}],
        ).model_dump(exclude_unset=True)
        editor._record(session, run, "autonomous_metadata_refreshed", {
            "chapter_number": 1,
            "fingerprint": editor._hash({"contract": 2, "prose": chapter.content, "prior_state": ledger.model_dump()}),
            "metadata_hash": editor._hash([chapter.summary, chapter.continuity_update]),
        })
        editor._refresh_metadata(session, run, run.chapters, object())
        assert calls.count(("continuity_update", 1)) == 1
        assert len(editor._events(run, "autonomous_metadata_invalidated")) == 1
        assert chapter.continuity_update["new_entities_introduced"] == []


@pytest.mark.parametrize("saved_invalid", [False, True])
def test_draft_continuity_recovers_from_invalid_canon_without_rewriting(configured_environment, monkeypatch, saved_invalid):
    calls = []
    with get_session_factory()() as session:
        run = make_run(session)
        chapter = run.chapters[0]
        run.story_bible = {**run.story_bible, "canon_registry": [{"name": "Iris", "kind": "person"}]}
        bible = pipeline._story_bible_from_run(run)
        ledger = pipeline._build_initial_ledger(bible)
        good = ChapterContinuityUpdate(
            chapter_outcome="Ledger secured", current_patch_status="Safe", world_state="Safe",
            timeline_entry="Ledger secured",
        ).model_dump()
        bad = {**good, "new_entities_introduced": [
            {"name": "Conflicting claimant", "kind": "person", "aliases": ["Iris"]}]}
        if saved_invalid:
            chapter.continuity_update = bad
        session.commit()
        def chat(session, run, client, provider, model, messages, *, stage, **kwargs):
            assert stage == "continuity_update"
            calls.append(messages)
            return json.dumps(bad if not saved_invalid and len(calls) == 1 else good)
        monkeypatch.setattr(pipeline, "_supervised_provider_chat", chat)
        update = pipeline._load_draft_continuity(session, run, chapter, ledger, bible,
                                                 pipeline._outline_entry(run, 1), None, object())
        assert not update.new_entities_introduced
        assert chapter.content == PROSE
        assert len(calls) == (1 if saved_invalid else 2)
        if saved_invalid:
            assert len(editor._events(run, "continuity_checkpoint_invalidated")) == 1
        else:
            assert len(editor._events(run, "continuity_output_rejected")) == 1


@pytest.mark.parametrize("mode", ["targeted", "coordinated"])
def test_destructive_local_candidate_escalates_without_overwriting_source(configured_environment, monkeypatch, mode):
    from novel_generator.services.autonomous_contracts import EditorialIssue
    from novel_generator.services import local_prose_repair, coordinated_repair
    with get_session_factory()() as session:
        run = make_run(session)
        chapter = run.chapters[0]
        original = ("The deed was burned. " + "She walked across the silent orchard. " * 100).strip()
        corrected = original.replace("The deed was burned.", "The deed was sealed.", 1)
        chapter.content = original
        chapter.word_count = len(original.split())
        session.commit()
        ledger = pipeline._build_initial_ledger(parse_story_bible(_story_bible_json()))
        diagnosis = EditorialIssue.model_validate(dict(issue(), category="continuity", evidence="The deed was burned."))
        plan = [((0, 20), [diagnosis])]
        if mode == "coordinated":
            plan.append(((21, 50), [diagnosis]))
        monkeypatch.setattr(local_prose_repair, "repair_plan", lambda *a, **kw: plan)
        def destructive(*a, **kw):
            assert chapter.content == original
            return "The deed was sealed."
        monkeypatch.setattr(local_prose_repair, "repair_passages", destructive)
        monkeypatch.setattr(coordinated_repair, "repair", destructive)
        calls = []
        def chat(*args, **kwargs):
            assert chapter.content == original
            calls.append(kwargs["metadata"]["repair_mode"])
            return corrected
        monkeypatch.setattr(pipeline, "_supervised_provider_chat", chat)
        editor._repair(session, run, chapter, ledger, [diagnosis], get_settings(), object(), "final")
        assert chapter.content == corrected
        assert chapter.word_count == len(corrected.split())
        assert calls == ["chapter"]
        assert len(editor._events(run, "autonomous_repair_completed")) == 1
        rejected = editor._events(run, "autonomous_repair_rejected")[-1]
        assert rejected["repair_kind"] == mode
        assert "Localized repair changed chapter length" in rejected["reason"]
        assert editor._events(run, "autonomous_repair_escalated")[-1]["from_strategy"] == mode


def test_final_length_repair_precedes_expensive_book_context_audits(configured_environment, monkeypatch):
    scopes = []
    revised = []
    def review(context, numbers):
        scopes.append((context["scope"], bool(revised)))
        return clean_review(numbers)
    install_fake_provider(monkeypatch, review_fn=review)
    fake_chat = pipeline._supervised_provider_chat
    def chat(session, run, client, provider, model, messages, *, stage, chapter_number=None, **kwargs):
        if stage == "autonomous_revision":
            revised.append(chapter_number)
            return " ".join(["Second"] * 20)
        return fake_chat(session, run, client, provider, model, messages,
                         stage=stage, chapter_number=chapter_number, **kwargs)
    monkeypatch.setattr(pipeline, "_supervised_provider_chat", chat)
    with get_session_factory()() as session:
        run = make_run(session, chapters=3)
        run.target_word_count = 60
        run.min_words_per_chapter = 10
        run.max_words_per_chapter = 30
        run.chapters[0].content = " ".join(["First"] * 20)
        run.chapters[1].content = " ".join(["Second"] * 10)
        run.chapters[2].content = " ".join(["Third"] * 20)
        session.commit()
        editor.finish_manuscript(session, run, run.chapters, get_settings(), object(), ManuscriptQaReport())
        assert revised == [2]
        expensive = {"developmental_chapter", "adjacent_chapters", "cross_chapter", "whole_book"}
        assert not any(scope in expensive and not repaired for scope, repaired in scopes)
        assert expensive <= {scope for scope, repaired in scopes if repaired}
        from novel_generator.services.editorial_coverage import review_coverage
        assert review_coverage(run)["accepted"]


@pytest.mark.parametrize("stage", ["manuscript_qa", "developmental_rewrite", "final_edit", "chapter_plan"])
@pytest.mark.parametrize("failure", ["transport", "canceled"])
def test_core_stage_interruptions_never_become_content_fallbacks(configured_environment, monkeypatch, stage, failure):
    from novel_generator.services.provider_errors import ProviderTransportError
    error = ProviderTransportError("Temporary model outage") if failure == "transport" else pipeline.RunCanceled("Canceled")
    def interrupt(*args, **kwargs):
        raise error
    install_fake_provider(monkeypatch)
    monkeypatch.setattr(pipeline, "_generate_structured_output", interrupt)
    monkeypatch.setattr(pipeline, "_supervised_provider_chat", interrupt)
    with get_session_factory()() as session:
        run = make_run(session)
        run.continuity_ledger = pipeline._build_initial_ledger(pipeline._story_bible_from_run(run)).model_dump()
        session.commit()
        chapter = run.chapters[0]
        original = chapter.content
        if stage == "chapter_plan":
            chapter.plan = None
            session.commit()
        with pytest.raises(type(error)):
            if stage == "manuscript_qa":
                pipeline._run_manuscript_qa(session, run, run.chapters, object())
            elif stage == "developmental_rewrite":
                pipeline._run_developmental_rewrite(session, run, run.chapters, ManuscriptQaReport(), object())
            elif stage == "final_edit":
                pipeline._run_final_editing_pass(session, run, run.chapters, ManuscriptQaReport(), None, object())
            else:
                pipeline._draft_chapter(session, run, chapter, pipeline._outline_entry(run, 1),
                                        pipeline._story_bible_from_run(run), get_settings(), object())
        assert chapter.content == original
        assert not any("fallback" in event.event_type for event in run.events)


@pytest.mark.parametrize(
    "earlier_text,subject,bad,fixed",
    [
        (
            "Tessa burned the original orchard deed until only ash remained.",
            "orchard deed",
            "Tessa handed over the intact original orchard deed.",
            "Tessa opened the envelope and offered a sworn statement instead.",
        ),
        (
            "June kept the vault code sealed; Felicity had never seen a digit.",
            "vault code",
            "Felicity recalled the vault code and opened the door.",
            "Felicity tried a guess, then stood back when the vault stayed locked.",
        ),
    ],
)
def test_early_recall_audits_both_sources_and_repairs_only_current_chapter(
    configured_environment, monkeypatch, earlier_text, subject, bad, fixed,
):
    from novel_generator.services.prompts import parse_continuity_update

    audits = []
    def review(context, numbers):
        verdict = clean_review(numbers)
        if context.get("early_recall_repair_target") == 3:
            first, newest = context["actual_chapters"]
            assert first["chapter_number"] == 1 and earlier_text in first["actual_prose"]
            assert newest["chapter_number"] == 3
            assert context["earlier_navigation_notes"][0]["subject"] == subject
            audits.append(newest["actual_prose"])
            if bad in newest["actual_prose"]:
                verdict["canon_consistent"] = False
                verdict["issues"] = [dict(
                    issue(number=3, evidence="Source paragraphs"),
                    problem="The new scene contradicts the prior established fact.",
                    repair_instruction=f"Replace the contradictory second paragraph with: {fixed}",
                    source_references=[
                        {"chapter_number": 1, "paragraph_number": 1},
                        {"chapter_number": 3, "paragraph_number": 2},
                    ],
                )]
        return verdict

    screened = []
    def screen(context):
        prose = context["actual_chapters"][1]["actual_prose"]
        screened.append(prose)
        return json.dumps({
            "verdict": "contradiction" if bad in prose else "consistent",
            "earlier_fact": earlier_text,
            "later_fact": bad if bad in prose else fixed,
            "interpretation": "Compare the callback against the earlier source.",
        })

    calls = install_fake_provider(monkeypatch, review_fn=review, revision=fixed, screen_fn=screen)
    with get_session_factory()() as session:
        run = make_run(session, chapters=3)
        earlier, middle, newest = run.chapters
        earlier.content = earlier_text
        earlier.continuity_update = parse_continuity_update(json.dumps({
            "chapter_outcome": "A permanent change.",
            "world_state": "",
            "current_patch_status": "",
            "timeline_entry": "A constraint gets established.",
            "source_evidence": [{"kind": "object" if subject == "orchard deed" else "knowledge",
                                 "subject": subject, "claim": earlier_text, "excerpt": earlier_text}],
        }), source_text=earlier_text).model_dump(exclude_unset=True)
        newest.outline_summary = f"Resolve the conflict over the {subject}."
        newest.content = f"The night grew cold.\n\n{bad}\n\nThe lantern stayed lit."
        run.max_words_per_chapter = 60
        run.target_word_count = 100
        session.commit()
        ledger = pipeline._build_initial_ledger(parse_story_bible(_story_bible_json()))
        editor.ensure_chapter(session, run, newest, ledger, get_settings(), object())
        assert earlier.content == earlier_text
        assert middle.content == PROSE
        assert newest.content == f"The night grew cold.\n\n{fixed}\n\nThe lantern stayed lit."
        assert len(audits) == 2  # allegation and independent adjudication
        assert len(screened) == 2
        assert bad in screened[0] and fixed in screened[1]
        assert calls.count(("early_recall_screen", 3)) == 2
        assert calls.count(("autonomous_revision", 3)) == 1


def test_early_pair_rejects_single_source_or_edit_to_older_chapter():
    chapters = [SimpleNamespace(chapter_number=1, content=PROSE),
                SimpleNamespace(chapter_number=24, content=REPAIRED)]
    refs = [{"chapter_number": 1, "paragraph_number": 1},
            {"chapter_number": 24, "paragraph_number": 1}]
    for target, citations in ((1, refs), (24, refs[1:])):
        raw = clean_review([1, 24])
        raw["issues"] = [dict(issue(number=target), source_references=citations)]
        validated = editor.validate_review(json.dumps(raw), chapters)
        with pytest.raises(ValueError, match="current chapter, cite both"):
            editor._validate_early_recall_issues(validated, chapters, 24)


def test_early_pair_checks_unplanned_actual_callback_and_ignores_stale_notes(monkeypatch):
    from novel_generator.services.prompts import parse_continuity_update

    original = "Tessa burned the original orchard deed until only ash remained."
    seed = parse_continuity_update(json.dumps({
        "chapter_outcome": "An object is destroyed.", "current_patch_status": "",
        "world_state": "", "timeline_entry": "An object is destroyed.",
        "source_evidence": [{"kind": "object", "subject": "orchard deed",
                             "claim": "The deed was destroyed.", "excerpt": original}],
    }), source_text=original).model_dump(exclude_unset=True)
    prior = SimpleNamespace(chapter_number=1, content=original, title="Fire", summary="A dispute.",
                            outline_summary="A dispute.", status=ChapterStatus.COMPLETED,
                            continuity_update=seed)
    newest = SimpleNamespace(chapter_number=3, content="She produced the orchard deed.",
                              title="The hearing", outline_summary="The hearing begins.")
    run = SimpleNamespace(chapters=[prior, newest], outline=[], story_bible={},
                          project=SimpleNamespace(premise="A dispute."))
    monkeypatch.setattr(editor, "run_book_brief", lambda run: {})
    checked = []
    monkeypatch.setattr(editor, "_early_recall_screen", lambda *args: "unclear")
    monkeypatch.setattr(editor, "_review", lambda session, run, pair, context, client, scope: checked.append(pair) or "checked")
    assert editor._early_recall_pair(None, run, newest, None, None) == "checked"
    assert checked == [[prior, newest]]
    prior.content = "It had only been a dream. " + original
    assert editor._early_recall_pair(None, run, newest, None, None) is None
    assert len(checked) == 1


@pytest.mark.parametrize(("raw", "detailed"), [
    ("consistent", False),
    ("contradiction", True),
    ("unclear", True),
    ("truncated", True),
    ("blank_reason", True),
    ("fabricated_quote", True),
    ("source_swapped", True),
    ("extra_field", True),
])
def test_early_recall_screen_routes_pair_without_editing(configured_environment, monkeypatch, raw, detailed):
    from novel_generator.services.prompts import parse_continuity_update
    original = "Tessa burned the original orchard deed to ash, but the county kept a certified copy."
    callback = "Tessa showed the county's certified copy of the orchard deed, not the original."

    def screen(context):
        assert original in context["actual_chapters"][0]["actual_prose"]
        assert callback in context["actual_chapters"][1]["actual_prose"]
        response = {"verdict": raw, "earlier_fact": original, "later_fact": callback,
                    "interpretation": "A certified copy is not the original."}
        if raw == "truncated":
            return '{"verdict":"consistent","earlier_fact":'
        if raw in {"blank_reason", "fabricated_quote", "source_swapped", "extra_field"}:
            response["verdict"] = "consistent"
            if raw == "blank_reason":
                response["interpretation"] = "  "
            elif raw == "fabricated_quote":
                response["later_fact"] = "The courthouse burned down."
            elif raw == "source_swapped":
                response["later_fact"] = original
            else:
                response["issues"] = []
        return json.dumps(response)

    reviews = []
    def review(context, numbers):
        if context.get("early_recall_repair_target") is not None:
            reviews.append(numbers)
        return clean_review(numbers)

    calls = install_fake_provider(monkeypatch, review_fn=review, screen_fn=screen)
    with get_session_factory()() as session:
        run = make_run(session, chapters=3)
        earlier, middle, newest = run.chapters
        earlier.content = original
        earlier.continuity_update = parse_continuity_update(json.dumps({
            "chapter_outcome": "The original is destroyed.",
            "current_patch_status": "", "world_state": "", "timeline_entry": "The deed burns.",
            "source_evidence": [{"kind": "object", "subject": "orchard deed",
                                 "claim": "Only the certified copy survives.", "excerpt": original}],
        }), source_text=original).model_dump(exclude_unset=True)
        newest.outline_summary = "Present the orchard deed at the hearing."
        newest.content = callback
        newest_source = newest.content
        run.max_words_per_chapter = 60
        run.target_word_count = 100
        session.commit()
        ledger = pipeline._build_initial_ledger(parse_story_bible(_story_bible_json()))
        editor.ensure_chapter(session, run, newest, ledger, get_settings(), object())
        assert reviews == ([[1, 3]] if detailed else [])
        assert calls.count(("early_recall_screen", 3)) == 1
        assert ("autonomous_revision", 3) not in calls
        assert newest.content == newest_source
