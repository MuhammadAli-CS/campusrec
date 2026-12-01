const TZ = "America/New_York";
const INTEREST_OPTIONS = [
  "free food", "AI", "machine learning", "coding", "startups", "career", "research", "finance",
  "music", "dance", "film", "art", "theater", "outdoors", "fitness", "sports", "gaming",
  "cultural", "volunteering", "sustainability", "politics", "wellness", "photography", "religion",
];

const SOURCE_LABELS = { localist: "Cornell calendar", campusgroups: "CampusGroups", email: "Club email" };

const $ = (sel) => document.querySelector(sel);
const state = {
  userId: null, user: null,
  topicFilter: new Set(),
  when: { days: 7 },     // {days: N} or {when: "today" | "tomorrow" | "weekend"}
  sort: "best",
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

function icon(name) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  const use = document.createElementNS("http://www.w3.org/2000/svg", "use");
  use.setAttribute("href", `#i-${name}`);
  svg.setAttribute("aria-hidden", "true");
  svg.append(use);
  return svg;
}

const fmt = (iso, opts) => new Intl.DateTimeFormat("en-US", { timeZone: TZ, ...opts }).format(new Date(iso));
const hm = (iso) => fmt(iso, { hour: "numeric", minute: "2-digit" });
const timeRange = (e) => e.all_day ? "All day" : `${hm(e.start)} – ${hm(e.end)}`;
const dayKey = (iso) => fmt(iso, { year: "numeric", month: "2-digit", day: "2-digit" });

function dayLabel(iso) {
  const today = dayKey(new Date().toISOString());
  const tomorrow = dayKey(new Date(Date.now() + 864e5).toISOString());
  const key = dayKey(iso);
  if (key === today) return "Today";
  if (key === tomorrow) return "Tomorrow";
  return fmt(iso, { weekday: "long" });
}

function relativeStart(e) {
  const mins = Math.round((new Date(e.start) - Date.now()) / 6e4);
  if (e.all_day) return null;
  if (mins <= 0 && new Date(e.end) > Date.now()) return "Happening now";
  if (mins > 0 && mins < 60) return `Starts in ${mins} min`;
  if (mins >= 60 && mins < 6 * 60) return `In ${Math.round(mins / 60)} hr`;
  return null;
}

/* ---------- interests ---------- */

