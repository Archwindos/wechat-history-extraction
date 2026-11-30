"""Exercise fresh local reads using synthetic, desktop-format SQLite databases."""
from datetime import datetime, time, timedelta
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys

import pytest
import zstandard

from wechat_exporter import backend
from wechat_exporter.llm_export import ChatSession


ROOT = Path(__file__).resolve().parents[1]
TODAY = datetime.combine(datetime.now().date(), time())
ME = 'wxid_sample'
PEER = 'wxid_peer'
GROUP = 'sample@chatroom'
LONG_TEXT = '长消息😀' * 3300


def make_snapshot(data_dir, *, captured_at=None):
    account = ME + '_a123'
    snapshot = Path('snapshots/test') / account / 'db_storage'
    root = data_dir / snapshot
    (root / 'message').mkdir(parents=True)
    (root / 'contact').mkdir()
    with sqlite3.connect(root / 'contact/contact.db') as con:
        con.execute('CREATE TABLE contact(username, alias, nick_name, remark, local_type)')
        con.executemany('INSERT INTO contact VALUES (?, ?, ?, ?, 3)', [
            (ME, '', '自己', ''), (PEER, '', '朋友', ''), (GROUP, '', '读书会', '')])
    for shard in range(2):
        people = [ME, PEER, GROUP] if shard == 0 else [GROUP, PEER, ME]
        with sqlite3.connect(root / f'message/message_{shard}.db') as con:
            con.execute('CREATE TABLE Name2Id(user_name TEXT)')
            con.executemany('INSERT INTO Name2Id VALUES (?)', [(person,) for person in people])
            for chat in (GROUP, PEER):
                table = 'Msg_' + hashlib.md5(chat.encode()).hexdigest()
                con.execute(f'CREATE TABLE {table}(local_id, server_id, create_time, local_type, real_sender_id, message_content)')
                for idx, (seconds, sender, text, kind) in enumerate([
                        (-1, ME, '昨天的最后一秒', 1), (0, ME, '今天我的第一句话', 1),
                        (59, PEER, LONG_TEXT if shard == 0 and chat == GROUP else '他人的回复', 1),
                        (60, ME, '系统通知', 10000)], start=1):
                    if chat == GROUP and shard == 1 and kind == 1:
                        text = zstandard.ZstdCompressor().compress((sender + ':\n' + text).encode())
                    con.execute(f'INSERT INTO {table} VALUES (?, ?, ?, ?, ?, ?)',
                                (idx, idx, int(TODAY.timestamp()) + seconds, kind, people.index(sender) + 1, text))
    settings = {'account': account, 'snapshot': str(snapshot),
                'captured_at': (captured_at or TODAY + timedelta(hours=12)).isoformat()}
    (data_dir / 'settings.json').write_text(json.dumps(settings), encoding='utf-8')
    return root


@pytest.fixture
def local_source(tmp_path, monkeypatch):
    data = tmp_path / '中文 空格' / 'private-data'
    make_snapshot(data, captured_at=TODAY - timedelta(days=7))
    current = make_snapshot(tmp_path / 'synthetic-device')
    settings_file = data / 'settings.json'
    settings = json.loads(settings_file.read_text('utf-8'))
    settings['source_root'] = str(current.parents[1])
    settings_file.write_text(json.dumps(settings), encoding='utf-8')
    return data, current


def read_jsonl(path):
    return [json.loads(line) for line in Path(path).read_text(encoding='utf-8').splitlines()]


