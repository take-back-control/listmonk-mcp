const state = { data: null, open: null };
const num = (n) => new Intl.NumberFormat(host.locale, { maximumFractionDigits: 1 }).format(n);
const plural = (n, one) => `${num(n)} ${one}${n === 1 ? "" : "s"}`;
const day = (text, options = { day: "numeric", month: "short", year: "numeric" }) => {
  const date = new Date(text || NaN);
  return isNaN(date) || date.getFullYear() < 1971 ? "" : new Intl.DateTimeFormat(host.locale, { timeZone: host.timeZone, ...options }).format(date);
};
const minute = (text) => day(text, { weekday: "short", day: "numeric", month: "short", hour: "numeric", minute: "2-digit" });
const words = { draft: "Draft", scheduled: "Scheduled", running: "Sending", paused: "Paused", finished: "Sent", cancelled: "Cancelled" };
// Only for bounces: one person can open and click many times.
const share = (n, sent) => (sent > 0 ? ` (${num((n / sent) * 100)} %)` : "");
function campaign(c, i, only) {
  const open = only || state.open === i, sent = c.sent || 0, goal = c.to_send || 0, busy = c.status === "running" || c.status === "paused";
  const when = c.status === "scheduled" ? minute(c.send_at) && `Goes out ${minute(c.send_at)}` : c.started_at ? `Started ${minute(c.started_at)}` : c.created_at && `Created ${day(c.created_at)}`;
  const facts = [["Subject", c.name && c.subject], ["From", c.from_email], ["Lists", (c.lists || []).join(", ")], ["Tags", (c.tags || []).join(", ")], ["Type", c.type === "optin" && "Opt-in"], ["ID", c.id]].filter(([, v]) => v);
  return h("article", { class: "c", style: only && { border: "0" } }, h(only ? "div" : "button", only ? {} : { "data-key": i, "aria-expanded": String(open), onclick: () => { state.open = open ? null : i; draw(i); } },
      h("span", {}, h("strong", {}, c.name || c.subject || `Campaign ${c.id}`), h("small", {}, [when, busy && c.rate > 0 && `${num(c.rate)} per minute`, !busy && sent > 0 && plural(sent, "recipient")].filter(Boolean).join(" · "))),
      h("span", { class: "st " + (Object.hasOwn(words, c.status) ? c.status : "") }, h("i", {}), words[c.status] || c.status || ""),
      busy && goal > 0 && [h("span", { class: "bar", role: "progressbar", "aria-label": "Sent", "aria-valuemin": 0, "aria-valuemax": goal, "aria-valuenow": sent }, h("b", { style: { width: Math.min(100, (sent / goal) * 100) + "%" } })), h("small", {}, `${num(sent)} of ${num(goal)} sent`)]),
    open && h("div", { class: "more" }, sent > 0 && c.views != null && h("div", { class: "nums" }, [["Opens", c.views], ["Clicks", c.clicks], ["Bounces", c.bounces]].filter(([, v]) => v != null).map(([k, v]) => h("span", {}, h("b", {}, num(v)), h("small", {}, k + (k === "Bounces" ? share(v, sent) : ""))))),
      h("dl", {}, facts.map(([k, v]) => [h("dt", {}, k), h("dd", {}, String(v))]))));
}
/** Totals per day as columns; days without a value stay empty. */
function columns(rows, name) {
  const days = new Map();
  for (const r of rows) { const key = String(r.timestamp || "").slice(0, 10); if (/^\d{4}-\d\d-\d\d$/.test(key)) days.set(key, (days.get(key) || 0) + (Number(r.count) || 0)); }
  const keys = [...days.keys()].sort();
  if (!keys.length) return h("p", { class: "note" }, "Nothing was counted in this period.");
  const at = (key) => Date.parse(key + "T12:00:00Z") / 86400000, first = at(keys[0]), n = Math.round(at(keys[keys.length - 1]) - first) + 1, best = Math.max(...days.values(), 1);
  const W = Math.max(280, Math.min(1000, document.documentElement.clientWidth - 32)), H = 190, T = 24, B = 26, step = W / n, wide = Math.max(1, Math.min(44, step - (step > 4 ? 2 : 0)));
  const label = (key) => day(key + "T12:00:00Z", { day: "numeric", month: "short", timeZone: "UTC" });
  return h("figure", {}, h("svg:svg", { viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": `${name} per day, ${label(keys[0])} to ${label(keys[keys.length - 1])}, highest ${num(best)}` },
    h("svg:line", { class: "axis", x1: 0, x2: W, y1: H - B, y2: H - B }),
    keys.map((key) => { const v = days.get(key), tall = (v / best) * (H - T - B), x = (at(key) - first + 0.5) * step; return [h("svg:rect", { class: "col", x: x - wide / 2, y: H - B - tall, width: wide, height: tall, rx: Math.min(3, wide / 3) }, h("svg:title", {}, `${label(key)}: ${num(v)}`)), (step > 34 || v === best) && h("svg:text", { x: step > 34 ? x : Math.min(W - 16, Math.max(16, x)), y: H - B - tall - 6, "text-anchor": "middle" }, num(v))]; }),
    n === 1 ? h("svg:text", { x: W / 2, y: H - 6, "text-anchor": "middle" }, label(keys[0])) : [h("svg:text", { x: 0, y: H - 6 }, label(keys[0])), h("svg:text", { x: W, y: H - 6, "text-anchor": "end" }, label(keys[keys.length - 1]))]));
}
function analytics(d) {
  const rows = d.analytics || [], total = rows.reduce((sum, r) => sum + (Number(r.count) || 0), 0), name = { views: "Opens", clicks: "Clicks", bounces: "Bounces", links: "Clicked links" }[d.type] || "";
  const best = Math.max(1, ...rows.map((r) => Number(r.count) || 0));
  return [h("header", { class: "top" }, h("div", {}, h("h1", {}, name), h("span", { class: "muted" }, `${num(total)} in total`))),
    d.type !== "links" ? columns(rows, name) : rows.length ? rows.slice(0, 50).map((r) => { const url = webLink(r.url); return h("div", { class: "link" }, url && host.canOpenLinks ? h("button", { onclick: () => openLink(url) }, String(r.url)) : h("span", {}, String(r.url)), h("b", {}, num(Number(r.count) || 0)), h("span", { class: "bar" }, h("b", { style: { width: ((Number(r.count) || 0) / best) * 100 + "%" } }))); }) : h("p", { class: "note" }, "No link was clicked in this period."),
    d.type === "links" && rows.length > 50 && h("p", { class: "muted" }, `The first 50 of ${num(rows.length)} links.`)];
}
function draw(focus) {
  const d = state.data;
  if (!d) return;
  if (d.analytics) show(...analytics(d).flat().filter(Boolean));
  else if (d.campaign) show(campaign(d.campaign, 0, true));
  else if (!d.campaigns?.length) show(h("p", { class: "note" }, d.running ? "No campaign is being sent right now." : "There are no campaigns here."));
  else show(h("header", { class: "top" }, h("div", {}, h("h1", {}, d.running ? "Being sent" : "Campaigns"), h("span", { class: "muted" }, d.total > d.campaigns.length ? `${d.campaigns.length} of ${num(d.total)}` : plural(d.campaigns.length, "campaign")))), ...d.campaigns.map((c, i) => campaign(c, i)));
  focusOn(focus?.toString());
}
let width = 0;
addEventListener("resize", () => { if (width !== innerWidth) { width = innerWidth; if (state.data?.analytics) draw(); } });
/** Replaces the one in kit.js, which expects structured data: here the text is for reading and the data is in _meta. */
function resultData(answer) {
  const text = (answer?.content || []).find((c) => c.type === "text")?.text;
  if (answer?.isError) throw new Error(text || "The server could not answer this request.");
  return { result: text };
}
start({ name: "campaigns", result: (data, answer) => {
  state.data = answer?._meta?.["listmonk-mcp/view"];
  state.data ? draw() : show(h("p", { class: "note", style: { "white-space": "pre-line" } }, String(data.result ?? "There is nothing to show for this answer.")));
}, redraw: () => draw() });
