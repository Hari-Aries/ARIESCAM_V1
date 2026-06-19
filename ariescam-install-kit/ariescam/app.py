#!/home/aerobot/drone-capture/venv/bin/python3
"""ARIESCAM Drone Capture System - v1.1 (geotag + throughput + GPS-status fixes)"""

import os, sys, time, json, sqlite3, threading, queue, subprocess, calendar
from datetime import datetime, timezone
from pathlib import Path
from flask import Flask, jsonify, request, send_file
from flask_cors import CORS
import psutil
from PIL import Image
import piexif

BASE_DIR = "/home/aerobot/drone-capture"
PHOTO_DIR = f"{BASE_DIR}/photos"
THUMB_DIR = f"{BASE_DIR}/thumbnails"
SESSION_DIR = f"{BASE_DIR}/sessions"
DB_PATH = f"{BASE_DIR}/sessions.db"
GPS_PORT = "/dev/serial0"
GPS_FRESH_SEC = 3.0          # data older than this is treated as "no longer arriving"
STORAGE_CAP_PCT = 95         # hard stop: never fill the card past this % of total

app = Flask(__name__)
CORS(app)

capture_state = {
    'active': False, 'session_id': None, 'interval': 5,
    'total_photos': 0, 'geotagged': 0, 'geotag_enabled': True,
    'current_session_dir': None, 'start_time': None
}

gps_state = {
    'latitude': None, 'longitude': None, 'altitude': None,
    'fix_quality': 0, 'satellites': 0,
    'last_sentence': 0.0,    # time.time() of last NMEA line of any kind
    'last_fix': 0.0,         # time.time() of last valid positional fix
}

# Tracks how/whether the system clock has been corrected this boot. The Pi Zero
# has no RTC, so without internet (we run a hotspot) the clock is wrong until a
# client browser or the GPS hands us the real time. GPS is authoritative.
time_sync = {'synced': False, 'source': None, 'set_at': 0.0}

camera = None
camera_lock = threading.Lock()
photo_queue = queue.Queue(maxsize=8)   # bounded -> back-pressure instead of OOM

# ----------------------------------------------------------------------------
def init_db():
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.executescript('''
        CREATE TABLE IF NOT EXISTS sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_name TEXT, start_time TEXT, end_time TEXT,
            total_photos INTEGER DEFAULT 0, geotagged_photos INTEGER DEFAULT 0,
            interval_seconds INTEGER, geotag_enabled INTEGER DEFAULT 1,
            folder_path TEXT
        );
        CREATE TABLE IF NOT EXISTS photos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id INTEGER, filename TEXT, timestamp TEXT,
            latitude REAL, longitude REAL, altitude REAL,
            has_gps INTEGER DEFAULT 0, file_size INTEGER,
            FOREIGN KEY (session_id) REFERENCES sessions (id)
        );
    ''')
    conn.commit()
    conn.close()

# ---- GPS -------------------------------------------------------------------
def gps_reader():
    """Background NMEA reader. Updates gps_state continuously. Accepts any
    talker ID (GPGGA / GNGGA / GLGGA) and timestamps every line so the UI can
    tell 'receiving' from 'has fix' from 'gone stale'."""
    global gps_state
    while True:
        try:
            import serial
            ser = serial.Serial(GPS_PORT, 9600, timeout=1)
            print(f"GPS serial opened on {GPS_PORT}")
            while True:
                raw = ser.readline().decode('ascii', errors='ignore').strip()
                if not raw:
                    continue
                gps_state['last_sentence'] = time.time()
                # match GGA from ANY constellation: $G?GGA
                if len(raw) > 6 and raw[3:6] == 'GGA':
                    parts = raw.split(',')
                    if len(parts) >= 10:
                        try:
                            fq = int(parts[6]) if parts[6] else 0
                        except ValueError:
                            fq = 0
                        gps_state['fix_quality'] = fq
                        try:
                            gps_state['satellites'] = int(parts[7]) if parts[7] else 0
                        except ValueError:
                            gps_state['satellites'] = 0
                        if fq > 0 and parts[2] and parts[4]:
                            try:
                                lat = float(parts[2][:2]) + float(parts[2][2:]) / 60
                                lon = float(parts[4][:3]) + float(parts[4][3:]) / 60
                                if parts[3] == 'S': lat = -lat
                                if parts[5] == 'W': lon = -lon
                                gps_state['latitude'] = round(lat, 6)
                                gps_state['longitude'] = round(lon, 6)
                                gps_state['altitude'] = float(parts[9]) if parts[9] else None
                                gps_state['last_fix'] = time.time()
                            except ValueError:
                                pass
                # match RMC from ANY constellation: $G?RMC (carries UTC date+time)
                elif len(raw) > 6 and raw[3:6] == 'RMC':
                    maybe_set_clock_from_rmc(raw.split(','))
        except Exception as e:
            print(f"GPS reader error: {e}")
            time.sleep(5)

