from __future__ import annotations

import email
from email.message import EmailMessage

from app import mail
from app.db import (
    all_sources,
    connect,
    get_item,
    has_pending_source_notice,
    init_db,
    items_for_source,
    mark_sources_seen,
)
from app.mail import ingest_mail


def _raw(
    from_addr: str,
    subject: str,
    *,
    message_id: str = "<abc@example.test>",
    html_body: str | None = None,
    text_body: str | None = None,
) -> bytes:
    msg = EmailMessage()
    msg["From"] = from_addr
    msg["Subject"] = subject
    msg["Message-ID"] = message_id
    msg["Date"] = "Mon, 24 Aug 2026 08:00:00 +0000"
    if html_body is not None:
        msg.set_content(text_body or "plain fallback")
        msg.add_alternative(html_body, subtype="html")
    else:
        msg.set_content(text_body or "")
    return msg.as_bytes()


class FakeImapClient:
    def __init__(self, messages: dict[bytes, bytes]):
        self._messages = messages
        self.seen_uids: list[bytes] = []
        self.logged_out = False
        self.on_fetch = None
        self.sizes: dict[bytes, int] = {}
        self.size_asked: list[bytes] = []
        self.fetched: list[bytes] = []
        self.on_store = None

    def select(self, mailbox):
        return ("OK", [b"1"])

    def uid(self, command, *args):
        if command == "search":
            unseen = [u for u in self._messages if u not in self.seen_uids]
            return ("OK", [b" ".join(unseen)])
        if command == "fetch" and args[1].startswith("(RFC822.SIZE"):
            uid = args[0]
            raw = self._messages.get(uid, b"")
            size = self.sizes.get(uid, len(raw))
            self.size_asked.append(uid)
            parsed = email.message_from_bytes(raw)
            header = f"From: {parsed['From']}\r\nSubject: {parsed['Subject']}\r\n\r\n".encode()
            head = uid + b" (UID " + uid + b" RFC822.SIZE " + str(size).encode()
            head += b" BODY[HEADER.FIELDS (FROM SUBJECT)] {%d}" % len(header)
            return ("OK", [(head, header), b")"])
        if command == "fetch":
            uid = args[0]
            self.fetched.append(uid)
            if self.on_fetch:
                self.on_fetch(uid)
            raw = self._messages.get(uid)
            if raw is None:
                return ("NO", [None])
            return ("OK", [(uid + b" (RFC822 {123}", raw)])
        if command == "store":
            if self.on_store:
                self.on_store(args[0])
            self.seen_uids.append(args[0])
            return ("OK", [b"OK"])
        raise AssertionError(f"unexpected uid command: {command}")

    def logout(self):
        self.logged_out = True


def _configure_env(monkeypatch, tmp_path):
    monkeypatch.setenv("MAIL_IMAP_HOST", "imap.test")
    monkeypatch.setenv("MAIL_IMAP_USER", "reader@test")
    monkeypatch.setenv("MAIL_IMAP_PASSWORD", "app-password")
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "reader.db"))


def test_ingest_mail_not_configured_returns_early(monkeypatch, tmp_path):
    conn = connect(tmp_path / "reader.db")
    init_db(conn)
    result = ingest_mail(conn)
    assert result == {"configured": False, "created": 0, "sources": 0}


def test_ingest_mail_connect_failure_does_not_raise(monkeypatch, tmp_path):
    _configure_env(monkeypatch, tmp_path)
    monkeypatch.setattr(mail, "_connect", lambda host, user, password: (_ for _ in ()).throw(OSError()))
    conn = connect(tmp_path / "reader.db")
    init_db(conn)
    result = ingest_mail(conn)
    assert result == {"configured": True, "connected": False, "created": 0, "sources": 0}


