const TZ = "America/New_York";
const INTEREST_OPTIONS = [
  "free food", "AI", "machine learning", "coding", "startups", "career", "research", "finance",
  "music", "dance", "film", "art", "theater", "outdoors", "fitness", "sports", "gaming",
  "cultural", "volunteering", "sustainability", "politics", "wellness", "photography", "religion",
];
const SOURCE_LABELS = { localist: "Cornell events calendar", campusgroups: "CampusGroups", email: "a club email" };
const WHEN_TITLES = {
  "when:today": "Today", "when:tomorrow": "Tomorrow", "when:weekend": "This weekend",
  "days:7": "This week", "days:14": "The next two weeks", "days:30": "This month",
};

const $ = (sel) => document.querySelector(sel);
const state = {
  userId: null, user: null,
  when: "days:7",
  topics: new Set(),
};

async function api(path, opts = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...opts,
    body: opts.body ? JSON.stringify(opts.body) : undefined,
  });
  if (!res.ok) {
    let msg = res.statusText;
    try { msg = (await res.json()).detail || msg; } catch { /* not json */ }
    throw new Error(typeof msg === "string" ? msg : JSON.stringify(msg));
  }
  return res.json();
}

function toast(msg, action) {
  const t = $("#toast");
  $("#toast-msg").textContent = msg;
  const btn = $("#toast-action");
  btn.hidden = !action;
  if (action) {
    btn.textContent = action.label;
    btn.onclick = () => { t.hidden = true; action.run(); };
  }
  t.hidden = false;
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => { t.hidden = true; }, action ? 6000 : 3500);
}

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "class") node.className = v;
    else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
    else if (v !== false && v != null) node.setAttribute(k, v);
  }
  for (const c of children.flat()) if (c != null && c !== false) node.append(c);
  return node;
}

// replaceChildren() would print a null as the text "null"; skip the optional bits instead.
function fill(target, ...kids) {
  target.replaceChildren(...kids.flat().filter((k) => k != null && k !== false));
}

function icon(name) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  const use = document.createElementNS("http://www.w3.org/2000/svg", "use");
  use.setAttribute("href", `#i-${name}`);
  svg.setAttribute("aria-hidden", "true");
  svg.append(use);
  return svg;
}

const fmt = (iso, opts) => new Intl.DateTimeFormat("en-US", { timeZone: TZ, ...opts }).format(new Date(iso));
const hm = (iso) => fmt(iso, { hour: "numeric", minute: "2-digit" }).replace(":00", "");
const timeRange = (e) => e.all_day ? "All day" : `${hm(e.start)}–${hm(e.end)}`;
const dayKey = (iso) => fmt(iso, { year: "numeric", month: "2-digit", day: "2-digit" });
const plural = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;

function dayName(iso) {
  const key = dayKey(iso);
  if (key === dayKey(new Date().toISOString())) return "Today";
  if (key === dayKey(new Date(Date.now() + 864e5).toISOString())) return "Tomorrow";
  return fmt(iso, { weekday: "long" });
}

function startsSoon(e) {
  if (e.all_day) return null;
  const mins = Math.round((new Date(e.start) - Date.now()) / 6e4);
  if (mins <= 0 && new Date(e.end) > Date.now()) return "On now";
  if (mins > 0 && mins < 60) return `In ${mins} min`;
  if (mins >= 60 && mins < 180) return `In ${Math.round(mins / 60)} hr`;
  return null;
}

function listPhrase(items) {
  if (items.length <= 1) return items.join("");
  return `${items.slice(0, -1).join(", ")} and ${items[items.length - 1]}`;
}

/* ---------- why we picked it, in plain words ---------- */

function reasonText(e) {
  const rs = e.reasons || [];
  for (const r of rs) {
    const m = r.match(/^Close to your interest: (.+)$/);
    if (m) return `You said you're into ${m[1]}`;
    if (r === "From your mailing lists") return "From a club email you get";
    if (r.startsWith("You liked ") || r.startsWith("You usually ")) return r;
    if (r === "Similar to events you liked") return "Like other events you saved";
  }
  // A bare matching word is only worth showing when it's literally one of their interests;
  // "learning" from "machine learning" matching a language class would mislead.
  const mine = new Set((state.user?.interests || "").toLowerCase().split(",").map((s) => s.trim()).filter(Boolean));
  const words = rs.filter((r) => mine.has(r.toLowerCase()));
  if (words.length) return `Mentions ${listPhrase(words.slice(0, 2))}`;
  return rs.includes("Popular soon") ? "Popular this week" : null;
}

// "G25 Stimson Hall, 204 East Ave, G04 Stimson Hall, Ithaca, NY 14853, United States" -> "G25 Stimson Hall"
function shortPlace(loc) {
  if (!loc) return null;
  const parts = loc.split(",").map((s) => s.trim()).filter(Boolean)
    .filter((p) => !/^(ithaca|ny \d{5}|new york \d{5}|united states|usa)$/i.test(p) && !/^ny\s*\d{5}/i.test(p));
  return parts.slice(0, 2).join(", ").replace(/, \d+ [\w .]+ (Ave|St|Rd|Road|Street|Avenue|Dr|Drive|Way|Pl)\.?$/i, "");
}

// Reads as a phrase rather than a dotted list: "Uris Hall, hosted by Cornell AI Club".
function metaLine(e) {
  const place = shortPlace(e.location);
  if (place && e.organizer) return `${place}, hosted by ${e.organizer}`;
  if (e.organizer) return `Hosted by ${e.organizer}`;
  return place;
}

