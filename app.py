from gevent import monkey
monkey.patch_all()
from flask import Flask, render_template, request, jsonify, send_from_directory, session, make_response
from flask_socketio import SocketIO, send, emit
import sqlite3
import os
from datetime import datetime
import pytz
from werkzeug.utils import secure_filename
import uuid
from pywebpush import webpush, WebPushException
import json
import hmac
import secrets
import time
from urllib.parse import quote

VAPID_PUBLIC_KEY = os.environ.get('VAPID_PUBLIC_KEY', 'BGbN60JkWvNjmY1wqZdialidyDl5UC23gDIkWM0bTZtUzdAYGWILscSPdC682CXg8av5aUOElDSbaN6cbNvEsrc')
VAPID_PRIVATE_KEY = os.environ.get('VAPID_PRIVATE_KEY', '')
VAPID_CLAIMS = {"sub": "mailto:helangusdianto@gmail.com"} 

# Super user: satu-satunya akun yang melihat daftar percakapan, status online semua pengguna, last seen,
# dan bisa chat pribadi dengan siapa saja. Pengguna biasa hanya bisa chat pribadi dengan super user.
SUPER_USER = os.environ.get('SUPER_USER', 'toni').strip().lower()
CAN_VIEW_LAST_SEEN = {SUPER_USER}   # hanya toni yang boleh lihat last seen

def norm(nama):
    return (nama or '').strip().lower()

def is_super_user(nama):
    return norm(nama) == SUPER_USER

def tentukan_lawan(nama, target=None):
    """Super user bebas memilih lawan chat; user biasa selalu hanya dengan super user."""
    if not nama:
        return ''
    if is_super_user(nama):
        t = norm(target)
        return t if t and t != SUPER_USER else ''
    return SUPER_USER

app = Flask(__name__)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# DATA_DIR: arahkan ke volume Railway (mis. /data) agar database & foto tidak hilang saat deploy
DATA_DIR = os.environ.get('DATA_DIR', BASE_DIR)
os.makedirs(DATA_DIR, exist_ok=True)
DB_PATH = os.path.join(DATA_DIR, 'chat_v3.db')

def muat_secret_key():
    """SECRET_KEY dari env; jika tidak ada, buat acak sekali dan simpan di DATA_DIR agar sesi tetap valid setelah restart."""
    dari_env = os.environ.get('SECRET_KEY')
    if dari_env:
        return dari_env
    path = os.path.join(DATA_DIR, '.secret_key')
    try:
        with open(path) as f:
            kunci = f.read().strip()
            if kunci:
                return kunci
    except OSError:
        pass
    kunci = secrets.token_hex(32)
    try:
        with open(path, 'w') as f:
            f.write(kunci)
        os.chmod(path, 0o600)
    except OSError:
        pass
    return kunci

app.config['SECRET_KEY'] = muat_secret_key()
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
app.config['SESSION_COOKIE_SECURE'] = bool(os.environ.get('RAILWAY_ENVIRONMENT'))
app.config['PERMANENT_SESSION_LIFETIME'] = 3600

UPLOAD_FOLDER = os.path.join(DATA_DIR, 'uploads') if os.environ.get('DATA_DIR') else os.path.join(BASE_DIR, 'static', 'uploads')
os.makedirs(UPLOAD_FOLDER, exist_ok=True)
app.config['UPLOAD_FOLDER'] = UPLOAD_FOLDER
app.config['MAX_CONTENT_LENGTH'] = 12 * 1024 * 1024

def init_db():
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('''
        CREATE TABLE IF NOT EXISTS pesan (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            pengirim TEXT,
            penerima TEXT,
            isi TEXT,
            waktu TEXT,
            status_baca INTEGER DEFAULT 0,
            tipe TEXT DEFAULT 'teks'
        )
    ''')
    # Tabel untuk menyimpan push subscription
    c.execute('''
        CREATE TABLE IF NOT EXISTS push_subscriptions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            nama TEXT,
            endpoint TEXT UNIQUE,
            p256dh TEXT,
            auth TEXT
        )
    ''')
    # Tabel status terakhir dilihat agar bertahan setelah restart server
    c.execute('''
        CREATE TABLE IF NOT EXISTS user_status (
            nama_key TEXT PRIMARY KEY,
            nama TEXT,
            terakhir_dilihat TEXT
        )
    ''')
    # Migrasi: kolom untuk balas, edit, hapus, penerima (chat pribadi), dan id klien (anti dobel saat kirim ulang)
    c.execute("PRAGMA table_info(pesan)")
    kolom = {row[1] for row in c.fetchall()}
    if 'balas_id' not in kolom:
        c.execute("ALTER TABLE pesan ADD COLUMN balas_id INTEGER")
    if 'diedit' not in kolom:
        c.execute("ALTER TABLE pesan ADD COLUMN diedit INTEGER DEFAULT 0")
    if 'dihapus' not in kolom:
        c.execute("ALTER TABLE pesan ADD COLUMN dihapus INTEGER DEFAULT 0")
    if 'klien_id' not in kolom:
        c.execute("ALTER TABLE pesan ADD COLUMN klien_id TEXT")
    if 'penerima' not in kolom:
        c.execute("ALTER TABLE pesan ADD COLUMN penerima TEXT")
    # Migrasi aman pesan lama (sebelum ada kolom penerima)
    c.execute("UPDATE pesan SET penerima = ? WHERE (penerima IS NULL OR TRIM(penerima) = '') AND LOWER(TRIM(pengirim)) != ?",
              (SUPER_USER, SUPER_USER))
    lawan_lama = [r[0] for r in c.execute(
        "SELECT DISTINCT LOWER(TRIM(pengirim)) FROM pesan WHERE pengirim IS NOT NULL AND LOWER(TRIM(pengirim)) != ?",
        (SUPER_USER,)
    ).fetchall() if r[0]]
    if len(lawan_lama) == 1:
        c.execute("UPDATE pesan SET penerima = ? WHERE (penerima IS NULL OR TRIM(penerima) = '') AND LOWER(TRIM(pengirim)) = ?",
                  (lawan_lama[0], SUPER_USER))
    c.execute("PRAGMA table_info(push_subscriptions)")
    kolom_sub = {row[1] for row in c.fetchall()}
    for nama_kolom in ('terakhir_daftar', 'terakhir_push', 'hasil_push'):
        if nama_kolom not in kolom_sub:
            c.execute(f"ALTER TABLE push_subscriptions ADD COLUMN {nama_kolom} TEXT")
    c.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_pesan_klien_id ON pesan(klien_id) WHERE klien_id IS NOT NULL")
    c.execute("CREATE INDEX IF NOT EXISTS idx_pesan_pair ON pesan(LOWER(pengirim), LOWER(penerima), id)")
    conn.commit()
    conn.close()

