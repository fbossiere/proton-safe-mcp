from __future__ import annotations

import asyncio
import importlib
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from pathlib import Path

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from proton_safe_mcp.errors import BridgeError


class Mailbox:
    capabilities = (b"IMAP4rev1", b"MOVE")

    def __init__(self):
        self.drafts = {}
        self.trash = {}
        self.next_uid = 1
        self.fail_append = self.fail_move = self.lose_response = False

    def append(self, folder, flags, date, payload):
        assert (folder, flags, date) == ("Drafts", "(\\Draft)", None)
        if self.fail_append:
            return "NO", []
        uid = str(self.next_uid)
        self.next_uid += 1
        self.drafts[uid] = payload
        if self.lose_response:
            raise BridgeError("Connection lost")
        return "OK", [f"[APPENDUID 1 {uid}]".encode()]

    def select(self, folder, *, readonly):
        assert (folder, readonly) == ("Drafts", False)
        return "OK", [str(len(self.drafts)).encode()]

    def uid(self, command, *args):
        if command == "SEARCH":
            header, field, quoted = args
            assert (header, field) == ("HEADER", "Message-ID")
            ids = [
                uid
                for uid, raw in self.drafts.items()
                if quoted[1:-1]
                in str(BytesParser(policy=policy.default).parsebytes(raw)["Message-ID"])
            ]
            return "OK", [" ".join(ids).encode()]
        uid, field = args
        if command == "MOVE":
            assert field == "Trash"
            if self.fail_move:
                return "NO", []
            self.trash[uid] = self.drafts.pop(uid)
            return "OK", [b"completed"]
        assert command == "FETCH" and field.startswith("(BODY.PEEK[")
        payload = self.drafts[uid]
        return "OK", [(b"1 FETCH", payload), b")"]


@pytest.fixture
def mailbox(monkeypatch, tmp_path):
    monkeypatch.setenv("PROTON_BRIDGE_USER", "me@example.com")
    monkeypatch.setenv("PROTON_MCP_STATE_DIR", str(tmp_path / "state"))
    from proton_safe_mcp import server

    server = importlib.reload(server)
    box = Mailbox()

    @contextmanager
    def connect():
        yield box

    monkeypatch.setattr(server.bridge, "connection", connect)
    return server, box


def create(server, **kwargs):
    return server.create_confirmed_draft(
        to=["a@example.com"],
        cc=["c@example.com"],
        bcc=["b@example.com"],
        subject="Meeting",
        body_text="First paragraph.\n\nSecond paragraph.",
        **kwargs,
    )


def test_create_and_two_edits_through_mcp(mailbox):
    server, box = mailbox

    async def workflow():
        async with Client(server.mcp) as client:
            response = await client.call_tool(
                "create_confirmed_draft",
                {
                    "to": ["a@example.com"],
                    "bcc": ["b@example.com"],
                    "subject": "Same subject",
                    "body_text": "My first draft.",
                },
            )
            created = response.data
            assert created["sent"] is False
            assert created["body_text"] == "My first draft."
            first = await client.call_tool(
                "update_draft",
                {
                    "draft_message_id": created["message_id"],
                    "body_text": "Hello <team>!\n\nRegards,",
                },
            )
            latest = await client.call_tool(
                "update_draft", {"draft_message_id": first.data["message_id"], "subject": "Updated"}
            )
            return latest.data

    create(server)
    unrelated = box.drafts["1"]
    result = asyncio.run(workflow())
    assert len(box.drafts) == 2 and box.drafts["1"] == unrelated
    assert len(box.trash) == 2
    assert result["to"] == ["a@example.com"] and result["bcc"] == ["b@example.com"]
    assert result["body_text"] == "Hello <team>!\n\nRegards,"
    message = BytesParser(policy=policy.default).parsebytes(box.drafts["4"])
    assert message["Subject"] == result["subject"] == "Updated"
    # Python 3.11 can preserve RFC header-folding whitespace in this structured
    # value when a long generated Message-ID crosses the policy line length.
    assert "".join(str(message["Message-ID"]).split()) == result["message_id"]
    assert "&lt;team&gt;" in message.get_body(("html",)).get_content()


def test_native_draft_preserves_or_removes_attachments(mailbox):
    server, box = mailbox
    msg = EmailMessage()
    msg["Message-ID"] = "<old@example.com>"
    msg["From"] = "Me <me@example.com>"
    msg["To"] = "a@example.com"
    msg.set_content("Original")
    msg.add_attachment(b"exact file", maintype="text", subtype="plain", filename="brief.txt")
    box.append("Drafts", "(\\Draft)", None, msg.as_bytes())
    first = server.update_draft("<old@example.com>", body_text="Révisé !")
    assert first["attachment_names"] == ["brief.txt"]
    retained = BytesParser(policy=policy.default).parsebytes(box.drafts["2"])
    assert next(retained.iter_attachments()).get_payload(decode=True) == b"exact file"
    second = server.update_draft(first["message_id"], attachment_tokens=[], cc=["c@example.com"])
    assert second["attachment_names"] == [] and second["cc"] == ["c@example.com"]
    assert len(box.drafts) == 1


@pytest.mark.parametrize("failure", ["fail_append", "fail_move", "lose_response"])
def test_failed_revision_can_resume_without_an_extra_copy(mailbox, failure):
    server, box = mailbox
    original = create(server)
    old_id = original["message_id"]
    setattr(box, failure, True)
    with pytest.raises(ToolError):
        server.update_draft(old_id, subject="Revised")
    assert "1" in box.drafts
    setattr(box, failure, False)
    result = server.update_draft(old_id, subject="Revised")
    assert result["updated"] is True and result["sent"] is False
    assert list(box.drafts) == ["2"] and list(box.trash) == ["1"]
    with pytest.raises(ToolError, match="no longer exists"):
        server.update_draft(old_id, subject="Another version")
    assert list(box.drafts) == ["2"]


