/** Lightweight Web Audio cue for hands-busy teleop/recording transitions. */
export function playCue(kind: "record-start" | "record-stop"): void {
  try {
    const AudioCtx =
      window.AudioContext ||
      (window as unknown as { webkitAudioContext?: typeof AudioContext }).webkitAudioContext;
    if (!AudioCtx) return;
    const ctx = new AudioCtx();
    const osc = ctx.createOscillator();
    const gain = ctx.createGain();
    osc.type = "sine";
    const now = ctx.currentTime;
    if (kind === "record-start") {
      osc.frequency.setValueAtTime(660, now);
      osc.frequency.setValueAtTime(880, now + 0.08);
    } else {
      osc.frequency.setValueAtTime(780, now);
      osc.frequency.setValueAtTime(520, now + 0.08);
    }
    gain.gain.setValueAtTime(0.08, now);
    gain.gain.exponentialRampToValueAtTime(0.001, now + 0.18);
    osc.connect(gain);
    gain.connect(ctx.destination);
    osc.start(now);
    osc.stop(now + 0.19);
    osc.onended = () => {
      void ctx.close().catch(() => {});
    };
  } catch {
    /* ignore audio restriction errors */
  }
}
