/*
 * Timeline lets the helpdesk look back at the game (game_view.html): a bar under the map with a
 * slider over everything that happened, buttons to step through it, and play. The left and right
 * arrow keys work it too (TimelineKeys). It is hidden until
 * the helpdesk opens it, with the Timeline button or with "Review" on an inbox item, and only
 * then loads the game's events (game/timeline.py).
 *
 * Two layers. The page's GameLayer always holds the game as it is now: it keeps following the
 * stream, and the inbox and the helpdesk's controls act on it. While the helpdesk looks back it
 * draws on a stand-in for the map (offscreenMap), and a PastLayer draws on the real one. That is
 * a second GameLayer that starts from an empty game and applies the events up to the moment
 * shown, with the same code that follows the stream. So the past never gets in the way of a
 * decision about now. At the right end of the slider the live layer has its map back.
 *
 * In the past nothing can be done on the map: a PastLayer offers no actions and sends nothing.
 * What it cannot know it leaves out: where teams stood per goal, and the quests in their hands.
 * The game's settings and the teams' names and colours are those of today: changes to them are
 * not events.
 *
 * Reviewing an inbox item goes to just before it happened, so the map shows what the team saw (a
 * bounty it won is still there). It draws the part of the team's trail that the GPS check used,
 * how near the team had to be, and, dashed, where the team went next: phones sometimes report
 * late. The review ends when the item leaves the inbox.
 */
"use strict";

const QUIET_GAP_MS = 30 * 60 * 1000; // a longer stretch without events is squeezed on the slider ...
const SQUEEZED_GAP_MS = 60 * 1000; // ... to this much
const LEAD_IN_MS = 60 * 1000; // the slider starts this long before the first event
const REVIEW_AHEAD_MS = 5 * 60 * 1000; // how far ahead a review shows the team's trail
const PLAY_TICK_MS = 100;
const PLAY_SPEEDS = [10, 60, 300]; // seconds of the game per second
const KEY_STEP_SECONDS = 1; // what a tap on an arrow key moves
const KEY_HOLD_MS = 300; // a key down for longer than this is held, and keeps moving ...
const KEY_HOLD_SPEEDS = [10, 30]; // ... from the first to the second of these, in seconds of the game per second ...
const KEY_SPEED_UP_MS = 5000; // ... over this long
const TIMELINE_CLOCK_MS = 10 * 1000; // how often the slider's end moves on to now
const REVIEW_COLOR = "#d97706"; // amber: the trail of a team that is gone

/** The events of a game in order, with when each happened. */
class EventHistory {
    constructor(events = []) {
        this.events = [];
        this.times = []; // ms; never goes back, though events can commit slightly out of order
        for (const event of events) this.add(event);
    }

    /** Add an event; returns where it went, or -1 when it was there already. */
    add(event) {
        let index = this.events.length;
        while (index > 0 && this.events[index - 1].id > event.id) index -= 1;
        if (this.events[index - 1]?.id === event.id) return -1;
        this.events.splice(index, 0, event);
        this.times.splice(index, 0, 0);
        for (let i = index; i < this.events.length; i++) {
            this.times[i] = Math.max(this.times[i - 1] ?? -Infinity, new Date(this.events[i].timestamp).getTime());
        }
        return index;
    }

    /** How many events had happened by `time`. */
    countAt(time) {
        let low = 0;
        let high = this.times.length;
        while (low < high) {
            const middle = (low + high) >> 1;
            if (this.times[middle] <= time) low = middle + 1;
            else high = middle;
        }
        return low;
    }

    /** When the game got going: its first event that is not part of setting it up; null before that. */
    start() {
        const index = this.events.findIndex(({event_type: type, event_content: content}) =>
            type !== "game.reset" && type !== "game.map_version" && !(type === "team.coins" && content?.reason === "start"));
        return index === -1 ? null : this.times[index] - LEAD_IN_MS;
    }

