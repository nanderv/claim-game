/*
 * QuestPanel: the Quests part of the Missions view, or of the helpdesk's view
 * (game/templates/game_view.html; quests/, how they play: quests/play.py).
 *
 * - A player sees their team's hand: each quest with how far the team is with it and a
 *   "Play" button once it is done, the quests it played, and "Buy a draw" when the game
 *   sells them. Missions' Now part counts the quests ready to play (`ready`). A quest done only
 *   with claims the helpdesk has not checked yet (`waiting`) asks the team whether it is
 *   sure first; the helpdesk then hears of it (`quest.unchecked`, a note for it here).
 * - A draw to pick from waits with the rewards to pick (GameLayer.setPick), and opens in
 *   a modal with the cards to pick.
 * - The helpdesk sees every team's hand and hands out quests: a specific one, or a
 *   random draw for the team to pick from.
 * - In a game whose quests score at the end (data.scoring "end") nobody plays them:
 *   the helpdesk's "End game" button scores every quest that is done then, and
 *   the rest show with an "Unfinished" stamp.
 * - In a game whose quests score by themselves (data.scoring "auto") nobody plays them
 *   either: each scores once it is done with claims the helpdesk has checked.
 *
 * Quests show as playing cards (questCard) in a row that scrolls sideways: what the
 * quest asks, its description and its points. Pointing at a quest lights up on the
 * map what it is about (highlight.js).
 * - Spectators who see every team see the hands; others see nothing of them.
 *
 * The hands differ per viewer and follow the claims, so the panel loads them from
 * the server (config.questsUrl) and again whenever a quest event or a claim comes in.
 */
"use strict";

const QUEST_RELOAD_MS = 800; // claims come in bursts: reload once they settle
// Claims change the hands; the helpdesk checking them (a flag, pending coins, a review) changes what waits.
const QUEST_RELOAD_EVENTS = new Set(["route_point.claim", "route_point.unclaim", "game.reset", "claim.flag",
    "claim.flag_resolved", "team.coins", "coins.review", "coins.review_resolved"]);

class QuestPanel {
    constructor(layer, config) {
        this.layer = layer;
        this.config = config;
        this.data = null;
        this.timer = null;
        this.panel = document.getElementById("quests-body");
        this.ready = 0; // quests the team can play now
        // Draws and notes already told about: the request result and the stream can both bring one.
        this.told = new Set();

        document.addEventListener("game:event", (e) => {
            const type = e.detail.event_type;
            if (type === "quest.unchecked") this.tellUnchecked(e.detail);
            if (type === "quest.offer_dropped") this.tellDropped(e.detail);
            if (type.startsWith("quest.") || QUEST_RELOAD_EVENTS.has(type)) this.reload();
        });
        // The stream was lost and the page loaded the state again: so may the hands have changed.
        document.addEventListener("game:state", () => this.reload());
        this.load();
    }

    /** The team this viewer plays for, or null (the helpdesk, spectators). */
    get myTeam() {
        return this.layer.isHelpdesk ? null : this.layer.myTeam;
    }

    /** Whether the quests score when the helpdesk ends the game, rather than when a team plays one. */
    get atEnd() {
        return this.data?.scoring === "end";
    }

    /** Whether the quests score by themselves once they are done. */
    get byThemselves() {
        return this.data?.scoring === "auto";
    }

    reload() {
        clearTimeout(this.timer);
        this.timer = setTimeout(() => this.load(), QUEST_RELOAD_MS);
    }

    async load() {
        try {
            const response = await fetch(this.config.questsUrl, {credentials: "same-origin"});
            if (!response.ok || !isJson(response)) return;
            this.data = await response.json();
        } catch (error) {
            console.warn(error);
            return;
        }
        this.syncPick();
        this.render();
    }

