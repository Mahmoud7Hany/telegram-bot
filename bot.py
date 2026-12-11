# -*- coding: utf-8 -*-
"""Personal Telegram bot for Railway (Docker worker, long polling).
Features: Arabic reminders, page watches (price / keyword / availability), daily summary, settings.
Stdlib only. All state lives in SQLite on DATA_DIR (a Railway volume at /data), so a
restart keeps reminders, watches, settings and the getUpdates offset."""
import datetime as dt, html, json, os, re, socket, sqlite3, sys, threading, time
try:  # optional: without ai.py the bot behaves exactly as before
    import ai as AIMOD
except Exception:  # pragma: no cover
    AIMOD = None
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


def ar_digits(s):
    return "".join(_AR_DIGITS[int(c)] if c.isdigit() else c for c in str(s))


def clock(utc_ts):
    """12-hour clock in Arabic-Indic digits, e.g. ٥:٠٠ م"""
    _, _, _, h, mi = cairo_parts(utc_ts)
    h12 = 12 if h % 12 == 0 else h % 12
    return ar_digits("%d:%02d %s" % (h12, mi, "ص" if h < 12 else "م"))


AR_MONTHS = ["يناير", "فبراير", "مارس", "أبريل", "مايو", "يونيو",
             "يوليو", "أغسطس", "سبتمبر", "أكتوبر", "نوفمبر", "ديسمبر"]
AR_WEEKDAYS = ["الاتنين", "الثلاثاء", "الأربع", "الخميس", "الجمعة", "السبت", "الأحد"]


def full_date(utc_ts):
    """الجمعة ١ يناير — a date you can check at a glance."""
    y, mo, d, _, _ = cairo_parts(utc_ts)
    wd = dt.date(y, mo, d).weekday()
    return "%s %s %s" % (AR_WEEKDAYS[wd], ar_digits(d), AR_MONTHS[mo - 1])


def when_abs(utc_ts, now=None):
    """Full date + time, echoed on every confirmation: الجمعة ١ يناير الساعة ١٠:٠٠ ص"""
    return "%s الساعة %s" % (full_date(utc_ts), clock(utc_ts))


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

def _ym_add(y, mo, k):
    total = y * 12 + (mo - 1) + k
    return total // 12, total % 12 + 1


def _add_days_cairo(ts, n):
    y, mo, d, h, mi = cairo_parts(ts)
    return cairo_to_utc(y, mo, d + n, h, mi)


def rule_next(anchor, rule, after):
    """Next fire of a repeating rule, always computed from the series anchor so a
    restart, a late run or a snooze never shifts the schedule."""
    if not rule or not anchor:
        return None
    y, mo, d, h, mi = cairo_parts(anchor)
    if rule == "daily":
        k = 1
        while k < 400:
            cand = cairo_to_utc(y, mo, d + k, h, mi)
            if cand > after:
                return cand
            k += 1
        return None
    if rule == "every2":
        k = 2
        while k < 800:
            cand = cairo_to_utc(y, mo, d + k, h, mi)
            if cand > after:
                return cand
            k += 2
        return None
    if rule == "biweekly":
        k = 14
        while k < 4000:
            cand = cairo_to_utc(y, mo, d + k, h, mi)
            if cand > after:
                return cand
            k += 14
        return None
    if rule.startswith("weekly"):
        k = 7
        while k < 4000:
            cand = cairo_to_utc(y, mo, d + k, h, mi)
            if cand > after:
                return cand
            k += 7
        return None
    if rule.startswith("monthly"):
        try:
            day = int(rule.split(":")[1])
        except Exception:
            day = 1
        k = 1
        while k < 400:
            yy, mm = _ym_add(y, mo, k)
            cand = cairo_to_utc(yy, mm, day, h, mi)
            if cand > after:
                return cand
            k += 1
        return None
    return None


def align_weekday(ts, target, now):
    for _ in range(9):
        y, mo, d, _, _ = cairo_parts(ts)
        if dt.date(y, mo, d).weekday() == target and ts > now:
            return ts
        ts = _add_days_cairo(ts, 1)
    return ts


def align_monthday(ts, day, now):
    y, mo, d, h, mi = cairo_parts(ts)
    cand = cairo_to_utc(y, mo, day, h, mi)
    if cand <= now:
        yy, mm = _ym_add(y, mo, 1)
        cand = cairo_to_utc(yy, mm, day, h, mi)
    return cand


def repeat_label(rep):
    if not rep:
        return "مرة واحدة"
    if rep == "daily":
        return "كل يوم"
    if rep.startswith("weekly"):
        names = ["الاتنين", "الثلاثاء", "الأربع", "الخميس", "الجمعة", "السبت", "الأحد"]
        try:
            return "كل أسبوع (%s)" % names[int(rep.split(":")[1])]
        except Exception:
            return "كل أسبوع"
    if rep.startswith("monthly"):
        try:
            d = int(rep.split(":")[1])
        except Exception:
            d = 1
        return "أول كل شهر" if d == 1 else "كل شهر يوم %d" % d
    return "متكرر"




# ---------------- Egyptian colloquial lexicon (data file, not code) ----------------
LEXICON_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "lexicon_eg.json")
FALLBACK_LEXICON = {
    "numbers": {"نص": 0.5, "ربع": 0.25, "كام": 15, "شوية": 15},
    "units": {"دقيقة": 60, "دقايق": 60, "ساعة": 3600, "يوم": 86400},
    "times_of_day": {"الصبح": 9, "الضهر": 14, "العصر": 17, "بالليل": 21, "الفجر": 5},
    "day_offsets": {"النهاردة": 0, "بكرة": 1, "بعد بكرة": 2},
    "weekdays": {"السبت": 5, "الاحد": 6, "الاتنين": 0, "الثلاثاء": 1, "الاربع": 2, "الخميس": 3, "الجمعة": 4},
    "recurrence": {"كل يوم": "daily", "كل اسبوع": "weekly", "كل شهر": "monthly:1"},
    "verbs_remind": ["فكرني", "ذكرني", "نبهني"],
    "verbs_watch": ["تابع", "راقب"],
    "verbs_manage": ["وريني", "الغي", "امسح"],
    "verbs_manage_delete": ["الغي", "امسح", "شيل"],
    "fillers": ["يا", "من فضلك", "بقى"],
}
_AR_MAP = {"أ": "ا", "إ": "ا", "آ": "ا", "ى": "ي", "ة": "ه", "ؤ": "و", "ئ": "ي"}
_AR_DIGITS = "٠١٢٣٤٥٦٧٨٩"


def normalize_eg(s):
    """One normalisation for every match: diacritics and tatweel out, letter
    variants unified, Arabic-Indic digits to Western, repeated letters collapsed."""
    s = (s or "").lower()
    s = re.sub("[\u064b-\u0652\u0670\u0640]", "", s)
    s = "".join(_AR_MAP.get(c, c) for c in s)
    s = "".join(str(_AR_DIGITS.index(c)) if c in _AR_DIGITS else c for c in s)
    s = re.sub(r"(.)\1{2,}", r"\1\1", s)
    return re.sub(r"\s+", " ", s).strip()


def _norm_lex(raw):
    out = {}
    for k, v in raw.items():
        if k.startswith("_"):
            continue
        if isinstance(v, dict):
            out[k] = {normalize_eg(kk): vv for kk, vv in v.items()}
        elif isinstance(v, list):
            out[k] = [normalize_eg(x) for x in v]
        else:
            out[k] = v
    return out


def load_lexicon():
    try:
        with open(LEXICON_PATH, encoding="utf-8") as f:
            raw = json.load(f)
        log("lexicon: loaded %s" % LEXICON_PATH)
    except Exception as e:
        log("lexicon: built-in fallback (%r)" % (e,))
        raw = FALLBACK_LEXICON
    return _norm_lex(raw)


LEX = load_lexicon()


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


def _alt(words):
    ws = [w for w in words if w]
    if not ws:
        return r"(?!x)x"
    return "|".join(re.escape(w) for w in sorted(ws, key=len, reverse=True))


def _wd_alt(wd):
    """Weekday names with or without the definite article: الجمعه / جمعه."""
    names = []
    for k in wd:
        names.append(k)
        if k.startswith("ال") and len(k) > 3:
            names.append(k[2:])
    return "|".join(re.escape(n) for n in sorted(set(names), key=len, reverse=True))


def _wd_lookup(wd, token):
    if token in wd:
        return wd[token]
    return wd.get("ال" + token, 0)


def _boundary(word):
    return r"(?<![^\s،,.!?])" + re.escape(word) + r"(?![^\s،,.!?])"


def _num_value(tok):
    if not tok:
        return None
    if re.fullmatch(r"\d+", tok):
        return int(tok)
    return LEX.get("numbers", {}).get(tok)


def _duration(t):
    """(seconds, match) for a relative duration, or None."""
    specials = [
        (r"ساعه\s*ونص|ساعه\s*و\s*نص", 5400),
        (r"نص\s*ساعه|نصف\s*ساعه", 1800),
        (r"ربع\s*ساعه", 900),
        (r"تلت\s*ساعه", 1200),
        (r"ساعتين", 7200),
        (r"دقيقتين", 120),
        (r"يومين", 172800),
        (r"بعد\s*شويه|بعد\s*شوي|كمان\s*شويه", 1800),
    ]
    for pat, sec in specials:
        m = re.search(pat, t)
        if m:
            return sec, m
    units = LEX.get("units") or {}
    if not units:
        return None
    unit_re = _alt(units)
    num_re = _alt(LEX.get("numbers") or {})
    m = re.search(r"(\d+|" + num_re + r")\s*(" + unit_re + r")", t)
    if m:
        n = _num_value(m.group(1))
        if n:
            return int(round(n * units[m.group(2)])), m
    m = re.search(r"(?<![^\s،,.!?])(" + unit_re + r")(?![^\s،,.!?])", t)
    if m and units[m.group(1)] < 86400:
        return units[m.group(1)], m
    return None


def _period_hour(h, val):
    if val >= 12 and h < 12:
        h += 12
    elif val < 12 and h == 12:
        h = 0
    return h


def detect_intent(text):
    t = normalize_eg(text)
    for verb in LEX.get("verbs_watch", []):
        if verb and verb in t:
            return "watch"
    for verb in LEX.get("verbs_manage", []):
        if verb and verb in t:
            return "manage"
    for verb in LEX.get("verbs_remind", []):
        if verb and verb in t:
            return "remind"
    return None


def wants_delete(text):
    t = normalize_eg(text)
    return any(v and v in t for v in LEX.get("verbs_manage_delete", []))


