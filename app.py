# app.py
from decimal import Decimal
from flask import Flask, render_template, request, redirect, session, url_for, jsonify
from flask_mysqldb import MySQL
from werkzeug.exceptions import HTTPException
from functools import wraps
from dotenv import load_dotenv
import bcrypt
import requests
import os
import re
import hmac
import json
import math
import random
import time
from datetime import datetime, timedelta


load_dotenv()

app = Flask(__name__)
app.secret_key = os.environ.get('FLASK_SECRET_KEY', 'your_secret_key')

# 讓 errorhandler 能接到例外並回 JSON
app.config['PROPAGATE_EXCEPTIONS'] = False
app.config['TRAP_HTTP_EXCEPTIONS'] = True

# MySQL 設定（改用環境變數，避免把密碼寫死在程式裡）
app.config['MYSQL_HOST'] = os.environ.get('MYSQL_HOST', 'localhost')
app.config['MYSQL_USER'] = os.environ.get('MYSQL_USER', 'root')
app.config['MYSQL_PASSWORD'] = os.environ.get('MYSQL_PASSWORD', '')
app.config['MYSQL_DB'] = os.environ.get('MYSQL_DB', 'autonomous_taxi')
app.config['MYSQL_CURSORCLASS'] = 'DictCursor'

# cookies 小加強
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
# 若你是 HTTPS 環境可以開啟：
# app.config['SESSION_COOKIE_SECURE'] = True

mysql = MySQL(app)

# === 統一 API 錯誤輸出 ===
@app.errorhandler(401)
@app.errorhandler(403)
def handle_auth_errors(e: HTTPException):
    if _is_api_request():
        code = getattr(e, "code", 401)
        return jsonify(error='unauthorized', code=code), code
    nxt = request.full_path if request.query_string else request.path
    return redirect(url_for('login', next=nxt))

@app.errorhandler(400)
@app.errorhandler(404)
@app.errorhandler(405)
@app.errorhandler(409)
@app.errorhandler(429)
@app.errorhandler(500)
def handle_api_errors(e: HTTPException):
    if _is_api_request():
        code = getattr(e, "code", 500)
        msg  = getattr(e, "description", str(e))
        return jsonify(error=msg, code=code), code
    return e


# ===== 小工具 =====
def _num(d, *keys):
    """從 dict 取第一個存在的數值鍵，轉成 float（空字串/None → None）"""
    for k in keys:
        if k in d and d[k] not in ("", None):
            try:
                return float(d[k])
            except Exception:
                pass
    return None

def _dt(x):
    try:
        return x.strftime("%Y-%m-%d %H:%M:%S") if x else None
    except Exception:
        return None

def _canon_status(s: str) -> str:
    s = (s or "available").lower()
    if s.startswith("avail"):  return "available"
    if s.startswith("on_") or s == "ontrip":  return "on_trip"
    if s.startswith("charg"):  return "charging"
    if s.startswith("off"):    return "offline"
    return "available"

def _geocode_address(addr: str):
    """用 Nominatim 將地址轉成經緯度（免金鑰）。"""
    try:
        r = requests.get(
            "https://nominatim.openstreetmap.org/search",
            params={"format": "json", "limit": 1, "q": addr},
            headers={"User-Agent": "InMotion/1.0 (owners)"},
            timeout=10,
        )
        arr = r.json()
        if not arr:
            return None
        return {"lat": float(arr[0]["lat"]), "lng": float(arr[0]["lon"]), "display": arr[0].get("display_name","")}
    except Exception:
        return None

# ===== 距離/費率工具 =====
BASE_FARE = 50   # 起跳價
PER_KM    = 10   # 每公里單價

# === Points wallet ===
POINT_RATE_NT_PER_POINT = float(os.environ.get('WALLET_POINT_RATE', '1'))  # 1 點=NT$1（可用環境變數改）

def haversine_km(lat1, lng1, lat2, lng2):
    """地球大圓距離（公里）"""
    R = 6371.0088
    dlat = math.radians(lat2 - lat1)
    dlng = math.radians(lng2 - lng1)
    a = math.sin(dlat/2)**2 + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlng/2)**2
    return 2 * R * math.asin(math.sqrt(a))

def random_point_near(lat, lng, radius_km=4.0, seed=None):
    """在 (lat,lng) 周圍半徑 radius_km 內生成隨機點（只回傳，不寫 DB）"""
    rnd = random.Random(seed)
    dist_km = rnd.uniform(0, radius_km)
    brng = rnd.uniform(0, 2*math.pi)

    lat1 = math.radians(lat)
    lng1 = math.radians(lng)
    ang_dist = dist_km / 6371.0088

    lat2 = math.asin(math.sin(lat1)*math.cos(ang_dist) + math.cos(lat1)*math.sin(ang_dist)*math.cos(brng))
    lng2 = lng1 + math.atan2(math.sin(brng)*math.sin(ang_dist)*math.cos(lat1),
                              math.cos(ang_dist) - math.sin(lat1)*math.sin(lat2))
    return math.degrees(lat2), math.degrees(lng2)

# ---- 只以路徑判斷是不是 API ----
def _is_api_request() -> bool:
    """判斷這次請求是否為 API 請求（決定是回 JSON 還是做 redirect）"""
    return (
        request.path.startswith(("/api/", "/owner/api/", "/admin/api/")) or
        request.blueprint in {"api", "owner_api"} or
        "application/json" in (request.headers.get("Accept") or "") or
        request.headers.get("X-Requested-With") == "XMLHttpRequest"
    )

def login_required(f):
    """乘客：未登入 => API 回 401 JSON；頁面導到登入"""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if session.get('user_id'):
            return f(*args, **kwargs)
        if _is_api_request():
            return jsonify({'error': 'unauthorized'}), 401
        nxt = request.full_path if request.query_string else request.path
        return redirect(url_for('login', next=nxt))
    return decorated_function

def owner_login_required(view):
    """車主：未登入 => API 回 401 JSON；頁面導到登入"""
    @wraps(view)
    def wrapped(*args, **kwargs):
        if session.get("owner_id"):
            return view(*args, **kwargs)
        if _is_api_request():
            return jsonify({'error': 'unauthorized'}), 401
        nxt = request.full_path if request.query_string else request.path
        return redirect(url_for("login", next=nxt))
    return wrapped


# ==== Admin 登入保護 ====
def admin_login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if session.get("admin_id"):
            return view(*args, **kwargs)
        if _is_api_request():
            return jsonify({'error': 'unauthorized'}), 401
        nxt = request.full_path if request.query_string else request.path
        return redirect(url_for("admin_login", next=nxt))
    return wrapped

def get_current_user():
    if 'user_id' in session:
        cur = mysql.connection.cursor()
        cur.execute("SELECT * FROM Users WHERE user_id = %s", (session['user_id'],))
        u = cur.fetchone()
        cur.close()
        return u
    return None


def _wallet_balance(uid: int) -> int:
    cur = mysql.connection.cursor()
    cur.execute("INSERT IGNORE INTO Wallets (user_id, balance) VALUES (%s, 0)", (uid,))
    cur.execute("SELECT balance FROM Wallets WHERE user_id=%s", (uid,))
    bal = int((cur.fetchone() or {}).get("balance") or 0)
    cur.close()
    return bal

def _wallet_agg(uid: int):
    cur = mysql.connection.cursor()
    cur.execute("""
        SELECT 
          COALESCE(SUM(CASE WHEN points>0 THEN points END),0) AS total_in,
          COALESCE(SUM(CASE WHEN points<0 THEN -points END),0) AS total_out,
          MAX(created_at) AS last_ts
        FROM Wallet_Ledger WHERE user_id=%s
    """, (uid,))
    row = cur.fetchone()
    cur.close()
    return row or {"total_in":0, "total_out":0, "last_ts":None}

def _user_default_payment_id(uid: int):
    cur = mysql.connection.cursor()
    cur.execute("""SELECT payment_id FROM PaymentMethods 
                   WHERE user_id=%s AND is_default=TRUE 
                   ORDER BY payment_id DESC LIMIT 1""", (uid,))
    r = cur.fetchone()
    cur.close()
    return r["payment_id"] if r else None

def _payment_belongs_to(uid: int, payment_id: int) -> bool:
    if not payment_id: return False
    cur = mysql.connection.cursor()
    cur.execute("SELECT 1 FROM PaymentMethods WHERE payment_id=%s AND user_id=%s", (payment_id, uid))
    ok = cur.fetchone() is not None
    cur.close()
    return ok

def get_user_trips(user_id):
    cur = mysql.connection.cursor()
    cur.execute("""
        SELECT * FROM Trips
        WHERE user_id = %s AND status <> 'cancelled'
        ORDER BY requested_at DESC
    """, (user_id,))
    ts = cur.fetchall()
    cur.close()
    return ts

def get_latest_trip(user_id):
    cur = mysql.connection.cursor()
    cur.execute("""
        SELECT * FROM Trips
        WHERE user_id = %s AND status <> 'cancelled'
        ORDER BY requested_at DESC LIMIT 1
    """, (user_id,))
    t = cur.fetchone()
    cur.close()
    return t

def get_trip_stats(user_id):
    cur = mysql.connection.cursor()
    cur.execute("""
        SELECT DATE(requested_at) AS trip_date, COUNT(*) AS count
        FROM Trips
        WHERE user_id=%s AND status <> 'cancelled'
        GROUP BY trip_date ORDER BY trip_date DESC LIMIT 7
    """, (user_id,))
    s = cur.fetchall()
    cur.close()
    return s

# ==== 管理員登入 ====
@app.route('/admin/login', methods=['GET','POST'])
def admin_login():
    err = None
    if request.method == 'POST':
        email = (request.form.get('email') or '').strip()
        pw    = request.form.get('password') or ''
        cur = mysql.connection.cursor()
        cur.execute("SELECT * FROM AdminUsers WHERE email=%s AND is_active=TRUE", (email,))
        a = cur.fetchone()
        cur.close()
        if a and bcrypt.checkpw(pw.encode(), a['password_hash'].encode()):
            session['admin_id'] = a['admin_id']
            session['admin_name'] = a['name']
            return redirect(url_for('admin_dashboard'))
        err = 'Invalid credentials'
    return render_template('admin_login.html', error=err)

@app.route('/admin/logout')
def admin_logout():
    session.pop('admin_id', None)
    session.pop('admin_name', None)
    return redirect(url_for('admin_login'))

# 管理員首頁（前端可用 AJAX 打 /admin/api/... 取資料）
@app.get('/admin/dashboard')
@admin_login_required
def admin_dashboard():
    return render_template('admin_dashboard.html', admin_name=session.get('admin_name','Admin'))

# ===== 密碼強度檢查 =====
def password_ok(pw: str) -> bool:
    if not pw or len(pw) < 8:
        return False
    kinds = 0
    kinds += any(c.islower() for c in pw)
    kinds += any(c.isupper() for c in pw)
    kinds += any(c.isdigit() for c in pw)
    kinds += any(not c.isalnum() for c in pw)
    return kinds >= 3

# 兼容 Owners 可能存在的純文字測試密碼
def _verify_owner_password(stored: str, provided: str) -> bool:
    """
    若是 bcrypt($2a/$2b 開頭) 就用 bcrypt 驗證；否則用常數時間比對（兼容舊測試資料）。
    """
    if not stored:
        return False
    try:
        if stored.startswith("$2a$") or stored.startswith("$2b$"):
            return bcrypt.checkpw(provided.encode(), stored.encode())
    except Exception:
        pass
    return hmac.compare_digest(stored, provided)

# === Wallet primitives ===
def wallet_change(user_id:int, delta_points:int, reason:str,
                  ref_trip_id=None, meta=None, payment_id=None, amount_twd=None,
                  idempotency_key=None, *, cur=None, autocommit=True,
                  force_kind:str=None) -> int:
    """
    force_kind: 可指定 'topup' | 'spend' | 'refund' | 'adjust'
    """
    own_cur = cur is None
    conn = mysql.connection
    cur = cur or conn.cursor()
    try:
        cur.execute("INSERT IGNORE INTO Wallets (user_id,balance) VALUES (%s,0)", (user_id,))
        cur.execute("SELECT balance FROM Wallets WHERE user_id=%s FOR UPDATE", (user_id,))
        row = cur.fetchone()
        if not row:
            raise ValueError("wallet_not_found")

        old = int(row["balance"] or 0)
        new = old + int(delta_points)
        if new < 0:
            raise ValueError("insufficient_points")

        if force_kind in ("topup","spend","refund","adjust"):
            kind = force_kind
        else:
            kind = "topup" if delta_points > 0 else ("spend" if delta_points < 0 else "adjust")

        try:
            cur.execute("""
                INSERT INTO Wallet_Ledger
                  (user_id, kind, points, amount_twd, payment_id,
                   ref_trip_id, idempotency_key, note)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
            """, (
                user_id, kind, int(delta_points),
                (int(amount_twd) if amount_twd is not None else None),
                (int(payment_id) if payment_id is not None else None),
                (int(ref_trip_id) if ref_trip_id is not None else None),
                (str(idempotency_key) if idempotency_key else None),
                (json.dumps(meta, ensure_ascii=False) if meta is not None else None),
            ))
        except Exception as e:
            if "1062" in str(e):
                cur.execute("SELECT balance FROM Wallets WHERE user_id=%s", (user_id,))
                now_bal = int((cur.fetchone() or {}).get("balance") or 0)
                if autocommit and own_cur: conn.commit()
                return now_bal
            raise

        cur.execute("UPDATE Wallets SET balance=%s WHERE user_id=%s", (new, user_id))
        if autocommit and own_cur:
            conn.commit()
        return new
    except Exception:
        if autocommit and own_cur:
            conn.rollback()
        raise
    finally:
        if own_cur:
            cur.close()