    /**
     * The team's draw waits with its rewards to pick (GameLayer.setPick) until it picked. Draws that
     * came while it had one open wait in line behind it (quests/play.py `draw`), one at a time.
     */
    syncPick() {
        const hand = this.data?.enabled && this.myTeam !== null ? this.data.teams[this.myTeam] : null;
        const offer = hand?.offer;
        if (!offer) {
            this.layer.setPick("quests", null);
            return;
        }
        const title = `Quest draw: keep ${offer.pick} of ${offer.quests.length}`;
        const waiting = hand.waiting_offers ?? 0;
        this.layer.setPick("quests", {title, label: offer.pick > 1 ? "Pick quests" : "Pick a quest",
            onClick: () => this.openOffer(offer),
            note: waiting ? `${waiting} more ${waiting === 1 ? "draw comes" : "draws come"} after this one.` : null});
        if (!this.told.has(`offer:${offer.id}`)) {
            this.told.add(`offer:${offer.id}`);
            showToast(`${title}.`, {seconds: 8});
        }
    }

    /** For the team: a draw that waited its turn found no quest left, so it never came. */
    tellDropped(event) {
        if (this.layer.isHelpdesk || event.event_content?.team !== this.myTeam || this.told.has(`event:${event.id}`)) return;
        this.told.add(`event:${event.id}`);
        showToast("A quest draw that waited its turn never came: no quest was left for you.",
            {kind: "alert-warning", seconds: 10});
    }

    /** For the helpdesk: a team played a quest that rests on claims it has not checked yet. */
    tellUnchecked(event) {
        if (!this.layer.isHelpdesk || this.told.has(`event:${event.id}`)) return;
        this.told.add(`event:${event.id}`);
        const content = event.event_content ?? {};
        const team = this.layer.teams.get(content.team)?.name ?? "A team";
        showToast(`${team} completed ${questTitle(content.quest ?? {})} on unchecked claims: `
            + `${(content.claims ?? []).map((c) => c.name).join(", ")}.`, {kind: "alert-warning", seconds: 12});
    }

    render() {
        if (this.data?.enabled) {
            // How many quests your team can play now, for Missions' Now part. Quests that score
            // by themselves or at the end leave the team nothing to do.
            const mine = this.myTeam !== null ? this.data.teams[this.myTeam] : null;
            const done = mine && !this.data.ended ? mine.held.filter((q) => q.progress.met).length : 0;
            this.ready = this.atEnd || this.byThemselves ? 0 : done;
            document.dispatchEvent(new CustomEvent("missions:changed"));
        }
        if (!this.panel) return;
        if (!this.data?.enabled) {
            this.panel.replaceChildren(questNote("This game has no quests now."));
            return;
        }
        // Viewers who see no hand (spectators who do not watch every team) see nothing of them.
        if (this.myTeam === null && Object.keys(this.data.teams ?? {}).length === 0) {
            this.panel.replaceChildren(questNote("The teams' quests are secret."));
            return;
        }
        const body = this.myTeam !== null ? this.teamView(this.myTeam) : this.overview();
        this.panel.replaceChildren(...body);
        dropStaleHighlight(this.layer);
    }

    /** A player's own hand. */
    teamView(teamId) {
        const hand = this.data.teams[teamId];
        if (!hand) return [questNote("Your team has no quests.")];
        const parts = [];
        if (this.data.ended) parts.push(questNote("The game has ended: the quests you had done scored."));
        else if (this.atEnd) parts.push(questNote("Your quests score when the game ends: those you have done then."));
        else if (this.byThemselves) parts.push(questNote("Your quests score by themselves once you have done them."));
        if (!this.data.ended) {
            parts.push(questHeading("Your quests"));
            if (hand.held.length === 0) parts.push(questNote("None in your hand."));
            else parts.push(cardRow(hand.held.map((tq) => this.heldCard(tq))));
        }
        if (hand.played.length > 0) {
            parts.push(questHeading(this.atEnd ? "Scored" : "Played"));
            for (const tq of hand.played) parts.push(questNote(`✓ ${questTitle(tq.quest)}`));
        }
        if (hand.unfinished.length > 0) {
            parts.push(questHeading("Unfinished"));
            parts.push(cardRow(hand.unfinished.map((tq) => questCard(tq.quest, {stamp: "Unfinished"}))));
        }
        if (this.data.buy_price != null && !this.data.ended) parts.push(this.buyRow(hand));
        return parts;
    }