def parse_reminder(text, now=None):
    """Read a reminder the way people talk. Returns {due, text, repeat, intent} or
    {error: "no_time", text, intent} so the caller asks for the time with buttons
    instead of printing a format example."""
    now = time.time() if now is None else now
    t = normalize_eg(text or "")
    intent = detect_intent(t)
    buf = list(t)

    def cut(m):
        if not m:
            return
        for i in range(m.start(), min(m.end(), len(buf))):
            buf[i] = " "

    def work():
        return "".join(buf)

    def find(pat):
        return re.search(pat, work())

    drop = list(LEX.get("fillers", [])) + list(LEX.get("verbs_remind", []))
    drop_set = set(drop)

    def text_of():
        raw = work()
        raw = re.sub(r"(?<![^\s])يا\s+\S+", " ", raw)
        raw = re.sub(r"(?<![^\s])(من\s+فضلك|لو\s+سمحت|معلش)(?![^\s])", " ", raw)
        for phrase in sorted(drop, key=len, reverse=True):
            if " " in phrase:
                raw = re.sub(r"(?<![^\s])" + re.escape(phrase) + r"(?![^\s])", " ", raw)
        words = [w for w in raw.split() if w not in drop_set]
        return " ".join(words).strip(" ,،:.-«»") or "تذكير"

    cut(re.match(r"^\s*(/remind\s*)?(فكرني|فكرنى|ذكرني|نبهني|بلغني|قولي|remind me)\s*", t))

    repeat = None
    wd = LEX.get("weekdays") or {}
    if wd:
        m = find(r"كل\s+(?:يوم\s+)?(" + _wd_alt(wd) + r")")
        if m:
            repeat = "weekly:%d" % _wd_lookup(wd, m.group(1))
            cut(m)
    for phrase, rule in sorted((LEX.get("recurrence") or {}).items(), key=lambda kv: -len(kv[0])):
        if phrase and phrase in work():
            cut(find(re.escape(phrase)))
            repeat = rule
            break
    if repeat == "keep":
        repeat = None

    d = _duration(work())
    if d:
        sec, m = d
        pre = re.search(r"(بعد|كمان|بعدين|خلال|في)\s*$", work()[:m.start()])
        if pre:
            cut(pre)
        cut(m)
        return {"due": now + sec, "text": text_of(), "intent": intent,
                "repeat": repeat if (repeat and sec >= 86400) else None}

    m = find(r"(دلوقتي|حالاً|حالا|علي طول)")
    if m:
        cut(m)
        return {"due": now + 60, "text": text_of(), "repeat": repeat, "intent": intent}

    day_off = None
    offs = LEX.get("day_offsets") or {}
    for phrase, off in sorted(offs.items(), key=lambda kv: -len(kv[0])):
        m = find(r"(?<![^\s،,.!?])" + re.escape(phrase) + r"(?![^\s،,.!?])")
        if m:
            day_off = off
            cut(m)
            break

    wd_target = None
    if wd:
        m = find(r"(?<![^\s،,.!?])(" + _wd_alt(wd) + r")(?![^\s،,.!?])")
        if m:
            wd_target = _wd_lookup(wd, m.group(1))
            cut(m)
            pre = re.search(r"(يوم|كل)\s*$", work()[:m.start()])
            if pre:
                cut(pre)

    next_week = next_month = first_of = last_of = False
    for phrase, flag in (("الاسبوع الجاي", "w"), ("الاسبوع القادم", "w"),
                         ("الشهر الجاي", "m"), ("الشهر القادم", "m")):
        m = find(re.escape(phrase))
        if m:
            if flag == "w":
                next_week = True
            else:
                next_month = True
            cut(m)
    for phrase in ("اول الشهر", "اول كل شهر"):
        m = find(re.escape(phrase))
        if m:
            first_of = True
            cut(m)
    for phrase in ("اخر الشهر", "اخر يوم في الشهر"):
        m = find(re.escape(phrase))
        if m:
            last_of = True
            cut(m)

    h = mi = None
    m = find(r"(\d{1,2})\s*[:.]\s*(\d{2})")
    if m:
        h, mi = int(m.group(1)), int(m.group(2))
        cut(m)
    if h is None:
        m = find(r"(\d{1,2})\s*(am|pm|ص|م)(?![a-zا-ي])")
        if m:
            h = int(m.group(1))
            if m.group(2) in ("pm", "م") and h < 12:
                h += 12
            if m.group(2) in ("am", "ص") and h == 12:
                h = 0
            cut(m)
    tod = {k: v for k, v in (LEX.get("times_of_day") or {}).items() if isinstance(v, int)}
    if h is None and tod:
        for name, val in sorted(tod.items(), key=lambda kv: -len(kv[0])):
            m = find(r"(\d{1,2})\s*" + re.escape(name))
            if m:
                h = _period_hour(int(m.group(1)), val)
                cut(m)
                break
    if h is None and tod:
        for name, val in sorted(tod.items(), key=lambda kv: -len(kv[0])):
            m = find(r"(?<![^\s،,.!?])" + re.escape(name) + r"(?![^\s،,.!?])")
            if m:
                h = val
                cut(m)
                break
    if h is None:
        m = find(r"الساعه\s*(\d{1,2})")
        if m:
            h = int(m.group(1))
            cut(m)
    if h is not None:
        cut(find(r"(?<![^\s،,.!?])الساعه(?![^\s،,.!?])"))
        for name in sorted(tod, key=len, reverse=True):
            m = find(r"(?<![^\s،,.!?])" + re.escape(name) + r"(?![^\s،,.!?])")
            if m:
                cut(m)

    if h is None and not (day_off is not None or wd_target is not None or first_of
                          or last_of or next_week or next_month):
        return {"error": "no_time", "text": text_of(), "intent": intent}

    y, mo, dd, _, _ = cairo_parts(now)
    if h is None:
        h = 9
    mi = mi or 0
    if mi > 59 or h > 23:
        return {"error": "no_time", "text": text_of(), "intent": intent}

    if wd_target is not None:
        base = dt.date(y, mo, dd)
        delta = (wd_target - base.weekday()) % 7
        due = cairo_to_utc(y, mo, dd + delta, h, mi)
        if due <= now:
            due = cairo_to_utc(y, mo, dd + delta + 7, h, mi)
    elif first_of:
        due = cairo_to_utc(y, mo, 1, h, mi)
        if due <= now:
            yy, mm = _ym_add(y, mo, 1)
            due = cairo_to_utc(yy, mm, 1, h, mi)
    elif last_of:
        yy, mm = _ym_add(y, mo, 1)
        due = cairo_to_utc(yy, mm, 1, h, mi) - 86400
    elif day_off is not None:
        due = cairo_to_utc(y, mo, dd + day_off, h, mi)
    else:
        due = cairo_to_utc(y, mo, dd, h, mi)
        if due <= now:
            due = cairo_to_utc(y, mo, dd + 1, h, mi)
    if next_week:
        due = _add_days_cairo(due, 7)
    if next_month:
        yy, mm = _ym_add(*cairo_parts(due)[:2], 1)
        due = cairo_to_utc(yy, mm, cairo_parts(due)[2], h, mi)

    if repeat == "weekly":
        repeat = "weekly:auto"
    if repeat == "weekly:auto":
        yy2, mm2, dd2, _, _ = cairo_parts(due)
        repeat = "weekly:%d" % dt.date(yy2, mm2, dd2).weekday()
    if repeat and repeat.startswith("weekly"):
        due = align_weekday(due, int(repeat.split(":")[1]), now)
    elif repeat and repeat.startswith("monthly"):
        due = align_monthday(due, int(repeat.split(":")[1]), now)
    return {"due": due, "text": text_of(), "repeat": repeat, "intent": intent}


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
    CREATE TABLE IF NOT EXISTS expenses (id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL,
      amount REAL NOT NULL, cat TEXT NOT NULL, note TEXT, ts REAL NOT NULL);
    """)

# columns added after the first release (recurrence); safe on an existing database
_ucols = [r[1] for r in _db.execute("PRAGMA table_info(users)").fetchall()]
if "muted" not in _ucols:
    _db.execute("ALTER TABLE users ADD COLUMN muted INTEGER NOT NULL DEFAULT 0")
_cols = [r[1] for r in _db.execute("PRAGMA table_info(reminders)").fetchall()]
for _c, _t in (("anchor", "REAL"), ("pending", "REAL"), ("photo", "TEXT")):
    if _c not in _cols:
        _db.execute("ALTER TABLE reminders ADD COLUMN %s %s" % (_c, _t))
_db.execute("UPDATE reminders SET anchor=due_at WHERE anchor IS NULL")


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

# ---------------- temporary pause (owner-only) ----------------
# The owner's decision (11 Dec): while paused every message gets one clear short
# line - never silence. A normal user gets the line alone; the owner gets the same
# line plus the resume button, so he can never lock himself out.
PAUSE_TEXT = "البوت مقفول مؤقتًا دلوقتي — هرجع أرد أول ما يشتغل تاني."
PAUSE_CATCHUP_CAP = 5
RESUME_KB = {"inline_keyboard": [[{"text": "▶️ شغّله", "callback_data": "adm:resume"}]]}
NO_KB = {"inline_keyboard": []}


def clean_body(s):
    """The reminder text as the user would say it: no vocative, no politeness."""
    s = re.sub(r"(?<![^\s])يا\s+\S+", " ", s or "")
    s = re.sub(r"(?<![^\s])(من\s+فضلك|لو\s+سمحت|معلش)(?![^\s])", " ", s)
    return " ".join(s.split()).strip(" ,،:.-«»") or "تذكير"


def is_paused():
    return kv_get("paused", "0") == "1"


def set_paused(on):
    kv_set("paused", "1" if on else "0")
    kv_set("paused_at", int(time.time()) if on else 0)


def paused_user_reply(chat):
    """Not the owner, bot paused: the one line, no menu, no buttons."""
    return send(chat, PAUSE_TEXT, reply_markup=NO_KB)


def paused_owner_reply(chat):
    """The owner gets the same line plus the way back in."""
    return send(chat, PAUSE_TEXT, reply_markup=RESUME_KB)


def _fire_reminder(chat, rid, text, due, rep, anchor, now, note=""):
    msg = "⏰ " + text + (("\n" + note) if note else "")
    kb = {"inline_keyboard": [[
        {"text": "✅ تم", "callback_data": "rdone:%d" % rid},
        {"text": "⏰ فكرني تاني", "callback_data": "rsnz:%d" % rid},
    ], nav("menu")]}
    r = send(chat, msg, reply_markup=kb)
    if not r.get("ok") and r.get("error_code") not in (400, 403):
        return False
    event(chat, "reminder", text)
    if rep:
        nxt = rule_next(anchor or due, rep, now)
        db("UPDATE reminders SET pending=?, due_at=?, done=0 WHERE id=?", (due, nxt or 0, rid))
    else:
        db("UPDATE reminders SET pending=?, due_at=0, done=1 WHERE id=?", (due, rid))
    return True


def resume_bot(chat):
    """Owner resumes. What fell due during the pause comes back once each: the first
    PAUSE_CATCHUP_CAP individually with a note, the rest in one digest line each so a
    long pause never turns into a wall of messages and nothing is lost."""
    set_paused(False)
    now = time.time()
    late = db("SELECT id,chat_id,text,due_at,repeat,anchor FROM reminders "
              "WHERE done=0 AND due_at>0 AND due_at<=? ORDER BY due_at", (now,), many=True)
    sent = 0
    rest = []
    for rid, c, text, due, rep, anchor in late:
        if sent < PAUSE_CATCHUP_CAP:
            if not _fire_reminder(c, rid, text, due, rep, anchor, now,
                                  note="(كانت مستحقة %s — وقت الإيقاف)" % when_abs(due)):
                break
            sent += 1
            continue
        rest.append((text, due))
        # delivered in the digest below: move a repeating series on, close a one-off,
        # so the normal reminder loop does not fire it a second time
        if rep:
            nxt = rule_next(anchor or due, rep, now)
            db("UPDATE reminders SET pending=?, due_at=?, done=0 WHERE id=?", (due, nxt or 0, rid))
        else:
            db("UPDATE reminders SET pending=?, due_at=0, done=1 WHERE id=?", (due, rid))
    tail = ""
    if rest:
        lines = ["• %s — %s" % (when_abs(d), t[:60]) for t, d in rest[:20]]
        more = "" if len(rest) <= 20 else "\n• وغيرها %d" % (len(rest) - 20)
        tail = "\nوفيه كمان %d كانوا مستحقين وقت الإيقاف:\n%s%s" % (len(rest), "\n".join(lines), more)
    log("admin: resumed late=%d sent=%d digest=%d" % (len(late), sent, len(rest)))
    return send(chat, "▶️ رجع يشتغل." + tail, reply_markup={"inline_keyboard": [nav("menu")]})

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
    ("photo", "صورة على التذكير", True,
     "بترفق صورة أو فاتورة مع التذكير، وبتوصلك مع التذكير وقت ما يفكرك، وتقدر تشيلها أو تبدّلها من شاشته.", "all"),
    ("expenses", "المصاريف", True,
     "قول «صرفت ٥٠ جنيه أكل» وأنا أسجلها وأوريك مصاريف الشهر وتقسيمها، وبتوصلك مرة كل شهر.", "all"),
    ("weekly", "الملخص الأسبوعي", True,
     "رسالة كل أسبوع فيها اللي جاي من تذكيرات وأي تغييرات في الصفحات اللي بتتابعها. تظبط يومها ووقتها.", "all"),
    ("templates", "قوالب جاهزة", True,
     "قوالب بضغطة: دوا كل يوم، فاتورة أول الشهر، موعد — بسألك بس الناقص وأعمل التذكير.", "all"),
    ("ai", "المساعد الذكي", True,
     "بتكلمني عادي زي أي شات وأنا أفهمك وأنفّذ: أعملك تذكير، أسجّل مصروف، وأجاوبك عن تذكيراتك ومصاريفك بالعامية.", "all"),
    ("adduser", "إضافة أشخاص", True,
     "صاحب البوت بس هو اللي يضيف حد. لو اتضفت، البوت يرد عليك ويبقى لك تذكيراتك وملخصك لوحدك.", "owner"),
]
FEATURE_OFF = "الخاصية دي مش متاحة دلوقتي."
ADMIN_ONLY = "اللوحة دي لصاحب البوت بس."
# Which owner toggle owns each callback. A feature switched off disappears from the
# menus; an old message's button lands here and gets one polite line instead.
TOGGLE_OF_CB = {
    "remhome": "reminders", "rem": "reminders", "rl": "reminders", "ritem": "reminders",
    "rdelq": "reminders", "rdel": "reminders", "rdone": "reminders", "rsnz": "reminders",
    "redit": "reminders", "redt": "reminders", "redx": "reminders", "rsnzt": "reminders",
    "rsnz1": "reminders", "rsnzd": "reminders", "pt": "reminders",
    "watchhome": "watch", "watch": "watch", "wl": "watch", "witem": "watch",
    "wdelq": "watch", "wdel": "watch",
    "sum": "summary", "sumtime": "summary", "stim": "summary",
    "exp": "expenses", "expdel": "expenses", "expdelok": "expenses", "explist": "expenses",
    "tpl": "templates", "tpls": "templates", "tplnew": "templates",
    "tplnrep": "templates", "tplsave": "templates", "tplcancel": "templates",
    "rphoto": "photo", "rphdel": "photo",
    "adduser": "adduser", "users": "adduser", "uitem": "adduser",
    "udelq": "adduser", "udel": "adduser",
}


def feature_default(fid):
    for f in FEATURES:
        if f[0] == fid:
            return f[2]
    return True


def feature_on(fid):
    if not fid:
        return True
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


MUTED_TEXT = "انت مكتوم دلوقتي. صاحب البوت هو اللي يشغّلك تاني."
CAP_REM_TEXT = "وصلت للحد الأقصى: %d تذكير. امسح واحد قديم، أو خلّي صاحب البوت يزوّد الحد."
CAP_WATCH_TEXT = "وصلت للحد الأقصى: %d صفحة. امسح واحدة قديمة، أو خلّي صاحب البوت يزوّد الحد."


def is_muted(uid):
    r = db("SELECT muted FROM users WHERE chat_id=?", (int(uid),), one=True)
    return bool(r and r[0])


def set_muted(uid, on):
    db("UPDATE users SET muted=? WHERE chat_id=?", (1 if on else 0, int(uid)))


def cap_of(kind):
    d = 50 if kind == "reminders" else 20
    try:
        return int(kv_get("cap:" + kind, str(d)) or d)
    except Exception:
        return d


def set_cap(kind, n):
    kv_set("cap:" + kind, int(n))


NOTICE_TEXT = "🔔 حد جديد كلّم البوت\n👤 %s %s\nID: %s"


def notify_new_request(frm):
    """One notice per stranger per day, with a button to add or ignore."""
    uid = frm.get("id")
    if not uid:
        return
    today = time.strftime("%Y-%m-%d", time.gmtime(time.time() + 2 * 3600))
    if kv_get("notice:%s" % uid) == today:
        return
    owner = kv_get("owner_chat") or kv_get("owner_id")
    if not owner:
        return
    kv_set("notice:%s" % uid, today)
    name = " ".join(x for x in [frm.get("first_name"), frm.get("last_name")] if x) or str(uid)
    uname = ("@" + frm["username"]) if frm.get("username") else "من غير يوزرنيمه"
    kv_set("pending:%s" % uid, json.dumps({"name": name, "username": frm.get("username") or ""}))
    kb = {"inline_keyboard": [[{"text": "➕ ضيفه", "callback_data": "nadd:%d" % int(uid)},
                               {"text": "🙈 تجاهل", "callback_data": "nign:%d" % int(uid)}]]}
    return send(int(owner), NOTICE_TEXT % (name, uname, uid), reply_markup=kb)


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
    """Central rule: every reply ends with a compact button row. A reply that brings
    its own keyboard keeps it; the home row is only added when nothing is passed."""
    p = {"chat_id": chat, "text": text[:4000], "disable_web_page_preview": True}
    p.update(extra)
    if not p.get("reply_markup"):
        p["reply_markup"] = {"inline_keyboard": [[{"text": "🏠 الرئيسية", "callback_data": "menu"}]]}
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
            if not feature_on("watch") or is_paused():
                time.sleep(min(30, WATCH_EVERY))
                continue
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
            if not feature_on("reminders") or is_paused():
                time.sleep(int(os.environ.get("REMINDER_TICK") or 15))
                continue
            now = time.time()
            rows = db("SELECT id,chat_id,text,due_at,repeat,anchor FROM reminders "
                      "WHERE done=0 AND due_at>0 AND due_at<=? ORDER BY due_at LIMIT 30",
                      (now,), many=True)
            for rid, chat, text, due, rep, anchor in rows:
                late = now - due > 300
                ph = db("SELECT photo FROM reminders WHERE id=?", (rid,), one=True)
                r = send_reminder_message(chat, rid, text, ph[0] if ph else None,
                                          note=("(كان معاده %s)" % clock(due)) if late else "")
                if not r.get("ok") and r.get("error_code") not in (400, 403):
                    break
                event(chat, "reminder", text)
                if rep:
                    nxt = rule_next(anchor or due, rep, now)
                    db("UPDATE reminders SET pending=?, due_at=?, done=0 WHERE id=?", (due, nxt or 0, rid))
                else:
                    db("UPDATE reminders SET pending=?, due_at=0, done=1 WHERE id=?", (due, rid))
        except Exception as e:
            log("reminder loop error", repr(e))
        time.sleep(int(os.environ.get("REMINDER_TICK") or 15))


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


WD_AR = ["الاتنين", "التلات", "الأربع", "الخميس", "الجمعة", "السبت", "الحد"]


def weekly_loop():
    while True:
        try:
            if feature_on("weekly") and not is_paused():
                now = time.time()
                y, mo, d, h, mi = cairo_parts(now)
                today = "%04d-%02d-%02d" % (y, mo, d)
                wd = (dt.date(y, mo, d).weekday())  # 0 = Monday
                for chat in allowed_chats():
                    day, tm = weekly_time(chat)
                    if wd == day and (h * 60 + mi) >= tm and kv_get("weekly_last:%s" % chat) != today:
                        r = send(chat, weekly_text(int(chat)))
                        if r.get("ok") or r.get("error_code") in (400, 403):
                            kv_set("weekly_last:%s" % chat, today)
        except Exception as e:
            log("weekly loop error", repr(e))
        time.sleep(60)


def monthly_expense_report():
    try:
        if not feature_on("expenses") or is_paused():
            return
        now = time.time()
        y, mo, d, h, mi = cairo_parts(now)
        if d != 1:
            return
        mark = "%04d-%02d" % (y, mo)
        for chat in allowed_chats():
            if kv_get("exp_report:%s:%s" % (chat, mark)) == "1":
                continue
            if db("SELECT COUNT(*) FROM expenses WHERE chat_id=?", (int(chat),), one=True)[0]:
                send(int(chat), "🧾 تقرير الشهر اللي فات\n\n" + expenses_text(int(chat), now - 3 * 86400))
            kv_set("exp_report:%s:%s" % (chat, mark), "1")
    except Exception as e:
        log("expense report error", repr(e))


def summary_loop():
    while True:
        try:
            if is_paused():
                time.sleep(20)
                continue
            monthly_expense_report()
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
HOME_FEATURES = [
    [{"text": "⏰ التذكيرات", "callback_data": "remhome"}, {"text": "👀 المتابعات", "callback_data": "watchhome"}],
    [{"text": "📊 الملخص اليومي", "callback_data": "sum"}, {"text": "⚙️ الإعدادات", "callback_data": "set"}],
    [{"text": "🧾 المصاريف", "callback_data": "exp"}, {"text": "📋 قوالب", "callback_data": "tpl"}],
    [{"text": "🧠 المساعد", "callback_data": "ai"}, {"text": "📖 الخصائص", "callback_data": "help"}],
]


def nav(back="menu"):
    """The same bottom row on every screen: home first, back second."""
    return [{"text": "🏠 الرئيسية", "callback_data": "menu"},
            {"text": "⬅️ رجوع", "callback_data": back}]


def kb_with_nav(rows, back="menu"):
    out = [row[:] for row in rows]
    out.append(nav(back))
    return {"inline_keyboard": out}
BACK = {"inline_keyboard": [[{"text": "⬅️ رجوع", "callback_data": "menu"}]]}
HELP_TEXT = ("قول: «فكرني بكرة ٥ العصر أروح الجيم».\n"
             "أو ابعت لينك صفحة وأنا أتابع سعرها أو كلمة فيها.")


def show_menu(chat):
    kb = []
    for row in HOME_FEATURES:
        keep = [b for b in row if feature_on(TOGGLE_OF_CB.get(b["callback_data"]))
                and (b["callback_data"] != "ai" or ai_visible(chat))]
        if keep:
            kb.append(keep)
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

TRANSFER_KB = {"inline_keyboard": [nav("admin")]}


def admin_panel(chat, message_id=None):
    rows = [[{"text": "%s %s" % ("🟢" if feature_on(fid) else "🔴", label), "callback_data": "ft:" + fid}]
            for fid, label, _d, _x, _p in FEATURES if fid != "ai"]
    rows.append([{"text": "▶️ تشغيل" if is_paused() else "⏸ إيقاف مؤقت",
                  "callback_data": "adm:resume" if is_paused() else "adm:pause"}])
    rows.append([{"text": "🧠 المساعد: %s" % AI_MODE_LABEL.get(ai_mode(), "يعمل للكل"),
                  "callback_data": "aimode"}])
    rows.append([{"text": "📊 الإحصائيات", "callback_data": "stats"}])
    rows.append([{"text": "💾 نسخة احتياطية", "callback_data": "backup"},
                 {"text": "♻️ استرجاع", "callback_data": "restore"}])
    rows.append([{"text": "⏰ حد التذكيرات: %d" % cap_of("reminders"), "callback_data": "cap:reminders"},
                 {"text": "👀 حد المتابعات: %d" % cap_of("watch"), "callback_data": "cap:watch"}])
    rows.append([{"text": "👥 المسموح لهم", "callback_data": "users"},
                 {"text": "🔑 نقل الملكية", "callback_data": "tr"}])
    rows.append(nav("menu"))
    head = ("⏸ البوت مقفول مؤقتًا دلوقتي — دوس «▶️ تشغيل» عشان يرجع يرد.\n\n"
            if is_paused() else "")
    txt = (head + "🛠 لوحة التحكم — أدوات المالك\n"
           "دوس على أي خاصية تشغيل أو إيقاف. التغيير بيسري على الكل فورًا.\n"
           "الجزء ده بتاعك انت بس، مش من خصائص البوت.")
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
        if fid == "ai" and not ai_visible(chat):
            continue
        if feature_on(fid):
            out.append("\n• %s\n%s" % (label, why))
    out.append("\n\nأي حاجة جديدة تتضاف هتلاقيها هنا.")
    return "".join(out)


def empty_view(chat, line, add_label, add_cb, back="menu"):
    """Shared empty state: one line, the button that starts this feature's own add
    flow, and the standard bottom row. Every list uses it, so a new feature gets it."""
    return send(chat, line, reply_markup=kb_with_nav([[{"text": add_label, "callback_data": add_cb}]], back))


def show_features(chat):
    return send(chat, features_text(chat), reply_markup=kb_with_nav([], "menu"))


def reminders_home(chat):
    n = db("SELECT COUNT(*) FROM reminders WHERE chat_id=? AND done=0", (chat,), one=True)[0]
    if n == 1:
        line = "عندك تذكير واحد."
    elif n:
        line = "عندك %d تذكيرات." % n
    else:
        line = "مفيش تذكيرات لسه."
    if n:
        row = db("SELECT due_at FROM reminders WHERE chat_id=? AND done=0 AND due_at>0 ORDER BY due_at LIMIT 1",
                 (chat,), one=True)
        if row:
            line += " أقربهم %s." % when_phrase(row[0])
    return send(chat, "⏰ التذكيرات\n" + line, reply_markup=kb_with_nav([
        [{"text": "➕ تذكير جديد", "callback_data": "rem"},
         {"text": "📋 كل التذكيرات", "callback_data": "rl"}],
    ], "menu"))


def watches_home(chat):
    n = db("SELECT COUNT(*) FROM watchers WHERE chat_id=? AND active=1", (chat,), one=True)[0]
    if n == 1:
        line = "بتتابع صفحة واحدة."
    elif n:
        line = "بتتابع %d صفحات." % n
    else:
        line = "مفيش صفحات بتتابعها لسه."
    return send(chat, "👀 المتابعات\n" + line, reply_markup=kb_with_nav([
        [{"text": "➕ متابعة صفحة", "callback_data": "watch"},
         {"text": "📋 الصفحات", "callback_data": "wl"}],
    ], "menu"))


def summary_view(chat):
    return send(chat, build_summary(chat), reply_markup=kb_with_nav(
        [[{"text": "🕘 وقت الملخص", "callback_data": "sumtime"}]], "menu"))


def reminder_item(chat, rid, message_id=None):
    row = db("SELECT text,due_at,repeat,photo FROM reminders WHERE id=? AND chat_id=? AND done=0",
             (rid, chat), one=True)
    if not row:
        return send(chat, "التذكير ده مش موجود.", reply_markup=kb_with_nav(
            [[{"text": "📋 كل التذكيرات", "callback_data": "rl"}]], "remhome"))
    text, due, rep, photo = row
    body = "⏰ %s\n🕘 %s\n🔁 %s" % (text, when_phrase(due) if due else "—", repeat_label(rep))
    if photo:
        body += "\n📎 فيه صورة مرفقة"
    if rep:
        body += "\n(التعديل بيغيّر السلسلة كلها)"
    first = [{"text": "✏️ عدّل", "callback_data": "redit:%d" % rid},
             {"text": "🗑 امسح", "callback_data": "rdelq:%d" % rid}]
    kb = {"inline_keyboard": [first, [{"text": ("🗑 شيل الصورة" if photo else "📎 ارفق صورة"),
                                       "callback_data": ("rphdel:%d" % rid) if photo else ("rphoto:%d" % rid)}],
                              nav("remhome")]}
    if message_id:
        return edit(chat, message_id, body, reply_markup=kb)
    return send(chat, body, reply_markup=kb)


def watch_item(chat, wid, message_id=None):
    row = db("SELECT url,kind,target,label FROM watchers WHERE id=? AND chat_id=? AND active=1",
             (wid, chat), one=True)
    if not row:
        return send(chat, "الصفحة دي مش موجودة.", reply_markup=kb_with_nav(
            [[{"text": "📋 الصفحات", "callback_data": "wl"}]], "watchhome"))
    url, kind, target, label = row
    body = "👀 %s\n%s\n%s" % (label or url[:40], watch_describe({"kind": kind, "target": target}), url)
    kb = {"inline_keyboard": [[{"text": "🗑 امسح", "callback_data": "wdelq:%d" % wid}], nav("watchhome")]}
    if message_id:
        return edit(chat, message_id, body[:4000], reply_markup=kb)
    return send(chat, body[:4000], reply_markup=kb)


def user_item(chat, uid, message_id=None):
    row = db("SELECT chat_id, username, name, muted FROM users WHERE chat_id=? AND active=1", (uid,), one=True)
    if not row:
        return send(chat, "الشخص ده مش موجود.", reply_markup=kb_with_nav(
            [[{"text": "👥 المسموح لهم", "callback_data": "users"}]], "admin"))
    cid, uname, name, muted = row
    body = "👤 %s%s\nID: %d%s" % (name or "بدون اسم", (" @" + uname) if uname else "", int(cid),
                                   "\n🔇 مكتوم" if muted else "")
    kb = {"inline_keyboard": [[{"text": "🔊 رجّع الصوت" if muted else "🔇 اكتم",
                                "callback_data": "umute:%d" % int(cid)},
                               {"text": "🗑 امسح", "callback_data": "udelq:%d" % int(cid)}], nav("users")]}
    if message_id:
        return edit(chat, message_id, body, reply_markup=kb)
    return send(chat, body, reply_markup=kb)


def api_upload(method, fields, filename, content, ctype="application/json", field="document"):
    """multipart POST, for sendDocument (the bot's api() only speaks JSON)."""
    boundary = "----botboundary%d" % int(time.time() * 1000)
    body = b""
    for k, v in fields.items():
        body += ("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n"
                 % (boundary, k, v)).encode()
    body += ("--%s\r\nContent-Disposition: form-data; name=\"%s\"; filename=\"%s\"\r\n"
             "Content-Type: %s\r\n\r\n" % (boundary, field, filename, ctype)).encode()
    body += content + ("\r\n--%s--\r\n" % boundary).encode()
    req = urllib.request.Request("%s/bot%s/%s" % (API_ROOT, TOKEN, method), data=body,
                                 headers={"Content-Type": "multipart/form-data; boundary=" + boundary})
    try:
        with urllib.request.urlopen(req, timeout=90) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read().decode())
        except Exception:
            return {"ok": False, "error_code": e.code}
    except Exception as e:
        return {"ok": False, "description": str(e), "error_code": -1}


