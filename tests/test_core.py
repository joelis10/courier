from __future__ import annotations

import base64
import copy
import email
import hashlib
import io
import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from app.ai import _strip_thinking, clean_email_body
from app.notifications import NotificationMonitor
from app.server import ApiError, ApiHandler, _clean_ui_prefs, _outgoing_name
from app.main import (
    MIN_WINDOW_HEIGHT,
    MIN_WINDOW_WIDTH,
    SingleInstance,
    parse_decoration_layout,
    parse_window_geometry,
    resolve_window_geometry,
)
from app.gmail import (
    GMAIL_LABEL_COLORS,
    GmailClient,
    build_mime,
    build_thread_summary,
    label_color_payload,
    nearest_label_color,
    parse_thread_full,
    refresh_failure,
    safe_profile_picture,
)
from app.snippets import extract_snippets, github_snippet
from app.store import Store
from app.sync import SyncManager
from app.updater import (
    UpdateError,
    asset_matches_version,
    download_package,
    installer_command,
    release_asset,
    version_key,
)


def b64(data: str | bytes) -> str:
    if isinstance(data, str):
        data = data.encode()
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def header(name: str, value: str) -> dict:
    return {"name": name, "value": value}


def part(mime: str, data: str, *, filename: str = "", headers=None, part_id="1", attachment_id=""):
    body = {"size": len(data)}
    if attachment_id:
        body["attachmentId"] = attachment_id
    else:
        body["data"] = b64(data)
    return {
        "partId": part_id,
        "mimeType": mime,
        "filename": filename,
        "headers": headers or [],
        "body": body,
    }


def make_thread():
    plain = "Hi Joel,\n\nCan you review the launch checklist today?\n\nThanks,\nPriya"
    html = '<div>Hi Joel,<p>Can you review the launch checklist today?</p><p>Thanks,<br>Priya</p><div class="gmail_signature">Priya Raman<br>+1 415 555 0138</div></div>'
    attachment = part(
        "application/pdf",
        "pdf bytes",
        filename="checklist.pdf",
        headers=[header("Content-Disposition", 'attachment; filename="checklist.pdf"')],
        part_id="3",
        attachment_id="att-1",
    )
    inline = part(
        "image/png",
        "png bytes",
        filename="logo.png",
        headers=[
            header("Content-ID", "<logo1>"),
            header("Content-Disposition", "inline; filename=logo.png"),
        ],
        part_id="4",
    )
    msg1 = {
        "id": "m1",
        "threadId": "t1",
        "internalDate": "1730000000000",
        "labelIds": ["INBOX", "UNREAD", "Label_work"],
        "snippet": "Hi Joel, Can you review the launch checklist today?",
        "payload": {
            "mimeType": "multipart/mixed",
            "headers": [
                header("Subject", "Q3 launch checklist"),
                header("From", "Priya Raman <priya@example.com>"),
                header("To", "Joel <joel@example.com>"),
                header("Cc", "Ana <ana@example.com>"),
                header("Message-ID", "<m1@example.com>"),
                header("References", "<root@example.com>"),
            ],
            "parts": [
                {
                    "partId": "0",
                    "mimeType": "multipart/alternative",
                    "filename": "",
                    "headers": [],
                    "body": {"size": 0},
                    "parts": [
                        part("text/plain", plain, part_id="0.0"),
                        part("text/html", html, part_id="0.1"),
                    ],
                },
                attachment,
                inline,
            ],
        },
    }
    msg2 = {
        "id": "m2",
        "threadId": "t1",
        "internalDate": "1730003600000",
        "labelIds": ["SENT", "STARRED"],
        "snippet": "Following up on the checklist.",
        "payload": {
            "mimeType": "text/html",
            "headers": [
                header("Subject", "Re: Q3 launch checklist"),
                header("From", "Joel <joel@example.com>"),
                header("To", "Priya Raman <priya@example.com>"),
            ],
            "body": {"data": b64("<p>Following up on the checklist.</p>")},
        },
    }
    return {"id": "t1", "messages": [msg1, msg2]}


class GmailParsingTests(unittest.TestCase):
    def test_thread_summary(self):
        summary = build_thread_summary("acct", "joel@example.com", make_thread())
        self.assertEqual(summary["subject"], "Re: Q3 launch checklist")
        self.assertEqual(summary["message_count"], 2)
        self.assertTrue(summary["unread"])
        self.assertTrue(summary["starred"])
        self.assertTrue(summary["has_attachment"])
        self.assertEqual(summary["sender_email"], "priya@example.com")
        self.assertEqual(summary["last_from_email"], "joel@example.com")
        self.assertIn("INBOX", summary["labels"])
        self.assertIn("SENT", summary["labels"])

    def test_draft_thread_displays_recipient(self):
        thread = make_thread()
        thread["messages"][1]["labelIds"] = ["DRAFT"]
        summary = build_thread_summary("acct", "joel@example.com", thread)
        self.assertEqual(summary["sender_email"], "priya@example.com")
        self.assertIn("DRAFT", summary["labels"])

    def test_full_thread_bodies_and_attachments(self):
        messages = parse_thread_full("acct", make_thread())
        self.assertEqual(len(messages), 2)
        first = messages[0]
        self.assertIn("Can you review", first["body_html"])
        self.assertIn("gmail_signature", first["body_html"])
        self.assertEqual(first["from_email"], "priya@example.com")
        self.assertEqual(first["to"][0]["email"], "joel@example.com")
        self.assertEqual(first["cc"][0]["email"], "ana@example.com")
        self.assertEqual(first["message_id"], "<m1@example.com>")
        self.assertEqual(len(first["attachments"]), 2)
        attachment = first["attachments"][0]
        self.assertEqual(attachment["filename"], "checklist.pdf")
        self.assertEqual(attachment["attachment_id"], "att-1")
        self.assertFalse(attachment["inline"])
        inline = first["attachments"][1]
        self.assertEqual(inline["content_id"], "logo1")
        self.assertTrue(inline["inline"])
        self.assertEqual(inline["data"], b64("png bytes"))

    def test_plain_body_fallback(self):
        payload = {
            "mimeType": "text/plain",
            "headers": [
                header("Subject", "Plain"),
                header("From", "Ana <ana@example.com>"),
                header("To", "Joel <joel@example.com>"),
            ],
            "body": {"data": b64("One line\n\nSecond paragraph")},
        }
        msg = {
            "id": "p1",
            "threadId": "pt",
            "internalDate": "1730000000000",
            "labelIds": ["INBOX"],
            "snippet": "One line",
            "payload": payload,
        }
        parsed = parse_thread_full("acct", {"id": "pt", "messages": [msg]})[0]
        self.assertIn("<p>One line</p>", parsed["body_html"])
        self.assertIn("Second paragraph", parsed["body_html"])

    def test_only_known_refresh_errors_require_reauthorisation(self):
        needs, message = refresh_failure(
            {"error": "invalid_grant", "error_description": "Token has been expired or revoked."},
            400,
        )
        self.assertTrue(needs)
        self.assertEqual(message, "Token has been expired or revoked.")

        needs, message = refresh_failure(
            {"error": "invalid_client", "error_description": "Unauthorized"},
            401,
        )
        self.assertTrue(needs)
        self.assertEqual(message, "Unauthorized")

        needs, message = refresh_failure({}, 503)
        self.assertFalse(needs)
        self.assertEqual(message, "Google returned HTTP 503")

        needs, message = refresh_failure({"error": "invalid_request"}, 400)
        self.assertFalse(needs)
        self.assertEqual(message, "invalid_request")

    def test_label_colors_map_to_the_gmail_palette(self):
        self.assertEqual(nearest_label_color("#4a86e8"), "#4a86e8")
        self.assertEqual(nearest_label_color("#4A86E8"), "#4a86e8")
        self.assertIsNone(nearest_label_color("not a colour"))
        payload = label_color_payload("#123456")
        self.assertIsNotNone(payload)
        self.assertIn(payload["backgroundColor"], GMAIL_LABEL_COLORS)
        self.assertIn(payload["textColor"], {"#000000", "#ffffff"})
        self.assertIsNone(label_color_payload("nope"))


class GmailLabelTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "labels.db")
        self.client = GmailClient(self.store)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_label_create_and_patch_payloads(self):
        color = {
            "backgroundColor": "#16a766",
            "textColor": "#ffffff",
        }
        with mock.patch.object(
            GmailClient, "api", return_value={"id": "Label_1"}
        ) as request:
            self.client.create_label("a1", "News", color)
        request.assert_called_once_with(
            "a1",
            "POST",
            "labels",
            payload={
                "name": "News",
                "labelListVisibility": "labelShow",
                "messageListVisibility": "show",
                "color": color,
            },
        )
        with mock.patch.object(
            GmailClient, "api", return_value={"id": "Label/1"}
        ) as request:
            self.client.patch_label(
                "a1", "Label/1", name="News renamed", color=color
            )
        request.assert_called_once_with(
            "a1",
            "PATCH",
            "labels/Label%2F1",
            payload={"name": "News renamed", "color": color},
        )


