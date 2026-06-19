"""
Camera Controller - wraps picamera2 for Pi Camera 3
Lazy-open: camera is only held open during active capture sessions,
freeing /dev/video0 when idle.
"""

import time
import logging

logger = logging.getLogger(__name__)

try:
    from picamera2 import Picamera2
    PICAMERA_AVAILABLE = True
except ImportError:
    PICAMERA_AVAILABLE = False
    logger.warning('picamera2 not available - running in simulation mode')


class CameraController:
    def __init__(self):
        self.camera = None
        self._initialized = False
        # Camera is NOT opened at startup — call open() before capturing

    def open(self):
        """Open and warm up the camera. Call once before a capture session."""
        if not PICAMERA_AVAILABLE:
            logger.info('Camera: simulation mode')
            return True
        if self._initialized:
            return True  # already open
        try:
            self.camera = Picamera2()
            config = self.camera.create_still_configuration(
                main={'size': (4608, 2592)},  # Pi Camera 3 full res
                buffer_count=1
            )
            self.camera.configure(config)
            self.camera.start()
            time.sleep(2)  # warm-up
            self._initialized = True
            logger.info('Camera opened OK')
            return True
        except Exception as e:
            logger.error(f'Camera open failed: {e}')
            return False

    def capture(self, filepath: str) -> bool:
        """Capture a single image to filepath. Returns True on success."""
        if not PICAMERA_AVAILABLE or not self._initialized:
            # Simulation: create a placeholder file
            open(filepath, 'wb').close()
            logger.info(f'[SIM] Captured: {filepath}')
            return True
        try:
            self.camera.capture_file(filepath)
            logger.info(f'Captured: {filepath}')
            return True
        except Exception as e:
            logger.error(f'Capture failed: {e}')
            return False

    def close(self):
        """Release the camera, freeing /dev/video0."""
        if self.camera and self._initialized:
            try:
                self.camera.stop()
                self.camera.close()
                logger.info('Camera released')
            except Exception:
                pass
            finally:
                self.camera = None
                self._initialized = False