def backup_payload():
    return {
        "v": 1, "at": int(time.time()),
        "users": [{"chat_id": r[0], "username": r[1], "name": r[2], "active": r[3], "muted": r[4]}
                  for r in db("SELECT chat_id,username,name,active,muted FROM users", many=True)],
        "reminders": [{"chat_id": r[0], "text": r[1], "due_at": r[2], "repeat": r[3], "anchor": r[4], "done": r[5]}
                      for r in db("SELECT chat_id,text,due_at,repeat,anchor,done FROM reminders", many=True)],
        "watchers": [{"chat_id": r[0], "url": r[1], "kind": r[2], "target": r[3], "label": r[4], "active": r[5]}
                     for r in db("SELECT chat_id,url,kind,target,label,active FROM watchers", many=True)],
        "settings": [{"chat_id": r[0], "daily_time": r[1]}
                     for r in db("SELECT chat_id,daily_time FROM settings", many=True)],
    }


def send_backup(chat):
    p = backup_payload()
    body = json.dumps(p, ensure_ascii=False, indent=1).encode()
    name = "backup-%s.json" % time.strftime("%Y%m%d-%H%M", time.gmtime(time.time() + 2 * 3600))
    r = api_upload("sendDocument", {"chat_id": chat, "caption": "💾 نسخة احتياطية: %d تذكير، %d متابعة، %d شخص" % (
        len(p["reminders"]), len(p["watchers"]), len(p["users"]))}, name, body)
    if not r.get("ok"):
        return send(chat, "مش قدرت أبعت الملف: %s" % (r.get("description") or "خطأ"))
    return send(chat, "💾 النسخة فوق. تحتفظ بيها، وترجّعها من «♻️ استرجاع» وقت ما تحتاج.",
                reply_markup=kb_with_nav([], "admin"))


def download_doc(doc):
    r = api("getFile", {"file_id": doc.get("file_id")}, timeout=30)
    if not r.get("ok"):
        raise RuntimeError(r.get("description") or "getFile failed")
    path = r["result"]["file_path"]
    with urllib.request.urlopen("%s/file/bot%s/%s" % (API_ROOT, TOKEN, path), timeout=60) as f:
        return f.read()


def restore_payload(p):
    added = [0, 0, 0]
    for u in p.get("users", []):
        if not db("SELECT 1 FROM users WHERE chat_id=?", (int(u["chat_id"]),), one=True):
            add_user(int(u["chat_id"]), u.get("username", ""), u.get("name", ""), kv_get("owner_id") or 0)
            added[2] += 1
    for r in p.get("reminders", []):
        key = (int(r["chat_id"]), r.get("text") or "", float(r.get("due_at") or 0))
        if not db("SELECT 1 FROM reminders WHERE chat_id=? AND text=? AND due_at=?", key, one=True):
            db("INSERT INTO reminders(chat_id,text,due_at,repeat,anchor,done,pending) VALUES(?,?,?,?,?,?,0)",
               (key[0], key[1], key[2], r.get("repeat"), r.get("anchor") or key[2], int(r.get("done") or 0)))
            added[0] += 1
    for w in p.get("watchers", []):
        if not db("SELECT 1 FROM watchers WHERE chat_id=? AND url=? AND kind=? AND COALESCE(target,'')=COALESCE(?,'')",
                  (int(w["chat_id"]), w["url"], w["kind"], w.get("target")), one=True):
            db("INSERT INTO watchers(chat_id,url,kind,target,label,active,last_check,created) "
               "VALUES(?,?,?,?,?,?,0,?)",
               (int(w["chat_id"]), w["url"], w["kind"], w.get("target"), w.get("label"),
                1 if w.get("active", 1) else 0, time.time()))
            added[1] += 1
    for s in p.get("settings", []):
        db("INSERT OR IGNORE INTO settings(chat_id,daily_time) VALUES(?,?)",
           (int(s["chat_id"]), s.get("daily_time") or 1260))
    return tuple(added)


EXPENSE_CATS = [
    ("بنزين", ("بنزين", "وقود", "سولار")),
    ("أكل", ("أكل", "اكل", "طعام", "مطعم", "قهوة", "قهوه")),
    ("مواصلات", ("مواصلات", "تاكسي", "أوبر", "اوبر", "مترو", "أتوبيس", "اتوبيس", "مشاوير")),
    ("فاتورة", ("فاتورة", "فاتوره", "كهربا", "نت", "غاز", "مياه", "تليفون")),
    ("دوا", ("دوا", "دواء", "صيدلية", "صيدليه")),
    ("بيت", ("بيت", "بقالة", "بقاله", "سوبر ماركت", "منظفات")),
]
EXPENSE_OTHER = "غير كده"


