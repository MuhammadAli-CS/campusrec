const TZ = "America/New_York";
const INTEREST_OPTIONS = [
  "free food", "AI", "machine learning", "coding", "startups", "career", "research", "finance",
  "music", "dance", "film", "art", "theater", "outdoors", "fitness", "sports", "gaming",
  "cultural", "volunteering", "sustainability", "politics", "wellness", "photography", "religion",
];

const SOURCE_LABELS = { localist: "Cornell calendar", campusgroups: "CampusGroups", email: "Club email" };

const $ = (sel) => document.querySelector(sel);
const state = { userId: null, user: null };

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

function toast(msg) {
  const t = $("#toast");
  t.textContent = msg;
  t.hidden = false;
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => { t.hidden = true; }, 3500);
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

const fmt = (iso, opts) => new Intl.DateTimeFormat("en-US", { timeZone: TZ, ...opts }).format(new Date(iso));
const timeRange = (e) => e.all_day ? "All day"
  : `${fmt(e.start, { hour: "numeric", minute: "2-digit" })} – ${fmt(e.end, { hour: "numeric", minute: "2-digit" })}`;

/* ---------- interests ---------- */

function renderChips(container, selected) {
  container.replaceChildren(...INTEREST_OPTIONS.map((opt) => {
    const on = selected.has(opt.toLowerCase());
    return el("button", {
      class: "chip" + (on ? " on" : ""), type: "button",
      onclick: (ev) => {
        const key = opt.toLowerCase();
        selected.has(key) ? selected.delete(key) : selected.add(key);
        ev.currentTarget.classList.toggle("on");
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

/* ---------- event cards ---------- */

function eventCard(e, { onChange } = {}) {
  const meta = [timeRange(e), e.organizer, e.location].filter(Boolean).join(" · ");
  const more = e.more_dates?.length ? ` · +${e.more_dates.length} more date${e.more_dates.length > 1 ? "s" : ""}` : "";
  const desc = (e.description || "").replace(/\s+/g, " ").trim();

  const act = (kind, label) => el("button", {
    class: e.feedback === kind ? "sel" : "",
    onclick: async () => {
      try {
        if (e.feedback === kind) await api(`/api/users/${state.userId}/feedback/${encodeURIComponent(e.id)}`, { method: "DELETE" });
        else await api(`/api/users/${state.userId}/feedback`, { method: "POST", body: { event_id: e.id, kind } });
        e.feedback = e.feedback === kind ? null : kind;
        toast(kind === "dismissed" ? "Got it — fewer like this." : kind === "going" ? "Added to your plans." : "Saved. Your feed will learn from this.");
        onChange?.(e, kind);
      } catch (err) { toast(err.message); }
    },
  }, label);

  return el("article", { class: "event" + (e.conflicts?.length ? " conflict" : "") },
    el("div", { class: "date" },
      el("div", { class: "dow" }, fmt(e.start, { weekday: "short" })),
      el("div", { class: "day" }, fmt(e.start, { day: "numeric" })),
      el("div", { class: "mon" }, fmt(e.start, { month: "short" })),
    ),
    el("div", {},
      el("a", { class: "title", href: e.url || "#", target: "_blank", rel: "noopener" }, e.title),
      el("div", { class: "meta" }, meta + more),
      desc && el("p", { class: "desc" }, desc),
      el("div", { class: "tags" },
        e.is_free ? el("span", { class: "tag free" }, "Free") : null,
        (e.reasons || []).map((r) => el("span", { class: "tag why", title: "Why we picked this" }, r)),
        (e.categories || []).slice(0, 3).map((c) => el("span", { class: "tag" }, c)),
        el("span", { class: "tag" }, SOURCE_LABELS[e.source] || e.source),
      ),
      (e.conflicts || []).length ? el("div", { class: "clash" },
        "Clashes with " + e.conflicts.slice(0, 2).map((c) =>
          `${c.summary} (${fmt(c.start, { hour: "numeric", minute: "2-digit" })}–${fmt(c.end, { hour: "numeric", minute: "2-digit" })})`).join(", ")
          + (e.conflicts.length > 2 ? ` and ${e.conflicts.length - 2} more` : "")) : null,
      el("div", { class: "actions" },
        act("interested", "★ Interested"), act("going", "✓ Going"),
        act("attended", "Went"), act("dismissed", "✕ Not for me"),
        el("span", { class: "cal" },
          el("a", { href: e.google_calendar_url, target: "_blank", rel: "noopener", title: "Add to Google Calendar" }, "Google Cal"),
          el("a", { href: e.ics_url, title: "Download .ics for Apple/Outlook" }, ".ics"))),
    ),
  );
}

function renderList(container, events, emptyMsg, opts) {
  container.replaceChildren(...(events.length ? events.map((e) => eventCard(e, opts)) : [el("div", { class: "empty" }, emptyMsg)]));
}

/* ---------- panels ---------- */

state.topicFilter = new Set();

async function loadTopicFilter() {
  const topics = (await api("/api/topics")).filter((t) => t.count > 0);
  $("#topic-filter").replaceChildren(...topics.map((t) => el("button", {
    class: "chip" + (state.topicFilter.has(t.topic) ? " on" : ""), type: "button",
    onclick: (ev) => {
      state.topicFilter.has(t.topic) ? state.topicFilter.delete(t.topic) : state.topicFilter.add(t.topic);
      ev.currentTarget.classList.toggle("on");
      loadFeed();
    },
  }, t.topic, el("span", { class: "n" }, String(t.count)))));
}

async function loadFeed() {
  const feed = $("#feed");
  feed.replaceChildren(el("div", { class: "empty" }, "Ranking events for you…"));
  try {
    const topicQs = [...state.topicFilter].map((t) => `&topics=${encodeURIComponent(t)}`).join("");
    let recs = await api(`/api/users/${state.userId}/recommendations?days=${$("#days").value}&limit=40${topicQs}`);
    if ($("#hide-conflicts").checked) recs = recs.filter((e) => !e.conflicts.length);
    renderList(feed, recs, "No upcoming events found. Try a longer range or refresh events.", {
      onChange: (e, kind) => { if (kind === "dismissed" || kind === "going") loadFeed(); },
    });
  } catch (err) { feed.replaceChildren(el("div", { class: "empty" }, err.message)); }
}

async function loadPlans() {
  $("#plans-ics").textContent = state.user.plans_feed_url;
  const plans = await api(`/api/users/${state.userId}/plans`);
  renderList($("#plans"), plans, "Nothing planned yet. Tap “✓ Going” on an event to add it here.", { onChange: loadPlans });
}

let searchTimer;
async function runSearch() {
  const q = $("#q").value.trim();
  const results = await api(`/api/events?days=30&limit=60&user_id=${state.userId}&q=${encodeURIComponent(q)}`);
  renderList($("#results"), results, q ? "No matches." : "Type to search.");
}

function loadSettings() {
  const { chips, extra } = splitInterests(state.user.interests);
  state.settingsChips = chips;
  renderChips($("#set-chips"), chips);
  $("#set-interests").value = extra;
  $("#cal-url").value = state.user.calendar_url || "";
  $("#cal-status").textContent = state.user.busy_blocks
    ? `Connected — ${state.user.busy_blocks} busy blocks imported.` : "No calendar connected.";
  renderInboxSetup();
  loadEmailLog();
  $("#set-email").value = state.user.email || "";
  $("#set-digest").checked = !!state.user.digest_enabled;
  $("#account-email").textContent = `Signed in as ${state.user.email}`;
  $("#digest-preview").href = `/api/users/${state.userId}/digest`;
  $("#digest-status").textContent = state.digestConfigured === false
    ? "This server can't send email yet; the preview still works." : "";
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
    : el("p", { class: "muted" }, "Automatic forwarding isn't set up on this server yet — paste emails below instead."));
}

async function loadEmailLog() {
  const rows = await api(`/api/users/${state.userId}/emails`);
  const label = (r) => r.status === "ok" ? `${r.events} event${r.events === 1 ? "" : "s"}`
    : r.status === "no_events" ? "no events found" : r.status === "error" ? "failed" : r.status;
  $("#email-log").replaceChildren(...rows.map((r) => el("div", { class: "row", title: r.error || "" },
    el("span", { class: "subj" }, r.subject || "(no subject)"),
    el("span", { class: `st ${r.status}` }, label(r)))));
}

function showTab(name) {
  document.querySelectorAll(".tab").forEach((t) => t.classList.toggle("active", t.dataset.tab === name));
  document.querySelectorAll("[data-panel]").forEach((p) => { p.hidden = p.dataset.panel !== name; });
  ({ feed: loadFeed, plans: loadPlans, search: runSearch, settings: loadSettings })[name]();
}

async function loadStatus() {
  try {
    const s = await api("/api/status");
    state.digestConfigured = s.digest_email_configured;
    const total = Object.values(s.upcoming_events).reduce((a, b) => a + b, 0);
    const last = s.last_runs.map((r) => r.ran_at).sort().pop();
    $("#status").textContent = total
      ? `${total.toLocaleString()} upcoming events · updated ${last ? fmt(last, { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" }) : "never"}`
      : "No events yet — click Refresh events";
  } catch { $("#status").textContent = ""; }
}

async function refreshUser() {
  state.user = await api(`/api/users/${state.userId}`);
}

/* ---------- wiring ---------- */

async function start() {
  loadStatus();
  try { state.user = await api("/api/auth/me"); } catch { state.user = null; }
  state.userId = state.user ? state.user.id : null;
  if (state.userId) { openApp(); return; }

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
  for (const id of ["onboarding", "login", "forgot", "reset"]) $(`#${id}`).hidden = which !== id;
}

function openApp() {
  $("#app").hidden = false;
  loadTopicFilter();
  showTab("feed");
}

document.querySelectorAll(".tab").forEach((t) => t.addEventListener("click", () => showTab(t.dataset.tab)));
$("#days").addEventListener("change", loadFeed);
$("#hide-conflicts").addEventListener("change", loadFeed);
$("#q").addEventListener("input", () => { clearTimeout(searchTimer); searchTimer = setTimeout(runSearch, 250); });

$("#refresh").addEventListener("click", async (ev) => {
  const btn = ev.currentTarget;
  btn.disabled = true;
  btn.textContent = "Refreshing… (~1 min)";
  try {
    const r = await api("/api/ingest", { method: "POST" });
    const errs = Object.entries(r).filter(([, v]) => v && v.error).map(([k]) => k);
    toast(errs.length ? `Some sources failed: ${errs.join(", ")}` : "Events updated.");
    loadStatus();
    if (state.userId) loadFeed();
  } catch (err) { toast(err.message); }
  btn.disabled = false;
  btn.textContent = "Refresh events";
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
