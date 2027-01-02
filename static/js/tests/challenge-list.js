/*
 * Checks that every challenge on the list (static/js/map-tools.js) leads to its description:
 * one on the map through its card there, any other through a dialog.
 * Exits with 1, and what is wrong, when one fails. Run by challenges/test_list.py.
 */
"use strict";

const fs = require("node:fs");
const path = require("node:path");
const assert = require("node:assert");

const read = (file) => fs.readFileSync(path.join(__dirname, "..", file), "utf8");

/** As much of a page's element as the list uses. */
class FakeElement {
    constructor(tag) {
        Object.assign(this, {tag, children: [], style: {}, dataset: {}, textContent: "", listeners: {}});
        this.classList = {add: () => {}, toggle: () => {}};
    }
    append(...children) { this.children.push(...children); }
    addEventListener(type, listener) { this.listeners[type] = listener; }
    click() { this.listeners.click(); }
    find(tag) { return this.children.flatMap((c) => [...(c.tag === tag ? [c] : []), ...c.find(tag)]); }
}

const dialogs = [];
const document = {createElement: (tag) => new FakeElement(tag), addEventListener: () => {}};
const note = (text) => Object.assign(new FakeElement("p"), {textContent: text});
const MapTools = new Function("document", "window", "L", "note", "openDialog",
    `${read("map.js")}\n${read("map-tools.js")}\nreturn MapTools;`)(
    document, {}, {}, note, (dialog) => dialogs.push(dialog));

const challenges = [
    {id: 1, code: "1", name: "Statue", description: "Pose like it", status: "open", has_location: true},
    {id: 2, code: "2", name: "Song", description: "Sing\nloudly", status: "open", reward_options: ["5 coins"]},
    {id: 3, code: "3", name: "Shoes", description: "Eat them", status: "won", has_location: true, teams: [7]},
    {id: 4, code: "4", name: "Riddle", description: "", status: "open"},
];
const shownOnMap = [];
const tools = Object.create(MapTools.prototype);
tools.map = {challenges: new Map([[1, {}]]), showPlace: (kind, id) => shownOnMap.push([kind, id])};
tools.layer = {
    challengeList: new Map(challenges.map((c) => [c.id, c])),
    teams: new Map([[7, {name: "Red"}]]),
    attemptNote: () => null, challengeReportActions: () => null,
};

/** Click a challenge's name on the list; the texts of the dialog that opens, if one does. */
function click(id) {
    dialogs.length = 0;
    tools.challengeRow(tools.layer.challengeList.get(id)).find("button")[0].click();
    return dialogs.length ? [dialogs[0].title, ...dialogs[0].body.map((line) => line.textContent)] : null;
}

assert.strictEqual(click(1), null, "its card on the map shows it");
assert.deepStrictEqual(shownOnMap, [["challenge", 1]]);
assert.deepStrictEqual(click(2), ["#2: Song", "Sing\nloudly", "Reward: 5 coins", "Open"]);
assert.deepStrictEqual(click(3), ["#3: Shoes", "Eat them", "Won by Red"], "a won one left the map");
assert.deepStrictEqual(click(4), ["#4: Riddle", "This challenge has no description.", "Open"]);
assert.strictEqual(shownOnMap.length, 1);
