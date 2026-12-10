"""Source-bound content checks shared by production export and qualification."""
from functools import lru_cache
from io import BytesIO
from pathlib import Path


def verify_manuscript_exports(run, chapters, artifact_paths):
    """Compare saved exports with the current manuscript's rendered content.

    Word ZIP metadata and formatting can differ without changing the book.
    Compare ordered visible paragraph text, including table cells, not ZIP bytes.
    Exporter layout/formatting behavior has its own regression coverage.
    """
    from docx import Document
    from docx.oxml.ns import qn
    from .exports import render_markdown, render_docx
    result = {}
    try:
        saved = Path(artifact_paths["markdown"]).read_text(encoding="utf-8-sig")
        result["markdown"] = {"matches_current_source": saved.replace("\r\n", "\n") == render_markdown(run.project, chapters)}
    except (OSError, UnicodeError, KeyError) as error:
        result["markdown"] = {"matches_current_source": False, "error": type(error).__name__}
    try:
        expected = BytesIO()
        render_docx(run.project, chapters, expected)
        expected.seek(0)
        def text_rows(document):
            rows = []
            run_tag, properties, vanish, value = map(qn, ("w:r", "w:rPr", "w:vanish", "w:val"))
            styles = document.styles.element
            style_id = qn("w:styleId")
            style_map = {style.get(style_id): style for style in styles.findall(qn("w:style"))}

            def hidden_flag(element, path):
                marker = element.find(path) if element is not None else None
                return None if marker is None else marker.get(value) not in {"0", "false", "off"}

            @lru_cache(maxsize=None)
            def style_hides(key):
                # Any inherited hide marker makes the text unsafe to count
                # unless the run explicitly turns hidden text off.
                seen = set()
                while key in style_map and key not in seen:
                    seen.add(key)
                    style = style_map[key]
                    if hidden_flag(style, f"{properties}/{vanish}") is True:
                        return True
                    parent = style.find(qn("w:basedOn"))
                    key = parent.get(value) if parent is not None else None
                return False

            default_hidden = hidden_flag(styles, f"{qn('w:docDefaults')}/{qn('w:rPrDefault')}/{properties}/{vanish}")
            default_paragraph_style = next(
                (style.get(style_id) for style in style_map.values()
                 if style.get(qn("w:type")) == "paragraph" and style.get(qn("w:default")) in {"1", "true", "on"}),
                None,
            )
            for paragraph in document.element.body.iter(qn("w:p")):
                parts = []
                hidden_runs = set()
                paragraph_style = paragraph.find(f"{qn('w:pPr')}/{qn('w:pStyle')}")
                paragraph_hidden = style_hides(paragraph_style.get(value) if paragraph_style is not None else default_paragraph_style)
                for run in paragraph.iter(run_tag):
                    direct = hidden_flag(run, f"{properties}/{vanish}")
                    if direct is None:
                        run_style = run.find(f"{properties}/{qn('w:rStyle')}")
                        direct = paragraph_hidden or default_hidden or (
                            run_style is not None and style_hides(run_style.get(value))
                        )
                    if direct:
                        hidden_runs.add(run)
                for node in paragraph.iter():
                    # Word normally hides directly marked runs even though
                    # their text still lives in the saved XML.
                    if node.getparent() in hidden_runs:
                        continue
                    if node.tag == qn("w:t"):
                        parts.append(node.text or "")
                    elif node.tag == qn("w:tab"):
                        parts.append("\t")
                    elif node.tag == qn("w:cr") or (node.tag == qn("w:br") and node.get(qn("w:type")) in {None, "textWrapping"}):
                        parts.append("\n")
                rows.append("".join(parts))
            return rows
        result["docx"] = {"matches_current_source": text_rows(Document(artifact_paths["docx"])) == text_rows(Document(expected))}
    except Exception as error:
        # Malformed ZIP/XML/Word input is failed qualification, not a crashed
        # report that hides the saved manuscript and other diagnostic evidence.
        result["docx"] = {"matches_current_source": False, "error": type(error).__name__}
    return result