function clashText(e) {
  const c = (e.conflicts || [])[0];
  if (!c) return null;
  const what = c.summary === "your Google Calendar" ? "your calendar" : c.summary;
  return `Overlaps ${what} (${hm(c.start)}–${hm(c.end)})` + (e.conflicts.length > 1 ? ` and ${e.conflicts.length - 1} more` : "");
}

/* ---------- interests ---------- */

function renderPicks(container, selected) {
  container.replaceChildren(...INTEREST_OPTIONS.map((opt) => {
    const key = opt.toLowerCase();
    return el("button", {
      class: "pick", type: "button", "aria-pressed": String(selected.has(key)),
      onclick: (ev) => {
        selected.has(key) ? selected.delete(key) : selected.add(key);
        ev.currentTarget.setAttribute("aria-pressed", String(selected.has(key)));
      },
    }, opt);
  }));
}

function splitInterests(text) {
  const parts = (text || "").split(",").map((s) => s.trim()).filter(Boolean);
  const chips = new Set(), extra = [];
  const known = new Set(INTEREST_OPTIONS.map((o) => o.toLowerCase()));
  for (const p of parts) (known.has(p.toLowerCase()) ? chips.add(p.toLowerCase()) : extra.push(p));
  return { chips, extra: extra.join(", ") };
}
const joinInterests = (chips, extra) => [...chips, ...extra.split(",").map((s) => s.trim()).filter(Boolean)].join(", ");

/* ---------- feedback ---------- */

const FEEDBACK_TOAST = {
  interested: "Saved. You'll find it under My plans.",
  going: "Added to your plans.",
  attended: "Marked as went. Thanks, that helps.",
  dismissed: "Hidden. You'll see fewer like it.",
};

async function setFeedback(e, kind) {
  const previous = e.feedback;
  const next = previous === kind ? null : kind;
  if (next) await api(`/api/users/${state.userId}/feedback`, { method: "POST", body: { event_id: e.id, kind } });
  else await api(`/api/users/${state.userId}/feedback/${encodeURIComponent(e.id)}`, { method: "DELETE" });
  e.feedback = next;
  const undo = { label: "Undo", run: async () => {
    try {
      if (previous) await api(`/api/users/${state.userId}/feedback`, { method: "POST", body: { event_id: e.id, kind: previous } });
      else await api(`/api/users/${state.userId}/feedback/${encodeURIComponent(e.id)}`, { method: "DELETE" });
      e.feedback = previous;
      refreshCurrent();
    } catch (err) { toast(err.message); }
  } };
  toast(next ? FEEDBACK_TOAST[next] : "Removed from your plans.", next === "dismissed" || next === "going" || !next ? undo : null);
  updatePlansCount();
  return next;
}

/* ---------- event rows ---------- */

function eventRow(e, { variant = "agenda", onChange } = {}) {
  const pick = variant === "pick";
  const soon = startsSoon(e);
  const desc = (e.description || "").replace(/\s+/g, " ").trim();
  const why = reasonText(e);
  const clash = clashText(e);
  const meta = metaLine(e);

  const when = pick
    ? el("div", { class: "ev-when stack" },
        el("span", { class: "wd" }, dayName(e.start) === "Today" || dayName(e.start) === "Tomorrow"
          ? dayName(e.start) : fmt(e.start, { weekday: "short" })),
        el("span", { class: "d" }, fmt(e.start, { month: "short", day: "numeric" })),
        el("span", { class: "t" }, e.all_day ? "All day" : hm(e.start)),
        soon ? el("span", { class: "soon" }, soon) : null)
    : variant === "allday"
      ? el("div", { class: "ev-when" }, el("span", { class: "d" }, e.more_dates?.length ? "Ongoing" : fmt(e.start, { month: "short", day: "numeric" })),
          e.more_dates?.length ? `until ${fmt(e.more_dates[e.more_dates.length - 1], { month: "short", day: "numeric" })}` : fmt(e.start, { weekday: "short" }))
      : el("div", { class: "ev-when" }, el("span", { class: "d" }, e.all_day ? "All day" : hm(e.start)),
          soon ? el("span", { class: "soon" }, soon) : null);

  const saveBtn = el("button", {
    class: "icon-btn" + (e.feedback === "interested" ? " saved" : ""), type: "button",
    "aria-pressed": String(e.feedback === "interested"),
    "aria-label": e.feedback === "interested" ? `Unsave ${e.title}` : `Save ${e.title}`,
    title: e.feedback === "interested" ? "Saved" : "Save for later",
    onclick: async (ev) => {
      ev.stopPropagation();
      const btn = ev.currentTarget;
      try {
        await setFeedback(e, "interested");
        btn.classList.toggle("saved", e.feedback === "interested");
        btn.setAttribute("aria-pressed", String(e.feedback === "interested"));
        onChange?.(e, "interested", row);
      } catch (err) { toast(err.message); }
    },
  }, icon("bookmark"));

  const hideBtn = el("button", {
    class: "icon-btn hide-btn", type: "button", "aria-label": `Hide ${e.title}`, title: "Not for me",
    onclick: async (ev) => {
      ev.stopPropagation();
      try { await setFeedback(e, "dismissed"); onChange?.(e, "dismissed", row); } catch (err) { toast(err.message); }
    },
  }, icon("x"));

  const row = el("article", {
    class: `ev ${pick ? "ev-pick" : ""}`, tabindex: "0",
    "aria-label": `${e.title}, ${fmt(e.start, { weekday: "long", month: "long", day: "numeric" })}`,
    onclick: () => openDetail(e, { onChange }),
    onkeydown: (ev) => { if (ev.key === "Enter" && ev.target === row) openDetail(e, { onChange }); },
  },
    when,
    el("div", { class: "ev-main" },
      el("h3", { class: "ev-title" }, e.title),
      meta ? el("div", { class: "ev-meta" }, meta) : null,
      pick && desc ? el("p", { class: "ev-desc" }, desc) : null,
      el("div", { class: "ev-notes" },
        e.feedback === "going" ? el("span", { class: "free" }, "You're going") : null,
        e.is_free ? el("span", { class: "free" }, "Free") : null,
        why ? el("span", { class: "why" }, why) : null,
        clash ? el("span", { class: "clash" }, clash) : null,
        e.more_dates?.length && variant !== "allday" ? el("span", { class: "muted" }, `+${plural(e.more_dates.length, "more date")}`) : null),
    ),
    el("div", { class: "ev-side" },
      pick && e.image_url ? el("img", { class: "thumb", src: e.image_url, alt: "", loading: "lazy", onerror: (ev) => ev.target.remove() }) : null,
      state.userId ? el("div", { class: "ev-buttons" }, onChange ? hideBtn : null, saveBtn) : null),
  );
  return row;
}

