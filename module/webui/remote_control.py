# 远程控制服务模块
# 提供按需的模拟器远程控制功能，通过WebSocket传输scrcpy H.264视频流
# 功能关闭时零流量开销

import asyncio
import socket
import struct
import threading
import time
import typing as t
from weakref import WeakSet

from module.logger import logger

if t.TYPE_CHECKING:
    from starlette.websockets import WebSocket


class RemoteControlError(Exception):
    """远程控制服务错误"""
    pass


class LightweightScrcpy:
    """
    轻量级Scrcpy连接 - 完全独立实现，无外部依赖
    仅用于远程控制的视频流传输和控制
    """
    
    # Action constants
    ACTION_DOWN = 0
    ACTION_UP = 1
    ACTION_MOVE = 2
    
    # Control types
    TYPE_INJECT_TOUCH_EVENT = 2
    
    def __init__(self, serial: str, scrcpy_jar_path: str, scrcpy_remote_path: str):
        self.serial = serial
        self.scrcpy_jar_path = scrcpy_jar_path
        self.scrcpy_remote_path = scrcpy_remote_path
        
        # ADB连接
        self.adb = None
        self.adb_client = None
        
        # Scrcpy状态
        self._alive = False
        self._server_stream = None
        self._video_socket: t.Optional[socket.socket] = None
        self._control_socket: t.Optional[socket.socket] = None
        self._control_socket_lock = threading.Lock()
        self._resolution = (1280, 720)
    
    def connect(self):
        """建立ADB连接"""
        from adbutils import AdbClient
        self.adb_client = AdbClient('127.0.0.1', 5037)
        self.adb = self.adb_client.device(self.serial)
        logger.info(f'Connected to device: {self.serial}')
    
    def push_server(self):
        """推送scrcpy server到设备"""
        logger.info(f'Pushing scrcpy server: {self.scrcpy_jar_path}')
        self.adb.sync.push(self.scrcpy_jar_path, self.scrcpy_remote_path)
    
    def start_server(self):
        """启动scrcpy服务"""
        from adbutils import Network
        
        logger.hr('Scrcpy server start')
        
        # 构建启动命令
        commands = [
            f'CLASSPATH={self.scrcpy_remote_path}',
            'app_process',
            '/',
            'com.genymobile.scrcpy.Server',
            '1.20',  # version
            'log_level=info',
            'max_size=1280',
            'bit_rate=4000000',
            'max_fps=15',
            'lock_video_orientation=-1',
            'tunnel_forward=true',
            'send_frame_meta=false',
        ]
        
        self._server_stream = self.adb.shell(commands, stream=True)
        self._server_stream.conn.settimeout(3)
        
        # 等待服务启动
        logger.info('Waiting for scrcpy server...')
        ret = self._server_stream.read(10)
        if b'Aborted' in ret:
            raise RemoteControlError('Scrcpy server aborted')
        
        # 创建video socket (使用简单的超时逻辑)
        logger.info('Creating video socket')
        start_time = time.time()
        timeout_seconds = 3
        while True:
            if time.time() - start_time > timeout_seconds:
                raise RemoteControlError('Connect scrcpy-server timeout')
            try:
                self._video_socket = self.adb.create_connection(
                    Network.LOCAL_ABSTRACT, "scrcpy"
                )
                self._video_socket.settimeout(3)
                break
            except Exception:
                time.sleep(0.1)
        
        # 读取dummy byte
        dummy = self._video_socket.recv(1)
        if not dummy or dummy != b'\x00':
            raise RemoteControlError('Did not receive dummy byte')
        
        # 创建control socket
        logger.info('Creating control socket')
        self._control_socket = self.adb.create_connection(
            Network.LOCAL_ABSTRACT, "scrcpy"
        )
        self._control_socket.settimeout(3)
        
        # 读取设备信息
        device_name = self._video_socket.recv(64).decode('utf-8').rstrip('\x00')
        logger.info(f'Device: {device_name}')
        
        ret = self._video_socket.recv(4)
        self._resolution = struct.unpack('>HH', ret)
        logger.info(f'Resolution: {self._resolution}')
        
        self._video_socket.setblocking(False)
        self._alive = True
        
        logger.info('Scrcpy server started')
    
    def stop_server(self):
        """停止scrcpy服务"""
        logger.hr('Scrcpy server stop')
        self._alive = False
        
        if self._control_socket:
            try:
                self._control_socket.close()
            except Exception:
                pass
            self._control_socket = None
        
        if self._video_socket:
            try:
                self._video_socket.close()
            except Exception:
                pass
            self._video_socket = None
        
        if self._server_stream:
            try:
                self._server_stream.close()
            except Exception:
                pass
            self._server_stream = None
        
        logger.info('Scrcpy server stopped')
    
    def recv_h264(self) -> t.Optional[bytes]:
        """接收H.264视频数据"""
        if not self._alive or not self._video_socket:
            return None
        try:
            return self._video_socket.recv(0x10000)
        except BlockingIOError:
            return None
        except Exception as e:
            if self._alive:
                logger.error(f'recv_h264 error: {e}')
            return None
    
    def touch(self, x: int, y: int, action: int):
        """发送触摸事件"""
        if not self._control_socket:
            return
        
        x, y = max(x, 0), max(y, 0)
        package = struct.pack(
            '>BBqiiHHHi',
            self.TYPE_INJECT_TOUCH_EVENT,
            action,
            -1,  # pointer id
            int(x),
            int(y),
            int(self._resolution[0]),
            int(self._resolution[1]),
            0xFFFF,  # pressure
            1,  # buttons
        )
        
        with self._control_socket_lock:
            self._control_socket.send(package)
    
    def click(self, x: int, y: int):
        """点击"""
        self.touch(x, y, self.ACTION_DOWN)
        self.touch(x, y, self.ACTION_UP)
    
    def swipe(self, x1: int, y1: int, x2: int, y2: int, steps: int = 20):
        """滑动"""
        self.touch(x1, y1, self.ACTION_DOWN)
        
        for i in range(1, steps + 1):
            x = x1 + (x2 - x1) * i // steps
            y = y1 + (y2 - y1) * i // steps
            self.touch(x, y, self.ACTION_MOVE)
            time.sleep(0.01)
        
        self.touch(x2, y2, self.ACTION_UP)


