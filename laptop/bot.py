# -*- coding: utf-8 -*-
"""Personal Telegram bot: video downloads (yt-dlp, runs on this PC) + reminders (SQLite, Egypt time).
Stdlib only. Long polling. Safe to kill/restart at any time: reminders and offset live in SQLite."""
import datetime as dt, json, os, re, shutil, socket, sqlite3, subprocess, sys, tempfile, threading, time, queue, uuid
import urllib.request, urllib.error

BASE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(BASE, "data")
os.makedirs(DATA, exist_ok=True)
LOG = os.path.join(DATA, "bot.log")
API_ROOT = os.environ.get("TG_API", "https://api.telegram.org")
LIMIT = 49 * 1024 * 1024  # Telegram bot upload cap is 50MB; stay under it
HEIGHTS = [720, 480, 360, 240, 144]
URL_RE = re.compile(r"https?://[^\s]+", re.I)


def log(*a):
    line = time.strftime("%Y-%m-%d %H:%M:%S ") + " ".join(str(x) for x in a)
    try:
        if os.path.exists(LOG) and os.path.getsize(LOG) > 2_000_000:
            os.replace(LOG, LOG + ".old")
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass
    try:
        print(line, flush=True)
    except Exception:
        pass


# ---------------- Egypt time (no tzdata needed) ----------------
def _last_weekday(year, month, weekday):  # weekday: Mon=0..Sun=6
    d = dt.date(year, month + 1, 1) - dt.timedelta(days=1) if month < 12 else dt.date(year, 12, 31)
    while d.weekday() != weekday:
        d -= dt.timedelta(days=1)
    return d


def cairo_offset_hours(utc_ts):
    """Egypt: UTC+2, DST UTC+3 from last Friday of April 00:00 to last Thursday of October 24:00 (rule since 2023)."""
    y = dt.datetime.utcfromtimestamp(utc_ts).year
    s = _last_weekday(y, 4, 4)
    e = _last_weekday(y, 10, 3)
    start = dt.datetime(s.year, s.month, s.day) - dt.timedelta(hours=2)          # 00:00 local (UTC+2)
    end = dt.datetime(e.year, e.month, e.day) + dt.timedelta(days=1) - dt.timedelta(hours=3)  # 24:00 local (UTC+3)
    t = dt.datetime.utcfromtimestamp(utc_ts)
    return 3 if start <= t < end else 2


def cairo_parts(utc_ts):
    t = dt.datetime.utcfromtimestamp(utc_ts + cairo_offset_hours(utc_ts) * 3600)
    return t.year, t.month, t.day, t.hour, t.minute


def cairo_to_utc(y, mo, d, h, mi):
    naive = dt.datetime(y, mo, 1, 0, 0) + dt.timedelta(days=d - 1, hours=h, minutes=mi)
    base = (naive - dt.datetime(1970, 1, 1)).total_seconds()
    for off in (2, 3):
        cand = base - off * 3600
        if cairo_offset_hours(cand) == off:
            return cand
    return base - 2 * 3600


def show_cairo(utc_ts):
    y, mo, d, h, mi = cairo_parts(utc_ts)
    h12 = 12 if h % 12 == 0 else h % 12
    return "%04d-%02d-%02d %d:%02d %s" % (y, mo, d, h12, mi, "ص" if h < 12 else "م")


def next_daily(utc_ts):
    y, mo, d, h, mi = cairo_parts(utc_ts)
    return cairo_to_utc(y, mo, d + 1, h, mi)


# ---------------- reminder parser (Arabic/English) ----------------
_AR = "٠١٢٣٤٥٦٧٨٩"
PM = {"مساء", "المغرب", "بالليل", "الليل", "ليلا", "العصر", "pm", "م"}
AM = {"صباحا", "الصبح", "فجرا", "الفجر", "am", "ص"}
PERIOD = "(مساء|المغرب|بالليل|الليل|ليلا|العصر|الظهر|صباحا|الصبح|فجرا|الفجر|pm|am|م|ص)"
HELP_TIME = ("مفهمتش الوقت. جرّب مثلاً:\nفكرني بعد ساعتين أذاكر\nفكرني بكرة الساعة 5 مساءً أكلم أحمد\n"
             "فكرني كل يوم الساعة 8 صباحاً أشرب مياه")


