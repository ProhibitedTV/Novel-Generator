import pytest
from docx import Document
from docx.enum.style import WD_STYLE_TYPE

from novel_generator.dependencies import get_session_factory
from novel_generator.models import RunStatus
from novel_generator.schemas import ManuscriptQaReport
from novel_generator.services import pipeline
from novel_generator.settings import get_settings
from test_autonomous_editorial import make_run


@pytest.mark.parametrize("hide_count", [0, 1, 2])
@pytest.mark.parametrize("formatting", ["direct", "inherited character", "paragraph"])
def test_production_completion_rejects_docx_with_hidden_prose(configured_environment, monkeypatch, hide_count, formatting):
    original = pipeline.export_run_artifacts
    calls = []

    def export(*args, **kwargs):
        artifacts = original(*args, **kwargs)
        calls.append(1)
        artifact = next(a for a in artifacts if a.kind == "docx")
        path = args[0] / artifact.relative_path
        word = Document(path)
        paragraph = next(p for p in word.paragraphs if "SECOND WITNESS" in p.text)
        assert paragraph.runs
        if len(calls) <= hide_count:
            if formatting == "paragraph":
                hidden = word.styles.add_style("Synthetic hidden paragraph", WD_STYLE_TYPE.PARAGRAPH)
                hidden.font.hidden = True
                paragraph.style = hidden
            elif formatting == "inherited character":
                base = word.styles.add_style("Synthetic hidden base", WD_STYLE_TYPE.CHARACTER)
                base.font.hidden = True
                child = word.styles.add_style("Synthetic inherited visibility", WD_STYLE_TYPE.CHARACTER)
                child.base_style = base
                for part in paragraph.runs:
                    part.style = child
            else:
                for part in paragraph.runs:
                    part.font.hidden = True
        word.save(path)
        return artifacts

    monkeypatch.setattr(pipeline, "export_run_artifacts", export)
    monkeypatch.setattr(pipeline, "process_run", lambda session, run, settings, client: pipeline._export_completed_run(
        session, run, run.chapters, settings, ManuscriptQaReport()))
    with get_session_factory()() as session:
        run = make_run(session, chapters=2)
        run.quality_profile = "balanced"
        run.chapters[1].content = "The archivist returned to the hall.\n\nSECOND WITNESS observed the lock."
        saved = [chapter.content for chapter in run.chapters]
        session.commit()
        pipeline.process_run_safe(session, run, get_settings(), object())
        assert run.status == (RunStatus.FAILED if hide_count == 2 else RunStatus.COMPLETED)
        assert len(calls) == (1 if hide_count == 0 else 2)
        failed = [event for event in run.events if event.event_type == "artifact_export_integrity_failed"]
        assert len(failed) == hide_count
        assert [chapter.content for chapter in run.chapters] == saved

def test_production_accepts_explicitly_visible_runs_in_hidden_paragraph_style(configured_environment, monkeypatch):
    original = pipeline.export_run_artifacts
    calls = []

    def export(*args, **kwargs):
        artifacts = original(*args, **kwargs)
        calls.append(1)
        artifact = next(a for a in artifacts if a.kind == "docx")
        path = args[0] / artifact.relative_path
        word = Document(path)
        paragraph = next(p for p in word.paragraphs if "VISIBLE WITNESS" in p.text)
        hidden = word.styles.add_style("Synthetic hidden paragraph", WD_STYLE_TYPE.PARAGRAPH)
        hidden.font.hidden = True
        paragraph.style = hidden
        for part in paragraph.runs:
            part.font.hidden = False
        word.save(path)
        return artifacts

    monkeypatch.setattr(pipeline, "export_run_artifacts", export)
    with get_session_factory()() as session:
        run = make_run(session, chapters=2)
        run.quality_profile = "balanced"
        run.chapters[1].content = "The archive was empty.\n\nVISIBLE WITNESS returned with the proof."
        session.commit()
        pipeline._export_completed_run(session, run, run.chapters, get_settings(), ManuscriptQaReport())
        assert run.status == RunStatus.COMPLETED and calls == [1]
        assert not any(event.event_type == "artifact_export_integrity_failed" for event in run.events)
        verified = next(event for event in run.events if event.event_type == "artifact_export_verified")
        assert verified.payload["export_integrity"]["docx"]["matches_current_source"]
