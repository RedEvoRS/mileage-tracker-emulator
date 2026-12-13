"use strict";

(() => {
  const token = (document.querySelector('meta[name="emu-token"]') || {}).content || "";
  const $ = (id) => document.getElementById(id);
  const oledImg = $("oled-img"), logView = $("log-view"), replyList = $("reply-list");
  const btnJump = $("btn-jump-bottom"), btnBoot = $("btn-boot"), chkLatch = $("chk-boot-latch");
  const cmdInput = $("cmd-input"), connBadge = $("conn-badge");
  const STREAMS = ["serial", "control", "runner", "gps", "server", "board"];
  const enabled = new Set(STREAMS), recentReplies = [];
  let state = {}, autoScroll = true, pointerBoot = false, stopped = false;

  async function sendCommand(command) {
    try {
      const res = await fetch("/command", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-Emu-Token": token },
        body: JSON.stringify({ command }),
      });
      const data = await res.json();
      if (!res.ok && data && data.reply) addReply(data.reply, false);
      return data;
    } catch (err) {
      addReply("error " + ((err && err.message) || "request failed"), false);
      return null;
    }
  }

  function addReply(reply, ok) {
    recentReplies.push({ reply, ok });
    while (recentReplies.length > 4) recentReplies.shift();
    replyList.textContent = "";
    for (const item of recentReplies) {
      const div = document.createElement("div");
      div.className = item.ok ? "reply-ok" : "reply-err";
      div.textContent = item.reply;
      replyList.appendChild(div);
    }
  }

  function setSw(id, on, onText, offText, faultWhenOn) {
    const el = $(id);
    el.textContent = on ? onText : offText;
    el.setAttribute("aria-pressed", String(Boolean(on)));
    el.className = "sw-btn " + (faultWhenOn ? (on ? "sw-fault" : "sw-on") : (on ? "sw-on" : "sw-off"));
  }

  function applyState(next) {
    state = next || {};
    $("board-name").textContent = state.board || "board";
    $("power-badge").textContent = state.powered ? "Powered on" : "Powered off";
    $("power-badge").className = "badge " + (state.powered ? "ok" : "warn");
    const hasBoard = Boolean(state.has_board);
    $("board-hint").classList.toggle("hidden", hasBoard);
    document.querySelectorAll("[data-board-only]").forEach((el) => {
      el.title = hasBoard ? "" : "Requires --board-sim";
      if ("disabled" in el) el.disabled = !hasBoard;
    });
    document.querySelectorAll("[data-power-only]").forEach((el) => {
      el.disabled = !state.powered;
      el.title = state.powered ? "" : "Chip is powered off";
    });
    const bootOff = !hasBoard || !state.powered;
    const bootTitle = !hasBoard ? "Requires --board-sim" : (state.powered ? "" : "Chip is powered off");
    btnBoot.disabled = chkLatch.disabled = bootOff;
    btnBoot.title = chkLatch.title = bootTitle;
    btnBoot.classList.toggle("active", Boolean(state.boot_held));
    chkLatch.checked = Boolean(state.boot_held) && !pointerBoot;
    setSw("sw-usb", state.usb_on !== false, "ON", "OFF", false);
    setSw("sw-sd", state.sd_inserted !== false, "IN", "OUT", false);
    setSw("sw-wifi", state.wifi_on !== false, "ON", "OFF", false);
    $("wifi-note").textContent = state.wifi_note || (state.wifi_live ? "Applies now (--gdb-wifi)" : "Applies at next start");
    setSw("sw-server", state.server_up !== false, "UP", "DOWN", false);
    setSw("sw-token", state.server_token_ok === false, "WRONG", "RIGHT", true);
    setSw("sw-error", Boolean(state.server_error), "503 ON", "OFF", true);
    setSw("sw-sky", state.gps_sky !== "off",
          state.gps_sky === "weak" ? "WEAK" : state.gps_sky === "worst" ? "WORST" : state.gps_sky === "urban" ? "URBAN" : "ON", "OFF", false);
    setSw("sw-antenna", state.gps_antenna !== "off", "ON", "OFF", false);
    setSw("sw-ack", state.gps_ack !== "off", "ON", "OFF", false);
  }

  const fmtTime = (sec) => { const s = Math.max(0, Math.round(+sec || 0)); return Math.floor(s / 60) + ":" + String(s % 60).padStart(2, "0"); };
  const fmtDist = (m) => { const v = Math.max(0, +m || 0); return v >= 1000 ? (v / 1000).toFixed(2) + " km" : Math.round(v) + " m"; };

  function applyRoute(r) {
    if (!r || !r.name) return;
    $("route-name").textContent = r.name;
    const driving = r.state === "driving";
    // After the last leg the GPS keeps sending parked fixes; stop the clock at the total (#26).
    const finished = !driving && r.total_s > 0 && r.elapsed_s >= r.total_s;
    $("route-state").textContent = driving ? "driving" : finished ? "finished" : "parked";
    $("route-state").className = "badge" + (driving ? " ok" : finished ? "" : " warn");
    $("route-time").textContent = fmtTime(finished ? r.total_s : r.elapsed_s) + " / " + fmtTime(r.total_s);
    $("route-dist").textContent = fmtDist(r.distance_m) + " / " + fmtDist(r.planned_m);
    $("route-bar").value = r.total_s > 0 ? Math.min(100, (r.elapsed_s / r.total_s) * 100) : 0;
  }

  function appendLog(entry) {
    const row = document.createElement("div");
    row.className = "log-line stream-" + entry.stream + (enabled.has(entry.stream) ? "" : " hidden");
    row.dataset.stream = entry.stream;
    const ts = document.createElement("span"), tag = document.createElement("span");
    ts.className = "log-ts"; ts.textContent = (entry.ts || "").slice(11, 23) + " ";
    tag.className = "log-tag"; tag.textContent = "[" + entry.stream + "] ";
    row.append(ts, tag, document.createTextNode(entry.line || ""));
    logView.appendChild(row);
    while (logView.childElementCount > 2000) logView.firstElementChild.remove();
    if (autoScroll) logView.scrollTop = logView.scrollHeight;
  }

  function syncFilters() {
    document.querySelectorAll('#stream-filters input[type="checkbox"]').forEach((b) => { b.checked = enabled.has(b.value); });
    for (const row of logView.children) row.classList.toggle("hidden", !enabled.has(row.dataset.stream));
    if (autoScroll) logView.scrollTop = logView.scrollHeight;
  }

  logView.addEventListener("scroll", () => {
    autoScroll = logView.scrollHeight - logView.scrollTop - logView.clientHeight < 24;
    btnJump.classList.toggle("hidden", autoScroll);
  });
  btnJump.addEventListener("click", () => { autoScroll = true; btnJump.classList.add("hidden"); logView.scrollTop = logView.scrollHeight; });
  document.querySelectorAll('#stream-filters input[type="checkbox"]').forEach((b) => b.addEventListener("change", () => {
    b.checked ? enabled.add(b.value) : enabled.delete(b.value); syncFilters();
  }));
  $("btn-serial-only").addEventListener("click", () => { enabled.clear(); enabled.add("serial"); syncFilters(); });
  $("btn-all-streams").addEventListener("click", () => { STREAMS.forEach((s) => enabled.add(s)); syncFilters(); });
  $("btn-clear-log").addEventListener("click", () => { logView.textContent = ""; });
  document.querySelectorAll("[data-cmd]").forEach((b) => b.addEventListener("click", () => sendCommand(b.dataset.cmd)));
  $("btn-quit").addEventListener("click", () => sendCommand("quit"));

  const releaseBoot = () => { if (pointerBoot) { pointerBoot = false; sendCommand("boot release"); } };
  btnBoot.addEventListener("pointerdown", (e) => { if (!btnBoot.disabled && e.button <= 0) { pointerBoot = true; sendCommand("boot hold"); } });
  for (const ev of ["pointerup", "pointerleave", "pointercancel"]) btnBoot.addEventListener(ev, releaseBoot);
  window.addEventListener("blur", releaseBoot);
  chkLatch.addEventListener("change", () => { pointerBoot = false; sendCommand(chkLatch.checked ? "boot hold" : "boot release"); });

  const toggles = [
    ["sw-usb", () => (state.usb_on !== false ? "usb off" : "usb on")],
    ["sw-sd", () => (state.sd_inserted !== false ? "sd out" : "sd in")],
    ["sw-wifi", () => (state.wifi_on !== false ? "wifi off" : "wifi on")],
    ["sw-server", () => (state.server_up !== false ? "server down" : "server up")],
    ["sw-token", () => (state.server_token_ok !== false ? "server token wrong" : "server token right")],
    ["sw-error", () => (state.server_error ? "server error off" : "server error on")],
    ["sw-sky", () => (state.gps_sky !== "off" ? "gps sky off" : "gps sky on")],
    ["sw-antenna", () => (state.gps_antenna !== "off" ? "gps antenna off" : "gps antenna on")],
    ["sw-ack", () => (state.gps_ack !== "off" ? "gps ack off" : "gps ack on")],
  ];
  for (const [id, fn] of toggles) $(id).addEventListener("click", () => sendCommand(fn()));

  $("cmd-form").addEventListener("submit", (e) => {
    e.preventDefault();
    const cmd = cmdInput.value.trim();
    if (cmd) { cmdInput.value = ""; sendCommand(cmd); }
  });

  const es = new EventSource("/events");
  es.addEventListener("open", () => { if (!stopped) { connBadge.textContent = "Connected"; connBadge.className = "badge ok"; } });
  es.addEventListener("error", () => { if (!stopped) { connBadge.textContent = "Reconnecting"; connBadge.className = "badge warn"; } });
  es.addEventListener("snapshot", (e) => {
    const snap = JSON.parse(e.data);
    applyState(snap.state);
    applyRoute(snap.route);
    if (snap.oled_version) oledImg.src = "/oled.png?v=" + snap.oled_version;
    recentReplies.length = 0;
    (snap.replies || []).slice(-4).forEach((r) => addReply(r.reply, r.ok));
    logView.textContent = "";
    (snap.logs || []).forEach(appendLog);
  });
  es.addEventListener("state", (e) => applyState(JSON.parse(e.data)));
  es.addEventListener("route", (e) => applyRoute(JSON.parse(e.data)));
  es.addEventListener("oled", (e) => { oledImg.src = "/oled.png?v=" + JSON.parse(e.data).v; });
  es.addEventListener("log", (e) => {
    const entry = JSON.parse(e.data);
    appendLog(entry);
    if (entry.stream === "control" && entry.line) addReply(entry.line, entry.line.startsWith("ok"));
  });
  es.addEventListener("shutdown", () => {
    stopped = true; es.close();
    connBadge.textContent = "Stopped"; connBadge.className = "badge err";
    // The runner has exited: stop offering commands (#28). Log filters stay usable.
    $("power-badge").textContent = "Session ended"; $("power-badge").className = "badge";
    document.querySelectorAll("[data-cmd], .sw-btn, #btn-boot, #chk-boot-latch, #btn-quit, #cmd-form input, #cmd-form button")
      .forEach((el) => { el.disabled = true; });
  });
})();
