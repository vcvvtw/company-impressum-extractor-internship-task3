import logging
import os
import sys
import unittest
from io import BytesIO
from unittest.mock import MagicMock, patch

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

import enrich_companies
import impressum
import web_service


class TestCompaniesWebAndEnrich(unittest.TestCase):
    def setUp(self):
        web_service.app.config["TESTING"] = True
        self.client = web_service.app.test_client()
        logging.disable(logging.CRITICAL)

    def tearDown(self):
        logging.disable(logging.NOTSET)

    def test_upload_companies_form_get(self):
        res = self.client.get("/upload_companies")
        self.assertEqual(res.status_code, 200)
        html = res.get_data(as_text=True)
        self.assertIn("<form", html)
        self.assertIn("/upload_companies", html)
        self.assertIn("/companies", html)

    def test_upload_companies_csv_import_and_update_counts(self):
        csv_bytes = (
            'URL;Company Name;Language;Country;Postcode;City;Street;HouseNo;Web\n'
            '"https://duckduckgo.com";"nutrimmun GmbH";"German";"Germany";"";"";"";"";"nutrimmun.de"\n'
            '"https://duckduckgo.com";"Barolo & Champagne GbR";"German";"Germany";"";"";"";"";"baroloandchampagne.com"\n'
        ).encode("utf-8")

        mock_conn = MagicMock()
        mock_cur = MagicMock()
        mock_cur.fetchone.side_effect = [(True,), (False,)]
        mock_conn.cursor.return_value.__enter__.return_value = mock_cur

        with patch("web_service.get_db", return_value=mock_conn):
            res = self.client.post(
                "/upload_companies",
                data={"file": (BytesIO(csv_bytes), "companies.csv")},
                content_type="multipart/form-data",
            )
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertEqual(data, {"imported": 1, "updated": 1, "total_rows": 2})

        sql_executed = mock_cur.execute.call_args_list[0][0][0]
        self.assertIn("ON CONFLICT (company_name) DO UPDATE", sql_executed)
        self.assertNotIn("status = EXCLUDED", sql_executed)
        self.assertNotIn("legal_name = EXCLUDED", sql_executed)

    def test_upload_companies_rejects_wrong_delimiter(self):
        bad_csv = b"URL,Company Name,Web\nhttps://x,ACME,acme.de\n"
        res = self.client.post(
            "/upload_companies",
            data={"file": (BytesIO(bad_csv), "companies.csv")},
            content_type="multipart/form-data",
        )
        self.assertEqual(res.status_code, 400)
        self.assertIn("Company Name", res.get_json()["error"])

    def test_list_companies_with_status_filter(self):
        mock_conn = MagicMock()
        mock_cur = MagicMock()
        mock_cur.fetchall.return_value = [{"id": 1, "company_name": "ACME GmbH", "status": 0}]
        mock_conn.cursor.return_value.__enter__.return_value = mock_cur

        with patch("web_service.get_db", return_value=mock_conn):
            res = self.client.get("/companies?status=0")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(len(res.get_json()), 1)
        self.assertIn("WHERE status = %s", mock_cur.execute.call_args[0][0])

    def test_list_companies_with_null_and_invalid_status(self):
        mock_conn = MagicMock()
        mock_cur = MagicMock()
        mock_cur.fetchall.return_value = []
        mock_conn.cursor.return_value.__enter__.return_value = mock_cur

        with patch("web_service.get_db", return_value=mock_conn):
            res = self.client.get("/companies?status=null")
        self.assertEqual(res.status_code, 200)
        self.assertIn("WHERE status IS NULL", mock_cur.execute.call_args[0][0])

        res_bad = self.client.get("/companies?status=abc")
        self.assertEqual(res_bad.status_code, 400)

    def test_get_company_not_found(self):
        mock_conn = MagicMock()
        mock_cur = MagicMock()
        mock_cur.fetchone.return_value = None
        mock_conn.cursor.return_value.__enter__.return_value = mock_cur

        with patch("web_service.get_db", return_value=mock_conn):
            res = self.client.get("/companies/Unknown%20GmbH")
        self.assertEqual(res.status_code, 404)

    def test_enrich_company_no_website_marks_status_5(self):
        mock_conn = MagicMock()
        row = {"id": 1, "company_name": "NoWeb GmbH", "web": "   "}
        status = enrich_companies.enrich_company(mock_conn, row)
        self.assertEqual(status, impressum.CompanyStatus.NO_WEBSITE)

    @patch("enrich_companies.time.sleep")
    @patch("enrich_companies._fetch_impressum_url_playwright", return_value=None)
    @patch("enrich_companies._fetch_html", return_value=("<html><body>No legal link</body></html>", "https://example.de"))
    def test_enrich_company_no_link_marks_status_1(self, _mock_fetch, _mock_pw, _mock_sleep):
        mock_conn = MagicMock()
        row = {"id": 2, "company_name": "NoLink GmbH", "web": "example.de"}
        status = enrich_companies.enrich_company(mock_conn, row)
        self.assertEqual(status, impressum.CompanyStatus.NO_IMPRESSUM_LINK_FOUND)

    @patch("enrich_companies.time.sleep")
    @patch("enrich_companies._update_company_status")
    @patch(
        "enrich_companies._fetch_html",
        side_effect=[
            ("<html><body><a href='/impressum'>Impressum</a></body></html>", "https://example.de"),
            enrich_companies.requests.HTTPError("403 Forbidden"),
        ],
    )
    def test_enrich_company_http_error_keeps_discovered_impressum_url(self, _mock_fetch, mock_update, _mock_sleep):
        mock_conn = MagicMock()
        row = {"id": 3, "company_name": "Blocked GmbH", "web": "example.de"}
        status = enrich_companies.enrich_company(mock_conn, row)
        self.assertEqual(status, impressum.CompanyStatus.ERROR)
        mock_update.assert_called_once_with(
            mock_conn,
            3,
            impressum.CompanyStatus.ERROR,
            impressum_url="https://example.de/impressum",
        )

    def test_select_companies_limit_zero_and_combined_filters(self):
        mock_conn = MagicMock()
        self.assertEqual(enrich_companies.select_companies(mock_conn, company=None, limit=0, status=None), [])

        mock_cur = MagicMock()
        mock_cur.fetchall.return_value = []
        mock_conn.cursor.return_value.__enter__.return_value = mock_cur
        enrich_companies.select_companies(mock_conn, company="ACME GmbH", limit=5, status=3)
        sql, params = mock_cur.execute.call_args[0]
        self.assertIn("company_name = %s AND status = %s", sql)
        self.assertIn("LIMIT %s", sql)
        self.assertEqual(params, ("ACME GmbH", 3, 5))


if __name__ == "__main__":
    unittest.main()
