"""Tests for the local pypdf fallback: watermarks must not pass as full text."""

import io
import unittest

from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from documents import _extract_pdf

WATERMARK = "Authorized licensed use limited to: Voronezh State University."


def text_pdf(pages):
    """A PDF whose pages carry the given selectable text lines, one per line."""
    writer = PdfWriter()
    for lines in pages:
        page = writer.add_blank_page(400, 500)
        page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): DictionaryObject({
            NameObject("/F1"): DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                                                 NameObject("/Subtype"): NameObject("/Type1"),
                                                 NameObject("/BaseFont"): NameObject("/Helvetica")})})})
        ops = []
        for index, line in enumerate(lines):
            prefix = "40 480 Td" if index == 0 else "0 -20 Td"
            ops.append(f"{prefix} ({line}) Tj")
        stream = DecodedStreamObject()
        stream.set_data(("BT /F1 12 Tf " + " ".join(ops) + " ET").encode("ascii"))
        page.replace_contents(stream)
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


class PypdfWatermarkTest(unittest.TestCase):
    def test_repeated_watermark_alone_is_not_full_text(self):
        with self.assertRaisesRegex(ValueError, "OCR"):
            _extract_pdf(text_pdf([[WATERMARK], [WATERMARK]]))

    def test_watermark_is_removed_while_real_text_remains(self):
        body, pages = _extract_pdf(text_pdf([[WATERMARK, "First page content."],
                                            [WATERMARK],
                                            [WATERMARK, "Third page content."]]))
        self.assertEqual(pages, 3)
        self.assertIn("First page content.", body)
        self.assertIn("Third page content.", body)
        self.assertNotIn("Authorized licensed", body)

    def test_single_page_keeps_its_text(self):
        body, _ = _extract_pdf(text_pdf([[WATERMARK]]))
        self.assertIn("Authorized licensed", body)

    def test_line_repeated_inside_one_page_is_not_a_header(self):
        pages = [["intro"],
                 ["Shared line.", "Shared line.", "Shared line."],
                 ["body"],
                 ["Shared line."]]
        body, _ = _extract_pdf(text_pdf(pages))
        self.assertEqual(body.count("Shared line."), 4,
                         "three copies on one page must not mark the line as a header")

    def test_varying_watermarks_are_kept_as_text(self):
        pages = [["Authorized licensed use limited to: VSU. Downloaded on 01/02/2026."],
                 ["Authorized licensed use limited to: VSU. Downloaded on 03/04/2026."],
                 ["Body text stays here."]]
        body, _ = _extract_pdf(text_pdf(pages))
        self.assertIn("Body text stays here.", body)


if __name__ == "__main__":
    unittest.main()