def parse_expense(text):
    """«صرفت ٥٥ جنيه بنزين» أو «٥٠ بنزين» -> amount + category."""
    low = _norm(text)
    m = re.search(r"([0-9\u0660-\u0669][0-9\u0660-\u0669,.]*)", text)
    if not m:
        return None
    raw = "".join(str(_AR_DIGITS.index(c)) if c in _AR_DIGITS else c for c in m.group(1)).replace(",", "")
    try:
        amount = float(raw)
    except Exception:
        return None
    if amount <= 0:
        return None
    cat = EXPENSE_OTHER
    for name, words in EXPENSE_CATS:
        if any(w in low for w in words):
            cat = name
            break
    if cat == EXPENSE_OTHER and not any(w in low for w in ("صرفت", "دفعت", "مصروف", "جنيه", "جنية", "ج.م")):
        return None
    note = " ".join(w for w in text.split() if not re.search(r"[0-9\u0660-\u0669]", w))[:60]
    return {"amount": amount, "cat": cat, "note": note}


def add_expense(chat, e):
    db("INSERT INTO expenses(chat_id,amount,cat,note,ts) VALUES(?,?,?,?,?)",
       (chat, e["amount"], e["cat"], e["note"], time.time()))
    return send(chat, "✅ سجلت %s جنيه — %s." % (ar_digits("%g" % e["amount"]), e["cat"]),
                reply_markup=kb_with_nav([[{"text": "📊 مصاريف الشهر", "callback_data": "exp"}]], "menu"))


def month_bounds(now=None):
    now = time.time() if now is None else now
    y, mo, d, _, _ = cairo_parts(now)
    ny, nm = (y + 1, 1) if mo == 12 else (y, mo + 1)
    return cairo_to_utc(y, mo, 1, 0, 0), cairo_to_utc(ny, nm, 1, 0, 0)


def expenses_text(chat, now=None):
    a, b = month_bounds(now)
    rows_ = db("SELECT cat,SUM(amount),COUNT(*) FROM expenses WHERE chat_id=? AND ts>=? AND ts<? GROUP BY cat ORDER BY 2 DESC",
               (chat, a, b), many=True)
    tot = sum(r[1] or 0 for r in rows_)
    y, mo, d, _, _ = cairo_parts(now or time.time())
    lines = ["📊 مصاريف %d/%d" % (mo, y), "", "الإجمالي: %s جنيه" % ar_digits("%g" % tot)]
    if rows_:
        for cat, s, n in rows_:
            lines.append("• %s — %s جنيه (%d)" % (cat, ar_digits("%g" % s), n))
    else:
        lines.append("• لسه مفيش مصاريف الشهر ده. قول «صرفت ٥٠ جنيه أكل» أو «٣٠ مواصلات».")
    return "\n".join(lines)


def show_expenses(chat):
    rows_ = db("SELECT id,amount,cat FROM expenses WHERE chat_id=? ORDER BY ts DESC LIMIT 5", (chat,), many=True)
    kb = [[{"text": "🗑 %s — %s جنيه" % (c, ar_digits("%g" % am)), "callback_data": "expdel:%d" % i}]
          for i, am, c in rows_]
    return send(chat, expenses_text(chat), reply_markup=kb_with_nav(kb, "menu"))


def weekly_text(chat, now=None):
    now = time.time() if now is None else now
    end = now + 7 * 86400
    rem = db("SELECT text,due_at FROM reminders WHERE chat_id=? AND done=0 AND due_at>=? AND due_at<=? ORDER BY due_at LIMIT 15",
             (chat, now, end), many=True)
    lines = ["🗓 ملخص الأسبوع الجاي", "", "⏰ تذكيرات:"]
    if rem:
        for t, d in rem:
            lines.append("• %s — %s" % (when_abs(d), t))
    else:
        lines.append("• مفيش")
    evs = db("SELECT text FROM events WHERE chat_id=? AND kind='watch' AND ts>=? ORDER BY ts DESC LIMIT 5",
             (chat, now - 7 * 86400), many=True)
    lines.append("")
    lines.append("👀 تغييرات الصفحات:")
    if evs:
        for (t,) in evs:
            lines.append("• " + (t.splitlines()[1] if len(t.splitlines()) > 1 else t)[:70])
    else:
        lines.append("• مفيش")
    return "\n".join(lines)


def weekly_time(chat):
    try:
        return int(kv_get("weekly_day:%s" % chat, "4")), int(kv_get("weekly_time:%s" % chat, "1080"))
    except Exception:
        return 4, 1080


def save_photo(chat, rid, file_id):
    r = api("getFile", {"file_id": file_id}, timeout=30)
    if not r.get("ok"):
        return None
    fp = r["result"]["file_path"]
    ext = os.path.splitext(fp)[1] or ".jpg"
    d = os.path.join(DATA, "media")
    os.makedirs(d, exist_ok=True)
    dest = os.path.join(d, "r%d_%d%s" % (rid, int(time.time()), ext))
    with urllib.request.urlopen("%s/file/bot%s/%s" % (API_ROOT, TOKEN, fp), timeout=60) as f:
        with open(dest, "wb") as out:
            out.write(f.read())
    db("UPDATE reminders SET photo=? WHERE id=? AND chat_id=?", (dest, rid, chat))
    return dest


def send_reminder_message(chat, rid, text, photo, note=""):
    msg = "⏰ " + text + (("\n" + note) if note else "")
    kb = {"inline_keyboard": [[
        {"text": "✅ تم", "callback_data": "rdone:%d" % rid},
        {"text": "⏰ فكرني تاني", "callback_data": "rsnz:%d" % rid},
    ], nav("menu")]}
    if photo and os.path.exists(photo):
        return api_upload("sendPhoto", {"chat_id": chat, "caption": msg[:1000],
                                        "reply_markup": json.dumps(kb)}, os.path.basename(photo),
                          open(photo, "rb").read(), "image/jpeg", field="photo")
    return send(chat, msg, reply_markup=kb)


def stats_view(chat):
    def seen(uid):
        v = kv_get("seen:%s" % uid)
        return when_abs(float(v)) if v else "—"

    def cnt(kind, cid):
        if kind == "reminders":
            return db("SELECT COUNT(*) FROM reminders WHERE chat_id=? AND done=0", (cid,), one=True)[0]
        return db("SELECT COUNT(*) FROM watchers WHERE chat_id=? AND active=1", (cid,), one=True)[0]

    owner = kv_get("owner_id")
    us = db("SELECT chat_id, username, name, muted FROM users WHERE active=1 ORDER BY added_at", many=True)
    tot_r = db("SELECT COUNT(*) FROM reminders WHERE done=0", one=True)[0]
    tot_w = db("SELECT COUNT(*) FROM watchers WHERE active=1", one=True)[0]
    lines = ["📊 الإحصائيات",
             "",
             "👥 المستخدمين: %d — ⏰ تذكيرات شغالة: %d — 👀 متابعات: %d" % (len(us) + 1, tot_r, tot_w),
             ""]
    if owner:
        lines.append("• حوده (صاحب البوت) — %d تذكير، %d متابعة — آخر ظهور: %s" % (
            cnt("reminders", int(owner)), cnt("watchers", int(owner)), seen(owner)))
    for cid, uname, name, muted in us:
        lines.append("• %s%s%s — %d تذكير، %d متابعة — آخر ظهور: %s" % (
            name or str(cid), (" @" + uname) if uname else "", " 🔇" if muted else "",
            cnt("reminders", int(cid)), cnt("watchers", int(cid)), seen(cid)))
    return send(chat, "\n".join(lines), reply_markup=kb_with_nav([], "admin"))


def list_users(chat):
    rows = db("SELECT chat_id, username, name FROM users WHERE active=1 ORDER BY added_at", many=True)
    kb = [[{"text": ("%s%s" % (r[2] or r[0], (" @" + r[1]) if r[1] else ""))[:60],
            "callback_data": "uitem:%d" % int(r[0])}] for r in rows]
    kb.append([{"text": "➕ إضافة شخص", "callback_data": "adduser"}])
    head = "👥 المسموح لهم (دوس على واحد تشوفه):" if rows else "مفيش حد مضاف غيرك."
    return send(chat, head, reply_markup=kb_with_nav(kb, "admin"))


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
    return send(chat, "⚙️ الإعدادات\nالملخص اليومي بيوصلك %d:%02d %s." % (h12, m, "ص" if h < 12 else "م"),
                reply_markup=kb_with_nav([[{"text": "🕘 وقت الملخص اليومي", "callback_data": "sumtime"}],
                                          [{"text": "🗓 الملخص الأسبوعي: %s %s" % (
                                              WD_AR[weekly_time(chat)[0]], clock(cairo_to_utc(
                                                  *cairo_parts(time.time())[:3], weekly_time(chat)[1] // 60,
                                                  weekly_time(chat)[1] % 60))), "callback_data": "wset"}]], "menu"))


def list_reminders(chat):
    rows = db("SELECT id,text,due_at,repeat FROM reminders WHERE chat_id=? AND done=0 ORDER BY due_at LIMIT 30",
              (chat,), many=True)
    if not rows:
        return empty_view(chat, "مفيش تذكيرات لسه.", "➕ تذكير جديد", "rem", "remhome")
    ph = {r[0]: r[1] for r in db("SELECT id,photo FROM reminders WHERE chat_id=? AND done=0", (chat,), many=True)}
    kb = [[{"text": ("%s — %s%s" % (when_phrase(d) if d else "—", t, " 📎" if ph.get(i) else ""))[:60],
            "callback_data": "ritem:%d" % i}]
          for i, t, d, rp in rows]
    kb.append([{"text": "➕ تذكير جديد", "callback_data": "rem"}])
    return send(chat, "📋 تذيراتي (دوس على واحد تشوفه):", reply_markup=kb_with_nav(kb, "remhome"))


def list_watches(chat):
    rows = db("SELECT id,url,kind,target,label,last_value FROM watchers WHERE chat_id=? AND active=1 ORDER BY id",
              (chat,), many=True)
    if not rows:
        return empty_view(chat, "مفيش صفحات بتتابعها لسه.", "➕ متابعة صفحة", "watch", "watchhome")
    kb = [[{"text": ("%s — %s" % (r[4] or r[1][:25], watch_describe({"kind": r[2], "target": r[3]})))[:60],
            "callback_data": "witem:%d" % r[0]}] for r in rows]
    kb.append([{"text": "➕ متابعة صفحة", "callback_data": "watch"}])
    return send(chat, "📋 الصفحات (%d/%d):" % (len(rows), MAX_WATCHES), reply_markup=kb_with_nav(kb, "watchhome"))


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
    if n >= cap_of("watch"):
        return send(chat, CAP_WATCH_TEXT % cap_of("watch"))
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


# Ready-made templates: the name example, the repeat, and what to ask next.
TPL_NAMES = {"drug": "الضغط", "bill": "أكل", "appt": "الدكتور", "rent": "إيجار الشقة",
             "installment": "قسط العربية", "internet": "الإنترنت", "transport": "مواصلات",
             "salary": "المرتب"}
TPL_REP = {"drug": "daily", "transport": "daily", "bill": "monthly:1", "rent": "monthly:1",
           "installment": "monthly:1", "internet": "monthly:1", "salary": "monthly:1"}
TPL_WHEN_Q = {"once": "امتى؟ زي «بكرة ٥ العصر»", "daily": "الساعة كام؟ زي «٩ الصبح»",
              "weekly": "يوم إيه والساعة كام؟ زي «الجمعة ٦ م»",
              "monthly": "يوم كام في الشهر والساعة كام؟ زي «١٠ الصبح»"}


ASK_TIME_KB = {"inline_keyboard": [
    [{"text": "بعد ١٠ دقايق", "callback_data": "pt:10m"}, {"text": "بعد ساعة", "callback_data": "pt:1h"}],
    [{"text": "بكرة الصبح", "callback_data": "pt:tm9"}, {"text": "اكتب الوقت", "callback_data": "pt:type"}],
]}


def ask_time(chat):
    """Never a dead end: keep his sentence and ask for the time with buttons."""
    return send(chat, "يعني امتى؟", reply_markup=ASK_TIME_KB)


def save_reminder(chat, text, due, repeat=None):
    _n = db("SELECT COUNT(*) FROM reminders WHERE chat_id=? AND done=0", (chat,), one=True)[0]
    if _n >= cap_of("reminders"):
        return send(chat, CAP_REM_TEXT % cap_of("reminders"))
    db("INSERT INTO reminders(chat_id,text,due_at,repeat,anchor) VALUES(?,?,?,?,?)",
       (chat, text, due, repeat, due))
    tail = ("\n🔁 %s" % repeat_label(repeat)) if repeat else ""
    kb = None
    if feature_on("photo"):
        kb = {"inline_keyboard": [[{"text": "📎 ارفق صورة", "callback_data": "rphoto:%d" % _rid}]]
              if (_rid := db("SELECT id FROM reminders WHERE chat_id=? ORDER BY id DESC LIMIT 1", (chat,), one=True)[0])
              else []}
    return send(chat, "تمام، هفكرك %s على «%s».%s" % (when_abs(due), text, tail), **({"reply_markup": kb} if kb else {}))


def add_reminder(chat, text):
    r = parse_reminder(text)
    if r.get("error"):
        kv_set("ptext:%s" % chat, r.get("text") or "تذكير")
        return ask_time(chat)
    return save_reminder(chat, r["text"], r["due"], r["repeat"])


SUMTIMES = [("٨ ص", 480), ("١٢ م", 720), ("٣ م", 900), ("٦ م", 1080), ("٩ م", 1260), ("١١ م", 1380)]


def _back(chat, target):
    """One level up. Every screen's back button lands on its parent screen."""
    if target == "remhome":
        return reminders_home(chat)
    if target == "watchhome":
        return watches_home(chat)
    if target == "set":
        return show_settings(chat)
    if target == "admin":
        return admin_panel(chat)
    if target == "users":
        return list_users(chat)
    return show_menu(chat)


