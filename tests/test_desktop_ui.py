"""Exercise the actual Tk widgets using synthetic data, never a local account."""
from pathlib import Path
import threading
import time
import tkinter as tk

import pytest

from wechat_exporter import desktop


class FakeEngine:
    def __init__(self, directory):
        self.data_dir = directory / "state"
        self.settings = {"account": "synthetic", "source_root": "synthetic-source"}
        self.key_available = True
        self.calls = []
        self.connected_sources = []
        self.worker_threads = []
        self.release = threading.Event()
        self.release.set()

    def accounts(self, source):
        return ["synthetic"] if str(source) == "synthetic-source" else []

    def has_key(self, source=None, account=None):
        return self.key_available and (source, account) == (self.settings.get("source_root"), self.settings.get("account"))

    def saved_key_account(self):
        return self.settings.get("account") if self.key_available else None

    def delete_key(self):
        self.calls.append(("delete", self.saved_key_account()))
        self.key_available = False
        self.settings.clear()
        return True

    def import_key(self, source, account, path, log):
        self.calls.append(("import", path))
        self.worker_threads.append(threading.get_ident())
        self.release.wait(3)
        self.key_available = True
        self.settings.update(source_root=source, account=account)
        return []

    def connect(self, source, account, log, include_media=False):
        self.calls.append(("connect", include_media))
        self.connected_sources.append((source, account))
        self.worker_threads.append(threading.get_ident())
        self.settings.update(source_root=source, account=account)
        return [{"name": "合成演示群", "wxid": "synthetic@chatroom"}]

    def export(self, chat, output, format_, start, end, latest, log, **flags):
        self.calls.append(("export", format_, start, end, latest, flags, output))
        self.release.wait(3)
        directory = Path(output)
        body_folder = "聊天正文" if format_ == "txt" else "PDF"
        body = str(directory / body_folder / f"{directory.name}.{format_}")
        return dict(path=body, paths=[body], export_directory=str(directory), count=2, forwarded_count=3,
                    forwarded_directory=str(directory / "转发消息"),
                    forwarded_missing=1, forwarded_only=flags["forwarded_only"])


class FakeTray:
    def __init__(self):
        self.shown = 0
        self.stopped = 0

    def show(self):
        self.shown += 1

    def stop(self):
        self.stopped += 1


@pytest.fixture(scope="module")
def tk_root():
    root = tk.Tk()
    root.withdraw()
    yield root
    root.destroy()


@pytest.fixture
def window(tmp_path, monkeypatch, tk_root):
    # One Tcl interpreter avoids repeated Tk init/finalize in the same process.
    root = tk.Toplevel(tk_root)
    root.withdraw()
    fake = FakeEngine(tmp_path)
    app = desktop.ExportWindow(root, engine=fake, tray=FakeTray())
    messages = []
    monkeypatch.setattr(desktop.messagebox, "showerror", lambda *args, **kwargs: messages.append(args))
    monkeypatch.setattr(desktop.messagebox, "showinfo", lambda *args, **kwargs: messages.append(args))
    app.test_messages = messages
    yield app
    fake.release.set()
    if app._closed:
        return
    if app.settings_dialog:
        app._close_settings()
    app.busy = False
    app.exit_app()


def wait_for_idle(app):
    deadline = time.monotonic() + 3
    while app.busy and time.monotonic() < deadline:
        app.root.update()
        time.sleep(.01)
    assert not app.busy


def test_settings_keep_filter_values_and_conditional_widget_states(window):
    window._open_settings()
    window.root.update()
    assert str(window.interval_boxes[0].cget("state")) == "disabled"
    assert str(window.sender_button.cget("state")) == "disabled"
    window.use_interval.set(True)
    window._toggle_interval()
    window.limit_senders.set(True)
    window._toggle_senders()
    window.include_title.set(False)
    window.start.set("2026-10-22 10:30")
    assert str(window.interval_boxes[0].cget("state")) == "normal"
    assert str(window.sender_button.cget("state")) == "normal"
    assert "限定时间、限定发言人" in window.settings_summary.get()
    window._close_settings()
    window._open_settings()
    assert window.start.get() == "2026-10-22 10:30"
    assert not window.include_title.get()


