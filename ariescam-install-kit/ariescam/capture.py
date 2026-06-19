"""
Capture Session - manages the periodic photo capture loop
Handles EXIF geotagging, session tracking, and autonomous operation
"""

import os
import time
import threading
import logging
from datetime import datetime

logger = logging.getLogger(__name__)

try:
    import piexif
    PIEXIF_AVAILABLE = True
except ImportError:
    PIEXIF_AVAILABLE = False
    logger.warning('piexif not available - EXIF geotagging disabled')


def _to_dms(degrees: float):
    """Convert decimal degrees to (degrees, minutes, seconds) as rational tuples."""
    d = int(abs(degrees))
    m_float = (abs(degrees) - d) * 60
    m = int(m_float)
    s = (m_float - m) * 60
    return (
        (d, 1),
        (m, 1),
        (int(s * 10000), 10000),
    )


def write_gps_exif(filepath: str, lat: float, lon: float, alt: float = 0.0):
    """Write GPS coordinates into JPEG EXIF data."""
    if not PIEXIF_AVAILABLE:
        return False
    try:
        exif_dict = piexif.load(filepath) if os.path.getsize(filepath) > 0 else {'GPS': {}}
        gps_ifd = {
            piexif.GPSIFD.GPSVersionID: (2, 0, 0, 0),
            piexif.GPSIFD.GPSLatitudeRef: 'N' if lat >= 0 else 'S',
            piexif.GPSIFD.GPSLatitude: _to_dms(lat),
            piexif.GPSIFD.GPSLongitudeRef: 'E' if lon >= 0 else 'W',
            piexif.GPSIFD.GPSLongitude: _to_dms(lon),
            piexif.GPSIFD.GPSAltitudeRef: 0,
            piexif.GPSIFD.GPSAltitude: (int(abs(alt) * 100), 100),
        }
        exif_dict['GPS'] = gps_ifd
        exif_bytes = piexif.dump(exif_dict)
        piexif.insert(exif_bytes, filepath)
        return True
    except Exception as e:
        logger.error(f'EXIF write failed: {e}')
        return False


class CaptureSession:
    def __init__(self, camera, gps, photos_dir: str, socketio):
        self.camera = camera
        self.gps = gps
        self.photos_dir = photos_dir
        self.socketio = socketio

        self.is_capturing = False
        self.interval = 5.0
        self.photos_taken = 0
        self.photos_geotagged = 0
        self._thread = None
        self._stop_event = threading.Event()

    def start(self, interval: float) -> dict:
        if self.is_capturing:
            return {'ok': False, 'error': 'Already capturing'}
        # Open camera only when a session begins
        if not self.camera.open():
            return {'ok': False, 'error': 'Camera unavailable'}
        self.interval = interval
        self.photos_taken = 0
        self.photos_geotagged = 0
        self._stop_event.clear()
        self.is_capturing = True
        self._thread = threading.Thread(target=self._capture_loop, daemon=True)
        self._thread.start()
        logger.info(f'Capture session started, interval={interval}s')
        return {'ok': True, 'interval': interval}

    def stop(self) -> dict:
        if not self.is_capturing:
            return {'ok': False, 'error': 'Not capturing'}
        self._stop_event.set()
        self.is_capturing = False
        # Release camera when session ends — frees /dev/video0
        self.camera.close()
        logger.info(f'Capture session stopped. Photos: {self.photos_taken}, Geotagged: {self.photos_geotagged}')
        # Notify clients about session summary
        self.socketio.emit('session_complete', {
            'photos_taken': self.photos_taken,
            'photos_geotagged': self.photos_geotagged,
            'gps_available': self.photos_geotagged > 0,
        })
        return {
            'ok': True,
            'photos_taken': self.photos_taken,
            'photos_geotagged': self.photos_geotagged,
        }

    def _capture_loop(self):
        while not self._stop_event.is_set():
            self._take_photo()
            # Wait for next interval or stop signal
            self._stop_event.wait(timeout=self.interval)

    def _take_photo(self):
        timestamp = datetime.now().strftime('%Y%m%d_%H%M%S_%f')[:-3]
        filename = f'photo_{timestamp}.jpg'
        filepath = os.path.join(self.photos_dir, filename)

        ok = self.camera.capture(filepath)
        if not ok:
            logger.error(f'Failed to capture photo')
            return

        self.photos_taken += 1
        geotagged = False

        # Try to geotag
        fix = self.gps.get_fix()
        if fix:
            tagged = write_gps_exif(filepath, fix['lat'], fix['lon'], fix.get('alt', 0.0))
            if tagged:
                self.photos_geotagged += 1
                geotagged = True
                logger.info(f'Photo {filename} geotagged at {fix["lat"]:.6f}, {fix["lon"]:.6f}')
        else:
            logger.info(f'Photo {filename} captured WITHOUT GPS fix')

        # Push live update to clients
        self.socketio.emit('photo_captured', {
            'filename': filename,
            'geotagged': geotagged,
            'photos_taken': self.photos_taken,
            'photos_geotagged': self.photos_geotagged,
            'lat': fix['lat'] if fix else None,
            'lon': fix['lon'] if fix else None,
        })