function emptyState(title, body, button) {
  return el("div", { class: "empty" }, el("strong", {}, title), body, button || null);
}

function skeletons(n = 5) {
  return Array.from({ length: n }, () => el("div", { class: "ev skeleton" },
    el("div", {}, el("div", { class: "bar", style: "width:70%" })),
    el("div", {}, el("div", { class: "bar", style: "width:65%;height:16px" }), el("div", { class: "bar", style: "width:40%" })),
    el("div", {})));
}

const dayAnchor = (iso) => `day-${dayKey(iso).replace(/\//g, "-")}`;

// Planner layout: each day's date sits in a left gutter beside that day's events.
function agenda(events, opts = {}) {
  const groups = new Map();
  for (const e of [...events].sort((a, b) => a.start.localeCompare(b.start))) {
    const key = dayKey(e.start);
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(e);
  }
  return [...groups.values()].map((day) => {
    const first = day[0].start;
    const name = dayName(first);
    return el("section", { class: "day", id: dayAnchor(first) },
      el("h3", { class: "day-gutter" },
        el("span", { class: "dname" }, name),
        el("span", { class: "dnum" }, fmt(first, { day: "numeric" })),
        el("span", { class: "dmon" }, name === "Today" || name === "Tomorrow"
          ? `${fmt(first, { weekday: "short" })}, ${fmt(first, { month: "short" })}` : fmt(first, { month: "short" })),
        // one-line form for narrow screens
        el("span", { class: "dfull" }, (name === "Today" || name === "Tomorrow" ? `${name}, ` : "")
          + fmt(first, { weekday: "long", month: "short", day: "numeric" }))),
      el("div", { class: "day-events" }, day.map((e) => eventRow(e, opts))));
  });
}

/* ---------- your week ---------- */

const STRIP_FROM = 8 * 60, STRIP_TO = 24 * 60;   // 8 AM to midnight, campus time
const campusMinutes = (iso) => {
  const [h, m] = fmt(iso, { hour: "2-digit", minute: "2-digit", hourCycle: "h23" }).split(":").map(Number);
  return h * 60 + m;
};

// Where a span sits on one day's 8 AM–midnight column, as top/height percentages.
function placeOnDay(startIso, endIso, key) {
  if (dayKey(startIso) !== key) return null;
  const s = Math.max(campusMinutes(startIso), STRIP_FROM);
  const e = Math.min(dayKey(endIso) === key ? campusMinutes(endIso) : STRIP_TO, STRIP_TO);
  if (e <= s) return null;
  const span = STRIP_TO - STRIP_FROM;
  return { top: ((s - STRIP_FROM) / span) * 100, height: Math.max(((e - s) / span) * 100, 2.5) };
}

function renderWeek(events, busy, pickIds) {
  const box = $("#week");
  const days = Array.from({ length: 7 }, (_, i) => new Date(Date.now() + i * 864e5).toISOString());
  const timed = events.filter((e) => !e.all_day);
  const cols = days.map((iso) => {
    const key = dayKey(iso);
    const dayEvents = timed.filter((e) => dayKey(e.start) === key);
    const dayBusy = busy.map((b) => ({ b, pos: placeOnDay(b.start, b.end, key) })).filter((x) => x.pos);
    const busyHours = Math.round(dayBusy.reduce((h, { b }) => h + (new Date(b.end) - new Date(b.start)) / 36e5, 0));
    const name = dayName(iso);
    return el("button", {
      class: "week-day" + (name === "Today" ? " is-today" : ""), type: "button",
      "aria-label": `${name} ${fmt(iso, { month: "long", day: "numeric" })}: ${plural(dayEvents.length, "event")} for you`
        + (busy.length ? `, about ${plural(busyHours, "hour")} busy` : ""),
      onclick: () => {
        const target = document.getElementById(dayAnchor(iso));
        if (target) target.scrollIntoView({ behavior: "smooth", block: "start" });
        else toast(dayEvents.length ? "That day's events are in Top picks." : `Nothing picked for ${name === "Today" || name === "Tomorrow" ? name.toLowerCase() : name} yet.`);
      },
    },
      el("span", { class: "wd" }, name === "Today" ? "Today" : fmt(iso, { weekday: "short" })),
      el("span", { class: "dn" }, fmt(iso, { day: "numeric" })),
      el("span", { class: "track", "aria-hidden": "true" },
        dayBusy.map(({ b, pos }) => el("i", { class: "busy", style: `top:${pos.top}%;height:${pos.height}%`,
          title: `${b.source === "google" ? "Busy" : b.summary}, ${hm(b.start)}–${hm(b.end)}` })),
        dayEvents.map((e) => {
          const pos = placeOnDay(e.start, e.end, key);
          return pos ? el("i", { class: "ev-mark" + (pickIds.has(e.id) ? " pick" : "") + (e.conflicts?.length ? " clashing" : ""),
            style: `top:${pos.top}%;height:${pos.height}%`, title: `${e.title}, ${hm(e.start)}` }) : null;
        })),
      el("span", { class: "cnt" }, dayEvents.length ? String(dayEvents.length) : "–"));
  });
  box.replaceChildren(
    el("div", { class: "week-grid" }, cols),
    el("p", { class: "week-key" },
      el("span", { class: "key-item" }, el("i", { class: "key-pick" }), "Top picks"),
      el("span", { class: "key-item" }, el("i", { class: "key-ev" }), "Other events for you"),
      busy.length ? el("span", { class: "key-item" }, el("i", { class: "key-busy" }), "Busy on your calendar")
        : el("a", { href: "#", onclick: (ev) => { ev.preventDefault(); showTab("settings"); } }, "Connect your calendar to see when you're free"),
      el("em", { class: "span-note" }, "Each day runs 8 AM to midnight")));
}

