"""اتصال قاعدة الاستهلاك وتهيئتها. نصوص القاعدة معرّفات وأرقام فقط."""
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

DB_PATH = Path(os.environ.get("MAESTRO_USAGE_DB", r"C:\Users\mesue\.maestro\flow_usage.sqlite3"))
SCHEMA_PATH = Path(__file__).resolve().parent.parent / "schema" / "schema.sql"
SCHEMA_VERSION = 9  # 9: مستودعات المشروع (project_repos)؛ 8: تاريخ الأتمتة (auto_cards وauto_events وauto_sync)؛ 6: usage_rollups وv_session_totals؛ 7: تطبيع النماذج (models) وusage_rollups.model_id (5 سُجّل في القاعدة الحيّة قبلها)

# بذور config_changes (قرارات المالك في 2026-10-29)؛ الوقت اليوم فقط لأن الساعة غير معروفة.
CONFIG_SEEDS = [
    ("2026-10-29", "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE", "9", "45", "عتبة الضغط التلقائي؛ التغيير الأول في اليوم. لم تُطبَّق وفق get_usage (autoCompactsAtPercent=97)"),
    ("2026-10-29", "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE", "45", "25", "عتبة الضغط التلقائي؛ التغيير الثاني في اليوم نفسه. لم تُطبَّق وفق get_usage (autoCompactsAtPercent=97 في جلسة جديدة)"),
    ("2026-10-29", "autoCompactWindow", "none", "250000", "أضافته 0101 بإذن المالك؛ فعّال وفق get_usage في جلسة جديدة (contextWindow=250000، autoCompactsAtPercent=87 أي نحو 217 ألف توكن بدل نحو 970 ألفًا)"),
    ("2026-10-29", "statusLine", "none", "command", "ثبّتته 0101 بإذن المالك؛ يسري على الجلسات الجديدة"),
    ("2026-10-30T03:04:17Z", "autoCompactWindow", "250000", "1000000",
     "عدّلته 0101 بطلب المالك (النسبة 25% باقية)؛ وفق 0101 كانت 25% من 250000 تضغط قرب 62 ألفًا. يُقرأ عند بدء الجلسة. الزمن من تعديل settings.json"),
]


# مستودعات المشروع (طلب المالك 2026-11-06)؛ تُزرع عند كل اتصال فتعود إن أُعيد بناء القاعدة.
REPO_SEEDS = [
    ("sh-school/shschool_mvp", "public", "platform", r"D:\shschool_mvp"),
    ("mesuef1974/shschool-docs", "private", "docs", r"D:\shschool-docs"),
    ("mesuef1974/maestro-v2", "public", "automation", r"C:\Users\mesue\delivery_manager_work"),
    ("mesuef1974/claude-backup", "private", "backup", None),
    ("mesuef1974/maestro-usage", "public", "automation", r"C:\Users\mesue\maestro_usage"),
    # سِمة: مشروع مستقلّ للمالك خارج المنصّة (طلبه 2026-11-20)، فدوره product
    ("mesuef1974/sima", "public", "product", r"D:\sima"),
]


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def connect(path=None):
    path = Path(path or DB_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path), timeout=30)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA foreign_keys=ON")
    con.execute("PRAGMA busy_timeout=30000")
    init_schema(con)
    return con


def connect_reader(path=None, wait_ms=500):
    """اتصالُ قراءةٍ لطلبات الخادم: بلا تهيئة المخطط، وبمهلة قفلٍ قصيرة.

    `connect` يكتب بذورَه عند كل اتصال، فطلبُ قراءةٍ يصل والدورةُ تعيد كتابة التجميعات ينتظر قفلَها حتى 30 ثانية
    (لوحة الأتمتة ردّت بعد 42 ثانية والمعالجُ مشبَع، 2026-12-01). القراءة في WAL لا تنتظر الكاتب، فلا حاجة إلى الكتابة هنا.
    قاعدةٌ جديدة أو مخططٌ أقدم من الشيفرة يعودان إلى `connect` الكامل."""
    path = Path(path or DB_PATH)
    if path.is_file():
        con = sqlite3.connect(str(path), timeout=wait_ms / 1000)
        con.execute("PRAGMA busy_timeout=%d" % wait_ms)
        try:
            if con.execute("SELECT 1 FROM schema_version WHERE version=?", (SCHEMA_VERSION,)).fetchone():
                return con
        except sqlite3.OperationalError:
            pass
        con.close()
    return connect(path)


def _migrate_v2(con):
    """الإصدارات 2-4: turn_origin وsid_rank وcc_1h وcc_5m في usage_turns وlast_origin في ingest_state وfable في plan_snapshots (لقواعد أُنشئت قبلها)."""
    for table, col, ctype in (("usage_turns", "turn_origin", "TEXT"), ("ingest_state", "last_origin", "TEXT"),
                              ("usage_turns", "sid_rank", "INTEGER"), ("usage_turns", "cc_1h", "INTEGER"),
                              ("usage_turns", "cc_5m", "INTEGER"), ("plan_snapshots", "fable_pct", "REAL"),
                              ("plan_snapshots", "fable_resets_at", "TEXT")):
        cols = [r[1] for r in con.execute("PRAGMA table_info(%s)" % table)]
        if cols and col not in cols:
            con.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, col, ctype))


def _migrate_v7(con):
    """الإصدار 7: usage_rollups كانت تحمل model نصًّا؛ هي مشتقّة تُعاد بناؤها، فتُسقط القديمة ويُنشئها المخطط بمفتاح أجنبي."""
    cols = [r[1] for r in con.execute("PRAGMA table_info(usage_rollups)")]
    if cols and "model" in cols:
        con.execute("DROP TABLE usage_rollups")


def init_schema(con):
    _migrate_v7(con)
    _migrate_v2(con)  # قبل السكربت: لا شيء يحدث على قاعدة جديدة (الجداول غير موجودة بعد)
    con.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
    _migrate_v2(con)
    con.execute("INSERT OR IGNORE INTO schema_version(version, applied_at) VALUES (?, ?)", (SCHEMA_VERSION, now_iso()))
    con.executemany(
        "INSERT INTO config_changes(ts, key, old_value, new_value, note) VALUES (?,?,?,?,?) "
        "ON CONFLICT(ts, key, old_value, new_value) DO UPDATE SET note=excluded.note", CONFIG_SEEDS)
    con.executemany(
        "INSERT INTO project_repos(repo, visibility, role, local_dir) VALUES (?,?,?,?) "
        "ON CONFLICT(repo) DO UPDATE SET visibility=excluded.visibility, role=excluded.role, local_dir=excluded.local_dir",
        REPO_SEEDS)
    con.commit()
