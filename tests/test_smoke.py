"""Smoke tests for Local SEO Console.

Run on SQLite (default, /tmp/database.db) or on PostgreSQL by exporting
DATABASE_URL, e.g. ``DATABASE_URL=postgresql://... python -m unittest discover -s tests -v``.
No database file is ever created inside the repository.
"""
import os
import unittest
from unittest.mock import patch

from app import app, get_db, init_db, is_postgres, normalize_results, serpapi_search


class SmokeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        assert init_db(force=True), "Database unavailable for tests"
        with get_db() as conn:
            conn.execute("DELETE FROM results")
            conn.execute("DELETE FROM searches")

    def setUp(self):
        self.client = app.test_client()

    def test_driver_matches_environment(self):
        self.assertEqual(is_postgres(), bool(os.getenv("DATABASE_URL") or os.getenv("POSTGRES_URL") or os.getenv("POSTGRES_PRISMA_URL")))

    def test_health(self):
        response = self.client.get("/api/health")
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertTrue(body["ok"])
        self.assertIn(body["driver"], {"psycopg", "sqlite3"})
        self.assertEqual(body["driver"], "psycopg" if is_postgres() else "sqlite3")

    def test_serp_validation_error_is_json(self):
        response = self.client.post("/api/search", json={"keyword": "", "device": "desktop"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.mimetype, "application/json")
        self.assertIn("error", response.get_json())

    def test_serp_runtime_error_is_json(self):
        with patch("app.serpapi_search", side_effect=RuntimeError("SerpApi non raggiungibile")):
            response = self.client.post("/api/search", json={"keyword": "errore api", "device": "desktop"})
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.mimetype, "application/json")
        self.assertIn("SerpApi", response.get_json()["error"])

    def test_serp_list_payload_is_json_error(self):
        with patch("app.serpapi_search", return_value=[{"title": "not an object payload"}]) :
            response = self.client.post("/api/search", json={"keyword": "payload lista", "device": "desktop"})
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.mimetype, "application/json")
        self.assertIn("Risposta SerpApi non valida", response.get_json()["error"])

    def test_serp_list_request_body_is_json_400(self):
        response = self.client.post("/api/search", json=["keyword", "desktop"])
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.mimetype, "application/json")
        self.assertIn("oggetto JSON", response.get_json()["error"])

    def test_serp_database_error_is_json(self):
        with patch("app.save_search", side_effect=Exception("database write failed")):
            response = self.client.post("/api/search", json={"keyword": "errore db", "device": "desktop"})
        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.mimetype, "application/json")
        self.assertIn("database write failed", response.get_json()["error"])

    def test_index(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn('id="db-status"', html)
        self.assertIn("loadDatabaseStatus", html)

    def test_search_with_xml_special_characters(self):
        response = self.client.post("/api/search", json={
            "keyword": "caffè & <test> > ok",
            "location": "Cesena & <FC>",
            "device": "desktop",
        })
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        body = response.get_json()
        self.assertTrue(body["ok"])
        self.assertEqual(len(body["local_pack"]), 3)
        self.assertEqual(len(body["organic"]), 5)

        pdf = self.client.get(f"/api/generate-pdf/{body['search_id']}")
        self.assertEqual(pdf.status_code, 200)
        self.assertEqual(pdf.mimetype, "application/pdf")
        self.assertTrue(pdf.data.startswith(b"%PDF"))

    def test_grid_search_four_zones(self):
        response = self.client.post("/api/grid-search", json={"keyword": "dentista <cesena>", "device": "mobile"})
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        body = response.get_json()
        self.assertTrue(body["ok"])
        self.assertEqual(len(body["zones"]), 4)
        pdf = self.client.get(f"/api/generate-pdf/{body['search_id']}")
        self.assertEqual(pdf.status_code, 200)

    def test_history(self):
        self.client.post("/api/search", json={"keyword": "gelateria cesena", "device": "desktop"})
        response = self.client.get("/api/history")
        self.assertEqual(response.status_code, 200)
        items = response.get_json()["items"]
        self.assertGreaterEqual(len(items), 1)
        self.assertIn("result_count", items[0])

    def test_missing_pdf_returns_404(self):
        self.assertEqual(self.client.get("/api/generate-pdf/999999").status_code, 404)

    def test_normalize_position_fallbacks(self):
        rows = normalize_results({
            "place_results": [{"title": "A", "position": "bad"}, {"title": "B"}],
            "organic_results": [{"title": "C", "position": None}, {"title": "D", "position": "7"}],
        })
        self.assertEqual([r["position"] for r in rows], [1, 2, 1, 7])

    def test_normalize_skips_list_items_and_non_list_sections(self):
        rows = normalize_results({
            "local_results": [{"title": "valid"}, ["invalid item"]],
            "organic_results": "invalid section",
        })
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["title"], "valid")

    def test_serpapi_rejects_top_level_list_response(self):
        response = type("Response", (), {
            "raise_for_status": lambda self: None,
            "json": lambda self: [{"error": "list"}],
        })()
        with patch("app.SERPAPI_KEY", "test-key"), patch("app.requests.get", return_value=response):
            with self.assertRaisesRegex(RuntimeError, "formato inatteso"):
                serpapi_search({"q": "lista"})


if __name__ == "__main__":
    unittest.main()
