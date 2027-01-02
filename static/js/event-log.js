/*
 * EventLog fills the Log view of a game page (game_view.html, static/js/views.js).
 *
 * It loads the latest events from Django, then follows the game's event
 * stream through the "game:event" events that GameLayer (game.js) dispatches
 * on the document, so the page keeps a single stream connection. Team and
 * route point names come from the GameLayer.
 *
 * Position events and coin changes other than the helpdesk's adjustments are
 * left out unless "Show all" is on: positions change often and the map
 * already shows them, and the other coin changes come with a claim or bounty
 * the log already shows. The server's recent-events list filters the same way
 * unless asked for all events. Your own team's claims are listed but do not
 * count towards the unread badge: you know about those.
 */
"use strict";

const EVENT_LOG_SIZE = 50;
const POSITION_EVENTS = new Set(["team.position", "member.position"]);
const CLAIM_EVENTS = new Set(["route_point.claim", "route_point.unclaim", "route_point.burn", "claim.flag"]);
// Coin events of their own the log always shows; the starting coins only with "Show all".
const SHOWN_COIN_REASONS = new Set(["adjustment", "steal"]);
const SHOW_ALL_KEY = "eventLog.showAll";

class EventLog {
    constructor(layer, config) {
        this.layer = layer;
        this.config = config;
        this.events = new Map(); // event id -> event
        this.unseen = 0;
        this.list = document.getElementById("event-log");
        this.showAll = loadShowAll();
        this.toggle = document.createElement("label");
        this.toggle.className = "label text-sm mt-2 cursor-pointer";
        this.toggleInput = document.createElement("input");
        this.toggleInput.type = "checkbox";
        this.toggleInput.className = "toggle toggle-xs";
        this.toggleInput.checked = this.showAll;
        this.toggleInput.addEventListener("change", () => this.setShowAll(this.toggleInput.checked));
        this.toggle.append(this.toggleInput, document.createTextNode(" Show all (incl. moves)"));
        this.list.after(this.toggle);

        document.addEventListener("game:event", (e) => this.add(e.detail, true));
        // The game reloaded its state after its stream failed: what happened
        // in between only reaches the log by asking for it.
        document.addEventListener("game:state", () => {
            if (this.started) this.catchUp();
        });
        // Events count as seen while the Log view is on screen.
        this.shown = false;
        document.addEventListener("game:view", (e) => {
            if (e.detail.view !== "log") return;
            this.shown = e.detail.shown;
            if (this.shown) this.markSeen();
        });
    }

    async start() {
        try {
            for (const event of await this.fetchRecent()) {
                this.add(event, false);
            }
        } catch (error) {
            console.warn(error);
        }
        this.started = true;
        this.render();
    }

    /** Add the recent events the log does not have yet; newer ones count as unread. */
    async catchUp() {
        const newest = Math.max(0, ...this.events.keys());
        try {
            for (const event of (await this.fetchRecent()).reverse()) {
                if (event.id > newest) this.add(event, true);
                else this.add(event, false);
            }
        } catch (error) {
            console.warn(error);
        }
        this.render();
    }

    async fetchRecent() {
        const url = this.config.recentEventsUrl + (this.showAll ? "?all=1" : "");
        const response = await fetch(url, {credentials: "same-origin"});
        if (!response.ok) {
            throw new Error(`Loading events failed: ${response.status}`);
        }
        return (await response.json()).events;
    }

    /** Whether the log leaves this event out (without "Show all"). */
    hides(event) {
        return !this.showAll && this.isRoutine(event);
    }

    /** Events that are frequent, or that another event already tells. The timeline steps over them too. */
    isRoutine(event) {
        if (POSITION_EVENTS.has(event.event_type)) return true;
        // Goal points following the map: the scores show the result, and the event
        // only tells open maps to reload the goals.
        if (event.event_type === "goal.track") return true;
        // The clocks of challenges follow the game, whose own event says it (challenges/time_limits.py).
        if (event.event_type === "challenge.clock") return true;
        // The attempt ended or its award was removed, which has an event of its own.
        if (event.event_type === "challenge.start_checked" && !event.event_content?.fine) return true;
        // The helpdesk gets the team's own quest.play too: that one says which quest it was.
        if (event.event_type === "quest.played" && this.layer.isHelpdesk) return true;
        // Photo book: the team and the helpdesk get the review itself, which says more.
        if (event.event_type === "photobook.completed"
            && (this.layer.seesAll || event.event_content?.team === this.layer.myTeam)) return true;
        return event.event_type === "team.coins" && !SHOWN_COIN_REASONS.has(event.event_content?.reason);
    }

