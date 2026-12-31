"""
Tests for reading real Gmail messages (inbox.py). No Google login, no internet, no AI.

The Gmail API hands back each email as a tree of parts, with every part's bytes in
URL-safe base64. These tests build such trees by hand, the same shape Gmail sends,
and check what text the agent would get to read.
"""

import base64
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import inbox


def part(mime_type: str, text: str, encoding: str = "utf-8", headers=None) -> dict:
    """One email part, encoded the way the Gmail API returns it."""
    data = base64.urlsafe_b64encode(text.encode(encoding)).decode()
    return {"mimeType": mime_type, "headers": headers or [], "body": {"data": data}}


def multipart(kind: str, *parts) -> dict:
    """A container part (multipart/alternative, multipart/mixed, ...). Its own body is empty."""
    return {"mimeType": f"multipart/{kind}", "body": {"size": 0}, "parts": list(parts)}


REJECTION_HTML = """<!DOCTYPE html>
<html><head><title>Your application</title>
<style>p { font-family: Arial; }</style></head>
<body>
  <p>Hi Faizaan,</p>
  <p>Thank you for applying to <b>Northwind</b> &amp; Co.<br>
     Unfortunately, we   will not be
     moving forward with your application.</p>
  <script>trackOpen("abc123")</script>
  <table><tr><td>Role</td><td>Data Analyst</td></tr><tr><td>Req</td><td>#4521</td></tr></table>
  <ul><li>Keep an eye on our careers page</li><li>Good luck!</li></ul>
</body></html>"""


class HtmlOnlyEmailTests(unittest.TestCase):
    def test_html_only_email_is_read_as_text(self):
        body = inbox._plain_text(part("text/html", REJECTION_HTML))
        self.assertIn("Unfortunately, we will not be moving forward with your application.", body)
        self.assertTrue(body.startswith("Hi Faizaan,"), body)

    def test_tags_scripts_styles_and_title_are_dropped(self):
        body = inbox._plain_text(part("text/html", REJECTION_HTML))
        for hidden in ("<", ">", "trackOpen", "font-family", "Your application"):
            self.assertNotIn(hidden, body)

    def test_entities_are_decoded(self):
        body = inbox._plain_text(part("text/html", "<p>Smith &amp; Jones&nbsp;LLP &#8211; offer</p>"))
        self.assertEqual(body, "Smith & Jones LLP \u2013 offer")

    def test_paragraphs_line_breaks_lists_and_tables_keep_their_shape(self):
        body = inbox._plain_text(part("text/html", REJECTION_HTML))
        self.assertIn("Hi Faizaan,\n\nThank you for applying to Northwind & Co.\nUnfortunately", body)
        self.assertIn("Role Data Analyst\nReq #4521", body)
        self.assertIn("Keep an eye on our careers page\nGood luck!", body)
        self.assertNotIn("\n\n\n", body)

    def test_self_closing_tags_and_a_missing_head_end_tag(self):
        self.assertEqual(inbox._plain_text(part("text/html", "Line one<br/>Line two")), "Line one\nLine two")
        self.assertEqual(inbox._plain_text(part("text/html", "<script/><p>Still here</p>")), "Still here")
        no_head_end = "<html><head><meta charset='utf-8'><body><p>Interview on Monday</p></body></html>"
        self.assertEqual(inbox._plain_text(part("text/html", no_head_end)), "Interview on Monday")

    def test_html_inside_a_multipart_tree(self):
        payload = multipart("mixed",
                            multipart("related", part("text/html", "<p>Assessment link inside</p>")),
                            {"mimeType": "application/pdf", "body": {"attachmentId": "x", "size": 900}})
        self.assertEqual(inbox._plain_text(payload), "Assessment link inside")