    /**
     * The event to go to just before of, to review an inbox item (`kind` is the GameLayer map it is
     * in): the claim behind a flag, or the hand-in, or what the hand-in won at once when that was
     * written first. -1 when it is not there.
     */
    indexOfItem(kind, item) {
        const find = (test) => this.events.findIndex((e) => test(e.event_type, e.event_content ?? {}));
        if (kind === "claimFlags") {
            const flagged = find((type, content) => type === "claim.flag" && content.flag === item.id);
            for (let i = flagged - 1; i >= 0; i--) {
                const {event_type: type, event_content: content} = this.events[i];
                if (type === `route_point.${item.action}` && content.team === item.team
                    && content.route_point === item.route_point) return i;
            }
            return flagged;
        }
        if (kind === "challengeStartFlags") {
            return find((type, content) => type === "challenge.attempt" && content.attempt?.id === item.id);
        }
        if (kind === "bountyClaims") return find((type, content) => type === "bounty.claim" && content.id === item.id);
        if (kind === "photoBookEntries") {
            return find((type, content) => (type === "photobook.entry" && content.id === item.id)
                || ((type === "photobook.review" || type === "team.coins") && content.entry === item.id));
        }
        const reported = find((type, content) => type === "challenge.report" && content.id === item.id);
        if (!item.instant || reported === -1) return reported;
        for (let i = reported - 1; i >= 0; i--) {
            const {event_type: type, event_content: content} = this.events[i];
            if (type === "challenge.complete" && content.team === item.team && content.challenge === item.challenge) return i;
        }
        return reported;
    }
}

/** Maps the game's time to the slider, with long quiet stretches squeezed (a night, a break). */
class TimeAxis {
    constructor(times, start, end) {
        this.segments = []; // [{from, to, at, length}]: from..to in ms, drawn from `at` over `length`
        let from = start;
        let at = 0;
        const add = (to, length) => {
            this.segments.push({from, to, at, length});
            from = to;
            at += length;
        };
        let last = start;
        for (const time of [...times, end]) {
            if (time <= last || time > end) continue;
            if (time - last > QUIET_GAP_MS) {
                if (last > from) add(last, last - from);
                add(time, SQUEEZED_GAP_MS);
            }
            last = time;
        }
        if (end > from) add(end, end - from);
        this.length = at;
    }

    toAxis(time) {
        const segment = this.segments.find(({to}) => time <= to) ?? this.segments.at(-1);
        if (!segment) return 0;
        const share = (time - segment.from) / (segment.to - segment.from);
        return segment.at + Math.min(1, Math.max(0, share)) * segment.length;
    }

    toTime(position) {
        const segment = this.segments.find(({at, length}) => position <= at + length) ?? this.segments.at(-1);
        if (!segment) return 0;
        const share = (position - segment.at) / segment.length;
        return segment.from + Math.min(1, Math.max(0, share)) * (segment.to - segment.from);
    }
}

/**
 * A stand-in for `map` that a GameLayer can work on without drawing: it keeps bounties and
 * challenges of its own, and everything it does not draw it still asks the real map.
 */
function offscreenMap(map, onShowPlace = null) {
    const nothing = () => {};
    const copy = (places) => new Map([...places].map(([id, {data}]) => [id, {data}]));
    return Object.assign(Object.create(map), {
        bounties: copy(map.bounties),
        challenges: copy(map.challenges),
        setBounties(bounties) {
            this.bounties = new Map(bounties.map((data) => [data.id, {data}]));
        },
        addBounty(data) {
            if (!this.bounties.has(data.id)) this.bounties.set(data.id, {data});
        },
        updateBounty(data) {
            if (this.bounties.has(data.id)) this.bounties.set(data.id, {data});
        },
        removeBounty(id) {
            this.bounties.delete(id);
        },
        setChallenges(challenges) {
            this.challenges = new Map();
            for (const data of challenges) this.addChallenge(data);
        },
        addChallenge(data) {
            if (this.challenges.has(data.id) || data.latitude == null || data.longitude == null) return;
            this.challenges.set(data.id, {data});
        },
        removeChallenge(id) {
            this.challenges.delete(id);
        },
        showPlace: (...args) => onShowPlace?.(...args),
        setRoutePointStyle: nothing, setRoutePointActions: nothing, setBountyActions: nothing,
        setChallengeActions: nothing, setTeamMarkers: nothing, setTrails: nothing, setMemberMarkers: nothing,
    });
}