def _maybe_auto_topup(uid: int, need_points: int, *, cur) -> int:
    """
    若啟用 Auto_Topup，確保「扣完 need_points 後」餘額仍 >= threshold_points。
    在同一個 cur/transaction 內執行；回傳實際加值次數。
    """
    # 讀設定（鎖）
    cur.execute("""
        SELECT enabled, threshold_points, amount_points, payment_id
        FROM Auto_Topup WHERE user_id=%s FOR UPDATE
    """, (uid,))
    cfg = cur.fetchone()
    if not cfg or not cfg["enabled"]:
        return 0

    threshold = int(cfg["threshold_points"] or 0)
    batch_pts = int(cfg["amount_points"] or 0)
    if batch_pts <= 0:
        return 0

    pay_id = cfg["payment_id"]
    if pay_id is None:
        pay_id = _user_default_payment_id(uid)

    # 鎖住錢包並取餘額
    cur.execute("INSERT IGNORE INTO Wallets (user_id,balance) VALUES (%s,0)", (uid,))
    cur.execute("SELECT balance FROM Wallets WHERE user_id=%s FOR UPDATE", (uid,))
    bal = int((cur.fetchone() or {}).get("balance") or 0)

    # 扣完仍要 >= 門檻 → 扣以前至少要有 threshold + need_points
    target_before_spend = threshold + max(0, int(need_points))
    if bal >= target_before_spend:
        return 0

    deficit = target_before_spend - bal
    times = int(math.ceil(deficit / float(batch_pts)))
    times = max(0, min(times, 10))  # 安全上限

    for i in range(times):
        nt = int(round(batch_pts * POINT_RATE_NT_PER_POINT))
        idk = f"auto_topup:{uid}:{int(time.time())}:{i}"
        wallet_change(
            uid, +batch_pts, reason="auto_topup",
            ref_trip_id=None,
            meta={"auto_topup": True, "threshold": threshold, "batch": batch_pts},
            payment_id=pay_id, amount_twd=nt,
            idempotency_key=idk,
            cur=cur, autocommit=False
        )
        bal += batch_pts

    return times


# === Routes ===
@app.route('/')
def index():
    return redirect(url_for('login'))

@app.route('/landing')
def landing():
    return render_template('landing.html')

# ==== 乘客註冊 ====
@app.route('/register', methods=['GET','POST'])
def register():
    if request.method == 'POST':
        name = request.form['name']
        phone = request.form['phone']
        email = request.form.get('email')
        pw = request.form['password']
        if not (name and phone and pw):
            return 'Missing fields', 400
        cur = mysql.connection.cursor()
        cur.execute("SELECT 1 FROM Users WHERE phone = %s", (phone,))
        if cur.fetchone():
            cur.close()
            return 'Phone used', 409
        if email:
            cur.execute("SELECT 1 FROM Users WHERE email = %s", (email,))
            if cur.fetchone():
                cur.close()
                return 'Email used', 409
        h = bcrypt.hashpw(pw.encode(), bcrypt.gensalt()).decode()
        cur.execute(
            "INSERT INTO Users(name, phone, email, password_hash) VALUES (%s, %s, %s, %s)",
            (name, phone, email, h)
        )
        mysql.connection.commit()
        cur.close()
        return redirect(url_for('login'))
    return render_template('register.html')

# ==== 車主註冊（企業註冊） ====
@app.route('/owner/register', methods=['GET','POST'])
def owner_register():
    if request.method == 'POST':
        name  = (request.form.get('name')  or '').strip()
        phone = (request.form.get('phone') or '').strip()
        email = (request.form.get('email') or '').strip()
        pw    = (request.form.get('password') or '')
        cpw   = (request.form.get('confirm_password') or '')

        # 簡易驗證
        if not name or not phone or not pw:
            return render_template('owner_register.html', error='請填寫必填欄位', form=request.form), 400
        if not phone.startswith('09') or len(phone) != 10:
            return render_template('owner_register.html', error='手機號碼格式不正確（台灣 09 開頭 10 碼）', form=request.form), 400
        if email and ('@' not in email or '.' not in email):
            return render_template('owner_register.html', error='Email 格式不正確', form=request.form), 400
        if len(pw) < 6:
            return render_template('owner_register.html', error='密碼至少 6 碼', form=request.form), 400
        if pw != cpw:
            return render_template('owner_register.html', error='兩次密碼不一致', form=request.form), 400

        # 重複檢查
        cur = mysql.connection.cursor()
        cur.execute("SELECT 1 FROM Owners WHERE phone=%s", (phone,))
        if cur.fetchone():
            cur.close()
            return render_template('owner_register.html', error='此手機已被註冊', form=request.form), 409
        if email:
            cur.execute("SELECT 1 FROM Owners WHERE email=%s", (email,))
            if cur.fetchone():
                cur.close()
                return render_template('owner_register.html', error='此 Email 已被註冊', form=request.form), 409

        # 建立車主（bcrypt）
        pw_hash = bcrypt.hashpw(pw.encode(), bcrypt.gensalt()).decode()
        cur.execute(
            "INSERT INTO Owners(name, phone, email, password_hash) VALUES (%s,%s,%s,%s)",
            (name, phone, email or None, pw_hash)
        )
        mysql.connection.commit()
        cur.close()

        return redirect(url_for('login'))

    return render_template('owner_register.html')

# ==== 共用登入（乘客 + 車主） ====
@app.route('/login', methods=['GET', 'POST'])
def login():
    err = None
    if request.method == 'POST':
        lid = (request.form.get('email') or '').strip()   # Email 或 手機
        pw  = request.form.get('password') or ''

        # 先找 Users（乘客）
        cur = mysql.connection.cursor()
        cur.execute("SELECT * FROM Users WHERE phone = %s OR email = %s", (lid, lid))
        u = cur.fetchone()
        cur.close()
        if u and bcrypt.checkpw(pw.encode(), u['password_hash'].encode()):
            session['user_id'] = u['user_id']
            session['name']    = u['name']
            return redirect(url_for('dashboard_main'))

        # 再找 Owners（車主）
        cur = mysql.connection.cursor()
        cur.execute("SELECT * FROM Owners WHERE phone = %s OR email = %s", (lid, lid))
        o = cur.fetchone()
        cur.close()
        if o and _verify_owner_password(o['password_hash'], pw):
            session['owner_id']   = o['owner_id']
            session['owner_name'] = o['name']
            return redirect(url_for('owner_dashboard'))

        err = 'Invalid credentials'
    return render_template('login.html', error=err)

@app.route('/logout')
def logout():
    session.pop('user_id', None)
    session.pop('name', None)
    return redirect(url_for('login'))

@app.route("/owner/logout", methods=["GET", "POST"])
def owner_logout():
    session.pop('owner_id', None)
    session.pop('owner_name', None)
    return redirect(url_for("login"))

# --- 乘客 Dashboard ---
@app.route('/dashboard')
@login_required
def dashboard_main():
    return render_template('dashboard.html', user=get_current_user(), view='home')

@app.route('/dashboard/<section>')
@login_required
def dashboard_section(section):
    user = get_current_user()
    trips = get_user_trips(user['user_id']) if section == 'trips' else None
    latest = get_latest_trip(user['user_id']) if section == 'map' else None
    stats = get_trip_stats(user['user_id']) if section == 'chart' else None
    return render_template(
        'dashboard.html',
        user=user, view=section,
        trips=trips, latest_trip=latest,
        trip_counts=stats
    )

# --- 車主 Dashboard ---
@app.get("/owner/dashboard")
@owner_login_required
def owner_dashboard():
    return render_template("owner_dashboard.html", owner_name=session.get("owner_name",""))


# 便利 API：列出我的車
@app.get("/owner/api/my_vehicles")
@owner_login_required
def owner_api_my_vehicles():
    cur = mysql.connection.cursor()
    cur.execute("""
        SELECT 
          V.vehicle_id, V.plate_number, V.model, V.battery_capacity_kWh,
          V.current_charge_percent, V.status, V.location_lat, V.location_lng,
          (SELECT AVG(R.rating)
             FROM Trips T JOIN Reviews R ON R.trip_id = T.trip_id
            WHERE T.vehicle_id = V.vehicle_id) AS avg_rating,
          (SELECT COUNT(*)
             FROM Trips T JOIN Reviews R ON R.trip_id = T.trip_id
            WHERE T.vehicle_id = V.vehicle_id) AS review_count
        FROM Vehicles V
        WHERE V.owner_id = %s
        ORDER BY V.vehicle_id DESC
    """, (session["owner_id"],))
    rows = cur.fetchall()
    cur.close()

    out = []
    for r in rows:
        out.append({
            "vehicle_id": r["vehicle_id"],
            "plate_number": r["plate_number"],
            "model": r.get("model"),
            "battery_capacity_kWh": float(r["battery_capacity_kWh"]) if r["battery_capacity_kWh"] is not None else None,
            "current_charge_percent": float(r["current_charge_percent"]) if r["current_charge_percent"] is not None else None,
            "status": r["status"],
            "location_lat": float(r["location_lat"]) if r["location_lat"] is not None else None,
            "location_lng": float(r["location_lng"]) if r["location_lng"] is not None else None,
            "avg_rating": round(float(r["avg_rating"]), 2) if r["avg_rating"] is not None else None,
            "review_count": int(r["review_count"]) if r["review_count"] is not None else 0,
        })
    return jsonify({"vehicles": out})

# 便利 API：列出我的車的最近行程
@app.get("/owner/api/my_trips")
@owner_login_required
def owner_api_my_trips():
    cur = mysql.connection.cursor()
    cur.execute("""
        SELECT T.trip_id, T.vehicle_id, V.plate_number, V.model,
               T.distance_km, T.fare, T.status, T.requested_at,
               T.picked_up_at, T.dropped_off_at
        FROM Trips T
        JOIN Vehicles V ON V.vehicle_id = T.vehicle_id
        WHERE V.owner_id = %s
        ORDER BY T.requested_at DESC
        LIMIT 100
    """, (session["owner_id"],))
    rows = cur.fetchall()
    cur.close()

    def ts(x): return x.strftime("%Y-%m-%d %H:%M:%S") if x else None
    trips = [{
        "trip_id": r["trip_id"],
        "vehicle_id": r["vehicle_id"],
        "plate_number": r["plate_number"],
        "model": r["model"],
        "distance_km": float(r["distance_km"]) if r["distance_km"] is not None else None,
        "fare": float(r["fare"]) if r["fare"] is not None else None,
        "status": r["status"],
        "requested_at": ts(r["requested_at"]),
        "picked_up_at": ts(r["picked_up_at"]),
        "dropped_off_at": ts(r["dropped_off_at"]),
    } for r in rows]
    return jsonify({"trips": trips})

# --- Trips / Wallet flows ---
@app.route('/api/record_trip', methods=['POST'])
@login_required
def record_trip():
    data = request.get_json(silent=True) or {}
    uid = session['user_id']

    def _int(x):
        try: return int(x)
        except: return None
    tid = _int(data.get('trip_id') or data.get('id') or data.get('tripId'))
    vid = _int(data.get('vehicle_id'))

    try:
        px = float(data['pickup_lat']);  py = float(data['pickup_lng'])
        dx = float(data['dropoff_lat']); dy = float(data['dropoff_lng'])
    except (KeyError, TypeError, ValueError):
        return jsonify({'error': 'pickup/dropoff lat/lng required'}), 400

    dist = data.get('distance_km')
    dist = round(haversine_km(px, py, dx, dy), 2) if dist is None else float(dist)

    fare = data.get('fare')
    fare = round(BASE_FARE + PER_KM * dist, 0) if fare is None else float(fare)
    fare_int = int(round(fare))
    pay_with_points = bool(data.get('pay_with_points', True))

    conn = mysql.connection
    cur = conn.cursor()
    try:
        if tid is None:
            if vid is None:
                return jsonify(error='missing trip_id (and vehicle_id to infer)'), 409
            cur.execute("""
                SELECT trip_id FROM Trips
                WHERE user_id=%s AND vehicle_id=%s AND status <> 'completed'
                ORDER BY requested_at DESC LIMIT 1
            """, (uid, vid))
            row = cur.fetchone()
            if row:
                tid = row['trip_id']
            else:
                return jsonify(error='no active trip to complete'), 409

        cur.execute("SELECT status FROM Trips WHERE trip_id=%s AND user_id=%s FOR UPDATE",
                    (tid, uid))
        tr = cur.fetchone()
        if not tr:
            return jsonify(error='trip not found'), 404

        already_done = (tr['status'] == 'completed')

        paid_with = 'none'; paid_amount = 0; wallet_balance = None
        if pay_with_points and not already_done:
            try:
                _maybe_auto_topup(uid, fare_int, cur=cur)
                wallet_balance = wallet_change(
                    uid, -fare_int, 'ride_fare',
                    ref_trip_id=tid,
                    idempotency_key=f"ride_fare:{tid}",
                    meta={'fare': fare_int},
                    cur=cur, autocommit=False
                )
                paid_with = 'points'
                paid_amount = fare_int
            except ValueError as ve:
                if str(ve) == 'insufficient_points':
                    paid_with = 'none'
                    paid_amount = 0
                else:
                    raise

        cur.execute("""
            UPDATE Trips
               SET dropoff_lat=%s, dropoff_lng=%s,
                   distance_km=%s, fare=%s,
                   status='completed',
                   dropped_off_at=COALESCE(dropped_off_at, NOW()),
                   picked_up_at=COALESCE(picked_up_at, NOW()),
                   paid_with=COALESCE(paid_with, %s),
                   paid_amount=COALESCE(paid_amount, %s)
             WHERE trip_id=%s AND user_id=%s
        """, (dx, dy, dist, fare, paid_with, paid_amount, tid, uid))

        if vid:
            cur.execute("""
                UPDATE Vehicles
                   SET status='available', location_lat=%s, location_lng=%s
                 WHERE vehicle_id=%s
            """, (dx, dy, vid))

        conn.commit()
        return jsonify({
            'success': True,
            'trip_id': tid,
            'distance_km': dist,
            'fare': fare_int,
            'paid_with': paid_with,
            'paid_amount': paid_amount,
            'wallet_balance': wallet_balance
        })
    except Exception as e:
        conn.rollback()
        return jsonify({'error': str(e)}), 500
    finally:
        cur.close()

