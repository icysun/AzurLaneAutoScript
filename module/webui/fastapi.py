4"""
Copy from pywebio.platform.fastapi
"""
import asyncio
import json
import os

import uvicorn
from pywebio.platform.fastapi import (STATIC_PATH, Session, cdn_validation,
                                      get_free_port,
                                      open_webbrowser_on_server_started,
                                      start_remote_access_service,
                                      webio_routes)
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.routing import Mount, Route, WebSocketRoute
from starlette.staticfiles import StaticFiles
from starlette.responses import JSONResponse
from starlette.websockets import WebSocket, WebSocketDisconnect


class HeaderMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        # WebSocket 请求无需处理，直接跳过，避免干扰协议升级
        if request.scope["type"] != "http":
            return await call_next(request)
            
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-cache"
        return response


class PathCleanupMiddleware:
    """
    确保即使在生产环境远程访问（如 localshare 的子路径）下，也能正确匹配 /remote/ 路由。
    """
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket"):
            path = scope.get("path", "")
            # 如果路径指向远程控制 API 且带有前缀（例如 /userprefix/remote/start）
            if "/remote/" in path:
                idx = path.find("/remote/")
                if idx > 0:
                    # 改写路径，移除前缀，只保留从 /remote/ 开始的部分
                    scope["path"] = path[idx:]
        await self.app(scope, receive, send)


# ==================== 远程控制API ====================

async def remote_start(request):
    """启用远程控制"""
    from module.webui.remote_control import remote_control
    
    try:
        body = await request.json()
        config_name = body.get('config_name', 'alas')
        bitrate = int(body.get('bitrate', 4000000))
        fps = int(body.get('fps', 30))
    except Exception:
        config_name = 'alas'
        bitrate = 4000000
        fps = 30
    
    success = remote_control.start(config_name, bitrate=bitrate, fps=fps)
    return JSONResponse({
        'success': success,
        'status': remote_control.get_status()
    })


async def remote_stop(request):
    """停止远程控制"""
    from module.webui.remote_control import remote_control
    
    remote_control.stop()
    return JSONResponse({
        'success': True,
        'status': remote_control.get_status()
    })


async def remote_status(request):
    """获取远程控制状态"""
    from module.webui.remote_control import remote_control
    
    return JSONResponse(remote_control.get_status())


async def remote_click(request):
    """远程点击"""
    from module.webui.remote_control import remote_control
    
    if not remote_control.active:
        return JSONResponse({'success': False, 'error': 'Remote control not active'}, status_code=503)
    
    try:
        body = await request.json()
        x = int(body.get('x', 0))
        y = int(body.get('y', 0))
    except Exception as e:
        return JSONResponse({'success': False, 'error': str(e)}, status_code=400)
    
    success = remote_control.click(x, y)
    return JSONResponse({'success': success})


async def remote_swipe(request):
    """远程滑动"""
    from module.webui.remote_control import remote_control
    
    if not remote_control.active:
        return JSONResponse({'success': False, 'error': 'Remote control not active'}, status_code=503)
    
    try:
        body = await request.json()
        x1 = int(body.get('x1', 0))
        y1 = int(body.get('y1', 0))
        x2 = int(body.get('x2', 0))
        y2 = int(body.get('y2', 0))
        duration = float(body.get('duration', 0.3))
    except Exception as e:
        return JSONResponse({'success': False, 'error': str(e)}, status_code=400)
    
    success = remote_control.swipe(x1, y1, x2, y2, duration)
    return JSONResponse({'success': success})


