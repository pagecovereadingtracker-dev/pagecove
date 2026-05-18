import os
import sqlite3
import tempfile
import requests
from bs4 import BeautifulSoup
from flask import Flask, request, jsonify
from urllib.parse import urlparse

app = Flask(__name__)

# Environment Variables Configuration
AIRTABLE_API_KEY = os.environ.get("AIRTABLE_API_KEY")
AIRTABLE_BASE_ID = os.environ.get("AIRTABLE_BASE_ID")
AIRTABLE_TABLE_NAME = "Universal Book Tracker"

HEADERS = {
    "Authorization": f"Bearer {AIRTABLE_API_KEY}",
    "Content-Type": "application/json",
}

SCRAPE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Linux; Android 13; Pixel 7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Mobile Safari/537.36"
    )}

KOBO_READ_STATUS_MAP = {
    0: "To Be Read",
    1: "Currently Reading",
    2: "Finished",
}

# ==========================================
# CORE PARSERS FOR SCRIPT A (WEB SCRAPER)
# ==========================================
def scrape_ao3(soup):
    title_tag = soup.find("h2", class_="title")
    author_tag = soup.find("a", rel="author")
    return {
        "Title": title_tag.get_text(strip=True) if title_tag else None,
        "Author/Creator": author_tag.get_text(strip=True) if author_tag else None,
        "Platform": "AO3 Fanfic",
    }

def scrape_webtoon(soup):
    title_tag = soup.find("h1", class_="subj")
    author_tag = soup.find("a", class_="author")
    return {
        "Title": title_tag.get_text(strip=True) if title_tag else None,
        "Author/Creator": author_tag.get_text(strip=True) if author_tag else None,
        "Platform": "WEBTOON",
    }

def scrape_wattpad(soup):
    title_tag = soup.find("h1")
    return {
        "Title": title_tag.get_text(strip=True) if title_tag else None,
        "Author/Creator": None,  # Requires JS render, fallback to manual entry
        "Platform": "Wattpad",
    }

DOMAIN_PARSERS = {
    "archiveofourown.org": scrape_ao3,
    "webtoons.com": scrape_webtoon,
    "wattpad.com": scrape_wattpad,
}

def detect_domain(url):
    hostname = urlparse(url).hostname or ""
    for domain, parser in DOMAIN_PARSERS.items():
        if domain in hostname:
            return parser
    return None

def scrape_url(url):
    try:
        resp = requests.get(url, headers=SCRAPE_HEADERS, timeout=10)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")
        parser = detect_domain(url)
        if not parser:
            return None, f"Unsupported domain: {urlparse(url).hostname}"
        data = parser(soup)
        missing = [k for k, v in data.items() if v is None and k != "Author/Creator"]
        if missing:
            return data, f"Partial scrape — could not extract: {missing}"
        return data, None
    except requests.RequestException as e:
        return None, f"HTTP error during scrape: {str(e)}"

def patch_airtable_record(record_id, fields):
    url = f"https://api.airtable.com/v0/{AIRTABLE_BASE_ID}/{AIRTABLE_TABLE_NAME}/{record_id}"
    payload = {"fields": fields}
    resp = requests.patch(url, json=payload, headers=HEADERS, timeout=10)
    resp.raise_for_status()
    return resp.json()

# ==========================================
# CORE PARSERS FOR SCRIPT B (KOBO PARSER)
# ==========================================
def extract_kobo_books(sqlite_path):
    conn = sqlite3.connect(sqlite_path)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    cur.execute("""
        SELECT 
            Title, 
            Attribution AS Author, 
            ReadStatus, 
            ___PercentRead AS ProgressPercent, 
            NumPages AS TotalPages
        FROM content 
        WHERE ContentType = 6 
          AND Title IS NOT NULL 
          AND Title != ''
        ORDER BY Title
    """)
    rows = cur.fetchall()
    conn.close()
    
    books = []
    for row in rows:
        read_status_int = row["ReadStatus"] or 0
        progress = row["ProgressPercent"] or 0
        if progress >= 100:
            read_status_int = 2
            
        books.append({
            "Title": row["Title"].strip(),
            "Author/Creator": (row["Author"] or "").strip() or None,
            "Platform": "Kobo",
            "Reading Status": KOBO_READ_STATUS_MAP.get(read_status_int, "Currently Reading"),
            "Current Position": int(progress),
            "Total Length": row["TotalPages"] or 0,
        })
    return books

