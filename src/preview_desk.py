"""مكتب المعاينة في ميزان: البطاقات التي تنتظر المالك، وما يعرضه 8500، وقراره بزرّ بدل سطر الأوامر.

القراءة من الدفتر و/health/ لخادم المعاينة. والقرار يمرّ بـ runner.py --approve/--reject نفسه،
فهو الذي يربطه بالرأس المعروض ويكتبه في الدفتر؛ هذا الملف لا يكتب في الدفتر مباشرة.
"""
import json
import os
import re
import subprocess
import sys
import urllib.request
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import automation_history as ah  # noqa: E402
import my_requests  # noqa: E402
import request_page  # noqa: E402

ROOT = Path.home() / "delivery_manager_work"
# العنوان الرقمي لا localhost: ويندوز يجرّب IPv6 أولًا فيضيع من 0.2 إلى ثانيتين في كل طلب قبل أن يعود إلى IPv4
HEALTH_URL = "http://127.0.0.1:8500/health/"
CARD_ID = re.compile(r"W-[0-9]{8}-[0-9]{3}")
RETRY_LINE = re.compile(r"^إعادة لـ: (\S+)", re.M)
PR_URL = ah.PR_URL
MAX_REASON = 300
NEEDS_SINCE = "2026-11-07"  # ما قبله قُضي فيه، فلا يُعرض 26 إغلاقًا قديمًا


def served_commit(url=HEALTH_URL):
    """الرأس الذي يخدمه 8500 الآن؛ فراغٌ إن كان متوقّفًا."""
    try:
        with urllib.request.urlopen(url, timeout=3) as r:
            return str(json.loads(r.read().decode("utf-8")).get("commit") or "")
    except (OSError, ValueError):
        return ""


def fold(events):
    """حالة البطاقة وحقول المعاينة من أحداثها."""
    c = {"state": "", "approval": "", "resume": None, "seen": "", "info": None, "approved": False, "rejected": "", "visual": [], "action": None, "waiting": None}
    for e in events:
        d = e.get("data") or {}
        if e.get("kind") == "created":
            c["approval"] = d.get("approval") or ""
        elif e.get("kind") == "state":
            c["state"] = d.get("state") or c["state"]
        elif e.get("kind") == "update":
            if d.get("approval"):  # المشغّل يرفع «مباشر» إلى «معاينة» حين يغيّر الطلبُ واجهةً (require_preview): بغير هذا لا تظهر البطاقةُ للمالك
                c["approval"] = d["approval"]
            for src, dst in (("runner_resume", "resume"), ("preview_seen", "seen"), ("preview_info", "info"),
                             ("preview_approved", "approved"), ("preview_rejected", "rejected"), ("visual_pages", "visual"), ("owner_action", "action"), ("waiting", "waiting")):
                if src in d:
                    c[dst] = d[src]
    return c


def waiting(path=None, served=None):
    """بطاقات المعاينة التي لم يُقضَ فيها، والجاهزة منها ما يخدمه 8500 أو خانتها فعلًا."""
    path = Path(path or ah.ledger_path())
    if not path.is_file():
        return []
    served = served_commit() if served is None else served
    out = []
    for cid, events in ah.read_events(path)[0].items():
        c = fold(events)
        head = (c["resume"] or {}).get("head", "")
        if c["approval"] != "معاينة" or c["state"] in ah.TERMINAL or not head or c["approved"] or c["rejected"]:
            continue
        info = c["info"] or {}
        url = info.get("url", "")
        slot = re.match(r"http://localhost:(86[0-9]{2})/", url)
        now_served = served_commit("http://127.0.0.1:%s/health/" % slot[1]) if slot else served
        ready = c["seen"] == head and bool(now_served) and head.startswith(now_served)
        pr = (c["resume"] or {}).get("pr")
        out.append(dict(card_id=cid, title=ah.title_of(events), head=head[:8], ready=ready, pr=pr,
                        pr_url=(PR_URL + str(pr)) if pr else "", url=info.get("url", ""), account=info.get("account", ""),
                        role=info.get("role", ""), checks=[ah.mask(x) for x in info.get("checks") or []], visual=c["visual"] or []))
    return sorted(out, key=lambda x: (not x["ready"], x["card_id"]))