class MimeTests(unittest.TestCase):
    def test_build_mime_with_inline_image(self):
        raw = build_mime(
            account_email="joel@example.com",
            from_name="Joel",
            to=[{"name": "Priya", "email": "priya@example.com"}],
            cc=[],
            bcc=[],
            subject="Photo",
            text="See attached.",
            html='<p>See this <img src="cid:img1"></p>',
            attachments=[
                {
                    "filename": "photo.png",
                    "mime": "image/png",
                    "data": base64.b64encode(b"png bytes").decode(),
                    "inline": True,
                    "content_id": "img1",
                }
            ],
        )
        message = email.message_from_bytes(raw)
        self.assertEqual(message.get_content_type(), "multipart/mixed")
        images = [
            part
            for part in message.walk()
            if part.get_content_type() == "image/png"
        ]
        self.assertEqual(len(images), 1)
        self.assertEqual(images[0]["Content-ID"], "<img1>")
        self.assertIn("inline", (images[0]["Content-Disposition"] or "").lower())

    def test_build_mime_with_attachment(self):
        raw = build_mime(
            account_email="joel@example.com",
            from_name="Joel",
            to=[{"name": "Priya", "email": "priya@example.com"}],
            cc=[],
            bcc=[],
            subject="Re: Q3 launch checklist",
            text="Hello\n\nReply text.",
            html="<p>Hello</p><p>Reply text.</p>",
            attachments=[
                {
                    "filename": "notes.txt",
                    "mime": "text/plain",
                    "data": base64.b64encode(b"attachment content").decode(),
                }
            ],
            in_reply_to="<m1@example.com>",
            references="<root@example.com> <m1@example.com>",
        )
        message = email.message_from_bytes(raw)
        self.assertEqual(message["Subject"], "Re: Q3 launch checklist")
        self.assertEqual(message["In-Reply-To"], "<m1@example.com>")
        self.assertIn("<m1@example.com>", message["References"])
        self.assertEqual(message["To"], "Priya <priya@example.com>")
        self.assertTrue(message.is_multipart())
        text_parts = [
            part for part in message.walk() if part.get_content_type() == "text/plain"
        ]
        self.assertTrue(text_parts)
        attachment = [
            part
            for part in message.walk()
            if part.get_filename() == "notes.txt"
        ][0]
        self.assertEqual(attachment.get_payload(decode=True), b"attachment content")


class FakeGmail:
    def __init__(self, thread):
        self.thread = thread

    def profile(self, account_id):
        return {"historyId": "100", "emailAddress": "joel@example.com"}

    def list_thread_ids(
        self, account_id, *, label=None, query=None, max_results=100, page_token=None
    ):
        if label in (None, "INBOX"):
            return {"threads": [{"id": self.thread["id"]}]}
        return {"threads": []}

    def labels(self, account_id):
        return [
            {
                "id": "Label_work",
                "name": "Work",
                "type": "user",
                "color": {"backgroundColor": "#3E6FA8"},
            },
            {"id": "INBOX", "name": "Inbox", "type": "system"},
        ]

    def get_thread(self, account_id, thread_id, fmt="metadata"):
        return self.thread


class PagingGmail(FakeGmail):
    def __init__(self, thread):
        super().__init__(thread)
        self.pages = {
            None: {
                "threads": [{"id": "t1"}, {"id": "t2"}],
                "nextPageToken": "page-2",
            },
            "page-2": {"threads": [{"id": "t3"}]},
        }

    def list_thread_ids(
        self, account_id, *, label=None, query=None, max_results=100, page_token=None
    ):
        if label in (None, "INBOX"):
            return self.pages.get(page_token, {"threads": []})
        return {"threads": []}

    def get_thread(self, account_id, thread_id, fmt="metadata"):
        thread = copy.deepcopy(self.thread)
        thread["id"] = thread_id
        for message in thread.get("messages", []):
            message["threadId"] = thread_id
        return thread


class SyncTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "sync.db")
        self.store.add_account(
            account_id="a1",
            email="joel@example.com",
            name="Joel",
            color="#3E6FA8",
            access_token="x",
            refresh_token="y",
            token_expiry=0,
            scope="s",
        )

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_fetch_older_pages_through_gmail(self):
        manager = SyncManager(self.store, PagingGmail(make_thread()))
        first = manager.fetch_older("inbox")
        self.assertEqual(first["fetched"], 2)
        self.assertTrue(first["has_more"])
        second = manager.fetch_older("inbox")
        self.assertEqual(second["fetched"], 1)
        self.assertFalse(second["has_more"])
        third = manager.fetch_older("inbox")
        self.assertEqual(third["fetched"], 0)
        self.assertFalse(third["has_more"])
        ids = {thread["id"] for thread in self.store.list_threads(folder="inbox")}
        self.assertEqual(ids, {"t1", "t2", "t3"})

    def test_full_sync_then_lazy_thread(self):
        manager = SyncManager(self.store, FakeGmail(make_thread()))
        manager._sync_account("a1")
        threads = self.store.list_threads(folder="inbox")
        self.assertEqual(len(threads), 1)
        self.assertEqual(threads[0]["id"], "t1")
        self.assertEqual(threads[0]["message_count"], 2)
        self.assertTrue(threads[0]["unread"])
        account = self.store.get_account("a1")
        self.assertEqual(account["history_id"], "100")
        self.assertGreater(account["last_sync"], 0)
        self.assertGreater(manager.status()["revision"], 0)
        self.assertEqual(self.store.get_messages("a1", "t1"), [])
        labels = {row["name"] for row in self.store.labels()}
        self.assertEqual(labels, {"Work"})
        self.assertEqual(self.store.label_summary()[0]["total"], 1)
        entry = manager.full_thread("a1", "t1")
        self.assertEqual(len(entry["messages"]), 2)
        self.assertIn("Can you review", entry["messages"][0]["body_html"])
        self.assertIsNotNone(manager.cached_thread("a1", "t1"))


class SearchPagingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "search.db")
        self.store.add_account(
            account_id="a1",
            email="joel@example.com",
            name="Joel",
            color="#3E6FA8",
            access_token="x",
            refresh_token="y",
            token_expiry=0,
            scope="s",
        )
        self.gmail = PagingGmail(make_thread())
        self.sync = SyncManager(self.store, self.gmail)
        self.app = SimpleNamespace(
            store=self.store,
            gmail=self.gmail,
            sync=self.sync,
            log=lambda message: None,
        )

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_search_pages_through_gmail_and_returns_tokens(self):
        handler = object.__new__(ApiHandler)
        handler.server = SimpleNamespace(app=self.app)
        sent = []
        handler._send_json = sent.append
        handler._search({"q": "launch"})
        first = sent[-1]
        self.assertEqual(
            {thread["id"] for thread in first["threads"]}, {"t1", "t2"}
        )
        self.assertEqual(first["page_tokens"], {"a1": "page-2"})
        self.assertTrue(first["has_more"])
        handler._search(
            {
                "q": "launch",
                "page_tokens": first["page_tokens"],
            }
        )
        second = sent[-1]
        self.assertEqual(
            [thread["id"] for thread in second["threads"]], ["t3"]
        )
        self.assertEqual(second["page_tokens"], {})
        self.assertFalse(second["has_more"])