function renderAgenda(container, events, empty, opts = {}) {
  container.replaceChildren(...(events.length ? agenda(events, opts) : [empty]));
}

/* ---------- detail ---------- */

const mapsUrl = (loc) => `https://www.google.com/maps/search/?api=1&query=${encodeURIComponent(`${loc}, Ithaca, NY`)}`;
const shareUrl = (e) => `${location.origin}/?event=${encodeURIComponent(e.id)}`;

async function shareEvent(e) {
  const url = shareUrl(e);
  const text = `${e.title} · ${fmt(e.start, { weekday: "short", month: "short", day: "numeric" })}, ${timeRange(e)}`;
  if (navigator.share) {
    try { await navigator.share({ title: e.title, text, url }); return; } catch (err) { if (err.name === "AbortError") return; }
  }
  try { await navigator.clipboard.writeText(url); toast("Link copied."); } catch { toast(url); }
}

function openDetail(e, opts = {}) {
  const dlg = $("#detail");
  const desc = (e.description || "").trim();
  const signedIn = !!state.userId;
  const allDates = [e.start, ...(e.more_dates || [])];
  const why = reasonText(e);
  const clash = clashText(e);
  const past = new Date(e.start) < Date.now();

  const act = (kind, label, onLabel, primary) => el("button", {
    class: "btn" + (e.feedback === kind ? " on" : primary ? " primary" : ""), type: "button",
    "aria-pressed": String(e.feedback === kind),
    onclick: async () => {
      try {
        await setFeedback(e, kind);
        dlg.dataset.dirty = "1";
        openDetail(e, opts);
        opts.onChange?.(e, kind, null);
      } catch (err) { toast(err.message); }
    },
  }, e.feedback === kind ? icon("check") : null, e.feedback === kind ? onLabel : label);

  fill($("#detail-body"),
    e.image_url ? el("img", { class: "detail-hero", src: e.image_url, alt: "", onerror: (ev) => ev.target.remove() }) : null,
    el("div", { class: "detail-inner" },
      el("div", { class: "detail-top" },
        el("h2", { id: "detail-title" }, e.title),
        el("button", { class: "icon-btn", type: "button", "aria-label": "Close", onclick: () => dlg.close() }, icon("x"))),
      el("dl", { class: "facts" },
        el("dt", {}, "When"),
        el("dd", {}, `${fmt(e.start, { weekday: "long", month: "long", day: "numeric" })}, ${timeRange(e)}`,
          allDates.length > 1 ? el("div", { class: "also" }, "Also " + allDates.slice(1, 6).map((d) =>
            fmt(d, { weekday: "short", month: "short", day: "numeric" })).join(", ") + (allDates.length > 6 ? "…" : "")) : null),
        e.location ? el("dt", {}, "Where") : null,
        e.location ? el("dd", {}, e.location, " · ", el("a", { href: mapsUrl(e.location), target: "_blank", rel: "noopener" }, "map")) : null,
        e.organizer ? el("dt", {}, "Host") : null,
        e.organizer ? el("dd", {}, e.organizer) : null),
      el("div", { class: "detail-notes" },
        e.is_free ? el("span", { class: "free" }, "Free") : null,
        why ? el("span", { class: "why" }, why) : null,
        clash ? el("span", { class: "clash" }, clash) : null),
      desc ? el("div", { class: "detail-desc" }, desc) : null,
      signedIn ? el("div", { class: "detail-actions" },
        past ? act("attended", "I went", "You went", true) : act("going", "I'm going", "You're going", true),
        act("interested", "Save for later", "Saved"),
        act("dismissed", "Not for me", "Hidden")) : null,
      el("div", { class: "detail-links" },
        el("a", { href: e.google_calendar_url, target: "_blank", rel: "noopener" }, "Add to Google Calendar"),
        el("a", { href: e.ics_url }, "Download .ics"),
        e.url ? el("a", { href: e.url, target: "_blank", rel: "noopener" }, "Event page") : null,
        el("button", { class: "link-btn", type: "button", onclick: () => shareEvent(e) }, "Share"),
        el("span", { class: "muted" }, `Listed on ${SOURCE_LABELS[e.source] || e.source}`)),
    ),
  );
  if (!dlg.open) dlg.showModal();
}

$("#detail").addEventListener("click", (ev) => { if (ev.target === ev.currentTarget) ev.currentTarget.close(); });
$("#detail").addEventListener("close", () => {
  if (new URLSearchParams(location.search).has("event")) history.replaceState(null, "", "/");
  if ($("#detail").dataset.dirty) { delete $("#detail").dataset.dirty; refreshCurrent(); }
});