def current_fix():
    """Return a fresh fix snapshot {lat,lon,alt} or None. Snapshotted at the
    moment of capture so a moving aircraft tags the right spot."""
    now = time.time()
    if (gps_state['fix_quality'] > 0 and gps_state['latitude'] is not None
            and (now - gps_state['last_fix']) < GPS_FRESH_SEC):
        return {'lat': gps_state['latitude'],
                'lon': gps_state['longitude'],
                'alt': gps_state['altitude']}
    return None

# ---- System clock (no RTC on the Pi Zero) ----------------------------------
def _set_system_clock(epoch_utc, source):
    """Set the Pi's clock from a UTC epoch. Relies on aerobot's passwordless
    sudo (same mechanism start_hotspot.sh already uses). fake-hwclock save
    persists it so the next boot starts close instead of from the epoch."""
    try:
        subprocess.run(['sudo', 'date', '-s', f'@{int(epoch_utc)}'],
                       check=True, capture_output=True)
        subprocess.run(['sudo', 'fake-hwclock', 'save'], capture_output=True)
        time_sync.update({'synced': True, 'source': source, 'set_at': time.time()})
        print(f"[time] clock set from {source} -> "
              f"{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')}Z")
        return True
    except Exception as e:
        print(f"[time] failed to set clock ({source}): {e}")
        return False

def maybe_set_clock_from_rmc(parts):
    """parts = a split NMEA RMC sentence. Field 1 = hhmmss.ss (UTC),
    field 2 = status (A=valid), field 9 = ddmmyy. Set the clock from GPS once
    per boot, then re-sync hourly. GPS overrides any earlier client sync."""
    if len(parts) < 10 or parts[2] != 'A' or not parts[1] or not parts[9]:
        return
    already_gps = time_sync['synced'] and time_sync['source'] == 'gps'
    if already_gps and (time.time() - time_sync['set_at'] < 3600):
        return
    try:
        t, d = parts[1], parts[9]
        hh, mm, ss = int(t[0:2]), int(t[2:4]), int(t[4:6])
        day, mon, yr = int(d[0:2]), int(d[2:4]), 2000 + int(d[4:6])
        epoch = calendar.timegm((yr, mon, day, hh, mm, ss, 0, 0, 0))
        _set_system_clock(epoch, 'gps')
    except (ValueError, IndexError):
        pass

# ---- EXIF (no re-encode) ---------------------------------------------------
def _to_dms(deg):
    d = int(abs(deg)); m_f = (abs(deg) - d) * 60; m = int(m_f); s = (m_f - m) * 60
    return ((d, 1), (m, 1), (int(s * 10000), 10000))

