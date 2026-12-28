"""The draft carries an HTML version of its text: with plain text only, Gmail opens it
in plain-text mode and hard-wraps the lines of the sent email."""

import base64
import email
from email import policy
from email.message import EmailMessage

import pytest

from agent.mail.core import build_reply_message, text_to_html
from agent.mail.gmail_parsing import build_reply

HEADERS = {
    "from": "Mark <mark@x.com>",
    "subject": "Report",
    "message-id": "<3@x>",
    "references": "<1@x> <2@x>",
}
LONG_DRAFT = (
    "Hi Ana,\n\n" + "This sentence is part of one long paragraph. " * 8 + "\n\n"
    "[fill in: whether we carry this part]\n"
    "Año, ☃ and 😀\n  - indented\n\nCheers,\nFran"
)


def wrapped(inner):
    return f'<div dir="auto">{inner}</div>'


@pytest.mark.parametrize(
    "text, inner",
    [
        ("Hi", "Hi"),
        ("<script>alert(1)</script>", "&lt;script&gt;alert(1)&lt;/script&gt;"),
        ('<img src=x onerror="a()">', "&lt;img src=x onerror=&quot;a()&quot;&gt;"),
        ("A & B &nbsp; &lt;", "A &amp; B &amp;nbsp; &amp;lt;"),
        ("\"double\" 'single'", "&quot;double&quot; &#x27;single&#x27;"),
        ("Ana <ana@example.com>", "Ana &lt;ana@example.com&gt;"),
        ("x ]]> y <!-- z", "x ]]&gt; y &lt;!-- z"),
        ("a\r\nb\rc\nd", "a<br>\nb<br>\nc<br>\nd"),
        ("a\n\n\n\nb", "a<br>\n<br>\n<br>\n<br>\nb"),
        (" one", "&nbsp;one"),
        ("   three", "&nbsp;&nbsp; three"),
        ("a    b", "a&nbsp;&nbsp;&nbsp; b"),
        ("a b c", "a b c"),
        ("\tx", "&nbsp;&nbsp;&nbsp; x"),
        ("Año ☃ 😀", "Año ☃ 😀"),
        ("", ""),
    ],
)
def test_text_to_html(text, inner):
    assert text_to_html(text) == wrapped(inner)


def test_the_draft_is_plain_text_and_html_with_the_same_text():
    reply = build_reply_message(HEADERS, LONG_DRAFT)
    assert reply.get_content_type() == "multipart/alternative"
    plain, rich = reply.iter_parts()
    assert plain.get_content_type() == "text/plain"
    assert rich.get_content_type() == "text/html"
    assert rich.get_content_charset() == "utf-8"
    assert rich.get_content().rstrip("\n") == text_to_html(LONG_DRAFT)


@pytest.mark.parametrize(
    "text", ["Hi", LONG_DRAFT, "a\r\nb", "trailing\n\n", "<b> & ]]>"]
)
def test_the_plain_part_is_byte_for_byte_the_one_of_before(text):
    before = EmailMessage()
    before.set_content(text)
    written = email.message_from_bytes(
        build_reply_message(HEADERS, text).as_bytes(), policy=policy.default
    )
    plain = written.get_body(("plain",))
    assert plain.get_payload(decode=True) == before.get_payload(decode=True)
    for header in ("Content-Type", "Content-Transfer-Encoding"):
        assert plain[header] == before[header]


def test_the_threading_headers_do_not_change():
    raw = base64.urlsafe_b64decode(build_reply(HEADERS, LONG_DRAFT))
    written = email.message_from_bytes(raw, policy=policy.default)
    assert written["To"] == "Mark <mark@x.com>"
    assert written["Subject"] == "Re: Report"
    assert written["In-Reply-To"] == "<3@x>"
    assert written["References"] == "<1@x> <2@x> <3@x>"


def test_nothing_in_the_text_becomes_a_tag_in_the_written_message():
    text = '<script>x</script>\n<img src=x onerror="a()">\n--boundary\n</div>'
    written = email.message_from_bytes(
        build_reply_message(HEADERS, text).as_bytes(), policy=policy.default
    )
    rich = written.get_body(("html",)).get_content()
    assert "<script" not in rich and "<img" not in rich
    assert rich.count("</div>") == 1
    assert len(list(written.iter_parts())) == 2
