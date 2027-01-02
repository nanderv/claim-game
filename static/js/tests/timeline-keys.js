/*
 * Checks the arrow keys on the timeline (static/js/timeline.js): a tap moves a second, a hold
 * keeps moving and speeds up. Exits with 1, and what is wrong, when one fails. Run by
 * game/test_timeline.py.
 */
"use strict";

const fs = require("node:fs");
const path = require("node:path");
const assert = require("node:assert");
const {mock} = require("node:test");

const nothing = () => {};
const listeners = {};
const listen = (type, listener) => (listeners[type] ??= []).push(listener);
let dialog = null;
globalThis.document = {
    getElementById: () => null, querySelector: (selector) => (selector === "dialog[open]" ? dialog : null),
    querySelectorAll: () => [], addEventListener: nothing, dispatchEvent: nothing,
};
globalThis.window = {addEventListener: nothing, location: {}};

const source = ["map.js", "game.js", "timeline.js"]
    .map((name) => fs.readFileSync(path.join(__dirname, "..", name), "utf8")).join("\n");
const {Timeline, TimelineKeys, TimeAxis} = new Function(
    `${source}\nreturn {Timeline, TimelineKeys, TimeAxis};`)();
document.addEventListener = listen;
window.addEventListener = listen;
mock.timers.enable({apis: ["setTimeout", "setInterval", "Date"]});
Object.defineProperty(globalThis, "performance", {value: {now: () => Date.now()}});

const SECOND = 1000;
const END = 1200 * SECOND; // short enough that no quiet stretch is squeezed

/** The timeline's own moving about, without a page or a map. */
class BareTimeline extends Timeline {
    constructor() {
        return Object.setPrototypeOf({
            history: {}, past: null, playTimer: null, start: 0, end: END, axis: new TimeAxis([], 0, END), slider: {},
        }, BareTimeline.prototype);
    }

    goTo(time) {
        if (time >= this.end) this.goLive();
        else this.past = {time: Math.max(time, this.start)};
    }

    goLive() {
        this.pause();
        this.past = null;
    }

    renderBar() {}
}

const timeline = new BareTimeline();
timeline.keys = new TimelineKeys(timeline);

const page = {closest: () => null};
const field = {closest: () => field};

/** Press or repeat a key; returns whether the timeline took it. */
function down(key, {target = page, ...more} = {}) {
    let taken = false;
    const event = {key, target, preventDefault: () => (taken = true), stopPropagation: nothing, ...more};
    for (const listener of listeners.keydown) listener(event);
    return taken;
}
const up = (key) => listeners.keyup.forEach((listener) => listener({key}));
// In small steps: one big one would start a timer that a timer sets only at its end.
const wait = (ms) => {
    for (let i = 0; i < ms; i += 50) mock.timers.tick(50);
};
const startAt = (seconds) => {
    timeline.past = {time: seconds * SECOND};
};
const at = () => timeline.time / SECOND;

// A tap.
startAt(600);
assert(down("ArrowRight"));
wait(100);
up("ArrowRight");
wait(5000);
assert.strictEqual(at(), 601, "a tap moves one second on, and no more");
down("ArrowLeft");
up("ArrowLeft");
down("ArrowLeft");
up("ArrowLeft");
assert.strictEqual(at(), 599, "two taps move two seconds back");

// A hold.
for (const [key, direction] of [["ArrowRight", 1], ["ArrowLeft", -1]]) {
    startAt(600);
    down(key);
    wait(300);
    const places = [at()];
    for (let i = 0; i < 7; i++) {
        assert(down(key, {repeat: true}), "the page does not get the repeats either");
        wait(1000);
        places.push(at());
    }
    const moved = places.slice(1).map((place, i) => (place - places[i]) * direction);
    assert(moved[0] > 10 && moved[0] < moved[1] && moved[1] < moved[2], `speeds up: ${moved}`);
    assert(Math.abs(moved[6] - 30) < 0.01, `up to a point: ${moved}`);
    up(key);
    const stopped = at();
    wait(5000);
    assert.strictEqual(at(), stopped, "stops when the key comes up");
}

// The other key takes over; the first one coming up does not stop it.
startAt(600);
down("ArrowRight");
wait(1000);
down("ArrowLeft");
up("ArrowRight");
const turned = at();
wait(1000);
assert(at() < turned, "the other key takes over");
listeners.blur.forEach((listener) => listener());
const left = at();
wait(1000);
assert.strictEqual(at(), left, "stops when the window loses focus");

// The ends.
startAt(1195);
down("ArrowRight");
wait(3000);
assert.strictEqual(timeline.past, null, "on to now");
down("ArrowRight", {repeat: true});
wait(1000);
assert.strictEqual(timeline.past, null, "and it stays there");
up("ArrowRight");
down("ArrowLeft");
up("ArrowLeft");
assert.strictEqual(at(), 1199, "back from now");
startAt(3);
down("ArrowLeft");
wait(3000);
up("ArrowLeft");
assert.strictEqual(at(), 0, "no further back than the start");

// Keys that are not for the timeline.
startAt(600);
assert(!down("ArrowUp"), "another key");
assert(!down("ArrowLeft", {altKey: true}), "the browser's back");
assert(!down("ArrowLeft", {target: field}), "in a field");
dialog = {};
assert(!down("ArrowLeft"), "under a dialog");
dialog = null;
assert(down("ArrowLeft", {target: timeline.slider}), "on the slider");
up("ArrowLeft");
timeline.history = null;
assert(!down("ArrowLeft"), "while the timeline is closed");
assert.strictEqual(at(), 599);
