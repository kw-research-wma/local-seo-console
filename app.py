import io
import os
import re
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from collections.abc import Mapping
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from xml.sax.saxutils import escape

import requests
from flask import Flask, jsonify, render_template, request, send_file
from reportlab.lib import colors
from reportlab.lib.enums import TA_LEFT, TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import (
    Image,
    KeepTogether,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)
from werkzeug.exceptions import HTTPException

BASE_DIR = Path(__file__).resolve().parent
# On serverless platforms (Vercel) only /tmp is writable, so never default to a
# path relative to the (read-only) project directory.
DATABASE_PATH = Path(os.getenv("DATABASE_PATH") or "/tmp/database.db")
# Supabase/Vercel integrations expose the connection string under several names.
DATABASE_URL = (
    os.getenv("DATABASE_URL")
    or os.getenv("POSTGRES_URL")
    or os.getenv("POSTGRES_PRISMA_URL")
    or ""
).strip()
DB_RETRY_INTERVAL = float(os.getenv("DB_RETRY_INTERVAL", "10"))
# libpq (psycopg) rejects unknown URL parameters such as "pgbouncer" from pooler URLs.
_PG_ALLOWED_PARAMS = {
    "sslmode", "connect_timeout", "application_name", "options",
    "sslrootcert", "sslcert", "sslkey", "target_session_attrs",
}
SERPAPI_KEY = os.getenv("SERPAPI_KEY", "").strip()
SERPAPI_URL = "https://serpapi.com/search.json"

app = Flask(__name__)

GRID_ZONES = [
    {"name": "Centro Storico", "lat": 44.1391, "lng": 12.2442},
    {"name": "Oltresavio", "lat": 44.1250, "lng": 12.2300},
    {"name": "Case Finali / Cervese", "lat": 44.1500, "lng": 12.2600},
    {"name": "Ponte Pietra", "lat": 44.1100, "lng": 12.2100},
]


def is_postgres():
    """True when DATABASE_URL points to a PostgreSQL database (e.g. Supabase pooler)."""
    return bool(DATABASE_URL)


def _parse_pg_url():
    """Normalize the PostgreSQL URL: postgres:// -> postgresql:// and libpq-only params."""
    parts = urlsplit(DATABASE_URL)
    scheme = "postgresql" if parts.scheme in {"postgres", "postgresql"} else parts.scheme
    query = urlencode([
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if key.lower() in _PG_ALLOWED_PARAMS
    ])
    path = parts.path if parts.path and parts.path != "/" else "/postgres"
    return urlunsplit((scheme, parts.netloc, path, query, ""))


def db_target():
    """Human readable database target that never contains credentials."""
    if is_postgres():
        parts = urlsplit(_parse_pg_url())
        return f"PostgreSQL {parts.hostname}:{parts.port or 5432}{parts.path}"
    return f"SQLite {DATABASE_PATH}"


def _mask_error(exc):
    """Strip the database password from driver error messages before logging/showing them."""
    text = str(exc)
    if is_postgres():
        password = urlsplit(_parse_pg_url()).password
        if password:
            text = text.replace(password, "***")
    return text


class DbConnection:
    """Thin adapter exposing a single API over sqlite3 and psycopg (PostgreSQL).

    Application SQL uses sqlite-style ``?`` placeholders, translated to ``%s``
    for PostgreSQL, so the same queries run on both engines. Rows support
    ``row["column"]`` on both drivers (sqlite3.Row and psycopg dict_row).
    """

    def __init__(self, raw, postgres):
        self._raw = raw
        self.is_postgres = postgres

    @staticmethod
    def _translate(sql):
        return sql.replace("?", "%s")

    def execute(self, sql, params=()):
        if self.is_postgres:
            return self._raw.cursor().execute(self._translate(sql), tuple(params))
        return self._raw.execute(sql, tuple(params))

    def executemany(self, sql, seq_of_params):
        if self.is_postgres:
            return self._raw.cursor().executemany(self._translate(sql), seq_of_params)
        return self._raw.executemany(sql, seq_of_params)

    def commit(self):
        self._raw.commit()

    def rollback(self):
        try:
            self._raw.rollback()
        except Exception:  # the connection may already be broken
            pass

    def close(self):
        try:
            self._raw.close()
        except Exception:
            pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        if exc_type is None:
            self.commit()
        else:
            self.rollback()
        self.close()
        return False