def test_forwarded_export_locks_inputs_then_exposes_output_actions(window, tmp_path, monkeypatch):
    directory = tmp_path / "合成转发"
    monkeypatch.setattr(window, "_choose_export_directory", lambda *_: directory)
    opened = []
    monkeypatch.setattr(window, "_open_path", opened.append)
    window.chat_name.set("合成演示群")
    window.format.set("PDF")
    window.forwarded_only.set(True)
    window.all_records.set(True)
    window.limit_senders.set(True)
    window.sender_ids = ["synthetic-person"]
    window.engine.release.clear()
    window.export()
    assert window.busy
    assert str(window.chat_entry.cget("state")) == "disabled"
    assert str(window.settings_button.cget("state")) == "disabled"
    assert str(window.export_button.cget("state")) == "disabled"
    window.export()  # Repeated keyboard activation cannot start another job.
    window.engine.release.set()
    wait_for_idle(window)
    export_calls = [call for call in window.engine.calls if call[0] == "export"]
    assert len(export_calls) == 1
    assert export_calls[0][1:5] == ("pdf", "", "", None)
    assert export_calls[0][5]["forwarded_only"] is True
    assert export_calls[0][5]["sender_ids"] == ["synthetic-person"]
    assert ("connect", True) in window.engine.calls
    assert str(window.chat_entry.cget("state")) == "normal"
    assert str(window.count_box.cget("state")) == "disabled"
    assert "3 份转发文件" in window.status.get()
    assert "1 份转发明细缺失或不完整" in window.status.get()
    assert "导出文件夹：合成转发" in window.status.get()
    assert str(window.open_file_button.cget("state")) == "normal"
    assert window.open_directory_button.cget("text") == "打开导出文件夹"
    window.open_file_button.invoke()
    window.open_directory_button.invoke()
    assert opened == [str(directory / "PDF" / "合成转发.pdf"), str(directory)]


def test_default_mode_and_validation_do_not_read_account(window, monkeypatch):
    assert not window.forwarded_only.get()
    assert window.export_button.cget("text") == "导出聊天记录"
    window.chat_name.set("合成演示群")
    window.count.set("0")
    window.export()
    assert window.test_messages and "应为正整数" in window.test_messages[-1][1]
    assert window.engine.calls == []
    window.count.set("20")
    window.limit_senders.set(True)
    window.export()
    assert "选择至少一位" in window.test_messages[-1][1]
    assert window.engine.calls == []


def test_worker_error_recovers_controls(window):
    def fail():
        raise RuntimeError("合成错误")
    window._begin(fail)
    wait_for_idle(window)
    assert "合成错误" in window.status.get()
    assert str(window.chat_entry.cget("state")) == "normal"
    assert str(window.export_button.cget("state")) == "normal"
    assert str(window.open_file_button.cget("state")) == "disabled"


def test_normal_txt_export_keeps_default_mode_and_recent_scope(window, tmp_path, monkeypatch):
    directory = tmp_path / "合成聊天"
    monkeypatch.setattr(window, "_choose_export_directory", lambda *_: directory)
    window.chat_name.set("合成演示群")
    window.export()
    wait_for_idle(window)
    call = next(call for call in window.engine.calls if call[0] == "export")
    assert call[1:5] == ("txt", "", "", 20)
    assert call[5]["forwarded_only"] is False
    assert call[5]["include_time"] is True and call[5]["hourly_timestamps"] is False
    assert call[5]["export_originals"] is True and call[5]["output_is_directory"] is True
    assert call[6] == directory
    assert ("connect", True) in window.engine.calls
    assert "合成聊天.txt" in window.status.get()
    assert "导出文件夹：合成聊天" in window.status.get()
    assert window.result_files.winfo_manager() == ""