init_db()

JUMLAH_PER_HALAMAN = 50
PESAN_KOLOM = "id, pengirim, penerima, isi, waktu, status_baca, tipe, balas_id, diedit, dihapus, klien_id"

def baris_ke_dict(conn, r):
    """Ubah satu baris tabel pesan menjadi dict untuk dikirim ke klien."""
    d = {
        'id': r[0], 'pengirim': r[1], 'penerima': r[2], 'isi': '' if r[9] else r[3], 'waktu': r[4],
        'status_baca': r[5], 'tipe': r[6], 'diedit': r[8], 'dihapus': r[9],
        'klien_id': r[10], 'balas': None,
    }
    if r[7]:
        b = conn.execute("SELECT id, pengirim, isi, tipe, dihapus FROM pesan WHERE id = ?", (r[7],)).fetchone()
        if b:
            d['balas'] = {'id': b[0], 'pengirim': b[1], 'isi': '' if b[4] else b[2], 'tipe': b[3], 'dihapus': b[4]}
    return d

def ambil_pesan(user_a, user_b, sebelum_id=None):
    """Ambil sampai 50 pesan terakhir antara user_a dan user_b, urut lama ke baru."""
    a, b = norm(user_a), norm(user_b)
    if not a or not b:
        return [], False
    conn = sqlite3.connect(DB_PATH)
    kondisi_pair = "((LOWER(TRIM(pengirim)) = ? AND LOWER(TRIM(penerima)) = ?) OR (LOWER(TRIM(pengirim)) = ? AND LOWER(TRIM(penerima)) = ?))"
    params = [a, b, b, a]
    if sebelum_id:
        rows = conn.execute(
            f"SELECT {PESAN_KOLOM} FROM pesan WHERE {kondisi_pair} AND id < ? ORDER BY id DESC LIMIT ?",
            params + [sebelum_id, JUMLAH_PER_HALAMAN + 1]
        ).fetchall()
    else:
        rows = conn.execute(
            f"SELECT {PESAN_KOLOM} FROM pesan WHERE {kondisi_pair} ORDER BY id DESC LIMIT ?",
            params + [JUMLAH_PER_HALAMAN + 1]
        ).fetchall()
    ada_lagi = len(rows) > JUMLAH_PER_HALAMAN
    rows = rows[:JUMLAH_PER_HALAMAN][::-1]
    hasil = [baris_ke_dict(conn, r) for r in rows]
    conn.close()
    return hasil, ada_lagi

def muat_last_seen_db():
    conn = sqlite3.connect(DB_PATH)
    rows = conn.execute("SELECT nama_key, nama, terakhir_dilihat FROM user_status").fetchall()
    conn.close()
    ls, dn = {}, {}
    for key, nama, jam in rows:
        if key:
            if nama:
                dn[key] = nama
            if jam:
                ls[key] = jam
    return ls, dn

def simpan_user_status(nama, terakhir_dilihat=None):
    key = norm(nama)
    if not key:
        return
    conn = sqlite3.connect(DB_PATH)
    if terakhir_dilihat is not None:
        conn.execute('''
            INSERT INTO user_status (nama_key, nama, terakhir_dilihat) VALUES (?, ?, ?)
            ON CONFLICT(nama_key) DO UPDATE SET nama = excluded.nama, terakhir_dilihat = excluded.terakhir_dilihat
        ''', (key, nama, terakhir_dilihat))
    else:
        conn.execute('''
            INSERT INTO user_status (nama_key, nama, terakhir_dilihat) VALUES (?, ?, NULL)
            ON CONFLICT(nama_key) DO UPDATE SET nama = excluded.nama
        ''', (key, nama))
    conn.commit()
    conn.close()

socketio = SocketIO(app, cors_allowed_origins="*", async_mode='gevent')

# ONLINE USERS
online_users = {}   # { sid: nama_display }
aktif_users = {}    # { sid: {'aktif': bool, 'lawan': norm_or_None} }
last_seen, display_names = muat_last_seen_db()  # key (lowercase) -> "YYYY-MM-DD HH:MM" / display name

@app.route('/static/uploads/<path:filename>')
def serve_upload(filename):
    return send_from_directory(UPLOAD_FOLDER, filename)

@app.route('/sw.js')
def service_worker():
    # Disajikan dari root agar scope-nya '/' (kalau dari /static/ scope-nya hanya /static/)
    resp = make_response(send_from_directory(os.path.join(BASE_DIR, 'static'), 'sw.js'))
    resp.headers['Content-Type'] = 'application/javascript'
    resp.headers['Cache-Control'] = 'no-cache'
    resp.headers['Service-Worker-Allowed'] = '/'
    return resp

@app.route('/')
def index():
    return render_template('index.html', super_user=SUPER_USER)

# --- CONNECT ---
@socketio.on('connect')
def handle_connect():
    # Riwayat diminta klien lewat 'minta_history' (per halaman)
    pass

def sids_untuk(nama_target):
    target = norm(nama_target)
    return [sid for sid, nm in online_users.items() if norm(nm) == target]

def sids_super():
    return sids_untuk(SUPER_USER)

def emit_ke_user(nama_target, event, payload):
    for sid in sids_untuk(nama_target):
        socketio.emit(event, payload, to=sid)

def emit_ke_pasangan(user_a, user_b, event, payload):
    tujuan = set(sids_untuk(user_a)) | set(sids_untuk(user_b))
    for sid in tujuan:
        socketio.emit(event, payload, to=sid)

def is_user_online(nama_target):
    return bool(sids_untuk(nama_target))

def is_sedang_membuka_chat_dengan(penerima_target, pengirim_target):
    """True hanya jika penerima sedang fokus di layar chat DAN sedang membuka percakapan dengan pengirim."""
    p_norm, s_norm = norm(penerima_target), norm(pengirim_target)
    for sid in sids_untuk(p_norm):
        st = aktif_users.get(sid)
        if st and st.get('aktif') and st.get('lawan') == s_norm:
            return True
    return False

