from docx import Document
import pytest

from novel_generator.models import ChapterDraft, GenerationRun, Project
from novel_generator.services import exports


@pytest.mark.parametrize("has_previous", [False, True])
def test_docx_render_failure_does_not_publish_a_mismatched_markdown(tmp_path, monkeypatch, has_previous):
    project = Project(title="Previous edition", premise="Private plan")
    run = GenerationRun(id="test-run", requested_chapters=1)
    chapters = [ChapterDraft(chapter_number=1, title="Arrival", content="Previous draft prose.")]
    run_dir = tmp_path / run.id

    if has_previous:
        exports.export_run_artifacts(tmp_path, project, run, chapters)
        previous = {path.name: path.read_bytes() for path in run_dir.iterdir()}
        assert set(previous) == {"manuscript.md", "manuscript.docx"}
    else:
        previous = {}

    project.title = "New edition"
    chapters[0].content = "Saved revised chapter prose."
    real_render = exports.render_docx

    def broken_docx(project, chapters, destination):
        destination.write_bytes(b"incomplete new docx")
        raise OSError("synthetic DOCX write failure")

    monkeypatch.setattr(exports, "render_docx", broken_docx)
    with pytest.raises(OSError, match="synthetic DOCX write failure"):
        exports.export_run_artifacts(tmp_path, project, run, chapters)
    assert {path.name: path.read_bytes() for path in run_dir.iterdir()} == previous

    monkeypatch.setattr(exports, "render_docx", real_render)
    artifacts = exports.export_run_artifacts(tmp_path, project, run, chapters)
    assert [artifact.filename for artifact in artifacts] == ["manuscript.md", "manuscript.docx"]
    assert "Saved revised chapter prose." in (run_dir / "manuscript.md").read_text()
    assert "Saved revised chapter prose." in "\n".join(
        paragraph.text for paragraph in Document(run_dir / "manuscript.docx").paragraphs
    )
