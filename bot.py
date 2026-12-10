# -*- coding: utf-8 -*-
"""Personal Telegram bot for Railway (Docker worker, long polling).
Features: Arabic reminders, page watches (price / keyword / availability), daily summary, settings.
Stdlib only. All state lives in SQLite on DATA_DIR (a Railway volume at /data), so a
restart keeps reminders, watches, settings and the getUpdates offset."""
import datetime as dt, html, json, os, re, socket, sqlite3, sys, threading, time
import urllib.request, urllib.error

BASE = os.path.dirname(os.path.abspath(__file__))
DATA = os.environ.get("DATA_DIR") or os.path.join(BASE, "data")
os.makedirs(DATA, exist_ok=True)
API_ROOT = os.environ.get("TG_API", "https://api.telegram.org").rstrip("/")
URL_RE = re.compile(r"https?://[^\s<>]+", re.I)
MAX_WATCHES = 5
WATCH_EVERY = max(5, int(os.environ.get("WATCH_INTERVAL_SECONDS", "2400")))  # 40 min in production
LOG = os.path.join(DATA, "bot.log")
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"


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


def rss_kb():
    try:
        with open("/proc/self/status") as f:
            for ln in f:
                if ln.startswith("VmRSS:"):
                    return int(ln.split()[1])
    except Exception:
        pass
    return 0


# ---------------- Egypt time (no tzdata needed) ----------------
def _last_weekday(year, month, weekday):
    d = dt.date(year, month + 1, 1) - dt.timedelta(days=1) if month < 12 else dt.date(year, 12, 31)
    while d.weekday() != weekday:
        d -= dt.timedelta(days=1)
    return d


def cairo_offset_hours(utc_ts):
    y = dt.datetime.utcfromtimestamp(utc_ts).year
    s, e = _last_weekday(y, 4, 4), _last_weekday(y, 10, 3)
    start = dt.datetime(s.year, s.month, s.day) - dt.timedelta(hours=2)
    end = dt.datetime(e.year, e.month, e.day) + dt.timedelta(days=1) - dt.timedelta(hours=3)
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


def clock(utc_ts):
    """12-hour clock, e.g. 5:00 م"""
    _, _, _, h, mi = cairo_parts(utc_ts)
    h12 = 12 if h % 12 == 0 else h % 12
    return "%d:%02d %s" % (h12, mi, "ص" if h < 12 else "م")


def show_cairo(utc_ts):
    y, mo, d, _, _ = cairo_parts(utc_ts)
    return "%04d-%02d-%02d %s" % (y, mo, d, clock(utc_ts))


def when_phrase(utc_ts, now=None):
    """بكرة ٥:٠٠ م / النهاردة ٥:٠٠ م / ٥:٠٠ م / 12-10 ٥:٠٠ م"""
    now = time.time() if now is None else now
    y, mo, d, _, _ = cairo_parts(utc_ts)
    ny, nm, nd, _, _ = cairo_parts(now)
    today = dt.date(ny, nm, nd)
    day = dt.date(y, mo, d)
    diff = (day - today).days
    if diff == 0:
        return "النهاردة " + clock(utc_ts)
    if diff == 1:
        return "بكرة " + clock(utc_ts)
    if diff == 2:
        return "بعد بكرة " + clock(utc_ts)
    return "%d/%d %s" % (d, mo, clock(utc_ts))


def next_daily(utc_ts):
    y, mo, d, h, mi = cairo_parts(utc_ts)
    return cairo_to_utc(y, mo, d + 1, h, mi)


# ---------------- reminder parser (Arabic/English) ----------------
_AR = "٠١٢٣٤٥٦٧٨٩"
PM = {"مساء", "المغرب", "بالليل", "الليل", "ليلا", "العصر", "pm", "م"}
AM = {"صباحا", "الصبح", "فجرا", "الفجر", "am", "ص"}
PERIOD = "(مساء|المغرب|بالليل|الليل|ليلا|العصر|الظهر|صباحا|الصبح|فجرا|الفجر|pm|am|م|ص)"
HELP_TIME = "مفهمتش الوقت. جرّب: «فكرني بكرة ٥ العصر أروح الجيم»"


TASHKEEL = "\u064b\u064c\u064d\u064e\u064f\u0650\u0651\u0652\u0653\u0654\u0655\u0670"


