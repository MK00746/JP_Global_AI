# updated_app_py.py - JP Global InsectDetect with Professional Sidebar Navigation
import os, base64, uuid, json, hashlib, hmac, secrets, requests
from urllib.parse import quote
from datetime import datetime, timedelta
from pathlib import Path
from flask import Flask, request, redirect, url_for, render_template_string, session, flash, send_from_directory, jsonify
import pandas as pd
from werkzeug.security import generate_password_hash, check_password_hash
from flask import abort

# Server-only Supabase access; supports the new opaque secret keys.
SUPABASE_URL = os.environ["SUPABASE_URL"].rstrip("/")
SUPABASE_KEY = os.environ["SUPABASE_KEY"]
if not SUPABASE_KEY.startswith("sb_secret_"):
    raise RuntimeError("A Supabase secret API key is required")

class DatabaseError(Exception):
    def __init__(self, status):
        self.status = status
        super().__init__(f"Database operation failed (HTTP {status})")

def cloud_request(method, path, **kwargs):
    headers = {"apikey": SUPABASE_KEY}
    headers.update(kwargs.pop("headers", {}))
    response = requests.request(method, SUPABASE_URL + path,
                                headers=headers, timeout=(5, 30),
                                allow_redirects=False, **kwargs)
    if not 200 <= response.status_code < 300:
        raise DatabaseError(response.status_code)
    return response.json() if response.content else None

def rows(table, **filters):
    return cloud_request("GET", "/rest/v1/" + table, params=filters) or []

def insert(table, data):
    return cloud_request("POST", "/rest/v1/" + table, json=data,
                         headers={"Prefer": "return=representation"})

def update(table, data, **filters):
    return cloud_request("PATCH", "/rest/v1/" + table, params=filters,
                         json=data, headers={"Prefer": "return=representation"})

# App Configuration
APP_ROOT = Path(__file__).parent
UPLOAD_FOLDER = APP_ROOT / "uploads"
UPLOAD_FOLDER.mkdir(parents=True, exist_ok=True)

app = Flask(__name__)
app.secret_key = os.environ["FLASK_SECRET_KEY"]
if len(app.secret_key) < 32:
    raise RuntimeError("FLASK_SECRET_KEY is too short")
app.config.update(SESSION_COOKIE_NAME="jpglobal_pest_session_v1",
                  SESSION_COOKIE_SECURE=True, SESSION_COOKIE_HTTPONLY=True,
                  SESSION_COOKIE_SAMESITE="Lax", MAX_CONTENT_LENGTH=8 * 1024 * 1024)

@app.context_processor
def csrf_context():
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_urlsafe(32)
    return {"csrf_token": session["csrf_token"]}

@app.before_request
def verify_csrf():
    if request.method == "POST" and request.endpoint != "upload_result":
        expected = session.get("csrf_token", "")
        actual = request.form.get("csrf_token", "")
        if not expected or not hmac.compare_digest(expected.encode("utf-8"), actual.encode("utf-8")):
            if request.endpoint == "login":
                session.clear()
                flash("Your login session expired. Please sign in again.", "info")
                return redirect(url_for("login"), code=303)
            abort(400)

@app.after_request
def no_cache(response):
    if request.endpoint not in ("static", "serve_static", "favicon"):
        response.headers["Cache-Control"] = "no-store"
    return response


from flask import Flask, send_from_directory



# Persistent user and device authentication
def get_user(username):
    if not username:
        return None
    data = rows("pest_users", select="id,username,password_hash,role,farmer_id",
                username="eq." + username, limit=1)
    return tuple(data[0][k] for k in ("id", "username", "password_hash", "role", "farmer_id")) if data else None

def get_all_farmers():
    data = rows("pest_users", select="id,username,farmer_id", role="eq.farmer", order="id.asc")
    return [(r["id"], r["username"], r["farmer_id"]) for r in data]

def create_farmer(username, password, farmer_id):
    if len(password) < 12:
        return False
    try:
        insert("pest_users", {"username": username, "password_hash": generate_password_hash(password),
                              "role": "farmer", "farmer_id": farmer_id})
        return True
    except DatabaseError as exc:
        if exc.status == 409:
            return False
        raise

