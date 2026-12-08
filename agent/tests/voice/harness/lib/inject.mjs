// Init scripts run in the page before caller.js. They do two things and nothing else:
//  1. Microphone shim: getUserMedia(audio) returns a track fed by a Web Audio graph. The harness
//     plays one WAV per step into it. Chromium's --use-file-for-fake-audio-capture takes one file
//     per browser launch and would loop it, so per-step injection needs this shim. The track stays
//     live (silent) between utterances.
//  2. Remote-audio recorder: each <audio> element appended to #audio-sink (caller.js appends one per
//     remote audio track) is captured with captureStream() + MediaRecorder, one recorder per track.
function micShim() {
  const S = { ctx: null, dest: null, gain: null, plays: [] };
  const ensure = async () => {
    if (!S.ctx) {
      S.ctx = new AudioContext({ sampleRate: 48000 });
      S.dest = S.ctx.createMediaStreamDestination();
      S.gain = S.ctx.createGain();
      S.gain.connect(S.dest);
    }
    if (S.ctx.state !== "running") await S.ctx.resume();
    return S;
  };
  const origGUM = navigator.mediaDevices && navigator.mediaDevices.getUserMedia
    ? navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices) : null;
  navigator.mediaDevices.getUserMedia = async (constraints) => {
    if (constraints && constraints.audio) {
      await ensure();
      return new MediaStream(S.dest.stream.getAudioTracks());
    }
    return origGUM ? origGUM(constraints) : Promise.reject(new Error("no media"));
  };
  window.__accMic = {
    async play(b64) {
      await ensure();
      const bytes = Uint8Array.from(atob(b64), (c) => c.charCodeAt(0));
      const buffer = await S.ctx.decodeAudioData(bytes.buffer.slice(0));
      const src = S.ctx.createBufferSource();
      src.buffer = buffer;
      src.connect(S.gain);
      await new Promise((resolve) => { src.onended = resolve; src.start(); });
      return buffer.duration;
    },
    ready: () => Boolean(S.ctx),
  };
}

function remoteRecorder() {
  const tracks = [];
  window.__accRec = { tracks };
  // captureStream() returns no live tracks until the element is playing (Phase 0 found this), so the
  // recorder starts on the "playing" event, not when the element is appended.
  const begin = (entry, el) => {
    try {
      const stream = el.captureStream ? el.captureStream() : el.mozCaptureStream();
      const mimeType = MediaRecorder.isTypeSupported("audio/webm;codecs=opus") ? "audio/webm;codecs=opus" : "audio/webm";
      const rec = new MediaRecorder(stream, { mimeType });
      entry.mimeType = mimeType;
      rec.ondataavailable = (e) => { if (e.data && e.data.size) entry.chunks.push(e.data); };
      rec.start(1000);
      entry.recorder = rec;
      entry.startedAt = Date.now();
    } catch (e) {
      entry.error = String((e && e.name) || "error");
    }
  };
  const start = (el) => {
    if (el.dataset.accRec) return;
    el.dataset.accRec = "1";
    const index = tracks.length;
    const entry = { index, startedAt: null, stoppedAt: null, chunks: [], mimeType: null, recorder: null, error: null };
    tracks.push(entry);
    if (!el.paused && el.readyState >= 2) begin(entry, el);
    else el.addEventListener("playing", () => { if (!entry.recorder && !entry.error) begin(entry, el); }, { once: true });
  };
  const stop = (el) => {
    const entry = tracks.find((t) => t.recorder && el.dataset.accRecIndex === String(t.index));
    if (entry && entry.stoppedAt === null) {
      entry.stoppedAt = Date.now();
      if (entry.recorder.state !== "inactive") entry.recorder.stop();
    }
  };
  const obs = new MutationObserver((muts) => {
    for (const m of muts) {
      for (const n of m.addedNodes) {
        if (n.nodeType === 1 && n.tagName === "AUDIO") {
          const sink = document.getElementById("audio-sink");
          if (sink && sink.contains(n)) {
            n.dataset.accRecIndex = String(tracks.length);
            start(n);
          }
        }
      }
      for (const n of m.removedNodes) {
        if (n.nodeType === 1 && n.tagName === "AUDIO" && n.dataset.accRecIndex !== undefined) stop(n);
      }
    }
  });
  const attach = () => {
    const sink = document.getElementById("audio-sink");
    if (sink) obs.observe(sink, { childList: true });
    else setTimeout(attach, 50);
  };
  attach();
}

export const INIT_SCRIPTS = [
  `(${micShim.toString()})();`,
  `(${remoteRecorder.toString()})();`,
];