def _norm(s):
    s = "".join(c for c in s if c not in TASHKEEL)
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
        out = "".join(c for c in out if c not in TASHKEEL)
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
        if re.search("نص|نصف", w):
            sec = 1800
        elif "ربع" in w:
            sec = 900
        elif w == "ساعتين":
            sec = 7200
        elif w == "دقيقتين":
            sec = 120
        elif w == "يومين":
            sec = 172800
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
    m = re.search(r"(?:الساعه|ساعه|at)\s*(\d{1,2})(?::(\d{2}))?\s*" + PERIOD + r"?|(\d{1,2}):(\d{2})\s*" + PERIOD + r"?|(\d{1,2})\s*" + PERIOD, t)
    if not m:
        return {"error": HELP_TIME}
    cut(m)
    h = int(m.group(1) or m.group(4) or m.group(7))
    mi = int(m.group(2) or m.group(5) or 0)
    period = m.group(3) or m.group(6) or m.group(8)
    if h > 23 or mi > 59:
        return {"error": "الوقت غلط."}
    y, mo, d, _, _ = cairo_parts(now)

    def cand(hh, off):
        return cairo_to_utc(y, mo, d + off, hh, mi)

    if period or h >= 13 or h == 0:
        if period and h <= 12:
            if period in PM and h < 12:
                h += 12
            elif period == "الظهر" and h < 6:
                h += 12
            elif period in AM and h == 12:
                h = 0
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
_db = sqlite3.connect(os.path.join(DATA, "bot.db"), check_same_thread=False, timeout=30)
_dblock = threading.RLock()
with _db:
    _db.execute("PRAGMA journal_mode=WAL")
    _db.executescript("""
    CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT);
    CREATE TABLE IF NOT EXISTS reminders (id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL,
      text TEXT NOT NULL, due_at REAL NOT NULL, repeat TEXT, done INTEGER NOT NULL DEFAULT 0);
    CREATE TABLE IF NOT EXISTS state (chat_id INTEGER PRIMARY KEY, state TEXT);
    CREATE TABLE IF NOT EXISTS watchers (id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL,
      url TEXT NOT NULL, kind TEXT NOT NULL, target TEXT, label TEXT, last_value TEXT,
      last_check REAL DEFAULT 0, fails INTEGER DEFAULT 0, active INTEGER NOT NULL DEFAULT 1,
      created REAL NOT NULL);
    CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL,
      kind TEXT NOT NULL, text TEXT NOT NULL, ts REAL NOT NULL);
    """)


def db(sql, args=(), one=False, many=False):
    with _dblock:
        cur = _db.execute(sql, args)
        _db.commit()
        if one:
            return cur.fetchone()
        if many:
            return cur.fetchall()
        return cur


def kv_get(k, d=None):
    r = db("SELECT v FROM kv WHERE k=?", (k,), one=True)
    return r[0] if r else d


def kv_set(k, v):
    db("INSERT INTO kv(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, str(v)))


def event(chat, kind, text):
    db("INSERT INTO events(chat_id,kind,text,ts) VALUES(?,?,?,?)", (chat, kind, text, time.time()))


# ---------------- telegram ----------------
TOKEN = ""


def api(method, payload=None, timeout=70):
    data = json.dumps(payload or {}).encode()
    req = urllib.request.Request("%s/bot%s/%s" % (API_ROOT, TOKEN, method), data=data,
                                 headers={"content-type": "application/json"})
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
    p = {"chat_id": chat, "text": text[:4000], "disable_web_page_preview": True}
    p.update(extra)
    return api("sendMessage", p, timeout=30)


def edit(chat, message_id, text, **extra):
    p = {"chat_id": chat, "message_id": message_id, "text": text[:4000]}
    p.update(extra)
    return api("editMessageText", p, timeout=30)


# ---------------- page watches ----------------
PRICE_RE = re.compile(r"(?:egp|usd|eur|sar|aed|ج\.?م|جنيه|\$|€|£|ريال|درهم)\s*([\d][\d,\.]*)|([\d][\d,\.]*)\s*(?:egp|usd|eur|sar|aed|ج\.?م|جنيه|\$|€|£|ريال|درهم)", re.I)
OUT_WORDS = ("out of stock", "sold out", "unavailable", "غير متوفر", "نفد", "خلص", "مش متوفر")
IN_WORDS = ("in stock", "add to cart", "add to basket", "متوفر", "أضف إلى السلة", "اشتري")


def fetch_page(url, limit=2_500_000):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "ar,en;q=0.8"})
    with urllib.request.urlopen(req, timeout=25) as r:
        raw = r.read(limit)
        enc = "utf-8"
        m = re.search(r"charset=([\w-]+)", r.headers.get("content-type", ""), re.I)
        if m:
            enc = m.group(1)
        return raw.decode(enc, "ignore")