class MigrationTests(unittest.TestCase):
    def test_username_column_is_added_to_an_old_database(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "old.db"
            conn = sqlite3.connect(path)
            conn.executescript(
                """
                CREATE TABLE accounts (
                    id TEXT PRIMARY KEY,
                    email TEXT NOT NULL UNIQUE,
                    name TEXT,
                    color TEXT NOT NULL,
                    access_token TEXT,
                    refresh_token TEXT,
                    token_expiry INTEGER DEFAULT 0,
                    scope TEXT,
                    history_id TEXT,
                    last_sync INTEGER DEFAULT 0,
                    needs_reauth INTEGER DEFAULT 0,
                    created_at INTEGER NOT NULL
                );
                INSERT INTO accounts(id,email,name,color,created_at)
                VALUES('old','old@example.com','Old','#3E6FA8',1);
                CREATE TABLE labels (
                    account_id TEXT NOT NULL,
                    id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    color TEXT,
                    PRIMARY KEY (account_id, id)
                );
                INSERT INTO labels(account_id,id,name,color)
                VALUES('old','Label_old','Old label','#4A86E8');
                """
            )
            conn.commit()
            conn.close()
            store = Store(path)
            try:
                row = store.get_account("old")
                self.assertIsNotNone(row)
                self.assertIn("username", row.keys())
                self.assertIsNone(row["username"])
                self.assertIn("default_view_id", row.keys())
                self.assertIsNone(row["default_view_id"])
                self.assertIn("signature_enabled", row.keys())
                self.assertIn("signature_html", row.keys())
                self.assertIn("label_order_manual", row.keys())
                self.assertEqual(row["label_order_manual"], 0)
                label = store.get_label("old", "Label_old")
                self.assertIsNotNone(label)
                self.assertIn("icon", label.keys())
                self.assertIn("local_color", label.keys())
                self.assertIn("position", label.keys())
                self.assertIsNone(label["icon"])
                self.assertIsNone(label["local_color"])
                self.assertEqual(label["position"], 0)
                self.assertEqual(store.views(), [])
            finally:
                store.close()


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "test.db")
        self.store.add_account(
            account_id="a1",
            email="joel@example.com",
            name="Joel",
            color="#3E6FA8",
            access_token="x",
            refresh_token="y",
            token_expiry=0,
            scope="s",
        )
        indexes = [
            ("inbox", ["INBOX", "UNREAD"], 1),
            ("starred", ["STARRED"], 0),
            ("archive", [], 0),
            ("sent", ["SENT"], 0),
            ("spam", ["SPAM", "UNREAD"], 1),
            ("trash", ["TRASH"], 0),
        ]
        for name, labels, unread in indexes:
            self.store.upsert_thread(
                {
                    "account_id": "a1",
                    "id": name,
                    "subject": name,
                    "snippet": "",
                    "last_date": 1000,
                    "message_count": 1,
                    "labels": labels,
                    "unread": bool(unread),
                    "starred": "STARRED" in labels,
                    "has_attachment": False,
                    "participants": [],
                    "sender_name": "Joel",
                    "sender_email": "joel@example.com",
                }
            )

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_folders_and_counts(self):
        self.assertEqual(
            [t["id"] for t in self.store.list_threads(folder="inbox")], ["inbox"]
        )
        archive_ids = [t["id"] for t in self.store.list_threads(folder="archive")]
        self.assertIn("archive", archive_ids)
        self.assertIn("starred", archive_ids)
        counts = self.store.counts()
        self.assertEqual(counts["total"]["inbox"]["total"], 1)
        self.assertEqual(counts["total"]["inbox"]["unread"], 1)
        self.assertEqual(counts["total"]["spam"]["unread"], 1)
        self.assertGreaterEqual(counts["total"]["archive"]["total"], 1)

    def test_search_includes_cached_message_bodies(self):
        self.store.upsert_thread(
            {
                "account_id": "a1",
                "id": "body-match",
                "subject": "Weekly update",
                "snippet": "Nothing obvious here",
                "last_date": 2000,
                "message_count": 1,
                "labels": ["INBOX"],
                "unread": False,
                "starred": False,
                "has_attachment": False,
                "participants": [],
                "sender_name": "Joel",
                "sender_email": "joel@example.com",
            }
        )
        self.store.upsert_message(
            {
                "account_id": "a1",
                "id": "m-body",
                "thread_id": "body-match",
                "subject": "Weekly update",
                "from_name": "Joel",
                "from_email": "joel@example.com",
                "to": [],
                "cc": [],
                "bcc": [],
                "date": 2000,
                "snippet": "Nothing obvious here",
                "body_html": "<p>Nothing obvious here</p>",
                "body_text": "Nothing obvious here. Unique cached body phrase.",
                "message_id": "<m-body@example.com>",
                "refs": "",
                "in_reply_to": "",
                "labels": ["INBOX"],
                "attachments": [],
                "body_loaded": True,
            }
        )
        matches = self.store.list_threads(
            folder="all", query="unique cached body phrase"
        )
        self.assertEqual([thread["id"] for thread in matches], ["body-match"])

    def test_account_avatar_url_persists(self):
        self.store.update_account(
            "a1", avatar_url="https://example.com/avatar.gif"
        )
        account = self.store.get_account("a1")
        self.assertEqual(account["avatar_url"], "https://example.com/avatar.gif")

    def test_archived_reply_is_in_archive(self):
        self.store.upsert_thread(
            {
                "account_id": "a1",
                "id": "sent-reply",
                "subject": "Re: archived reply",
                "snippet": "",
                "last_date": 1200,
                "message_count": 2,
                "labels": ["SENT", "CATEGORY_PERSONAL"],
                "unread": False,
                "starred": False,
                "has_attachment": False,
                "participants": [],
                "sender_name": "Ana",
                "sender_email": "ana@example.com",
            }
        )
        archive_ids = [
            thread["id"]
            for thread in self.store.list_threads(folder="archive")
        ]
        self.assertIn("sent-reply", archive_ids)
        self.assertNotIn("sent", archive_ids)

    def test_custom_views_filter_and_persist(self):
        self.store.upsert_thread(
            {
                "account_id": "a1",
                "id": "work",
                "subject": "Weekly report",
                "snippet": "Numbers",
                "last_date": 5000,
                "message_count": 1,
                "labels": ["INBOX", "Label_work"],
                "unread": True,
                "starred": False,
                "has_attachment": False,
                "participants": [
                    {"name": "Ana Ruiz", "email": "ana@example.com"}
                ],
                "sender_name": "Ana Ruiz",
                "sender_email": "ana@example.com",
            }
        )
        self.store.upsert_thread(
            {
                "account_id": "a1",
                "id": "draft-reply",
                "subject": "Weekly report draft",
                "snippet": "",
                "last_date": 4800,
                "message_count": 2,
                "labels": ["INBOX", "DRAFT"],
                "unread": False,
                "starred": False,
                "has_attachment": False,
                "participants": [
                    {"name": "Ana Ruiz", "email": "ana@example.com"}
                ],
                "sender_name": "Ana Ruiz",
                "sender_email": "ana@example.com",
            }
        )
        self.store.upsert_thread(
            {
                "account_id": "a1",
                "id": "draft-only",
                "subject": "Draft only",
                "snippet": "",
                "last_date": 4700,
                "message_count": 1,
                "labels": ["DRAFT"],
                "unread": False,
                "starred": False,
                "has_attachment": False,
                "participants": [],
                "sender_name": "Joel",
                "sender_email": "joel@example.com",
            }
        )
        self.store.upsert_thread(
            {
                "account_id": "a1",
                "id": "support",
                "subject": "Weekly support digest",
                "snippet": "",
                "last_date": 4500,
                "message_count": 1,
                "labels": ["INBOX", "Label_support"],
                "unread": True,
                "starred": False,
                "has_attachment": False,
                "participants": [
                    {
                        "name": "Support",
                        "email": "support@example.com",
                    }
                ],
                "sender_name": "Support",
                "sender_email": "support@example.com",
            }
        )
        self.store.upsert_thread(
            {
                "account_id": "a1",
                "id": "sent-only",
                "subject": "Sent note",
                "snippet": "Outgoing",
                "last_date": 4900,
                "message_count": 1,
                "labels": ["SENT"],
                "unread": False,
                "starred": False,
                "has_attachment": False,
                "participants": [
                    {"name": "Ana Ruiz", "email": "ana@example.com"}
                ],
                "sender_name": "Ana Ruiz",
                "sender_email": "ana@example.com",
            }
        )
        self.store.upsert_thread(
            {
                "account_id": "a1",
                "id": "archived-reply",
                "subject": "Archived thread",
                "snippet": "Reply",
                "last_date": 4600,
                "message_count": 2,
                "labels": ["SENT"],
                "unread": False,
                "starred": False,
                "has_attachment": False,
                "participants": [
                    {"name": "Ana Ruiz", "email": "ana@example.com"}
                ],
                "sender_name": "Ana Ruiz",
                "sender_email": "ana@example.com",
            }
        )
        view = self.store.save_view(
            "a1",
            "Weekly work",
            {
                "include_labels": ["INBOX"],
                "exclude_labels": [],
                "include_senders": [],
                "exclude_senders": ["support@"],
                "include_subject": "weekly",
                "exclude_subject": "",
            },
        )
        threads, total = self.store.list_threads_for_view(view)
        self.assertEqual(
            [thread["id"] for thread in threads], ["work", "draft-reply"]
        )
        self.assertEqual(total, 2)
        work_only = self.store.save_view(
            "a1",
            "Work only",
            {
                "include_labels": ["INBOX", "Label_work"],
                "exclude_labels": [],
                "include_senders": [],
                "exclude_senders": [],
                "include_subject": "",
                "exclude_subject": "",
            },
        )
        threads, _ = self.store.list_threads_for_view(work_only)
        self.assertEqual([thread["id"] for thread in threads], ["work"])
        no_work = self.store.save_view(
            "a1",
            "No work",
            {
                "include_labels": ["INBOX"],
                "exclude_labels": ["Label_work"],
                "include_senders": [],
                "exclude_senders": [],
                "include_subject": "",
                "exclude_subject": "",
            },
        )
        threads, _ = self.store.list_threads_for_view(no_work)
        ids = [thread["id"] for thread in threads]
        self.assertNotIn("work", ids)
        self.assertIn("draft-reply", ids)
        self.assertNotIn("draft-only", ids)
        focused = self.store.save_view(
            "a1",
            "Focused",
            {
                "include_labels": [],
                "exclude_labels": ["Label_support"],
                "include_senders": [],
                "exclude_senders": [],
                "include_subject": "",
                "exclude_subject": "",
            },
        )
        threads, _ = self.store.list_threads_for_view(focused)
        ids = [thread["id"] for thread in threads]
        self.assertNotIn("sent-only", ids)
        self.assertIn("archived-reply", ids)
        self.assertEqual(ids[:3], ["work", "draft-reply", "archived-reply"])
        with_sent = self.store.save_view(
            "a1",
            "With sent",
            {
                "include_labels": [],
                "exclude_labels": ["Label_support"],
                "include_senders": [],
                "exclude_senders": [],
                "include_subject": "",
                "exclude_subject": "",
                "include_sent": True,
            },
        )
        threads, _ = self.store.list_threads_for_view(with_sent)
        self.assertIn("sent-only", [thread["id"] for thread in threads])
        self.store.delete_view(focused["id"])
        self.store.delete_view(with_sent["id"])
        self.assertEqual(len(self.store.views(account_id="a1")), 3)
        self.assertIn(
            "draft-reply",
            [thread["id"] for thread in self.store.list_threads(folder="inbox")],
        )
        self.store.update_account("a1", default_view_id=view["id"])
        self.assertEqual(
            self.store.get_account("a1")["default_view_id"], view["id"]
        )
        self.store.delete_view(view["id"])
        self.assertIsNone(
            self.store.get_account("a1")["default_view_id"]
        )
        self.assertEqual(len(self.store.views(account_id="a1")), 2)

    def test_account_outgoing_name(self):
        self.store.update_account("a1", name="Joel Smith")
        self.assertEqual(self.store.get_account("a1")["name"], "Joel Smith")
        self.store.update_account("a1", name=None)
        self.assertIsNone(self.store.get_account("a1")["name"])

    def test_drafts_folder_and_counts(self):
        self.store.upsert_thread(
            {
                "account_id": "a1",
                "id": "draft",
                "subject": "Draft subject",
                "snippet": "Draft body",
                "last_date": 4000,
                "message_count": 1,
                "labels": ["DRAFT"],
                "unread": False,
                "starred": False,
                "has_attachment": False,
                "participants": [],
                "sender_name": "Ana",
                "sender_email": "ana@example.com",
            }
        )
        self.assertEqual(
            [thread["id"] for thread in self.store.list_threads(folder="drafts")],
            ["draft"],
        )
        counts = self.store.counts()
        self.assertEqual(counts["total"]["drafts"]["total"], 1)
        self.assertEqual(
            counts["accounts"]["a1"]["folders"]["drafts"]["total"], 1
        )

    def test_contact_suggestions_rank_and_exclude_account(self):
        self.store.upsert_thread(
            {
                "account_id": "a1",
                "id": "inbox",
                "subject": "inbox",
                "snippet": "",
                "last_date": 3000,
                "message_count": 1,
                "labels": ["INBOX"],
                "participants": [
                    {"name": "Ana Ruiz", "email": "ana@example.com"},
                    {"name": "Joel", "email": "joel@example.com"},
                ],
                "sender_name": "Ana Ruiz",
                "sender_email": "ana@example.com",
            }
        )
        self.store.upsert_thread(
            {
                "account_id": "a1",
                "id": "sent",
                "subject": "sent",
                "snippet": "",
                "last_date": 2000,
                "message_count": 1,
                "labels": ["SENT"],
                "participants": [
                    {"name": "Ana Ruiz", "email": "ana@example.com"},
                    {"name": "ana", "email": "ana@example.com"},
                    {"name": "Ben Okafor", "email": "ben@example.com"},
                ],
                "sender_name": "Ana Ruiz",
                "sender_email": "ana@example.com",
            }
        )
        results = self.store.contact_suggestions("", account_id="a1")
        self.assertEqual(
            [contact["email"] for contact in results],
            ["ana@example.com", "ben@example.com"],
        )
        self.assertEqual(results[0]["name"], "Ana Ruiz")
        self.assertEqual(
            self.store.contact_suggestions("ben", account_id="a1"),
            [{"name": "Ben Okafor", "email": "ben@example.com"}],
        )
        self.assertEqual(self.store.contact_suggestions("joel", account_id="a1"), [])

    def test_update_thread_labels_changes_folders(self):
        self.store.update_thread(
            "a1", "inbox", labels=["ARCHIVE", "STARRED"], unread=0, starred=1
        )
        self.assertEqual(self.store.list_threads(folder="inbox"), [])
        archive_ids = [t["id"] for t in self.store.list_threads(folder="archive")]
        self.assertIn("inbox", archive_ids)

    def test_drafts_round_trip(self):
        self.store.save_draft(
            "a1",
            "inbox",
            "reply",
            {
                "to": "ana@example.com",
                "subject": "Re: test",
                "html": "<p>Draft</p>",
                "attachments": [],
            },
        )
        drafts = self.store.thread_drafts("a1", "inbox")
        self.assertEqual(len(drafts), 1)
        self.assertEqual(drafts[0]["kind"], "reply")
        self.assertIn("Draft", drafts[0]["payload"]["html"])
        self.store.delete_draft("a1", "inbox", "reply")
        self.assertEqual(self.store.thread_drafts("a1", "inbox"), [])

    def test_marking_thread_unread_updates_cached_messages(self):
        self.store.upsert_message(
            {
                "account_id": "a1",
                "id": "m1",
                "thread_id": "inbox",
                "labels": ["INBOX"],
                "body_loaded": True,
            }
        )
        self.store.set_messages_unread("a1", "inbox", True)
        message = self.store.get_message("a1", "m1")
        self.assertIn("UNREAD", message["labels"])
        self.store.set_messages_unread("a1", "inbox", False)
        message = self.store.get_message("a1", "m1")
        self.assertNotIn("UNREAD", message["labels"])

    def test_settings_round_trip(self):
        self.store.set_setting("ai_model", "test-model")
        self.assertEqual(self.store.get_setting("ai_model"), "test-model")
        self.store.set_setting("ai_model", None)
        self.assertIsNone(self.store.get_setting("ai_model"))

    def test_account_metadata_can_be_customised(self):
        self.store.update_account("a1", username="Studio", color="#A26232")
        account = self.store.get_account("a1")
        self.assertEqual(account["username"], "Studio")
        self.assertEqual(account["color"], "#A26232")

    def test_user_labels_merge_across_accounts(self):
        self.store.add_account(
            account_id="a2",
            email="joel.work@example.com",
            name="Joel Work",
            color="#5E7F45",
            access_token="x",
            refresh_token="y",
            token_expiry=0,
            scope="s",
        )
        for account_id in ("a1", "a2"):
            self.store.replace_labels(
                account_id,
                [
                    {
                        "id": "Label_work",
                        "name": "Work",
                        "type": "user",
                        "color": {"backgroundColor": "#3E6FA8"},
                    },
                    {
                        "id": "Label_read",
                        "name": "Reading",
                        "type": "user",
                        "color": None,
                    },
                ],
            )
        self.store.update_thread("a1", "inbox", labels=["INBOX", "UNREAD", "Label_work"])
        self.store.update_thread("a1", "spam", labels=["SPAM", "UNREAD", "Label_work"])
        self.store.upsert_thread(
            {
                "account_id": "a2",
                "id": "other",
                "subject": "Other work",
                "snippet": "",
                "last_date": 2000,
                "message_count": 1,
                "labels": ["INBOX", "Label_work"],
                "unread": False,
                "starred": False,
                "has_attachment": False,
                "participants": [],
                "sender_name": "Ana",
                "sender_email": "ana@example.com",
            }
        )
        summary = {item["name"]: item for item in self.store.label_summary()}
        self.assertEqual(summary["Work"]["total"], 2)
        self.assertEqual(summary["Work"]["unread"], 1)
        self.assertEqual(
            summary["Work"]["accounts"],
            {
                "a1": {
                    "total": 1,
                    "unread": 1,
                    "color": "#3E6FA8",
                    "icon": "",
                },
                "a2": {
                    "total": 1,
                    "unread": 0,
                    "color": "#3E6FA8",
                    "icon": "",
                },
            },
        )
        self.assertEqual(summary["Reading"]["total"], 0)
        self.assertEqual(
            summary["Reading"]["accounts"],
            {
                "a1": {
                    "total": 0,
                    "unread": 0,
                    "color": None,
                    "icon": "",
                },
                "a2": {
                    "total": 0,
                    "unread": 0,
                    "color": None,
                    "icon": "",
                },
            },
        )
        merged = self.store.list_threads_for_label("Work")
        self.assertEqual({thread["account_id"] for thread in merged}, {"a1", "a2"})
        self.assertEqual(
            [thread["id"] for thread in self.store.list_threads_for_label("Work", limit=1)],
            ["other"],
        )
        self.assertEqual(
            [thread["id"] for thread in self.store.list_threads_for_label("Work", limit=1, offset=1)],
            ["inbox"],
        )

    def test_threads_can_be_paged(self):
        first = self.store.list_threads(folder="archive", limit=1, offset=0)
        second = self.store.list_threads(folder="archive", limit=1, offset=1)
        self.assertEqual(len(first), 1)
        self.assertEqual(len(second), 1)
        self.assertNotEqual(first[0]["id"], second[0]["id"])

    def test_account_signature_round_trip(self):
        self.store.update_account(
            "a1",
            signature_enabled=1,
            signature_html="<p>Joel<br>Courier</p>",
        )
        account = self.store.get_account("a1")
        self.assertEqual(account["signature_enabled"], 1)
        self.assertEqual(account["signature_html"], "<p>Joel<br>Courier</p>")
        self.store.update_account(
            "a1", signature_enabled=0, signature_html=""
        )
        account = self.store.get_account("a1")
        self.assertEqual(account["signature_enabled"], 0)
        self.assertEqual(account["signature_html"], "")

    def test_label_icons_and_local_colours_survive_sync(self):
        self.store.replace_labels(
            "a1",
            [
                {
                    "id": "Label_one",
                    "name": "One",
                    "type": "user",
                    "color": {"backgroundColor": "#4A86E8"},
                }
            ],
        )
        self.store.upsert_label(
            "a1",
            "Label_one",
            name="One",
            color="#4A86E8",
            icon="star",
            local_color="#123456",
        )
        summary = self.store.label_summary()
        self.assertEqual(summary[0]["color"], "#123456")
        self.assertEqual(summary[0]["icon"], "star")
        self.assertEqual(
            self.store.labels()[0]["local_color"], "#123456"
        )
        # A Gmail label refresh preserves local display choices.
        self.store.replace_labels(
            "a1",
            [
                {
                    "id": "Label_one",
                    "name": "One renamed",
                    "type": "user",
                    "color": {"backgroundColor": "#16A766"},
                },
                {
                    "id": "Label_two",
                    "name": "Two",
                    "type": "user",
                    "color": {"backgroundColor": "#FB4C2F"},
                },
            ],
        )
        rows = {row["id"]: row for row in self.store.labels()}
        self.assertEqual(rows["Label_one"]["name"], "One renamed")
        self.assertEqual(rows["Label_one"]["color"], "#16A766")
        self.assertEqual(rows["Label_one"]["icon"], "star")
        self.assertEqual(rows["Label_one"]["local_color"], "#123456")
        self.assertIsNone(rows["Label_two"]["icon"])
        self.assertIsNone(rows["Label_two"]["local_color"])

    def test_thread_action_applies_gmail_label(self):
        self.store.replace_labels(
            "a1",
            [
                {
                    "id": "Label_work",
                    "name": "Work",
                    "type": "user",
                    "color": {"backgroundColor": "#4A86E8"},
                }
            ],
        )
        calls = []
        sent = []

        class FakeGmail:
            def modify_thread(
                self, account_id, thread_id, *, add=None, remove=None
            ):
                calls.append((account_id, thread_id, add, remove))
                return {}

        handler = object.__new__(ApiHandler)
        handler.server = SimpleNamespace(
            app=SimpleNamespace(
                store=self.store,
                gmail=FakeGmail(),
                state=lambda: {"ok": True},
            )
        )
        handler._send_json = sent.append
        payload = {
            "account": "a1",
            "id": "inbox",
            "action": "label",
            "label_id": "Label_work",
        }
        handler._thread_action(payload)
        self.assertEqual(
            calls, [("a1", "inbox", ["Label_work"], None)]
        )
        self.assertIn("Label_work", self.store.thread_labels("a1", "inbox"))
        self.assertIn("Label_work", sent[0]["thread"]["labels"])
        # Re-applying an existing label does not call Gmail again.
        handler._thread_action(payload)
        self.assertEqual(len(calls), 1)
        # Removing the label calls Gmail with remove and updates local labels.
        handler._thread_action({**payload, "remove": True})
        self.assertEqual(
            calls[-1], ("a1", "inbox", None, ["Label_work"])
        )
        self.assertNotIn(
            "Label_work", self.store.thread_labels("a1", "inbox")
        )
        handler._thread_action({**payload, "remove": True})
        self.assertEqual(len(calls), 2)

    def test_manual_label_order_persists_and_resets(self):
        self.store.replace_labels(
            "a1",
            [
                {
                    "id": "Label_z",
                    "name": "Zebra",
                    "type": "user",
                    "color": {"backgroundColor": "#4A86E8"},
                },
                {
                    "id": "Label_a",
                    "name": "Alpha",
                    "type": "user",
                    "color": {"backgroundColor": "#16A766"},
                },
            ],
        )
        self.assertEqual(self.store.get_account("a1")["label_order_manual"], 0)
        self.assertTrue(
            self.store.set_label_order("a1", ["Label_z", "Label_a"])
        )
        summary = {item["name"].lower(): item for item in self.store.label_summary()}
        self.assertEqual(summary["zebra"]["positions"], {"a1": 1})
        self.assertEqual(summary["alpha"]["positions"], {"a1": 2})
        self.assertEqual(self.store.get_account("a1")["label_order_manual"], 1)

        # A Gmail refresh keeps saved positions and appends new labels.
        self.store.replace_labels(
            "a1",
            [
                {
                    "id": "Label_z",
                    "name": "Zebra",
                    "type": "user",
                    "color": {"backgroundColor": "#4A86E8"},
                },
                {
                    "id": "Label_a",
                    "name": "Alpha",
                    "type": "user",
                    "color": {"backgroundColor": "#16A766"},
                },
                {
                    "id": "Label_m",
                    "name": "Middle",
                    "type": "user",
                    "color": None,
                },
            ],
        )
        rows = {row["id"]: row for row in self.store.labels()}
        self.assertEqual(rows["Label_z"]["position"], 1)
        self.assertEqual(rows["Label_a"]["position"], 2)
        self.assertEqual(rows["Label_m"]["position"], 3)
        self.assertFalse(
            self.store.set_label_order("a1", ["Label_a", "Label_z", "Label_m"])
        )
        self.store.upsert_label(
            "a1", "Label_n", name="New", color=None, icon="star"
        )
        rows = {row["id"]: row for row in self.store.labels()}
        self.assertEqual(rows["Label_a"]["position"], 1)
        self.assertEqual(rows["Label_z"]["position"], 2)
        self.assertEqual(rows["Label_n"]["position"], 4)

        self.store.reset_label_order("a1")
        self.assertEqual(self.store.get_account("a1")["label_order_manual"], 0)
        self.assertTrue(
            all(row["position"] == 0 for row in self.store.labels())
        )
        self.assertEqual(
            {item["name"].lower() for item in self.store.label_summary()},
            {"zebra", "alpha", "middle", "new"},
        )

    def test_refresh_intervals(self):
        manager = SyncManager(self.store, FakeGmail(make_thread()))
        self.assertEqual(manager._refresh_interval(), 10)
        self.store.set_setting("refresh_mode", "balanced")
        self.assertEqual(manager._refresh_interval(), 60)
        self.store.set_setting("refresh_mode", "manual")
        self.assertEqual(manager._refresh_interval(), 0)

    def test_accounts_needing_reauthorisation_are_not_synced(self):
        manager = SyncManager(self.store, FakeGmail(make_thread()))
        self.store.update_account("a1", needs_reauth=1)
        manager._run_all(None)
        self.assertEqual(manager.status()["errors"], {})
        self.assertEqual(self.store.get_account("a1")["last_sync"], 0)
        self.assertGreater(manager.status()["last_finished"], 0)


