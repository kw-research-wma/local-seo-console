"""Cold-start resilience: importing app.py must never crash when the database is down.

The unreachable PostgreSQL URL is used in a subprocess so the main test process
is not affected. The app must import fine, answer with HTTP 503 (JSON for /api,
HTML page for /) and log a clear error without leaking the password.
"""
import os
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

SCRIPT = """
import app
client = app.app.test_client()
history = client.get('/api/history')
home = client.get('/')
print('history', history.status_code, history.get_json()['ok'])
print('home', home.status_code)
print('leak', 'supersecret' in (history.get_data(as_text=True) + home.get_data(as_text=True)))
"""


class ColdStartTest(unittest.TestCase):
    def test_import_survives_unreachable_database(self):
        env = os.environ.copy()
        env["DATABASE_URL"] = "postgresql://nouser:supersecret@127.0.0.1:1/nodb?sslmode=disable&pgbouncer=true"
        result = subprocess.run(
            [sys.executable, "-c", SCRIPT],
            cwd=ROOT, env=env, capture_output=True, text=True, timeout=120,
        )
        self.assertEqual(result.returncode, 0, f"import crashed:\n{result.stderr}")
        self.assertIn("history 503 False", result.stdout)
        self.assertIn("home 503", result.stdout)
        self.assertIn("leak False", result.stdout)
        self.assertIn("Database non raggiungibile", result.stderr)


if __name__ == "__main__":
    unittest.main()