    /** Your own team's claims and unclaims: listed, but not counted as unread. */
    isOwnClaim(event) {
        return CLAIM_EVENTS.has(event.event_type)
            && this.layer.myTeam !== null && event.event_content?.team === this.layer.myTeam;
    }

    async setShowAll(showAll) {
        this.showAll = showAll;
        try {
            localStorage.setItem(SHOW_ALL_KEY, showAll ? "1" : "0");
        } catch (error) {
            // Storage may be unavailable (private mode); the setting then lasts for this page.
        }
        this.events = new Map();
        this.markSeen();
        await this.start();
    }

    add(event, live) {
        if (event.event_type === "game.reset") {
            // Nothing before a reset happened any more.
            this.events = new Map();
            this.unseen = 0;
        }
        if (this.events.has(event.id) || this.hides(event)) {
            return;
        }
        this.events.set(event.id, event);
        if (live) {
            if (!this.isOwnClaim(event) && !this.shown) this.unseen += 1;
            this.render();
        }
    }

    markSeen() {
        this.unseen = 0;
        this.renderBadge();
    }

    render() {
        const newest = [...this.events.values()].sort((a, b) => b.id - a.id).slice(0, EVENT_LOG_SIZE);
        // Forget what is no longer shown.
        this.events = new Map(newest.map((e) => [e.id, e]));

        if (newest.length === 0) {
            this.list.replaceChildren(listItem(["Nothing has happened yet."], null, "opacity-60"));
        } else {
            this.list.replaceChildren(...newest.map((e) => listItem(this.describe(e), e.timestamp)));
        }
        this.renderBadge();
    }

    renderBadge() {
        setBadges("log", this.unseen);
    }

