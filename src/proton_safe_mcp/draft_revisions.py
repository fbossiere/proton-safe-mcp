"""Replace one identified draft through Bridge and recover interrupted replacements."""

from __future__ import annotations

import hashlib
import imaplib
import json
import re
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass
from email import policy
from email.message import EmailMessage, MIMEPart
from email.parser import BytesParser
from email.utils import getaddresses, make_msgid
from pathlib import Path
from typing import Any

from filelock import FileLock, Timeout

from .attachments import Attachment
from .drafts import validate_draft
from .errors import BridgeError, DraftError
from .mail import (
    ProtonBridgeClient,
    _body_as_html,
    _capability_name,
    _header_text,
    _safe_search_text,
)
from .message_ids import validate_message_id
from .platform_services import services


@dataclass(frozen=True)
class DraftChanges:
    """Only supplied fields change. Empty lists explicitly remove optional recipients or files."""

    subject: str | None
    body_text: str | None
    to: list[str] | None
    cc: list[str] | None
    bcc: list[str] | None
    from_address: str | None
    attachment_tokens: list[str] | None


def _find(client: imaplib.IMAP4, message_id: str) -> str | None:
    """IMAP HEADER searches are substring matches. Verify the one exact header before use."""
    status, data = client.uid("SEARCH", "HEADER", "Message-ID", _safe_search_text(message_id))
    if status != "OK" or not data or not isinstance(data[0], bytes):
        raise BridgeError("Cannot locate the draft in Proton Drafts")
    uids = data[0].split()
    if not uids:
        return None
    if len(uids) != 1 or not re.fullmatch(rb"[1-9][0-9]{0,9}", uids[0]):
        raise BridgeError("Ambiguous draft identifier in Proton Drafts")
    uid = uids[0].decode("ascii")
    status, data = client.uid("FETCH", uid, "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])")
    raw = ProtonBridgeClient._extract_fetch_bytes(data)
    if status != "OK" or raw is None:
        raise BridgeError("Cannot verify the draft identity")
    header = BytesParser(policy=policy.default).parsebytes(raw)
    if (
        len(header.get_all("Message-ID", [])) != 1
        or _header_text(header, "Message-ID") != message_id
    ):
        raise BridgeError("The draft identifier no longer matches")
    return uid


def _read(client: imaplib.IMAP4, uid: str, message_id: str, limit: int) -> bytes:
    status, data = client.uid("FETCH", uid, f"(BODY.PEEK[]<0.{limit + 1}>)")
    raw = ProtonBridgeClient._extract_fetch_bytes(data)
    if status != "OK" or raw is None or len(raw) > limit:
        raise BridgeError("Draft is unavailable or too large to revise safely")
    header = BytesParser(policy=policy.default).parsebytes(raw, headersonly=True)
    if _header_text(header, "Message-ID") != message_id:
        raise BridgeError("Draft changed before it could be read")
    return raw


def _addresses(message: EmailMessage, header: str) -> list[str]:
    values = [str(value) for value in message.get_all(header, []) if str(value).strip()]
    return [address for _, address in getaddresses(values)]


def _body(message: EmailMessage) -> str:
    """Read the editable body without visiting attached messages or normalizing their contents."""
    part = message.get_body(preferencelist=("plain", "html"))
    if part is None:
        return ""
    if part.get_content_type() == "text/plain":
        try:
            content = part.get_content()
        except (UnicodeError, LookupError):
            pass
        else:
            if isinstance(content, str):
                return content.replace("\r\n", "\n").removesuffix("\n")
    return ProtonBridgeClient._body_as_text(part).replace("\r\n", "\n")


def _preview(message: EmailMessage, body: str) -> dict[str, Any]:
    return {
        "from": _header_text(message, "From"),
        "to": _addresses(message, "To"),
        "cc": _addresses(message, "Cc"),
        "bcc": _addresses(message, "Bcc"),
        "subject": _header_text(message, "Subject"),
        "body_text": body,
        "attachment_names": [part.get_filename() or "unnamed" for part in _files(message)],
    }


def _files(message: EmailMessage) -> Iterator[EmailMessage]:
    """Visit whole attachment subtrees once, including inline resources and attached messages."""
    attached = set(message.iter_attachments())
    for part in message.iter_parts():
        if not isinstance(part, EmailMessage):
            raise DraftError("Unsupported MIME part in Proton draft")
        if part in attached or part.is_attachment() or part.get_filename():
            yield part
        elif part.is_multipart():
            yield from _files(part)