@app.route('/api/trips')
@login_required
def api_trips():
    include_cancelled = request.args.get('include_cancelled') in ('1','true','yes','on')
    cur = mysql.connection.cursor()
    if include_cancelled:
        cur.execute("SELECT * FROM Trips WHERE user_id=%s ORDER BY requested_at DESC", (session['user_id'],))
    else:
        cur.execute("""
            SELECT * FROM Trips
            WHERE user_id=%s AND status <> 'cancelled'
            ORDER BY requested_at DESC
        """, (session['user_id'],))
    rows = cur.fetchall()
    cur.close()

    def norm(r):
        if not r: return None
        r = dict(r)
        for k in ("requested_at", "picked_up_at", "dropped_off_at", "last_telemetry_at"):
            if k in r:
                r[k] = _dt(r.get(k))
        for k in ("distance_km", "fare", "pickup_lat", "pickup_lng", "dropoff_lat", "dropoff_lng", "current_lat", "current_lng"):
            if k in r and r[k] is not None:
                r[k] = float(r[k])
        return r

    return jsonify({'trips': [norm(r) for r in rows]})

@app.route('/api/latest_trip')
@login_required
def api_latest_trip():
    cur = mysql.connection.cursor()
    cur.execute("""
        SELECT * FROM Trips
        WHERE user_id=%s AND status <> 'cancelled'
        ORDER BY requested_at DESC LIMIT 1
    """, (session['user_id'],))
    t = cur.fetchone()
    cur.close()

    def norm(r):
        if not r: return None
        r = dict(r)
        for k in ("requested_at", "picked_up_at", "dropped_off_at", "last_telemetry_at"):
            r[k] = _dt(r.get(k))
        for k in ("distance_km", "fare", "pickup_lat", "pickup_lng", "dropoff_lat", "dropoff_lng", "current_lat", "current_lng"):
            if r.get(k) is not None:
                r[k] = float(r[k])
        return r

    return jsonify({'trip': norm(t)})

@app.route('/api/review', methods=['POST'])
@login_required
def add_review():
    d = request.json
    tid, rate, com = d.get('trip_id'), d.get('rating'), d.get('comment', '')
    if not (tid and rate):
        return jsonify({'error': '缺少 trip_id 或 rating'}), 400
    cur = mysql.connection.cursor()
    cur.execute(
        "INSERT INTO Reviews(trip_id, user_id, rating, comment) VALUES(%s, %s, %s, %s)",
        (tid, session['user_id'], rate, com)
    )
    mysql.connection.commit()
    cur.close()
    return jsonify({'success': True})

@app.route('/api/reviews')
@login_required
def get_reviews():
    cur = mysql.connection.cursor()
    cur.execute("""
        SELECT R.review_id, R.trip_id, R.rating, R.comment, R.created_at,
               T.pickup_lat, T.pickup_lng, T.dropoff_lat, T.dropoff_lng
        FROM Reviews R
        JOIN Trips T USING(trip_id)
        WHERE R.user_id = %s
        ORDER BY R.created_at DESC
    """, (session['user_id'],))
    r = cur.fetchall()
    cur.close()
    return jsonify({'reviews': r})

# === Wallet summary ===
# === Wallet summary ===
@app.get('/api/wallet_summary')
@login_required
def api_wallet_summary():
    uid = session['user_id']
    bal = _wallet_balance(uid)
    agg = _wallet_agg(uid)
    resp = jsonify({
        "success": True,
        # 現有
        "balance_points": bal,
        # 兼容別名
        "balance": bal,
        "wallet": {"balance": bal},
        # 其他欄位
        "rate": POINT_RATE_NT_PER_POINT,
        "total_in": int(agg["total_in"] or 0),
        "total_out": int(agg["total_out"] or 0),
        "last_activity": (agg["last_ts"].strftime("%Y-%m-%d %H:%M:%S") if agg["last_ts"] else None)
    })
    # 強化避免快取/共用
    resp.headers['Cache-Control'] = 'no-store, max-age=0'
    resp.headers['Vary'] = 'Cookie'
    return resp

# === Wallet ledger ===
# === Wallet ledger ===
@app.get('/api/wallet_ledger')
@login_required
def api_wallet_ledger():
    uid = session['user_id']
    try:
        limit = int(request.args.get('limit', 30))
    except Exception:
        limit = 30
    limit = max(1, min(limit, 200))

    cur = mysql.connection.cursor()
    cur.execute("""
        SELECT ledger_id, kind, points, amount_twd, payment_id, ref_trip_id, note, created_at
        FROM Wallet_Ledger
        WHERE user_id=%s
        ORDER BY ledger_id DESC
        LIMIT %s
    """, (uid, limit))
    rows = cur.fetchall()
    cur.close()

    out = [{
        "ledger_id": r["ledger_id"],
        "kind": r["kind"],
        "points": int(r["points"]),
        "amount_twd": int(r["amount_twd"]) if r["amount_twd"] is not None else None,
        "payment_id": r.get("payment_id"),
        "ref_trip_id": r.get("ref_trip_id"),
        "note": r.get("note"),
        "created_at": r["created_at"].strftime("%Y-%m-%d %H:%M:%S")
    } for r in rows]

    # 關鍵：多回幾個別名，避免前端鍵名不一致
    return jsonify({
        "success": True,
        "items": out,          # 新鍵
        "ledger": out,         # 相容舊鍵
        "data": out,           # 再加一個常見鍵
        "count": len(out)
    })
# 路由別名：相容前端呼叫 /api/wallet/ledger
app.add_url_rule('/api/wallet/ledger', 'api_wallet_ledger_alias', api_wallet_ledger, methods=['GET'])

# === Wallet top-up ===
@app.post('/api/wallet_topup')
@login_required
def api_wallet_topup():
    d = request.get_json(force=True) or {}

    # 兩種鍵名都支援：points / amount_points
    try:
        pts = int(d.get("points") or d.get("amount_points") or 0)
    except Exception:
        pts = 0
    if pts <= 0:
        return jsonify(success=False, error="points > 0"), 400

    uid = session['user_id']

    # 兩種鍵名都支援：payment_id / method_id
    raw = d.get("payment_id", d.get("method_id"))
    pay_id = None
    if raw is not None:
        s = str(raw).strip()
        if s != "" and s.lower() not in ("null", "none", "nan"):
            try:
                pay_id = int(float(s))  # 兼容 "2" / 2 / "2.0"
            except Exception:
                pay_id = None  # 非數字一律視為未指定

    # 若指定了 payment_id，就檢查是否屬於本人
    if pay_id is not None and not _payment_belongs_to(uid, pay_id):
        return jsonify(success=False, error="付款方式不存在或不屬於你"), 404

    nt = int(round(pts * POINT_RATE_NT_PER_POINT))
    try:
        new_bal = wallet_change(
            uid, +pts, reason="topup",
            ref_trip_id=None,
            meta={"rate": POINT_RATE_NT_PER_POINT},
            payment_id=pay_id, amount_twd=nt
        )
        return jsonify(
            success=True,
            added_points=pts,
            balance_points=int(new_bal),   # 直接回新的餘額
            wallet_balance=int(new_bal),
            charged_nt=nt
        )
    except Exception as e:
        app.logger.exception("wallet_topup failed: %s", e)
        # best-effort 回傳目前餘額，避免前端完全沒資訊
        try:
            cur = mysql.connection.cursor()
            cur.execute("SELECT balance FROM Wallets WHERE user_id=%s", (uid,))
            bal_now = int((cur.fetchone() or {}).get("balance") or 0)
            cur.close()
        except Exception:
            bal_now = None
        return jsonify(success=False, error="internal_error", balance=bal_now), 500

# 路由別名（相容舊前端）
app.add_url_rule('/api/topup', 'api_topup_alias', api_wallet_topup, methods=['POST'])
app.add_url_rule('/api/wallet/topup', 'api_wallet_topup_slash_alias', api_wallet_topup, methods=['POST'])

# === Auto top-up ===
@app.get('/api/auto_topup')
@login_required
def api_auto_topup_get():
    uid = session['user_id']
    cur = mysql.connection.cursor()
    cur.execute("SELECT enabled, threshold_points, amount_points, payment_id FROM Auto_Topup WHERE user_id=%s", (uid,))
    r = cur.fetchone()
    cur.close()
    if not r:
        return jsonify(success=True, enabled=False, threshold_points=None, amount_points=None,
                       payment_id=_user_default_payment_id(uid))
    effective_pid = r["payment_id"] if r["payment_id"] is not None else _user_default_payment_id(uid)
    return jsonify(success=True,
                   enabled=bool(r["enabled"]),
                   threshold_points=(int(r["threshold_points"]) if r["threshold_points"] is not None else None),
                   amount_points=(int(r["amount_points"]) if r["amount_points"] is not None else None),
                   payment_id=(int(effective_pid) if effective_pid is not None else None))

@app.put('/api/auto_topup')
@login_required
def api_auto_topup_put():
    d = request.get_json(force=True) or {}
    uid = session['user_id']
    enabled = bool(d.get("enabled", False))
    thr = d.get("threshold_points")
    amt = d.get("amount_points")
    pay = d.get("payment_id")

    def _intval(x):
        try: return int(x)
        except Exception: return None

    thr = _intval(thr)
    amt = _intval(amt)
    pay = _intval(pay)

    if enabled:
        if thr is None or thr <= 0 or amt is None or amt <= 0:
            return jsonify(success=False, error="門檻與每次加值需為正整數"), 400
        if pay and not _payment_belongs_to(uid, pay):
            return jsonify(success=False, error="付款方式不存在或不屬於你"), 404
        if pay is None:
            pay = _user_default_payment_id(uid)

    cur = mysql.connection.cursor()
    try:
        cur.execute("""
            INSERT INTO Auto_Topup (user_id, enabled, threshold_points, amount_points, payment_id, updated_at)
            VALUES (%s,%s,%s,%s,%s,NOW())
            ON DUPLICATE KEY UPDATE
              enabled=VALUES(enabled),
              threshold_points=VALUES(threshold_points),
              amount_points=VALUES(amount_points),
              payment_id=VALUES(payment_id),
              updated_at=NOW()
        """, (uid, int(enabled), thr, amt, pay))
        mysql.connection.commit()
    except Exception as e:
        mysql.connection.rollback()
        return jsonify(success=False, error=str(e)), 500
    finally:
        cur.close()

    return jsonify(success=True)

# === 更新個人資料 ===
@app.route('/api/profile', methods=['PUT'])
@login_required
def api_update_profile():
    data = request.get_json(force=True) or {}
    name  = (data.get('name') or '').strip()
    email = (data.get('email') or '').strip()
    phone = (data.get('phone') or '').strip()

    if len(name) < 2:
        return jsonify(success=False, error='姓名至少 2 個字'), 400
    if not email or '@' not in email or '.' not in email:
        return jsonify(success=False, error='Email 格式不正確'), 400
    if phone and sum(ch.isdigit() for ch in phone) < 8:
        return jsonify(success=False, error='電話長度看起來不正確'), 400

    uid = session['user_id']
    cur = mysql.connection.cursor()

    cur.execute("SELECT 1 FROM Users WHERE email=%s AND user_id<>%s", (email, uid))
    if cur.fetchone():
        cur.close()
        return jsonify(success=False, error='此 Email 已被使用'), 409

    if phone:
        cur.execute("SELECT 1 FROM Users WHERE phone=%s AND user_id<>%s", (phone, uid))
        if cur.fetchone():
            cur.close()
            return jsonify(success=False, error='此電話已被使用'), 409

    cur.execute("UPDATE Users SET name=%s, email=%s, phone=%s WHERE user_id=%s",
                (name, email, phone, uid))
    mysql.connection.commit()
    cur.close()

    session['name'] = name
    return jsonify(success=True, user={'name': name, 'email': email, 'phone': phone or ''})

# === 變更密碼 ===
@app.route('/api/change_password', methods=['POST'])
@login_required
def api_change_password():
    data = request.get_json(force=True) or {}
    cur_pw = (data.get('current_password') or '').strip()
    new_pw = (data.get('new_password') or '').strip()

    cur = mysql.connection.cursor()
    cur.execute("SELECT password_hash FROM Users WHERE user_id=%s", (session['user_id'],))
    row = cur.fetchone()
    cur.close()
    if not row:
        return jsonify(success=False, error='user not found'), 404

    pw_hash = row['password_hash'].encode()
    if not bcrypt.checkpw(cur_pw.encode(), pw_hash):
        return jsonify(success=False, error='current password incorrect'), 400
    if not password_ok(new_pw):
        return jsonify(success=False, error='新密碼需至少 8 碼且包含三種以上字元類型'), 400
    if bcrypt.checkpw(new_pw.encode(), pw_hash):
        return jsonify(success=False, error='新密碼不可與目前密碼相同'), 400

    new_hash = bcrypt.hashpw(new_pw.encode(), bcrypt.gensalt()).decode()
    cur = mysql.connection.cursor()
    cur.execute("UPDATE Users SET password_hash=%s WHERE user_id=%s", (new_hash, session['user_id']))
    mysql.connection.commit()
    cur.close()
    return jsonify(success=True)

# --- Payment Methods APIs ---
@app.route('/payments')
@login_required
def payments_page():
    return render_template('payment_methods.html')

@app.route('/api/payment_methods')
@login_required
def get_payment_methods():
    cur = mysql.connection.cursor()
    cur.execute("""
        SELECT payment_id, method_type, provider_name, account_number,
               RIGHT(account_number, 4) AS last4,
               expiration_date, is_default
        FROM PaymentMethods
        WHERE user_id = %s
        ORDER BY is_default DESC, created_at DESC
    """, (session['user_id'],))
    rows = cur.fetchall()
    cur.close()

    def norm_type(s: str) -> str:
        s = (s or '').lower()
        if 'wallet' in s: return 'wallet'
        if 'card' in s or 'credit' in s: return 'credit_card'
        return s or 'credit_card'

    def ym(d):
        if not d: return None
        try:
            return d.strftime('%Y-%m')
        except Exception:
            return None

    out = []
    for r in rows:
        exp = r.get('expiration_date')
        last4 = r.get('last4') or (r.get('account_number') or '')[-4:]
        mtype = norm_type(r.get('method_type'))

        out.append({
            # 舊鍵（保留）
            'payment_id': r['payment_id'],
            'method_type': r['method_type'],
            'account_number': r.get('account_number'),
            'last4': last4,
            'expiration_date': (exp.strftime('%Y-%m-%d') if exp else None),
            'is_default': bool(r['is_default']),
            'provider_name': r.get('provider_name'),

            # 新鍵（前端新版使用）
            'id': r['payment_id'],
            'type': mtype,
            'account_last4': last4,
            'expiration_ym': ym(exp),
            'provider': r.get('provider_name'),
        })
    return jsonify({'methods': out})