def write_gps_exif(filepath, lat, lon, alt):
    """Insert real GPS coordinates into the JPEG WITHOUT decoding/re-encoding."""
    try:
        try:
            exif_dict = piexif.load(filepath)
        except Exception:
            exif_dict = {'0th': {}, 'Exif': {}, 'GPS': {}, '1st': {}, 'thumbnail': None}
        gps_ifd = {
            piexif.GPSIFD.GPSVersionID: (2, 0, 0, 0),
            piexif.GPSIFD.GPSLatitudeRef: 'N' if lat >= 0 else 'S',
            piexif.GPSIFD.GPSLatitude: _to_dms(lat),
            piexif.GPSIFD.GPSLongitudeRef: 'E' if lon >= 0 else 'W',
            piexif.GPSIFD.GPSLongitude: _to_dms(lon),
        }
        if alt is not None:
            gps_ifd[piexif.GPSIFD.GPSAltitudeRef] = 0 if alt >= 0 else 1
            gps_ifd[piexif.GPSIFD.GPSAltitude] = (int(abs(alt) * 100), 100)
        exif_dict['GPS'] = gps_ifd
        piexif.insert(piexif.dump(exif_dict), filepath)
        return True
    except Exception as e:
        print(f"EXIF write failed: {e}")
        return False

# ---- Camera ----------------------------------------------------------------
def init_camera():
    global camera
    try:
        from picamera2 import Picamera2
        camera = Picamera2()
        camera.configure(camera.create_still_configuration(main={"size": (3280, 2464)}))
        camera.start()
        time.sleep(2)
        print("Camera ready (warm mode)")
        return True
    except Exception as e:
        print(f"Camera error: {e}")
        return False

# ---- Capture pipeline (decoupled producer/consumer) ------------------------
def storage_full():
    """True once the card is >= STORAGE_CAP_PCT full. Compared on free fraction
    so it matches the 'free %' shown in the UI."""
    try:
        d = psutil.disk_usage(BASE_DIR)
        free_pct = (d.free / d.total * 100) if d.total else 100
        return free_pct <= (100 - STORAGE_CAP_PCT)
    except Exception:
        return False

def do_capture(session_id, session_dir, geotag_enabled):
    """PRODUCER step: snapshot GPS, take the frame to disk, return a job tuple.
    Fast path only -- no EXIF/thumbnail/DB here."""
    if not camera:
        return None
    ts = datetime.now()
    fname = f"ARIESCAM_{ts.strftime('%Y%m%d_%H%M%S_%f')[:-3]}.jpg"  # ms -> no collisions
    fpath = os.path.join(session_dir, fname)
    fix = current_fix() if geotag_enabled else None   # snapshot at shutter
    with camera_lock:
        try:
            camera.capture_file(fpath)
        except Exception as e:
            print(f"[capture] error: {e}")
            return None
    return (session_id, fpath, fname, ts, fix)

def process_one(item):
    """CONSUMER step: tag EXIF, build thumbnail (single decode), write DB."""
    session_id, fpath, fname, ts, fix = item
    geotagged = False
    if fix:
        geotagged = write_gps_exif(fpath, fix['lat'], fix['lon'], fix.get('alt'))
    try:
        im = Image.open(fpath)
        im.thumbnail((400, 300))
        im.save(os.path.join(THUMB_DIR, fname), 'JPEG', quality=60)
    except Exception as e:
        print(f"[proc] thumbnail failed: {e}")
    try:
        size = os.path.getsize(fpath)
    except OSError:
        size = 0
    lat = fix['lat'] if (fix and geotagged) else None
    lon = fix['lon'] if (fix and geotagged) else None
    alt = fix.get('alt') if (fix and geotagged) else None
    try:
        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()
        c.execute('''INSERT INTO photos
                     (session_id, filename, timestamp, latitude, longitude, altitude, has_gps, file_size)
                     VALUES (?,?,?,?,?,?,?,?)''',
                  (session_id, fname, ts.isoformat(), lat, lon, alt, 1 if geotagged else 0, size))
        capture_state['total_photos'] += 1
        if geotagged:
            capture_state['geotagged'] += 1
        c.execute('UPDATE sessions SET total_photos=?, geotagged_photos=? WHERE id=?',
                  (capture_state['total_photos'], capture_state['geotagged'], session_id))
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"[proc] db error: {e}")
    return geotagged

def photo_processor():
    """Single long-lived consumer thread; drains the queue forever."""
    while True:
        item = photo_queue.get()
        try:
            if item is not None:
                process_one(item)
        except Exception as e:
            print(f"[proc] error: {e}")
        finally:
            photo_queue.task_done()