/** Make `map` show exactly these bounties and challenges, touching only what differs, so an open card stays. */
function syncPlaces(map, bounties, challenges) {
    const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);
    for (const id of [...map.bounties.keys()]) if (!bounties.has(id)) map.removeBounty(id);
    for (const [id, data] of bounties) {
        if (!map.bounties.has(id)) map.addBounty(data);
        else if (!same(map.bounties.get(id).data, data)) map.updateBounty(data);
    }
    for (const [id, {data: shown}] of [...map.challenges]) {
        const data = challenges.get(id);
        const moved = !data || ["latitude", "longitude", "marker", "name"].some((key) => data[key] !== shown[key]);
        if (moved) map.removeChallenge(id);
        else map.challenges.get(id).data = data; // e.g. its clock: the pin stays
    }
    for (const data of challenges.values()) map.addChallenge(data);
}

/** The game as it was at one moment, drawn on the map without anything to act on. */
class PastLayer extends GameLayer {
    /** `state` is the state the server gives now: its settings stay, what was played goes. */
    constructor(map, config, state) {
        super(offscreenMap(map), config);
        this.shownMap = map;
        this.drawing = false;
        this.time = 0;
        this.empty = JSON.stringify({
            ...state,
            teams: state.teams.map((team) => ({...team, coins: 0, pending: 0})),
            claims: [], score_entries: [], positions: [], trails: [], members: [], recent_event_ids: [],
            reward_choices: [], claim_flags: [], pending_reviews: [], bounty_claims: [], photobook_entries: [],
            challenge_reports: [], challenge_start_flags: [], planned_moves: [], bounties: [], bounty_drops: [], challenges: [], challenge_list: [],
            goals_enabled: false, goals: [],
            // Whoever looks back is nobody in particular, but sees every team.
            my_team: null, is_helpdesk: false,
        });
        this.restart();
    }

    restart() {
        this.applied = 0;
        this.seenMoves = new Set();
        this.pendingEvents = new Map();
        this.changed = new Set(this.shownMap.routePoints.keys()); // route points to draw again
        this.setState(JSON.parse(this.empty));
    }

    /** Go to `time`, when the first `count` of `events` had happened. */
    seek(events, count, time) {
        if (count < this.applied) this.restart();
        for (; this.applied < count; this.applied++) this.apply(events[this.applied]);
        this.time = time;
    }

    now() {
        return this.time;
    }

    apply(event) {
        // The timeline's events already name the places of the map the game has now (game/timeline.py).
        if (event.event_type === "game.map_version") return;
        // A GameLayer keeps a challenge's own object and moves its clock in it. The same events are
        // applied again after going back, so they must stay as they were.
        super.apply(event.event_type.startsWith("challenge.") ? structuredClone(event) : event);
    }

    /**
     * Positions only came in while the game was tracking. Its override at an earlier moment is not
     * always known (only changes to it are events), so it does not decide who was live.
     */
    isTracking() {
        return true;
    }

    applyPosition(content) {
        this.renderPlace(this.positions.get(content.team));
        this.positions.set(content.team, content);
        this.trailOf(content.team).push({latitude: content.latitude, longitude: content.longitude, at: content.at});
        this.renderPlace(content);
    }

    /** Draw the moment on the map. */
    draw() {
        const {bounties, challenges} = this.map;
        const data = (places) => new Map([...places].map(([id, place]) => [id, place.data]));
        syncPlaces(this.shownMap, data(bounties),
            new Map([...data(challenges)].map(([id, challenge]) => [id, this.withClock(challenge)])));
        const offscreen = this.map;
        this.map = this.shownMap;
        this.drawing = true;
        try {
            for (const id of this.changed) super.render(id);
            this.changed = new Set();
            for (const id of bounties.keys()) super.renderBounty(id);
            for (const id of challenges.keys()) super.renderChallenge(id);
            super.renderTeams({allTrails: true});
            super.renderMembers();
        } finally {
            this.map = offscreen;
            this.drawing = false;
        }
    }

    /** A challenge with its clock standing at the moment shown, instead of running on to now. */
    withClock(challenge) {
        if (challenge.expires_at == null) return challenge;
        const left = Math.max(0, Math.ceil((new Date(challenge.expires_at).getTime() - this.time) / 1000));
        return {...challenge, expires_at: null, time_left_seconds: left, past: true};
    }

