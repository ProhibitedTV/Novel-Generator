from docx import Document
import pytest

from novel_generator.dependencies import get_session_factory
from novel_generator.services.exports import export_publication_artifact
from test_autonomous_editorial import make_run


@pytest.mark.parametrize("profile", ["ebook_markdown", "print_5x8"])
@pytest.mark.parametrize("bad_isbn", ["978-0-11-000222-3", "0-8044-2957-1", "not an ISBN"])
def test_invalid_isbn_does_not_replace_a_publication_file(configured_environment, tmp_path, profile, bad_isbn):
    with get_session_factory()() as session:
        run = make_run(session)
        fields = {
            "author_name": "Nora Vale", "copyright_year": "2026",
            "publisher": "Glass Orchard Press", "dedication": "For the archival team.",
            "author_note": "Fiction set in an invented city.",
            "isbn": "978-0-11-000222-4" if profile == "ebook_markdown" else "0-8044-2957-X",
        }
        artifact = export_publication_artifact(tmp_path, run.project, run, run.chapters, profile, front_matter=fields)
        path = tmp_path / artifact.relative_path
        original = path.read_bytes()
        displayed = path.read_text() if profile == "ebook_markdown" else "\n".join(p.text for p in Document(path).paragraphs)
        assert f"ISBN: {fields['isbn']}" in displayed

        with pytest.raises(ValueError, match="valid ISBN"):
            export_publication_artifact(
                tmp_path, run.project, run, run.chapters, profile, front_matter={**fields, "isbn": bad_isbn},
            )
        assert path.read_bytes() == original