def capture_loop():
    """Producer loop. Capture cadence is no longer blocked by processing."""
    print(f"[capture] started interval={capture_state['interval']}s")
    fails = 0
    while capture_state['active']:
        if storage_full():
            print("[capture] storage cap (95%) reached -> stopping session")
            capture_state['active'] = False
            break
        start = time.time()
        item = do_capture(capture_state['session_id'],
                          capture_state['current_session_dir'],
                          capture_state['geotag_enabled'])
        if item:
            fails = 0
            try:
                photo_queue.put_nowait(item)
            except queue.Full:
                # processing is behind -> block here = back-pressure, not OOM
                photo_queue.put(item)
        else:
            fails += 1
            if fails >= 10:
                print("[capture] too many failures, stopping")
                capture_state['active'] = False
                break
        if capture_state['active']:
            remaining = capture_state['interval'] - (time.time() - start)
            while remaining > 0 and capture_state['active']:
                time.sleep(min(0.1, remaining))
                remaining -= 0.1
    print(f"[capture] stopped, total={capture_state['total_photos']}")

# ---- Routes ----------------------------------------------------------------
@app.route('/')
def index():
    return send_file('static/index.html')

@app.route('/api/status')
def get_status():
    memory = psutil.virtual_memory()
    disk = psutil.disk_usage(BASE_DIR)
    try:
        with open('/sys/class/thermal/thermal_zone0/temp') as f:
            temp = round(float(f.read()) / 1000.0, 1)
    except Exception:
        temp = None

    now = time.time()
    receiving = (now - gps_state['last_sentence']) < GPS_FRESH_SEC
    has_fix = (gps_state['fix_quality'] > 0 and gps_state['latitude'] is not None
               and (now - gps_state['last_fix']) < GPS_FRESH_SEC)

    # estimate how many more shots fit, from the average JPEG size so far
    # (fallback 2.5 MB until we have real data)
    try:
        conn_e = sqlite3.connect(DB_PATH)
        avg_row = conn_e.execute('SELECT AVG(file_size) FROM photos WHERE file_size > 0').fetchone()
        conn_e.close()
        avg_size = avg_row[0] if avg_row and avg_row[0] else 2.5 * 1024 * 1024
    except Exception:
        avg_size = 2.5 * 1024 * 1024
    photos_remaining = int(disk.free / avg_size) if avg_size else 0
    disk_free_percent = round(disk.free / disk.total * 100, 1) if disk.total else 0

    session_info = {}
    if capture_state['active'] and capture_state['session_id']:
        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()
        c.execute('SELECT total_photos, geotagged_photos FROM sessions WHERE id=?',
                  (capture_state['session_id'],))
        row = c.fetchone()
        conn.close()
        if row:
            session_info = {'total_photos': row[0], 'geotagged_photos': row[1],
                            'missing_gps': row[0] - row[1]}

    return jsonify({
        'system': {'cpu_percent': psutil.cpu_percent(), 'memory_percent': memory.percent,
                   'disk_free_gb': round(disk.free / (1024**3), 1),
                   'disk_total_gb': round(disk.total / (1024**3), 1),
                   'disk_free_percent': disk_free_percent,
                   'photos_remaining': photos_remaining,
                   'temperature': temp},
        'camera': {'ready': camera is not None},
        'gps': {
            'connected': receiving,           # is the module actually sending data?
            'receiving': receiving,
            'has_fix': has_fix,
            'available': has_fix,             # back-compat with old UI key
            'lat': gps_state['latitude'] if has_fix else None,
            'lon': gps_state['longitude'] if has_fix else None,
            'alt': gps_state['altitude'] if has_fix else None,
            'satellites': gps_state['satellites'],
            'fix_quality': gps_state['fix_quality'],
        },
        'capture': {'active': capture_state['active'], 'interval': capture_state['interval'],
                    'geotag_enabled': capture_state['geotag_enabled']},
        'time': {
            'synced': time_sync['synced'],
            'source': time_sync['source'],
            'epoch': time.time(),
        },
        'session_stats': session_info
    })