    // Applying events only notes what changed; draw() draws it.
    render(routePointId) {
        this.changed.add(routePointId);
    }

    renderRoutePoints() {}
    renderBounty() {}
    renderChallenge() {}
    renderTeams() {}
    renderMembers() {}
    renderPanel() {}
    renderCoins() {}
    renderClock() {}
    renderPlacesAt(move) {
        for (const [id, {data}] of this.map.routePoints) {
            if (data.latitude === move.latitude && data.longitude === move.longitude) this.changed.add(id);
        }
    }

    rewardChoicesChanged() {}
    flagsChanged() {}
    scheduleRender() {}

    // The past neither asks the server anything nor tells it anything.
    async loadState() {}
    reloadGoals() {}
    async post() {
        return null;
    }

    /** Who had claimed a route point, and nothing to do about it. */
    actionsFor(routePointId) {
        return this.claimSummary(routePointId);
    }
}

/**
 * The left and right arrow keys, while the timeline is open: a tap moves one second, holding the
 * key keeps moving, faster after a while. It listens before the page does, as the map would pan
 * and the slider would jump by its own step.
 */
class TimelineKeys {
    constructor(timeline) {
        this.timeline = timeline;
        this.held = null; // the key that is moving the timeline
        this.timer = null;
        document.addEventListener("keydown", (e) => this.down(e), true);
        document.addEventListener("keyup", (e) => e.key === this.held && this.stop(), true);
        window.addEventListener("blur", () => this.stop()); // the key may come up in another window
    }

    down(event) {
        const direction = {ArrowLeft: -1, ArrowRight: 1}[event.key];
        if (!direction || !this.timeline.isOpen || this.isForOther(event)) return;
        event.preventDefault();
        event.stopPropagation();
        if (event.repeat) return; // the hold has a pace of its own
        this.timeline.stepTime(direction * KEY_STEP_SECONDS); // also stops playing, and a hold of the other key
        if (!this.timeline.past) return; // at now: no further to go
        this.held = event.key;
        this.timer = setTimeout(() => this.hold(direction), KEY_HOLD_MS);
    }

    /** Whether the key means something else here: a browser shortcut, or moving within a field or a dialog. */
    isForOther(event) {
        if (event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return true;
        if (document.querySelector("dialog[open]")) return true;
        if (event.target === this.timeline.slider) return false;
        return Boolean(event.target.closest?.(
            "input:not([type=checkbox]), select, textarea, [contenteditable], [role=slider]"));
    }

    hold(direction) {
        const began = performance.now();
        let last = began;
        const [slow, fast] = KEY_HOLD_SPEEDS;
        this.timer = setInterval(() => {
            const now = performance.now();
            const speed = slow + (fast - slow) * Math.min(1, (now - began) / KEY_SPEED_UP_MS);
            this.timeline.moveAlong(direction * speed * (now - last));
            last = now;
        }, PLAY_TICK_MS);
    }

    stop() {
        clearTimeout(this.timer); // clears an interval as well
        this.timer = null;
        this.held = null;
    }
}

class Timeline {
    constructor(layer, {eventLog, card, tools}) {
        this.layer = layer;
        this.map = layer.map;
        this.eventLog = eventLog;
        this.card = card;
        this.tools = tools;
        this.bar = document.getElementById("timeline");
        this.toggles = [...document.querySelectorAll("[data-timeline-toggle]")];
        this.history = null; // the game's events, while the timeline is open
        this.past = null; // the PastLayer that draws the map; null while the map shows the game as it is now
        this.loading = null;
        this.waiting = []; // events that came in while the history was loading
        this.review = null; // {kind, id, team, place, openedBar} the inbox item under review
        this.reviewLayer = L.layerGroup().addTo(this.map.leaflet);
        this.playTimer = null;
        this.frame = null;
        this.build();
        this.keys = new TimelineKeys(this);

        for (const toggle of this.toggles) {
            toggle.addEventListener("click", () => (this.isOpen ? this.close() : this.open()));
        }
        document.addEventListener("game:review", (e) => this.startReview(e.detail));
        document.addEventListener("game:event", (e) => this.follow(e.detail));
        // The live layer loaded its state again (its stream had failed, or the game was reset).
        document.addEventListener("game:state", () => this.isOpen && this.reload());
        document.addEventListener("game:flags", () => this.review && setTimeout(() => this.endReviewWhenDone()));
        setInterval(() => {
            if (!this.isOpen || this.playTimer) return;
            this.setEnd();
            this.renderBar();
        }, TIMELINE_CLOCK_MS);
    }

