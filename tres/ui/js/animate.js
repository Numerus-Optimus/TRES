"use strict";
// Animation for agent commands: node moves (tweens) and camera moves, played together as one
// motion (0.3 s), and a queue that plays the agent's commands one after another. The user wins: any user action stops the running animation
// (nodes jump to where they were going) and drops the agent's queued commands.
// Inlined before the graph script; byId, ticked, svg, fit and sim are the graph script's.

const MOTION = {
  ms: window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches ? 0 : 300,
  tweens: 0,                                       // node motions played (the checks count them)
};

class Interrupted extends Error {
  constructor() { super("interrupted by the user"); this.name = "Interrupted"; }
}

let activeTween = null;

/** Move nodes to targets (Map id -> {x, y}) over ms; resolves true when done, false if cut short. */
function tween(targets, ms = MOTION.ms) {
  const items = [...targets].map(([id, p]) => {
    const n = byId.get(id);
    return { n, x0: n.x, y0: n.y, x1: p.x, y1: p.y };
  }).filter(it => Math.abs(it.x1 - it.x0) > 0.5 || Math.abs(it.y1 - it.y0) > 0.5);
  const land = () => { for (const it of items) { it.n.x = it.x1; it.n.y = it.y1; } ticked(); };
  if (activeTween) activeTween.finish();
  if (!items.length) return Promise.resolve(true);
  if (!ms) { land(); return Promise.resolve(true); }
  MOTION.tweens++;
  sim.stop();                                      // the force simulation must not fight the tween
  return new Promise(resolve => {
    const ease = d3.easeCubicInOut;
    const timer = d3.timer(elapsed => {
      const k = Math.min(1, elapsed / ms), e = ease(k);
      for (const it of items) {
        it.n.x = it.x0 + (it.x1 - it.x0) * e;
        it.n.y = it.y0 + (it.y1 - it.y0) * e;
      }
      ticked();
      if (k >= 1) done(true);
    });
    const done = ok => { timer.stop(); if (activeTween === handle) activeTween = null; resolve(ok); };
    const handle = { finish() { land(); done(false); } };
    activeTween = handle;
  });
}

/** Pan and zoom to ids (all visible nodes if none), framing them where they will be (at: Map id ->
 *  {x, y}, e.g. the end of a node motion that runs at the same time); resolves when it ends. */
function camera(ids, at) {
  return fit(MOTION.ms > 0, ids && ids.length ? new Set(ids) : null, at);
}

/** Plays agent commands one at a time. fn receives alive(): false once the user has interrupted. */
const agentQueue = {
  tail: Promise.resolve(), epoch: 0, pending: 0, interrupted: false,

  run(fn) {
    const epoch = this.epoch;
    this.pending++;
    const p = this.tail.then(() => {
      if (epoch !== this.epoch) throw new Interrupted();
      return fn(() => epoch === this.epoch);
    }).finally(() => { this.pending--; });
    this.tail = p.catch(() => {});
    return p;
  },

  /** Stop the running animation and drop the queue; true if anything was running or queued. */
  interrupt() {
    const busy = this.pending > 0 || !!activeTween;
    if (!busy) return false;
    this.epoch++;
    if (activeTween) activeTween.finish();
    svg.interrupt();                               // a camera move in progress
    this.interrupted = true;
    return true;
  },

  /** Whether the user interrupted the agent since the last call (read once per user message). */
  takeInterrupted() { const v = this.interrupted; this.interrupted = false; return v; },
};

onUserAction(() => agentQueue.interrupt());