def _strip_files(message: EmailMessage) -> None:
    files = set(_files(message))

    def remove(parent: MIMEPart) -> None:
        if parent.is_multipart():
            children = list(parent.iter_parts())
            parent.set_payload([])
            for child in children:
                if child not in files:
                    remove(child)
                    parent.attach(child)

    remove(message)


def _edit(
    bridge: ProtonBridgeClient, raw: bytes, changes: DraftChanges, staged: list[Attachment]
) -> tuple[EmailMessage, dict[str, Any]]:
    message = BytesParser(policy=policy.default).parsebytes(raw)
    assert isinstance(message, EmailMessage)
    senders = _addresses(message, "From")
    if changes.from_address is None and len(senders) != 1:
        raise DraftError("Select a configured sender for this draft")
    body = changes.body_text if changes.body_text is not None else _body(message)
    draft = validate_draft(
        bridge.settings,
        from_address=changes.from_address if changes.from_address is not None else senders[0],
        to=changes.to if changes.to is not None else _addresses(message, "To"),
        cc=changes.cc if changes.cc is not None else _addresses(message, "Cc"),
        bcc=changes.bcc if changes.bcc is not None else _addresses(message, "Bcc"),
        subject=changes.subject
        if changes.subject is not None
        else _header_text(message, "Subject"),
        body_text=body,
        attachment_tokens=changes.attachment_tokens or [],
        attachments=staged,
        # Native Proton drafts can be incomplete. An edit does not need to fill in
        # an untouched field, but an explicitly supplied value follows the creation rules.
        preserve_empty_to=changes.to is None,
        preserve_empty_body=changes.body_text is None,
    )
    retained = list(_files(message)) if changes.attachment_tokens is None else []
    if len(retained) > 10:
        raise DraftError("A draft may contain at most 10 attachments")
    retained_size = 0
    for part in retained:
        data = part.get_payload(decode=True)
        retained_size += len(data) if isinstance(data, bytes) else len(part.as_bytes())
        if retained_size > bridge.settings.max_attachment_bytes:
            raise DraftError("Combined attachment size exceeds the configured per-draft maximum")
    # Bridge adds its own transport/identity headers. Do not copy those to a new message.
    for header in list(message.keys()):
        if not header.lower().startswith("content-") and header.lower() not in {
            "mime-version",
            "in-reply-to",
            "references",
            "reply-to",
        }:
            del message[header]
    message["From"] = draft.from_address
    if draft.to:
        message["To"] = ", ".join(draft.to)
    message["Subject"] = draft.subject
    if draft.cc:
        message["Cc"] = ", ".join(draft.cc)
    if draft.bcc:
        message["Bcc"] = ", ".join(draft.bcc)
    if changes.body_text is not None:
        message.clear_content()
        message.set_content(body)
        message.add_alternative(_body_as_html(body), subtype="html")
        if retained:
            message.make_mixed()
            for part in retained:
                message.attach(part)
    elif changes.attachment_tokens is not None:
        _strip_files(message)
    for attachment in staged:
        maintype, subtype = attachment.content_type.split("/", 1)
        message.add_attachment(
            attachment.data, maintype=maintype, subtype=subtype, filename=attachment.filename
        )
    return message, _preview(message, body)


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _clear_record(pending: Path) -> str:
    """Return a cleanup warning without obscuring the verified mailbox outcome."""
    try:
        pending.unlink(missing_ok=True)
    except OSError:
        return "The local draft revision record could not be removed."
    return ""


