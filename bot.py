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
    CREATE TABLE IF NOT EXISTS users (chat_id INTEGER PRIMARY KEY, username TEXT, name TEXT,
      added_by INTEGER, added_at REAL, active INTEGER NOT NULL DEFAULT 1);
    CREATE TABLE IF NOT EXISTS settings (chat_id INTEGER PRIMARY KEY, daily_time INTEGER);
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


# ---------------- feature registry ----------------
# A new feature is one line here; it shows up in /admin on its own and starts ON.
FEATURES = [
    ("reminders", "التذكيرات", True,
     "بفكرك بأي حاجة تقولها بكلامك العادي. اكتب: «فكرني بكرة ٥ العصر أروح الجيم» وأنا أبعتلك في معادها.", "all"),
    ("watch", "متابعة الصفحات", True,
     "بتابع صفحة أو سعر وأبلغك أول ما يتغير. ابعت اللينك وقوللي تتابع إيه: السعر أو كلمة معينة أو التوفر.", "all"),
    ("summary", "الملخص اليومي", True,
     "ببعتلك رسالة واحدة كل يوم فيها تذكيرات النهاردة وأي تغييرات حصلت. تظبط معادها من الإعدادات.", "all"),
    ("adduser", "إضافة أشخاص", True,
     "صاحب البوت بس هو اللي يضيف حد. لو اتضفت، البوت يرد عليك ويبقى لك تذكيراتك وملخصك لوحدك.", "owner"),
]
FEATURE_OFF = "الخاصية دي مقفولة مؤقتًا من صاحب البوت."
ADMIN_ONLY = "اللوحة دي لصاحب البوت بس."


def feature_default(fid):
    for f in FEATURES:
        if f[0] == fid:
            return f[2]
    return True


def feature_on(fid):
    return kv_get("feat:" + fid, "1" if feature_default(fid) else "0") == "1"


def feature_set(fid, on):
    kv_set("feat:" + fid, "1" if on else "0")


def feature_gate(chat, fid):
    if feature_on(fid):
        return True
    send(chat, FEATURE_OFF)
    return False


# ---------------- users / authorization ----------------
def is_owner(uid):
    o = kv_get("owner_id")
    return bool(o) and str(uid) == str(o)


def is_allowed(uid):
    if is_owner(uid):
        return True
    r = db("SELECT active FROM users WHERE chat_id=? AND active=1", (int(uid),), one=True)
    return bool(r)


def add_user(uid, username, name, by):
    db("INSERT INTO users(chat_id,username,name,added_by,added_at,active) VALUES(?,?,?,?,?,1) "
       "ON CONFLICT(chat_id) DO UPDATE SET active=1, username=excluded.username, name=excluded.name",
       (int(uid), username or "", name or "", int(by), time.time()))


def remove_user(uid):
    db("UPDATE users SET active=0 WHERE chat_id=?", (int(uid),))


def allowed_chats():
    out = []
    o = kv_get("owner_chat") or kv_get("owner_id")
    if o:
        out.append(int(o))
    for (cid,) in db("SELECT chat_id FROM users WHERE active=1", many=True):
        if int(cid) not in out:
            out.append(int(cid))
    return out


# owner @username / display name, resolved live with a short in-memory cache only
OWNER_CACHE_TTL = 600
_owner_info = {"at": 0.0, "username": None, "name": ""}


def owner_info():
    now = time.time()
    if _owner_info["username"] is not None and (now - _owner_info["at"]) < OWNER_CACHE_TTL:
        return _owner_info
    oid = kv_get("owner_id")
    if not oid:
        return _owner_info
    r = api("getChat", {"chat_id": oid}, timeout=20)
    if r.get("ok"):
        res = r["result"]
        _owner_info["username"] = (res.get("username") or "").strip()
        _owner_info["name"] = res.get("first_name") or ""
        _owner_info["at"] = now
        if not _owner_info["username"]:
            log("owner has no @username: refusal goes out without a contact line")
    else:
        log("getChat(owner) failed", r.get("description"))
        if _owner_info["username"] is None:
            _owner_info["username"] = ""
            _owner_info["at"] = now
    return _owner_info


def owner_display():
    return owner_info()["name"] or "صاحب البوت"


def refusal_text():
    u = owner_info()["username"]
    head = "أنا بوت شغال بأذن من صاحب البوت، ومش برد على حد غير اللي هو يسمح له."
    if u:
        return head + "\nلو محتاج حاجة، كلّم صاحب البوت: @" + u
    return head + "\nلو محتاج حاجة، كلّم صاحب البوت."


