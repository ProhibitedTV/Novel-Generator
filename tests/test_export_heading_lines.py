from docx import Document
from markdown_it import MarkdownIt
import pytest

from novel_generator.dependencies import get_session_factory
from novel_generator.services.exports import export_publication_artifact, export_run_artifacts
from test_autonomous_editorial import make_run


@pytest.mark.parametrize("kind", ["draft", "publication"])
def test_multiline_titles_stay_inside_their_own_heading(configured_environment, tmp_path, kind):
    with get_session_factory()() as session:
        run = make_run(session, chapters=2)
        run.project.title = "The Glass\r\n  Archive"
        run.chapters[0].title = "Quay at Dusk\n\n  ## Chapter 77: A title fragment"
        originals = (run.project.title, run.chapters[0].title, [chapter.content for chapter in run.chapters])
        session.commit()
        if kind == "draft":
            made = {item.kind: tmp_path / item.relative_path for item in export_run_artifacts(
                tmp_path, run.project, run, run.chapters,
            )}
        else:
            front = {
                "author_name": "Nora Vale", "copyright_year": "2026", "publisher": "Glass Orchard Press",
                "dedication": "For the archive team.", "author_note": "This is a synthetic publication fixture.",
            }
            made = {
                key: tmp_path / export_publication_artifact(
                    tmp_path, run.project, run, run.chapters, profile, front_matter=front,
                ).relative_path
                for key, profile in (("markdown", "ebook_markdown"), ("docx", "ebook_docx"))
            }
        tokens = MarkdownIt("commonmark").parse(made["markdown"].read_text(encoding="utf-8"))
        headings = [tokens[i+1].content for i, token in enumerate(tokens) if token.type == "heading_open"]
        assert headings[0] == "The Glass Archive"
        assert [text for text in headings if text.startswith("Chapter ")] == [
            "Chapter 1: Quay at Dusk ## Chapter 77: A title fragment",
            f"Chapter 2: {run.chapters[1].title}",
        ]
        word = Document(made["docx"])
        assert word.paragraphs[0].text == "The Glass Archive"
        assert [paragraph.text for paragraph in word.paragraphs if paragraph.style.name == "Heading 1"] == [
            "Chapter 1: Quay at Dusk ## Chapter 77: A title fragment",
            f"Chapter 2: {run.chapters[1].title}",
        ]
        assert (run.project.title, run.chapters[0].title, [chapter.content for chapter in run.chapters]) == originals
