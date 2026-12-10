"""صفحة «طلب جديد» (D-519م/D-521م): بديل محادثة المالك — تكتب ملفّاً في requests/ بقالب الاستلام نفسه، بصفر توكنز.

POST /request في serve.py ينادي submit(): يتحقّق من الحقول ويكتب requests/<طابع>-<رقم>.md؛ ولا يتصل بنموذج ولا بالدفتر
(الاستلام في delivery_manager_work/tools/runner.py يحوّل الملفّ بطاقةً في دورته التالية).
"""
import hashlib
import os
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

SIZES = ("صغير", "متوسط", "كبير")  # المعروض في الاستمارة؛ يحدّد النموذج في المشغّل
LEGACY_SIZES = ("تصميم",)  # مقبول من الطلبات القديمة (يُقرأ «تحسين واجهة» حجمه كبير)
PRIORITIES = ("P1", "P2", "P3")
TOUCHES = ("الصلاحيات", "الأدوار", "الأمن", "الهجرات")
# مصدر واحد لما «يمسّ»: الأنماط نفسها في FORBIDDEN_GLOBS ببوّابة الدمج (scripts/auto_merge_gate.py في shschool_mvp)؛ اختبار يتحقق من التطابق
TOUCH_GLOBS = {"الأمن": ("*/security/*", "security/*"), "الصلاحيات": ("*permissions*",), "الهجرات": ("*/migrations/*",),
               "الأدوار": ("*rbac*", "*roles*", "*Role*")}
APPROVALS = ("مباشر", "معاينة")  # D-528م: نشر مباشر بعد البوّابة، أو معاينة على 8500 قبل الدمج
MAX = {"title": 120, "ask": 1500, "accept": 1500, "page": 200, "file": 200, "out_of_scope": 500}
MAX_FILES = 20
MAX_BODY = 20000  # سقف جسم JSON بالبايت؛ فوقه 413 قبل قراءة الجسم
RATE_PER_HOUR = 20
DEFAULT_DIR = Path.home() / "delivery_manager_work" / "requests"
CRITERIA_PATH = Path(__file__).resolve().parent / "request_criteria.json"
REPO = Path(os.environ.get("MIZAN_REPO") or "D:/shschool_mvp")  # مستودع المنصّة: مصدر إكمال «الملفات المتوقَّعة»
LEDGER_EVENTS = Path(os.environ.get("MAESTRO_EVENTS") or Path.home() / "delivery_manager_work" / "ledger" / "events.jsonl")
SCOPE_REQUIRED = ("خلل", "تحسين واجهة")  # نوعان لا يُرسلان بلا نطاق: النموذج يبحث في المستودع كله فيحرق المحاولات
RECENT_CLOSED_DAYS = 3
VAGUE = ("حسّن", "حسن", "رتّب", "رتب", "طوّر", "طور", "عدّل", "عدل", "اصلح", "أصلح")
# ملفّ القائمة كما في MENU_FILE بـ tools/runner.py: المشغّل يشترط فيه رابطَ كلّ صفحةٍ جديدة (menu_gap) ويضيفه إلى النطاق دائمًا،
# فذِكرُه في «خارج النطاق» يناقض شرطه: W-20261210-003 فشلت جولتين بذلك قبل أن يضيف النموذجُ الرابط (2026-12-10)
MENU_FILE = "templates/base/base.html"
MENU_NOTE = "«خارج النطاق» يذكر ملف القائمة base.html، والمشغّل يشترط فيه رابط كل صفحة جديدة: احذفه منه إن كانت الصفحة جديدة"
SAFE_PATH = re.compile(r"^[\w.\-/]+$")


def criteria_lib():
    """مكتبة المعايير والأنواع من request_criteria.json (بيانات لا شيفرة)."""
    import json
    d = json.loads(CRITERIA_PATH.read_text(encoding="utf-8"))
    d["by_id"] = {c["id"]: c for c in d["criteria"]}
    return d


TYPES = tuple(criteria_lib()["types"])


class RateLimit:
    """حدّ طلباتٍ في الساعة بنافذةٍ منزلقة في الذاكرة (خادمٌ محلّيّ واحد)."""

    def __init__(self, per_hour, clock=time.time):
        self.per_hour, self.clock, self.hits = per_hour, clock, []

    def allow(self):
        now = self.clock()
        self.hits = [t for t in self.hits if now - t < 3600]
        if len(self.hits) >= self.per_hour:
            return False
        self.hits.append(now)
        return True