def welcome_text():
    return ("أهلاً 👋\n%s ضافك لمساعدي.\nأنا بفكرك بميعادك، بتابع صفحة أو سعر وبلّغك لو اتغير، "
            "وببعتلك ملخص يومي.\nابعت /start تبدأ." % owner_display())


# ---------------- per-user settings ----------------
def get_daily_time(chat):
    r = db("SELECT daily_time FROM settings WHERE chat_id=?", (chat,), one=True)
    if r and r[0]:
        return int(r[0])
    return int(kv_get("daily_time", "1260"))


def set_daily_time(chat, minutes):
    db("INSERT INTO settings(chat_id,daily_time) VALUES(?,?) ON CONFLICT(chat_id) DO UPDATE SET daily_time=excluded.daily_time",
       (chat, int(minutes)))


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
            y, mo, d, h, mi = cairo_parts(now)
            today = "%04d-%02d-%02d" % (y, mo, d)
            for chat in allowed_chats():
                if not feature_on("summary"):
                    continue
                target = get_daily_time(chat)
                if (h * 60 + mi) >= target and kv_get("daily_last:%s" % chat) != today:
                    r = send(chat, build_summary(int(chat)))
                    if r.get("ok") or r.get("error_code") in (400, 403):
                        kv_set("daily_last:%s" % chat, today)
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
    kb = [row[:] for row in MENU_KB["inline_keyboard"]]
    kb.append([{"text": "📖 الخصائص", "callback_data": "help"}])
    if is_owner(chat):
        kb.append([{"text": "🛠 لوحة التحكم", "callback_data": "admin"}])
    return send(chat, MENU_TEXT, reply_markup={"inline_keyboard": kb})


TRANSFER_TEXT = ("🔑 نقل ملكية البوت\n\n"
    "نقل الملكية بيتم جوه تليجرام نفسه عن طريق @BotFather، مش من هنا. الخطوات:\n\n"
    "١. افتح @BotFather واختار البوت بتاعك من القايمة (وصفحة تعديل البوت نفسها فيها زرار Transfer Ownership).\n"
    "٢. دوس Transfer Ownership واكتب يوزرنيمه الشخص اللي هيستلم البوت.\n"
    "٣. الشخص ده لازم يكون فاتح شات مع @BotFather مرة على الأقل (يعني يقدر يستقبل رسالة منه)، وهو اللي يأكد النقل بنفسه.\n"
    "٤. النقل بيتم بعد ما هو يأكد بس، ومش بيرجع تاني غير بموافقته.\n"
    "٥. بعد النقل خلاص مش هتبقى المالك، وهتخسر لوحة التحكم دي.\n\n"
    "⚠️ الشاشة دي دليل بس، مفيش حاجة بتتنقل من هنا.\n"
    "ℹ️ مالك البوت الداخلي (اللي بيفتح لوحة التحكم دي) حاجة تانية خالص، وده بيفضل معاك دلوقتي.")

TRANSFER_KB = {"inline_keyboard": [[{"text": "⬅️ رجوع", "callback_data": "admin"}]]}


def admin_panel(chat, message_id=None):
    rows = [[{"text": "%s %s" % ("🟢" if feature_on(fid) else "🔴", label), "callback_data": "ft:" + fid}]
            for fid, label, _d, _x, _p in FEATURES]
    rows.append([{"text": "🔑 نقل الملكية", "callback_data": "tr"}])
    rows.append([{"text": "⬅️ رجوع", "callback_data": "menu"}])
    txt = "🛠 لوحة التحكم\nدوس على أي خاصية تشغيل أو إيقاف. التغيير بيسري على الكل فورًا."
    if message_id:
        return edit(chat, message_id, txt, reply_markup={"inline_keyboard": rows})
    return send(chat, txt, reply_markup={"inline_keyboard": rows})


def features_text(chat):
    """User-facing explanation of every feature, for everybody.

    NOTE: the registry's permission field ("all"/"owner") gates the ACTION, never
    the explanation. A normal user must still read about "إضافة أشخاص" even though
    only the owner can do it: the owner may add people later, and hiding the line
    made the list look like the bot cannot do it at all. Do not filter this list by
    permission.
    """
    out = ["البوت ده بيعمل ايه:"]
    for fid, label, _d, why, _perm in FEATURES:
        if feature_on(fid):
            out.append("\n• %s\n%s" % (label, why))
        else:
            out.append("\n• %s — مقفولة مؤقتًا" % label)
    out.append("\n\nأي حاجة جديدة تتضاف هتلاقيها هنا.")
    return "".join(out)


def empty_view(chat, line, add_label, add_cb):
    """Shared empty state: one line, the button that starts this feature's own add
    flow, and back. Every list uses it, so a new feature gets it for free."""
    return send(chat, line, reply_markup={"inline_keyboard": [
        [{"text": add_label, "callback_data": add_cb}],
        [{"text": "⬅️ رجوع", "callback_data": "menu"}],
    ]})