class PlainTextPreferenceTests(unittest.TestCase):
    def test_plain_text_part_wins_over_html(self):
        payload = multipart("alternative",
                            part("text/html", "<p>HTML copy</p>"),
                            part("text/plain", "Plain copy"))
        self.assertEqual(inbox._plain_text(payload), "Plain copy")

    def test_plain_text_is_returned_as_is(self):
        text = "Hi,\n\n  Indented line <b>not a tag</b> &amp; not an entity\n"
        self.assertEqual(inbox._plain_text(part("text/plain", text)), text)

    def test_empty_plain_part_falls_back_to_html(self):
        payload = multipart("alternative",
                            {"mimeType": "text/plain", "body": {"size": 0}},
                            part("text/html", "<p>Only real copy</p>"))
        self.assertEqual(inbox._plain_text(payload), "Only real copy")

    def test_no_text_at_all_gives_an_empty_body(self):
        payload = multipart("mixed", {"mimeType": "image/png", "body": {"attachmentId": "y", "size": 10}})
        self.assertEqual(inbox._plain_text(payload), "")


def content_type(value: str) -> list[dict]:
    return [{"name": "Content-Type", "value": value}]


class CharsetTests(unittest.TestCase):
    def test_latin1_email_is_decoded_with_its_charset(self):
        text = "Dear José, your application to Müller GmbH was received."
        payload = part("text/plain", text, "iso-8859-1", content_type("text/plain; charset=ISO-8859-1"))
        self.assertEqual(inbox._plain_text(payload), text)

    def test_windows_1252_html_with_a_quoted_charset(self):
        html = "<p>Salary: €55,000 – let’s talk</p>"
        payload = part("text/html", html, "cp1252", content_type('text/html; charset="windows-1252"'))
        self.assertEqual(inbox._plain_text(payload), "Salary: €55,000 – let’s talk")

    def test_header_name_and_parameter_order_do_not_matter(self):
        payload = part("text/plain", "Señor", "iso-8859-1",
                       [{"name": "content-type", "value": "text/plain; format=flowed; CHARSET=latin-1"}])
        self.assertEqual(inbox._plain_text(payload), "Señor")

    def test_no_charset_means_utf8(self):
        self.assertEqual(inbox._plain_text(part("text/plain", "Nguyễn ✓", headers=content_type("text/plain"))), "Nguyễn ✓")
        self.assertEqual(inbox._plain_text(part("text/plain", "Nguyễn ✓")), "Nguyễn ✓")

    def test_unknown_charset_falls_back_to_utf8_without_crashing(self):
        payload = part("text/plain", "Zoë", headers=content_type("text/plain; charset=x-made-up"))
        self.assertEqual(inbox._plain_text(payload), "Zoë")


class GmailReadTests(unittest.TestCase):
    """GmailInbox.read() end to end, with a stand-in for the Gmail API client."""

    def make_inbox(self, payload):
        message = {"id": "m1", "internalDate": "1764590400000", "payload": {
            **payload, "headers": [{"name": "From", "value": "jobs@northwind.example"},
                                   {"name": "Subject", "value": "Your application"}]}}

        class Call:                       # the object .execute() is called on
            def execute(self):
                return message

        class Messages:
            def get(self, **kwargs):
                return Call()

        class Users:
            def messages(self):
                return Messages()

        class Service:
            def users(self):
                return Users()

        gmail = inbox.GmailInbox.__new__(inbox.GmailInbox)   # skip the Google login in __init__
        gmail.service = Service()
        return gmail

    def test_read_returns_the_html_body_as_text(self):
        email = self.make_inbox(part("text/html", REJECTION_HTML)).read("m1")
        self.assertEqual(email["from"], "jobs@northwind.example")
        self.assertIn("Unfortunately, we will not be moving forward", email["body"])

    def test_read_still_cuts_long_bodies(self):
        long_html = "<p>" + "word " * 2000 + "</p>"
        email = self.make_inbox(part("text/html", long_html)).read("m1")
        self.assertEqual(len(email["body"]), inbox.MAX_BODY_CHARS)


if __name__ == "__main__":
    unittest.main()
