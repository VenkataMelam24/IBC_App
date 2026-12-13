from unittest.mock import patch

from django.core.files.base import ContentFile
from django.test import SimpleTestCase, override_settings

from purchases import google_vision
from purchases.services import InvoiceAnalysisError, _parse_line_items_from_text, extract_invoice_data_with_ocr_space


def _word(text, left, top, width=None, height=10, space=True):
    width = width if width is not None else 6 * len(text)
    symbols = [{"text": ch} for ch in text]
    if space:
        symbols[-1]["property"] = {"detectedBreak": {"type": "SPACE"}}
    return {
        "boundingBox": {"vertices": [{"x": left, "y": top}, {"x": left + width, "y": top}, {"x": left + width, "y": top + height}, {"x": left, "y": top + height}]},
        "symbols": symbols,
    }


def _annotation(blocks):
    return {"pages": [{"blocks": [{"paragraphs": [{"words": words}]} for words in blocks]}]}


class RowRebuildTests(SimpleTestCase):
    def test_columns_in_separate_blocks_become_one_row(self):
        # Vision returns the name column and the number columns as separate blocks.
        names = [_word("Joghurt", 10, 100), _word("10%", 60, 100), _word("10kg", 90, 101), _word("Butter", 10, 130), _word("250g", 55, 131)]
        numbers = [
            _word("2", 300, 100), _word("27", 360, 101, space=False), _word(",", 372, 101, width=2, space=False), _word("50", 375, 101),
            _word("55,00", 430, 99),
            _word("4", 300, 130), _word("2,49", 360, 131), _word("9,96", 430, 130),
        ]
        text = google_vision.text_from_annotation(_annotation([names, numbers]))
        self.assertEqual(text.splitlines(), ["Joghurt 10% 10kg 2 27,50 55,00", "Butter 250g 4 2,49 9,96"])

        items = _parse_line_items_from_text("Bezeichnung Menge Preis Betrag\n" + text)
        self.assertEqual(
            [(i["name"], i["quantity"], i["unit_price"], i["amount"]) for i in items],
            [("Joghurt 10% 10kg", "2.00", "27.50", "55.00"), ("Butter 250g", "4.00", "2.49", "9.96")],
        )

    def test_tilted_photo_rows_stay_together(self):
        # Lines slope down 5 px per 100 px: the row's right end sits a full line height lower.
        def tilted(text, left, top):
            word = _word(text, left, top + 0.05 * left)
            for point in word["boundingBox"]["vertices"]:
                point["y"] += 0.05 * (point["x"] - left)
            return word
        rows = [
            [tilted("Joghurt", 10, 100), tilted("2", 300, 100), tilted("27,50", 360, 100), tilted("55,00", 430, 100)],
            [tilted("Butter", 10, 120), tilted("4", 300, 120), tilted("2,49", 360, 120), tilted("9,96", 430, 120)],
        ]
        text = google_vision.text_from_annotation(_annotation(rows))
        self.assertEqual(text.splitlines(), ["Joghurt 2 27,50 55,00", "Butter 4 2,49 9,96"])

    def test_falls_back_to_plain_text_without_positions(self):
        self.assertEqual(google_vision.text_from_annotation({"text": " a\nb "}), "a\nb")


class FakeResponse:
    def __init__(self, payload, ok=True, status=200):
        self.payload, self.ok, self.status_code = payload, ok, status

    def json(self):
        return self.payload


VISION_IMAGE_REPLY = {"responses": [{"fullTextAnnotation": _annotation([[_word("Menge", 10, 10), _word("Preis", 80, 10), _word("Betrag", 150, 10)], [_word("Reis", 10, 40), _word("5", 80, 40), _word("22,50", 120, 40), _word("112,50", 180, 40)]])}]}


