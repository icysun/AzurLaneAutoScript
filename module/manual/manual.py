
from module.base.utils import color_similarity_2d
from module.webui.ipc import IPC
from module.logger import logger
from module.base.button import Button
import cv2
import queue
import time
import numpy as np

class Manual:
    def __init__(self, config, device):
        self.config = config
        self.device = device

    def run(self):
        logger.info("Manual task started")
        
        while 1:
            # 1. Check Control Events
            if IPC.control_queue is not None:
                while True:
                    try:
                        event = IPC.control_queue.get_nowait()
                        self.handle_control_event(event)
                    except queue.Empty:
                        break
            
            # 2. Capture and Stream
            # If screenshot_queue is None (IPC not init), or Full (Consumer slow/gone), avoid work.
            if IPC.screenshot_queue is not None:
                if IPC.screenshot_queue.full():
                     # Prevent busy loop when queue is full (Zero Traffic / Consumer disconnected)
                     time.sleep(0.05)
                     continue
                
                try:
                    # Capture
                    self.device.screenshot()
                    image = self.device.image
                    
                    # Compress to JPEG
                    ret, encoded = cv2.imencode('.jpg', image, [int(cv2.IMWRITE_JPEG_QUALITY), 70])
                    if ret:
                        # Put with short timeout to avoid indefinite blocking if queue filled up during capture
                        # But wait... if we want to ensure zero traffic, checking full() before capture is good.
                        # If we put(), consumer reads it.
                        IPC.screenshot_queue.put(encoded.tobytes(), timeout=0.1)
                except queue.Full:
                    pass
                except Exception as e:
                    logger.warning(f"Manual stream error: {e}")
                    time.sleep(1)
            else:
                time.sleep(1)

    def handle_control_event(self, event):
        try:
            etype = event.get("type")
            if etype == "click":
                x, y = event.get("x"), event.get("y")
                # Create a dummy button to satisfy Device.click
                # Area is 1x1 pixel check? No, random_rectangle_point needs area.
                # Let's make a small area around the point.
                # x, y are absolute coordinates from frontend (mapped to 1280x720)
                
                # Check bounds
                x = max(0, min(x, 1280))
                y = max(0, min(y, 720))
                
                # Device.click expects a Button object
                # area = (x1, y1, x2, y2)
                area = (x-1, y-1, x+1, y+1)
                button = Button(area=area, color=(), button=area, name=f"MANUAL_CLICK_{x}_{y}")
                self.device.click(button)
                
            elif etype == "swipe":
                pass # implementation for later
        except Exception as e:
            logger.error(f"Handle control event failed: {e}")