def page_text(src):
    src = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", src)
    txt = re.sub(r"(?s)<[^>]+>", " ", src)
    txt = html.unescape(txt)
    return re.sub(r"\s+", " ", txt).strip()


def page_value(src, kind, target):
    txt = page_text(src)
    low = txt.lower()
    if kind == "price":
        m = PRICE_RE.search(txt)
        if m:
            return (m.group(1) or m.group(2)).replace(",", "")
        m = re.search(r'"price"\s*:\s*"?([\d\.,]+)', src)
        if m:
            return m.group(1).replace(",", "")
        return None
    if kind == "keyword":
        t = (target or "").strip().lower()
        if not t:
            return None
        hit = t in low
        i = low.find(t)
        return "1|" + (txt[max(0, i - 60):i + 90] if hit else "")
    # availability
    if any(w in low for w in OUT_WORDS):
        return "out"
    if any(w in low for w in IN_WORDS):
        return "in"
    return None


def watch_describe(w):
    if w["kind"] == "price":
        return "السعر"
    if w["kind"] == "keyword":
        return "كلمة «%s»" % (w["target"] or "")
    return "التوفر"


def check_watch(w):
    """returns (changed, new_value, human)"""
    try:
        src = fetch_page(w["url"])
    except Exception as e:
        log("watch fetch failed", w["id"], repr(e))
        return None, None, None
    val = page_value(src, w["kind"], w["target"])
    if val is None:
        return None, None, None
    old = w["last_value"]
    if old is None:
        return False, val, None
    if val == old:
        return False, val, None
    if w["kind"] == "price":
        return True, val, "السعر بقى %s" % val
    if w["kind"] == "keyword":
        was = old.startswith("1|")
        now = val.startswith("1|")
        if now and not was:
            return True, val, "لقيت «%s» في الصفحة" % (w["target"] or "")
        if was and not now:
            return True, val, "«%s» اختفت من الصفحة" % (w["target"] or "")
        return False, val, None
    if val == "out":
        return True, val, "بقى مش متوفر"
    return True, val, "بقى متوفر"


def watch_loop():
    while True:
        try:
            now = time.time()
            due = db("SELECT * FROM watchers WHERE active=1 AND last_check<=? ORDER BY last_check LIMIT 2",
                     (now - WATCH_EVERY,), many=True)
            for row in due:
                w = {"id": row[0], "chat_id": row[1], "url": row[2], "kind": row[3], "target": row[4],
                     "label": row[5], "last_value": row[6]}
                changed, val, human = check_watch(w)
                db("UPDATE watchers SET last_check=? WHERE id=?", (now, w["id"]))
                if changed:
                    msg = "👀 %s\n%s\n%s" % (w["label"] or "صفحة", human, w["url"])
                    send(w["chat_id"], msg)
                    event(w["chat_id"], "watch", msg)
                if val is not None and val != w["last_value"]:
                    db("UPDATE watchers SET last_value=? WHERE id=?", (val, w["id"]))
        except Exception as e:
            log("watch loop error", repr(e))
        time.sleep(min(30, WATCH_EVERY))


# ---------------- reminders + summary loops ----------------
def reminder_loop():
    while True:
        try:
            now = time.time()
            rows = db("SELECT id,chat_id,text,due_at,repeat FROM reminders WHERE done=0 AND due_at<=? ORDER BY due_at LIMIT 30",
                      (now,), many=True)
            for rid, chat, text, due, rep in rows:
                late = now - due > 300
                msg = "⏰ " + text + ("\n(كان معاده %s)" % clock(due) if late else "")
                r = send(chat, msg)
                if not r.get("ok") and r.get("error_code") not in (400, 403):
                    break
                event(chat, "reminder", text)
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


def day_bounds(now=None):
    now = time.time() if now is None else now
    y, mo, d, _, _ = cairo_parts(now)
    return cairo_to_utc(y, mo, d, 0, 0), cairo_to_utc(y, mo, d + 1, 0, 0)