    heldCard(tq) {
        const progress = textElement("div", `${Math.min(tq.progress.have, tq.progress.need)} of ${tq.progress.need}`);
        progress.className = tq.progress.met ? "text-success text-xs flex-1" : "opacity-70 text-xs flex-1";
        const footer = document.createElement("div");
        footer.className = "flex items-center gap-2";
        footer.append(progress);
        const waiting = tq.waiting ?? [];
        footer.append(showOnMapButton(this.layer, questSpec(tq.quest), this.myTeam, questTitle(tq.quest)));
        const card = questCard(tq.quest, {footer});
        highlightOnHover(card, this.layer, questSpec(tq.quest), this.myTeam);
        if (waiting.length > 0) {
            // Done, but only with claims the helpdesk may still turn around.
            const note = textElement("p", `⏳ Waiting for the helpdesk to check ${waiting.map((c) => c.name).join(", ")}`);
            note.className = "text-warning text-xs";
            note.title = waiting.map(uncheckedText).join("\n");
            footer.before(note);
        }
        if (this.atEnd) {
            // Nobody plays it: it scores at the end if it is done then.
            progress.title = "Scores when the game ends if it is done then";
            return card;
        }
        if (this.byThemselves) {
            progress.title = "Scores by itself once it is done";
            return card;
        }
        const open = this.layer.isOpen();
        const play = button("Play", tq.progress.met && open ? () => this.play(tq) : null, "btn-primary");
        play.classList.replace("btn-sm", "btn-xs");
        play.title = !open ? this.layer.closedText() : !tq.progress.met ? "Not done yet"
            : waiting.length ? "Score this quest: it rests on claims the helpdesk has not checked yet" : "Score this quest";
        footer.append(play);
        return card;
    }

    /** A draw, in a modal: its quests as cards, of which the team picks some by tapping them. */
    async openOffer(offer) {
        const chosen = new Set();
        let keep = null;
        const cards = offer.quests.map((quest) => {
            const card = questCard(quest, {onClick: () => {
                if (chosen.has(quest.id)) {
                    chosen.delete(quest.id);
                } else if (offer.pick === 1) {
                    // One to keep: tapping another swaps it.
                    chosen.clear();
                    chosen.add(quest.id);
                } else if (chosen.size < offer.pick) {
                    chosen.add(quest.id);
                }
                update();
            }});
            card.dataset.quest = quest.id;
            // Bigger than in the panel: the modal has the room.
            card.classList.replace("w-36", "w-44");
            return card;
        });
        const update = () => {
            for (const card of cards) {
                const picked = chosen.has(Number(card.dataset.quest));
                setCardPicked(card, picked);
                card.disabled = !picked && offer.pick > 1 && chosen.size >= offer.pick;
            }
            if (!keep) return;
            keep.disabled = chosen.size !== offer.pick;
            keep.textContent = offer.pick > 1 ? `Keep ${chosen.size} of ${offer.pick}` : "Keep";
        };
        const grid = document.createElement("div");
        grid.className = "flex flex-wrap justify-center gap-3";
        grid.append(...cards);
        const intro = textElement("p", offer.pick > 1
            ? `Tap the ${offer.pick} quests you want to keep; the others go back to the deck.`
            : "Tap the quest you want to keep; the others go back to the deck.");
        intro.className = "opacity-70 text-sm";
        const ids = await openDialog({
            title: `Pick ${offer.pick} of these ${offer.quests.length} quests`,
            body: [intro, grid],
            wide: true,
            actions: [{label: "Later", value: () => null},
                {label: "Keep", primary: true, ref: (b) => { keep = b; update(); },
                    value: () => (chosen.size === offer.pick ? [...chosen] : undefined)}],
        });
        if (ids) await this.pick(offer, ids);
    }