    /**
     * An event as a list of text pieces; route points, bounties and challenges are links
     * that show them on the map.
     */
    describe(event) {
        const content = event.event_content || {};
        const team = this.layer.teams.get(content.team)?.name ?? "A team";
        const point = this.placeLink("route_point", content.route_point, withArticle(term("route_point")));
        // Won bounties are gone from the map, so their events carry the name.
        const bounty = this.placeLink("bounty", content.bounty, "a bounty", content.name ?? null);
        const place = content.bounty != null ? bounty
            : content.challenge != null ? this.placeLink("challenge", content.challenge, "a challenge") : point;
        const byHelpdesk = content.by_helpdesk ? " (by the helpdesk)" : "";
        switch (event.event_type) {
            case "team.position":
                if (content.source === "live") {
                    return content.route_point == null && content.bounty == null
                        ? [`${team} is between stops`] : [`${team} is near `, place];
                }
                return [`${team} moved to `, place, content.planned ? " as planned" : "", byHelpdesk];
            case "move.plan":
                return [`${team} planned to move to ${content.name || "a place"} at ${dateTimeText(new Date(content.at))}`];
            case "move.cancel":
                return [`${team}'s move to ${content.name || "a place"} was called off`];
            case "game.clock":
                return [content.from ? `The clock jumped from ${dateTimeText(new Date(content.from))} to ${dateTimeText(new Date(content.at))}`
                    : content.since ? "The clock runs" : "The clock was paused"];
            case "member.position":
                return [`${content.name ?? "A player"} (${team}) shared their location`];
            case "game.reset":
                return ["The game was reset"];
            case "game.map_version":
                return [`The game moved to version ${content.to} of its map`];
            case "game.override":
                return [{
                    schedule: "The game runs on schedule again",
                    active: "The helpdesk forced the game active",
                    inactive: "The helpdesk forced the game inactive",
                }[content.override] ?? "The helpdesk changed the game's override"];
            case "bounty.spawn": {
                const links = (content.bounties || []).map((b) => this.placeLink("bounty", b.id, b.name, b.name));
                const list = links.flatMap((link, i) => (i === 0 ? [link] : [", ", link]));
                // A drop that adds claimed bounties: what its X+N came to.
                const limit = content.claimed == null ? ""
                    : ` (at most ${content.max_bounties}+${content.claimed}: ${content.claimed} claimed since the last drop)`;
                if (links.length === 0) return [`A bounty drop spawned no new bounties${limit}`];
                return links.length === 1
                    ? [`New bounty${limit}: `, ...list]
                    : [`${links.length} new bounties${limit}: `, ...list];
            }
            case "bounty.double": {
                const links = (content.bounties || []).map((b) => this.placeLink("bounty", b.id, b.name, b.name));
                const list = links.flatMap((link, i) => (i === 0 ? [link] : [", ", link]));
                return links.length === 1
                    ? ["Bounty doubled: ", ...list]
                    : [`${links.length} bounties doubled: `, ...list];
            }
            case "bounty.complete": {
                const reward = awardText(content, content.payout);
                return [`${team} won `, bounty, reward ? ` (${reward})` : ""];
            }
            case "bounty.claim": {
                // Reaches the team itself and the helpdesk (bounties/claims.py).
                const mine = content.team === this.layer.myTeam && !this.layer.isHelpdesk;
                const photo = this.bountyPhotoLink(content.id, content.photo);
                if (content.automatic) {
                    return mine ? ["You sent a photo of ", bounty, photo] : [`📷 ${team} sent a photo of `, bounty, photo];
                }
                if (content.instant) {
                    return mine ? ["You sent a photo of ", bounty, ": the helpdesk can still undo the win", photo]
                        : [`📷 ${team} sent a photo of `, bounty, " and won it: in the helpdesk inbox", photo];
                }
                return mine ? ["You sent a photo of ", bounty, ": the helpdesk will check it", photo]
                    : [`📷 ${team} sent a photo of `, bounty, ": in the helpdesk inbox", photo];
            }
            case "bounty.claim_resolved": {
                const reason = content.reason ? `: ${content.reason}` : "";
                const photo = this.bountyPhotoLink(content.claim, content.photo);
                switch (content.status) {
                    case "approved":
                        if (content.automatic) return [`${team}'s photo of `, bounty, " was approved automatically", photo];
                        return ["The helpdesk approved ", `${team}'s photo of `, bounty, photo];
                    case "undone":
                        return ["The helpdesk did not accept ", `${team}'s photo of `, bounty, reason, photo];
                    default:
                        return ["The helpdesk rejected ", `${team}'s photo of `, bounty, reason, photo];
                }
            }
            case "bounty.reopen":
                return [`The helpdesk took `, bounty, ` back from ${team} (${coinsText(content.coins ?? 0)}): it is open again`];
            case "challenge.spawn": {
                const links = (content.challenges || []).map((c) => this.placeLink("challenge", c.id, c.name, c.name));
                const list = links.flatMap((link, i) => (i === 0 ? [link] : [", ", link]));
                if (links.length === 0) return ["The helpdesk dropped challenges, but none were left"];
                if (content.replaces) {
                    // Dropped in the place of challenges whose time was up (challenges/time_limits.py).
                    return [links.length === 1 ? "A new challenge took its place: "
                        : `${links.length} new challenges took their place: `, ...list];
                }
                if (content.refill) {
                    // Dropped by themselves after an accepted hand-in (challenges/play.py `refill`).
                    return [links.length === 1 ? "A challenge was done, so a new one appeared: "
                        : `A challenge was done, so ${links.length} new ones appeared: `, ...list];
                }
                return links.length === 1
                    ? ["New challenge: ", ...list]
                    : [`${links.length} new challenges: `, ...list];
            }
            case "challenge.complete": {
                const reward = [awardText(content, content.reward), content.text].filter(Boolean).join(" + ");
                return [`${team} won the challenge ${content.name ?? ""}`, reward ? ` (${reward})` : ""];
            }
            case "reward.choice":
                // Reaches the team itself and the helpdesk (game/rewards.py).
                if (content.choice?.on_map) {
                    return [`${team} won a claim on a ${term("route_point")} of its choice for ${content.choice.title}`];
                }
                return [`${team} won a reward to pick for ${content.choice?.title ?? "a win"}: `
                    + (content.choice?.options ?? []).join(" OR ")];
            case "reward.pick":
                return [`${team} picked ${content.text ?? "a reward"} for ${content.title ?? "a win"}`
                    + (content.held?.length ? " (waits for the helpdesk)" : "")
                    + notGiven(content.given)];
            case "reward.given":
                // A pending win was approved: what its reward held back came (game/rewards.py).
                return [`${team} got ${(content.given ?? []).map((g) => g.text).join(", ")} for `
                    + `${content.title ?? "a win"}, now the helpdesk has checked it` + notGiven(content.given)];
            case "challenge.shuffle": {
                const count = (content.challenges ?? []).length;
                return [count === 1 ? "Reshuffled: a challenge nobody completed can appear again"
                    : `Reshuffled: ${count} challenges nobody completed can appear again`];
            }
            case "challenge.clock":
                return [(content.challenges ?? []).some((c) => c.expires_at) ? "The clocks of the challenges run"
                    : "The clocks of the challenges stand still"];
            case "challenge.close":
                if (content.expired) return [`Time ran out for the challenge ${content.name ?? ""}`];
                return [`The helpdesk closed the challenge ${content.name ?? ""}: it can no longer be handed in`];
            case "challenge.reopen":
                return [`The helpdesk reopened the challenge ${content.name ?? ""}`];
            case "challenge.update":
                if (content.failed) {
                    // A team failed it, so its reward went up (challenges/play.py `count_failure`).
                    const reward = (content.challenge?.reward_options ?? []).join(" OR ");
                    return [`A team failed the challenge ${content.challenge?.name ?? ""}`
                        + (reward ? `: it now pays ${reward}` : "")];
                }
                return [`The challenge ${content.challenge?.name ?? ""} was changed`];
            case "challenge.uncomplete":
                return [`The helpdesk took back the challenge ${content.name ?? ""} from ${team}`];
            case "challenge.report":
                // Reaches the team itself and the helpdesk (challenges/reports.py).
                if (content.restored) {
                    return content.team === this.layer.myTeam && !this.layer.isHelpdesk
                        ? [`The challenge ${content.name ?? ""} is open again: your report is back with the helpdesk`]
                        : [`⚑ ${team}'s report of the challenge ${content.name ?? ""} is back in the helpdesk inbox`];
                }
                if (content.automatic) {
                    return content.team === this.layer.myTeam && !this.layer.isHelpdesk
                        ? [`You reported the challenge ${content.name ?? ""} done`]
                        : [`⚑ ${team} reported the challenge ${content.name ?? ""} done`];
                }
                if (content.instant) {
                    return content.team === this.layer.myTeam && !this.layer.isHelpdesk
                        ? [`You reported the challenge ${content.name ?? ""} done: the helpdesk can still take it back`]
                        : [`⚑ ${team} reported the challenge ${content.name ?? ""} done and got its reward: in the helpdesk inbox`];
                }
                return content.team === this.layer.myTeam && !this.layer.isHelpdesk
                    ? [`You reported the challenge ${content.name ?? ""} done: the helpdesk will check it`]
                    : [`⚑ ${team} reported the challenge ${content.name ?? ""} done: in the helpdesk inbox`];
            case "challenge.report_resolved": {
                const whose = content.team === this.layer.myTeam && !this.layer.isHelpdesk ? "your" : `${team}'s`;
                const reason = content.reason ? `: ${content.reason}` : "";
                if (content.status === "approved" && content.automatic) {
                    return [`${whose[0].toUpperCase()}${whose.slice(1)} report of the challenge ${content.name ?? ""} `
                        + "was approved automatically"];
                }
                if (content.status === "approved") {
                    return [`The helpdesk approved ${whose} report of the challenge ${content.name ?? ""}`];
                }
                if (content.status === "undone") {
                    return [`The helpdesk did not accept ${whose} report of the challenge ${content.name ?? ""}${reason}`];
                }
                return [`The helpdesk rejected ${whose} report of the challenge ${content.name ?? ""}${reason}`];
            }
            case "challenge.attempt": {
                const mine = content.attempt?.team === this.layer.myTeam && !this.layer.isHelpdesk;
                const who = mine ? "Your team" : this.layer.teams.get(content.attempt?.team)?.name ?? "A team";
                return [`${who} started trying the challenge ${content.name ?? ""}`];
            }
            case "challenge.start_flag": {
                // Reaches the team itself and the helpdesk (challenges/attempts.py).
                const where = content.distance_m == null ? "without a GPS position" : `${distanceText(content.distance_m)} away`;
                return content.team === this.layer.myTeam && !this.layer.isHelpdesk
                    ? [`The helpdesk will check your start of the challenge ${content.name ?? ""} (GPS: ${where})`]
                    : [`⚠ ${team} started the challenge ${content.name ?? ""} ${where}: in the helpdesk inbox`];
            }
            case "challenge.start_checked":
                return content.fine
                    ? [`The helpdesk checked ${team}'s start of the challenge ${content.name ?? ""}: fine`]
                    : [`${team}'s start of the challenge ${content.name ?? ""} no longer needs a check`];
            case "challenge.attempt_end": {
                const who = content.team === this.layer.myTeam && !this.layer.isHelpdesk ? "Your team" : team;
                const name = content.name ?? "";
                const reason = content.reason ? `: ${content.reason}` : "";
                switch (content.end) {
                    case "failed": return [`${who} gave up on the challenge ${name}`];
                    case "stopped": return [`The helpdesk stopped ${who === "Your team" ? "your team's" : `${who}'s`} `
                        + `attempt at the challenge ${name}${reason}`];
                    case "rejected": return [`${who} stopped trying the challenge ${name}: its report was rejected`];
                    case "done": return [`${who} finished trying the challenge ${name}`];
                    default: return [`${who} stopped trying the challenge ${name}: it is no longer open`];
                }
            }
            case "team.coins": {
                if (content.reason === "steal") {
                    // A steal reward (game/rewards.py): a transfer from each robbed team.
                    const robbed = (content.transfers ?? []).map((line) =>
                        `${coinsText(line.amount)} from ${this.layer.teams.get(line.from)?.name ?? "a team"}`);
                    const pending = (content.transfers ?? []).some((line) => line.pending) ? ", pending" : "";
                    return [`${team} stole ${robbed.join(", ") || term("coins")} (${content.percent}%)`
                        + ` for ${content.name || "a win"}${pending}`];
                }
                // The starting coins or a helpdesk adjustment: one transfer, with the bank.
                const [line] = content.transfers ?? [];
                if (!line) return [`${team}'s ${term("coins")} changed`];
                const amount = coinsText(line.amount);
                const change = line.to === content.team ? `got ${amount}` : `lost ${amount}`;
                const note = content.note ? `: ${content.note}` : "";
                const reason = {start: " to start with", adjustment: " (helpdesk)"}[content.reason] ?? "";
                // The balance is left out where the game hides it from this viewer.
                const balance = this.layer.coinsHidden && content.team !== this.layer.myTeam
                    ? null : content.balances?.[content.team];
                return [`${team} ${change}${reason}${note}${balance == null ? "" : ` (now ${balance})`}`];
            }
            case "quest.give":
                return [`The helpdesk gave ${team} a quest: ${questTitle(content.quests?.[0]?.quest ?? {})}`];
            case "quest.offer":
                return [`${team} drew ${content.offer?.quests?.length ?? "some"} quests to keep ${content.offer?.pick ?? "some"} of`];
            case "quest.offer_waiting":
                return [`${team} won a draw of ${content.shows ?? "some"} quests, which waits until the draw before it is picked`];
            case "quest.offer_dropped":
                return [`A draw of quests waiting for ${team} never came: no quest was left for it`];
            case "quest.buy":
                return [`${team} bought a draw of quests (${coinsText(content.price ?? 0)})`];
            case "quest.pick":
                return [`${team} kept ${(content.quests ?? []).map((tq) => questTitle(tq.quest)).join(", ") || "quests"}`];
            case "quest.play": {
                const [entry] = content.score_entries ?? [];
                return [`${team} completed the quest ${questTitle(content.quest ?? {})}${entry ? ` (${pointsText(entry.points)})` : ""}`];
            }
            case "quest.played":
                return [`${team} completed a quest`];
            case "quest.unchecked":
                // For the team and the helpdesk: the helpdesk has yet to check what the quest rests on.
                return [`⚠ ${team} completed ${questTitle(content.quest ?? {})} on unchecked `
                    + `${term((content.claims ?? []).length === 1 ? "route_point" : "route_points")}: `
                    + (content.claims ?? []).map((c) => c.name).join(", ")];
            case "quest.end":
                return ["The helpdesk ended the game: the quests that were done scored, the rest are unfinished"];
            case "photobook.entry":
                // Reaches the team itself and the helpdesk (photobook/play.py).
                return content.team === this.layer.myTeam && !this.layer.isHelpdesk
                    ? [`Your photo for “${content.name ?? ""}” is waiting for the helpdesk`]
                    : [`📷 ${team} handed in a photo for “${content.name ?? ""}”: `, this.photoBookLink(content.team)];
            case "photobook.review": {
                const what = `${content.team === this.layer.myTeam && !this.layer.isHelpdesk ? "Your" : `${team}'s`} `
                    + `photo for “${content.name ?? ""}”`;
                const reason = content.reason ? `: ${content.reason}` : "";
                if (content.status === "approved") {
                    const reward = awardText(content);
                    return [`📷 ${what} was approved${reward ? ` (${reward})` : ""}`];
                }
                if (content.status === "revoked") {
                    return [`📷 The helpdesk took back the approval of ${what}`
                        + `${content.coins ? ` (${coinsText(content.coins)} back)` : ""}${reason}`];
                }
                return [`📷 ${what} was not accepted${reason}`];
            }
            case "photobook.completed":
                return content.name
                    ? [`📷 ${team} completed the photo “${content.name}” in its photo book`]
                    : [`📷 ${team} completed a photo in its photo book`];
            case "goal.score": // from before every goal followed the map
                return [`The helpdesk scored ${content.goals?.length === 1 ? "a goal" : "the goals"}`];
            case "score.reveal":
                return [content.revealed
                    ? `The helpdesk revealed every team's ${term("points")}`
                    : `The helpdesk hid the hidden ${term("points")} again`];
            case "score.hide":
                return [content.hidden
                    ? `The helpdesk hid the ${term("points")}: each team only sees its own`
                    : `The helpdesk showed every team's ${term("points")} again`];
            case "team.score": {
                // A helpdesk adjustment: one entry.
                const [entry] = content.score_entries ?? [];
                if (!entry) return [`${team}'s ${term("points")} changed`];
                const change = entry.points > 0 ? `got ${pointsText(entry.points)}` : `lost ${pointsText(-entry.points)}`;
                const note = content.note ? `: ${content.note}` : "";
                const reason = {adjustment: " (helpdesk)"}[content.reason] ?? "";
                return [`${team} ${change}${reason}${note}`];
            }
            case "route_point.claim":
                // Winner takes all: with the claim the team made.
                return [`${team} claimed `, point, content.amount ? ` (${content.amount})` : "",
                    content.reward ? " as a reward" : byHelpdesk];
            case "route_point.burn":
                // Winner takes all: the team burned instead of claiming (forced or by choice).
                // With `paid_to` the team holding the highest claim got `paid` of it (what took the
                // team below 0; older events paid it all), the rest went to the bank.
                return [`${this.layer.teams.has(content.team) ? `Team ${team}` : team} `
                    + (content.paid_to != null ? holderPaidText(content, this.layer.teams.get(content.paid_to)?.name ?? "another team", "burned") : `burned ${coinsText(content.cost)}`)
                    + " at ", point, byHelpdesk];
            case "route_point.unclaim":
                return [`${team} lost `, point, byHelpdesk];
            case "claim.flag": {
                // Reaches the team itself and the helpdesk (game/claims.py).
                const where = content.distance_m == null ? "without a GPS position" : `${distanceText(content.distance_m)} away`;
                const what = content.action === "unclaim" ? "unclaim" : "claim";
                return content.team === this.layer.myTeam && !this.layer.isHelpdesk
                    ? [`The helpdesk will check your ${what} of `, point, ` (GPS: ${where})`]
                    : [`⚠ ${team} ${what}ed `, point, ` ${where}: in the helpdesk inbox`];
            }
            case "claim.flag_resolved":
                return [`The helpdesk checked ${team}'s ${content.action === "unclaim" ? "unclaim" : "claim"} of `,
                    point, ": fine"];
            case "route_point.lowered":
                // The helpdesk took back a raise paid with turned-down pending coins (game/shortfalls.py).
                return [`The helpdesk lowered ${team}'s claim on `, point, ` to ${content.amount}`];
            case "coins.review":
                return content.review?.status === ""
                    ? [`⚠ ${team} is ${coinsText(content.review.deficit)} short after turned-down pending ${term("coins")}`]
                    : [`The helpdesk closed the review of ${team}'s shortfall`];
            case "coins.review_resolved": {
                const to = this.layer.teams.get(content.to)?.name ?? "another team";
                const what = {undone: "undid a payment", retargeted: `paid ${to} instead`,
                    burned: "made a claim a burn", kept: "kept a payment"}[content.resolution] ?? "settled a payment";
                return [`The helpdesk ${what} of ${team}'s, after turned-down pending ${term("coins")}`];
            }
            case "quest.taken_back":
                return [`The helpdesk took back a quest draw from ${team}`];
            default:
                return [event.event_type];
        }
    }