async function openSharedEvent(id) {
  try { openDetail(await api(`/api/events/${encodeURIComponent(id)}`)); }
  catch { toast("That event isn't available any more."); history.replaceState(null, "", "/"); }
}

/* ---------- feed ---------- */

async function loadTopicFilter() {
  const topics = (await api("/api/topics")).filter((t) => t.count > 0).sort((a, b) => a.topic.localeCompare(b.topic));
  $("#topic-filter").replaceChildren(...topics.map((t) => el("label", { class: "check" },
    el("input", { type: "checkbox", value: t.topic, ...(state.topics.has(t.topic) ? { checked: "" } : {}),
      onchange: (ev) => {
        ev.target.checked ? state.topics.add(t.topic) : state.topics.delete(t.topic);
        filtersChanged();
      } }),
    t.topic, el("span", { class: "n" }, String(t.count)))));
}

function feedQuery() {
  const [kind, value] = state.when.split(":");
  const p = new URLSearchParams({ limit: "45" });
  p.set(kind === "when" ? "when" : "days", value);
  if ($("#free-only").checked) p.set("free", "true");
  for (const t of state.topics) p.append("topics", t);
  return p.toString();
}

function activeFilterCount() {
  return state.topics.size + ($("#free-only").checked ? 1 : 0) + ($("#hide-conflicts").checked ? 1 : 0);
}

function filtersChanged() {
  const n = activeFilterCount();
  $("#filter-count").hidden = !n;
  $("#filter-count").textContent = String(n);
  loadFeed();
}

function interestSummary() {
  const parts = (state.user?.interests || "").split(",").map((s) => s.trim()).filter(Boolean);
  if (!parts.length) return null;
  return listPhrase(parts.length > 3 ? [...parts.slice(0, 3), "more"] : parts);
}

function feedLede(count) {
  const first = (state.user?.name || "").split(" ")[0];
  const about = interestSummary();
  const lede = $("#feed-lede");
  lede.replaceChildren(
    count ? `${plural(count, "event")} worth a look${first ? `, ${first}` : ""}. ` : "",
    about ? `Ranked for ${about}. ` : "Tell us what you're into and this gets much better. ",
    el("a", { href: "#", onclick: (ev) => { ev.preventDefault(); showTab("settings"); } }, about ? "Change" : "Add interests"));
}

let feedSeq = 0;
async function loadFeed() {
  const feed = $("#feed");
  const seq = ++feedSeq;
  $("#feed-title").textContent = WHEN_TITLES[state.when];
  feed.replaceChildren(...skeletons());
  try {
    let recs = await api(`/api/users/${state.userId}/recommendations?${feedQuery()}`);
    if (seq !== feedSeq) return;   // a newer filter change already started
    if ($("#hide-conflicts").checked) recs = recs.filter((e) => !e.conflicts.length);
    feedLede(recs.length);
    if (!recs.length) {
      loadWeek(recs, new Set(), seq);
      const filtered = activeFilterCount() > 0;
      feed.replaceChildren(emptyState("Nothing here yet",
        filtered ? "Try clearing a filter or looking further ahead." : "Try looking further ahead.",
        filtered ? el("button", { class: "btn", type: "button", onclick: clearFilters }, "Clear filters") : null));
      return;
    }
    const onChange = (e, kind, row) => { if (kind === "dismissed" || kind === "going") removeRow(row); };
    const nPicks = recs.length > 8 ? 5 : Math.min(3, recs.length);
    const picks = recs.slice(0, nPicks);
    loadWeek(recs, new Set(picks.map((e) => e.id)), seq);
    const rest = recs.slice(nPicks);
    // Exhibits and other all-day items run for weeks; listing them every day would bury the timed events.
    const timed = rest.filter((e) => !e.all_day);
    const allDay = rest.filter((e) => e.all_day);
    fill(feed,
      el("h2", { class: "section-title" }, "Top picks", el("span", { class: "aside" }, "Best match first")),
      el("div", { class: "picks" }, picks.map((e) => eventRow(e, { variant: "pick", onChange }))),
      timed.length ? el("h2", { class: "section-title" }, "Also worth a look", el("span", { class: "aside" }, "Day by day")) : null,
      ...(timed.length ? agenda(timed, { onChange }) : []),
      allDay.length ? el("h2", { class: "section-title" }, "Exhibits and all-day events", el("span", { class: "aside" }, "Drop in any time")) : null,
      allDay.length ? el("div", { class: "allday" }, allDay.map((e) => eventRow(e, { variant: "allday", onChange }))) : null,
    );
  } catch (err) { if (seq === feedSeq) feed.replaceChildren(emptyState("Couldn't load your events", err.message)); }
}

// The week strip always covers the next 7 days, whatever window the list below shows.
async function loadWeek(recs, pickIds, seq) {
  try {
    const weekRecs = state.when === "days:7" ? recs
      : await api(`/api/users/${state.userId}/recommendations?${feedQuery().replace(/(^|&)(when|days)=[^&]*/g, "")}&days=7`);
    const busy = await api(`/api/users/${state.userId}/busy?days=7`);
    if (seq === feedSeq) renderWeek(weekRecs, busy, pickIds);
  } catch { $("#week").replaceChildren(); }
}

function removeRow(row) {
  if ($("#detail").open) { $("#detail").dataset.dirty = "1"; return; }
  if (!row) return;
  row.classList.add("leaving");
  setTimeout(() => row.remove(), 200);
}

function clearFilters() {
  state.topics.clear();
  $("#free-only").checked = false;
  $("#hide-conflicts").checked = false;
  document.querySelectorAll("#topic-filter input").forEach((c) => { c.checked = false; });
  filtersChanged();
}