def ambil_nama_display(key):
    k = norm(key)
    for sid, nm in online_users.items():
        if norm(nm) == k:
            return nm
    return display_names.get(k, key)

def ambil_daftar_percakapan():
    """Bangun daftar percakapan khusus untuk super user (toni)."""
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()

    kandidat = {}  # key -> display_name
    def catat(n):
        n = (n or '').strip()
        k = norm(n)
        if k and k != SUPER_USER:
            kandidat[k] = n

    for (n,) in c.execute("SELECT DISTINCT nama FROM push_subscriptions WHERE nama IS NOT NULL").fetchall():
        catat(n)
    for k, n in c.execute("SELECT nama_key, nama FROM user_status").fetchall():
        if k and k != SUPER_USER:
            kandidat[k] = n or kandidat.get(k, k)
    for (n,) in c.execute("SELECT DISTINCT pengirim FROM pesan WHERE pengirim IS NOT NULL").fetchall():
        catat(n)
    for (n,) in c.execute("SELECT DISTINCT penerima FROM pesan WHERE penerima IS NOT NULL").fetchall():
        catat(n)
    for nm in online_users.values():
        catat(nm)

    # Prioritaskan nama display terbaru dari display_names / online
    for k in list(kandidat.keys()):
        if k in display_names:
            kandidat[k] = display_names[k]
    for nm in online_users.values():
        k = norm(nm)
        if k in kandidat:
            kandidat[k] = nm

    hasil = []
    for k, nama_tampil in kandidat.items():
        row = c.execute(f"""
            SELECT {PESAN_KOLOM} FROM pesan
            WHERE (LOWER(TRIM(pengirim)) = ? AND LOWER(TRIM(penerima)) = ?)
               OR (LOWER(TRIM(pengirim)) = ? AND LOWER(TRIM(penerima)) = ?)
            ORDER BY id DESC LIMIT 1
        """, (k, SUPER_USER, SUPER_USER, k)).fetchone()

        unread = c.execute("""
            SELECT COUNT(*) FROM pesan
            WHERE LOWER(TRIM(pengirim)) = ? AND LOWER(TRIM(penerima)) = ?
              AND status_baca = 0 AND dihapus = 0
        """, (k, SUPER_USER)).fetchone()[0]

        pesan_terakhir = None
        if row:
            pesan_terakhir = {
                'id': row[0],
                'pengirim': row[1],
                'isi': '' if row[9] else row[3],
                'waktu': row[4],
                'status_baca': row[5],
                'tipe': row[6],
                'diedit': row[8],
                'dihapus': row[9],
                'dari_saya': norm(row[1]) == SUPER_USER,
            }

        hasil.append({
            'key': k,
            'nama': nama_tampil,
            'online': is_user_online(k),
            'last_seen': last_seen.get(k, ''),
            'unread': unread,
            'pesan_terakhir': pesan_terakhir,
        })

    conn.close()
    hasil.sort(
        key=lambda item: (
            item['pesan_terakhir']['waktu'] if item['pesan_terakhir'] else '',
            item['pesan_terakhir']['id'] if item['pesan_terakhir'] else 0,
            1 if item['online'] else 0,
            item['last_seen'] or '',
        ),
        reverse=True
    )
    return hasil

def kirim_daftar_percakapan_ke_super(to_sid=None):
    data = ambil_daftar_percakapan()
    if to_sid:
        socketio.emit('daftar_percakapan', {'percakapan': data}, to=to_sid)
    else:
        for sid in sids_super():
            socketio.emit('daftar_percakapan', {'percakapan': data}, to=sid)

# --- CONNECT ---
@socketio.on('connect')
def handle_connect():
    # Riwayat diminta klien lewat 'minta_history' (per percakapan & per halaman)
    pass

@socketio.on('minta_percakapan')
def handle_minta_percakapan():
    nama = online_users.get(request.sid)
    if not nama or not is_super_user(nama):
        return
    kirim_daftar_percakapan_ke_super(to_sid=request.sid)

@socketio.on('minta_history')
def handle_minta_history(data=None):
    nama = online_users.get(request.sid)
    if not nama:
        emit('load_history', {'pesan': [], 'ada_lagi': False, 'tambahan': False, 'lawan': ''})
        return
    d = data if isinstance(data, dict) else {}
    sebelum_id = d.get('sebelum_id')
    lawan = tentukan_lawan(nama, d.get('lawan'))
    if not lawan:
        emit('load_history', {'pesan': [], 'ada_lagi': False, 'tambahan': False, 'lawan': ''})
        return
    pesan, ada_lagi = ambil_pesan(nama, lawan, sebelum_id)
    emit('load_history', {
        'pesan': pesan,
        'ada_lagi': ada_lagi,
        'tambahan': bool(sebelum_id),
        'lawan': lawan,
    })

# --- USER ONLINE ---
@socketio.on('user_online')
def handle_user_online(data):
    nama = (data.get('nama') or '').strip() if isinstance(data, dict) else ''
    if not nama:
        return
    key = norm(nama)
    online_users[request.sid] = nama
    display_names[key] = nama
    aktif_users.setdefault(request.sid, {'aktif': False, 'lawan': None if is_super_user(nama) else SUPER_USER})
    simpan_user_status(nama)
    print(f"🟢 {nama} ONLINE ({'SUPER' if is_super_user(nama) else 'USER'})")

    # Panggilan yang masih berdering khusus untuk penerima ini
    if panggilan and panggilan['status'] == 'berdering' and panggilan['penerima_norm'] == key:
        emit('call_incoming', {'dari': panggilan['penelpon']})

    if is_super_user(nama):
        # Kabari semua user biasa bahwa super user (toni) online (tanpa last_seen)
        for sid, nm in online_users.items():
            if not is_super_user(nm):
                emit('update_status', {'nama': nama, 'key': SUPER_USER, 'status': 'online'}, to=sid)
        # Kirim status lengkap + last_seen + daftar percakapan ke toni
        online_keys = {norm(nm) for nm in online_users.values() if not is_super_user(nm)}
        for k in online_keys:
            emit('update_status', {'nama': ambil_nama_display(k), 'key': k, 'status': 'online'}, to=request.sid)
        last_seen_lawan = {k: v for k, v in last_seen.items() if k != SUPER_USER}
        emit('update_last_seen', last_seen_lawan, to=request.sid)
        kirim_daftar_percakapan_ke_super(to_sid=request.sid)
    else:
        # User biasa TIDAK boleh melihat online/last_seen user biasa lainnya.
        # Kabari hanya super user (toni).
        for sid in sids_super():
            emit('update_status', {'nama': nama, 'key': key, 'status': 'online'}, to=sid)
        kirim_daftar_percakapan_ke_super()
        # Kabari user biasa hanya status online/offline toni (tanpa last_seen).
        toni_online = is_user_online(SUPER_USER)
        emit('update_status', {
            'nama': ambil_nama_display(SUPER_USER),
            'key': SUPER_USER,
            'status': 'online' if toni_online else 'offline',
        }, to=request.sid)