    get isOpen() {
        return this.history !== null;
    }

    build() {
        const control = (label, text, onClick) => {
            const element = button(text, onClick, "btn-ghost");
            element.classList.add("px-2");
            element.setAttribute("aria-label", label);
            element.title = label;
            return element;
        };
        this.stateLabel = textElement("span", "");
        this.stateLabel.className = "font-semibold";
        this.stateLabel.setAttribute("aria-live", "polite");
        this.liveButton = control("Go back to the game as it is now", "Back to live", () => this.close());
        this.liveButton.className = "btn btn-sm ml-auto";
        this.strip = document.createElement("div");
        this.strip.className = "flex items-center gap-2 px-3 py-1";
        this.strip.append(this.stateLabel, this.liveButton);

        this.clock = textElement("span", "");
        this.clock.className = "font-mono text-base tabular-nums";
        this.playButton = control("Play", "▶", () => (this.playTimer ? this.pause() : this.play()));
        this.speed = document.createElement("select");
        this.speed.className = "select select-sm w-20";
        this.speed.setAttribute("aria-label", "Playing speed");
        for (const speed of PLAY_SPEEDS) this.speed.append(new Option(`${speed}×`, speed, speed === 60, speed === 60));
        const controls = document.createElement("div");
        controls.className = "flex flex-wrap items-center gap-1";
        controls.append(
            control("To just before the previous event", "⏮", () => this.stepBack()),
            control("One minute back", "−1 min", () => this.stepTime(-60)),
            this.playButton,
            control("One minute on", "+1 min", () => this.stepTime(60)),
            control("To the next event", "⏭", () => this.stepOn()),
            this.speed, this.clock,
        );

        this.slider = document.createElement("input");
        this.slider.type = "range";
        this.slider.min = 0;
        this.slider.className = "range range-xs w-full";
        this.slider.setAttribute("aria-label", "Moment in the game");
        this.slider.title = "Left and right arrow keys: tap to move a second, hold to keep moving";
        this.slider.addEventListener("input", () => {
            this.pause();
            const position = Number(this.slider.value);
            if (position >= Number(this.slider.max)) this.goLive();
            else this.goTo(this.axis.toTime(position * 1000));
        });
        this.marks = document.createElementNS("http://www.w3.org/2000/svg", "svg");
        this.marks.setAttribute("viewBox", "0 0 1000 8");
        this.marks.setAttribute("preserveAspectRatio", "none");
        this.marks.setAttribute("aria-hidden", "true");
        this.marks.setAttribute("class", "block w-full h-2 opacity-60");
        this.markPath = document.createElementNS("http://www.w3.org/2000/svg", "path");
        this.markPath.setAttribute("stroke", "currentColor");
        this.markPath.setAttribute("vector-effect", "non-scaling-stroke");
        this.marks.append(this.markPath);

        this.around = document.createElement("div"); // the events before and after this moment
        this.around.className = "grid sm:grid-cols-2 gap-x-4 opacity-80 min-h-5";
        const body = document.createElement("div");
        body.className = "px-3 pt-1 pb-2 space-y-1";
        body.append(controls, this.slider, this.marks, this.around);
        this.bar.replaceChildren(this.strip, body);
    }

    /** Load the game's events and show the bar, at the game as it is now. Returns whether it is open. */
    async open() {
        if (this.isOpen) return true;
        this.loading ??= this.load().finally(() => {
            this.loading = null;
        });
        return this.loading;
    }

    async load() {
        for (const toggle of this.toggles) toggle.disabled = true;
        try {
            await this.fetchHistory();
        } catch (error) {
            if (error instanceof SessionExpired) this.layer.sessionExpired();
            else {
                console.warn(error);
                showMessage("Could not load what happened in the game. Please try again.", "No timeline");
            }
            return false;
        } finally {
            for (const toggle of this.toggles) toggle.disabled = false;
        }
        if (!this.isOpen) {
            showMessage("Nothing has happened in this game yet.", "Nothing to look back at");
            return false;
        }
        this.setEnd();
        this.showBar(true);
        this.renderBar();
        return true;
    }