def _norm(s):
    s = "".join(str(_AR.index(c)) if c in _AR else c for c in s)
    return s.replace("أ", "ا").replace("إ", "ا").replace("آ", "ا").replace("ى", "ي").replace("ة", "ه").lower()


def parse_reminder(text, now=None):
    now = time.time() if now is None else now
    t = _norm(text)
    cuts = []

    def cut(m):
        cuts.append((m.start(), m.end()))

    def text_of():
        out, pos = "", 0
        for a, b in sorted(cuts):
            if a > pos:
                out += text[pos:a]
            pos = max(pos, b)
        out += text[pos:]
        out = re.sub(r"\s+", " ", out).strip(" \t,،:.-")
        out = re.sub(r"^(ان|اني|اللي|عشان|ل)\s+", "", out).strip()
        return out or "تذكير"

    m = re.match(r"^\s*(/remind\s*)?(فكرني|ذكرني|remind me)\s*", t)
    if m:
        cut(m)
    repeat = None
    m = re.search(r"(كل يوم|يوميا)", t)
    if m:
        repeat = "daily"
        cut(m)
    m = re.search(r"بعد\s+(نص ساعه|نصف ساعه|ربع ساعه|ساعتين|دقيقتين|يومين|(\d+)\s*(دقيقه|دقايق|ساعه|ساعات|يوم|ايام)|(ساعه|دقيقه|يوم))", t)
    if m:
        w = m.group(1)
        if re.search("نص|نصف", w): sec = 1800
        elif "ربع" in w: sec = 900
        elif w == "ساعتين": sec = 7200
        elif w == "دقيقتين": sec = 120
        elif w == "يومين": sec = 172800
        else:
            n = int(m.group(2)) if m.group(2) else 1
            u = m.group(3) or m.group(4)
            sec = n * (60 if re.search("دقيق|دقايق", u) else 3600 if "ساع" in u else 86400)
        cut(m)
        return {"due": now + sec, "text": text_of(), "repeat": None if sec < 86400 else repeat}
    day_off = None
    m = re.search(r"(بعد بكره|بكره|غدا|النهارده|انهارده|اليوم)", t)
    if m:
        day_off = 2 if "بعد بكر" in m.group(1) else 1 if re.search("بكر|غدا", m.group(1)) else 0
        cut(m)
    m = re.search(r"(?:الساعه|ساعه|at)\s*(\d{1,2})(?::(\d{2}))?\s*" + PERIOD + r"?|(\d{1,2}):(\d{2})\s*" + PERIOD + r"?", t)
    if not m:
        return {"error": HELP_TIME}
    cut(m)
    h = int(m.group(1) or m.group(4))
    mi = int(m.group(2) or m.group(5) or 0)
    period = m.group(3) or m.group(6)
    if h > 23 or mi > 59:
        return {"error": "الوقت غلط."}
    y, mo, d, _, _ = cairo_parts(now)

    def cand(hh, off):
        return cairo_to_utc(y, mo, d + off, hh, mi)

    if period or h >= 13 or h == 0:
        if period and h <= 12:
            if period in PM and h < 12: h += 12
            elif period == "الظهر" and h < 6: h += 12
            elif period in AM and h == 12: h = 0
        if day_off is not None:
            due = cand(h, day_off)
        else:
            due = cand(h, 0)
            if due <= now:
                due = cand(h, 1)
    elif day_off is not None:
        hh = 12 if h == 12 else h + 12 if h <= 6 else h
        due = cand(hh, day_off)
    else:
        opts = [cand(hh, off) for off in (0, 1) for hh in ([0, 12] if h == 12 else [h, h + 12])]
        due = min(x for x in opts if x > now)
    return {"due": due, "text": text_of(), "repeat": repeat}


