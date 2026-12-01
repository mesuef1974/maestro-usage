"""خادم محلي اختياري للّوحة: يقدّم reports\\index.html ويشغّل دورة تحميل فورية عند ضغط «تحديث فوري».

يربط 127.0.0.1 فقط، ولا يعمل إلا ما تشغّله بيدك (ليس مهمة دائمة). التشغيل: python src\\serve.py [--port 8790]
المسارات: GET / (الصفحة الواحدة، والصفحات القديمة تحوَّل إلى أقسامها)، GET /assets/platform.css (الأسلوب المركزي)، GET /reportN_*.csv (ملفات التقارير)، POST /refresh (دورة تحميل ثم JSON)،
POST /storage/{scan|plan|apply|restore|purge} (أدوات حجم البيانات؛ التغييرات تتطلّب confirm=true).
"""
import argparse
import gzip
import json
import os
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hourly_page  # noqa: E402
import product_share  # noqa: E402
import reports  # noqa: E402
import my_requests  # noqa: E402
import request_files  # noqa: E402
import request_page  # noqa: E402
import run_cycle  # noqa: E402
import server_guard  # noqa: E402
import runner_page  # noqa: E402
import automation_history  # noqa: E402
import preview_desk  # noqa: E402
import storage_scan  # noqa: E402
import usage_db  # noqa: E402

PAGES = {"/": "index.html", "/index.html": "index.html"}
# روابط الصفحات القديمة تحوَّل إلى قسمها في الصفحة الواحدة (محفوظات المتصفح والإشارات المرجعية لا تنكسر)
LEGACY = {"plan.html": "quota", "hourly.html": "usage", "cache.html": "usage", "origins.html": "usage", "summary.html": "usage", "skills.html": "skills",
          "data.html": "data", "storage.html": "data", "flow.html": "auto", "runner.html": "auto", "automation.html": "auto", "request.html": "auto"}
FONT_RE = re.compile(r"^/assets/fonts/[A-Za-z-]+\.ttf$")
CSV_RE = re.compile(r"^/(report\d_[a-z_]+\.csv)$")


def live_plan():
    """لقطات الحصة من القاعدة مباشرةً (أرقام فقط)، دون انتظار إعادة بناء الصفحات."""
    con = usage_db.connect_reader()  # قراءة فقط: لا تنتظر قفل الدورة
    try:
        return hourly_page.plan_rows(con)
    finally:
        con.close()


STORAGE_RE = re.compile(r"^/storage/(scan|plan|apply|restore|purge)$")


def live_storage(op, params):
    """أدوات حجم البيانات على اتصال خاص؛ بعد أي تغيير يُعاد المسح فورًا كي تعكسه الصفحة عند إعادة البناء."""
    con = usage_db.connect()
    try:
        out = storage_scan.handle(op, params, con)
        if op in ("apply", "restore", "purge"):
            out["rescan"] = storage_scan.run(con, force=True)
        return out
    finally:
        con.close()