@pytest.mark.parametrize("format_,body_folder", [("TXT", "聊天正文"), ("PDF", "PDF")])
def test_save_dialog_selects_parent_and_names_a_directory(window, tmp_path, monkeypatch, format_, body_folder):
    new_location = tmp_path / "另选位置"
    new_location.mkdir()
    choose_calls = []
    window.format.set(format_)

    def choose_location(**options):
        choose_calls.append(options)
        return str(new_location)

    monkeypatch.setattr(desktop.filedialog, "askdirectory", choose_location)
    monkeypatch.setattr(desktop.filedialog, "asksaveasfilename", lambda **_: pytest.fail("Opened a file chooser"))

    def interact():
        dialog = window.destination_dialog
        try:
            frame = dialog.winfo_children()[0]
            location, name = [widget for widget in frame.winfo_children() if isinstance(widget, desktop.ttk.Entry)]
            assert location.get() == str(tmp_path)
            assert name.get() == "默认包名"
            labels = [widget.cget("text") for widget in frame.winfo_children() if isinstance(widget, desktop.ttk.Label)]
            assert any(f"正文保存在“{body_folder}”子文件夹" in label and "清单放在总文件夹" in label for label in labels)
            next(widget for widget in frame.winfo_children() if isinstance(widget, desktop.ttk.Button)).invoke()
            assert Path(location.get()) == new_location
            name.delete(0, "end")
            name.insert(0, "聊天包")
            actions = frame.winfo_children()[-1]
            next(button for button in actions.winfo_children() if button.cget("text") == "导出").invoke()
        finally:
            if dialog.winfo_exists():
                dialog.destroy()

    window.root.after(20, interact)
    output = window._choose_export_directory(tmp_path, "默认包名")
    assert output == new_location / "聊天包"
    assert choose_calls[0]["mustexist"] is True
    assert window.destination_dialog is None


@pytest.mark.parametrize("format_,mode,expected_time,expected_hourly,expected_media", [
    ("TXT", "hour", True, True, False),
    ("TXT", "off", False, False, False),
    ("PDF", "hour", True, True, True),
])
def test_settings_apply_large_recent_count_time_and_originals(
        window, tmp_path, monkeypatch, format_, mode, expected_time, expected_hourly, expected_media):
    monkeypatch.setattr(window, "_choose_export_directory", lambda *_: tmp_path / "合成选项")
    window._open_settings()
    assert str(window.originals_check.cget("state")) == "normal"
    window.originals_check.invoke()
    frame = window.settings_dialog.winfo_children()[0]
    time_choices = [child for section in frame.winfo_children() for child in section.winfo_children()
                    if isinstance(child, desktop.ttk.Radiobutton)]
    next(choice for choice in time_choices if choice.cget("value") == mode).invoke()
    window._close_settings()
    window.format.set(format_)
    window._open_settings()
    assert not window.export_originals.get()
    assert str(window.originals_check.cget("state")) == ("disabled" if format_ == "PDF" else "normal")
    window._close_settings()

    window.chat_name.set("合成演示群")
    window.count.set("120000")
    window.export()
    wait_for_idle(window)
    call = next(call for call in window.engine.calls if call[0] == "export")
    assert call[4] == 120_000
    assert call[5]["include_time"] is expected_time
    assert call[5]["hourly_timestamps"] is expected_hourly
    assert call[5]["export_originals"] is expected_media
    assert ("connect", expected_media) in window.engine.calls


def test_txt_result_lists_years_and_opens_the_selected_file(window, tmp_path, monkeypatch):
    directory = tmp_path / "合成聊天"
    paths = [str(directory / "聊天正文" / f"合成聊天_{year}.txt") for year in (2025, 2026)]
    monkeypatch.setattr(window, "_choose_export_directory", lambda *_: directory)
    monkeypatch.setattr(window.engine, "export", lambda *args, **kwargs: dict(
        path=paths[0], paths=paths, export_directory=str(directory), count=5001, split_by_year=True,
        image_directory=str(directory / "图片"), video_directory=str(directory / "视频"),
        media={"images_missing": 1}, forwarded_directory=str(directory / "转发消息")))
    opened = []
    monkeypatch.setattr(window, "_open_path", opened.append)

    window.chat_name.set("合成演示群")
    window.export()
    wait_for_idle(window)

    assert "按年份保存，共 2 个文件" in window.status.get()
    assert "导出文件夹：合成聊天" in window.status.get()
    assert "1 个媒体不可读取，已在 TXT 中标明" in window.status.get()
    assert window.result_files.winfo_manager() == "grid"
    assert window.result_list.get(0, "end") == ("合成聊天_2025.txt", "合成聊天_2026.txt")
    window.open_file_button.invoke()
    window.result_list.selection_clear(0)
    window.result_list.selection_set(1)
    window.open_file_button.invoke()
    window.open_directory_button.invoke()
    assert opened == [*paths, str(directory)]

    window._show_done(dict(path=paths[1], paths=paths[1:], export_directory=str(directory), count=5001,
                           split_by_year=True))
    assert "按年份保存，共 1 个文件" in window.status.get()
    assert "合成聊天_2026.txt" in window.status.get()
    assert window.result_files.winfo_manager() == ""