@app.route('/api/capture/start', methods=['POST'])
def start_capture():
    if capture_state['active']:
        return jsonify({'error': 'Already active'}), 400
    if storage_full():
        return jsonify({'error': 'Storage full (95% cap) — please delete old photos'}), 507

    data = request.json or {}
    interval = min(int(data.get('interval', 5)), 150)
    now = datetime.now()
    conn_tmp = sqlite3.connect(DB_PATH)
    c_tmp = conn_tmp.cursor()
    today_str = now.strftime('%Y-%m-%d')
    c_tmp.execute("SELECT COUNT(*) FROM sessions WHERE start_time LIKE ?", (today_str + '%',))
    day_count = c_tmp.fetchone()[0] + 1
    conn_tmp.close()
    session_name = f"SN{day_count:02d}_{now.strftime('%d%m%y_%H%M')}"
    session_folder = os.path.join(SESSION_DIR, session_name)
    os.makedirs(session_folder, exist_ok=True)

    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('''INSERT INTO sessions (session_name, start_time, interval_seconds,
                 geotag_enabled, folder_path) VALUES (?,?,?,?,?)''',
              (session_name, datetime.now().isoformat(), interval,
               1 if capture_state['geotag_enabled'] else 0, session_folder))
    session_id = c.lastrowid
    conn.commit()
    conn.close()

    capture_state.update({'active': True, 'session_id': session_id, 'interval': interval,
                          'total_photos': 0, 'geotagged': 0, 'current_session_dir': session_folder,
                          'start_time': datetime.now()})
    threading.Thread(target=capture_loop, daemon=True).start()
    return jsonify({'status': 'started', 'session_name': session_name, 'interval': interval})

@app.route('/api/capture/stop', methods=['POST'])
def stop_capture():
    if not capture_state['active']:
        return jsonify({'error': 'Not active'}), 400

    data = request.json or {}
    if data.get('confirm') != True:
        return jsonify({'status': 'confirm_required', 'photos': capture_state['total_photos']})

    capture_state['active'] = False
    photo_queue.join()        # let queued frames finish processing before summary
    time.sleep(0.5)

    total = capture_state['total_photos']
    geotagged = capture_state['geotagged']
    duration = (datetime.now() - capture_state['start_time']).total_seconds()

    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('UPDATE sessions SET end_time=?, total_photos=?, geotagged_photos=? WHERE id=?',
              (datetime.now().isoformat(), total, geotagged, capture_state['session_id']))
    conn.commit()
    conn.close()

    summary = {'status': 'completed', 'total_photos': total, 'geotagged_photos': geotagged,
               'photos_without_gps': total - geotagged, 'duration_minutes': round(duration / 60, 1)}
    if total - geotagged > 0:
        summary['warning'] = f'{total - geotagged} photos without GPS'

    capture_state.update({'session_id': None, 'total_photos': 0, 'geotagged': 0})
    return jsonify(summary)

@app.route('/api/geotag/toggle', methods=['POST'])
def toggle_geotag():
    data = request.json or {}
    if 'enabled' in data:
        capture_state['geotag_enabled'] = bool(data['enabled'])
    else:
        capture_state['geotag_enabled'] = not capture_state['geotag_enabled']
    return jsonify({'geotag_enabled': capture_state['geotag_enabled']})

@app.route('/api/time/sync', methods=['POST'])
def sync_time_from_client():
    """Fallback time source: a connecting browser posts its epoch seconds (UTC).
    Used only until GPS locks -- GPS is authoritative and is never overridden
    by a client. Keeps the clock sane for indoor/bench work."""
    if time_sync['synced'] and time_sync['source'] == 'gps':
        return jsonify({'synced': True, 'source': 'gps', 'changed': False})
    data = request.json or {}
    epoch = data.get('epoch')
    if not epoch:
        return jsonify({'error': 'no epoch provided'}), 400
    # if we already have a roughly-correct clock, don't churn on every reconnect
    if time_sync['synced'] and abs(time.time() - float(epoch)) < 30:
        return jsonify({'synced': True, 'source': time_sync['source'], 'changed': False})
    ok = _set_system_clock(float(epoch), 'client')
    return jsonify({'synced': ok, 'source': 'client' if ok else None, 'changed': ok})