    /** Get the game's state and events. The history stays null while nothing has happened yet. */
    async fetchHistory() {
        this.waiting = [];
        const [state, {events}] = await Promise.all([this.fetch(this.layer.config.stateUrl),
            this.fetch(this.layer.config.timelineUrl)]);
        const history = new EventHistory(events);
        for (const event of this.waiting) if (event.event_type !== "member.position") history.add(event);
        this.state = state;
        this.history = history.start() === null ? null : history;
    }

    async fetch(url) {
        const response = await fetch(url, {credentials: "same-origin"});
        if (!response.ok) throw new Error(`Loading the timeline failed: ${response.status}`);
        if (!isJson(response)) throw new SessionExpired();
        return response.json();
    }

    /** The live layer got new state while the timeline is open: get the events again too, and stay at the same moment. */
    async reload() {
        if (this.loading) return;
        this.loading = this.fetchHistory().then(() => true, (error) => {
            console.warn(error); // what is there still shows; the live layer tells about its connection
            return true;
        }).finally(() => {
            this.loading = null;
        });
        const {time, applied} = this.past ?? {};
        const last = this.past ? this.history.events[applied - 1]?.id ?? 0 : null;
        const old = this.history;
        await this.loading;
        if (!this.isOpen || !this.history) {
            this.close(); // closed meanwhile, or the game was reset
            return;
        }
        if (this.history === old) return;
        this.setEnd();
        if (this.past && last !== null) {
            // The helpdesk may have moved on while it loaded.
            const moved = this.past.time !== time || this.past.applied !== applied;
            const moment = this.past.time;
            this.past = new PastLayer(this.map, this.layer.config, this.state);
            this.goTo(moment, moved ? null : this.history.events.filter(({id}) => id <= last).length);
        } else this.renderBar();
    }

    /** Back to the game as it is now, and hide the bar. */
    close() {
        this.shut();
        this.showBar(false);
    }

    shut() {
        this.goLive();
        this.review = null;
        this.history = null;
    }

    showBar(shown) {
        this.bar.classList.toggle("hidden", !shown);
        for (const toggle of this.toggles) {
            toggle.setAttribute("aria-pressed", shown);
            toggle.classList.toggle("btn-active", shown);
        }
        if (shown) showMap(); // on phones the bar is under the map
        this.map.leaflet.invalidateSize();
    }

    /** An event came in on the live stream. */
    follow(event) {
        if (this.loading) this.waiting.push(event);
        if (!this.isOpen || event.event_type === "member.position") return;
        const index = this.history.add(event);
        if (index === -1) return;
        // One that committed late belongs before the moment shown: replay with it.
        if (this.past && index < this.past.applied) {
            this.past.restart();
            this.goTo(this.past.time);
        }
        this.setEnd();
        this.renderBar();
    }

    /** The slider runs from when the game got going until now. */
    setEnd() {
        this.start = this.history.start();
        this.end = Math.max(this.layer.now(), this.history.times.at(-1));
        this.axis = new TimeAxis(this.history.times, this.start, this.end);
        this.slider.max = Math.ceil(this.axis.length / 1000);
        const path = [];
        this.history.events.forEach((event, i) => {
            if (this.isMark(i)) path.push(`M${(this.axis.toAxis(this.history.times[i]) / this.axis.length * 1000).toFixed(1)} 0v8`);
        });
        this.markPath.setAttribute("d", path.join(""));
    }

    /** Whether the event is one to step to: the log shows it, and the game had begun. */
    isMark(index) {
        return this.history.times[index] > this.start && !this.eventLog.isRoutine(this.history.events[index]);
    }