def test_ingest_mail_creates_source_and_marks_seen(monkeypatch, tmp_path):
    _configure_env(monkeypatch, tmp_path)
    raw = _raw(
        "Ann Author <ann@newsletter.test>",
        "First issue",
        html_body="<p>Hello <strong>reader</strong></p>",
    )
    client = FakeImapClient({b"1": raw})
    monkeypatch.setattr(mail, "_connect", lambda host, user, password: client)

    conn = connect(tmp_path / "reader.db")
    init_db(conn)
    result = ingest_mail(conn)
    conn.commit()

    assert result == {"configured": True, "connected": True, "created": 1, "sources": 1}
    assert client.seen_uids == [b"1"]
    assert client.logged_out

    sources = all_sources(conn)
    assert len(sources) == 1
    source = sources[0]
    assert source["kind"] == "mail"
    assert source["title"] == "Ann Author"
    assert source["mail_address"] == "ann@newsletter.test"
    assert source["pending_notice"] == 1

    items = items_for_source(conn, source["id"])
    assert len(items) == 1
    assert items[0]["title"] == "First issue"
    stored = get_item(conn, items[0]["id"])
    assert "Hello" in stored["body_html"]
    assert "<strong>reader</strong>" in stored["body_html"]

    assert has_pending_source_notice(conn) is True
    mark_sources_seen(conn)
    conn.commit()
    assert has_pending_source_notice(conn) is False


def test_ingest_mail_second_message_same_sender_reuses_source(monkeypatch, tmp_path):
    _configure_env(monkeypatch, tmp_path)
    first = _raw("ann@newsletter.test", "Issue 1", message_id="<one@test>", text_body="one")
    client = FakeImapClient({b"1": first})
    monkeypatch.setattr(mail, "_connect", lambda host, user, password: client)

    conn = connect(tmp_path / "reader.db")
    init_db(conn)
    ingest_mail(conn)
    conn.commit()
    mark_sources_seen(conn)
    conn.commit()

    second = _raw("ann@newsletter.test", "Issue 2", message_id="<two@test>", text_body="two")
    client2 = FakeImapClient({b"2": second})
    monkeypatch.setattr(mail, "_connect", lambda host, user, password: client2)
    result = ingest_mail(conn)
    conn.commit()

    assert result["sources"] == 1
    sources = all_sources(conn)
    assert len(sources) == 1
    assert sources[0]["pending_notice"] == 0
    items = items_for_source(conn, sources[0]["id"])
    assert len(items) == 2


def test_ingest_mail_no_address_skips_and_marks_seen(monkeypatch, tmp_path):
    _configure_env(monkeypatch, tmp_path)
    raw = _raw("", "No sender", text_body="body")
    client = FakeImapClient({b"1": raw})
    monkeypatch.setattr(mail, "_connect", lambda host, user, password: client)

    conn = connect(tmp_path / "reader.db")
    init_db(conn)
    result = ingest_mail(conn)
    conn.commit()

    assert result["created"] == 0
    assert result["sources"] == 0
    assert client.seen_uids == [b"1"]
    assert all_sources(conn) == []


class _Crash(BaseException):
    """Stands in for the server being killed mid-sync: nothing catches it."""


def _count_items(path) -> int:
    other = connect(path)
    try:
        return other.execute("SELECT COUNT(*) FROM items").fetchone()[0]
    finally:
        other.close()


def test_ingest_mail_keeps_progress_when_the_server_dies_mid_sync(monkeypatch, tmp_path):
    _configure_env(monkeypatch, tmp_path)
    messages = {
        str(n).encode(): _raw(
            "Jobs <jobs@alerts.test>", f"Alert {n}", message_id=f"<m{n}@example.test>", html_body="<p>x</p>"
        )
        for n in (1, 2, 3)
    }
    client = FakeImapClient(messages)

    def die_on_third(uid):
        if uid == b"3":
            raise _Crash

    client.on_fetch = die_on_third
    monkeypatch.setattr(mail, "_connect", lambda host, user, password: client)
    db_path = tmp_path / "reader.db"
    conn = connect(db_path)
    init_db(conn)

    try:
        ingest_mail(conn)
    except _Crash:
        pass

    # The two finished before the crash are saved for good and marked seen, so
    # the next sync starts at the third instead of from nothing.
    assert client.seen_uids == [b"1", b"2"]
    assert _count_items(db_path) == 2