def test_chat_change_invalidates_selected_senders(window):
    window.chat_name.set("合成演示群")
    window.sender_ids = ["synthetic-person"]
    window.chat_name.set("另一个合成群")
    assert window.sender_ids is None
    assert "重新选择" in window.sender_summary.get()


def test_high_dpi_layout_keeps_primary_action_visible(window):
    window.root.deiconify()
    window.root.update()
    button_bottom = window.export_button.winfo_rooty() + window.export_button.winfo_height()
    window_bottom = window.root.winfo_rooty() + window.root.winfo_height()
    assert button_bottom <= window_bottom - 10
    assert window.chat_entry.winfo_width() >= 500


def test_indicator_size_follows_tk_scaling(window):
    style = desktop.ttk.Style(window.root)
    expected = max(16, round(10 * float(window.root.tk.call("tk", "scaling"))))
    for widget_style, element in (("TCheckbutton", "Checkbutton.indicator"),
                                  ("TRadiobutton", "Radiobutton.indicator")):
        assert "indicatorsize" in style.element_options(element)
        assert int(style.lookup(widget_style, "indicatorsize")) == expected


def test_close_keeps_window_alive_and_tray_restore_keeps_values(window):
    window.close_to_tray.set(True)
    window.root.deiconify()
    window.root.update()
    window.chat_name.set("合成演示群")
    window.close()
    assert window.root.state() == "withdrawn"
    assert window.root.winfo_exists()
    assert not window._closed
    assert window.tray.shown == 1
    window.events.put(("tray_show", None))
    window.root.update()
    # Let the already scheduled Tk poll consume the native tray action.
    deadline = time.monotonic() + 1
    while window._in_tray and time.monotonic() < deadline:
        window.root.update()
        time.sleep(.01)
    assert not window._in_tray
    assert window.root.state() == "normal"
    assert window.chat_name.get() == "合成演示群"


def test_export_continues_while_hidden_and_restore_does_not_unlock_inputs(window, tmp_path, monkeypatch):
    window.close_to_tray.set(True)
    monkeypatch.setattr(window, "_choose_export_directory", lambda *_: tmp_path / "合成后台导出")
    window.chat_name.set("合成演示群")
    window.engine.release.clear()
    window.export()
    window.close()
    assert window.busy and window._in_tray
    window.events.put(("tray_show", None))
    deadline = time.monotonic() + 2
    while window._in_tray and time.monotonic() < deadline:
        window.root.update()
        time.sleep(.01)
    assert not window._in_tray
    assert window.busy
    assert str(window.export_button.cget("state")) == "disabled"
    window.close()
    window.engine.release.set()
    wait_for_idle(window)
    assert window.last_result is not None
    assert window.root.state() == "withdrawn"
    assert window.tray.stopped == 0


def test_failed_tray_registration_leaves_window_reachable(window, monkeypatch):
    window.close_to_tray.set(True)
    window.root.deiconify()
    window.root.update()
    def fail():
        raise OSError("合成托盘错误")
    monkeypatch.setattr(window.tray, "show", fail)
    window.close()
    assert window.root.state() == "normal"
    assert not window._in_tray and not window._closed
    assert "合成托盘错误" in window.test_messages[-1][1]


def test_settings_dialog_hides_and_restores_with_main_window(window):
    window.close_to_tray.set(True)
    window.root.deiconify()
    window._open_settings()
    window.start.set("2026-10-23 12:30")
    window.root.update()
    window.close()
    assert window.settings_dialog.state() == "withdrawn"
    assert window.root.grab_current() is None
    window.restore()
    window.root.update()
    assert window.settings_dialog.state() == "normal"
    assert window.root.grab_current() == window.settings_dialog
    assert window.start.get() == "2026-10-23 12:30"