# 設為預設付款方式（別名：/api/payment_method/default，body: {method_id|payment_id}）
@app.put('/api/payment_method/default')
@login_required
def set_default_payment_method_alias():
    uid = session['user_id']
    d = request.get_json(silent=True) or {}
    try:
        payment_id = int(d.get('method_id') or d.get('payment_id') or 0)
    except Exception:
        payment_id = 0
    if not payment_id:
        return jsonify({'error': 'missing method_id'}), 400

    cur = mysql.connection.cursor()
    cur.execute("""
        SELECT 1 FROM PaymentMethods
        WHERE payment_id=%s AND user_id=%s
        LIMIT 1
    """, (payment_id, uid))
    row = cur.fetchone()
    if not row:
        cur.close()
        return jsonify({'error': '付款方式不存在或不屬於你'}), 404
    try:
        cur.execute("UPDATE PaymentMethods SET is_default = FALSE WHERE user_id = %s", (uid,))
        cur.execute("""
            UPDATE PaymentMethods
            SET is_default = TRUE
            WHERE payment_id = %s AND user_id = %s
        """, (payment_id, uid))
        mysql.connection.commit()
        return jsonify({'success': True})
    except Exception as e:
        mysql.connection.rollback()
        return jsonify({'error': str(e)}), 500
    finally:
        cur.close()

@app.get('/api/wallet')
@login_required
def api_wallet_basic():
    uid = session['user_id']
    bal = _wallet_balance(uid)
    resp = jsonify({
        'success': True,
        'rate': POINT_RATE_NT_PER_POINT,
        'balance_points': bal,
        'balance': bal,
        'wallet': {'balance': bal},
    })
    resp.headers['Cache-Control'] = 'no-store, max-age=0'
    resp.headers['Vary'] = 'Cookie'
    return resp

@app.route('/api/payment_method', methods=['POST'])
@login_required
def add_payment_method():
    d = request.get_json(silent=True) or request.form.to_dict() or {}
    uid = session['user_id']

    mtype = (d.get('method_type') or d.get('type') or d.get('method') or '').strip()
    provider = (d.get('provider_name') or d.get('provider') or d.get('brand') or '').strip() or None

    raw_acct = (d.get('account_number') or d.get('card_number') or
                d.get('number') or d.get('account') or '').strip()
    acct = re.sub(r'[\s-]', '', raw_acct)

    def parse_exp(dct):
        whole = (dct.get('expiration_date') or dct.get('expiry') or dct.get('exp') or '').strip()
        if whole:
            m = re.search(r'(?P<y>\d{2,4}).*?(?P<m>1[0-2]|0?[1-9])', whole)
            if m:
                y = m.group('y')
                if len(y) == 2:
                    y = '20' + y
                mm = int(m.group('m'))
                return f'{y}-{mm:02d}-01'
            if re.fullmatch(r'\d{4}[-/]\d{2}', whole):
                y, mm = re.split(r'[-/]', whole)
                return f'{y}-{int(mm):02d}-01'
            if re.fullmatch(r'\d{6}', whole):
                return f'{whole[:4]}-{int(whole[4:]):02d}-01'
        mm = (dct.get('exp_month') or dct.get('expiry_month') or dct.get('month') or '').strip()
        yy = (dct.get('exp_year')  or dct.get('expiry_year')  or dct.get('year')  or '').strip()
        if mm and yy:
            mm = int(re.sub(r'\D', '', mm) or 0)
            y  = re.sub(r'\D', '', yy)
            if len(y) == 2:
                y = '20' + y
            if 1 <= mm <= 12 and len(y) == 4:
                return f'{y}-{mm:02d}-01'
        return None

    exp = parse_exp(d)

    raw_def = str(d.get('is_default', '')).lower()
    is_default = raw_def in ('1', 'true', 'on', 'yes', 'y')

    if not (mtype and acct):
        return jsonify({'error': '付款方式不完整'}), 400
    if mtype.lower() in ('credit_card', 'card', 'credit') and not re.fullmatch(r'\d{12,19}', acct):
        return jsonify({'error': '卡號格式不正確'}), 400

    cur = mysql.connection.cursor()
    try:
        if is_default:
            cur.execute("UPDATE PaymentMethods SET is_default = FALSE WHERE user_id = %s", (uid,))
        cur.execute("""
            INSERT INTO PaymentMethods
              (user_id, method_type, provider_name, account_number, expiration_date, is_default)
            VALUES (%s, %s, %s, %s, %s, %s)
        """, (uid, mtype, provider, acct, exp, is_default))
        mysql.connection.commit()
        return jsonify({'success': True})
    except Exception as e:
        mysql.connection.rollback()
        return jsonify({'error': str(e)}), 500
    finally:
        cur.close()

@app.route('/api/payment_method/<int:payment_id>', methods=['DELETE'])
@login_required
def delete_payment_method(payment_id):
    cur = mysql.connection.cursor()
    cur.execute(
        "DELETE FROM PaymentMethods WHERE payment_id = %s AND user_id = %s",
        (payment_id, session['user_id'])
    )
    mysql.connection.commit()
    cur.close()
    return jsonify({'success': True})

@app.route('/api/payment_method/<int:payment_id>/default', methods=['PUT'])
@login_required
def set_default_payment_method(payment_id):
    uid = session['user_id']
    cur = mysql.connection.cursor()
    cur.execute("""
        SELECT payment_id FROM PaymentMethods
        WHERE payment_id = %s AND user_id = %s
        LIMIT 1
    """, (payment_id, uid))
    row = cur.fetchone()
    if not row:
        cur.close()
        return jsonify({'error': '付款方式不存在或不屬於你'}), 404
    try:
        cur.execute("UPDATE PaymentMethods SET is_default = FALSE WHERE user_id = %s", (uid,))
        cur.execute("""
            UPDATE PaymentMethods
            SET is_default = TRUE
            WHERE payment_id = %s AND user_id = %s
        """, (payment_id, uid))
        mysql.connection.commit()
        return jsonify({'success': True})
    except Exception as e:
        mysql.connection.rollback()
        return jsonify({'error': str(e)}), 500
    finally:
        cur.close()

@app.route('/api/trip_stats')
@login_required
def trip_stats():
    stats = get_trip_stats(session['user_id'])
    labels = [row['trip_date'].strftime('%m/%d') for row in reversed(stats)]
    data = [row['count'] for row in reversed(stats)]
    return jsonify({'labels': labels, 'data': data})

@app.route('/reviews')
@login_required
def reviews_page():
    return render_template('reviews.html')

# === 公開：地理/路線 API（估價用） ===
@app.route('/api/geocode')
def geocode():
    q = request.args.get('q')
    if not q:
        return jsonify({'error': 'Missing query'}), 400
    key = os.environ.get('ORS_API_KEY')
    if not key:
        return jsonify({'error': 'Missing ORS_API_KEY'}), 500
    url = f'https://api.openrouteservice.org/geocode/search?api_key={key}&text={q}&size=1'
    try:
        res = requests.get(url, timeout=10).json()
        lng, lat = res['features'][0]['geometry']['coordinates']
        return jsonify({'lng': lng, 'lat': lat})
    except Exception as e:
        return jsonify({'error': 'geocode fail', 'detail': str(e)}), 500

@app.route('/api/available_vehicles')
@login_required
def available_vehicles():
    """用資料庫中的實際座標回傳可用車，距離=車→使用者的直線距離（km）"""
    try:
        lat = float(request.args.get('lat', 0))
        lng = float(request.args.get('lng', 0))
    except Exception:
        lat, lng = 0.0, 0.0

    cur = mysql.connection.cursor()
    cur.execute("""
        SELECT
            V.vehicle_id, V.owner_id, V.plate_number, V.model,
            V.battery_capacity_kWh, V.current_charge_percent, V.status,
            V.location_lat, V.location_lng,
            O.name AS owner_name, O.phone AS owner_phone, O.email AS owner_email,
            ROUND((
                SELECT AVG(R.rating)
                FROM Reviews R
                JOIN Trips T2 ON T2.trip_id = R.trip_id
                WHERE T2.vehicle_id = V.vehicle_id
            ), 2) AS avg_rating,
            (
                SELECT COUNT(*)
                FROM Reviews R
                JOIN Trips T2 ON T2.trip_id = R.trip_id
                WHERE T2.vehicle_id = V.vehicle_id
            ) AS review_count
        FROM Vehicles V
        JOIN Owners  O ON O.owner_id = V.owner_id
        WHERE V.status IN ('available','on_trip')
        ORDER BY V.vehicle_id ASC
        LIMIT 20
    """)
    rows = cur.fetchall()
    cur.close()

    vehicles = []
    for v in rows:
        vlat = float(v["location_lat"]) if v["location_lat"] is not None else 0.0
        vlng = float(v["location_lng"]) if v["location_lng"] is not None else 0.0
        dkm = haversine_km(lat, lng, vlat, vlng)
        vehicles.append({
            'vehicle_id': v['vehicle_id'],
            'owner_id': v['owner_id'],
            'plate_number': v['plate_number'],
            'model': v['model'],
            'battery_capacity_kWh': float(v['battery_capacity_kWh']) if v['battery_capacity_kWh'] is not None else None,
            'current_charge_percent': float(v['current_charge_percent']) if v['current_charge_percent'] is not None else None,
            'status': v['status'],
            'owner_name': v['owner_name'],
            'owner_phone': v['owner_phone'],
            'owner_email': v['owner_email'],
            'avg_rating': float(v['avg_rating']) if v['avg_rating'] is not None else None,
            'review_count': int(v['review_count'] or 0),
            'location_lat': vlat,
            'location_lng': vlng,
            'distance_km': dkm
        })
    return jsonify({'vehicles': vehicles})

# 模擬位置更新
@app.post('/api/sim/vehicle_loc')
@login_required
def api_sim_vehicle_loc():
    d = request.get_json(force=True) or {}
    try:
        vid = int(d['vehicle_id'])
        lat = float(d['lat'])
        lng = float(d['lng'])
    except Exception:
        return jsonify(success=False, error='bad payload'), 400

    cur = mysql.connection.cursor()
    cur.execute("""
        SELECT trip_id, status FROM Trips
        WHERE user_id=%s AND vehicle_id=%s
        ORDER BY requested_at DESC LIMIT 1
    """, (session['user_id'], vid))
    t = cur.fetchone()
    if not t or t['status'] == 'completed':
        cur.close()
        return jsonify(success=False, error='no active trip for this vehicle'), 403

    new_status = (d.get('status') or '').strip() or None
    if new_status in ('on_trip','available','charging','offline'):
        cur.execute("UPDATE Vehicles SET location_lat=%s, location_lng=%s, status=%s WHERE vehicle_id=%s",
                    (lat, lng, new_status, vid))
    else:
        cur.execute("UPDATE Vehicles SET location_lat=%s, location_lng=%s WHERE vehicle_id=%s",
                    (lat, lng, vid))
    mysql.connection.commit()
    cur.close()
    return jsonify(success=True)

# 乘客按「已上車」
@app.post("/api/trip_board")
@login_required
def api_trip_board():
    d = request.get_json(silent=True) or {}
    try:
        tid = int(d.get("trip_id") or 0)
    except Exception:
        return jsonify(error="missing trip_id"), 400

    cur = mysql.connection.cursor()
    cur.execute("SELECT 1 FROM Trips WHERE trip_id=%s AND user_id=%s", (tid, session['user_id']))
    if not cur.fetchone():
        cur.close()
        return jsonify(error="trip not found"), 404

    cur.execute("UPDATE Trips SET status='ongoing', picked_up_at=NOW() WHERE trip_id=%s", (tid,))
    mysql.connection.commit()
    cur.close()
    return jsonify(success=True)

# 前端定期上報座標：同步到 Vehicles
@app.post("/api/trip_telemetry")
@login_required
def api_trip_telemetry():
    d = request.get_json(silent=True) or request.form.to_dict() or {}

    def _int(x):
        try: return int(x)
        except Exception: return None

    tid   = _int(d.get("trip_id") or d.get("tripId"))
    vid   = _int(d.get("vehicle_id") or d.get("vehicleId"))
    lat   = _num(d, "lat", "latitude")
    lng   = _num(d, "lng", "longitude")
    phase = (d.get("phase") or d.get("status") or "").strip()

    if vid is None or lat is None or lng is None:
        app.logger.warning("telemetry bad payload: %s", d)
        return jsonify(error="bad payload", need=["vehicle_id","lat","lng"]), 400

    if tid is None:
        cur = mysql.connection.cursor()
        cur.execute("""
            SELECT trip_id FROM Trips
            WHERE user_id=%s AND vehicle_id=%s
              AND status IN ('en_route','ongoing','on_trip','to_pickup','to_dropoff')
            ORDER BY requested_at DESC LIMIT 1
        """, (session['user_id'], vid))
        row = cur.fetchone()
        tid = row['trip_id'] if row else None
        cur.close()

    cur = mysql.connection.cursor()
    try:
        cur.execute("""
            UPDATE Vehicles SET location_lat=%s, location_lng=%s
            WHERE vehicle_id=%s
        """, (lat, lng, vid))

        if tid and phase in ('to_pickup','to_dropoff','en_route','ongoing'):
            cur.execute("""
                UPDATE Vehicles SET status='on_trip'
                WHERE vehicle_id=%s
            """, (vid,))

        if tid:
            try:
                cur.execute("""
                    INSERT INTO Trip_Telemetry (trip_id, vehicle_id, lat, lng, phase, created_at)
                    VALUES (%s, %s, %s, %s, %s, NOW())
                """, (tid, vid, lat, lng, phase or 'tick'))
            except Exception:
                pass

            cur.execute("""
                UPDATE Trips
                   SET status = CASE WHEN status <> 'completed' THEN 'ongoing' ELSE status END,
                       current_lat=%s, current_lng=%s, last_telemetry_at=NOW()
                 WHERE trip_id=%s
            """, (lat, lng, tid))

        mysql.connection.commit()
        app.logger.info("telemetry ok v=%s lat=%.6f lng=%.6f phase=%s tid=%s", vid, lat, lng, phase, tid)
        return jsonify(success=True)
    except Exception as e:
        mysql.connection.rollback()
        return jsonify(error=str(e)), 500
    finally:
        cur.close()