class FakeNotification:
    def __init__(self, title, body):
        self.title = title
        self.body = body
        self.actions = []
        self.closed = []
        self.shown = False

    def set_app_name(self, _name):
        pass

    def set_hint(self, _name, _value):
        pass

    def add_action(self, action, label, callback, target):
        self.actions.append((action, label, callback, target))

    def connect(self, signal, callback):
        if signal == "closed":
            self.closed.append(callback)

    def show(self):
        self.shown = True

    def emit_closed(self):
        for callback in self.closed:
            callback(self)


class FakeNotify:
    created = []

    class Notification:
        @staticmethod
        def new(title, body, _icon):
            note = FakeNotification(title, body)
            FakeNotify.created.append(note)
            return note


class FakeGLib:
    @staticmethod
    def idle_add(callback):
        return callback()


class FakeNotifyApp:
    def __init__(self):
        self.logs = []

    def log(self, message):
        self.logs.append(message)


class FakeNotifyStore:
    def accounts(self):
        return []

    def get_account(self, _account_id):
        return None

    def get_setting(self, key):
        if key == "ui_prefs":
            return '{"notifySound":"none"}'
        return None


class AIBodyCleanTests(unittest.TestCase):
    def test_html_quote_and_signature_containers_are_removed(self):
        message = {
            "body_text": "",
            "body_html": (
                "<div>Please review the budget.</div>"
                '<div class="gmail_quote">On Tuesday Jane wrote:'
                "<blockquote>Old quoted text</blockquote></div>"
                '<div class="gmail_signature">Jane Doe<br>'
                "jane@example.com</div>"
            ),
        }
        self.assertEqual(
            clean_email_body(message), "Please review the budget."
        )

    def test_text_quote_markers_are_removed(self):
        message = {
            "body_text": (
                "Please review the budget.\n\n"
                "On Tue, Jan 2, 2024, Jane <jane@example.com> wrote:\n"
                "> Old quoted text"
            )
        }
        self.assertEqual(
            clean_email_body(message), "Please review the budget."
        )

    def test_angle_quoted_text_is_removed(self):
        message = {"body_text": "See the note.\n\n> Old quoted text"}
        self.assertEqual(clean_email_body(message), "See the note.")

    def test_outlook_quote_block_is_removed(self):
        message = {
            "body_text": (
                "Here is the update.\n\nFrom: Jane Doe\nSent: Tuesday\n"
                "To: Joel\nSubject: Re: update\n\nOld text"
            )
        }
        self.assertEqual(clean_email_body(message), "Here is the update.")

    def test_signature_separator_and_closer_are_removed(self):
        message = {
            "body_text": (
                "The launch is Friday.\n\nThanks,\nJane Doe\n"
                "Acme Inc\njane@example.com\n555-0100"
            )
        }
        self.assertEqual(
            clean_email_body(message), "The launch is Friday."
        )
        self.assertEqual(
            clean_email_body({"body_text": "Body text here.\n\n--\nJane"}),
            "Body text here.",
        )

    def test_short_email_with_a_closer_is_not_gutted(self):
        self.assertEqual(
            clean_email_body({"body_text": "Thanks,\nJane"}),
            "Thanks,\nJane",
        )

    def test_thinking_blocks_and_tags_are_removed(self):
        self.assertEqual(
            _strip_thinking("<think>hidden reasoning</think>John needs a reset."),
            "John needs a reset.",
        )
        self.assertEqual(
            _strip_thinking("John needs a reset.</think>"),
            "John needs a reset.",
        )
        self.assertEqual(
            _strip_thinking("hidden reasoning</think>John needs a reset."),
            "John needs a reset.",
        )
        self.assertEqual(_strip_thinking("<thinking>still thinking"), "")


