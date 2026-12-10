"""حارس الخادم: يضمن أن خادم ميزان (127.0.0.1:8790) يعمل بالكود الحالي.

المشكلة: الخادم يحمل كوده في الذاكرة، فبعد أي تحديث يبقى يقدّم القائمة والصفحات القديمة (ويردّ «غير موجودة» للصفحات الجديدة)
حتى يُعاد تشغيله يدويًّا. الحل: يكتب الخادم عند بدئه بصمة الكود في data/serve_state.json، وتفحصها الدورة المجدولة (كل دقيقة):
إن اختلفت البصمة أو غاب الملف (خادم قديم) أوقفت العملية المستمعة على المنفذ وشغّلت خادمًا جديدًا بلا نافذة.
ويعيد تشغيله كذلك إن علِق: قفل الدورة بيده أطول من الحد، أو لا يردّ على /health.json مرّاتٍ متتالية (2026-12-10).
لا يعمل إلا في ويندوز، ولا يبدأ خادمًا لم يكن شغّالًا (من أوقفه بيده يبقى موقوفًا). أرقام وعمليات فقط، بلا نصوص.
"""

import hashlib
import http.client
import json
import os
import subprocess
import sys
import time

SRC = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(SRC)
STATE = os.path.join(ROOT, "data", "serve_state.json")
PORT = 8790
EXTS = (".py", ".html", ".css", ".js")