def test_export_complete_file_and_lossless_pages(tmp_path, local_source):
    data, _ = local_source
    session = ChatSession(data, tmp_path / 'exports/llm', clock=lambda: TODAY)
    result = session.extract()
    assert (result['message_count'], result['chat_count'], result['coverage']) == (12, 2, 'through_capture')
    assert result['data_source'] == 'local_wechat'
    assert TODAY <= datetime.fromisoformat(result['read_at'])
    assert result['read_at'] == result['snapshot_captured_at']
    saved = read_jsonl(result['file'])
    assert len({row['id'] for row in saved}) == len(saved) == 12
    assert not any('昨天' in row['content'] for row in saved)
    pages = result
    combined = {}
    assert pages['next_cursor']
    while True:
        for row in pages['messages']:
            prior = combined.get(row['id'], '')
            assert row.get('content_offset', 0) == len(prior)
            combined[row['id']] = prior + row['content']
        if not pages['next_cursor']:
            break
        pages = session.read_page(pages['next_cursor'])
    assert combined == {r['id']: r['content'] for r in saved}
    assert LONG_TEXT in combined.values()
    assert not any('original_content' in row for row in saved)


def test_self_chat_minute_yesterday_and_coverage(tmp_path, local_source):
    data, _ = local_source
    session = ChatSession(data, tmp_path / 'exports/llm', clock=lambda: TODAY)
    result = session.extract(chat='读书会', self_only=True)
    assert result['message_count'] == 2
    assert all(r['is_self'] and r['type'] == '1' and r['conversation_id'] == GROUP for r in result['messages'])
    yesterday = session.extract('yesterday', self_only=True)
    assert (yesterday['coverage'], yesterday['message_count']) == ('after_range', 4)
    minute = TODAY.strftime('%Y-%m-%d 00:00')
    assert session.extract('range', PEER, start=minute, end=minute)['message_count'] == 4
    assert session.extract('range', PEER, start=TODAY.date().isoformat(), end=TODAY.date().isoformat())['message_count'] == 6
    future = (TODAY + timedelta(days=7)).date().isoformat()
    before_range = session.extract('range', start=future, end=future)
    assert (before_range['coverage'], before_range['message_count']) == ('before_range', 0)
    assert Path(before_range['file']).read_bytes() == b''
    with pytest.raises(ValueError):
        session.extract(chat='读书')
    with pytest.raises(ValueError):
        session.read_page('../../private-data/settings.json')
    no_data = tmp_path / 'absent'
    with pytest.raises(ValueError, match='桌面.*连接'):
        ChatSession(no_data, tmp_path / 'other').extract()
    assert not no_data.exists()


@pytest.fixture
def mcp_source():
    return [sys.executable, str(ROOT / 'mcp_server.py')]


def test_stdio_entrypoint_extracts_today(tmp_path, local_source, mcp_source):
    data, _ = local_source
    messages = [
        {'id': 1, 'method': 'initialize', 'params': {'protocolVersion': '2025-06-18',
            'capabilities': {}, 'clientInfo': {'name': 'qa', 'version': '1'}}},
        {'method': 'notifications/initialized'}, {'id': 2, 'method': 'tools/list'},
        {'id': 3, 'method': 'prompts/list'},
        {'id': 4, 'method': 'tools/call', 'params': {'name': 'extract_chat', 'arguments': {'period': 'today', 'self_only': True}}}]
    wire = ''.join(json.dumps({'jsonrpc': '2.0', **m})+'\n' for m in messages).encode()
    response = subprocess.run(mcp_source + ['--data-dir', str(data)], input=wire, capture_output=True,
                              timeout=60, cwd=tmp_path, check=True)
    init, tools, prompts, extracted = [json.loads(line)['result'] for line in response.stdout.splitlines()]
    assert init['protocolVersion'] == '2025-06-18'
    assert {t['name'] for t in tools['tools']} == {'extract_chat', 'read_chat_page'}
    assert {p['name'] for p in prompts['prompts']} == {'today_all', 'today_self', 'yesterday_self', 'chat_on_date'}
    result = json.loads(extracted['content'][0]['text'])
    assert result['message_count'] == len(result['messages']) == 4
    assert result['chat_count'] == 2 and all(r['content'] == '今天我的第一句话' for r in result['messages'])
    assert result['data_source'] == 'local_wechat'
    assert result['read_at'] == result['snapshot_captured_at']
    assert Path(result['file']).is_relative_to(data.parent / 'exports/llm')


