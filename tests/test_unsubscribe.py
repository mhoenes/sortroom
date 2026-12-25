import shutil
import socket
from datetime import datetime
from types import SimpleNamespace

import pytest
from imap_tools import MailMessage
from urllib3.util import connection as urllib3_connection

from email_sorter import imap, reconcile, unsubscribe
from email_sorter.classifier import Decision
from email_sorter.config import Credentials
from email_sorter.mailtext import sender_name, unsubscribe_links
from email_sorter.store import Store
from email_sorter.web import queries
from support import HeaderFetch, example_config, raw_headers

CFG = example_config()
CREDS = Credentials("u", "p", "k")
NOW = datetime(2026, 9, 30, 12, 0)


def _msg(unsub=None, post=None, **kw):
    headers = {"message-id": (kw.pop("key", "<m@x>"),)}
    if unsub is not None:
        headers["list-unsubscribe"] = (unsub,)
    if post is not None:
        headers["list-unsubscribe-post"] = (post,)
    return SimpleNamespace(headers=headers, **kw)


def test_unsubscribe_links_from_the_headers():
    assert unsubscribe_links(_msg()) is None
    assert unsubscribe_links(_msg("<javascript:alert(1)>, <ftp://x>")) is None
    links, one_click = unsubscribe_links(_msg("<mailto:off@list.example?subject=unsubscribe>,\r\n <https://list.\r\n example/u?id=1>",
                                              "List-Unsubscribe=One-Click"))
    assert links == ["mailto:off@list.example?subject=unsubscribe", "https://list.example/u?id=1"] and one_click
    assert unsubscribe_links(_msg("<https://list.example/u>")) == (["https://list.example/u"], False)
    assert unsubscribe_links(_msg("<http://list.example/u>", "List-Unsubscribe=One-Click"))[1] is False  # needs https


def test_display_name_of_the_sender():
    def name(sender):
        return sender_name(MailMessage([(b"1 (UID 1 BODY[HEADER] {0}", raw_headers("<m@x>", sender))]))

    assert name('"Shop  News" <news@shop.example>') == "Shop News"
    assert name("=?utf-8?q?M=C3=BCller_GmbH?= <info@mueller.example>") == "Müller GmbH"
    assert name("news@shop.example") == "" and name("news@shop.example <news@shop.example>") == ""


def _record(store, key, sender, category="werbung", received="2026-09-20T10:00+02:00", unsub=None, name=""):
    store.record(SimpleNamespace(key=key, received=received, sender=sender, subject=key,
                                 decision=Decision(category, 0.9, {}, 0.0, 0.0), folder=None, flag=False,
                                 expires=None, unsubscribe=unsub, sender_name=name))


def test_the_newest_mail_gives_the_links(tmp_path):
    store = Store(tmp_path / "s.db")
    _record(store, "a", "News@Shop.example", received="2026-09-20T10:00+02:00", unsub=(["https://shop/new"], True))
    _record(store, "b", "news@shop.example", received="2026-09-01T10:00+02:00", unsub=(["https://shop/old"], False))
    s = store.sender("news@shop.example")
    assert (s["unsubscribe"], s["one_click"]) == (["https://shop/new"], 1)
    store.note_unsubscribe([("news@shop.example", ["mailto:x@shop"], False, "2026-09-25T08:00+00:00")])
    assert store.sender("NEWS@shop.example")["unsubscribe"] == ["mailto:x@shop"]
    assert store.set_unsubscribed("news@shop.example", "manual") and store.sender("news@shop.example")["method"] == "manual"
    store.set_unsubscribed("news@shop.example", None)
    assert store.sender("news@shop.example")["unsubscribed"] is None
    assert not store.set_unsubscribed("nobody@x", "manual")
    store.close()


class FakeMailBox(HeaderFetch):
    def __init__(self, heads):
        self.heads = heads
        self.folder = SimpleNamespace(list=lambda: [SimpleNamespace(name="INBOX", delim=".", flags=())],
                                      set=lambda name: None)

    def login(self, *a, **kw):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def raw_mails(self):
        return self.heads