def test_ingest_mail_saves_a_message_before_marking_it_seen(monkeypatch, tmp_path):
    _configure_env(monkeypatch, tmp_path)
    raw = _raw("Jobs <jobs@alerts.test>", "Alert", html_body="<p>x</p>")
    client = FakeImapClient({b"1": raw})
    db_path = tmp_path / "reader.db"
    saved_when_marked: list[int] = []
    client.on_store = lambda uid: saved_when_marked.append(_count_items(db_path))
    monkeypatch.setattr(mail, "_connect", lambda host, user, password: client)
    conn = connect(db_path)
    init_db(conn)

    ingest_mail(conn)

    # Marked seen only once the item is safely stored, never the other way round.
    assert saved_when_marked == [1]


def test_ingest_mail_takes_a_batch_per_sync_and_the_rest_next_time(monkeypatch, tmp_path):
    _configure_env(monkeypatch, tmp_path)
    monkeypatch.setattr(mail, "MAIL_BATCH", 2)
    messages = {
        str(n).encode(): _raw(
            "Jobs <jobs@alerts.test>", f"Alert {n}", message_id=f"<m{n}@example.test>", html_body="<p>x</p>"
        )
        for n in range(1, 6)
    }
    client = FakeImapClient(messages)
    monkeypatch.setattr(mail, "_connect", lambda host, user, password: client)
    conn = connect(tmp_path / "reader.db")
    init_db(conn)

    created = [ingest_mail(conn)["created"] for _ in range(3)]

    assert created == [2, 2, 1]


def _trace(tmp_path) -> str:
    path = tmp_path / "trace.log"
    return path.read_text() if path.exists() else ""


def test_ingest_mail_skips_an_oversized_message_without_downloading_it(monkeypatch, tmp_path):
    _configure_env(monkeypatch, tmp_path)
    monkeypatch.setattr(mail, "MAIL_MAX_BYTES", 1000)
    small = _raw("Jobs <jobs@alerts.test>", "Small", message_id="<s@example.test>", html_body="<p>x</p>")
    big = _raw("Jobs <jobs@alerts.test>", "Big", message_id="<b@example.test>", html_body="<p>x</p>")
    client = FakeImapClient({b"1": big, b"2": small})
    client.sizes[b"1"] = 50_000_000
    client.sizes[b"2"] = 500
    monkeypatch.setattr(mail, "_connect", lambda host, user, password: client)
    conn = connect(tmp_path / "reader.db")
    init_db(conn)

    result = ingest_mail(conn)

    # The big one is never downloaded, so it cannot run the server out of
    # memory; it is marked seen so it does not block the ones behind it.
    assert client.fetched == [b"2"]
    assert client.seen_uids == [b"1", b"2"]
    assert result["created"] == 1
    assert result["skipped"] == 1
    assert "mail-too-big" in _trace(tmp_path)


def test_ingest_mail_gives_the_mailbox_connection_a_time_limit(monkeypatch, tmp_path):
    _configure_env(monkeypatch, tmp_path)
    seen = {}

    def fake_ssl(host, **kwargs):
        seen.update(kwargs)
        raise OSError

    monkeypatch.setattr(mail.imaplib, "IMAP4_SSL", fake_ssl)
    conn = connect(tmp_path / "reader.db")
    init_db(conn)

    ingest_mail(conn)

    assert 0 < seen.get("timeout", 0) <= 60


def test_ingest_mail_leaves_a_trace_that_survives_a_crash(monkeypatch, tmp_path):
    _configure_env(monkeypatch, tmp_path)
    messages = {
        str(n).encode(): _raw(
            "Jobs <jobs@alerts.test>", f"Alert {n}", message_id=f"<m{n}@example.test>", html_body="<p>x</p>"
        )
        for n in (1, 2)
    }
    client = FakeImapClient(messages)
    client.sizes[b"2"] = 123_456

    def die_on_second(uid):
        if uid == b"2":
            raise _Crash

    client.on_fetch = die_on_second
    monkeypatch.setattr(mail, "_connect", lambda host, user, password: client)
    conn = connect(tmp_path / "reader.db")
    init_db(conn)

    try:
        ingest_mail(conn)
    except _Crash:
        pass

    # The last line names the message being fetched and its size, so the next
    # look at Diagnostics says what the server died on.
    last = _trace(tmp_path).strip().splitlines()[-1]
    assert "mail-fetch" in last
    assert "uid=2" in last
    assert "bytes=123456" in last
    assert "jobs@alerts.test" in last
    assert "Alert 2" in last