def handle_cb(cq):
    chat = cq["message"]["chat"]["id"]
    mid = cq["message"]["message_id"]
    data = cq.get("data", "")
    api("answerCallbackQuery", {"callback_query_id": cq["id"]}, timeout=15)
    uid = cq["from"]["id"]
    if not is_allowed(uid):
        notify_new_request(cq.get("from") or {})
        return send(chat, refusal_text())
    if is_owner(uid):
        kv_set("owner_chat", chat)
    kv_set("seen:%s" % uid, int(time.time()))
    if not is_owner(uid) and is_muted(uid):
        return send(chat, MUTED_TEXT)
    if is_paused():
        if not is_owner(uid):
            return paused_user_reply(chat)
        if data == "adm:resume":
            return resume_bot(chat)
        return edit(chat, mid, PAUSE_TEXT, reply_markup=RESUME_KB)
    data0 = data.split(":", 1)[0]
    arg = data.split(":", 1)[1] if ":" in data else ""
    _feat = TOGGLE_OF_CB.get(data0)
    if _feat and not feature_on(_feat):
        r = edit(chat, mid, FEATURE_OFF, reply_markup={"inline_keyboard": [nav("menu")]})
        return r if r.get("ok") else send(chat, FEATURE_OFF)

    if data0 in ("admin", "ft", "users", "adduser", "uitem", "udelq", "udel", "tr", "adm",
                 "aimode", "aise", "aipay",
                 "stats", "cap", "umute", "nadd", "nign", "backup", "restore"):
        if not is_owner(uid):
            return send(chat, ADMIN_ONLY)
        if data0 == "admin":
            return admin_panel(chat)
        if data0 == "nadd":
            info = json.loads(kv_get("pending:%s" % arg, "{}") or "{}")
            add_user(int(arg), info.get("username", ""), info.get("name", ""), uid)
            return edit(chat, mid, "✅ ضفته: %s" % (info.get("name") or arg))
        if data0 == "nign":
            return edit(chat, mid, "🙈 تمام، هتجاهله.")
        if data0 == "backup":
            return send_backup(chat)
        if data0 == "restore":
            db("INSERT OR REPLACE INTO state(chat_id,state) VALUES(?,?)", (chat, "restore"))
            return send(chat, "ابعت ملف النسخة نفسه (الـJSON اللي البوت بعتهولك).",
                        reply_markup=kb_with_nav([], "admin"))
        if data0 == "aimode":
            return edit(chat, mid, "🧠 المساعد الذكي — بيظهر لمين؟\n\n"
                                   "• يعمل للكل: أي حد بيستخدم البوت يشوفه ويستخدمه.\n"
                                   "• مخفي (للمالك بس): انت بس اللي شايفه وشغال، والناس مش شايفينه خالص.\n"
                                   "• مقفول: مقفول للكل لحد ما ترجع تشغله.\n\n"
                                   "الحالي: %s" % AI_MODE_LABEL.get(ai_mode(), "يعمل للكل"),
                        reply_markup={"inline_keyboard": [
                            [{"text": ("✅ " if ai_mode() == "all" else "") + "يعمل للكل", "callback_data": "aise:all"}],
                            [{"text": ("✅ " if ai_mode() == "owner" else "") + "مخفي (للمالك بس)", "callback_data": "aise:owner"}],
                            [{"text": ("✅ " if ai_mode() == "off" else "") + "مقفول", "callback_data": "aise:off"}],
                            [{"text": "🔐 اللي بيتبعت لجوجل: " + AI_PAYLOAD_LABEL[ai_payload()],
                              "callback_data": "aipay"}],
                            nav("admin")]})
        if data0 == "aipay" and not arg:
            return edit(chat, mid, "🔐 إيه اللي المساعد يبعته لجوجل؟\n\n"
                                   "• مفيش بيانات (الأكثر خصوصية): بيتبعت كلامك انت بس، من غير أي حاجة من بياناتك.\n"
                                   "• أرقام بس: بيتبعت كلامك + عدد التذكيرات والمصاريف (أرقام من غير نصوص).\n"
                                   "• كل البيانات: بيتبعت كلامك + تذكيراتك ومصاريفك وإعداداتك (بياناتك تروح لجوجل).\n\n"
                                   "المهم: أسئلتك عن تذكيراتك ومصاريفك وإعداداتك البوت بيرد عليها من عنده، "
                                   "مش بيبعتها لجوجل خالص.\n"
                                   "ولما المساعد يبقى «مخفي» مفيش أي بيانات بتطلع مهما كان الاختيار.\n\n"
                                   "الحالي: %s" % AI_PAYLOAD_LABEL[ai_payload()],
                        reply_markup={"inline_keyboard": [
                            [{"text": ("✅ " if ai_payload() == "none" else "") + "مفيش بيانات", "callback_data": "aipay:none"}],
                            [{"text": ("✅ " if ai_payload() == "nums" else "") + "أرقام بس", "callback_data": "aipay:nums"}],
                            [{"text": ("✅ " if ai_payload() == "full" else "") + "كل البيانات", "callback_data": "aipay:full"}],
                            nav("aimode")]})
        if data0 == "aipay" and arg in AI_PAYLOAD_MODES:
            ai_payload_set(arg)
            log("admin: ai payload -> %s" % ai_payload())
            return edit(chat, mid, "✅ بقى: %s" % AI_PAYLOAD_LABEL[ai_payload()],
                        reply_markup={"inline_keyboard": [nav("aimode")]})
        if data0 == "aise":
            ai_mode_set(arg)
            log("admin: ai mode -> %s" % ai_mode())
            return admin_panel(chat, message_id=mid)
        if data0 == "stats":
            return stats_view(chat)
        if data0 == "umute":
            set_muted(int(arg), not is_muted(int(arg)))
            log("admin: mute %s -> %s" % (arg, "on" if is_muted(int(arg)) else "off"))
            return user_item(chat, int(arg), message_id=mid)
        if data0 == "cap":
            db("INSERT OR REPLACE INTO state(chat_id,state) VALUES(?,?)", (chat, "cap:" + arg))
            label = "التذكيرات" if arg == "reminders" else "المتابعات"
            return edit(chat, mid, "اكتب الحد الأقصى الجديد لـ%s لكل شخص (رقم).\nالحالي: %d" % (
                label, cap_of(arg)), reply_markup=kb_with_nav([], "admin"))
        if data0 == "adm":
            if arg == "pause":
                set_paused(True)
                log("admin: paused")
                return admin_panel(chat, message_id=mid)
            if arg == "resume":
                return resume_bot(chat)
        if data0 == "tr":
            return send(chat, TRANSFER_TEXT, reply_markup=TRANSFER_KB)
        if data0 == "users":
            return list_users(chat)
        if data0 == "adduser":
            if not feature_gate(chat, "adduser"):
                return
            db("INSERT OR REPLACE INTO state(chat_id,state) VALUES(?,?)", (chat, "adduser"))
            return send(chat, "ابعت رقم الشخص (ID) أو يوزرنيمه بـ@:\nمثال: @username أو 123456789")
        if data0 == "uitem":
            return user_item(chat, int(arg))
        if data0 == "udelq":
            return edit(chat, mid, "متأكد؟", reply_markup={"inline_keyboard": [[
                {"text": "امسح", "callback_data": "udel:%s" % arg},
                {"text": "إلغاء", "callback_data": "uitem:%s" % arg}]]})
        if data0 == "udel":
            if not feature_gate(chat, "adduser"):
                return
            remove_user(int(arg))
            return list_users(chat)
        if data0 == "ft":
            if arg not in [f[0] for f in FEATURES]:
                return send(chat, "مفيش خاصية بالاسم ده.")
            feature_set(arg, not feature_on(arg))
            log("admin: feature %s -> %s" % (arg, "on" if feature_on(arg) else "off"))
            return admin_panel(chat, message_id=mid)

    if data0 == "rphoto":
        db("INSERT OR REPLACE INTO state(chat_id,state) VALUES(?,?)", (chat, "rphoto:%d" % int(arg)))
        return edit(chat, mid, "ابعت الصورة أو الفاتورة دلوقتي.", reply_markup=kb_with_nav([], "remhome"))
    if data0 == "rphdel":
        db("UPDATE reminders SET photo=NULL WHERE id=? AND chat_id=?", (int(arg), chat))
        return reminder_item(chat, int(arg), message_id=mid)
    if data0 == "exp":
        return show_expenses(chat)
    if data0 == "expdel":
        return edit(chat, mid, "متأكد إنك تمسح المصروف ده؟", reply_markup={"inline_keyboard": [[
            {"text": "امسح", "callback_data": "expdelok:%s" % arg},
            {"text": "إلغاء", "callback_data": "exp"}]]})
    if data0 == "expdelok":
        db("DELETE FROM expenses WHERE id=? AND chat_id=?", (int(arg), chat))
        return show_expenses(chat)
    if data0 == "tpl":
        return send(chat, "📋 قوالب جاهزة — دوس واحد وأنا بسألك الناقص:",
                    reply_markup=kb_with_nav([[{"text": "💊 دوا كل يوم", "callback_data": "tpls:drug"},
                                               {"text": "🧾 فاتورة أول الشهر", "callback_data": "tpls:bill"}],
                                              [{"text": "📅 موعد", "callback_data": "tpls:appt"},
                                               {"text": "🏠 إيجار الشقة", "callback_data": "tpls:rent"}],
                                              [{"text": "💳 قسط", "callback_data": "tpls:installment"},
                                               {"text": "🌐 الإنترنت", "callback_data": "tpls:internet"}],
                                              [{"text": "🚌 مواصلات", "callback_data": "tpls:transport"},
                                               {"text": "💰 المرتب", "callback_data": "tpls:salary"}],
                                              [{"text": "➕ قالب جديد", "callback_data": "tplnew"}]], "menu"))
    if data0 == "tplnew":
        db("INSERT OR REPLACE INTO state(chat_id,state) VALUES(?,?)", (chat, "tplnew:name"))
        return edit(chat, mid, "القالب ده لإيه؟ اكتب اسمه بس.\nمثال: «إيجار الشقة» أو «دوا الضغط».",
                    reply_markup=kb_with_nav([], "menu"))
    if data0 == "tplnrep":
        kv_set("ntrep:%s" % chat, arg)
        db("INSERT OR REPLACE INTO state(chat_id,state) VALUES(?,?)", (chat, "tplnew:when"))
        return edit(chat, mid, TPL_WHEN_Q.get(arg, "امتى؟"), reply_markup=kb_with_nav([], "menu"))
    if data0 == "tplsave":
        nm = kv_get("ntname:%s" % chat, "") or "تذكير"
        try:
            due = float(kv_get("ntdue:%s" % chat, "0") or 0)
        except Exception:
            due = 0
        repv = kv_get("ntrep2:%s" % chat, "") or None
        db("DELETE FROM state WHERE chat_id=?", (chat,))
        for k in ("ntname", "ntdue", "ntrep", "ntrep2"):
            kv_set("%s:%s" % (k, chat), "")
        if not due:
            return send(chat, "القالب مش مكتمل. نعمله من الأول؟",
                        reply_markup=kb_with_nav([[{"text": "➕ قالب جديد", "callback_data": "tplnew"}]], "menu"))
        return save_reminder(chat, nm, due, repv)
    if data0 == "tplcancel":
        db("DELETE FROM state WHERE chat_id=?", (chat,))
        for k in ("ntname", "ntdue", "ntrep", "ntrep2"):
            kv_set("%s:%s" % (k, chat), "")
        return edit(chat, mid, "تمام، لغيت. مفيش حاجة اتسجلت.",
                    reply_markup=kb_with_nav([[{"text": "📋 القوالب", "callback_data": "tpl"}]], "menu"))
    if data0 == "tpls":
        db("INSERT OR REPLACE INTO state(chat_id,state) VALUES(?,?)", (chat, "tplname:" + arg))
        return edit(chat, mid, "اسمه إيه؟ (مثال: %s)" % TPL_NAMES.get(arg, "حاجة"),
                    reply_markup=kb_with_nav([], "menu"))
    if data0 == "wset":
        db("INSERT OR REPLACE INTO state(chat_id,state) VALUES(?,?)", (chat, "wset"))
        return edit(chat, mid, "اكتب اليوم والوقت، زي: «الجمعة ٦ م» أو «السبت ١٠ الصبح».",
                    reply_markup=kb_with_nav([], "set"))

    if data0 in ("redit", "redt", "redx", "rsnzt"):
        rid2 = int(arg)
        if data0 == "redit":
            return edit(chat, mid, "تعدّل إيه؟", reply_markup={"inline_keyboard": [
                [{"text": "🕘 الوقت", "callback_data": "redt:%d" % rid2},
                 {"text": "📝 النص", "callback_data": "redx:%d" % rid2}], nav("remhome")]})
        if data0 == "redt":
            db("INSERT OR REPLACE INTO state(chat_id,state) VALUES(?,?)", (chat, "redt:%d" % rid2))
            return edit(chat, mid, "اكتب الوقت الجديد، زي: «بكرة ٥ العصر» أو «كل يوم ٨ الصبح».",
                        reply_markup=kb_with_nav([], "remhome"))
        if data0 == "redx":
            db("INSERT OR REPLACE INTO state(chat_id,state) VALUES(?,?)", (chat, "redx:%d" % rid2))
            return edit(chat, mid, "اكتب النص الجديد.", reply_markup=kb_with_nav([], "remhome"))
        db("INSERT OR REPLACE INTO state(chat_id,state) VALUES(?,?)", (chat, "rsnzt:%d" % rid2))
        return edit(chat, mid, "اكتب الوقت اللي أفكرك فيه، زي: «بعد ٢٠ دقيقة» أو «بكرة الصبح».",
                    reply_markup=kb_with_nav([], "remhome"))

    if data0 == "pt":
        txt = kv_get("ptext:%s" % chat, "") or "تذكير"
        now2 = time.time()
        if arg == "type":
            db("INSERT OR REPLACE INTO state(chat_id,state) VALUES(?,?)", (chat, "remtime"))
            return send(chat, "اكتب الوقت بس، زي: «٥ العصر» أو «بكرة ٨ الصبح»",
                        reply_markup=kb_with_nav([], "remhome"))
        if arg == "10m":
            due = now2 + 600
        elif arg == "1h":
            due = now2 + 3600
        else:
            y, mo, d, _, _ = cairo_parts(now2)
            due = cairo_to_utc(y, mo, d + 1, 9, 0)
        kv_set("ptext:%s" % chat, "")
        db("INSERT INTO reminders(chat_id,text,due_at,repeat,anchor) VALUES(?,?,?,?,?)",
           (chat, txt, due, None, due))
        return edit(chat, mid, "تمام، هفكرك %s على «%s»." % (when_abs(due), txt))

    # reminder buttons always answer, even if the feature was switched off in between
    if data0 in ("rdone", "rsnz", "rsnz1", "rsnzd"):
        rid = int(arg)
        row = db("SELECT text,due_at,repeat,anchor,pending FROM reminders WHERE id=? AND chat_id=?",
                 (rid, chat), one=True)
        if not row:
            return edit(chat, mid, "التذكير ده مش موجود.")
        text, due, rep, anchor, pending = row
        if data0 == "rsnz":
            return edit(chat, mid, "⏰ فكرني تاني إمتى؟", reply_markup={"inline_keyboard": [[
                {"text": "بعد ساعة", "callback_data": "rsnz1:%d" % rid},
                {"text": "بكرة", "callback_data": "rsnzd:%d" % rid}],
                [{"text": "🕐 وقت تاني", "callback_data": "rsnzt:%d" % rid}]]})
        if data0 == "rdone":
            db("UPDATE reminders SET pending=0 WHERE id=?", (rid,))
            if rep:
                nxt = rule_next(anchor or due, rep, time.time())
                db("UPDATE reminders SET due_at=?, done=0 WHERE id=?", (nxt or 0, rid))
                line = ("✅ تمام. الجاي: %s." % when_abs(nxt)) if nxt else "✅ تمام."
                return edit(chat, mid, line, reply_markup=kb_with_nav([], "remhome"))
            return edit(chat, mid, "✅ تمام، شيلته.", reply_markup=kb_with_nav([], "remhome"))
        now2 = time.time()
        if data0 == "rsnz1":
            nxt = now2 + 3600
            msg = "⏰ تمام، هفكرك تاني بعد ساعة."
        else:
            nxt = _add_days_cairo(pending or due or now2, 1)
            while nxt <= now2:
                nxt = _add_days_cairo(nxt, 1)
            msg = "⏰ تمام، هفكرك بكرة %s." % clock(nxt)
        db("UPDATE reminders SET due_at=?, pending=0, done=0 WHERE id=?", (nxt, rid))
        return edit(chat, mid, msg, reply_markup=kb_with_nav([], "remhome"))

    CB_FEATURE = {"rem": "reminders", "remhome": "reminders", "rl": "reminders",
                  "ritem": "reminders", "rdelq": "reminders", "rdel": "reminders",
                  "redit": "reminders", "redt": "reminders", "redx": "reminders",
                  "rsnzt": "reminders",
                  "watch": "watch", "watchhome": "watch", "wl": "watch",
                  "witem": "watch", "wdelq": "watch", "wdel": "watch",
                  "sum": "summary", "sumtime": "summary"}
    fid = CB_FEATURE.get(data0)
    if fid and not feature_gate(chat, fid):
        return
    db("DELETE FROM state WHERE chat_id=?", (chat,))

    if data == "menu":
        return show_menu(chat)
    if data == "help":
        return show_features(chat)
    if data0 == "ai":
        return ai_screen(chat)
    if data0 == "aiconf":
        raw = kv_get("aiconfirm:%s" % chat, "")
        kv_set("aiconfirm:%s" % chat, "")
        try:
            act = json.loads(raw)
        except Exception:
            act = None
        if not act:
            return edit(chat, mid, "مفيش حاجة مستنية تأكيد.", reply_markup=kb_with_nav([], "admin"))
        if ai_do(chat, act, confirm=False):
            return
        return edit(chat, mid, "مقدرتش أنفّذها. جرّب من اللوحة.", reply_markup=kb_with_nav([], "admin"))
    if data0 == "aicancel":
        kv_set("aiconfirm:%s" % chat, "")
        return edit(chat, mid, "تمام، لغيت. مفيش حاجة اتغيرت.", reply_markup=kb_with_nav([], "menu"))
    if data0 == "airetry":
        txt = kv_get("aipending:%s" % chat, "")
        if not txt:
            return edit(chat, mid, "مفيش رسالة محفوظة. اكتب تاني وأنا معاك.",
                        reply_markup=kb_with_nav([], "menu"))
        return ai_turn_async(chat, txt)
    if data0 in ("back", "menu") and (db("SELECT state FROM state WHERE chat_id=?", (chat,), one=True) or [""])[0].startswith("tplnew"):
        db("DELETE FROM state WHERE chat_id=?", (chat,))
    if data0 == "back":
        return _back(chat, arg)
    if data0 == "remhome":
        return reminders_home(chat)
    if data0 == "watchhome":
        return watches_home(chat)
    if data0 == "rem":
        db("INSERT OR REPLACE INTO state(chat_id,state) VALUES(?,?)", (chat, "rem"))
        return send(chat, "اكتب التذكير زي ما بتتكلم:\n"
                          "«فكرني كمان ٥ دقايق اقفل الباب»\n"
                          "«بكرة ٥ العصر أروح الجيم»\n"
                          "«كل يوم ٨ الصبح رياضة»\n"
                          "«كل يوم الاتنين ٧ م اجتماع»\n"
                          "«أول كل شهر ١٠ ص الفاتورة»", reply_markup=kb_with_nav([], "remhome"))
    if data0 == "rl":
        return list_reminders(chat)
    if data0 == "ritem":
        return reminder_item(chat, int(arg))
    if data0 == "rdelq":
        return edit(chat, mid, "متأكد؟", reply_markup={"inline_keyboard": [[
            {"text": "امسح", "callback_data": "rdel:%s" % arg},
            {"text": "إلغاء", "callback_data": "ritem:%s" % arg}]]})
    if data0 == "rdel":
        db("DELETE FROM reminders WHERE id=? AND chat_id=?", (int(arg), chat))
        return list_reminders(chat)
    if data0 == "watch":
        db("INSERT OR REPLACE INTO state(chat_id,state) VALUES(?,?)", (chat, "watch"))
        return send(chat, "ابعت اللينك، وتحته إيه اللي أتابعه:\n«سعر» أو «كلمة: ...» أو «توفر»",
                    reply_markup=kb_with_nav([], "watchhome"))
    if data0 == "wl":
        return list_watches(chat)
    if data0 == "witem":
        return watch_item(chat, int(arg))
    if data0 == "wdelq":
        return edit(chat, mid, "متأكد؟", reply_markup={"inline_keyboard": [[
            {"text": "امسح", "callback_data": "wdel:%s" % arg},
            {"text": "إلغاء", "callback_data": "witem:%s" % arg}]]})
    if data0 == "wdel":
        db("UPDATE watchers SET active=0 WHERE id=? AND chat_id=?", (int(arg), chat))
        return list_watches(chat)
    if data0 == "sum":
        return summary_view(chat)
    if data0 == "set":
        return show_settings(chat)
    if data0 == "sumtime":
        rows = [[{"text": t, "callback_data": "stim:%d" % mm} for t, mm in SUMTIMES[i:i + 3]] for i in (0, 3)]
        return send(chat, "الملخص يوصلك الساعة كام؟", reply_markup=kb_with_nav(rows, "set"))
    if data0 == "stim":
        set_daily_time(chat, arg)
        return show_settings(chat)
    return show_menu(chat)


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
        notify_new_request(msg.get("from") or {})
        return send(chat, refusal_text())
    if is_owner(uid):
        kv_set("owner_chat", chat)
    kv_set("seen:%s" % uid, int(time.time()))
    if not is_owner(uid) and is_muted(uid):
        return send(chat, MUTED_TEXT)
    if is_paused():
        return paused_owner_reply(chat) if is_owner(uid) else paused_user_reply(chat)
    st = db("SELECT state FROM state WHERE chat_id=?", (chat,), one=True)
    state = st[0] if st else ""
    if not text and not msg.get("document") and not msg.get("photo"):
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
    if text.startswith("/ai") or low in ("المساعد", "مساعد"):
        return ai_screen(chat)
    if text.startswith("/features") or low in ("الخصايص", "خصايص البوت"):
        db("DELETE FROM state WHERE chat_id=?", (chat,))
        return show_features(chat)
    if text.startswith("/start") or text.startswith("/help") or low in ("مساعده", "help"):
        db("DELETE FROM state WHERE chat_id=?", (chat,))
        ai_hist_set(chat, [])
        return show_menu(chat)
    if text.startswith("/reminders") or "تذكيراتي" in text:
        return list_reminders(chat) if feature_gate(chat, "reminders") else None
    if text.startswith("/watches") or "الصفحات" in text:
        return list_watches(chat) if feature_gate(chat, "watch") else None
    if text.startswith("/summary") or "الملخص" in text:
        return summary_view(chat) if feature_gate(chat, "summary") else None
    if text.startswith("/settings") or "الاعدادات" in low:
        return show_settings(chat)
    urls = URL_RE.findall(text)
    if urls:
        db("DELETE FROM state WHERE chat_id=?", (chat,))
        return add_watch(chat, text) if feature_gate(chat, "watch") else None
    if state.startswith("rphoto:"):
        rid = int(state.split(":", 1)[1])
        ph = msg.get("photo") or []
        if not ph:
            return send(chat, "ابعت الصورة نفسها (مش نص).", reply_markup=kb_with_nav([], "remhome"))
        db("DELETE FROM state WHERE chat_id=?", (chat,))
        fid = ph[-1].get("file_id") or ph[-1].get("file_unique_id")
        dest = save_photo(chat, rid, fid)
        if not dest:
            return send(chat, "مش قدرت أحفظ الصورة، جرب تاني.", reply_markup=kb_with_nav([], "remhome"))
        send(chat, "📎 اترفقت بالتذكير.", reply_markup=kb_with_nav([], "remhome"))
        return reminder_item(chat, rid)

    if state == "tplnew:name":
        nm = clean_body(text).strip()
        if len(nm) < 2:
            return send(chat, "اكتب اسم قصير للقالب. مثال: «إيجار الشقة».",
                        reply_markup=kb_with_nav([], "menu"))
        kv_set("ntname:%s" % chat, nm[:60])
        db("INSERT OR REPLACE INTO state(chat_id,state) VALUES(?,?)", (chat, "tplnew:rep"))
        return send(chat, "«%s» — بيتكرر إمتى؟" % nm[:60], reply_markup=kb_with_nav([
            [{"text": "مرة واحدة", "callback_data": "tplnrep:once"},
             {"text": "كل يوم", "callback_data": "tplnrep:daily"}],
            [{"text": "كل أسبوع", "callback_data": "tplnrep:weekly"},
             {"text": "كل شهر", "callback_data": "tplnrep:monthly"}]], "menu"))

    if state == "tplnew:when":
        rep = kv_get("ntrep:%s" % chat, "once") or "once"
        pre = {"once": "فكرني ", "daily": "فكرني كل يوم ",
               "weekly": "فكرني كل أسبوع ", "monthly": "فكرني كل شهر "}.get(rep, "فكرني ")
        r = parse_reminder(pre + text)
        if r.get("error"):
            return send(chat, "مفهمتش الوقت. جرّب زي: «بكرة ٥ العصر» أو «الجمعة ٦ م».",
                        reply_markup=kb_with_nav([], "menu"))
        nm = kv_get("ntname:%s" % chat, "") or "تذكير"
        repv = r.get("repeat") or (rep if rep != "once" else None)
        kv_set("ntdue:%s" % chat, str(r["due"]))
        kv_set("ntrep2:%s" % chat, repv or "")
        db("INSERT OR REPLACE INTO state(chat_id,state) VALUES(?,?)", (chat, "tplnew:ok"))
        return send(chat, "راجعه قبل ما أحفظه:\n\n«%s»\n🕘 %s\n🔁 %s\n\nأحفظه؟"
                    % (nm, when_abs(r["due"]), repeat_label(repv)),
                    reply_markup={"inline_keyboard": [[{"text": "✅ احفظ", "callback_data": "tplsave"}],
                                                      [{"text": "❌ إلغاء", "callback_data": "tplcancel"}],
                                                      nav("menu")]})

    if state.startswith("tplname:"):
        kind = state.split(":", 1)[1]
        db("DELETE FROM state WHERE chat_id=?", (chat,))
        kv_set("tpltext:%s" % chat, clean_body(text))
        db("INSERT OR REPLACE INTO state(chat_id,state) VALUES(?,?)", (chat, "tpltime:" + kind))
        q = ("ميعاده إمتى؟" if kind == "appt" else
             ("الساعة كام؟" if TPL_REP.get(kind) == "daily" else "يوم كام في الشهر والساعة كام؟"))
        return send(chat, q + " زي: «٩ الصبح» أو «بكرة ٥ العصر»", reply_markup=kb_with_nav([], "menu"))

    if state.startswith("tpltime:"):
        kind = state.split(":", 1)[1]
        r = parse_reminder("فكرني " + text)
        if r.get("error"):
            return send(chat, "مفهمتش الوقت. زي: «٩ الصبح» أو «بكرة ٥ العصر»", reply_markup=kb_with_nav([], "menu"))
        db("DELETE FROM state WHERE chat_id=?", (chat,))
        name = kv_get("tpltext:%s" % chat) or "تذكير"
        rep_ = TPL_REP.get(kind)
        kv_set("tpltext:%s" % chat, "")
        return save_reminder(chat, name, r["due"], rep_ or r.get("repeat"))

    if state == "wset":
        db("DELETE FROM state WHERE chat_id=?", (chat,))
        low2 = _norm(text)
        wd = None
        for i, nm in enumerate(WD_AR):
            if _norm(nm) in low2:
                wd = i
                break
        r = parse_reminder("فكرني " + text)
        if wd is None or r.get("error"):
            return send(chat, "مفهمتش. اكتب اليوم والوقت، زي: «الجمعة ٦ م».",
                        reply_markup=kb_with_nav([], "set"))
        y, mo, d, h, mi = cairo_parts(r["due"])
        kv_set("weekly_day:%s" % chat, wd)
        kv_set("weekly_time:%s" % chat, h * 60 + mi)
        return show_settings(chat)

    if state.startswith("redt:") or state.startswith("redx:") or state.startswith("rsnzt:"):
        kind, sid = state.split(":", 1)
        rid = int(sid)
        row = db("SELECT text,due_at,repeat,anchor,pending FROM reminders WHERE id=? AND chat_id=?",
                 (rid, chat), one=True)
        if not row:
            db("DELETE FROM state WHERE chat_id=?", (chat,))
            return send(chat, "التذكير ده مش موجود.", reply_markup=kb_with_nav([], "remhome"))
        cur_text, due, rep_, anchor, pending = row
        if kind == "redx":
            db("DELETE FROM state WHERE chat_id=?", (chat,))
            new_text = clean_body(text)
            db("UPDATE reminders SET text=? WHERE id=?", (new_text, rid))
            return send(chat, "✅ تمام، بقى «%s»." % new_text, reply_markup=kb_with_nav([], "remhome"))
        r = parse_reminder("فكرني " + text)
        if r.get("error"):
            return send(chat, "مفهمتش الوقت. اكتبه زي: «بكرة ٥ العصر» أو «كل يوم ٨ الصبح».",
                        reply_markup=kb_with_nav([], "remhome"))
        db("DELETE FROM state WHERE chat_id=?", (chat,))
        new_rep = r.get("repeat") or rep_
        db("UPDATE reminders SET due_at=?, anchor=?, repeat=?, pending=0, done=0 WHERE id=?",
           (r["due"], r["due"], new_rep, rid))
        line = "✅ تمام، بقت %s على «%s»." % (when_abs(r["due"]), cur_text)
        if new_rep:
            line += "\nده تذكير متكرر — التعديل غيّر السلسلة كلها."
        return send(chat, line, reply_markup=kb_with_nav([], "remhome"))

    if state == "restore":
        doc = msg.get("document") or {}
        if not doc:
            return send(chat, "ابعت الملف نفسه مش نص.", reply_markup=kb_with_nav([], "admin"))
        db("DELETE FROM state WHERE chat_id=?", (chat,))
        try:
            added = restore_payload(json.loads(download_doc(doc).decode("utf-8")))
        except Exception as e:
            return send(chat, "الملف مش مقروء: %s" % e, reply_markup=kb_with_nav([], "admin"))
        return send(chat, "♻️ رجع %d تذكير، %d متابعة، %d شخص — من غير تكرار." % added,
                    reply_markup=kb_with_nav([], "admin"))

    if state.startswith("cap:"):
        kind = state.split(":", 1)[1]
        db("DELETE FROM state WHERE chat_id=?", (chat,))
        digits = re.sub(r"[^0-9٠-٩]", "", text)
        digits = "".join(str(_AR_DIGITS.index(c)) if c in _AR_DIGITS else c for c in digits)
        n = int(digits) if digits else 0
        if n <= 0:
            return send(chat, "الحد لازم يكون رقم أكبر من صفر.", reply_markup=kb_with_nav([], "admin"))
        set_cap(kind, n)
        return admin_panel(chat)

    if state == "remtime":
        db("DELETE FROM state WHERE chat_id=?", (chat,))
        txt = kv_get("ptext:%s" % chat, "") or "تذكير"
        r = parse_reminder("فكرني " + text)
        if r.get("error"):
            kv_set("ptext:%s" % chat, txt)
            return ask_time(chat)
        kv_set("ptext:%s" % chat, "")
        return save_reminder(chat, txt, r["due"], r["repeat"]) if feature_gate(chat, "reminders") else None
    if feature_on("expenses") and not re.search(r"(فكرني|ذكرني|نبهني|remind)", low):
        _e = parse_expense(text)
        if _e and detect_intent(text) != "remind":
            return add_expense(chat, _e)
    if state == "rem" or detect_intent(text) == "remind" or re.search(r"(فكرني|ذكرني|نبهني|remind)", low):
        db("DELETE FROM state WHERE chat_id=?", (chat,))
        return add_reminder(chat, text) if feature_gate(chat, "reminders") else None
    if state == "watch":
        db("DELETE FROM state WHERE chat_id=?", (chat,))
        return add_watch(chat, text) if feature_gate(chat, "watch") else None
    _intent = detect_intent(text)
    # With the assistant on, a bare "بكرة ٥ العصر أروح الجيم" is its business: it reads
    # the sentence and makes the reminder itself. Without a key the old parser does it.
    if not ai_enabled(chat) and _intent not in ("watch", "manage"):
        _r = parse_reminder(text)
        if not _r.get("error"):
            db("DELETE FROM state WHERE chat_id=?", (chat,))
            return add_reminder(chat, text) if feature_gate(chat, "reminders") else None
    if _intent == "watch":
        db("INSERT OR REPLACE INTO state(chat_id,state) VALUES(?,?)", (chat, "watch"))
        return send(chat, "ابعت اللينك، وتحته إيه اللي أتابعه:\n«سعر» أو «كلمة: ...» أو «توفر»",
                    reply_markup=kb_with_nav([], "watchhome"))
    if _intent == "manage":
        if wants_delete(text) and ai_enabled(chat) and ai_turn(chat, text):
            return
        return list_reminders(chat) if wants_delete(text) else reminders_home(chat)
    if ai_enabled(chat):
        if ai_local(chat, text):
            return
        return ai_turn_async(chat, text)
    elif not ai_visible(chat):
        return send(chat, HELP_TEXT, reply_markup=kb_with_nav([], "menu"))
    else:
        return send(chat, AI_MISSING, reply_markup=kb_with_nav([], "menu"))
    return send(chat, HELP_TEXT, reply_markup=kb_with_nav([], "menu"))