def test_reconcile_reads_the_links_of_logged_mails(tmp_path, monkeypatch):
    store = Store(tmp_path / "data" / "state.db")
    _record(store, "<a@x>", "news@shop.example")
    store.close()
    heads = [raw_headers("<a@x>", "News <news@shop.example>", date="Sun, 20 Sep 2026 10:00:00 +0000",
                         list_unsubscribe="<https://shop/u>", list_unsubscribe_post="List-Unsubscribe=One-Click"),
             raw_headers("<unknown@x>", "other@x", list_unsubscribe="<https://other/u>")]
    monkeypatch.setattr(imap, "MailBox", lambda *a, **kw: FakeMailBox(heads))
    reconcile.run_reconcile(CFG, CREDS, tmp_path, live=False)
    store = Store(tmp_path / "data" / "state.db")
    assert store.sender("news@shop.example") is None  # a dry run changes nothing
    store.close()
    reconcile.run_reconcile(CFG, CREDS, tmp_path, live=True)
    store = Store(tmp_path / "data" / "state.db")
    assert store.sender("news@shop.example")["unsubscribe"] == ["https://shop/u"]
    assert store.sender("other@x") is None  # not in the log
    assert store.get("<a@x>")["sender_name"] == "News"  # a mail logged before names were kept gets its name
    store.close()


def test_senders_list(tmp_path):
    store = Store(tmp_path / "data" / "state.db")
    links = (["https://shop/u"], True)
    for i in range(3):
        _record(store, f"s{i}", "news@shop.example", unsub=links, name="Old" if i == 0 else "")
    _record(store, "s3", "news@shop.example", category="finanzen", received="2026-09-28T10:00+02:00", name="Shop News")
    _record(store, "o1", "info@club.example", unsub=(["mailto:off@club"], False))
    _record(store, "n1", "friend@example.org")                                   # no link: not listed
    _record(store, "old", "gone@list.example", received="2026-01-01T10:00+01:00", unsub=links)  # too old
    store.set_unsubscribed("info@club.example", "manual")
    store.db.execute("UPDATE senders SET unsubscribed = '2026-09-10T00:00:00' WHERE address = 'info@club.example'")
    store.set_unsubscribed("gone@list.example", "one-click")  # unsubscribed, nothing since: stays listed
    _record(store, "x1", "Alert@Bank-Check.example", category="verdaechtig", unsub=links)
    _record(store, "x2", "info@club.example", category="verdaechtig", received="2026-01-01T10:00+01:00")  # once, long ago
    store.close()
    db = queries.connect(tmp_path)
    try:
        rows = {r["address"]: r for r in queries.senders(db, now=NOW, danger={"verdaechtig", "suspicious"})}
        assert list(rows) == ["news@shop.example", "alert@bank-check.example", "info@club.example", "gone@list.example"]
        shop = rows["news@shop.example"]
        assert (shop["mails"], shop["category"], shop["last"], shop["one_click"]) == (4, "werbung", "2026-09-28T10:00+02:00", 1)
        assert rows["info@club.example"]["since"] == 1 and rows["info@club.example"]["links"] == ["mailto:off@club"]
        assert rows["gone@list.example"]["mails"] == 0 and rows["gone@list.example"]["since"] == 0
        assert shop["name"] == "Shop News" and rows["info@club.example"]["name"] is None  # of the newest mail with one
        assert {a: r["suspicious"] for a, r in rows.items()} == {
            "news@shop.example": 0, "info@club.example": 1, "alert@bank-check.example": 1, "gone@list.example": 0}
        assert queries.senders(db, now=NOW)[1]["suspicious"] == 0  # no dangerous categories given
        only = queries.senders(db, "finanzen", now=NOW)
        assert [(r["address"], r["mails"]) for r in only] == [("news@shop.example", 1)]
    finally:
        db.close()


def _resolve(ip):
    return lambda host, port, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]


