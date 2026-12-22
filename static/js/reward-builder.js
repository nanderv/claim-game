/**
 * Build a reward formula (game/rewards.py) from dropdowns: "3 coins & random quest OR claim Den Haag Centraal".
 *
 * A formula is a list of options (the team gets one), each a list of parts (it gets all of them). Every
 * part is a row: a dropdown of the kinds the game plays with (coins only with coins on, quests only with
 * quests on), then what that kind takes: a number of coins, a quest from the deck, how many quests a
 * random draw shows and keeps, a steal (whom from, and what percentage of their coins), or the route points to claim (tags with a searchable dropdown, and "Pick on
 * the map", as in the goal and quest forms). "+ and" adds a part to an option, "+ or" another option.
 *
 * `new RewardBuilder(element, config, formula, onChange)`: `config` is game.rewards.builder_config.
 * Server-rendered forms (game.forms.RewardWidget) hold the formula as JSON in a hidden input under a
 * [data-reward-builder] element: enhanceRewardBuilders() builds a builder there and keeps the input
 * filled in. The challenge editor builds one in its dialog itself.
 */
"use strict";

(() => {
if (window.RewardBuilder) return; // included by every builder on the page: set up once

class RewardBuilder {
    constructor(element, config, formula = [], onChange = null) {
        this.element = element;
        this.config = config;
        this.kinds = new Map(config.kinds.map((kind) => [kind.key, kind]));
        this.options = RewardBuilder.copy(formula);
        this.onChange = onChange;
        this.disabled = false;
        this.render();
    }

    static copy(formula) {
        return Array.isArray(formula) ? formula.filter(Array.isArray).map((option) => option.map((part) => ({...part}))) : [];
    }

    value() {
        return this.options.filter((option) => option.length > 0);
    }

    setValue(formula) {
        this.options = RewardBuilder.copy(formula);
        this.render();
    }

    setDisabled(disabled) {
        this.disabled = disabled;
        this.render();
    }

    changed() {
        this.preview.textContent = this.text() || "No reward";
        this.onChange?.(this.value());
    }

    /** A new part of the first kind the game plays with. */
    newPart(key = this.config.kinds[0]?.key) {
        return {coins: {kind: "coins", amount: 1}, quest: {kind: "quest", quest: null},
            draw: {kind: "draw", show: 1, keep: 1}, claim: {kind: "claim", route_points: []},
            steal: {kind: "steal", from: "everyone", percent: 10}}[key] ?? {kind: key};
    }

    render() {
        const box = el("div", "flex flex-col gap-2");
        if (this.options.length === 0) {
            box.append(el("p", "text-sm opacity-70", "No reward."));
        }
        this.options.forEach((option, index) => {
            if (index > 0) box.append(el("div", "divider my-0 text-xs font-semibold", "OR"));
            box.append(this.optionBox(option, index));
        });
        const add = button(this.options.length === 0 ? "+ Add a reward" : "+ or", () => {
            this.options.push([this.newPart()]);
            this.render();
            this.changed();
        });
        add.title = "Another option: the team gets one of the options";
        add.disabled = this.disabled || this.config.kinds.length === 0;
        box.append(add);
        if (this.config.kinds.length === 0) {
            box.append(el("p", "text-sm opacity-70", "This game plays with nothing a reward can give."));
        }
        this.preview = el("p", "text-sm font-semibold");
        box.append(this.preview);
        this.element.replaceChildren(box);
        // The selects are enhanced where they are in the page; a builder made for a dialog is put in
        // the page just after, so look again once it is.
        const enhance = () => {
            window.enhanceTagSelects?.();
            window.enhanceRoutePointMaps?.();
        };
        enhance();
        setTimeout(enhance);
        this.preview.textContent = this.text() || "No reward";
    }

    optionBox(option, index) {
        const box = el("div", "rounded-box border border-base-300 p-2 flex flex-col gap-2");
        if (this.options.length > 1) {
            const head = el("div", "flex items-center justify-between text-xs opacity-70");
            head.append(el("span", "", `Option ${index + 1}`));
            box.append(head);
        }
        option.forEach((part, partIndex) => {
            if (partIndex > 0) box.append(el("span", "text-xs opacity-60 -my-1", "&"));
            box.append(this.partRow(option, part, partIndex, index));
        });
        const and = button("+ and", () => {
            option.push(this.newPart());
            this.render();
            this.changed();
        });
        and.title = "Something else the team gets with this option";
        and.disabled = this.disabled;
        box.append(and);
        return box;
    }

    partRow(option, part, partIndex, optionIndex) {
        const row = el("div", "flex flex-wrap items-start gap-2");
        const kind = el("select", "select select-sm w-40");
        kind.setAttribute("aria-label", "Kind of reward");
        const known = this.kinds.has(part.kind);
        for (const k of this.config.kinds) kind.append(new Option(k.label, k.key, false, k.key === part.kind));
        if (!known) kind.append(new Option(`${part.kind} (off in this game)`, part.kind, false, true));
        kind.disabled = this.disabled;
        kind.addEventListener("change", () => {
            option[partIndex] = this.newPart(kind.value);
            this.render();
            this.changed();
        });
        const controls = el("div", "flex-1 min-w-48 flex flex-col gap-1");
        controls.append(...this.controls(part));
        const remove = button("✕", () => {
            option.splice(partIndex, 1);
            if (option.length === 0) this.options.splice(optionIndex, 1);
            this.render();
            this.changed();
        }, "btn-ghost");
        remove.setAttribute("aria-label", "Remove this part");
        remove.disabled = this.disabled;
        row.append(kind, controls, remove);
        return row;
    }

    controls(part) {
        const config = this.kinds.get(part.kind) ?? {};
        if (part.kind === "coins") {
            const input = el("input", "input input-sm w-28");
            input.type = "number";
            input.step = "1";
            input.value = part.amount ?? "";
            input.setAttribute("aria-label", this.config.terms.coins);
            input.disabled = this.disabled;
            input.addEventListener("input", () => {
                part.amount = input.value.trim() === "" ? null : Number(input.value);
                this.changed();
            });
            return [input];
        }
        if (part.kind === "quest") {
            const select = el("select", "select select-sm w-full");
            select.setAttribute("aria-label", "Quest");
            select.append(new Option("Pick a quest…", "", false, part.quest == null));
            const quests = config.quests ?? [];
            for (const quest of quests) select.append(new Option(quest.label, String(quest.id), false, quest.id === part.quest));
            if (part.quest != null && !quests.some((q) => q.id === part.quest)) {
                select.append(new Option("A quest that left the deck", String(part.quest), false, true));
            }
            select.disabled = this.disabled;
            select.addEventListener("change", () => {
                part.quest = select.value ? Number(select.value) : null;
                this.changed();
            });
            return [select];
        }
        if (part.kind === "draw") {
            const row = el("div", "flex items-center gap-2 text-sm");
            const number = (key, label) => {
                const input = el("input", "input input-sm w-16");
                input.type = "number";
                input.min = "1";
                input.max = "20";
                input.value = part[key] ?? 1;
                input.setAttribute("aria-label", label);
                input.disabled = this.disabled;
                input.addEventListener("input", () => {
                    part[key] = Number(input.value) || 1;
                    this.changed();
                });
                return input;
            };
            row.append("Draw", number("show", "Quests the draw shows"), "keep", number("keep", "Quests the team keeps"));
            return [row];
        }
        if (part.kind === "steal") {
            // A percentage of the other teams' coins (game/rewards.py StealReward), never a number of coins.
            const row = el("div", "flex flex-wrap items-center gap-2 text-sm");
            const percent = el("input", "input input-sm w-20");
            percent.type = "number";
            percent.min = "1";
            percent.max = "100";
            percent.step = "1";
            percent.value = part.percent ?? "";
            percent.setAttribute("aria-label", `Percentage of their ${this.config.terms.coins}`);
            percent.disabled = this.disabled;
            percent.addEventListener("input", () => {
                part.percent = percent.value.trim() === "" ? null : Number(percent.value);
                this.changed();
            });
            const whom = el("select", "select select-sm");
            whom.setAttribute("aria-label", "Whom to steal from");
            for (const [key, label] of config.from ?? []) whom.append(new Option(label, key, false, key === part.from));
            whom.disabled = this.disabled;
            whom.addEventListener("change", () => {
                part.from = whom.value;
                this.changed();
            });
            row.append(percent, el("span", "font-semibold", "%"), el("span", "", `of their ${this.config.terms.coins}`),
                whom);
            const hint = el("p", "text-xs opacity-70", "A percentage (1–100) of what they have, rounded down; "
                + `${this.config.terms.coins} still pending are left out.`);
            return [row, hint];
        }
        if (part.kind === "claim") {
            const wrapper = el("div");
            wrapper.dataset.tagSelect = "";
            const select = el("select", "select w-full h-auto bg-none py-1");
            select.multiple = true;
            select.id = `reward-claim-${RewardBuilder.nextId++}`;
            select.setAttribute("aria-label", `${this.config.terms.route_point} to claim`);
            if (config.map_url) select.dataset.routePointMap = config.map_url;
            // Each choice holds the keys of the route points of its name (game/places.py).
            const choices = config.route_points ?? [];
            const picked = part.route_points ?? [];
            const holds = (value) => RewardBuilder.keysOf(value).some((key) => picked.includes(key));
            for (const [value, name] of choices) select.append(new Option(name, value, false, holds(value)));
            const offered = new Set(choices.flatMap(([value]) => RewardBuilder.keysOf(value)));
            for (const key of picked.filter((k) => !offered.has(k))) {
                select.append(new Option(`${config.names?.[key] ?? key} (not on the map)`, key, false, true));
            }
            // Option(..., selected) only sets the default; make the selection the value too.
            for (const option of select.options) option.selected = holds(option.value);
            select.disabled = this.disabled;
            select.addEventListener("change", () => {
                const keys = Array.from(select.selectedOptions, (o) => RewardBuilder.keysOf(o.value)).flat();
                part.route_points = [...new Set(keys)];
                this.changed();
            });
            wrapper.append(select);
            return [wrapper];
        }
        if (part.kind === "claim_any") {
            return [el("p", "text-sm opacity-70", `The team picks the ${this.config.terms.route_point} on the map.`)];
        }
        return [el("p", "text-sm opacity-70", "This game no longer plays with this.")];
    }

    /** The keys a choice's value holds: keys joined by spaces, or a name from before keys as it is. */
    static keysOf(value) {
        const keys = value.split(" ");
        return keys.every((key) => RewardBuilder.KEY.test(key)) ? keys : [value];
    }

    /** The names of the route points with these keys, each once. */
    routePointNames(keys) {
        const config = this.kinds.get("claim") ?? {};
        const names = keys.map((key) => (config.route_points ?? []).find(([value]) =>
            RewardBuilder.keysOf(value).includes(key))?.[1] ?? config.names?.[key] ?? key);
        return [...new Set(names)];
    }

    /** The formula in words, as game/rewards.py `text` writes it (quests by name). */
    text() {
        const terms = this.config.terms;
        const part = (p) => {
            if (p.kind === "coins") return `${p.amount ?? "?"} ${Math.abs(p.amount) === 1 ? terms.coin : terms.coins}`;
            if (p.kind === "quest") {
                const quest = (this.kinds.get("quest")?.quests ?? []).find((q) => q.id === p.quest);
                return quest ? `quest “${quest.label}”` : "a quest";
            }
            if (p.kind === "draw") {
                if (p.show === p.keep) return p.keep === 1 ? "random quest" : `${p.keep} random quests`;
                return `random quest${p.keep === 1 ? "" : "s"} (draw ${p.show}, keep ${p.keep})`;
            }
            if (p.kind === "claim") return `claim ${this.routePointNames(p.route_points ?? []).join(", ") || "…"}`;
            if (p.kind === "claim_any") return `claim a ${terms.route_point} of your choice`;
            if (p.kind === "steal") {
                const whose = {everyone: "every other team's", wealthiest: "the wealthiest team's",
                    random: "a random team's"}[p.from] ?? "a team's";
                return `steal ${p.percent ?? "?"}% of ${whose} ${terms.coins}${p.from === "picked" ? " (pick the team)" : ""}`;
            }
            return p.kind;
        };
        // Parts of a kind the game does not play with give nothing, so they are left out.
        const shown = (option) => option.filter((p) => this.kinds.has(p.kind)).map(part).join(" & ") || "nothing";
        return this.value().map(shown).join(" OR ");
    }
}
RewardBuilder.nextId = 1;
// A place key (game/places.py).
RewardBuilder.KEY = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;

function el(tag, className = "", text = "") {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text) node.textContent = text;
    return node;
}

function button(label, onClick, kind = "btn-outline") {
    const node = el("button", `btn btn-xs ${kind} self-start`, label);
    node.type = "button";
    node.addEventListener("click", onClick);
    return node;
}

/** Build a builder in every [data-reward-builder] of the page that has none yet. */
function enhanceRewardBuilders() {
    for (const box of document.querySelectorAll("[data-reward-builder]:not([data-enhanced])")) {
        box.dataset.enhanced = "";
        const input = box.querySelector("input[type=hidden]");
        const config = JSON.parse(box.dataset.config);
        let formula = [];
        try {
            formula = JSON.parse(input.value || "[]");
        } catch {
            formula = [];
        }
        const holder = el("div");
        box.append(holder);
        box.builder = new RewardBuilder(holder, config, formula, (value) => {
            input.value = JSON.stringify(value);
            input.dispatchEvent(new Event("change", {bubbles: true}));
        });
    }
}
window.RewardBuilder = RewardBuilder;
window.enhanceRewardBuilders = enhanceRewardBuilders;
if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", enhanceRewardBuilders);
else enhanceRewardBuilders();
})();