def show_features(chat):
    return send(chat, features_text(chat), reply_markup=BACK)


def list_users(chat):
    rows = db("SELECT chat_id, username, name FROM users WHERE active=1 ORDER BY added_at", many=True)
    kb = [[{"text": ("🗑 %s%s" % (r[2] or r[0], (" @" + r[1]) if r[1] else ""))[:60], "callback_data": "udel:%d" % int(r[0])}]
          for r in rows]
    kb.append([{"text": "➕ إضافة شخص", "callback_data": "adduser"}])
    kb.append([{"text": "⬅️ رجوع", "callback_data": "menu"}])
    head = "الناس اللي مسموح لهم:" if rows else "مفيش حد مضاف غيرك."
    return send(chat, head, reply_markup={"inline_keyboard": kb})


def do_add_user(chat, text):
    t = (text or "").strip()
    uid, uname = None, ""
    if t.startswith("@"):
        r = api("getChat", {"chat_id": t}, timeout=20)
        if not r.get("ok"):
            return send(chat, "مش قادر أوصل لـ%s من هنا.\nخلّيه يفتح البوت ويبعت /start الأول، وبعد كده ابعتلي رقمه (ID) أو ضيفه تاني." % t)
        uid = int(r["result"]["id"])
        uname = r["result"].get("username") or ""
    elif t.lstrip("-").isdigit():
        uid = int(t)
    else:
        return send(chat, "ابعت رقمه (ID) أو يوزرنيمه بـ@.")
    if is_owner(uid):
        return send(chat, "ده انت المالك أصلاً 🙂")
    name = ""
    r = api("getChat", {"chat_id": uid}, timeout=20)
    if r.get("ok"):
        res = r["result"]
        name = " ".join([x for x in [res.get("first_name"), res.get("last_name")] if x])
        uname = res.get("username") or uname
    add_user(uid, uname, name, chat)
    w = send(uid, welcome_text())
    who = "%s%s" % (name or uid, (" (@" + uname + ")") if uname else "")
    if w.get("ok"):
        return send(chat, "اتضاف ✅ %s\nوبعتله رسالة ترحيب." % who)
    return send(chat, "اتضاف ✅ %s\nبس مقدرتش أبعتله رسالة — غالبًا لازم يفتح البوت ويبعت /start الأول." % who)


def show_settings(chat):
    t = get_daily_time(chat)
    h, m = t // 60, t % 60
    h12 = 12 if h % 12 == 0 else h % 12
    return send(chat, "⚙️ الإعدادات\nالملخص اليومي: %d:%02d %s" % (h12, m, "ص" if h < 12 else "م"), reply_markup=SET_KB)


def list_reminders(chat):
    rows = db("SELECT id,text,due_at,repeat FROM reminders WHERE chat_id=? AND done=0 ORDER BY due_at LIMIT 30",
              (chat,), many=True)
    if not rows:
        return empty_view(chat, "مفيش تذكيرات لسه.", "➕ تذكير جديد", "rem")
    kb = [[{"text": ("🗑 %s — %s%s" % (when_phrase(d), t, " (يومي)" if rp else ""))[:60],
            "callback_data": "rdel:%d" % i}] for i, t, d, rp in rows]
    kb.append([{"text": "⬅️ رجوع", "callback_data": "menu"}])
    return send(chat, "تذكيراتك (دوس على واحد يمسحه):", reply_markup={"inline_keyboard": kb})