def build_summary(chat, now=None):
    now = time.time() if now is None else now
    a, b = day_bounds(now)
    y, mo, d, _, _ = cairo_parts(now)
    lines = ["📋 ملخص النهاردة %d/%d" % (d, mo), ""]
    rem = db("SELECT text,due_at FROM reminders WHERE chat_id=? AND done=0 AND due_at<? ORDER BY due_at LIMIT 20",
             (chat, b), many=True)
    lines.append("⏰ تذكيرات النهاردة:")
    if rem:
        for t, due in rem:
            lines.append("• %s — %s" % (clock(due), t))
    else:
        lines.append("• مفيش")
    evs = db("SELECT text FROM events WHERE chat_id=? AND kind='watch' AND ts>=? ORDER BY ts DESC LIMIT 10",
             (chat, now - 86400), many=True)
    lines.append("")
    lines.append("👀 تغييرات الصفحات:")
    if evs:
        for (t,) in evs[:5]:
            first = t.splitlines()[1] if len(t.splitlines()) > 1 else t
            lines.append("• " + first[:70])
    else:
        lines.append("• مفيش")
    nw = db("SELECT COUNT(*) FROM watchers WHERE chat_id=? AND active=1", (chat,), one=True)[0]
    nr = db("SELECT COUNT(*) FROM reminders WHERE chat_id=? AND done=0 AND due_at>=?", (chat, now), one=True)[0]
    lines.append("")
    lines.append("📌 مستني منك: %d صفحة بتتابعها، %d تذكير جاي." % (nw, nr))
    return "\n".join(lines)


def summary_loop():
    while True:
        try:
            now = time.time()
            chat = kv_get("owner_chat") or kv_get("owner_id")
            target = int(kv_get("daily_time", "1260"))
            y, mo, d, h, mi = cairo_parts(now)
            today = "%04d-%02d-%02d" % (y, mo, d)
            if chat and (h * 60 + mi) >= target and kv_get("daily_last") != today:
                r = send(chat, build_summary(int(chat)))
                if r.get("ok") or r.get("error_code") in (400, 403):
                    kv_set("daily_last", today)
        except Exception as e:
            log("summary loop error", repr(e))
        time.sleep(20)


# ---------------- menus + handlers ----------------
MENU_TEXT = "أهلاً يا حوده 👋\nاختار:"
MENU_KB = {"inline_keyboard": [
    [{"text": "➕ تذكير جديد", "callback_data": "rem"}, {"text": "⏰ تذكيراتي", "callback_data": "rl"}],
    [{"text": "👀 متابعة صفحة", "callback_data": "watch"}, {"text": "📊 الملخص اليومي", "callback_data": "sum"}],
    [{"text": "⚙️ الإعدادات", "callback_data": "set"}],
]}
SET_KB = {"inline_keyboard": [
    [{"text": "🕘 وقت الملخص اليومي", "callback_data": "sumtime"}],
    [{"text": "👀 الصفحات اللي بتتابعها", "callback_data": "wl"}],
    [{"text": "⏰ تذكيراتي", "callback_data": "rl"}],
    [{"text": "⬅️ رجوع", "callback_data": "menu"}],
]}
BACK = {"inline_keyboard": [[{"text": "⬅️ رجوع", "callback_data": "menu"}]]}
HELP_TEXT = ("قول: «فكرني بكرة ٥ العصر أروح الجيم».\n"
             "أو ابعت لينك صفحة وأنا أتابع سعرها أو كلمة فيها.")


def show_menu(chat):
    return send(chat, MENU_TEXT, reply_markup=MENU_KB)


def show_settings(chat):
    t = int(kv_get("daily_time", "1260"))
    h, m = t // 60, t % 60
    h12 = 12 if h % 12 == 0 else h % 12
    return send(chat, "⚙️ الإعدادات\nالملخص اليومي: %d:%02d %s" % (h12, m, "ص" if h < 12 else "م"), reply_markup=SET_KB)


def list_reminders(chat):
    rows = db("SELECT id,text,due_at,repeat FROM reminders WHERE chat_id=? AND done=0 ORDER BY due_at LIMIT 30",
              (chat,), many=True)
    if not rows:
        return send(chat, "مفيش تذكيرات.", reply_markup=BACK)
    kb = [[{"text": ("🗑 %s — %s%s" % (when_phrase(d), t, " (يومي)" if rp else ""))[:60],
            "callback_data": "rdel:%d" % i}] for i, t, d, rp in rows]
    kb.append([{"text": "⬅️ رجوع", "callback_data": "menu"}])
    return send(chat, "تذكيراتك (دوس على واحد يمسحه):", reply_markup={"inline_keyboard": kb})