    buyRow(hand) {
        const row = document.createElement("div");
        row.className = "mt-3 flex items-center gap-2";
        const price = this.data.buy_price;
        const coins = this.layer.teams.get(this.myTeam)?.coins ?? 0;
        const reason = hand.offer ? "Pick from your draw first."
            : hand.left === 0 ? "You got every quest in the deck."
            : coins < price ? `Not enough ${term("coins")}.`
            : !this.layer.isOpen() ? this.layer.closedText() : "";
        const text = textElement("span", `Draw ${this.data.buy_draw}, keep ${this.data.buy_pick}: ${coinsText(price)}`);
        text.className = "flex-1 opacity-70";
        const buy = button("Buy", reason ? null : () => this.buy(), "btn-ghost");
        buy.classList.replace("btn-sm", "btn-xs");
        buy.title = reason || "Buy a draw";
        row.append(text, buy);
        return row;
    }

    /** Every team's hand: for the helpdesk, with buttons to hand quests out. */
    overview() {
        const parts = [];
        if (this.atEnd) parts.push(this.endRow());
        for (const team of [...this.layer.teams.values()].sort((a, b) => a.name.localeCompare(b.name))) {
            const hand = this.data.teams[team.id];
            if (!hand) continue;
            const block = document.createElement("div");
            block.className = "mt-2";
            const head = document.createElement("div");
            head.className = "flex items-center gap-2";
            const swatch = document.createElement("span");
            swatch.className = "inline-block w-3 h-3 rounded-full shrink-0";
            swatch.style.backgroundColor = team.color;
            const name = textElement("strong", team.name);
            name.className = "flex-1 truncate";
            head.append(swatch, name);
            if (this.layer.isHelpdesk) {
                const ended = this.data.ended;
                const give = button("Give", hand.left > 0 && !ended ? () => this.give(team) : null, "btn-ghost");
                const draw = button("Draw", hand.left > 0 && !ended ? () => this.draw(team) : null, "btn-ghost");
                for (const b of [give, draw]) b.classList.replace("btn-sm", "btn-xs");
                give.title = "Give a specific quest";
                draw.title = hand.offer ? "A random draw, after the one the team still has to pick from"
                    : "A random draw for the team to pick from";
                head.append(give, draw);
            }
            block.append(head);
            for (const tq of hand.held) {
                const line = questNote(`${questTitle(tq.quest)} · ${Math.min(tq.progress.have, tq.progress.need)}/${tq.progress.need}`
                    + (tq.progress.met ? " ✓" : "") + (tq.waiting?.length ? " ⏳" : ""));
                line.title = [questAsks(tq.quest), ...(tq.waiting ?? []).map(uncheckedText)].join("\n");
                highlightOnHover(line, this.layer, questSpec(tq.quest), team.id);
                line.classList.add("flex", "items-center", "gap-1");
                line.append(showOnMapButton(this.layer, questSpec(tq.quest), team.id, `${questTitle(tq.quest)}: ${team.name}`));
                block.append(line);
            }
            for (const tq of hand.played) block.append(questNote(`${this.atEnd ? "Scored" : "Played"}: ${questTitle(tq.quest)}`));
            for (const tq of hand.unfinished) {
                const line = questNote(`${questTitle(tq.quest)} `);
                line.append(unfinishedBadge());
                block.append(line);
            }
            if (hand.offer) {
                const waiting = hand.waiting_offers ?? 0;
                block.append(questNote(`Picking ${hand.offer.pick} of ${hand.offer.quests.length} drawn`
                    + (waiting ? ` (${waiting} more ${waiting === 1 ? "draw" : "draws"} waiting)` : "")));
            }
            if (hand.held.length + hand.played.length + hand.unfinished.length === 0 && !hand.offer) {
                block.append(questNote("No quests."));
            }
            parts.push(block);
        }
        return parts;
    }