def merges(path=None):
    """طلباتٌ أخضرُها ينتظر دمجَ المالك بيده (هجرة أو مسارٌ محظورٌ على الدمج الآلي): البطاقةُ حيّةٌ والأتمتةُ تكمل النشر بعد الدمج."""
    path = Path(path or ah.ledger_path())
    if not path.is_file():
        return []
    out = []
    for cid, events in ah.read_events(path)[0].items():
        c = fold(events)
        action = c["action"] or {}
        if action.get("kind") != "merge" or c["state"] in ah.TERMINAL:
            continue
        pr = action.get("pr")
        out.append(dict(card_id=cid, title=ah.title_of(events), pr=pr, pr_url=(PR_URL + str(pr)) if pr else "",
                        reason=ah.mask(str(action.get("reason") or ""))[:240], since=action.get("since") or 0))
    return sorted(out, key=lambda x: x["card_id"])


def live(path=None):
    """بطاقاتٌ حيّةٌ فتحت طلبها ولم تبلغ المعاينة: المرحلةُ وما تنتظره ومنذ متى، ليجيب المكتبُ عن «لماذا لا يتحرّك؟» بلا فحصٍ يدويّ."""
    path = Path(path or ah.ledger_path())
    if not path.is_file():
        return []
    out = []
    for cid, events in ah.read_events(path)[0].items():
        c = fold(events)
        pr = (c["resume"] or {}).get("pr")
        if c["state"] != "in_progress" or c["action"]:
            continue
        w = c["waiting"] or {}
        if not pr:  # تُبنى الآن ولم يُفتح طلبها: كانت تغيب عن كلّ قائمةٍ حتى يُفتح الطلب (006، 2026-11-10)
            out.append(dict(card_id=cid, title=ah.title_of(events), pr=0, pr_url="", stage="يبنيها المشغّل الآن (لم يُفتح طلبها بعد)", since=0))
            continue
        out.append(dict(card_id=cid, title=ah.title_of(events), pr=pr, pr_url=PR_URL + str(pr),
                        stage=w.get("text") or "يعمل المشغّل عليها", since=w.get("since") or 0))
    return sorted(out, key=lambda x: x["card_id"])


def queued(path=None):
    """بطاقاتٌ موجَّهةٌ لم يبدأها المشغّل بعد وسببُ انتظار كلٍّ منها: حجزٌ، أو اعتمادٌ على بطاقةٍ لم تُنشر، أو دورُها في الطابور.
    بغيرها لا يرى المالك إلا ما فتح طلبه، فيسأل «أين البطاقة؟» عن بطاقةٍ سليمةٍ تنتظر (006 و007، 2026-11-10)."""
    path = Path(path or ah.ledger_path())
    if not path.is_file():
        return []
    by_card = ah.read_events(path)[0]
    state, rows, files, opened = {}, [], {}, set()
    for cid, events in by_card.items():
        st, hold, deps = "", False, []
        for e in events:
            d = e.get("data") or {}
            if e.get("kind") == "state":
                st = d.get("state") or st
            elif e.get("kind") in ("created", "update"):
                hold = d["runner_hold"] if "runner_hold" in d else hold
                deps = d["depends_on"] if "depends_on" in d else deps
                if "scope_files" in d:
                    files[cid] = set(d["scope_files"] or [])
                if d.get("runner_resume"):
                    opened.add(cid)
        state[cid] = st
        if st == "routed":
            rows.append((cid, events, hold, deps or []))
    busy = [c for c in opened if state.get(c) in ("in_progress", "merged")]  # فتحت طلبها ولم تنتهِ: المشغّل لا يبدأ بجانبها ما يشاركها ملفًّا
    out = []
    for cid, events, hold, deps in rows:
        unmet = [d for d in deps if state.get(d) != "published"]
        shared = sorted(c for c in busy if files.get(cid, set()) & files.get(c, set()))
        reason = ("محجوزة حتى تفكّ حجزها" if hold else ("تنتظر نشر " + "، ".join(unmet)) if unmet
                  else ("تنتظر انتهاء " + "، ".join(shared) + " (ملفات مشتركة)") if shared else "في الطابور بانتظار دور المشغّل")
        out.append(dict(card_id=cid, title=ah.title_of(events), reason=reason, held=bool(hold)))
    return sorted(out, key=lambda x: x["card_id"])