class ValidationError(ValueError):
    """رفضُ حقل: الرسالة عربيّة و.field اسمُ الحقل (للردّ {"error","field"})."""

    def __init__(self, message, field=""):
        super().__init__(message)
        self.field = field


ALLOWED_KEYS = frozenset({"title", "ask", "accept", "size", "priority", "touches", "approval", "type", "criteria", "page", "files", "out_of_scope", "attachments", "retry_of", "depends_on"})
_PII = None
PII_SOURCE = None  # "ledger" حين يُحمَّل من سجلّ المايسترو، أو "fallback" حين يغيب (نسخة مطابقة هنا)
# نسخةٌ مطابقة لتعبير سجلّ المايسترو (tools/ledger.py: _PII) تُستعمل إن غاب السجلّ، فلا تتعطّل صفحة الطلب ولا اختباراتها خارج جهاز المالك
_PII_FALLBACK = re.compile(r"\b\d{9,}\b|[\w.+-]+@[\w-]+\.[\w.]+")


def ledger_source():
    return Path(os.environ.get("MAESTRO_LEDGER") or Path.home() / "delivery_manager_work" / "tools" / "ledger.py")


def pii_pattern():
    """تعبيرُ البيانات الشخصيّة من سجلّ المايسترو إن وُجد (المصدرُ الأصل)، وإلا النسخةُ المطابقة هنا مع تسجيل المصدر في PII_SOURCE."""
    global _PII, PII_SOURCE
    if _PII is None:
        src = ledger_source()
        if src.is_file():
            import importlib.util
            spec = importlib.util.spec_from_file_location("maestro_ledger_pii", src)
            mod = importlib.util.module_from_spec(spec)
            sys.path.insert(0, str(src.parent))
            spec.loader.exec_module(mod)
            _PII, PII_SOURCE = mod._PII, "ledger"
        else:
            _PII, PII_SOURCE = _PII_FALLBACK, "fallback"
    return _PII


def requests_dir():
    return Path(os.environ.get("RUNNER_REQUESTS") or DEFAULT_DIR)


def _clean(v, limit):
    return re.sub(r"[\r\n]+", " ", str(v or "")).strip()[:limit]


def _clean_multiline(v, limit):
    """النص متعدد الأسطر يُحفظ في سطر واحد (صيغة الملف: سطر لكل مفتاح) بفاصل « / » فلا تضيع بنية القالب."""
    lines = [ln.strip() for ln in str(v or "").splitlines()]
    return " / ".join(ln for ln in lines if ln)[:limit]


def touches_for_files(files):
    """الخانات التي تمسّها الملفات المعلنة بأنماط البوّابة نفسها (التوجيه المبكر 3.1 من جهة الاستمارة)."""
    from fnmatch import fnmatch
    return sorted({t for f in files for t, globs in TOUCH_GLOBS.items() if any(fnmatch(f, g) for g in globs)}, key=TOUCHES.index)


def readiness(f):
    """مقياس الجاهزية (2.4): ملاحظات لا تمنع الإرسال. الشروط الصلبة لالتقاط المشغّل (pick_card) يضمنها validate نفسه."""
    notes = []
    if len(f["title"].split()) < 3:
        notes.append("العنوان أقل من ثلاث كلمات")
    if len(f["ask"]) < 120:
        notes.append("المطلوب أقصر من 120 حرفًا")
    if len(f["accept_list"]) < 2:
        notes.append("معيار قبول واحد فقط")
    if f["type"] in ("خلل", "تحسين واجهة") and not (f["page"] or f["files"]):
        notes.append("حدّد الصفحة أو الملفات لهذا النوع")
    words = re.findall(r"[\w\u0600-\u06FF]+", f["title"] + " " + f["ask"])
    if words and all(w in VAGUE for w in words[:2]) and len(words) <= 4:
        notes.append("فعل مبهم وحده (حسّن، رتّب، طوّر، عدّل)")
    if f["page"] and MENU_FILE.rsplit("/", 1)[-1] in f["out_of_scope"]:
        notes.append(MENU_NOTE)
    return notes