# ---------------- storage ----------------
_db = sqlite3.connect(os.path.join(DATA, "bot.db"), check_same_thread=False)
_dblock = threading.RLock()
with _db:
    _db.executescript("""
    CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT);
    CREATE TABLE IF NOT EXISTS reminders (id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL,
      text TEXT NOT NULL, due_at REAL NOT NULL, repeat TEXT, done INTEGER NOT NULL DEFAULT 0);
    CREATE TABLE IF NOT EXISTS state (chat_id INTEGER PRIMARY KEY, state TEXT);
    """)


def db(sql, args=(), one=False, many=False):
    with _dblock:
        cur = _db.execute(sql, args)
        _db.commit()
        if one: return cur.fetchone()
        if many: return cur.fetchall()
        return cur


def kv_get(k, d=None):
    r = db("SELECT v FROM kv WHERE k=?", (k,), one=True)
    return r[0] if r else d


def kv_set(k, v):
    db("INSERT INTO kv(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, str(v)))


# ---------------- telegram ----------------
TOKEN = ""


def api(method, payload=None, timeout=70):
    data = json.dumps(payload or {}).encode()
    req = urllib.request.Request("%s/bot%s/%s" % (API_ROOT, TOKEN, method), data=data, headers={"content-type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read().decode())
        except Exception:
            return {"ok": False, "error_code": e.code}
    except Exception as e:
        return {"ok": False, "description": str(e), "error_code": -1}


def send(chat, text, **extra):
    p = {"chat_id": chat, "text": text[:4000]}
    p.update(extra)
    return api("sendMessage", p, timeout=30)


def upload(chat, method, field, path, caption, extra=None):
    boundary = uuid.uuid4().hex
    parts = []
    fields = {"chat_id": str(chat), "caption": (caption or "")[:900]}
    fields.update(extra or {})
    for k, v in fields.items():
        parts.append(("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n" % (boundary, k, v)).encode())
    with open(path, "rb") as f:
        body = f.read()
    fname = os.path.basename(path)
    parts.append(("--%s\r\nContent-Disposition: form-data; name=\"%s\"; filename=\"%s\"\r\nContent-Type: application/octet-stream\r\n\r\n" % (boundary, field, fname)).encode())
    parts.append(body)
    parts.append(("\r\n--%s--\r\n" % boundary).encode())
    data = b"".join(parts)
    req = urllib.request.Request("%s/bot%s/%s" % (API_ROOT, TOKEN, method), data=data,
                                 headers={"content-type": "multipart/form-data; boundary=" + boundary})
    try:
        with urllib.request.urlopen(req, timeout=900) as r:
            return json.loads(r.read().decode()).get("ok", False)
    except urllib.error.HTTPError as e:
        log("upload http error", e.code, e.read()[:200])
        return False
    except Exception as e:
        log("upload error", e)
        return False


# ---------------- downloads ----------------
YTDLP = os.environ.get("YTDLP_CMD")
if YTDLP:
    YTDLP_CMD = YTDLP.split()
else:
    exe = os.path.join(BASE, "tools", "yt-dlp.exe")
    YTDLP_CMD = [exe]
FFMPEG_DIR = os.path.join(BASE, "tools")
_last_update = [0.0]
NOWIN = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW


def run(cmd, timeout):
    return subprocess.run(cmd, capture_output=True, timeout=timeout, creationflags=NOWIN)


def maybe_update_ytdlp():
    if os.environ.get("YTDLP_CMD") or time.time() - _last_update[0] < 6 * 3600:
        return
    _last_update[0] = time.time()
    try:
        r = run(YTDLP_CMD + ["-U"], 180)
        log("yt-dlp update:", (r.stdout or b"").decode("utf-8", "ignore").strip()[-200:])
    except Exception as e:
        log("yt-dlp update failed", e)


def friendly_error(err):
    m = err.lower()
    if "sign in to confirm" in m or "not a bot" in m:
        return "يوتيوب طلب تسجيل دخول. جرّب لينك تاني، ولو اتكرر قولي."
    if "login" in m or "log in" in m or "private" in m or "cookies" in m or "authentication" in m:
        return "الفيديو ده خاص أو محتاج تسجيل دخول. مقدرتش أنزّله."
    if "unsupported url" in m:
        return "اللينك ده مش مدعوم."
    if "not available" in m or "unavailable" in m or "removed" in m or "not found" in m:
        return "الفيديو مش متاح (اتحذف أو محجوب)."
    last = [l for l in err.strip().splitlines() if l.strip()]
    return "فشل التحميل: " + (last[-1][:200] if last else "سبب غير معروف")


def ytdlp(url, outtmpl, fmt, extra=()):
    cmd = YTDLP_CMD + ["--no-playlist", "--no-warnings", "--no-progress", "--newline", "--max-filesize", "49M",
                       "--merge-output-format", "mp4", "--retries", "3", "--socket-timeout", "30",
                       "--ffmpeg-location", FFMPEG_DIR, "-f", fmt, "-o", outtmpl]
    cookies = os.path.join(DATA, "cookies.txt")
    if os.path.exists(cookies):
        cmd += ["--cookies", cookies]
    cmd += list(extra) + [url]
    r = run(cmd, 1500)
    return r.returncode, (r.stderr or b"").decode("utf-8", "ignore") + (r.stdout or b"").decode("utf-8", "ignore")


def info_of(url):
    cmd = YTDLP_CMD + ["--no-playlist", "--no-warnings", "--skip-download", "--print", "%(title)s\n%(duration)s\n%(width)s\n%(height)s", url]
    cookies = os.path.join(DATA, "cookies.txt")
    if os.path.exists(cookies):
        cmd[1:1] = ["--cookies", cookies]
    r = run(cmd, 120)
    out = (r.stdout or b"").decode("utf-8", "ignore").splitlines()
    return r.returncode, out, (r.stderr or b"").decode("utf-8", "ignore")


def pick(tmp, exts):
    files = [os.path.join(tmp, f) for f in os.listdir(tmp) if f.lower().endswith(exts)]
    files = [f for f in files if os.path.getsize(f) > 0]
    return max(files, key=os.path.getmtime) if files else None


def clean(tmp):
    for f in os.listdir(tmp):
        try: os.remove(os.path.join(tmp, f))
        except Exception: pass


def to_int(x):
    try: return str(int(float(x)))
    except Exception: return None


def download_job(chat, url, audio_only):
    status = send(chat, "⏳ جاري التحميل...")
    sid = (status.get("result") or {}).get("message_id")
    tmp = tempfile.mkdtemp(prefix="tgdl_", dir=DATA)
    done = False
    try:
        maybe_update_ytdlp()
        rc, out, err = info_of(url)
        if rc != 0 and not out:
            send(chat, "❌ " + friendly_error(err))
            return
        title = out[0] if out else ""
        dur, w, h = (to_int(out[1]) if len(out) > 1 else None, to_int(out[2]) if len(out) > 2 else None, to_int(out[3]) if len(out) > 3 else None)
        last_err = ""
        if not audio_only:
            for hh in HEIGHTS:
                clean(tmp)
                fmt = ("bv*[height<=%d][vcodec^=avc1]+ba[ext=m4a]/b[height<=%d][ext=mp4]/bv*[height<=%d]+ba/b[height<=%d]" % (hh, hh, hh, hh))
                rc, o = ytdlp(url, os.path.join(tmp, "v.%(ext)s"), fmt)
                if rc != 0 and "requested format" in o.lower():
                    rc, o = ytdlp(url, os.path.join(tmp, "v.%(ext)s"), "b/bv*+ba/w")
                path = pick(tmp, (".mp4", ".mkv", ".webm", ".mov"))
                if path and os.path.getsize(path) <= LIMIT:
                    extra = {"supports_streaming": "true"}
                    for k, v in (("duration", dur), ("width", w), ("height", h)):
                        if v: extra[k] = v
                    ok = upload(chat, "sendVideo", "video", path, title, extra) or upload(chat, "sendDocument", "document", path, title)
                    if not ok:
                        send(chat, "❌ التحميل خلص بس الرفع على تلجرام فشل.")
                    done = True
                    return
                if rc != 0 and "larger than" not in o.lower():
                    last_err = o
                    break
            if last_err:
                send(chat, "❌ " + friendly_error(last_err))
                return
        clean(tmp)
        rc, o = ytdlp(url, os.path.join(tmp, "a.%(ext)s"), "ba[ext=m4a]/ba")
        path = pick(tmp, (".m4a", ".mp3", ".opus", ".webm", ".ogg", ".aac"))
        if path and os.path.getsize(path) <= LIMIT:
            if not audio_only:
                send(chat, "الفيديو أكبر من 50 ميجا فهبعتلك الصوت بس.")
            ok = upload(chat, "sendAudio", "audio", path, title, {"title": (title or "audio")[:100]}) or upload(chat, "sendDocument", "document", path, title)
            if not ok:
                send(chat, "❌ الرفع على تلجرام فشل.")
            done = True
            return
        send(chat, "❌ الفيديو طويل جداً ومينفعش يتبعت على تلجرام (الحد 50 ميجا).")
    except Exception as e:
        log("download error", repr(e))
        send(chat, "❌ حصل خطأ في التحميل.")
    finally:
        if sid:
            api("deleteMessage", {"chat_id": chat, "message_id": sid}, timeout=15)
        shutil.rmtree(tmp, ignore_errors=True)


jobs = queue.Queue()


def download_worker():
    while True:
        chat, url, audio = jobs.get()
        try:
            download_job(chat, url, audio)
        except Exception as e:
            log("worker error", repr(e))


# ---------------- reminders loop ----------------
def reminder_loop():
    while True:
        try:
            now = time.time()
            rows = db("SELECT id,chat_id,text,due_at,repeat FROM reminders WHERE done=0 AND due_at<=? ORDER BY due_at LIMIT 30", (now,), many=True)
            for rid, chat, text, due, rep in rows:
                late = now - due > 180
                msg = "⏰ تذكير:\n" + text + ("\n(متأخر، كان ميعاده %s)" % show_cairo(due) if late else "")
                r = send(chat, msg)
                if not r.get("ok") and r.get("error_code") not in (400, 403):
                    break  # network down: retry on next loop, nothing lost
                if rep == "daily":
                    n = next_daily(due)
                    while n <= now:
                        n = next_daily(n)
                    db("UPDATE reminders SET due_at=? WHERE id=?", (n, rid))
                else:
                    db("UPDATE reminders SET done=1 WHERE id=?", (rid,))
        except Exception as e:
            log("reminder loop error", repr(e))
        time.sleep(15)


# ---------------- handlers ----------------
MENU = {"keyboard": [[{"text": "⏰ تذكيراتي"}, {"text": "❓ مساعدة"}]], "resize_keyboard": True}
HELP = ("أهلاً يا حوده 👋\n\n⬇️ تحميل: ابعتلي أي لينك فيديو وأنا أنزّله وأبعتهولك.\n"
        "🎵 صوت بس: اكتب «صوت» قبل اللينك.\n\n⏰ تذكير: اكتب مثلاً\nفكرني بعد ساعتين أذاكر\nفكرني بكرة الساعة 5 مساءً أكلم أحمد\n"
        "فكرني كل يوم الساعة 8 صباحاً أشرب مياه\n\nالأوقات بتوقيت مصر. «تذكيراتي» بيعرض اللي عندك وتقدر تمسح منها.")


def list_reminders(chat):
    rows = db("SELECT id,text,due_at,repeat FROM reminders WHERE chat_id=? AND done=0 ORDER BY due_at LIMIT 30", (chat,), many=True)
    if not rows:
        return send(chat, "مفيش تذكيرات حالياً.")
    kb = [[{"text": ("🗑 %s %s%s" % (show_cairo(d), t, " (يومي)" if rp else ""))[:60], "callback_data": "del:%d" % i}] for i, t, d, rp in rows]
    return send(chat, "تذكيراتك (اضغط على واحد عشان تمسحه):", reply_markup={"inline_keyboard": kb})


def handle(u):
    cq = u.get("callback_query")
    if cq:
        chat = cq["message"]["chat"]["id"]
        api("answerCallbackQuery", {"callback_query_id": cq["id"]}, timeout=15)
        owner = kv_get("owner_id")
        if owner and str(cq["from"]["id"]) == owner and cq.get("data", "").startswith("del:"):
            db("UPDATE reminders SET done=1 WHERE id=? AND chat_id=?", (int(cq["data"][4:]), chat))
            send(chat, "اتمسح 🗑")
            list_reminders(chat)
        return
    msg = u.get("message")
    if not msg or msg.get("chat", {}).get("type") != "private" or "from" not in msg:
        return
    chat, uid = msg["chat"]["id"], msg["from"]["id"]
    text = (msg.get("text") or "").strip()
    owner = kv_get("owner_id")
    if not owner or str(uid) != owner:
        return send(chat, "ده بوت خاص.")
    if not text:
        return send(chat, "ابعت لينك أو نص.", reply_markup=MENU)
    if text.startswith("/start") and not kv_get("welcomed"):
        kv_set("welcomed", "1")
        send(chat, "تم التأكد إنك صاحب البوت ✅")
    if text.startswith("/start") or text.startswith("/help") or "مساعدة" in text:
        return send(chat, HELP, reply_markup=MENU)
    if text.startswith("/reminders") or "تذكيراتي" in text:
        return list_reminders(chat)
    urls = URL_RE.findall(text)
    if urls:
        audio = bool(re.match(r"^\s*(صوت|mp3|audio)\b", text, re.I))
        for url in urls[:5]:
            jobs.put((chat, url, audio))
        return
    if re.search(r"(فكرني|ذكرني|remind)", text, re.I) or re.search(r"\d", text):
        r = parse_reminder(text)
        if "error" in r:
            return send(chat, r["error"])
        db("INSERT INTO reminders(chat_id,text,due_at,repeat) VALUES(?,?,?,?)", (chat, r["text"], r["due"], r["repeat"]))
        return send(chat, "تمام ✅\n⏰ %s (بتوقيت مصر)%s\n📝 %s" % (show_cairo(r["due"]), " - كل يوم" if r["repeat"] else "", r["text"]))
    return send(chat, HELP, reply_markup=MENU)


def main():
    global TOKEN
    # one instance only
    lock = socket.socket()
    try:
        lock.bind(("127.0.0.1", 47653))
    except OSError:
        log("another instance is already running")
        return 3
    tp = os.path.join(DATA, "token.txt")
    if not os.path.exists(tp):
        log("token.txt missing")
        return 2
    TOKEN = open(tp, encoding="utf-8").read().strip()
    # The owner is fixed during setup (data/owner_id.txt). Nobody can claim the bot by sending /start.
    op = os.path.join(DATA, "owner_id.txt")
    if os.path.exists(op):
        oid = open(op, encoding="utf-8").read().strip()
        if oid.isdigit():
            kv_set("owner_id", oid)
    if not kv_get("owner_id"):
        log("owner_id.txt missing: refusing to start")
        return 5
    me = api("getMe", timeout=30)
    if not me.get("ok"):
        log("getMe failed", me)
        if me.get("error_code") == 401:
            return 4
    else:
        log("bot started as @%s" % me["result"].get("username"))
    api("deleteWebhook", {"drop_pending_updates": False}, timeout=30)
    threading.Thread(target=download_worker, daemon=True).start()
    threading.Thread(target=reminder_loop, daemon=True).start()
    delay = 1
    while True:
        try:
            off = int(kv_get("offset", "0"))
            r = api("getUpdates", {"offset": off, "timeout": 50, "allowed_updates": ["message", "callback_query"]}, timeout=70)
            if not r.get("ok"):
                if r.get("error_code") == 401:
                    log("token rejected")
                    return 4
                if r.get("error_code") == 409:
                    log("409 conflict: another bot instance is polling")
                time.sleep(min(delay, 30))
                delay = min(delay * 2, 30)
                continue
            delay = 1
            for u in r["result"]:
                try:
                    handle(u)
                except Exception as e:
                    log("handle error", repr(e))
                kv_set("offset", u["update_id"] + 1)
        except Exception as e:
            log("loop error", repr(e))
            time.sleep(5)


if __name__ == "__main__":
    sys.exit(main() or 0)
