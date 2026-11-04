"""Windows tray entry point. Native callbacks only send events to the Tk thread."""
import hashlib
import sys
import threading

import win32api
import win32con
import win32gui


class WindowsTray:
    _CALLBACK = win32con.WM_APP + 1
    _SHOW = win32con.WM_APP + 2
    _OPEN = 1001
    _EXIT = 1002
    _WAIT_SECONDS = 3

    def __init__(self, events, identity: str):
        self.events = events
        digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:24]
        self.class_name = "WeChatHistoryExporterTray_" + digest
        self.hwnd = None
        self._thread = None
        self._lock = threading.RLock()
        self._ready = threading.Event()
        self._stopping = threading.Event()
        self._start_error = None
        self._show_error = None
        self._installed = False
        self._icon = None
        self._owned_icon = False
        self._restore_message = win32gui.RegisterWindowMessage(self.class_name + "_Restore")
        self._taskbar_created = win32gui.RegisterWindowMessage("TaskbarCreated")

    def start(self):
        """Start the message pump, or request restoration of the existing window."""
        with self._lock:
            if self._thread and self._thread.is_alive():
                return True
            existing = win32gui.FindWindow(self.class_name, None)
            if existing:
                win32gui.PostMessage(existing, self._restore_message, 0, 0)
                return False
            self._ready.clear()
            self._stopping.clear()
            self._start_error = None
            self._thread = threading.Thread(target=self._run, name="wechat-tray", daemon=True)
            self._thread.start()
            if not self._ready.wait(self._WAIT_SECONDS):
                self.stop()
                raise RuntimeError("Windows 托盘初始化超时")
            if self._start_error:
                self._thread.join(self._WAIT_SECONDS)
                raise RuntimeError("无法创建 Windows 托盘窗口") from self._start_error
            return True

    def show(self):
        """Install the icon synchronously, so the caller can keep Tk visible on failure."""
        with self._lock:
            if not self.hwnd or not self._thread or not self._thread.is_alive():
                raise RuntimeError("Windows 托盘尚未启动")
            self._show_error = None
            if not win32gui.SendMessage(self.hwnd, self._SHOW, 0, 0):
                raise RuntimeError("无法显示 Windows 托盘图标") from self._show_error

    def stop(self):
        """Remove the icon and join the native thread. Safe to call more than once."""
        with self._lock:
            self._stopping.set()
            thread = self._thread
            if not thread:
                return
            if thread.is_alive() and self.hwnd:
                try:
                    win32gui.PostMessage(self.hwnd, win32con.WM_CLOSE, 0, 0)
                except win32gui.error:
                    if thread.is_alive() and win32gui.IsWindow(self.hwnd):
                        raise
            if thread is not threading.current_thread():
                thread.join(self._WAIT_SECONDS)
                if thread.is_alive():
                    raise RuntimeError("Windows 托盘线程未能退出")

    def _run(self):
        instance = win32api.GetModuleHandle(None)
        registered = False
        try:
            window_class = win32gui.WNDCLASS()
            window_class.hInstance = instance
            window_class.lpszClassName = self.class_name
            window_class.lpfnWndProc = self._window_proc
            win32gui.RegisterClass(window_class)
            registered = True
            # A hidden top-level window receives TaskbarCreated broadcasts;
            # a message-only window would not receive them.
            self.hwnd = win32gui.CreateWindow(
                self.class_name, "微信聊天导出", 0, 0, 0, 0, 0, 0, 0, instance, None)
            self._ready.set()
            if self._stopping.is_set():
                win32gui.DestroyWindow(self.hwnd)
            else:
                win32gui.PumpMessages()
        except Exception as exc:
            self._start_error = exc
        finally:
            try:
                self._remove_icon()
                if self.hwnd and win32gui.IsWindow(self.hwnd):
                    win32gui.DestroyWindow(self.hwnd)
            finally:
                self.hwnd = None
                if self._owned_icon:
                    win32gui.DestroyIcon(self._icon)
                self._icon = None
                self._owned_icon = False
                if registered:
                    win32gui.UnregisterClass(self.class_name, instance)
                self._ready.set()

    def _load_icon(self):
        if self._icon:
            return
        try:
            large, small = win32gui.ExtractIconEx(sys.executable, 0)
        except Exception:
            large, small = [], []
        icons = large + small
        self._icon = (small or large or [None])[0]
        self._owned_icon = bool(self._icon)
        for icon in icons:
            if icon != self._icon:
                win32gui.DestroyIcon(icon)
        if not self._icon:
            self._icon = win32gui.LoadIcon(0, win32con.IDI_APPLICATION)

    def _install_icon(self):
        if self._installed:
            return
        self._load_icon()
        flags = win32gui.NIF_ICON | win32gui.NIF_MESSAGE | win32gui.NIF_TIP
        win32gui.Shell_NotifyIcon(win32gui.NIM_ADD, (
            self.hwnd, 1, flags, self._CALLBACK, self._icon, "微信聊天导出"))
        self._installed = True

    def _remove_icon(self):
        if self._installed:
            try:
                win32gui.Shell_NotifyIcon(win32gui.NIM_DELETE, (self.hwnd, 1))
            except win32gui.error:
                pass  # Explorer may already have removed the icon during restart.
            self._installed = False

    def _menu(self):
        menu = win32gui.CreatePopupMenu()
        try:
            win32gui.AppendMenu(menu, win32con.MF_STRING, self._OPEN, "打开")
            win32gui.AppendMenu(menu, win32con.MF_STRING, self._EXIT, "退出")
            try:
                win32gui.SetForegroundWindow(self.hwnd)
            except win32gui.error:
                pass
            x, y = win32gui.GetCursorPos()
            command = win32gui.TrackPopupMenu(
                menu, win32con.TPM_LEFTALIGN | win32con.TPM_RETURNCMD | win32con.TPM_NONOTIFY,
                x, y, 0, self.hwnd, None)
            self._command(command)
            win32gui.PostMessage(self.hwnd, win32con.WM_NULL, 0, 0)
        finally:
            win32gui.DestroyMenu(menu)

    def _command(self, command):
        if command == self._OPEN:
            self.events.put(("tray_show", None))
        elif command == self._EXIT:
            self.events.put(("tray_exit", None))

    def _window_proc(self, hwnd, message, wparam, lparam):
        if message == self._restore_message:
            self.events.put(("tray_show", None))
        elif message == self._SHOW:
            try:
                self._install_icon()
            except Exception as exc:
                self._show_error = exc
                return 0
            return 1
        elif message == self._taskbar_created:
            if self._installed:
                self._installed = False
                try:
                    self._install_icon()
                except Exception:
                    # Restore the app if Explorer cannot provide its tray entry.
                    self.events.put(("tray_show", None))
        elif message == self._CALLBACK:
            if lparam == win32con.WM_LBUTTONDBLCLK:
                self.events.put(("tray_show", None))
            elif lparam in (win32con.WM_RBUTTONUP, win32con.WM_CONTEXTMENU):
                self._menu()
        elif message == win32con.WM_CLOSE:
            win32gui.DestroyWindow(hwnd)
        elif message == win32con.WM_DESTROY:
            self._remove_icon()
            win32gui.PostQuitMessage(0)
        else:
            return win32gui.DefWindowProc(hwnd, message, wparam, lparam)
        return 0
