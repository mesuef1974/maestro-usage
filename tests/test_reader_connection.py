"""اتصال القراءة لطلبات الخادم: لا يكتب ولا ينتظر قفل الدورة (لوحة الأتمتة ردّت بعد 42 ثانية، 2026-12-01)."""
import json
import os
import sqlite3
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))
import automation_history as ah  # noqa: E402
import usage_db  # noqa: E402


def _locked(db):
    """كاتبٌ يمسك قفل الكتابة كما تفعل الدورة وهي تعيد كتابة التجميعات."""
    writer = sqlite3.connect(str(db), isolation_level=None)
    writer.execute("BEGIN IMMEDIATE")
    return writer


def test_reader_falls_back_to_full_connect_on_a_new_database(tmp_path):
    con = usage_db.connect_reader(tmp_path / "new.sqlite3")
    assert con.execute("SELECT version FROM schema_version").fetchone() == (usage_db.SCHEMA_VERSION,)
    con.close()


def test_reader_does_not_wait_for_the_writer(tmp_path):
    db = tmp_path / "u.sqlite3"
    usage_db.connect(db).close()
    writer = _locked(db)
    try:
        t = time.perf_counter()
        con = usage_db.connect_reader(db)
        assert con.execute("SELECT COUNT(*) FROM auto_cards").fetchone() == (0,)
        con.close()
        assert time.perf_counter() - t < 2
    finally:
        writer.rollback()
        writer.close()


def test_automation_overview_is_served_while_the_cycle_holds_the_lock(tmp_path, monkeypatch):
    """الدفتر تغيّر والدورة تكتب: يُعرض الفهرس القائم بلا انتظار المهلة الطويلة، ثم يلحق التزامن حين يُفرج عن القفل."""
    db, ledger = tmp_path / "u.sqlite3", tmp_path / "events.jsonl"
    monkeypatch.setattr(usage_db, "DB_PATH", db)
    monkeypatch.setattr(ah, "ledger_path", lambda: ledger)
    ah._PARSED.clear()
    row = {"ts": "2026-12-01T05:00:00+03:00", "id": "W-1", "kind": "created", "data": {"problem": "بطاقة", "source": "web"}}
    ledger.write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")
    usage_db.connect(db).close()
    writer = _locked(db)
    try:
        t = time.perf_counter()
        assert ah.live()["ok"] is True
        assert time.perf_counter() - t < 5
    finally:
        writer.rollback()
        writer.close()
    ah.live()
    con = usage_db.connect_reader(db)
    assert con.execute("SELECT COUNT(*) FROM auto_cards").fetchone() == (1,)
    con.close()