def get_db():
    """Open PostgreSQL when DATABASE_URL is set, otherwise SQLite in a writable path."""
    if is_postgres():
        try:
            import psycopg
            from psycopg.rows import dict_row
        except ImportError as exc:
            raise RuntimeError("Driver psycopg mancante: aggiungi psycopg[binary] a requirements.txt") from exc
        # prepare_threshold=None keeps the connection safe behind pgbouncer-style poolers.
        raw = psycopg.connect(
            _parse_pg_url(),
            row_factory=dict_row,
            connect_timeout=8,
            prepare_threshold=None,
        )
        return DbConnection(raw, postgres=True)
    DATABASE_PATH.parent.mkdir(parents=True, exist_ok=True)
    raw = sqlite3.connect(DATABASE_PATH, timeout=10)
    raw.row_factory = sqlite3.Row
    raw.execute("PRAGMA foreign_keys = ON")
    return DbConnection(raw, postgres=False)


def schema_statements():
    id_column = "SERIAL PRIMARY KEY" if is_postgres() else "INTEGER PRIMARY KEY AUTOINCREMENT"
    return [
        f"""
        CREATE TABLE IF NOT EXISTS searches (
            id {id_column},
            keyword TEXT NOT NULL,
            location TEXT NOT NULL,
            device TEXT NOT NULL,
            search_type TEXT NOT NULL DEFAULT 'standard',
            created_at TEXT NOT NULL
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS results (
            id {id_column},
            search_id INTEGER NOT NULL REFERENCES searches(id) ON DELETE CASCADE,
            position INTEGER,
            title TEXT,
            url TEXT,
            snippet TEXT,
            result_type TEXT NOT NULL,
            address TEXT,
            rating REAL,
            reviews INTEGER,
            zone TEXT
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_results_search_id ON results(search_id)",
    ]


_db_lock = threading.Lock()
_db_ready = False
_db_last_attempt = 0.0
_db_last_error = None


def init_db(force=False):
    """Create tables if missing. Never raises: a cold-start DB outage is logged and retried later."""
    global _db_ready, _db_last_attempt, _db_last_error
    with _db_lock:
        if _db_ready and not force:
            return True
        _db_last_attempt = time.monotonic()
        try:
            with get_db() as conn:
                for statement in schema_statements():
                    conn.execute(statement)
        except Exception as exc:  # keep the Flask import alive even if the DB is down
            _db_ready = False
            _db_last_error = _mask_error(exc)
            app.logger.error(
                "Database non raggiungibile (%s): %s. Nuovo tentativo alla prossima richiesta.",
                db_target(), _db_last_error,
            )
            return False
        _db_ready = True
        _db_last_error = None
        app.logger.info("Database pronto: %s", db_target())
        return True


def ensure_db_ready():
    """Retry initialization on demand, throttled by DB_RETRY_INTERVAL seconds."""
    if _db_ready:
        return True
    if time.monotonic() - _db_last_attempt < DB_RETRY_INTERVAL:
        return False
    return init_db()


@app.before_request
def _ensure_database():
    """Retry the DB connection on incoming requests and fail gracefully with HTTP 503."""
    if _db_ready or ensure_db_ready():
        return None
    message = f"Database temporaneamente non disponibile ({db_target()})."
    detail = _db_last_error or "errore sconosciuto"
    if request.path.startswith("/api/"):
        return jsonify({"ok": False, "error": message, "detail": detail, "db_ready": False}), 503
    return render_template(
        "error.html",
        message=message,
        detail=detail,
        db_target=db_target(),
    ), 503


def now_iso():
    return datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S")


def serpapi_search(params):
    """Call SerpApi, or return deterministic demo data when no key is configured."""
    if not SERPAPI_KEY:
        return demo_serp_data(params)
    query = {"engine": "google", "api_key": SERPAPI_KEY, "google_domain": "google.it", "hl": "it"}
    query.update(params)
    try:
        response = requests.get(SERPAPI_URL, params=query, timeout=25)
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, Mapping):
            raise RuntimeError(
                f"SerpApi ha restituito un formato inatteso ({type(payload).__name__}); atteso un oggetto JSON."
            )
        if payload.get("error"):
            error = payload["error"]
            raise RuntimeError(error if isinstance(error, str) else f"Errore SerpApi: {error}")
        return payload
    except (requests.RequestException, ValueError) as exc:
        raise RuntimeError(f"SerpApi non raggiungibile: {exc}") from exc


def demo_serp_data(params):
    keyword = params.get("q", "attività locale")
    location = params.get("location", "Cesena, Emilia-Romagna, Italy")
    seed = [
        ("Studio Digitale Cesena", "https://example.com/studio-digitale-cesena", "Agenzia web e marketing digitale per imprese di Cesena."),
        ("Romagna Web Lab", "https://example.com/romagna-web-lab", "Strategie SEO locali, siti web e campagne per attività locali."),
        ("Impresa Online Cesena", "https://example.com/impresa-online", "Soluzioni digitali, branding e posizionamento su Google."),
        ("Cesenatico Marketing", "https://example.com/cesenatico-marketing", "Consulenza marketing e comunicazione per aziende romagnole."),
        ("Web Design Emilia-Romagna", "https://example.com/web-design-emilia", "Progettazione di esperienze digitali e siti performanti."),
    ]
    local = [
        {"position": 1, "title": "Studio Digitale Cesena", "address": "Via Cesare Battisti, 12, Cesena FC", "rating": 4.9, "reviews": 38, "link": "https://example.com/studio-digitale-cesena"},
        {"position": 2, "title": "Romagna Web Lab", "address": "Corso Sozzi, 44, Cesena FC", "rating": 4.7, "reviews": 24, "link": "https://example.com/romagna-web-lab"},
        {"position": 3, "title": "Impresa Online Cesena", "address": "Via Cervese, 90, Cesena FC", "rating": 4.6, "reviews": 17, "link": "https://example.com/impresa-online"},
    ]
    return {
        "search_parameters": {"q": keyword, "location": location},
        "local_results": local,
        "organic_results": [
            {"position": i + 1, "title": title, "link": link, "snippet": snippet}
            for i, (title, link, snippet) in enumerate(seed)
        ],
        "_demo": True,
    }


def normalize_results(payload, zone=None):
    if not isinstance(payload, Mapping):
        raise RuntimeError(
            f"Risposta SerpApi non valida ({type(payload).__name__}); atteso un oggetto JSON."
        )
    rows = []
    local_results = extract_local_results(payload)
    if isinstance(local_results, dict):
        local_results = list(local_results.values())
    if not isinstance(local_results, list):
        local_results = []
    organic_results = payload.get("organic_results") or []
    if not isinstance(organic_results, list):
        organic_results = []

    def safe_position(item, fallback):
        try:
            value = int(item.get("position"))
            return value if value > 0 else fallback
        except (TypeError, ValueError):
            return fallback

    for index, item in enumerate((item for item in local_results if isinstance(item, Mapping)) , start=1):
        rows.append({
            "position": safe_position(item, index),
            "title": item.get("title", "Senza titolo"),
            "url": item.get("link") or item.get("website"),
            "snippet": item.get("description", ""),
            "result_type": "Local Pack",
            "address": item.get("address", ""),
            "rating": item.get("rating"),
            "reviews": item.get("reviews"),
            "zone": zone,
        })
    for index, item in enumerate((item for item in organic_results if isinstance(item, Mapping)), start=1):
        rows.append({
            "position": safe_position(item, index),
            "title": item.get("title", "Senza titolo"),
            "url": item.get("link", ""),
            "snippet": item.get("snippet", ""),
            "result_type": "Organico",
            "address": "",
            "rating": None,
            "reviews": None,
            "zone": zone,
        })
    return rows


def extract_local_results(payload):
    """Extract Local Pack entries across SerpApi response variants without list.get()."""
    if not isinstance(payload, Mapping):
        return []
    for key in ("local_results", "place_results", "local_pack", "maps_results", "local_map"):
        candidate = payload.get(key)
        if not candidate:
            continue
        if isinstance(candidate, Mapping):
            nested = candidate.get("results") or candidate.get("places") or candidate.get("local_results")
            if nested is not None:
                candidate = nested
        if isinstance(candidate, list):
            return candidate
    return []


def local_pack_message(results):
    return None if results else "Nessun risultato nel Local Pack per questa posizione."


def save_search(keyword, location, device, search_type, result_rows):
    insert_sql = (
        "INSERT INTO searches (keyword, location, device, search_type, created_at) "
        "VALUES (?, ?, ?, ?, ?)"
    )
    params = (keyword, location, device, search_type, now_iso())
    with get_db() as conn:
        if is_postgres():
            # psycopg's cursor.lastrowid is not portable: ask PostgreSQL explicitly.
            search_id = conn.execute(insert_sql + " RETURNING id", params).fetchone()["id"]
        else:
            search_id = conn.execute(insert_sql, params).lastrowid
        conn.executemany(
            """INSERT INTO results
            (search_id, position, title, url, snippet, result_type, address, rating, reviews, zone)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                (search_id, r.get("position"), r.get("title"), r.get("url"), r.get("snippet"), r.get("result_type"), r.get("address"), r.get("rating"), r.get("reviews"), r.get("zone"))
                for r in result_rows
            ],
        )
    return search_id


