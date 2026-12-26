"""Printable A4 glossary: one block per entry with term, definition and notes.

The text is set in Liberation Sans, which has the letter shapes and widths of
Arial. Letters it lacks (Arabic, Chinese, Japanese) come from the next font
that has them, so no entry prints as empty boxes. Arabic letters are joined and
right-to-left text is put in reading order here, because a PDF only places
letters from left to right.
"""
from __future__ import annotations

import io
import logging
import unicodedata
from collections.abc import Callable
from functools import lru_cache
from itertools import groupby
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

logger = logging.getLogger(__name__)

_FONT_DIR = Path("/usr/share/fonts/truetype")
# Name -> regular and bold file. Installed by the service image (fonts-liberation,
# fonts-dejavu-core, fonts-droid-fallback); the first font with the letter wins.
_FONTS = (
    ("LiberationSans", "liberation/LiberationSans-Regular.ttf", "liberation/LiberationSans-Bold.ttf"),
    ("DejaVuSans", "dejavu/DejaVuSans.ttf", "dejavu/DejaVuSans-Bold.ttf"),
    ("DroidSansFallback", "droid/DroidSansFallbackFull.ttf", "droid/DroidSansFallbackFull.ttf"),
)


@lru_cache(maxsize=1)
def _registered_fonts() -> tuple[tuple[str, Any], ...]:
    """Register the installed fonts and return each name with its letters."""
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont

    fonts = []
    for name, regular, bold in _FONTS:
        if not (_FONT_DIR / regular).is_file() or not (_FONT_DIR / bold).is_file():
            logger.warning("Glossary PDF font %s is not installed; its letters cannot be printed", name)
            continue
        for face, path in ((name, regular), (f"{name}-Bold", bold)):
            pdfmetrics.registerFont(TTFont(face, str(_FONT_DIR / path)))
        fonts.append((name, pdfmetrics.getFont(name).face.charToGlyph))
    return tuple(fonts)


def _font_runs(text: str) -> list[tuple[str, str]]:
    """Split the text into (font name, letters); a letter no font has stays in the main font."""
    fonts = _registered_fonts()

    def font_of(char: str) -> str:
        return next((name for name, letters in fonts if ord(char) in letters), fonts[0][0])

    return [(name, "".join(run)) for name, run in groupby(text, font_of)]


def _markup(text: Any, *, bold: bool = False) -> str:
    """Escape the text and name the font of every run the main font cannot print."""
    fonts = _registered_fonts()
    value = "" if text is None else str(text)
    if not fonts:
        return escape(value)
    return "".join(
        escape(run) if name == fonts[0][0]
        else f'<font name="{name}{"-Bold" if bold else ""}">{escape(run)}</font>'
        for name, run in _font_runs(value)
    )


def _has_right_to_left(text: str) -> bool:
    return any(unicodedata.bidirectional(char) in ("R", "AL") for char in text)


@lru_cache(maxsize=1)
def _arabic_shaper() -> Any:
    from arabic_reshaper import ArabicReshaper

    # Keep the vowel signs an author wrote; no installed font has the one-letter
    # form of "Allah".
    return ArabicReshaper({"delete_harakat": False, "ARABIC LIGATURE ALLAH": False})


def _right_to_left_lines(text: str, width: float, width_of: Callable[[str], float]) -> tuple[list[str], bool]:
    """Lines as they stand on paper, and whether the paragraph starts at the right.

    The lines are broken in reading order first. Reordering the whole paragraph
    before that would print its last line on top.
    """
    # bidi.algorithm turns brackets round; the function of the same name in bidi does not.
    from bidi.algorithm import get_base_level, get_display

    from_right = get_base_level(text) == 1
    lines: list[str] = []
    for word in _arabic_shaper().reshape(text).split():
        if lines and width_of(f"{lines[-1]} {word}") <= width:
            lines[-1] = f"{lines[-1]} {word}"
        else:
            lines.append(word)
    return [get_display(line, base_dir="R" if from_right else "L") for line in lines], from_right


def _breaks_anywhere(text: str) -> bool:
    """Chinese and Japanese lines may break between any two letters."""
    return any("\u3040" <= char <= "\u30ff" or "\u3400" <= char <= "\u9fff" for char in text)


def build_glossary_pdf(payload: dict[str, Any], *, ai_note: str) -> bytes:
    """Render the public glossary. Raises ImportError when ReportLab is absent."""
    from reportlab.lib.enums import TA_LEFT, TA_RIGHT
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.pdfbase.pdfmetrics import stringWidth
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer

    margin = 20 * mm
    # A page frame keeps 6 points free on each side; one point more for rounding.
    line_width = A4[0] - 2 * margin - 13
    fonts = _registered_fonts()
    regular, bold = (fonts[0][0], f"{fonts[0][0]}-Bold") if fonts else ("Helvetica", "Helvetica-Bold")
    sample = getSampleStyleSheet()
    title = ParagraphStyle("GlossaryTitle", parent=sample["Title"], fontName=bold)
    term = ParagraphStyle("Term", parent=sample["Heading3"], fontName=bold, spaceBefore=8, spaceAfter=2)
    body = ParagraphStyle("Body", parent=sample["BodyText"], fontName=regular)
    meta = ParagraphStyle("Meta", parent=body, fontSize=8, textColor="#555555")

    def block(text: Any, style: ParagraphStyle) -> Paragraph:
        value = "" if text is None else str(text)
        is_bold = style.fontName == bold
        if fonts and _has_right_to_left(value):
            def width_of(line: str) -> float:
                return sum(
                    stringWidth(run, f"{name}-Bold" if is_bold else name, style.fontSize)
                    for name, run in _font_runs(line)
                )

            lines, from_right = _right_to_left_lines(value, line_width, width_of)
            if from_right and style.alignment == TA_LEFT:
                style = ParagraphStyle(f"{style.name}RTL", parent=style, alignment=TA_RIGHT)
            return Paragraph("<br/>".join(_markup(line, bold=is_bold) for line in lines), style)
        if _breaks_anywhere(value):
            style = ParagraphStyle(f"{style.name}CJK", parent=style, wordWrap="CJK")
        return Paragraph(_markup(value, bold=is_bold), style)

    model = payload["model"]
    story: list[Any] = [block(model["display_name"] or model["slug"], title)]
    if model.get("description"):
        story.append(block(model["description"], body))
    story.append(Spacer(1, 6 * mm))
    if not payload["entries"]:
        story.append(block("No approved entries yet.", body))
    for entry in payload["entries"]:
        story.append(block(entry["term"], term))
        story.append(block(entry["definition"], body))
        if entry["ai_assisted"]:
            story.append(block(ai_note, meta))
        if entry["context_notes"]:
            story.append(block(f"Context: {entry['context_notes']}", meta))
        if entry["synonyms"]:
            story.append(block("Also known as: " + ", ".join(map(str, entry["synonyms"])), meta))

    buffer = io.BytesIO()
    SimpleDocTemplate(
        buffer, pagesize=A4, leftMargin=margin, rightMargin=margin, topMargin=18 * mm, bottomMargin=18 * mm,
        title=f"{model['display_name']} Glossary",
    ).build(story)
    return buffer.getvalue()