def tandai_dibaca(pembaca, lawan):
    """Tandai pesan dari `lawan` untuk `pembaca` sebagai sudah dibaca, lalu kabari hanya `lawan`."""
    p_norm, l_norm = norm(pembaca), norm(lawan)
    if not p_norm or not l_norm:
        return
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("""
        UPDATE pesan SET status_baca = 1
        WHERE LOWER(TRIM(pengirim)) = ? AND LOWER(TRIM(penerima)) = ? AND status_baca = 0
    """, (l_norm, p_norm))
    berubah = c.rowcount
    conn.commit()
    conn.close()
    if berubah:
        emit_ke_user(l_norm, 'pesan_telah_dibaca', {'untuk': l_norm, 'oleh': p_norm})
        kirim_daftar_percakapan_ke_super()

# --- CHAT SEDANG DIBUKA / DITUTUP ---
@socketio.on('status_aktif')
def handle_status_aktif(data):
    nama = online_users.get(request.sid)
    if not nama:
        return
    d = data if isinstance(data, dict) else {}
    aktif = bool(d.get('aktif'))
    lawan = tentukan_lawan(nama, d.get('lawan')) if aktif else None
    if is_super_user(nama) and not d.get('lawan'):
        lawan = None
    aktif_users[request.sid] = {'aktif': aktif and bool(lawan), 'lawan': lawan if aktif else None}
    if aktif and lawan:
        tandai_dibaca(nama, lawan)

@socketio.on('tandai_dibaca')
def handle_tandai_dibaca(data=None):
    nama = online_users.get(request.sid)
    if not nama:
        return
    st = aktif_users.get(request.sid)
    if not st or not st.get('aktif'):
        return
    target = (data or {}).get('lawan') if isinstance(data, dict) else None
    lawan = tentukan_lawan(nama, target or st.get('lawan'))
    if lawan and st.get('lawan') == lawan:
        tandai_dibaca(nama, lawan)

# --- DISCONNECT ---
@socketio.on('disconnect')
def handle_disconnect():
    nama = online_users.pop(request.sid, None)
    aktif_users.pop(request.sid, None)
    akhiri_panggilan_jika_terlibat(request.sid, 'terputus')
    if not nama:
        return
    key = norm(nama)
    # Jika user masih punya tab/perangkat lain yang aktif, jangan tandai offline
    if sids_untuk(key):
        return

    print(f"🔴 {nama} OFFLINE")
    tz_jakarta = pytz.timezone('Asia/Jakarta')
    waktu_sekarang = datetime.now(tz_jakarta).strftime("%Y-%m-%d %H:%M")
    last_seen[key] = waktu_sekarang
    simpan_user_status(nama, terakhir_dilihat=waktu_sekarang)

    if is_super_user(nama):
        # Kabari semua user biasa bahwa toni offline (tanpa last_seen)
        for sid, nm in online_users.items():
            if not is_super_user(nm):
                emit('update_status', {'nama': nama, 'key': SUPER_USER, 'status': 'offline'}, to=sid)
    else:
        # Kabari hanya super user (toni) dengan last_seen
        for sid in sids_super():
            emit('update_status', {
                'nama': nama, 'key': key, 'status': 'offline', 'last_seen': waktu_sekarang
            }, to=sid)
            last_seen_lawan = {k: v for k, v in last_seen.items() if k != SUPER_USER}
            emit('update_last_seen', last_seen_lawan, to=sid)
        kirim_daftar_percakapan_ke_super()

# --- MINTA STATUS ---
@socketio.on('minta_status')
def handle_minta_status(data=None):
    nama = online_users.get(request.sid) or ((data or {}).get('nama') if isinstance(data, dict) else None)
    if not nama:
        return
    if is_super_user(nama):
        online_keys = {norm(nm) for nm in online_users.values() if not is_super_user(nm)}
        for k in online_keys:
            emit('update_status', {'nama': ambil_nama_display(k), 'key': k, 'status': 'online'}, to=request.sid)
        last_seen_lawan = {k: v for k, v in last_seen.items() if k != SUPER_USER}
        emit('update_last_seen', last_seen_lawan, to=request.sid)
    else:
        toni_online = is_user_online(SUPER_USER)
        emit('update_status', {
            'nama': ambil_nama_display(SUPER_USER),
            'key': SUPER_USER,
            'status': 'online' if toni_online else 'offline',
        }, to=request.sid)