# ---------------- AI assistant (the default reply path) ----------------
# The model call itself lives in ai.py. This file only builds the context, reads
# the model's small JSON answer, and does the action through the bot's own
# functions, so caps, feature toggles and the Arabic texts stay exactly the same.
AI_MISSING = ("🧠 المساعد الذكي مش متشغّل لسه (مفتاح الـAI مش متحط).\n"
              "كل الأزرار شغالة زي ما هي 👇")
AI_DOWN = "المساعد مش راد دلوقتي. جرّب تاني بعد شوية، أو استخدم الأزرار 👇"
AI_BUSY = "المساعد مشغول شوية دلوقتي (جوجل رجّع خطأ مؤقت). دوس «جرّب تاني» 👇"
AI_RATE = ("المساعد واصل لحد الرسايل المسموح بيها في الخطة المجانية دلوقتي.\n"
           "جرّب بعد دقيقة، أو من الأزرار 👇")
AI_CAP_DAY = 200
AI_HIST_MAX = 8
AI_SYSTEM = """انت «مساعد حوده» — مساعد شخصي جوه تليجرام.
اتكلم مصري عامي، قصير وودود، سطرين بالكتير، من غير مقدمات ولا كلام زيادة.
لو محتاج تفصيل، ادّي الخلاصة الأول وبعدها التفاصيل في سطرين.

ردّك لازم يكون JSON بالشكل ده بالظبط، ومفيش أي كلام حواليه:
{"say": "الرد اللي هيوصل لحوده", "action": null}
أو لو لازم تعمل حاجة في بياناته:
{"say": "سطر قصير", "action": {"name": "اسم_الأكشن", "args": {...}}}

الأكشنات المتاحة:
- reminder_create: {"text": "نص التذكير بكلامه", "when": "الوقت بكلامه زي ما قاله"}
- reminder_edit: {"id": رقم, "text": "النص الجديد أو سيبها فاضية", "when": "الوقت الجديد أو سيبها فاضية"}
- reminder_delete: {"id": رقم التذكير من القايمة اللي تحت}
- reminder_list: {}
- expense_add: {"amount": رقم, "cat": "أكل أو مواصلات أو فاتورة أو دوا أو بيت أو غير كده", "note": "كلمة عنه"}
- expense_summary: {}
- expenses_list: {}
- expense_delete: {"id": رقم المصروف من «آخر مصاريف»}
- template_list: {}
- template_create: {"name": "اسم التذكير", "repeat": "once أو daily أو weekly أو monthly", "when": "الوقت بكلامه"}
- weekly_summary: {}
- settings_read: {}
- capabilities: {} — استخدمها لو سألك «تقدر تعمل إيه» أو «بتعرف تعمل إيه»

أكشنات المالك بس (لو اللي بيتكلم مش المالك متستخدمهاش):
- admin_stats: {}
- admin_users: {}
- admin_backup: {}
- admin_pause: {} و admin_resume: {}
- admin_set_feature: {"feature": "reminders/watch/summary/photo/expenses/weekly/templates/adduser", "on": true/false}
- admin_set_cap: {"kind": "reminders أو watch", "n": رقم}
- admin_remove_user: {"id": رقم الشخص}
- admin_ai_mode: {"mode": "all أو owner أو off"}
الأكشنات الخطيرة (الإيقاف/التشغيل، تغيير خصيصة، تغيير حد، شيل شخص) البوت نفسه بيسأل تأكيد قبل ما ينفّذها،
فانت نفّذها عادي من غير ما تسأل انت تاني.

قواعد:
- «فكرني / ذكرني / نبهني» = reminder_create. وكمان لو الجملة فيها وقت وحاجة يعملها حتى من
  غير كلمة «فكرني» (زي «بكرة ٥ العصر أروح الجيم») اعتبرها تذكير. انقل الوقت زي ما قاله بالعامية بالظبط في when
  («بكرة الصبح»، «الجمعة ٦ م»، «كل يوم ٨ الصبح»، «بعد ساعة»). لو مفيش وقت خالص، سيب when فاضية.
- في args اكتب الأرقام أرقام عادية (120 مش ١٢٠).
- لو بيسأل عن تذكيراته أو مصاريفه، استخدم القايمة اللي تحت. متخترعش حاجة مش موجودة.
- لو سؤال عام أو دردشة، رد من معرفتك و action خليه null.
- متقولش إنك عملت حاجة إلا لو عملتها فعلاً بأكشن."""


