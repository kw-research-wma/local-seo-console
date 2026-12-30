"""Smoke tests for Local SEO Console.

Run on SQLite (default, /tmp/database.db) or on PostgreSQL by exporting
DATABASE_URL, e.g. ``DATABASE_URL=postgresql://... python -m unittest discover -s tests -v``.
No database file is ever created inside the repository.
"""
import os
import unittest

from app import app, get_db, init_db, is_postgres, normalize_results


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
        self.assertTrue(response.get_json()["ok"])

    def test_index(self):
        self.assertEqual(self.client.get("/").status_code, 200)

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


if __name__ == "__main__":
    unittest.main()