# --- PESAN MASUK ---
@socketio.on('message')
def handle_message(data):
    if not isinstance(data, dict):
        return {'status': 'error'}
    pengirim = online_users.get(request.sid)
    if not pengirim:
        return {'status': 'error', 'message': 'Sesi belum terdaftar'}

    penerima_key = tentukan_lawan(pengirim, data.get('penerima'))
    if not penerima_key:
        return {'status': 'error', 'message': 'Pilih lawan chat terlebih dahulu'}

    if is_super_user(pengirim):
        penerima_raw = (data.get('penerima') or '').strip()
        penerima_display = display_names.get(penerima_key) or penerima_raw or penerima_key
        for sid, nm in online_users.items():
            if norm(nm) == penerima_key:
                penerima_display = nm
                break
    else:
        penerima_display = ambil_nama_display(SUPER_USER)

    tz_jakarta = pytz.timezone('Asia/Jakarta')
    waktu_sekarang = datetime.now(tz_jakarta).strftime("%Y-%m-%d %H:%M")
    isi = data.get('isi')
    tipe = data.get('tipe', 'teks')
    if tipe not in ('teks', 'gambar', 'suara'):
        return {'status': 'error'}
    if tipe != 'teks' and (not isinstance(isi, str) or os.path.basename(isi) != isi):
        return {'status': 'error'}
    balas_id = data.get('balas_id')
    klien_id = data.get('klien_id')

    if not isi:
        return {'status': 'error'}

    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()

    # Kirim ulang dari klien (ack hilang): jangan simpan dua kali
    if klien_id:
        ada = c.execute("SELECT id FROM pesan WHERE klien_id = ?", (klien_id,)).fetchone()
        if ada:
            conn.close()
            return {'status': 'ok', 'id': ada[0], 'klien_id': klien_id}

    # Pastikan balas_id berasal dari percakapan yang sama (cegah bocor lintas user)
    if balas_id is not None:
        b = c.execute("SELECT pengirim, penerima FROM pesan WHERE id = ?", (balas_id,)).fetchone()
        p1, p2 = norm(pengirim), norm(penerima_display)
        if not b or {norm(b[0]), norm(b[1])} != {p1, p2}:
            balas_id = None

    # Dibaca langsung hanya jika penerima sedang membuka chat DENGAN pengirim ini
    status_awal = 1 if is_sedang_membuka_chat_dengan(penerima_key, pengirim) else 0

    c.execute(
        "INSERT INTO pesan (pengirim, penerima, isi, waktu, status_baca, tipe, balas_id, klien_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (pengirim, penerima_display, isi, waktu_sekarang, status_awal, tipe, balas_id, klien_id)
    )
    pesan_id = c.lastrowid
    conn.commit()
    row = c.execute(f"SELECT {PESAN_KOLOM} FROM pesan WHERE id = ?", (pesan_id,)).fetchone()
    payload = baris_ke_dict(conn, row)
    conn.close()

    # Pastikan penerima terdaftar di display_names
    display_names.setdefault(penerima_key, penerima_display)

    # Kirim HANYA ke pengirim dan penerima (chat pribadi)
    emit_ke_pasangan(pengirim, penerima_key, 'message', payload)
    kirim_daftar_percakapan_ke_super()

    # Push HANYA ke penerima jika tidak sedang membuka chat dengan pengirim
    if not is_sedang_membuka_chat_dengan(penerima_key, pengirim):
        ringkas = isi if tipe == 'teks' else ("🎤 Pesan suara" if tipe == 'suara' else "📷 Mengirim foto")
        kirim_push_ke_user(pengirim, penerima_key, ringkas)
    return {'status': 'ok', 'id': pesan_id, 'klien_id': klien_id}

# --- HAPUS PESAN (milik sendiri) ---
@socketio.on('hapus_pesan')
def handle_hapus_pesan(data):
    pesan_id = data.get('id')
    nama = online_users.get(request.sid)
    conn = sqlite3.connect(DB_PATH)
    row = conn.execute("SELECT pengirim, penerima FROM pesan WHERE id = ?", (pesan_id,)).fetchone()
    if not row or norm(row[0]) != norm(nama):
        conn.close()
        return {'status': 'error'}
    conn.execute("UPDATE pesan SET dihapus = 1, isi = '' WHERE id = ?", (pesan_id,))
    conn.commit()
    conn.close()
    emit_ke_pasangan(row[0], row[1], 'pesan_dihapus', {'id': pesan_id})
    kirim_daftar_percakapan_ke_super()
    return {'status': 'ok'}

# --- EDIT PESAN (teks milik sendiri) ---
@socketio.on('edit_pesan')
def handle_edit_pesan(data):
    pesan_id = data.get('id')
    isi_baru = (data.get('isi') or '').strip()
    nama = online_users.get(request.sid)
    if not isi_baru:
        return {'status': 'error'}
    conn = sqlite3.connect(DB_PATH)
    row = conn.execute("SELECT pengirim, penerima, tipe, dihapus FROM pesan WHERE id = ?", (pesan_id,)).fetchone()
    if not row or norm(row[0]) != norm(nama) or row[2] != 'teks' or row[3]:
        conn.close()
        return {'status': 'error'}
    conn.execute("UPDATE pesan SET isi = ?, diedit = 1 WHERE id = ?", (isi_baru, pesan_id))
    conn.commit()
    conn.close()
    emit_ke_pasangan(row[0], row[1], 'pesan_diedit', {'id': pesan_id, 'isi': isi_baru})
    kirim_daftar_percakapan_ke_super()
    return {'status': 'ok'}

# --- FUNGSI KIRIM PUSH KHUSUS KE SATU PENERIMA ---
def waktu_jakarta():
    return datetime.now(pytz.timezone('Asia/Jakarta')).strftime("%Y-%m-%d %H:%M")

def catat_hasil_push(endpoint, hasil):
    try:
        conn = sqlite3.connect(DB_PATH)
        conn.execute("UPDATE push_subscriptions SET terakhir_push = ?, hasil_push = ? WHERE endpoint = ?",
                     (waktu_jakarta(), hasil[:200], endpoint))
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"Gagal mencatat hasil push: {e}")

def kirim_push_ke_user(pengirim, penerima_key, isi, judul=None, tag=None):
    """Kirim push hanya ke perangkat milik penerima_key."""
    p_norm = norm(penerima_key)
    s_norm = norm(pengirim)
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    subs = c.execute(
        "SELECT nama, endpoint, p256dh, auth FROM push_subscriptions WHERE LOWER(TRIM(nama)) = ?",
        (p_norm,)
    ).fetchall()
    jumlah = c.execute(
        "SELECT COUNT(*) FROM pesan WHERE LOWER(TRIM(penerima)) = ? AND status_baca = 0 AND dihapus = 0",
        (p_norm,)
    ).fetchone()[0] or 1
    conn.close()

    url_tujuan = f"/?chat={quote(s_norm)}" if p_norm == SUPER_USER else "/"
    for nama, endpoint, p256dh, auth in subs:
        try:
            webpush(
                subscription_info={
                    "endpoint": endpoint,
                    "keys": {"p256dh": p256dh, "auth": auth}
                },
                data=json.dumps({
                    "title": judul or f"Pesan baru dari {pengirim}",
                    "body": isi if (judul or jumlah <= 1) else f"{jumlah} pesan baru · {isi}",
                    "icon": "/static/icon-192.png",
                    "badge": "/static/icon-192.png",
                    "tag": tag or f"chat-{s_norm}",
                    "unread": jumlah,
                    "url": url_tujuan,
                    "lawan": s_norm if p_norm == SUPER_USER else SUPER_USER,
                }),
                vapid_private_key=VAPID_PRIVATE_KEY,
                vapid_claims=VAPID_CLAIMS
            )
            catat_hasil_push(endpoint, "ok")
            print(f"✅ Push terkirim ke {nama}")
        except WebPushException as e:
            print(f"❌ Gagal kirim push ke {nama}: {e}")
            kode = e.response.status_code if e.response is not None else '-'
            catat_hasil_push(endpoint, f"gagal ({kode})")
            if e.response is not None and e.response.status_code in [404, 410]:
                conn = sqlite3.connect(DB_PATH)
                c = conn.cursor()
                c.execute("DELETE FROM push_subscriptions WHERE endpoint = ?", (endpoint,))
                conn.commit()
                conn.close()
                print(f"🗑️ Subscription {nama} dihapus (expired)")
        except Exception as e:
            print(f"❌ Error push ke {nama}: {e}")
            catat_hasil_push(endpoint, f"error: {type(e).__name__}")

