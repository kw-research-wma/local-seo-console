import io
import os
import sqlite3
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path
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

BASE_DIR = Path(__file__).resolve().parent
DATABASE_PATH = Path(os.getenv("DATABASE_PATH", BASE_DIR / "database.db"))
SERPAPI_KEY = os.getenv("SERPAPI_KEY", "").strip()
SERPAPI_URL = "https://serpapi.com/search.json"

app = Flask(__name__)
app.config["JSON_SORT_KEYS"] = False

GRID_ZONES = [
    {"name": "Centro Storico", "lat": 44.1391, "lng": 12.2442},
    {"name": "Oltresavio", "lat": 44.1250, "lng": 12.2300},
    {"name": "Case Finali / Cervese", "lat": 44.1500, "lng": 12.2600},
    {"name": "Ponte Pietra", "lat": 44.1100, "lng": 12.2100},
]


def get_db():
    conn = sqlite3.connect(DATABASE_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db():
    DATABASE_PATH.parent.mkdir(parents=True, exist_ok=True)
    with get_db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS searches (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                keyword TEXT NOT NULL,
                location TEXT NOT NULL,
                device TEXT NOT NULL,
                search_type TEXT NOT NULL DEFAULT 'standard',
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS results (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                search_id INTEGER NOT NULL,
                position INTEGER,
                title TEXT,
                url TEXT,
                snippet TEXT,
                result_type TEXT NOT NULL,
                address TEXT,
                rating REAL,
                reviews INTEGER,
                zone TEXT,
                FOREIGN KEY(search_id) REFERENCES searches(id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS idx_results_search_id ON results(search_id);
            """
        )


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
        if payload.get("error"):
            raise RuntimeError(payload["error"])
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
    rows = []
    local_results = payload.get("local_results") or payload.get("place_results") or []
    if isinstance(local_results, dict):
        local_results = list(local_results.values())
    organic_results = payload.get("organic_results") or []

    def safe_position(item, fallback):
        try:
            value = int(item.get("position"))
            return value if value > 0 else fallback
        except (TypeError, ValueError):
            return fallback

    for index, item in enumerate(local_results[:3], start=1):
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
    for index, item in enumerate(organic_results[:10], start=1):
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


def save_search(keyword, location, device, search_type, result_rows):
    with get_db() as conn:
        cur = conn.execute(
            "INSERT INTO searches (keyword, location, device, search_type, created_at) VALUES (?, ?, ?, ?, ?)",
            (keyword, location, device, search_type, now_iso()),
        )
        search_id = cur.lastrowid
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


@app.get("/")
def index():
    return render_template("index.html", serpapi_configured=bool(SERPAPI_KEY), zones=GRID_ZONES)


@app.post("/api/search")
def api_search():
    body = request.get_json(silent=True) or request.form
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
        return jsonify({"ok": True, "search_id": search_id, "demo": payload.get("_demo", False), "local_pack": [r for r in rows if r["result_type"] == "Local Pack"], "organic": [r for r in rows if r["result_type"] == "Organico"]})
    except RuntimeError as exc:
        return api_error(str(exc), 502)


@app.post("/api/grid-search")
def api_grid_search():
    body = request.get_json(silent=True) or request.form
    keyword = (body.get("keyword") or "").strip()
    device = (body.get("device") or "desktop").lower()
    if not keyword:
        return api_error("Inserisci la keyword o il nome dell'attività da monitorare.")
    if device not in {"desktop", "mobile"}:
        return api_error("Device non valido.")
    all_rows, zones = [], []
    try:
        for zone in GRID_ZONES:
            payload = serpapi_search({"q": keyword, "location": "Cesena, Emilia-Romagna, Italy", "ll": f"@{zone['lat']},{zone['lng']},14z", "device": device})
            rows = normalize_results(payload, zone["name"])
            local = [r for r in rows if r["result_type"] == "Local Pack"]
            zones.append({"name": zone["name"], "lat": zone["lat"], "lng": zone["lng"], "results": local, "demo": payload.get("_demo", False)})
            all_rows.extend(rows)
        search_id = save_search(keyword, "Grid Cesena", device, "grid", all_rows)
        return jsonify({"ok": True, "search_id": search_id, "zones": zones, "demo": any(z["demo"] for z in zones)})
    except RuntimeError as exc:
        return api_error(str(exc), 502)


@app.get("/api/history")
def api_history():
    with get_db() as conn:
        searches = conn.execute(
            "SELECT s.*, COUNT(r.id) AS result_count FROM searches s LEFT JOIN results r ON r.search_id = s.id GROUP BY s.id ORDER BY s.id DESC LIMIT 100"
        ).fetchall()
    return jsonify({"ok": True, "items": [dict(row) for row in searches]})


@app.get("/api/generate-pdf/<int:search_id>")
def generate_pdf(search_id):
    with get_db() as conn:
        search = conn.execute("SELECT * FROM searches WHERE id = ?", (search_id,)).fetchone()
        results = conn.execute("SELECT * FROM results WHERE search_id = ? ORDER BY zone, result_type, position", (search_id,)).fetchall()
    if not search:
        return api_error("Ricerca non trovata.", 404)

    buffer = io.BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=A4, rightMargin=16 * mm, leftMargin=16 * mm, topMargin=14 * mm, bottomMargin=14 * mm, title=f"Report SEO - {search['keyword']}")
    styles = getSampleStyleSheet()
    styles.add(ParagraphStyle(name="Small", parent=styles["Normal"], fontSize=8.5, leading=11, textColor=colors.HexColor("#475569")))
    styles.add(ParagraphStyle(name="BodyBlue", parent=styles["Normal"], fontSize=9, leading=12, textColor=colors.HexColor("#0f172a")))
    styles.add(ParagraphStyle(name="RightSmall", parent=styles["Small"], alignment=TA_RIGHT, leading=12))
    story = []

    logo_path = BASE_DIR / "static" / "images" / "logo.png"
    if logo_path.exists():
        logo = Image(str(logo_path), width=34 * mm, height=14 * mm, kind="proportional")
    else:
        logo = Paragraph("<b>NORD EST DIGITAL</b><br/><font color='#64748b'>LOCAL SEO CONSOLE</font>", styles["BodyBlue"])
    agency = Paragraph("<b>Nord Est Digital</b><br/>Via Cervese 88, Cesena (FC)<br/>hello@nordest.digital · nordest.digital", styles["RightSmall"])
    header = Table([[logo, agency]], colWidths=[78 * mm, 96 * mm])
    header.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("LINEBELOW", (0, 0), (-1, -1), 1, colors.HexColor("#cbd5e1")), ("BOTTOMPADDING", (0, 0), (-1, -1), 9)]))
    story.extend([header, Spacer(1, 8 * mm)])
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
        url = row["url"] or "—"
        title = f"<b>{escape(str(row['title'] or 'Senza titolo'))}</b><br/><font size='7' color='#64748b'>{escape(str(url[:85]))}</font>"
        data.append([str(row["position"] or "—"), Paragraph(title, styles["Small"]), escape(str(row["result_type"])), escape(str(row["zone"] or "—"))])
    table = Table(data, colWidths=[14 * mm, 91 * mm, 30 * mm, 39 * mm], repeatRows=1)
    table.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#0f766e")), ("TEXTCOLOR", (0, 0), (-1, 0), colors.white), ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"), ("FONTSIZE", (0, 0), (-1, 0), 8), ("GRID", (0, 0), (-1, -1), .35, colors.HexColor("#cbd5e1")), ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f8fafc")]), ("VALIGN", (0, 0), (-1, -1), "TOP"), ("FONTSIZE", (0, 1), (-1, -1), 8), ("TOPPADDING", (0, 0), (-1, -1), 6), ("BOTTOMPADDING", (0, 0), (-1, -1), 6)]))
    story.extend([Paragraph("Risultati di ranking", styles["Heading2"]), table])
    doc.build(story)
    buffer.seek(0)
    filename = f"report-seo-{search_id}-{search['keyword'].replace(' ', '-')[:35]}.pdf"
    return send_file(buffer, as_attachment=True, download_name=filename, mimetype="application/pdf")


init_db()

if __name__ == "__main__":
    app.run(host=os.getenv("FLASK_HOST", "127.0.0.1"), port=int(os.getenv("PORT", "5000")), debug=os.getenv("FLASK_DEBUG", "0") == "1")
