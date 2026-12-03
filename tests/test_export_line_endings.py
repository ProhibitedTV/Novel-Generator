from __future__ import annotations

import pytest
from docx import Document

from novel_generator.dependencies import get_session_factory
from novel_generator.models import ChapterDraft, GenerationRun, Project, RunStatus
from novel_generator.schemas import ManuscriptQaReport
from novel_generator.services import pipeline
from novel_generator.services.exports import export_publication_artifact
from novel_generator.settings import get_settings
from test_autonomous_editorial import make_run
from test_exports import _front_matter


@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"])
def test_export_completion_accepts_source_line_endings_without_masking_prose_drift(configured_environment, newline):
    from novel_generator.services.export_integrity import verify_manuscript_exports

    settings = get_settings()
    with get_session_factory()() as session:
        run = make_run(session, chapters=2)
        run.quality_profile = "balanced"
        run.chapters[0].content = newline.join(["Ada waited by the gate.", "", "The lock clicked."])
        source = run.chapters[0].content
        session.commit()

        pipeline._export_completed_run(session, run, run.chapters, settings, ManuscriptQaReport())

        assert run.status == RunStatus.COMPLETED
        assert run.chapters[0].content == source
        paths = {
            artifact.kind: settings.artifacts_dir / artifact.relative_path
            for artifact in run.artifacts
            if artifact.kind in {"markdown", "docx"}
        }
        assert all(row["matches_current_source"] for row in verify_manuscript_exports(run, run.chapters, paths).values())
        markdown = paths["markdown"].read_text(encoding="utf-8")
        assert "Ada waited by the gate.\n\nThe lock clicked." in markdown
        paths["markdown"].write_text(markdown.replace("The lock clicked.", "The gate opened."), encoding="utf-8")
        integrity = verify_manuscript_exports(run, run.chapters, paths)
        assert not integrity["markdown"]["matches_current_source"]
        assert integrity["docx"]["matches_current_source"]



@pytest.mark.parametrize("newline", ["\r\n", "\r"])
def test_publication_export_normalizes_source_lines_without_merging_paragraphs(tmp_path, newline):
    project = Project(title="A finished draft")
    run = GenerationRun(id="mixed-endings", requested_chapters=1)
    chapter = ChapterDraft(
        chapter_number=1,
        title="Arrival",
        content=newline.join(["Chapter 1: Arrival", "", "First paragraph.", "", "Second paragraph."]),
    )
    front_matter = _front_matter(author_note="First note." + newline + newline + "Second note.")

    markdown = export_publication_artifact(tmp_path, project, run, [chapter], "ebook_markdown", front_matter=front_matter)
    word = export_publication_artifact(tmp_path, project, run, [chapter], "ebook_docx", front_matter=front_matter)
    rendered = (tmp_path / markdown.relative_path).read_text(encoding="utf-8")
    assert "First note.\n\nSecond note." in rendered
    assert "First paragraph.\n\nSecond paragraph." in rendered
    assert rendered.count("Chapter 1: Arrival") == 1
    doc_paragraphs = [paragraph.text for paragraph in Document(tmp_path / word.relative_path).paragraphs]
    assert doc_paragraphs.count("Chapter 1: Arrival") == 1
    assert "First paragraph." in doc_paragraphs and "Second paragraph." in doc_paragraphs
