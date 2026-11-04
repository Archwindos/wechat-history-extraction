"""Native tray behavior with fake Win32 calls; no account or chat data is used."""
import queue

import pytest

from wechat_exporter import tray


class FakeWin32:
    error = RuntimeError
    NIF_ICON, NIF_MESSAGE, NIF_TIP = 2, 1, 4
    NIM_ADD, NIM_DELETE = 0, 2

    def __init__(self):
        self.classes = {}
        self.windows = {}
        self.messages = queue.Queue()
        self.notifications = []
        self.destroyed_icons = []
        self.destroyed_menus = []
        self.menu_items = []
        self.menu_command = 0
        self.fail_add = False
        self.fail_create = False
        self.icons = ([51], [52])
        self.registered_messages = {}
        self.next_hwnd = 10

    def RegisterWindowMessage(self, name):
        return self.registered_messages.setdefault(name, 0xC000 + len(self.registered_messages))

    def FindWindow(self, name, title):
        return next((hwnd for hwnd, item in self.windows.items() if item[0] == name), 0)

    def WNDCLASS(self):
        return type("WindowClass", (), {})()

    def RegisterClass(self, window_class):
        self.classes[window_class.lpszClassName] = window_class.lpfnWndProc

    def UnregisterClass(self, name, instance):
        del self.classes[name]

    def CreateWindow(self, name, *args):
        if self.fail_create:
            raise RuntimeError("create failed")
        self.next_hwnd += 1
        self.windows[self.next_hwnd] = (name, self.classes[name])
        return self.next_hwnd

    def IsWindow(self, hwnd):
        return hwnd in self.windows

    def SendMessage(self, hwnd, message, wparam, lparam):
        return self.windows[hwnd][1](hwnd, message, wparam, lparam)

    def PostMessage(self, hwnd, message, wparam, lparam):
        self.messages.put((hwnd, message, wparam, lparam))

    def PumpMessages(self):
        while True:
            item = self.messages.get(timeout=3)
            if item is None:
                return
            self.SendMessage(*item)

    def DestroyWindow(self, hwnd):
        self.SendMessage(hwnd, tray.win32con.WM_DESTROY, 0, 0)
        del self.windows[hwnd]

    def PostQuitMessage(self, result):
        self.messages.put(None)

    def DefWindowProc(self, *args):
        return 0

    def ExtractIconEx(self, *args):
        return self.icons

    def LoadIcon(self, *args):
        return 99

    def DestroyIcon(self, icon):
        self.destroyed_icons.append(icon)

    def Shell_NotifyIcon(self, operation, data):
        if self.fail_add and operation == self.NIM_ADD:
            raise RuntimeError("Explorer unavailable")
        self.notifications.append((operation, data))

    def CreatePopupMenu(self):
        return 71

    def AppendMenu(self, menu, flags, command, text):
        self.menu_items.append((command, text))

    def SetForegroundWindow(self, hwnd):
        pass

    def GetCursorPos(self):
        return 100, 100

    def TrackPopupMenu(self, *args):
        return self.menu_command

    def DestroyMenu(self, menu):
        self.destroyed_menus.append(menu)


@pytest.fixture
def native(monkeypatch):
    fake = FakeWin32()
    monkeypatch.setattr(tray, "win32gui", fake)
    monkeypatch.setattr(tray.win32api, "GetModuleHandle", lambda name: 1)
    return fake


@pytest.fixture
def running(native):
    item = tray.WindowsTray(queue.Queue(), "synthetic-test")
    assert item.start()
    yield item
    item.stop()


def test_double_click_and_restore_only_queue_actions(running, native):
    native.SendMessage(running.hwnd, running._CALLBACK, 1, tray.win32con.WM_LBUTTONDBLCLK)
    native.SendMessage(running.hwnd, running._restore_message, 0, 0)
    assert running.events.get_nowait() == ("tray_show", None)
    assert running.events.get_nowait() == ("tray_show", None)
    assert running.events.empty()


@pytest.mark.parametrize("command, expected", [(1001, "tray_show"), (1002, "tray_exit")])
def test_menu_actions_and_menu_cleanup(running, native, command, expected):
    native.menu_command = command
    native.SendMessage(running.hwnd, running._CALLBACK, 1, tray.win32con.WM_RBUTTONUP)
    assert native.menu_items == [(1001, "打开"), (1002, "退出")]
    assert native.destroyed_menus == [71]
    assert running.events.get_nowait() == (expected, None)


def test_repeated_show_has_one_icon_and_stop_releases_resources(running, native):
    running.show()
    running.show()
    assert [operation for operation, _ in native.notifications] == [native.NIM_ADD]
    running.stop()
    running.stop()
    assert [operation for operation, _ in native.notifications] == [native.NIM_ADD, native.NIM_DELETE]
    assert native.destroyed_icons == [51, 52]
    assert not native.windows
    assert not native.classes
    assert running.hwnd is None
    assert not running._thread.is_alive()


def test_show_failure_raises_and_does_not_claim_installed(running, native):
    native.fail_add = True
    with pytest.raises(RuntimeError, match="无法显示"):
        running.show()
    assert not running._installed
    native.fail_add = False
    running.show()
    assert running._installed


def test_explorer_restart_reinstalls_only_an_existing_icon(running, native):
    native.SendMessage(running.hwnd, running._taskbar_created, 0, 0)
    assert not native.notifications
    running.show()
    native.SendMessage(running.hwnd, running._taskbar_created, 0, 0)
    assert [operation for operation, _ in native.notifications] == [native.NIM_ADD, native.NIM_ADD]
    assert running._installed


def test_explorer_restore_failure_requests_visible_app(running, native):
    running.show()
    native.fail_add = True
    native.SendMessage(running.hwnd, running._taskbar_created, 0, 0)
    assert not running._installed
    assert running.events.get_nowait() == ("tray_show", None)


def test_existing_window_gets_restore_without_a_second_thread(running, native):
    other = tray.WindowsTray(queue.Queue(), "synthetic-test")
    assert other.start() is False
    assert other._thread is None
    assert running.events.get(timeout=2) == ("tray_show", None)
    other.stop()
    assert running._thread.is_alive()


def test_initialization_failure_is_reported_and_class_is_released(native):
    native.fail_create = True
    item = tray.WindowsTray(queue.Queue(), "create-error")
    with pytest.raises(RuntimeError, match="无法创建"):
        item.start()
    assert not item._thread.is_alive()
    assert not native.classes
    item.stop()


def test_fallback_application_icon_is_shared_and_not_destroyed(running, native):
    native.icons = ([], [])
    running.show()
    assert running._icon == 99
    running.stop()
    assert native.destroyed_icons == []


def test_menu_handle_released_if_popup_fails(running, native, monkeypatch):
    def fail(*args):
        raise RuntimeError("popup failed")

    monkeypatch.setattr(native, "TrackPopupMenu", fail)
    with pytest.raises(RuntimeError, match="popup failed"):
        running._menu()
    assert native.destroyed_menus == [71]


def test_show_before_start_is_an_error(native):
    item = tray.WindowsTray(queue.Queue(), "not-started")
    with pytest.raises(RuntimeError, match="尚未启动"):
        item.show()
