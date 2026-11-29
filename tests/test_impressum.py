import json
import os
import sys
import unittest
from unittest.mock import MagicMock, patch

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

import impressum


class TestImpressum(unittest.TestCase):
    def test_normalize_url(self):
        self.assertIsNone(impressum.normalize_url(None))
        self.assertIsNone(impressum.normalize_url("   "))
        self.assertEqual(impressum.normalize_url("nutrimmun.de"), "https://nutrimmun.de")
        self.assertEqual(impressum.normalize_url("https://example.de/"), "https://example.de/")
        self.assertEqual(impressum.normalize_url("http://example.de"), "http://example.de")

    def test_find_impressum_url_visible_text_first(self):
        html = """
        <html><body>
          <a href="/legal-notice">Imprint</a>
          <a href="/de/impressum">Kontakt</a>
        </body></html>
        """
        self.assertEqual(
            impressum.find_impressum_url(html, "https://example.de/home"),
            "https://example.de/legal-notice",
        )

    def test_find_impressum_url_href_fallback(self):
        html = """
        <html><body>
          <a href="/about">About</a>
          <a href="../impressum.html">Rechtliches</a>
        </body></html>
        """
        self.assertEqual(
            impressum.find_impressum_url(html, "https://example.de/sub/index.html"),
            "https://example.de/impressum.html",
        )

    def test_find_impressum_url_missing(self):
        html = "<html><body><a href='/contact'>Kontakt</a></body></html>"
        self.assertIsNone(impressum.find_impressum_url(html, "https://example.de"))

    def test_extract_visible_text_strips_noise_tags(self):
        html = """
        <html><head><style>.x{color:red}</style></head>
        <body>
          <nav><a href="/home">Home</a></nav>
          <main><h1>Impressum</h1><p>Muster GmbH</p></main>
          <footer><a href="/agb">AGB</a></footer>
          <script>console.log("ignore")</script>
        </body></html>
        """
        text = impressum.extract_visible_text(html)
        self.assertIn("Impressum", text)
        self.assertIn("Muster GmbH", text)
        self.assertNotIn("console.log", text)
        self.assertNotIn("Home", text)
        self.assertNotIn("AGB", text)

    def test_optimize_impressum_text_under_threshold_unchanged(self):
        short_text = "Impressum\nACME GmbH\nBerlin"
        out, stats = impressum.optimize_impressum_text(short_text, max_chars=8000)
        self.assertEqual(out, short_text)
        self.assertEqual(stats["chars_before"], len(short_text))
        self.assertEqual(stats["chars_after"], len(short_text))

    def test_optimize_impressum_text_cuts_head_and_tail(self):
        head_noise = "\n".join(f"Navigation Menu Item {i} extra padding text" for i in range(180))
        legal_block = (
            "Impressum\n"
            "Angaben gemäß § 5 TMG\n"
            "ACME GmbH\n"
            "Hauptstraße 12\n"
            "10115 Berlin\n"
            "Telefon: +49 30 1234567\n"
            "E-Mail: info@acme-gmbh.de\n"
            "Handelsregister: HRB 12345 B\n"
            "USt-IdNr.: DE123456789\n"
            "Geschäftsführer: Max Mustermann\n"
        )
        tail_noise = "\n".join(f"Footer boilerplate link {i} privacy cookie notice text" for i in range(200))
        full_text = f"{head_noise}\n{legal_block}\n{tail_noise}"
        self.assertGreater(len(full_text), 8000)

        out, stats = impressum.optimize_impressum_text(full_text, max_chars=8000)
        self.assertLessEqual(len(out), 8000)
        self.assertLess(stats["tokens_after"], stats["tokens_before"])
        self.assertIn("ACME GmbH", out)
        self.assertIn("DE123456789", out)
        self.assertIn("Max Mustermann", out)
        self.assertNotIn("Navigation Menu Item 0", out)
        self.assertNotIn("Footer boilerplate link 190", out)

    def test_classify_extraction_result_statuses(self):
        st_fail, _ = impressum.classify_extraction_result({})
        self.assertEqual(st_fail, impressum.CompanyStatus.PARSING_FAILED)

        st_inc, fields_inc = impressum.classify_extraction_result(
            {
                "company_name": "Test GbR",
                "postal_address": {"street": "Hauptstr.", "house_no": None, "postcode": "10115", "city": "Berlin"},
                "email": "INFO@TEST.DE",
            }
        )
        self.assertEqual(st_inc, impressum.CompanyStatus.ADDRESS_INCOMPLETE)
        self.assertEqual(fields_inc["email"], "info@test.de")

        st_ok, fields_ok = impressum.classify_extraction_result(
            {
                "company_name": "ACME GmbH",
                "postal_address": {
                    "street": "Main Street",
                    "house_no": "12",
                    "postcode": "10115",
                    "city": "Berlin",
                    "country": "Germany",
                },
                "vat_number": "DE123456789",
            }
        )
        self.assertEqual(st_ok, impressum.CompanyStatus.OK)
        self.assertEqual(fields_ok["postal_address"], "Main Street 12, 10115 Berlin, Germany")

    @patch("impressum.time.sleep")
    @patch("impressum.requests.post")
    def test_deepseek_retries_on_blank_json_and_parses(self, mock_post, _mock_sleep):
        blank_resp = MagicMock(status_code=200)
        blank_resp.json.return_value = {"choices": [{"message": {"content": "   "}}]}

        good_resp = MagicMock(status_code=200)
        good_resp.json.return_value = {
            "choices": [{"message": {"content": json.dumps({"company_name": "ACME GmbH"})}}]
        }
        mock_post.side_effect = [blank_resp, good_resp]

        out = impressum.extract_impressum_with_deepseek("Impressum ACME GmbH", api_key="test-key")
        self.assertEqual(out["company_name"], "ACME GmbH")
        self.assertEqual(mock_post.call_count, 2)


if __name__ == "__main__":
    unittest.main()