def validate(params):
    """يعيد حقولاً نظيفة أو يرفع ValidationError برسالة عربيّة وحقل؛ مفاتيحٌ مجهولة ← رفض، ولا ملءَ صامت لأيّ حقل."""
    unknown = sorted(set(params) - ALLOWED_KEYS)
    if unknown:
        raise ValidationError("حقلٌ غير معروف: " + "، ".join(unknown), unknown[0])
    # الزائد عن الحدّ يُرفض ولا يُقصّ: طلبٌ قُصّ بصمت عند 1500 أُغلقت بطاقتاه بلا تغيير (W-20261125-001 و002)
    for field, label in (("title", "العنوان"), ("ask", "المطلوب"), ("page", "الصفحة"), ("out_of_scope", "خارج النطاق")):
        n = len(str(params.get(field) or "").strip())
        if n > MAX[field]:
            raise ValidationError("%s أطول من الحدّ: %d حرفًا والحدّ %d؛ اختصره وضع التفصيل في مرفق" % (label, n, MAX[field]), field)
    lib = criteria_lib()
    title, ask = _clean(params.get("title"), MAX["title"]), _clean_multiline(params.get("ask"), None)  # الحدّ فُحص على النصّ الخام؛ فواصل الأسطر لا تقصّ آخره
    size, prio = str(params.get("size") or ""), str(params.get("priority") or "")
    rtype = str(params.get("type") or "")
    if rtype not in lib["types"]:
        raise ValidationError("اختر نوع الطلب", "type")
    raw = params.get("accept") or []
    extra = [_clean(x, MAX["accept"]) for x in (raw.splitlines() if isinstance(raw, str) else raw)]
    extra = [x for x in extra if x]
    ids = params.get("criteria") or []
    if not isinstance(ids, list) or any(isinstance(i, bool) or not isinstance(i, int) or i not in lib["by_id"] for i in ids):
        raise ValidationError("معيار قبول غير معروف", "criteria")
    ids = sorted(set(ids))
    chosen = [lib["by_id"][i]["text"] for i in ids]
    approval = str(params.get("approval") or ("معاينة" if size in LEGACY_SIZES else lib["types"][rtype]["approval"]))
    if approval not in APPROVALS:
        raise ValidationError("قيمة «الاعتماد» غير صالحة", "approval")
    touches = params.get("touches") or []
    if not isinstance(touches, list) or any(t not in TOUCHES for t in touches):
        raise ValidationError("قيمة «يمسّ» غير صالحة", "touches")
    page = _clean(params.get("page"), MAX["page"])
    files = params.get("files") or []
    if isinstance(files, str):
        files = [x for x in re.split(r"[\n,،]+", files)]
    if not isinstance(files, list) or len(files) > MAX_FILES:
        raise ValidationError("الملفات المتوقَّعة: %d على الأكثر" % MAX_FILES, "files")
    files = [_clean(x, MAX["file"]).replace("\\", "/").lstrip("/") for x in files]
    files = [x for x in files if x]
    if any(".." in x.split("/") or not SAFE_PATH.match(x) for x in files):
        raise ValidationError("مسار ملف غير صالح (أحرف لاتينية وأرقام و/ و. و- فقط، بلا ..)", "files")
    out_of_scope = _clean(params.get("out_of_scope"), MAX["out_of_scope"])
    for field, label, ok in (("title", "العنوان", title), ("ask", "المطلوب", ask), ("accept", "معايير القبول", chosen + extra)):
        if not ok:
            raise ValidationError("الحقل ناقص: " + label, "criteria" if field == "accept" else field)
    heads = [h.strip().rstrip(":").strip() for h in lib["types"][rtype]["template"].splitlines() if h.strip()]
    if sum(h in ask for h in heads) >= 2:  # المطلوب مأخوذ من القالب: لا يُقبل بعناوينه وحدها بلا إجابات
        answered = ask
        for h in sorted(heads, key=len, reverse=True):
            answered = answered.replace(h, "")
        if len(re.sub(r"[\s/:؟?().\d]+", "", answered)) < 8:
            raise ValidationError("املأ القالب بتفاصيل الطلب؛ العناوين وحدها لا تكفي", "ask")
    if size not in SIZES + LEGACY_SIZES:
        raise ValidationError("اختر الحجم", "size")
    if prio not in PRIORITIES:
        raise ValidationError("اختر الأولوية", "priority")
    if not chosen:  # سطرٌ حرّ وحده لا يعطي المشغّلَ فحصًا آليًّا (W-20261105-007 أُرسل كذلك ففشل بلا دليل)
        raise ValidationError("اختر معيار قبول واحدًا على الأقل من القائمة؛ السطر الحرّ إضافة لا بديل", "criteria")
    if rtype in SCOPE_REQUIRED and not (page or files):
        raise ValidationError("حدّد الصفحة أو الملفات المتوقَّعة لنوع «%s»" % rtype, "page")
    pii = pii_pattern()
    for field, text in (("title", title), ("ask", ask), ("accept", " ".join(extra)), ("page", page), ("out_of_scope", out_of_scope)):
        if pii.search(text):
            raise ValidationError("يبدو في الحقل رقم هوية أو بريد؛ تُمنع البيانات الشخصية", field)
    auto = [t for t in touches_for_files(files) if t not in touches]
    touches = sorted(set(touches) | set(auto), key=TOUCHES.index)
    checks = [lib["by_id"][i]["verify"]["check"] for i in ids if lib["by_id"][i]["verify"].get("auto") == "runner"]
    accept_list = chosen + extra
    retry_of = str(params.get("retry_of") or "")
    if retry_of and not re.fullmatch(r"web-\d{8}-\d{6}(?:-\d+)?", retry_of):
        raise ValidationError("مرجع إعادة المحاولة غير صالح", "retry_of")
    deps = [d for d in re.split(r"[\s,،]+", str(params.get("depends_on") or "")) if d]
    if any(not re.fullmatch(r"W-\d{8}-\d{3}", d) for d in deps) or len(deps) > 5:
        raise ValidationError("اعتماد البطاقة: معرّفات بصيغة W-YYYYMMDD-NNN وحدّ أقصى خمسة", "depends_on")
    att = params.get("attachments") or ""
    if att and not re.fullmatch(r"[0-9a-f]{16}", str(att)):
        raise ValidationError("رمز المرفقات غير صالح", "attachments")
    return dict(depends_on=deps, retry_of=retry_of, attachments=att, title=title, ask=ask, accept=" ؛ ".join(accept_list), accept_list=accept_list, size=size, priority=prio, touches=touches,
                auto_touches=auto, approval=approval, type=rtype, criteria=ids, checks=checks, page=page, files=files, out_of_scope=out_of_scope)