AI_PAYLOAD_MODES = ("none", "nums", "full")
AI_PAYLOAD_LABEL = {"none": "مفيش بيانات (الأكثر خصوصية)",
                    "nums": "أرقام بس (من غير نصوص)",
                    "full": "كل البيانات (مش منصوح بيه)"}
AI_MODES = ("all", "owner", "off")
AI_MODE_LABEL = {"all": "يعمل للكل", "owner": "مخفي (للمالك بس)", "off": "مقفول"}


def ai_mode():
    m = kv_get("ai_mode", "all") or "all"
    return m if m in AI_MODES else "all"


def ai_mode_set(m):
    kv_set("ai_mode", m if m in AI_MODES else "all")


def ai_payload():
    lvl = kv_get("ai_payload", "none") or "none"
    return lvl if lvl in AI_PAYLOAD_MODES else "none"


def ai_payload_set(lvl):
    kv_set("ai_payload", lvl if lvl in AI_PAYLOAD_MODES else "none")


def ai_payload_eff(chat):
    """What actually goes to the model. «مخفي» never sends his records, whatever the setting."""
    if ai_mode() == "owner":
        return "none"
    return ai_payload()


def ai_numbers(chat):
    """Counts only: no reminder texts, no amounts, no ids, no settings."""
    now = time.time()
    a, b = month_bounds(now)
    rem = db("SELECT COUNT(*) FROM reminders WHERE chat_id=? AND done=0", (chat,), one=True)[0]
    n = db("SELECT COUNT(*) FROM expenses WHERE chat_id=? AND ts>=? AND ts<?", (chat, a, b), one=True)[0]
    w = db("SELECT COUNT(*) FROM watchers WHERE chat_id=? AND active=1", (chat,), one=True)[0]
    return "عدد تذكيرات جاية: %d، عدد مصاريف الشهر: %d، عدد صفحات متابعة: %d" % (rem, n, w)


def ai_system_for(chat, lvl):
    """Static rules plus, only if he opted in, a short data block."""
    extra = ""
    if lvl == "nums":
        extra = "\n\nأرقام عامة بس (من غير نصوص): " + ai_numbers(chat)
    elif lvl == "full":
        extra = "\n\n--- بيانات حوده دلوقتي ---\n" + ai_snapshot(chat)
    return AI_SYSTEM + extra


def ai_visible(chat):
    """all: everybody. owner: only the owner, invisible to anyone else. off: nobody."""
    m = ai_mode()
    if m == "all":
        return True
    if m == "owner":
        return is_owner(chat)
    return False


def ai_enabled(chat):
    return bool(AIMOD and AIMOD.available() and ai_visible(chat))


def ai_hist(chat):
    try:
        v = json.loads(kv_get("aihist:%s" % chat, "[]") or "[]")
        return v if isinstance(v, list) else []
    except Exception:
        return []


def ai_hist_set(chat, turns):
    try:
        kv_set("aihist:%s" % chat, json.dumps(turns[-AI_HIST_MAX:], ensure_ascii=False))
    except Exception:
        pass


def ai_left(chat):
    day = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
    if kv_get("aiday:%s" % chat) != day:
        kv_set("aiday:%s" % chat, day)
        kv_set("ain:%s" % chat, "0")
    return AI_CAP_DAY - int(kv_get("ain:%s" % chat, "0") or 0)