def pending_retries(folder=None):
    """طلبات إعادة لم يلتقطها المشغّل بعد: بلا هذا تبقى البطاقة بزرّها دقائق فتتكرّر الإعادة (W-011 وW-012)."""
    folder = Path(folder or ROOT / "requests")
    found = (RETRY_LINE.search(f.read_text(encoding="utf-8")) for f in folder.glob("*.md"))
    return {m[1] for m in found if m}


def needs_decision(path=None, pending=None):
    """بطاقاتٌ أغلقها المشغّل بعد فشلها ولم يُعَد طلبها ولم يقرّ المالك إغلاقها: تبقى ظاهرة حتى قراره."""
    path = Path(path or ah.ledger_path())
    if not path.is_file():
        return []
    by_card = ah.read_events(path)[0]
    made = {cid: next((e.get("data") or {} for e in ev if e.get("kind") == "created"), {}) for cid, ev in by_card.items()}
    retried = {d.get("retry_of") for d in made.values() if d.get("retry_of")} | (pending_retries() if pending is None else pending)
    out = []
    for cid, events in by_card.items():
        d = made[cid]
        if cid[2:10] < NEEDS_SINCE.replace("-", "") or fold(events)["state"] != "closed" or d.get("request_file") in retried or not d.get("request_file"):
            continue
        if any(e.get("kind") == "update" and (e.get("data") or {}).get("owner_dismissed") for e in events):
            continue
        reason = ah.closing_text(events)
        if not reason:
            continue
        notes = [(e.get("data") or {}).get("text", "") for e in events if e.get("kind") == "note"]
        cost = sum(float(m[3]) for m in map(ah.RUN_NOTE.match, notes) if m)
        can_resume = any(e.get("kind") == "update" and (e.get("data") or {}).get("runner_resume") for e in events)  # طلبٌ سُجّل لها: قد يكون ما زال مفتوحاً
        out.append(dict(card_id=cid, title=ah.title_of(events), reason=ah.mask(reason)[:300], cost=round(cost, 2), can_resume=can_resume))
    return sorted(out, key=lambda x: x["card_id"])


def payload(path=None):
    served = served_commit()
    cards = waiting(path, served)
    ready = {c["card_id"] for c in cards if c.get("ready")}  # الجاهزةُ للمعاينة معروضةٌ ببطاقتها: لا تبقى في «الجارية» بنصّ «يجهّز المعاينة»
    return dict(ok=True, up=bool(served), served=served, cards=cards, needs=needs_decision(path), merges=merges(path),
                live=[c for c in live(path) if c["card_id"] not in ready], queued=queued(path))


def _need(params, needs=None):
    cid = str(params.get("card") or "")
    if not CARD_ID.fullmatch(cid) or cid not in {c["card_id"] for c in (needs_decision() if needs is None else needs)}:
        raise request_page.ValidationError("البطاقة لا تنتظر قرارًا", "card")
    return cid


def retry(params, needs=None, path=None):
    """إعادة بزرّ: الطلب الأصلي نفسه مع سبب الفشل، ويلتقطه المشغّل في دورته."""
    cid = _need(params, needs)
    made = next(e.get("data") or {} for e in ah.read_events(Path(path or ah.ledger_path()))[0][cid] if e.get("kind") == "created")
    twin = _live_twin(cid, made.get("problem"), path)
    if twin:  # حاجز التكرار: نسخةٌ جاريةٌ لهذا الطلب بعدُ؛ لا ننشئ بطاقةً ثانية (031 و032 و033)
        raise request_page.ValidationError("للطلب نسخةٌ جاريةٌ الآن: " + twin + " — انتظر نتيجتها قبل إعادةٍ جديدة", "card")
    fields = my_requests.retry_fields(made["request_file"])
    fields.pop("card", None)
    return request_page.submit(fields)


