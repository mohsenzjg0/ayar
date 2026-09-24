"""Reentrant Linux thread/process lock shared by Ayar web and bot writers."""
import fcntl
import os
import threading


class LedgerLock:
    def __init__(self, path):
        self.path = path
        self.thread_lock = threading.RLock()
        self.local = threading.local()

    def __enter__(self):
        self.thread_lock.acquire()
        try:
            depth = getattr(self.local, "depth", 0)
            if depth == 0:
                path = self.path()
                os.makedirs(os.path.dirname(path), exist_ok=True)
                fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX)
                except BaseException:
                    os.close(fd)
                    raise
                self.local.fd = fd
            self.local.depth = depth + 1
            return self
        except BaseException:
            self.thread_lock.release()
            raise

    def __exit__(self, *exc):
        try:
            self.local.depth -= 1
            if self.local.depth == 0:
                fcntl.flock(self.local.fd, fcntl.LOCK_UN)
                os.close(self.local.fd)
        finally:
            self.thread_lock.release()
