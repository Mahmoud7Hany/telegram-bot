import { parseReminder } from "./parse.js";
import { nextDaily, showCairo } from "./time.js";

const URL_RE = /https?:\/\/[^\s]+/i;

async function tg(env, method, body) {
  try {
    const r = await fetch(`https://api.telegram.org/bot${env.BOT_TOKEN}/${method}`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(body),
    });
    return await r.json();
  } catch (e) {
    return { ok: false, description: String(e) };
  }
}
const send = (env, chat_id, text, extra = {}) => tg(env, "sendMessage", { chat_id, text, ...extra });
const kb = (rows) => ({ reply_markup: { inline_keyboard: rows } });

async function getKv(env, k, d = null) {
  const r = await env.DB.prepare("SELECT v FROM kv WHERE k=?").bind(k).first();
  return r ? r.v : d;
}
const setKv = (env, k, v) => env.DB.prepare("INSERT INTO kv(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v").bind(k, v).run();
const setState = (env, chat, state, data = "") =>
  env.DB.prepare("INSERT INTO state(chat_id,state,data) VALUES(?,?,?) ON CONFLICT(chat_id) DO UPDATE SET state=excluded.state, data=excluded.data").bind(chat, state, data).run();
const getState = (env, chat) => env.DB.prepare("SELECT state,data FROM state WHERE chat_id=?").bind(chat).first();
const clearState = (env, chat) => env.DB.prepare("DELETE FROM state WHERE chat_id=?").bind(chat).run();

// ---------- menus ----------
async function ownerMenu(env, chat) {
  return send(env, chat, "أهلاً يا حوده 👋\nاختار:", kb([
    [{ text: "🛠 أدواتي", callback_data: "tools" }, { text: "💼 شغلي", callback_data: "work" }],
  ]));
}
async function toolsMenu(env, chat) {
  return send(env, chat, "🛠 أدواتي\n\n⬇️ تحميل فيديو: ابعتلي أي لينك (يوتيوب، تيك توك، فيسبوك، تويتر...) وأنا أنزّله وأبعتهولك.\n⏰ تذكير: اكتب مثلاً «فكرني بعد ساعتين أذاكر» أو «فكرني بكرة الساعة 5 مساءً أكلم أحمد» أو «فكرني كل يوم الساعة 8 صباحاً أشرب مياه».", kb([
    [{ text: "⏰ تذكيراتي", callback_data: "rem_list" }, { text: "➕ تذكير جديد", callback_data: "rem_new" }],
    [{ text: "⬅️ رجوع", callback_data: "menu" }],
  ]));
}
async function servicesLines(env) {
  const v = await getKv(env, "services", "");
  return v.split("\n").map((x) => x.trim()).filter(Boolean);
}
async function workMenu(env, chat) {
  const lines = await servicesLines(env);
  const portfolio = await getKv(env, "portfolio", "");
  const intro = await getKv(env, "intro", "أهلاً بيك 👋 دي خدماتي:");
  if (!lines.length) {
    return send(env, chat, "الخدمات هتتضاف قريب. ابعتلي رسالة بتفاصيل اللي محتاجه وهوصلها لصاحب الشغل.", kb([[{ text: "✉️ ابعت طلب", callback_data: "svc:-1" }]]));
  }
  const rows = lines.map((l, i) => [{ text: l.slice(0, 60), callback_data: `svc:${i}` }]);
  if (portfolio) rows.push([{ text: "🖼 معرض الأعمال", url: portfolio }]);
  rows.push([{ text: "✉️ طلب تاني / سؤال", callback_data: "svc:-1" }]);
  return send(env, chat, `${intro}\n\n` + lines.map((l) => "• " + l).join("\n") + "\n\nاختار الخدمة اللي عايزها:", kb(rows));
}

// ---------- reminders ----------
async function addReminder(env, chat, text) {
  const r = parseReminder(text);
  if (r.error) return send(env, chat, r.error);
  await env.DB.prepare("INSERT INTO reminders(chat_id,text,due_at,repeat) VALUES(?,?,?,?)").bind(chat, r.text, r.due, r.repeat).run();
  return send(env, chat, `تمام ✅\n⏰ ${showCairo(r.due)} (بتوقيت مصر)${r.repeat ? " - كل يوم" : ""}\n📝 ${r.text}`);
}
async function listReminders(env, chat) {
  const { results } = await env.DB.prepare("SELECT id,text,due_at,repeat FROM reminders WHERE chat_id=? AND done=0 ORDER BY due_at LIMIT 30").bind(chat).all();
  if (!results.length) return send(env, chat, "مفيش تذكيرات حالياً.", kb([[{ text: "➕ تذكير جديد", callback_data: "rem_new" }]]));
  const rows = results.map((r) => [{ text: `🗑 ${showCairo(r.due_at)} ${r.text}`.slice(0, 60), callback_data: `rem_del:${r.id}` }]);
  return send(env, chat, "تذكيراتك (اضغط على واحد عشان تمسحه):", kb(rows));
}

