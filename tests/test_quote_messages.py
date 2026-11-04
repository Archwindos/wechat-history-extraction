"""Quote rendering uses synthetic payloads only, without private chat fixtures."""
import html

import pytest

from wechat_exporter.backend import Engine  # Sets the pinned appmsg import path.
import appmsg


def quote(content, quoted_type=1, mode="escaped", title="回复正文", sender="测试昵称"):
    encoded = {
        "escaped": html.escape(content),
        "cdata": f"<![CDATA[{content}]]>",
        "direct": content,
    }[mode]
    return (f"<msg><appmsg><type>57</type><title>{html.escape(title)}</title>"
            f"<refermsg><type>{quoted_type}</type><fromusr>wxid_synthetic</fromusr>"
            f"<displayname>{html.escape(sender)}</displayname><content>{encoded}</content>"
            "</refermsg></appmsg></msg>")


@pytest.mark.parametrize("mode", ["escaped", "cdata", "direct"])
def test_quoted_voice_is_readable_without_media_credentials(mode):
    voice = ('<msg><voicemsg voicelength="8200" length="10000" '
             'aeskey="SYNTHETIC_KEY" voiceurl="SYNTHETIC_URL"/></msg>')
    data = appmsg.parse_app_message(quote(voice, 34, mode))
    assert data["quoted_content"] == "[语音 8.2秒]"
    assert data["quoted_type"] == 34
    assert data["summary"] == "回复正文 [↩ 测试昵称: [语音 8.2秒]]"
    assert "SYNTHETIC" not in data["summary"] and "<msg" not in data["summary"]


@pytest.mark.parametrize("duration,expected", [(0, "[语音]"), (2000, "[语音 2秒]"),
                                               (1, "[语音 0.001秒]"), ("bad", "[语音]")])
def test_voice_duration_is_milliseconds_and_ignores_payload_byte_length(duration, expected):
    content = f'<msg><voicemsg voicelength="{duration}" length="20000"/></msg>'
    assert appmsg.parse_app_message(quote(content, 34))["quoted_content"] == expected


@pytest.mark.parametrize("type_,content,expected", [
    (3, '<msg><img aeskey="SYNTHETIC_KEY"/></msg>', "[图片]"),
    (43, '<msg><videomsg cdnvideoaeskey="SYNTHETIC_KEY"/></msg>', "[视频]"),
    (47, '<msg><emoji cdnurl="SYNTHETIC_URL"/></msg>', "[表情]"),
    (48, '<msg><location x="1" y="2"/></msg>', "[位置]"),
    (42, '<msg username="synthetic" nickname="测试"/>', "[名片]"),
    (34, '<msg><voicemsg aeskey="SYNTHETIC_KEY"', "[语音]"),
    (49, '<msg><appmsg aeskey="SYNTHETIC_KEY"', "[分享卡片]"),
])
def test_non_text_quotes_have_safe_fallbacks(type_, content, expected):
    assert appmsg.parse_app_message(quote(content, type_))["quoted_content"] == expected


@pytest.mark.parametrize("text", [
    "第一行\n  第二行 <b>保留尖括号</b> &lt;tag&gt; &amp;",
    '<msg><voicemsg aeskey="这是用户输入的字面文本"/></msg>',
])
def test_plain_text_quotes_and_reply_keep_literal_text(text):
    title, sender = "回复 &lt;literal&gt; <b>正文</b>", "昵称 &amp;"
    data = appmsg.parse_app_message(quote(text, 1, title=title, sender=sender))
    assert data["quoted_content"] == text
    assert data["quoted_sender"] == sender
    assert data["summary"] == f"{title} [↩ {sender}: {text}]"


@pytest.mark.parametrize("subtype,title,label", [(6, "测试.pdf", "文件"),
                                                (19, "测试群的聊天记录", "聊天记录"),
                                                (40, "测试合并转发", "转发消息")])
def test_quoted_app_cards_show_type_and_title(subtype, title, label):
    content = (f"<msg><appmsg><type>{subtype}</type><title>{title}</title>"
               '<url>https://example.invalid/?media_key=SYNTHETIC_KEY</url>'
               "</appmsg></msg>")
    data = appmsg.parse_app_message(quote(content, 49))
    assert data["quoted_content"] == f"[{label}] {title}"
    assert "SYNTHETIC" not in data["summary"]


def test_nested_quotes_are_formatted_and_depth_is_bounded():
    nested = quote('<msg><voicemsg voicelength="8200" aeskey="SYNTHETIC_KEY"/></msg>', 34)
    data = appmsg.parse_app_message(quote(nested, 49))
    assert "语音 8.2秒" in data["summary"] and data["summary"].count("↩") == 2
    for _ in range(12):
        nested = quote(nested, 49)
    data = appmsg.parse_app_message(nested)
    assert "嵌套" in data["summary"]
    assert data["summary"].count("↩") <= 6
    assert "<msg" not in data["summary"] and "SYNTHETIC" not in data["summary"]


def test_missing_reference_type_can_infer_a_known_media_payload():
    data = appmsg.parse_app_message(quote('<msg><voicemsg voicelength="8200"/></msg>', 0))
    assert data["quoted_content"] == "[语音 8.2秒]"