    /**
     * The photo sent of a bounty, as a thumbnail that opens it on the page of bounty
     * photos (bounties/views.py claim_photos); "" without that page or the photo
     * (removed after the game, or an event from before events carried it).
     */
    bountyPhotoLink(claimId, photoId) {
        if (!this.config.bountyPhotosUrl || claimId == null || photoId == null) return "";
        const link = document.createElement("a");
        link.href = `${this.config.bountyPhotosUrl}#claim-${encodeURIComponent(claimId)}`;
        link.className = "block mt-1 w-20 rounded overflow-hidden ring-1 ring-base-300 hover:ring-primary";
        const img = document.createElement("img");
        img.src = `${this.config.photoBaseUrl}${encodeURIComponent(photoId)}/thumb`;
        img.alt = "The photo";
        img.loading = "lazy";
        img.className = "w-full aspect-[4/3] object-cover bg-base-200";
        link.append(img);
        return link;
    }

    /** A link to a team's photo book (the helpdesk reviews photos there), or "" without one. */
    photoBookLink(teamId) {
        if (!this.config.photoBookUrl) return "";
        const link = textElement("a", "review it");
        link.href = `${this.config.photoBookUrl}?team=${encodeURIComponent(teamId)}`;
        link.className = "link";
        return link;
    }