def test_hidden_worker_error_is_shown_when_restored(window):
    window.close_to_tray.set(True)
    window.close()
    def fail():
        raise RuntimeError("后台合成错误")
    window._begin(fail)
    wait_for_idle(window)
    assert window.test_messages == []
    assert window.root.state() == "withdrawn"
    window.restore()
    assert "后台合成错误" in window.test_messages[-1][1]
    assert window._pending_error is None


def test_exit_cleans_up_tray_and_destroys_window(window):
    window.close_to_tray.set(True)
    window.close()
    window.exit_app()
    assert window._closed
    assert window.tray.stopped == 1
    assert not window.root.winfo_exists()
    window.exit_app()
    assert window.tray.stopped == 1


def test_busy_exit_keeps_export_running(window):
    window.close_to_tray.set(True)
    window._set_busy(True)
    window.close()
    window.exit_app()
    assert window.busy and not window._closed
    assert window.tray.stopped == 0
    assert "完成后退出" in window.test_messages[-1][1]
    window._set_busy(False)


def test_close_exits_by_default_without_a_custom_exit_shortcut(window):
    assert not window.close_to_tray.get()
    assert not window.root.bind("<Control-q>")
    window.close()
    assert window._closed
    assert not window.root.winfo_exists()
    assert window.tray.shown == 0
    assert window.tray.stopped == 1


@pytest.mark.parametrize("enabled", [True, False])
def test_background_setting_survives_restart_and_preserves_other_settings(window, tk_root, tmp_path, enabled):
    engine = desktop.Engine(tmp_path / "saved-settings")
    engine.settings = {"account": "synthetic", "source_root": "synthetic-source", "close_to_tray": not enabled}
    engine.save_settings()
    window.engine = engine
    window.close_to_tray.set(not enabled)
    window._open_settings()
    window.background_check.invoke()
    restored_engine = desktop.Engine(engine.data_dir)
    assert restored_engine.settings == {
        "account": "synthetic", "source_root": "synthetic-source", "close_to_tray": enabled}
    window._close_settings()
    root = tk.Toplevel(tk_root)
    root.withdraw()
    restored = desktop.ExportWindow(root, engine=restored_engine, tray=FakeTray())
    try:
        assert restored.close_to_tray.get() is enabled
        restored.close()
        if enabled:
            assert restored._in_tray and not restored._closed
            assert restored.tray.shown == 1
        else:
            assert restored._closed
            assert restored.tray.shown == 0
    finally:
        restored.exit_app()


def test_failed_setting_save_restores_the_previous_choice(window, monkeypatch):
    def fail():
        raise OSError("合成保存失败")
    monkeypatch.setattr(window.engine, "save_settings", fail, raising=False)
    window._open_settings()
    window.background_check.invoke()
    assert not window.close_to_tray.get()
    assert not window.engine.settings["close_to_tray"]
    assert "设置未保存" in window.test_messages[-1][0]


def test_explicit_import_happens_only_on_click_and_off_the_ui_thread(window):
    window.engine.settings.clear()
    window._update_connection_summary()
    window.connection_button.invoke()
    assert window.connection_source.get() == ""
    window.connection_source.set("synthetic-source")
    window.key_file.set("user-selected.json")
    assert window.engine.calls == []
    assert window.connect_button.cget("text") == "导入并连接"
    window.engine.release.clear()
    window.connect_button.invoke()
    assert window.busy
    window.engine.release.set()
    wait_for_idle(window)
    assert window.engine.calls == [("import", "user-selected.json")]
    assert window.engine.worker_threads[0] != threading.get_ident()
    assert window.connection_dialog is None


def test_reopen_reuses_the_import_for_the_same_account(window):
    window._open_connection()
    assert "已导入" in window.connection_hint.get()
    window.connect_button.invoke()
    wait_for_idle(window)
    assert window.engine.calls == [("connect", False)]


