import { cairoParts, cairoToUtc } from "./time.js";

const AR_DIGITS = "٠١٢٣٤٥٦٧٨٩";
// Length-preserving (1:1) so match indexes map back to the original text.
export function normalize(s) {
  return s
    .replace(/[٠-٩]/g, (c) => String(AR_DIGITS.indexOf(c)))
    .replace(/[أإآ]/g, "ا")
    .replace(/ى/g, "ي")
    .replace(/ة/g, "ه")
    .toLowerCase();
}

const PM = ["مساء", "المغرب", "بالليل", "الليل", "ليلا", "العصر", "pm", "م"];
const AM = ["صباحا", "الصبح", "فجرا", "الفجر", "am", "ص"];
const PERIOD = "(مساء|المغرب|بالليل|الليل|ليلا|العصر|الظهر|صباحا|الصبح|فجرا|الفجر|pm|am|م|ص)";

// Returns { due, text, repeat } or { error }
export function parseReminder(input, nowMs = Date.now()) {
  const orig = input;
  const t = normalize(input);
  const cuts = [];
  const cut = (m, off = 0) => cuts.push([m.index + off, m.index + off + m[0].length]);
  const textOf = () => {
    let out = "";
    let pos = 0;
    for (const [a, b] of cuts.sort((x, y) => x[0] - y[0])) {
      if (a > pos) out += orig.slice(pos, a);
      pos = Math.max(pos, b);
    }
    out += orig.slice(pos);
    return out.replace(/\s+/g, " ").replace(/^[\s,،:.-]+|[\s,،:.-]+$/g, "").replace(/^(ان|اني|اللي|عشان|ل)\s+/, "").trim() || "تذكير";
  };

  const trig = t.match(/^\s*(\/remind\s*)?(فكرني|ذكرني|remind me)\s*/);
  if (trig) cut(trig);

  let repeat = null;
  const rp = t.match(/(كل يوم|يوميا)/);
  if (rp) { repeat = "daily"; cut(rp); }

  const rel = t.match(/بعد\s+(نص ساعه|نصف ساعه|ربع ساعه|ساعتين|دقيقتين|يومين|(\d+)\s*(دقيقه|دقايق|ساعه|ساعات|يوم|ايام)|(ساعه|دقيقه|يوم))/);
  if (rel) {
    let ms;
    const w = rel[1];
    if (/نص|نصف/.test(w)) ms = 30 * 60e3;
    else if (/ربع/.test(w)) ms = 15 * 60e3;
    else if (w === "ساعتين") ms = 2 * 3600e3;
    else if (w === "دقيقتين") ms = 2 * 60e3;
    else if (w === "يومين") ms = 2 * 86400e3;
    else {
      const n = rel[2] ? parseInt(rel[2], 10) : 1;
      const u = rel[3] || rel[4];
      if (/دقيق|دقايق/.test(u)) ms = n * 60e3;
      else if (/ساع/.test(u)) ms = n * 3600e3;
      else ms = n * 86400e3;
    }
    cut(rel);
    return { due: nowMs + ms, text: textOf(), repeat: ms < 86400e3 ? null : repeat };
  }

  let dayOffset = null;
  const dm = t.match(/(بعد بكره|بكره|غدا|النهارده|انهارده|اليوم)/);
  if (dm) {
    dayOffset = /بعد بكر/.test(dm[1]) ? 2 : /بكر|غدا/.test(dm[1]) ? 1 : 0;
    cut(dm);
  }

  const re = new RegExp(`(?:الساعه|ساعه|at)\\s*(\\d{1,2})(?::(\\d{2}))?\\s*${PERIOD}?|(\\d{1,2}):(\\d{2})\\s*${PERIOD}?`);
  const am = t.match(re);
  if (!am) {
    return { error: "مفهمتش الوقت. جرّب مثلاً: فكرني بعد ساعتين أذاكر، أو: فكرني بكرة الساعة 5 مساءً أكلم أحمد، أو: فكرني كل يوم الساعة 8 صباحاً أشرب مياه." };
  }
  cut(am);
  let h = parseInt(am[1] ?? am[4], 10);
  const mi = parseInt(am[2] ?? am[5] ?? "0", 10);
  const period = am[3] ?? am[6] ?? null;
  if (h > 23 || mi > 59) return { error: "الوقت غلط." };

  const now = cairoParts(nowMs);
  const cand = (hh, off) => cairoToUtc(now.y, now.mo, now.d + off, hh, mi);
  let due;
  if (period || h >= 13 || h === 0) {
    if (period && h <= 12) {
      if (PM.includes(period) && h < 12) h += 12;
      else if (period === "الظهر" && h < 6) h += 12;
      else if (AM.includes(period) && h === 12) h = 0;
    }
    if (dayOffset !== null) due = cand(h, dayOffset);
    else {
      due = cand(h, 0);
      if (due <= nowMs) due = cand(h, 1);
    }
  } else if (dayOffset !== null) {
    const hh = h === 12 ? 12 : h <= 6 ? h + 12 : h;
    due = cand(hh, dayOffset);
  } else {
    const options = [];
    for (const off of [0, 1]) for (const hh of h === 12 ? [0, 12] : [h, h + 12]) options.push(cand(hh, off));
    due = options.filter((x) => x > nowMs).sort((a, b) => a - b)[0];
  }
  return { due, text: textOf(), repeat };
}