def get_existing_records(user_email):
    url = f"https://api.airtable.com/v0/{AIRTABLE_BASE_ID}/{AIRTABLE_TABLE_NAME}"
    params = {
        "filterByFormula": f"AND({{User Email}}='{user_email}', {{Platform}}='Kobo')",
        "fields[]": ["Title", "Reading Status"],
    }
    resp = requests.get(url, headers=HEADERS, params=params, timeout=15)
    resp.raise_for_status()
    data = resp.json()
    
    existing = {}
    for rec in data.get("records", []):
        title = (rec["fields"].get("Title") or "").strip().lower()
        existing[title] = {
            "record_id": rec["id"],
            "reading_status": rec["fields"].get("Reading Status"),
        }
    return existing

def batch_upsert(user_email, books):
    existing = get_existing_records(user_email)
    to_create = []
    to_patch = []
    
    for book in books:
        key = book["Title"].lower()
        fields = {**book, "User Email": user_email}
        if key in existing:
            rec = existing[key]
            if rec["reading_status"] == "Finished" and book["Reading Status"] != "Finished":
                continue
            to_patch.append({"id": rec["record_id"], "fields": fields})
        else:
            to_create.append({"fields": fields})
            
    results = {"created": 0, "updated": 0, "errors": []}
    base_url = f"https://api.airtable.com/v0/{AIRTABLE_BASE_ID}/{AIRTABLE_TABLE_NAME}"
    
    # Airtable limits batch operations to 10 records per request
    for i in range(0, len(to_create), 10):
        chunk = to_create[i:i+10]
        resp = requests.post(base_url, json={"records": chunk}, headers=HEADERS, timeout=15)
        if resp.ok:
            results["created"] += len(resp.json().get("records", []))
        else:
            results["errors"].append(f"Create batch {i//10}: {resp.text}")
            
    for i in range(0, len(to_patch), 10):
        chunk = to_patch[i:i+10]
        resp = requests.patch(base_url, json={"records": chunk}, headers=HEADERS, timeout=15)
        if resp.ok:
            results["updated"] += len(resp.json().get("records", []))
        else:
            results["errors"].append(f"Patch batch {i//10}: {resp.text}")
            
    return results

# ==========================================
# FLASK WEBHOOK ROUTES
# ==========================================
@app.route("/import-url", methods=["POST"])
def import_url():
    body = request.get_json(force=True)
    record_id = body.get("record_id")
    import_url_value = body.get("import_url")
    user_email = body.get("user_email")
    
    if not record_id or not import_url_value or not user_email:
        return jsonify({"error": "Missing required fields: record_id, import_url, user_email"}), 400
        
    scraped_data, scrape_error = scrape_url(import_url_value)
    if scraped_data is None:
        patch_airtable_record(record_id, {
            "Notes": f"[PageCove Auto-Import Failed] {scrape_error}"
        })
        return jsonify({"error": scrape_error}), 422
        
    update_fields = {k: v for k, v in scraped_data.items() if v is not None}
    update_fields["Reading Status"] = "Currently Reading"
    if scrape_error:
        update_fields["Notes"] = f"[PageCove Import Warning] {scrape_error}"
        
    try:
        result = patch_airtable_record(record_id, update_fields)
        return jsonify({"success": True, "updated": result}), 200
    except requests.HTTPError as e:
        return jsonify({"error": f"Airtable PATCH failed: {str(e)}"}), 500

@app.route("/kobo-import", methods=["POST"])
def kobo_import():
    user_email = request.form.get("user_email")
    if not user_email:
        return jsonify({"error": "user_email is required as a form field"}), 400
    if "file" not in request.files:
        return jsonify({"error": "No file uploaded. Send the KoboReader.sqlite as multipart 'file'"}), 400
        
    uploaded_file = request.files["file"]
    if not uploaded_file.filename.endswith(".sqlite"):
        return jsonify({"error": "File must be a .sqlite file"}), 400
        
    with tempfile.NamedTemporaryFile(suffix=".sqlite", delete=False) as tmp:
        uploaded_file.save(tmp.name)
        tmp_path = tmp.name
        
    try:
        books = extract_kobo_books(tmp_path)
    except Exception as e:
        return jsonify({"error": f"Failed to parse SQLite file: {str(e)}"}), 422
    finally:
        os.unlink(tmp_path)
        
    if not books:
        return jsonify({"message": "No book records found in this Kobo database."}), 200
        
    try:
        results = batch_upsert(user_email, books)
        return jsonify({"success": True, "books_found": len(books), **results}), 200
    except requests.HTTPError as e:
        return jsonify({"error": f"Airtable API error: {str(e)}"}), 500

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8080))
    app.run(host="0.0.0.0", port=port)