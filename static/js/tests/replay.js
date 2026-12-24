/*
 * Checks that the timeline's replay ends where the game is (game/test_timeline.py ReplayTests).
 * Reads {state, events} from stdin: the game's state now, and its events (game/timeline.py).
 * Exits with 1, and what differs, when replaying the events gives another state.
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
globalThis.fetch = () => Promise.reject(new Error("the replay asked the server something"));

const source = ["map.js", "game.js", "timeline.js"]
    .map((name) => fs.readFileSync(path.join(__dirname, "..", name), "utf8")).join("\n");
const {GameLayer, PastLayer, EventHistory, TimeAxis, offscreenMap} = new Function(
    `${source}\nreturn {GameLayer, PastLayer, EventHistory, TimeAxis, offscreenMap};`)();

const {state, events} = JSON.parse(fs.readFileSync(0, "utf8"));
const config = {};
const map = {routePoints: new Map(), bounties: new Map(), challenges: new Map(), setHighlight: nothing};

/** What the map shows of a layer, in an order that does not matter. */
function summary(layer) {
    const sorted = (items) => items.map((item) => JSON.stringify(item)).sort();
    return {
        claims: sorted([...layer.claims].flatMap(([point, teams]) => [...teams].map(([team, amount]) => [point, team, amount]))),
        coins: sorted([...layer.teams.values()].map((team) => [team.name, team.coins, team.pending])),
        points: sorted([...layer.teams.values()].map((team) => [team.name, layer.scoreOf(team.id)])),
        positions: sorted([...layer.positions.values()].map((p) => [p.team, p.latitude, p.longitude])),
        bounties: sorted([...layer.map.bounties.values()].map(({data}) => [data.id, data.name, data.latitude, rewardOf(data)])),
        challenges: sorted([...layer.map.challenges.values()].map(({data}) => [data.id, data.name])),
        plannedMoves: sorted([...layer.plannedMoves.values()].map((move) => [move.id, move.team, move.name])),
        challengeList: sorted([...layer.challengeList.values()].map((c) => [c.id, c.status, [...(c.teams ?? [])].sort()])),
    };
}

function rewardOf(data) {
    return [data.coins ?? null, Boolean(data.doubled)];
}

/** The live layer without drawing. */
class QuietLayer extends GameLayer {
    renderAll() {}
}

const live = new QuietLayer(offscreenMap(map), config);
live.setState(state);
const history = new EventHistory(events);
const untouched = JSON.stringify(events);
const past = new PastLayer(map, config, state);
const end = history.times.at(-1);
past.seek(history.events, history.events.length, end);
const now = summary(live);
assert.deepStrictEqual(summary(past), now, "replaying every event does not give the game as it is now");

// Back and on again, one event at a time, gives the same.
for (let count = events.length; count >= 0; count -= 1) past.seek(history.events, count, end);
assert.deepStrictEqual(summary(past).claims, [], "nobody holds anything before the first event");
for (let count = 0; count <= events.length; count += 1) past.seek(history.events, count, end);
assert.deepStrictEqual(summary(past), now, "going back and on again gives another state");

assert.strictEqual(JSON.stringify(events), untouched, "replaying changes the events, so doing it again gives something else");

// The slider maps every moment there and back, also around a night without events.
const hour = 3600 * 1000;
const axis = new TimeAxis([0, hour / 4, 10 * hour, 10.25 * hour], 0, 10.5 * hour);
assert(axis.length < 1.1 * hour, "a long quiet stretch is squeezed");
for (const time of [0, hour / 8, 5 * hour, 10 * hour, 10.4 * hour, 10.5 * hour]) {
    assert(Math.abs(axis.toTime(axis.toAxis(time)) - time) < 1, `the slider loses ${time}`);
}
