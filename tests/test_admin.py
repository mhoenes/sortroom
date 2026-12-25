import logging
import re
import time
from datetime import datetime, timedelta
import tomllib
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from email_sorter import api, imap, jobs, manual
from email_sorter.config import load_mailboxes
from email_sorter.classifier import Decision
from email_sorter.sorter import RunResult
from email_sorter.store import Store
from email_sorter.web import admin
from email_sorter.web import subscriptions as subscriptions_web
from email_sorter.unsubscribe import UnsubscribeError
from email_sorter.web.editing import (EditError, rename_category_key, rename_folder_refs, save_sender_rules,
                                      write_secrets)

from test_editing import MAILBOX, PASSWORD, SHARED


@pytest.fixture
def setup(tmp_path):
    (tmp_path / "config.toml").write_text(SHARED, encoding="utf-8")
    write_secrets(tmp_path / "secrets.toml", "classifier", {"api_key": "k"})
    box_dir = tmp_path / "mailboxes" / "privat"
    box_dir.mkdir(parents=True)
    write_secrets(box_dir / "secrets.toml", "imap", {"user": "u", "password": "p"})
    (box_dir / "mailbox.toml").write_text(MAILBOX.replace(
        'folder = "INBOX/Werbung"', 'folder = "INBOX/Werbung"\nexpired_folder = "INBOX/Werbung/Alt"'), encoding="utf-8")
    store = Store(box_dir / "data" / "state.db")
    store.record(SimpleNamespace(key="<m1@x>", received="2026-09-20T10:00+02:00", sender="Shop@Example.de",
                                 subject="Unsicher", decision=Decision("werbung", 0.4, {"werbung": 0.4}, 0.1, 0.0001),
                                 folder=None, flag=False, expires=None, source="classifier"))
    store.close()
    return tmp_path


def _box(base):
    return load_mailboxes(base, base / "config.toml")["privat"]


def _wait(job_id):
    deadline = time.monotonic() + 5
    while jobs.get(job_id)["status"] == "running" and time.monotonic() < deadline:
        pass
    return jobs.get(job_id)


# ---------------------------------------------------------------- jobs

def test_job_captures_its_log_and_result(setup):
    box = _box(setup)
    logger = __import__("logging").getLogger("email_sorter.test")

    def work():
        logger.info("hallo aus dem Job")
        return RunResult(exit_code=0, live=True, classified=3)

    job = _wait(jobs.start(box, "run", "Lauf", work)["id"])
    assert job["status"] == "done" and job["result"]["classified"] == 3
    assert any("hallo aus dem Job" in line for line in job["log"])
    assert "log" not in jobs.public(job)


def test_job_rejected_when_mailbox_locked(setup):
    from email_sorter.runtime import single_instance
    box = _box(setup)
    with single_instance(box.lock_path) as held:  # a run holds the lock
        assert held
        job = _wait(jobs.start(box, "run", "Lauf", lambda: RunResult(exit_code=0))["id"])
        assert job["status"] == "rejected"


# ---------------------------------------------------------------- manual + editing helpers

def test_move_mail_to_category_without_folder_needs_no_imap(setup, monkeypatch):
    box = _box(setup)
    monkeypatch.setattr(imap, "MailBox", None)  # would fail if IMAP were touched
    save = dict(box.cfg.categories)
    assert manual.target_for(box.cfg, "inbox") is None
    with pytest.raises(manual.ManualError):
        manual.target_for(box.cfg, "gibtsnicht")
    assert manual.move_mail(box.cfg, SimpleNamespace(), box.workspace, "<m1@x>", "inbox") is None
    row = Store(box.workspace / "data" / "state.db").get("<m1@x>")
    assert row["source"] == "manual" and row["confidence"] == 1.0 and row["moved_to"] is None
    assert save == box.cfg.categories


def test_rename_folder_refs(setup):
    box = _box(setup)
    assert rename_folder_refs(box, setup / "config.toml", "INBOX/Werbung", "INBOX/Angebote") == 2
    cat = _box(setup).cfg.categories["werbung"]
    assert cat.folder == "INBOX/Angebote" and cat.expired_folder == "INBOX/Angebote/Alt"
    assert _box(setup).cfg.categories["finanzen"].folder == "INBOX/Finanzen"


def test_rename_category_key_updates_rules(setup):
    shared = setup / "config.toml"
    save_sender_rules(_box(setup), shared, [("@shop.de", "werbung")])
    rename_category_key(_box(setup), shared, "werbung", "angebote")
    cfg = _box(setup).cfg
    assert list(cfg.categories) == ["finanzen", "angebote"] and cfg.categories["angebote"].label == "Werbung"
    assert cfg.sender_rules[0].action == "angebote"
    with pytest.raises(EditError, match="gibt es schon"):
        rename_category_key(_box(setup), shared, "angebote", "finanzen")


# ---------------------------------------------------------------- pages

@pytest.fixture
def client(setup, monkeypatch):
    monkeypatch.setenv("ADMIN_PASSWORD", PASSWORD)
    monkeypatch.setattr(api, "BASE_DIR", setup)
    monkeypatch.setattr(api, "CONFIG_PATH", setup / "config.toml")
    monkeypatch.setattr(api.app.state, "config_path", setup / "config.toml")
    monkeypatch.setattr(api.app.state, "base_dir", setup)
    monkeypatch.setattr(api.app.state, "load_mailboxes", lambda: load_mailboxes(setup, setup / "config.toml"))
    with TestClient(api.app) as c:
        c.post("/login", data={"password": PASSWORD})
        yield c


def _csrf(html):
    return re.search(r'name="csrf" value="([^"]+)"', html).group(1)


def test_maintenance_page_names_its_buttons_after_the_task_and_points_to_the_rules_page(client):
    html = client.get("/ui/m/privat/maintenance").text
    # the real button says what it does, the dry run stays "Probelauf"; no English "Backfill" in the German page
    for label in ("Jetzt sortieren", "Ältere Mails sortieren", "Ordner neu einsortieren", "Daten prüfen",
                  "Jetzt abgleichen", "Regeln anwenden", "Mails verschieben", "Ordner umbenennen", "Schlüssel umbenennen"):
        assert f">{label}</button>" in html, label
    assert ">Lauf</button>" not in html and "Backfill" not in html and "Nachsortieren" in html
    # the dry run hint once on top; the cards are named after what they do
    assert html.count("Jede Aufgabe hat einen Probelauf") == 1 and "Postfach pflegen" in html
    # no deletion rule yet: the link goes to the rules page's card, not to a settings anchor that is gone
    assert 'href="/ui/m/privat/rules#deletion-rules"' in html and "#loeschregeln" not in html
    assert 'placeholder="leer = alle"' in html and 'placeholder="Standard: 200"' in html
    # every task that moves mail asks before it runs for real (six, and the two renames); reconciling changes
    # nothing on the server and doesn't
    assert html.count("onclick='return confirm(") == 8
    reconcile = html.split('action="/ui/m/privat/maintenance/reconcile"')[1].split("</form>")[0]
    assert "confirm(" not in reconcile


def test_maintenance_page_puts_the_everyday_tasks_first_and_folds_the_rest(client, monkeypatch):
    import re
    html = client.get("/ui/m/privat/maintenance").text
    fold = html.index('id="more-tasks"')
    # everyday: sorting, undo (a card of its own, close to the top), looking after the mailbox
    for action in ("maintenance/run", "maintenance/backfill", "maintenance/reconcile", "maintenance/cleanup"):
        assert html.index(f'action="/ui/m/privat/{action}"') < fold, action
    assert html.index('id="undo"') < html.index("Postfach pflegen") < fold
    # seldom: re-sorting a folder, expiry dates, moving a category and the renames are folded, closed
    for action in ("resort", "recheck", "relocate", "rename_folder", "rename_category"):
        assert html.index(f'action="/ui/m/privat/maintenance/{action}"') > fold, action
    assert re.search(r'<details class="more" id="more-tasks" >', html) and "Weitere Aufgaben" in html
    assert 'id="rename-category"' in html  # the Categories page links to it; the script opens the fold for the anchor
    # a link with a category (from the Categories page) comes with the fold open, without needing the script
    assert re.search(r'<details class="more" id="more-tasks" open>', client.get("/ui/m/privat/maintenance?category=werbung").text)

    # recent jobs: below the tasks, with the note that they are kept until the restart; on top while one runs
    job = {"id": "a1", "started": "2026-10-04T10:00:00", "label": "Probe-Job", "status": "done",
           "result": {"ok": True, "live": False}}
    with monkeypatch.context() as m:
        m.setattr(admin.jobs, "recent", lambda box_id, n: [job])
        html = client.get("/ui/m/privat/maintenance").text
        assert html.index("Letzte Jobs") > html.index('id="more-tasks"') and "bis zum nächsten Neustart" in html
        m.setattr(admin.jobs, "recent", lambda box_id, n: [{**job, "id": "a2", "label": "Läuft-Job", "status": "running"}, job])
        html = client.get("/ui/m/privat/maintenance").text
        assert html.index("Letzte Jobs") < html.index('action="/ui/m/privat/maintenance/run"')