# --- TELEPON SUARA (signaling WebRTC; suara lewat peer-to-peer, bukan lewat server) ---
panggilan = None  # {'penelpon','penelpon_norm','penelpon_sid','penerima_norm','penerima_sid','status': 'berdering'|'aktif','id'}
DERING_DETIK = 45

def akhiri_panggilan(alasan, kecuali=None):
    global panggilan
    p = panggilan
    panggilan = None
    if not p:
        return
    target = {p['penelpon_sid'], p.get('penerima_sid')}
    if p['status'] == 'berdering':
        target |= set(sids_untuk(p['penerima_norm']))
    for sid in target:
        if sid and sid != kecuali:
            socketio.emit('call_ended', {'alasan': alasan}, to=sid)

def akhiri_panggilan_jika_terlibat(sid, alasan):
    p = panggilan
    if not p:
        return
    if sid == p['penelpon_sid'] or sid == p.get('penerima_sid'):
        akhiri_panggilan(alasan, kecuali=sid)

def batas_dering(id_panggilan):
    socketio.sleep(DERING_DETIK)
    if panggilan and panggilan['id'] == id_panggilan and panggilan['status'] == 'berdering':
        akhiri_panggilan('tidak_dijawab')

@socketio.on('call_invite')
def handle_call_invite(data=None):
    global panggilan
    nama = online_users.get(request.sid)
    if not nama:
        return {'status': 'error'}
    if panggilan:
        return {'status': 'sibuk'}
    penerima_norm = tentukan_lawan(nama, (data or {}).get('penerima') if isinstance(data, dict) else None)
    if not penerima_norm:
        return {'status': 'error', 'message': 'Pilih lawan chat terlebih dahulu'}
    panggilan = {
        'id': uuid.uuid4().hex,
        'penelpon': nama,
        'penelpon_norm': norm(nama),
        'penelpon_sid': request.sid,
        'penerima_norm': penerima_norm,
        'penerima_sid': None,
        'status': 'berdering',
    }
    for sid in sids_untuk(penerima_norm):
        emit('call_incoming', {'dari': nama, 'dari_key': norm(nama)}, to=sid)
    if not is_sedang_membuka_chat_dengan(penerima_norm, nama):
        socketio.start_background_task(
            kirim_push_ke_user, nama, penerima_norm, "Ketuk untuk menjawab",
            f"Panggilan suara dari {nama}", f"call-{norm(nama)}")
    socketio.start_background_task(batas_dering, panggilan['id'])
    return {'status': 'ok'}

@socketio.on('call_accept')
def handle_call_accept(data=None):
    p = panggilan
    nama = online_users.get(request.sid)
    if not p or p['status'] != 'berdering' or not nama or norm(nama) != p['penerima_norm']:
        return {'status': 'error'}
    p['status'] = 'aktif'
    p['penerima_sid'] = request.sid
    emit('call_accepted', {}, to=p['penelpon_sid'])
    for sid in sids_untuk(p['penerima_norm']):
        if sid != request.sid:
            emit('call_taken', {}, to=sid)
    return {'status': 'ok'}

@socketio.on('call_reject')
def handle_call_reject(data=None):
    p = panggilan
    nama = online_users.get(request.sid)
    if p and p['status'] == 'berdering' and nama and norm(nama) == p['penerima_norm']:
        akhiri_panggilan('ditolak')

@socketio.on('call_end')
def handle_call_end(data=None):
    p = panggilan
    if p and request.sid in (p['penelpon_sid'], p.get('penerima_sid')):
        akhiri_panggilan('selesai', kecuali=request.sid)
    elif p and p['status'] == 'berdering' and norm(online_users.get(request.sid)) == p['penelpon_norm']:
        akhiri_panggilan('selesai', kecuali=request.sid)

@socketio.on('call_signal')
def handle_call_signal(data):
    p = panggilan
    if not p or p['status'] != 'aktif':
        return
    if request.sid == p['penelpon_sid']:
        tujuan = p['penerima_sid']
    elif request.sid == p['penerima_sid']:
        tujuan = p['penelpon_sid']
    else:
        return
    if tujuan:
        emit('call_signal', data, to=tujuan)

@app.route('/ice-config')
def ice_config():
    servers = [{'urls': 'stun:stun.l.google.com:19302'}]
    turn = os.environ.get('TURN_URL')
    if turn:
        servers.append({'urls': [u.strip() for u in turn.split(',') if u.strip()],
                        'username': os.environ.get('TURN_USERNAME', ''),
                        'credential': os.environ.get('TURN_CREDENTIAL', '')})
    return jsonify({'iceServers': servers})

# --- TYPING (hanya ke lawan chat yang dituju) ---
@socketio.on('typing')
def handle_typing(data=None):
    nama = online_users.get(request.sid)
    if not nama:
        return
    lawan = tentukan_lawan(nama, (data or {}).get('penerima') if isinstance(data, dict) else None)
    if not lawan:
        return
    emit_ke_user(lawan, 'typing', {'nama': nama, 'dari': norm(nama)})

@socketio.on('stop_typing')
def handle_stop_typing(data=None):
    nama = online_users.get(request.sid)
    if not nama:
        return
    lawan = tentukan_lawan(nama, (data or {}).get('penerima') if isinstance(data, dict) else None)
    if not lawan:
        return
    emit_ke_user(lawan, 'stop_typing', {'dari': norm(nama)})