class SnippetTests(unittest.TestCase):
    @staticmethod
    def github_message(name, date, text, html=""):
        return {
            "id": f"m-{date}",
            "from_name": name,
            "from_email": "notifications@github.com",
            "date": date,
            "body_text": text,
            "body_html": html,
        }

    def test_github_pull_request_activity_and_merge(self):
        thread = {
            "subject": (
                "Re: [mrzen/martin-randall] MRA-939 Increase TTL for "
                "ComCast. Add Claude SKILL. (PR #112)"
            )
        }
        deployment_table = (
            "<table><thead><tr><th>Project</th><th>Deployment</th>"
            "<th>Actions</th><th>Updated</th></tr></thead><tbody><tr>"
            "<td><a href='https://vercel.com/x'>martin-randall-booking-app</a></td>"
            "<td><img alt='Ready'><a href='https://vercel.com/y'>Ready</a></td>"
            "<td><a href='https://vercel.com/z'>Preview</a></td>"
            "<td>Dec 14</td></tr></tbody></table>"
        )
        messages = [
            self.github_message(
                "tomhood87",
                1000,
                "@tomhood87 requested your review on: mrzen/martin-randall#112 "
                "MRA-939 Increase TTL for ComCast. Add Claude SKILL..\n\n"
                "-- \nReply to this email directly or view it on GitHub",
            ),
            self.github_message(
                "vercel[bot]",
                2000,
                "@vercel[bot] left a comment (mrzen/martin-randall#112)\n"
                "[vc]: #marker\nThe latest updates on your projects.\n\n"
                "-- \nReply to this email directly",
                deployment_table,
            ),
            self.github_message(
                "tomhood87",
                3000,
                "@tomhood87 pushed 2 commits.\n\n"
                "83c4da0702857b37edd1cd07dad4cc6c7172ea05  "
                "MRA-921 Resolve auth overlay issue.\n"
                "160039de7d81eeb3666eb0875565f0531577a593  "
                "MRA-921 Incremental.\n\n-- \nView it on GitHub",
            ),
            self.github_message(
                "tomhood87",
                4000,
                "Merged #112 into master.\n\n-- \nReply to this email directly",
            ),
        ]
        snippets = extract_snippets(thread, messages)
        self.assertEqual(len(snippets), 1)
        snippet = snippets[0]
        self.assertEqual(snippet["id"], "github")
        self.assertEqual(snippet["kind"], "pull_request")
        self.assertEqual(snippet["repo"], "mrzen/martin-randall")
        self.assertEqual(snippet["number"], 112)
        self.assertEqual(
            snippet["title"],
            "MRA-939 Increase TTL for ComCast. Add Claude SKILL.",
        )
        self.assertEqual(
            snippet["url"],
            "https://github.com/mrzen/martin-randall/pull/112",
        )
        self.assertEqual(snippet["status"], "Merged")
        self.assertEqual(snippet["tone"], "merged")
        self.assertEqual(
            [activity["kind"] for activity in snippet["activities"]],
            ["review_requested", "deployment", "pushed", "merged"],
        )
        self.assertEqual(
            snippet["activities"][0]["action"], "requested your review"
        )
        self.assertEqual(
            snippet["activities"][1]["deployments"],
            [{"project": "martin-randall-booking-app", "status": "Ready"}],
        )
        self.assertEqual(
            snippet["activities"][2]["commits"],
            [
                {
                    "sha": "83c4da0",
                    "title": "MRA-921 Resolve auth overlay issue.",
                },
                {"sha": "160039d", "title": "MRA-921 Incremental."},
            ],
        )
        self.assertEqual(snippet["activities"][3]["action"], "merged #112 into master")

    def test_github_comments_approval_and_excerpt(self):
        thread = {
            "subject": (
                "Re: [mrzen/discover-adventure-web] Cache buster and admin "
                "tool improvements (PR #17)"
            )
        }
        messages = [
            self.github_message(
                "vercel[bot]",
                1000,
                "@vercel[bot] left a comment (mrzen/discover-adventure-web#17)\n"
                "The latest updates on your projects.",
                "<table><tr><td>discover-adventure-web</td>"
                "<td>Ready</td></tr></table>",
            ),
            self.github_message(
                "tomhood87",
                2000,
                "@tomhood87 commented on this pull request.\n\n"
                "Have added a few notes to review. Could maybe get the LLM "
                "to check.\n\n> +import \"server-only\";\n"
                "> +const x = 1;\n\nThis and cacheBusterApiAccess are the "
                "same function.\n\n-- \nReply to this email directly",
            ),
            self.github_message(
                "tomhood87",
                3000,
                "@tomhood87 pushed 1 commit.\n\n"
                "c720f632068ee984f212f2db70c3d9bb426edc33  "
                "Merge branch 'master' into feature/cache-buster\n\n"
                "-- \nView it on GitHub",
            ),
            self.github_message(
                "tomhood87",
                4000,
                "@tomhood87 commented on this pull request.\n\n"
                "> +export const requireAdminPageAccess = async (\n\n"
                "Fair point, I hadn't thought about the redirect giving away "
                "the path. Happy to keep the 404.\n\n"
                "-- \nReply to this email directly",
            ),
            self.github_message(
                "tomhood87",
                5000,
                "@tomhood87 approved this pull request.\n\n"
                "This is looking a good and have tested the FE tooling.\n\n"
                "-- \nReply to this email directly",
            ),
        ]
        snippet = github_snippet(thread, messages)
        self.assertIsNotNone(snippet)
        self.assertEqual(snippet["status"], "Approved")
        self.assertEqual(snippet["tone"], "approved")
        self.assertEqual(
            [activity["kind"] for activity in snippet["activities"]],
            ["deployment", "commented", "pushed", "commented", "approved"],
        )
        self.assertEqual(
            snippet["activities"][1]["note"],
            "Have added a few notes to review. Could maybe get the LLM to check.",
        )
        self.assertEqual(
            snippet["activities"][3]["note"],
            "Fair point, I hadn't thought about the redirect giving away the "
            "path. Happy to keep the 404.",
        )
        self.assertEqual(
            snippet["activities"][4]["note"],
            "This is looking a good and have tested the FE tooling.",
        )

    def test_github_issue_and_non_github_threads(self):
        thread = {"subject": "[mrzen/app] Fix login redirect (Issue #5)"}
        messages = [
            self.github_message(
                "ana", 1000, "@ana commented on this issue.\n\nStill happening."
            ),
            self.github_message(
                "ana", 2000, "Closed #5 as completed.\n\n-- \nReply"
            ),
        ]
        snippet = github_snippet(thread, messages)
        self.assertIsNotNone(snippet)
        self.assertEqual(snippet["kind"], "issue")
        self.assertEqual(snippet["url"], "https://github.com/mrzen/app/issues/5")
        self.assertEqual(snippet["status"], "Closed")
        self.assertEqual(snippet["tone"], "closed")
        self.assertIsNone(
            github_snippet(
                {"subject": "[mrzen/app] Release v1.2.3"}, messages
            )
        )
        self.assertIsNone(
            github_snippet(
                thread,
                [
                    {
                        **messages[0],
                        "from_email": "friend@example.com",
                    }
                ],
            )
        )
        self.assertEqual(extract_snippets(thread, []), [])