@app.route('/api/shutdown', methods=['POST'])
def shutdown_pi():
    """Clean power-off from the UI. Requires {"confirm": true}. Runs the real
    shutdown in a short-delayed thread so the HTTP response reaches the browser
    before the network drops. Relies on aerobot's passwordless sudo."""
    data = request.json or {}
    if data.get('confirm') is not True:
        return jsonify({'status': 'confirm_required'})

    def _go():
        time.sleep(1.5)
        subprocess.run(['sudo', 'shutdown', '-h', 'now'])
    threading.Thread(target=_go, daemon=True).start()
    return jsonify({'status': 'shutting_down'})

@app.route('/api/gallery')
def get_gallery():
    session_id = request.args.get('session_id')
    page = int(request.args.get('page', 1))
    per_page = min(int(request.args.get('per_page', 10)), 20)
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()

    if session_id and session_id != 'all':
        c.execute('SELECT COUNT(*) FROM photos WHERE session_id=?', (session_id,))
        total = c.fetchone()[0]
        c.execute('SELECT filename, timestamp, has_gps FROM photos WHERE session_id=? ORDER BY timestamp DESC LIMIT ? OFFSET ?',
                  (session_id, per_page, (page - 1) * per_page))
    else:
        c.execute('SELECT COUNT(*) FROM photos')
        total = c.fetchone()[0]
        c.execute('SELECT p.filename, p.timestamp, p.has_gps, s.session_name FROM photos p JOIN sessions s ON p.session_id=s.id ORDER BY p.timestamp DESC LIMIT ? OFFSET ?',
                  (per_page, (page - 1) * per_page))

    photos = [{'filename': r[0], 'timestamp': r[1], 'has_gps': bool(r[2]),
               'thumbnail': f'/thumbnails/{r[0]}', 'full_image': f'/photos/session/{r[0]}',
               'session_name': r[3] if len(r) > 3 else None} for r in c.fetchall()]
    conn.close()
    return jsonify({'photos': photos, 'total': total, 'has_more': (page * per_page) < total})

@app.route('/api/capture/manual', methods=['POST'])
def manual_capture():
    """Capture a single photo on demand, creating a session if none is active."""
    if not camera:
        return jsonify({'success': False, 'error': 'Camera not ready'}), 503

    if storage_full():
        return jsonify({'success': False, 'error': 'Storage full (95% cap) — please delete old photos'}), 507

    if not capture_state['session_id']:
        now_m = datetime.now()
        conn_tmp_m = sqlite3.connect(DB_PATH)
        c_tmp_m = conn_tmp_m.cursor()
        today_str_m = now_m.strftime('%Y-%m-%d')
        c_tmp_m.execute("SELECT COUNT(*) FROM sessions WHERE start_time LIKE ?", (today_str_m + '%',))
        day_count_m = c_tmp_m.fetchone()[0] + 1
        conn_tmp_m.close()
        session_name = f"SN{day_count_m:02d}_{now_m.strftime('%d%m%y_%H%M')}"
        session_folder = os.path.join(SESSION_DIR, session_name)
        os.makedirs(session_folder, exist_ok=True)
        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()
        c.execute('''INSERT INTO sessions (session_name, start_time, interval_seconds,
                     geotag_enabled, folder_path) VALUES (?,?,?,?,?)''',
                  (session_name, datetime.now().isoformat(), 0,
                   1 if capture_state['geotag_enabled'] else 0, session_folder))
        capture_state['session_id'] = c.lastrowid
        capture_state['current_session_dir'] = session_folder
        capture_state['start_time'] = datetime.now()
        capture_state['total_photos'] = 0
        capture_state['geotagged'] = 0
        conn.commit()
        conn.close()

    item = do_capture(capture_state['session_id'],
                      capture_state['current_session_dir'],
                      capture_state['geotag_enabled'])
    if item:
        process_one(item)        # process inline so the HTTP response is accurate
    return jsonify({'success': item is not None, 'total': capture_state['total_photos'],
                    'geotagged': capture_state['geotagged']})