# 前端 fallback 端點別名（/api/telemetry）
app.add_url_rule('/api/telemetry', endpoint='api_telemetry_alias', view_func=api_trip_telemetry, methods=['POST'])

@app.post('/api/cancel_trip')
@login_required
def api_cancel_trip():
    d = request.get_json(force=True) or {}
    try:
        tid = int(d.get('trip_id') or 0)
    except Exception:
        return jsonify(success=False, error='missing trip_id'), 400
    vid = d.get('vehicle_id')

    conn = mysql.connection
    cur = conn.cursor()
    try:
        # 鎖定行程
        cur.execute("""
            SELECT status, vehicle_id
            FROM Trips
            WHERE trip_id=%s AND user_id=%s
            FOR UPDATE
        """, (tid, session['user_id']))
        r = cur.fetchone()
        if not r:
            cur.close()
            return jsonify(success=False, error='trip not found'), 404
        if r['status'] == 'completed':
            cur.close()
            return jsonify(success=False, error='trip already completed'), 409

        # 標記取消
        cur.execute("""
            UPDATE Trips
               SET status='cancelled',
                   dropped_off_at=COALESCE(dropped_off_at, NOW())
             WHERE trip_id=%s
        """, (tid,))

        # 車子恢復可用
        v = int(vid or r['vehicle_id'] or 0)
        if v:
            cur.execute("UPDATE Vehicles SET status='available' WHERE vehicle_id=%s", (v,))

        conn.commit()
        return jsonify(success=True, trip_id=tid)
    except Exception as e:
        conn.rollback()
        return jsonify(success=False, error=str(e)), 500
    finally:
        cur.close()

@app.route('/api/start_trip', methods=['POST'])
@login_required
def start_trip():
    d = request.get_json(force=True) or {}
    try:
        px = float(d['pickup_lat']);  py = float(d['pickup_lng'])
        dx = float(d['dropoff_lat']); dy = float(d['dropoff_lng'])
        vid = int(d['vehicle_id'])
    except Exception:
        return jsonify(error='bad payload'), 400

    dist = d.get('distance_km')
    dist = round(haversine_km(px, py, dx, dy), 2) if dist is None else float(dist)

    fare = d.get('fare')
    fare = round(BASE_FARE + PER_KM * dist, 0) if fare is None else float(fare)

    conn = mysql.connection
    cur = conn.cursor()
    try:
        cur.execute("""
            INSERT INTO Trips
              (user_id, vehicle_id, pickup_lat, pickup_lng,
               dropoff_lat, dropoff_lng, distance_km, fare, status, requested_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'en_route', NOW())
        """, (session['user_id'], vid, px, py, dx, dy, dist, fare))
        cur.execute("UPDATE Vehicles SET status='on_trip' WHERE vehicle_id = %s", (vid,))
        conn.commit()
        trip_id = cur.lastrowid
        return jsonify({'trip_id': trip_id, 'distance_km': dist, 'fare': fare})
    except Exception as e:
        conn.rollback()
        return jsonify(error=str(e)), 500
    finally:
        cur.close()


@app.get("/api/route")
def api_route():
    start = request.args.get("start")  # "lng,lat"
    end   = request.args.get("end")
    if not start or not end:
        return jsonify(ok=False, error="missing start/end"), 400

    key = os.environ.get("ORS_API_KEY")

    if key:
        try:
            r = requests.get(
                "https://api.openrouteservice.org/v2/directions/driving-car",
                params={
                    "start": start, "end": end,
                    "geometry_format": "geojson", "instructions": False
                },
                headers={"Accept": "application/json", "Authorization": key},
                timeout=12,
            )
            j = r.json()
            if r.ok and j.get("features"):
                feat = j["features"][0]
                coords = feat["geometry"]["coordinates"]  # [[lng,lat], ...]
                s = feat["properties"]["summary"]
                return jsonify(ok=True,
                    source="ors",
                    coords=[[lat, lng] for (lng, lat) in coords],
                    distance_km=round(float(s["distance"])/1000.0, 2),
                    duration_min=int(round(float(s["duration"])/60.0))
                )
            app.logger.warning("ORS %s: %s", r.status_code, str(j)[:200])
        except Exception as e:
            app.logger.warning("ORS exception: %s", e)

    try:
        u = f"https://router.project-osrm.org/route/v1/driving/{start};{end}"
        r = requests.get(u, params={"overview":"full","geometries":"geojson"}, timeout=12)
        j = r.json()
        if r.ok and j.get("routes"):
            route = j["routes"][0]
            coords = route["geometry"]["coordinates"]
            return jsonify(ok=True,
                source="osrm",
                coords=[[lat, lng] for (lng, lat) in coords],
                distance_km=round(float(route["distance"])/1000.0, 2),
                duration_min=int(round(float(route["duration"])/60.0))
            )
        app.logger.warning("OSRM fail: %s", str(j)[:200])
    except Exception as e:
        app.logger.warning("OSRM exception: %s", e)

    try:
        lng1, lat1 = map(float, start.split(","))
        lng2, lat2 = map(float, end.split(","))
        km = round(haversine_km(lat1, lng1, lat2, lng2), 2)
        mins = max(1, int(round((km/30.0)*60)))
        return jsonify(ok=True, source="haversine",
                       coords=[[lat1,lng1],[lat2,lng2]],
                       distance_km=km, duration_min=mins)
    except Exception:
        return jsonify(ok=False, error="route computation failed"), 502

# === 每月行程統計 ===
def get_monthly_trip_stats(user_id):
    cursor = mysql.connection.cursor()
    cursor.execute("""
        SELECT DATE_FORMAT(requested_at, '%%Y-%%m') AS month, COUNT(*) AS count
        FROM Trips
        WHERE user_id=%s AND status <> 'cancelled'
        GROUP BY month
        ORDER BY month ASC
    """, (user_id,))
    stats = cursor.fetchall()
    cursor.close()
    return stats

@app.route('/api/trip_stats_monthly')
@login_required
def api_trip_stats_monthly():
    stats = get_monthly_trip_stats(session['user_id'])
    labels = [row['month'] for row in stats]
    data   = [row['count'] for row in stats]
    return jsonify({'labels': labels, 'data': data})

# 編輯評論
@app.route('/api/review/<int:review_id>', methods=['PUT'])
@login_required
def update_review(review_id):
    d = request.json or {}
    try:
        rating = int(d.get('rating', 0))
    except ValueError:
        rating = 0
    comment = d.get('comment', '')

    if rating < 1 or rating > 5:
        return jsonify({'error': 'rating 需介於 1~5'}), 400

    cur = mysql.connection.cursor()
    cur.execute("SELECT user_id FROM Reviews WHERE review_id = %s", (review_id,))
    row = cur.fetchone()
    if not row:
        cur.close()
        return jsonify({'error': 'review 不存在'}), 404
    if row['user_id'] != session['user_id']:
        cur.close()
        return jsonify({'error': '無權限'}), 403

    cur.execute("UPDATE Reviews SET rating=%s, comment=%s WHERE review_id=%s",
                (rating, comment, review_id))
    mysql.connection.commit()
    cur.close()
    return jsonify({'success': True})

# 刪除評論
@app.route('/api/review/<int:review_id>', methods=['DELETE'])
@login_required
def delete_review(review_id):
    cur = mysql.connection.cursor()
    cur.execute("DELETE FROM Reviews WHERE review_id=%s AND user_id=%s",
                (review_id, session['user_id']))
    mysql.connection.commit()
    affected = cur.rowcount
    cur.close()
    if affected == 0:
        return jsonify({'error': 'review 不存在或不屬於你'}), 404
    return jsonify({'success': True})

# === NEW: Quick fare estimate (addresses or coordinates) ===
def _ors_geocode_one(q: str):
    key = os.environ.get('ORS_API_KEY')
    if not key:
        return None
    url = f"https://api.openrouteservice.org/geocode/search"
    try:
        r = requests.get(url, params={"api_key": key, "text": q, "size": 1}, timeout=10)
        j = r.json()
        lng, lat = j["features"][0]["geometry"]["coordinates"]
        label = j["features"][0]["properties"].get("label") or q
        return {"lat": float(lat), "lng": float(lng), "label": label}
    except Exception:
        return None

def _ors_route_summary(flat, flng, tlat, tlng):
    key = os.environ.get('ORS_API_KEY')
    if not key:
        return None
    url = "https://api.openrouteservice.org/v2/directions/driving-car"
    try:
        r = requests.get(
            url,
            params={"api_key": key, "start": f"{flng},{flat}", "end": f"{tlng},{tlat}"},
            timeout=12,
        )
        j = r.json()
        s = j["features"][0]["properties"]["summary"]
        return {
            "distance_km": round(float(s["distance"]) / 1000.0, 2),
            "duration_min": int(round(float(s["duration"]) / 60.0)),
        }
    except Exception:
        return None

@app.route('/api/estimate_fare')
def api_estimate_fare():
    oq = (request.args.get('from') or '').strip()
    dq = (request.args.get('to') or '').strip()
    if not oq or not dq:
        return jsonify(success=False, error='缺少 from / to'), 400

    def normalize(q: str) -> str:
        q = q.replace('臺', '台').strip()
        if re.fullmatch(r'台\s*101', q):
            return '台北101'
        return q
    oq, dq = normalize(oq), normalize(dq)

    def parse_coords(q):
        m = re.match(r'^\s*(-?\d+\.?\d*)\s*[,，]\s*(-?\d+\.?\d*)\s*$', q)
        if not m:
            return None
        lat, lng = float(m.group(1)), float(m.group(2))
        if abs(lat) > 90 or abs(lng) > 180:
            return None
        return lat, lng

    def geocode(q):
        coords = parse_coords(q)
        if coords:
            return {'lat': coords[0], 'lng': coords[1], 'display': f'{coords[0]},{coords[1]}'}
        url = 'https://nominatim.openstreetmap.org/search'
        try:
            r = requests.get(
                url,
                params={'format': 'json', 'limit': 1, 'q': q},
                headers={'User-Agent': 'InMotion/1.0 (support@inmotion.app)'},
                timeout=10
            )
            arr = r.json()
            if not arr:
                raise ValueError(f'找不到地點：{q}')
            return {'lat': float(arr[0]['lat']), 'lng': float(arr[0]['lon']), 'display': arr[0].get('display_name','')}
        except Exception as e:
            raise ValueError(str(e))

    def osrm_distance(a, b):
        url = f"https://router.project-osrm.org/route/v1/driving/{a['lng']},{a['lat']};{b['lng']},{b['lat']}?overview=false&alternatives=false&steps=false"
        r = requests.get(url, timeout=10)
        j = r.json()
        if r.ok and j.get('code') == 'Ok' and j.get('routes'):
            meters = j['routes'][0]['distance']
            secs   = j['routes'][0]['duration']
            return meters / 1000.0, round(secs / 60.0)
        raise RuntimeError('OSRM 無法取得路線')

    try:
        A = geocode(oq)
        B = geocode(dq)
    except ValueError as e:
        return jsonify(success=False, error=str(e)), 400

    try:
        km, minutes = osrm_distance(A, B)
        method = 'osrm'
    except Exception:
        km = haversine_km(A['lat'], A['lng'], B['lat'], B['lng'])
        minutes = max(1, int(round((km / 30.0) * 60)))  # 假設 30km/h
        method = 'haversine'

    fare = round(BASE_FARE + PER_KM * km)

    return jsonify(
        success=True,
        from_place=A['display'],
        to_place=B['display'],
        distance_km=round(km, 2),
        duration_min=int(minutes),
        fare=fare,
        method=method
    )

# === 車輛新增/更新/查詢 ===
@app.post("/owner/api/vehicle")
@owner_login_required
def owner_api_add_vehicle():
    d = request.get_json(force=True) or {}

    plate = (d.get("plate_number") or "").strip().upper()
    model = (d.get("model") or "").strip() or None
    cap   = _num(d, "battery_capacity_kWh", "battery_capacity_kwh")
    soc   = _num(d, "current_charge_percent")
    lat   = _num(d, "location_lat")
    lng   = _num(d, "location_lng")
    status = _canon_status(d.get("status"))

    addr  = (d.get("address") or "").strip()
    if addr and (lat is None or lng is None):
        g = _geocode_address(addr + " 台灣")
        if not g:
            return jsonify(error="找不到此地址，請再確認"), 400
        lat, lng = g["lat"], g["lng"]

    cur = mysql.connection.cursor()
    cur.execute("""
        INSERT INTO Vehicles
          (owner_id, plate_number, model, battery_capacity_kWh,
           current_charge_percent, location_lat, location_lng, status)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
    """, (session["owner_id"], plate, model, cap, soc, lat, lng, status))
    mysql.connection.commit()
    vid = cur.lastrowid
    cur.close()
    return jsonify(success=True, vehicle_id=vid)