    /** Show the game at `time`; `count` says how many events had happened, when some came at that very moment. */
    goTo(time, count = null) {
        // With a count it is a certain event: also one the server's clock puts just after now.
        if (count === null && time >= this.end) {
            this.goLive();
            return;
        }
        const moment = Math.max(time, this.start);
        if (!this.past) {
            this.past = new PastLayer(this.map, this.layer.config, this.state);
            this.layer.map = offscreenMap(this.map, (...args) => {
                // Something of now asks for the map, e.g. "Locate" in the inbox.
                this.goLive();
                this.map.showPlace(...args);
            });
            this.card.setLookingBack(true);
        }
        this.past.trailShownSeconds = this.layer.trailShownSeconds; // as picked in the map settings
        this.past.seek(this.history.events, count ?? this.history.countAt(moment), moment);
        this.queueDraw();
    }

    /** Draw at the next frame, once however fast the slider moves. */
    queueDraw() {
        this.frame ??= requestAnimationFrame(() => this.draw());
    }

    draw() {
        if (this.frame !== null) cancelAnimationFrame(this.frame);
        this.frame = null;
        if (!this.past) return;
        this.past.draw();
        this.drawReview();
        this.tools.showScoresOf(this.past, `As it was at ${momentText(this.past.time)}`);
        this.renderBar();
    }

    /** Give the live layer its map back. */
    goLive() {
        this.pause();
        this.reviewLayer.clearLayers();
        if (this.past) {
            const {bounties, challenges} = this.layer.map;
            const data = (places) => new Map([...places].map(([id, place]) => [id, place.data]));
            this.past = null;
            this.layer.map = this.map;
            syncPlaces(this.map, data(bounties), data(challenges));
            this.card.setLookingBack(false);
            this.layer.renderAll();
            this.tools.showScoresOf(this.layer);
        }
        if (this.isOpen) this.renderBar();
    }

    // The moment shown, and how many events had happened: at the end when the map is live.
    get time() {
        return this.past?.time ?? this.end;
    }

    get count() {
        return this.past?.applied ?? this.history.events.length;
    }

    stepTime(seconds) {
        this.pause();
        this.goTo(this.time + seconds * 1000);
    }

    /** To just before the last event that had happened. */
    stepBack() {
        this.pause();
        const index = this.lastMark();
        if (index === -1) this.goTo(this.start);
        else this.goTo(this.history.times[index], index);
    }

    /** To just after the next event. */
    stepOn() {
        this.pause();
        const index = this.nextMark();
        if (index === -1) this.goLive();
        else this.goTo(this.history.times[index], index + 1);
    }

    lastMark() {
        for (let i = this.count - 1; i >= 0; i--) if (this.isMark(i)) return i;
        return -1;
    }

    nextMark() {
        for (let i = this.count; i < this.history.events.length; i++) if (this.isMark(i)) return i;
        return -1;
    }

    play() {
        this.keys.stop();
        if (!this.past) this.goTo(this.start); // at the end: from the start
        this.playTimer = setInterval(() => {
            this.moveAlong(Number(this.speed.value) * PLAY_TICK_MS);
        }, PLAY_TICK_MS);
        this.renderBar();
    }

    /** Move by `ms` on the slider, so that quiet stretches pass quickly. Negative goes back. */
    moveAlong(ms) {
        const to = this.axis.toAxis(this.time) + ms;
        if (to >= this.axis.length) this.goLive();
        else this.goTo(this.axis.toTime(Math.max(0, to)));
    }

    /** Stop moving by itself: playing, or an arrow key that is held. */
    pause() {
        this.keys.stop();
        if (!this.playTimer) return;
        clearInterval(this.playTimer);
        this.playTimer = null;
        this.renderBar();
    }

    renderBar() {
        if (!this.isOpen) return;
        const back = this.past !== null;
        this.strip.classList.toggle("bg-warning", back);
        this.strip.classList.toggle("text-warning-content", back);
        const label = back ? "Looking back. The inbox and the game's controls are live." : "Live. Slide back to see an earlier moment.";
        if (this.stateLabel.textContent !== label) this.stateLabel.textContent = label;
        this.liveButton.textContent = back ? "Back to live" : "Close";
        this.playButton.textContent = this.playTimer ? "⏸" : "▶";
        this.playButton.title = this.playTimer ? "Pause" : "Play";
        this.playButton.setAttribute("aria-label", this.playButton.title);
        this.clock.textContent = momentText(this.time);
        this.slider.value = back ? Math.floor(this.axis.toAxis(this.time) / 1000) : this.slider.max;
        this.slider.setAttribute("aria-valuetext", this.clock.textContent);
        this.around.replaceChildren(this.eventLine("Last", this.lastMark()), this.eventLine("Next", this.nextMark()));
    }