/* ---------- plans ---------- */

async function loadPlans() {
  $("#plans-ics").textContent = state.user.plans_feed_url;
  const [plans, saved] = await Promise.all([
    api(`/api/users/${state.userId}/plans`), api(`/api/users/${state.userId}/saved`)]);
  const clashes = plans.filter((e) => e.conflicts.length).length;
  $("#plans-summary").textContent = plans.length || saved.length
    ? `${plural(plans.length, "event")} you're going to, ${saved.length} saved for later.` + (clashes ? ` ${plural(clashes, "plan")} overlap${clashes === 1 ? "s" : ""} something else.` : "")
    : "Events you're going to and ones you've saved show up here.";
  const reload = () => loadPlans();
  renderAgenda($("#plans"), plans, emptyState("Nothing planned yet", "Open an event and choose “I'm going”."), { onChange: reload });
  renderAgenda($("#saved"), saved, emptyState("Nothing saved", "Tap the bookmark on anything you might go to."), { onChange: reload });
  setPlansCount(plans.length);
}

function setPlansCount(n) {
  const badge = $("#plans-count");
  badge.hidden = !n;
  badge.textContent = String(n);
}
async function updatePlansCount() {
  try { setPlansCount((await api(`/api/users/${state.userId}/plans`)).length); } catch { /* ignore */ }
}

/* ---------- search ---------- */

let searchTimer;
async function runSearch() {
  const q = $("#q").value.trim();
  const box = $("#results");
  if (!q) { box.replaceChildren(emptyState("Search everything", "Titles, clubs, places and descriptions for the next 30 days.")); return; }
  const results = await api(`/api/events?days=30&limit=60&q=${encodeURIComponent(q)}`);
  renderAgenda(box, results, emptyState("No matches", `Nothing in the next 30 days matches “${q}”.`));
}

/* ---------- profile ---------- */

function loadSettings() {
  const { chips, extra } = splitInterests(state.user.interests);
  state.settingsChips = chips;
  renderPicks($("#set-chips"), chips);
  $("#set-interests").value = extra;
  $("#cal-url").value = state.user.calendar_url || "";
  const cal = $("#cal-status");
  cal.textContent = state.user.busy_blocks ? `Link connected: ${plural(state.user.busy_blocks, "busy time")} imported.` : "";
  cal.classList.toggle("ok", !!state.user.busy_blocks);
  if (state.user.busy_blocks) $("#ical-details").open = true;
  renderGoogleCalendar();
  renderInboxSetup();
  loadEmailLog();
  $("#set-email").value = state.user.email || "";
  $("#set-digest").checked = !!state.user.digest_enabled;
  $("#account-email").textContent = `Signed in as ${state.user.email}`;
  $("#digest-preview").href = `/api/users/${state.userId}/digest`;
  $("#digest-status").textContent = state.digestConfigured === false
    ? "This server can't send email yet, but you can preview it." : "";
  $("#theme").value = document.documentElement.dataset.theme || "auto";
}

