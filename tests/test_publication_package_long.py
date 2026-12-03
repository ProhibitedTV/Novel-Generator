import re

from docx import Document
import pytest

from novel_generator.dependencies import get_session_factory
from novel_generator.services.exports import export_publication_artifact, publication_export_options
from test_autonomous_editorial import make_run


@pytest.mark.parametrize("profile", publication_export_options(), ids=lambda profile: profile.id)
def test_publication_package_keeps_all_thirty_two_chapter_endings(configured_environment, tmp_path, profile):
    with get_session_factory()() as session:
        run = make_run(session, chapters=32)
        chapters = list(run.chapters)
        for chapter in chapters:
            index = chapter.chapter_number
            newline = "\r\n" if index % 2 else "\r"
            chapter.content = newline.join(("The archivist entered.", "", f"Witness END-{index:02d} remained."))
        before = [chapter.content for chapter in chapters]
        artifact = export_publication_artifact(
            tmp_path, run.project, run, chapters, profile.id,
            front_matter={
                "author_name": "Nora Vale", "publisher": "Glass Orchard Press",
                "copyright_year": "2026", "dedication": "For the archival team.",
                "author_note": "This is a synthetic manuscript used for export verification.",
            },
        )
        assert [chapter.content for chapter in chapters] == before
    path = tmp_path / artifact.relative_path
    if profile.output_format == "docx":
        doc = Document(path)
        chapter_lines = [p.text for p in doc.paragraphs if p.style.name == "Heading 1"]
        headings = [int(re.match(r"Chapter (\d+):", text).group(1)) for text in chapter_lines]
        prose = "\n".join(p.text for p in doc.paragraphs)
    else:
        prose = path.read_text(encoding="utf-8")
        headings = [int(n) for n in re.findall(r"^## Chapter (\d+):", prose, re.MULTILINE)]
    assert headings == list(range(1, 33))
    assert re.findall(r"^Witness END-(\d{2}) remained\.$", prose, re.MULTILINE) == [
        f"{index:02d}" for index in range(1, 33)
    ]
