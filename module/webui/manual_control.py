
from fastapi import APIRouter, Request
from starlette.responses import StreamingResponse
from module.webui.process_manager import ProcessManager
from module.logger import logger
import queue
import time
import json

router = APIRouter(prefix="/manual")

def get_image_stream(key):
    """
    Generator that reads from the IPC screenshot queue and yields MJPEG frames.
    """
    try:
        pm = ProcessManager.get_manager(key)
        q = pm.screenshot_queue
        if q is None:
            return
        
        while True:
            try:
                # Wait for a new frame (blocking)
                # If consumer disconnects, this loop usually keeps running until buffer fills,
                # but `yield` might raise exception if client disconnects.
                image_bytes = q.get(timeout=5)  # 5s timeout to check for disconnects/keepalive
                yield (b'--frame\r\n'
                       b'Content-Type: image/jpeg\r\n\r\n' + image_bytes + b'\r\n')
            except queue.Empty:
                # Send a keepalive or check if still alive
                 if not pm.alive:
                     break
                 continue
    except Exception as e:
        logger.error(f"Stream error for {key}: {e}")

@router.get("/stream/{key}")
async def video_feed(key: str):
    return StreamingResponse(
        get_image_stream(key), 
        media_type="multipart/x-mixed-replace;boundary=frame"
    )

@router.post("/control/{key}")
async def control_event(key: str, request: Request):
    """
    Receives JSON: {"event_type": "click", "x": 100, "y": 200}
    """
    try:
        data = await request.json()
        pm = ProcessManager.get_manager(key)
        q = pm.control_queue
        if q is not None:
            q.put(data)
        return {"status": "ok"}
    except Exception as e:
        logger.error(f"Control error for {key}: {e}")
        return {"status": "error", "message": str(e)}