def list_watches(chat):
    rows = db("SELECT id,url,kind,target,label,last_value FROM watchers WHERE chat_id=? AND active=1 ORDER BY id",
              (chat,), many=True)
    if not rows:
        return send(chat, "مفيش صفحات بتتابعها.", reply_markup=BACK)
    kb = [[{"text": ("🗑 %s — %s" % (r[4] or r[1][:25], watch_describe({"kind": r[2], "target": r[3]})))[:60],
            "callback_data": "wdel:%d" % r[0]}] for r in rows]
    kb.append([{"text": "⬅️ رجوع", "callback_data": "menu"}])
    return send(chat, "الصفحات (%d/%d):" % (len(rows), MAX_WATCHES), reply_markup={"inline_keyboard": kb})


def parse_watch(text):
    urls = URL_RE.findall(text)
    if not urls:
        return None
    url = urls[0]
    rest = text.replace(url, " ")
    low = _norm(rest)
    kind, target = "price", None
    if re.search(r"(كلمه|keyword|نص)", low):
        kind = "keyword"
        m = re.search(r"(?:كلمه|keyword|نص)\s*[:：]?\s*(.+)$", low)
        target = (m.group(1).strip() if m else "").strip() or None
        if not target:
            return {"error": "اكتب الكلمة اللي أتابعها بعد كلمة «كلمة:»."}
    elif re.search(r"(توفر|متوفر|availability|stock|مخزون)", low):
        kind = "avail"
    return {"url": url, "kind": kind, "target": target}


def add_watch(chat, text):
    p = parse_watch(text)
    if not p:
        return send(chat, "ابعت اللينك ومعاه إيه اللي أتابعه: «سعر» أو «كلمة: ...» أو «توفر».")
    if "error" in p:
        return send(chat, p["error"])
    n = db("SELECT COUNT(*) FROM watchers WHERE chat_id=? AND active=1", (chat,), one=True)[0]
    if n >= MAX_WATCHES:
        return send(chat, "وصلت للحد (%d صفحات). امسح واحدة من الإعدادات الأول." % MAX_WATCHES)
    try:
        src = fetch_page(p["url"], 300_000)
        m = re.search(r"(?is)<title[^>]*>(.*?)</title>", src)
        label = re.sub(r"\s+", " ", html.unescape(m.group(1))).strip()[:45] if m else ""
    except Exception:
        label = ""
    if not label:
        label = re.sub(r"^https?://(www\.)?", "", p["url"]).split("/")[0][:45]
    val = None
    try:
        val = page_value(src, p["kind"], p["target"])
    except Exception:
        pass
    db("INSERT INTO watchers(chat_id,url,kind,target,label,last_value,last_check,created) VALUES(?,?,?,?,?,?,?,?)",
       (chat, p["url"], p["kind"], p["target"], label, val, 0, time.time()))
    return send(chat, "تمام ✅\nهتابع %s على %s\nوأبلغك أول ما يتغير (كل ~٤٠ دقيقة).\nعندك %d/%d صفحات."
                % (watch_describe(p), label, n + 1, MAX_WATCHES))


def add_reminder(chat, text):
    r = parse_reminder(text)
    if "error" in r:
        return send(chat, r["error"])
    db("INSERT INTO reminders(chat_id,text,due_at,repeat) VALUES(?,?,?,?)", (chat, r["text"], r["due"], r["repeat"]))
    return send(chat, "تمام، هفكرك %s%s\n📝 %s" % (when_phrase(r["due"]), " (كل يوم)" if r["repeat"] else "", r["text"]))


SUMTIMES = [("٨ ص", 480), ("١٢ م", 720), ("٣ م", 900), ("٦ م", 1080), ("٩ م", 1260), ("١١ م", 1380)]