@app.route("/owner/api/vehicle/<int:vehicle_id>", methods=["PUT", "PATCH"])
@owner_login_required
def owner_api_update_vehicle(vehicle_id):
    d = request.get_json(force=True) or {}

    if "battery_capacity_kwh" in d and "battery_capacity_kWh" not in d:
        d["battery_capacity_kWh"] = _num(d, "battery_capacity_kwh")
    if "battery_capacity_kWh" in d:
        d["battery_capacity_kWh"] = _num(d, "battery_capacity_kWh")
    if "current_charge_percent" in d:
        d["current_charge_percent"] = _num(d, "current_charge_percent")
    if "location_lat" in d:
        d["location_lat"] = _num(d, "location_lat")
    if "location_lng" in d:
        d["location_lng"] = _num(d, "location_lng")
    if "status" in d:
        d["status"] = _canon_status(d.get("status"))

    allowed = {"model","battery_capacity_kWh","current_charge_percent","location_lat","location_lng","status"}

    cur = mysql.connection.cursor()
    cur.execute("SELECT 1 FROM Vehicles WHERE vehicle_id=%s AND owner_id=%s",
                (vehicle_id, session["owner_id"]))
    if not cur.fetchone():
        cur.close()
        return jsonify(error="車輛不存在或不屬於你"), 404

    if not any(k in d for k in allowed):
        cur.close()
        return jsonify(success=True)

    sets, vals = [], []
    for k in allowed:
        if k in d:
            if k == "status" and d[k] not in ("available","on_trip","charging","offline"):
                cur.close()
                return jsonify(error="不合法的狀態"), 400
            sets.append(f"{k}=%s")
            vals.append(d[k])

    vals.extend([vehicle_id, session["owner_id"]])
    cur.execute(f"UPDATE Vehicles SET {', '.join(sets)} WHERE vehicle_id=%s AND owner_id=%s", vals)
    mysql.connection.commit()
    cur.close()
    return jsonify(success=True)

@app.route("/owner/api/vehicle/<int:vehicle_id>/status", methods=["PATCH"])
@owner_login_required
def owner_api_update_vehicle_status(vehicle_id):
    data = request.get_json(force=True) or {}
    status = (data.get("status") or "").strip()
    if status not in ("available","on_trip","charging","offline"):
        return jsonify(error="不合法的狀態"), 400

    cur = mysql.connection.cursor()
    cur.execute("SELECT status FROM Vehicles WHERE vehicle_id=%s AND owner_id=%s",
                (vehicle_id, session["owner_id"]))
    row = cur.fetchone()
    if not row:
        cur.close()
        return jsonify(error="車輛不存在或不屬於你"), 404

    if row["status"] == status:
        cur.close()
        return jsonify(success=True, status=status)

    cur.execute("UPDATE Vehicles SET status=%s WHERE vehicle_id=%s AND owner_id=%s",
                (status, vehicle_id, session["owner_id"]))
    mysql.connection.commit()
    cur.close()
    return jsonify(success=True, status=status)

@app.get("/owner/api/vehicle/<int:vehicle_id>/reviews")
@owner_login_required
def owner_api_vehicle_reviews(vehicle_id):
    cur = mysql.connection.cursor()
    cur.execute("SELECT 1 FROM Vehicles WHERE vehicle_id=%s AND owner_id=%s",
                (vehicle_id, session["owner_id"]))
    if not cur.fetchone():
        cur.close()
        return jsonify(error="車輛不存在或不屬於你"), 404

    cur.execute("""
        SELECT R.review_id, R.rating, R.comment, R.created_at,
               T.trip_id, U.name AS user_name
        FROM Reviews R
        JOIN Trips T ON T.trip_id = R.trip_id
        JOIN Users U ON U.user_id = R.user_id
        WHERE T.vehicle_id = %s
        ORDER BY R.created_at DESC
    """, (vehicle_id,))
    rows = cur.fetchall()

    cur.execute("""
        SELECT AVG(R.rating) AS avg_rating, COUNT(*) AS cnt
        FROM Reviews R
        JOIN Trips T ON T.trip_id = R.trip_id
        WHERE T.vehicle_id = %s
    """, (vehicle_id,))
    agg = cur.fetchone()
    cur.close()

    return jsonify({
        "avg_rating": round(float(agg["avg_rating"]), 2) if agg and agg["avg_rating"] is not None else None,
        "count": int(agg["cnt"]) if agg and agg["cnt"] is not None else 0,
        "reviews": [
            {
                "review_id": r["review_id"],
                "rating": int(r["rating"]),
                "comment": r.get("comment") or "",
                "created_at": r["created_at"].strftime("%Y-%m-%d %H:%M:%S"),
                "trip_id": r["trip_id"],
                "user_name": r.get("user_name") or "乘客"
            } for r in rows
        ]
    })

@app.get("/owner/api/vehicle/<int:vehicle_id>")
@owner_login_required
def owner_api_vehicle_show(vehicle_id):
    cur = mysql.connection.cursor()
    cur.execute("""
        SELECT 
          V.vehicle_id, V.owner_id, V.plate_number, V.model,
          V.battery_capacity_kWh, V.current_charge_percent,
          V.location_lat, V.location_lng, V.status,
          (SELECT AVG(R.rating)
             FROM Trips T2 JOIN Reviews R ON R.trip_id = T2.trip_id
            WHERE T2.vehicle_id = V.vehicle_id) AS avg_rating,
          (SELECT COUNT(*)
             FROM Trips T3 JOIN Reviews R2 ON R2.trip_id = T3.trip_id
            WHERE T3.vehicle_id = V.vehicle_id) AS review_count
        FROM Vehicles V
        WHERE V.vehicle_id = %s AND V.owner_id = %s
        LIMIT 1
    """, (vehicle_id, session["owner_id"]))
    v = cur.fetchone()
    if not v:
        cur.close()
        return jsonify(success=False, error="not_found"), 404

    cur.execute("""
        SELECT trip_id, distance_km, fare, status, requested_at
        FROM Trips
        WHERE vehicle_id = %s
        ORDER BY requested_at DESC
        LIMIT 1
    """, (vehicle_id,))
    t = cur.fetchone()
    cur.close()

    vehicle = {
        "vehicle_id": v["vehicle_id"],
        "plate_number": v["plate_number"],
        "model": v.get("model"),
        "battery_capacity_kWh": float(v["battery_capacity_kWh"]) if v["battery_capacity_kWh"] is not None else None,
        "current_charge_percent": float(v["current_charge_percent"]) if v["current_charge_percent"] is not None else None,
        "location_lat": float(v["location_lat"]) if v["location_lat"] is not None else None,
        "location_lng": float(v["location_lng"]) if v["location_lng"] is not None else None,
        "status": v["status"],
        "avg_rating": round(float(v["avg_rating"]), 2) if v["avg_rating"] is not None else None,
        "review_count": int(v["review_count"] or 0),
    }
    last_trip = None
    if t:
        last_trip = {
            "trip_id": t["trip_id"],
            "distance_km": float(t["distance_km"]) if t["distance_km"] is not None else None,
            "fare": float(t["fare"]) if t["fare"] is not None else None,
            "status": t["status"],
            "requested_at": t["requested_at"].strftime("%Y-%m-%d %H:%M:%S"),
        }
    return jsonify(success=True, vehicle=vehicle, last_trip=last_trip)

@app.get("/owner/api/vehicle/<int:vehicle_id>/recent_trips")
@owner_login_required
def owner_api_vehicle_recent_trips(vehicle_id):
    cur = mysql.connection.cursor()
    cur.execute("SELECT 1 FROM Vehicles WHERE vehicle_id=%s AND owner_id=%s",
                (vehicle_id, session["owner_id"]))
    if not cur.fetchone():
        cur.close()
        return jsonify(success=False, error="forbidden"), 403

    limit = request.args.get("limit", "5")
    try:
        limit = max(1, min(int(limit), 50))
    except ValueError:
        limit = 5

    cur.execute("""
        SELECT T.trip_id, T.vehicle_id, T.distance_km, T.fare, T.status, T.requested_at,
               V.plate_number, V.model
        FROM Trips T
        JOIN Vehicles V ON V.vehicle_id = T.vehicle_id
        WHERE T.vehicle_id = %s
        ORDER BY T.requested_at DESC
        LIMIT %s
    """, (vehicle_id, limit))
    rows = cur.fetchall()
    cur.close()

    trips = [{
        "trip_id": r["trip_id"],
        "vehicle_id": r["vehicle_id"],
        "plate_number": r.get("plate_number"),
        "model": r.get("model"),
        "distance_km": float(r["distance_km"]) if r["distance_km"] is not None else None,
        "fare": float(r["fare"]) if r["fare"] is not None else None,
        "status": r["status"],
        "requested_at": r["requested_at"].strftime("%Y-%m-%d %H:%M:%S"),
    } for r in rows]

    return jsonify(success=True, trips=trips)

# 全部 API 回應加 no-store
@app.after_request
def add_no_store(resp):
    if request.path.startswith(('/owner/api/', '/api/', '/admin/api/')):
        resp.headers['Cache-Control'] = 'no-store, max-age=0'
        resp.headers.setdefault('Vary', 'Cookie')
    return resp

# 扣點 API（行程支付）
@app.post("/api/wallet_spend")
@login_required
def api_wallet_spend():
    d = request.get_json(silent=True) or {}
    try:
        need = int(d.get("points") or d.get("fare") or 0)
    except Exception:
        need = 0
    trip_id = d.get("trip_id")
    uid = session["user_id"]

    if need <= 0:
        return jsonify(success=False, error="invalid_points"), 400

    conn = mysql.connection
    cur = conn.cursor()
    new_bal = None  # 先宣告，避免未賦值時被引用
    try:
        cur.execute("START TRANSACTION")

        # 若指定了 trip_id：先把 trip 鎖住並補齊 paid_with/paid_amount（避免早退時沒更新）
        if trip_id:
            cur.execute("""
                SELECT paid_with, paid_amount
                FROM Trips
                WHERE trip_id=%s AND user_id=%s
                FOR UPDATE
            """, (trip_id, uid))
            t = cur.fetchone()
            if t:
                if (t["paid_with"] in (None, 'none')) or int(t["paid_amount"] or 0) == 0:
                    cur.execute("""
                        UPDATE Trips
                           SET paid_with='points',
                               paid_amount=%s
                         WHERE trip_id=%s AND user_id=%s
                    """, (need, trip_id, uid))

            # 冪等：已扣過直接回，但也要保證 paid_with 已被補齊
            cur.execute("""
                SELECT 1 FROM Wallet_Ledger
                 WHERE user_id=%s AND kind='spend' AND ref_trip_id=%s
                 LIMIT 1
            """, (uid, trip_id))
            if cur.fetchone():
                conn.commit()
                return jsonify(success=True, already_charged=True,
                               balance=_wallet_balance(uid))

        # 扣點
        new_bal = wallet_change(
            uid, -need, reason="ride_fare",
            ref_trip_id=(int(trip_id) if trip_id else None),
            idempotency_key=(f"ride_fare:{trip_id}" if trip_id else None),
            meta={"fare": int(need)},
            cur=cur, autocommit=False
        )

        # 再保險：成功扣點後也更新一次 Trip
        if trip_id:
            cur.execute("""
                UPDATE Trips
                   SET paid_with='points',
                       paid_amount=CASE
                         WHEN paid_amount IS NULL OR paid_amount=0 THEN %s
                         ELSE paid_amount END
                 WHERE trip_id=%s AND user_id=%s
            """, (need, trip_id, uid))

        conn.commit()
        return jsonify(success=True, spent=int(need), balance=int(new_bal))

    except ValueError as ve:
        conn.rollback()
        if str(ve) == "insufficient_points":
            cur.execute("SELECT balance FROM Wallets WHERE user_id=%s", (uid,))
            bal_now = int((cur.fetchone() or {}).get("balance") or 0)
            return jsonify(error="insufficient_points", balance=bal_now), 402
        return jsonify(success=False, error=str(ve)), 400

    except Exception as e:
        conn.rollback()
        app.logger.exception("wallet_spend failed: %s", e)
        # best-effort 回目前餘額，讓前端能顯示提示
        try:
            cur.execute("SELECT balance FROM Wallets WHERE user_id=%s", (uid,))
            bal_now = int((cur.fetchone() or {}).get("balance") or 0)
        except Exception:
            bal_now = None
        return jsonify(success=False, error="internal_error", balance=bal_now), 500

    finally:
        cur.close()

# ==== 乘客發起退款 ====
@app.post('/api/refund_request')
@login_required
def api_refund_request_user():
    d = request.get_json(force=True) or {}
    try:
        tid = int(d.get('trip_id') or 0)
    except Exception:
        return jsonify(success=False, error='missing trip_id'), 400
    reason = (d.get('reason') or '').strip()
    want_twd    = _num(d, 'amount_twd')
    want_points = _num(d, 'points', 'amount_points')

    cur = mysql.connection.cursor()
    # 驗證行程所有權
    cur.execute("SELECT trip_id, user_id, paid_with, paid_amount FROM Trips WHERE trip_id=%s", (tid,))
    t = cur.fetchone()
    if not t or t['user_id'] != session['user_id']:
        cur.close()
        return jsonify(success=False, error='trip not found'), 404

    # 已有未結退款就不要重複建
    cur.execute("""SELECT 1 FROM Refund_Requests 
                   WHERE trip_id=%s AND status IN ('pending','on_hold')""", (tid,))
    if cur.fetchone():
        cur.close()
        return jsonify(success=False, error='refund already requested'), 409

    cur.execute("""
        INSERT INTO Refund_Requests
          (trip_id, payment_id, requested_by_role, requested_by_user_id,
           reason, requested_refund_twd, requested_refund_points)
        VALUES (%s,
                (SELECT payment_id FROM Payments WHERE trip_id=%s AND status='success' ORDER BY paid_at DESC LIMIT 1),
                'user', %s, %s, %s, %s)
    """, (tid, tid, session['user_id'], reason or None, want_twd, want_points))
    mysql.connection.commit()
    cur.close()
    return jsonify(success=True)