class UIPrefsTests(unittest.TestCase):
    def test_ai_and_google_setup_are_off_by_default(self):
        prefs = _clean_ui_prefs({})
        self.assertFalse(prefs["aiEnabled"])
        self.assertFalse(prefs["googleSetupSeen"])
        self.assertFalse(prefs["updateAuto"])
        self.assertEqual(prefs["updateInterval"], 5)
        self.assertTrue(_clean_ui_prefs({"updateAuto": True})["updateAuto"])
        self.assertEqual(
            _clean_ui_prefs({"updateInterval": 8})["updateInterval"], 8
        )
        self.assertEqual(
            _clean_ui_prefs({"updateInterval": 3})["updateInterval"], 5
        )

    def test_ai_and_google_setup_booleans_are_preserved(self):
        prefs = _clean_ui_prefs(
            {"aiEnabled": True, "googleSetupSeen": True}
        )
        self.assertTrue(prefs["aiEnabled"])
        self.assertTrue(prefs["googleSetupSeen"])

    def test_forwarded_order_defaults_and_validates(self):
        self.assertEqual(_clean_ui_prefs({})["forwardedOrder"], "latest-first")
        self.assertEqual(
            _clean_ui_prefs({"forwardedOrder": "latest-last"})[
                "forwardedOrder"
            ],
            "latest-last",
        )
        self.assertEqual(
            _clean_ui_prefs({"forwardedOrder": "newest"})[
                "forwardedOrder"
            ],
            "latest-first",
        )

    def test_emoji_skin_tone_defaults_and_validates(self):
        self.assertEqual(_clean_ui_prefs({})["emojiSkinTone"], "default")
        for tone in (
            "default",
            "light",
            "medium-light",
            "medium",
            "medium-dark",
            "dark",
        ):
            self.assertEqual(
                _clean_ui_prefs({"emojiSkinTone": tone})["emojiSkinTone"],
                tone,
            )
        self.assertEqual(
            _clean_ui_prefs({"emojiSkinTone": "purple"})["emojiSkinTone"],
            "default",
        )

    def test_native_title_bar_preference_default_and_validation(self):
        prefs = _clean_ui_prefs({})
        self.assertFalse(prefs["nativeTitleBar"])
        self.assertTrue(
            _clean_ui_prefs({"nativeTitleBar": True})["nativeTitleBar"]
        )
        self.assertFalse(
            _clean_ui_prefs({"nativeTitleBar": "yes"})["nativeTitleBar"]
        )

    def test_snippet_preferences_default_and_validate(self):
        self.assertEqual(_clean_ui_prefs({})["snippets"], {"github": True})
        self.assertFalse(_clean_ui_prefs({})["snippetsCollapsed"])
        self.assertTrue(
            _clean_ui_prefs({"snippetsCollapsed": True})["snippetsCollapsed"]
        )
        self.assertFalse(
            _clean_ui_prefs({"snippetsCollapsed": "yes"})[
                "snippetsCollapsed"
            ]
        )
        self.assertEqual(
            _clean_ui_prefs({"snippets": {"github": False}})["snippets"],
            {"github": False},
        )
        self.assertEqual(
            _clean_ui_prefs(
                {"snippets": {"github": "no", "unknown": False}}
            )["snippets"],
            {"github": True},
        )


class UpdateTests(unittest.TestCase):
    class FakeDownload:
        def __init__(self, payload):
            self.payload = io.BytesIO(payload)
            self.headers = {"Content-Length": str(len(payload))}

        def read(self, size=-1):
            return self.payload.read(size)

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    def download_asset(self, payload, digest=None):
        return {
            "name": "courier_1.2.1-1_all.deb",
            "size": len(payload),
            "sha256": digest or hashlib.sha256(payload).hexdigest(),
            "url": (
                "https://github.com/joelis10/courier/releases/download/"
                "v1.2.1/courier_1.2.1-1_all.deb"
            ),
        }

    def release(self, *, digest=True):
        asset = {
            "name": "courier_1.2.1-1_all.deb",
            "size": 900_000,
            "browser_download_url": (
                "https://github.com/joelis10/courier/releases/download/"
                "v1.2.1/courier_1.2.1-1_all.deb"
            ),
        }
        if digest:
            asset["digest"] = "sha256:" + "a" * 64
        return {"tag_name": "v1.2.1", "assets": [asset]}

    def test_release_asset_requires_a_checksummed_debian_package(self):
        asset = release_asset(self.release())
        self.assertEqual(asset["name"], "courier_1.2.1-1_all.deb")
        self.assertEqual(asset["sha256"], "a" * 64)
        with self.assertRaises(UpdateError):
            release_asset(self.release(digest=False))

    def test_asset_name_matches_the_exact_release_version(self):
        self.assertTrue(
            asset_matches_version("courier_1.2.1-1_all.deb", "1.2.1")
        )
        self.assertTrue(
            asset_matches_version("courier_1.2.1_all.deb", "1.2.1")
        )
        self.assertFalse(
            asset_matches_version("courier_1.2.10-1_all.deb", "1.2.1")
        )

    def test_version_key_compares_release_versions(self):
        self.assertGreater(version_key("1.2.1"), version_key("1.2.0"))
        self.assertGreater(version_key("1.2.0-2"), version_key("1.2.0-1"))
        self.assertEqual(version_key("v1.2.1"), (1, 2, 1))

    def test_download_package_verifies_the_published_digest(self):
        payload = b"fake debian package bytes"
        with tempfile.TemporaryDirectory() as temp:
            destination = Path(temp) / "courier.deb"
            with mock.patch(
                "app.updater.urllib.request.urlopen",
                return_value=self.FakeDownload(payload),
            ):
                result = download_package(
                    self.download_asset(payload), destination
                )
            self.assertEqual(destination.read_bytes(), payload)
            self.assertEqual(result["size"], len(payload))
            self.assertEqual(
                result["sha256"], hashlib.sha256(payload).hexdigest()
            )

    def test_download_package_rejects_a_mismatched_digest(self):
        payload = b"fake debian package bytes"
        with tempfile.TemporaryDirectory() as temp:
            destination = Path(temp) / "courier.deb"
            with mock.patch(
                "app.updater.urllib.request.urlopen",
                return_value=self.FakeDownload(payload),
            ):
                with self.assertRaises(UpdateError):
                    download_package(
                        self.download_asset(payload, "0" * 64), destination
                    )
            self.assertFalse(destination.exists())
            self.assertFalse(destination.with_name("courier.deb.part").exists())

    def test_installer_command_uses_pkexec_without_a_shell(self):
        package = Path("/home/joel/.local/share/courier/updates/courier.deb")
        tools = {
            "apt-get": "/usr/bin/apt-get",
            "pkexec": "/usr/bin/pkexec",
            "env": "/usr/bin/env",
        }
        command, method = installer_command(
            package, which=tools.get, euid=1000
        )
        self.assertEqual(method, "pkexec")
        self.assertEqual(command[:5], [
            "/usr/bin/pkexec",
            "/usr/bin/env",
            "DEBIAN_FRONTEND=noninteractive",
            "APT_LISTCHANGES_FRONTEND=none",
            "/usr/bin/apt-get",
        ])
        self.assertEqual(command[-1], str(package))
        self.assertIn("--no-install-recommends", command)

    def test_installer_command_falls_back_to_the_desktop_installer(self):
        package = Path("/home/joel/courier.deb")
        command, method = installer_command(
            package,
            which={"xdg-open": "/usr/bin/xdg-open"}.get,
            euid=1000,
        )
        self.assertEqual(method, "installer")
        self.assertEqual(command, ["/usr/bin/xdg-open", str(package)])