def render_body(fields):
    """نصّ ملف الطلب كما يقرؤه المشغّل (intake_requests): سطر لكل مفتاح؛ المفاتيح القديمة أولًا كما هي فلا ينكسر الالتقاط."""
    body = "العنوان: %s\nالمطلوب: %s\nمعايير القبول: %s\nالوسم: %s\nالأولوية: %s\n" % (
        fields["title"], fields["ask"], fields["accept"], fields["size"], fields["priority"])
    body += "الاعتماد: %s\n" % fields["approval"]
    if fields["touches"]:
        body += "يمسّ: %s\n" % "، ".join(fields["touches"])
    body += "النوع: %s\n" % fields["type"]
    if fields["criteria"]:
        body += "معايير مرقّمة: %s\n" % "، ".join(str(i) for i in fields["criteria"])
    if fields["checks"]:
        body += "فحوص المشغّل: %s\n" % "، ".join(fields["checks"])
    if fields["page"]:
        body += "الصفحة: %s\n" % fields["page"]
    if fields["files"]:
        body += "الملفات: %s\n" % "، ".join(fields["files"])
    if fields["out_of_scope"]:
        body += "خارج النطاق: %s\n" % fields["out_of_scope"]
    if fields.get("depends_on"):
        body += "يعتمد على: %s\n" % "، ".join(fields["depends_on"])
    if fields.get("retry_of"):
        body += "إعادة لـ: %s\n" % fields["retry_of"]
    if fields.get("attachments_dir"):
        body += "المرفقات: %s\n" % fields["attachments_dir"]
        body += "ملفات المرفقات: %s\n" % "، ".join("%s|%s" % (f["name"], f["sha256"]) for f in fields["attachments_files"])
    elif fields.get("attachments"):
        body += "المرفقات: (تُربط عند الإرسال)\n"
    return body


def preview(params):
    """معاينة بلا كتابة (2.5): نصّ الملف كما سيقرؤه المشغّل وملاحظات الجاهزية والخانات المضافة من الملفات."""
    f = validate(params)
    return dict(ok=True, body=render_body(f), readiness=readiness(f), auto_touches=f["auto_touches"])