class RemoteControlService:
    """
    按需远程控制服务
    
    - 功能关闭时不创建任何连接、不启动任何线程
    - 仅在 start() 调用后才建立设备连接和视频流
    - stop() 完全释放所有资源
    """
    
    # 单例实例
    _instance: t.Optional['RemoteControlService'] = None
    
    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._initialized = False
        return cls._instance
    
    def __init__(self):
        if self._initialized:
            return
        self._initialized = True
        
        # 状态
        self._active = False
        self._config_name: t.Optional[str] = None
        
        # 设备连接 (懒加载)
        self._scrcpy: t.Optional[LightweightScrcpy] = None
        
        # WebSocket客户端集合
        self._websocket_clients: WeakSet['WebSocket'] = WeakSet()
        
        # 视频流线程
        self._stream_thread: t.Optional[threading.Thread] = None
        self._stream_stop_event = threading.Event()
        
        # 锁
        self._lock = threading.Lock()
    
    @property
    def active(self) -> bool:
        return self._active
    
    @property
    def config_name(self) -> t.Optional[str]:
        return self._config_name
    
    def start(self, config_name: str) -> bool:
        """
        启用远程控制
        
        Args:
            config_name: Alas配置名称
            
        Returns:
            是否成功启动
        """
        with self._lock:
            if self._active:
                if self._config_name == config_name:
                    logger.info(f'Remote control already active for {config_name}')
                    return True
                else:
                    # 切换到不同配置，先停止当前
                    self._stop_internal()
            
            logger.hr('Remote Control Start')
            logger.info(f'Starting remote control for {config_name}')
            
            try:
                self._config_name = config_name
                self._init_scrcpy()
                self._start_stream_thread()
                self._active = True
                logger.info('Remote control started successfully')
                return True
            except Exception as e:
                logger.error(f'Failed to start remote control: {e}')
                self._cleanup()
                return False
    
    def stop(self):
        """停止远程控制，释放所有资源"""
        with self._lock:
            self._stop_internal()
    
    def _stop_internal(self):
        """内部停止方法，不加锁"""
        if not self._active:
            return
        
        logger.hr('Remote Control Stop')
        logger.info('Stopping remote control')
        
        self._active = False
        self._cleanup()
        
        logger.info('Remote control stopped')
    
    def _cleanup(self):
        """清理所有资源"""
        # 停止视频流线程
        if self._stream_thread is not None:
            self._stream_stop_event.set()
            self._stream_thread.join(timeout=3)
            self._stream_thread = None
            self._stream_stop_event.clear()
        
        # 停止scrcpy服务
        if self._scrcpy is not None:
            try:
                self._scrcpy.stop_server()
            except Exception as e:
                logger.warning(f'Error stopping scrcpy: {e}')
            self._scrcpy = None
        
        # 关闭WebSocket连接
        self._websocket_clients.clear()
        self._config_name = None
    
    def _init_scrcpy(self):
        """
        初始化scrcpy连接
        直接从配置文件读取，避免AzurLaneConfig的依赖问题
        """
        import json
        import os
        import traceback
        
        # 直接从JSON配置文件读取
        config_path = f'./config/{self._config_name}.json'
        if not os.path.exists(config_path):
            raise RemoteControlError(f'Config file not found: {config_path}')
        
        with open(config_path, 'r', encoding='utf-8') as f:
            config_data = json.load(f)
        
        # 获取Serial - 注意路径是Alas.Emulator.Serial
        serial = config_data.get('Alas', {}).get('Emulator', {}).get('Serial', 'auto')
        if serial == 'auto' or not serial:
            serial = '127.0.0.1:5555'  # 默认值
        
        # scrcpy路径 - 使用项目内置路径
        scrcpy_jar = './bin/scrcpy/scrcpy-server-v1.20'
        scrcpy_remote = '/data/local/tmp/scrcpy-server-v1.20.jar'
        
        logger.info(f'Using serial: {serial}')
        
        try:
            self._scrcpy = LightweightScrcpy(
                serial=serial,
                scrcpy_jar_path=scrcpy_jar,
                scrcpy_remote_path=scrcpy_remote,
            )
        except Exception as e:
            logger.error(f'LightweightScrcpy init error: {e}')
            traceback.print_exc()
            raise
        
        try:
            self._scrcpy.connect()
        except Exception as e:
            logger.error(f'scrcpy.connect error: {e}')
            traceback.print_exc()
            raise
            
        try:
            self._scrcpy.push_server()
        except Exception as e:
            logger.error(f'scrcpy.push_server error: {e}')
            traceback.print_exc()
            raise
            
        try:
            self._scrcpy.start_server()
        except Exception as e:
            logger.error(f'scrcpy.start_server error: {e}')
            traceback.print_exc()
            raise
    
    def _start_stream_thread(self):
        """启动视频流广播线程"""
        self._stream_stop_event.clear()
        self._stream_thread = threading.Thread(
            target=self._stream_loop,
            daemon=True,
            name='RemoteControl-StreamLoop'
        )
        self._stream_thread.start()
    
    def _stream_loop(self):
        """
        视频流循环
        接收scrcpy的H.264数据并广播给所有WebSocket客户端
        """
        logger.info('Stream loop started')
        
        while not self._stream_stop_event.is_set() and self._active:
            try:
                if self._scrcpy is None or not self._scrcpy._alive:
                    time.sleep(0.1)
                    continue
                
                # 接收H.264数据
                raw_h264 = self._scrcpy.recv_h264()
                if raw_h264 is None:
                    time.sleep(0.001)
                    continue
                
                if raw_h264 == b"":
                    if self._active:
                        logger.warning('Video stream disconnected')
                    break
                
                # 广播给所有WebSocket客户端
                self._broadcast_h264(raw_h264)
                
            except Exception as e:
                if self._active:
                    logger.error(f'Stream loop error: {e}')
                break
        
        logger.info('Stream loop ended')
    
    def _broadcast_h264(self, data: bytes):
        """广播H.264数据给所有WebSocket客户端"""
        if not self._websocket_clients:
            return
        
        # 异步广播
        for ws in list(self._websocket_clients):
            try:
                asyncio.create_task(ws.send_bytes(data))
            except Exception:
                # 连接已关闭，从集合中移除
                self._websocket_clients.discard(ws)
    
    def register_websocket(self, ws: 'WebSocket'):
        """注册WebSocket客户端"""
        self._websocket_clients.add(ws)
        logger.info(f'WebSocket client registered, total: {len(self._websocket_clients)}')
    
    def unregister_websocket(self, ws: 'WebSocket'):
        """注销WebSocket客户端"""
        self._websocket_clients.discard(ws)
        logger.info(f'WebSocket client unregistered, total: {len(self._websocket_clients)}')
    
    def click(self, x: int, y: int) -> bool:
        """
        点击指定坐标
        
        Args:
            x: X坐标 (0-1280)
            y: Y坐标 (0-720)
            
        Returns:
            是否成功
        """
        if not self._active or self._scrcpy is None:
            return False
        
        try:
            self._scrcpy.click(x, y)
            logger.info(f'Remote click: ({x}, {y})')
            return True
        except Exception as e:
            logger.error(f'Remote click failed: {e}')
            return False
    
    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration: float = 0.3) -> bool:
        """
        滑动操作
        
        Args:
            x1, y1: 起点坐标
            x2, y2: 终点坐标
            duration: 滑动时长（秒）
            
        Returns:
            是否成功
        """
        if not self._active or self._scrcpy is None:
            return False
        
        try:
            self._scrcpy.swipe(x1, y1, x2, y2)
            logger.info(f'Remote swipe: ({x1}, {y1}) -> ({x2}, {y2})')
            return True
        except Exception as e:
            logger.error(f'Remote swipe failed: {e}')
            return False
    
    def get_status(self) -> dict:
        """获取服务状态"""
        return {
            'active': self._active,
            'config_name': self._config_name,
            'clients': len(self._websocket_clients),
            'device_connected': self._scrcpy is not None and self._scrcpy._alive if self._scrcpy else False
        }


# 全局单例
remote_control = RemoteControlService()
