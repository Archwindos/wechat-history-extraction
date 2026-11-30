"""Local stdio entry point for MCP clients."""
import argparse
from pathlib import Path
import sys

from wechat_exporter.llm_export import ChatSession
from wechat_exporter.llm_stdio import serve


def main():
    base = Path(sys.executable if getattr(sys, 'frozen', False) else __file__).resolve().parent
    parser = argparse.ArgumentParser(description='供 MCP 客户端读取桌面程序已连接微信账号的最新本机记录',
                                     allow_abbrev=False)
    parser.add_argument('--data-dir', type=Path, default=base / 'private-data-import', help='桌面程序的连接设置目录')
    parser.add_argument('--snapshot-only', action='store_true', help=argparse.SUPPRESS)
    sys.stderr.reconfigure(encoding='utf-8')
    args = parser.parse_args()
    if args.snapshot_only:
        parser.error('请移除 --snapshot-only 后重试。API 每次读取桌面程序已连接账号的当前本机记录。')
    sys.stdin.reconfigure(encoding='utf-8')
    sys.stdout.reconfigure(encoding='utf-8', newline='\n')
    session = ChatSession(args.data_dir, args.data_dir.resolve().parent / 'exports' / 'llm')
    serve(session, sys.stdin, sys.stdout)


if __name__ == '__main__':
    main()
