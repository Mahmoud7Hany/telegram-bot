"""Tiny download service: receives {job_id,url,chat_id}, downloads with yt-dlp,
picks a format that fits Telegram's 50MB bot limit (no re-encoding), uploads to Telegram.
Env: BOT_TOKEN, DL_SECRET, OWNER_ID, PORT (set by Render). Optional: COOKIES_TXT (Netscape cookies text)."""
import json, os, re, shutil, subprocess, sys, tempfile, threading, queue, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import requests

BOT = os.environ.get("BOT_TOKEN", "")
SECRET = os.environ.get("DL_SECRET", "")
OWNER = os.environ.get("OWNER_ID", "")
PORT = int(os.environ.get("PORT", "10000"))
LIMIT = 49 * 1024 * 1024  # stay under Telegram's 50MB bot upload cap
HEIGHTS = [720, 480, 360, 240, 144]
API = f"https://api.telegram.org/bot{BOT}"

jobs = queue.Queue()
seen = set()
updated_at = 0.0


def tg_text(chat_id, text):
    try:
        requests.post(f"{API}/sendMessage", json={"chat_id": chat_id, "text": text}, timeout=30)
    except Exception as e:
        print("tg_text failed", e, flush=True)


def maybe_update_ytdlp():
    """yt-dlp breaks often; refresh at most once every 6 hours."""
    global updated_at
    if time.time() - updated_at < 6 * 3600:
        return
    updated_at = time.time()
    try:
        subprocess.run([sys.executable, "-m", "pip", "install", "-U", "--quiet", "yt-dlp[default]"], timeout=120, check=False)
    except Exception as e:
        print("update failed", e, flush=True)


def cookie_file(tmp):
    txt = os.environ.get("COOKIES_TXT")
    if not txt:
        return None
    p = os.path.join(tmp, "cookies.txt")
    with open(p, "w") as f:
        f.write(txt)
    return p


def friendly_error(msg):
    m = msg.lower()
    if "sign in to confirm" in m or "not a bot" in m:
        return "يوتيوب رفض الطلب من السيرفر (حماية ضد البوتات). جرّب لينك من منصة تانية أو لينك تاني."
    if "login" in m or "log in" in m or "private" in m or "cookies" in m:
        return "الفيديو ده محتاج تسجيل دخول أو خاص، مقدرتش أنزّله."
    if "unsupported url" in m:
        return "اللينك ده مش مدعوم."
    if "not available" in m or "unavailable" in m or "removed" in m:
        return "الفيديو مش متاح (اتحذف أو محجوب)."
    return "فشل التحميل: " + msg.strip().splitlines()[-1][:200]


def run_ytdlp(url, outtmpl, fmt, cookies, extra=None):
    import yt_dlp  # imported late so a pip upgrade is picked up on restart
    opts = {
        "format": fmt, "outtmpl": outtmpl, "quiet": True, "noprogress": True, "no_warnings": True, "noplaylist": True,
        "merge_output_format": "mp4", "max_filesize": LIMIT, "retries": 3, "socket_timeout": 30,
    }
    if cookies:
        opts["cookiefile"] = cookies
    if extra:
        opts.update(extra)
    with yt_dlp.YoutubeDL(opts) as y:
        return y.extract_info(url, download=True)


def newest_file(d, exts):
    files = [os.path.join(d, f) for f in os.listdir(d) if f.lower().endswith(exts)]
    files = [f for f in files if os.path.getsize(f) > 0]
    return max(files, key=os.path.getmtime) if files else None


def upload(chat_id, path, title, kind, info):
    caption = (title or "")[:900]
    with open(path, "rb") as fh:
        if kind == "video":
            data = {"chat_id": chat_id, "caption": caption, "supports_streaming": "true"}
            for k in ("duration", "width", "height"):
                if info and info.get(k):
                    data[k] = str(int(info[k]))
            r = requests.post(f"{API}/sendVideo", data=data, files={"video": fh}, timeout=600)
        else:
            data = {"chat_id": chat_id, "caption": caption, "title": (title or "audio")[:100]}
            r = requests.post(f"{API}/sendAudio", data=data, files={"audio": fh}, timeout=600)
    if r.ok:
        return True
    print("upload failed", r.status_code, r.text[:300], flush=True)
    if kind == "video":  # fall back to a document (no inline playback needs, always accepted)
        with open(path, "rb") as fh:
            r = requests.post(f"{API}/sendDocument", data={"chat_id": chat_id, "caption": caption}, files={"document": fh}, timeout=600)
        return r.ok
    return False