def test_maintenance_page_and_run_job(client, monkeypatch):
    calls = []

    def fake_run(cfg, creds, ws, live, limit):
        calls.append((live, limit))
        return RunResult(exit_code=0, live=live, classified=5, moved=4)

    monkeypatch.setattr(admin, "run", fake_run)
    with monkeypatch.context() as m:  # jobs live in memory, so other tests may have left some
        m.setattr(admin.jobs, "recent", lambda box_id, n: [])
        assert "Letzte Jobs" not in client.get("/ui/m/privat/maintenance").text  # no empty card before the first
    html = client.get("/ui/m/privat/maintenance").text
    assert "Wartung · Privat" in html and "Verbindung prüfen" not in html  # checked under the settings now
    r = client.post("/ui/m/privat/maintenance/run", data={"csrf": _csrf(html), "limit": "20"}, follow_redirects=False)
    assert r.status_code == 303 and "/ui/m/privat/jobs/" in r.headers["location"]
    _wait(r.headers["location"].rsplit("/", 1)[1])
    assert calls == [(False, 20)]
    html = client.get(r.headers["location"]).text
    assert "Lauf (Probelauf)" in html and "Würde verschieben" in html
    assert "Lauf (Probelauf)" in client.get("/ui/m/privat/maintenance").text  # listed as recent job
    # "Ausführen" is the second submit button of each task; it posts live=1
    page = client.get("/ui/m/privat/maintenance").text
    assert page.count('>Probelauf</button>') == page.count('name="live" value="1"') == 9  # undo: on the run's page; the deletion rules have one
    r = client.post("/ui/m/privat/maintenance/run", data={"csrf": _csrf(page), "live": "1"}, follow_redirects=False)
    _wait(r.headers["location"].rsplit("/", 1)[1])
    assert calls[-1] == (True, None)
    assert "Jetzt ausführen" not in client.get(r.headers["location"]).text  # already live


def test_dry_run_can_be_started_for_real_from_its_job_page(client, monkeypatch):
    calls = []

    def fake_run(cfg, creds, ws, live, limit):
        calls.append((live, limit))
        return RunResult(exit_code=0, live=live, classified=5, moved=4)

    monkeypatch.setattr(admin, "run", fake_run)
    token = _csrf(client.get("/ui/m/privat/maintenance").text)
    r = client.post("/ui/m/privat/maintenance/run", data={"csrf": token, "limit": "20"}, follow_redirects=False)
    _wait(r.headers["location"].rsplit("/", 1)[1])
    html = client.get(r.headers["location"]).text
    assert "Probelauf abgeschlossen" in html and 'action="/ui/m/privat/maintenance/run"' in html
    assert '<input type="hidden" name="limit" value="20">' in html
    assert "return confirm(\"Sollen 4 Mails jetzt verschoben werden?\")" in html  # the dry run counted four
    form = dict(re.findall(r'<input type="hidden" name="(\w+)" value="([^"]*)">', html.split('class="card rerun"')[1]))
    r = client.post("/ui/m/privat/maintenance/run", data={**form, "live": "1"}, follow_redirects=False)
    _wait(r.headers["location"].rsplit("/", 1)[1])
    assert calls == [(False, 20), (True, 20)]  # same limit, now for real


def _job(client, fn, kind="run", label="Probe-Job", request=None):
    """A job of the mailbox "privat" that runs `fn`, done (or failed) when this returns."""
    box = api.app.state.load_mailboxes()["privat"]
    job = jobs.start(box, kind, label, fn, request=request or {}, needs_lock=False)
    _wait(job["id"])
    return job["id"]


def test_the_job_page_says_what_a_failure_points_to_and_what_took_how_long(client):
    def unreachable():
        raise OSError("[Errno 11001] getaddrinfo failed")

    def model():
        raise RuntimeError("HTTP 401 from the classification endpoint: invalid api key")

    def other():
        raise ValueError("something odd")

    # the mailbox can't be reached: said in words, with the way to the connection; the raw message stays under it
    html = client.get(f"/ui/m/privat/jobs/{_job(client, unreachable)}").text
    assert "Das Postfach ist nicht erreichbar, oder die Anmeldung schlug fehl." in html
    assert 'href="/ui/m/privat/settings#connection"' in html and "getaddrinfo failed" in html
    # the AI service; and an error of its own, without a link
    html = client.get(f"/ui/m/privat/jobs/{_job(client, model)}").text
    assert "Der KI-Dienst antwortet nicht oder lehnt den Schlüssel ab." in html and 'href="/ui/settings#model"' in html
    html = client.get(f"/ui/m/privat/jobs/{_job(client, other)}").text
    assert "Der Job ist fehlgeschlagen." in html and "something odd" in html and "#connection" not in html
    # the header: when it started and how long it took; the status beside it
    assert re.search(r"Gestartet \d\d:\d\d, dauerte (unter 1|\d+) s", html)  # how long depends on the machine
    # a job that was not started shows its own notice only, not the raw English error under it
    box = api.app.state.load_mailboxes()["privat"]
    now = datetime.now().isoformat(timespec="seconds")
    jobs._jobs["rejected00001"] = {"id": "rejected00001", "mailbox": box.id, "kind": "run", "label": "Abgelehnt", "status": "rejected",
                                    "started": now, "finished": now, "request": {}, "result": None,
                                    "error": "another run is active", "log": []}
    html = client.get("/ui/m/privat/jobs/rejected00001").text
    assert "Nicht gestartet" in html and "another run is active" not in html


def test_the_job_page_while_running_and_its_log(client):
    box = api.app.state.load_mailboxes()["privat"]
    now = datetime.now().isoformat(timespec="seconds")
    log = ["10:00:00 INFO    starting", "10:00:01 WARNING a mail could not be read", "10:00:02 ERROR   it failed"]
    jobs._jobs["running00001"] = {"id": "running00001", "mailbox": box.id, "kind": "backfill", "label": "Läuft", "status": "running",
                                   "started": now, "finished": None, "request": {}, "result": None, "error": None, "log": list(log)}
    html = client.get("/ui/m/privat/jobs/running00001").text
    # with the script only the state is fetched; without it the page reloads itself (a noscript meta refresh)
    assert '<noscript><meta http-equiv="refresh" content="3"></noscript>' in html and 'data-running="1"' in html
    assert 'data-url="/ui/m/privat/jobs/running00001/state"' in html and 'data-total="3"' in html
    assert "Läuft … diese Seite aktualisiert sich selbst." in html and 'id="job-last"' in html and "10:00:02 ERROR" in html
    # warnings and errors are marked, so they can be told apart (and filtered); no blank lines between the lines
    assert '<span class="l ">10:00:00 INFO    starting</span><span class="l warn">10:00:01 WARNING' in html
    assert '<span class="l err">10:00:02 ERROR   it failed</span>' in html
    assert "Gestartet" in html and "dauerte" not in html
    # the state: the lines after the first n, with their kind; the status
    state = client.get("/ui/m/privat/jobs/running00001/state?after=1").json()
    assert state["status"] == "running" and state["total"] == 3
    assert [(x["text"][9:16], x["level"]) for x in state["lines"]] == [("WARNING", "warn"), ("ERROR  ", "err")]
    assert client.get("/ui/m/privat/jobs/running00001/state?after=3").json()["lines"] == []
    assert client.get("/ui/m/privat/jobs/nope/state").status_code == 404
    jobs._jobs["running00001"]["status"] = "done"  # finished: the page reloads for the result
    assert client.get("/ui/m/privat/jobs/running00001/state?after=3").json()["status"] == "done"
    # a long log says so at its top
    jobs._jobs["running00001"]["log"] = [*log, "… (more lines in logs/sortroom.log)"]
    assert "Das Protokoll ist nach 400 Zeilen abgeschnitten" in client.get("/ui/m/privat/jobs/running00001").text