@override_settings(GOOGLE_VISION_API_KEY="test-key", OCR_SPACE_API_KEY="")
class ExtractionTests(SimpleTestCase):
    def test_image_goes_through_vision(self):
        with patch.object(google_vision.requests, "post", return_value=FakeResponse(VISION_IMAGE_REPLY)) as post:
            data = extract_invoice_data_with_ocr_space(ContentFile(b"jpg", name="invoice.jpg"))
        self.assertIn("images:annotate", post.call_args.args[0])
        self.assertEqual(data["source"], "google_vision")
        self.assertEqual([(i["name"], i["quantity"], i["unit_price"]) for i in data["invoice_items"]], [("Reis", "5.00", "22.50")])

    def test_pdf_uses_files_annotate(self):
        reply = {"responses": [{"responses": VISION_IMAGE_REPLY["responses"], "totalPages": 1}]}
        with patch("purchases.services._extract_text_with_pdfplumber", return_value=None), \
                patch.object(google_vision.requests, "post", return_value=FakeResponse(reply)) as post:
            data = extract_invoice_data_with_ocr_space(ContentFile(b"%PDF", name="scan.pdf"))
        self.assertIn("files:annotate", post.call_args.args[0])
        self.assertEqual(post.call_args.kwargs["json"]["requests"][0]["inputConfig"]["mimeType"], "application/pdf")
        self.assertEqual(data["source"], "google_vision")

    def test_vision_error_without_fallback_is_reported(self):
        with patch.object(google_vision.requests, "post", return_value=FakeResponse({"error": {"message": "API key not valid"}}, ok=False, status=400)):
            with self.assertRaisesRegex(InvoiceAnalysisError, "API key not valid"):
                extract_invoice_data_with_ocr_space(ContentFile(b"jpg", name="invoice.jpg"))

    @override_settings(OCR_SPACE_API_KEY="ocr-key")
    def test_vision_error_falls_back_to_ocr_space(self):
        with patch.object(google_vision.requests, "post", return_value=FakeResponse({}, ok=False, status=403)), \
                patch("purchases.services._extract_text_with_ocr_space", return_value="Menge Preis Betrag\nReis 5 22,50 112,50") as ocr:
            data = extract_invoice_data_with_ocr_space(ContentFile(b"jpg", name="invoice.jpg"))
        ocr.assert_called_once()
        self.assertEqual(data["source"], "ocr_space")


class ParserFixTests(SimpleTestCase):
    def test_address_and_tax_id_lines_are_not_vat(self):
        from purchases.services import _extract_totals_from_text

        text = "\n".join([
            "Vitafrisch GmbH",
            "Musterstrasse 12, 10115 Berlin",
            "Nettobetrag / Net amount 112,50 €",
            "zzgl. 7 % MwSt / VAT 7,88 €",
            "Rechnungsbetrag / Total 120,38 €",
            "Geschäftsführer: K. Melam USt-IdNr. DE298765431",
        ])
        totals = _extract_totals_from_text(text)
        self.assertEqual(str(totals["invoice_net_total"]), "112.50")
        self.assertEqual(str(totals["invoice_grand_total"]), "120.38")
        self.assertEqual({k: str(v) for k, v in totals["invoice_tax_breakdown"].items()}, {"7%": "7.88"})

    def test_vat_column_batch_line_and_article_code(self):
        text = "\n".join([
            "Pos. Art.-Nr. Bezeichnung / Description Menge / Qty Einheit Einzelpreis MwSt Gesamt",
            "1 KF-RI-1001 ABC Basmati Reis 1kg Beutel 5 Beutel 22,50 € 7 % 112,50 €",
            "Charge L2611 - MHD 06/2028",
            "2 Mustard Oil 1L 3 4,20 € 7 % 12,60 €",
            "Nettobetrag / Net amount 125,10 €",
        ])
        items = _parse_line_items_from_text(text)
        self.assertEqual(
            [(i["name"], i["quantity"], i["unit_price"], i["amount"]) for i in items],
            [("ABC Basmati Reis 1kg Beutel", "5.00", "22.50", "112.50"), ("Mustard Oil 1L", "3.00", "4.20", "12.60")],
        )
