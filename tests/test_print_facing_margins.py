import pytest
from docx import Document
from docx.oxml.ns import qn

from novel_generator.dependencies import get_session_factory
from novel_generator.services.exports import export_profile, export_publication_artifact
from test_autonomous_editorial import make_run


@pytest.mark.parametrize("profile_id", ["print_5x8", "print_5_5x8_5", "print_6x9", "print_a5", "ebook_docx"])
def test_facing_margins_belong_only_to_print_exports(configured_environment, tmp_path, profile_id):
    profile = export_profile(profile_id)
    with get_session_factory()() as session:
        run = make_run(session, chapters=2)
        result = export_publication_artifact(
            tmp_path, run.project, run, run.chapters, profile_id,
            front_matter={
                "author_name": "Nora Vale", "copyright_year": "2026",
                "publisher": "Glass Orchard Press", "dedication": "For the archival team.",
                "author_note": "This story takes place in a fictional city.",
            },
        )

    word = Document(tmp_path / result.relative_path)
    settings = word.settings.element
    switches = settings.findall(qn("w:mirrorMargins"))
    if profile.page_width_inches:
        assert len(switches) == 1 and switches[0].get(qn("w:val")) not in {"0", "false", "off"}
        assert settings.index(switches[0]) < settings.index(settings.find(qn("w:defaultTabStop")))
        section = word.sections[0]
        assert section.page_width.inches == pytest.approx(profile.page_width_inches, abs=.001)
        assert section.page_height.inches == pytest.approx(profile.page_height_inches, abs=.001)
        assert section.left_margin.inches == pytest.approx(profile.inner_margin_inches, abs=.001)
        assert section.right_margin.inches == pytest.approx(profile.outer_margin_inches, abs=.001)
    else:
        assert not switches
    assert [p.text.split(":")[0] for p in word.paragraphs if p.style.name == "Heading 1"] == [
        "Chapter 1", "Chapter 2",
    ]