def handle_cb(cq):
    chat = cq["message"]["chat"]["id"]
    data = cq.get("data", "")
    api("answerCallbackQuery", {"callback_query_id": cq["id"]}, timeout=15)
    owner = kv_get("owner_id")
    if owner and str(cq["from"]["id"]) != owner:
        return
    kv_set("owner_chat", chat)
    db("DELETE FROM state WHERE chat_id=?", (chat,))
    if data == "menu":
        return show_menu(chat)
    if data == "dl":
        return list_reminders(chat)
    if data == "rem":
        db("INSERT OR REPLACE INTO state(chat_id,state) VALUES(?,?)", (chat, "rem"))
        return send(chat, "اكتب التذكير زي ما بتتكلم:\n«فكرني بكرة ٥ العصر أروح الجيم»")
    if data == "watch":
        db("INSERT OR REPLACE INTO state(chat_id,state) VALUES(?,?)", (chat, "watch"))
        return send(chat, "ابعت اللينك، وتحته إيه اللي أتابعه:\n«سعر» أو «كلمة: ...» أو «توفر»")
    if data == "sum":
        return send(chat, build_summary(chat))
    if data == "set":
        return show_settings(chat)
    if data == "sumtime":
        rows = [[{"text": t, "callback_data": "stim:%d" % m} for t, m in SUMTIMES[i:i + 3]] for i in (0, 3)]
        rows.append([{"text": "⬅️ رجوع", "callback_data": "set"}])
        return send(chat, "الملخص اليومي يوصلك الساعة كام؟", reply_markup={"inline_keyboard": rows})
    if data.startswith("stim:"):
        kv_set("daily_time", data.split(":")[1])
        return show_settings(chat)
    if data == "wl":
        return list_watches(chat)
    if data == "rl":
        return list_reminders(chat)
    if data.startswith("wdel:"):
        db("UPDATE watchers SET active=0 WHERE id=? AND chat_id=?", (int(data[5:]), chat))
        return list_watches(chat)
    if data.startswith("rdel:"):
        db("UPDATE reminders SET done=1 WHERE id=? AND chat_id=?", (int(data[5:]), chat))
        return list_reminders(chat)


def handle(u):
    cq = u.get("callback_query")
    if cq:
        return handle_cb(cq)
    msg = u.get("message")
    if not msg or msg.get("chat", {}).get("type") != "private" or "from" not in msg:
        return
    chat, uid = msg["chat"]["id"], msg["from"]["id"]
    text = (msg.get("text") or "").strip()
    owner = kv_get("owner_id")
    if not owner or str(uid) != owner:
        return send(chat, "ده بوت خاص.")
    kv_set("owner_chat", chat)
    st = db("SELECT state FROM state WHERE chat_id=?", (chat,), one=True)
    state = st[0] if st else ""
    if not text:
        return show_menu(chat)
    low = _norm(text)
    if text.startswith("/start") or text.startswith("/help") or low in ("مساعده", "help"):
        db("DELETE FROM state WHERE chat_id=?", (chat,))
        return show_menu(chat)
    if text.startswith("/reminders") or "تذكيراتي" in text:
        return list_reminders(chat)
    if text.startswith("/watches") or "الصفحات" in text:
        return list_watches(chat)
    if text.startswith("/summary") or "الملخص" in text:
        return send(chat, build_summary(chat))
    if text.startswith("/settings") or "الاعدادات" in low:
        return show_settings(chat)
    urls = URL_RE.findall(text)
    if urls:
        db("DELETE FROM state WHERE chat_id=?", (chat,))
        return add_watch(chat, text)
    if state == "rem" or re.search(r"(فكرني|ذكرني|remind)", low) or (re.search(r"\d", low) and state == "rem"):
        db("DELETE FROM state WHERE chat_id=?", (chat,))
        return add_reminder(chat, text)
    if state == "watch":
        db("DELETE FROM state WHERE chat_id=?", (chat,))
        return add_watch(chat, text)
    return send(chat, HELP_TEXT, reply_markup=MENU_BACK)


MENU_BACK = {"inline_keyboard": [[{"text": "⬅️ القائمة", "callback_data": "menu"}]]}


# ---------------- bot profile (name / description / commands) ----------------
BOT_DISPLAY_NAME = "مساعد حوده"
BOT_SHORT_DESC = "مساعدك الشخصي: تذكيرات، متابعة أسعار وصفحات، وملخص يومي. ابعتلي وأنا أفكرك."
BOT_DESC = ("بوت خاص بحوده: بيفكرك بميعادك، بيتابع أي صفحة أو سعر وبيقولك لو اتغير، "
            "وبيبعتلك ملخص يومي بكل اللي جاي.\n"
            "ابعت «فكرني بكرة ٥ العصر أروح الجيم» وهو يفهم، أو حط لينك صفحة وهو يراقبها.\n"
            "البوت مقفول عليك انت بس.")