// ---------- downloads ----------
async function claimJob(env, id, now, staleMs) {
  const r = await env.DB.prepare(
    "UPDATE jobs SET status='sending', claimed_at=?, attempts=attempts+1 WHERE id=? AND (status='pending' OR (status='sending' AND claimed_at<?))"
  ).bind(now, id, now - staleMs).run();
  return r.meta.changes === 1;
}
async function callDownloader(env, job, timeoutMs) {
  try {
    const r = await fetch(`${env.DL_URL}/download`, {
      method: "POST",
      headers: { "content-type": "application/json", "x-auth": env.DL_SECRET },
      body: JSON.stringify({ job_id: job.id, url: job.url, chat_id: job.chat_id }),
      signal: AbortSignal.timeout(timeoutMs),
    });
    return r.status === 202 || r.status === 200;
  } catch {
    return false;
  }
}
async function tryDispatch(env, id, timeoutMs, staleMs) {
  const job = await env.DB.prepare("SELECT * FROM jobs WHERE id=?").bind(id).first();
  if (!job) return;
  const now = Date.now();
  if (!(await claimJob(env, id, now, staleMs))) return;
  const ok = await callDownloader(env, job, timeoutMs);
  if (ok) await env.DB.prepare("UPDATE jobs SET status='sent' WHERE id=?").bind(id).run();
  else await env.DB.prepare("UPDATE jobs SET status='pending' WHERE id=? AND status='sending'").bind(id).run();
}
async function startDownload(env, ctx, chat, url) {
  const ins = await env.DB.prepare("INSERT INTO jobs(chat_id,url,created_at) VALUES(?,?,?)").bind(chat, url, Date.now()).run();
  await send(env, chat, "⏳ جاري التحميل... (لو أول مرة بعد فترة ممكن ياخد دقيقة أو اتنين)");
  ctx.waitUntil(tryDispatch(env, ins.meta.last_row_id, 25000, 0));
}
async function pumpJobs(env) {
  const now = Date.now();
  const { results } = await env.DB.prepare("SELECT id,chat_id,attempts FROM jobs WHERE status IN ('pending','sending') AND created_at>? LIMIT 5").bind(now - 15 * 60e3).all();
  for (const j of results) {
    if (j.attempts >= 6) {
      await env.DB.prepare("UPDATE jobs SET status='failed' WHERE id=?").bind(j.id).run();
      await send(env, j.chat_id, "❌ خدمة التحميل مش بترد دلوقتي. جرّب تبعت اللينك تاني بعد شوية.");
      continue;
    }
    await tryDispatch(env, j.id, 110000, 100000);
  }
  await env.DB.prepare("DELETE FROM jobs WHERE created_at<?").bind(now - 3 * 86400e3).run();
}

// ---------- reminder cron ----------
async function pumpReminders(env) {
  const now = Date.now();
  const { results } = await env.DB.prepare("SELECT * FROM reminders WHERE done=0 AND due_at<=? ORDER BY due_at LIMIT 40").bind(now).all();
  for (const r of results) {
    const res = await send(env, r.chat_id, `⏰ تذكير:\n${r.text}`);
    if (!res.ok && res.error_code !== 403 && res.error_code !== 400) continue; // retry next minute on transient errors
    if (r.repeat === "daily") {
      let n = nextDaily(r.due_at);
      while (n <= now) n = nextDaily(n);
      await env.DB.prepare("UPDATE reminders SET due_at=? WHERE id=?").bind(n, r.id).run();
    } else await env.DB.prepare("UPDATE reminders SET done=1 WHERE id=?").bind(r.id).run();
  }
  await env.DB.prepare("DELETE FROM reminders WHERE done=1 AND due_at<?").bind(now - 30 * 86400e3).run();
}

// ---------- update handling ----------
function userLabel(u) {
  return [u.first_name, u.last_name].filter(Boolean).join(" ") + (u.username ? ` (@${u.username})` : "") + ` [id ${u.id}]`;
}

