// Fake panel driver for the offline harness (S2-8, section 8.3). Writes every dynamic value with textContent,
// toggles elements with `hidden`, and polls the fake server every 100 ms. Synthetic only; no real site code.
(function () {
  "use strict";
  var TOKEN_PATH = "/azure-haven/api/call-token";
  var ACTION_PATH = "/__fake/action";
  var STATE_PATH = "/__fake/state";
  var AUDIO_CLIP = "/__wavs/ah_anchor_opening.wav";
  var GUEST_LABEL = {
    connecting: "Connecting to the AI receptionist.",
    ai_active: "Connected. The AI receptionist is listening.",
    escalation_requested: "Connecting you to the front desk.",
    initial_hold: "Please hold while we connect you to the front desk.",
    staff_admitting: "Connecting you to the front desk.",
    transferred: "You are speaking with the front desk.",
    staff_hold: "Please hold.",
    ai_recovery: "Returning you to the AI receptionist.",
    returned_to_ai: "Back with the AI receptionist.",
    ended: "The call has ended."
  };

  function q(id) { return document.querySelector('[data-testid="' + id + '"]'); }
  function show(el, visible) { if (el) el.hidden = !visible; }
  function text(el, value) { if (el) el.textContent = value; }
  function post(role, op, value) {
    return fetch(ACTION_PATH, {
      method: "POST",
      credentials: "same-origin",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ role: role, op: op, value: value })
    }).then(function (r) { return r.status; });
  }
  function getJson(path) {
    return fetch(path, { credentials: "same-origin", cache: "no-store" }).then(function (r) { return r.json(); });
  }
  function appendAudio(sinkEl) {
    var el = document.createElement("audio");
    el.src = AUDIO_CLIP;
    el.autoplay = true;
    sinkEl.appendChild(el);
  }

  var isGuest = Boolean(q("wren-call-panel"));
  var isStaff = Boolean(q("acc-call-panel"));

  if (isGuest) {
    var started = false;
    var audioAdded = false;
    var chatLog = document.getElementById("wren-log");

    var startBtn = q("wren-call-start");
    if (startBtn) {
      startBtn.addEventListener("click", function () {
        fetch(TOKEN_PATH, {
          method: "POST",
          credentials: "omit",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({ v: 1, page: "/stay" })
        }).then(function (r) {
          if (r.status !== 201) throw new Error("token refused");
          return navigator.mediaDevices.getUserMedia({ audio: true });
        }).then(function () {
          started = true;
          show(q("wren-call-panel"), true);
          startBtn.hidden = true;
          return post("guest", "connect");
        }).catch(function () {
          var err = q("wren-call-error");
          if (err) { err.hidden = false; text(err, "The call could not start."); }
        });
      });
    }

    var launcher = document.getElementById("wren-launcher");
    if (launcher) {
      launcher.addEventListener("click", function () {
        var panel = q("wren-panel");
        if (panel) panel.hidden = !panel.hidden;
      });
    }

    var ask = function () {
      var input = q("wren-input");
      if (!input || !input.value) return;
      input.value = "";
      var thinking = document.createElement("p");
      thinking.setAttribute("data-testid", "wren-thinking");
      thinking.textContent = "Thinking";
      if (chatLog) chatLog.appendChild(thinking);
      post("guest", "chat").then(function () {
        setTimeout(function () {
          thinking.remove();
          var answer = document.createElement("p");
          answer.setAttribute("data-answer", "ai");
          answer.textContent = "Thanks for asking.";
          if (chatLog) chatLog.appendChild(answer);
        }, 200);
      });
    };
    var input = q("wren-input");
    if (input) input.addEventListener("keydown", function (e) { if (e.key === "Enter") ask(); });
    var send = q("wren-send");
    if (send) send.addEventListener("click", ask);

    var hang = q("wren-call-hangup");
    if (hang) hang.addEventListener("click", function () { post("guest", "hangup"); });
    var verifySubmit = q("wren-call-verify-submit");
    if (verifySubmit) verifySubmit.addEventListener("click", function () {
      var v = q("wren-call-verify-input");
      post("guest", "verify_submit", v ? v.value : "");
    });
    var yes = q("wren-call-confirm-yes");
    if (yes) yes.addEventListener("click", function () { post("guest", "confirm", "yes"); });
    var no = q("wren-call-confirm-no");
    if (no) no.addEventListener("click", function () { post("guest", "confirm", "no"); });

    setInterval(function () {
      getJson(STATE_PATH + "?role=guest").then(function (s) {
        var m = s.metadata;
        var panel = q("wren-call-panel");
        if (panel) {
          panel.dataset.callState = m.state;
          panel.dataset.hold = m.hold === "none" ? "" : m.hold;
          panel.dataset.floor = m.floor;
          panel.dataset.epoch = String(m.epoch);
        }
        text(q("wren-call-state"), GUEST_LABEL[m.state] || "");
        text(q("wren-call-notice"), m.notice || "");
        var voice = q("wren-call-voice");
        if (voice) voice.dataset.active = s.voiceActive ? "true" : "false";
        var mute = q("wren-call-mute");
        if (mute) mute.disabled = !started || m.state === "connecting" || m.state === "ended";
        show(q("wren-call-hangup"), started && m.state !== "ended");
        text(q("wren-call-ended"), m.state === "ended" ? "The call has ended." : "");
        show(q("wren-call-verify"), s.verify.visible);
        text(q("wren-call-verify-result"), s.verify.result || "");
        text(q("wren-call-verify-delivered"), s.verify.visible && s.verify.code ? s.verify.code : "");
        show(q("wren-call-confirm"), s.confirm.visible);
        text(q("wren-call-confirm-summary"), s.confirm.visible ? s.confirm.summary : "");
        if (m.state === "ai_active" && !audioAdded) {
          var sink = document.getElementById("audio-sink");
          if (sink) { audioAdded = true; appendAudio(sink); }
        }
      }).catch(function () { /* the fake server is closing */ });
    }, 100);
  }

  if (isStaff) {
    var joinBtn = q("acc-call-join");
    var sinkAdded = false;
    if (joinBtn) joinBtn.addEventListener("click", function () { post("staff", "join"); });
    var holdBtn = q("acc-call-hold");
    if (holdBtn) holdBtn.addEventListener("click", function () { post("staff", "hold"); });
    var resumeBtn = q("acc-call-resume");
    if (resumeBtn) resumeBtn.addEventListener("click", function () { post("staff", "resume"); });
    var returnBtn = q("acc-call-return-to-ai");
    if (returnBtn) returnBtn.addEventListener("click", function () { post("staff", "return_to_ai"); });
    var hangupBtn = q("acc-call-hangup");
    if (hangupBtn) hangupBtn.addEventListener("click", function () { show(q("acc-call-hangup-confirm"), true); });
    var confirmYes = q("acc-call-hangup-confirm-yes");
    if (confirmYes) confirmYes.addEventListener("click", function () {
      show(q("acc-call-hangup-confirm"), false);
      post("staff", "hang_up");
    });
    var confirmNo = q("acc-call-hangup-confirm-no");
    if (confirmNo) confirmNo.addEventListener("click", function () { show(q("acc-call-hangup-confirm"), false); });

    setInterval(function () {
      getJson(STATE_PATH + "?role=staff").then(function (s) {
        var m = s.metadata;
        var panel = q("acc-call-panel");
        var phase = s.phase;
        show(panel, s.ticketLive || m.state === "ended");
        if (panel) {
          panel.dataset.callState = m.state;
          panel.dataset.hold = m.hold === "none" ? "" : m.hold;
          panel.dataset.floor = m.floor;
          panel.dataset.epoch = String(m.epoch);
        }
        text(q("acc-call-state"), m.state);
        text(q("acc-call-notice"), m.notice || "");
        text(q("acc-call-ended"), m.state === "ended" ? "The call has ended." : "");
        var voice = q("acc-call-voice");
        if (voice) voice.dataset.active = s.voiceActive ? "true" : "false";
        show(joinBtn, m.state === "escalation_requested" || m.state === "initial_hold");
        if (joinBtn) joinBtn.disabled = phase !== "waiting";
        show(holdBtn, m.state === "transferred");
        show(resumeBtn, m.state === "staff_hold");
        show(returnBtn, m.state === "transferred" || m.state === "staff_hold");
        show(hangupBtn, m.state === "transferred" || m.state === "staff_hold");
        var mute = q("acc-call-mute");
        if (mute) mute.disabled = m.floor !== "staff";
        if (m.state === "transferred" && !sinkAdded) {
          var sink = q("acc-call-audio-sink");
          if (sink) { sinkAdded = true; appendAudio(sink); }
        }
      }).catch(function () { /* the fake server is closing */ });
    }, 100);
  }
})();