    /**
     * A link that shows a route point or bounty on the map, or plain text when
     * it is not on the map (any more), e.g. a bounty that was taken.
     */
    placeLink(kind, id, fallback, name = null) {
        const entry = this.layer.map.placesOf(kind).get(id);
        if (!entry) return name ?? fallback;
        const link = textElement("button", entry.data.name);
        link.type = "button";
        link.className = "link link-hover";
        link.title = "Show on the map";
        link.addEventListener("click", () => {
            this.layer.map.showPlace(kind, id);
        });
        return link;
    }
}

/** A log line; `parts` are strings and elements (links). */
function listItem(parts, timestamp, extraClass = "") {
    const item = document.createElement("li");
    item.className = `py-2 flex gap-2 ${extraClass}`;
    if (timestamp) {
        const time = textElement("time", new Date(timestamp).toLocaleTimeString([], {hour: "2-digit", minute: "2-digit"}));
        time.dateTime = timestamp;
        time.className = "opacity-60 tabular-nums shrink-0";
        item.append(time);
    }
    const text = document.createElement("span");
    text.append(...parts); // strings are added as text, never as HTML
    item.append(text);
    return item;
}

function loadShowAll() {
    try {
        return localStorage.getItem(SHOW_ALL_KEY) === "1";
    } catch (error) {
        return false;
    }
}

/**
 * What an award paid, in words (game/rewards.py `Award` under "rewards"): its coins (with what the coin
 * limit cut, when `asked` differs), and what else the option gave; or the options the team picks from.
 */
function awardText(content, asked = null) {
    const parts = [];
    if (content.coins) {
        parts.push(asked != null && asked !== content.coins
            ? `${coinsText(content.coins)} of ${asked}: ${term("coin")} limit` : coinsText(content.coins));
    }
    const reward = content.rewards;
    if (reward?.choice != null) {
        parts.push(`a pick of ${reward.options.join(" OR ")}`);
    } else {
        for (const given of reward?.given ?? []) if (given.ok) parts.push(given.text);
    }
    return parts.join(" & ") + notGiven(reward?.given);
}

/** "; not given: claim Central (it is full)" for parts of a reward that did not go through. */
function notGiven(given) {
    const missed = (given ?? []).filter((g) => !g.ok);
    return missed.length ? `; not given: ${missed.map((g) => `${g.text} (${g.why})`).join(", ")}` : "";
}
