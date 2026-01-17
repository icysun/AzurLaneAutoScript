
from multiprocessing import Queue

class IPC:
    screenshot_queue: Queue
    control_queue: Queue

    @classmethod
    def init(cls, screenshot_queue, control_queue):
        cls.screenshot_queue = screenshot_queue
        cls.control_queue = control_queue