def api_error(message, status=400):
    return jsonify({"ok": False, "error": message}), status


def api_exception_message(exc):
    """Return a useful, credential-safe API error string for logs and JSON clients."""
    if isinstance(exc, RuntimeError):
        return str(exc)
    return _mask_error(exc)


@app.errorhandler(HTTPException)
def handle_http_exception(exc):
    """Never return an HTML error page from an API route."""
    if request.path.startswith("/api/"):
        return api_error(exc.description or "Richiesta non valida.", exc.code or 500)
    return exc


@app.errorhandler(Exception)
def handle_unexpected_exception(exc):
    """Convert unexpected API failures (including driver errors) to valid JSON."""
    app.logger.exception("Errore non gestito su %s: %s", request.path, _mask_error(exc))
    if request.path.startswith("/api/"):
        return api_error(f"Errore interno del servizio: {api_exception_message(exc)}", 500)
    return render_template(
        "error.html",
        message="Errore interno del servizio.",
        detail=api_exception_message(exc),
        db_target=db_target(),
    ), 500


@app.get("/")
def index():
    return render_template("index.html", serpapi_configured=bool(SERPAPI_KEY), zones=GRID_ZONES)


@app.get("/api/health")
def api_health():
    """Diagnostics for Vercel/serverless cold starts: which DB is used and whether it is reachable."""
    ready = _db_ready or ensure_db_ready()
    return jsonify({
        "ok": ready,
        "database": db_target(),
        "driver": "psycopg" if is_postgres() else "sqlite3",
        "serpapi_configured": bool(SERPAPI_KEY),
        "error": None if ready else _db_last_error,
    }), (200 if ready else 503)