def list_watches(chat):
    rows = db("SELECT id,url,kind,target,label,last_value FROM watchers WHERE chat_id=? AND active=1 ORDER BY id",
              (chat,), many=True)
    if not rows:
        return empty_view(chat, "مفيش صفحات بتتابعها لسه.", "👀 متابعة صفحة", "watch")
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
    uid = cq["from"]["id"]
    if not is_allowed(uid):
        return send(chat, refusal_text())
    if is_owner(uid):
        kv_set("owner_chat", chat)
    data0 = data.split(":", 1)[0]
    if data0 in ("admin", "ft", "users", "adduser", "udel", "tr"):
        if not is_owner(uid):
            return send(chat, ADMIN_ONLY)
        if data0 == "admin":
            return admin_panel(chat)
        if data0 == "tr":
            return send(chat, TRANSFER_TEXT, reply_markup=TRANSFER_KB)
        if data0 == "ft":
            fid = data.split(":", 1)[1]
            if fid not in [f[0] for f in FEATURES]:
                return send(chat, "مفيش خاصية بالاسم ده.")
            feature_set(fid, not feature_on(fid))
            log("admin: feature %s -> %s" % (fid, "on" if feature_on(fid) else "off"))
            return admin_panel(chat, message_id=cq["message"]["message_id"])
        if data0 == "users":
            return list_users(chat)
        if data0 == "adduser":
            if not feature_gate(chat, "adduser"):
                return
            db("INSERT OR REPLACE INTO state(chat_id,state) VALUES(?,?)", (chat, "adduser"))
            return send(chat, "ابعت رقم الشخص (ID) أو يوزرنيمه بـ@:\nمثال: @username أو 123456789")
        if data0 == "udel":
            if not feature_gate(chat, "adduser"):
                return
            remove_user(int(data.split(":", 1)[1]))
            return list_users(chat)
    CB_FEATURE = {"rem": "reminders", "rl": "reminders", "rdel": "reminders",
                  "watch": "watch", "wl": "watch", "wdel": "watch",
                  "sum": "summary", "sumtime": "summary"}
    fid = CB_FEATURE.get(data0)
    if fid and not feature_gate(chat, fid):
        return
    db("DELETE FROM state WHERE chat_id=?", (chat,))
    if data == "menu":
        return show_menu(chat)
    if data == "help":
        return show_features(chat)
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
        set_daily_time(chat, data.split(":")[1])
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
    if not is_allowed(uid):
        log("refused stranger %s" % uid)
        return send(chat, refusal_text())
    if is_owner(uid):
        kv_set("owner_chat", chat)
    st = db("SELECT state FROM state WHERE chat_id=?", (chat,), one=True)
    state = st[0] if st else ""
    if not text:
        return show_menu(chat)
    low = _norm(text)
    if text.startswith("/admin") or low in ("لوحه التحكم", "لوحة التحكم"):
        if not is_owner(uid):
            return send(chat, ADMIN_ONLY)
        db("DELETE FROM state WHERE chat_id=?", (chat,))
        return admin_panel(chat)
    if text.startswith("/users") or low in ("الناس", "المستخدمين"):
        if not is_owner(uid):
            return send(chat, ADMIN_ONLY)
        return list_users(chat)
    if text.startswith("/adduser") or low in ("ضيف شخص", "اضافه شخص", "إضافة شخص"):
        if not is_owner(uid):
            return send(chat, ADMIN_ONLY)
        if not feature_gate(chat, "adduser"):
            return
        db("INSERT OR REPLACE INTO state(chat_id,state) VALUES(?,?)", (chat, "adduser"))
        return send(chat, "ابعت رقم الشخص (ID) أو يوزرنيمه بـ@:\nمثال: @username أو 123456789")
    if state == "adduser":
        db("DELETE FROM state WHERE chat_id=?", (chat,))
        return do_add_user(chat, text)
    if text.startswith("/features") or low in ("الخصايص", "خصايص البوت"):
        db("DELETE FROM state WHERE chat_id=?", (chat,))
        return show_features(chat)
    if text.startswith("/start") or text.startswith("/help") or low in ("مساعده", "help"):
        db("DELETE FROM state WHERE chat_id=?", (chat,))
        return show_menu(chat)
    if text.startswith("/reminders") or "تذكيراتي" in text:
        return list_reminders(chat) if feature_gate(chat, "reminders") else None
    if text.startswith("/watches") or "الصفحات" in text:
        return list_watches(chat) if feature_gate(chat, "watch") else None
    if text.startswith("/summary") or "الملخص" in text:
        return send(chat, build_summary(chat)) if feature_gate(chat, "summary") else None
    if text.startswith("/settings") or "الاعدادات" in low:
        return show_settings(chat)
    urls = URL_RE.findall(text)
    if urls:
        db("DELETE FROM state WHERE chat_id=?", (chat,))
        return add_watch(chat, text) if feature_gate(chat, "watch") else None
    if state == "rem" or re.search(r"(فكرني|ذكرني|remind)", low) or (re.search(r"\d", low) and state == "rem"):
        db("DELETE FROM state WHERE chat_id=?", (chat,))
        return add_reminder(chat, text) if feature_gate(chat, "reminders") else None
    if state == "watch":
        db("DELETE FROM state WHERE chat_id=?", (chat,))
        return add_watch(chat, text) if feature_gate(chat, "watch") else None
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
    {"command": "features", "description": "الخصائص وشرح كل واحدة"},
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
    blank = [f[0] for f in FEATURES if len(f) < 5 or not str(f[3]).strip() or f[4] not in ("all", "owner")]
    if blank:
        log("feature registry incomplete (no user-facing explanation): %s" % ", ".join(blank))
        return 6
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