def test_an_undo_job_leads_back_to_the_runs_mails_and_a_dry_run_does_not_promise_a_retry(client, monkeypatch):
    html = client.get(f"/ui/m/privat/jobs/{_job(client, lambda: RunResult(exit_code=0, live=True, classified=1, failed=1), kind='undo', request={'run': '2026-10-01T10:00:00'})}").text
    assert 'href="/ui/m/privat/undo?run=2026-10-01T10%3A00%3A00"' in html and "Zu den Mails des Laufs" in html
    assert "werden beim nächsten Lauf erneut versucht" in html  # live: retried
    html = client.get(f"/ui/m/privat/jobs/{_job(client, lambda: RunResult(exit_code=0, live=False, classified=1, failed=1))}").text
    assert "konnten nicht eingeordnet werden" in html and "erneut versucht" not in html  # dry run: nothing is retried


def test_durations_and_errors_of_ui_pages(client):
    from email_sorter import web
    assert [web.duration(s) for s in (0, 12, 185, 3840, 7200)] == ["unter 1 s", "12 s", "3 min 5 s", "1 h 4 min", "2 h"]
    # a UI page that fails is a page of the UI for a browser, with the way on; scripts and the API get JSON as before
    r = client.get("/ui/m/privat/jobs/nope", headers={"Accept": "text/html"})
    assert r.status_code == 404 and "Nicht gefunden" in r.text and "Jobs werden nur bis zum Neustart aufbewahrt" in r.text
    assert 'href="/ui/m/privat/maintenance"' in r.text and 'href="/ui"' in r.text
    r = client.get("/ui/m/privat/jobs/nope")
    assert r.status_code == 404 and r.json() == {"detail": "Unbekannter Job (Jobs werden nur bis zum Neustart aufbewahrt)"}
    assert client.get("/ui/m/nirgends/mails", headers={"Accept": "text/html"}).status_code == 404


def test_no_live_rerun_after_failed_dry_run(client, monkeypatch):
    monkeypatch.setattr(admin, "run", lambda cfg, creds, ws, live, limit: RunResult(exit_code=1, live=live))
    token = _csrf(client.get("/ui/m/privat/maintenance").text)
    r = client.post("/ui/m/privat/maintenance/run", data={"csrf": token}, follow_redirects=False)
    _wait(r.headers["location"].rsplit("/", 1)[1])
    assert "Jetzt ausführen" not in client.get(r.headers["location"]).text


def test_maintenance_validation_errors(client):
    token = _csrf(client.get("/ui/m/privat/maintenance").text)
    r = client.post("/ui/m/privat/maintenance/backfill", data={"csrf": token, "since": "2999-01-01"})
    assert "Zukunft" in r.text
    r = client.post("/ui/m/privat/maintenance/rename_category", data={"csrf": token, "old": "werbung",
                                                                       "new": "finanzen"})
    assert "schon vergeben" in r.text
    r = client.post("/ui/m/privat/maintenance/rename_category", data={"csrf": token, "old": "werbung", "new": "inbox"})
    assert "„inbox“ ist reserviert" in r.text
    assert client.post("/ui/m/privat/maintenance/nix", data={"csrf": token}).status_code == 404


def test_mail_actions(client, setup, monkeypatch):
    moves = []
    monkeypatch.setattr(admin, "move_mail", lambda cfg, creds, ws, key, cat: moves.append((key, cat)) or "INBOX/Werbung")
    html = client.get("/ui/m/privat/mails?period=all&key=%3Cm1%40x%3E").text
    assert "Übernehmen: nach Werbung" in html and "alle von @example.de" in html
    assert ">Werbung</option>" in html and "Werbung → Werbung" not in html  # target named once
    token = _csrf(html)
    r = client.post("/ui/m/privat/mails/action", data={"csrf": token, "key": "<m1@x>", "action": "accept",
                                                       "category": "werbung", "back": "period=all"})
    assert "Verschoben nach INBOX/Werbung" in r.text and moves == [("<m1@x>", "werbung")]
    r = client.post("/ui/m/privat/mails/action", data={"csrf": token, "key": "<m1@x>", "action": "move",
                                                       "category": "", "back": "period=all"})
    assert "Bitte eine Kategorie wählen." in r.text and len(moves) == 1  # "Correct" with nothing chosen
    # the star, and the way to the sender's other mails
    stars = []
    monkeypatch.setattr(admin, "set_star", lambda cfg, creds, ws, key, on: stars.append((key, on)))
    assert 'name="starred" value="1"' in html and 'aria-pressed="false"' in html
    assert 'href="/ui/m/privat/mails?q=Shop%40Example.de&amp;period=all">alle von diesem Absender</a>' in html
    r = client.post("/ui/m/privat/mails/action", data={"csrf": token, "key": "<m1@x>", "action": "star",
                                                       "starred": "1", "back": "period=all&key=%3Cm1%40x%3E"})
    assert "Stern gesetzt." in r.text and stars == [("<m1@x>", True)] and "<h2>Unsicher</h2>" in r.text
    r = client.post("/ui/m/privat/mails/action", data={"csrf": token, "key": "<m1@x>", "action": "star",
                                                       "starred": "", "back": "period=all&key=%3Cm1%40x%3E"})
    assert "Stern entfernt." in r.text and stars[-1] == ("<m1@x>", False)
    r = client.post("/ui/m/privat/mails/action", data={"csrf": token, "key": "<m1@x>", "action": "rule",
                                                       "match": "@example.de", "category": "werbung"})
    assert "Absender-Regel für @example.de gespeichert" in r.text and len(moves) == 1
    assert [(x.match, x.action) for x in _box(setup).cfg.sender_rules][-1] == ("@example.de", "werbung")


def test_several_mails_at_once_from_the_mails_page(client, setup, monkeypatch):
    from email_sorter import manual
    store = Store(setup / "mailboxes" / "privat" / "data" / "state.db")
    for key, hours in (("<m2@x>", 1), ("<m3@x>", 2)):
        store.record(SimpleNamespace(key=key, received=(datetime.now().astimezone() - timedelta(hours=hours)).isoformat(timespec="minutes"),
                                     sender="shop@example.de", subject=f"Mail {key}", decision=Decision("werbung", 0.4, {}, 0.1, 0.0),
                                     folder=None, flag=False, expires=None, source="classifier"))
    store.set_gone(["<m3@x>"], True)  # deleted: no box
    store.close()
    html = client.get("/ui/m/privat/mails?period=all").text
    # a box per mail, all of them in the form of the bar, and a box for all of the page
    assert html.count('name="key" value="&lt;m1@x&gt;" form="batch"') == 1 and 'name="key" value="&lt;m2@x&gt;" form="batch"' in html
    assert 'class="pick-all"' in html and 'action="/ui/m/privat/mails/batch"' in html
    assert ">Vorschläge übernehmen</button>" in html and ">Stern entfernen</button>" in html and "Verschieben nach …" in html
    assert 'name="back" value="period=all&amp;page=1"' in html
    # a deleted mail can't be acted on: it is in the list when asked for, without a box
    deleted = client.get("/ui/m/privat/mails?period=all&gone=1").text
    assert "Mail &lt;m3@x&gt;" in deleted and 'value="&lt;m3@x&gt;" form="batch"' not in deleted
    token = _csrf(html)
    calls = []

    def outcome(keys, how=manual.MOVED):
        return {k: (manual.GONE if k == "<m2@x>" else how) for k in keys}

    monkeypatch.setattr(admin, "accept_mails", lambda cfg, creds, ws, keys: calls.append(("accept", list(keys))) or outcome(keys))
    monkeypatch.setattr(admin, "move_mails", lambda cfg, creds, ws, wanted: calls.append(("move", dict(wanted))) or outcome(wanted))
    monkeypatch.setattr(admin, "set_stars", lambda cfg, creds, ws, keys, on: calls.append(("star" if on else "unstar", list(keys))) or outcome(keys))

    def post(**data):
        return client.post("/ui/m/privat/mails/batch", data={"csrf": token, "back": "period=all&page=1", **data},
                           follow_redirects=False)

    # accepting: one sentence says what happened; what was not found stays chosen (and the page says so, not hiding)
    r = client.post("/ui/m/privat/mails/batch", data={"csrf": token, "back": "period=all&page=1", "action": "accept",
                                                       "key": ["<m1@x>", "<m2@x>"]}, follow_redirects=False)
    assert calls == [("accept", ["<m1@x>", "<m2@x>"])]
    assert r.headers["location"] == "/ui/m/privat/mails?period=all&page=1&pick=%3Cm2%40x%3E"
    page = client.get(r.headers["location"]).text
    assert "1 Mail verschoben, 1 nicht gefunden (gelöscht oder von Hand verschoben?)." in page and 'class="banner warn"' in page
    assert 'value="&lt;m2@x&gt;" form="batch" checked' in page and 'value="&lt;m1@x&gt;" form="batch" checked' not in page
    # moving to a category or the inbox, stars
    client.post("/ui/m/privat/mails/batch", data={"csrf": token, "action": "move", "category": "finanzen", "key": ["<m1@x>"]})
    client.post("/ui/m/privat/mails/batch", data={"csrf": token, "action": "move", "category": "inbox", "key": ["<m1@x>", "<m1@x>"]})
    r = client.post("/ui/m/privat/mails/batch", data={"csrf": token, "action": "star", "key": ["<m1@x>"]}, follow_redirects=True)
    assert "Stern bei 1 Mail gesetzt." in r.text
    r = client.post("/ui/m/privat/mails/batch", data={"csrf": token, "action": "unstar", "key": ["<m1@x>"]}, follow_redirects=True)
    assert "Stern von 1 Mail entfernt." in r.text
    assert calls[1:] == [("move", {"<m1@x>": "finanzen"}), ("move", {"<m1@x>": "inbox"}),  # a key twice: once
                         ("star", ["<m1@x>"]), ("unstar", ["<m1@x>"])]
    n = len(calls)
    # nothing chosen, an unknown action, no category: said, nothing done
    assert "Bitte mindestens eine Mail auswählen." in client.post("/ui/m/privat/mails/batch", data={"csrf": token, "action": "accept"}, follow_redirects=True).text
    assert "Unbekannte Aktion." in client.post("/ui/m/privat/mails/batch", data={"csrf": token, "action": "x", "key": "<m1@x>"}, follow_redirects=True).text
    assert "Bitte eine Kategorie wählen." in client.post("/ui/m/privat/mails/batch", data={"csrf": token, "action": "move", "category": "gibtsnicht", "key": "<m1@x>"}, follow_redirects=True).text
    assert len(calls) == n
    # the sentence for the other outcomes
    assert admin._batch_text("accept", {"a": manual.MOVED, "b": manual.MOVED, "c": manual.SORTED, "d": manual.NO_FOLDER, "e": manual.UNCHANGED}) == (
        "2 Mails verschoben, 1 ist schon dort, 2 blieben, wie sie sind (schon einsortiert, oder ihre Kategorie hat keinen Ordner).", "ok")
    text, tone = admin._batch_text("move", {"a": manual.FAILED + ":the server said no", "b": manual.UNKNOWN})
    assert tone == "warn" and "1 nicht gefunden" in text and "1 fehlgeschlagen: the server said no" in text