def make_server(port, reports_dir=None, refresh_fn=None, plan_fn=None, storage_fn=None, runner_fn=None, history_fn=None, history_card_fn=None):
    reports_dir = reports_dir or reports.REPORTS_DIR
    storage_fn = storage_fn or live_storage
    refresh_fn = refresh_fn or run_cycle.force_or_wait  # زر التحديث يفرض البناء وينتظر دورة مجدولة إن كانت تعمل؛ يأخذ لحظة الطلب
    plan_fn = plan_fn or live_plan
    runner_fn = runner_fn or runner_page.snapshot  # «المشغّل الحيّ»: لقطة الدفتر عند كلّ طلب (تقرأ فقط)
    history_fn = history_fn or automation_history.live  # تاريخ الأتمتة: الفهرس يتبع الدفتر عند كلّ طلب
    history_card_fn = history_card_fn or automation_history.live_card
    lock = threading.Lock()  # دورة واحدة في وقت واحد
    request_rate = request_page.RateLimit(request_page.RATE_PER_HOUR)
    upload_rate = request_page.RateLimit(60)  # الرفع يتكرر أكثر من الإرسال (إضافة ملف ثم آخر)

    class Handler(BaseHTTPRequestHandler):
        server_version = "MaestroUsage"

        def log_message(self, *a):  # بلا سجلات (لا تلوّث الطرفية)
            pass

        def _send(self, code, body, ctype):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            if len(body) > 1024 and "gzip" in (self.headers.get("Accept-Encoding") or "") and not ctype.startswith("font/"):
                body = gzip.compress(body, 6)  # الصفحة نصّ متكرّر: الضغط يقلّصها إلى نحو الخُمس
                self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def _host_ok(self):
            host = (self.headers.get("Host") or "").lower()
            origin = self.headers.get("Origin")
            own = {"127.0.0.1:%d" % self.server.server_address[1], "localhost:%d" % self.server.server_address[1]}
            return host in own and (origin is None or origin.split("://", 1)[-1].lower() in own)

        def do_GET(self):
            path = self.path.split("?", 1)[0]
            if path == "/favicon.ico":  # يمنع خطأ 404 في وحدة تحكم المتصفح
                return self._send(204, b"", "image/x-icon")
            if path == "/plan.json":
                if not self._host_ok():  # كبقية الواجهات: مضيف محلي فقط
                    return self._send(403, b"forbidden", "text/plain; charset=utf-8")
                body = json.dumps(plan_fn(), ensure_ascii=False).encode("utf-8")
                return self._send(200, body, "application/json")
            if path == "/api/my_requests" or (path.startswith("/api/my_requests/") and path.endswith("/retry")):
                if not self._host_ok():
                    return self._send(403, b"forbidden", "text/plain; charset=utf-8")
                try:
                    if path == "/api/my_requests":
                        out, code = {"requests": my_requests.list_requests()}, 200
                    else:
                        out, code = {"ok": True, "fields": my_requests.retry_fields(path.split("/")[3])}, 200
                except (ValueError, OSError) as exc:
                    out, code = {"ok": False, "error": str(exc)[:200]}, 400
                return self._send(code, json.dumps(out, ensure_ascii=False).encode("utf-8"), "application/json")
            if path in ("/api/files", "/api/similar"):  # إكمال «الملفات المتوقَّعة» وكشف التكرار: قراءة فقط، مضيف محلي فقط
                if not self._host_ok():
                    return self._send(403, b"forbidden", "text/plain; charset=utf-8")
                q = parse_qs(urlsplit(self.path).query)
                if path == "/api/files":
                    out = {"files": request_page.match_files((q.get("q") or [""])[0][:100])}
                else:
                    out = {"similar": request_page.similar((q.get("title") or [""])[0][:200])}
                return self._send(200, json.dumps(out, ensure_ascii=False).encode("utf-8"), "application/json")
            if path == "/health.json":  # صحة الدورة: ما كتبته آخر دورة + بصمة الخادم ووقته
                if not self._host_ok():
                    return self._send(403, b"forbidden", "text/plain; charset=utf-8")
                try:
                    with open(run_cycle.HEALTH, encoding="utf-8") as f:
                        h = json.load(f)
                except (OSError, ValueError):
                    h = {"ts": None, "ok": None, "error": "لا سجل صحة بعد"}
                h["now"] = usage_db.now_iso()
                return self._send(200, json.dumps(h, ensure_ascii=False).encode("utf-8"), "application/json")
            if path == "/preview.json":  # مكتب المعاينة: قراءة من الدفتر و8500
                if not self._host_ok():
                    return self._send(403, b"forbidden", "text/plain; charset=utf-8")
                return self._send(200, json.dumps(preview_desk.payload(), ensure_ascii=False).encode("utf-8"), "application/json")
            if path == "/runner.json":
                if not self._host_ok():
                    return self._send(403, b"forbidden", "text/plain; charset=utf-8")
                try:
                    out, code = runner_fn(), 200
                except Exception as exc:  # noqa: BLE001 — مصدر خارجيّ (دفتر مجلّد المدير): لا يُسقط الخادم
                    out, code = {"ok": False, "error": str(exc)[:200]}, 503
                return self._send(code, json.dumps(out, ensure_ascii=False).encode("utf-8"), "application/json")
            if path in ("/automation.json", "/automation/card.json"):
                if not self._host_ok():
                    return self._send(403, b"forbidden", "text/plain; charset=utf-8")
                q = parse_qs(urlsplit(self.path).query)
                try:
                    if path == "/automation.json":
                        out, code = history_fn(q.get("era", ["all"])[0]), 200
                    else:
                        out = history_card_fn(q.get("id", [""])[0])
                        out, code = (out, 200) if out else ({"ok": False, "error": "لا بطاقة بهذا المعرّف"}, 404)
                except Exception as exc:  # noqa: BLE001 — مصدر خارجيّ (دفتر مجلّد المدير): لا يُسقط الخادم
                    out, code = {"ok": False, "error": str(exc)[:200]}, 503
                return self._send(code, json.dumps(out, ensure_ascii=False).encode("utf-8"), "application/json")
            if path[1:] in LEGACY:
                self.send_response(301)
                self.send_header("Location", "/#" + LEGACY[path[1:]])
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if path in PAGES:
                name, ctype = PAGES[path], "text/html; charset=utf-8"
            elif path == "/assets/platform.css":
                name, ctype = "assets/platform.css", "text/css; charset=utf-8"
            elif FONT_RE.match(path):
                name, ctype = path[1:], "font/ttf"
            else:
                m = CSV_RE.match(path)
                if not m:
                    return self._send(404, b"not found", "text/plain; charset=utf-8")
                name, ctype = m.group(1), "text/csv; charset=utf-8"
            try:
                with open(os.path.join(reports_dir, name), "rb") as f:
                    body = f.read()
            except OSError:
                return self._send(404, b"not found", "text/plain; charset=utf-8")
            self._send(200, body, ctype)

        def _json(self, code, out):
            self._send(code, json.dumps(out, ensure_ascii=False).encode("utf-8"), "application/json")

        def _reject(self, code, out):
            """رفضٌ قبل قراءة الجسم: يُستهلك الجسم الصغير أوّلًا وإلا قطع ويندوز الاتصالَ على العميل (WinError 10053/10054) فتفشل الاختبارات عشوائيًّا."""
            self._drain_body()
            return self._json(code, out)

        def _drain_body(self):
            """يقرأ ما وصل من الجسم (حتى سقفٍ صغير) قبل ردّ الرفض؛ وما فوق السقف يُغلق معه الاتصال بعد الردّ."""
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                n = 0
            if 0 < n <= 1 << 20:
                try:
                    self.rfile.read(n)
                except OSError:
                    pass
            elif n:
                self.close_connection = True

        def _reject_unsized(self, code, out):
            """رفضٌ بلا طولٍ صالح (411 و400): لا يُعرف حجم الجسم فيُقرأ ما يصل خلال مهلة قصيرة (حتى سقفٍ صغير) ثم يُغلق الاتصال؛ وإلا بقي الجسم غير مقروء فقطع ويندوز الاتصالَ على العميل قبل قراءة الردّ (WinError 10053)."""
            self.close_connection = True
            old = self.connection.gettimeout()
            try:
                self.connection.settimeout(0.2)
                got = 0
                while got <= 1 << 20:
                    chunk = self.rfile.read1(65536)
                    if not chunk:
                        break
                    got += len(chunk)
            except OSError:
                pass
            finally:
                self.connection.settimeout(old)
            return self._json(code, out)

        def _origin_strict_ok(self):
            """كلّ POST: Host وOrigin معاً من القائمة البيضاء؛ غيابُ Origin يُرفض (المتصفّح يرسله دائماً مع POST)."""
            origin = self.headers.get("Origin")
            port = self.server.server_address[1]
            own = {"127.0.0.1:%d" % port, "localhost:%d" % port}
            return self._host_ok() and origin is not None and origin.split("://", 1)[-1].lower() in own

        def _post_request(self, fn=None, rate=True):
            """POST /request (يكتب) و/request/preview (لا يكتب ولا يُحسب على حدّ الساعة): الشروط نفسها من المصدر والنوع والطول."""
            fn = fn or request_page.submit
            if not self._origin_strict_ok():
                return self._reject(403, {"error": "مصدر الطلب غير مسموح", "field": ""})
            if not (self.headers.get("Content-Type") or "").lower().startswith("application/json"):
                return self._reject(415, {"error": "نوع المحتوى يجب أن يكون application/json", "field": ""})
            raw_len = self.headers.get("Content-Length")
            if raw_len is None:
                return self._reject_unsized(411, {"error": "طول المحتوى مطلوب", "field": ""})
            try:
                n = int(raw_len)
            except ValueError:
                return self._reject_unsized(400, {"error": "طول المحتوى غير صالح", "field": ""})
            if n > request_page.MAX_BODY:
                return self._reject(413, {"error": "الطلب أكبر من الحد المسموح", "field": ""})
            if rate and not request_rate.allow():
                return self._reject(429, {"error": "عدد الطلبات تجاوز الحد في الساعة", "field": ""})
            try:
                params = json.loads(self.rfile.read(n).decode("utf-8") or "{}")
                if not isinstance(params, dict):
                    raise request_page.ValidationError("جسم غير صالح", "")
                if fn is preview_desk.decide:  # مصدرُ القرار يُكتب في الدفتر للتدقيق: عنوان العميل والمتصفح والصفحة المرسِلة
                    params["_via"] = "mizan ip=%s ua=%s origin=%s" % (self.client_address[0], (self.headers.get("User-Agent") or "")[:70], self.headers.get("Origin") or "")
                return self._json(200, fn(params))
            except request_page.ValidationError as exc:
                return self._json(400, {"error": str(exc)[:200], "field": exc.field})
            except (ValueError, OSError) as exc:
                return self._json(400, {"error": str(exc)[:200], "field": ""})

        def _post_upload(self):
            """رفع المرفقات إلى مجلد مؤقت: المصدر نفسه، multipart فقط، الطول إلزامي وسقفه قبل القراءة، ثم فحص كل ملف."""
            if not self._origin_strict_ok():
                return self._reject(403, {"error": "مصدر الطلب غير مسموح", "name": ""})
            ctype = self.headers.get("Content-Type") or ""
            if not ctype.lower().startswith("multipart/form-data"):
                return self._reject(415, {"error": "نوع المحتوى يجب أن يكون multipart/form-data", "name": ""})
            raw_len = self.headers.get("Content-Length")
            if raw_len is None:
                return self._reject_unsized(411, {"error": "طول المحتوى مطلوب", "name": ""})
            try:
                n = int(raw_len)
            except ValueError:
                return self._reject_unsized(400, {"error": "طول المحتوى غير صالح", "name": ""})
            if n > request_files.MAX_BODY:
                return self._reject(413, {"error": "المرفقات أكبر من 25MB", "name": ""})
            if not upload_rate.allow():
                return self._reject(429, {"error": "عدد مرات الرفع تجاوز الحد في الساعة", "name": ""})
            try:
                fields, files = request_files.parse_multipart(ctype, self.rfile.read(n))
                return self._json(200, request_files.stage(fields, files, request_page.pii_pattern()))
            except request_files.UploadError as exc:
                return self._json(exc.code, {"error": str(exc)[:200], "name": exc.name})
            except OSError as exc:
                return self._json(500, {"error": "تعذّر حفظ المرفقات: " + str(exc)[:120], "name": ""})

        def do_POST(self):
            path = self.path.split("?", 1)[0]
            if path == "/request":  # استمارة «طلب جديد»: تكتب ملفاً في requests/ فقط، بلا نموذج
                return self._post_request()
            if path == "/request/preview":  # معاينة الطلب كما سيقرؤه المشغّل وملاحظات جاهزيته؛ لا كتابة
                return self._post_request(request_page.preview, rate=False)
            if path == "/preview/decide":  # قرار المالك بالزرّ: يمرّ بـ runner.py نفسه
                return self._post_request(preview_desk.decide, rate=False)
            if path == "/preview/retry":
                return self._post_request(preview_desk.retry, rate=False)
            if path == "/preview/reopen":
                return self._post_request(preview_desk.reopen, rate=False)
            if path == "/preview/dismiss":
                return self._post_request(preview_desk.dismiss, rate=False)
            if path == "/preview/password":
                return self._post_request(preview_desk.password, rate=False)
            if path == "/request/upload":  # المرفقات: multipart منفصل لأن سقف 20000 بايت للنص يبقى كما هو
                return self._post_upload()
            m_cancel = re.match(r"^/request/(web-[0-9-]+)/cancel$", path)
            if m_cancel:  # إلغاء طلب لم يُلتقط بعد: الشرط نفسه من المصدر، ولا جسم
                if not self._origin_strict_ok():
                    return self._json(403, {"error": "مصدر الطلب غير مسموح"})
                try:
                    return self._json(200, my_requests.cancel(m_cancel.group(1)))
                except ValueError as exc:
                    return self._json(409, {"error": str(exc)[:200]})
            if path == "/share":  # نسب المنتجات اليدوية: JSON صغير يُحفظ في data/product_share.json
                if not self._host_ok():
                    return self._send(403, b"forbidden", "text/plain; charset=utf-8")
                try:
                    n = int(self.headers.get("Content-Length") or 0)
                    params = json.loads(self.rfile.read(n).decode("utf-8") or "{}") if n else {}
                    out, code = dict(ok=True, **product_share.save(params)), 200
                except (ValueError, OSError) as exc:
                    out, code = {"ok": False, "error": str(exc)[:200]}, 400
                return self._send(code, json.dumps(out, ensure_ascii=False).encode("utf-8"), "application/json")
            m = STORAGE_RE.match(path)
            if path != "/refresh" and not m:
                return self._send(404, b"not found", "text/plain; charset=utf-8")
            if not self._host_ok():  # يمنع صفحة غريبة من تشغيل الدورة أو أدوات الحجر عبر المتصفح
                return self._send(403, b"forbidden", "text/plain; charset=utf-8")
            if m:  # أدوات حجم البيانات: JSON صغير في الجسم؛ التغييرات تحت قفل الدورة نفسه
                try:
                    n = int(self.headers.get("Content-Length") or 0)
                    params = json.loads(self.rfile.read(n).decode("utf-8") or "{}") if n else {}
                    if not isinstance(params, dict):
                        raise ValueError("جسم غير صالح")
                    with lock:
                        out = storage_fn(m.group(1), params)
                    code = 200
                except (ValueError, OSError) as exc:
                    out, code = {"ok": False, "error": str(exc)[:200]}, 400
                return self._send(code, json.dumps(out, ensure_ascii=False).encode("utf-8"), "application/json")
            t = time.time()
            with lock:  # طلب متراكم خلف قفل الخادم يأخذ لحظته الأصلية فيكتفي ببناء سبقه
                rc = refresh_fn(t)
            body = json.dumps({"ok": rc == 0, "busy": rc == run_cycle.SKIPPED, "seconds": round(time.time() - t, 1)}).encode("utf-8")
            self._send(200, body, "application/json")

    class Server(ThreadingHTTPServer):
        allow_reuse_address = False  # في ويندوز يسمح SO_REUSEADDR بخادمين على المنفذ نفسه فيردّ أقدمهما بكود قديم

    return Server(("127.0.0.1", port), Handler)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--port", type=int, default=8790)
    a = ap.parse_args(argv)
    srv = make_server(a.port)
    server_guard.write_state(a.port)  # بصمة الكود التي يعمل بها هذا الخادم، تفحصها الدورة المجدولة
    print("http://127.0.0.1:%d/  (Ctrl+C للإيقاف)" % a.port, flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