    /** For the helpdesk of a game whose quests score at the end: the button that ends them, or that they have. */
    endRow() {
        if (this.data.ended) return questNote("The game has ended: the quests that were done scored.");
        if (!this.layer.isHelpdesk) return questNote("Quests score when the helpdesk ends the game.");
        const row = document.createElement("div");
        row.className = "flex items-center gap-2 mb-1 p-2 rounded bg-base-200";
        const text = textElement("span", "Quests score when you end the game.");
        text.className = "flex-1 opacity-70";
        const end = button("End game", () => this.end(), "btn-warning");
        end.classList.replace("btn-sm", "btn-xs");
        end.title = "Score every quest that is done now; stamp the rest unfinished";
        if (this.layer.isOpen() && !this.layer.alwaysOpen) end.title += " (the game is still running)";
        row.append(text, end);
        return row;
    }

    async end() {
        const body = [textElement("p", "Every team scores the quests it holds what they ask now. The others are stamped "
            + "unfinished, and no more quests are handed out, drawn, bought or picked. This cannot be undone.")];
        // Ending does not stop the game: players could still claim, and what they finish after it scores nothing.
        // A simulated game without a clock is always open, so there it would warn every time.
        const running = this.layer.isOpen() && !this.layer.alwaysOpen;
        if (running) {
            const warning = textElement("p", "The game is still running: players can still claim, and quests they "
                + "finish after this do not score. Switch the game off first to stop play at the same moment.");
            warning.className = "alert alert-warning mt-3 text-sm";
            warning.setAttribute("role", "alert");
            body.push(warning);
        }
        const sure = await openDialog({
            title: "End the game?",
            body,
            actions: [{label: "Cancel", value: () => false},
                {label: running ? "End anyway" : "End game", primary: true, value: () => true}],
        });
        if (sure && await this.layer.post(`${this.config.questBaseUrl}end`, new URLSearchParams())) this.load();
    }

    async play(tq) {
        const body = new URLSearchParams();
        if (tq.waiting?.length) {
            if (!await this.confirmUnchecked(tq.quest, tq.waiting)) return;
            body.set("unchecked_ok", "1");
        }
        const url = `${this.config.questBaseUrl}${tq.id}/play`;
        let again = false;
        let result = await this.layer.post(url, body, async (refusal) => {
            // The page did not know yet: a claim became unchecked since it loaded the hand.
            if (refusal.reason !== "unchecked") return false;
            again = await this.confirmUnchecked(tq.quest, refusal.claims ?? []);
            return true;
        });
        if (again) {
            body.set("unchecked_ok", "1");
            result = await this.layer.post(url, body);
        }
        if (result) {
            this.layer.apply(result);
            this.load();
        }
    }

    /** Ask the team whether to play a quest that rests on claims the helpdesk has not checked yet. */
    async confirmUnchecked(quest, claims) {
        const list = document.createElement("ul");
        list.className = "list-disc ps-5 text-sm";
        for (const claim of claims) list.append(textElement("li", uncheckedText(claim)));
        return await openDialog({
            title: "Are you sure?",
            body: [
                textElement("p", `${questTitle(quest)} is done only with claims the helpdesk has not checked yet:`),
                list,
                textElement("p", "If you play it now, the helpdesk is told, and may still turn those claims down. "
                    + "You can also wait until it has checked them."),
            ],
            actions: [{label: "Wait", value: () => false}, {label: "Play anyway", primary: true, value: () => true}],
        }) === true;
    }

    async pick(offer, ids) {
        const body = new URLSearchParams({offer: offer.id});
        for (const id of ids) body.append("quest", id);
        if (await this.layer.post(`${this.config.questBaseUrl}pick`, body)) this.load();
    }