BOT_COMMANDS = [
    {"command": "start", "description": "القائمة الرئيسية"},
    {"command": "reminders", "description": "تذكيراتك — اعرضها أو امسح واحدة"},
    {"command": "watches", "description": "الصفحات والأسعار اللي بتتابعها"},
    {"command": "summary", "description": "الملخص اليومي دلوقتي"},
    {"command": "settings", "description": "ظبط وقت الملخص اليومي"},
    {"command": "help", "description": "طريقة الاستخدام"},
]


def setup_profile():
    """Set the bot name, descriptions and command list through the Bot API once at
    startup, so it looks set up without opening BotFather. Never raises: if the
    network is down it only logs and the bot keeps running."""
    calls = [
        ("setMyName", {"name": BOT_DISPLAY_NAME}),
        ("setMyShortDescription", {"short_description": BOT_SHORT_DESC}),
        ("setMyDescription", {"description": BOT_DESC}),
        ("setMyCommands", {"commands": BOT_COMMANDS}),
    ]
    for method, payload in calls:
        try:
            r = api(method, payload, timeout=20)
        except Exception as e:
            r = {"ok": False, "error_code": -1, "description": repr(e)}
        if r.get("ok"):
            log("profile: %s ok" % method)
        else:
            log("profile: %s FAILED code=%s desc=%s" % (method, r.get("error_code"), r.get("description")))
    try:
        back = api("getMyCommands", {}, timeout=20)
        if back.get("ok"):
            log("profile: getMyCommands -> %d commands" % len(back.get("result") or []))
        else:
            log("profile: getMyCommands FAILED code=%s desc=%s" % (back.get("error_code"), back.get("description")))
    except Exception as e:
        log("profile: getMyCommands FAILED", repr(e))


def main():
    global TOKEN
    lock = socket.socket()
    try:
        lock.bind(("127.0.0.1", 47653))
    except OSError:
        log("another instance is already running")
        return 3
    TOKEN = (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
    if not TOKEN:
        tp = os.path.join(DATA, "token.txt")
        if os.path.exists(tp):
            TOKEN = open(tp, encoding="utf-8").read().strip()
    if not TOKEN:
        log("TELEGRAM_BOT_TOKEN is missing")
        return 2
    oid = (os.environ.get("OWNER_ID") or "").strip()
    if not oid:
        oid = kv_get("owner_id") or ""
        op = os.path.join(DATA, "owner_id.txt")
        if not oid and os.path.exists(op):
            oid = open(op, encoding="utf-8").read().strip()
    if not oid.isdigit():
        log("OWNER_ID is missing: refusing to start")
        return 5
    kv_set("owner_id", oid)
    y, mo, d, h, mi = cairo_parts(time.time())
    if not kv_get("daily_last") and (h * 60 + mi) >= int(kv_get("daily_time", "1260")):
        kv_set("daily_last", "%04d-%02d-%02d" % (y, mo, d))
    me = api("getMe", timeout=30)
    if me.get("ok"):
        log("bot started as @%s, data=%s, rss=%dKB" % (me["result"].get("username"), DATA, rss_kb()))
    else:
        log("getMe failed", me)
        if me.get("error_code") == 401:
            return 4
    api("deleteWebhook", {"drop_pending_updates": False}, timeout=30)
    setup_profile()
    threading.Thread(target=reminder_loop, daemon=True).start()
    threading.Thread(target=watch_loop, daemon=True).start()
    threading.Thread(target=summary_loop, daemon=True).start()
    delay, ticks = 1, 0
    while True:
        try:
            off = int(kv_get("offset", "0"))
            r = api("getUpdates", {"offset": off, "timeout": 50, "allowed_updates": ["message", "callback_query"]},
                    timeout=70)
            if not r.get("ok"):
                if r.get("error_code") == 401:
                    log("token rejected")
                    return 4
                if r.get("error_code") == 409:
                    log("409 conflict: another instance is polling")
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
            ticks += 1
            if ticks % 20 == 0:
                log("alive rss=%dKB offset=%s" % (rss_kb(), kv_get("offset")))
        except Exception as e:
            log("loop error", repr(e))
            time.sleep(5)


if __name__ == "__main__":
    try:
        sys.exit(main() or 0)
    except KeyboardInterrupt:
        sys.exit(0)