# ==== 車主發起退款（例如車況異常、行程爭議）====
@app.post('/owner/api/refund_request')
@owner_login_required
def owner_api_refund_request():
    d = request.get_json(force=True) or {}
    try:
        tid = int(d.get('trip_id') or 0)
    except Exception:
        return jsonify(success=False, error='missing trip_id'), 400
    reason = (d.get('reason') or '').strip()
    want_twd    = _num(d, 'amount_twd')
    want_points = _num(d, 'points', 'amount_points')

    cur = mysql.connection.cursor()
    # 驗證該 trip 的車輛屬於這位車主
    cur.execute("""
        SELECT T.trip_id, V.owner_id
        FROM Trips T JOIN Vehicles V ON V.vehicle_id=T.vehicle_id
        WHERE T.trip_id=%s
    """, (tid,))
    row = cur.fetchone()
    if not row or row['owner_id'] != session['owner_id']:
        cur.close()
        return jsonify(success=False, error='forbidden'), 403

    cur.execute("""SELECT 1 FROM Refund_Requests 
                   WHERE trip_id=%s AND status IN ('pending','on_hold')""", (tid,))
    if cur.fetchone():
        cur.close()
        return jsonify(success=False, error='refund already requested'), 409

    cur.execute("""
        INSERT INTO Refund_Requests
          (trip_id, payment_id, requested_by_role, requested_by_owner_id,
           reason, requested_refund_twd, requested_refund_points)
        VALUES (%s,
                (SELECT payment_id FROM Payments WHERE trip_id=%s AND status='success' ORDER BY paid_at DESC LIMIT 1),
                'owner', %s, %s, %s, %s)
    """, (tid, tid, session['owner_id'], reason or None, want_twd, want_points))
    mysql.connection.commit()
    cur.close()
    return jsonify(success=True)

# ==== 乘客查看自己的退款單 =====
@app.get('/api/my_refunds')
@login_required
def api_my_refunds():
    cur = mysql.connection.cursor()
    cur.execute("""
        SELECT rr.*, t.paid_with, t.paid_amount, t.requested_at
        FROM Refund_Requests rr
        JOIN Trips t ON t.trip_id=rr.trip_id
        WHERE rr.requested_by_user_id=%s
        ORDER BY rr.created_at DESC
    """, (session['user_id'],))
    rows = cur.fetchall()
    cur.close()
    return jsonify({'items': rows})

# ==== 車主查看自己的退款單 =====
@app.get('/owner/api/my_refunds')
@owner_login_required
def owner_my_refunds():
    cur = mysql.connection.cursor()
    cur.execute("""
        SELECT rr.*, t.paid_with, t.paid_amount, t.requested_at
        FROM Refund_Requests rr
        JOIN Trips t ON t.trip_id=rr.trip_id
        WHERE rr.requested_by_owner_id=%s
        ORDER BY rr.created_at DESC
    """, (session['owner_id'],))
    rows = cur.fetchall()
    cur.close()
    return jsonify({'items': rows})

# ==== 管理員：退款清單（可用 ?status=pending/approved/... 篩選）====
@app.get('/admin/api/refund_requests')
@admin_login_required
def admin_refund_requests():
    status = request.args.get('status')
    params = []
    where = ""
    if status:
        where = "WHERE rr.status=%s"
        params.append(status)
    cur = mysql.connection.cursor()
    cur.execute(f"""
        SELECT rr.*, 
               t.user_id, u.name AS user_name,
               t.vehicle_id, v.plate_number, o.name AS owner_name,
               t.paid_with, t.paid_amount, t.requested_at
        FROM Refund_Requests rr
        JOIN Trips t ON t.trip_id = rr.trip_id
        LEFT JOIN Users u ON u.user_id = t.user_id
        LEFT JOIN Vehicles v ON v.vehicle_id = t.vehicle_id
        LEFT JOIN Owners o ON o.owner_id = v.owner_id
        {where}
        ORDER BY rr.created_at DESC
        LIMIT 300
    """, tuple(params))
    rows = cur.fetchall()
    cur.close()
    return jsonify({'items': rows})

# --- 共用：真正執行退款決策 ---
def _apply_admin_refund_decision(rrid, action, note=None, appr_twd=None, appr_points=None):
    """
    action: 'approve' | 'reject' | 'hold'
    """
    conn = mysql.connection
    cur = conn.cursor()
    try:
        # 取 refund + trip 資訊並鎖行
        cur.execute("""
            SELECT rr.*, t.user_id, t.paid_with, t.paid_amount, t.trip_id
            FROM Refund_Requests rr
            JOIN Trips t ON t.trip_id = rr.trip_id
            WHERE rr.refund_request_id=%s FOR UPDATE
        """, (rrid,))
        rr = cur.fetchone()
        if not rr:
            cur.close()
            return jsonify(success=False, error='refund not found'), 404

        # ===== 狀態切換（hold / reject）=====
        if action == 'hold':
            cur.execute("""
                UPDATE Refund_Requests
                   SET status='on_hold', admin_id=%s, decision_note=%s, decided_at=NOW()
                 WHERE refund_request_id=%s
            """, (session['admin_id'], note, rrid))
            conn.commit()
            return jsonify(success=True, status='on_hold')

        if action == 'reject':
            cur.execute("""
                UPDATE Refund_Requests
                   SET status='rejected', admin_id=%s, decision_note=%s, decided_at=NOW()
                 WHERE refund_request_id=%s
            """, (session['admin_id'], note, rrid))
            conn.commit()
            return jsonify(success=True, status='rejected')

        if action != 'approve':
            return jsonify(success=False, error='unknown action'), 400

        # ===== approve =====
        paid_with = (rr['paid_with'] or 'none')
        uid      = rr['user_id']
        trip_id  = rr['trip_id']

        # ★ Fallback：trip 不是 points，但若有「行程扣點」的 ledger，就視為 points 付款
        if paid_with != 'points':
            cur.execute("""
                SELECT 1
                  FROM Wallet_Ledger
                 WHERE user_id=%s AND kind='spend' AND ref_trip_id=%s
                 LIMIT 1
            """, (uid, trip_id))
            if cur.fetchone():
                paid_with = 'points'
                # 補標記 Trip（避免之後再次判斷錯誤）
                cur.execute("""
                    UPDATE Trips
                       SET paid_with='points'
                     WHERE trip_id=%s AND (paid_with IS NULL OR paid_with='none')
                """, (trip_id,))

        # 預設退全部（若後端沒帶數字進來）
        if paid_with == 'points':
            if appr_points is None:
                # 先用申請點數，沒填就退 paid_amount（點）
                appr_points = int(rr['requested_refund_points'] or 0) or int(rr['paid_amount'] or 0)
        else:
            if appr_twd is None:
                # 先用申請金額，沒填就退 paid_amount（$）
                appr_twd = float(rr['requested_refund_twd'] or 0) or float(rr['paid_amount'] or 0)

        # 1) 點數退款：寫入錢包（含等值 TWD 方便前端顯示）
        if paid_with == 'points':
            pts = max(0, int(appr_points or 0))
            twd = int(round(pts * POINT_RATE_NT_PER_POINT))

            wallet_change(
                uid, +pts, reason='refund',
                ref_trip_id=trip_id,
                idempotency_key=f"refund:{rrid}",
                meta={'refund_request_id': rrid},
                amount_twd=twd,
                cur=cur, autocommit=False, force_kind='refund'
            )

            cur.execute("""
                UPDATE Refund_Requests
                   SET status='approved',
                       admin_id=%s,
                       decision_note=%s,
                       approved_refund_points=%s,
                       approved_refund_twd=%s,
                       decided_at=NOW()
                 WHERE refund_request_id=%s
            """, (session['admin_id'], note, pts, twd, rrid))

        # 2) 卡/現金退款：記 Payment_Refunds 並更新 Payments 狀態
        else:
            amt = max(0.0, float(appr_twd or 0.0))

            cur.execute("""
                SELECT payment_id, amount
                  FROM Payments
                 WHERE trip_id=%s AND status='success'
                 ORDER BY paid_at DESC
                 LIMIT 1
            """, (trip_id,))
            p = cur.fetchone()
            pay_id = p['payment_id'] if p else None

            if pay_id:
                cur.execute("""
                    INSERT INTO Payment_Refunds
                        (payment_id, trip_id, amount, status, reason, processed_at)
                    VALUES (%s, %s, %s, 'succeeded', %s, NOW())
                """, (pay_id, trip_id, amt, note))
                status = 'refunded' if amt >= float(p['amount'] or 0) else 'partial_refund'
                cur.execute("""
                    UPDATE Payments
                       SET status=%s,
                           refund_amount=COALESCE(refund_amount,0)+%s,
                           refunded_at=NOW()
                     WHERE payment_id=%s
                """, (status, amt, pay_id))

            cur.execute("""
                UPDATE Refund_Requests
                   SET status='approved',
                       admin_id=%s,
                       decision_note=%s,
                       approved_refund_twd=%s,
                       decided_at=NOW()
                 WHERE refund_request_id=%s
            """, (session['admin_id'], note, amt, rrid))

        conn.commit()
        return jsonify(success=True, status='approved')

    except Exception as e:
        conn.rollback()
        return jsonify(success=False, error=str(e)), 500
    finally:
        cur.close()

def _canon_action(a: str) -> str:
    a = (a or '').strip().lower()
    if a in ('approved', 'approve', 'ok', 'accept'): return 'approve'
    if a in ('rejected', 'reject', 'deny'):          return 'reject'
    if a in ('on_hold', 'hold'):                     return 'hold'
    return a

# === 原路徑：/admin/api/refund_requests/<id>/decision（取代舊函式） ===
@app.post('/admin/api/refund_requests/<int:rrid>/decision')
@admin_login_required
def admin_refund_decision(rrid):
    d = request.get_json(force=True) or {}
    action = _canon_action(d.get('action'))
    note   = (d.get('note') or '').strip() or None
    appr_twd    = _num(d, 'approved_refund_twd')
    appr_points = _num(d, 'approved_refund_points')
    return _apply_admin_refund_decision(rrid, action, note, appr_twd, appr_points)

# === 前端別名：/admin/api/refunds/<id>/decision（前端在用） ===
# === Aliases for old frontend paths ===
# 讓前端打 /api/refunds 也會走到現有的使用者退款 API
app.add_url_rule(
    '/api/refunds',
    endpoint='api_refunds_post_alias',
    view_func=api_refund_request_user,
    methods=['POST']
)

app.add_url_rule(
    '/admin/api/refunds/<int:rrid>/decision',
    endpoint='admin_refunds_decision_alias',
    view_func=admin_refund_decision,
    methods=['POST']
)

# ==== 管理員 KPI 總覽 ====
@app.get('/admin/api/kpis')
@admin_login_required
def admin_kpis():
    cur = mysql.connection.cursor()
    cur.execute("SELECT COUNT(1) c FROM Users");    total_users    = int(cur.fetchone()['c'] or 0)
    cur.execute("SELECT COUNT(1) c FROM Owners");   total_owners   = int(cur.fetchone()['c'] or 0)
    cur.execute("SELECT COUNT(1) c FROM Vehicles"); total_vehicles = int(cur.fetchone()['c'] or 0)
    cur.execute("SELECT COUNT(1) c FROM Trips");    total_orders   = int(cur.fetchone()['c'] or 0)
    cur.execute("SELECT COALESCE(SUM(paid_amount),0) s FROM Trips WHERE status='completed'")
    gross = float(cur.fetchone()['s'] or 0)
    cur.execute("SELECT COALESCE(SUM(approved_refund_twd),0) s FROM Refund_Requests WHERE status='approved'")
    refunds = float(cur.fetchone()['s'] or 0)
    cur.close()

    revenue = int(round(gross - refunds))

    return jsonify({
        # 目前後端用的鍵名
        'total_users': total_users,
        'total_owners': total_owners,
        'total_vehicles': total_vehicles,
        'total_orders': total_orders,
        'revenue_total_twd': revenue,

        # 供舊前端/儀表板相容的鍵名
        'users': total_users,
        'owners': total_owners,
        'vehicles': total_vehicles,
        'trips': total_orders,
        'revenue': revenue
    })

# ==== 管理員：營收時序 ====
@app.get('/admin/api/revenue_series')
@admin_login_required
def admin_revenue_series():
    period = (request.args.get('period') or 'monthly').lower()
    limit  = int(request.args.get('limit') or (30 if period=='daily' else 12))

    if period == 'daily':
        bucket = "DATE(t.requested_at)"
    elif period == 'yearly':
        bucket = "DATE_FORMAT(t.requested_at,'%%Y')"
        period = 'yearly'
    else:
        bucket = "DATE_FORMAT(t.requested_at,'%%Y-%%m')"
        period = 'monthly'

    cur = mysql.connection.cursor()
    # 完成單毛營收
    cur.execute(f"""
        SELECT {bucket} AS b, SUM(t.paid_amount) AS gross
        FROM Trips t
        WHERE t.status='completed'
        GROUP BY b
        ORDER BY b DESC
        LIMIT %s
    """, (limit,))
    rows1 = {r['b']: float(r['gross'] or 0) for r in cur.fetchall()}

    # 已核准退款（依同 bucket 分組）
    cur.execute(f"""
        SELECT {bucket} AS b, SUM(rr.approved_refund_twd) AS rf
        FROM Refund_Requests rr
        JOIN Trips t ON t.trip_id = rr.trip_id
        WHERE rr.status='approved'
        GROUP BY b
    """)
    rows2 = {r['b']: float(r['rf'] or 0) for r in cur.fetchall()}
    cur.close()

    # 合併並依時間升冪回傳（前端畫圖較自然）
    items = []
    for k in sorted(rows1.keys()):
        items.append({'bucket': k, 'revenue_twd': int(round(rows1[k] - rows2.get(k, 0.0)))})
    return jsonify({'period': period, 'items': items})