def key_hash(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()

def create_device(device_name, farmer_id):
    if farmer_id not in {r[2] for r in get_all_farmers()}:
        raise ValueError("Unknown farmer")
    key = secrets.token_hex(32)
    data = insert("pest_devices", {"device_name": device_name, "device_key_hash": key_hash(key),
                                  "farmer_id": farmer_id})
    return {"id": data[0]["id"], "device_key": key}

import traceback

@app.route('/favicon.ico')
def favicon():
    return send_from_directory('static', 'favicon.ico')


# Add this decorator to log all errors
@app.errorhandler(500)
def internal_error(error):
    print("="*60)
    print("500 ERROR OCCURRED:")
    print(traceback.format_exc())
    print("="*60)
    return {"error": "Internal server error"}, 500

def device_tuple(row):
    return (row["id"], row["device_name"], None, row["farmer_id"], row["created_at"])

DEVICE_COLUMNS = "id,device_name,farmer_id,created_at"

def get_all_devices():
    return [device_tuple(r) for r in rows("pest_devices", select=DEVICE_COLUMNS, order="created_at.desc")]

def get_farmer_devices(farmer_id):
    return [device_tuple(r) for r in rows("pest_devices", select=DEVICE_COLUMNS,
            farmer_id="eq." + farmer_id, order="created_at.desc")]

def get_device_by_key(device_key):
    if not device_key or len(device_key) != 64:
        return None
    data = rows("pest_devices", select=DEVICE_COLUMNS,
                device_key_hash="eq." + key_hash(device_key), limit=1)
    return device_tuple(data[0]) if data else None

def get_device_by_id(device_id):
    data = rows("pest_devices", select=DEVICE_COLUMNS, id="eq." + str(device_id), limit=1)
    return device_tuple(data[0]) if data else None

def regenerate_device_key(device_id):
    key = secrets.token_hex(32)
    data = update("pest_devices", {"device_key_hash": key_hash(key)}, id="eq." + str(device_id))
    if not data:
        raise ValueError("Device not found")
    return key

# Supabase Data Functions
def load_records(farmer_id=None, device_id=None):
    filters = {"select": "*", "order": "timestamp.desc,id.desc"}
    if farmer_id is not None:
        filters["farmer_id"] = "eq." + str(farmer_id)
    if device_id is not None:
        filters["device_id"] = "eq." + str(device_id)
    result = []
    for offset in range(0, 1000000, 500):
        batch = rows("insect_records", **filters, limit=500, offset=offset)
        result.extend(batch)
        if len(batch) < 500:
            break
    return result

def append_record(timestamp, farmer_id, detections_json, image_url, device_id=None):
    record = {"timestamp": timestamp, "farmer_id": farmer_id,
              "detections": detections_json, "image_url": image_url}
    if device_id is not None:
        record["device_id"] = str(device_id)
    insert("insect_records", record)

def public_image_url(filename):
    return SUPABASE_URL + "/storage/v1/object/public/insect-images/insects/" + quote(filename, safe="")

def upload_image_to_supabase(filename, data):
    cloud_request("POST", "/storage/v1/object/insect-images/insects/" + quote(filename, safe=""),
                  data=data, headers={"Content-Type": "image/jpeg", "x-upsert": "false"})
    return public_image_url(filename)

def list_images_from_supabase():
    result = []
    for offset in range(0, 1000000, 100):
        batch = cloud_request("POST", "/storage/v1/object/list/insect-images",
                              json={"prefix": "insects/", "limit": 100, "offset": offset,
                                    "sortBy": {"column": "name", "order": "asc"}}) or []
        result.extend({"filename": r["name"], "url": public_image_url(r["name"])}
                      for r in batch if r["name"].lower().endswith((".jpg", ".jpeg", ".png")))
        if len(batch) < 100:
            break
    return result

# Server-side normalization so templates that expect row.insect and row.count keep working
def normalize_records(records):
    """
    For each record (dict-like from supabase), add:
      - record['insect']    : string summary like "whiteflies:5, aphids:2"
      - record['count']     : int total count
    """
    out = []
    for r in records:
        rec = dict(r)  # shallow copy
        detections = rec.get("detections", {})
        # sometimes supabase returns JSON string; parse if necessary
        if isinstance(detections, str):
            try:
                detections = json.loads(detections)
            except:
                detections = {}
        # ensure dict
        if not isinstance(detections, dict):
            detections = {}
        # create summary and count
        parts = []
        total = 0
        for k, v in detections.items():
            try:
                c = int(v)
            except:
                try:
                    c = int(float(v))
                except:
                    c = 0
            if c > 0:
                parts.append(f"{k}:{c}")
                total += c
        rec['insect'] = ", ".join(parts) if parts else "N/A"
        rec['count'] = total
        out.append(rec)
    return out

# Session Management
def login_user(username):
    session.clear()
    session['username'] = username

def current_user():
    uname = session.get('username')
    if not uname:
        return None
    row = get_user(uname)
    if not row:
        return None
    return {"id": row[0], "username": row[1], "role": row[3], "farmer_id": row[4]}

def logout_user():
    session.clear()

# Authentication tables are provisioned separately; never seed default passwords.

# Routes
@app.route("/")
def index():
    user = current_user()
    if user:
        if user.get("role") == "admin":
            return redirect(url_for("admin_overview"))
        return redirect(url_for("farmer_overview"))
    return redirect(url_for("login"))

@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = request.form.get("username")
        password = request.form.get("password")
        user = get_user(username)
        if user and check_password_hash(user[2], password):
            login_user(username)
            if user[3] == "admin":
                return redirect(url_for("admin_overview"))
            else:
                return redirect(url_for("farmer_overview"))
        else:
            flash("Invalid credentials", "danger")
    
    from html_templates import LOGIN_HTML
    return render_template_string(LOGIN_HTML)

@app.route("/logout")
def logout():
    logout_user()
    flash("Logged out", "info")
    return redirect(url_for("login"))

# ==================== ADMIN ROUTES ====================
@app.route("/admin/overview")
def admin_overview():
    user = current_user()
    if not user or user['role'] != 'admin':
        return redirect(url_for("login"))
    
    records = load_records()
    devices = get_all_devices()
    farmers = get_all_farmers()
    
    total_detections = len(records)
    total_devices = len(devices)
    total_farmers = len(farmers)
    
    # Parse detections and calculate totals
    insect_totals = {"whiteflies": 0, "aphids": 0, "thrips": 0, "beetle": 0, "fungus gnats": 0}
    total_insects = 0
    
    for record in records:
        detections = record.get("detections", {})
        if detections is None:
            try:
                detections = json.loads(detections)
            except:
                detections = {}
        for insect, count in detections.items():
            try:
                c = int(count)
            except:
                c = 0
            insect_totals[insect] = insect_totals.get(insect, 0) + c
            total_insects += c
    
    insect_summary = [{"insect": k, "count": v} for k, v in insect_totals.items() if v > 0]
    
    from html_templates import ADMIN_OVERVIEW_HTML
    return render_template_string(ADMIN_OVERVIEW_HTML, 
                                   username=user['username'],
                                   total_detections=total_detections,
                                   total_devices=total_devices,
                                   total_farmers=total_farmers,
                                   total_insects=total_insects,
                                   insect_summary=insect_summary)

@app.route("/admin/devices")
def admin_devices():
    user = current_user()
    if not user or user['role'] != 'admin':
        return redirect(url_for("login"))
    
    devices = get_all_devices()
    farmers = get_all_farmers()
    
    from html_templates import ADMIN_DEVICES_HTML
    return render_template_string(ADMIN_DEVICES_HTML, 
                                   username=user['username'],
                                   devices=devices,
                                   farmers=farmers)

@app.route("/admin/device/<int:device_id>/analytics")
def admin_device_analytics(device_id):
    user = current_user()
    if not user or user['role'] != 'admin':
        return redirect(url_for("login"))
    
    device = get_device_by_id(device_id)
    if not device:
        flash("Device not found", "danger")
        return redirect(url_for("admin_devices"))
    
    records = load_records(device_id=device_id)
    
    # parse detections for summary
    insect_totals = {"whiteflies": 0, "aphids": 0, "thrips": 0, "beetle": 0, "fungus gnats": 0}
    for record in records:
        detections = record.get("detections", {})
        if isinstance(detections, str):
            try:
                detections = json.loads(detections)
            except:
                detections = {}
        for insect, count in detections.items():
            try:
                c = int(count)
            except:
                c = 0
            insect_totals[insect] = insect_totals.get(insect, 0) + c
    
    summary = [{"insect": k, "count": v} for k, v in insect_totals.items() if v > 0]
    
    # normalize for template compatibility
    records_normalized = normalize_records(records)
    
    from html_templates import ADMIN_DEVICE_ANALYTICS_HTML
    return render_template_string(ADMIN_DEVICE_ANALYTICS_HTML,
                                   username=user['username'],
                                   device=device,
                                   records=records_normalized,
                                   summary=summary)

@app.route("/admin/dataset")
def admin_dataset():
    user = current_user()
    if not user or user['role'] != 'admin':
        return redirect(url_for("login"))
    
    farmers = get_all_farmers()
    selected_farmer = request.args.get("farmer_id", "")
    
    if selected_farmer:
        records = load_records(farmer_id=selected_farmer)
    else:
        records = load_records()
    
    records_normalized = normalize_records(records)
    
    from html_templates import ADMIN_DATASET_HTML
    return render_template_string(ADMIN_DATASET_HTML,
                                   username=user['username'],
                                   records=records_normalized,
                                   farmers=farmers,
                                   selected_farmer=selected_farmer)

@app.route("/admin/images")
def admin_images():
    user = current_user()
    if not user or user['role'] != 'admin':
        return redirect(url_for("login"))
    
    farmers = get_all_farmers()
    selected_farmer = request.args.get("farmer_id", "")
    
    if selected_farmer:
        records = load_records(farmer_id=selected_farmer)
    else:
        records = load_records()
    
    # Filter records with images only
    records_with_images = [r for r in records if r.get("image_url")]
    records_normalized = normalize_records(records_with_images)
    
    # list available images from supabase storage for linking (used by admin form)
    available_images = list_images_from_supabase()
    
    from html_templates import ADMIN_IMAGES_HTML
    return render_template_string(ADMIN_IMAGES_HTML,
                                   username=user['username'],
                                   records=records_normalized,
                                   farmers=farmers,
                                   selected_farmer=selected_farmer,
                                   available_images=available_images)

@app.route("/admin/users")
def admin_users():
    user = current_user()
    if not user or user['role'] != 'admin':
        return redirect(url_for("login"))
    
    farmers = get_all_farmers()
    
    from html_templates import ADMIN_USERS_HTML
    return render_template_string(ADMIN_USERS_HTML,
                                   username=user['username'],
                                   farmers=farmers)

@app.route("/admin/create_farmer", methods=["POST"])
def admin_create_farmer():
    user = current_user()
    if not user or user['role'] != 'admin':
        return redirect(url_for("login"))
    
    username = request.form.get("username")
    password = request.form.get("password")
    farmer_id = request.form.get("farmer_id")
    
    if not username or not password or not farmer_id:
        flash("All fields are required", "danger")
        return redirect(url_for("admin_users"))
    
    success = create_farmer(username, password, farmer_id)
    if success:
        flash(f"Farmer account created: {username}", "success")
    else:
        flash("Username already exists or password is shorter than 12 characters", "danger")
    
    return redirect(url_for("admin_users"))

@app.route("/admin/create_device", methods=["POST"])
def admin_create_device():
    user = current_user()
    if not user or user['role'] != 'admin':
        return redirect(url_for("login"))
    
    device_name = request.form.get("device_name")
    farmer_id = request.form.get("farmer_id")
    
    if not device_name or not farmer_id:
        flash("Device name and farmer required", "danger")
        return redirect(url_for("admin_devices"))
    
    res = create_device(device_name, farmer_id)
    return show_new_device_key(user, res["device_key"])

@app.route("/admin/regenerate_key", methods=["POST"])
def admin_regenerate_key():
    user = current_user()
    if not user or user['role'] != 'admin':
        return redirect(url_for("login"))
    
    device_id = request.form.get("device_id")
    if not device_id:
        flash("device_id required", "danger")
        return redirect(url_for("admin_devices"))
    
    new_key = regenerate_device_key(device_id)
    return show_new_device_key(user, new_key)

def show_new_device_key(user, key):
    from html_templates import ADMIN_DEVICES_HTML
    return render_template_string(ADMIN_DEVICES_HTML, username=user["username"],
                                  devices=get_all_devices(), farmers=get_all_farmers(),
                                  new_device_key=key)

@app.route("/admin/create_record_for_image", methods=["POST"])
def admin_create_record_for_image():
    user = current_user()
    if not user or user['role'] != 'admin':
        return redirect(url_for("login"))
    
    image_url = request.form.get("image_url")
    farmer_id = request.form.get("farmer_id")
    insect = request.form.get("insect")
    count = request.form.get("count", 1)
    
    if not image_url or not farmer_id or not insect:
        flash("All fields are required", "danger")
        return redirect(url_for("admin_images"))
    
    try:
        count = int(count)
    except:
        count = 1
    
    # Create detections object
    detections = {insect: count}
    timestamp = datetime.utcnow().isoformat()
    
    try:
        append_record(timestamp, farmer_id, detections, image_url)
        flash(f"Record created successfully for {insect}", "success")
    except Exception as e:
        flash("Error creating record", "danger")
    
    return redirect(url_for("admin_images"))


# ==================== FARMER ROUTES ====================
@app.route("/farmer/overview")
def farmer_overview():
    user = current_user()
    if not user or user['role'] != 'farmer':
        return redirect(url_for("login"))
    
    records = load_records(farmer_id=user['farmer_id'])
    
    # Parse detections
    insect_totals = {"whiteflies": 0, "aphids": 0, "thrips": 0, "beetle": 0, "fungus gnats": 0}
    total_count = 0
    
    for record in records:
        detections = record.get("detections", {})
        if isinstance(detections, str):
            try:
                detections = json.loads(detections)
            except:
                detections = {}
        for insect, count in detections.items():
            try:
                c = int(count)
            except:
                c = 0
            insect_totals[insect] = insect_totals.get(insect, 0) + c
            total_count += c
    
    # Find top insect
    top_insect = max(insect_totals, key=insect_totals.get) if any(insect_totals.values()) else "N/A"
    top_count = insect_totals.get(top_insect, 0)
    
    insect_summary = [{"insect": k, "count": v} for k, v in insect_totals.items() if v > 0]
    
    from html_templates import FARMER_OVERVIEW_HTML
    return render_template_string(FARMER_OVERVIEW_HTML,
                                   username=user['username'],
                                   farmer_id=user['farmer_id'],
                                   total_detections=len(records),
                                   total_count=total_count,
                                   top_insect=top_insect,
                                   top_count=top_count,
                                   insect_summary=insect_summary)




@app.route("/farmer/analysis")
def farmer_analysis():
    user = current_user()
    if not user or user['role'] != 'farmer':
        return redirect(url_for("login"))
    
    records = load_records(farmer_id=user['farmer_id'])
    records_normalized = normalize_records(records)
    
    from html_templates import FARMER_ANALYSIS_HTML
    return render_template_string(FARMER_ANALYSIS_HTML,
                                   username=user['username'],
                                   farmer_id=user['farmer_id'],
                                   records=records_normalized)

@app.route("/farmer/dataset")
def farmer_dataset():
    user = current_user()
    if not user or user['role'] != 'farmer':
        return redirect(url_for("login"))
    
    devices = get_farmer_devices(user['farmer_id'])
    selected_device = request.args.get("device_id", "")
    
    if selected_device:
        records = load_records(farmer_id=user['farmer_id'], device_id=selected_device)
    else:
        records = load_records(farmer_id=user['farmer_id'])
    
    records_normalized = normalize_records(records)
    
    from html_templates import FARMER_DATASET_HTML
    return render_template_string(FARMER_DATASET_HTML,
                                   username=user['username'],
                                   records=records_normalized,
                                   devices=devices,
                                   selected_device=selected_device)

@app.route("/farmer/images")
def farmer_images():
    user = current_user()
    if not user or user['role'] != 'farmer':
        return redirect(url_for("login"))
    
    devices = get_farmer_devices(user['farmer_id'])
    selected_device = request.args.get("device_id", "")
    
    if selected_device:
        records = load_records(farmer_id=user['farmer_id'], device_id=selected_device)
    else:
        records = load_records(farmer_id=user['farmer_id'])
    
    # Filter records with images only
    records_with_images = [r for r in records if r.get("image_url")]
    records_normalized = normalize_records(records_with_images)
    
    from html_templates import FARMER_IMAGES_HTML
    return render_template_string(FARMER_IMAGES_HTML,
                                   username=user['username'],
                                   records=records_normalized,
                                   devices=devices,
                                   selected_device=selected_device)

# ==================== API ROUTES ====================
# Add this import at the top of app.py
from dateutil import parser as date_parser

# Replace the api_analysis_data function
@app.route("/api/analysis_data")
def api_analysis_data():
    user = current_user()
    if not user:
        return {"error": "unauthorized"}, 401
    farmer_id = request.args.get("farmer_id")
    if user["role"] == "farmer":
        if farmer_id and farmer_id != user["farmer_id"]:
            return {"error": "forbidden"}, 403
        farmer_id = user["farmer_id"]
    if not farmer_id:
        return {"error": "farmer_id required"}, 400
    try:
        days = max(1, min(366, int(request.args.get("days", 7))))
    except ValueError:
        return {"error": "invalid days"}, 400

    # Fetch records from Supabase
    try:
        records = list(reversed(load_records(farmer_id=farmer_id)))
    except Exception as e:
        print(f"Error fetching analysis data: {e}")
        return jsonify({
            "labels": [],
            "bar_data": [],
            "line_labels": [],
            "line_datasets": []
        })

    if not records:
        return jsonify({
            "labels": [],
            "bar_data": [],
            "line_labels": [],
            "line_datasets": []
        })

    # Calculate cutoff date
    from datetime import timezone
    cutoff_date = datetime.now(timezone.utc) - timedelta(days=days)

    # Filter records by date
    filtered = []
    for r in records:
        try:
            # Parse ISO 8601 timestamp from Supabase
            ts = date_parser.parse(r["timestamp"])
            if ts >= cutoff_date:
                filtered.append(r)
        except Exception as e:
            print(f"Error parsing timestamp: {e}")
            continue

    if not filtered:
        return jsonify({
            "labels": [],
            "bar_data": [],
            "line_labels": [],
            "line_datasets": []
        })

    # Prepare data for BAR CHART (total counts per day)
    daily_totals = {}
    for r in filtered:
        date_str = date_parser.parse(r["timestamp"]).strftime("%Y-%m-%d")
        detections = r.get("detections", {})
        
        # Handle if detections is stored as string
        if isinstance(detections, str):
            try:
                detections = json.loads(detections)
            except:
                detections = {}
        
        # Sum all insects for that day
        day_total = 0
        for insect, count in detections.items():
            try:
                day_total += int(count)
            except:
                pass
        
        if date_str not in daily_totals:
            daily_totals[date_str] = 0
        daily_totals[date_str] += day_total

    bar_labels = sorted(daily_totals.keys())
    bar_data = [daily_totals[label] for label in bar_labels]

    # Prepare data for LINE CHART (individual insect trends)
    insect_types = ["whiteflies", "aphids", "thrips", "beetle", "fungus gnats"]
    daily_insect_data = {insect: {} for insect in insect_types}
    
    for r in filtered:
        date_str = date_parser.parse(r["timestamp"]).strftime("%Y-%m-%d")
        detections = r.get("detections", {})
        
        if isinstance(detections, str):
            try:
                detections = json.loads(detections)
            except:
                detections = {}
        
        for insect in insect_types:
            if date_str not in daily_insect_data[insect]:
                daily_insect_data[insect][date_str] = 0
            
            count = detections.get(insect, 0)
            try:
                daily_insect_data[insect][date_str] += int(count)
            except:
                pass

    # Get all unique dates and sort them
    all_dates = set()
    for insect_data in daily_insect_data.values():
        all_dates.update(insect_data.keys())
    line_labels = sorted(all_dates)

    # Create line chart datasets
    colors = {
        "whiteflies": {"border": "rgba(255, 127, 80, 1)", "bg": "rgba(255, 127, 80, 0.2)"},
        "aphids": {"border": "rgba(64, 156, 255, 1)", "bg": "rgba(64, 156, 255, 0.2)"},
        "thrips": {"border": "rgba(76, 217, 100, 1)", "bg": "rgba(76, 217, 100, 0.2)"},
        "beetle": {"border": "rgba(175, 82, 222, 1)", "bg": "rgba(175, 82, 222, 0.2)"},
        "fungus gnats": {"border": "rgba(255, 204, 0, 1)", "bg": "rgba(255, 204, 0, 0.2)"}
    }
    
    line_datasets = []
    for insect in insect_types:
        data = [daily_insect_data[insect].get(label, 0) for label in line_labels]
        line_datasets.append({
            "label": insect.title(),
            "data": data,
            "borderColor": colors[insect]["border"],
            "backgroundColor": colors[insect]["bg"],
            "borderWidth": 2,
            "tension": 0.4,
            "fill": True
        })

    print(f"Analysis API - Farmer: {farmer_id}, Days: {days}")
    print(f"Filtered records: {len(filtered)}")
    print(f"Bar labels: {bar_labels}")
    print(f"Bar data: {bar_data}")
    print(f"Line labels: {line_labels}")
    print(f"Line datasets count: {len(line_datasets)}")

    return jsonify({
        "labels": bar_labels,
        "bar_data": bar_data,
        "line_labels": line_labels,
        "line_datasets": line_datasets
    })

@app.route("/debug/analysis/<farmer_id>")
def debug_analysis(farmer_id):
    user = current_user()
    if not user:
        return {"error": "unauthorized"}, 401
    if user["role"] != "admin" and user["farmer_id"] != farmer_id:
        return {"error": "forbidden"}, 403
    records = load_records(farmer_id=farmer_id)
    
    debug_data = {
        "total_records": len(records),
        "sample_records": []
    }
    
    for r in records[:5]:
        debug_data["sample_records"].append({
            "timestamp": r.get("timestamp"),
            "detections": r.get("detections"),
            "farmer_id": r.get("farmer_id")
        })
    
    return jsonify(debug_data)


@app.route('/api/upload_result', methods=['POST'])
def upload_result():
    """Device upload endpoint with device key authentication - supports multiple insect detections"""
    device_key = request.headers.get("Device-Key")
    if not device_key:
        return {"error": "Device-Key header missing"}, 400
    
    device = get_device_by_key(device_key)
    if not device:
        return {"error": "invalid device_key"}, 403
    
    device_id = device[0]
    farmer_id = device[3]
    
    data = request.get_json(silent=True)
    if not data:
        return {"error": "invalid or missing JSON"}, 400
    
    # Expect detections as JSON object: {"whiteflies": 5, "aphids": 2, "thrips": 3}
    detections = data.get("detections", {})
    if not isinstance(detections, dict):
        return {"error": "detections must be a JSON object"}, 400
    
    image_b64 = data.get("image_base64") or data.get("image_b64")
    timestamp = datetime.utcnow().isoformat()
    
    image_url = ""
    if image_b64:
        filename = f"{timestamp.replace(':', '-')}_{farmer_id}.jpg"
        try:
            file_bytes = base64.b64decode(image_b64)
            image_url = upload_image_to_supabase(filename, file_bytes)
            if not image_url:
                return {"error": "image upload failed"}, 500
        except Exception as e:
            return {"error": "image upload failed"}, 500
    
    # Store detections as JSON
    append_record(timestamp, farmer_id, detections, image_url, device_id=device_id)
    
    return {
        "status": "ok",
        "farmer_id": farmer_id,
        "device_id": device_id,
        "image_url": image_url,
        "detections": detections,
        "timestamp": timestamp
    }, 200

@app.route("/debug/records/<farmer_id>")
def debug_records(farmer_id):
    """Debug endpoint to check what's in the database"""
    user = current_user()
    if not user:
        return {"error": "unauthorized"}, 401
    if user["role"] != "admin" and user["farmer_id"] != farmer_id:
        return {"error": "forbidden"}, 403

    records = load_records(farmer_id=farmer_id)
    
    # Show first 5 records with parsed detections
    debug_info = []
    for r in records[:5]:
        detections = r.get("detections", {})
        if isinstance(detections, str):
            try:
                detections = json.loads(detections)
            except:
                detections = {}
        
        debug_info.append({
            "timestamp": r.get("timestamp"),
            "detections": detections,
            "farmer_id": r.get("farmer_id"),
            "device_id": r.get("device_id")
        })
    
    return jsonify({
        "total_records": len(records),
        "sample_records": debug_info
    })


@app.route("/static/<path:filename>")
def serve_static(filename):
    return send_from_directory('static', filename)

@app.route("/health")
def health():
    return {"ok": True}

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=False)