def process(job):
    url, chat_id = job["url"], job["chat_id"]
    tmp = tempfile.mkdtemp(prefix="dl_")
    try:
        cookies = cookie_file(tmp)
        last_err = None
        # 1) video ladder: highest quality that fits under the cap, no re-encoding
        for h in HEIGHTS:
            fmt = (f"bv*[height<={h}][vcodec^=avc1]+ba[ext=m4a]/b[height<={h}][ext=mp4]/"
                   f"bv*[height<={h}]+ba/b[height<={h}]")
            for f in os.listdir(tmp):
                if f != "cookies.txt":
                    os.remove(os.path.join(tmp, f))
            try:
                try:
                    info = run_ytdlp(url, os.path.join(tmp, "v.%(ext)s"), fmt, cookies)
                except Exception as e1:
                    if "requested format" not in str(e1).lower():
                        raise
                    # sites with unusual format lists (no height/codec fields): take whatever is smallest-first
                    info = run_ytdlp(url, os.path.join(tmp, "v.%(ext)s"), "b/bv*+ba/w", cookies)
            except Exception as e:
                last_err = str(e)
                if "larger than" in last_err.lower():
                    continue
                break
            path = newest_file(tmp, (".mp4", ".mkv", ".webm", ".mov"))
            if path and os.path.getsize(path) <= LIMIT:
                ok = upload(chat_id, path, info.get("title"), "video", info)
                if not ok:
                    tg_text(chat_id, "❌ التحميل خلص بس الرفع على تلجرام فشل.")
                return
            # too big or skipped by max_filesize: try next lower height
        else:
            last_err = last_err or "too large"
        if last_err and "larger than" not in last_err.lower() and "too large" not in last_err.lower():
            tg_text(chat_id, "❌ " + friendly_error(last_err))
            return
        # 2) audio fallback
        for f in os.listdir(tmp):
            if f != "cookies.txt":
                os.remove(os.path.join(tmp, f))
        try:
            info = run_ytdlp(url, os.path.join(tmp, "a.%(ext)s"), "ba[ext=m4a]/ba", cookies)
            path = newest_file(tmp, (".m4a", ".mp3", ".opus", ".webm", ".ogg", ".aac"))
            if path and os.path.getsize(path) <= LIMIT:
                tg_text(chat_id, "الفيديو أكبر من 50 ميجا فهبعتلك الصوت بس.")
                upload(chat_id, path, info.get("title"), "audio", info)
                return
        except Exception as e:
            last_err = str(e)
        tg_text(chat_id, "❌ الفيديو طويل جداً ومينفعش يتبعت على تلجرام (الحد 50 ميجا).")
    except Exception as e:
        print("process error", repr(e), flush=True)
        tg_text(chat_id, "❌ " + friendly_error(str(e)))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def worker():
    while True:
        job = jobs.get()
        try:
            maybe_update_ytdlp()
            process(job)
        except Exception as e:
            print("worker error", repr(e), flush=True)
        finally:
            jobs.task_done()


class H(BaseHTTPRequestHandler):
    def _send(self, code, body=b"ok"):
        self.send_response(code)
        self.send_header("content-type", "text/plain")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._send(200)

    def do_POST(self):
        if self.path != "/download":
            return self._send(404, b"nope")
        if not SECRET or self.headers.get("x-auth") != SECRET:
            return self._send(403, b"forbidden")
        try:
            n = int(self.headers.get("content-length", "0"))
            job = json.loads(self.rfile.read(n))
            url, chat_id = str(job["url"]), int(job["chat_id"])
            assert re.match(r"^https?://", url)
        except Exception:
            return self._send(400, b"bad request")
        if OWNER and str(chat_id) != str(OWNER):
            return self._send(403, b"not owner")
        jid = job.get("job_id")
        if jid in seen:
            return self._send(202, b"dup")
        if jid is not None:
            seen.add(jid)
        jobs.put({"url": url, "chat_id": chat_id})
        self._send(202, b"queued")

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    threading.Thread(target=worker, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()