def test_reviewing_from_the_overview(client, setup, monkeypatch):
    moves = []
    monkeypatch.setattr(admin, "move_mail", lambda cfg, creds, ws, key, cat: moves.append((key, cat)) or "INBOX/Werbung")
    store = Store(setup / "mailboxes" / "privat" / "data" / "state.db")
    now = datetime.now().astimezone()
    store.record_run("run", None, now.replace(tzinfo=None), now.replace(tzinfo=None), RunResult(exit_code=0, live=True))
    store.set_gone(["<m1@x>"], True)  # the fixture's uncertain mail, deleted
    store.db.commit()
    html = client.get("/ui/m/privat").text
    assert "Nichts zu prüfen." in html  # runs, but nothing uncertain
    for key, cat, hours in (("<u1@x>", "werbung", 1), ("<u2@x>", "inbox_only", 2)):
        store.record(SimpleNamespace(key=key, received=(now - timedelta(hours=hours)).isoformat(timespec="minutes"),
                                     sender="shop@example.de", subject=key, decision=Decision(cat, 0.4, {cat: 0.4}, 0.1, 0.0),
                                     folder=None, flag=False, expires=None, source="classifier"))
    store.close()
    html = client.get("/ui/m/privat").text
    # going through them starts at the newest; a suggestion with a folder can be accepted right here
    assert 'class="btn small primary" href="/ui/m/privat/mails?uncertain=1&amp;period=30d&amp;key=%3Cu1%40x%3E">Prüfung starten' in html
    assert html.count('name="to" value="overview"') == 1  # only the one with a folder
    r = client.post("/ui/m/privat/mails/action", follow_redirects=False, data={
        "csrf": _csrf(html), "key": "<u1@x>", "action": "accept", "category": "werbung", "to": "overview"})
    assert r.headers["location"] == "/ui/m/privat" and moves == [("<u1@x>", "werbung")]
    assert "„&lt;u1@x&gt;“: Verschoben nach INBOX/Werbung." in client.get(r.headers["location"]).text


def test_accepting_a_mail_opens_the_next_one(client, setup, monkeypatch):
    monkeypatch.setattr(admin, "move_mail", lambda cfg, creds, ws, key, cat: "INBOX/Werbung")
    store = Store(setup / "mailboxes" / "privat" / "data" / "state.db")
    for key, received in (("<m2@x>", "2026-09-19T10:00+02:00"), ("<m3@x>", "2026-09-18T10:00+02:00")):
        store.record(SimpleNamespace(key=key, received=received, sender="shop@example.de", subject=key,
                                     decision=Decision("werbung", 0.4, {"werbung": 0.4}, 0.1, 0.0001),
                                     folder=None, flag=False, expires=None, source="classifier"))
    store.close()
    html = client.get("/ui/m/privat/mails?uncertain=1&period=all&key=%3Cm2%40x%3E").text  # the middle one
    assert 'data-nav="prev" href="/ui/m/privat/mails?period=all&amp;uncertain=1&amp;page=1&amp;key=%3Cm1%40x%3E"' in html
    assert 'data-nav="next" href="/ui/m/privat/mails?period=all&amp;uncertain=1&amp;page=1&amp;key=%3Cm3%40x%3E"' in html
    then = re.search(r'name="then" value="([^"]+)"', html).group(1).replace("&amp;", "&")
    assert then.endswith("key=%3Cm3%40x%3E")  # accepting goes on to the next one
    r = client.post("/ui/m/privat/mails/action", follow_redirects=False, data={
        "csrf": _csrf(html), "key": "<m2@x>", "action": "accept", "category": "werbung", "then": then,
        "back": "uncertain=1&period=all&page=1&key=%3Cm2%40x%3E"})
    assert r.headers["location"] == f"/ui/m/privat/mails?{then}"
    html = client.get(r.headers["location"]).text
    # what happened shows in the details of the mail that is open now, not at the top of the page
    notice = re.search(r'<div class="banner ok notice" role="status">([^<]+)</div>', html)
    assert notice and notice.group(1) == "„&lt;m2@x&gt;“: Verschoben nach INBOX/Werbung."
    assert html.count("Verschoben nach") == 1 and "<h2>&lt;m3@x&gt;</h2>" in html
    # the last one in the list has no next: accepting it goes back to the one before
    html = client.get("/ui/m/privat/mails?uncertain=1&period=all&key=%3Cm3%40x%3E").text
    assert 'data-nav="next"' not in html
    assert re.search(r'name="then" value="([^"]+)"', html).group(1).endswith("key=%3Cm2%40x%3E")