def _live_twin(cid, title, path=None):
    """معرّفُ بطاقةٍ أخرى بالعنوان نفسه لم تنتهِ بعد (وليست هذه)؛ وإلا سلسلةٌ فارغة."""
    by_card = ah.read_events(Path(path or ah.ledger_path()))[0]
    for other, evs in by_card.items():
        if other == cid:
            continue
        made = next((e.get("data") or {} for e in evs if e.get("kind") == "created"), None)
        if not made or made.get("problem") != title:
            continue
        state = next(((e.get("data") or {}).get("state") for e in reversed(evs) if e.get("kind") == "state"), "")
        if state not in ah.TERMINAL:
            return other
    return ""


def dismiss(params, run=subprocess.run, needs=None):
    cid = _need(params, needs)
    p = run([sys.executable, str(ROOT / "tools" / "runner.py"), "--dismiss", cid], cwd=str(ROOT), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=60)
    if p.returncode:
        raise request_page.ValidationError((p.stderr or "تعذّر التسجيل").strip()[-200:], "")
    return dict(ok=True, message=(p.stdout or "").strip()[-200:])


def reopen(params, run=subprocess.run, needs=None):
    """استئنافٌ بزرّ على الطلب المفتوح نفسه (بلا بناءٍ جديد)؛ يرفضه المشغّلُ إن كان الطلب دُمج أو أُغلق."""
    cid = _need(params, needs)
    p = run([sys.executable, str(ROOT / "tools" / "runner.py"), "--reopen", cid], cwd=str(ROOT), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=120)
    if p.returncode:
        raise request_page.ValidationError(((p.stdout or "") + (p.stderr or "") or "تعذّر الاستئناف").strip()[-200:], "")
    return dict(ok=True, message=(p.stdout or "").strip()[-200:])


def password(_params=None, env=None):
    """كلمة حسابات المعاينة المحلية للنسخ؛ لا تُضمَّن في الصفحة."""
    env = Path(env or ROOT / "tools" / ".preview_accounts.env")
    for line in env.read_text(encoding="utf-8").splitlines():
        key, _, value = line.partition("=")
        if key.strip() == "PREVIEW_ACCOUNTS_PASSWORD":
            return dict(ok=True, password=value.strip())
    raise request_page.ValidationError("كلمة المعاينة غير موجودة", "")


def decide(params, run=subprocess.run, cards=None):
    """اعتماد أو رفض من الزرّ: البطاقة منتظرة، والاعتماد لما يُعرض الآن، والرفض بسبب."""
    cid = str(params.get("card") or "")
    approve = params.get("approve") is True
    reason = " ".join(str(params.get("reason") or "").split())[:MAX_REASON]
    if not CARD_ID.fullmatch(cid):
        raise request_page.ValidationError("معرّف بطاقة غير صالح", "card")
    card = next((c for c in (waiting() if cards is None else cards) if c["card_id"] == cid), None)
    if card is None:
        raise request_page.ValidationError("البطاقة لا تنتظر معاينة", "card")
    if approve and not card["ready"]:
        raise request_page.ValidationError("هذه البطاقة غير معروضة الآن", "card")
    if not approve and not reason:
        raise request_page.ValidationError("الرفض يحتاج سببًا", "reason")
    cmd = [sys.executable, str(ROOT / "tools" / "runner.py")] + (["--approve", cid] if approve else ["--reject", cid, "--reason", reason])
    cmd += ["--via", " ".join(str(params.get("_via") or "mizan").split())[:160]]
    p = run(cmd, cwd=str(ROOT), capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
    text = (p.stdout or p.stderr or "").strip()[-300:]
    if p.returncode:
        raise request_page.ValidationError(text or "تعذّر تسجيل القرار", "")
    return dict(ok=True, message=text)