def fingerprint():
    """بصمة الكود: أسماء ملفات src وأحجامها ووقت تعديلها (تتغيّر بأي تحديث)."""
    h = hashlib.sha1()
    for base, dirs, files in os.walk(SRC):
        dirs[:] = sorted(d for d in dirs if d != "__pycache__" and d != "fonts")
        for f in sorted(files):
            if f.endswith(EXTS):
                st = os.stat(os.path.join(base, f))
                h.update(("%s/%s:%d:%d;" % (os.path.relpath(base, SRC), f, st.st_size, st.st_mtime_ns // 1_000_000_000)).encode())
    return h.hexdigest()


def write_state(port, pid=None):
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    with open(STATE, "w", encoding="utf-8") as f:
        json.dump({"pid": pid or os.getpid(), "port": port, "fp": fingerprint()}, f)


def read_state():
    try:
        with open(STATE, encoding="utf-8") as f:
            s = json.load(f)
        return s if isinstance(s, dict) else {}
    except (OSError, ValueError):
        return {}


def listener_pid(port, netstat_text):
    """رقم العملية المستمعة على 127.0.0.1:port من خرج netstat -ano (None إن لم توجد)."""
    for ln in netstat_text.splitlines():
        p = ln.split()
        if (
            len(p) >= 5 and p[0].upper() == "TCP" and p[2].endswith(":0") and p[1].rsplit(":", 1)[-1] == str(port)
        ):  # المستمِع: العنوان البعيد :0 (كلمة الحالة تتغيّر بلغة ويندوز)
            try:
                return int(p[4])
            except ValueError:
                return None
    return None


PS_FIND = "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match 'serve\\.py' -and $_.Name -match 'python' } | ForEach-Object { $_.ProcessId }"


def server_pids(port, netstat_text):
    """عمليات الخادم: المستمِعة على المنفذ، وإلا كل عملية بايثون سطر أمرها serve.py (يعمل مع أي لغة ويندوز)."""
    pid = listener_pid(port, netstat_text)
    if pid:
        return [pid]
    r = subprocess.run(
        ["powershell", "-NoProfile", "-Command", PS_FIND], capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL, creationflags=0x08000000
    )
    return [int(x) for x in r.stdout.split() if x.isdigit() and int(x) != os.getpid()]


def is_stale(state, fp):
    return state.get("fp") != fp


def note(msg):
    """آخر نتيجة للحارس في ملف صغير (للتشخيص؛ بلا نصوص مستخدم)."""
    try:
        with open(os.path.join(ROOT, "data", "serve_guard.txt"), "w", encoding="utf-8") as f:
            f.write(msg + "\n")
    except OSError:
        pass


# الخادم المعلّق (2026-12-10): دورةٌ بدأها الخادم داخله علِقت سبع دقائق ونصفًا بلا معالج وهي تحمل قفل الدورة، فتخطّت كلُّ
# الدورات المجدولة وتأخّرت الصفحات أو لم تردّ، والحارس يفحص البصمة وحدها (وnetstat نفسه تجاوز مهلته). فصار يفحص أيضًا:
# قفلَ الدورة بيد الخادم أطول من LOCK_HUNG_SECONDS (الدورة 2–30 ثانية والنسخ الاحتياطي اليومي دقيقة تقريبًا)، وطلبَ
# /health.json الخفيف الذي لا يردّ PROBE_FAILS مرّاتٍ متتالية (دقيقة بين كل فحص، فالتباطؤ العابر لا يكفي).
LOCK = os.path.join(ROOT, "data", "cycle.lock")
PROBE_STATE = os.path.join(ROOT, "data", "serve_probe.json")
LOCK_HUNG_SECONDS = 600
PROBE_FAILS = 3
PROBE_TIMEOUT = 10


def process_image(pid):
    """اسم ملف العملية الحيّة بأحرف صغيرة بلا مسار، أو None إن لم تكن حيّة — بلا عملية فرعية (netstat قد يتجاوز مهلته)."""
    if os.name != "nt" or not pid:
        return None
    import ctypes
    from ctypes import wintypes

    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenProcess.restype = wintypes.HANDLE
    k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    k.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    h = k.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return None
    try:
        code = wintypes.DWORD()
        if not k.GetExitCodeProcess(h, ctypes.byref(code)) or code.value != 259:  # STILL_ACTIVE
            return None
        buf = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(1024)
        if not k.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return ""
        return os.path.basename(buf.value).lower()
    finally:
        k.CloseHandle(h)


def lock_info(path=LOCK, now=None):
    """(رقم العملية، عمر القفل بالثواني) لقفل الدورة، أو None إن لم يوجد أو لم يُقرأ."""
    try:
        with open(path) as f:
            pid = int((f.read() or "0").strip())
        age = (now if now is not None else time.time()) - os.path.getmtime(path)
    except (OSError, ValueError):
        return None
    return pid, age


def probe(port, timeout=PROBE_TIMEOUT):
    """'ok' أو 'refused' (لا مستمع على المنفذ) أو 'timeout' (مستمع لا يردّ) بطلب /health.json."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request("GET", "/health.json")
        conn.getresponse().read(1)
        return "ok"
    except ConnectionRefusedError:
        return "refused"
    except (OSError, http.client.HTTPException):  # مهلة أو قطعٌ أو ردٌّ مبتور: إخفاقٌ يُعدّ
        return "timeout"
    finally:
        conn.close()


def decide(state, fp, lock, probe_result, fails):
    """قرار الحارس لخادمٍ حيّ: (السبب أو None، عدد إخفاقات الفحص الجديد).

    السبب 'code' (بصمة قديمة) أو 'lock' (قفل الدورة بيد الخادم أطول من الحد) أو 'unresponsive' (لا يردّ PROBE_FAILS مرّات).
    """
    if is_stale(state, fp):
        return "code", 0
    if lock and lock[0] == state.get("pid") and lock[1] > LOCK_HUNG_SECONDS:
        return "lock", 0
    if probe_result == "timeout":
        fails += 1
        return ("unresponsive", 0) if fails >= PROBE_FAILS else (None, fails)
    return None, 0


def _read_fails():
    try:
        with open(PROBE_STATE, encoding="utf-8") as f:
            return int(json.load(f).get("fails", 0))
    except (OSError, ValueError, AttributeError, TypeError):
        return 0


def _write_fails(n):
    try:
        with open(PROBE_STATE, "w", encoding="utf-8") as f:
            json.dump({"fails": n}, f)
    except OSError:
        pass


def _restart(pids, port, reason):
    for q in pids:
        subprocess.run(["taskkill", "/F", "/PID", str(q)], capture_output=True, timeout=15, stdin=subprocess.DEVNULL, creationflags=0x08000000)
    lock = lock_info()
    if lock and lock[0] in pids:  # قفلٌ تركته العملية المقتولة: تحريره الآن بدل انتظار فحص حياة صاحبه في الدورة التالية
        try:
            os.remove(LOCK)
        except OSError:
            pass
    note("restarted %s pids %s" % (reason, pids))
    exe = sys.executable
    w = os.path.join(os.path.dirname(exe), "pythonw.exe")
    subprocess.Popen(
        [w if os.path.exists(w) else exe, os.path.join(SRC, "serve.py"), "--port", str(port)],
        cwd=ROOT,
        creationflags=0x00000008 | 0x00000200 | 0x08000000,
        close_fds=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return "restarted " + reason


def _ensure_by_listener(port):
    """لا خادم حيّ في ملف الحالة: يُبحث عن المستمع (netstat، وإن تجاوز مهلته فسطر الأمر عبر PowerShell)."""
    try:
        out = subprocess.run(["netstat", "-ano"], capture_output=True, text=True, timeout=15, stdin=subprocess.DEVNULL, creationflags=0x08000000).stdout
    except subprocess.TimeoutExpired:
        out = ""
    pids = server_pids(port, out)
    if not pids:
        note("none: no listener on %d" % port)
        return "none"
    return _restart(pids, port, "stale")  # مستمعٌ ليس الخادم المسجّل: خادمٌ قديم بلا حالة صالحة


def ensure(port=PORT):
    """يعيد تشغيل الخادم إن كان بكود قديم أو علِق. يعيد 'fresh' أو 'restarted <السبب>' أو 'none' (لا خادم) أو 'skip'."""
    if os.name != "nt":
        return "skip"
    try:
        state = read_state()
        pid = state.get("pid")
        image = process_image(pid)
        if not (image and image.startswith("python")):  # العملية ماتت أو أُعيد رقمها لبرنامج آخر
            return _ensure_by_listener(port)
        result = probe(port)
        reason, fails = decide(state, fingerprint(), lock_info(), result, _read_fails())
        _write_fails(fails)
        if reason is None:
            return "none" if result == "refused" else "fresh"
        return _restart([pid], port, reason)
    except Exception as exc:  # noqa: BLE001 — الحارس لا يوقف الدورة
        note(type(exc).__name__ + " " + str(exc)[:120])
        return "skip"