function renderGoogleCalendar() {
  const box = $("#google-cal");
  const g = state.user.google;
  if (!state.googleConfigured && !g) {
    box.replaceChildren(el("p", { class: "note" }, "Google Calendar sign-in isn't set up on this server yet. Use an iCal link below."));
    $("#ical-details").open = true;
    return;
  }
  if (!g) {
    box.replaceChildren(
      el("a", { class: "btn primary", href: "/api/google/connect" }, icon("cal"), "Connect Google Calendar"),
      el("p", { class: "note" }, "We only see when you're busy, not what your events are or who's in them."));
    return;
  }
  const synced = g.last_synced_at ? fmt(g.last_synced_at, { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" }) : "never";
  const syncBtn = el("button", { class: "btn small", type: "button", onclick: async () => {
    syncBtn.disabled = true;
    syncBtn.textContent = "Syncing…";
    try {
      const r = await api("/api/google/sync", { method: "POST" });
      toast(`Synced ${plural(r.busy_blocks, "busy time")} from Google Calendar.`);
      await refreshUser();
      loadSettings();
    } catch (err) { toast(err.message); syncBtn.disabled = false; syncBtn.textContent = "Sync now"; }
  } }, "Sync now");
  box.replaceChildren(el("div", { class: "connected" + (g.last_error ? " err" : "") },
    el("span", { class: "dot" }),
    el("div", { class: "grow" },
      g.last_error ? "Google Calendar needs attention" : "Google Calendar connected",
      el("span", { class: "sub" }, g.last_error || `${plural(g.busy_blocks, "busy time")} · last synced ${synced}`)),
    syncBtn,
    el("button", { class: "link-btn danger", type: "button", onclick: async () => {
      await api("/api/google", { method: "DELETE" });
      toast("Google Calendar disconnected.");
      await refreshUser();
      loadSettings();
    } }, "Disconnect")));
}

// Back from Google's consent screen: /?google=connected|cancelled|error&message=...
async function handleGoogleReturn() {
  const q = new URLSearchParams(location.search);
  const result = q.get("google");
  if (!result) return;
  history.replaceState(null, "", "/");
  await state.statusReady;
  const msg = q.get("message") || "";
  toast(result === "connected" ? `Google Calendar connected. ${msg} busy times imported.`
    : result === "cancelled" ? "Google Calendar wasn't connected." : `Couldn't connect Google Calendar: ${msg}`);
  showTab("settings");
}

function renderInboxSetup() {
  const addr = state.user.inbox_address;
  fill($("#inbox-setup"), addr
    ? el("div", {},
        el("div", {}, "Forward to ", el("code", { class: "addr" }, addr)),
        el("ol", { class: "steps" },
          el("li", {}, "In Gmail, search for a club's emails, e.g. from:*@list.cornell.edu"),
          el("li", {}, "Open the filter menu, choose Create filter, then Forward to the address above."),
          el("li", {}, "New announcements land in your feed by themselves.")))
    : null);
}

async function loadEmailLog() {
  const rows = await api(`/api/users/${state.userId}/emails`);
  const label = (r) => r.status === "ok" ? plural(r.events, "event")
    : r.status === "no_events" ? "no events found" : r.status === "error" ? "couldn't read" : r.status;
  $("#email-log").replaceChildren(...rows.map((r) => el("div", { class: "item", title: r.error || "" },
    el("span", { class: "subj" }, r.subject || "(no subject)"),
    el("span", { class: `st ${r.status}` }, label(r)))));
}

/* ---------- navigation ---------- */

const PANELS = { feed: loadFeed, plans: loadPlans, search: runSearch, settings: loadSettings };
function showTab(name) {
  state.tab = name;
  document.querySelectorAll(".nav-link").forEach((t) => t.setAttribute("aria-current", t.dataset.tab === name ? "page" : "false"));
  document.querySelectorAll("[data-panel]").forEach((p) => { p.hidden = p.dataset.panel !== name; });
  PANELS[name]();
  window.scrollTo({ top: 0 });
}
const refreshCurrent = () => state.tab && PANELS[state.tab]();

async function loadStatus() {
  try {
    const s = await api("/api/status");
    state.digestConfigured = s.digest_email_configured;
    state.googleConfigured = s.google_calendar_configured;
    const total = Object.values(s.upcoming_events).reduce((a, b) => a + b, 0);
    const last = s.last_runs.map((r) => r.ran_at).sort().pop();
    const updated = last ? fmt(last, { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" }) : "never";
    $("#status").textContent = total ? `${total.toLocaleString()} upcoming events. Last updated ${updated}.` : "No events loaded yet.";
    $("#data-note").textContent = total ? `${total.toLocaleString()} events · updated ${updated}` : "";
    const stat = $("#hero-stat");
    stat.hidden = !total;
    stat.textContent = `Right now: ${total.toLocaleString()} upcoming events from the Cornell events calendar and CampusGroups.`;
  } catch { $("#status").textContent = ""; }
}

async function refreshUser() {
  state.user = await api(`/api/users/${state.userId}`);
}

function applyTheme(t) {
  if (t === "auto") delete document.documentElement.dataset.theme; else document.documentElement.dataset.theme = t;
  try { t === "auto" ? localStorage.removeItem("campusrec-theme") : localStorage.setItem("campusrec-theme", t); } catch { /* private mode */ }
}
$("#theme").addEventListener("change", (ev) => applyTheme(ev.target.value));

/* ---------- start ---------- */

async function start() {
  state.statusReady = loadStatus();
  try { state.user = await api("/api/auth/me"); } catch { state.user = null; }
  state.userId = state.user ? state.user.id : null;
  const sharedEvent = new URLSearchParams(location.search).get("event");
  if (state.userId) { openApp(); handleGoogleReturn(); if (sharedEvent) openSharedEvent(sharedEvent); return; }
  if (sharedEvent) openSharedEvent(sharedEvent);

  const selected = new Set();
  renderPicks($("#ob-chips"), selected);
  showAuth("onboarding");
  $("#ob-form").onsubmit = async (ev) => {
    ev.preventDefault();
    try {
      state.user = await api("/api/auth/signup", { method: "POST", body: {
        email: $("#ob-email").value, password: $("#ob-password").value,
        name: $("#ob-name").value.trim(), interests: joinInterests(selected, $("#ob-extra").value),
      } });
      state.userId = state.user.id;
      showAuth(null);
      openApp();
    } catch (err) { toast(err.message); }
  };
  $("#login-form").onsubmit = async (ev) => {
    ev.preventDefault();
    try {
      state.user = await api("/api/auth/login", { method: "POST", body: {
        email: $("#login-email").value, password: $("#login-password").value,
      } });
      state.userId = state.user.id;
      showAuth(null);
      openApp();
    } catch (err) { toast(err.message); }
  };
  $("#show-login").onclick = (ev) => { ev.preventDefault(); showAuth("login"); };
  $("#show-signup").onclick = (ev) => { ev.preventDefault(); showAuth("onboarding"); };
  $("#show-forgot").onclick = (ev) => { ev.preventDefault(); showAuth("forgot"); };
  $("#forgot-back").onclick = (ev) => { ev.preventDefault(); showAuth("login"); };
  $("#forgot-form").onsubmit = async (ev) => {
    ev.preventDefault();
    try {
      const r = await api("/api/auth/forgot", { method: "POST", body: { email: $("#forgot-email").value } });
      $("#forgot-status").textContent = r.message;
    } catch (err) { $("#forgot-status").textContent = err.message; }
  };

  // Arrived from a reset email: /?reset=<token>
  const resetToken = new URLSearchParams(location.search).get("reset");
  if (resetToken) {
    showAuth("reset");
    $("#reset-form").onsubmit = async (ev) => {
      ev.preventDefault();
      try {
        state.user = await api("/api/auth/reset", { method: "POST", body: { token: resetToken, new: $("#reset-password").value } });
        state.userId = state.user.id;
        history.replaceState(null, "", "/");
        showAuth(null);
        toast("Password updated. You're signed in.");
        openApp();
      } catch (err) { toast(err.message); }
    };
  }
}

function showAuth(which) {
  $("#auth").hidden = !which;
  for (const id of ["onboarding", "login", "forgot", "reset"]) $(`#${id}`).hidden = which !== id;
}

function openApp() {
  $("#app").hidden = false;
  $("#nav").hidden = false;
  $("#top-search").hidden = false;
  loadTopicFilter();
  updatePlansCount();
  showTab("feed");
}

document.querySelectorAll(".nav-link").forEach((t) => t.addEventListener("click", () => showTab(t.dataset.tab)));

$("#when").addEventListener("change", (ev) => { state.when = ev.target.value; loadFeed(); });
$("#filters-btn").addEventListener("click", (ev) => {
  const open = $("#filters").hidden;
  $("#filters").hidden = !open;
  ev.currentTarget.setAttribute("aria-expanded", String(open));
});
$("#free-only").addEventListener("change", filtersChanged);
$("#hide-conflicts").addEventListener("change", filtersChanged);
$("#clear-filters").addEventListener("click", clearFilters);

$("#q").addEventListener("input", () => { clearTimeout(searchTimer); searchTimer = setTimeout(runSearch, 250); });
// The search box in the top bar hands off to the Search page.
$("#top-q").addEventListener("input", (ev) => {
  $("#q").value = ev.target.value;
  if (state.tab !== "search") showTab("search");
  clearTimeout(searchTimer);
  searchTimer = setTimeout(runSearch, 250);
});

// "/" jumps to search, like most sites.
document.addEventListener("keydown", (ev) => {
  if (ev.key !== "/" || !state.userId || ev.metaKey || ev.ctrlKey) return;
  if (/^(INPUT|TEXTAREA|SELECT)$/.test(document.activeElement?.tagName) || $("#detail").open) return;
  ev.preventDefault();
  if (state.tab !== "search") showTab("search");
  $("#q").focus();
});

$("#copy-ics").addEventListener("click", async () => {
  try { await navigator.clipboard.writeText($("#plans-ics").textContent); toast("Calendar link copied."); }
  catch { toast("Couldn't copy. Select the link and copy it instead."); }
});

$("#refresh").addEventListener("click", async (ev) => {
  const btn = ev.currentTarget;
  btn.disabled = true;
  btn.textContent = "Refreshing… about a minute";
  try {
    const r = await api("/api/ingest", { method: "POST" });
    const errs = Object.entries(r).filter(([, v]) => v && v.error).map(([k]) => k);
    toast(errs.length ? `Some sources failed: ${errs.join(", ")}` : "Events updated.");
    loadStatus();
    if (state.userId) loadTopicFilter();
  } catch (err) { toast(err.message); }
  btn.disabled = false;
  btn.textContent = "Refresh events now";
});

$("#save-interests").addEventListener("click", async () => {
  try {
    state.user = await api(`/api/users/${state.userId}`, {
      method: "PATCH", body: { interests: joinInterests(state.settingsChips, $("#set-interests").value) },
    });
    toast("Interests saved. Your feed is updated.");
  } catch (err) { toast(err.message); }
});

async function connectCalendar(body) {
  $("#cal-status").textContent = "Importing…";
  try {
    const r = await api(`/api/users/${state.userId}/calendar`, { method: "POST", body });
    await refreshUser();
    loadSettings();
    toast(`Imported ${plural(r.busy_blocks, "busy time")}.`);
  } catch (err) { $("#cal-status").textContent = err.message; }
}
$("#cal-connect").addEventListener("click", () => {
  const url = $("#cal-url").value.trim();
  if (url) connectCalendar({ url });
});
$("#cal-file").addEventListener("change", async (ev) => {
  const file = ev.target.files[0];
  if (file) connectCalendar({ ics_text: await file.text() });
  ev.target.value = "";
});
$("#cal-disconnect").addEventListener("click", async () => {
  await api(`/api/users/${state.userId}/calendar`, { method: "DELETE" });
  await refreshUser();
  loadSettings();
});
$("#save-digest").addEventListener("click", async () => {
  try {
    state.user = await api(`/api/users/${state.userId}`, {
      method: "PATCH", body: { email: $("#set-email").value, digest_enabled: $("#set-digest").checked },
    });
    toast(state.user.digest_enabled ? "You'll get an email each Sunday." : "Saved.");
  } catch (err) { toast(err.message); }
});

$("#email-submit").addEventListener("click", async (ev) => {
  const raw = $("#email-raw").value.trim();
  if (!raw) return;
  const btn = ev.currentTarget;
  btn.disabled = true;
  btn.textContent = "Reading the email…";
  try {
    const r = await api(`/api/users/${state.userId}/emails`, { method: "POST", body: { raw } });
    if (r.status === "ok") {
      toast(`Added ${plural(r.events.length, "event")}: ${r.events.map((e) => e.title).join(", ")}`);
      $("#email-raw").value = "";
    } else if (r.status === "duplicate") toast("You've already added that email.");
    else if (r.status === "no_events") toast("Couldn't find an upcoming event in that email.");
    else toast(`Couldn't read it: ${r.error}`);
    loadEmailLog();
  } catch (err) { toast(err.message); }
  btn.disabled = false;
  btn.textContent = "Find events in this email";
});

$("#signout").addEventListener("click", async () => {
  await api("/api/auth/logout", { method: "POST" });
  location.reload();
});

$("#delete-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  if (!confirm("Delete your CampusRec account and everything in it? This can't be undone.")) return;
  try {
    await api("/api/auth/delete", { method: "POST", body: { password: $("#delete-password").value } });
    location.href = "/";
  } catch (err) { toast(err.message); }
});

$("#password-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  try {
    await api("/api/auth/password", { method: "POST", body: { current: $("#pw-current").value, new: $("#pw-new").value } });
    $("#pw-current").value = $("#pw-new").value = "";
    toast("Password changed. Other devices were signed out.");
  } catch (err) { toast(err.message); }
});

start();
