"""The log forgets old mails when the mailbox says so (settings: forget mails after N months)."""
import tomllib
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from email_sorter import reconcile
from email_sorter.classifier import Decision
from email_sorter.config import Config, ConfigError, EXAMPLE_MAILBOXES, _read_toml, config_from_raw
from email_sorter.store import Store
from email_sorter.web import queries
from support import CONFIG, example_config
from test_reconcile import CFG, CREDS, MAILS, _record, _setup

NOW = datetime.now()


def _row(store, key, age_days, moved_to="INBOX/Werbung", confidence=0.9, expires=None, sender="shop@example.org",
         received_days=None):
    """A mail sorted `age_days` ago (received `received_days` ago, by default the same day)."""
    store.record(SimpleNamespace(
        key=key, received=(NOW - timedelta(days=age_days if received_days is None else received_days))
        .isoformat(timespec="seconds"), sender=sender, subject=key, decision=Decision("werbung", confidence, {}, 0.0, 0.0),
        folder=moved_to, flag=False, expires=expires, source="classifier"))
    store.db.execute("UPDATE processed SET processed_at = ? WHERE message_key = ?",
                     ((NOW - timedelta(days=age_days)).isoformat(timespec="seconds"), key))
    store.db.commit()


def _keys(store):
    return {k for (k,) in store.db.execute("SELECT message_key FROM processed")}


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "data" / "state.db")
    yield s
    s.close()


def test_old_mails_go_and_newer_ones_stay(store):
    _row(store, "<old@x>", 400)
    _row(store, "<old-deleted@x>", 400, moved_to=None)
    store.set_gone(["<old-deleted@x>"], True)
    _row(store, "<recent@x>", 100)
    _row(store, "<today@x>", 0)
    assert store.forget_before(NOW - timedelta(days=365), dry=True) == 2  # a dry run only counts
    assert _keys(store) == {"<old@x>", "<old-deleted@x>", "<recent@x>", "<today@x>"}
    assert store.forget_before(NOW - timedelta(days=365)) == 2
    assert _keys(store) == {"<recent@x>", "<today@x>"}
    assert store.forget_before(NOW - timedelta(days=365)) == 0


def test_mails_that_still_wait_for_something_stay(store):
    _row(store, "<review@x>", 400, moved_to=None, confidence=0.3)  # in the inbox for review: a log without it
    # would sort it again
    _row(store, "<offer@x>", 400, expires=(NOW + timedelta(days=30)).date())  # its expiry is not handled yet
    _row(store, "<offer-done@x>", 400, expires=(NOW - timedelta(days=300)).date())
    store.db.execute("UPDATE processed SET expired_tagged = 1 WHERE message_key = '<offer-done@x>'")
    store.db.commit()
    assert store.forget_before(NOW - timedelta(days=365)) == 1
    assert _keys(store) == {"<review@x>", "<offer@x>"}


def test_what_nothing_refers_to_any_more_goes_with_them(store):
    _row(store, "<old@x>", 400, sender="gone@list.example")
    _row(store, "<new@x>", 10, sender="shop@example.org")
    store.note_unsubscribe([("gone@list.example", ["https://list.example/u"], True, None),
                            ("shop@example.org", ["https://shop.example/u"], True, None),
                            ("quit@list.example", ["https://quit.example/u"], True, None),
                            ("never-logged@x", ["https://x/u"], False, None)])
    store.set_unsubscribed("quit@list.example", "manual")  # nothing logged any more, but you unsubscribed
    store.set_correction("<old@x>", "werbung", "inbox", "ui")
    store.set_correction("<new@x>", "werbung", "inbox", "ui")
    store.track(NOW - timedelta(days=400))  # an old run (the run log drops runs after 180 days anyway)
    _row(store, "<undo-old@x>", 400)
    assert store.forget_before(NOW - timedelta(days=365)) == 2
    assert [k for (k,) in store.db.execute("SELECT message_key FROM corrections")] == ["<new@x>"]
    assert {a for (a,) in store.db.execute("SELECT address FROM senders")} == {"shop@example.org", "quit@list.example"}
    assert store.db.execute("SELECT COUNT(*) FROM undo").fetchone()[0] == 0


def test_the_figures_of_the_recent_window_do_not_change(tmp_path, store):
    for i in range(6):  # sorted and received in the last 30 days, two of them corrected by hand
        _row(store, f"<new{i}@x>", i * 3)
    store.set_correction("<new0@x>", "werbung", "inbox", "ui")
    store.set_correction("<new1@x>", "werbung", "finanzen", "ui")
    for i in range(5):
        _row(store, f"<old{i}@x>", 400 + i)
    store.set_correction("<old0@x>", "werbung", "inbox", "ui")
    store.db.commit()

    def figures():
        db = queries.connect(tmp_path)
        try:
            return (queries.corrections(db, 0.7, days=30), queries.distribution(db, 30), queries.stats(db, 0.7))
        finally:
            db.close()

    before = figures()
    assert before[0] == {"werbung": (6, 2)} and before[1] == [("werbung", 6)]
    assert store.forget_before(NOW - timedelta(days=183)) == 5
    assert figures() == before


def test_the_reconcile_forgets_for_real_only(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch, MAILS, flags={"INBOX.Trash": ("\\Trash",)})
    store = Store(tmp_path / "data" / "state.db")
    for key in ("<kept@x>", "<deleted@x>"):
        store.db.execute("UPDATE processed SET processed_at = ? WHERE message_key = ?",
                         ((NOW - timedelta(days=500)).isoformat(timespec="seconds"), key))
    store.db.commit()
    store.close()
    cfg = Config(**{**CFG.__dict__, "forget_after_months": 12})

    dry = reconcile.run_reconcile(cfg, CREDS, tmp_path, live=False)
    assert dry["forgotten"] == 2 and "2 alte Mail(s) würden vergessen" in dry["summary"]
    store = Store(tmp_path / "data" / "state.db")
    assert {"<kept@x>", "<deleted@x>"} <= _keys(store)
    store.close()

    result = reconcile.run_reconcile(cfg, CREDS, tmp_path, live=True)
    assert result["forgotten"] == 2 and "2 alte Mail(s) vergessen" in result["summary"]
    store = Store(tmp_path / "data" / "state.db")
    assert _keys(store) == {"<trash@x>", "<filed@x>", "<inbox@x>"}  # the rest was sorted today
    store.close()

    result = reconcile.run_reconcile(CFG, CREDS, tmp_path, live=True)  # never (the default): nothing is forgotten
    assert result["forgotten"] == 0 and "vergessen" not in result["summary"]


def _raw(**log):
    raw = {**_read_toml(EXAMPLE_MAILBOXES["de"]), "classifier": _read_toml(CONFIG)["classifier"]}
    return {**raw, "log": log} if log else raw


def test_the_setting_in_the_configuration():
    assert example_config().forget_after_months == 0  # never, unless asked for
    assert config_from_raw(_raw(forget_after_months=12), "x").forget_after_months == 12
    assert config_from_raw(_raw(forget_after_months=0), "x").forget_after_months == 0
    for bad in (1, 5, 121, -3):  # not before the undo window (6 months) is over
        with pytest.raises(ConfigError, match="forget_after_months"):
            config_from_raw(_raw(forget_after_months=bad), "x")