class OutgoingNameTests(unittest.TestCase):
    def test_profile_name_from_id_token(self):
        payload = base64.urlsafe_b64encode(
            b'{"name":"Joel Smith"}'
        ).decode("ascii").rstrip("=")
        self.assertEqual(
            GmailClient.profile_name({"id_token": f"e30.{payload}.sig"}),
            "Joel Smith",
        )

    def test_profile_claims_include_safe_avatar_url(self):
        payload = base64.urlsafe_b64encode(
            b'{"name":"Joel Smith","picture":"https://lh3.googleusercontent.com/a/test=s96-c"}'
        ).decode("ascii").rstrip("=")
        claims = GmailClient.profile_claims(
            {"id_token": f"e30.{payload}.sig"}
        )
        self.assertEqual(claims["name"], "Joel Smith")
        self.assertEqual(
            claims["picture"], "https://lh3.googleusercontent.com/a/test=s96-c"
        )
        self.assertEqual(safe_profile_picture("javascript:alert(1)"), "")
        self.assertEqual(
            safe_profile_picture("https://example.com/avatar.apng"),
            "https://example.com/avatar.apng",
        )

    def test_outgoing_name_does_not_use_badge_username(self):
        self.assertEqual(
            _outgoing_name(
                {
                    "email": "joel@example.com",
                    "name": "Joel Smith",
                    "username": "joelnod64",
                }
            ),
            "Joel Smith",
        )
        self.assertEqual(
            _outgoing_name(
                {
                    "email": "joel@example.com",
                    "name": "joel",
                    "username": "Joel Smith",
                }
            ),
            "joel",
        )
        self.assertEqual(
            _outgoing_name(
                {
                    "email": "joel@example.com",
                    "name": "",
                    "username": "",
                }
            ),
            "joel",
        )


class FakeNotifySync:
    def __init__(self):
        self.syncing = False
        self.last_finished = 1

    def status(self):
        return {
            "syncing": self.syncing,
            "last_finished": self.last_finished,
        }


class FakeNotifyTickStore:
    def __init__(self, threads):
        self.threads = threads

    def list_threads(self, folder="all", limit=100):
        return self.threads[:limit]

    def get_account(self, account_id):
        if account_id == "acc-1":
            return {"email": "joel@example.com", "username": "Joel"}
        return None

    def accounts(self):
        return [{"id": "acc-1"}]

    def get_setting(self, key):
        if key == "ui_prefs":
            return '{"notifyEnabled":true,"notifySound":"none"}'
        return None


class NotificationTests(unittest.TestCase):
    def setUp(self):
        FakeNotify.created = []
        self.app = FakeNotifyApp()
        self.app.store = FakeNotifyStore()
        self.opened = []
        self.monitor = NotificationMonitor(
            self.app,
            Path("/nonexistent/courier.svg"),
            on_open=lambda account_id, thread_id: self.opened.append(
                (account_id, thread_id)
            ),
        )
        self.monitor.notify = FakeNotify
        self.monitor.GLib = FakeGLib
        self.prefs = {"notifySound": "system"}

    def test_default_action_opens_the_thread(self):
        self.monitor._send_notification(
            "Ana", "Budget", self.prefs, ("acc-1", "thread-1")
        )
        note = FakeNotify.created[-1]
        self.assertTrue(note.shown)
        self.assertEqual(note.actions[0][0], "default")
        self.assertEqual(note.actions[0][3], ("acc-1", "thread-1"))

        action, _label, callback, target = note.actions[0]
        callback(note, action, target)
        self.assertEqual(self.opened, [("acc-1", "thread-1")])
        self.assertIn(note, self.monitor.active)

        note.emit_closed()
        self.assertNotIn(note, self.monitor.active)

    def test_update_notification_opens_updates(self):
        self.updated = []
        self.monitor.on_update = lambda version: self.updated.append(version)
        sent = self.monitor._send_notification(
            "Courier 1.2.0 is available",
            "Open Settings to download it.",
            self.prefs,
            ("__update__", "1.2.0"),
        )
        self.assertTrue(sent)
        note = FakeNotify.created[-1]
        action, _label, callback, target = note.actions[0]
        callback(note, action, target)
        self.assertEqual(self.updated, ["1.2.0"])

    def test_notify_update_includes_version(self):
        self.updated = []
        self.monitor.on_update = lambda version: self.updated.append(version)
        self.assertTrue(self.monitor.notify_update("1.2.0"))
        note = FakeNotify.created[-1]
        self.assertIn("1.2.0", note.title)
        self.assertIn("1.2.0", note.body)
        action, _label, callback, target = note.actions[0]
        callback(note, action, target)
        self.assertEqual(self.updated, ["1.2.0"])

    def test_test_notification_has_no_action(self):
        self.monitor._send_test(self.prefs)
        note = FakeNotify.created[-1]
        self.assertTrue(note.shown)
        self.assertEqual(note.actions, [])

    def test_missing_thread_id_never_gets_an_action(self):
        self.monitor._send_notification("Ana", "Budget", self.prefs, None)
        note = FakeNotify.created[-1]
        self.assertEqual(note.actions, [])

    def test_archived_threads_are_quiet_by_default(self):
        self.app.store.get_account = lambda _id: {
            "email": "joel@example.com",
            "username": "Joel",
        }
        notified = []
        self.monitor._notify = lambda thread, _prefs, _summary: notified.append(
            thread["id"]
        )
        thread = {
            "account_id": "acc-1",
            "id": "thread-1",
            "labels": ["Label_work"],
            "unread": True,
            "last_from_email": "ana@example.com",
        }
        self.monitor._dispatch(thread, self.prefs)
        self.assertEqual(notified, [])
        self.monitor._dispatch(thread, self.prefs | {"notifyArchived": True})
        self.assertEqual(notified, ["thread-1"])

    def test_ai_notifications_require_the_main_ai_toggle(self):
        self.app.store.get_account = lambda _id: {
            "email": "joel@example.com",
            "username": "Joel",
        }
        notified = []
        self.monitor._notify = lambda thread, _prefs, _summary: notified.append(
            thread["id"]
        )
        thread = {
            "account_id": "acc-1",
            "id": "thread-1",
            "labels": ["INBOX"],
            "unread": True,
            "last_from_email": "ana@example.com",
        }
        self.monitor._dispatch(
            thread,
            self.prefs | {"notifyUseAI": True, "aiEnabled": False},
        )
        self.assertEqual(notified, ["thread-1"])

    def test_own_message_in_an_inbox_thread_is_ignored(self):
        self.app.store.get_account = lambda _id: {
            "email": "joel@example.com",
            "username": "Joel",
        }
        notified = []
        self.monitor._notify = lambda thread, _prefs, _summary: notified.append(
            thread["id"]
        )
        base = {
            "account_id": "acc-1",
            "id": "thread-1",
            "labels": ["INBOX", "SENT"],
            "unread": True,
        }
        self.monitor._dispatch(
            base | {"last_from_email": "joel@example.com"}, self.prefs
        )
        self.assertEqual(notified, [])
        self.monitor._dispatch(
            base | {"last_from_email": "ana@example.com"}, self.prefs
        )
        self.assertEqual(notified, ["thread-1"])

    def startup_monitor(self, threads, sync=None):
        app = FakeNotifyApp()
        app.store = FakeNotifyTickStore(threads)
        app.sync = sync or FakeNotifySync()
        monitor = NotificationMonitor(app, Path("/nonexistent/courier.svg"))
        monitor.notify = FakeNotify
        monitor.GLib = FakeGLib
        monitor.seen = {}
        monitor.startup = True
        monitor.startup_started = 0
        monitor.startup_pending = {}
        return monitor

    def test_startup_missed_mail_sends_one_summary_notification(self):
        threads = [
            {
                "account_id": "acc-1",
                "id": f"thread-{index}",
                "labels": ["INBOX"],
                "unread": True,
                "last_from_email": f"sender{index}@example.com",
                "last_date": 1000 + index,
            }
            for index in range(3)
        ]
        threads.extend(
            [
                {
                    "account_id": "acc-1",
                    "id": "read",
                    "labels": ["INBOX"],
                    "unread": False,
                    "last_from_email": "read@example.com",
                    "last_date": 1003,
                },
                {
                    "account_id": "acc-1",
                    "id": "spam",
                    "labels": ["SPAM"],
                    "unread": True,
                    "last_from_email": "spam@example.com",
                    "last_date": 1004,
                },
            ]
        )
        monitor = self.startup_monitor(threads)
        sent = []
        dispatched = []
        monitor._send_notification = (
            lambda title, body, prefs, target=None: sent.append(
                (title, body, target)
            )
        )
        monitor._notify = (
            lambda thread, _prefs, _summary: dispatched.append(thread["id"])
        )
        monitor._tick()
        self.assertEqual(
            sent,
            [
                (
                    "3+ new notifications",
                    "New mail since Courier was last opened.",
                    None,
                )
            ],
        )
        self.assertEqual(dispatched, [])

    def test_startup_single_missed_thread_keeps_normal_notification(self):
        threads = [
            {
                "account_id": "acc-1",
                "id": "thread-1",
                "labels": ["INBOX"],
                "unread": True,
                "last_from_email": "ana@example.com",
                "last_date": 1000,
            }
        ]
        monitor = self.startup_monitor(threads)
        sent = []
        dispatched = []
        monitor._send_notification = (
            lambda title, body, prefs, target=None: sent.append(
                (title, body, target)
            )
        )
        monitor._notify = (
            lambda thread, _prefs, _summary: dispatched.append(thread["id"])
        )
        monitor._tick()
        self.assertEqual(sent, [])
        self.assertEqual(dispatched, ["thread-1"])

    def test_startup_waits_for_the_initial_sync(self):
        threads = [
            {
                "account_id": "acc-1",
                "id": f"thread-{index}",
                "labels": ["INBOX"],
                "unread": True,
                "last_from_email": f"sender{index}@example.com",
                "last_date": 1000 + index,
            }
            for index in range(2)
        ]
        sync = FakeNotifySync()
        sync.syncing = True
        sync.last_finished = 0
        monitor = self.startup_monitor(threads, sync=sync)
        monitor.startup_started = time.monotonic()
        sent = []
        monitor._send_notification = (
            lambda title, body, prefs, target=None: sent.append(
                (title, body, target)
            )
        )
        monitor._notify = lambda _thread, _prefs, _summary: None
        monitor._tick()
        self.assertEqual(sent, [])
        self.assertTrue(monitor.startup)
        self.assertEqual(len(monitor.startup_pending), 2)

        sync.syncing = False
        sync.last_finished = 1
        monitor.startup_started -= 4
        monitor._tick()
        self.assertEqual(sent[0][0], "2+ new notifications")
        self.assertFalse(monitor.startup)