@app.post("/api/search")
def api_search():
    body = request.get_json(silent=True) or request.form
    if not isinstance(body, Mapping):
        return api_error("Il corpo della richiesta deve essere un oggetto JSON.")
    keyword = (body.get("keyword") or "").strip()
    location = (body.get("location") or "Cesena, Emilia-Romagna, Italy").strip()
    device = (body.get("device") or "desktop").lower()
    if not keyword:
        return api_error("Inserisci una keyword.")
    if device not in {"desktop", "mobile"}:
        return api_error("Device non valido.")
    try:
        payload = serpapi_search({"q": keyword, "location": location, "device": device})
        rows = normalize_results(payload)
        search_id = save_search(keyword, location, device, "standard", rows)
        local_pack = [r for r in rows if r["result_type"] == "Local Pack"]
        return jsonify({"ok": True, "search_id": search_id, "demo": payload.get("_demo", False), "local_pack": local_pack, "local_pack_message": local_pack_message(local_pack), "organic": [r for r in rows if r["result_type"] == "Organico"]})
    except Exception as exc:
        return api_error(api_exception_message(exc), 502 if isinstance(exc, RuntimeError) else 500)


@app.post("/api/grid-search")
def api_grid_search():
    body = request.get_json(silent=True) or request.form
    if not isinstance(body, Mapping):
        return api_error("Il corpo della richiesta deve essere un oggetto JSON.")
    keyword = (body.get("keyword") or "").strip()
    device = (body.get("device") or "desktop").lower()
    if not keyword:
        return api_error("Inserisci la keyword o il nome dell'attività da monitorare.")
    if device not in {"desktop", "mobile"}:
        return api_error("Device non valido.")
    all_rows, zones = [], []
    try:
        for zone in GRID_ZONES:
            rows = []
            try:
                payload = serpapi_search({"q": keyword, "location": "Cesena, Emilia-Romagna, Italy", "ll": f"@{zone['lat']},{zone['lng']},14z", "device": device})
                rows = normalize_results(payload, zone["name"])
                local = [r for r in rows if r["result_type"] == "Local Pack"]
                zones.append({"name": zone["name"], "lat": zone["lat"], "lng": zone["lng"], "results": local, "demo": payload.get("_demo", False), "error": None, "message": local_pack_message(local)})
            except Exception as exc:
                app.logger.warning("Grid: zona %s non disponibile: %s", zone["name"], api_exception_message(exc))
                local = []
                zones.append({"name": zone["name"], "lat": zone["lat"], "lng": zone["lng"], "results": [], "demo": False, "error": api_exception_message(exc), "message": "Zona non disponibile: riprova o verifica SerpApi."})
            all_rows.extend(rows)
        search_id = save_search(keyword, "Grid Cesena", device, "grid", all_rows)
        return jsonify({"ok": True, "search_id": search_id, "zones": zones, "demo": any(z["demo"] for z in zones)})
    except Exception as exc:
        return api_error(api_exception_message(exc), 502 if isinstance(exc, RuntimeError) else 500)