# --- ADMIN ---
# PIN dibaca dari environment. Tanpa ADMIN_PIN, login admin dinonaktifkan (tidak ada PIN bawaan).
ADMIN_PIN = os.environ.get('ADMIN_PIN', '')
MAKS_GAGAL = 5
KUNCI_DETIK = 300
gagal_login = {}  # { ip: {'jumlah': n, 'sampai': epoch} }

def ip_klien():
    xff = request.headers.get('X-Forwarded-For', '')
    return (xff.split(',')[0].strip() if xff else request.remote_addr) or '?'

def sisa_kunci(ip):
    info = gagal_login.get(ip)
    if info and info['sampai'] > time.time():
        return int(info['sampai'] - time.time()) + 1
    return 0

def catat_gagal(ip):
    info = gagal_login.setdefault(ip, {'jumlah': 0, 'sampai': 0})
    if info['sampai'] and info['sampai'] <= time.time():
        info['jumlah'], info['sampai'] = 0, 0
    info['jumlah'] += 1
    if info['jumlah'] >= MAKS_GAGAL:
        info['sampai'] = time.time() + KUNCI_DETIK
        info['jumlah'] = 0

def admin_login():
    return session.get('admin') is True

def butuh_admin(fn):
    from functools import wraps
    @wraps(fn)
    def bungkus(*a, **kw):
        if not admin_login():
            return jsonify({'status': 'error', 'message': 'Akses ditolak'}), 401
        return fn(*a, **kw)
    return bungkus

@app.route('/admin-chat', methods=['GET', 'POST'])
def admin_chat():
    if not ADMIN_PIN:
        return render_template('admin_chat.html', login_sukses=False, nonaktif=True), 503
    if request.method == 'POST' and 'login' in request.form:
        ip = ip_klien()
        tunggu = sisa_kunci(ip)
        if tunggu:
            return render_template('admin_chat.html', login_sukses=False,
                                   error=f"Terlalu banyak percobaan. Coba lagi dalam {tunggu} detik."), 429
        pin = request.form.get('pin', '')
        if hmac.compare_digest(pin.encode(), ADMIN_PIN.encode()):
            gagal_login.pop(ip, None)
            session.clear()
            session['admin'] = True
            session.permanent = True
            return render_template('admin_chat.html', login_sukses=True)
        catat_gagal(ip)
        return render_template('admin_chat.html', login_sukses=False, error="PIN salah."), 401
    return render_template('admin_chat.html', login_sukses=admin_login())

@app.route('/admin-keluar', methods=['POST'])
def admin_keluar():
    session.clear()
    return jsonify({'status': 'ok'})

def ukuran_folder(path):
    total = 0
    for akar, _, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(akar, f))
            except OSError:
                pass
    return total

@app.route('/admin/api/ringkasan')
@butuh_admin
def admin_api_ringkasan():
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    hari_ini = waktu_jakarta()[:10]
    total = c.execute("SELECT COUNT(*) FROM pesan").fetchone()[0]
    hari = c.execute("SELECT COUNT(*) FROM pesan WHERE waktu LIKE ?", (hari_ini + '%',)).fetchone()[0]
    foto = c.execute("SELECT COUNT(*) FROM pesan WHERE tipe = 'gambar'").fetchone()[0]
    suara = c.execute("SELECT COUNT(*) FROM pesan WHERE tipe = 'suara'").fetchone()[0]
    dihapus = c.execute("SELECT COUNT(*) FROM pesan WHERE dihapus = 1").fetchone()[0]
    diedit = c.execute("SELECT COUNT(*) FROM pesan WHERE diedit = 1").fetchone()[0]
    per_pengirim = [{'nama': n, 'jumlah': j} for n, j in
                    c.execute("SELECT pengirim, COUNT(*) FROM pesan GROUP BY pengirim ORDER BY COUNT(*) DESC")]
    # Belum dibaca oleh siapa: pesan dari pengirim lain yang status_baca = 0
    belum = [{'dari': n, 'jumlah': j} for n, j in
             c.execute("SELECT pengirim, COUNT(*) FROM pesan WHERE status_baca = 0 AND dihapus = 0 GROUP BY pengirim")]
    subs = c.execute("SELECT COUNT(*) FROM push_subscriptions").fetchone()[0]
    conn.close()
    try:
        ukuran_db = os.path.getsize(DB_PATH)
    except OSError:
        ukuran_db = 0
    return jsonify({
        'total': total, 'hari_ini': hari, 'foto': foto, 'suara': suara, 'dihapus': dihapus, 'diedit': diedit,
        'per_pengirim': per_pengirim, 'belum_dibaca': belum, 'jumlah_langganan': subs,
        'ukuran_db': ukuran_db, 'ukuran_foto': ukuran_folder(UPLOAD_FOLDER),
    })

@app.route('/admin/api/status')
@butuh_admin
def admin_api_status():
    online = {}
    for sid, nama in online_users.items():
        info = online.setdefault(norm(nama), {'nama': nama, 'koneksi': 0, 'chat_terbuka': False})
        info['koneksi'] += 1
        st = aktif_users.get(sid)
        if st and st.get('aktif'):
            info['chat_terbuka'] = True
    conn = sqlite3.connect(DB_PATH)
    subs = conn.execute(
        "SELECT nama, endpoint, terakhir_daftar, terakhir_push, hasil_push FROM push_subscriptions ORDER BY nama, id"
    ).fetchall()
    conn.close()
    langganan = []
    for nama, endpoint, daftar, push, hasil in subs:
        host = endpoint.split('/')[2] if endpoint and endpoint.count('/') >= 2 else '-'
        langganan.append({'nama': nama, 'layanan': host, 'terakhir_daftar': daftar,
                          'terakhir_push': push, 'hasil_push': hasil})
    sekarang = set(online)
    terakhir = [{'nama': ambil_nama_display(k), 'jam': j} for k, j in last_seen.items() if k not in sekarang]
    return jsonify({'online': list(online.values()), 'terakhir_dilihat': terakhir, 'langganan': langganan})

