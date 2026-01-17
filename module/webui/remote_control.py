# 远程控制服务模块
# 提供按需的模拟器远程控制功能，通过WebSocket传输scrcpy H.264视频流
# 功能关闭时零流量开销

# 必须在导入adbutils等模块之前调用，避免PIL依赖问题
from module.webui.fake_pil_module import import_fake_pil_module
import_fake_pil_module()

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
    TYPE_INJECT_KEYCODE = 0
    TYPE_INJECT_TOUCH_EVENT = 2
    
    # Key actions
    KEY_ACTION_DOWN = 0
    KEY_ACTION_UP = 1
    
    # Android keycodes
    KEYCODE_BACK = 4
    KEYCODE_HOME = 3
    KEYCODE_APP_SWITCH = 187  # Recent apps / multitasking
    
    def __init__(self, serial: str, scrcpy_jar_path: str, scrcpy_remote_path: str, bit_rate: int = 4000000, frame_rate: int = 30):
        self.serial = serial
        self.scrcpy_jar_path = scrcpy_jar_path
        self.scrcpy_remote_path = scrcpy_remote_path
        self.bit_rate = bit_rate
        self.frame_rate = frame_rate
        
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
    
    def _recv_exact(self, sock, n: int) -> bytes:
        """从 socket 精确读取 n 字节"""
        data = b''
        while len(data) < n:
            chunk = sock.recv(n - len(data))
            if not chunk:
                raise RemoteControlError(f'Socket closed while reading, expected {n} bytes, got {len(data)}')
            data += chunk
        return data
    
    def connect(self):
        """建立ADB连接"""
        from adbutils import AdbClient
        self.adb_client = AdbClient('127.0.0.1', 5037)
        # 先执行connect确保设备已连接
        self.adb_client.connect(self.serial, timeout=5)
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
        # 构建启动命令
        # 为了彻底避免依赖问题（导入 options.py 会触发 uiautomator2），我们将逻辑硬拷贝到这里
        commands = self._get_scrcpy_command()
        
        self._server_stream = self.adb.shell(commands, stream=True)
        self._server_stream.conn.settimeout(3)
        
        # 等待服务启动
        logger.info('Waiting for scrcpy server...')
        
        # 读取并在控制台打印前几行日志以供调试
        log_buffer = b""
        start_wait = time.time()
        while time.time() - start_wait < 3:
            try:
                # 非阻塞读取尝试
                chunk = self._server_stream.read(1024)
                if chunk:
                    log_buffer += chunk
                    # 打印日志
                    try:
                        print(chunk.decode('utf-8', errors='ignore'), end='')
                    except:
                        pass
                    
                    if b'Aborted' in chunk:
                        raise RemoteControlError(f'Scrcpy server aborted: {log_buffer.decode("utf-8", errors="ignore")}')
            except Exception:
                pass
            time.sleep(0.1)
            
        logger.info(f'Scrcpy initial log read done. Buffer size: {len(log_buffer)}')
        
        # 创建video socket
        from adbutils import Network
        logger.info('Creating video socket...')
        start_time = time.time()
        timeout_seconds = 20
        while True:
            if time.time() - start_time > timeout_seconds:
                raise RemoteControlError('Connect scrcpy-server timeout')
            try:
                self._video_socket = self.adb.create_connection(
                    Network.LOCAL_ABSTRACT, "scrcpy"
                )
                self._video_socket.settimeout(5)
                logger.info('Video socket connected')
                break
            except Exception as e:
                logger.debug(f'Waiting for scrcpy socket: {e}')
                time.sleep(0.1)
        
        # 读取dummy byte
        logger.info('Reading dummy byte...')
        dummy = self._recv_exact(self._video_socket, 1)
        if dummy != b'\x00':
            raise RemoteControlError(f'Invalid dummy byte: {dummy.hex()}')
        logger.info('Dummy byte OK')
        
        # 创建control socket
        logger.info('Creating control socket...')
        self._control_socket = self.adb.create_connection(
            Network.LOCAL_ABSTRACT, "scrcpy"
        )
        self._control_socket.settimeout(5)
        logger.info('Control socket connected')
        
        # 读取设备信息
        logger.info('Reading device info...')
        device_name_bytes = self._recv_exact(self._video_socket, 64)
        device_name = device_name_bytes.decode('utf-8', errors='ignore').rstrip('\x00')
        logger.info(f'Device: {device_name}')
        
        logger.info('Reading resolution...')
        ret = self._recv_exact(self._video_socket, 4)
        self._resolution = struct.unpack('>HH', ret)
        logger.info(f'Resolution: {self._resolution}')
        
        self._video_socket.setblocking(False)
        self._alive = True
        
        logger.info('Scrcpy server started')

    def _get_scrcpy_command(self) -> t.List[str]:
        """
        本地实现的 scrcpy 启动命令生成，复刻自 module/device/method/scrcpy/options.py
        但去除了所有外部依赖。
        """
        # Constants
        frame_rate = self.frame_rate
        bit_rate = self.bit_rate
        max_size = 1280
        
        def get_codec_options():
            options = dict(
                key_profile=1,
                key_level=4096,
                key_quality=100,
                key_bitrate_mode=0,
                key_i_frame_interval=2,
                key_color_format=12,
                key_capture_rate=frame_rate,
                key_bit_rate=bit_rate,
            )
            return ','.join([f'{k}={v}' for k, v in options.items()])

        commands = [
            f"CLASSPATH={self.scrcpy_remote_path}",
            "app_process",
            "/",
            "com.genymobile.scrcpy.Server",
            "1.20",  # Scrcpy server version
            "info",  # Log level
            f"{max_size}",  # Max screen width
            f"{bit_rate}",  # Bitrate
            f"{frame_rate}",  # Max frame per second
            "-1",  # Lock screen orientation (UNLOCKED)
            "true",  # Tunnel forward
            "-",  # Crop screen
            "false",  # Send frame rate to client
            "true",  # Control enabled
            "0",  # Display id
            "false",  # Show touches
            "false",  # Stay awake (changed to true for better experience)
            get_codec_options(),  # Codec options
            "-",  # Encoder name
            "false",  # Power off screen after server closed
        ]
        return commands
        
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
    
    def send_keycode(self, keycode: int):
        """发送按键事件（按下并释放）"""
        if not self._control_socket:
            return
        
        # 按下
        package_down = struct.pack(
            '>BBiii',
            self.TYPE_INJECT_KEYCODE,
            self.KEY_ACTION_DOWN,
            keycode,
            0,  # repeat
            0   # metastate
        )
        
        # 释放
        package_up = struct.pack(
            '>BBiii',
            self.TYPE_INJECT_KEYCODE,
            self.KEY_ACTION_UP,
            keycode,
            0,  # repeat
            0   # metastate
        )
        
        with self._control_socket_lock:
            self._control_socket.send(package_down)
            time.sleep(0.02)  # 短暂延迟
            self._control_socket.send(package_up)
    
    def key_back(self):
        """返回键"""
        self.send_keycode(self.KEYCODE_BACK)
    
    def key_home(self):
        """主页键"""
        self.send_keycode(self.KEYCODE_HOME)
    
    def key_app_switch(self):
        """多任务键"""
        self.send_keycode(self.KEYCODE_APP_SWITCH)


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
        self._active = False
        self._scrcpy: t.Optional[LightweightScrcpy] = None
        self._config_name: t.Optional[str] = None
        self._bitrate = 4000000
        self._fps = 30
        
        # WebSocket clients: WebSocket -> bool
        self._websocket_clients: t.Dict['WebSocket', bool] = {}
        
        # H.264 数据队列（用于向 WebSocket 传递数据）
        import queue
        self._h264_queue = queue.Queue(maxsize=30)
        
        # Stream thread
        self._stream_thread: t.Optional[threading.Thread] = None
        self._stream_stop_event = threading.Event()
        
        # 锁 - 使用 RLock 以支持重入，防止死锁
        self._lock = threading.RLock()
        
        # 自动停止定时器
        self._auto_stop_timer: t.Optional[threading.Timer] = None
        self._session_timer: t.Optional[threading.Timer] = None
        self._start_time = 0
        
        # H.264 解码关键参数缓存
        self._sps_cache: t.Optional[bytes] = None
        self._pps_cache: t.Optional[bytes] = None
        self._active_ws: t.Optional['WebSocket'] = None
        
        # 画面解码关键帧缓存
        self._sps_cache: t.Optional[bytes] = None
        self._pps_cache: t.Optional[bytes] = None
        self._active_ws: t.Optional['WebSocket'] = None
        
        # H264 关键信息缓存 (SPS, PPS)
        self._sps_cache: t.Optional[bytes] = None
        self._pps_cache: t.Optional[bytes] = None
    
    @property
    def active(self) -> bool:
        return self._active
    
    @property
    def config_name(self) -> t.Optional[str]:
        return self._config_name
    
    def start(self, config_name: str, bitrate: int = 4000000, fps: int = 30) -> bool:
        """
        启用远程控制
        
        Args:
            config_name: Alas配置名称
            bitrate: 比特率 (bps)
            fps: 帧率
            
        Returns:
            是否成功启动
        """
        with self._lock:
            # 如果参数变化，强制重启
            params_changed = (self._bitrate != bitrate or self._fps != fps)
            
            if self._active:
                if self._config_name == config_name and not params_changed:
                    logger.info(f'Remote control already active for {config_name} with same params')
                    return True
                else:
                    # 切换到不同配置或参数变化，先停止当前
                    logger.info(f'Params changed or switching config, restarting scrcpy...')
                    self._stop_internal()
            
            logger.hr('Remote Control Start')
            logger.info(f'Starting remote control for {config_name} (bitrate={bitrate/1e6:.1f}Mbps, fps={fps})')
            
            try:
                self._config_name = config_name
                self._bitrate = bitrate
                self._fps = fps
                self._start_time = time.time()
                self._init_scrcpy()
                self._start_stream_thread()
                self._active = True
                
                # 启动 Session 限时定时器 (1小时)
                self._start_session_timer(timeout=3600)
                # 初始启动时如果没有立刻连接，也启动自动停止定时器 (60秒)
                self._start_auto_stop_timer(timeout=60)
                
                logger.info('Remote control started successfully')
                return True
            except Exception as e:
                logger.error(f'Failed to start remote control: {e}')
                self._cleanup()
                return False
    
    def key_back(self) -> bool:
        """发送返回键"""
        if not self._scrcpy:
            return False
        logger.info('Remote key: BACK')
        try:
            # 使用 ADB 命令发送按键，比 socket 注入更稳定
            self._scrcpy.adb.shell('input keyevent 4')
            return True
        except Exception as e:
            logger.error(f'Key BACK failed: {e}')
            return False
    
    def key_home(self) -> bool:
        """发送主页键"""
        if not self._scrcpy:
            return False
        logger.info('Remote key: HOME')
        try:
            self._scrcpy.adb.shell('input keyevent 3')
            return True
        except Exception as e:
            logger.error(f'Key HOME failed: {e}')
            return False
    
    def key_app_switch(self) -> bool:
        """发送多任务键"""
        if not self._scrcpy:
            return False
        logger.info('Remote key: APP_SWITCH')
        try:
            self._scrcpy.adb.shell('input keyevent 187')
            return True
        except Exception as e:
            logger.error(f'Key APP_SWITCH failed: {e}')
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
        
        # 取消定时器
        self._cancel_auto_stop_timer()
        self._cancel_session_timer()
        
        # 关闭WebSocket连接
        self._websocket_clients.clear()
        self._sps_cache = None
        self._pps_cache = None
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
        scrcpy_jar = './bin/scrcpy/scrcpy-server-v1.20.jar'
        scrcpy_remote = '/data/local/tmp/scrcpy-server-v1.20.jar'
        
        logger.info(f'Using serial: {serial}')
        
        try:
            self._scrcpy = LightweightScrcpy(
                serial=serial,
                scrcpy_jar_path=scrcpy_jar,
                scrcpy_remote_path=scrcpy_remote,
                bit_rate=self._bitrate,
                frame_rate=self._fps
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
        接收scrcpy的H.264数据，进行NALU切分，并广播给所有WebSocket客户端
        """
        logger.info('Stream loop started')
        
        buffer = b''
        start_code = b'\x00\x00\x00\x01'
        
        max_duration = 3600  # 最大持续1小时
        
        while not self._stream_stop_event.is_set() and self._active:
            try:
                if self._scrcpy is None or not self._scrcpy._alive:
                    time.sleep(0.1)
                    continue
                
                # 接收H.264数据
                chunk = self._scrcpy.recv_h264()
                if chunk is None:
                    time.sleep(0.001)
                    continue
                
                if chunk == b"":
                    if self._active:
                        logger.warning('Video stream disconnected')
                    break
                
                buffer += chunk
                
                # NALU 切分逻辑
                while True:
                    # 如果 buffer 为空，跳出
                    if not buffer:
                        break

                    # 确保 buffer 以 start code 开头
                    if not buffer.startswith(start_code):
                        # 寻找第一个 start code
                        idx = buffer.find(start_code)
                        if idx != -1:
                            buffer = buffer[idx:]
                        else:
                            # 如果 buffer 太大还没找到，清空以防内存泄漏
                            if len(buffer) > 1000000:
                                buffer = b''
                            break
                    
                    # 查找下一个 start code
                    # 从 index 4 开始找
                    next_idx = buffer.find(start_code, 4)
                    
                    if next_idx != -1:
                        # 提取完整 NALU
                        nalu = buffer[:next_idx]
                        buffer = buffer[next_idx:]
                        
                        # Debug: 打印 NALU 信息
                        nalu_type = nalu[4] & 0x1F if len(nalu) > 4 else -1
                        logger.debug(f'NALU: type={nalu_type}, size={len(nalu)}')
                        
                        # 广播完整 NALU
                        self._broadcast_h264(nalu)
                    else:
                        # 还没有收到下一个 start code，继续接收数据
                        break
                
            except Exception as e:
                if self._active:
                    logger.error(f'Stream loop error: {e}')
                break
        
        logger.info('Stream loop ended')
    
    def _broadcast_h264(self, data: bytes):
        """将H.264数据存入队列并缓存关键帧"""
        if not self._websocket_clients:
            return
        
        # 识别并缓存 SPS/PPS
        if len(data) > 4:
            nal_type = data[4] & 0x1F
            if nal_type == 7: # SPS
                self._sps_cache = data
            elif nal_type == 8: # PPS
                self._pps_cache = data
        
        try:
            # 非阻塞放入队列，如果队列满则丢弃旧帧
            self._h264_queue.put_nowait(data)
        except: # queue.Full
            try:
                self._h264_queue.get_nowait()
                self._h264_queue.put_nowait(data)
            except:
                pass
    
    def get_h264_frame(self, ws: 'WebSocket', timeout=0.1) -> t.Optional[bytes]:
        """获取H.264帧，仅限当前活跃的客户端"""
        with self._lock:
            if ws not in self._websocket_clients:
                return None
        
        import queue
        try:
            return self._h264_queue.get(timeout=timeout)
        except queue.Empty:
            return None
    
    def register_websocket(self, ws: 'WebSocket'):
        """注册WebSocket客户端，实施物理性单连接排他"""
        import queue
        with self._lock:
            self._cancel_auto_stop_timer()
            
            # 物理踢出所有旧连接，清空旧帧队列
            if self._websocket_clients:
                logger.info('Exclusive mode: kicking out other clients')
                self._websocket_clients.clear()
                try:
                    while not self._h264_queue.empty():
                        self._h264_queue.get_nowait()
                except:
                    pass
            
            self._websocket_clients[ws] = True
            
            # 向新连接立即补发 SPS 和 PPS，确保新解码器立即成功初始化
            if self._sps_cache:
                self._h264_queue.put_nowait(self._sps_cache)
            if self._pps_cache:
                self._h264_queue.put_nowait(self._pps_cache)
                
            logger.info(f'WebSocket client registered as the exclusive controller')
    
    def unregister_websocket(self, ws: 'WebSocket'):
        """注销WebSocket客户端"""
        with self._lock:
            if ws in self._websocket_clients:
                self._websocket_clients.pop(ws)
                logger.info(f'WebSocket client unregistered')
            
            if not self._websocket_clients:
                # 所有客户端断开，30秒后自动停止
                self._start_auto_stop_timer(timeout=30)

    def _start_auto_stop_timer(self, timeout=30):
        """启动自动停止定时器"""
        with self._lock:
            self._cancel_auto_stop_timer()
            self._auto_stop_timer = threading.Timer(timeout, self.stop)
            self._auto_stop_timer.daemon = True
            self._auto_stop_timer.start()
            logger.info(f'Auto-stop timer started: {timeout}s')

    def _cancel_auto_stop_timer(self):
        """取消自动停止定时器"""
        if self._auto_stop_timer:
            self._auto_stop_timer.cancel()
            self._auto_stop_timer = None
            logger.info('Auto-stop timer cancelled')

    def _start_session_timer(self, timeout=3600):
        """启动会话限时定时器"""
        with self._lock:
            self._cancel_session_timer()
            self._session_timer = threading.Timer(timeout, self.stop)
            self._session_timer.daemon = True
            self._session_timer.start()
            logger.info(f'Session timer started: {timeout}s')

    def _cancel_session_timer(self):
        """取消会话限时定时器"""
        if self._session_timer:
            self._session_timer.cancel()
            self._session_timer = None
            logger.info('Session timer cancelled')
    
    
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
        """远程滑动"""
        if not self._scrcpy:
            return False
        
        steps = max(10, int(duration * 50))  # 基于时长计算步数
        logger.info(f'Remote swipe: ({x1}, {y1}) -> ({x2}, {y2}), duration={duration}s')
        self._scrcpy.swipe(x1, y1, x2, y2, steps)
        return True
    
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
