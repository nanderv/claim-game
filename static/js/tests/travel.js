/*
 * Checks travel distances along a map's lines (static/js/travel.js) and how the page words them.
 * Exits with 1, and what is wrong, when one fails. Run by game/test_travel_speed.py.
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

const source = ["map.js", "game.js", "travel.js"]
    .map((name) => fs.readFileSync(path.join(__dirname, "..", name), "utf8")).join("\n");
const {GameLayer, TravelNetwork, durationText} = new Function(
    `${source}\nreturn {GameLayer, TravelNetwork, durationText};`)();

// Places on a grid of kilometres around the equator, where a degree is as long both ways.
const KM = 1 / 111.19493;
const at = (x, y) => ({longitude: x * KM, latitude: y * KM});
const line = (id, ...corners) => ({id, name: `L${id}`, coords: corners.map(([x, y]) => [x * KM, y * KM])});
const stop = (id, x, y, lines = [], neighbours = []) => ({
    id, name: `S${id}`, ...at(x, y), lines: lines.map((n) => ({id: n, name: `L${n}`})), neighbours: neighbours.map((n) => ({id: n}))});

function check(what, network, from, to, km, straight = false) {
    for (const [a, b] of [[from, to], [to, from]]) {
        const way = network.between(a, b);
        assert(Math.abs(way.meters / 1000 - km) < 0.005, `${what}: ${way.meters / 1000} km instead of ${km}`);
        assert.strictEqual(way.straight, straight, what);
    }
}

// Line 1 goes east 3 km, then north 4 km; stops 1 and 2 at its ends are neighbours, 5 km apart.
const corner = line(1, [0, 0], [3, 0], [3, 4]);
const bend = new TravelNetwork([stop(1, 0, 0, [1], [2]), stop(2, 3, 4, [1], [1])], [corner]);
check("round the corner", bend, at(0, 0), at(3, 4), 7);
check("the last bit is straight", bend, at(0, 0), at(3, 5), 8);
check("and so is the first", bend, at(-1, 0), at(3, 5), 9);
check("around one stop", bend, at(0, 0.3), at(0.4, 0), 0.5);
check("on the spot", bend, at(0, 0), at(0, 0), 0);

// A circle line goes the short way round.
const circle = new TravelNetwork([stop(1, 0, 1, [1]), stop(2, 1, 0, [1]), stop(3, 2, 2, [1])],
    [line(1, [0, 0], [2, 0], [2, 2], [0, 2], [0, 0])]);
check("across where the circle closes", circle, at(0, 1), at(1, 0), 2);

// Lines that cross at (1, 0) connect only at a route point.
const [east, north] = [line(1, [0, 0], [2, 0]), line(2, [1, -1], [1, 1])];
const ends = [stop(1, 0, 0, [1]), stop(2, 2, 0, [1]), stop(3, 1, 1, [2]), stop(4, 1, -1, [2])];
check("a change of lines", new TravelNetwork([...ends, stop(5, 1, 0, [1, 2])], [east, north]), at(0, 0), at(1, 1), 2);
// Without one, crossing lines do not meet.
const apart = new TravelNetwork(ends, [east, north]);
assert(apart.between(at(0, 0), at(1, 1)).meters >= 1414, "never shorter than the straight way");

// Where the lines end short of the place, they are followed as far as they go.
check("beyond the end of the line", new TravelNetwork([stop(1, 0, 0, [1]), stop(2, 3, 4, [1]), stop(3, 3, 9)], [corner]),
    at(0, 0), at(3, 9), 12);
check("nothing connects", new TravelNetwork([stop(1, 0, 0), stop(2, 3, 4)], []), at(0, 0), at(3, 4), 5, true);
check("no route points", new TravelNetwork([], [corner]), at(0, 0), at(3, 4), 5, true);
check("neighbours without a line", new TravelNetwork([stop(1, 0, 0, [], [2]), stop(2, 0, 2, [], [1, 3]), stop(3, 2, 2, [], [2])], []),
    at(0, 0), at(2, 2), 4);

// A line in parts: they meet where they share a corner. No stop is listed on it, so it goes by reach.
const parts = {id: 1, name: "L1", coords: [corner.coords.slice(0, 2), corner.coords.slice(1)]};
check("a line in parts", new TravelNetwork([stop(1, 0, 0.03), stop(2, 3, 4)], [parts]), at(0, 0.03), at(3, 4), 7.03);
check("a line without a shape", new TravelNetwork([stop(1, 0, 0, [1]), stop(2, 3, 4, [1])], [{id: 1, name: "L1", coords: []}]),
    at(0, 0), at(3, 4), 5, true);

// A line that goes out and back along another street, past the same stop twice.
const loop = line(1, [0, 0], [1, 0], [1, 3], [2, 3], [2, 0.02], [1, 0.02], [0, 0.02]);
check("a stop passed twice", new TravelNetwork([stop(1, 0, 0, [1]), stop(2, 2, 1, [1])], [loop]), at(0, 0), at(2, 1), 3);

// In words.
const layer = Object.assign(Object.create(GameLayer.prototype), {
    travelSpeed: 14, plannedMoves: new Map(), positions: new Map([[7, at(0, 0)]]),
    map: {routePoints: new Map(bend.routePoints.map((data) => [data.id, {data}])), lines: [{data: corner}]},
});
const noon = new Date(2030, 5, 1, 12).getTime();
assert.strictEqual(layer.travelEstimate(7, at(3, 4), noon), "That's 7.0 km away, which would take 30 minutes.");
assert.strictEqual(layer.travelEstimate(8, at(3, 4), noon), "", "a team that is nowhere yet");
// The time proposed is when the team gets there: from where it is now, or after what it has planned.
const minute = 60000;
layer.now = () => noon + 5000;
assert.strictEqual(layer.suggestedArrival(7, at(3, 4)), noon + 31 * minute, "rounded up to whole minutes");
assert.strictEqual(layer.suggestedArrival(7, at(0, 0)), noon + 5000 + minute, "still to come");
assert.strictEqual(layer.suggestedArrival(8, at(3, 4)), noon + 5000 + 15 * minute, "no estimate");
layer.plannedMoves.set(1, {id: 1, team: 7, at: new Date(noon + 60 * minute).toISOString(), name: "Corner", ...at(3, 4)});
assert.strictEqual(layer.suggestedArrival(7, at(0, 0)), noon + 90 * minute, "after the planned move");
layer.plannedMoves.set(1, {id: 1, team: 7, at: new Date(noon - 60000).toISOString(), name: "Corner", ...at(3, 4)});
assert.match(layer.travelEstimate(7, at(3, 5), noon), /^From Corner, planned for .*, that's 1\.0 km, which would take 4 minutes\.$/);
assert.match(layer.travelEstimate(7, at(3, 4), noon - 120000), /^That's 7\.0 km away/, "planned for after the time picked");
layer.travelSpeed = null;
assert.strictEqual(layer.travelEstimate(7, at(3, 4), noon), "");
assert.deepStrictEqual([1, 59, 60, 65].map(durationText), ["1 minute", "59 minutes", "1 h", "1 h 5 min"]);

// A city's worth of lines stays quick enough for a dialog.
const many = Array.from({length: 40}, (_, n) => line(n, ...Array.from({length: 500}, (_, i) => [i / 20, n / 2 + Math.sin(i) / 50])));
const stops = many.flatMap((_, n) => Array.from({length: 25}, (_, i) => stop(n * 25 + i, i, n / 2, [n], n ? [(n - 1) * 25 + i] : [])));
const started = performance.now();
new TravelNetwork(stops, many).between(at(0, 0), at(24, 19));
console.log(`40 lines, 1000 stops: ${Math.round(performance.now() - started)} ms`);