@app.get("/api/history")
def api_history():
    with get_db() as conn:
        searches = conn.execute(
            "SELECT s.*, COUNT(r.id) AS result_count FROM searches s LEFT JOIN results r ON r.search_id = s.id GROUP BY s.id ORDER BY s.id DESC LIMIT 100"
        ).fetchall()
    return jsonify({"ok": True, "items": [dict(row) for row in searches]})


def clean_pdf_text(value, fallback):
    """Normalize stored titles/URLs before putting them into ReportLab paragraphs."""
    text = re.sub(r"\*+", "", str(value or ""))
    text = re.sub(r"\s+", " ", text).strip()
    return text or fallback


def format_pdf_url(value, max_length=180, line_length=58):
    """Escape and wrap a URL at punctuation without emitting visible artifacts."""
    text = clean_pdf_text(value, "—")[:max_length]
    chunks = []
    current = ""
    for part in re.split(r"(?<=[/:?&=#._-])", text):
        if current and len(current) + len(part) > line_length:
            chunks.append(current)
            current = ""
        current += part
    if current:
        chunks.append(current)
    return "<br/>".join(escape(chunk) for chunk in chunks)


def draw_pdf_header(canvas, doc):
    """Draw the branded header on every PDF page, including pages created by splits."""
    canvas.saveState()
    page_width, page_height = A4
    left = 16 * mm
    right = page_width - 16 * mm
    logo_path = BASE_DIR / "static" / "images" / "logo.png"
    if logo_path.exists():
        canvas.drawImage(
            str(logo_path), left, page_height - 22 * mm,
            width=44 * mm, height=14.67 * mm,
            preserveAspectRatio=True, mask="auto",
        )
    else:
        canvas.setFont("Helvetica-Bold", 11)
        canvas.setFillColor(colors.HexColor("#ec1660"))
        canvas.drawString(left, page_height - 13 * mm, "WEB MEDIA AGENCY")
        canvas.setFillColor(colors.black)
    canvas.setFillColor(colors.HexColor("#102a43"))
    canvas.setFont("Helvetica-Bold", 9)
    canvas.drawRightString(right, page_height - 9 * mm, "Web Media Agency")
    canvas.setFont("Helvetica", 8)
    canvas.drawRightString(right, page_height - 13 * mm, "Via Acquario, 117")
    canvas.drawRightString(right, page_height - 17 * mm, "47923 Rimini")
    canvas.drawRightString(right, page_height - 21 * mm, "commerciale@webmediagency.it")
    canvas.setStrokeColor(colors.HexColor("#cbd5e1"))
    canvas.setLineWidth(0.7)
    canvas.line(left, page_height - 25 * mm, right, page_height - 25 * mm)
    canvas.restoreState()


