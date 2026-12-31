import io
import unittest
from uuid import uuid4

from openpyxl import Workbook
from PIL import Image
from pypdf import PdfWriter

from backend.app.catalog_sources import (
    MAX_PDF_PAGES, SourceValidationError, attach_pdf_layout, prepare_source,
)


def pdf_bytes(pages: int) -> bytes:
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(100, 100)
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


class SourceTests(unittest.TestCase):
    def test_original_text_and_csv_row_positions(self):
        text = prepare_source(uuid4(), "products.txt", b"\nCeramic mug\n\nMUG-001\n")
        self.assertEqual([(s.text, s.locator) for s in text.segments],
                         [("Ceramic mug", {"line": 2}), ("MUG-001", {"line": 4})])
        csv = prepare_source(uuid4(), "supplier.csv", "SKU;Title;Price\nMUG-001;Seramik kupa;12,50\n".encode())
        self.assertEqual(csv.segments[1].text, '["MUG-001", "Seramik kupa", "12,50"]')
        self.assertEqual(csv.segments[1].locator, {"row": 2})
        self.assertEqual(len(csv.sha256), 64)

    def test_xlsx_preserves_cells_and_ignores_hidden_sheets_and_formulas(self):
        book = Workbook()
        sheet = book.active
        sheet.title = "Catalog"
        sheet.append(["SKU", "Name", "Amount"])
        sheet.append(["MUG-001", "Blue mug", "=1+1"])
        book.create_sheet("Private").sheet_state = "hidden"
        book["Private"].append(["Not catalog data"])
        buffer = io.BytesIO()
        book.save(buffer)
        source = prepare_source(uuid4(), "catalog.xlsx", buffer.getvalue())
        self.assertEqual(len(source.segments), 2)
        self.assertEqual(source.segments[1].text, '["MUG-001", "Blue mug", null]')
        self.assertEqual(source.segments[1].locator, {"row": 2, "sheet": "Catalog"})
        self.assertTrue(any("Hidden worksheets" in n for n in source.notices))

    def test_photo_is_reencoded_without_original_metadata(self):
        original = Image.new("RGB", (1800, 600), "#30a1b7")
        exif = Image.Exif()
        exif[270] = "private metadata"
        buffer = io.BytesIO()
        original.save(buffer, "JPEG", exif=exif)
        prepared = prepare_source(uuid4(), "photo.jpg", buffer.getvalue())
        self.assertEqual(prepared.kind, "photo")
        with Image.open(io.BytesIO(prepared.image)) as decoded:
            self.assertEqual(decoded.format, "JPEG")
            self.assertEqual(decoded.size, (1600, 533))
            self.assertFalse(decoded.getexif())
        with self.assertRaises(SourceValidationError):
            prepare_source(uuid4(), "wrong.png", buffer.getvalue())

    def test_pdf_pages_validation_and_real_layout_locator(self):
        pdf = prepare_source(uuid4(), "catalog.pdf", pdf_bytes(2))
        self.assertEqual(pdf.pdf_pages, 2)
        self.assertIsNotNone(pdf.pdf)
        with self.assertRaises(SourceValidationError):
            prepare_source(uuid4(), "too-many.pdf", pdf_bytes(MAX_PDF_PAGES + 1))
        with self.assertRaises(SourceValidationError):
            attach_pdf_layout(pdf, ({"kind": "document", "markdown": "Blue mug", "startPageNumber": 1,
                                     "endPageNumber": 3},))
        ready = attach_pdf_layout(pdf, ({"kind": "document", "markdown": "Blue mug", "startPageNumber": 1,
                                         "endPageNumber": 2},))
        self.assertIsNone(ready.pdf)
        self.assertEqual(ready.segments[0].locator, {"start_page": 1, "end_page": 2})

    def test_input_limits_and_unknown_file_formats(self):
        for name, data in (("fake.pdf", b"not pdf"), ("photo.jpg", b"not image"),
                           ("workbook.xlsx", b"not zip"), ("phone.heic", b"data"),
                           ("notes.txt", b"\x00\x01"), ("notes.txt", b""), ("notes.txt", b"a" * 24001),
                           ("large.csv", ("sku\n" + "MUG\n" * 200).encode())):
            with self.subTest(name=name), self.assertRaises(SourceValidationError):
                prepare_source(uuid4(), name, data)


if __name__ == "__main__":
    unittest.main()
