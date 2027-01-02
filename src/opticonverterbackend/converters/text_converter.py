"""Plain-text, Markdown and local HTML document conversion."""

from html import escape
from html.parser import HTMLParser

import pymupdf

from reportlab.lib.pagesizes import letter
from reportlab.pdfgen.canvas import Canvas

from .common import ConversionFailure


class DocumentHTML(HTMLParser):
    """Keep document structure and text without attributes, external assets or scripts."""

    tags = {
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "p",
        "div",
        "strong",
        "b",
        "em",
        "i",
        "ul",
        "ol",
        "li",
        "blockquote",
        "code",
        "pre",
        "br",
        "hr",
        "table",
        "tr",
        "th",
        "td",
    }

    def __init__(self):
        super().__init__()
        self.parts = []
        self.hidden = None
        self.has_text = False

    def handle_starttag(self, tag, attrs):
        if self.hidden:
            return
        if tag in {"script", "style", "head", "template", "iframe", "svg"}:
            self.hidden = tag
        elif tag in self.tags:
            self.parts.append(f"<{tag}>")

    def handle_endtag(self, tag):
        if self.hidden:
            if tag == self.hidden:
                self.hidden = None
        elif tag in self.tags:
            self.parts.append(f"</{tag}>")

    def handle_data(self, data):
        if not self.hidden:
            self.has_text |= bool(data.strip())
            self.parts.append(escape(data))


def html_pdf(source, output):
    if source.stat().st_size > 2 * 1024 * 1024:
        raise ConversionFailure("Choose an HTML file up to 2 MB.")
    parser = DocumentHTML()
    parser.feed(source.read_text(encoding="utf-8-sig", errors="replace"))
    parser.close()
    if not parser.has_text:
        raise ConversionFailure("No readable text was found in this HTML file.")
    story = pymupdf.Story(html="".join(parser.parts))
    paper = pymupdf.paper_rect("a4")
    writer = pymupdf.DocumentWriter(str(output))
    try:
        for _ in range(200):
            device = writer.begin_page(paper)
            more, _filled = story.place(paper + (36, 36, -36, -36))
            story.draw(device)
            writer.end_page()
            if not more:
                return
        raise ConversionFailure("The HTML document exceeds 200 pages.")
    finally:
        writer.close()


def text_pdf(source, output):
    canvas = Canvas(str(output), pagesize=letter)
    _width, height = letter
    y = height - 48
    canvas.setFont("Helvetica", 10)
    text = source.read_text(encoding="utf-8", errors="replace")
    for line in text.splitlines() or [""]:
        for offset in range(0, max(len(line), 1), 110):
            if y < 48:
                canvas.showPage()
                canvas.setFont("Helvetica", 10)
                y = height - 48
            canvas.drawString(48, y, line[offset : offset + 110])
            y -= 14
    canvas.save()
