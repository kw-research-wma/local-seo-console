"""Smoke tests for Local SEO Console.

Run on SQLite (default, /tmp/database.db) or on PostgreSQL by exporting
DATABASE_URL, e.g. ``DATABASE_URL=postgresql://... python -m unittest discover -s tests -v``.
No database file is ever created inside the repository.
"""
import os
import unittest
from pathlib import Path
from unittest.mock import patch

from app import app, get_db, init_db, is_postgres, normalize_results, save_search, serpapi_search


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
        self.assertGreater(len(pdf.data), 100)

    def test_pdf_branding_repeats_and_long_rows_wrap(self):
        long_url = "https://example.com/servizi/local-seo/cesena/" + "quartiere_" * 18
        rows = [
            {"position": i, "title": f"** Attività  {i} **", "url": long_url, "snippet": "", "result_type": "Organico", "address": "", "rating": None, "reviews": None, "zone": "Centro Storico" if i % 2 else None}
            for i in range(1, 75)
        ]
        search_id = save_search("report multi pagina", "Cesena", "desktop", "standard", rows)
        pdf = self.client.get(f"/api/generate-pdf/{search_id}")
        self.assertEqual(pdf.status_code, 200)
        self.assertEqual(pdf.mimetype, "application/pdf")
        self.assertGreater(len(pdf.data), 1000)
        self.assertGreaterEqual(pdf.data.count(b"/Type /Page\n"), 2)
        self.assertGreaterEqual(pdf.data.count(b"commerciale@webmediagency.it"), 2)
        self.assertGreaterEqual(pdf.data.count(b"Web Media Agency"), 2)
        self.assertNotIn(b"NORD EST DIGITAL", pdf.data)
        self.assertIn(b"Centro Storico", pdf.data)
        self.assertIn(b"Standard", pdf.data)

    def test_pdf_works_without_logo_asset(self):
        rows = [{"position": 1, "title": "Titolo fallback", "url": "https://example.com", "snippet": "", "result_type": "Organico", "address": "", "rating": None, "reviews": None, "zone": None}]
        search_id = save_search("report senza logo", "Cesena", "desktop", "standard", rows)
        with patch("app.BASE_DIR", Path("/tmp/local-seo-logo-does-not-exist")):
            pdf = self.client.get(f"/api/generate-pdf/{search_id}")
        self.assertEqual(pdf.status_code, 200)
        self.assertEqual(pdf.mimetype, "application/pdf")
        self.assertIn(b"WEB MEDIA AGENCY", pdf.data)

    def test_local_map_variant_and_empty_local_pack_message(self):
        with patch("app.serpapi_search", return_value={
            "local_map": {"results": [{"title": "Attività da local_map", "position": 1}]},
            "organic_results": [],
        }):
            response = self.client.post("/api/search", json={"keyword": "local map", "device": "desktop"})
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual(body["local_pack"][0]["title"], "Attività da local_map")
        self.assertIsNone(body["local_pack_message"])

        with patch("app.serpapi_search", return_value={"local_results": [], "organic_results": []}):
            response = self.client.post("/api/search", json={"keyword": "local pack vuoto", "device": "desktop"})
        self.assertEqual(response.status_code, 200)
        self.assertIn("Nessun risultato", response.get_json()["local_pack_message"])

    def test_grid_keeps_partial_results_when_one_zone_is_anomalous(self):
        valid = {"local_results": [{"title": "Risultato zona"}], "organic_results": []}
        responses = [valid, [{"not": "an object"}], valid, valid]
        with patch("app.serpapi_search", side_effect=responses):
            response = self.client.post("/api/grid-search", json={"keyword": "grid parziale", "device": "desktop"})
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        body = response.get_json()
        self.assertTrue(body["ok"])
        self.assertEqual(len(body["zones"]), 4)
        self.assertIsNone(body["zones"][0]["error"])
        self.assertIn("Risposta SerpApi non valida", body["zones"][1]["error"])
        self.assertEqual(len(body["zones"][1]["results"]), 0)

    def test_history_reopens_record_and_db_errors_are_json(self):
        response = self.client.post("/api/search", json={"keyword": "reload storico", "device": "desktop"})
        search_id = response.get_json()["search_id"]
        with get_db() as conn:
            row = conn.execute("SELECT id, keyword FROM searches WHERE id = ?", (search_id,)).fetchone()
        self.assertEqual(dict(row)["keyword"], "reload storico")
        history = self.client.get("/api/history")
        self.assertTrue(any(item["id"] == search_id for item in history.get_json()["items"]))
        with patch("app.get_db", side_effect=Exception("history database unavailable")):
            failed = self.client.get("/api/history")
        self.assertEqual(failed.status_code, 500)
        self.assertEqual(failed.mimetype, "application/json")
        self.assertIn("history database unavailable", failed.get_json()["error"])

    def test_vercel_grid_timeout_is_sixty_seconds(self):
        import json
        with open("vercel.json", encoding="utf-8") as handle:
            config = json.load(handle)
        self.assertEqual(config["functions"]["app.py"]["maxDuration"], 60)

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