def test_add_mailbox(client, setup):
    html = client.get("/ui/mailboxes/new").text
    form = {"csrf": _csrf(html), "name": "Gmail", "imap_host": "imap.gmail.com", "imap_port": "993",
            "source_folder": "INBOX", "imap_user": "me@gmail.com", "imap_password": "app-pw", "template": "privat"}
    r = client.post("/ui/mailboxes/new", data=form, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/ui/m/gmail/settings"
    raw = tomllib.loads((setup / "mailboxes" / "gmail" / "mailbox.toml").read_text(encoding="utf-8"))
    assert set(raw["imap"]) == {"host", "port", "source_folder"} and set(raw["categories"]) == {"finanzen", "werbung"}
    secrets = tomllib.loads((setup / "mailboxes" / "gmail" / "secrets.toml").read_text(encoding="utf-8"))
    assert secrets["imap"] == {"user": "me@gmail.com", "password": "app-pw"}
    html = client.get(r.headers["location"]).text
    assert "Postfach angelegt" in html and "gespeichert" in html and "app-pw" not in html
    r = client.post("/ui/mailboxes/new", data=form, follow_redirects=False)  # same name again: next free folder
    assert r.status_code == 303 and r.headers["location"] == "/ui/m/gmail-2/settings"


def test_add_mailbox_steps_are_numbered_and_google_starts_with_its_steps(client):
    html = client.get("/ui/mailboxes/new").text
    # three steps: server and login are one ("Connection"), the server only for an IMAP login with password
    assert "1 · Postfach" in html and "2 · Verbindung" in html and "3 · Kategorien" in html
    assert "2 · Zugangsdaten" not in html and html.count("<h2>") == 3
    assert '<h3 class="subhead" data-auth="password">Server</h3>' in html
    # Google: the steps come first, before the fields; the guide is a link
    steps = html.split('<ol class="setup-steps" data-auth="google">')[1].split("</ol>")[0]
    assert "Schritt-für-Schritt-Anleitung im Wiki</a>" in steps and "/wiki/Gmail" in steps
    assert "Client-ID und Client-Secret der App unten eintragen." in steps
    assert html.index('class="setup-steps"') < html.index('name="oauth_client_id"')


def test_add_mailbox_folder_line_categories_default_cancel_and_api_key(client, setup):
    html = client.get("/ui/mailboxes/new").text
    # the folder name: a quiet line under the display name, no field of its own
    assert 'class="static mono"' not in html
    assert 'Ordner auf dem Server: <span class="mono">mailboxes/<span id="box-id">…</span></span>' in html
    # the standard categories are the default; a copy of a mailbox the second choice, in its own group
    assert '<option value="_example_de" selected>' in html and "Kopie eines Postfachs" in html
    assert html.index('value="_example_de"') < html.index("<optgroup") < html.index('<option value="privat"')
    # the Gmail note only for Gmail; Cancel with the form's button, not in the header
    assert '<p class="muted hint" data-auth="google">Bei Gmail (imap.gmail.com)' in html
    assert html.index("Postfach anlegen") < html.index(">Abbrechen</a>") and "<h1>Postfach hinzufügen</h1>" in html
    assert html.count(">Abbrechen</a>") == 1
    # with the AI service's key the page says nothing; without it: said, with the way
    assert "noch kein API-Schlüssel" not in html
    (setup / "secrets.toml").unlink()
    html = client.get("/ui/mailboxes/new").text
    assert "noch kein API-Schlüssel gespeichert" in html and 'href="/ui/settings#model">Globale Einstellungen</a>' in html
    # an error that isn't at a field is gone once the type changes (the script removes what is marked)
    r = client.post("/ui/mailboxes/new", data={"csrf": _csrf(html), "kind": "bogus", "name": "X"})
    assert r.status_code == 422 and 'role="alert" data-stale-on-type' in r.text


def test_add_mailbox_check_connection_without_creating_and_errors_at_their_fields(client, setup, monkeypatch):
    seen = []

    def fake_check(cfg, creds, out):
        seen.append((cfg.imap_host, cfg.imap_port, cfg.source_folder, creds.imap_user, creds.imap_password))
        for line in ("IMAP  imap.neu.example:993 as me@neu.example", "  OK - INBOX has 12 mails, folder separator is '/'",
                     "  target folders:", "    finanzen             -> Finanzen  (will be created on first live run)"):
            out(line)
        return True

    monkeypatch.setattr(admin, "check_imap", fake_check)
    html = client.get("/ui/mailboxes/new").text
    # the button for an IMAP login with password; required fields are marked, the script sets "required" by type
    assert 'formaction="/ui/mailboxes/new/test"' in html and 'data-require="password"' in html
    assert html.count('<span class="req"') >= 6 and "Legt nichts an." in html
    before = sorted(p.name for p in (setup / "mailboxes").iterdir())
    form = {"csrf": _csrf(html), "kind": "imap", "name": "Neu", "imap_host": "imap.neu.example", "imap_port": "993",
            "source_folder": "INBOX", "imap_user": "me@neu.example", "imap_password": "pw", "template": "privat"}
    r = client.post("/ui/mailboxes/new/test", data=form, headers={"Accept": "application/json"})
    answer = r.json()
    assert answer["tone"] == "ok" and answer["text"] == "Die Verbindung funktioniert." and answer["field"] is None
    assert seen == [("imap.neu.example", 993, "INBOX", "me@neu.example", "pw")]
    assert "OK - INBOX has 12 mails" in answer["details"] and "finanzen" not in answer["details"]  # not the folders
    assert sorted(p.name for p in (setup / "mailboxes").iterdir()) == before  # nothing created
    # a value to fix is named: the page marks that field
    for change, field in (({"imap_host": ""}, "imap_host"), ({"imap_password": ""}, "imap_password"),
                          ({"imap_user": ""}, "imap_user"), ({"imap_port": "99999"}, "imap_port")):
        answer = client.post("/ui/mailboxes/new/test", data={**form, **change}, headers={"Accept": "application/json"}).json()
        assert answer["tone"] == "err" and answer["field"] == field, (change, answer)
    answer = client.post("/ui/mailboxes/new/test", data={**form, "kind": "gmail"}, headers={"Accept": "application/json"}).json()
    assert answer["tone"] == "err" and "Anmeldung" in answer["text"] and len(seen) == 1
    # without the script the page comes back with the answer, the form as it was and no password in it
    html = client.post("/ui/mailboxes/new/test", data=form).text
    assert "Die Verbindung funktioniert." in html and 'value="me@neu.example"' in html and 'value="pw"' not in html
    # a failed creation shows its error at the field, not in a banner on top
    r = client.post("/ui/mailboxes/new", data={**form, "imap_host": ""})
    assert r.status_code == 422 and 'id="error-imap_host"' in r.text and 'aria-invalid="true"' in r.text
    assert 'class="banner err"' not in r.text
    assert sorted(p.name for p in (setup / "mailboxes").iterdir()) == before


def test_shared_settings(client, setup):
    html = client.get("/ui/settings").text
    assert "example/model-1" in html and 'name="api_key"' in html
    form = {"csrf": _csrf(html), "endpoint": "https://example.invalid/decisions", "model": "example/model-2",
            "max_body_chars": "4000", "timeout_seconds": "30",
            "min_interval_seconds": "0,5"}
    r = client.post("/ui/settings", data=form, follow_redirects=False)
    assert r.status_code == 303
    cfg = _box(setup).cfg
    assert cfg.classifier_model == "example/model-2" and cfg.max_body_chars == 4000 and cfg.min_interval_seconds == 0.5
    r = client.post("/ui/settings", data={**form, "endpoint": "http://unsicher"})
    assert r.status_code == 422 and "https" in r.text



def test_log_out_everywhere(client, setup):
    other = TestClient(api.app)  # a second browser, logged in as well
    other.post("/login", data={"password": PASSWORD})
    assert other.get("/ui", follow_redirects=False).status_code == 200
    html = client.get("/ui/settings").text
    assert "Überall abmelden" in html
    r = client.post("/ui/sessions/end", data={"csrf": _csrf(html)}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"
    for browser in (client, other):  # both are logged out, the cookie of the other one no longer counts
        assert browser.get("/ui", follow_redirects=False).status_code == 303
    assert "sessions_ended" in tomllib.loads((setup / "secrets.toml").read_text(encoding="utf-8"))["ui"]
    other.post("/login", data={"password": PASSWORD})  # logging in again works at once
    assert other.get("/ui", follow_redirects=False).status_code == 200
    other.close()


def test_set_expiry_by_hand(client, setup):
    html = client.get("/ui/m/privat/mails?period=all&key=%3Cm1%40x%3E").text
    token = _csrf(html)
    assert 'name="expires"' in html and "Werbung/Alt" in html  # help names the category's expired folder
    r = client.post("/ui/m/privat/mails/action", data={"csrf": token, "key": "<m1@x>", "action": "expiry",
                                                       "expires": "2020-01-31"})
    assert "Gültig bis 31.01.2020 gespeichert" in r.text and "INBOX/Werbung/Alt" in r.text
    store = Store(setup / "mailboxes" / "privat" / "data" / "state.db")
    assert store.get("<m1@x>")["expires"] == "2020-01-31"
    store.close()
    r = client.post("/ui/m/privat/mails/action", data={"csrf": token, "key": "<m1@x>", "action": "expiry",
                                                       "clear": "1"})
    assert "Ablaufdatum entfernt" in r.text
    r = client.post("/ui/m/privat/mails/action", data={"csrf": token, "key": "<m1@x>", "action": "expiry",
                                                       "expires": "kein-datum"})
    assert "gültiges Datum" in r.text


def test_add_gmail_mailbox_uses_top_level_labels(client, setup):
    html = client.get("/ui/mailboxes/new").text
    form = {"csrf": _csrf(html), "name": "Gmail", "id": "gmail", "imap_host": "imap.gmail.com", "imap_port": "993",
            "source_folder": "INBOX", "imap_user": "me@gmail.com", "imap_password": "app-pw", "template": "privat"}
    assert client.post("/ui/mailboxes/new", data=form, follow_redirects=False).status_code == 303
    raw = tomllib.loads((setup / "mailboxes" / "gmail" / "mailbox.toml").read_text(encoding="utf-8"))
    assert raw["categories"]["werbung"]["folder"] == "Werbung"
    assert raw["categories"]["werbung"]["expired_folder"] == "Werbung/Alt"
    assert raw["categories"]["finanzen"]["folder"] == "Finanzen"
    privat = tomllib.loads((setup / "mailboxes" / "privat" / "mailbox.toml").read_text(encoding="utf-8"))
    assert privat["categories"]["werbung"]["folder"] == "INBOX/Werbung"  # the template is untouched


def test_first_mailbox_from_the_example(client, setup):
    import shutil

    shutil.rmtree(setup / "mailboxes")
    assert "Noch kein Postfach" in client.get("/ui").text
    html = client.get("/ui/mailboxes/new").text
    assert 'value="_example_de" selected' in html and "Standard-Kategorien, Deutsch" in html  # UI language first
    assert 'value="_example_en"' in html and "Standard-Kategorien, English" in html
    form = {"csrf": _csrf(html), "name": "Privat", "id": "privat", "imap_host": "imap.example.com", "imap_port": "993",
            "source_folder": "INBOX", "imap_user": "u", "imap_password": "p", "template": "_example_de"}
    assert client.post("/ui/mailboxes/new", data=form, follow_redirects=False).status_code == 303
    box = _box(setup)
    assert box.name == "Privat" and "werbung" in box.cfg.categories and box.cfg.schedule_enabled
    assert box.cfg.sender_rules == ()


def test_undo_page_choose_by_target_back_where_and_afterwards(client, setup):
    started = datetime(2026, 9, 30, 10, 0, 0)
    store = Store(setup / "mailboxes" / "privat" / "data" / "state.db")
    store.track(started)
    recent = (datetime.now().astimezone() - timedelta(days=1)).isoformat(timespec="minutes")
    for key, cat, folder, received, flag in (("<a@x>", "werbung", "INBOX/Werbung", recent, True),
                                            ("<b@x>", "werbung", "INBOX/Werbung", recent, False),
                                            ("<c@x>", "finanzen", "INBOX/Finanzen", "2026-01-05T10:00+01:00", False)):
        store.record(SimpleNamespace(key=key, received=received, sender="a@b.de", subject=key,
                                     decision=Decision(cat, 0.9, {}, 0.1, 0.0001), folder=folder, flag=flag,
                                     expires=None))
    store.record_run("run", None, started, started, RunResult(exit_code=0, live=True, classified=3, moved=3))
    store.close()
    html = client.get("/ui/m/privat/undo?run=2026-09-30T10%3A00%3A00").text
    # what the run did, and choosing just the mails of one target
    assert "2 nach Werbung, 1 nach Finanzen" in html
    assert 'data-pick="INBOX/Werbung" aria-pressed="false">Werbung (2)</button>' in html
    assert 'data-pick="INBOX/Finanzen" aria-pressed="false">Finanzen (1)</button>' in html
    # where undoing takes them, and the star it removes
    assert "Zurück: von → nach" in html and "Werbung → <b>Posteingang</b>" in html and "Stern wird entfernt" in html
    # afterwards: a visible choice; the old mail can't be picked up by the next run
    assert 'name="sort_again" value="" checked' in html and 'name="sort_again" value="1">' in html
    assert "1 der Mails ist älter als 7 Tage" in html


def test_undo_a_run_from_the_run_log(client, setup, monkeypatch):
    started = datetime(2026, 9, 30, 10, 0, 0)
    store = Store(setup / "mailboxes" / "privat" / "data" / "state.db")
    store.track(started)
    store.record(SimpleNamespace(key="<m2@x>", received="2026-09-20T10:00+02:00", sender="a@b.de", subject="Rechnung",
                                 decision=Decision("werbung", 0.9, {}, 0.1, 0.0001), folder="INBOX/Werbung",
                                 flag=False, expires=None))
    store.record_run("run", None, started, started, RunResult(exit_code=0, live=True, classified=1, moved=1))
    store.close()
    calls = []

    def fake_undo(cfg, creds, ws, run, live, sort_again, keys=None):
        calls.append((run, live, sort_again, keys))
        return {"ok": True, "live": live, "exit_code": 0, "moved": 1, "summary": "1 Mail(s) zurückverschoben"}

    monkeypatch.setattr(admin, "run_undo", fake_undo)
    link = "/ui/m/privat/undo?run=2026-09-30T10%3A00%3A00"
    # in the folded list of runs; coming from the Overview the page's button goes back there
    assert f'href="{link}&amp;from=overview">Rückgängig …</a>' in client.get("/ui/m/privat").text
    assert 'href="/ui/m/privat">Zur Übersicht</a>' in client.get(link + "&from=overview").text
    assert 'href="/ui/m/privat/maintenance">Zur Wartung</a>' in client.get(link).text
    html = client.get("/ui/m/privat/maintenance").text  # the run can be picked there too
    assert '<option value="2026-09-30T10:00:00">' in html and 'action="/ui/m/privat/undo"' in html
    html = client.get(link).text                          # its page lists the mails, all chosen
    assert "Rechnung" in html and "a@b.de" in html
    assert 'name="key" value="&lt;m2@x&gt;" data-target="INBOX/Werbung" checked' in html
    assert "1 lässt sich noch rückgängig machen" in html
    assert "Möglich" not in html  # a mail that can go back says nothing: its box does
    # for real only after a question with how many (the page's script); "All" for the box on a phone
    assert 'data-confirm-one="{n} Mail jetzt dorthin zurückverschieben, wo sie herkam?' in html
    assert 'data-confirm-many="{n} Mails jetzt dorthin zurückverschieben, wo sie herkamen?' in html
    assert '<label for="pick-all" class="pick-all-label">Alle</label>' in html
    form = {"csrf": _csrf(html), "run": "2026-09-30T10:00:00", "chosen": "1", "sort_again": "1"}
    r = client.post("/ui/m/privat/maintenance/undo", data=form, follow_redirects=False)  # none ticked
    assert r.status_code == 303 and r.headers["location"] == "/ui/m/privat/undo?run=2026-09-30T10%3A00%3A00"
    assert "Bitte mindestens eine Mail auswählen" in client.get(r.headers["location"]).text
    r = client.post("/ui/m/privat/maintenance/undo", data={**form, "key": "<m2@x>"}, follow_redirects=False)
    _wait(r.headers["location"].rsplit("/", 1)[1])
    assert calls == [("2026-09-30T10:00:00", False, True, ["<m2@x>"])]
    page = client.get(r.headers["location"]).text
    assert "Lauf vom 30.09." in page and "1 Mail (Probelauf)" in page and "zurückverschoben" in page
    assert 'name="keys"' in page  # "run it for real" undoes the same chosen mails
    assert "Jetzt ausführen" in page  # the dry run can be run for real with the same choice
    assert "1 Mail jetzt dorthin zur\\u00fcckverschieben, wo sie herkam?" in page  # after a question there too (as JSON)


def test_senders_page_without_senders(client):
    html = client.get("/ui/m/privat/subscriptions").text
    assert "Kein Absender mit Abmelde-Link" in html and 'name="category"' not in html  # nothing to filter yet
    html = client.get("/ui/m/privat/subscriptions?category=werbung").text                   # a filter set: it stays
    assert "Kein Absender dieser Kategorie" in html and 'name="category"' in html


def test_senders_page_and_unsubscribe(client, setup, monkeypatch):
    store = Store(setup / "mailboxes" / "privat" / "data" / "state.db")
    for key, sender, links in (("<n1@x>", "news@shop.example", (["https://shop.example/u"], True)),
                               ("<n2@x>", "club@verein.example", (["mailto:off@verein.example"], False))):
        store.record(SimpleNamespace(key=key, received=datetime.now().astimezone().isoformat(timespec="minutes"),
                                     sender=sender, subject="Angebot", decision=Decision("werbung", 0.9, {}, 0.1, 0.0),
                                     folder="INBOX/Werbung", flag=False, expires=None, unsubscribe=links))
    store.close()
    sent = []
    monkeypatch.setattr(subscriptions_web, "one_click", lambda url: sent.append(url) or 200)

    html = client.get("/ui/m/privat/subscriptions").text
    assert "Abonnements · Privat" in html and 'href="/ui/m/privat/subscriptions" aria-current="page"' in html
    assert "news@shop.example" in html and "Von news@shop.example abmelden? Sortroom schickt die Abmeldung an shop.example." in html
    # one Unsubscribe per sender: here the mail, then noting it
    assert 'href="mailto:off@verein.example" data-unsub' in html and "Als abgemeldet markieren" in html
    assert '<option value="" selected>Zu erledigen (2)</option>' in html and "Abgemeldet (0)" in html
    # what Unsubscribe does: a tip at its column, no paragraph below the list; on a phone "1 Mail", not "1"
    assert 'data-tip="Bietet der Absender die One-Click-Abmeldung an' in html and "RFC 8058" not in html
    assert '<span class="num-long">1 Mail</span>' in html and "Wird abgemeldet" in html
    assert "Kein Absender mit diesem Status" in client.get("/ui/m/privat/subscriptions?status=done").text
    token = _csrf(html)
    r = client.post("/ui/m/privat/subscriptions/action", data={"csrf": token, "address": "news@shop.example",
                                                          "action": "unsubscribe", "category": "werbung", "status": ""})
    assert sent == ["https://shop.example/u"] and "Von news@shop.example abgemeldet" in r.text
    assert "/subscriptions?category=werbung&at=news%40shop.example#s-" in str(r.url)  # back at the row
    assert "Zu erledigen (1)" in r.text and 'class="status-note"' not in r.text  # done: no longer in "To do"
    html = client.get("/ui/m/privat/subscriptions?status=done").text
    assert '<span class="pill ok">Abgemeldet</span>' in html and '<span class="status-note">am ' in html
    assert "club@verein.example" not in html and "Nicht abgemeldet" in html
    r = client.post("/ui/m/privat/subscriptions/action", data={"csrf": token, "address": "club@verein.example",
                                                          "action": "unsubscribe"})
    assert "bietet keine One-Click-Abmeldung" in r.text and len(sent) == 1
    client.post("/ui/m/privat/subscriptions/action", data={"csrf": token, "address": "club@verein.example", "action": "mark"})
    store = Store(setup / "mailboxes" / "privat" / "data" / "state.db")
    assert store.sender("club@verein.example")["method"] == "manual"
    assert store.sender("news@shop.example")["method"] == "one-click"
    store.close()
    r = client.post("/ui/m/privat/subscriptions/action", data={"csrf": token, "address": "news@shop.example",
                                                          "action": "reset", "status": "done"})
    assert "nicht mehr als abgemeldet markiert" in r.text and "/subscriptions?status=done&at=" in str(r.url)
    html = client.get("/ui/m/privat/subscriptions").text
    assert "news@shop.example" in html and "club@verein.example" not in html

    # mail after unsubscribing: on top, also in "To do"
    store = Store(setup / "mailboxes" / "privat" / "data" / "state.db")
    store.db.execute("UPDATE senders SET unsubscribed = '2020-01-01T00:00:00' WHERE address = 'club@verein.example'")
    store.db.commit()
    store.close()
    html = client.get("/ui/m/privat/subscriptions").text
    assert html.index("club@verein.example") < html.index("news@shop.example") and "1 Mail seitdem" in html
    assert "Mails trotz Abmeldung (1)" in html


def test_subscriptions_search_rules_and_the_row_of_an_action(client, setup):
    store = Store(setup / "mailboxes" / "privat" / "data" / "state.db")
    for key, sender, name in (("<n1@x>", "news@shop.example", "Shop News"), ("<n2@x>", "club@verein.example", "")):
        store.record(SimpleNamespace(key=key, received=datetime.now().astimezone().isoformat(timespec="minutes"),
                                     sender=sender, sender_name=name, subject="Angebot",
                                     decision=Decision("werbung", 0.9, {}, 0.1, 0.0), folder="INBOX/Werbung",
                                     flag=False, expires=None, unsubscribe=(["mailto:off@x.example"], False)))
    store.close()
    save_sender_rules(_box(setup), setup / "config.toml", [("@verein.example", "werbung")])

    html = client.get("/ui/m/privat/subscriptions?q=shop+news").text  # the name is searched too
    assert "news@shop.example" in html and "club@verein.example" not in html
    assert "Kein Absender passt zur Suche" in client.get("/ui/m/privat/subscriptions?q=nichts").text
    html = client.get("/ui/m/privat/subscriptions").text
    # below the category: a sender rule (to its own category: "per Regel"); none: one to create on the Rules page
    assert 'href="/ui/m/privat/rules#sender-rules"' in html and ">per Regel</a>" in html
    assert html.count("Regel anlegen") == 1 and "/ui/m/privat/rules?add=news%40shop.example&amp;target=werbung" in html
    # marking it is folded behind "⋯" (the button shows with the script), with the mail where there is a page too
    assert 'aria-label="Mehr" title="Mehr" hidden data-more>' in html and html.count('class="more-acts" data-more-list') == 2
    rules = client.get("/ui/m/privat/rules?add=news%40shop.example&target=werbung").text
    assert "Neue Regel für news@shop.example" in rules and "data-dirty" in rules
    assert '<tr class="rule-new">' in rules and 'value="news@shop.example"' in rules
    assert '<option value="werbung" selected>' in rules.split('class="rule-new"')[1].split("</tr>")[0]
    rules = client.get("/ui/m/privat/rules?add=%40verein.example").text  # there already
    assert "gibt es schon eine Regel" in rules and rules.count('class="rule-new"') == 1 and "data-dirty" not in rules

    # an action on a sender that stays listed: its outcome in its row, not on top
    r = client.post("/ui/m/privat/subscriptions/action", data={"csrf": _csrf(html), "address": "news@shop.example",
                                                                "action": "unsubscribe", "q": "news"})
    assert "/subscriptions?q=news&at=news%40shop.example#s-" in str(r.url)
    assert '<tr id="s-' in r.text and 'class="at"' in r.text and 'class="row-notice"' in r.text
    assert r.text.count("bietet keine One-Click-Abmeldung") == 1


def test_no_unsubscribing_from_suspicious_senders(client, setup, monkeypatch):
    box_file = setup / "mailboxes" / "privat" / "mailbox.toml"
    box_file.write_text(box_file.read_text(encoding="utf-8") + (  # the standard key: dangerous, nothing in the file
        '\n[categories.verdaechtig]\ndescription = "Phishing"\nfolder = "INBOX/Verdaechtig"\n'), encoding="utf-8")
    store = Store(setup / "mailboxes" / "privat" / "data" / "state.db")
    links = (["https://bank-check.example/u", "mailto:off@bank-check.example"], True)
    store.record(SimpleNamespace(key="<p1@x>", received=datetime.now().astimezone().isoformat(timespec="minutes"),
                                 sender="alert@bank-check.example", subject="Konto gesperrt",
                                 decision=Decision("verdaechtig", 0.9, {}, 0.1, 0.0), folder="INBOX/Verdaechtig",
                                 flag=False, expires=None, unsubscribe=links))
    store.close()
    sent = []
    monkeypatch.setattr(subscriptions_web, "one_click", lambda url: sent.append(url) or 200)

    html = client.get("/ui/m/privat/subscriptions").text
    assert "alert@bank-check.example" in html and "Nicht abmelden" in html
    assert "1 Mail dieses Absenders wurde als verdächtig einsortiert" in html
    # no button, no link, no mail to the sender
    assert 'value="unsubscribe"' not in html and "bank-check.example/u" not in html and "mailto:" not in html
    r = client.post("/ui/m/privat/subscriptions/action", data={"csrf": _csrf(html), "address": "alert@bank-check.example",
                                                          "action": "unsubscribe"})
    assert "hat verdächtige Mails geschickt" in r.text and sent == []
    store = Store(setup / "mailboxes" / "privat" / "data" / "state.db")
    assert store.sender("alert@bank-check.example")["unsubscribed"] is None
    store.close()


def test_failed_unsubscribe_is_not_noted(client, setup, monkeypatch):
    store = Store(setup / "mailboxes" / "privat" / "data" / "state.db")
    store.note_unsubscribe([("news@shop.example", ["https://shop.example/u"], True, None)])
    store.close()

    def refuse(url):
        raise UnsubscribeError("shop.example hat mit Fehler 500 geantwortet.")

    monkeypatch.setattr(subscriptions_web, "one_click", refuse)
    token = _csrf(client.get("/ui/m/privat/maintenance").text)  # the sender has no mail in the log to list
    r = client.post("/ui/m/privat/subscriptions/action", data={"csrf": token, "address": "news@shop.example",
                                                          "action": "unsubscribe"})
    assert "Abmelden von news@shop.example fehlgeschlagen" in r.text
    store = Store(setup / "mailboxes" / "privat" / "data" / "state.db")
    assert store.sender("news@shop.example")["unsubscribed"] is None
    store.close()


def test_correction_rate_on_categories_and_overview(client, setup):
    store = Store(setup / "mailboxes" / "privat" / "data" / "state.db")
    received = datetime.now().astimezone().isoformat(timespec="minutes")
    for i in range(4):
        store.record(SimpleNamespace(key=f"<w{i}@x>", received=received, sender="a@b.de", subject="Angebot",
                                     decision=Decision("werbung", 0.9, {}, 0.1, 0.0), folder="INBOX/Werbung",
                                     flag=False, expires=None, source="classifier"))
    store.set_correction("<w0@x>", "werbung", "finanzen", "ui")
    store.set_manual("<w0@x>", "finanzen", "INBOX/Finanzen")
    store.close()
    html = client.get("/ui/m/privat/categories?cat=werbung").text
    assert 'title="1 von 4 korrigiert">25 %</td>' in html
    assert "In den letzten 30 Tagen hat das Modell 4 Mails hier einsortiert; 1 davon (25 %)" in html
    html = client.get("/ui/m/privat").text  # the Overview's figure, a way to the categories
    assert '<span class="k">Korrigiert · 30 Tage</span>\n    <span class="v">25 %</span>' in html
    assert "von 4 Mails des Modells" in html


def test_a_broken_mailbox_is_shown_and_the_rest_works(client, setup):
    broken = setup / "mailboxes" / "arbeit"
    broken.mkdir()
    (broken / "mailbox.toml").write_text("name = 'Arbeit'\n[imap\n", encoding="utf-8")
    html = client.get("/ui/m/privat").text
    assert "Die Einstellungen des Postfachs arbeit lassen sich nicht laden" in html
    assert "mailboxes/arbeit/mailbox.toml korrigieren" in html
    r = client.get("/ui/m/arbeit")
    assert r.status_code == 500 and "lassen sich nicht laden" in r.text
    html = client.get("/ui/settings").text  # a mailbox broken before doesn't block the global settings
    form = {"csrf": _csrf(html), "endpoint": "https://example.invalid/decisions", "model": "example/model-3",
            "max_body_chars": "3000", "timeout_seconds": "20", "min_interval_seconds": "0"}
    assert client.post("/ui/settings", data=form, follow_redirects=False).status_code == 303
    assert _box(setup).cfg.classifier_model == "example/model-3"


def test_a_long_job_log_is_cut_with_a_note(setup):
    box = _box(setup)

    def chatty():
        for i in range(jobs.MAX_LOG_LINES + 50):
            logging.getLogger("email_sorter.test").info("line %d", i)
        return RunResult(exit_code=0)

    job = _wait(jobs.start(box, "run", "Lauf", chatty, needs_lock=False)["id"])
    assert len(job["log"]) == jobs.MAX_LOG_LINES + 1 and job["log"][-1] == "… (more lines in logs/sortroom.log)"


def test_suggestions_on_the_overview_and_after_a_correction(client, setup, monkeypatch):
    monkeypatch.setattr(admin, "move_mail", lambda cfg, creds, ws, key, cat: "INBOX/Werbung")
    html = client.get("/ui/m/privat/mails?period=all&key=%3Cm1%40x%3E").text
    r = client.post("/ui/m/privat/mails/action", follow_redirects=False, data={
        "csrf": _csrf(html), "key": "<m1@x>", "action": "move", "category": "werbung",
        "back": "period=all&key=%3Cm1%40x%3E"})
    assert r.headers["location"].endswith("&rule=werbung")       # corrected by hand: a rule is offered
    html = client.get(r.headers["location"]).text
    assert '<details class="more act" open>' in html and "Immer für diesen Absender?" in html
    assert '<option value="werbung" selected>nach Werbung</option>' in html

    store = Store(setup / "mailboxes" / "privat" / "data" / "state.db")
    for i in range(3):
        store.record(SimpleNamespace(key=f"<n{i}@x>", received=datetime.now().astimezone().isoformat(timespec="minutes"),
                                     sender="news@shop.example", subject="Angebot", source="classifier",
                                     decision=Decision("finanzen", 0.9, {}, 0.1, 0.0), folder="INBOX/Finanzen",
                                     flag=False, expires=None))
        store.set_correction(f"<n{i}@x>", "finanzen", "werbung", "ui")
    store.close()
    html = client.get("/ui/m/privat").text
    assert "Vorschläge" in html and "3 Mails von news@shop.example kamen von Hand nach „Werbung“" in html
    assert "vielleicht zu ungenau" not in html  # the suggested rule explains these corrections
    r = client.post("/ui/m/privat/suggestions", data={"csrf": _csrf(html), "kind": "rule", "action": "rule",
                                                      "subject": "news@shop.example", "target": "werbung"})
    assert "Absender-Regel für news@shop.example gespeichert" in r.text and "Vorschläge" not in r.text
    assert ("news@shop.example", "werbung") in [(x.match, x.action) for x in _box(setup).cfg.sender_rules]


DANGER_CATEGORIES = """
[categories.verdaechtig]
description = "Verdächtiges"
folder = "INBOX/Verdaechtig"

[categories.phishing]
description = "Betrugsversuche"
folder = "INBOX/Phishing"
danger = true

[categories.spam]
description = "Unerwünschtes"
folder = "INBOX/Spam"

[categories.betrug]
description = "Betrug, vom Nutzer als harmlos markiert"
folder = "INBOX/Betrug"
danger = false
"""


def _mail_from(store, key, sender, category):
    store.record(SimpleNamespace(key=key, received=datetime.now().astimezone().isoformat(timespec="minutes"),
                                 sender=sender, subject=f"Betreff {key}", decision=Decision(category, 0.9, {}, 0.1, 0.0),
                                 folder=f"INBOX/{category}", flag=False, expires=None,
                                 unsubscribe=([f"https://{sender.split('@')[1]}/u"], True)))


def test_the_categories_marked_dangerous_are_red_and_block_the_unsubscribe(client, setup, monkeypatch):
    box_file = setup / "mailboxes" / "privat" / "mailbox.toml"
    box_file.write_text(box_file.read_text(encoding="utf-8") + DANGER_CATEGORIES, encoding="utf-8")
    cfg = _box(setup).cfg
    assert cfg.danger_categories == {"verdaechtig", "phishing"}  # a standard key by default, any other by the setting
    store = Store(setup / "mailboxes" / "privat" / "data" / "state.db")
    for n, (sender, category) in enumerate((("a@phish.example", "phishing"), ("b@old.example", "verdaechtig"),
                                            ("c@spam.example", "spam"), ("d@betrug.example", "betrug"))):
        _mail_from(store, f"<d{n}@x>", sender, category)
    store.close()
    sent = []
    monkeypatch.setattr(subscriptions_web, "one_click", lambda url: sent.append(url) or 200)

    mails = client.get("/ui/m/privat/mails?period=all").text
    assert '<span class="pill err">Phishing</span>' in mails and '<span class="pill err">Verdächtig</span>' in mails
    assert '<span class="pill ">Spam</span>' in mails and '<span class="pill ">Betrug</span>' in mails
    html = client.get("/ui/m/privat/subscriptions").text
    for address, blocked in (("a@phish.example", True), ("b@old.example", True), ("c@spam.example", False),
                             ("d@betrug.example", False)):
        row = next(r.split("</tr>")[0] for r in html.split('<tr id="s-')[1:] if address in r.split("</tr>")[0])
        assert ("Nicht abmelden" in row) is blocked, address
        r = client.post("/ui/m/privat/subscriptions/action", data={"csrf": _csrf(html), "address": address,
                                                              "action": "unsubscribe"})
        assert ("hat verdächtige Mails geschickt" in r.text) is blocked, address
    assert sent == ["https://spam.example/u", "https://betrug.example/u"]  # only the others went through
