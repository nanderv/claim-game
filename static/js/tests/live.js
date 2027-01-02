/*
 * Checks when the map shows a player or team as live (GameLayer.liveStatus in static/js/game.js).
 * Exits with 1, and what is wrong, when one fails. Run by game/test_live.py.
 */
"use strict";

const fs = require("node:fs");
const path = require("node:path");
const assert = require("node:assert");

const nothing = () => {};
globalThis.document = {
    getElementById: () => null, querySelector: () => null, querySelectorAll: () => [],
    addEventListener: nothing, dispatchEvent: nothing,
};
globalThis.window = {addEventListener: nothing, location: {}};

const source = ["map.js", "game.js"]
    .map((name) => fs.readFileSync(path.join(__dirname, "..", name), "utf8")).join("\n");
const {GameLayer} = new Function(`${source}\nreturn {GameLayer};`)();

const MINUTE = 60 * 1000;
const END = Date.parse("2026-06-01T16:00:00Z");

/** The status, `now` minutes after the game's end, of a location from `age` minutes before that. */
function status({now, age, sharedFor = 8 * 60, override = "schedule"}) {
    const layer = Object.create(GameLayer.prototype);
    const time = END + now * MINUTE;
    Object.assign(layer, {
        simulated: false, override, startsAt: new Date(END - 180 * MINUTE), endsAt: new Date(END),
        trackingMarginMs: 10 * MINUTE, now: () => time,
    });
    const at = time - age * MINUTE;
    return layer.liveStatus({at: new Date(at).toISOString(), live_until: new Date(at + sharedFor * MINUTE).toISOString()});
}

assert.strictEqual(status({now: -60, age: 1}).text, "live");
assert.strictEqual(status({now: -60, age: 4}).text, "live · not moved for 4 min");
assert.strictEqual(status({now: -60, age: 3, sharedFor: 2}).text, "last seen 3 min ago", "the share ran out");

// Tracking goes on for a while after the end; then nobody is live, however long they share.
assert.strictEqual(status({now: 9, age: 1}).text, "live");
assert.strictEqual(status({now: 11, age: 2}).text, "last seen 2 min ago");
assert.deepStrictEqual(status({now: 20, age: 11}), {text: "last seen 11 min ago", stale: true});
assert.strictEqual(status({now: -60, age: 2, override: "inactive"}).text, "last seen 2 min ago");
assert.strictEqual(status({now: 60, age: 1, override: "active"}).text, "live");