def live_twin(title, exclude=""):
    """طلبٌ أو بطاقةٌ بالعنوان نفسه لم تنتهِ بعد (ملفُّ طلبٍ لم يُلتقط، أو بطاقةٌ غيرُ منتهية)؛ وإلا سلسلةٌ فارغة.
    الحاجزُ هنا لا في زرّ الإعادة وحدَه: كلُّ مسارٍ يصل إلى submit يمرّ به (014 أُنشئت مكرَّرةً بنداءٍ مباشر، 2026-11-09)."""
    head = "العنوان: " + title
    for f in sorted(requests_dir().glob("*.md")):
        try:
            first = f.read_text(encoding="utf-8").splitlines()[:1]
        except OSError:
            continue
        if first and first[0].strip() == head and f.stem != exclude:
            return f.stem
    import automation_history as ah  # noqa: PLC0415 — يستورد هذه الوحدة، فالاستيرادُ عند النداء
    ledger = Path(LEDGER_EVENTS)
    if not ledger.is_file():
        return ""
    for cid, evs in ah.read_events(ledger)[0].items():
        if cid == exclude:
            continue
        made = next((e.get("data") or {} for e in evs if e.get("kind") == "created"), None)
        if not made or made.get("problem") != title:
            continue
        state = next(((e.get("data") or {}).get("state") for e in reversed(evs) if e.get("kind") == "state"), "")
        if state not in ah.TERMINAL:
            return cid
    return ""


def submit(params, now=None):
    """يكتب الطلب ذرّياً (ملف مؤقت في .incoming ثم os.replace) ويعيد {ok, file}؛ ValidationError عند الرفض ولا ملفَّ جزئياً يراه المشغّل."""
    fields = validate(params)
    twin = live_twin(fields["title"])
    if twin:
        raise ValidationError("لهذا العنوان نسخةٌ لم تنتهِ بعد: %s — انتظر نتيجتها أو غيّر العنوان" % twin, "title")
    d = requests_dir()
    (d / ".incoming").mkdir(parents=True, exist_ok=True)
    t = now or time.localtime()
    stamp = time.strftime("%Y%m%d-%H%M%S", t)
    path = d / ("web-%s.md" % stamp)
    n = 1
    while path.exists() or path.with_suffix(".done").exists():  # الملتقَط يُسمّى .done ويبقى اسمُه محجوزاً
        n += 1
        path = d / ("web-%s-%d.md" % (stamp, n))
    if fields["attachments"]:  # الرفع المؤقت يُنقل إلى مجلد باسم الطلب قبل كتابة الطلب نفسه: لا طلب يشير إلى مرفقات غائبة
        import request_files
        try:
            adir, afiles = request_files.bind(fields["attachments"], path.stem)
        except request_files.UploadError as exc:
            raise ValidationError(str(exc), "attachments") from None
        fields.update(attachments_dir=str(adir), attachments_files=afiles)
    body = render_body(fields)
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
    body += "مقدَّم في: %s\nالمصدر: mizan-form\nsha256: %s\n" % (time.strftime("%Y-%m-%dT%H:%M:%S", t), digest)
    tmp = d / ".incoming" / (path.name + ".tmp")
    tmp.write_text(body, encoding="utf-8")
    os.replace(tmp, path)
    return dict(ok=True, file=path.name, auto_touches=fields["auto_touches"], attachments=len(fields.get("attachments_files") or []))


_FILES_CACHE = {"t": 0.0, "files": []}


def repo_files(now=None):
    """ملفات مستودع المنصّة من git ls-files، مخزّنة ساعة؛ فشلها (لا git أو لا مستودع) ← قائمة فارغة."""
    import subprocess
    now = now or time.time()
    if now - _FILES_CACHE["t"] < 3600 and _FILES_CACHE["files"]:
        return _FILES_CACHE["files"]
    try:
        r = subprocess.run(["git", "-C", str(REPO), "ls-files"], capture_output=True, text=True, encoding="utf-8", timeout=20,
                           stdin=subprocess.DEVNULL, creationflags=0x08000000 if sys.platform == "win32" else 0)
        files = [ln for ln in r.stdout.splitlines() if ln] if r.returncode == 0 else []
    except (OSError, subprocess.SubprocessError):
        files = []
    _FILES_CACHE.update(t=now, files=files)
    return files