def test_manage_key_replace_requires_successful_validation(window, monkeypatch):
    window._open_connection()
    assert window.key_picker.cget("text") == "更换密钥…"
    window.key_file.set("replacement.json")
    assert window.connect_button.cget("text") == "验证并更换"
    window.connect_button.invoke()
    wait_for_idle(window)
    assert window.engine.calls == [("import", "replacement.json")]


def test_forget_stored_key_can_cancel_or_remove_when_source_is_missing(window, monkeypatch):
    window._open_connection()
    window.connection_source.set("missing")
    assert window.forget_key_button.winfo_manager() == "pack"
    prompts = []
    def confirm(_title, text, **kwargs):
        prompts.append(text)
        return len(prompts) == 2
    monkeypatch.setattr(desktop.messagebox, "askyesno", confirm)
    window.forget_key_button.invoke()
    assert window.engine.calls == []
    window.forget_key_button.invoke()
    assert all("synthetic" in text for text in prompts)
    assert window.engine.calls == [("delete", "synthetic")]
    assert not window._connection_ready() and not window.forget_key_button.winfo_manager()


def test_import_error_keeps_dialog_open_for_another_file(window, monkeypatch):
    def reject(*args, **kwargs):
        raise ValueError("密钥与账号不匹配")
    monkeypatch.setattr(window.engine, "import_key", reject)
    window._open_connection()
    window.key_file.set("wrong.json")
    window.connect_button.invoke()
    wait_for_idle(window)
    assert window.connection_dialog is not None
    assert "不匹配" in window.status.get()
    assert str(window.connect_button.cget("state")) == "normal"


def test_settings_can_select_another_directory_without_changing_export_options(window, monkeypatch):
    window.use_interval.set(True)
    window.timestamp_mode.set("off")
    window.include_sender.set(False)
    window.forwarded_only.set(True)
    window.close_to_tray.set(True)
    window._open_settings()
    window._open_connection()
    monkeypatch.setattr(window.engine, "accounts", lambda source: ["synthetic-other"] if source == "other-source" else [])
    window.connection_source.set("other-source")
    assert window.connection_account.get() == "synthetic-other"
    window.connect_button.invoke()
    wait_for_idle(window)
    assert window.engine.connected_sources[-1] == ("other-source", "synthetic-other")
    assert window.settings_dialog is not None
    assert window.root.grab_current() == window.settings_dialog
    assert window.use_interval.get() and window.forwarded_only.get() and window.close_to_tray.get()
    assert window.timestamp_mode.get() == "off" and not window.include_sender.get()


def test_unconfigured_export_opens_setup_without_reading_data(window):
    window.engine.settings.clear()
    window.chat_name.set("合成演示群")
    window.export()
    assert window.connection_dialog is not None
    assert window.engine.calls == []
    window._close_connection()


def test_selected_account_is_used_for_export(window):
    window._connect_chat("合成演示群")
    assert window.engine.connected_sources == [("synthetic-source", "synthetic")]


def test_connection_dialog_keeps_action_visible_and_directory_errors_recover(window, monkeypatch):
    window.root.deiconify()
    window._open_connection()
    window.root.update()
    dialog = window.connection_dialog
    assert window.connect_button.winfo_rooty() + window.connect_button.winfo_height() <= (
        dialog.winfo_rooty() + dialog.winfo_height() - 10)
    def fail(_source):
        raise OSError("合成目录不可读")
    monkeypatch.setattr(window.engine, "accounts", fail)
    window._start_connection()
    assert not window.busy
    assert "合成目录不可读" in window.test_messages[-1][1]
    assert str(window.connect_button.cget("state")) == "normal"


def test_connection_completed_in_background_restores_the_settings_dialog(window):
    window.close_to_tray.set(True)
    window.root.deiconify()
    window._open_settings()
    window._open_connection()
    window.root.update()
    window.engine.key_available = False
    window.engine.release.clear()
    window._start_connection()
    window.close()
    assert window._in_tray and window.busy
    window.engine.release.set()
    wait_for_idle(window)
    assert window.connection_dialog is None
    assert window.settings_dialog.state() == "withdrawn"
    window.restore()
    window.root.update()
    assert window.settings_dialog.state() == "normal"
    assert window.root.grab_current() == window.settings_dialog