def revise_draft(
    bridge: ProtonBridgeClient,
    message_id: str,
    changes: DraftChanges,
    load_attachment: Callable[[str], Attachment],
) -> dict[str, Any]:
    """Serialize revisions across local clients. Record identities only until cleanup finishes."""
    message_id = validate_message_id(message_id)
    fields = asdict(changes)
    if all(value is None for value in fields.values()):
        raise DraftError("Supply at least one draft change")
    account = f"{bridge.settings.bridge_user}:{bridge.settings.imap_port}"
    key = _digest(f"{account}/{message_id}".encode())
    request = _digest(json.dumps(fields, sort_keys=True).encode())
    directory = bridge.settings.state_dir
    pending = directory / f"revision-{key}.json"
    limit = 2 * bridge.settings.max_attachment_bytes + 12 * bridge.settings.max_body_chars + 65536
    try:
        with (
            FileLock(directory / "draft-revisions.lock", timeout=30),
            bridge.connection() as client,
        ):
            if "MOVE" not in {_capability_name(item) for item in client.capabilities}:
                raise BridgeError("Bridge must support targeted MOVE to revise drafts")
            status, _ = client.select("Drafts", readonly=False)
            if status != "OK":
                raise BridgeError("Cannot open Proton Drafts for revision")
            old_uid = _find(client, message_id)
            if pending.exists():
                state = json.loads(services().read_private_file(pending, max_bytes=1024))
                if state["request"] != request:
                    raise DraftError(
                        "Finish the interrupted revision with its original changes first"
                    )
                new_id = validate_message_id(state["new_id"])
                new_uid = _find(client, new_id)
                if new_uid is None:
                    raise BridgeError(
                        "The previous save has an unknown outcome. Inspect Proton Drafts before "
                        "retrying; no additional copy was created."
                    )
                saved_raw = _read(client, new_uid, new_id, limit)
                saved = BytesParser(policy=policy.default).parsebytes(saved_raw)
                assert isinstance(saved, EmailMessage)
                preview = _preview(saved, _body(saved))
            else:
                if old_uid is None:
                    raise DraftError(
                        "Draft no longer exists in Drafts. Use the latest saved version."
                    )
                raw = _read(client, old_uid, message_id, limit)
                staged = [load_attachment(token) for token in changes.attachment_tokens or []]
                message, preview = _edit(bridge, raw, changes, staged)
                new_id = make_msgid(domain="draft.proton-safe.invalid")
                message["Message-ID"] = new_id
                payload = message.as_bytes(policy=policy.SMTP)
                state = {"request": request, "new_id": new_id, "old_hash": _digest(raw)}
                services().write_private_file(pending, json.dumps(state).encode())
                status, _ = client.append("Drafts", "(\\Draft)", None, payload)
                if status != "OK":
                    detail = "Bridge refused the revised draft. The original is still in Drafts."
                    raise BridgeError(f"{detail} {_clear_record(pending)}".rstrip())
                new_uid = _find(client, new_id)
                if new_uid is None:
                    raise BridgeError(
                        "Cannot verify the saved revision yet. Retry the same update."
                    )
                saved_raw = _read(client, new_uid, new_id, limit)
                state["new_hash"] = _digest(saved_raw)
                services().write_private_file(pending, json.dumps(state).encode())
            if old_uid is not None:
                if new_uid == old_uid:
                    raise BridgeError("Bridge returned the original as its own replacement")
                if _digest(_read(client, old_uid, message_id, limit)) != state["old_hash"]:
                    # Proton can be editing the original outside our local lock. Keep that
                    # edit and withdraw our unused copy only if nobody has changed it either.
                    if _digest(_read(client, new_uid, new_id, limit)) == state.get("new_hash"):
                        status, _ = client.uid("MOVE", new_uid, "Trash")
                        if status == "OK" and _find(client, new_id) is None:
                            detail = (
                                "The original changed during revision. Your Proton edit was kept "
                                "and the unused replacement was moved to Trash. Read it again."
                            )
                            raise DraftError(f"{detail} {_clear_record(pending)}".rstrip())
                    raise BridgeError(
                        "Concurrent draft edits found. Inspect both versions in Proton."
                    )
                status, _ = client.uid("MOVE", old_uid, "Trash")
                if status != "OK" or _find(client, message_id) is not None:
                    raise BridgeError(
                        "Revision saved. Retry the same update to retire the previous version."
                    )
            result = dict(preview, updated=True, folder="Drafts", message_id=new_id, sent=False)
            if warning := _clear_record(pending):
                result["cleanup_warnings"] = [warning]
            return result
    except Timeout as exc:
        raise BridgeError("Another draft revision is running. Retry shortly.") from exc
    except (OSError, ValueError, KeyError) as exc:
        raise BridgeError("Cannot verify draft revision state. Inspect Proton Drafts.") from exc
