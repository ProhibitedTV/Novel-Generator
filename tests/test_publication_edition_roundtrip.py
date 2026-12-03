from hashlib import sha256

from docx import Document
import pytest

from novel_generator.dependencies import get_session_factory
from novel_generator.services.draft_editions import edition_path, save_draft_edition
from novel_generator.services.exports import export_publication_artifact
from test_autonomous_editorial import make_run


@pytest.mark.parametrize("profile", ["ebook_markdown", "print_5x8"])
def test_final_publication_does_not_rewrite_working_editions(configured_environment, tmp_path, profile):
    fields = {
        "author_name": "Nora Vale", "publisher": "Glass Orchard Press",
        "copyright_year": "2026", "dedication": "For the archival team.",
        "author_note": "This is a synthetic work for export verification.",
    }
    with get_session_factory()() as session:
        run = make_run(session, chapters=2)
        chapter = run.chapters[-1]
        snapshots = []
        for stage, prose in [
            ("first-draft", "FIRST EDITION ONLY.\r\n\r\nThe first ending."),
            ("structural-draft", "STRUCTURAL EDITION ONLY.\r\rThe second ending."),
        ]:
            chapter.content = prose
            session.commit()
            payload = save_draft_edition(session, run, run.chapters, tmp_path, stage)
            path = edition_path(tmp_path, run.id, stage)
            data = path.read_bytes()
            assert prose.encode() in data
            assert sha256(data).hexdigest() == payload["sha256"]
            snapshots.append((path, data, payload))

        current = "FINAL EDITION ONLY.\r\n\r\nThe final ending."
        chapter.content = current
        session.commit()
        artifact = export_publication_artifact(tmp_path, run.project, run, run.chapters, profile, front_matter=fields)
        path = tmp_path / artifact.relative_path
        final = (path.read_text(encoding="utf-8") if profile == "ebook_markdown"
                 else "\n\n".join(paragraph.text for paragraph in Document(path).paragraphs))
        assert "FINAL EDITION ONLY.\n\nThe final ending." in final
        assert "FIRST EDITION ONLY." not in final and "STRUCTURAL EDITION ONLY." not in final
        for archived, data, payload in snapshots:
            assert archived.read_bytes() == data
            assert save_draft_edition(session, run, run.chapters, tmp_path, payload["stage"]) == payload
            assert archived.read_bytes() == data
        assert chapter.content == current
