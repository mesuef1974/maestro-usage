"""«طلباتي»: الحال من requests/ والدفتر، والإلغاء قبل الالتقاط فقط، وإعادة المحاولة بالأصل وسبب الفشل."""
import http.client
import json
import os
import sys
import threading

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))
import my_requests  # noqa: E402
import request_page  # noqa: E402
import serve  # noqa: E402

OK = {"title": "عنوان الطلب", "ask": "سطر أول\nسطر ثانٍ", "accept": "معيار حرّ", "size": "متوسط", "priority": "P2", "type": "خلل",
      "criteria": [1, 2], "page": "/x/", "files": ["templates/a.html"]}


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("RUNNER_REQUESTS", str(tmp_path / "req"))
    (tmp_path / "req").mkdir()
    ledger = tmp_path / "events.jsonl"
    ledger.write_text("", encoding="utf-8")
    monkeypatch.setattr(request_page, "LEDGER_EVENTS", str(ledger))
    return tmp_path / "req", ledger


def _ledger(ledger, cid, title, ts, *events):
    rows = [{"ts": ts, "id": cid, "kind": "created", "data": {"problem": title, "state": "routed"}}]
    rows += [{"ts": ts, "id": cid, "kind": k, "data": d} for k, d in events]
    with open(ledger, "a", encoding="utf-8") as fh:
        fh.write("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows))


def _pick(reqdir, name):
    (reqdir / (name + ".md")).rename(reqdir / (name + ".done"))


def test_pending_request_is_listed_and_cancellable(env):
    reqdir, _ = env
    name = request_page.submit(OK)["file"][:-3]
    [x] = my_requests.list_requests()
    assert x["name"] == name and x["status"] == "pending" and x["can_cancel"] and not x["can_retry"]
    my_requests.cancel(name)
    assert (reqdir / "cancelled" / (name + ".md")).is_file() and not (reqdir / (name + ".md")).exists()
    [x] = my_requests.list_requests()
    assert x["status"] == "cancelled" and x["can_retry"] and not x["can_cancel"]


def test_cancel_after_pickup_or_bad_name_is_refused(env):
    reqdir, _ = env
    name = request_page.submit(OK)["file"][:-3]
    _pick(reqdir, name)
    with pytest.raises(ValueError):
        my_requests.cancel(name)
    for bad in ("../x", "web-1", "", "web-20261105-120000/../../a"):
        with pytest.raises(ValueError):
            my_requests.cancel(bad)


def test_picked_request_shows_card_state_cost_and_failure_report(env):
    reqdir, ledger = env
    name = request_page.submit(OK)["file"][:-3]
    _pick(reqdir, name)
    _ledger(ledger, "W-OLD", OK["title"], "2000-01-01T00:00:00")  # أقدم من الإرسال: لا تُطابَق
    _ledger(ledger, "W-1", OK["title"], "2999-01-01T00:00:00",
            ("note", {"text": "[مشغّل] sonnet تشغيل 1: كلفة=0.25$ أدوار=9"}),
            ("note", {"text": "[مشغّل] sonnet تشغيل 2: كلفة=0.15$ أدوار=4"}),
            ("note", {"text": "[مشغّل] أُغلقت بتقرير: فشل ruff format"}),
            ("state", {"state": "closed"}))
    [x] = my_requests.list_requests()
    assert x["card"] == "W-1" and x["status"] == "failed" and abs(x["cost"] - 0.4) < 1e-9 and "ruff format" in x["label"] and x["can_retry"]


def test_retry_fields_rebuild_the_original_with_the_failure_reason(env):
    reqdir, ledger = env
    name = request_page.submit(OK)["file"][:-3]
    _pick(reqdir, name)
    _ledger(ledger, "W-2", OK["title"], "2999-01-01T00:00:00", ("note", {"text": "[مشغّل] أُغلقت بتقرير: السبب س"}), ("state", {"state": "closed"}))
    f = my_requests.retry_fields(name)
    assert f["title"] == OK["title"] and f["ask"].startswith("سطر أول\nسطر ثانٍ") and "W-2" in f["ask"] and "السبب س" in f["ask"]
    assert f["criteria"] == [1, 2] and f["accept"] == "معيار حرّ" and f["size"] == "متوسط" and f["retry_of"] == name
    assert f["files"] == ["templates/a.html"] and f["page"] == "/x/"
    assert len(f["ask"]) <= request_page.MAX["ask"]
    # الحقول تمرّ في التحقق نفسه، ومرجع الإعادة يُكتب في الملف الجديد
    sub = {k: v for k, v in f.items() if k in request_page.ALLOWED_KEYS}
    out = request_page.submit({**sub, "ask": f["ask"] + "أضفت الاختبار"})
    assert "إعادة لـ: " + name in (reqdir / out["file"]).read_text(encoding="utf-8")


def test_retry_of_must_be_a_request_name(env):
    with pytest.raises(request_page.ValidationError) as e:
        request_page.submit({**OK, "retry_of": "../../etc"})
    assert e.value.field == "retry_of"


@pytest.fixture()
def server(env):
    srv = serve.make_server(0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_address[1]
    srv.shutdown()


def _req(port, method, path, origin=True):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    h = {"Content-Length": "0"}
    if origin:
        h["Origin"] = "http://127.0.0.1:%d" % port
    c.request(method, path, headers=h)
    r = c.getresponse()
    out = r.status, json.loads(r.read().decode() or "{}")
    c.close()
    return out


def test_endpoints_list_cancel_and_retry(server, env):
    reqdir, _ = env
    name = request_page.submit(OK)["file"][:-3]
    st, j = _req(server, "GET", "/api/my_requests")
    assert st == 200 and j["requests"][0]["name"] == name
    assert _req(server, "POST", "/request/%s/cancel" % name, origin=False)[0] == 403  # بلا مصدر: مرفوض
    st, j = _req(server, "POST", "/request/%s/cancel" % name)
    assert st == 200 and j["ok"]
    assert _req(server, "POST", "/request/%s/cancel" % name)[0] == 409
    st, j = _req(server, "GET", "/api/my_requests/%s/retry" % name)
    assert st == 200 and j["fields"]["title"] == OK["title"]
    assert _req(server, "GET", "/api/my_requests/nope/retry")[0] == 400


def test_short_report_keeps_the_verdict_and_only_failed_checks():
    rep = "فشل النموذج بعد السلّم (كلفة=0.40$)؛ آخر سبب: ✔ حرّاس: نجح ✘ ruff format --check: فشل Would reformat: tests/t.py ✔ mypy: نجح"
    out = my_requests.short_report(rep)
    assert out.startswith("فشل النموذج") and "ruff format --check" in out and "mypy" not in out and "حرّاس" not in out
    assert my_requests.short_report("سبب بسيط") == "سبب بسيط"


def test_failed_checks_come_from_the_last_failure_log_note(env):
    reqdir, ledger = env
    name = request_page.submit(OK)["file"][:-3]
    _pick(reqdir, name)
    _ledger(ledger, "W-3", OK["title"], "2999-01-01T00:00:00",
            ("note", {"text": "[مشغّل] آخر سجلّ فشل: … ✔ ruff check: نجح ✘ ruff format --check: فشل Would reformat: tests/t.py ✔ mypy: نجح"}),
            ("note", {"text": "[مشغّل] أُغلقت بتقرير: فشل بعد السلّم؛ آخر سبب: ✔ حرّاس: نجح ✔ mypy ratchet: نجح لا"}),
            ("state", {"state": "closed"}))
    [x] = my_requests.list_requests()
    assert x["label"] == "أُغلق بتقرير: فشل بعد السلّم؛ الفاشل: ruff format --check: فشل Would reformat: tests/t.py"


def test_runner_caps_are_read_from_runner_py_without_importing_it(tmp_path):
    import runner_page

    src = tmp_path / "runner.py"
    src.write_text('raise SystemExit("لا يُنفَّذ")\nTOTAL_CAP_USD = 3.0\nDEFAULT_CONFIG = {"sizes": {"صغير": ["haiku", 15, 0.5], "كبير": ["sonnet", 80, 4.0]}}\n', encoding="utf-8")
    assert runner_page.caps(src) == {"total": 3.0, "sizes": {"صغير": 0.5, "كبير": 4.0}}
    src.write_text("X = 1\n", encoding="utf-8")
    assert runner_page.caps(src) == {}
    assert runner_page.caps(tmp_path / "missing.py") == {}


def test_retry_maps_legacy_types_to_known_ones():
    assert my_requests._known_type("إصلاح عيب") == "خلل"
    assert my_requests._known_type("ميزة") == "ميزة صغيرة"
    assert my_requests._known_type("خلل") == "خلل"
    assert my_requests._known_type("شيء آخر") == ""



def test_retry_recovers_numbered_criteria_from_plain_text(env):
    reqdir, _ = env
    lib = request_page.criteria_lib()["by_id"]
    (reqdir / "web-20260101-000000.md").write_text(
        "العنوان: ت\nالمطلوب: س\nالنوع: إصلاح عيب\nالوسم: صغير\nمعايير القبول: %s ؛ %s ؛ سطر حرّ\n" % (lib[1]["text"], lib[3]["text"]), encoding="utf-8")
    f = my_requests.retry_fields("web-20260101-000000")
    assert f["type"] == "خلل" and f["criteria"] == [1, 3] and f["accept"] == "سطر حرّ"


def test_retry_falls_back_to_minimum_automatic_criteria(env):
    reqdir, _ = env
    (reqdir / "web-20260101-000001.md").write_text("العنوان: ت\nالمطلوب: س\nالنوع: نوع مجهول\nمعايير القبول: شيء حرّ\n", encoding="utf-8")
    f = my_requests.retry_fields("web-20260101-000001")
    assert f["type"] == "" and f["criteria"] == [1, 3] and f["accept"] == "شيء حرّ"


def test_retry_legacy_request_passes_the_form_validation(env):
    reqdir, _ = env
    (reqdir / "web-20260101-000002.done").write_text(
        "العنوان: عنوان طويل كفاية\nالمطلوب: طلب فيه تفاصيل كافية للتحقق\nالنوع: ميزة\nالوسم: كبير\nالأولوية: P2\nمعايير القبول: سطر حرّ\n", encoding="utf-8")
    f = my_requests.retry_fields("web-20260101-000002")
    sub = {k: v for k, v in f.items() if k in request_page.ALLOWED_KEYS}
    assert request_page.submit(sub)["ok"]


def test_submit_cli_accepts_valid_and_rejects_bad_type_and_criteria(env):
    import json
    import submit_cli
    code, msg = submit_cli.run(json.dumps(OK))
    assert code == 0 and msg.startswith("web-")
    code, msg = submit_cli.run(json.dumps({**OK, "type": "إصلاح عيب"}))
    assert code == 2 and "نوع" in msg
    code, msg = submit_cli.run(json.dumps({**OK, "criteria": []}))
    assert code == 2 and "معيار" in msg
    assert submit_cli.run("{")[0] == 2


def test_submit_refuses_a_title_that_is_still_pending_or_live(env):
    """حاجزُ التكرار في submit نفسه: ملفُّ طلبٍ لم يُلتقط بالعنوان نفسه يمنع نسخةً ثانية من أيّ مسار."""
    reqdir, _ = env
    first = request_page.submit(OK)
    assert first["ok"]
    with pytest.raises(request_page.ValidationError):
        request_page.submit(OK)
    (reqdir / first["file"]).rename(reqdir / first["file"].replace(".md", ".done"))  # التُقط: يُسمح بطلبٍ جديد ما دامت بطاقته منتهيةً أو غائبة
    assert request_page.submit(OK)["ok"]


def test_owner_cancelled_card_is_not_offered_for_retry(env):
    """بطاقةٌ ألغاها المالك (runner.py --cancel) ليست فشلًا: لا «أعد المحاولة» (أُعيدت الملغاةُ بزرّ، 2026-11-11)."""
    reqdir, ledger = env
    name = request_page.submit(OK)["file"][:-3]
    _pick(reqdir, name)
    _ledger(ledger, "W-1", OK["title"], "2999-01-01T00:00:00",
            ("note", {"text": "[مشغّل] أُغلقت بتقرير: فشل حارس"}),
            ("state", {"state": "closed"}),
            ("update", {"owner_cancelled": "لا حاجة للميزة", "owner_dismissed": True}))
    [x] = my_requests.list_requests()
    assert x["status"] == "owner_cancelled" and "لا حاجة للميزة" in x["label"] and not x["can_retry"]


def test_retry_survives_a_failure_report_that_carries_a_long_number(env):
    """تقريرُ فشلٍ فيه مسارُ سجلٍّ برقمٍ طويل كان يُسقط الإعادة بحارس البيانات الشخصية (W-20261113-002)."""
    reqdir, ledger = env
    name = request_page.submit(OK)["file"][:-3]
    _pick(reqdir, name)
    _ledger(ledger, "W-3", OK["title"], "2999-01-01T00:00:00",
            ("note", {"text": "[مشغّل] أُغلقت بتقرير: بيئةٌ: السجلّ الكامل: runner-w-1113083625-r1-1794548606.log"}), ("state", {"state": "closed"}))
    f = my_requests.retry_fields(name)
    assert "1794548606" not in f["ask"] and "بيئةٌ" in f["ask"]
    assert request_page.submit({k: v for k, v in f.items() if k in request_page.ALLOWED_KEYS})["ok"]


def test_ledger_is_parsed_once_until_it_changes(env):
    """الدفتر 8 ميغابايت وكان يُحلَّل عند كل طلب: التحليل يُعاد حين يتغيّر حجمه أو وقته وحدهما."""
    _, ledger = env
    _ledger(ledger, "W-1", "عنوان", "2026-12-01T05:00:00+03:00")
    first = my_requests._cards()
    assert my_requests._cards() is first
    _ledger(ledger, "W-2", "عنوان آخر", "2026-12-01T05:01:00+03:00")
    again = my_requests._cards()
    assert again is not first and set(again) == {"W-1", "W-2"}


def test_only_the_listed_requests_are_read(env, monkeypatch):
    """الأسماء تُرتَّب ثم يُقرأ ما يُعرض وحده، والأحدث أولًا كما كان."""
    reqdir, _ = env
    for n in range(6):
        (reqdir / ("web-20261201-05000%d.md" % n)).write_text("العنوان: طلب %d\n" % n, encoding="utf-8")
    read = []
    real = my_requests.parse_request
    monkeypatch.setattr(my_requests, "parse_request", lambda text: read.append(text) or real(text))
    out = my_requests.list_requests(limit=2)
    assert [x["name"] for x in out] == ["web-20261201-050005", "web-20261201-050004"] and len(read) == 2