def test_one_click_posts_to_public_https_links_only(monkeypatch):
    sent = []

    def post(url, host, address):
        sent.append((url, host, address))
        return SimpleNamespace(status_code=200 if "ok" in url else 410)

    monkeypatch.setattr(unsubscribe, "_post", post)
    monkeypatch.setattr(unsubscribe.socket, "getaddrinfo", _resolve("93.184.215.14"))
    assert unsubscribe.one_click("https://list.example/ok?id=1") == 200
    assert sent == [("https://list.example/ok?id=1", "list.example", "93.184.215.14")]
    with pytest.raises(unsubscribe.UnsubscribeError, match="410"):
        unsubscribe.one_click("https://list.example/gone")
    with pytest.raises(unsubscribe.UnsubscribeError, match="https"):
        unsubscribe.one_click("http://list.example/ok")
    monkeypatch.setattr(unsubscribe.socket, "getaddrinfo", _resolve("192.168.1.1"))
    with pytest.raises(unsubscribe.UnsubscribeError, match="keine"):
        unsubscribe.one_click("https://router.example/ok")
    assert len(sent) == 2


def test_the_request_goes_to_the_address_that_was_checked(monkeypatch):
    """A name server that answers a public address for the check and a private one for the connection (DNS
    rebinding): the name is resolved once, and the connection is made to the checked address."""
    answers = iter(["93.184.215.14", "192.168.1.1"])
    lookups, connected = [], []

    def getaddrinfo(host, port, **kw):
        lookups.append(host)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (next(answers), port))]

    def create_connection(address, *a, **kw):
        connected.append(address)
        raise OSError("no route in the test")

    monkeypatch.setattr(unsubscribe.socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(urllib3_connection, "create_connection", create_connection)
    with pytest.raises(unsubscribe.UnsubscribeError, match="list.example"):
        unsubscribe.one_click("https://list.example/u")
    assert connected == [("93.184.215.14", 443)] and lookups == ["list.example"]


def test_the_next_checked_address_is_tried_when_one_does_not_connect(monkeypatch):
    infos = [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2606:2800:220:1::1", 443, 0, 0)),
             (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.215.14", 443))]
    monkeypatch.setattr(unsubscribe.socket, "getaddrinfo", lambda *a, **kw: infos)
    tried = []

    def post(url, host, address):
        tried.append(address)
        if ":" in address:
            raise unsubscribe.requests.ConnectionError("unreachable")
        return SimpleNamespace(status_code=200)

    monkeypatch.setattr(unsubscribe, "_post", post)
    assert unsubscribe.one_click("https://list.example/u") == 200
    assert tried == ["2606:2800:220:1::1", "93.184.215.14"]


@pytest.fixture
def tls_server(tmp_path, monkeypatch):
    """A local HTTPS server whose certificate is for list.example: what a connection by IP address has to get right
    is the host name in the handshake, the certificate check and the Host header."""
    import http.server
    import ssl
    import subprocess
    import threading

    if not shutil.which("openssl"):
        pytest.skip("openssl is needed to make a test certificate")
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=list.example",
                    "-addext", "subjectAltName=DNS:list.example", "-keyout", str(key), "-out", str(cert)],
                   check=True, capture_output=True)
    seen = {"requests": [], "sni": []}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode()
            seen["requests"].append((self.path, self.headers["Host"], body))
            self.send_response(302 if self.path == "/moved" else 200)
            self.send_header("Location", "http://127.0.0.1:1/elsewhere")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *a):
            pass

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    context.sni_callback = lambda sock, name, ctx: seen["sni"].append(name)
    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(cert))  # this certificate is the one to trust
    monkeypatch.setattr(unsubscribe, "_public", lambda host, port: ["127.0.0.1"])  # (the check itself: see above)
    yield SimpleNamespace(port=server.server_address[1], seen=seen)
    server.shutdown()
    server.server_close()


def test_a_connection_by_address_still_checks_the_host_name(tls_server):
    port = tls_server.port
    assert unsubscribe.one_click(f"https://list.example:{port}/ok?id=7") == 200
    assert tls_server.seen["sni"] == ["list.example"]  # not the IP address
    assert tls_server.seen["requests"] == [("/ok?id=7", f"list.example:{port}", "List-Unsubscribe=One-Click")]
    assert unsubscribe.one_click(f"https://list.example:{port}/moved") == 302  # a redirect is not followed
    assert [r[0] for r in tls_server.seen["requests"]] == ["/ok?id=7", "/moved"]


def test_a_certificate_for_another_name_is_refused(tls_server):
    with pytest.raises(unsubscribe.UnsubscribeError, match="other.example.*(mismatch|match)"):
        unsubscribe.one_click(f"https://other.example:{tls_server.port}/ok")
    assert tls_server.seen["requests"] == []