# ===== Admin overview: counts + revenue by points =====
@app.get('/admin/api/overview')
@admin_login_required
def admin_overview():
    rng = (request.args.get('range') or 'month').lower()

    now = datetime.now()
    if rng == 'day':
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        end   = start + timedelta(days=1)
        bucket_sql = "HOUR(created_at)";              label_fmt = "hour"
    elif rng == 'year':
        start = now.replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
        end   = start.replace(year=start.year + 1)
        bucket_sql = "DATE_FORMAT(created_at,'%%Y-%%m')"; label_fmt = "ym"
    elif rng == 'all':
        start = None; end = None
        bucket_sql = "DATE_FORMAT(created_at,'%%Y')";    label_fmt = "y"
    else:
        start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        end   = (start.replace(day=28) + timedelta(days=4)).replace(day=1)
        bucket_sql = "DATE(created_at)";               label_fmt = "date"

    cur = mysql.connection.cursor()

    # Top counts（不套 range）
    cur.execute("SELECT COUNT(*) c FROM Users");    users = int(cur.fetchone()['c'])
    cur.execute("SELECT COUNT(*) c FROM Owners");   owners = int(cur.fetchone()['c'])
    cur.execute("SELECT COUNT(*) c FROM Vehicles"); vehicles = int(cur.fetchone()['c'])
    cur.execute("SELECT COUNT(*) c FROM Trips");    orders = int(cur.fetchone()['c'])

    # Revenue by points（扣點）
    where = "WHERE kind='spend'"; params = []
    if start and end:
        where += " AND created_at >= %s AND created_at < %s"
        params.extend([start, end])

    cur.execute(f"SELECT COALESCE(SUM(-points),0) AS total FROM Wallet_Ledger {where}", tuple(params))
    total_points = int(cur.fetchone()['total'] or 0)

    cur.execute(f"""
        SELECT {bucket_sql} AS b, COALESCE(SUM(-points),0) AS v
          FROM Wallet_Ledger
          {where}
         GROUP BY b
         ORDER BY b ASC
    """, tuple(params))
    rows = cur.fetchall()
    cur.close()

    series_map = {str(r['b']): int(r['v'] or 0) for r in rows}
    series = []
    def add(label, value): series.append({"label": label, "value": int(value)})

    if rng == 'day':
        for h in range(24):
            add(f"{h:02d}:00", series_map.get(str(h), 0))
    elif rng == 'month':
        d = start
        while d < end:
            key = d.strftime("%Y-%m-%d")
            add(d.strftime("%m/%d"), series_map.get(key, 0))
            d += timedelta(days=1)
    elif rng == 'year':
        d = start
        while d < end:
            key = d.strftime("%Y-%m")
            add(key, series_map.get(key, 0))
            d = (d.replace(day=28) + timedelta(days=4)).replace(day=1)
    else:  # all
        for k, v in series_map.items():
            add(k, v)

    # 關鍵：把前端可能用到的鍵全部補齊（trips 等同 orders）
    return jsonify({
        "users": users,
        "owners": owners,
        "vehicles": vehicles,
        "orders": orders,
        "trips": orders,                    # ← 新增：很多前端拿的是這個鍵
        "revenue_points": total_points,
        "revenue": total_points,            # 舊鍵（點數）
        "revenue_total": total_points,      # 額外別名（保險起見）
        "revenue_total_points": total_points,
        "revenue_series": series
    })
# ===== Admin refunds 別名（把欄位名轉成前端期望）=====
@app.get('/admin/api/refunds')
@admin_login_required
def admin_refunds_alias():
    status = (request.args.get('status') or 'pending').lower()
    where = ""
    params = []
    if status and status != "all":
        where = "WHERE rr.status=%s"
        params.append(status)

    cur = mysql.connection.cursor()
    cur.execute(f"""
        SELECT
            rr.refund_request_id,
            rr.trip_id,
            rr.status,
            rr.reason,
            COALESCE(rr.approved_refund_twd, rr.requested_refund_twd) AS amount_twd,
            u.name  AS user_name,
            u.phone AS user_phone,
            o.name  AS owner_name
        FROM Refund_Requests rr
        JOIN Trips t   ON t.trip_id = rr.trip_id
        LEFT JOIN Users   u ON u.user_id = t.user_id
        LEFT JOIN Vehicles v ON v.vehicle_id = t.vehicle_id
        LEFT JOIN Owners  o ON o.owner_id = v.owner_id
        {where}
        ORDER BY rr.created_at DESC
        LIMIT 300
    """, tuple(params))
    rows = cur.fetchall()
    cur.close()

    items = [{
        "refund_id": r["refund_request_id"],
        "trip_id": r["trip_id"],
        "status": r["status"],
        "reason": r.get("reason"),
        "amount_twd": float(r["amount_twd"] or 0),
        "user_name": r.get("user_name"),
        "user_phone": r.get("user_phone"),
        "owner_name": r.get("owner_name"),
    } for r in rows]

    return jsonify({"items": items})

# ==== 管理員：車輛清單（包含車主資訊）====
@app.get('/admin/api/vehicles')
@admin_login_required
def admin_vehicles():
    q = (request.args.get('search') or '').strip()
    kw = f"%{q}%"
    sql = """
    SELECT
      v.vehicle_id, v.plate_number, v.model, v.status,
      v.battery_capacity_kWh, v.current_charge_percent,
      v.location_lat, v.location_lng, v.updated_at,
      o.owner_id,
      o.name  AS owner_name,
      o.phone AS owner_phone,
      o.email AS owner_email,
      ROUND(AVG(r.rating),1) AS avg_rating,
      COUNT(r.rating)        AS review_count
    FROM Vehicles v
    JOIN Owners  o ON o.owner_id = v.owner_id
    LEFT JOIN Trips   t ON t.vehicle_id = v.vehicle_id AND t.status='completed'
    LEFT JOIN Reviews r ON r.trip_id    = t.trip_id
    WHERE (%s = '' OR v.plate_number LIKE %s OR v.model LIKE %s OR o.name LIKE %s)
    GROUP BY v.vehicle_id
    ORDER BY v.updated_at DESC
    """
    params = [q, kw, kw, kw]
    # 使用 MySQL 連線查詢
    cur = mysql.connection.cursor()
    cur.execute(sql, params)
    rows = cur.fetchall()
    cur.close()
    # 記得把 Decimal 轉 float / int
    def to_json(row):
        return {k: (float(v) if isinstance(v, Decimal) else v) for k, v in row.items()}
    return jsonify({"vehicles": [to_json(r) for r in rows]})

# ==== 管理員：單一車輛詳情（含最近行程）====
@app.get('/admin/api/vehicle/<int:vehicle_id>')
@admin_login_required
def admin_vehicle_detail(vehicle_id):
    cur = mysql.connection.cursor()
    cur.execute("""
        SELECT V.*, O.name AS owner_name, O.phone AS owner_phone, O.email AS owner_email
        FROM Vehicles V JOIN Owners O ON O.owner_id=V.owner_id
        WHERE V.vehicle_id=%s
    """, (vehicle_id,))
    v = cur.fetchone()
    if not v:
        cur.close()
        return jsonify(success=False, error='not_found'), 404
    cur.execute("""
        SELECT trip_id, user_id, distance_km, fare, paid_with, paid_amount, status, requested_at
        FROM Trips WHERE vehicle_id=%s ORDER BY requested_at DESC LIMIT 10
    """, (vehicle_id,))
    trips = cur.fetchall()
    cur.close()
    return jsonify({
        'vehicle': {
            'vehicle_id': v['vehicle_id'],
            'plate_number': v['plate_number'],
            'model': v.get('model'),
            'status': v['status'],
            'owner': {'name': v['owner_name'], 'phone': v['owner_phone'], 'email': v['owner_email']},
            'battery_capacity_kWh': float(v['battery_capacity_kWh']) if v['battery_capacity_kWh'] is not None else None,
            'current_charge_percent': float(v['current_charge_percent']) if v['current_charge_percent'] is not None else None,
            'location_lat': float(v['location_lat']) if v['location_lat'] is not None else None,
            'location_lng': float(v['location_lng']) if v['location_lng'] is not None else None,
        },
        'recent_trips': [{
            'trip_id': t['trip_id'],
            'user_id': t['user_id'],
            'distance_km': float(t['distance_km']) if t['distance_km'] is not None else None,
            'fare': float(t['fare']) if t['fare'] is not None else None,
            'paid_with': t['paid_with'],
            'paid_amount': int(t['paid_amount'] or 0),
            'status': t['status'],
            'requested_at': t['requested_at'].strftime("%Y-%m-%d %H:%M:%S") if t['requested_at'] else None
        } for t in trips]
    })
@app.get('/admin/api/users')
@admin_login_required
def admin_users():
    q = (request.args.get('search') or '').strip()
    kw = f'%{q}%'
    cur = mysql.connection.cursor()
    cur.execute("""
        SELECT u.user_id, u.name, u.phone, u.email,u.created_at,
               COUNT(t.trip_id) AS trip_count,
               MAX(t.requested_at) AS last_trip_at
        FROM Users u
        LEFT JOIN Trips t ON t.user_id = u.user_id AND t.status <> 'cancelled'
        WHERE (%s = '' OR u.name LIKE %s OR u.phone LIKE %s OR u.email LIKE %s)
        GROUP BY u.user_id, u.name, u.phone, u.email
        ORDER BY u.user_id DESC
        LIMIT 300
    """, (q, kw, kw, kw))
    rows = cur.fetchall(); cur.close()
    items = [{
        "user_id": r["user_id"],
        "name": r.get("name"),
        "phone": r.get("phone"),
        "email": r.get("email"),
        "created_at": r["created_at"].strftime("%Y-%m-%d %H:%M:%S") if r.get("created_at") else None,
        "trip_count": int(r.get("trip_count") or 0),
        "last_trip_at": r["last_trip_at"].strftime("%Y-%m-%d %H:%M:%S") if r.get("last_trip_at") else None
    } for r in rows]
    return jsonify({"items": items})

@app.get('/admin/api/owners')
@admin_login_required
def admin_owners():
    q = (request.args.get('search') or '').strip()
    kw = f'%{q}%'
    cur = mysql.connection.cursor()
    cur.execute("""
        SELECT 
            o.owner_id, o.name, o.phone, o.email,
            COUNT(DISTINCT v.vehicle_id) AS vehicle_count,      -- ★ 這裡改 DISTINCT
            MAX(t.requested_at) AS last_trip_at
        FROM Owners o
        LEFT JOIN Vehicles v ON v.owner_id = o.owner_id
        LEFT JOIN Trips t     ON t.vehicle_id = v.vehicle_id
        WHERE (%s = '' OR o.name LIKE %s OR o.phone LIKE %s OR o.email LIKE %s)
        GROUP BY o.owner_id, o.name, o.phone, o.email
        ORDER BY o.owner_id DESC
        LIMIT 300
    """, (q, kw, kw, kw))
    rows = cur.fetchall(); cur.close()

    items = [{
        "owner_id": r["owner_id"],
        "name": r.get("name"),
        "phone": r.get("phone"),
        "email": r.get("email"),
        "vehicle_count": int(r.get("vehicle_count") or 0),
        "last_trip_at": r["last_trip_at"].strftime("%Y-%m-%d %H:%M:%S") if r.get("last_trip_at") else None
    } for r in rows]
    return jsonify({"items": items})

@app.get('/admin/api/trips')
@admin_login_required
def admin_trips():
    status = (request.args.get('status') or 'all').lower()
    q = (request.args.get('search') or '').strip()

    where, params = [], []
    if status != 'all':
        where.append("t.status = %s")
        params.append(status)
    if q:
        kw = f"%{q}%"
        where.append("(u.name LIKE %s OR u.phone LIKE %s OR v.plate_number LIKE %s OR o.name LIKE %s)")
        params += [kw, kw, kw, kw]

    sql = f"""
        SELECT t.trip_id, t.status, t.fare, t.paid_with, t.paid_amount,
               t.requested_at, t.dropped_off_at,
               u.name AS user_name, u.phone AS user_phone,
               o.name AS owner_name, v.plate_number
        FROM Trips t
        LEFT JOIN Users   u ON u.user_id = t.user_id
        LEFT JOIN Vehicles v ON v.vehicle_id = t.vehicle_id
        LEFT JOIN Owners  o ON o.owner_id = v.owner_id
        {'WHERE ' + ' AND '.join(where) if where else ''}
        ORDER BY t.requested_at DESC
        LIMIT 300
    """
    cur = mysql.connection.cursor()
    cur.execute(sql, tuple(params))
    rows = cur.fetchall()
    cur.close()

    items = [{
        "trip_id": r["trip_id"],
        "status": r["status"],
        "fare": float(r["fare"]) if r.get("fare") is not None else None,
        "paid_amount": int(r["paid_amount"] or 0) if r.get("paid_amount") is not None else 0,
        "requested_at": r["requested_at"].strftime("%Y-%m-%d %H:%M:%S") if r.get("requested_at") else None,
        "dropped_off_at": r["dropped_off_at"].strftime("%Y-%m-%d %H:%M:%S") if r.get("dropped_off_at") else None,
        "user_name": r.get("user_name"),
        "user_phone": r.get("user_phone"),
        "owner_name": r.get("owner_name"),
        "plate_number": r.get("plate_number"),
    } for r in rows]
    return jsonify({"items": items})

# POST /owner/api/refund_request
@app.post("/owner/api/refund_request")
@owner_login_required
def owner_refund_request():
    data   = request.get_json() or {}
    trip_id= int(data.get("trip_id") or 0)
    amount = int(data.get("amount") or 0)
    reason = (data.get("reason") or "").strip()
    owner_id = session["owner_id"]

    # 1) 這單是不是你的
    cur = mysql.connection.cursor()
    cur.execute("""
        SELECT t.trip_id
        FROM Trips t JOIN Vehicles v USING(vehicle_id)
        WHERE t.trip_id=%s AND v.owner_id=%s
    """, (trip_id, owner_id))
    trip = cur.fetchone()
    if not trip:
        cur.close()
        return jsonify(error="not_your_trip"), 403

    # 2) 是否已有未結案申請
    cur.execute("""
        SELECT refund_request_id, status
        FROM Refund_Requests
        WHERE trip_id=%s AND requested_by_role='owner'
          AND requested_by_owner_id=%s
          AND status IN ('pending','on_hold')
        ORDER BY refund_request_id DESC
        LIMIT 1
    """, (trip_id, owner_id))
    exist = cur.fetchone()
    if exist:
        cur.close()
        return jsonify(
            error="duplicate_request",
            refund_id=exist["refund_request_id"],
            status=exist["status"]
        ), 409

    # 3) 建立申請（點數走 requested_refund_points）
    cur.execute("""
        INSERT INTO Refund_Requests
          (trip_id, requested_by_role, requested_by_owner_id,
           reason, requested_refund_points, status, created_at)
        VALUES (%s,'owner',%s,%s,%s,'pending',NOW())
    """, (trip_id, owner_id, reason, amount))
    rid = cur.lastrowid
    mysql.connection.commit()
    cur.close()

    return jsonify(success=True, refund_id=rid)

if __name__ == '__main__':
    app.run(debug=True)