def ai_snapshot(chat):
    """Everything the model may talk about, in a few lines, always current."""
    now = time.time()
    rows_ = db("SELECT id,text,due_at,repeat FROM reminders WHERE chat_id=? AND done=0 "
               "ORDER BY due_at LIMIT 12", (chat,), many=True)
    if rows_:
        rem = "\n".join("- #%d «%s» — %s%s" % (
            rid, txt, when_abs(due), (" (متكرر: %s)" % repeat_label(rep)) if rep else "")
            for rid, txt, due, rep in rows_)
    else:
        rem = "- مفيش تذكيرات"
    a, b = month_bounds(now)
    tot, n = db("SELECT COALESCE(SUM(amount),0), COUNT(*) FROM expenses "
                "WHERE chat_id=? AND ts>=? AND ts<?", (chat, a, b), one=True)
    cats = db("SELECT cat,SUM(amount) FROM expenses WHERE chat_id=? AND ts>=? AND ts<? "
              "GROUP BY cat ORDER BY 2 DESC LIMIT 6", (chat, a, b), many=True)
    parts = "، ".join("%s %s" % (c, ar_digits("%g" % s)) for c, s in cats) if cats else "مفيش تقسيم"
    w = db("SELECT COUNT(*) FROM watchers WHERE chat_id=? AND active=1", (chat,), one=True)[0]
    exp_rows = db("SELECT id,amount,cat FROM expenses WHERE chat_id=? ORDER BY ts DESC LIMIT 5", (chat,), many=True)
    exp_ids = "، ".join("#%d %s جنيه %s" % (i, ar_digits("%g" % am), c) for i, am, c in exp_rows) or "مفيش"
    daily = kv_get("daily_time:%s" % chat, "1380")
    try:
        daily_min = int(daily)
    except Exception:
        daily_min = 1380
    wd = kv_get("weekly_day:%s" % chat, "")
    wt = kv_get("weekly_time:%s" % chat, "")
    extra = ("إعدادات: الملخص اليومي %s، الملخص الأسبوعي %s، المتابعات %d صفحة، القوالب: دوا/فاتورة/موعد/إيجار/قسط/إنترنت/مواصلات/مرتب"
             % (clock(cairo_to_utc(2026, 1, 1, daily_min // 60, daily_min % 60)),
                (("%s %s" % (WD_AR[int(wd)] if wd.isdigit() and int(wd) < 7 else "", wt)) if wd else "مش متظبط"),
                w))
    if is_owner(chat):
        on = "، ".join("%s=%s" % (label, "شغال" if feature_on(fid) else "مقفول") for fid, label, _d, _x, _p in FEATURES)
        extra += ("\nالمالك: المساعد %s، البوت %s، الخصائص: %s، حدود: تذكيرات %d ومتابعات %d"
                  % (AI_MODE_LABEL.get(ai_mode(), ""), "مقفول مؤقتًا" if is_paused() else "شغال",
                     on, cap_of("reminders"), cap_of("watch")))
    extra += "\nآخر مصاريف: " + exp_ids
    return ("دلوقتي: %s الساعة %s (توقيت القاهرة)\n"
            "تذكيرات جاية:\n%s\n"
            "مصاريف الشهر: %s جنيه في %d مصروف (%s)\n"
            "صفحات بيتابعها: %d\n%s" % (full_date(now), clock(now), rem,
                                        ar_digits("%g" % (tot or 0)), n, parts, w, extra))


def ai_parse(raw):
    """The model answers JSON; if it slips and writes plain text, that text is the reply."""
    s = (raw or "").strip()
    if s.startswith("```"):
        s = re.sub(r"^```[a-zA-Z]*\s*", "", s)
        s = re.sub(r"```\s*$", "", s).strip()
    i, j = s.find("{"), s.rfind("}")
    if i >= 0 and j > i:
        try:
            d = json.loads(s[i:j + 1])
            if isinstance(d, dict):
                return d
        except Exception:
            pass
    return {"say": (raw or "").strip(), "action": None}


def ai_confirm(chat, act, line):
    """Destructive or other-people's-data actions ask first, then run from the button."""
    kv_set("aiconfirm:%s" % chat, json.dumps(act, ensure_ascii=False))
    return send(chat, line + "\n\nأأكّد؟", reply_markup={"inline_keyboard": [
        [{"text": "✅ أيوه نفّذها", "callback_data": "aiconf"}],
        [{"text": "❌ إلغاء", "callback_data": "aicancel"}], nav("menu")]})


AI_SHORT = {
    "reminders": "أعملك تذكير، أعدّله، أمسحه، وأقولك عليه",
    "templates": "أجهزلك تذكير من قالب جاهز",
    "expenses": "أسجل مصروف وأحسبلك صرفت كام",
    "weekly": "أديك ملخص أسبوعك",
    "summary": "أظبطلك الملخص اليومي",
    "watch": "أتابعلك صفحة أو سعر وأنبهك",
    "photo": "أستقبل صورك وأحفظها",
    "adduser": "أضيفلك شخص للبوت",
}


def ai_capabilities(chat):
    """Built from the same FEATURES list /features uses: one line per thing, grouped short."""
    lines = ["أقدر أعمل الحاجات دي:"]
    for fid, label, _d, _why, _perm in FEATURES:
        if fid == "ai" or not feature_on(fid):
            continue
        short = AI_SHORT.get(fid, "")
        lines.append("• %s%s" % (label, (" — " + short) if short else ""))
    if is_owner(chat):
        lines.append("")
        lines.append("وكمان كمالك:")
        for ln in ("الإحصائيات والمستخدمين", "نسخة احتياطية", "إيقاف وتشغيل البوت",
                   "قفل وتشغيل أي خاصية", "حدود الاستخدام", "شيل شخص", "وضع المساعد"):
            lines.append("• " + ln)
    return send(chat, "\n".join(lines), reply_markup=kb_with_nav([], "menu"))


def ai_admin(chat, name, a, confirm=True):
    """Owner actions from the panel. Anything that touches other people asks first."""
    if name == "admin_stats":
        return stats_view(chat) is not None
    if name == "admin_users":
        return list_users(chat) is not None
    if name == "admin_backup":
        return send_backup(chat) is not None
    if name == "admin_ai_mode":
        m = str(a.get("mode") or "").strip()
        if m not in AI_MODES:
            return False
        ai_mode_set(m)
        log("admin: ai mode -> %s (assistant)" % m)
        send(chat, "✅ المساعد بقى: %s." % AI_MODE_LABEL[m], reply_markup=kb_with_nav([], "admin"))
        return True
    if name in ("admin_pause", "admin_resume"):
        if confirm:
            return ai_confirm(chat, {"name": name, "args": {}},
                              "⏸ هوقف البوت مؤقتًا — كل الناس مش هتاخد رد غير رسالة قصيرة."
                              if name == "admin_pause" else "▶️ هشغّل البوت تاني لكل الناس.")
        if name == "admin_pause":
            set_paused(True)
            log("admin: paused (assistant)")
            return admin_panel(chat) is not None
        return resume_bot(chat) is not None
    if name == "admin_set_feature":
        fid = str(a.get("feature") or "").strip()
        if fid not in [f[0] for f in FEATURES]:
            return False
        on = bool(a.get("on"))
        if confirm:
            return ai_confirm(chat, {"name": name, "args": {"feature": fid, "on": on}},
                              "⚙️ هخلي «%s» %s لكل الناس." % (dict((f[0], f[1]) for f in FEATURES)[fid],
                                                             "شغالة" if on else "مقفولة ومختفية"))
        feature_set(fid, on)
        log("admin: feature %s -> %s (assistant)" % (fid, "on" if on else "off"))
        send(chat, "✅ «%s» بقت %s." % (dict((f[0], f[1]) for f in FEATURES)[fid],
                                       "شغالة وظهرت للكل" if on else "مقفولة ومختفية عن الكل"))
        return admin_panel(chat) is not None
    if name == "admin_set_cap":
        kind = str(a.get("kind") or "").strip()
        if kind not in ("reminders", "watch"):
            return False
        try:
            n2 = int(a.get("n"))
        except Exception:
            return False
        if n2 <= 0:
            return False
        if confirm:
            return ai_confirm(chat, {"name": name, "args": {"kind": kind, "n": n2}},
                              "📏 هخلي حد %s لكل شخص %d." % ("التذكيرات" if kind == "reminders" else "المتابعات", n2))
        set_cap(kind, n2)
        send(chat, "✅ حد %s بقى %d." % ("التذكيرات" if kind == "reminders" else "المتابعات", n2))
        return admin_panel(chat) is not None
    if name == "admin_remove_user":
        try:
            uid2 = int(a.get("id"))
        except Exception:
            return False
        if not db("SELECT 1 FROM users WHERE chat_id=? AND active=1", (uid2,), one=True):
            return False
        if confirm:
            return ai_confirm(chat, {"name": name, "args": {"id": uid2}},
                              "🚫 هشيل الشخص %d من البوت — بياناته تفضل مكانها." % uid2)
        remove_user(uid2)
        log("admin: removed user %s (assistant)" % uid2)
        send(chat, "✅ شلت الشخص %d — بياناته لسه مكانها." % uid2)
        return list_users(chat) is not None
    return False


def ai_do(chat, act, confirm=True):
    """Runs one action through the bot's own functions. True when it was handled."""
    if not isinstance(act, dict):
        return False
    name = str(act.get("name") or "").strip()
    a = act.get("args") or {}
    if not isinstance(a, dict):
        a = {}
    if name == "reminder_create":
        txt = clean_body(str(a.get("text") or "")).strip()
        when = str(a.get("when") or "").strip()
        if not txt:
            return False
        if not feature_on("reminders"):
            send(chat, FEATURE_OFF)
            return True
        r = parse_reminder("فكرني " + when) if when else {"error": True}
        if r.get("error"):
            kv_set("ptext:%s" % chat, txt)
            db("INSERT OR REPLACE INTO state(chat_id,state) VALUES(?,?)", (chat, "remtime"))
            ask_time(chat)
            return True
        save_reminder(chat, txt, r["due"], r["repeat"])
        return True
    if name == "reminder_delete":
        try:
            rid = int(a.get("id"))
        except Exception:
            return False
        row = db("SELECT text FROM reminders WHERE id=? AND chat_id=?", (rid, chat), one=True)
        if not row:
            return False
        if not feature_on("reminders"):
            send(chat, FEATURE_OFF)
            return True
        db("DELETE FROM reminders WHERE id=? AND chat_id=?", (rid, chat))
        send(chat, "✅ مسحت «%s»." % row[0], reply_markup=kb_with_nav([], "remhome"))
        return True
    if name == "reminder_list":
        if not feature_on("reminders"):
            send(chat, FEATURE_OFF)
            return True
        list_reminders(chat)
        return True
    if name in ("expense_add", "expense_summary", "expenses_list") and not feature_on("expenses"):
        send(chat, FEATURE_OFF)
        return True
    if name == "expense_add":
        try:
            amount = float(str(a.get("amount") or "").replace(",", ""))
        except Exception:
            return False
        if amount <= 0:
            return False
        cat = str(a.get("cat") or "").strip() or EXPENSE_OTHER
        if cat not in [c for c, _ in EXPENSE_CATS]:
            cat = EXPENSE_OTHER
        add_expense(chat, {"amount": amount, "cat": cat,
                           "note": str(a.get("note") or "").strip()[:60]})
        return True
    if name == "reminder_edit":
        try:
            rid = int(a.get("id"))
        except Exception:
            return False
        row = db("SELECT text,due_at,repeat FROM reminders WHERE id=? AND chat_id=?", (rid, chat), one=True)
        if not row:
            return False
        if not feature_on("reminders"):
            send(chat, FEATURE_OFF)
            return True
        txt = clean_body(str(a.get("text") or "")).strip() or row[0]
        when = str(a.get("when") or "").strip()
        if when:
            r = parse_reminder("فكرني " + when)
            if r.get("error"):
                return False
            db("UPDATE reminders SET text=?, due_at=?, anchor=?, repeat=?, pending=0, done=0 "
               "WHERE id=? AND chat_id=?", (txt, r["due"], r["due"], r.get("repeat") or row[2], rid, chat))
            send(chat, "✅ تمام، بقت %s على «%s»." % (when_abs(r["due"]), txt),
                 reply_markup=kb_with_nav([], "remhome"))
        else:
            db("UPDATE reminders SET text=? WHERE id=? AND chat_id=?", (txt, rid, chat))
            send(chat, "✅ تمام، بقى «%s»." % txt, reply_markup=kb_with_nav([], "remhome"))
        return True
    if name == "expense_delete":
        try:
            rid = int(a.get("id"))
        except Exception:
            return False
        row = db("SELECT amount,cat FROM expenses WHERE id=? AND chat_id=?", (rid, chat), one=True)
        if not row:
            return False
        db("DELETE FROM expenses WHERE id=? AND chat_id=?", (rid, chat))
        send(chat, "✅ مسحت مصروف %s جنيه — %s." % (ar_digits("%g" % row[0]), row[1]),
             reply_markup=kb_with_nav([], "menu"))
        return True
    if name == "template_list":
        if not feature_on("templates"):
            send(chat, FEATURE_OFF)
            return True
        send(chat, "📋 عندك ٨ قوالب جاهزة: دوا كل يوم، فاتورة أول الشهر، موعد، إيجار الشقة، قسط، "
                   "الإنترنت، مواصلات، المرتب — وكمان «➕ قالب جديد» بيسألك ٣ أسئلة ويعمله.",
             reply_markup=kb_with_nav([[{"text": "📋 القوالب", "callback_data": "tpl"}]], "menu"))
        return True
    if name == "template_create":
        nm = clean_body(str(a.get("name") or "")).strip()
        rep_ = str(a.get("repeat") or "once").strip()
        when = str(a.get("when") or "").strip()
        if not nm or not when:
            return False
        if not feature_on("templates"):
            send(chat, FEATURE_OFF)
            return True
        pre = {"daily": "فكرني كل يوم ", "weekly": "فكرني كل أسبوع ",
               "monthly": "فكرني كل شهر "}.get(rep_, "فكرني ")
        r = parse_reminder(pre + when)
        if r.get("error"):
            return False
        save_reminder(chat, nm, r["due"], r.get("repeat") or (rep_ if rep_ != "once" else None))
        return True
    if name == "weekly_summary":
        if not feature_on("weekly"):
            send(chat, FEATURE_OFF)
            return True
        send(chat, weekly_text(chat), reply_markup=kb_with_nav([], "menu"))
        return True
    if name == "settings_read":
        return show_settings(chat) is not None
    if name == "capabilities":
        return ai_capabilities(chat) is not None
    if name.startswith("admin_"):
        if not is_owner(chat):
            send(chat, ADMIN_ONLY)
            return True
        return ai_admin(chat, name, a, confirm)
    if name == "expense_summary":
        send(chat, expenses_text(chat),
             reply_markup=kb_with_nav([[{"text": "🧾 آخر المصاريف", "callback_data": "explist"}]], "menu"))
        return True
    if name == "expenses_list":
        show_expenses(chat)
        return True
    return False


AI_GREET = ("السلام عليكم", "سلام عليكم", "ازيك", "إزيك", "اخبارك", "أخبارك", "عامل ايه", "عامل إيه",
            "صباح الخير", "مساء الخير", "هاي", "hello", "hi", "اهلا", "أهلا", "اهلا بيك",
            "هلا", "هلا بيك", "اهلين", "أهلين", "ايه الاخبار", "إيه الأخبار", "اخبارك ايه", "تمام")


def ai_local(chat, text):
    """Answers about his own records come from the bot's code, so nothing leaves the server."""
    low = (text or "").strip().lower().strip(" .!؟?،,")
    if not low:
        return False
    if feature_on("reminders") and any(k in low for k in (
            "تذكيراتي", "تذكيري", "فكرتني بايه", "فكرتني بإيه", "مواعيدي", "قايمة التذكيرات")):
        return list_reminders(chat) is not None
    if feature_on("expenses") and any(k in low for k in (
            "صرفت كام", "صرفت قد ايه", "مصاريفي", "مصروفي", "ملخص المصاريف")):
        send(chat, expenses_text(chat), reply_markup=kb_with_nav([], "menu"))
        return True
    if any(k in low for k in ("اعداداتي", "إعداداتي", "الاعدادات", "الإعدادات")):
        return show_settings(chat) is not None
    if feature_on("weekly") and any(k in low for k in ("ملخص الاسبوع", "ملخص الأسبوع")):
        send(chat, weekly_text(chat), reply_markup=kb_with_nav([], "menu"))
        return True
    if any(k in low for k in ("تقدر تعمل ايه", "تقدر تعمل إيه", "بتعرف تعمل ايه",
                              "بتعرف تعمل إيه", "امكانياتك", "إمكانياتك")):
        return ai_capabilities(chat) is not None
    if low in AI_GREET or low.startswith(("صباح الخير", "مساء الخير", "السلام عليكم", "هلا", "اهلا", "أهلا")):
        send(chat, "أهلاً يا حوده 👋 أنا معاك. تحب نعمل إيه؟",
             reply_markup=kb_with_nav([], "menu"))
        return True
    return False


_ai_running = set()
_ai_lock = threading.Lock()


def ai_turn_async(chat, text):
    """Runs the model call off the polling thread so a slow free-tier reply never freezes the bot."""
    with _ai_lock:
        if chat in _ai_running:
            send(chat, "استنى شوية، لسه برد على اللي قبله 👇", reply_markup=kb_with_nav([], "menu"))
            return True
        _ai_running.add(chat)

    def run():
        try:
            if not ai_turn(chat, text):
                send(chat, HELP_TEXT, reply_markup=kb_with_nav([], "menu"))
        except Exception as e:
            log("ai: thread failed %r" % e)
            send(chat, AI_DOWN, reply_markup=kb_with_nav([], "menu"))
        finally:
            with _ai_lock:
                _ai_running.discard(chat)

    threading.Thread(target=run, daemon=True).start()
    return True


def ai_screen(chat):
    if not ai_visible(chat):
        return send(chat, FEATURE_OFF)
    if not (AIMOD and AIMOD.available()):
        return send(chat, AI_MISSING, reply_markup=kb_with_nav([], "menu"))
    return send(chat, "🧠 المساعد\nاكتبلي أي حاجة بالعامية وأنا أفهمك وأعملها:\n"
                      "«فكرني بكرة الصبح أدفع الكهربا»\n«صرفت ٨٠ أكل»\n«عندي إيه بكرة؟»",
                reply_markup=kb_with_nav([], "menu"))


def ai_turn(chat, text):
    """One exchange with the assistant. True when it answered, False to fall back."""
    if not ai_enabled(chat):
        return False
    if ai_left(chat) <= 0:
        send(chat, "🧠 وصلت لحد رسايل المساعد النهاردة (%s). نكمل بكرة، أو من الأزرار 👇"
             % ar_digits(str(AI_CAP_DAY)), reply_markup=kb_with_nav([], "menu"))
        return True
    lvl = ai_payload_eff(chat)
    try:
        raw = AIMOD.ask(ai_system_for(chat, lvl), [{"role": "user", "text": text}])
        log("ai: sent level=%s chars=%d" % (lvl, len(text)))
    except Exception as e:
        log("ai: failed %r" % e)
        kv_set("aipending:%s" % chat, text)  # his message is never lost
        kind = getattr(e, "kind", "") or ""
        line = AI_RATE if kind == "rate" else (AI_BUSY if kind in ("busy", "timeout", "empty") else AI_DOWN)
        send(chat, line, reply_markup=kb_with_nav(
            [[{"text": "🔁 جرّب تاني", "callback_data": "airetry"}]], "menu"))
        return True
    kv_set("ain:%s" % chat, str(int(kv_get("ain:%s" % chat, "0") or 0) + 1))
    kv_set("aipending:%s" % chat, "")
    data = ai_parse(raw)
    say = str(data.get("say") or "").strip()
    act = data.get("action") if isinstance(data.get("action"), dict) else None
    aname = (act or {}).get("name")
    handled = ai_do(chat, act)
    quiet = ("capabilities", "settings_read", "weekly_summary", "template_list",
             "admin_stats", "admin_users", "admin_backup")
    if act and not handled:
        send(chat, "مقدرتش أنفّذ ده. اتأكد من التفاصيل، أو جرّبه من الأزرار 👇",
             reply_markup=kb_with_nav([], "menu"))
        return True
    if say and aname not in quiet:
        send(chat, say[:3500], reply_markup=kb_with_nav([], "menu"))
        return True
    return handled or bool(say)


# ---------------- bot profile (name / description / commands) ----------------
BOT_DISPLAY_NAME = "مساعد حوده"
BOT_SHORT_DESC = "مساعدك الشخصي: تذكيرات، متابعة أسعار وصفحات، وملخص يومي. ابعتلي وأنا أفكرك."
BOT_DESC = ("بوت خاص بحوده: بيفكرك بميعادك، بيتابع أي صفحة أو سعر وبيقولك لو اتغير، "
            "وبيبعتلك ملخص يومي بكل اللي جاي.\n"
            "ابعت «فكرني بكرة ٥ العصر أروح الجيم» وهو يفهم، أو حط لينك صفحة وهو يراقبها.\n"
            "البوت مقفول عليك انت بس.")
BOT_COMMANDS = [
    {"command": "start", "description": "القائمة الرئيسية"},
    {"command": "help", "description": "نفس القائمة الرئيسية"},
    {"command": "reminders", "description": "التذكيرات — عرض ومسح"},
    {"command": "watches", "description": "الصفحات اللي بتتابعها"},
    {"command": "summary", "description": "الملخص اليومي دلوقتي"},
    {"command": "settings", "description": "وقت الملخص اليومي"},
    {"command": "ai", "description": "المساعد الذكي — اكتب أي حاجة"},
    {"command": "features", "description": "الخصائص وشرحها"},
    {"command": "admin", "description": "لوحة التحكم (للمالك)"},
    {"command": "users", "description": "المسموح لهم (للمالك)"},
    {"command": "adduser", "description": "إضافة شخص (للمالك)"},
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
        log("ai: %s" % (("ready model=%s mode=%s" % (AIMOD.model(), ai_mode()))
                        if (AIMOD and AIMOD.available()) else "off (no key)"))
    else:
        log("getMe failed", me)
        if me.get("error_code") == 401:
            return 4
    api("deleteWebhook", {"drop_pending_updates": False}, timeout=30)
    setup_profile()
    threading.Thread(target=reminder_loop, daemon=True).start()
    threading.Thread(target=watch_loop, daemon=True).start()
    threading.Thread(target=summary_loop, daemon=True).start()
    threading.Thread(target=weekly_loop, daemon=True).start()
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