async function handleOwnerText(env, ctx, chat, text, msg) {
  const st = await getState(env, chat);
  if (text.startsWith("/start") || text.startsWith("/menu")) { await clearState(env, chat); return ownerMenu(env, chat); }
  if (text.startsWith("/setservices")) {
    const body = text.replace(/^\/setservices(@\w+)?/, "").trim();
    if (!body) return send(env, chat, "ابعت: /setservices ثم الخدمات سطر سطر مع السعر، مثال:\n/setservices\nبوت تلجرام - من 10$\nتصميم - من 5$");
    await setKv(env, "services", body);
    return send(env, chat, "اتحفظت ✅ العميل هيشوفها في «شغلي».");
  }
  if (text.startsWith("/setportfolio")) {
    const body = text.replace(/^\/setportfolio(@\w+)?/, "").trim();
    await setKv(env, "portfolio", body);
    return send(env, chat, body ? "اتحفظ لينك المعرض ✅" : "اتمسح لينك المعرض.");
  }
  if (text.startsWith("/setintro")) {
    await setKv(env, "intro", text.replace(/^\/setintro(@\w+)?/, "").trim() || "أهلاً بيك 👋 دي خدماتي:");
    return send(env, chat, "اتحفظت ✅");
  }
  if (text.startsWith("/reminders")) return listReminders(env, chat);
  if (text.startsWith("/id")) return send(env, chat, String(chat));
  const url = text.match(URL_RE);
  if (url) { await clearState(env, chat); return startDownload(env, ctx, chat, url[0]); }
  if (st && st.state === "rem_new") { await clearState(env, chat); return addReminder(env, chat, text); }
  if (/(فكرني|ذكرني|remind)/i.test(text)) return addReminder(env, chat, text);
  return ownerMenu(env, chat);
}

async function handleClientText(env, chat, text, msg) {
  const st = await getState(env, chat);
  if (text.startsWith("/start")) return workMenu(env, chat);
  if (st && st.state === "order") {
    const owner = parseInt(await getKv(env, "owner_id", "0"), 10);
    await clearState(env, chat);
    if (owner) {
      await send(env, owner, `📩 طلب جديد\nمن: ${userLabel(msg.from)}\nالخدمة: ${st.data || "غير محددة"}\n\n${text}`, kb(msg.from.username ? [[{ text: "رد على العميل", url: `https://t.me/${msg.from.username}` }]] : [[{ text: "فتح الشات", url: `tg://user?id=${msg.from.id}` }]]));
    }
    return send(env, chat, "وصلني طلبك ✅ هيتم الرد عليك قريباً.");
  }
  return workMenu(env, chat);
}

async function handleCallback(env, ctx, cq) {
  const chat = cq.message?.chat?.id ?? cq.from.id;
  const data = cq.data || "";
  await tg(env, "answerCallbackQuery", { callback_query_id: cq.id });
  const owner = parseInt(await getKv(env, "owner_id", "0"), 10);
  const isOwner = owner && cq.from.id === owner;
  if (data.startsWith("svc:")) {
    const i = parseInt(data.slice(4), 10);
    const lines = await servicesLines(env);
    const name = i >= 0 && lines[i] ? lines[i] : "";
    await setState(env, chat, "order", name);
    return send(env, chat, (name ? `اخترت: ${name}\n` : "") + "ابعتلي تفاصيل طلبك في رسالة واحدة وهوصلها.");
  }
  if (!isOwner) return;
  if (data === "menu") return ownerMenu(env, chat);
  if (data === "tools") return toolsMenu(env, chat);
  if (data === "work") return workMenu(env, chat);
  if (data === "rem_list") return listReminders(env, chat);
  if (data === "rem_new") { await setState(env, chat, "rem_new"); return send(env, chat, "اكتب التذكير وميعاده، مثلاً:\nفكرني بكرة الساعة 5 مساءً أكلم أحمد"); }
  if (data.startsWith("rem_del:")) {
    await env.DB.prepare("UPDATE reminders SET done=1 WHERE id=? AND chat_id=?").bind(parseInt(data.slice(8), 10), chat).run();
    await send(env, chat, "اتمسح 🗑");
    return listReminders(env, chat);
  }
}

async function handleUpdate(env, ctx, u) {
  if (u.callback_query) return handleCallback(env, ctx, u.callback_query);
  const msg = u.message;
  if (!msg || !msg.from || msg.chat.type !== "private") return;
  const text = (msg.text || "").trim();
  const chat = msg.chat.id;
  let owner = parseInt(await getKv(env, "owner_id", "0"), 10);
  // The first person to send /start after deployment becomes the owner (claim-once).
  if (!owner && text.startsWith("/start")) {
    await setKv(env, "owner_id", String(msg.from.id));
    owner = msg.from.id;
    await send(env, chat, `تم ربط البوت بحسابك ✅ (id ${owner})`);
  }
  if (owner && msg.from.id === owner) return handleOwnerText(env, ctx, chat, text, msg);
  if (!text) return send(env, chat, "ابعت رسالة نصية من فضلك.");
  return handleClientText(env, chat, text, msg);
}

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    if (request.method === "POST" && url.pathname === "/tg") {
      if (request.headers.get("x-telegram-bot-api-secret-token") !== env.WEBHOOK_SECRET) return new Response("forbidden", { status: 403 });
      let update;
      try { update = await request.json(); } catch { return new Response("bad", { status: 400 }); }
      ctx.waitUntil(handleUpdate(env, ctx, update).catch((e) => console.log("err", String(e))));
      return new Response("ok");
    }
    return new Response("ok");
  },
  async scheduled(event, env, ctx) {
    ctx.waitUntil(Promise.all([pumpReminders(env), pumpJobs(env)]));
  },
};