@app.route('/admin/api/pesan')
@butuh_admin
def admin_api_pesan():
    q = (request.args.get('q') or '').strip()
    pengirim = (request.args.get('pengirim') or '').strip()
    dari = (request.args.get('dari') or '').strip()
    sampai = (request.args.get('sampai') or '').strip()
    tipe = (request.args.get('tipe') or '').strip()
    try:
        halaman = max(1, int(request.args.get('halaman', 1)))
    except ValueError:
        halaman = 1
    kondisi, param = [], []
    if q:
        kondisi.append("isi LIKE ? ESCAPE '\\'")
        param.append('%' + q.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%')
    if pengirim:
        kondisi.append("pengirim = ?"); param.append(pengirim)
    if dari:
        kondisi.append("waktu >= ?"); param.append(dari)
    if sampai:
        kondisi.append("waktu < ?"); param.append(sampai + ' 24')
    if tipe == 'gambar':
        kondisi.append("tipe = 'gambar'")
    elif tipe == 'suara':
        kondisi.append("tipe = 'suara'")
    elif tipe == 'teks':
        kondisi.append("tipe = 'teks'")
    elif tipe == 'dihapus':
        kondisi.append("dihapus = 1")
    elif tipe == 'diedit':
        kondisi.append("diedit = 1")
    where = (" WHERE " + " AND ".join(kondisi)) if kondisi else ""
    conn = sqlite3.connect(DB_PATH)
    total = conn.execute("SELECT COUNT(*) FROM pesan" + where, param).fetchone()[0]
    baris = conn.execute(
        "SELECT id, pengirim, penerima, isi, waktu, status_baca, tipe, diedit, dihapus FROM pesan" + where +
        " ORDER BY id DESC LIMIT ? OFFSET ?", param + [JUMLAH_ADMIN, (halaman - 1) * JUMLAH_ADMIN]).fetchall()
    pengirim_ada = [r[0] for r in conn.execute("SELECT DISTINCT pengirim FROM pesan ORDER BY pengirim")]
    conn.close()
    return jsonify({
        'total': total, 'halaman': halaman, 'per_halaman': JUMLAH_ADMIN,
        'pengirim': pengirim_ada,
        'pesan': [{'id': r[0], 'pengirim': r[1], 'penerima': r[2] or '-', 'isi': r[3], 'waktu': r[4], 'dibaca': bool(r[5]),
                   'tipe': r[6], 'diedit': bool(r[7]), 'dihapus': bool(r[8])} for r in baris],
    })

JUMLAH_ADMIN = 25

@app.route('/admin-hapus-chat/<int:id_chat>', methods=['POST'])
@butuh_admin
def admin_hapus_chat(id_chat):
    conn = sqlite3.connect(DB_PATH)
    conn.execute("DELETE FROM pesan WHERE id = ?", (id_chat,))
    conn.commit()
    conn.close()
    kirim_daftar_percakapan_ke_super()
    return jsonify({'status': 'ok', 'message': 'Pesan berhasil dihapus'})

@app.route('/admin-hapus-semua-chat', methods=['POST'])
@butuh_admin
def admin_hapus_semua_chat():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("DELETE FROM pesan")
    conn.commit()
    conn.close()
    kirim_daftar_percakapan_ke_super()
    return jsonify({'status': 'ok', 'message': 'Semua pesan berhasil dihapus'})

# --- UPLOAD GAMBAR ---
@app.route('/upload-image', methods=['POST'])
def upload_image():
    if 'file' not in request.files:
        return jsonify({'status': 'error', 'message': 'Tidak ada file'}), 400

    file = request.files['file']
    if file.filename == '':
        return jsonify({'status': 'error', 'message': 'Nama file kosong'}), 400

    allowed = {'png', 'jpg', 'jpeg', 'gif', 'webp'}
    ext = file.filename.rsplit('.', 1)[-1].lower()
    if ext not in allowed:
        return jsonify({'status': 'error', 'message': 'Format tidak didukung'}), 400

    filename = f"{uuid.uuid4().hex}.{ext}"
    filepath = os.path.join(UPLOAD_FOLDER, filename)
    file.save(filepath)

    return jsonify({'status': 'ok', 'filename': filename})

# --- UPLOAD PESAN SUARA ---
@app.route('/upload-audio', methods=['POST'])
def upload_audio():
    file = request.files.get('file')
    if not file:
        return jsonify({'status': 'error', 'message': 'Tidak ada file'}), 400
    jenis = (file.mimetype or '').split(';')[0].strip().lower()
    ekstensi = {'audio/webm': 'webm', 'audio/ogg': 'ogg', 'audio/mp4': 'm4a', 'audio/x-m4a': 'm4a',
                'audio/mpeg': 'mp3', 'audio/wav': 'wav', 'audio/x-wav': 'wav', 'video/webm': 'webm'}
    ext = ekstensi.get(jenis)
    if not ext:
        return jsonify({'status': 'error', 'message': 'Format audio tidak didukung'}), 400
    filename = f"{uuid.uuid4().hex}.{ext}"
    file.save(os.path.join(UPLOAD_FOLDER, filename))
    return jsonify({'status': 'ok', 'filename': filename})

# --- SIMPAN PUSH SUBSCRIPTION ---
@app.route('/save-subscription', methods=['POST'])
def save_subscription():
    data = request.json
    nama = data.get('nama')
    sub = data.get('subscription')

    if not nama or not sub:
        return jsonify({'status': 'error', 'message': 'Data tidak lengkap'}), 400

    try:
        endpoint = sub.get('endpoint')
        keys = sub.get('keys', {})
        p256dh = keys.get('p256dh')
        auth = keys.get('auth')

        if not endpoint or not p256dh or not auth:
            return jsonify({'status': 'error', 'message': 'Subscription tidak valid'}), 400

        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()
        c.execute('''
            INSERT INTO push_subscriptions (nama, endpoint, p256dh, auth, terakhir_daftar)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(endpoint) DO UPDATE SET
                nama = excluded.nama, p256dh = excluded.p256dh,
                auth = excluded.auth, terakhir_daftar = excluded.terakhir_daftar
        ''', (nama, endpoint, p256dh, auth, waktu_jakarta()))
        conn.commit()
        conn.close()

        return jsonify({'status': 'ok', 'message': 'Subscription disimpan'})
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)}), 500

if __name__ == '__main__':
    print("=" * 50)
    print("🚀 SERVER CHAT SEDANG BERJALAN!")
    print("📍 Buka browser ke: http://127.0.0.1:5002")
    print("=" * 50)
    socketio.run(app, debug=False, host='0.0.0.0', port=5002)