def test_ambiguous_or_missing_draft_creates_nothing(mailbox):
    server, box = mailbox
    old = create(server)
    box.drafts["2"] = box.drafts["1"]
    with pytest.raises(ToolError, match="Ambiguous"):
        server.update_draft(old["message_id"], body_text="new")
    with pytest.raises(ToolError, match="no longer exists"):
        server.update_draft("<missing@example.com>", body_text="new")
    assert box.next_uid == 2 and not box.trash


def test_concurrent_revisions_do_not_split_the_draft(mailbox):
    server, box = mailbox
    old = create(server)

    def revise(text):
        try:
            return server.update_draft(old["message_id"], subject=text)["updated"]
        except ToolError as error:
            assert "no longer exists" in str(error)
            return False

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(revise, ["Version A", "Version B"])) == [False, True]
    assert len(box.drafts) == len(box.trash) == 1


def test_changed_draft_survives_interrupted_cleanup(mailbox):
    server, box = mailbox
    old = create(server)
    box.fail_move = True
    with pytest.raises(ToolError, match="Revision saved"):
        server.update_draft(old["message_id"], subject="Revised")
    box.fail_move = False
    box.drafts["1"] += b"edit from Proton"
    with pytest.raises(ToolError, match="changed during revision"):
        server.update_draft(old["message_id"], subject="Revised")
    assert list(box.drafts) == ["1"] and list(box.trash) == ["2"]


def test_replacing_attachments_uses_staged_tokens_once(mailbox):
    import base64
    import hashlib

    server, box = mailbox
    original = create(server)
    data = b"meeting notes"
    upload = server.begin_attachment_upload(
        "notes.txt", "text/plain", len(data), hashlib.sha256(data).hexdigest()
    )["upload_id"]
    server.upload_attachment_chunk(upload, 0, base64.b64encode(data).decode())
    token = server.finish_attachment_upload(upload)["attachment_token"]
    updated = server.update_draft(original["message_id"], attachment_tokens=[token])
    assert updated["attachment_names"] == ["notes.txt"]
    with pytest.raises(ToolError, match="Unknown attachment upload"):
        server.update_draft(updated["message_id"], attachment_tokens=[token])
    assert list(box.drafts) == ["2"]


@pytest.mark.parametrize(
    "changes",
    [
        {"body_text": ""},
        {"subject": "new\r\nBcc: other@example.com"},
        {"from_address": "other@example.com"},
        {"to": []},
        {},
        {"attachment_tokens": ["expired"]},
    ],
)
def test_invalid_edits_leave_original_alone(mailbox, changes):
    server, box = mailbox
    original = create(server)
    with pytest.raises(ToolError):
        server.update_draft(original["message_id"], **changes)
    assert list(box.drafts) == ["1"] and not box.trash


def test_missing_move_capability_never_appends(mailbox):
    server, box = mailbox
    original = create(server)
    box.capabilities = (b"IMAP4rev1",)
    with pytest.raises(ToolError, match="targeted MOVE"):
        server.update_draft(original["message_id"], body_text="Changed")
    assert list(box.drafts) == ["1"] and not box.trash


def test_native_draft_cannot_carry_oversized_attachments_forward(mailbox, monkeypatch):
    from dataclasses import replace

    server, box = mailbox
    message = EmailMessage()
    message["Message-ID"] = "<large@example.com>"
    message["From"] = "me@example.com"
    message["To"] = "a@example.com"
    message.set_content("Body")
    message.add_attachment(b"too large", maintype="text", subtype="plain", filename="brief.txt")
    box.append("Drafts", "(\\Draft)", None, message.as_bytes())
    monkeypatch.setattr(server.bridge, "settings", replace(server.settings, max_attachment_bytes=4))
    with pytest.raises(ToolError, match="attachment size"):
        server.update_draft("<large@example.com>", subject="New")
    assert list(box.drafts) == ["1"] and not box.trash
    assert (
        server.update_draft("<large@example.com>", attachment_tokens=[])["attachment_names"] == []
    )


def test_native_incomplete_draft_can_be_edited_without_inventing_content(mailbox):
    server, box = mailbox
    message = EmailMessage()
    message["Message-ID"] = "<incomplete@example.com>"
    message["From"] = "me@example.com"
    message["To"] = ""
    message.set_content("")
    box.append("Drafts", "(\\Draft)", None, message.as_bytes())
    result = server.update_draft("<incomplete@example.com>", subject="Notes")
    assert result["to"] == [] and result["body_text"] == ""
    assert len(box.drafts) == 1


@pytest.mark.parametrize("refused", [False, True])
def test_local_cleanup_failure_preserves_mailbox_outcome(mailbox, monkeypatch, refused):
    server, box = mailbox
    original = create(server)
    unlink = Path.unlink

    def refuse_revision_cleanup(path, **kwargs):
        if path.name.startswith("revision-"):
            raise PermissionError
        return unlink(path, **kwargs)

    monkeypatch.setattr(Path, "unlink", refuse_revision_cleanup)
    box.fail_append = refused
    if refused:
        with pytest.raises(ToolError, match=r"Bridge refused.*record could not be removed"):
            server.update_draft(original["message_id"], subject="Revised")
        assert list(box.drafts) == ["1"] and not box.trash
    else:
        saved = server.update_draft(original["message_id"], subject="Revised")
        assert saved["updated"] and saved["cleanup_warnings"]
        assert list(box.drafts) == ["2"] and list(box.trash) == ["1"]