    eventLine(label, index) {
        const line = document.createElement("div");
        line.className = "truncate";
        if (index === -1) return line;
        const event = this.history.events[index];
        const said = document.createElement("span");
        said.append(...this.eventLog.describe(event));
        line.textContent = `${label}: ${momentText(this.history.times[index])} ${said.textContent}`;
        line.title = line.textContent;
        return line;
    }

    /** Look back at an inbox item: just before it happened, with the team and the place in view. */
    async startReview({kind, item, place}) {
        const openedBar = this.review?.openedBar ?? !this.isOpen;
        if (!await this.open()) return;
        this.pause();
        const index = this.history.indexOfItem(kind, item);
        this.review = {kind, id: item.id, team: item.team, place, openedBar};
        if (index === -1) this.goTo(new Date(item.at).getTime());
        else this.goTo(this.history.times[index], index);
        this.draw(); // now: showing the place needs it on the map
        const position = this.past?.positions.get(item.team);
        if (place && this.map.placesOf(place.kind).has(place.id)) {
            this.map.showPlace(place.kind, place.id, position ? [position] : []);
        } else {
            this.card.select(null);
            if (position) this.tools.focusOn(position);
            else showMap();
        }
    }

    /** The item under review left the inbox, here or elsewhere: back to now. */
    endReviewWhenDone() {
        if (!this.review || this.layer[this.review.kind].has(this.review.id)) return;
        if (this.review.openedBar) this.close();
        else {
            this.review = null;
            this.goLive();
        }
    }

    /** The team's trail that the GPS check looks at, how near it had to be, and where it went next. */
    drawReview() {
        this.reviewLayer.clearLayers();
        if (!this.review) return;
        const color = this.past.teams.get(this.review.team)?.color ?? REVIEW_COLOR;
        const now = this.past.time;
        const from = now - this.layer.claimRules.grace_seconds * 1000;
        const behind = [];
        const ahead = [];
        this.history.events.forEach(({event_type: type, event_content: content}, i) => {
            if (type !== "team.position" || content.team !== this.review.team) return;
            const spot = [content.latitude, content.longitude];
            if (i < this.past.applied) {
                // Where the team was when the check's time began counts too (game/claims.py).
                if (this.history.times[i] < from) behind.length = 0;
                behind.push(spot);
            } else if (this.history.times[i] <= now + REVIEW_AHEAD_MS) ahead.push(spot);
        });
        const line = (spots, options) => spots.length > 1 && L.polyline(spots, {
            pane: "trails", color, interactive: false, lineCap: "round", ...options,
        }).addTo(this.reviewLayer);
        line(behind, {weight: 5});
        line([...behind.slice(-1), ...ahead], {weight: 3, dashArray: "4 8", opacity: 0.7});
        const {place} = this.review;
        // Only a claim or a started challenge had to be this near.
        const started = this.review.kind === "challengeStartFlags";
        const radius = started ? this.layer.challengeStartDistance : this.layer.claimRules.max_distance_m;
        const point = place?.kind === "route_point" || started ? this.map.placesOf(place.kind).get(place.id)?.data : null;
        if (point) {
            // Dark dashes on white: it often lies on the route point's own circle, which has any colour.
            for (const look of [{color: "#ffffff", weight: 4}, {color: "#111827", weight: 2, dashArray: "6 6"}]) {
                L.circle([point.latitude, point.longitude], {
                    pane: "highlights", radius, fill: false, interactive: false, ...look,
                }).addTo(this.reviewLayer);
            }
        }
    }
}

/** A moment to the second, in the viewer's time zone: "14:32:05", with the day when that was not today. */
function momentText(time) {
    const date = new Date(time);
    const clock = date.toLocaleTimeString([], {hour: "2-digit", minute: "2-digit", second: "2-digit"});
    if (date.toDateString() === new Date(gameNow()).toDateString()) return clock;
    return `${date.toLocaleDateString([], {day: "numeric", month: "short"})}, ${clock}`;
}
