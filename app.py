from gevent import monkey
monkey.patch_all()
from flask import Flask, render_template, request, jsonify, send_from_directory, session, make_response, redirect
from flask_socketio import SocketIO, send, emit
import sqlite3
import os
from datetime import datetime
import pytz
from werkzeug.utils import secure_filename
from io import BytesIO
from PIL import Image, ImageOps, UnidentifiedImageError
from werkzeug.security import generate_password_hash, check_password_hash
import uuid
from pywebpush import webpush, WebPushException
import json
import hmac
import secrets
import time
from urllib.parse import quote, urlsplit

VAPID_PUBLIC_KEY = os.environ.get('VAPID_PUBLIC_KEY', '').strip()
VAPID_PRIVATE_KEY = os.environ.get('VAPID_PRIVATE_KEY', '').strip()
VAPID_SUBJECT = os.environ.get('VAPID_SUBJECT', '').strip()

def valid_vapid_subject(subject):
    if any(char.isspace() or char in '<>' for char in subject):
        return False
    if subject.startswith('mailto:'):
        return '@' in subject[len('mailto:'):]
    if subject.startswith('https://'):
        try:
            return bool(urlsplit(subject).netloc)
        except ValueError:
            return False
    return False

VAPID_PUSH_ENABLED = bool(
    VAPID_PUBLIC_KEY
    and VAPID_PRIVATE_KEY
    and valid_vapid_subject(VAPID_SUBJECT)
)
VAPID_CLAIMS = {"sub": VAPID_SUBJECT}

# Super user: satu-satunya akun yang melihat daftar percakapan, status online semua pengguna, last seen,
# dan bisa chat pribadi dengan siapa saja. Pengguna biasa hanya bisa chat pribadi dengan super user.
SUPER_USER = os.environ.get('SUPER_USER', '').strip().lower()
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
if not VAPID_PUSH_ENABLED:
    app.logger.warning(
        "Web Push nonaktif: set VAPID_PUBLIC_KEY, pasangan VAPID_PRIVATE_KEY, "
        "dan VAPID_SUBJECT yang valid (contoh: mailto:admin@example.com)."
    )

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get('DATA_DIR', BASE_DIR)
os.makedirs(DATA_DIR, exist_ok=True)
DB_PATH = os.path.join(DATA_DIR, 'chat_v3.db')

def muat_secret_key():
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
app.config['SESSION_COOKIE_SECURE'] = (os.environ.get('SESSION_COOKIE_SECURE', 'false').strip().lower()in {'1', 'true', 'yes'})
#app.config['SESSION_COOKIE_SECURE'] = bool(os.environ.get('RAILWAY_ENVIRONMENT'))
app.config['PERMANENT_SESSION_LIFETIME'] = 3600

