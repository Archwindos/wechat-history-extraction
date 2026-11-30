"""Export a stable selection of the configured account's local WeChat records."""
from collections import OrderedDict
from contextlib import contextmanager, redirect_stdout
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from .snapshot import time_window


PAGE_ROWS = 50
PAGE_CHARS = 8000
HISTORY_SIZE = 16


def date_bounds(period, start, end, now):
    if period == 'range':
        if not all(isinstance(value, str) and value.strip() for value in (start, end)):
            raise ValueError('自定义时间段需要 start 和 end。')
        start, end = start.strip(), end.strip()
    elif period in ('today', 'yesterday') and start is None and end is None:
        day = now.date() - timedelta(days=int(period == 'yesterday'))
        start = end = day.isoformat()
    else:
        raise ValueError('请选择 today、yesterday 或 range。仅 range 接受 start 和 end。')
    return start, end, time_window(start, end)


def snapshot_coverage(captured_at, since, until):
    try:
        captured = datetime.fromisoformat(captured_at).timestamp()
    except (TypeError, ValueError, OSError, OverflowError):
        return 'unknown', '本次读取时间未知，无法判断是否覆盖请求时段。'
    if captured < since:
        return 'before_range', '采集时间早于请求时段，无法用本次结果判断该时段是否有消息。'
    if captured < until:
        return 'through_capture', '结果覆盖到本次采集时本机已保存的记录。'
    return 'after_range', '本次读取时间已到请求时段末尾，结果限于本机保留的记录。'


class ChatSession:
    def __init__(self, data_dir, export_dir, *, clock=datetime.now):
        self.data_dir = Path(data_dir)
        self.export_dir = Path(export_dir).resolve()
        self.clock = clock
        # A cursor can refer only to results created by this MCP session.
        self._exports = OrderedDict()

    @contextmanager
    def _reader(self):
        if not (self.data_dir / 'settings.json').is_file():
            raise ValueError('请先在桌面导出程序中连接本机微信账号，再重新查询。')
        # The desktop reader can print progress. Stdout belongs to the MCP protocol.
        with TemporaryDirectory(dir=self.data_dir, prefix='query-') as scratch:
            with open(os.devnull, 'w', encoding='utf-8') as quiet, redirect_stdout(quiet):
                from .backend import Engine

                engine = Engine(self.data_dir, restore_previous=False)
                source, account = engine.settings.get('source_root'), engine.settings.get('account')
                if not source or not account:
                    raise ValueError('请先在桌面导出程序中选择并连接本机微信账号，再重新查询。')
                try:
                    engine.connect(source, account, snapshot_parent=Path(scratch))
                except (ValueError, RuntimeError, OSError) as error:
                    raise ValueError('读取本机微信最新记录失败。请在桌面程序检查当前账号的连接后重试。') from error
            yield engine

    def extract(self, period='today', chat=None, self_only=False, start=None, end=None):
        if type(self_only) is not bool or (chat is not None and (not isinstance(chat, str) or not chat.strip())):
            raise ValueError('self_only 需要布尔值，chat 需要完整的聊天名称或会话 ID。')
        now = self.clock()
        start, end, (since, until) = date_bounds(period, start, end, now)
        with self._reader() as reader:
            return self._export(reader, now, start, end, since, until, chat, self_only)

    def _export(self, reader, now, start, end, since, until, chat, self_only):
        if not reader.snapshot:
            raise ValueError('未读到本机微信数据，请检查桌面程序中的账号连接。')
        chats = reader.list_chats(include_unmapped=True)
        if chat is not None:
            chat = chat.strip()
            chats = ([item for item in chats if item['wxid'] == chat] or
                     [item for item in chats if item['name'] == chat])
            if not chats:
                raise ValueError('当前账号中找不到这个聊天，请提供完整备注、群名或会话 ID。')
            if len(chats) > 1:
                raise ValueError('存在同名聊天，请用会话 ID 指定：' + '、'.join(item['wxid'] for item in chats))
        me = reader.self_id() if self_only else None
        if self_only and not me:
            raise ValueError('无法确认本人身份，请核对桌面程序中已连接的微信账号。')

        captured_at = reader.settings.get('captured_at')
        coverage, note = snapshot_coverage(captured_at, since, until)
        export_id = uuid4().hex
        self.export_dir.mkdir(parents=True, exist_ok=True)
        path = self.export_dir / f'{now:%Y%m%d-%H%M%S}-{export_id}.jsonl'
        partial = path.with_suffix('.part')
        count = active_chats = 0
        stream = partial.open('x', encoding='utf-8', newline='\n')
        try:
            with stream:
                for item in sorted(chats, key=lambda item: (item['name'].casefold(), item['wxid'])):
                    previous_count = count
                    for row in reader.iter_rows(item, start, end, sender_ids=[me] if self_only else None):
                        record = reader.record(row, item)
                        data = {key: record[key] for key in ('conversation', 'conversation_id', 'time',
                                'timestamp', 'sender_name', 'is_self', 'type', 'content')}
                        data['id'] = f"{item['wxid']}/{row['_shard']}/{row['local_id']}"
                        stream.write(json.dumps(data, ensure_ascii=False) + '\n')
                        count += 1
                    active_chats += int(count > previous_count)
            partial.rename(path)
        finally:
            partial.unlink(missing_ok=True)

        self._exports[export_id] = path
        if len(self._exports) > HISTORY_SIZE:
            self._exports.popitem(last=False)
        return {'file': str(path), 'message_count': count, 'chat_count': active_chats,
                'data_source': 'local_wechat', 'read_at': captured_at,
                'start': start, 'end': end, 'self_only': self_only, 'snapshot_captured_at': captured_at,
                'coverage': coverage, 'coverage_note': note, **self._page(export_id, 0, 0)}

    def read_page(self, cursor):
        try:
            export_id, byte, char = cursor.split(':')
            offset, skip = int(byte), int(char)
            if export_id not in self._exports or min(offset, skip) < 0:
                raise ValueError
        except (ValueError, AttributeError):
            raise ValueError('无效或过期的分页标记，请使用本次会话返回的 next_cursor。') from None
        return self._page(export_id, offset, skip)

    def _page(self, export_id, offset, skip):
        rows = []
        remaining = PAGE_CHARS
        next_cursor = None
        with self._exports[export_id].open('rb') as stream:
            if offset:
                if offset > self._exports[export_id].stat().st_size:
                    raise ValueError('分页位置超出文件范围。')
                stream.seek(offset - 1)
                if stream.read(1) != b'\n':
                    raise ValueError('分页标记没有指向消息起点。')
            while len(rows) < PAGE_ROWS and remaining > 0:
                position = stream.tell()
                line = stream.readline()
                if not line:
                    break
                row = json.loads(line)
                content = row['content']
                if skip > len(content):
                    raise ValueError('分页位置超出消息范围。')
                chunk = content[skip:skip + remaining]
                end = skip + len(chunk)
                if skip or end < len(content):
                    row.update(content=chunk, content_offset=skip, content_length=len(content))
                rows.append(row)
                if end < len(content):
                    next_cursor = f'{export_id}:{position}:{end}'
                    break
                remaining -= len(chunk)
                skip = 0
            if next_cursor is None:
                position = stream.tell()
                if stream.read(1):
                    next_cursor = f'{export_id}:{position}:0'
        return {'messages': rows, 'next_cursor': next_cursor}