function renderChips(container, selected) {
  container.replaceChildren(...INTEREST_OPTIONS.map((opt) => {
    const on = selected.has(opt.toLowerCase());
    return el("button", {
      class: "chip" + (on ? " on" : ""), type: "button", "aria-pressed": String(on),
      onclick: (ev) => {
        const key = opt.toLowerCase();
        selected.has(key) ? selected.delete(key) : selected.add(key);
        ev.currentTarget.classList.toggle("on");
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
  interested: "Saved for later. Your feed will learn from this.",
  going: "Added to your plans.",
  attended: "Marked as went. Thanks, that helps a lot.",
  dismissed: "Got it, fewer like this.",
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
  toast(next ? FEEDBACK_TOAST[next] : "Removed.", next === "dismissed" || next === "going" || !next ? undo : null);
  updatePlansCount();
  return next;
}

/* ---------- event cards ---------- */

function actionButtons(e, { onChange, compact = false } = {}) {
  const act = (kind, iconName, label) => el("button", {
    type: "button",
    class: e.feedback === kind ? `sel-${kind}` : "",
    "aria-pressed": String(e.feedback === kind),
    title: label,
    onclick: async (ev) => {
      ev.stopPropagation();
      const card = ev.currentTarget.closest(".event");   // currentTarget is gone after the await
      try {
        await setFeedback(e, kind);
        onChange?.(e, kind, card);
      } catch (err) { toast(err.message); }
    },
  }, icon(iconName), el("span", { class: "label-text" }, label));

  const past = new Date(e.start) < Date.now();
  return el("div", { class: "actions" },
    act("interested", "star", e.feedback === "interested" ? "Saved" : "Save"),
    act("going", "check", "Going"),
    past ? act("attended", "check", "Went") : null,
    act("dismissed", "x", "Not for me"),
    el("span", { class: "spacer" }),
    compact ? null : el("a", { class: "cal-link", href: e.google_calendar_url, target: "_blank", rel: "noopener",
      title: "Add to Google Calendar", onclick: (ev) => ev.stopPropagation() }, icon("cal"), el("span", { class: "label-text" }, "Google Cal")),
    compact ? null : el("a", { class: "cal-link", href: e.ics_url, title: "Download .ics for Apple or Outlook",
      onclick: (ev) => ev.stopPropagation() }, ".ics"),
  );
}

function clashNote(e) {
  if (!(e.conflicts || []).length) return null;
  return el("div", { class: "clash" }, icon("clock"),
    "Clashes with " + e.conflicts.slice(0, 2).map((c) => `${c.summary} (${hm(c.start)}–${hm(c.end)})`).join(", ")
      + (e.conflicts.length > 2 ? ` and ${e.conflicts.length - 2} more` : ""));
}

function eventCard(e, opts = {}) {
  const more = e.more_dates?.length ? `+${e.more_dates.length} more date${e.more_dates.length > 1 ? "s" : ""}` : null;
  const desc = (e.description || "").replace(/\s+/g, " ").trim();
  const isToday = dayKey(e.start) === dayKey(new Date().toISOString());
  const soon = relativeStart(e);

  const card = el("article", {
    class: "event" + (e.conflicts?.length ? " conflict" : ""), tabindex: "0",
    "aria-label": `${e.title}, ${fmt(e.start, { weekday: "long", month: "long", day: "numeric" })}`,
    onclick: () => openDetail(e, opts),
    onkeydown: (ev) => { if (ev.key === "Enter" && ev.target === card) openDetail(e, opts); },
  },
    el("div", { class: "date" + (isToday ? " today" : "") },
      el("div", { class: "mon" }, fmt(e.start, { month: "short" })),
      el("div", { class: "day" }, fmt(e.start, { day: "numeric" })),
      el("div", { class: "dow" }, fmt(e.start, { weekday: "short" })),
    ),
    el("div", { class: "body" },
      el("span", { class: "title" }, e.title),
      el("div", { class: "meta" },
        el("span", {}, icon("clock"), soon ? `${soon} · ${timeRange(e)}` : timeRange(e)),
        e.location ? el("span", {}, icon("pin"), el("span", { class: "loc" }, e.location)) : null,
        e.organizer ? el("span", {}, icon("users"), e.organizer) : null,
      ),
      desc && el("p", { class: "desc" }, desc),
      el("div", { class: "tags" },
        e.is_free ? el("span", { class: "tag free" }, "Free") : null,
        (e.reasons || []).slice(0, 3).map((r) => el("span", { class: "tag why", title: "Why we picked this" }, icon("sparkle"), r)),
        (e.topics || []).slice(0, 2).map((c) => el("span", { class: "tag" }, c)),
        more ? el("span", { class: "tag" }, more) : null,
        el("span", { class: "tag src" }, SOURCE_LABELS[e.source] || e.source),
      ),
      clashNote(e),
      actionButtons(e, opts),
    ),
    e.image_url ? el("img", { class: "thumb", src: e.image_url, alt: "", loading: "lazy", onerror: (ev) => ev.target.remove() }) : null,
  );
  return card;
}

function emptyState(title, body, button) {
  return el("div", { class: "empty" }, el("strong", {}, title), body, button || null);
}

function skeletons(n = 4) {
  return Array.from({ length: n }, () => el("div", { class: "event skeleton" },
    el("div", { class: "date" }),
    el("div", {}, el("div", { class: "bar", style: "width:60%;height:16px" }), el("div", { class: "bar", style: "width:40%" }),
      el("div", { class: "bar", style: "width:85%" }), el("div", { class: "bar", style: "width:30%;margin:0" }))));
}

function renderList(container, events, empty, opts = {}) {
  if (!events.length) { container.replaceChildren(empty); return; }
  if (!opts.byDay) { container.replaceChildren(...events.map((e) => eventCard(e, opts))); return; }
  const nodes = [];
  let last = null;
  for (const e of events) {
    const key = dayKey(e.start);
    if (key !== last) {
      nodes.push(el("div", { class: "day-head" }, dayLabel(e.start),
        el("span", { class: "sub" }, fmt(e.start, { month: "long", day: "numeric" }))));
      last = key;
    }
    nodes.push(eventCard(e, opts));
  }
  container.replaceChildren(...nodes);
}

/* ---------- detail view ---------- */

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
  dlg.dataset.eventId = e.id;

  $("#detail-body").replaceChildren(
    e.image_url ? el("img", { class: "detail-hero", src: e.image_url, alt: "", onerror: (ev) => ev.target.remove() }) : null,
    el("div", { class: "detail-inner" },
      el("div", { class: "detail-top" },
        el("h2", { id: "detail-title" }, e.title),
        el("button", { class: "icon-btn detail-close", type: "button", "aria-label": "Close", onclick: () => dlg.close() }, icon("x"))),
      el("div", { class: "facts" },
        el("div", {}, icon("cal"), el("div", {},
          fmt(e.start, { weekday: "long", month: "long", day: "numeric" }), ` · ${timeRange(e)}`,
          allDates.length > 1 ? el("div", { class: "more" }, "Also on " + allDates.slice(1, 6).map((d) =>
            fmt(d, { weekday: "short", month: "short", day: "numeric" })).join(", ") + (allDates.length > 6 ? "…" : "")) : null)),
        e.location ? el("div", {}, icon("pin"), el("div", {}, e.location, " · ",
          el("a", { href: mapsUrl(e.location), target: "_blank", rel: "noopener" }, "Map"))) : null,
        e.organizer ? el("div", {}, icon("users"), el("div", {}, e.organizer)) : null,
      ),
      el("div", { class: "tags" },
        e.is_free ? el("span", { class: "tag free" }, "Free") : null,
        (e.reasons || []).map((r) => el("span", { class: "tag why" }, icon("sparkle"), r)),
        (e.topics || []).map((c) => el("span", { class: "tag" }, c)),
        el("span", { class: "tag src" }, SOURCE_LABELS[e.source] || e.source)),
      clashNote(e),
      desc ? el("div", { class: "detail-desc" }, desc) : null,
      signedIn ? actionButtons(e, { compact: true, onChange: (ev, kind) => {
        openDetail(e, opts);   // redraw buttons
        opts.onChange?.(ev, kind);
      } }) : null,
      el("div", { class: "actions" },
        e.url ? el("a", { class: "cal-link", href: e.url, target: "_blank", rel: "noopener" }, icon("link"), "Event page") : null,
        el("a", { class: "cal-link", href: e.google_calendar_url, target: "_blank", rel: "noopener" }, icon("cal"), "Google Cal"),
        el("a", { class: "cal-link", href: e.ics_url }, ".ics"),
        el("span", { class: "spacer" }),
        el("button", { type: "button", onclick: () => shareEvent(e) }, icon("share"), "Share")),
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

/* ---------- panels ---------- */

async function loadTopicFilter() {
  const topics = (await api("/api/topics")).filter((t) => t.count > 0).sort((a, b) => b.count - a.count);
  $("#topic-filter").replaceChildren(...topics.map((t) => el("button", {
    class: "chip" + (state.topicFilter.has(t.topic) ? " on" : ""), type: "button",
    onclick: (ev) => {
      state.topicFilter.has(t.topic) ? state.topicFilter.delete(t.topic) : state.topicFilter.add(t.topic);
      ev.currentTarget.classList.toggle("on");
      loadFeed();
    },
  }, t.topic, el("span", { class: "n" }, String(t.count)))));
}

function feedQuery() {
  const p = new URLSearchParams({ limit: state.when.when ? "60" : "40" });
  if (state.when.when) p.set("when", state.when.when); else p.set("days", String(state.when.days));
  if ($("#free-only").checked) p.set("free", "true");
  for (const t of state.topicFilter) p.append("topics", t);
  return p.toString();
}

function whenLabel() {
  const w = state.when.when;
  return w === "today" ? "today" : w === "tomorrow" ? "tomorrow" : w === "weekend" ? "this weekend" : `in the next ${state.when.days} days`;
}

let feedSeq = 0;
async function loadFeed() {
  const feed = $("#feed");
  const seq = ++feedSeq;
  feed.replaceChildren(...skeletons());
  try {
    let recs = await api(`/api/users/${state.userId}/recommendations?${feedQuery()}`);
    if (seq !== feedSeq) return;   // a newer filter change already started
    if ($("#hide-conflicts").checked) recs = recs.filter((e) => !e.conflicts.length);
    if (state.sort === "soonest") recs = [...recs].sort((a, b) => a.start.localeCompare(b.start));
    $("#feed-summary").textContent = recs.length
      ? `${recs.length} pick${recs.length === 1 ? "" : "s"} ${whenLabel()}${state.sort === "best" ? ", best match first" : ""}.`
      : "";
    const filtered = state.topicFilter.size || $("#free-only").checked || $("#hide-conflicts").checked;
    renderList(feed, recs, emptyState("Nothing here yet",
      filtered ? "Try clearing a filter or widening the date range." : "Try a longer date range, or refresh events.",
      filtered ? el("button", { type: "button", onclick: clearFilters }, "Clear filters") : null), {
      byDay: state.sort === "soonest",
      onChange: (e, kind, card) => {
        if (kind === "dismissed" || kind === "going") removeCard(card, loadFeed);
      },
    });
  } catch (err) { if (seq === feedSeq) feed.replaceChildren(emptyState("Couldn't load your feed", err.message)); }
}

function removeCard(card, then) {
  if ($("#detail").open) { $("#detail").dataset.dirty = "1"; return; }
  if (!card) { then(); return; }
  card.classList.add("leaving");
  setTimeout(() => { card.remove(); }, 200);
}

function clearFilters() {
  state.topicFilter.clear();
  $("#free-only").checked = false;
  $("#hide-conflicts").checked = false;
  document.querySelectorAll("#topic-filter .chip.on").forEach((c) => c.classList.remove("on"));
  loadFeed();
}

async function loadPlans() {
  $("#plans-ics").textContent = state.user.plans_feed_url;
  const [plans, saved] = await Promise.all([
    api(`/api/users/${state.userId}/plans`), api(`/api/users/${state.userId}/saved`)]);
  const thisWeek = plans.filter((e) => new Date(e.start) - Date.now() < 7 * 864e5).length;
  const clashes = plans.filter((e) => e.conflicts.length).length;
  $("#plans-summary").textContent = plans.length
    ? `${plans.length} event${plans.length === 1 ? "" : "s"} planned, ${thisWeek} in the next 7 days` + (clashes ? `. ${clashes} clash with something.` : ".")
    : "Your going list and saved events live here.";
  const reload = () => loadPlans();
  renderList($("#plans"), plans, emptyState("Nothing planned yet", "Tap Going on an event to add it here."), { byDay: true, onChange: reload });
  renderList($("#saved"), saved, emptyState("No saved events", "Tap Save on anything you might go to."), { byDay: true, onChange: reload });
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

let searchTimer;
async function runSearch() {
  const q = $("#q").value.trim();
  const results = await api(`/api/events?days=30&limit=60&q=${encodeURIComponent(q)}`);
  renderList($("#results"), results, q ? emptyState("No matches", `Nothing in the next 30 days matches "${q}".`)
    : emptyState("Search everything", "Titles, clubs, descriptions and categories."), { byDay: true });
}

function loadSettings() {
  const { chips, extra } = splitInterests(state.user.interests);
  state.settingsChips = chips;
  renderChips($("#set-chips"), chips);
  $("#set-interests").value = extra;
  $("#cal-url").value = state.user.calendar_url || "";
  const cal = $("#cal-status");
  cal.textContent = state.user.busy_blocks ? `Connected: ${state.user.busy_blocks} busy blocks imported.` : "No calendar connected.";
  cal.classList.toggle("ok", !!state.user.busy_blocks);
  renderGoogleCalendar();
  renderInboxSetup();
  loadEmailLog();
  $("#set-email").value = state.user.email || "";
  $("#set-digest").checked = !!state.user.digest_enabled;
  $("#account-email").textContent = `Signed in as ${state.user.email}`;
  $("#digest-preview").href = `/api/users/${state.userId}/digest`;
  $("#digest-status").textContent = state.digestConfigured === false
    ? "This server can't send email yet; the preview still works." : "";
}

function renderGoogleCalendar() {
  const box = $("#google-cal");
  const g = state.user.google;
  if (!state.googleConfigured && !g) {
    box.replaceChildren(el("p", { class: "muted small-note" },
      "Google Calendar sign-in isn't set up on this server yet; use an iCal link below."));
    return;
  }
  if (!g) {
    box.replaceChildren(
      el("a", { class: "btn primary", href: "/api/google/connect" }, icon("cal"), "Connect Google Calendar"),
      el("p", { class: "muted small-note" },
        "We only ask to see when you're busy. We can't see what your events are, who's in them, or change anything."));
    return;
  }
  const synced = g.last_synced_at ? fmt(g.last_synced_at, { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" }) : "never";
  const busy = (st, msg) => { st.disabled = !!msg; if (msg) st.textContent = msg; };
  const syncBtn = el("button", { type: "button", onclick: async () => {
    busy(syncBtn, "Syncing…");
    try {
      const r = await api("/api/google/sync", { method: "POST" });
      toast(`Google Calendar synced: ${r.busy_blocks} busy times.`);
      await refreshUser();
      loadSettings();
    } catch (err) { toast(err.message); busy(syncBtn); syncBtn.textContent = "Sync now"; }
  } }, "Sync now");
  box.replaceChildren(
    el("div", { class: "status-line" + (g.last_error ? "" : " ok") },
      g.last_error ? `Google Calendar: ${g.last_error}` : `Google Calendar connected · ${g.busy_blocks} busy times · synced ${synced}`),
    el("div", { class: "row" }, syncBtn,
      el("button", { class: "ghost", type: "button", onclick: async () => {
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
  toast(result === "connected" ? `Google Calendar connected: ${msg} busy times imported.`
    : result === "cancelled" ? "Google Calendar wasn't connected." : `Couldn't connect Google Calendar: ${msg}`);
  showTab("settings");
}

function renderInboxSetup() {
  const addr = state.user.inbox_address;
  $("#inbox-setup").replaceChildren(addr
    ? el("div", {},
        el("div", {}, "Your forwarding address: ", el("code", { class: "addr" }, addr)),
        el("ol", { class: "steps" },
          el("li", {}, "In Gmail, search for a club's emails (e.g. from:*@list.cornell.edu)."),
          el("li", {}, "Click the filter icon → Create filter → Forward it to the address above."),
          el("li", {}, "New announcements will show up in your feed automatically.")))
    : el("p", { class: "muted" }, "Automatic forwarding isn't set up on this server yet, so paste emails below instead."));
}

async function loadEmailLog() {
  const rows = await api(`/api/users/${state.userId}/emails`);
  const label = (r) => r.status === "ok" ? `${r.events} event${r.events === 1 ? "" : "s"}`
    : r.status === "no_events" ? "no events found" : r.status === "error" ? "failed" : r.status;
  $("#email-log").replaceChildren(...rows.map((r) => el("div", { class: "row", title: r.error || "" },
    el("span", { class: "subj" }, r.subject || "(no subject)"),
    el("span", { class: `st ${r.status}` }, label(r)))));
}

const PANELS = { feed: loadFeed, plans: loadPlans, search: runSearch, settings: loadSettings };
function showTab(name) {
  state.tab = name;
  document.querySelectorAll(".tab").forEach((t) => {
    t.classList.toggle("active", t.dataset.tab === name);
    t.setAttribute("aria-current", t.dataset.tab === name ? "page" : "false");
  });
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
    $("#status").textContent = total
      ? `${total.toLocaleString()} events · updated ${last ? fmt(last, { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" }) : "never"}`
      : "No events yet";
    const stat = $("#hero-stat");
    stat.hidden = !total;
    stat.textContent = `${total.toLocaleString()} upcoming events at Cornell right now`;
  } catch { $("#status").textContent = ""; }
}

async function refreshUser() {
  state.user = await api(`/api/users/${state.userId}`);
}

/* ---------- theme ---------- */

const THEMES = ["auto", "light", "dark"];
function applyTheme(t) {
  if (t === "auto") delete document.documentElement.dataset.theme; else document.documentElement.dataset.theme = t;
  try { t === "auto" ? localStorage.removeItem("campusrec-theme") : localStorage.setItem("campusrec-theme", t); } catch { /* private mode */ }
  const btn = $("#theme");
  btn.replaceChildren(icon(t === "auto" ? "auto" : t === "light" ? "sun" : "moon"));
  btn.title = `Theme: ${t === "auto" ? "match system" : t}`;
}
$("#theme").addEventListener("click", () => {
  const cur = document.documentElement.dataset.theme || "auto";
  applyTheme(THEMES[(THEMES.indexOf(cur) + 1) % THEMES.length]);
});
applyTheme(document.documentElement.dataset.theme || "auto");

/* ---------- wiring ---------- */

function greeting() {
  const h = Number(fmt(new Date().toISOString(), { hour: "numeric", hourCycle: "h23" }));
  const part = h < 12 ? "Good morning" : h < 18 ? "Good afternoon" : "Good evening";
  const first = (state.user?.name || "").split(" ")[0];
  return first ? `${part}, ${first}` : part;
}

async function start() {
  state.statusReady = loadStatus();
  try { state.user = await api("/api/auth/me"); } catch { state.user = null; }
  state.userId = state.user ? state.user.id : null;
  const sharedEvent = new URLSearchParams(location.search).get("event");
  if (state.userId) { openApp(); handleGoogleReturn(); if (sharedEvent) openSharedEvent(sharedEvent); return; }
  if (sharedEvent) openSharedEvent(sharedEvent);

  const selected = new Set();
  renderChips($("#ob-chips"), selected);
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
  $("#tabs").hidden = false;
  $("#refresh").hidden = false;
  $("#greeting").textContent = greeting();
  loadTopicFilter();
  updatePlansCount();
  showTab("feed");
}

document.querySelectorAll(".tab").forEach((t) => t.addEventListener("click", () => showTab(t.dataset.tab)));

$("#when").addEventListener("click", (ev) => {
  const btn = ev.target.closest("button");
  if (!btn) return;
  $("#when").querySelectorAll("button").forEach((b) => b.classList.toggle("on", b === btn));
  state.when = btn.dataset.when ? { when: btn.dataset.when } : { days: Number(btn.dataset.days) };
  loadFeed();
});
$("#sort").addEventListener("click", (ev) => {
  const btn = ev.target.closest("button");
  if (!btn) return;
  $("#sort").querySelectorAll("button").forEach((b) => b.classList.toggle("on", b === btn));
  state.sort = btn.dataset.sort;
  loadFeed();
});
$("#free-only").addEventListener("change", loadFeed);
$("#hide-conflicts").addEventListener("change", loadFeed);
$("#q").addEventListener("input", () => { clearTimeout(searchTimer); searchTimer = setTimeout(runSearch, 250); });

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
  btn.classList.add("spin");
  toast("Pulling the latest events. This takes about a minute.");
  try {
    const r = await api("/api/ingest", { method: "POST" });
    const errs = Object.entries(r).filter(([, v]) => v && v.error).map(([k]) => k);
    toast(errs.length ? `Some sources failed: ${errs.join(", ")}` : "Events updated.");
    loadStatus();
    if (state.userId) { loadTopicFilter(); refreshCurrent(); }
  } catch (err) { toast(err.message); }
  btn.disabled = false;
  btn.classList.remove("spin");
});

$("#save-interests").addEventListener("click", async () => {
  try {
    state.user = await api(`/api/users/${state.userId}`, {
      method: "PATCH", body: { interests: joinInterests(state.settingsChips, $("#set-interests").value) },
    });
    toast("Interests saved.");
  } catch (err) { toast(err.message); }
});

async function connectCalendar(body) {
  $("#cal-status").textContent = "Importing…";
  try {
    const r = await api(`/api/users/${state.userId}/calendar`, { method: "POST", body });
    await refreshUser();
    loadSettings();
    toast(`Imported ${r.busy_blocks} busy blocks.`);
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
    toast(state.user.digest_enabled ? "You're on the weekly digest." : "Saved.");
  } catch (err) { toast(err.message); }
});

$("#email-submit").addEventListener("click", async (ev) => {
  const raw = $("#email-raw").value.trim();
  if (!raw) return;
  const btn = ev.currentTarget;
  btn.disabled = true;
  btn.textContent = "Reading email…";
  try {
    const r = await api(`/api/users/${state.userId}/emails`, { method: "POST", body: { raw } });
    if (r.status === "ok") {
      toast(`Found ${r.events.length} event${r.events.length === 1 ? "" : "s"}: ${r.events.map((e) => e.title).join(", ")}`);
      $("#email-raw").value = "";
    } else if (r.status === "duplicate") toast("Already processed that email.");
    else if (r.status === "no_events") toast("No upcoming events found in that email.");
    else toast(`Couldn't process it: ${r.error}`);
    loadEmailLog();
  } catch (err) { toast(err.message); }
  btn.disabled = false;
  btn.textContent = "Find events";
});

$("#signout").addEventListener("click", async () => {
  await api("/api/auth/logout", { method: "POST" });
  location.reload();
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