@app.route('/api/sessions/<int:session_id>/download')
def download_session(session_id):
    import io, zipfile
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('SELECT session_name, folder_path FROM sessions WHERE id=?', (session_id,))
    row = c.fetchone()
    conn.close()
    if not row:
        return "Session not found", 404
    session_name, folder_path = row
    if not folder_path or not os.path.exists(folder_path):
        return "Session folder not found", 404
    files = [f for f in os.listdir(folder_path)
             if os.path.isfile(os.path.join(folder_path, f)) and f.lower().endswith('.jpg')]
    if not files:
        return "No photos in session", 404
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_STORED) as zf:
        for fname in sorted(files):
            zf.write(os.path.join(folder_path, fname), fname)
    buf.seek(0)
    return send_file(buf, mimetype='application/zip',
                     as_attachment=True, download_name=f'{session_name}.zip')

@app.route('/api/sessions/<int:session_id>/delete', methods=['DELETE'])
def delete_session(session_id):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('SELECT session_name, folder_path FROM sessions WHERE id=?', (session_id,))
    row = c.fetchone()
    if not row:
        conn.close()
        return jsonify({'error': 'Session not found'}), 404
    session_name, folder_path = row
    c.execute('DELETE FROM photos WHERE session_id=?', (session_id,))
    c.execute('DELETE FROM sessions WHERE id=?', (session_id,))
    conn.commit()
    conn.close()
    if folder_path and os.path.exists(folder_path):
        import shutil as _shutil
        _shutil.rmtree(folder_path, ignore_errors=True)
    if os.path.exists(THUMB_DIR):
        for f in os.listdir(THUMB_DIR):
            fp = os.path.join(THUMB_DIR, f)
            source_found = False
            for folder in Path(SESSION_DIR).iterdir():
                if os.path.exists(os.path.join(str(folder), f)):
                    source_found = True
                    break
            if not source_found:
                try:
                    os.remove(fp)
                except Exception:
                    pass
    return jsonify({'success': True, 'session_name': session_name})

@app.route('/api/sessions')
def get_sessions():
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('''SELECT id, session_name, start_time, total_photos, geotagged_photos,
                 interval_seconds, folder_path FROM sessions ORDER BY start_time DESC''')
    sessions = [{'id': r[0], 'name': r[1], 'start_time': r[2], 'total_photos': r[3],
                 'geotagged_photos': r[4], 'missing_gps': r[3] - r[4], 'interval': r[5],
                 'folder': r[6]} for r in c.fetchall()]
    conn.close()
    return jsonify(sessions)

@app.route('/photos/session/<filename>')
def serve_photo(filename):
    if capture_state['current_session_dir']:
        path = os.path.join(capture_state['current_session_dir'], filename)
        if os.path.exists(path):
            return send_file(path)
    for folder in Path(SESSION_DIR).iterdir():
        path = os.path.join(folder, filename)
        if os.path.exists(path):
            return send_file(path)
    return "Not found", 404

@app.route('/thumbnails/<filename>')
def serve_thumbnail(filename):
    path = os.path.join(THUMB_DIR, filename)
    if os.path.exists(path):
        return send_file(path)
    return serve_photo(filename)

if __name__ == '__main__':
    for d in [PHOTO_DIR, THUMB_DIR, SESSION_DIR]:
        Path(d).mkdir(parents=True, exist_ok=True)
    init_db()
    init_camera()
    threading.Thread(target=gps_reader, daemon=True).start()
    threading.Thread(target=photo_processor, daemon=True).start()
    print("\n========================================")
    print("  ARIESCAM Drone Capture System Ready")
    print("  Connect: http://192.168.4.1")
    print("  WiFi: ARIESCAM_Drone (password in hostapd.conf)")
    print("========================================\n")
    app.run(host='0.0.0.0', port=5000, debug=False, threaded=True)
