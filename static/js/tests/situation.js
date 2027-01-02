/*
 * Checks which place the situation card (static/js/situation.js) calls nearby.
 * Exits with 1, and what is wrong, when one fails. Run by game/test_situation.py.
 */
"use strict";

const fs = require("node:fs");
const path = require("node:path");
const assert = require("node:assert");

const source = fs.readFileSync(path.join(__dirname, "..", "situation.js"), "utf8");
// Places lie on a line here, `latitude` being metres along it.
const distanceMeters = (a, b) => Math.abs(a.latitude - b.latitude);
const SituationCard = new Function("distanceMeters", `${source}\nreturn SituationCard;`)(distanceMeters);

/** A card for a team at `team` metres (null: no position), without its page. */
function cardAt(team, {routePoints = {}, bounties = {}, claimDistance = 50} = {}) {
    const places = (spots) => new Map(Object.entries(spots).map(([id, latitude]) => [id, {data: {latitude}}]));
    const kinds = {route_point: places(routePoints), bounty: places(bounties), challenge: new Map()};
    const card = Object.create(SituationCard.prototype);
    card.nearby = null;
    card.map = {placesOf: (kind) => kinds[kind], leaflet: {getCenter: () => ({lat: 0, lng: 0})}};
    card.layer = {myTeam: 1, positions: new Map(), claimRules: {max_distance_m: claimDistance}};
    card.at = (latitude) => {
        card.layer.positions.set(1, {latitude});
        return card.nearbyPlace()?.id ?? null;
    };
    if (team !== null) card.layer.positions.set(1, {latitude: team});
    return card;
}

// A route point counts as nearby up to ten times its radius.
const one = cardAt(null, {routePoints: {a: 0}});
assert.strictEqual(one.at(500), "a");
assert.strictEqual(one.at(501), null);
assert.strictEqual(one.at(400), "a", "back in reach");
assert.strictEqual(cardAt(null, {routePoints: {a: 0}, claimDistance: 100}).at(1000), "a", "follows the claim distance");

// Only route points have a radius, and only a team can be far away.
assert.strictEqual(cardAt(null, {bounties: {b: 0}}).at(3000), "b");
assert.strictEqual(cardAt(null, {routePoints: {a: 9000}}).nearbyPlace().id, "a", "without a position");
assert.strictEqual(cardAt(0).nearbyPlace(), null, "an empty map");

// Halfway between two it keeps to the one it showed, until the other is clearly closer or reached.
const two = cardAt(null, {routePoints: {a: 0, b: 600}});
assert.deepStrictEqual([290, 310, 290, 320].map(two.at), ["a", "a", "a", "a"]);
assert.deepStrictEqual([400, 310, 290].map(two.at), ["b", "b", "b"]);
const close = cardAt(null, {routePoints: {a: 0, b: 105}});
assert.deepStrictEqual([40, 54, 56, 52].map(close.at), ["a", "a", "b", "b"]);

// One that gets too far away makes room at once for another that is in reach.
const apart = cardAt(null, {routePoints: {a: 0, b: 990}});
assert.deepStrictEqual([490, 501].map(apart.at), ["a", "b"]);