@app.get("/api/generate-pdf/<int:search_id>")
def generate_pdf(search_id):
    with get_db() as conn:
        search = conn.execute("SELECT * FROM searches WHERE id = ?", (search_id,)).fetchone()
        results = conn.execute("SELECT * FROM results WHERE search_id = ? ORDER BY zone, result_type, position", (search_id,)).fetchall()
    if not search:
        return api_error("Ricerca non trovata.", 404)

    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer, pagesize=A4, rightMargin=16 * mm, leftMargin=16 * mm,
        topMargin=30 * mm, bottomMargin=14 * mm,
        title=f"Report SEO - {search['keyword']}", pageCompression=0,
    )
    styles = getSampleStyleSheet()
    styles.add(ParagraphStyle(name="Small", parent=styles["Normal"], fontSize=8.5, leading=11, textColor=colors.HexColor("#475569")))
    styles.add(ParagraphStyle(name="BodyBlue", parent=styles["Normal"], fontSize=9, leading=12, textColor=colors.HexColor("#0f172a")))
    styles.add(ParagraphStyle(name="RightSmall", parent=styles["Small"], alignment=TA_RIGHT, leading=12))
    story = []

    story.append(Paragraph("Report di monitoraggio Local SEO", styles["Title"]))
    story.append(Paragraph(f"Generato il {escape(str(search['created_at']))}", styles["Small"]))
    story.append(Spacer(1, 5 * mm))
    meta = Table([
        [Paragraph("<b>Keyword</b>", styles["Small"]), Paragraph(escape(str(search["keyword"])), styles["BodyBlue"]), Paragraph("<b>Località</b>", styles["Small"]), Paragraph(escape(str(search["location"])), styles["BodyBlue"])],
        [Paragraph("<b>Device</b>", styles["Small"]), Paragraph(escape(str(search["device"]).title()), styles["BodyBlue"]), Paragraph("<b>Tipo</b>", styles["Small"]), Paragraph(escape(str(search["search_type"]).title()), styles["BodyBlue"])],
    ], colWidths=[25 * mm, 61 * mm, 25 * mm, 63 * mm])
    meta.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#f8fafc")), ("BOX", (0, 0), (-1, -1), .5, colors.HexColor("#cbd5e1")), ("INNERGRID", (0, 0), (-1, -1), .25, colors.HexColor("#e2e8f0")), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("TOPPADDING", (0, 0), (-1, -1), 7), ("BOTTOMPADDING", (0, 0), (-1, -1), 7)]))
    story.extend([meta, Spacer(1, 7 * mm)])

    data = [["Pos.", "Titolo / URL", "Tipo", "Zona / Griglia"]]
    for row in results:
        title_text = clean_pdf_text(row["title"], "Senza titolo")
        url_text = clean_pdf_text(row["url"], "—")
        url_html = format_pdf_url(url_text)
        title = f"<b>{escape(title_text)}</b><br/><font size='7' color='#64748b'>{url_html}</font>"
        zone = clean_pdf_text(row["zone"], "Standard")
        result_type = clean_pdf_text(row["result_type"], "Risultato")
        data.append([str(row["position"] or "—"), Paragraph(title, styles["Small"]), escape(result_type), escape(zone)])
    table = Table(
        data, colWidths=[14 * mm, 91 * mm, 30 * mm, 39 * mm],
        repeatRows=1, splitByRow=1, splitInRow=0,
    )
    table.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#0f766e")), ("TEXTCOLOR", (0, 0), (-1, 0), colors.white), ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"), ("FONTSIZE", (0, 0), (-1, 0), 8), ("GRID", (0, 0), (-1, -1), .35, colors.HexColor("#cbd5e1")), ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f8fafc")]), ("VALIGN", (0, 0), (-1, -1), "TOP"), ("FONTSIZE", (0, 1), (-1, -1), 8), ("TOPPADDING", (0, 0), (-1, -1), 6), ("BOTTOMPADDING", (0, 0), (-1, -1), 6)]))
    story.append(KeepTogether([Paragraph("Risultati di ranking", styles["Heading2"]), table]))
    doc.build(story, onFirstPage=draw_pdf_header, onLaterPages=draw_pdf_header)
    buffer.seek(0)
    filename = f"report-seo-{search_id}-{search['keyword'].replace(' ', '-')[:35]}.pdf"
    return send_file(buffer, as_attachment=True, download_name=filename, mimetype="application/pdf")


init_db()

if __name__ == "__main__":
    app.run(host=os.getenv("FLASK_HOST", "127.0.0.1"), port=int(os.getenv("PORT", "5000")), debug=os.getenv("FLASK_DEBUG", "0") == "1")