UPLOAD_FOLDER = os.path.join(DATA_DIR, 'uploads') if os.environ.get('DATA_DIR') else os.path.join(BASE_DIR, 'static', 'uploads')
os.makedirs(UPLOAD_FOLDER, exist_ok=True)
PROFILE_FOLDER = os.path.join(DATA_DIR, 'profile_photos')
os.makedirs(PROFILE_FOLDER, exist_ok=True)
app.config['UPLOAD_FOLDER'] = UPLOAD_FOLDER
app.config['PROFILE_FOLDER'] = PROFILE_FOLDER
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
            status_terkirim INTEGER DEFAULT 0,
            tipe TEXT DEFAULT 'teks'
        )
    ''')
    c.execute('''
        CREATE TABLE IF NOT EXISTS push_subscriptions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            nama TEXT,
            endpoint TEXT UNIQUE,
            p256dh TEXT,
            auth TEXT
        )
    ''')
    c.execute('''
        CREATE TABLE IF NOT EXISTS user_status (
            nama_key TEXT PRIMARY KEY,
            nama TEXT,
            terakhir_dilihat TEXT
        )
    ''')

    c.execute('''
        CREATE TABLE IF NOT EXISTS chat_accounts (
            nama_key TEXT PRIMARY KEY,
            nama TEXT NOT NULL,
            password_hash TEXT NOT NULL,
            foto_profil TEXT,
            aktif INTEGER NOT NULL DEFAULT 1
        )
    ''')

    c.execute('''
        CREATE TABLE IF NOT EXISTS chat_dihapus (
            nama_key TEXT NOT NULL,
            lawan_key TEXT NOT NULL,
            sampai_id INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (nama_key, lawan_key)
        )
    ''')
    c.execute('''
        CREATE TABLE IF NOT EXISTS message_reactions (
            pesan_id INTEGER NOT NULL,
            nama_key TEXT NOT NULL,
            emoji TEXT NOT NULL,
            PRIMARY KEY (pesan_id, nama_key)
        )
    ''')
    c.execute('''
        CREATE TABLE IF NOT EXISTS saved_messages (
            pesan_id INTEGER NOT NULL,
            nama_key TEXT NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY (pesan_id, nama_key)
        )
    ''')
    c.execute('''
        CREATE TABLE IF NOT EXISTS pesan_disembunyikan (
            pesan_id INTEGER NOT NULL,
            nama_key TEXT NOT NULL,
            PRIMARY KEY (pesan_id, nama_key)
        )
    ''')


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
    if 'status_terkirim' not in kolom:
        c.execute("ALTER TABLE pesan ADD COLUMN status_terkirim INTEGER NOT NULL DEFAULT 0")
    c.execute("UPDATE pesan SET status_terkirim = 1 WHERE status_baca = 1 AND status_terkirim = 0")
    if 'penerima' not in kolom:
        c.execute("ALTER TABLE pesan ADD COLUMN penerima TEXT")
    c.execute("UPDATE pesan SET penerima = ? WHERE (penerima IS NULL OR TRIM(penerima) = '') AND LOWER(TRIM(pengirim)) != ?",
              (SUPER_USER, SUPER_USER))
    lawan_lama = [r[0] for r in c.execute(
        "SELECT DISTINCT LOWER(TRIM(pengirim)) FROM pesan WHERE pengirim IS NOT NULL AND LOWER(TRIM(pengirim)) != ?",
        (SUPER_USER,)
    ).fetchall() if r[0]]
    if len(lawan_lama) == 1:
        c.execute("UPDATE pesan SET penerima = ? WHERE (penerima IS NULL OR TRIM(penerima) = '') AND LOWER(TRIM(pengirim)) = ?",
                  (lawan_lama[0], SUPER_USER))
    c.execute("PRAGMA table_info(chat_accounts)")
    kolom_akun = {row[1] for row in c.fetchall()}
    if 'aktif' not in kolom_akun:
        c.execute("ALTER TABLE chat_accounts ADD COLUMN aktif INTEGER NOT NULL DEFAULT 1")
    c.execute("PRAGMA table_info(push_subscriptions)")
    kolom_sub = {row[1] for row in c.fetchall()}
    for nama_kolom in ('terakhir_daftar', 'terakhir_push', 'hasil_push'):
        if nama_kolom not in kolom_sub:
            c.execute(f"ALTER TABLE push_subscriptions ADD COLUMN {nama_kolom} TEXT")
    c.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_pesan_klien_id ON pesan(klien_id) WHERE klien_id IS NOT NULL")
    c.execute("CREATE INDEX IF NOT EXISTS idx_pesan_pair ON pesan(LOWER(pengirim), LOWER(penerima), id)")
    password_superuser = os.environ.get('SUPER_USER_PASSWORD')
    if password_superuser:
        c.execute("""
            INSERT OR IGNORE INTO chat_accounts
                (nama_key, nama, password_hash)
            VALUES (?, ?, ?)
        """, (
            SUPER_USER,
            SUPER_USER,
            generate_password_hash(password_superuser)
        ))
    
    
    conn.commit()
    conn.close()

init_db()

JUMLAH_PER_HALAMAN = 50
JUMLAH_ADMIN = 25
PESAN_KOLOM = "id, pengirim, penerima, isi, waktu, status_baca, tipe, balas_id, diedit, dihapus, klien_id, status_terkirim"
REAKSI_PESAN = {'👍', '❤️', '😂', '😮', '😢', '🙏'}

def ringkas_reaksi(conn, pesan_id, viewer):
    rows = conn.execute("""
        SELECT emoji, COUNT(*), SUM(CASE WHEN nama_key = ? THEN 1 ELSE 0 END)
        FROM message_reactions
        WHERE pesan_id = ?
        GROUP BY emoji
    """, (norm(viewer), pesan_id)).fetchall()
    return [{'emoji': emoji, 'jumlah': jumlah, 'oleh_saya': bool(oleh_saya)}
            for emoji, jumlah, oleh_saya in rows]

def baris_ke_dict(conn, r, viewer):
    viewer_key = norm(viewer)
    d = {
        'id': r[0], 'pengirim': r[1], 'penerima': r[2],
        'isi': '' if r[9] else r[3], 'waktu': r[4],
        'status_baca': r[5], 'status_terkirim': r[11],
        'tipe': r[6], 'diedit': r[8],
        'dihapus': r[9], 'klien_id': r[10], 'balas': None,
        'reactions': [] if r[9] else ringkas_reaksi(conn, r[0], viewer_key),
        'disimpan': bool(conn.execute(
            "SELECT 1 FROM saved_messages WHERE pesan_id = ? AND nama_key = ?",
            (r[0], viewer_key)
        ).fetchone()),
    }

    if r[7]:
        b = conn.execute("""
            SELECT p.id, p.pengirim, p.isi, p.tipe, p.dihapus,
                   EXISTS(
                       SELECT 1 FROM pesan_disembunyikan h
                       WHERE h.pesan_id = p.id AND h.nama_key = ?
                   )
            FROM pesan p
            WHERE p.id = ?
        """, (norm(viewer), r[7])).fetchone()

        if b:
            tersembunyi = bool(b[5])
            d['balas'] = {
                'id': b[0],
                'pengirim': b[1],
                'isi': '' if b[4] or tersembunyi else b[2],
                'tipe': b[3],
                'dihapus': bool(b[4] or tersembunyi),
            }

    return d

def ambil_pesan(user_a, user_b, sebelum_id=None):
    a, b = norm(user_a), norm(user_b)
    if not a or not b:
        return [], False

    conn = sqlite3.connect(DB_PATH)
    kondisi_pair = """
        (
            (LOWER(TRIM(pengirim)) = ? AND LOWER(TRIM(penerima)) = ?)
            OR
            (LOWER(TRIM(pengirim)) = ? AND LOWER(TRIM(penerima)) = ?)
        )
    """
    kondisi_batas = """
        id > COALESCE((
            SELECT sampai_id
            FROM chat_dihapus
            WHERE nama_key = ? AND lawan_key = ?
        ), 0)
    """
    kondisi_tersembunyi = """
        NOT EXISTS (
            SELECT 1
            FROM pesan_disembunyikan
            WHERE pesan_id = pesan.id AND nama_key = ?
        )
    """
    params = [a, b, b, a, a, b, a]

    if sebelum_id:
        rows = conn.execute(
            f"""SELECT {PESAN_KOLOM} FROM pesan
                WHERE {kondisi_pair} AND {kondisi_batas}
                  AND {kondisi_tersembunyi} AND id < ?
                ORDER BY id DESC LIMIT ?""",
            params + [sebelum_id, JUMLAH_PER_HALAMAN + 1]
        ).fetchall()
    else:
        rows = conn.execute(
            f"""SELECT {PESAN_KOLOM} FROM pesan
                WHERE {kondisi_pair} AND {kondisi_batas}
                  AND {kondisi_tersembunyi}
                ORDER BY id DESC LIMIT ?""",
            params + [JUMLAH_PER_HALAMAN + 1]
        ).fetchall()

    ada_lagi = len(rows) > JUMLAH_PER_HALAMAN
    rows = rows[:JUMLAH_PER_HALAMAN][::-1]
    hasil = [baris_ke_dict(conn, row, a) for row in rows]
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
last_seen, display_names = muat_last_seen_db()

# Panggilan suara (state global)
panggilan = None
DERING_DETIK = 45

@app.route('/static/uploads/<path:filename>')
def serve_upload(filename):
    return send_from_directory(UPLOAD_FOLDER, filename)

@app.route('/sw.js')
def service_worker():
    resp = make_response(send_from_directory(os.path.join(BASE_DIR, 'static'), 'sw.js'))
    resp.headers['Content-Type'] = 'application/javascript'
    resp.headers['Cache-Control'] = 'no-cache'
    resp.headers['Service-Worker-Allowed'] = '/'
    return resp

@app.route('/')
def index():
    return render_template(
        'index.html',
        super_user=SUPER_USER,
        vapid_public_key=VAPID_PUBLIC_KEY,
        vapid_push_enabled=VAPID_PUSH_ENABLED,
    )

def akun_chat_saat_ini():
    nama_key = norm(session.get('chat_user'))
    if not nama_key:
        return None

    conn = sqlite3.connect(DB_PATH)
    row = conn.execute("""
        SELECT nama_key, nama, foto_profil
        FROM chat_accounts
        WHERE nama_key = ? AND aktif = 1
    """, (nama_key,)).fetchone()
    conn.close()
    return row


@app.route('/api/register', methods=['POST'])
def api_register():
    data = request.get_json(silent=True) or {}
    nama = (data.get('nama') or '').strip()
    password = data.get('password') or ''
    nama_key = norm(nama)

    if len(nama) < 2 or len(nama) > 15 or any(ord(ch) < 32 for ch in nama):
        return jsonify({
            'status': 'error',
            'message': 'Nama harus 2–15 karakter.'
        }), 400

    if len(password) < 8 or len(password) > 128:
        return jsonify({
            'status': 'error',
            'message': 'Password harus 8–128 karakter.'
        }), 400

    if nama_key == SUPER_USER:
        return jsonify({
            'status': 'error',
            'message': 'Nama superuser hanya dapat dibuat oleh pemilik server.'
        }), 403

    conn = sqlite3.connect(DB_PATH)
    try:
        conn.execute("""
            INSERT INTO chat_accounts (nama_key, nama, password_hash)
            VALUES (?, ?, ?)
        """, (nama_key, nama, generate_password_hash(password)))
        conn.commit()
    except sqlite3.IntegrityError:
        conn.close()
        return jsonify({
            'status': 'error',
            'message': 'Nama itu sudah terdaftar. Silakan masuk.'
        }), 409

    conn.close()

    session.clear()
    session.permanent = True
    session['chat_user'] = nama_key

    return jsonify({
        'status': 'ok',
        'nama': nama,
        'nama_key': nama_key
    })


@app.route('/api/login', methods=['POST'])
def api_login():
    data = request.get_json(silent=True) or {}
    nama_key = norm(data.get('nama'))
    password = data.get('password') or ''

    conn = sqlite3.connect(DB_PATH)
    row = conn.execute("""
        SELECT nama_key, nama, password_hash, aktif
        FROM chat_accounts
        WHERE nama_key = ?
    """, (nama_key,)).fetchone()
    conn.close()

    if not row or not check_password_hash(row[2], password):
        return jsonify({
            'status': 'error',
            'message': 'Nama atau password salah. Jika belum punya akun, daftar dahulu.'
        }), 401
    if not row[3]:
        return jsonify({
            'status': 'error',
            'message': 'Akun ini sedang dinonaktifkan. Hubungi admin.'
        }), 403

    session.clear()
    session.permanent = True
    session['chat_user'] = row[0]

    return jsonify({
        'status': 'ok',
        'nama': row[1],
        'nama_key': row[0]
    })


@app.route('/api/me')
def api_me():
    akun = akun_chat_saat_ini()
    if not akun:
        session.clear()
        return jsonify({'status': 'error'}), 401

    return jsonify({
        'status': 'ok',
        'nama': akun[1],
        'nama_key': akun[0]
    })


@app.route('/api/logout', methods=['POST'])
def api_logout():
    session.clear()
    return jsonify({'status': 'ok'})

@app.route('/api/profile/photo', methods=['POST'])
def api_upload_profile_photo():
    akun = akun_chat_saat_ini()
    if not akun:
        return jsonify({
            'status': 'error',
            'message': 'Silakan masuk kembali.'
        }), 401

    file = request.files.get('photo')
    if not file or not file.filename:
        return jsonify({
            'status': 'error',
            'message': 'Pilih foto terlebih dahulu.'
        }), 400

    isi_file = file.read(5 * 1024 * 1024 + 1)
    if len(isi_file) > 5 * 1024 * 1024:
        return jsonify({
            'status': 'error',
            'message': 'Ukuran foto maksimal 5 MB.'
        }), 413

    try:
        with Image.open(BytesIO(isi_file)) as sumber:
            if sumber.format not in {'JPEG', 'PNG', 'WEBP', 'GIF'}:
                return jsonify({
                    'status': 'error',
                    'message': 'Gunakan gambar JPEG, PNG, WEBP, atau GIF.'
                }), 400

            if sumber.width * sumber.height > 20_000_000:
                return jsonify({
                    'status': 'error',
                    'message': 'Resolusi gambar terlalu besar.'
                }), 400

            sumber.load()
            gambar = ImageOps.exif_transpose(sumber)
            gambar.thumbnail((512, 512))

            if gambar.mode in ('RGBA', 'LA'):
                rgba = gambar.convert('RGBA')
                latar = Image.new('RGB', rgba.size, (255, 255, 255))
                latar.paste(rgba, mask=rgba.getchannel('A'))
                gambar = latar
            else:
                gambar = gambar.convert('RGB')

            keluaran = BytesIO()
            gambar.save(keluaran, format='JPEG', quality=88, optimize=True)

    except (UnidentifiedImageError, OSError, Image.DecompressionBombError):
        return jsonify({
            'status': 'error',
            'message': 'File yang dipilih bukan gambar yang valid.'
        }), 400

    filename = f"{uuid.uuid4().hex}.jpg"
    path = os.path.join(PROFILE_FOLDER, filename)

    with open(path, 'wb') as foto:
        foto.write(keluaran.getvalue())

    nama_key, nama, foto_lama = akun

    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        "UPDATE chat_accounts SET foto_profil = ? WHERE nama_key = ?",
        (filename, nama_key)
    )
    conn.commit()
    conn.close()

    if foto_lama and os.path.basename(foto_lama) == foto_lama:
        path_lama = os.path.join(PROFILE_FOLDER, foto_lama)
        if os.path.isfile(path_lama):
            os.remove(path_lama)

    versi = int(time.time())
    socketio.emit('profile_photo_updated', {
        'nama_key': nama_key,
        'versi': versi
    })

    return jsonify({
        'status': 'ok',
        'versi': versi
    })


@app.route('/profile-photo/<nama_key>')
def profile_photo(nama_key):
    nama_key = norm(nama_key)

    conn = sqlite3.connect(DB_PATH)
    row = conn.execute(
        "SELECT foto_profil FROM chat_accounts WHERE nama_key = ?",
        (nama_key,)
    ).fetchone()
    conn.close()

    if not row or not row[0] or os.path.basename(row[0]) != row[0]:
        return '', 404

    response = send_from_directory(
        PROFILE_FOLDER,
        row[0],
        mimetype='image/jpeg',
        max_age=0
    )
    response.headers['Cache-Control'] = 'no-store'
    return response



# --- HELPER ONLINE ---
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

def hitung_pesan_belum_dibaca(nama):
    nama_key = norm(nama)
    if not nama_key:
        return 0
    conn = sqlite3.connect(DB_PATH)
    jumlah = conn.execute("""
        SELECT COUNT(*)
        FROM pesan AS p
        WHERE LOWER(TRIM(p.penerima)) = ?
          AND p.status_baca = 0
          AND p.dihapus = 0
          AND p.id > COALESCE((
              SELECT d.sampai_id
              FROM chat_dihapus AS d
              WHERE d.nama_key = ?
                AND d.lawan_key = LOWER(TRIM(p.pengirim))
          ), 0)
          AND NOT EXISTS (
              SELECT 1
              FROM pesan_disembunyikan AS h
              WHERE h.pesan_id = p.id AND h.nama_key = ?
          )
    """, (nama_key, nama_key, nama_key)).fetchone()[0]
    conn.close()
    return jumlah

def kirim_jumlah_pesan_belum_dibaca(nama):
    emit_ke_user(nama, 'unread_count', {
        'jumlah': hitung_pesan_belum_dibaca(nama)
    })

def kirim_pesan_menunggu_terkirim(nama):
    nama_key = norm(nama)
    if not nama_key:
        return
    conn = sqlite3.connect(DB_PATH)
    rows = conn.execute(f"""
        SELECT {PESAN_KOLOM}
        FROM pesan p
        WHERE LOWER(TRIM(p.penerima)) = ?
          AND p.status_terkirim = 0
        ORDER BY p.id
        LIMIT 50
    """, (nama_key,)).fetchall()
    pesan = [baris_ke_dict(conn, row, nama_key) for row in rows]
    conn.close()
    if pesan:
        emit_ke_user(nama_key, 'pesan_menunggu_terkirim', {'pesan': pesan})

def last_seen_pengguna_offline():
    online_keys = {norm(nama) for nama in online_users.values()}
    return {
        key: waktu
        for key, waktu in last_seen.items()
        if key != SUPER_USER and key not in online_keys
    }

def simpan_status_di_latar(nama, terakhir_dilihat=None):
    try:
        simpan_user_status(nama, terakhir_dilihat=terakhir_dilihat)
    except sqlite3.Error:
        app.logger.exception("Gagal menyimpan status pengguna %s", norm(nama))

def selesaikan_pendaftaran_online(nama, sid):
    if online_users.get(sid) != nama:
        return
    simpan_status_di_latar(nama)
    try:
        if is_super_user(nama):
            kirim_daftar_percakapan_ke_super(to_sid=sid)
        else:
            kirim_daftar_percakapan_ke_super()
    except sqlite3.Error:
        app.logger.exception("Gagal memperbarui daftar chat setelah %s online", norm(nama))

def is_sedang_membuka_chat_dengan(penerima_target, pengirim_target):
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
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()

    kandidat = {}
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

    for k in list(kandidat.keys()):
        if k in display_names:
            kandidat[k] = display_names[k]
    for nm in online_users.values():
        k = norm(nm)
        if k in kandidat:
            kandidat[k] = nm

    hasil = []
    for k, nama_tampil in kandidat.items():
        batas_row = c.execute(
            """
            SELECT sampai_id
            FROM chat_dihapus
            WHERE nama_key = ? AND lawan_key = ?
            """,
            (SUPER_USER, k)
        ).fetchone()
        batas_id = batas_row[0] if batas_row else 0

        row = c.execute(f"""
            SELECT {PESAN_KOLOM}
            FROM pesan
            WHERE (
                (LOWER(TRIM(pengirim)) = ? AND LOWER(TRIM(penerima)) = ?)
                OR
                (LOWER(TRIM(pengirim)) = ? AND LOWER(TRIM(penerima)) = ?)
            )
            AND id > ?
            ORDER BY id DESC
            LIMIT 1
        """, (k, SUPER_USER, SUPER_USER, k, batas_id)).fetchone()

        if batas_row and not row:
            continue

        unread = c.execute("""
            SELECT COUNT(*)
            FROM pesan
            WHERE LOWER(TRIM(pengirim)) = ?
              AND LOWER(TRIM(penerima)) = ?
              AND status_baca = 0
              AND dihapus = 0
              AND id > ?
              AND NOT EXISTS (
                  SELECT 1
                  FROM pesan_disembunyikan AS h
                  WHERE h.pesan_id = pesan.id AND h.nama_key = ?
              )
        """, (k, SUPER_USER, batas_id, SUPER_USER)).fetchone()[0]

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
        ), reverse=True
    )
    return hasil

def kirim_daftar_percakapan_ke_super(to_sid=None):
    data = ambil_daftar_percakapan()
    payload = {
        'percakapan': data,
        'unread_total': hitung_pesan_belum_dibaca(SUPER_USER),
    }
    if to_sid:
        socketio.emit('daftar_percakapan', payload, to=to_sid)
    else:
        for sid in sids_super():
            socketio.emit('daftar_percakapan', payload, to=sid)

# --- CONNECT (hanya satu, yang kedua dipertahankan) ---
@socketio.on('connect')
def handle_connect(auth=None):
    if not session.get('chat_user'):
        return False

@socketio.on('minta_percakapan')
def handle_minta_percakapan():
    nama = online_users.get(request.sid)
    if not nama:
        return

    if is_super_user(nama):
        kirim_daftar_percakapan_ke_super(to_sid=request.sid)
        return

    lawan = SUPER_USER
    conn = sqlite3.connect(DB_PATH)

    batas = conn.execute(
        "SELECT sampai_id FROM chat_dihapus WHERE nama_key = ? AND lawan_key = ?",
        (norm(nama), norm(lawan))
    ).fetchone()

    if batas:
        pesan_baru = conn.execute("""
            SELECT 1 FROM pesan
            WHERE (
                (LOWER(TRIM(pengirim)) = ? AND LOWER(TRIM(penerima)) = ?)
                OR
                (LOWER(TRIM(pengirim)) = ? AND LOWER(TRIM(penerima)) = ?)
            )
            AND id > ?
            LIMIT 1
        """, (norm(nama), norm(lawan), norm(lawan), norm(nama), batas[0])).fetchone()
        terlihat = bool(pesan_baru)
    else:
        terlihat = True

    conn.close()
    emit('status_chat_pribadi', {
        'terlihat': terlihat,
        'unread': hitung_pesan_belum_dibaca(nama),
    }, to=request.sid)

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
        'pesan': pesan, 'ada_lagi': ada_lagi,
        'tambahan': bool(sebelum_id), 'lawan': lawan,
    })

@socketio.on('pesan_tersampaikan')
def handle_pesan_tersampaikan(data=None):
    nama = online_users.get(request.sid)
    if not nama or not isinstance(data, dict):
        return {'status': 'error', 'message': 'Sesi tidak valid'}

    raw_ids = data.get('ids')
    if raw_ids is None:
        raw_ids = [data.get('id')]
    if not isinstance(raw_ids, list) or len(raw_ids) > 100:
        return {'status': 'error', 'message': 'Daftar pesan tidak valid'}

    pesan_ids = []
    for raw_id in raw_ids:
        if isinstance(raw_id, bool):
            return {'status': 'error', 'message': 'ID pesan tidak valid'}
        try:
            pesan_id = int(raw_id)
        except (TypeError, ValueError):
            return {'status': 'error', 'message': 'ID pesan tidak valid'}
        if pesan_id <= 0:
            return {'status': 'error', 'message': 'ID pesan tidak valid'}
        if pesan_id not in pesan_ids:
            pesan_ids.append(pesan_id)

    if not pesan_ids:
        return {'status': 'ok', 'jumlah': 0}

    placeholders = ','.join('?' for _ in pesan_ids)
    conn = sqlite3.connect(DB_PATH)
    rows = conn.execute(f"""
        SELECT id, pengirim
        FROM pesan
        WHERE id IN ({placeholders})
          AND LOWER(TRIM(penerima)) = ?
          AND status_terkirim = 0
    """, (*pesan_ids, norm(nama))).fetchall()
    if rows:
        delivered_ids = [row[0] for row in rows]
        delivered_placeholders = ','.join('?' for _ in delivered_ids)
        conn.execute(f"""
            UPDATE pesan SET status_terkirim = 1
            WHERE id IN ({delivered_placeholders})
              AND LOWER(TRIM(penerima)) = ?
              AND status_terkirim = 0
        """, (*delivered_ids, norm(nama)))
        conn.commit()
    conn.close()

    terkirim_per_pengirim = {}
    for pesan_id, pengirim in rows:
        terkirim_per_pengirim.setdefault(norm(pengirim), []).append(pesan_id)
    for pengirim, delivered_ids in terkirim_per_pengirim.items():
        emit_ke_user(pengirim, 'pesan_telah_terkirim', {
            'ids': delivered_ids,
            'oleh': norm(nama),
        })
    if rows:
        kirim_pesan_menunggu_terkirim(nama)
    return {'status': 'ok', 'jumlah': len(rows)}

@socketio.on('toggle_reaction')
def handle_toggle_reaction(data=None):
    nama = online_users.get(request.sid)
    if not nama or not isinstance(data, dict):
        return {'status': 'error', 'message': 'Sesi tidak valid'}
    try:
        pesan_id = int(data.get('id'))
    except (TypeError, ValueError):
        return {'status': 'error', 'message': 'ID pesan tidak valid'}
    emoji = data.get('emoji')
    if not isinstance(emoji, str) or emoji not in REAKSI_PESAN:
        return {'status': 'error', 'message': 'Reaksi tidak valid'}

    conn = sqlite3.connect(DB_PATH)
    row = conn.execute(
        "SELECT pengirim, penerima, dihapus FROM pesan WHERE id = ?", (pesan_id,)
    ).fetchone()
    if not row or row[2] or norm(nama) not in {norm(row[0]), norm(row[1])}:
        conn.close()
        return {'status': 'error', 'message': 'Pesan tidak ditemukan'}
    nama_key = norm(nama)
    existing = conn.execute(
        "SELECT emoji FROM message_reactions WHERE pesan_id = ? AND nama_key = ?",
        (pesan_id, nama_key)
    ).fetchone()
    if existing and existing[0] == emoji:
        conn.execute(
            "DELETE FROM message_reactions WHERE pesan_id = ? AND nama_key = ?",
            (pesan_id, nama_key)
        )
    else:
        conn.execute("""
            INSERT INTO message_reactions (pesan_id, nama_key, emoji)
            VALUES (?, ?, ?)
            ON CONFLICT(pesan_id, nama_key) DO UPDATE SET emoji = excluded.emoji
        """, (pesan_id, nama_key, emoji))
    conn.commit()
    conn.close()
    emit_ke_pasangan(row[0], row[1], 'reaksi_pesan_diperbarui', {'id': pesan_id})
    return {'status': 'ok'}

@socketio.on('toggle_saved_message')
def handle_toggle_saved_message(data=None):
    nama = online_users.get(request.sid)
    if not nama or not isinstance(data, dict):
        return {'status': 'error', 'message': 'Sesi tidak valid'}
    try:
        pesan_id = int(data.get('id'))
    except (TypeError, ValueError):
        return {'status': 'error', 'message': 'ID pesan tidak valid'}

    conn = sqlite3.connect(DB_PATH)
    row = conn.execute(
        "SELECT pengirim, penerima, dihapus FROM pesan WHERE id = ?", (pesan_id,)
    ).fetchone()
    if not row or row[2] or norm(nama) not in {norm(row[0]), norm(row[1])}:
        conn.close()
        return {'status': 'error', 'message': 'Pesan tidak ditemukan'}
    nama_key = norm(nama)
    existing = conn.execute(
        "SELECT 1 FROM saved_messages WHERE pesan_id = ? AND nama_key = ?",
        (pesan_id, nama_key)
    ).fetchone()
    if existing:
        conn.execute(
            "DELETE FROM saved_messages WHERE pesan_id = ? AND nama_key = ?",
            (pesan_id, nama_key)
        )
        disimpan = False
    else:
        conn.execute(
            "INSERT INTO saved_messages (pesan_id, nama_key, created_at) VALUES (?, ?, ?)",
            (pesan_id, nama_key, waktu_jakarta())
        )
        disimpan = True
    conn.commit()
    conn.close()
    for sid in sids_untuk(nama):
        socketio.emit('pesan_tersimpan_diperbarui', {
            'id': pesan_id, 'disimpan': disimpan
        }, to=sid)
    return {'status': 'ok', 'id': pesan_id, 'disimpan': disimpan}

@socketio.on('minta_pesan_tersimpan')
def handle_minta_pesan_tersimpan():
    nama = online_users.get(request.sid)
    if not nama:
        emit('daftar_pesan_tersimpan', {'pesan': []})
        return
    conn = sqlite3.connect(DB_PATH)
    rows = conn.execute(f"""
        SELECT {PESAN_KOLOM}, p.pengirim, p.penerima
        FROM saved_messages AS s
        JOIN pesan AS p ON p.id = s.pesan_id
        WHERE s.nama_key = ? AND p.dihapus = 0
        ORDER BY s.created_at DESC, p.id DESC
        LIMIT 100
    """, (norm(nama),)).fetchall()
    hasil = []
    for row in rows:
        peer = row[12] if norm(row[11]) == norm(nama) else row[11]
        hasil.append({
            'pesan': baris_ke_dict(conn, row, nama),
            'lawan': norm(peer),
            'nama_lawan': ambil_nama_display(peer),
        })
    conn.close()
    emit('daftar_pesan_tersimpan', {'pesan': hasil})

# --- USER ONLINE ---
@socketio.on('user_online')
def handle_user_online(data=None):
    nama_key = norm(session.get('chat_user'))
    if not nama_key:
        return {'status': 'error', 'message': 'Sesi tidak valid'}

    conn = sqlite3.connect(DB_PATH)
    row = conn.execute(
        "SELECT nama FROM chat_accounts WHERE nama_key = ? AND aktif = 1",
        (nama_key,)
    ).fetchone()
    conn.close()

    if not row:
        return {'status': 'error', 'message': 'Akun tidak aktif atau tidak ditemukan'}

    nama = row[0]
    key = norm(nama)
    online_users[request.sid] = nama
    display_names[key] = nama
    last_seen.pop(key, None)
    aktif_users.setdefault(request.sid, {'aktif': False, 'lawan': None if is_super_user(nama) else SUPER_USER})
    kirim_pesan_menunggu_terkirim(nama)
    print(f"🟢 {nama} ONLINE ({'SUPER' if is_super_user(nama) else 'USER'})")

    if panggilan and panggilan['status'] == 'berdering' and panggilan['penerima_norm'] == key:
        emit('call_incoming', {
            'dari': panggilan['penelpon'],
            'dari_key': panggilan['penelpon_norm'],
        })

    if is_super_user(nama):
        for sid, nm in online_users.items():
            if not is_super_user(nm):
                emit('update_status', {'nama': nama, 'key': SUPER_USER, 'status': 'online'}, to=sid)
        online_keys = {norm(nm) for nm in online_users.values() if not is_super_user(nm)}
        for k in online_keys:
            emit('update_status', {'nama': ambil_nama_display(k), 'key': k, 'status': 'online'}, to=request.sid)
        emit('update_last_seen', last_seen_pengguna_offline(), to=request.sid)
    else:
        for sid in sids_super():
            emit('update_status', {'nama': nama, 'key': key, 'status': 'online'}, to=sid)
        toni_online = is_user_online(SUPER_USER)
        emit('update_status', {
            'nama': ambil_nama_display(SUPER_USER), 'key': SUPER_USER,
            'status': 'online' if toni_online else 'offline',
        }, to=request.sid)
    socketio.start_background_task(selesaikan_pendaftaran_online, nama, request.sid)
    return {'status': 'ok'}

def tandai_dibaca(pembaca, lawan):
    p_norm, l_norm = norm(pembaca), norm(lawan)
    if not p_norm or not l_norm:
        return
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("""
        UPDATE pesan SET status_baca = 1, status_terkirim = 1
        WHERE LOWER(TRIM(pengirim)) = ? AND LOWER(TRIM(penerima)) = ? AND status_baca = 0
    """, (l_norm, p_norm))
    berubah = c.rowcount
    conn.commit()
    conn.close()
    if berubah:
        emit_ke_user(l_norm, 'pesan_telah_dibaca', {'untuk': l_norm, 'oleh': p_norm})
        kirim_jumlah_pesan_belum_dibaca(pembaca)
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
    if sids_untuk(key):
        return
    print(f"🔴 {nama} OFFLINE")
    tz_jakarta = pytz.timezone('Asia/Jakarta')
    waktu_sekarang = datetime.now(tz_jakarta).strftime("%Y-%m-%d %H:%M")
    last_seen[key] = waktu_sekarang
    if is_super_user(nama):
        for sid, nm in online_users.items():
            if not is_super_user(nm):
                emit('update_status', {'nama': nama, 'key': SUPER_USER, 'status': 'offline'}, to=sid)
    else:
        for sid in sids_super():
            emit('update_status', {
                'nama': nama, 'key': key, 'status': 'offline', 'last_seen': waktu_sekarang
            }, to=sid)
            emit('update_last_seen', last_seen_pengguna_offline(), to=sid)
        socketio.start_background_task(kirim_daftar_percakapan_ke_super)
    socketio.start_background_task(simpan_status_di_latar, nama, waktu_sekarang)

# --- MINTA STATUS ---
@socketio.on('minta_status')
def handle_minta_status(data=None):
    nama = online_users.get(request.sid)
    if not nama:
        return
    if is_super_user(nama):
        online_keys = {norm(nm) for nm in online_users.values() if not is_super_user(nm)}
        for k in online_keys:
            emit('update_status', {'nama': ambil_nama_display(k), 'key': k, 'status': 'online'}, to=request.sid)
        emit('update_last_seen', last_seen_pengguna_offline(), to=request.sid)
    else:
        toni_online = is_user_online(SUPER_USER)
        emit('update_status', {
            'nama': ambil_nama_display(SUPER_USER), 'key': SUPER_USER,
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
    if klien_id:
        ada = c.execute("SELECT id FROM pesan WHERE klien_id = ?", (klien_id,)).fetchone()
        if ada:
            conn.close()
            return {'status': 'ok', 'id': ada[0], 'klien_id': klien_id}
    if balas_id is not None:
        b = c.execute("SELECT pengirim, penerima FROM pesan WHERE id = ?", (balas_id,)).fetchone()
        p1, p2 = norm(pengirim), norm(penerima_display)
        if not b or {norm(b[0]), norm(b[1])} != {p1, p2}:
            balas_id = None
    status_awal = 1 if is_sedang_membuka_chat_dengan(penerima_key, pengirim) else 0
    c.execute(
        "INSERT INTO pesan (pengirim, penerima, isi, waktu, status_baca, status_terkirim, tipe, balas_id, klien_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (pengirim, penerima_display, isi, waktu_sekarang, status_awal, status_awal, tipe, balas_id, klien_id)
    )
    pesan_id = c.lastrowid
    conn.commit()
    
    row = c.execute(
        f"SELECT {PESAN_KOLOM} FROM pesan WHERE id = ?",
        (pesan_id,)
    ).fetchone()

    payload_pengirim = baris_ke_dict(conn, row, pengirim)
    payload_penerima = baris_ke_dict(conn, row, penerima_key)
    conn.close()

    display_names.setdefault(penerima_key, penerima_display)

    emit_ke_user(pengirim, 'message', payload_pengirim)
    emit_ke_user(penerima_key, 'message', payload_penerima)
    kirim_jumlah_pesan_belum_dibaca(penerima_key)

    kirim_daftar_percakapan_ke_super()
    if not is_sedang_membuka_chat_dengan(penerima_key, pengirim):
        ringkas = isi if tipe == 'teks' else ("🎤 Pesan suara" if tipe == 'suara' else "📷 Mengirim foto")
        kirim_push_ke_user(pengirim, penerima_key, ringkas)
    return {'status': 'ok', 'id': pesan_id, 'klien_id': klien_id}


@socketio.on('hapus_percakapan')
def handle_hapus_percakapan(data=None):
    nama = online_users.get(request.sid)
    if not nama or not isinstance(data, dict):
        return {'status': 'error', 'message': 'Sesi tidak valid'}

    lawan = tentukan_lawan(nama, data.get('lawan'))
    if not lawan:
        return {'status': 'error', 'message': 'Percakapan tidak valid'}

    a, b = norm(nama), norm(lawan)
    conn = sqlite3.connect(DB_PATH)

    batas_id = conn.execute("""
        SELECT COALESCE(MAX(id), 0)
        FROM pesan
        WHERE (
            (LOWER(TRIM(pengirim)) = ? AND LOWER(TRIM(penerima)) = ?)
            OR
            (LOWER(TRIM(pengirim)) = ? AND LOWER(TRIM(penerima)) = ?)
        )
    """, (a, b, b, a)).fetchone()[0]

    conn.execute("""
        INSERT INTO chat_dihapus (nama_key, lawan_key, sampai_id)
        VALUES (?, ?, ?)
        ON CONFLICT(nama_key, lawan_key)
        DO UPDATE SET sampai_id = MAX(chat_dihapus.sampai_id, excluded.sampai_id)
    """, (a, b, batas_id))

    conn.commit()
    conn.close()

    emit_ke_user(nama, 'percakapan_dihapus', {'lawan': b})
    kirim_jumlah_pesan_belum_dibaca(nama)

    if is_super_user(nama):
        kirim_daftar_percakapan_ke_super()

    return {'status': 'ok'}



# --- HAPUS PESAN ---
@socketio.on('hapus_pesan')
def handle_hapus_pesan(data=None):
    nama = online_users.get(request.sid)
    if not nama or not isinstance(data, dict):
        return {'status': 'error', 'message': 'Sesi tidak valid'}
    try:
        pesan_id = int(data.get('id'))
    except (TypeError, ValueError):
        return {'status': 'error', 'message': 'ID pesan tidak valid'}
    if isinstance(data.get('id'), bool) or pesan_id <= 0:
        return {'status': 'error', 'message': 'ID pesan tidak valid'}

    conn = sqlite3.connect(DB_PATH)
    row = conn.execute(
        "SELECT pengirim, penerima, dihapus FROM pesan WHERE id = ?",
        (pesan_id,)
    ).fetchone()
    if not row or norm(row[0]) != norm(nama):
        conn.close()
        return {
            'status': 'error',
            'message': 'Kamu hanya dapat menghapus pesan milikmu sendiri.'
        }
    if row[2]:
        conn.close()
        return {'status': 'error', 'message': 'Pesan sudah dihapus'}

    conn.execute("DELETE FROM message_reactions WHERE pesan_id = ?", (pesan_id,))
    conn.execute("DELETE FROM saved_messages WHERE pesan_id = ?", (pesan_id,))
    conn.execute("DELETE FROM pesan_disembunyikan WHERE pesan_id = ?", (pesan_id,))
    conn.execute("UPDATE pesan SET dihapus = 1, isi = '' WHERE id = ?", (pesan_id,))
    conn.commit()
    conn.close()
    emit_ke_pasangan(row[0], row[1], 'pesan_dihapus', {'id': pesan_id})
    kirim_jumlah_pesan_belum_dibaca(row[1])
    kirim_daftar_percakapan_ke_super()
    return {'status': 'ok'}

@socketio.on('hapus_untuk_saya')
def handle_hapus_untuk_saya(data=None):
    nama = online_users.get(request.sid)
    if not nama or not isinstance(data, dict):
        return {'status': 'error', 'message': 'Sesi tidak valid'}

    try:
        pesan_id = int(data.get('id'))
    except (TypeError, ValueError):
        return {'status': 'error', 'message': 'ID pesan tidak valid'}

    conn = sqlite3.connect(DB_PATH)
    row = conn.execute(
        "SELECT pengirim, penerima FROM pesan WHERE id = ?",
        (pesan_id,)
    ).fetchone()

    if not row or norm(nama) != norm(row[0]):
        conn.close()
        return {
            'status': 'error',
            'message': 'Kamu hanya dapat menghapus pesan milikmu sendiri.'
        }

    conn.execute(
        "INSERT OR IGNORE INTO pesan_disembunyikan (pesan_id, nama_key) VALUES (?, ?)",
        (pesan_id, norm(nama))
    )
    conn.execute(
        "DELETE FROM saved_messages WHERE pesan_id = ? AND nama_key = ?",
        (pesan_id, norm(nama))
    )
    conn.commit()
    conn.close()

    emit_ke_user(nama, 'pesan_disembunyikan', {'id': pesan_id})
    kirim_jumlah_pesan_belum_dibaca(nama)
    for sid in sids_untuk(nama):
        socketio.emit('pesan_tersimpan_diperbarui', {
            'id': pesan_id, 'disimpan': False
        }, to=sid)
    return {'status': 'ok'}

# --- EDIT PESAN ---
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

# --- PUSH ---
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

def kirim_push_ke_user(pengirim, penerima_key, isi, judul=None, tag=None, jenis=None):
    if not VAPID_PUSH_ENABLED:
        return
    p_norm = norm(penerima_key)
    s_norm = norm(pengirim)
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    subs = c.execute(
        "SELECT nama, endpoint, p256dh, auth FROM push_subscriptions WHERE LOWER(TRIM(nama)) = ?",
        (p_norm,)
    ).fetchall()
    conn.close()
    jumlah = hitung_pesan_belum_dibaca(p_norm)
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
                    "icon": f"/profile-photo/{quote(s_norm)}" if jenis == "panggilan" else "/static/icon-192.png",
                    "badge": "/static/icon-192.png",
                    "tag": tag or f"chat-{s_norm}",
                    "unread": jumlah,
                    "url": url_tujuan,
                    "lawan": s_norm if p_norm == SUPER_USER else SUPER_USER,
                    "jenis": jenis or "pesan",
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

# --- TELEPON SUARA ---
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
    socketio.start_background_task(
        kirim_push_ke_user, nama, penerima_norm, "Ketuk untuk membuka panggilan",
        f"Panggilan suara dari {nama}", f"call-{norm(nama)}", "panggilan")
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
    waktu_diangkat = int(time.time() * 1000)
    emit('call_accepted', {}, to=p['penelpon_sid'])
    for sid in (p['penelpon_sid'], p['penerima_sid']):
        socketio.emit('call_connected', {'waktu_diangkat': waktu_diangkat}, to=sid)
    for sid in sids_untuk(p['penerima_norm']):
        if sid != request.sid:
            emit('call_taken', {}, to=sid)
    return {'status': 'ok'}

@socketio.on('call_reject')
def handle_call_reject(data=None):
    global panggilan

    p = panggilan
    nama = online_users.get(request.sid)

    if not p:
        return {'status': 'error'}

    if (
        p['status'] == 'berdering'
        and nama
        and norm(nama) == p['penerima_norm']
    ):
        penelpon_sid = p['penelpon_sid']

        panggilan = None

        emit(
            'call_rejected',
            {'nama': nama},
            to=penelpon_sid
        )

        emit(
            'call_ended',
            {'alasan': 'ditolak'},
            to=request.sid
        )

        return {'status': 'ok'}

    return {'status': 'error'}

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
    servers = [
        {
            'urls': [
                'stun:stun.l.google.com:19302',
                'stun:stun1.l.google.com:19302'
            ]
        }
    ]

    turn_urls = os.environ.get('TURN_URL', '').strip()

    if turn_urls:
        servers.append({
            'urls': [
                url.strip()
                for url in turn_urls.split(',')
                if url.strip()
            ],
            'username': os.environ.get(
                'TURN_USERNAME',
                ''
            ),
            'credential': os.environ.get(
                'TURN_CREDENTIAL',
                ''
            )
        })

    return jsonify({
        'iceServers': servers
    })

# --- TYPING ---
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
ADMIN_PIN = os.environ.get('ADMIN_PIN', '123456')
MAKS_GAGAL = 5
KUNCI_DETIK = 300
gagal_login = {}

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

def butuh_csrf_admin():
    token = session.get('admin_csrf', '')
    supplied = request.headers.get('X-CSRF-Token', '')
    return bool(token and supplied and hmac.compare_digest(token, supplied))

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
            session['admin_csrf'] = secrets.token_urlsafe(32)
            session.permanent = True
            return render_template('admin_chat.html', login_sukses=True,
                                   csrf_token=session['admin_csrf'])
        catat_gagal(ip)
        return render_template('admin_chat.html', login_sukses=False, error="PIN salah."), 401
    if admin_login():
        session.setdefault('admin_csrf', secrets.token_urlsafe(32))
    return render_template('admin_chat.html', login_sukses=admin_login(),
                           csrf_token=session.get('admin_csrf', ''))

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

def putuskan_sesi_akun(nama, catat_last_seen=True):
    key = norm(nama)
    sids = [sid for sid, nama_online in online_users.items() if norm(nama_online) == key]
    for sid in sids:
        akhiri_panggilan_jika_terlibat(sid, 'akun dinonaktifkan')
        online_users.pop(sid, None)
        aktif_users.pop(sid, None)
        socketio.server.disconnect(sid, namespace='/')
    if sids and not sids_untuk(key):
        if catat_last_seen:
            waktu_sekarang = datetime.now(pytz.timezone('Asia/Jakarta')).strftime("%Y-%m-%d %H:%M")
            last_seen[key] = waktu_sekarang
        for sid in sids_super():
            emit('update_status', {
                'nama': nama, 'key': key, 'status': 'offline', 'last_seen': last_seen.get(key, '')
            }, to=sid)
        if catat_last_seen:
            socketio.start_background_task(simpan_status_di_latar, nama, last_seen[key])
        socketio.start_background_task(kirim_daftar_percakapan_ke_super)

@app.route('/admin/api/akun')
@butuh_admin
def admin_api_akun():
    conn = sqlite3.connect(DB_PATH)
    rows = conn.execute("""
        SELECT a.nama_key, a.nama, a.aktif, s.terakhir_dilihat
        FROM chat_accounts AS a
        LEFT JOIN user_status AS s ON s.nama_key = a.nama_key
        ORDER BY LOWER(a.nama), a.nama
    """).fetchall()
    conn.close()
    online = {norm(nama) for nama in online_users.values()}
    return jsonify({
        'akun': [{
            'nama_key': key,
            'nama': nama,
            'aktif': bool(aktif),
            'online': bool(aktif) and key in online,
            'terakhir_dilihat': terakhir_dilihat or '',
            'super_user': key == SUPER_USER,
        } for key, nama, aktif, terakhir_dilihat in rows]
    })

@app.route('/admin/api/akun/<nama_key>/status', methods=['POST'])
@butuh_admin
def admin_api_status_akun(nama_key):
    if not butuh_csrf_admin():
        return jsonify({'status': 'error', 'message': 'Permintaan tidak valid.'}), 403
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or type(data.get('aktif')) is not bool:
        return jsonify({'status': 'error', 'message': 'Status akun tidak valid.'}), 400
    key = norm(nama_key)
    if key == SUPER_USER:
        return jsonify({'status': 'error', 'message': 'Akun superuser tidak dapat diubah dari panel ini.'}), 403
    conn = sqlite3.connect(DB_PATH)
    cur = conn.execute("UPDATE chat_accounts SET aktif = ? WHERE nama_key = ?", (int(data['aktif']), key))
    conn.commit()
    conn.close()
    if cur.rowcount == 0:
        return jsonify({'status': 'error', 'message': 'Akun tidak ditemukan.'}), 404
    if not data['aktif']:
        akun = sqlite3.connect(DB_PATH)
        row = akun.execute("SELECT nama FROM chat_accounts WHERE nama_key = ?", (key,)).fetchone()
        akun.close()
        if row:
            putuskan_sesi_akun(row[0])
    return jsonify({'status': 'ok'})

@app.route('/admin/api/akun/<nama_key>/hapus', methods=['POST'])
@butuh_admin
def admin_api_hapus_akun(nama_key):
    if not butuh_csrf_admin():
        return jsonify({'status': 'error', 'message': 'Permintaan tidak valid.'}), 403
    key = norm(nama_key)
    if key == SUPER_USER:
        return jsonify({'status': 'error', 'message': 'Akun superuser tidak dapat dihapus.'}), 403
    conn = sqlite3.connect(DB_PATH)
    row = conn.execute(
        "SELECT nama, foto_profil, aktif FROM chat_accounts WHERE nama_key = ?", (key,)
    ).fetchone()
    if not row:
        conn.close()
        return jsonify({'status': 'error', 'message': 'Akun tidak ditemukan.'}), 404
    if row[2]:
        conn.close()
        return jsonify({'status': 'error', 'message': 'Nonaktifkan akun sebelum menghapusnya.'}), 409
    nama, foto_profil, _ = row
    media = [r[0] for r in conn.execute(
        "SELECT isi FROM pesan WHERE (LOWER(TRIM(pengirim)) = ? OR LOWER(TRIM(penerima)) = ?) AND tipe IN ('gambar', 'suara')",
        (key, key)
    ).fetchall() if r[0]]
    conn.execute("DELETE FROM push_subscriptions WHERE LOWER(TRIM(nama)) = ?", (key,))
    conn.execute("DELETE FROM user_status WHERE nama_key = ?", (key,))
    conn.execute("DELETE FROM chat_dihapus WHERE nama_key = ? OR lawan_key = ?", (key, key))
    conn.execute("""
        DELETE FROM message_reactions
        WHERE pesan_id IN (
            SELECT id FROM pesan
            WHERE LOWER(TRIM(pengirim)) = ? OR LOWER(TRIM(penerima)) = ?
        )
    """, (key, key))
    conn.execute("""
        DELETE FROM saved_messages
        WHERE pesan_id IN (
            SELECT id FROM pesan
            WHERE LOWER(TRIM(pengirim)) = ? OR LOWER(TRIM(penerima)) = ?
        ) OR nama_key = ?
    """, (key, key, key))
    conn.execute("""
        DELETE FROM pesan_disembunyikan
        WHERE pesan_id IN (
            SELECT id FROM pesan
            WHERE LOWER(TRIM(pengirim)) = ? OR LOWER(TRIM(penerima)) = ?
        ) OR nama_key = ?
    """, (key, key, key))
    conn.execute(
        "DELETE FROM pesan WHERE LOWER(TRIM(pengirim)) = ? OR LOWER(TRIM(penerima)) = ?",
        (key, key)
    )
    conn.execute("DELETE FROM chat_accounts WHERE nama_key = ?", (key,))
    conn.commit()
    conn.close()
    putuskan_sesi_akun(nama, catat_last_seen=False)
    last_seen.pop(key, None)
    display_names.pop(key, None)
    conn = sqlite3.connect(DB_PATH)
    for filename in set(media):
        if os.path.basename(filename) != filename:
            continue
        masih_dipakai = conn.execute(
            "SELECT 1 FROM pesan WHERE isi = ? AND tipe IN ('gambar', 'suara') LIMIT 1",
            (filename,)
        ).fetchone()
        if not masih_dipakai:
            path_media = os.path.join(UPLOAD_FOLDER, filename)
            if os.path.isfile(path_media):
                os.remove(path_media)
    conn.close()
    if foto_profil and os.path.basename(foto_profil) == foto_profil:
        path_foto = os.path.join(PROFILE_FOLDER, foto_profil)
        if os.path.isfile(path_foto):
            os.remove(path_foto)
    kirim_daftar_percakapan_ke_super()
    return jsonify({
        'status': 'ok',
        'message': 'Akun dan riwayat pesannya berhasil dihapus.'
    })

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

@app.route('/admin-hapus-chat/<int:id_chat>', methods=['POST'])
@butuh_admin
def admin_hapus_chat(id_chat):
    conn = sqlite3.connect(DB_PATH)
    conn.execute("DELETE FROM message_reactions WHERE pesan_id = ?", (id_chat,))
    conn.execute("DELETE FROM saved_messages WHERE pesan_id = ?", (id_chat,))
    conn.execute("DELETE FROM pesan_disembunyikan WHERE pesan_id = ?", (id_chat,))
    conn.execute("DELETE FROM pesan WHERE id = ?", (id_chat,))
    conn.commit()
    conn.close()
    kirim_daftar_percakapan_ke_super()
    return jsonify({'status': 'ok', 'message': 'Pesan berhasil dihapus'})

@app.route('/admin-hapus-semua-chat', methods=['POST'])
@butuh_admin
def admin_hapus_semua_chat():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("DELETE FROM message_reactions")
    conn.execute("DELETE FROM saved_messages")
    conn.execute("DELETE FROM pesan_disembunyikan")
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
    if not VAPID_PUSH_ENABLED:
        return jsonify({
            'status': 'error',
            'message': 'Notifikasi push belum dikonfigurasi di server.'
        }), 503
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
    socketio.run(app, debug=True, host='0.0.0.0', port=5002)
