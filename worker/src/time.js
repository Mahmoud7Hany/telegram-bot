// Egypt time helpers (Africa/Cairo, handles DST via Intl).
const fmt = new Intl.DateTimeFormat("en-GB", {
  timeZone: "Africa/Cairo", hourCycle: "h23",
  year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit",
});
export function cairoParts(ms) {
  const p = Object.fromEntries(fmt.formatToParts(new Date(ms)).map((x) => [x.type, x.value]));
  return { y: +p.year, mo: +p.month, d: +p.day, h: +p.hour, mi: +p.minute };
}
export function cairoToUtc(y, mo, d, h, mi) {
  const want = Date.UTC(y, mo - 1, d, h, mi);
  let guess = want;
  for (let i = 0; i < 3; i++) {
    const p = cairoParts(guess);
    guess += want - Date.UTC(p.y, p.mo - 1, p.d, p.h, p.mi);
  }
  return guess;
}
export function nextDaily(dueMs) {
  const p = cairoParts(dueMs);
  return cairoToUtc(p.y, p.mo, p.d + 1, p.h, p.mi);
}
export function showCairo(ms) {
  const p = cairoParts(ms);
  const h12 = p.h % 12 === 0 ? 12 : p.h % 12;
  const ap = p.h < 12 ? "ص" : "م";
  const pad = (n) => String(n).padStart(2, "0");
  return `${p.y}-${pad(p.mo)}-${pad(p.d)} ${h12}:${pad(p.mi)} ${ap}`;
}