    async buy() {
        const sure = await openDialog({
            title: "Buy a draw?",
            body: [textElement("p", `You pay ${coinsText(this.data.buy_price)}, see ${this.data.buy_draw} quests you don't hold yet and keep ${this.data.buy_pick}.`)],
            actions: [{label: "Cancel", value: () => false}, {label: "Buy", primary: true, value: () => true}],
        });
        if (sure && await this.layer.post(`${this.config.questBaseUrl}buy`, new URLSearchParams())) this.load();
    }

    async give(team) {
        const held = new Set([...this.data.teams[team.id].held, ...this.data.teams[team.id].played].map((tq) => tq.quest.id));
        let chosen = null;
        const cards = this.data.deck.filter((q) => !held.has(q.id)).map((quest) => {
            const card = questCard(quest, {onClick: () => {
                chosen = quest.id;
                for (const other of cards) setCardPicked(other, other === card);
            }});
            highlightOnHover(card, this.layer, questSpec(quest), team.id);
            return card;
        });
        const questId = await openDialog({
            title: `Give ${team.name} a quest`,
            body: [cardRow(cards)],
            actions: [{label: "Cancel", value: () => null}, {label: "Give", primary: true, value: () => chosen ?? undefined}],
        });
        this.layer.map.setHighlight([]);
        if (!questId) return;
        const body = new URLSearchParams({team: team.id, quest: questId});
        if (await this.layer.post(`${this.config.questBaseUrl}give`, body)) this.load();
    }

    async draw(team) {
        const number = (value) => {
            const input = document.createElement("input");
            input.type = "number";
            input.min = "1";
            input.step = "1";
            input.value = value;
            input.className = "input input-sm w-full";
            return input;
        };
        const shown = number(this.data.give_draw);
        const keep = number(this.data.give_pick);
        const answer = await openDialog({
            title: `A random draw for ${team.name}`,
            body: [dialogField("Quests shown", shown), dialogField("Quests kept", keep)],
            actions: [{label: "Cancel", value: () => null}, {label: "Draw", primary: true, value: () => ({shown: shown.value, pick: keep.value})}],
        });
        if (!answer) return;
        const body = new URLSearchParams({team: team.id, ...answer});
        if (await this.layer.post(`${this.config.questBaseUrl}draw`, body)) this.load();
    }
}

/** An unchecked claim a quest rests on, and why the helpdesk has yet to check it (game/holdings.py). */
function uncheckedText({name, why}) {
    const reasons = {
        location: "your GPS did not back up the claim",
        pending_coins: `paid with pending ${term("coins")}`,
        review: `paid with ${term("coins")} the helpdesk turned down`,
    };
    return `${name}: ${reasons[why] ?? "not checked yet"}`;
}

/** A quest's name, or what it asks, in the game's words (quests/specs.py). */
function questTitle(quest) {
    return quest.name || questAsks(quest);
}

function questAsks({spec, count, targets, destinations = [], lists = []}) {
    const points = term(count === 1 ? "route_point" : "route_points");
    const named = (one, many) => `${targets.length === 1 ? one : many} ${targets.join(", ")}`;
    switch (spec) {
        case "cluster": return `Hold ${count} connected ${points}`;
        case "snake": return `Hold a snake of ${count} ${points}, none twice`;
        case "zones": return `Hold ${term("route_points")} in ${count} zones`;
        case "big_zones": return `Hold ${term("route_points")} in ${count} big zones`;
        case "interchanges": return `Hold ${count} ${points} with more than one line`;
        case "lines": return `Hold ${term("route_points")} on ${count} different lines`;
        case "route_points": return `Hold ${count} ${points}`;
        case "line": return `Hold ${count ? `${count} ${points}` : `every ${term("route_point")}`} on ${named("line", "lines")}`;
        case "zone": return `Hold ${count ? `${count} ${points}` : `every ${term("route_point")}`} in ${named("zone", "zones")}`;
        case "big_zone": return `Hold ${count ? `${count} ${points}` : `every ${term("route_point")}`} in ${named("big zone", "big zones")}`;
        case "property": return `Hold ${count ? `${count} ${points}` : `every ${term("route_point")}`} with ${targets.join(" or ")}`;
        case "lists": return `Hold a ${term("route_point")} in ${count ? `${count} of` : "each of"} ${lists.map((list) => list.name).join(", ")}`;
        case "connect": return `Connect ${targets.join(", ")} to ${destinations.join(", ")}`;
        case "stops": return count ? `Hold ${count} of ${targets.join(", ")}` : `Hold ${targets.join(", ")}`;
        default: return "A quest";
    }
}