class NativeTitleBarTests(unittest.TestCase):
    def test_parse_decoration_layout_supports_left_and_right_buttons(self):
        self.assertEqual(
            parse_decoration_layout(":minimize,maximize,close"),
            ([], ["minimize", "maximize", "close"]),
        )
        self.assertEqual(
            parse_decoration_layout("close,minimize,maximize:"),
            (["close", "minimize", "maximize"], []),
        )
        self.assertEqual(
            parse_decoration_layout("menu:minimize,maximize,close"),
            ([], ["minimize", "maximize", "close"]),
        )
        self.assertEqual(
            parse_decoration_layout("close:minimize,maximize"),
            (["close"], ["minimize", "maximize"]),
        )
        self.assertEqual(
            parse_decoration_layout(""),
            ([], ["minimize", "maximize", "close"]),
        )
        self.assertEqual(
            parse_decoration_layout("spacer,close:icon,minimize"),
            (["close"], ["minimize"]),
        )

    def test_window_endpoints_use_desktop_callbacks(self):
        calls = []

        def move(*args):
            calls.append(("move", args))
            return True

        def action(name):
            calls.append(("action", name))
            return True

        app = SimpleNamespace(
            begin_window_move=move, window_action=action
        )
        handler = object.__new__(ApiHandler)
        handler.server = SimpleNamespace(app=app)
        sent = []
        handler._send_json = sent.append
        handler._window_drag(
            {
                "screen_x": 10,
                "screen_y": 20,
                "client_x": 3,
                "client_y": 4,
            }
        )
        self.assertEqual(
            calls[0], ("move", (10.0, 20.0, 3.0, 4.0))
        )
        self.assertEqual(sent[-1], {"started": True})
        handler._window_action({"action": "toggle_maximize"})
        self.assertEqual(calls[-1], ("action", "toggle_maximize"))
        self.assertEqual(sent[-1], {"ok": True})
        with self.assertRaises(ApiError):
            handler._window_action({"action": "explode"})
        app.begin_window_move = None
        with self.assertRaises(ApiError):
            handler._window_drag({})


class MainWindowGeometryTests(unittest.TestCase):
    MONITORS = [
        {"x": 0, "y": 0, "width": 1920, "height": 1080},
        {"x": 1920, "y": 0, "width": 1600, "height": 900},
    ]

    def test_parse_window_geometry_validates_saved_values(self):
        parsed = parse_window_geometry(
            json.dumps(
                {
                    "x": -1800,
                    "y": 42,
                    "width": 1200,
                    "height": 800,
                    "maximized": True,
                }
            )
        )
        self.assertEqual(
            parsed,
            {
                "x": -1800,
                "y": 42,
                "width": 1200,
                "height": 800,
                "maximized": True,
            },
        )
        self.assertIsNone(parse_window_geometry("{bad"))
        self.assertIsNone(parse_window_geometry({"x": 0, "y": 0}))
        self.assertIsNone(
            parse_window_geometry(
                {"x": 0, "y": 0, "width": MIN_WINDOW_WIDTH - 1, "height": 800}
            )
        )
        self.assertIsNone(
            parse_window_geometry(
                {"x": 0, "y": 0, "width": 1200, "height": MIN_WINDOW_HEIGHT - 1}
            )
        )
        self.assertIsNone(
            parse_window_geometry(
                {"x": True, "y": 0, "width": 1200, "height": 800}
            )
        )
        self.assertIsNone(
            parse_window_geometry(
                {"x": float("nan"), "y": 0, "width": 1200, "height": 800}
            )
        )

    def test_resolve_window_geometry_restores_valid_position(self):
        saved = {
            "x": 2060,
            "y": 40,
            "width": 1100,
            "height": 760,
            "maximized": True,
        }
        resolved = resolve_window_geometry(saved, self.MONITORS)
        self.assertEqual(
            resolved,
            {
                "x": 2060,
                "y": 40,
                "width": 1100,
                "height": 760,
                "maximized": True,
            },
        )

    def test_resolve_window_geometry_clamps_partially_offscreen_window(self):
        saved = {
            "x": 1500,
            "y": 200,
            "width": 1200,
            "height": 800,
            "maximized": False,
        }
        resolved = resolve_window_geometry(saved, self.MONITORS)
        self.assertEqual(resolved["x"], 1920)
        self.assertEqual(resolved["y"], 100)
        self.assertEqual(resolved["width"], 1200)
        self.assertEqual(resolved["height"], 800)
        saved = {
            "x": -300,
            "y": 500,
            "width": 1200,
            "height": 900,
            "maximized": False,
        }
        resolved = resolve_window_geometry(saved, self.MONITORS)
        self.assertEqual(resolved["x"], 0)
        self.assertEqual(resolved["y"], 180)
        self.assertEqual(resolved["width"], 1200)
        self.assertEqual(resolved["height"], 900)

    def test_resolve_window_geometry_resets_offscreen_window_to_right_monitor(self):
        saved = {
            "x": 5000,
            "y": 5000,
            "width": 1200,
            "height": 800,
            "maximized": False,
        }
        resolved = resolve_window_geometry(saved, self.MONITORS)
        self.assertEqual(
            resolved,
            {
                "x": 2116,
                "y": 20,
                "width": 1380,
                "height": 880,
                "maximized": False,
            },
        )
        resolved = resolve_window_geometry(None, self.MONITORS)
        self.assertEqual(resolved["x"], 2116)
        self.assertEqual(resolved["y"], 20)
        self.assertEqual(resolved["width"], 1380)
        self.assertEqual(resolved["height"], 880)
        self.assertFalse(resolved["maximized"])

    def test_resolve_window_geometry_handles_small_displays_without_monitors(self):
        small = [{"x": 0, "y": 0, "width": 1366, "height": 768}]
        resolved = resolve_window_geometry(None, small)
        self.assertEqual(resolved["width"], 1366)
        self.assertEqual(resolved["height"], 768)
        self.assertEqual(resolved["x"], 0)
        self.assertEqual(resolved["y"], 0)
        saved = {
            "x": 100,
            "y": 120,
            "width": 1100,
            "height": 700,
            "maximized": False,
        }
        resolved = resolve_window_geometry(saved, [])
        self.assertEqual(resolved["x"], 100)
        self.assertEqual(resolved["y"], 120)

    def test_single_instance_keeps_live_socket(self):
        events = []
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "courier.sock"
            first = SingleInstance(path, lambda: events.append("show"))
            self.assertTrue(first.start())
            try:
                second = SingleInstance(path, lambda: events.append("second"))
                self.assertFalse(second.start())
                self.assertTrue(second.existing)
                self.assertTrue(path.exists())
                import socket as socket_module

                with socket_module.socket(
                    socket_module.AF_UNIX, socket_module.SOCK_STREAM
                ) as client:
                    client.connect(str(path))
                    client.sendall(b"show\n")
                deadline = time.monotonic() + 1.5
                while not events and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertEqual(events, ["show"])
            finally:
                first.close()


if __name__ == "__main__":
    unittest.main()