async def remote_websocket(websocket: WebSocket):
    """WebSocket端点 - 传输H.264视频流"""
    from module.webui.remote_control import remote_control
    import asyncio
    
    await websocket.accept()
    
    if not remote_control.active:
        await websocket.close(code=1000, reason='Remote control not active')
        return
    
    remote_control.register_websocket(websocket)
    
    async def send_frames():
        """持续从队列读取并发送H.264帧"""
        last_ping = time.time()
        while True:
            # 每 10 秒发送一个长度为 0 的 ping 帧防止代理超时 (1006 错误)
            now = time.time()
            if now - last_ping > 10:
                try:
                    await websocket.send_bytes(b'\x00\x00\x00\x00')
                    last_ping = now
                except:
                    break

            # 在异步上下文中调用同步的 get_h264_frame
            frame = await asyncio.to_thread(remote_control.get_h264_frame, websocket, 0.1)
            if frame:
                try:
                    await websocket.send_bytes(frame)
                except:
                    break
            else:
                # 如果没有获得帧且服务已停止或当前websocket已注销，则退出
                if not remote_control.active or websocket not in remote_control._websocket_clients:
                    break
            await asyncio.sleep(0.001)  # 避免空转占用CPU
    
    async def receive_commands():
        """接收并处理控制命令"""
        try:
            while True:
                data = await websocket.receive_text()
                try:
                    cmd = json.loads(data)
                    cmd_type = cmd.get('type')
                    if cmd_type == 'click':
                        remote_control.click(cmd.get('x', 0), cmd.get('y', 0))
                    elif cmd_type == 'swipe':
                        remote_control.swipe(
                            cmd.get('x1', 0), cmd.get('y1', 0),
                            cmd.get('x2', 0), cmd.get('y2', 0),
                            cmd.get('duration', 0.3)
                        )
                    elif cmd_type == 'key_back':
                        remote_control.key_back()
                    elif cmd_type == 'key_home':
                        remote_control.key_home()
                    elif cmd_type == 'key_app_switch':
                        remote_control.key_app_switch()
                except json.JSONDecodeError:
                    pass
        except WebSocketDisconnect:
            pass
    
    logger.info(f"WebSocket connected: {websocket.client}")
    try:
        # 同时运行发送和接收任务，任意一个结束（或出错）则关闭连接
        done, pending = await asyncio.wait(
            [
                asyncio.create_task(send_frames(), name="WS_Send"),
                asyncio.create_task(receive_commands(), name="WS_Recv")
            ],
            return_when=asyncio.FIRST_COMPLETED
        )
        # 取消未完成的任务
        for task in pending:
            task.cancel()
            
        # 记录结束原因
        for task in done:
            if task.exception():
                logger.error(f"WebSocket task failed with error: {task.exception()}")
            else:
                logger.info(f"WebSocket task finished normally")
    except Exception as e:
        logger.error(f"WebSocket error: {e}")
    finally:
        logger.info(f"WebSocket disconnected: {websocket.client}")
        remote_control.unregister_websocket(websocket)


def get_remote_control_routes():
    """获取远程控制路由"""
    return [
        Route("/remote/start", remote_start, methods=["POST"]),
        Route("/remote/stop", remote_stop, methods=["POST"]),
        Route("/remote/status", remote_status, methods=["GET"]),
        Route("/remote/click", remote_click, methods=["POST"]),
        Route("/remote/swipe", remote_swipe, methods=["POST"]),
        WebSocketRoute("/remote/ws", remote_websocket),
    ]


# ==================== 原有代码 ====================

def asgi_app(
    applications,
    cdn=True,
    static_dir=None,
    debug=False,
    allowed_origins=None,
    check_origin=None,
    **starlette_settings
):
    debug = Session.debug = os.environ.get("PYWEBIO_DEBUG", debug)
    cdn = cdn_validation(cdn, "warn")
    if cdn is False:
        cdn = "pywebio_static"
    routes = get_remote_control_routes()
    routes.extend(webio_routes(
        applications,
        cdn=cdn,
        allowed_origins=allowed_origins,
        check_origin=check_origin,
    ))
    
    if static_dir:
        routes.append(
            Mount("/static", app=StaticFiles(directory=static_dir), name="static")
        )
    routes.append(
        Mount(
            "/pywebio_static",
            app=StaticFiles(directory=STATIC_PATH),
            name="pywebio_static",
        )
    )
    middleware = [
        Middleware(HeaderMiddleware),
        Middleware(PathCleanupMiddleware)
    ]
    return Starlette(
        routes=routes, middleware=middleware, debug=debug, **starlette_settings
    )


def start_server(
    applications,
    port=0,
    host="",
    cdn=True,
    static_dir=None,
    remote_access=False,
    debug=False,
    allowed_origins=None,
    check_origin=None,
    auto_open_webbrowser=False,
    **uvicorn_settings
):

    app = asgi_app(
        applications,
        cdn=cdn,
        static_dir=static_dir,
        debug=debug,
        allowed_origins=allowed_origins,
        check_origin=check_origin,
    )

    if auto_open_webbrowser:
        asyncio.get_event_loop().create_task(
            open_webbrowser_on_server_started("localhost", port)
        )

    if not host:
        host = "0.0.0.0"

    if port == 0:
        port = get_free_port()

    if remote_access:
        start_remote_access_service(local_port=port)

    uvicorn.run(app, host=host, port=port, **uvicorn_settings)