def test_fresh_api_and_desktop_exports_agree_and_prior_pages_stay_fixed(tmp_path, local_source):
    data, current = local_source
    settings_file = data / 'settings.json'
    settings = json.loads(settings_file.read_text('utf-8'))
    session = ChatSession(data, tmp_path / 'exports', clock=lambda: TODAY)
    first = session.extract(chat=GROUP)
    assert first['message_count'] == 6
    cursor = first['next_cursor']
    assert cursor
    first_tail = session.read_page(cursor)
    first_file = Path(first['file'])
    first_bytes = first_file.read_bytes()

    table = 'Msg_' + hashlib.md5(GROUP.encode()).hexdigest()
    with sqlite3.connect(current / 'message/message_0.db') as con:
        con.execute(f'INSERT INTO {table} VALUES (?, ?, ?, 1, 1, ?)',
                    (100, 100, int(TODAY.timestamp()) + 90, '刚刚发送'))
    second = session.extract(chat=GROUP)
    assert second['message_count'] == 7
    assert first['file'] != second['file']
    assert session.read_page(cursor) == first_tail
    assert first_file.read_bytes() == first_bytes
    assert json.loads(settings_file.read_text('utf-8')) == settings
    assert not list(data.glob('query-*'))

    desktop = backend.Engine(data)
    chats = desktop.connect(settings['source_root'], settings['account'])
    chat = next(item for item in chats if item['wxid'] == GROUP)
    day = TODAY.date().isoformat()
    desktop_path = tmp_path / 'desktop.jsonl'
    exported = desktop.export(chat, desktop_path, 'jsonl', day, day)
    api_records = read_jsonl(second['file'])
    desktop_records = read_jsonl(Path(exported['path']))
    assert second['message_count'] == exported['count'] == len(api_records) == len(desktop_records)
    assert api_records[-1]['content'] == '刚刚发送'
    fields = ('conversation_id', 'timestamp', 'sender_name', 'is_self', 'type', 'content')
    assert [[row[key] for key in fields] for row in api_records] == [
        [row[key] for key in fields] for row in desktop_records]


def test_refresh_failure_keeps_previous_settings_and_exports(tmp_path, local_source, monkeypatch):
    data, _ = local_source
    settings_file = data / 'settings.json'
    settings_before = settings_file.read_bytes()
    session = ChatSession(data, tmp_path / 'exports', clock=lambda: TODAY)
    first = session.extract(chat=PEER)

    def unavailable(*args, **kwargs):
        raise OSError('synthetic unavailable database')
    monkeypatch.setattr(backend.Engine, 'connect', unavailable)
    with pytest.raises(ValueError, match='最新记录失败'):
        session.extract(chat=PEER)
    assert not list(data.glob('query-*'))
    assert settings_file.read_bytes() == settings_before
    assert list(session.export_dir.iterdir()) == [Path(first['file'])]


def test_legacy_flag_stops_before_creating_a_chat_session(tmp_path, monkeypatch, capsys):
    import mcp_server

    data = tmp_path / 'private-data'
    saved = make_snapshot(data)
    monkeypatch.setattr(sys, 'argv', ['mcp_server.py', '--snapshot-only', '--data-dir', str(data)])
    monkeypatch.setattr(mcp_server, 'ChatSession', lambda *_args, **_kwargs: pytest.fail('unexpected session'))
    with pytest.raises(SystemExit) as error:
        mcp_server.main()
    stdout, stderr = capsys.readouterr()
    assert error.value.code == 2
    assert not stdout
    assert '请移除 --snapshot-only' in stderr
    assert str(data) not in stderr
    assert saved.is_dir() and not list(data.glob('query-*'))
    assert not (tmp_path / 'exports').exists()


