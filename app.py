import argparse


def main(argv=None):
    parser = argparse.ArgumentParser(description="微信聊天导出")
    parser.add_argument("--self-check", metavar="NEW_OUTPUT_DIRECTORY", help="仅用合成数据验收便携包")
    options = parser.parse_args(argv)
    if options.self_check:
        from wechat_exporter.self_check import run
        return run(options.self_check)
    from wechat_exporter.desktop import main as desktop_main
    desktop_main()
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