/** What a quest measures, as highlight.js takes it. */
function questSpec(quest) {
    return {measure: quest.spec, targets: quest.targets, destinations: quest.destinations, lists: quest.lists};
}

/**
 * A quest as a playing card: its name, what it asks, its description and its
 * points. With `onClick` it is a button the viewer picks it with (setCardPicked);
 * `footer` goes at the bottom, e.g. a "Play" button; `stamp` goes across it, e.g. "Unfinished".
 */
function questCard(quest, {onClick = null, footer = null, stamp = null} = {}) {
    const card = document.createElement(onClick ? "button" : "div");
    card.className = "quest-card shrink-0 snap-start w-36 min-h-44 flex flex-col gap-1.5 rounded-box border-2 "
        + "border-base-300 bg-base-100 p-2 text-left text-xs shadow-sm";
    if (onClick) {
        card.type = "button";
        card.className += " cursor-pointer hover:border-primary/60 disabled:opacity-40 disabled:cursor-not-allowed";
        card.setAttribute("aria-pressed", "false");
        card.addEventListener("click", onClick);
    }
    const points = textElement("span", pointsText(quest.points));
    points.className = "badge badge-warning badge-sm self-start tabular-nums";
    const name = textElement("strong", quest.name || "Quest");
    name.className = "text-sm leading-tight break-words";
    const asks = textElement("p", questAsks(quest));
    asks.className = "rounded bg-base-200 px-1.5 py-1 font-medium break-words";
    asks.title = "What it asks";
    card.append(points, name, asks);
    if (quest.description) {
        const description = textElement("p", quest.description);
        description.className = "opacity-70 whitespace-pre-line break-words";
        card.append(description);
    }
    if (footer) {
        footer.classList.add("mt-auto");
        card.append(footer);
    }
    if (stamp) {
        // Like a rubber stamp across the card: the card stays readable under it.
        card.classList.add("relative", "overflow-hidden");
        const mark = textElement("span", stamp);
        mark.className = "absolute inset-x-1 top-1/2 -translate-y-1/2 -rotate-12 rounded border-2 border-error "
            + "bg-base-100/80 py-1 text-center text-sm font-bold uppercase tracking-wider text-error pointer-events-none";
        card.append(mark);
    }
    return card;
}

function unfinishedBadge() {
    const badge = textElement("span", "Unfinished");
    badge.className = "badge badge-error badge-outline badge-xs uppercase";
    return badge;
}

function setCardPicked(card, picked) {
    card.setAttribute("aria-pressed", String(picked));
    card.classList.toggle("border-primary", picked);
    card.classList.toggle("ring-2", picked);
    card.classList.toggle("ring-primary", picked);
    card.classList.toggle("bg-primary/10", picked);
    card.classList.toggle("border-base-300", !picked);
}

/** Cards side by side; more than fit scroll sideways. */
function cardRow(cards) {
    const row = document.createElement("div");
    // shrink-0: the panel is a flex column, which would squeeze the row (and cut its cards) rather than scroll.
    row.className = "flex shrink-0 gap-2 overflow-x-auto snap-x snap-mandatory pb-2 -mx-1 px-1";
    row.append(...cards);
    return row;
}

function questHeading(text) {
    const element = textElement("strong", text);
    element.className = "block mt-2";
    return element;
}

function questNote(text) {
    const element = textElement("p", text);
    element.className = "opacity-70";
    return element;
}