@pytest.fixture(params=['source', 'packaged'])
def mcp_cli(request):
    env = os.environ.copy()
    if request.param == 'source':
        return [sys.executable, str(ROOT / 'mcp_server.py')], env
    executable = os.environ.get('WECHAT_TEST_MCP_EXE')
    if not executable:
        pytest.skip('WECHAT_TEST_MCP_EXE is not set')
    env['PATH'] = str(Path(os.environ['SYSTEMROOT']) / 'System32')
    for name in ('PYTHONPATH', 'PYTHONHOME'):
        env.pop(name, None)
    return [str(Path(executable).resolve())], env


@pytest.mark.parametrize('legacy_flag', [False, True])
def test_cli_does_not_return_old_snapshot_when_live_source_is_unavailable(tmp_path, mcp_cli, legacy_flag):
    data = tmp_path / '中文 空格' / 'private-data'
    saved = make_snapshot(data, captured_at=TODAY - timedelta(days=7))
    settings_file = data / 'settings.json'
    settings = json.loads(settings_file.read_text('utf-8'))
    settings['source_root'] = str(tmp_path / 'unavailable-device')
    settings_file.write_text(json.dumps(settings), encoding='utf-8')
    wire = json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {
        'name': 'extract_chat', 'arguments': {'period': 'today'},
    }}).encode() + b'\n'

    command, env = mcp_cli
    args = ['--data-dir', str(data)]
    if legacy_flag:
        args.append('--snapshot-only')
    response = subprocess.run(command + args, input=wire, capture_output=True, timeout=60,
                              cwd=tmp_path, env=env)
    if legacy_flag:
        assert response.returncode == 2 and not response.stdout
        error_message = response.stderr.decode('utf-8')
        assert '请移除 --snapshot-only' in error_message
    else:
        assert response.returncode == 0 and not response.stderr
        result = json.loads(response.stdout)['result']
        assert result['isError']
        error_message = result['content'][0]['text']
        assert '最新记录失败' in error_message
    for sensitive in (str(data), str(saved), '今天我的第一句话'):
        assert sensitive not in error_message
        assert sensitive.encode('utf-8') not in response.stdout + response.stderr
    assert saved.is_dir() and not list(data.glob('query-*'))
    assert not (data.parent / 'exports').exists()


def test_client_reads_long_message_using_returned_cursor(tmp_path, local_source, mcp_source):
    data, _ = local_source

    with ThreadPoolExecutor(max_workers=1) as io_thread:
        proc = subprocess.Popen(mcp_source + ['--data-dir', str(data)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, cwd=tmp_path)
        def send(msg):
            proc.stdin.write(json.dumps({'jsonrpc': '2.0', **msg}).encode() + b'\n')
            proc.stdin.flush()
            if 'id' in msg:
                return json.loads(io_thread.submit(proc.stdout.readline).result(timeout=10))['result']
        try:
            send({'id': 0, 'method': 'initialize', 'params': {'protocolVersion': '2025-06-18',
                'capabilities': {}, 'clientInfo': {'name': 'qa', 'version': '1'}}})
            send({'method': 'notifications/initialized'})
            call = {'name': 'extract_chat', 'arguments': {'chat': '读书会', 'period': 'today'}}
            records = {}
            for page in range(1, 10):
                response = send({'id': page, 'method': 'tools/call', 'params': call})
                assert not response.get('isError')
                result = json.loads(response['content'][0]['text'])
                for item in result['messages']:
                    assert item['conversation'] == '读书会'
                    records[item['id']] = records.get(item['id'], '') + item['content']
                if result['next_cursor'] is None:
                    assert page > 1 and LONG_TEXT in records.values() and len(records) == 6
                    return
                call = {'name': 'read_chat_page', 'arguments': {'cursor': result['next_cursor']}}
            pytest.fail('分页未结束')
        finally:
            proc.stdin.close()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=3)
            proc.stdout.close()