def match_files(q, files=None, limit=20):
    """إكمال تلقائي: يطابق كل كلمات q (بلا حساسية حالة) في المسار؛ الأقصر أولًا."""
    words = [w for w in str(q or "").lower().replace("\\", "/").split() if w]
    if not words:
        return []
    files = repo_files() if files is None else files
    hits = [f for f in files if all(w in f.lower() for w in words)]
    return sorted(hits, key=lambda f: (len(f), f))[:limit]


_AR_NORM = str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ى": "ي", "ة": "ه", "ـ": None})


def norm_words(text):
    """كلمات للمقارنة: بلا تشكيل، وتوحيد الألف والياء والتاء المربوطة، وبلا كلمات من حرفين فأقل."""
    t = re.sub(r"[\u064B-\u0652\u0670]", "", str(text or "")).translate(_AR_NORM).lower()
    return {w for w in re.findall(r"[\w\u0600-\u06FF]+", t) if len(w) > 2}


CLOSED_STATES = ("closed", "published", "deferred", "merged")  # مثل RELEASING_STATES في ledger.py مع merged (لا يُعاد طلبه)


def open_cards(path=None):
    """بطاقات الدفتر المفتوحة (id، العنوان، الحالة) بقراءة events.jsonl فقط؛ غياب الدفتر ← []."""
    import json
    path = Path(path or LEDGER_EVENTS)
    cards = {}
    try:
        with open(path, encoding="utf-8") as fh:
            for ln in fh:
                try:
                    e = json.loads(ln)
                except ValueError:
                    continue
                cid, data = e.get("id"), e.get("data") or {}
                if not cid:
                    continue
                c = cards.setdefault(cid, {"id": cid, "title": "", "state": "", "ts": ""})
                if data.get("problem"):
                    c["title"] = data["problem"]
                if data.get("state"):
                    c["state"], c["ts"] = data["state"], str(e.get("ts") or "")
                if e.get("kind") == "note" and str(data.get("text") or "").startswith("[مشغّل] أُغلقت بتقرير"):
                    c["report"] = str(data["text"])[len("[مشغّل] أُغلقت بتقرير: "):][:160]
    except OSError:
        return []
    from datetime import datetime, timedelta
    cut = (datetime.now() - timedelta(days=RECENT_CLOSED_DAYS)).strftime("%Y-%m-%d")
    # المفتوحة، ومعها ما أُغلق بتقرير حديثًا: إعادة الطلب نفسه بالصياغة نفسها تفشل غالبًا للسبب نفسه
    return [c for c in cards.values() if c["title"] and (c["state"] not in CLOSED_STATES or (c["state"] == "closed" and c.get("report") and c["ts"][:10] >= cut))]


def similar(title, cards=None, limit=3):
    """بطاقات مفتوحة يشبه عنوانها العنوان المكتوب (تقاطع الكلمات ÷ الأصغر ≥ نصف)؛ الأشبه أولًا."""
    a = norm_words(title)
    if len(a) < 2:
        return []
    cards = open_cards() if cards is None else cards
    out = []
    for c in cards:
        b = norm_words(c["title"])
        if not b:
            continue
        score = len(a & b) / min(len(a), len(b))
        if score >= 0.5:
            out.append(dict(id=c["id"], title=c["title"], state=c["state"], score=round(score, 2), report=c.get("report", "")))
    return sorted(out, key=lambda x: -x["score"])[:limit]


def payload():
    lib = criteria_lib()
    return dict(request=dict(api="request", sizes=list(SIZES), priorities=list(PRIORITIES), touches=list(TOUCHES), approvals=list(APPROVALS),
                             types=lib["types"], criteria=lib["criteria"], touch_globs={k: list(v) for k, v in TOUCH_GLOBS.items()},
                             max_files=MAX_FILES, vague=list(VAGUE), upload=_upload_cfg(),
                             menu_file=MENU_FILE.rsplit("/", 1)[-1], menu_note=MENU_NOTE))


def _upload_cfg():
    import request_files as rf
    return dict(api="request/upload", max_files=rf.MAX_FILES, max_file=rf.MAX_FILE, max_total=rf.MAX_TOTAL, confirm=rf.CONFIRM_TEXT,
                exts=sorted(rf.EXT_KIND), kinds={k: list(v[0]) for k, v in rf.KINDS.items()})


