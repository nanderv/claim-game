/*
 * GameLayer turns a MapView into a live game map.
 *
 * 1. It loads the current state (teams, claims, open bounties, team positions,
 *    latest event id)
 *    from Django, so the map is correct even if the event stream is down.
 * 2. It then opens the event stream from the eventer for events after that id.
 *    The browser resumes automatically after a dropped connection by sending
 *    the last event id it saw; if the stream closes for good (an expired
 *    token, or the eventer answering 204 because the page missed too many
 *    events to replay), the layer reloads the state and reconnects.
 *
 * Applying an event is idempotent, so seeing one twice is harmless.
 *
 * Event ids are handed out when an event is inserted, not when it commits, so
 * an event can arrive after one with a higher id. The eventer therefore sends
 * every event regardless of id and replays recent ones on (re)connect; the
 * layer skips ids it has already applied (seenEvents), seeded with the ids the
 * state already contains (`recent_event_ids`). Without that, a replayed old
 * position or coin event would undo newer state.
 *
 * Coins: every team's balance comes with the state. An event that moved coins
 * (a claim, a bounty, a `team.coins` adjustment, ...) carries the balances it
 * left (`balances`, see game/coins.py). Claiming costs coins (`claim_costs`);
 * bounties pay their coins to the team that wins them.
 *
 * Bounties: the helpdesk awards them, or teams claim them with a photo from the
 * bounty's popup when the game says so (`bounty_photo_claims`,
 * bounties/claims.py). The photo lands in the helpdesk inbox (bountyClaims;
 * helpdesk-inbox.js), which approves or rejects it; in instant mode the team
 * wins at once and the helpdesk can undo it.
 *
 * Team positions: in simulated games players put their team on a route point,
 * bounty or challenge (with a location) with "Move my team here"; the helpdesk can move any team.
 * With a travel speed or a clock of its own in the game, a dialog asks first: travel or instantly (askMove). Teams
 * go stop by stop along the tram network, so the trail shows a route (routeTo). In live
 * games nobody can move a team, not even the helpdesk: positions come from
 * players' phones (the Telegram bot). The team marker is the average of its
 * members, and members' own dots are shown to their team
 * and the helpdesk. While a player shares their live location, silence means
 * they stand still, so they show as "live" (see liveStatus), until the game stops tracking. Positions of
 * players who stopped sharing fade after STALE_SECONDS, but stay on the map;
 * members' own dots go away after MEMBER_HIDE_SECONDS. Which positions a viewer gets is decided by the server.
 *
 * Claims: several teams can claim a route point, up to `claim_capacity`
 * (null: every team), each team once. The cost grows with the number of teams
 * that claimed it before. The circle shows a slice per team (claimStyle).
 * The page sends the cost it showed; when another team claimed in between and
 * the price went up, the server refuses and the player is asked again.
 * The claim mode (`claim_mode`, Game.ClaimMode) sets the costs and capacity
 * the server sends.
 *
 * Winner takes all: teams claim 1 up to `claim_raise_max` more than the
 * highest claim on a route point. With `claims_mandatory` (claimsMandatory)
 * they must claim every route point they pass (honour system) unless they
 * hold its highest claim; otherwise claiming is optional, and nothing below
 * burns or goes below 0: a claim the team cannot afford is not offered. The leader may top up its own claim,
 * until it leads the next claim (or 0) by `claim_raise_max` (raiseRoom); they
 * pick how much (askRaise). A claim costs what it adds to the team's own claim
 * there (wtaCost); being outbid refunds nothing. A team that cannot afford
 * even the smallest claim does what the game sets for that, by whether
 * another team claimed the route point (burnRule): it pays a flat fee or
 * that smallest claim without claiming (burnPrice), or with "claim_anyway"
 * makes that smallest claim anyway, going below 0. With `burn_to_holder` it
 * pays the team holding the highest claim instead of the bank, on a route
 * point another team claimed (owesTo). The highest claim holds the route
 * point and takes the top of its circle. The page sends the highest claim it
 * showed; when another team claimed in between, the player picks again.
 *
 * GPS check: a claim or unclaim should come from near the route point: your
 * team's trail came near it (claimCheck), at one of its positions or on the
 * straight line between two of them. GPS can be wrong, so this never blocks
 * anything: the player is asked whether they are really there, and what the
 * trail does not back up lands in the helpdesk inbox (claimFlags; helpdesk-inbox.js).
 * The server runs the same check, with a little slack (game/claims.py).
 */
"use strict";

/** The server answered with a page instead of JSON: the login page, as the session expired. */
class SessionExpired extends Error {}

function isJson(response) {
    return (response.headers.get("Content-Type") || "").includes("application/json");
}

// After the event stream is lost, get fresh state after RESYNC_DELAY_MS, and
// twice as long after each further failure, up to RESYNC_MAX_DELAY_MS. Each
// wait is cut by a random part of up to half, so phones that lost the server
// together do not all come back at the same moment.
const RESYNC_DELAY_MS = 3000;
const RESYNC_MAX_DELAY_MS = 60 * 1000;
// A request that gets no answer in this long is given up on, instead of
// leaving its button at "Waiting…".
const REQUEST_TIMEOUT_MS = 15 * 1000;
const STALE_SECONDS = 5 * 60;
// Members' own dots are left off the map once their location is older than this.
const MEMBER_HIDE_SECONDS = 30 * 60;
// Matches LIVE_QUIET_LIMIT in game/tracking.py: a live share that sent nothing
// for longer than this may have lost its connection.
const LIVE_QUIET_SECONDS = 15 * 60;
const CLOCK_TICK_MS = 30 * 1000;
// How many applied event ids are remembered to skip replays. The eventer
// replays two minutes of events, so this only needs to cover that.
const SEEN_EVENTS_KEPT = 5000;
// The helpdesk's choices for a game (Game.Override on the server).
const GOALS_RELOAD_MS = 1000; // claims often come in bursts: reload the goals once they settle
const MAX_DROPS_SHOWN = 3; // the helpdesk panel lists this many upcoming bounty drops
const PLAN_STOPS_KEY = "claimgame.planStops"; // localStorage: whether planned moves take in the stops on the way
const PLAN_AHEAD_MS = 15 * 60 * 1000; // a planned move is proposed this far ahead without a travel estimate
const REWARD_RING_COLOR = "#10b981"; // emerald: route points a reward to pick would claim
const OVERRIDES = [["schedule", "Run on schedule"], ["active", "Force active"], ["inactive", "Force inactive"]];

class GameLayer {
    constructor(mapView, config) {
        this.map = mapView;
        this.config = config;
        this.teams = new Map();   // team id -> {id, name, color, coins}
        this.coinEvents = new Map();
        this.pendingEvents = new Map(); // team id → the latest event whose pending coins were applied // team id -> id of the newest event whose balance was applied
        this.claimCosts = [0];
        this.unclaimEnabled = true;
        this.claimCapacity = null; // teams per route point; null: no limit
        this.claims = new Map();  // route point id -> Map of team id -> amount (winner takes all; else 0)
        this.claimMode = "first_come";
        this.claimRaiseMax = 5;
        this.pending = new Set(); // route point ids with a request in flight
        // Winner takes all: team id -> how much it raised on its last claim, the next claim's default.
        // Only in memory: a reload starts again at +1.
        this.lastRaise = new Map();
        this.positions = new Map(); // team id -> {team, route_point, bounty, challenge, latitude, longitude, at, source}
        this.members = new Map();   // user id -> {team, user, name, latitude, longitude, accuracy, at}
        this.trails = new Map();    // team id -> [{latitude, longitude, at}], oldest first
        this.trailSeconds = 0;      // how far back the server sends trails
        this.trailShownSeconds = null; // how much of that to draw (map settings); null: all of it
        this.memberPositionsShown = false; // draw members' own dots (map settings)
        this.claimRules = {max_distance_m: 0, grace_seconds: 0};
        this.claimFlags = new Map(); // helpdesk inbox: flag id -> {id, team, route_point, action, distance_m, at}
        // Helpdesk inbox: shortfalls after turned-down pending coins, review id -> the review
        // (game/shortfalls.py review_to_dict).
        this.pendingReviews = new Map();
        this.bountyPhotoClaims = "off"; // how teams claim bounties: "off" or "review" (with a photo, bounties/claims.py)
        // Photos of bounties waiting for the helpdesk: claim id -> {id, bounty, name, team, photo, note,
        // distance_m, instant, coins, at}. The helpdesk gets every team's (its inbox), a team its own.
        this.bountyClaims = new Map();
        // Rewards won with several options, still to pick from (game/rewards.py): id -> {id, team, title, options}.
        // A team gets its own; the helpdesk every team's.
        this.rewardChoices = new Map();
        // `reward.given` events told already (the request result and the stream can both bring one).
        this.toldGiven = new Set();
        // Other picks that wait for the team, shown with its rewards (setPick): key -> {title, label, onClick, note}.
        this.otherPicks = new Map();
        this.rewardsPanel = null;
        // Helpdesk: photos waiting in the teams' photo books (photobook/play.py): entry id ->
        // {id, task, name, team, photo, note, status, coins, reason, at}.
        this.photoBookEntries = new Map();
        // Ids of photobook.review events the team was told about: the stream may bring one twice.
        this.toldPhotoReviews = new Set();
        this.sendingPhoto = new Set(); // bounty ids a photo is being uploaded for
        this.moving = false;      // a move request is in flight
        this.bountyDrops = [];    // helpdesk: drops still to come, next first: {id, scheduled_at, rules}
        this.droppingId = null;   // helpdesk: the drop a "Drop now" request is in flight for
        this.challengesLeft = 0;  // helpdesk: challenges that can still drop
        // The dropped challenges, for the list: id -> {id, name, reward_options, reward_text,
        // has_location, status ("open", "won" or "closed"), teams (who did it, first one first)}. Those that did not drop
        // yet are secret (only the setup pages list them).
        this.challengeList = new Map();
        // The open challenges in full (description too), also those without a location: id -> data.
        // Those with a location are on the map as well (map.challenges).
        this.openChallenges = new Map();
        this.timesUp = new Map(); // challenge id -> the deadline that passed, once drawn so
        // Helpdesk: the share of the challenges that drops before those out of time can drop again
        // (null: never), and how many dropped since they last did (challenges/play.py `_shuffle`).
        this.challengeReshufflePercent = null;
        this.challengesDealt = 0;
        this.droppingChallenges = false; // helpdesk: a "Drop challenges" request is in flight
        this.challengeTeamReports = false; // teams report challenges they did (challenges/reports.py)
        // When hand-ins pay (Game.RewardApproval): "automatic", "pending" (coins at once) or "helpdesk".
        this.rewardApproval = "helpdesk";
        this.challengeOneAtATime = false; // teams start an attempt first, one team at a time (challenges/attempts.py)
        this.challengeStartDistance = 0; // how near a team must be to start one without a warning, in m; 0: anywhere
        // Helpdesk inbox: challenges started further away than that: attempt id -> {id, challenge, name, code,
        // team, distance_m, at}.
        this.challengeStartFlags = new Map();
        this.startingAttempt = new Set(); // challenge ids an attempt is being started or stopped for
        this.challengeMultiTeam = false; // several teams can do a challenge: their reports do not compete
        // Reports of challenges waiting for the helpdesk: report id -> {id, challenge, name, code, team, note,
        // instant (awarded as it came in), coins, at}.
        // The helpdesk gets every team's (its inbox), a team its own.
        this.challengeReports = new Map();
        this.reportingChallenge = new Set(); // challenge ids a report is being sent for
        this.bountiesEnabled = true;
        this.override = "schedule";   // the helpdesk's override: "schedule", "active" or "inactive"
        this.trackingMarginMs = 0;    // live games track this long before their start and after their end
        this.startsAt = null;         // Date players may start playing; null: not scheduled
        this.endsAt = null;
        this.wasOpen = null;          // isOpen() at the last render
        this.scoresRevealed = false;  // the helpdesk showed every team's hidden points (game/score.py)
        this.questPointsSecret = false;  // other teams' played quests score in secret (quests/feature.py)
        this.scoresHidden = false;    // the helpdesk hid the scores from the teams: each sees only its own
        this.seesAll = false;         // this viewer sees every team's points even then (helpdesk, spectators)
        this.coinsEnabled = true;     // the game uses coins (Game.coins_enabled)
        this.coinsHidden = false;     // the game hides the other teams' coins from this viewer (their coins are null)
        this.goalsEnabled = false;
        this.goals = [];              // every goal with where each team stands (goals/scoring.py standings)
        this.goalsTimer = null;       // a reload of the goals waits for claims to settle
        this.scoreEntries = new Map(); // id -> the score entries this viewer sees (game/score.py)
        this.panel = null;
        this.myTeam = null;
        this.isHelpdesk = false;
        this.simulated = false;
        this.travelSpeed = null;      // km/h teams travel at in a simulated game, for estimates; null: none
        this.clock = null;            // a simulated game's own clock (setClock); null: real time
        this.clockEvent = 0;
        this.settingClock = false;    // helpdesk: a request to set the clock is in flight
        this.plannedMoves = new Map(); // id -> {id, team, at, name, latitude, longitude}: your team's, or all (helpdesk)
        this.lastEventId = 0;
        this.seenEvents = new Set(); // ids of applied events, oldest first
        this.source = null;
        this.streamFailures = 0;      // times in a row the event stream was lost; 0 once it is open
        this.awaitingReturn = false;  // a resync waits for the page to be shown or online again
        this.toldSessionExpired = false;
        this.seenMoves = new Set();   // ids of move.plan and move.cancel events applied
        this.dirty = new Set();       // what scheduleRender draws at the next frame
        this.renderFrame = null;
    }

    async start() {
        gameNow = () => this.now();
        await this.loadState();
        this.connect();
        // Ages ("2 min ago") and fading move on without events.
        setInterval(() => {
            // Players' claim buttons come and go with the game's times.
            if (this.wasOpen !== this.isOpen()) {
                this.renderRoutePoints();
                for (const id of this.map.bounties.keys()) this.renderBounty(id);
                for (const id of this.map.challenges.keys()) this.renderChallenge(id);
                this.onChange?.(); // the challenge list's report buttons
            }
            this.flagsChanged(); // the inbox shows ages
            this.renderTeams({allTrails: true}); // every trail fades
            this.renderMembers();
            this.renderPanel();
        }, CLOCK_TICK_MS);
        // Challenges with a time limit count down (challenges/time_limits.py).
        setInterval(() => {
            tickChallengeClocks();
            this.checkChallengeTimes();
            this.renderClock();
        }, 1000);
    }

    /** Redraw the challenges whose time was just up: teams can no longer start or report them. */
    checkChallengeTimes() {
        let changed = false;
        for (const [id, {status, expires_at: expiresAt}] of this.challengeList) {
            if (status !== "open" || !challengeTimeIsUp({expires_at: expiresAt})
                || this.timesUp.get(id) === expiresAt) continue;
            this.timesUp.set(id, expiresAt);
            this.renderChallenge(id);
            changed = true;
        }
        if (changed) this.onChange?.();
    }

    /** Put where a challenge's clock stands ({time_limit, expires_at, time_left_seconds}) in every copy of it. */
    setChallengeClock(id, {time_limit, expires_at, time_left_seconds}) {
        const clock = {time_limit, expires_at, time_left_seconds};
        for (const data of [this.challengeList.get(id), this.openChallenges.get(id), this.map.challenges.get(id)?.data]) {
            if (data) Object.assign(data, clock);
        }
    }

    async loadState() {
        const response = await fetch(this.config.stateUrl, {credentials: "same-origin"});
        if (!response.ok) {
            throw new Error(`Loading game state failed: ${response.status}`);
        }
        if (!isJson(response)) throw new SessionExpired();
        this.setState(await response.json());
        // The events since the last state did not come through the stream
        // (it had failed): the event log fetches them itself.
        document.dispatchEvent(new CustomEvent("game:state"));
    }

    /** Take over a whole game state, as the server sends it (game/views.py game_state), and draw it. */
    setState(state) {
        this.teams = new Map(state.teams.map((team) => [team.id, team]));
        this.coinEvents = new Map();
        this.scoreEntries = new Map((state.score_entries ?? []).map((entry) => [entry.id, entry]));
        this.scoresRevealed = state.scores_revealed ?? false;
        this.questPointsSecret = state.quest_points_secret ?? false;
        this.scoresHidden = state.scores_hidden ?? false;
        this.seesAll = state.sees_all ?? false;
        this.coinsHidden = state.coins_hidden ?? false;
        // Without coins teams cannot claim: route points only come as rewards (or from the helpdesk).
        this.coinsEnabled = state.coins_enabled ?? true;
        this.goalsEnabled = state.goals_enabled ?? false;
        this.goals = state.goals ?? [];
        this.claimCosts = state.claim_costs?.length ? state.claim_costs : [0];
        this.unclaimEnabled = state.unclaim_enabled;
        this.myTeam = state.my_team;
        this.isHelpdesk = state.is_helpdesk;
        this.simulated = state.simulated;
        this.travelSpeed = state.travel_speed_kmh ?? null;
        this.clock = null;
        if (state.clock) this.setClock(state.clock, Date.now() - new Date(state.clock.server_time).getTime());
        this.clockEvent = state.last_event_id; // an older game.clock event changes nothing
        this.plannedMoves = new Map((state.planned_moves ?? []).map((move) => [move.id, move]));
        this.claimCapacity = state.claim_capacity ?? null;
        this.claimMode = state.claim_mode;
        this.claimRaiseMax = state.claim_raise_max;
        this.claimsMandatory = state.claims_mandatory ?? true;
        this.burnRules = {
            unclaimed: {cost: state.burn_cost_unclaimed, fee: state.burn_fee_unclaimed},
            claimed: {cost: state.burn_cost_claimed, fee: state.burn_fee_claimed},
        };
        this.burnToHolder = state.burn_to_holder;
        this.burnWhenCheaper = state.burn_when_cheaper;
        this.claims = new Map();
        for (const c of state.claims) this.claimsOn(c.route_point).set(c.team, c.amount ?? 0);
        this.positions = new Map(state.positions.map((p) => [p.team, p]));
        this.members = new Map(state.members.map((m) => [m.user, m]));
        this.trailSeconds = state.trail_seconds;
        this.claimRules = state.claim_rules;
        this.claimFlags = new Map((state.claim_flags ?? []).map((f) => [f.id, f]));
        this.pendingReviews = new Map((state.pending_reviews ?? []).map((r) => [r.id, r]));
        this.bountyPhotoClaims = state.bounty_photo_claims ?? "off";
        this.bountyClaims = new Map((state.bounty_claims ?? []).map((c) => [c.id, c]));
        this.rewardChoices = new Map((state.reward_choices ?? []).map((c) => [c.id, c]));
        // The route points are drawn below, with all the rest of the state.
        this.rewardChoicesChanged({popups: false});
        this.photoBookEntries = new Map((state.photobook_entries ?? []).map((e) => [e.id, e]));
        this.bountyDrops = state.bounty_drops ?? [];
        this.bountiesEnabled = state.bounties_enabled ?? false;
        this.challengesLeft = state.challenges_left ?? 0;
        this.challengeReshufflePercent = state.challenge_reshuffle_percent ?? null;
        this.challengesDealt = state.challenges_dealt ?? 0;
        this.challengeStartCount = state.challenge_start_count ?? 0;
        this.challengeRetryFailed = state.challenge_retry_failed ?? true;
        this.challengeTeamReports = state.challenge_team_reports ?? false;
        this.rewardApproval = state.reward_approval ?? "helpdesk";
        this.challengeOneAtATime = state.challenge_one_at_a_time ?? false;
        this.challengeStartDistance = state.challenge_start_distance_m ?? 0;
        this.challengeStartFlags = new Map((state.challenge_start_flags ?? []).map((f) => [f.id, f]));
        this.challengeMultiTeam = state.challenge_multi_team ?? false;
        this.challengeReports = new Map((state.challenge_reports ?? []).map((r) => [r.id, r]));
        this.trails = new Map();
        for (const point of state.trails) {
            this.trailOf(point.team).push(point);
        }
        this.override = state.override;
        this.trackingMarginMs = state.tracking_margin_seconds * 1000;
        this.startsAt = state.starts_at ? new Date(state.starts_at) : null;
        this.endsAt = state.ends_at ? new Date(state.ends_at) : null;
        this.lastEventId = state.last_event_id;
        for (const id of state.recent_event_ids ?? []) this.markSeen(id);
        this.streamToken = state.stream_token;
        this.map.setBounties(state.bounties ?? []);
        this.challengeList = new Map((state.challenge_list ?? []).map((c) => [c.id, c]));
        this.openChallenges = new Map((state.challenges ?? []).map((c) => [c.id, c]));
        this.map.setChallenges(state.challenges ?? []);
        this.renderAll();
        this.onChange?.();
    }

    /**
     * The moment this layer shows, in ms: the time in the game (Game.now), which is the real time unless
     * the game has a clock of its own; or for the timeline's a moment in the past (timeline.js).
     */
    now() {
        if (!this.clock) return Date.now();
        const {at, since, skew} = this.clock;
        return since === null ? at : at + Math.max(0, Date.now() - skew - since);
    }

    /** Whether the game ignores its times and the override (Game.always_open): simulated, without a clock. */
    get alwaysOpen() {
        return this.simulated && !this.clock;
    }

    /** Where the game's own clock stands (game/clock.py clock_dict); `skew`: how far this device's clock is off. */
    setClock({at, since}, skew = this.clock?.skew ?? 0) {
        this.clock = {at: new Date(at).getTime(), since: since ? new Date(since).getTime() : null, skew};
    }

    renderAll() {
        this.renderRoutePoints();
        for (const id of this.map.bounties.keys()) {
            this.renderBounty(id);
        }
        for (const id of this.map.challenges.keys()) {
            this.renderChallenge(id);
        }
        this.renderTeams({allTrails: true});
        this.renderMembers();
        this.renderPanel();
        this.renderCoins();
        this.renderClock();
        this.flagsChanged();
    }

    connect() {
        const params = new URLSearchParams({
            game: this.config.gameId,
            after: this.lastEventId,
            token: this.streamToken,
        });
        this.source = new EventSource(`${this.config.eventsUrl}?${params}`);
        this.source.onopen = () => {
            this.streamFailures = 0;
        };

        this.source.onmessage = (message) => {
            const event = JSON.parse(message.data);
            this.lastEventId = Math.max(this.lastEventId, event.id);
            if (this.seenEvents.has(event.id)) return;
            this.markSeen(event.id);
            this.apply(event);
            // Lets other parts of the page (the event log) follow the stream.
            document.dispatchEvent(new CustomEvent("game:event", {detail: event}));
        };

        this.source.onerror = () => {
            // While CONNECTING the browser retries by itself. CLOSED means it
            // gave up (the token expired, or we fell too far behind to catch
            // up): get fresh state and a new token.
            if (this.source.readyState === EventSource.CLOSED) {
                this.source.close();
                this.scheduleResync();
            }
        };
    }

    /**
     * Resync after a wait that doubles with each failure in a row. Only an open
     * stream resets it: when the eventer is down but the app is not, the state
     * loads fine and the stream fails again right after.
     */
    scheduleResync() {
        const delay = Math.min(RESYNC_DELAY_MS * 2 ** this.streamFailures, RESYNC_MAX_DELAY_MS);
        this.streamFailures++;
        setTimeout(() => this.resync(), delay * (0.5 + Math.random() / 2));
    }

    /** Remember that event `id` was applied (or is part of the loaded state). */
    markSeen(id) {
        this.seenEvents.delete(id); // re-adding moves it to the end
        this.seenEvents.add(id);
        if (this.seenEvents.size > SEEN_EVENTS_KEPT) {
            this.seenEvents.delete(this.seenEvents.values().next().value);
        }
    }

    async resync() {
        // A hidden page or a phone without a connection would only fail and
        // retry: wait until it is back, then resync at once.
        if (document.hidden || !navigator.onLine) {
            if (this.awaitingReturn) return;
            this.awaitingReturn = true;
            const back = () => {
                if (document.hidden || !navigator.onLine) return;
                document.removeEventListener("visibilitychange", back);
                window.removeEventListener("online", back);
                this.awaitingReturn = false;
                this.resync();
            };
            document.addEventListener("visibilitychange", back);
            window.addEventListener("online", back);
            return;
        }
        try {
            await this.loadState();
            this.connect();
        } catch (error) {
            if (error instanceof SessionExpired) {
                this.sessionExpired();
                return;
            }
            console.warn("Resync failed, retrying", error);
            this.scheduleResync();
        }
    }

    /** Logged out (the session expired): only logging in again helps. */
    sessionExpired() {
        if (this.toldSessionExpired) return;
        this.toldSessionExpired = true;
        openDialog({
            title: "Logged out",
            body: [textElement("p", "Your session has expired. Reload the page to log in again.")],
            actions: [{label: "Reload", primary: true, value: () => location.reload()}],
        });
    }

    apply(event) {
        const content = event.event_content || {};
        if (content.balances) this.applyBalances(event);
        if (content.pending) this.applyPending(event);
        if (content.score_entries) this.applyScoreEntries(content.score_entries);
        if (event.event_type === "reward.choice") {
            // Only the team picks its rewards: the helpdesk and spectators see the event without being asked.
            if (content.team !== this.myTeam || this.isHelpdesk) return;
            // The same event can arrive twice (request result and stream): tell only once.
            const fresh = !this.rewardChoices.has(content.choice.id);
            this.rewardChoices.set(content.choice.id, content.choice);
            this.rewardChoicesChanged();
            if (fresh) {
                showToast(content.choice.on_map
                    ? `${content.choice.title}: pick a ${term("route_point")} on the map to claim.`
                    : `${content.choice.title}: pick your reward.`, {seconds: 8});
            }
            return;
        }
        if (event.event_type === "reward.pick") {
            if (this.rewardChoices.delete(content.choice)) this.rewardChoicesChanged();
            return;
        }
        if (event.event_type === "reward.given") {
            // The helpdesk approved a pending win: what its reward held back came (game/rewards.py).
            if (content.team === this.myTeam && !this.isHelpdesk && !this.toldGiven.has(event.id)) {
                this.toldGiven.add(event.id);
                showToast(`${content.title}: checked. You got ${(content.given ?? []).map((g) => g.text).join(", ")}.`,
                    {seconds: 8});
            }
            return;
        }
        if (event.event_type === "team.position") {
            this.applyPosition({...content, at: content.at ?? event.timestamp, event: event.id});
            this.plannedMoves.delete(content.planned);
            return;
        }
        if (event.event_type === "member.position") {
            this.members.set(content.user, content);
            this.scheduleRender("members", "panel");
            return;
        }
        if (event.event_type === "bounty.spawn" || event.event_type === "bounty.double") {
            this.dropDone(content.drop);
        }
        if (event.event_type === "bounty.spawn") {
            for (const bounty of content.bounties || []) {
                this.map.addBounty(bounty);
                this.renderBounty(bounty.id);
            }
            return;
        }
        if (event.event_type === "bounty.double") {
            for (const bounty of content.bounties || []) {
                this.map.updateBounty(bounty);
                this.renderBounty(bounty.id);
            }
            return;
        }
        if (event.event_type === "bounty.complete") {
            this.map.removeBounty(content.bounty);
            this.onChange?.();
            return;
        }
        if (event.event_type === "coins.review" || event.event_type === "coins.review_resolved") {
            // Reaches the team too (it moves coins); only the helpdesk keeps an inbox of them.
            const review = content.review;
            if (this.isHelpdesk && review?.id != null) {
                if (review.status === "") this.pendingReviews.set(review.id, review);
                else this.pendingReviews.delete(review.id);
                this.flagsChanged();
            }
            return;
        }
        if (event.event_type === "photobook.entry") {
            // Reaches the team and the helpdesk; only the helpdesk keeps an inbox of them.
            if (this.isHelpdesk) {
                this.photoBookEntries.set(content.id, content);
                this.flagsChanged();
            }
            return;
        }
        if (event.event_type === "photobook.review") {
            if (this.photoBookEntries.delete(content.entry)) this.flagsChanged();
            if (content.team === this.myTeam && !this.isHelpdesk && !this.toldPhotoReviews.has(event.id)) {
                this.toldPhotoReviews.add(event.id);
                this.tellPhotoReviewed(content);
            }
            return;
        }
        if (event.event_type === "bounty.claim") {
            this.bountyClaims.set(content.id, content);
            this.bountyClaimsChanged(content.bounty);
            return;
        }
        if (event.event_type === "bounty.claim_resolved") {
            // The same event can arrive twice (request result and stream): only the first counts.
            if (!this.bountyClaims.delete(content.claim)) return;
            this.bountyClaimsChanged(content.bounty);
            if (content.team === this.myTeam && !this.isHelpdesk) this.tellClaimResolved(content);
            return;
        }
        if (event.event_type === "bounty.reopen") {
            // The helpdesk undid a win: the bounty is back on the map.
            if (content.data) this.map.addBounty(content.data);
            this.renderBounty(content.bounty);
            this.onChange?.();
            return;
        }
        if (event.event_type === "challenge.spawn") {
            // The same event can arrive twice (request result and stream): count only new ones.
            for (const challenge of content.challenges || []) {
                if (this.openChallenges.has(challenge.id)) continue;
                this.openChallenges.set(challenge.id, challenge);
                const listed = this.challengeList.get(challenge.id);
                if (listed?.status === "won") continue; // the award came in first
                this.challengeList.set(challenge.id, {
                    teams: [], ...listed, ...challenge, status: "open", timed_out: false,
                    has_location: challenge.latitude != null && challenge.longitude != null,
                });
                this.map.addChallenge(challenge);
                this.renderChallenge(challenge.id);
                this.challengesLeft = Math.max(0, this.challengesLeft - 1);
                this.challengesDealt += 1;
            }
            this.renderPanel();
            this.onChange?.();
            return;
        }
        if (event.event_type === "challenge.shuffle") {
            // Challenges that ran out of time can drop again: they are secret again until they do.
            // The same event can arrive twice (request result and stream): count only the first.
            let returned = 0;
            for (const id of content.challenges ?? []) {
                const listed = this.challengeList.get(id);
                if (listed?.status !== "closed" || !listed.timed_out) continue;
                this.challengeList.delete(id);
                returned += 1;
            }
            if (returned > 0) {
                this.challengesLeft += returned;
                this.challengesDealt = 0;
            }
            this.renderPanel();
            this.onChange?.();
            return;
        }
        if (event.event_type === "challenge.clock") {
            // The clocks of challenges with a time limit started or stopped, with the game.
            for (const clock of content.challenges ?? []) {
                this.setChallengeClock(clock.id, clock);
                this.renderChallenge(clock.id);
            }
            this.onChange?.();
            return;
        }
        if (event.event_type === "challenge.report") {
            // The same event can arrive twice (request result and stream): tell only once.
            const fresh = !this.challengeReports.has(content.id);
            this.challengeReports.set(content.id, content);
            this.challengeReportsChanged(content.challenge);
            if (fresh && content.restored && content.team === this.myTeam && !this.isHelpdesk) {
                showToast(`${content.name} is open again: your report is back with the helpdesk.`, {seconds: 8});
            }
            return;
        }
        if (event.event_type === "challenge.attempt" || event.event_type === "challenge.attempt_end") {
            // Who is trying a challenge, one team at a time (challenges/attempts.py).
            const id = event.event_type === "challenge.attempt" ? content.attempt?.challenge : content.challenge;
            const listed = this.challengeList.get(id);
            if (!listed) return;
            if (event.event_type === "challenge.attempt") {
                this.challengeList.set(id, {...listed, attempt: content.attempt});
            } else if (listed.attempt?.id === content.attempt) {
                // The same event can arrive twice (request result and stream): tell only once.
                this.challengeList.set(id, {...listed, attempt: null});
                if (content.team === this.myTeam && !this.isHelpdesk && content.end === "stopped") {
                    const reason = content.reason ? `: ${content.reason}` : ".";
                    showToast(`The helpdesk stopped your attempt at ${content.name}${reason}`,
                        {kind: "alert-warning", seconds: 10});
                }
            }
            this.renderChallenge(id);
            this.onChange?.();
            // What the helpdesk can do about its start depends on whether it still goes on.
            if (this.challengeStartFlags.size > 0) this.flagsChanged();
            return;
        }
        if (event.event_type === "challenge.start_flag") {
            // Reaches the team too; only the helpdesk keeps an inbox of them.
            if (this.isHelpdesk) {
                this.challengeStartFlags.set(content.id, content);
                this.flagsChanged();
            }
            return;
        }
        if (event.event_type === "challenge.start_checked") {
            if (this.challengeStartFlags.delete(content.attempt)) this.flagsChanged();
            return;
        }
        if (event.event_type === "challenge.report_resolved") {
            // The same event can arrive twice (request result and stream): only the first counts.
            if (!this.challengeReports.delete(content.report)) return;
            this.challengeReportsChanged(content.challenge);
            if (content.team === this.myTeam && !this.isHelpdesk) this.tellReportResolved(content);
            return;
        }
        if (event.event_type === "challenge.complete") {
            // With several teams per challenge it stays open (and on the map) for the other teams.
            // A closed challenge (the helpdesk putting a mistake right) stays closed, off the map.
            const listed = this.challengeList.get(content.challenge);
            const teams = listed?.teams ?? [];
            this.challengeList.set(content.challenge, {
                has_location: false, reward_options: [], reward_text: "", ...listed,
                id: content.challenge, name: content.name ?? listed?.name ?? "A challenge",
                status: content.closed ? "closed" : content.stays_open ? "open" : "won",
                teams: teams.includes(content.team) ? teams : [...teams, content.team],
            });
            if (content.closed) {
                // not on the map
            } else if (content.stays_open) {
                this.renderChallenge(content.challenge);
            } else {
                this.map.removeChallenge(content.challenge);
                this.openChallenges.delete(content.challenge);
            }
            this.renderPanel();
            this.onChange?.();
            return;
        }
        if (event.event_type === "challenge.uncomplete") {
            // The helpdesk took an award back: the challenge is open again (back on the map),
            // unless the helpdesk closed it.
            const listed = this.challengeList.get(content.challenge);
            if (!listed?.teams?.includes(content.team)) return; // the same event twice
            const closed = listed.status === "closed";
            const reopened = {...listed, status: closed ? "closed" : "open",
                teams: listed.teams.filter((t) => t !== content.team)};
            this.challengeList.set(content.challenge, reopened);
            if (!closed && !this.openChallenges.has(content.challenge)) {
                this.openChallenges.set(content.challenge, reopened);
                this.map.addChallenge(reopened);
            }
            this.renderChallenge(content.challenge);
            this.renderPanel();
            this.onChange?.();
            return;
        }
        if (event.event_type === "challenge.update") {
            // Edited on the setup page or in the sheet after it dropped: same status, new details.
            const challenge = content.challenge;
            const listed = this.challengeList.get(challenge.id);
            if (!listed) return;
            const updated = {...listed, ...challenge};
            this.challengeList.set(challenge.id, updated);
            if (this.openChallenges.has(challenge.id)) {
                this.openChallenges.set(challenge.id, updated);
                this.map.removeChallenge(challenge.id);
                this.map.addChallenge(updated);
                this.renderChallenge(challenge.id);
            }
            this.renderPanel();
            this.onChange?.();
            return;
        }
        if (event.event_type === "challenge.close" || event.event_type === "challenge.reopen") {
            // Closed: teams can no longer hand it in, so it leaves the map. Reopened: back as it was.
            const listed = this.challengeList.get(content.challenge);
            if (!listed) return;
            const closed = event.event_type === "challenge.close";
            const status = closed ? "closed" : content.status;
            if (closed && content.expired && !this.isHelpdesk && this.myTeam != null
                && this.challengeAttempt(content.challenge)?.team === this.myTeam
                && ![...this.challengeReports.values()].some((r) => r.challenge === content.challenge)) {
                showToast(`Time ran out for ${content.name}.`, {kind: "alert-warning", seconds: 10});
            }
            Object.assign(listed, {status, timed_out: closed && Boolean(content.expired)});
            this.setChallengeClock(content.challenge, closed ? {time_limit: listed.time_limit} : content);
            if (status === "open") {
                if (!this.openChallenges.has(content.challenge)) {
                    this.openChallenges.set(content.challenge, listed);
                    this.map.addChallenge(listed);
                }
                this.renderChallenge(content.challenge);
            } else {
                this.map.removeChallenge(content.challenge);
                this.openChallenges.delete(content.challenge);
            }
            this.renderPanel();
            this.onChange?.();
            return;
        }
        if (event.event_type === "team.coins" || event.event_type === "team.score") return;
        if (event.event_type === "claim.flag") {
            if (this.isHelpdesk) {
                this.claimFlags.set(content.flag, {...content, id: content.flag, at: event.timestamp});
                this.flagsChanged();
                this.render(content.route_point);
            }
            return;
        }
        if (event.event_type === "claim.flag_resolved") {
            if (this.claimFlags.delete(content.flag)) {
                this.flagsChanged();
                this.render(content.route_point);
            }
            return;
        }
        if (event.event_type === "game.map_version") {
            // The game moved to another version of its map (game/map_versions.py):
            // its places have new ids, so load the page again with the new map.
            window.location.reload();
            return;
        }
        if (event.event_type === "game.reset") {
            // A dev wiped the game (game/resetting.py): start over from its state.
            this.loadState().catch((error) => console.warn(error));
            return;
        }
        if (event.event_type === "goal.track") this.reloadGoals();
        if (event.event_type === "score.reveal" || event.event_type === "score.hide") {
            // Which score entries this viewer sees changed: the state has them.
            this.loadState().catch((error) => console.warn(error));
            return;
        }
        if (event.event_type === "game.clock") {
            if (event.id <= this.clockEvent) return; // the same event twice, or a late copy of an older one
            this.clockEvent = event.id;
            this.setClock(content);
            if (content.from && !this.isHelpdesk) showToast(`The game's clock moved on to ${dateTimeText(new Date(content.at))}.`);
            this.renderAll();
            this.onChange?.();
            return;
        }
        if (event.event_type === "move.plan" || event.event_type === "move.cancel") {
            const id = event.event_type === "move.plan" ? content.id : content.move;
            const move = event.event_type === "move.plan" ? content : this.plannedMoves.get(id);
            // The same event can arrive twice, also after the move was made or called off.
            if (this.seenMoves.has(event.id)) return;
            this.seenMoves.add(event.id);
            if (event.event_type === "move.plan") this.plannedMoves.set(id, content);
            else this.plannedMoves.delete(id);
            if (move) this.renderPlacesAt(move);
            this.renderPanel();
            return;
        }
        if (event.event_type === "game.override") {
            this.override = content.override;
            this.renderAll();
            return;
        }
        const routePoint = content.route_point;
        if (event.event_type === "route_point.claim") {
            // A team's claim only goes up, so a late copy of an older claim changes nothing.
            const claims = this.claimsOn(routePoint);
            claims.set(content.team, Math.max(claims.get(content.team) ?? 0, content.amount ?? 0));
            this.closeFlags(routePoint, content.team, "unclaim");
        } else if (event.event_type === "route_point.unclaim") {
            this.claimsOn(routePoint).delete(content.team);
            this.closeFlags(routePoint, content.team, "claim");
        } else if (event.event_type === "route_point.lowered") {
            // The helpdesk took back a raise paid with turned-down pending coins (game/shortfalls.py).
            this.claimsOn(routePoint).set(content.team, content.amount);
        } else {
            return;
        }
        this.render(routePoint);
        // An inbox item there says who holds the route point now.
        if (this.flagsFor(routePoint).length > 0) this.flagsChanged();
        this.reloadGoals();
    }

    /** The claims on a route point: a live Map of team id -> amount. */
    claimsOn(routePointId) {
        if (!this.claims.has(routePointId)) this.claims.set(routePointId, new Map());
        return this.claims.get(routePointId);
    }

    get winnerTakesAll() {
        return this.claimMode === "winner_takes_all";
    }

    /**
     * The teams that claimed a route point: in winner takes all highest claim
     * first, else in the fixed team order (by name).
     */
    claimingTeams(routePointId) {
        const claims = this.claims.get(routePointId) ?? new Map();
        const teams = [...this.teams.values()].filter((t) => claims.has(t.id));
        if (this.winnerTakesAll) teams.sort((a, b) => claims.get(b.id) - claims.get(a.id));
        return teams;
    }

    /**
     * Winner takes all: what claiming `raise` more than the highest claim
     * costs a team: the new claim less its own claim there so far.
     */
    wtaCost(routePointId, raise, teamId = this.myTeam, highest = this.highestClaim(routePointId)) {
        return highest + raise - (this.claims.get(routePointId)?.get(teamId) ?? 0);
    }

    /** Winner takes all: whether a team other than `teamId` claimed a route point. */
    contested(routePointId, teamId = this.myTeam) {
        return [...(this.claims.get(routePointId)?.keys() ?? [])].some((id) => id !== teamId);
    }

    /**
     * Winner takes all: what happens to a team that cannot afford even the smallest
     * claim on a route point (Game.burn_cost_for): {cost: "fixed_fee" | "full_claim" | "claim_anyway", fee}.
     */
    burnRule(routePointId, teamId = this.myTeam) {
        return this.contested(routePointId, teamId) ? this.burnRules.claimed : this.burnRules.unclaimed;
    }

    /** Winner takes all: what a team pays that cannot afford a claim costing `cost` (Game.burn_price). */
    burnPrice(routePointId, cost, teamId = this.myTeam) {
        const rule = this.burnRule(routePointId, teamId);
        return rule.cost === "fixed_fee" ? rule.fee : cost;
    }

    /** Winner takes all: who a team that cannot afford its claim pays (null: the bank; Game.pays_holder). */
    owesTo(routePointId, teamId = this.myTeam) {
        if (!this.burnToHolder || !this.contested(routePointId, teamId)) return null;
        return this.claimingTeams(routePointId)[0]?.name ?? null;
    }

    /**
     * Winner takes all: how much a team may raise on a route point. Others
     * raise up to `claimRaiseMax` over the highest claim; the leader tops up
     * its own claim until it leads the next one (or 0) by `claimRaiseMax`.
     */
    raiseRoom(routePointId, teamId) {
        if (!this.holdsHighest(routePointId, teamId)) return this.claimRaiseMax;
        const claims = this.claims.get(routePointId);
        const runnerUp = Math.max(0, ...[...claims].filter(([id]) => id !== teamId).map(([, amount]) => amount));
        return this.claimRaiseMax - (claims.get(teamId) - runnerUp);
    }

    /** Winner takes all: whether a team holds the highest claim on a route point. */
    holdsHighest(routePointId, teamId) {
        const amount = this.claims.get(routePointId)?.get(teamId);
        return amount !== undefined && amount === this.highestClaim(routePointId);
    }

    /** The route points a team holds, as game/holdings.py counts them: in winner takes all only its highest claims. */
    heldBy(teamId) {
        const held = new Set();
        for (const [routePointId, claims] of this.claims) {
            if (claims.has(teamId) && (!this.winnerTakesAll || this.holdsHighest(routePointId, teamId))) held.add(routePointId);
        }
        return held;
    }

    /** Winner takes all: the highest claim on a route point (0 when nobody claimed it). */
    highestClaim(routePointId) {
        return Math.max(0, ...(this.claims.get(routePointId)?.values() ?? []));
    }

    /** Whether no more teams can claim a route point. */
    isFull(routePointId) {
        return this.claimCapacity !== null && (this.claims.get(routePointId)?.size ?? 0) >= this.claimCapacity;
    }

    /**
     * How a route point is coloured: one team fills it; several share it as a
     * pie. Your team's claim takes the top half and the others split the
     * bottom half; without your team the circle is split evenly, starting at
     * the top, in team order. In winner takes all the highest claim takes the
     * top half (and the outline) and the smaller ones split the bottom half,
     * bigger first.
     */
    claimStyle(routePointId) {
        const teams = this.claimingTeams(routePointId);
        if (teams.length === 0) return {};
        // Winner takes all: each slice carries its claim, which the map can show (MapSettings).
        const claims = this.claims.get(routePointId);
        const label = (t) => (this.winnerTakesAll ? {label: claims.get(t.id)} : {});
        if (teams.length === 1) return {color: teams[0].color, ...label(teams[0])};
        const mine = this.winnerTakesAll ? teams[0] : teams.find((t) => t.id === this.myTeam);
        const slices = [];
        const spread = (list, from, to) => {
            const size = (to - from) / list.length;
            list.forEach((t, i) => slices.push(
                {color: t.color, start: from + i * size, stop: from + (i + 1) * size, ...label(t)}));
        };
        if (mine) {
            slices.push({color: mine.color, start: -90, stop: 90, ...label(mine)});
            spread(teams.filter((t) => t !== mine), 90, 270);
        } else {
            spread(teams, 0, 360);
        }
        return {color: mine ? mine.color : NEUTRAL_COLOR, slices};
    }

    /**
     * The balances an event left. A team's balance from an event older than the
     * one already applied for it (e.g. a late stream copy) is ignored.
     */
    applyBalances(event) {
        let affordability = false;
        for (const [id, balance] of Object.entries(event.event_content.balances)) {
            const team = this.teams.get(Number(id));
            if (!team || (this.coinEvents.get(team.id) ?? 0) >= event.id) continue;
            // The stream carries every balance; the game hides the other teams' from this viewer.
            if (this.coinsHidden && team.id !== this.myTeam) continue;
            this.coinEvents.set(team.id, event.id);
            team.coins = balance;
            // Claim buttons depend on what the team can afford: your own team's,
            // and for the helpdesk every team's (Claim turns into Burn).
            affordability ||= team.id === this.myTeam || this.isHelpdesk;
        }
        this.renderCoins();
        if (affordability) this.renderRoutePoints();
        this.onChange?.();
    }

    /**
     * The pending coins an event left (game/coins.py), for the teams whose pending
     * coins this viewer sees (in the state, null for the others).
     */
    applyPending(event) {
        for (const [id, pending] of Object.entries(event.event_content.pending)) {
            const team = this.teams.get(Number(id));
            if (!team || team.pending === null || (this.pendingEvents.get(team.id) ?? 0) >= event.id) continue;
            this.pendingEvents.set(team.id, event.id);
            team.pending = pending;
        }
        this.renderCoins();
        // The helpdesk sees every team's next to its claim buttons.
        if (this.isHelpdesk) this.renderRoutePoints();
        this.onChange?.();
    }

    /** The score entries an event gave. Each counts once, however often the event comes. */
    applyScoreEntries(entries) {
        for (const entry of entries) {
            // Goals give every team points in one event: keep only what this viewer may see now.
            if (!this.scoreHidden(entry.team)) this.scoreEntries.set(entry.id, entry);
        }
        if (this.isHelpdesk) this.renderPanel(); // it counts the hidden entries
        this.renderCoins(); // points and place
        this.onChange?.();
    }

    /** Whether the helpdesk hid `teamId`'s points from this viewer (game/score.py). */
    scoreHidden(teamId) {
        return this.scoresHidden && !this.seesAll && teamId !== this.myTeam;
    }

    /**
     * Whether other teams' totals may miss points this viewer does not get yet: points of quests
     * they played in secret, which come with the helpdesk's reveal (game/score.py). Which teams
     * have such points is the secret, so then no other team's total can be trusted.
     */
    othersPointsUnknown() {
        return this.questPointsSecret && !this.seesAll && !this.scoresRevealed;
    }

    /** A team's points, by the score entries this viewer sees; null while they are hidden from it or may be short. */
    scoreOf(teamId) {
        if (this.scoreHidden(teamId)) return null;
        if (teamId !== this.myTeam && this.othersPointsUnknown()) return null;
        let points = 0;
        for (const entry of this.scoreEntries.values()) {
            if (entry.team === teamId) points += entry.points;
        }
        return points;
    }

    /** The points the helpdesk gave or took by hand from `teamId`, as far as this viewer sees them. */
    adjustmentOf(teamId) {
        if (this.scoreHidden(teamId)) return 0;
        let points = 0;
        for (const entry of this.scoreEntries.values()) {
            if (entry.team === teamId && entry.reason === "adjustment") points += entry.points;
        }
        return points;
    }

    /** Whether every point this viewer sees came from the goals: then a team's points
     * are what it stands at on them, and a single goal needs no column of its own. A played
     * quest or the helpdesk's hand makes them differ, for whoever sees that entry. */
    onlyGoalPoints() {
        for (const entry of this.scoreEntries.values()) {
            if (entry.reason !== "goal") return false;
        }
        return true;
    }

    /**
     * Your team's status in the navbar: its coins, then its points and place among the teams.
     * Shown to players only (also when they run the helpdesk too). Tapping it opens the standings.
     */
    renderCoins() {
        const status = document.getElementById("team-status");
        if (!status) return;
        const team = this.teams.get(this.myTeam);
        status.classList.toggle("hidden", !team);
        if (!team) return;
        if (!status.dataset.ready) {
            status.dataset.ready = "1";
            status.addEventListener("click", () => document.dispatchEvent(
                new CustomEvent("game:show-view", {detail: {view: "scores"}})));
        }
        const said = [];

        const badge = document.getElementById("team-coins");
        badge.classList.toggle("hidden", !this.coinsEnabled);
        if (this.coinsEnabled) {
            badge.textContent = `🪙 ${coinsWithPending(team)}`;
            badge.title = team.pending
                ? `Your team's ${term("coins")}: ${team.coins - team.pending}, and ${team.pending} more that are `
                    + "pending on top: the helpdesk has not checked what paid them yet, and takes them back "
                    + "if it turns that down."
                : `Your team's ${term("coins")}`;
            said.push(team.pending ? `${team.coins - team.pending} ${term("coins")}, plus ${team.pending} pending on top`
                : coinsText(team.coins));
        }

        const points = document.getElementById("team-points");
        const score = this.scoreOf(team.id);
        const place = this.placeOf(team.id);
        points.classList.toggle("hidden", score == null);
        if (score != null) {
            points.textContent = place ? `⭐ ${score} · ${ordinal(place)}` : `⭐ ${score}`;
            points.title = place ? `Your team's ${term("points")}, and its place among ${this.teams.size} teams`
                : `Your team's ${term("points")}`;
            said.push(pointsText(score));
            if (place) said.push(`${ordinal(place)} of ${this.teams.size}`);
        }
        status.setAttribute("aria-label", `${team.name}: ${said.join(", ")}. Open the standings`);
    }

    /**
     * The teams in standings order: most points first, coins break a tie, then the name. While the
     * helpdesk hides the scores from this viewer the order would give them away, and while other
     * teams' totals may be short (othersPointsUnknown) it would be wrong: by name then.
     */
    standings() {
        const hidden = (this.scoresHidden && !this.seesAll) || this.othersPointsUnknown();
        const score = (team) => this.scoreOf(team.id) ?? 0;
        return [...this.teams.values()].sort((a, b) => (hidden ? 0 : score(b) - score(a))
            || (b.coins ?? 0) - (a.coins ?? 0) || a.name.localeCompare(b.name));
    }

    /**
     * A team's place by points: 1 plus the number of teams with more, so teams with as many
     * share it. null while any score is hidden from this viewer, as it would give them away, or
     * while other teams' totals may be short.
     */
    placeOf(teamId) {
        const score = this.scoreOf(teamId);
        if (score == null || (this.scoresHidden && !this.seesAll) || this.othersPointsUnknown()) return null;
        let above = 0;
        for (const team of this.teams.values()) {
            if ((this.scoreOf(team.id) ?? 0) > score) above += 1;
        }
        return above + 1;
    }

    /**
     * What a team pays to claim a route point: the cost list is indexed by how
     * many other teams claimed it; past its end the last entry repeats.
     * Same as claim_cost in game/coins.py.
     */
    claimCost(routePointId, teamId = this.myTeam) {
        const ids = [...(this.claims.get(routePointId)?.keys() ?? [])];
        const others = ids.filter((id) => id !== teamId).length;
        return this.claimCosts[Math.min(others, this.claimCosts.length - 1)];
    }

    /** Apply the result of a request: its event, with the coins it moved. */
    applyResult(result) {
        this.apply(result);
    }

    applyPosition(content) {
        const previous = this.positions.get(content.team);
        this.positions.set(content.team, content);
        const trail = this.trailOf(content.team);
        // The same event can arrive twice (request result and stream).
        // Not told by its time: while a game's own clock stands still, a team can move more than once.
        if (!trail.some((p) => (p.event === undefined ? p.at === content.at && p.latitude === content.latitude
            : p.event === content.event))) {
            trail.push({latitude: content.latitude, longitude: content.longitude, at: content.at, event: content.event});
        }
        this.renderPlace(previous);
        this.renderPlace(content);
        this.scheduleRender("teams");
        this.onChange?.();
        this.onPosition?.(content);
    }

    /**
     * Draw teams (with their trails), members or the panel before the next
     * frame, once however many events asked for it. A phone that wakes up
     * replays hundreds of position events, and drawing after each one froze
     * it. A hidden page draws nothing until it is shown again.
     */
    scheduleRender(...parts) {
        for (const part of parts) this.dirty.add(part);
        if (this.renderFrame !== null) return;
        this.renderFrame = requestAnimationFrame(() => {
            this.renderFrame = null;
            const dirty = this.dirty;
            this.dirty = new Set();
            if (dirty.has("teams")) this.renderTeams();
            if (dirty.has("members")) this.renderMembers();
            if (dirty.has("panel")) this.renderPanel();
        });
    }

    /** Re-render the popup of the route point, bounty or challenge a position is on. */
    renderPlace(position) {
        if (position?.route_point != null) {
            this.render(position.route_point);
        } else if (position?.bounty != null) {
            this.renderBounty(position.bounty);
        } else if (position?.challenge != null) {
            this.renderChallenge(position.challenge);
        }
    }

    trailOf(teamId) {
        if (!this.trails.has(teamId)) {
            this.trails.set(teamId, []);
        }
        return this.trails.get(teamId);
    }

    /**
     * Fading lines behind each team, over the last trailShownSeconds. Points are
     * kept for the whole trailSeconds, so a longer setting shows them again,
     * and for the claim grace time when that is longer (claimCheck).
     *
     * Only the trails that changed are drawn again, unless `allTrails`: then
     * every trail fades a bit further.
     */
    renderTrails({allTrails = false} = {}) {
        const shown = Math.min(this.trailShownSeconds ?? this.trailSeconds, this.trailSeconds);
        const keepSeconds = Math.max(this.trailSeconds, this.claimRules.grace_seconds);
        const trails = [];
        const now = this.now();
        for (const [teamId, points] of this.trails) {
            const team = this.teams.get(teamId);
            // Keep one point older than the window, so the line runs up to its edge.
            while (points.length > 1 && ageSeconds(points[1].at, now) > keepSeconds) {
                points.shift();
            }
            if (!team || shown <= 0) continue;
            let first = 0;
            while (first < points.length - 1 && ageSeconds(points[first + 1].at, now) > shown) {
                first++;
            }
            const recent = points.slice(first);
            if (recent.length > 1) {
                trails.push({
                    key: teamId,
                    color: team.color,
                    points: recent.map((p) => ({...p, fade: Math.min(ageSeconds(p.at, now) / shown, 1)})),
                });
            }
        }
        this.map.setTrails(trails, {redrawAll: allTrails});
    }

    /** Draw only the last `seconds` of each trail (0 hides them). */
    setTrailShownSeconds(seconds) {
        this.trailShownSeconds = seconds;
        this.renderTrails({allTrails: true});
    }

    /** Draw (or hide) the dots of individual team members. */
    setMemberPositionsShown(shown) {
        this.memberPositionsShown = shown;
        this.renderMembers();
    }

    renderRoutePoints() {
        this.wasOpen = this.isOpen();
        for (const id of this.map.routePoints.keys()) {
            this.render(id);
        }
    }

    renderTeams({allTrails = false} = {}) {
        this.renderTrails({allTrails});
        const markers = [];
        for (const position of this.positions.values()) {
            const team = this.teams.get(position.team);
            if (team) {
                const live = position.source === "live";
                const status = this.liveStatus(position);
                let label = team.name;
                const near = this.nearText(position);
                if (near) label += ` · ${near}`;
                if (live) label += ` · ${status.text}`;
                markers.push({
                    team, latitude: position.latitude, longitude: position.longitude,
                    place: placeKey(position), label, stale: live && status.stale,
                });
            }
        }
        this.map.setTeamMarkers(markers);
    }

    /** "near Central (40 m)" for the route point, bounty or challenge a position is at. */
    nearText(position) {
        const [kind, id] = placeOf(position);
        const entry = kind ? this.map.placesOf(kind).get(id) : null;
        if (!entry) {
            return position.source === "live" ? "between stops" : "";
        }
        const meters = Math.round(distanceMeters(position, entry.data));
        return meters >= 10 ? `near ${entry.data.name} (${meters} m)` : `at ${entry.data.name}`;
    }

    renderMembers() {
        const dots = [];
        // The members are still kept for the live tracking panel.
        const shown = this.memberPositionsShown ? this.members.values() : [];
        for (const member of shown) {
            const team = this.teams.get(member.team);
            if (team && ageSeconds(member.at) <= MEMBER_HIDE_SECONDS) {
                const status = this.liveStatus(member);
                const accuracy = member.accuracy ? ` · ±${Math.round(member.accuracy)} m` : "";
                dots.push({
                    color: team.color, latitude: member.latitude, longitude: member.longitude,
                    label: `${member.name} (${team.name}) · ${status.text}${accuracy}`, stale: status.stale,
                });
            }
        }
        this.map.setMemberMarkers(dots);
    }

    /**
     * The game panel, at the top of the event log dropdown in the navbar: the
     * helpdesk runs the game on schedule or forces it active or inactive, and
     * sees who shares their location; players in a tracking game are told to
     * share theirs, see who of their own team does, and see an "on" badge on
     * the "Live location" menu item.
     */
    renderPanel() {
        const tracking = this.isTracking();
        const showPlayers = !this.isHelpdesk && !this.simulated && tracking && this.myTeam !== null;
        document.getElementById("live-location-badge")?.classList.toggle("hidden", !showPlayers);
        if (!this.isHelpdesk && !showPlayers) {
            this.panel?.classList.add("hidden");
            return;
        }
        if (!this.panel) {
            // The helpdesk's controls are a part of its Helpdesk view; players see the
            // tracking note above their event log (game_view.html).
            this.panel = document.createElement("div");
            this.panel.className = this.isHelpdesk ? "" : "pb-2 mb-1 border-b border-base-300";
            document.getElementById(this.isHelpdesk ? "helpdesk-game" : "log-note")?.append(this.panel);
        }
        this.panel.classList.remove("hidden");

        if (showPlayers) {
            const link = textElement("a", "Share your live location (Telegram or OwnTracks).");
            link.href = this.config.liveLocationUrl;
            link.className = "link";
            this.panel.replaceChildren(textElement("p", "Live tracking is on."), link);
            const team = this.teams.get(this.myTeam);
            const line = team && this.memberStatusLine(team);
            if (line) this.panel.append(line);
            return;
        }

        const status = textElement("strong",
            `Players: ${this.isOpen() ? "playing" : "can't play"} · Live tracking: ${tracking ? "on" : "off"}`);
        const choices = document.createElement("div");
        choices.className = "join mt-1";
        for (const [value, label] of OVERRIDES) {
            const choice = button(label, value === this.override ? null : () => this.setOverride(value));
            choice.className = `btn btn-sm join-item ${value === this.override ? "btn-primary" : "btn-ghost"}`;
            // A simulated game without a clock ignores the override: greyed out.
            choice.disabled = this.alwaysOpen;
            choice.setAttribute("aria-pressed", value === this.override);
            choices.append(choice);
        }
        this.panel.replaceChildren(status, choices);
        const schedule = this.scheduleText();
        if (schedule) {
            const note = textElement("p", schedule);
            note.className = "opacity-70 mt-1";
            this.panel.append(note);
        }
        if (this.clock) this.panel.prepend(this.clockSection());
        this.panel.append(this.hideSection(), this.revealSection());
        // Bounty drops and challenge drops have parts of their own in the Helpdesk view.
        const bounties = document.getElementById("bounties-body");
        if (bounties) bounties.replaceChildren(...(this.bountiesEnabled ? [this.dropsSection()] : []));
        const challenges = this.challengesSection();
        document.getElementById("challenge-drops")?.replaceChildren(...(challenges ? [challenges] : []));

        for (const team of this.teams.values()) {
            const line = this.memberStatusLine(team);
            if (line) this.panel.append(line);
        }
    }

    /**
     * Show something else the team has to pick in the rewards panel, such as a quest draw (quests.js):
     * `entry` is {title, label, onClick, note?}, a line and the button that opens the picking; null takes it away.
     */
    setPick(key, entry) {
        if (entry) this.otherPicks.set(key, entry);
        else if (!this.otherPicks.delete(key)) return;
        this.renderRewardChoices();
    }

    /**
     * The team's rewards to pick changed: redraw their panel, the rings around the route points
     * their claims are on, and (with `popups`) the popups, which offer to pick a reward's claim there.
     */
    rewardChoicesChanged({popups = true} = {}) {
        this.renderRewardChoices();
        const ids = new Set();
        for (const choice of this.rewardChoices.values()) {
            for (const id of rewardClaimIds(choice).keys()) ids.add(id);
        }
        this.map.setHighlight(ids.size ? [{ids, color: REWARD_RING_COLOR}] : [], "rewards");
        // Only the popups of route points a pick concerns change, except for a claim of choice: then all of them.
        const onMap = [...this.rewardChoices.values()].some((c) => c.on_map);
        const was = this.rewardPopupIds ?? new Set();
        this.rewardPopupIds = onMap ? new Set(this.map.routePoints.keys()) : ids;
        if (popups) {
            for (const id of new Set([...was, ...this.rewardPopupIds])) this.render(id);
        }
    }

    /**
     * Rewards to pick from (game/rewards.py), in a panel of their own while there are any. A reward
     * whose options say all there is to know (coins, a random quest) has a button per option; one
     * with a specific quest or claims has a button that opens them in a modal with the quest's card
     * and where the claims are (their route points are ringed on the map). A claim of the team's
     * choice is picked in a route point's popup. Only a team sees its own, so the helpdesk is not
     * interrupted by them. Other picks (setPick) go in the same panel, each with a button that opens it.
     */
    renderRewardChoices() {
        const choices = [...this.rewardChoices.values()];
        const others = [...this.otherPicks.values()];
        // They head the Missions view's Now part (game_view.html, missions.js), which counts them on its tab.
        document.dispatchEvent(new CustomEvent("missions:changed"));
        this.rewardsPanel ??= document.getElementById("missions-rewards");
        if (!this.rewardsPanel) return;
        if (choices.length + others.length === 0) {
            this.rewardsPanel.classList.add("hidden");
            return;
        }
        this.rewardsPanel.className = "pb-2 mb-1 border-b border-base-300";
        const heading = textElement("strong", others.length > 0 ? "Waiting for your pick"
            : choices.length === 1 ? "Pick a reward" : `Pick ${choices.length} rewards`);
        this.rewardsPanel.replaceChildren(heading);
        const small = (text) => {
            const element = textElement("p", text);
            element.className = "text-xs opacity-70";
            return element;
        };
        for (const other of others) {
            const block = document.createElement("div");
            block.className = "mt-2 flex flex-col gap-1";
            block.append(textElement("p", other.title), button(other.label, other.onClick, "btn-primary justify-start"));
            if (other.note) block.append(small(other.note));
            this.rewardsPanel.append(block);
        }
        for (const choice of choices) {
            const block = document.createElement("div");
            block.className = "mt-2 flex flex-col gap-1";
            block.append(textElement("p", choice.title));
            if (choice.on_map) {
                block.append(textElement("p", choice.options[0] ?? ""), small(`Tap the ${term("route_point")} you want on the map, then “Claim as reward” on its card.`));
            } else if (rewardHasDetails(choice)) {
                const list = document.createElement("ul");
                list.className = "list-disc ps-5 text-xs";
                for (const text of choice.options) list.append(textElement("li", text));
                block.append(list, button("Pick…", () => this.openRewardChoice(choice), "btn-primary justify-start"));
                if (rewardClaimIds(choice).size) block.append(small(`The ${term("route_points")} you can claim are ringed on the map.`));
            } else {
                choice.options.forEach((text, index) => {
                    block.append(button(text, () => this.pickReward(choice, index), "btn-outline justify-start"));
                });
            }
            if (choice.pending) {
                // A pending win (game/rewards.py): only coins come at once.
                block.append(small(`${term("coins", true)} come at once, pending; claims and quests `
                    + "once the helpdesk has checked the win."));
            }
            this.rewardsPanel.append(block);
        }
    }

    /**
     * A reward's options in a modal, side by side, each with all it gives: a quest as its card, claims
     * with a button that shows their route points on the map. The team taps the one it wants and picks.
     */
    async openRewardChoice(choice) {
        let picked = null;
        let pickButton = null;
        const cards = choice.options.map((text, index) => {
            const card = document.createElement("div");
            card.className = "flex flex-col gap-2 w-64 rounded-box border-2 border-base-300 bg-base-100 p-3 text-left text-sm "
                + "shadow-sm cursor-pointer hover:border-primary/60";
            card.tabIndex = 0;
            card.setAttribute("role", "button");
            card.setAttribute("aria-pressed", "false");
            const head = textElement("strong", choice.options.length > 1 ? `Option ${index + 1}` : "Reward");
            head.className = "text-xs uppercase tracking-wide opacity-70";
            card.append(head);
            for (const part of choice.details?.[index] ?? [{text}]) card.append(this.rewardPartView(part));
            const select = () => {
                picked = index;
                cards.forEach((other, i) => setCardPicked(other, i === index));
                if (pickButton) pickButton.disabled = false;
            };
            card.addEventListener("click", (event) => {
                if (!event.target.closest("button")) select();
            });
            card.addEventListener("keydown", (event) => {
                if (event.target === card && (event.key === "Enter" || event.key === " ")) {
                    event.preventDefault();
                    select();
                }
            });
            return card;
        });
        const grid = document.createElement("div");
        grid.className = "flex flex-wrap justify-center items-stretch gap-3";
        grid.append(...cards);
        const body = [grid];
        if (choice.pending) {
            const note = textElement("p", `${term("coins", true)} come at once, pending; claims and quests `
                + "once the helpdesk has checked the win.");
            note.className = "text-xs opacity-70";
            body.push(note);
        }
        // "Show on the map" closes the modal with the route points to show.
        this.rewardDialogShow = null;
        const result = await openDialog({
            title: choice.title,
            body,
            wide: true,
            actions: [{label: "Later", value: () => null},
                {label: "Pick", primary: true, ref: (b) => { pickButton = b; b.disabled = true; },
                    value: () => (picked === null ? undefined : {pick: picked})}],
        });
        const show = this.rewardDialogShow;
        this.rewardDialogShow = null;
        if (result?.pick != null) {
            await this.pickReward(choice, result.pick);
        } else if (show) {
            this.map.showRoutePoints(show);
            if (show.length === 1) this.map.openPlace("route_point", show[0]);
        }
    }

    /** One part of a reward option in the modal (game/rewards.py option_details). */
    rewardPartView(part) {
        if (part.quest && typeof questCard === "function") {
            const card = questCard(part.quest);
            card.classList.replace("w-36", "w-full");
            card.classList.remove("shadow-sm");
            return card;
        }
        const line = document.createElement("div");
        line.className = "flex flex-col gap-1";
        line.append(textElement("span", part.text));
        if (part.route_points?.length) {
            const show = smallButton("Show on the map", () => {
                this.rewardDialogShow = part.route_points;
                show.closest("dialog")?.close();
            }, "btn-outline");
            show.classList.add("self-start");
            line.append(show);
        } else if (part.kind === "claim") {
            const gone = textElement("span", "Not on the map any more.");
            gone.className = "text-xs text-warning";
            line.append(gone);
        }
        return line;
    }

    async pickReward(choice, index) {
        await this.sendRewardPick(choice, new URLSearchParams({option: index}));
    }

    /** Claim a route point as the reward of a claim of choice. */
    async pickRewardOnMap(choice, routePointId) {
        await this.sendRewardPick(choice, new URLSearchParams({route_point: routePointId}));
    }

    async sendRewardPick(choice, body) {
        const result = await this.post(`${this.config.rewardBaseUrl}${choice.id}/pick`, body);
        if (!result) return;
        for (const event of result.events ?? []) this.apply(event);
        const pick = (result.events ?? []).find((e) => e.event_type === "reward.pick")?.event_content;
        if (pick?.held?.length) {
            showToast(`${pick.held.join(", ")}: once the helpdesk has checked the win.`, {seconds: 8});
        }
        const missed = (pick?.given ?? []).filter((g) => !g.ok);
        if (missed.length) {
            showToast(`Not given: ${missed.map((g) => `${g.text} (${g.why})`).join("; ")}.`, {kind: "alert-warning", seconds: 10});
        }
    }

    /**
     * In a route point's popup, for the team: claim it as the reward of a claim of choice, or pick
     * the reward option that claims it. Null when no reward to pick concerns it.
     */
    rewardActionsFor(routePointId) {
        if (this.isHelpdesk || this.myTeam === null || this.rewardChoices.size === 0) return null;
        const box = document.createElement("div");
        box.className = "flex flex-col gap-1 mt-1";
        const onMap = [...this.rewardChoices.values()].filter((c) => c.on_map).length;
        for (const choice of this.rewardChoices.values()) {
            if (choice.on_map) {
                // With several, say which reward it is.
                const label = onMap > 1 ? `Claim as reward (${choice.title})` : "Claim as reward";
                const pick = button(label, () => this.pickRewardOnMap(choice, routePointId), "btn-primary");
                pick.title = choice.title;
                box.append(pick);
                continue;
            }
            for (const index of rewardClaimIds(choice).get(routePointId) ?? []) {
                const pick = button(`Pick: ${choice.options[index]}`, async () => {
                    const sure = await openDialog({
                        title: choice.title,
                        body: [textElement("p", `Pick “${choice.options[index]}” as your reward? The other options go.`)],
                        actions: [{label: "Cancel", value: () => false}, {label: "Pick", primary: true, value: () => true}],
                    });
                    if (sure) await this.pickReward(choice, index);
                }, "btn-primary btn-outline justify-start");
                pick.title = choice.title;
                box.append(pick);
            }
        }
        return box.childElementCount ? box : null;
    }

    /** A drop ran (here or elsewhere): take it off the helpdesk's list. */
    dropDone(dropId) {
        if (dropId == null) return;
        const before = this.bountyDrops.length;
        this.bountyDrops = this.bountyDrops.filter((d) => d.id !== dropId);
        if (this.bountyDrops.length !== before) this.renderPanel();
    }

    /** Whether scheduled bounty drops wait (as Game.drops_paused): the game is forced inactive. */
    dropsPaused() {
        return !this.alwaysOpen && this.override === "inactive";
    }

    /** The helpdesk's list of bounty drops still to come, each with "Drop now". */
    dropsSection() {
        const section = document.createElement("div");
        section.className = "mt-2";
        section.append(textElement("strong", "Bounty drops"));
        if (this.bountyDrops.length === 0) {
            const none = textElement("p", "No drops left.");
            none.className = "opacity-70";
            section.append(none);
            return section;
        }
        if (this.alwaysOpen) {
            const byHand = textElement("p", "Simulated game: drops only run when you press “Drop now”; their times are ignored.");
            byHand.className = "opacity-70";
            section.append(byHand);
        }
        if (this.dropsPaused()) {
            const paused = textElement("p", "Paused: scheduled drops wait until the game is on again.");
            paused.className = "text-error";
            section.append(paused);
        }
        const now = this.now();
        for (const drop of this.bountyDrops.slice(0, MAX_DROPS_SHOWN)) {
            const at = drop.scheduled_at ? new Date(drop.scheduled_at) : null;
            const when = at === null ? "By hand only"
                : this.alwaysOpen ? `Planned ${dateTimeText(at)}`
                : at <= now ? `Due since ${dateTimeText(at)}` : dateTimeText(at);
            const row = document.createElement("div");
            row.className = "flex items-center gap-2 mt-1";
            const text = textElement("span", `${when} · ${drop.rules}`);
            text.className = "flex-1";
            const busy = this.droppingId !== null;
            row.append(text, smallButton(this.droppingId === drop.id ? "Dropping…" : "Drop now",
                busy ? null : () => this.dropNow(drop), "btn-primary btn-outline"));
            section.append(row);
        }
        if (this.bountyDrops.length > MAX_DROPS_SHOWN) {
            const more = textElement("p", `…and ${this.bountyDrops.length - MAX_DROPS_SHOWN} more later.`);
            more.className = "opacity-70";
            section.append(more);
        }
        return section;
    }

    /** Helpdesk: run a bounty drop now, before its time. */
    async dropNow(drop) {
        const at = drop.scheduled_at ? new Date(drop.scheduled_at) : null;
        const yes = await askConfirm(
            `The drop${at ? ` planned for ${dateTimeText(at)}` : ""} runs now (${drop.rules}), and not again later.`,
            {title: "Drop bounties now?", confirmLabel: "Drop now"},
        );
        if (!yes) return;
        this.droppingId = drop.id;
        this.renderPanel();
        const result = await this.post(`${this.config.dropBaseUrl}${drop.id}/drop-now`, new URLSearchParams());
        this.droppingId = null;
        if (result) {
            this.bountyDrops = result.bounty_drops;
            if (result.spawned === 0) showMessage(result.note || "The drop spawned no bounties.", "Nothing dropped");
        }
        this.renderPanel();
    }

    /**
     * The helpdesk's "Drop challenges", above the list of challenges in its view (MapTools
     * counts them there). Null when none is left to drop.
     */
    challengesSection() {
        const returnable = this.returnableChallenges();
        if (this.challengesLeft + returnable === 0) return null;
        const row = document.createElement("div");
        row.className = "flex items-center gap-2 mb-1";
        const text = textElement("span", `${this.challengesLeft} left to drop`);
        text.className = "flex-1";
        if (this.challengeReshufflePercent) {
            const until = this.dropsUntilReshuffle();
            const hint = textElement("span", (until > 0 ? `Reshuffle after ${until} more` : "Reshuffle at the next drop")
                + (returnable ? `: ${returnable} out of time can return` : ""));
            hint.className = "block text-xs opacity-70";
            text.append(hint);
        }
        row.append(text, smallButton(this.droppingChallenges ? "Dropping…" : "Drop challenges",
            this.droppingChallenges ? null : () => this.dropChallenges(), "btn-primary btn-outline"));
        return row;
    }

    /** Helpdesk: how many challenges a reshuffle would put back now (challenges/play.py `returnable_challenges`). */
    returnableChallenges() {
        if (!this.challengeReshufflePercent) return 0;
        const reported = new Set([...this.challengeReports.values()].map((r) => r.challenge));
        return [...this.challengeList.values()].filter((c) => c.status === "closed" && c.timed_out
            && (c.teams ?? []).length === 0 && !reported.has(c.id)).length;
    }

    /** Helpdesk: how many more drop before the next drop reshuffles; 0: the next one does. */
    dropsUntilReshuffle() {
        const shoe = this.challengesDealt + this.challengesLeft;
        return Math.max(0, Math.ceil(shoe * this.challengeReshufflePercent / 100) - this.challengesDealt);
    }

    /** Helpdesk: ask how many challenges to drop, then drop that many, picked at random. */
    async dropChallenges() {
        const left = this.challengesLeft + this.returnableChallenges();
        const countInput = document.createElement("input");
        countInput.type = "number";
        countInput.min = "1";
        countInput.max = String(left);
        countInput.step = "1";
        // Before any dropped, the game's number at the start (`ChallengeSettings.start_count`).
        const start = this.challengeList.size === 0 ? Math.min(this.challengeStartCount, left) : 0;
        countInput.value = String(Math.max(1, start));
        const error = textElement("p", "");
        error.className = "text-error text-sm hidden";
        const hint = textElement("p", `${left} can still drop. They are picked at random; everyone sees them`
            + " in the challenge list, and on the map when they have a location.");
        hint.className = "text-sm opacity-70";
        const count = await openDialog({
            title: "Drop challenges",
            body: [dialogField("How many challenges do you want to drop?", countInput), hint, error],
            actions: [
                {label: "Cancel", value: () => null},
                {
                    label: "Drop", primary: true, value: () => {
                        const value = Number(countInput.value);
                        if (!Number.isInteger(value) || value < 1) {
                            error.textContent = "Give a whole number of at least 1.";
                            error.classList.remove("hidden");
                            return undefined;
                        }
                        return value;
                    },
                },
            ],
        });
        if (!count) return;
        this.droppingChallenges = true;
        this.renderPanel();
        const result = await this.post(this.config.dropChallengesUrl, new URLSearchParams({count}));
        this.droppingChallenges = false;
        if (result) {
            for (const event of result.events ?? [result]) this.apply(event);
            this.challengesLeft = result.challenges_left;
            if (result.dropped < count) {
                showMessage(result.dropped === 0 ? "No challenges were left to drop."
                    : `Only ${result.dropped} challenge${result.dropped === 1 ? " was" : "s were"} left; all of them dropped.`,
                "Fewer challenges dropped");
            }
        }
        this.renderPanel();
    }

    /** "Red: Anna live, Bob last seen 12 min ago" for the members of a team who shared a location, or null. */
    memberStatusLine(team) {
        const members = [...this.members.values()].filter((m) => m.team === team.id);
        if (members.length === 0) return null;
        const line = textElement("p", `${team.name}: `
            + members.map((m) => `${m.name} ${this.liveStatus(m).text}`).join(", "));
        line.className = "mt-1";
        return line;
    }

    /**
     * Whether players may play now (as Game.is_open on the server): always
     * in simulated games without a clock of their own; in others as the helpdesk
     * forced it, or on schedule between the game's times.
     */
    isOpen() {
        if (this.alwaysOpen) return true;
        if (this.override !== "schedule") return this.override === "active";
        if (!this.startsAt || !this.endsAt) return false;
        const now = this.now();
        return this.startsAt <= now && now < this.endsAt;
    }

    /** Whether the game takes in live positions (as Game.is_tracking): as forced, or around the game's times. */
    isTracking() {
        if (this.simulated) return false;
        if (this.override !== "schedule") return this.override === "active";
        if (!this.startsAt || !this.endsAt) return false;
        const now = this.now();
        return this.startsAt - this.trackingMarginMs <= now && now < this.endsAt.getTime() + this.trackingMarginMs;
    }

    /** How current a member's or team's location is. Nobody is live once the game stopped taking in positions. */
    liveStatus(position) {
        return liveStatus(position, this.now(), this.isTracking());
    }

    /** Why players cannot play right now (as Game.closed_reason on the server); "" when they can. */
    closedText() {
        if (this.isOpen()) return "";
        if (this.override === "inactive") return "The helpdesk has paused this game.";
        if (!this.startsAt || !this.endsAt) return "This game has not been scheduled yet.";
        if (this.now() < this.startsAt) return `This game starts at ${dateTimeText(this.startsAt)}.`;
        return "This game has ended.";
    }

    /** What "Run on schedule" means for this game, for the helpdesk's panel. */
    scheduleText() {
        if (this.alwaysOpen) return "Simulated game: always open, without live tracking. The switch does not apply.";
        if (!this.startsAt || !this.endsAt) {
            return "No start and end time: on schedule, players can't play and nothing is tracked.";
        }
        if (this.simulated) return `Schedule: ${dateTimeText(this.startsAt)} – ${dateTimeText(this.endsAt)}, on the game's own clock.`;
        const minutes = Math.round(this.trackingMarginMs / 60000);
        return `Schedule: ${dateTimeText(this.startsAt)} – ${dateTimeText(this.endsAt)},`
            + ` tracking from ${minutes} min before until ${minutes} min after.`;
    }

    /**
     * Where the teams stand on the goals changed with a claim: ask the server
     * again (it measures them; game/measures.py), once claims have settled.
     */
    reloadGoals() {
        if (!this.goalsEnabled || this.goals.length === 0) return;
        clearTimeout(this.goalsTimer);
        this.goalsTimer = setTimeout(async () => {
            try {
                const response = await fetch(this.config.goalsUrl, {credentials: "same-origin"});
                if (!response.ok || !isJson(response)) return;
                this.goals = (await response.json()).goals;
                this.onChange?.();
            } catch (error) {
                console.warn(error);
            }
        }, GOALS_RELOAD_MS);
    }

    /** Helpdesk: hide the scores from the teams, e.g. for the last half hour, or show them again. */
    hideSection() {
        const section = document.createElement("div");
        section.className = "mt-1 flex items-center gap-2";
        const note = textElement("span", this.scoresHidden
            ? `Teams only see their own ${term("points")}, and hear nothing of other teams' quests.`
            : `Teams see every team's ${term("points")}.`);
        note.className = "opacity-70";
        const toggle = button(this.scoresHidden ? `Show ${term("points")}` : `Hide ${term("points")} from teams`,
            () => this.setScoresHidden(!this.scoresHidden), "btn-ghost");
        toggle.classList.replace("btn-sm", "btn-xs");
        section.append(note, toggle);
        return section;
    }

    async setScoresHidden(hidden) {
        const result = await this.post(this.config.hideScoresUrl, new URLSearchParams({hidden: hidden ? "1" : "0"}));
        if (result && !result.unchanged) this.apply(result);
    }

    /** Helpdesk: show every team's hidden points to everyone, or hide them again. */
    revealSection() {
        const section = document.createElement("div");
        section.className = "mt-1 flex items-center gap-2";
        const hidden = [...this.scoreEntries.values()].filter((entry) => entry.hidden).length;
        const note = textElement("span", this.scoresRevealed
            ? `Everyone sees every team's ${term("points")}.`
            : `Hidden ${term("points")}: ${hidden === 1 ? "1 entry" : `${hidden} entries`} only their team sees.`);
        note.className = "opacity-70";
        const toggle = button(this.scoresRevealed ? "Hide again" : `Reveal ${term("points")}`,
            () => this.setScoresRevealed(!this.scoresRevealed), "btn-ghost");
        toggle.classList.replace("btn-sm", "btn-xs");
        section.append(note, toggle);
        return section;
    }

    async setScoresRevealed(revealed) {
        if (revealed) {
            const sure = await openDialog({
                title: `Reveal the ${term("points")}?`,
                body: [textElement("p", `Every team then sees every team's ${term("points")}, also those only their own team saw so far.`)],
                actions: [{label: "Cancel", value: () => false}, {label: "Reveal", primary: true, value: () => true}],
            });
            if (!sure) return;
        }
        const result = await this.post(this.config.revealScoresUrl, new URLSearchParams({revealed: revealed ? "1" : "0"}));
        if (result && !result.unchanged) this.apply(result);
    }

    async setOverride(override) {
        const body = new URLSearchParams({override});
        const result = await this.post(this.config.overrideUrl, body);
        if (result && !result.unchanged) {
            this.apply(result);
        }
    }

    render(routePointId) {
        this.map.setRoutePointStyle(routePointId, this.claimStyle(routePointId));
        const actions = document.createElement("div");
        actions.append(this.actionsFor(routePointId));
        const moves = this.moveActionsFor({route_point: routePointId});
        if (moves) {
            actions.append(moves);
        }
        this.map.setRoutePointActions(routePointId, actions);
        this.onChange?.();
    }

    renderBounty(bountyId) {
        const data = this.map.bounties.get(bountyId)?.data;
        const actions = document.createElement("div");
        const reward = data ? rewardText(data) : "";
        if (reward) {
            const pays = textElement("p", `Reward: ${reward}${data.doubled ? ` (${term("coins")} doubled)` : ""}`);
            pays.className = "font-semibold";
            actions.append(pays);
        }
        const photo = this.bountyPhotoActions(bountyId);
        if (photo) actions.append(photo);
        if (this.isHelpdesk) {
            actions.append(textElement("p", "Helpdesk: award to"));
            for (const t of this.teams.values()) {
                actions.append(teamButton(t, () => this.award(bountyId, t)));
            }
        }
        const moves = this.moveActionsFor({bounty: bountyId});
        if (moves) actions.append(moves);
        this.map.setBountyActions(bountyId, actions.childElementCount > 0 ? actions : null);
    }

    renderChallenge(challengeId) {
        if (!this.map.challenges.has(challengeId)) return;
        const actions = document.createElement("div");
        const done = this.challengeTeams(challengeId);
        if (done.length > 0) {
            actions.append(note(`Done by ${done.map((id) => this.teams.get(id)?.name ?? "a team").join(", ")}`));
        }
        const trying = this.attemptNote(challengeId);
        if (trying) actions.append(note(trying));
        const report = this.challengeReportActions(challengeId);
        if (report) actions.append(report);
        if (this.isHelpdesk && this.challengeAttempt(challengeId)) {
            actions.append(smallButton("Stop attempt…", () => this.stopAttempt(challengeId),
                "btn-warning btn-outline mt-1 mr-1"));
        }
        if (this.isHelpdesk) {
            const left = this.teamsLeftFor(challengeId);
            if (left.length > 0) {
                actions.className = "mt-2";
                actions.append(textElement("p", "Helpdesk: award to"));
                for (const t of left) {
                    actions.append(teamButton(t, () => this.awardChallenge(challengeId, t)));
                }
            }
            if (done.length > 0) {
                actions.append(smallButton("Remove award…", () => this.removeChallengeAward(challengeId),
                    "btn-error btn-outline mt-1 mr-1"));
            }
            actions.append(smallButton("Close challenge…", () => this.closeChallenge(challengeId),
                "btn-outline mt-1"));
        }
        const moves = this.moveActionsFor({challenge: challengeId});
        if (moves) actions.append(moves);
        this.map.setChallengeActions(challengeId, actions.childElementCount > 0 ? actions : null);
    }

    /**
     * Helpdesk: close an open challenge (teams can no longer hand it in), or reopen a closed one.
     */
    async closeChallenge(challengeId, reopen = false) {
        const name = this.challengeList.get(challengeId)?.name ?? "this challenge";
        const yes = await askConfirm(reopen
            ? "Teams can hand it in again, and it goes back on the map."
                + (this.challengeList.get(challengeId)?.time_limit ? " It gets all of its time limit again." : "")
            : "Teams can no longer hand it in: it leaves the map and the list marks it closed. "
                + "You can still add or remove awards, to put mistakes right, and reopen it.", {
            title: `${reopen ? "Reopen" : "Close"} ${name}?`, confirmLabel: reopen ? "Reopen" : "Close",
        });
        if (!yes) return;
        const result = await this.post(`${this.config.challengeBaseUrl}${challengeId}/close`,
            new URLSearchParams(reopen ? {reopen: "1"} : {}));
        if (result) this.apply(result);
    }

    /** Whether the helpdesk can award a challenge: open, or closed (to put a mistake right). */
    canAwardChallenge(challengeId) {
        const status = this.challengeList.get(challengeId)?.status;
        return (status === "open" || status === "closed") && this.teamsLeftFor(challengeId).length > 0;
    }

    /** The ids of the teams that did a challenge, first one first. */
    challengeTeams(challengeId) {
        return this.challengeList.get(challengeId)?.teams ?? [];
    }

    /** The teams that can still be awarded a challenge (each team does it once). */
    teamsLeftFor(challengeId) {
        const done = this.challengeTeams(challengeId);
        return [...this.teams.values()].filter((t) => !done.includes(t.id));
    }

    /**
     * Helpdesk: take back an award made by mistake. The team returns the coins and the challenge
     * opens again, so it can be awarded to the right team. Asks which team when several did it.
     */
    async removeChallengeAward(challengeId) {
        const name = this.challengeList.get(challengeId)?.name ?? "this challenge";
        const done = this.challengeTeams(challengeId).map((id) => this.teams.get(id)).filter(Boolean);
        if (done.length === 0) return;
        let teamSelect = null;
        if (done.length > 1) {
            teamSelect = document.createElement("select");
            teamSelect.className = "select w-full";
            for (const t of done) {
                const option = textElement("option", t.name);
                option.value = String(t.id);
                teamSelect.append(option);
            }
        }
        const team = await openDialog({
            title: `Remove the award of ${name}?`,
            body: [
                ...(teamSelect ? [dialogField("Team", teamSelect)]
                    : [textElement("p", `Awarded to ${done[0].name}.`)]),
                textElement("p", `The team gives back the ${term("coins")} it got for it, and the challenge opens again `
                    + "so you can award it to the right team."),
            ],
            actions: [
                {label: "Cancel", value: () => null},
                {label: "Remove award", primary: true,
                    value: () => (teamSelect ? this.teams.get(Number(teamSelect.value)) : done[0])},
            ],
        });
        if (!team) return;
        const result = await this.post(`${this.config.challengeBaseUrl}${challengeId}/remove-award`,
            new URLSearchParams({team: team.id}));
        if (result) this.applyResult(result);
    }

    /** The attempt still going at a challenge ({id, challenge, team, at}), one team at a time; else null. */
    challengeAttempt(challengeId) {
        if (!this.challengeOneAtATime) return null;
        return this.challengeList.get(challengeId)?.attempt ?? null;
    }

    /** "Red is trying this challenge now", or null when nobody is (challenges/attempts.py). */
    attemptNote(challengeId) {
        const attempt = this.challengeAttempt(challengeId);
        if (!attempt) return null;
        if (attempt.team === this.myTeam && !this.isHelpdesk) return "Your team is trying this challenge.";
        return `${this.teams.get(attempt.team)?.name ?? "A team"} is trying this challenge now.`;
    }

    /**
     * A team's way to report a challenge it did (challenges/reports.py), or the report it already sent.
     * One team at a time (challenges/attempts.py), it first starts trying it, and may give up.
     * Null for the helpdesk, in games where teams neither report nor start challenges, and once the team did it.
     */
    challengeReportActions(challengeId) {
        if (this.isHelpdesk || this.myTeam == null || !(this.challengeTeamReports || this.challengeOneAtATime)) return null;
        if (this.challengeTeams(challengeId).includes(this.myTeam)) return null;
        const waiting = [...this.challengeReports.values()]
            .some((r) => r.challenge === challengeId && r.team === this.myTeam);
        if (waiting) return note("Your report of this challenge is waiting for the helpdesk.");
        if (this.challengeList.get(challengeId)?.status !== "open") return null;
        if (challengeTimeIsUp(this.challengeList.get(challengeId))) return null;
        const busy = this.reportingChallenge.has(challengeId) || this.startingAttempt.has(challengeId);
        if (!busy && !this.isOpen()) return null;
        const wrapper = document.createElement("div");
        wrapper.className = "mt-1 flex flex-wrap gap-1";
        if (busy) {
            wrapper.append(smallButton(this.reportingChallenge.has(challengeId) ? "Reporting…" : "Just a moment…",
                null, "btn-primary"));
            return wrapper;
        }
        const attempt = this.challengeAttempt(challengeId);
        if (this.challengeOneAtATime && attempt?.team !== this.myTeam) {
            if (attempt) return null; // another team is trying it: attemptNote says so
            wrapper.append(smallButton("Start this challenge", () => this.startAttempt(challengeId), "btn-primary"));
            return wrapper;
        }
        if (this.challengeTeamReports) {
            wrapper.append(smallButton("We did it…", () => this.reportChallenge(challengeId), "btn-primary"));
        }
        if (attempt) {
            wrapper.append(smallButton("We failed", () => this.giveUpAttempt(challengeId), "btn-outline"));
        }
        return wrapper;
    }

    /** One team at a time: start trying a challenge, so other teams wait until the team is done. */
    async startAttempt(challengeId) {
        const name = this.challengeList.get(challengeId)?.name ?? "this challenge";
        const warning = this.startWarning(challengeId);
        const yes = await askConfirm(`${warning ? `${warning} ` : ""}While your team tries it, other teams cannot. `
            + "Stop with “We failed” if it does not work out, so others can try.",
            warning ? {title: `Are you at ${name}?`, confirmLabel: "Yes, start it"}
                : {title: `Start ${name}?`, confirmLabel: "Start"});
        if (!yes) return;
        await this.attemptCall(challengeId, "attempt");
    }

    /**
     * What to warn your team of before it starts a challenge its GPS does not show it is at; null when
     * it is near enough, or the challenge has no location. Starting anyway sends it to the helpdesk
     * inbox (the server flags it, challenges/attempts.py).
     */
    startWarning(challengeId) {
        const challenge = this.openChallenges.get(challengeId) ?? this.challengeList.get(challengeId);
        if (!this.challengeStartDistance || challenge?.latitude == null || challenge.longitude == null) return null;
        const distance = this.trailDistance(challenge);
        if (distance !== null && distance <= this.challengeStartDistance) return null;
        return `You're only allowed to start a challenge when you are there. ${gpsText(distance)} `
            + "Are you sure you're there? If you start anyway, the helpdesk will check it.";
    }

    /** Helpdesk: mark a challenge a team started far away from it as fine; the attempt goes on. */
    async approveChallengeStart(flag) {
        const result = await this.post(`${this.config.challengeStartBaseUrl}${flag.id}/approve`, new URLSearchParams());
        for (const event of result?.events ?? []) this.apply(event);
        // Someone else handled it just before: it left the inbox all the same.
        if (result?.unchanged && this.challengeStartFlags.delete(flag.id)) this.flagsChanged();
    }

    /** One team at a time: the team gives up on a challenge it was trying, so others can try it. */
    async giveUpAttempt(challengeId) {
        const name = this.challengeList.get(challengeId)?.name ?? "this challenge";
        const yes = await askConfirm("Other teams can then try it. You can start it again later, "
            + "when nobody else is trying it.", {title: `Give up on ${name}?`, confirmLabel: "We failed"});
        if (!yes) return;
        await this.attemptCall(challengeId, "attempt/stop");
    }

    /** Helpdesk: stop the attempt at a challenge, with a reason for the team; other teams can then try it. */
    async stopAttempt(challengeId) {
        const name = this.challengeList.get(challengeId)?.name ?? "this challenge";
        const team = this.teams.get(this.challengeAttempt(challengeId)?.team)?.name ?? "the team";
        const reason = document.createElement("input");
        reason.type = "text";
        reason.maxLength = 500;
        reason.placeholder = "e.g. Taking too long";
        const answer = await openDialog({
            title: `Stop ${team}'s attempt at ${name}?`,
            body: [textElement("p", "Other teams can then try it."), dialogField("Why (shown to the team)", reason)],
            actions: [{label: "Cancel", value: () => null},
                {label: "Stop attempt", primary: true, value: () => reason.value.trim()}],
        });
        if (answer === null) return;
        await this.attemptCall(challengeId, "attempt/stop", {reason: answer});
    }

    async attemptCall(challengeId, call, params = {}) {
        this.startingAttempt.add(challengeId);
        this.challengeReportsChanged(challengeId);
        try {
            const result = await this.post(`${this.config.challengeBaseUrl}${challengeId}/${call}`,
                new URLSearchParams(params));
            for (const event of result?.events ?? []) this.apply(event);
        } finally {
            this.startingAttempt.delete(challengeId);
            this.challengeReportsChanged(challengeId);
        }
    }

    /** Ask for a note for the helpdesk, then report a challenge as done by the team. */
    async reportChallenge(challengeId) {
        const data = this.openChallenges.get(challengeId) ?? this.challengeList.get(challengeId);
        const name = data?.name ?? "this challenge";
        // A reward comes right away (challenges/reports.py); a variable one needs the helpdesk.
        const pays = data?.pays_at_once ?? false;
        const automatic = pays && this.rewardApproval === "automatic";
        const instant = pays && this.rewardApproval === "pending";
        const nearby = pays && !automatic && (data?.auto_approve ?? false)
            ? " If your GPS shows you were at the challenge, it is approved at once." : "";
        const noteInput = document.createElement("input");
        noteInput.type = "text";
        noteInput.maxLength = 500;
        noteInput.placeholder = "e.g. where to find the proof (optional)";
        const answer = await openDialog({
            title: `Report ${name} done?`,
            body: [textElement("p", automatic ? "You get the reward right away."
                : instant
                ? `You get the reward right away; its ${term("coins")} stay pending until the helpdesk `
                    + "checks your report, and the helpdesk can take them back." + nearby
                : "The helpdesk checks your report: you get the reward once they approve it." + nearby),
                dialogField("Note for the helpdesk", noteInput)],
            actions: [{label: "Cancel", value: () => null},
                {label: "Report", primary: true, value: () => noteInput.value.trim()}],
        });
        if (answer === null) return;
        this.reportingChallenge.add(challengeId);
        this.challengeReportsChanged(challengeId);
        try {
            const result = await this.post(`${this.config.challengeBaseUrl}${challengeId}/report`,
                new URLSearchParams({note: answer}));
            if (result) {
                for (const event of result.events ?? []) this.apply(event);
                const won = (result.events ?? []).some((e) => e.event_type === "challenge.complete");
                showToast(won ? `You did ${name}: the reward is yours!` : "Reported: the helpdesk will check it.");
            }
        } finally {
            this.reportingChallenge.delete(challengeId);
            this.challengeReportsChanged(challengeId);
        }
    }

    /** Tell a team what the helpdesk did with its report of a challenge. */
    tellReportResolved(content) {
        if (content.status === "approved" && content.automatic) return; // the award said it already
        if (content.status === "approved") {
            showToast(`The helpdesk approved your report of ${content.name}.`);
        } else if (content.status === "undone") {
            const reason = content.reason ? `: ${content.reason}` : ".";
            showToast(`The helpdesk took ${content.name} back${reason}`, {kind: "alert-warning", seconds: 10});
        } else {
            const reason = content.reason ? `: ${content.reason}` : ".";
            showToast(`Your report of ${content.name} was rejected${reason}`, {kind: "alert-warning", seconds: 10});
        }
    }

    /** The challenge reports waiting for the helpdesk changed: redraw the inbox, the challenge and its list. */
    challengeReportsChanged(challengeId) {
        this.flagsChanged();
        if (challengeId != null) this.renderChallenge(challengeId);
        this.onChange?.(); // the challenge list (map-tools.js)
    }

    /**
     * Helpdesk: approve a team's report of a challenge, giving the reward as with an award; or mark
     * one that already got its reward as it came in as fine.
     */
    async approveChallengeReport(report) {
        if (report.instant) {
            this.applyReportResult(report, await this.post(`${this.config.challengeReportBaseUrl}${report.id}/approve`,
                new URLSearchParams()));
            return;
        }
        const team = this.teams.get(report.team);
        if (!team) return;
        await this.awardChallenge(report.challenge, team, report);
    }

    /** Helpdesk: undo the award a report got as it came in, with a reason for the team. */
    async undoChallengeReport(report) {
        const team = this.teams.get(report.team)?.name ?? "The team";
        const reason = document.createElement("input");
        reason.type = "text";
        reason.maxLength = 500;
        reason.placeholder = "e.g. We did not get the proof";
        const answer = await openDialog({
            title: `Undo ${report.name} for ${team}?`,
            body: [dialogField("Why (shown to the team)", reason)],
            actions: [{label: "Cancel", value: () => null},
                {label: "Undo", primary: true, value: () => reason.value.trim()}],
        });
        if (answer === null) return;
        this.applyReportResult(report, await this.post(`${this.config.challengeReportBaseUrl}${report.id}/undo`,
            new URLSearchParams({reason: answer})));
    }

    /** Helpdesk: reject a team's report of a challenge, with a reason for the team. */
    async rejectChallengeReport(report) {
        const team = this.teams.get(report.team)?.name ?? "The team";
        const reason = document.createElement("input");
        reason.type = "text";
        reason.maxLength = 500;
        reason.placeholder = "e.g. We did not get the proof";
        // Whether the team may try again: the game's setting first (`ChallengeSettings.retry_failed`).
        const lockOut = document.createElement("input");
        lockOut.type = "checkbox";
        lockOut.className = "checkbox checkbox-sm";
        lockOut.checked = !this.challengeRetryFailed;
        const lockLabel = document.createElement("label");
        lockLabel.className = "flex items-center gap-2 mt-2";
        lockLabel.append(lockOut, textElement("span", `Lock ${team} out: no other try at this challenge`));
        const answer = await openDialog({
            title: `Reject the report of ${report.name}?`,
            body: [textElement("p", `${team} does not get the challenge.`),
                dialogField("Why (shown to the team)", reason), lockLabel],
            actions: [{label: "Cancel", value: () => null},
                {label: "Reject", primary: true, value: () => ({reason: reason.value.trim(), lock: lockOut.checked})}],
        });
        if (answer === null) return;
        this.applyReportResult(report, await this.post(`${this.config.challengeReportBaseUrl}${report.id}/reject`,
            new URLSearchParams({reason: answer.reason, lock_out: answer.lock ? "1" : "0"})));
    }

    applyReportResult(report, result) {
        if (!result) return;
        for (const event of result.events ?? []) this.apply(event);
        // Someone else handled it just before: it left the inbox all the same.
        if (result.unchanged && this.challengeReports.delete(report.id)) this.challengeReportsChanged(report.challenge);
    }

    /**
     * Helpdesk: give an open challenge to a team, typing in the reward (filled in from the challenge's).
     * Without a `team` (the challenge list), the dialog asks which team. With a `report` (the helpdesk
     * inbox) it approves the team's report of it.
     */
    async awardChallenge(challengeId, team = null, report = null) {
        const data = this.openChallenges.get(challengeId) ?? this.challengeList.get(challengeId);
        if (!data) return;
        const closed = this.challengeList.get(challengeId)?.status === "closed";
        let teamSelect = null;
        if (team === null) {
            teamSelect = document.createElement("select");
            teamSelect.className = "select w-full";
            const pick = textElement("option", "Pick a team");
            pick.value = "";
            teamSelect.append(pick);
            for (const t of this.teamsLeftFor(challengeId)) {
                const option = textElement("option", t.name);
                option.value = String(t.id);
                teamSelect.append(option);
            }
        }
        // A variable challenge (challenges/play.py): the helpdesk sets the reward in a reward builder.
        const variable = data.type === "variable";
        let builder = null;
        let builderBox = null;
        if (variable && this.config.rewardBuilder && window.RewardBuilder) {
            // A block of its own, not a dialogField: that is a label styled as one input.
            builderBox = document.createElement("div");
            builderBox.className = "flex flex-col gap-1";
            const label = textElement("span", "Reward");
            label.className = "text-sm";
            const box = document.createElement("div");
            builder = new RewardBuilder(box, this.config.rewardBuilder, []);
            builderBox.append(label, box);
        }
        // A standard one pays its formula: with several options the helpdesk picks one for the team,
        // or leaves the pick to the team.
        const options = variable ? [] : data.reward_options ?? [];
        let optionSelect = null;
        if (options.length > 1) {
            optionSelect = document.createElement("select");
            optionSelect.className = "select w-full";
            optionSelect.append(new Option("The team picks one later", ""));
            options.forEach((text, index) => optionSelect.append(new Option(text, String(index))));
        }
        const rewardLine = options.length === 1 ? textElement("p", `Reward: ${options[0]}`)
            : !variable && options.length === 0 ? textElement("p", "This challenge has no reward.") : null;
        const noteLine = variable && data.reward_text ? textElement("p", `The reward depends on: ${data.reward_text}`) : null;
        const error = textElement("p", "");
        error.className = "text-error text-sm hidden";
        const answer = await openDialog({
            title: report ? `Approve: ${team.name} did ${data.name}` : team ? `Award ${data.name} to ${team.name}` : `Award ${data.name}`,
            body: [
                ...(teamSelect ? [dialogField("Team", teamSelect)] : []),
                ...(report?.note ? [textElement("p", `“${report.note}”`)] : []),
                ...(closed ? [textElement("p", "This challenge is closed: teams should no longer hand it in. "
                    + "Only award it to put a mistake right.")] : []),
                ...(rewardLine ? [rewardLine] : []),
                ...(optionSelect ? [dialogField("Reward", optionSelect)] : []),
                ...(noteLine ? [noteLine] : []),
                ...(builderBox ? [builderBox] : []),
                error,
            ],
            actions: [
                {label: "Cancel", value: () => null},
                {
                    label: report ? "Approve" : "Award", primary: true, value: () => {
                        const chosen = team ?? this.teams.get(Number(teamSelect.value));
                        if (!chosen) {
                            error.textContent = "Pick the team that did the challenge.";
                            error.classList.remove("hidden");
                            return undefined;
                        }
                        if (variable && builder && builder.value().length === 0) {
                            error.textContent = "Set the reward the team gets.";
                            error.classList.remove("hidden");
                            return undefined;
                        }
                        return {team: chosen, option: optionSelect?.value ?? "",
                            ...(variable ? {reward: JSON.stringify(builder?.value() ?? [])} : {})};
                    },
                },
            ],
        });
        if (!answer) return;
        if (report) {
            const {team: _, ...given} = answer;
            this.applyReportResult(report, await this.post(`${this.config.challengeReportBaseUrl}${report.id}/approve`,
                new URLSearchParams(given)));
            return;
        }
        const {team: chosen, ...given} = answer;
        const result = await this.post(`${this.config.challengeBaseUrl}${challengeId}/award`,
            new URLSearchParams({team: chosen.id, ...given}));
        if (result) this.applyResult(result);
    }

    /** Whether your team can claim this bounty with a photo now (no photo of it waiting or on its way). */
    canSendBountyPhoto(bountyId) {
        if (this.isHelpdesk || this.myTeam == null || this.bountyPhotoClaims === "off" || !this.isOpen()) return false;
        if (this.sendingPhoto.has(bountyId)) return false;
        return ![...this.bountyClaims.values()].some((c) => c.bounty === bountyId && c.team === this.myTeam);
    }

    /** A team's way to claim a bounty with a photo (bounties/claims.py), or the photo it already sent. */
    bountyPhotoActions(bountyId) {
        if (this.isHelpdesk || this.myTeam == null || this.bountyPhotoClaims === "off") return null;
        const waiting = [...this.bountyClaims.values()].some((c) => c.bounty === bountyId && c.team === this.myTeam);
        if (waiting) return note("Your photo of this bounty is waiting for the helpdesk.");
        if (this.sendingPhoto.has(bountyId)) return button("Sending photo…", null);
        if (!this.isOpen()) return null;
        const wrapper = document.createElement("div");
        wrapper.className = "mt-1";
        wrapper.append(button("Claim with a photo", () => this.claimBountyWithPhoto(bountyId)));
        return wrapper;
    }

    /** Take or pick a photo of the team at a bounty, and send it. */
    async claimBountyWithPhoto(bountyId) {
        const name = this.map.bounties.get(bountyId)?.data.name ?? "this bounty";
        const instant = this.rewardApproval === "pending";
        const automatic = this.rewardApproval === "automatic";
        const answer = await askPhoto({
            title: `Claim ${name}`,
            text: automatic
                ? `Take a photo that shows your team at ${name}. You win it as soon as the photo arrives.`
                : instant
                ? `Take a photo that shows your team at ${name}. You win it as soon as the photo arrives, `
                    + `its ${term("coins")} pending until the helpdesk checks the photo; `
                    + "the helpdesk can take the win back. Claims and quests of the reward come once "
                    + "the helpdesk has checked it."
                : `Take a photo that shows your team at ${name}. The helpdesk checks it: `
                    + "you win the bounty once they approve it.",
        });
        if (answer) await this.sendBountyPhoto(bountyId, answer);
    }

    /** Send a photo from askPhoto as the claim of a bounty (also photo first, static/js/photo-first.js). */
    async sendBountyPhoto(bountyId, answer) {
        const name = this.map.bounties.get(bountyId)?.data.name ?? "this bounty";
        this.sendingPhoto.add(bountyId);
        this.bountyClaimsChanged(bountyId);
        try {
            const result = await this.post(`${this.config.bountyBaseUrl}${bountyId}/claim`, photoForm(answer), null,
                {timeoutMs: PHOTO_UPLOAD_TIMEOUT_MS});
            if (result) {
                for (const event of result.events ?? []) this.apply(event);
                const won = (result.events ?? []).some((e) => e.event_type === "bounty.complete");
                showToast(won ? `You won ${name}!` : "Photo sent: the helpdesk will check it.");
            }
        } finally {
            this.sendingPhoto.delete(bountyId);
            this.bountyClaimsChanged(bountyId);
        }
    }

    /** Tell a team what the helpdesk did with its photo. */
    tellClaimResolved(content) {
        const reason = content.reason ? `: ${content.reason}` : "";
        if (content.status === "approved" && content.automatic) return; // the win said it already
        if (content.status === "approved") {
            showToast(`The helpdesk approved your photo of ${content.name}.`);
        } else if (content.status === "undone") {
            showToast(`The helpdesk took ${content.name} back${reason}`, {kind: "alert-warning", seconds: 10});
        } else {
            showToast(`Your photo of ${content.name} was rejected${reason}`, {kind: "alert-warning", seconds: 10});
        }
    }

    /** Tell a team what the helpdesk did with a photo in its photo book. */
    tellPhotoReviewed(content) {
        const reason = content.reason ? `: ${content.reason}` : ".";
        if (content.status === "approved" && content.automatic) {
            showToast(`📷 Your photo for “${content.name}” is approved`
                + `${content.coins ? ` (${coinsText(content.coins)})` : ""}.`, {seconds: 8});
        } else if (content.status === "approved") {
            showToast(`📷 The helpdesk approved your photo for “${content.name}”`
                + `${content.coins ? ` (${coinsText(content.coins)})` : ""}.`, {seconds: 8});
        } else if (content.status === "revoked") {
            showToast(`📷 The helpdesk took back the approval of your photo for “${content.name}”${reason} `
                + "You can hand in another.", {kind: "alert-warning", seconds: 12});
        } else {
            showToast(`📷 Your photo for “${content.name}” was not accepted${reason} You can hand in another.`,
                {kind: "alert-warning", seconds: 12});
        }
    }

    /** Helpdesk: approve a photo in a team's photo book; the team gets the coins of its tier. */
    async approvePhotoBookEntry(entry) {
        this.applyPhotoBookResult(entry, await this.post(`${this.config.photoBookEntryBaseUrl}${entry.id}/approve`,
            new URLSearchParams()));
    }

    /** Helpdesk: reject a photo in a team's photo book, with a reason for the team. */
    async rejectPhotoBookEntry(entry) {
        const team = this.teams.get(entry.team)?.name ?? "The team";
        const reason = document.createElement("input");
        reason.type = "text";
        reason.maxLength = 500;
        reason.placeholder = "e.g. Not the whole team is on it";
        const answer = await openDialog({
            title: `Reject the photo for “${entry.name}”?`,
            body: [textElement("p", `${team} still sees it in its photo book, and may hand in another.`),
                dialogField("Why (shown to the team)", reason)],
            actions: [{label: "Cancel", value: () => null},
                {label: "Reject", primary: true, value: () => reason.value.trim()}],
        });
        if (answer === null) return;
        this.applyPhotoBookResult(entry, await this.post(`${this.config.photoBookEntryBaseUrl}${entry.id}/reject`,
            new URLSearchParams({reason: answer})));
    }

    applyPhotoBookResult(entry, result) {
        if (!result) return;
        for (const event of result.events ?? []) this.apply(event);
        // Someone else reviewed it just before: it left the inbox all the same.
        if (result.unchanged && this.photoBookEntries.delete(entry.id)) this.flagsChanged();
    }

    /** The bounty photos waiting for the helpdesk changed: redraw the inbox and the bounty. */
    bountyClaimsChanged(bountyId) {
        this.flagsChanged();
        if (bountyId != null) this.renderBounty(bountyId);
        this.onChange?.(); // e.g. the situation card (situation.js, through map-tools.js)
    }

    /** Helpdesk: approve a photo (the team wins the bounty), or mark a photo that already won as fine. */
    async approveBountyClaim(claim) {
        if (!claim.instant) {
            const team = this.teams.get(claim.team)?.name ?? "The team";
            const yes = await askConfirm(`${team} gets the ${term("coins")} of ${claim.name}, and it leaves the map.`, {
                title: `Approve the photo of ${claim.name}?`, confirmLabel: "Approve",
            });
            if (!yes) return;
        }
        this.applyClaimResult(claim, await this.post(`${this.config.bountyClaimBaseUrl}${claim.id}/approve`,
            new URLSearchParams()));
    }

    /** Helpdesk: reject a photo waiting for review, or undo the win of one that already won. */
    async rejectBountyClaim(claim) {
        const team = this.teams.get(claim.team)?.name ?? "The team";
        const reason = document.createElement("input");
        reason.type = "text";
        reason.maxLength = 500;
        reason.placeholder = "e.g. Your team is not on the photo";
        const answer = await openDialog({
            title: claim.instant ? `Take ${claim.name} back from ${team}?` : `Reject the photo of ${claim.name}?`,
            body: [
                textElement("p", claim.instant
                    ? `${team} gives back ${coinsText(claim.coins)} and the bounty is open again.`
                    : `${team} does not win the bounty, and may send another photo.`),
                dialogField("Why (shown to the team)", reason),
            ],
            actions: [{label: "Cancel", value: () => null},
                {label: claim.instant ? "Undo win" : "Reject", primary: true, value: () => reason.value.trim()}],
        });
        if (answer === null) return;
        const call = claim.instant ? "undo" : "reject";
        this.applyClaimResult(claim, await this.post(`${this.config.bountyClaimBaseUrl}${claim.id}/${call}`,
            new URLSearchParams({reason: answer})));
    }

    applyClaimResult(claim, result) {
        if (!result) return;
        for (const event of result.events ?? []) this.apply(event);
        if (result.unchanged && this.bountyClaims.delete(claim.id)) this.bountyClaimsChanged(claim.bounty);
    }

    /** Helpdesk: show the bounty of a photo (while it is on the map) and where the team is now. */
    locateBountyClaim(claim) {
        const position = this.positions.get(claim.team);
        this.map.showPlace("bounty", claim.bounty, position ? [position] : []);
    }

    async award(bountyId, team) {
        const name = this.map.bounties.get(bountyId)?.data.name ?? "this bounty";
        const yes = await askConfirm(`${team.name} gets the ${term("coins")} of ${name}, and it leaves the map.`, {
            title: `Award ${name} to ${team.name}?`, confirmLabel: "Award",
        });
        if (!yes) return;
        const result = await this.post(`${this.config.bountyBaseUrl}${bountyId}/award`, new URLSearchParams({team: team.id}));
        if (result) this.applyResult(result);
    }

    /** Helpdesk: give or take a team's coins by hand. */
    async adjustCoins(team) {
        const amountInput = document.createElement("input");
        amountInput.type = "number";
        amountInput.step = "1";
        amountInput.placeholder = "e.g. 5 or -5";
        const noteInput = document.createElement("input");
        noteInput.type = "text";
        noteInput.maxLength = 200;
        noteInput.placeholder = "Shown in the event log";
        const error = textElement("p", "");
        error.className = "text-error text-sm hidden";
        const answer = await openDialog({
            title: `${term("coins", true)} for ${team.name} (now ${coinsWithPending(team)}`
                + `${team.pending ? " pending" : ""})`,
            body: [dialogField(`${term("coins", true)} to give (negative to take)`, amountInput), dialogField("Why?", noteInput), error],
            actions: [
                {label: "Cancel", value: () => null},
                {
                    label: "Save", primary: true, value: () => {
                        const amount = Number(amountInput.value);
                        if (amountInput.value.trim() === "" || !Number.isInteger(amount) || amount === 0) {
                            error.textContent = `Give a whole number of ${term("coins")} other than 0.`;
                            error.classList.remove("hidden");
                            return undefined;
                        }
                        return {amount, note: noteInput.value.trim()};
                    },
                },
            ],
        });
        if (!answer) return;
        const result = await this.post(this.config.coinsUrl, new URLSearchParams({team: team.id, amount: answer.amount, note: answer.note}));
        if (result) this.apply(result);
    }

    /** Helpdesk: give or take a team's points by hand. */
    async adjustScore(team) {
        const pointsInput = document.createElement("input");
        pointsInput.type = "number";
        pointsInput.step = "1";
        pointsInput.placeholder = "e.g. 5 or -5";
        const noteInput = document.createElement("input");
        noteInput.type = "text";
        noteInput.maxLength = 200;
        noteInput.placeholder = "Shown in the event log";
        const error = textElement("p", "");
        error.className = "text-error text-sm hidden";
        const answer = await openDialog({
            title: `${term("points", true)} for ${team.name} (now ${this.scoreOf(team.id)})`,
            body: [dialogField(`${term("points", true)} to give (negative to take)`, pointsInput), dialogField("Why?", noteInput), error],
            actions: [
                {label: "Cancel", value: () => null},
                {
                    label: "Save", primary: true, value: () => {
                        const points = Number(pointsInput.value);
                        if (pointsInput.value.trim() === "" || !Number.isInteger(points) || points === 0) {
                            error.textContent = `Give a whole number of ${term("points")} other than 0.`;
                            error.classList.remove("hidden");
                            return undefined;
                        }
                        return {points, note: noteInput.value.trim()};
                    },
                },
            ],
        });
        if (!answer) return;
        const result = await this.post(this.config.scoreUrl, new URLSearchParams({team: team.id, points: answer.points, note: answer.note}));
        if (result) this.apply(result);
    }

    /**
     * Who is at a route point, bounty or challenge (`place` is {route_point}, {bounty} or {challenge})
     * and buttons to move a team there.
     */
    moveActionsFor(place) {
        const key = placeKey(place);
        const here = [...this.positions.values()]
            .filter((p) => placeKey(p) === key)
            .map((p) => p.team);
        const actions = document.createElement("div");
        actions.className = "mt-2";

        if (here.includes(this.myTeam)) {
            actions.append(textElement("p", "Your team is here."));
        }
        const others = here.filter((id) => id !== this.myTeam).map((id) => this.teams.get(id)?.name).filter(Boolean);
        if (others.length > 0) {
            actions.append(textElement("p", `Here: ${others.join(", ")}`));
        }

        // A team that is here can plan to be here again once it has other plans.
        const canMove = (id) => !here.includes(id) || [...this.plannedMoves.values()].some((move) => move.team === id);
        if (this.moving) {
            actions.append(button("Moving…", null));
        } else if (!this.simulated) {
            // Live games: positions come from the tracker; nobody moves teams.
        } else if (this.isHelpdesk) {
            const movable = [...this.teams.values()].filter((t) => canMove(t.id));
            if (movable.length > 0) {
                actions.append(textElement("p", "Helpdesk: move team here"));
                for (const t of movable) {
                    actions.append(teamButton(t, () => this.askMove(place, t.id)));
                }
            }
        } else if (this.myTeam !== null && canMove(this.myTeam)) {
            actions.append(button("Move my team here", () => this.askMove(place)));
        }
        if (this.clock) {
            const spot = this.map.placesOf(placeOf(place)[0]).get(placeOf(place)[1])?.data;
            const planned = [...this.plannedMoves.values()].filter((move) => spot
                && move.latitude === spot.latitude && move.longitude === spot.longitude);
            if (planned.length > 0) actions.append(this.plannedList(planned, {places: false}));
        }
        return actions.childElementCount > 0 ? actions : null;
    }

    /** Planned moves, first one first, each with a button to call it off; `places`: say where to. */
    plannedList(planned, {places = true} = {}) {
        const list = document.createElement("div");
        list.className = "mt-1 flex flex-col gap-1";
        list.append(textElement("strong", "Planned moves"));
        for (const move of [...planned].sort((a, b) => new Date(a.at) - new Date(b.at) || a.id - b.id)) {
            const team = this.teams.get(move.team);
            const row = document.createElement("div");
            row.className = "flex items-center gap-2";
            const text = document.createElement("span");
            text.className = "flex-1";
            text.append(`${dateTimeText(new Date(move.at))} `, ...(team ? [teamChip(team, team.id === this.myTeam)] : []),
                places ? ` to ${move.name || "a place"}` : "");
            row.append(text);
            if (this.isHelpdesk || move.team === this.myTeam) {
                const cancel = smallButton("Call off", async () => {
                    cancel.disabled = true;
                    const result = await this.post(`${this.config.positionUrl}/planned/${move.id}/cancel`, new URLSearchParams());
                    if (result) {
                        this.apply(result);
                        row.remove();
                        if (!list.querySelector("button")) list.remove(); // the last one
                    } else cancel.disabled = false;
                }, "btn-ghost");
                cancel.setAttribute("aria-label", `Call off ${team?.name ?? "the team"}'s move at ${dateTimeText(new Date(move.at))}`);
                row.append(cancel);
            }
            list.append(row);
        }
        return list;
    }

    /**
     * Move a team (the helpdesk: `teamId`, which it can still change) to a place. Where there is something
     * to tell or pick first, a dialog asks: with a clock of its own in the game, whether the team travels
     * there, arriving at a time that can be changed, or is there instantly; without one, only how far it
     * is at the game's travel speed. Otherwise the team moves at once.
     */
    async askMove(place, teamId = null) {
        const [kind, id] = placeOf(place);
        const spot = this.map.placesOf(kind).get(id)?.data;
        const estimated = spot && this.travelSpeed && this.travelTo(teamId ?? this.myTeam, spot, Infinity);
        if (!spot || (!this.clock && !estimated)) return this.move(place, teamId);

        const when = document.createElement("input");
        when.type = "datetime-local";
        when.className = "input w-full";
        when.required = true;
        when.min = localInputValue(this.now() + 60 * 1000);
        const team = document.createElement("select");
        team.className = "select w-full";
        for (const t of this.teams.values()) team.append(new Option(t.name, t.id));
        if (this.isHelpdesk) team.value = teamId;
        const estimate = note("");
        estimate.setAttribute("aria-live", "polite");
        const mover = () => this.isHelpdesk ? Number(team.value) : this.myTeam;
        const withStops = document.createElement("input");
        withStops.type = "checkbox";
        withStops.className = "checkbox checkbox-sm";
        // As this browser last had it (views.js).
        withStops.checked = loadFlag(PLAN_STOPS_KEY);
        withStops.addEventListener("change", () => saveFlag(PLAN_STOPS_KEY, withStops.checked));
        const stopsText = textElement("span", "");
        const stopsField = document.createElement("label");
        stopsField.className = "flex items-center gap-2";
        stopsField.append(withStops, stopsText);
        const showEstimate = () => {
            const at = this.clock ? new Date(when.value).getTime() : Infinity;
            estimate.textContent = this.travelEstimate(mover(), spot, at);
            estimate.classList.toggle("hidden", !estimate.textContent);
            const stops = this.travelTo(mover(), spot, at)?.stops.length ?? 0;
            stopsText.textContent = `Also plan intermediate stops (${stops})`;
            stopsField.style.display = stops > 0 ? "" : "none";
        };
        // The time it takes to get there is only proposed: another team's replaces it until a time is picked.
        let picked = false;
        const suggest = () => {
            if (!picked) when.value = localInputValue(this.suggestedArrival(mover(), spot));
            showEstimate();
        };
        when.addEventListener("input", () => {
            picked = true;
            showEstimate();
        });
        team.addEventListener("change", suggest);
        suggest();
        const who = this.isHelpdesk ? "the team" : "your team";
        const answer = await openDialog({
            title: `Move to ${spot.name}`,
            body: [
                ...(this.clock ? [textElement("p", `It is ${dateTimeText(new Date(this.now()))} in the game. Travelling, `
                    + `${who} gets here when the clock reaches the time you pick.`)] : []),
                ...(this.isHelpdesk ? [dialogField("Team", team)] : []),
                ...(this.clock ? [dialogField("Arrives at (time in the game)", when)] : []),
                estimate,
                ...(this.clock ? [stopsField] : []),
            ],
            actions: [{label: "Cancel", value: () => null},
                ...(this.clock ? [
                    {label: "Instantly", kind: "btn-outline", value: () => ({team: mover()})},
                    {label: "Travel", primary: true, value: () => ({team: mover(), at: when.value, withStops: withStops.checked})},
                ] : [{label: "Move", primary: true, value: () => ({team: mover()})}])],
        });
        if (!answer) return;
        if (!answer.at) return this.move(place, this.isHelpdesk ? answer.team : null);
        const arrival = new Date(answer.at).getTime();
        const travel = answer.withStops ? this.travelTo(answer.team, spot, arrival) : null;
        const stops = travel ? this.stopTimes(travel, arrival) : [];
        // Where it is going first: when a stop is refused, the team still gets there.
        for (const step of [{[kind]: id, at: arrival}, ...stops.map((stop) => ({route_point: stop.id, at: stop.at}))]) {
            const body = new URLSearchParams({...step, at: new Date(step.at).toISOString()});
            if (this.isHelpdesk) body.set("team", answer.team);
            const result = await this.post(this.config.positionUrl, body);
            if (!result) break; // the user was told what went wrong
            this.apply(result);
        }
    }

    /**
     * How far `spot` is for a team along the map's lines (travel.js) and how long that takes at the game's
     * travel speed: {before, meters, straight, stops, minutes} (`TravelNetwork.between`), or null without a place to come from.
     * Without a speed `minutes` is null. The team comes from where it is by `at`: its last planned move before
     * then (`before`), or else where it is now.
     */
    travelTo(teamId, spot, at) {
        const before = [...this.plannedMoves.values()]
            .filter((move) => move.team === teamId && new Date(move.at).getTime() < at)
            .sort((a, b) => new Date(a.at) - new Date(b.at) || a.id - b.id).at(-1);
        const from = before ?? this.positions.get(teamId);
        if (from?.latitude == null) return null;
        this.travelNetwork ??= new TravelNetwork(
            [...this.map.routePoints.values()].map(({data}) => data), this.map.lines.map(({data}) => data));
        const way = this.travelNetwork.between(from, spot);
        return {before, ...way, minutes: this.travelSpeed ? way.meters / 1000 / this.travelSpeed * 60 : null};
    }

    /** When a team can be at `spot`, after all it has planned; without an estimate PLAN_AHEAD_MS after that. */
    suggestedArrival(teamId, spot) {
        const travel = this.travelTo(teamId, spot, Infinity);
        if (!travel) return this.now() + PLAN_AHEAD_MS;
        const leaves = Math.max(this.now(), travel.before ? new Date(travel.before.at).getTime() : 0);
        if (travel.minutes === null) return leaves + PLAN_AHEAD_MS;
        // Whole minutes, as the input has them: rounded up, and still to come.
        const minute = 60 * 1000;
        return Math.max(Math.ceil((leaves + travel.minutes * minute) / minute) * minute, leaves + minute);
    }

    /**
     * When a team that arrives at `arrival` passes each stop on its way (`travel`, from `travelTo`):
     * [{id, at}]. It leaves as late as it can at the travel speed; with too little time for that it leaves
     * right away (or from its planned move before) and goes faster. Without a speed the stops are spread
     * evenly over all the time there is.
     */
    stopTimes(travel, arrival) {
        // A little from now: the clock runs on while the page sends them.
        const earliest = Math.max(this.now() + 5000, travel.before ? new Date(travel.before.at).getTime() : 0);
        if (travel.minutes === null) {
            const step = Math.max(0, arrival - earliest) / (travel.stops.length + 1);
            return travel.stops.map(({id}, i) => ({id, at: arrival - step * (travel.stops.length - i)}));
        }
        const leaves = Math.min(arrival, Math.max(earliest, arrival - travel.minutes * 60 * 1000));
        return travel.stops.map(({id, meters}) => ({id, at: leaves + (arrival - leaves) * meters / travel.meters}));
    }

    /** `travelTo` in words, or "" without an estimate. */
    travelEstimate(teamId, spot, at) {
        const travel = this.travelTo(teamId, spot, at);
        if (!travel || travel.minutes === null) return "";
        const {before, meters, straight} = travel;
        const minutes = Math.round(travel.minutes);
        const distance = `${(meters / 1000).toFixed(1)} km${straight ? " in a straight line" : ""}`;
        return (before
            ? `From ${before.name || "the place"}, planned for ${dateTimeText(new Date(before.at))}, that's ${distance}`
            : `That's ${distance} away`)
            + `, which would take ${minutes < 1 ? "less than a minute" : durationText(minutes)}.`;
    }

    /** Draw the places at a planned move's spot again. */
    renderPlacesAt({latitude, longitude}) {
        for (const kind of ["route_point", "bounty", "challenge"]) {
            for (const [id, {data}] of this.map.placesOf(kind)) {
                if (data.latitude === latitude && data.longitude === longitude) this.renderPlace({[kind]: id});
            }
        }
    }

    /** The game's own clock in the navbar, for everyone; it opens what is planned. */
    renderClock() {
        const shown = document.getElementById("game-clock");
        if (!shown) return;
        shown.classList.toggle("hidden", !this.clock);
        const time = this.clock ? new Date(this.now()).toLocaleTimeString([], {hour: "2-digit", minute: "2-digit", second: "2-digit"}) : "";
        for (const element of document.querySelectorAll("[data-game-time]")) element.textContent = time;
        if (!this.clock) return;
        const running = this.clock.since !== null;
        shown.textContent = `${running ? "🕑" : "⏸"} ${time}`;
        const label = `The time in this game: ${dateTimeText(new Date(this.now()))}, ${running ? "running" : "paused"}`;
        if (shown.title !== label) {
            shown.title = label;
            shown.setAttribute("aria-label", label);
        }
        if (shown.dataset.ready) return;
        shown.dataset.ready = "1";
        shown.addEventListener("click", () => {
            const planned = [...this.plannedMoves.values()];
            openDialog({
                title: "The clock of this game",
                body: [
                    textElement("p", "This game has its own time, the same for everyone. The helpdesk lets it run, pauses it or jumps ahead."),
                    planned.length ? this.plannedList(planned)
                        : note(`No moves planned. Tap a place on the map to plan when ${this.isHelpdesk ? "a team" : "your team"} goes there.`),
                ],
                actions: [{label: "Close", primary: true}],
            });
        });
    }

    /** Helpdesk: run, pause or jump the game's own clock (game/clock.py). */
    clockSection() {
        const section = document.createElement("div");
        section.className = "mb-3 pb-3 border-b border-base-300";
        const running = this.clock.since !== null;
        const title = document.createElement("div");
        title.className = "flex items-center gap-2";
        const now = new Date(this.now());
        const time = textElement("span", now.toLocaleTimeString([], {hour: "2-digit", minute: "2-digit", second: "2-digit"}));
        time.className = "font-mono text-lg tabular-nums";
        time.dataset.gameTime = "";
        title.append(textElement("strong", "Clock"), time,
            textElement("span", `${now.toLocaleDateString([], {day: "numeric", month: "short"})} · ${running ? "running" : "paused"}`));
        const controls = document.createElement("div");
        controls.className = "flex flex-wrap gap-1 mt-1";
        const control = (label, body, kind = "btn-outline") => button(label,
            this.settingClock ? null : () => this.sendClock(body), kind);
        controls.append(
            control(running ? "Pause" : "Run", {action: running ? "pause" : "run"}, "btn-primary"),
            ...[5, 15, 60].map((minutes) => control(`+${minutes} min`, {action: "jump", minutes})),
            control("To next planned", {action: "next"}),
        );
        const hint = note(this.settingClock ? "Moving the clock…"
            : "For everyone in the game. A jump does everything planned on the way: drops, deadlines and moves.");
        hint.classList.add("mt-1", "text-xs");
        section.append(title, controls, hint);
        if (this.plannedMoves.size > 0) section.append(this.plannedList(this.plannedMoves.values()));
        return section;
    }

    async sendClock(body) {
        this.settingClock = true;
        this.renderPanel();
        const result = await this.post(this.config.clockUrl, new URLSearchParams(body));
        this.settingClock = false;
        if (result && !result.unchanged) this.apply(result);
        this.renderPanel();
    }

    async move(place, teamId = null) {
        // A team moves along the tram network, one stop at a time, so its
        // trail shows the route it took (see routeTo). Players move their own team.
        const steps = this.routeTo(this.positions.get(teamId ?? this.myTeam), place);
        this.moving = true;
        this.renderPlace(place);
        try {
            for (const step of steps) {
                const body = new URLSearchParams();
                for (const [key, value] of Object.entries(step)) {
                    body.set(key, value);
                }
                if (teamId !== null) {
                    body.set("team", teamId);
                }
                const result = await this.post(this.config.positionUrl, body);
                if (!result) break; // the user was told what went wrong
                if (!result.unchanged) {
                    // The same event also arrives over the stream; applying it twice is fine.
                    this.apply(result);
                }
            }
        } finally {
            this.moving = false;
            // Every popup with move buttons showed "Moving…".
            this.renderAll();
        }
    }

    /**
     * The places to move a team through to get from `from` (its position) to
     * `place` ({route_point}, {bounty} or {challenge}), `place` last, found by a
     * breadth-first search over route points' neighbours (shortestPath). A team on a bounty
     * or challenge (or elsewhere) starts from the stop nearest to it; a bounty or challenge
     * is reached from the stop nearest to it. Without a route: straight to `place`.
     */
    routeTo(from, place) {
        if (!from) return [place];
        const start = from.route_point ?? this.nearestRoutePoint(from);
        const [kind, id] = placeOf(place);
        const target = place.route_point ?? this.nearestRoutePoint(this.map.placesOf(kind).get(id)?.data);
        if (start == null || target == null) return [place];
        const path = this.shortestPath(start, target);
        if (!path) return [place];
        // The team is already at the first stop when it stands on it.
        const stops = from.route_point != null ? path.slice(1) : path;
        const steps = stops.map((id) => ({route_point: id}));
        if (place.route_point == null) steps.push(place);
        return steps.length > 0 ? steps : [place];
    }

    /**
     * Route point ids from `start` to `target`, or null without a connection.
     * A breadth-first search where one hop is a stop further, or two stops
     * along the same line (see routeGraph): staying on a line takes fewer hops,
     * so routes prefer it over changing lines. The stop a hop skips is still in
     * the result, so the trail follows the track.
     */
    shortestPath(start, target) {
        const graph = this.routeGraph();
        const cameFrom = new Map([[start, null]]); // id -> {previous, via}
        const queue = [start];
        for (let i = 0; i < queue.length; i++) {
            const current = queue[i];
            if (current === target) {
                const path = [target];
                for (let step = cameFrom.get(target); step; step = cameFrom.get(step.previous)) {
                    if (step.via != null) path.unshift(step.via);
                    path.unshift(step.previous);
                }
                return path;
            }
            for (const [next, via] of graph.get(current) || []) {
                if (!cameFrom.has(next)) {
                    cameFrom.set(next, {previous: current, via});
                    queue.push(next);
                }
            }
        }
        return null;
    }

    /**
     * Route point id -> Map of the route points one hop away -> the stop the
     * hop passes (null for a neighbour). Neighbours are {id, name}, and the
     * map import stores each link both ways, since a tram goes back too. Two
     * stops further is one hop too when all three stops share a line.
     */
    routeGraph() {
        if (this.graph) return this.graph;
        const neighbours = new Map([...this.map.routePoints.keys()].map((id) => [id, new Set()]));
        const lines = new Map();
        for (const [id, {data}] of this.map.routePoints) {
            lines.set(id, new Set((data.lines || []).map((l) => l.id ?? l.name)));
            for (const {id: other} of data.neighbours || []) {
                if (other !== id && neighbours.has(other)) neighbours.get(id).add(other);
            }
        }
        const shareLine = (...ids) => [...lines.get(ids[0])].some((line) => ids.every((id) => lines.get(id).has(line)));
        const graph = new Map();
        for (const [id, next] of neighbours) {
            const hops = new Map([...next].map((other) => [other, null]));
            for (const via of next) {
                for (const other of neighbours.get(via)) {
                    if (other !== id && !hops.has(other) && shareLine(id, via, other)) hops.set(other, via);
                }
            }
            graph.set(id, hops);
        }
        this.graph = graph;
        return graph;
    }

    /** The id of the route point closest to a {latitude, longitude}, or null. */
    nearestRoutePoint(spot) {
        if (spot?.latitude == null) return null;
        let nearest = null;
        let nearestDistance = Infinity;
        for (const [id, {data}] of this.map.routePoints) {
            const distance = distanceMeters(spot, data);
            if (distance < nearestDistance) {
                nearest = id;
                nearestDistance = distance;
            }
        }
        return nearest;
    }

    /**
     * POST to the server; returns the JSON result, or null after telling the
     * user what went wrong. `onError(result)` may handle a refusal itself
     * (returning true), e.g. to ask again at a new price. `timeoutMs`: how long
     * to wait for an answer (longer for uploads).
     */
    async post(url, body, onError = null, {timeoutMs = REQUEST_TIMEOUT_MS} = {}) {
        try {
            const response = await fetch(url, {
                method: "POST",
                credentials: "same-origin",
                // Calls that also serve a page of their own (the photo book's reviews) answer in JSON then.
                headers: {"X-CSRFToken": this.config.csrfToken, Accept: "application/json"},
                body,
                signal: AbortSignal.timeout?.(timeoutMs),
            });
            if (response.ok && !isJson(response)) {
                this.sessionExpired();
                return null;
            }
            const result = await response.json().catch(() => ({}));
            if (!response.ok && result.reason === "pending_coins" && result.confirm
                && body instanceof URLSearchParams && !body.has("use_pending")) {
                // Only coins still pending would pay for it (game/coins.py): ask, then send it again.
                if (!await this.confirmSpendingPending(result)) return null;
                const again = new URLSearchParams(body);
                again.set("use_pending", "1");
                return this.post(url, again, onError, {timeoutMs});
            }
            if (!response.ok) {
                if (onError && await onError(result)) return null;
                showMessage(result.error || `Request failed (${response.status})`, "That did not work");
                return null;
            }
            return result;
        } catch (error) {
            if (error.name === "TimeoutError") {
                showMessage("The server did not answer in time. It may still have gone through: "
                    + "if it did, the map shows it in a moment.", "No answer");
            } else {
                showMessage("Could not reach the server. Please try again.", "No connection");
            }
            return null;
        }
    }

    /** Ask a team whether to pay with coins the helpdesk may still take back. */
    async confirmSpendingPending(refusal) {
        return await openDialog({
            title: `Use pending ${term("coins")}?`,
            body: [textElement("p", refusal.error)],
            actions: [{label: "Cancel", value: () => false},
                {label: `Use pending ${term("coins")}`, primary: true, value: () => true}],
        }) === true;
    }

    /** Who claimed a route point, then what you can do about it. */
    actionsFor(routePointId) {
        const actions = document.createElement("div");
        actions.append(this.claimSummary(routePointId));
        if (this.pending.has(routePointId)) {
            actions.append(button("Waiting…", null));
        } else if (this.isHelpdesk) {
            actions.append(this.helpdeskActionsFor(routePointId));
        } else {
            const own = this.playerActionsFor(routePointId);
            if (own) actions.append(own);
            const rewards = this.rewardActionsFor(routePointId);
            if (rewards) actions.append(rewards);
        }
        return actions;
    }

    /** "Claimed by" with a chip per team (yours first and marked), and how full it is. */
    claimSummary(routePointId) {
        if (this.winnerTakesAll) return this.claimList(routePointId);
        const teams = this.claimingTeams(routePointId);
        const summary = document.createElement("div");
        summary.className = "flex flex-wrap items-center gap-1 mb-1";
        const capacity = this.claimCapacity === null ? "" : ` (${teams.length}/${this.claimCapacity})`;
        if (teams.length === 0) {
            summary.append(textElement("span", `Not claimed${capacity}`));
            return summary;
        }
        summary.append(textElement("span", `Claimed${capacity}:`));
        const ordered = [...teams.filter((t) => t.id === this.myTeam), ...teams.filter((t) => t.id !== this.myTeam)];
        for (const team of ordered) summary.append(teamChip(team, team.id === this.myTeam));
        return summary;
    }

    /** Winner takes all: every team's claim, one per line, highest first ("Red: 6"). */
    claimList(routePointId) {
        const claims = this.claims.get(routePointId) ?? new Map();
        const list = document.createElement("div");
        list.className = "flex flex-col gap-0.5 mb-1";
        const teams = this.claimingTeams(routePointId);
        if (teams.length === 0) {
            list.append(textElement("span", "Not claimed"));
            return list;
        }
        for (const team of teams) {
            const line = document.createElement("div");
            line.className = "flex items-center";
            line.append(teamChip(team, team.id === this.myTeam), textElement("span", `: ${claims.get(team.id)}`));
            list.append(line);
        }
        return list;
    }

    /** Your team's Claim or Unclaim button, or why not. `short` keeps the reasons to a few words (the situation card's line). */
    playerActionsFor(routePointId, short = false) {
        if (this.myTeam === null) {
            return textElement("p", "You are not in a team for this game.");
        }
        if (!this.isOpen()) return note(this.closedText());
        // Without coins a team does not claim or unclaim itself: claims come from the helpdesk and as rewards.
        if (!this.coinsEnabled) {
            return short ? null : note(`Your team cannot claim ${term("route_points")} itself: `
                + "they come from the helpdesk and as rewards.");
        }
        if (this.winnerTakesAll) {
            // Teams claim every route point they pass, except where theirs is the highest claim.
            if (this.holdsHighest(routePointId, this.myTeam)) {
                if (this.raiseRoom(routePointId, this.myTeam) < 1) {
                    return note(short ? "Yours" : "You hold the highest claim by the most there is.");
                }
                const coins = this.teams.get(this.myTeam)?.coins ?? 0;
                if (this.wtaCost(routePointId, 1) > coins) {
                    return note(short ? "Yours" : "You hold the highest claim: no need to claim.");
                }
                return button("Top up (optional)", () => this.send(routePointId, "claim"));
            }
            const again = this.claims.get(routePointId)?.has(this.myTeam);
            const label = again ? "Claim again" : "Claim";
            const cheapest = this.wtaCost(routePointId, 1);
            const coins = this.teams.get(this.myTeam)?.coins ?? 0;
            if (!this.claimsMandatory) {
                // Claiming is optional: one the team cannot afford is simply not on.
                if (cheapest > coins) return button(`${label} (from ${coinsText(cheapest)}; you have ${coins})`, null);
                return button(`${label} (from ${coinsText(cheapest)})`, () => this.send(routePointId, "claim"));
            }
            // Claiming is a must, also without the coins: then the team burns them.
            const to = this.owesTo(routePointId);
            if (cheapest > coins && this.burnRule(routePointId).cost === "claim_anyway") {
                return button(`${label} (${coinsText(cheapest)}${to ? ` to ${to}` : ""}; going below 0)`,
                    () => this.send(routePointId, "claim"));
            }
            if (cheapest > coins) {
                return button(`Burn (${coinsText(this.burnPrice(routePointId, cheapest))}${to ? ` to ${to}` : ""}; `
                    + "can't afford to claim)", () => this.send(routePointId, "claim"), "btn-error");
            }
            return button(`${label} (from ${coinsText(cheapest)})`, () => this.send(routePointId, "claim"));
        }
        if (this.claims.get(routePointId)?.has(this.myTeam)) {
            if (!this.unclaimEnabled) return null;
            return button("Unclaim", () => this.send(routePointId, "unclaim"));
        }
        if (this.isFull(routePointId)) return short ? note("Full") : null;
        const cost = this.claimCost(routePointId);
        const coins = this.teams.get(this.myTeam)?.coins ?? 0;
        if (cost > coins) {
            return button(`Claim (${coinsText(cost)}; you have ${coins})`, null);
        }
        return button(cost > 0 ? `Claim (${coinsText(cost)})` : "Claim", () => this.send(routePointId, "claim"));
    }

    /**
     * Whether your team's GPS backs up a claim on a route point: your team's
     * trail of the last grace_seconds (and where it was when that began) came
     * within max_distance_m, at a position or on the line between two. Same as
     * check_claim in game/claims.py, which allows a little more.
     * Returns {allowed, distance}: the closest the trail came (null without a position).
     */
    claimCheck(routePointId) {
        const target = this.map.routePoints.get(routePointId)?.data;
        const distance = target ? this.trailDistance(target) : null;
        return {allowed: distance !== null && distance <= this.claimRules.max_distance_m, distance};
    }

    /**
     * How close your team's trail of the last grace_seconds came to a place, in metres; null without
     * a position. Same as closest_approach_m in game/claims.py.
     */
    trailDistance(target) {
        const points = this.trails.get(this.myTeam) ?? [];
        const current = this.positions.get(this.myTeam);
        // The trail is oldest first; keep the last point from before the window.
        const start = points.findLastIndex((p) => ageSeconds(p.at) > this.claimRules.grace_seconds);
        const recent = points.slice(Math.max(start, 0));
        if (current) recent.push(current);
        if (recent.length === 0) return null;
        return recent.length === 1
            ? distanceMeters(recent[0], target)
            : Math.min(...recent.slice(1).map((p, i) => segmentDistanceMeters(target, recent[i], p)));
    }

    /**
     * Before your team claims or unclaims (`verb`): when its GPS does not back
     * that up, ask whether you are really there. Going ahead anyway sends it
     * to the helpdesk inbox (the server flags it). Resolves whether to go ahead.
     */
    async confirmLocation(routePointId, verb = "claim") {
        const check = this.claimCheck(routePointId);
        if (check.allowed) return true;
        return askConfirm(
            `You're only allowed to ${verb} when you are at a particular ${term("route_point")}. ${gpsText(check.distance)} `
            + `Are you sure you're there? If you ${verb} anyway, the helpdesk will check it.`,
            {title: `Are you at this ${term("route_point")}?`, confirmLabel: `Yes, ${verb} it`},
        );
    }

    /**
     * A claim or unclaim was reversed: it leaves the helpdesk inbox (as on the
     * server). `action` is the kind of flag that closes.
     */
    closeFlags(routePointId, teamId, action) {
        const flags = this.flagsFor(routePointId, teamId).filter((f) => f.action === action);
        for (const flag of flags) this.claimFlags.delete(flag.id);
        if (flags.length > 0) this.flagsChanged();
    }

    /** The open helpdesk inbox items for a route point (and team). */
    flagsFor(routePointId, teamId = null) {
        return [...this.claimFlags.values()].filter(
            (f) => f.route_point === routePointId && (teamId === null || f.team === teamId));
    }

    /** Tell the helpdesk inbox (helpdesk-inbox.js) to redraw. */
    flagsChanged() {
        document.dispatchEvent(new CustomEvent("game:flags"));
    }

    /** Helpdesk: mark a flagged claim or unclaim as fine; it stands and leaves the inbox. */
    async approveFlag(flag) {
        const result = await this.post(`${this.config.flagBaseUrl}${flag.id}/approve`, new URLSearchParams());
        if (result && !result.unchanged) this.apply(result);
        else if (result?.unchanged) {
            this.claimFlags.delete(flag.id);
            this.flagsChanged();
        }
    }

    /** Helpdesk: show a flagged route point and, when known, where the team is now. */
    locateFlag(flag) {
        const position = this.positions.get(flag.team);
        this.map.showPlace("route_point", flag.route_point, position ? [position] : []);
    }

    /**
     * Helpdesk members can claim for any team and remove any claim: a line
     * per team with its coins and Claim or Unclaim. A full route point offers no Claim.
     */
    helpdeskActionsFor(routePointId) {
        const list = document.createElement("div");
        list.className = "flex flex-col gap-1 mt-1";
        list.append(textElement("strong", "Helpdesk"));
        const claimed = this.claims.get(routePointId) ?? new Map();
        const full = this.isFull(routePointId);
        for (const team of this.teams.values()) {
            const row = document.createElement("div");
            row.className = "flex items-center justify-between gap-2";
            const name = document.createElement("span");
            name.className = "flex items-center gap-1 min-w-0";
            name.append(teamChip(team, team.id === this.myTeam));
            const [flag] = this.flagsFor(routePointId, team.id);
            if (flag) {
                const warning = textElement("span", `⚠ ${flag.distance_m === null ? "no GPS" : distanceText(flag.distance_m)}`);
                warning.className = "badge badge-warning badge-xs whitespace-nowrap";
                warning.title = `In the helpdesk inbox: the team's GPS did not back up this ${flag.action}`;
                name.append(warning);
            }
            const buttons = document.createElement("span");
            buttons.className = "flex items-center gap-1 shrink-0";
            if (this.coinsEnabled) {
                const coins = textElement("span", `${coinsWithPending(team)} 🪙`);
                coins.className = "text-sm tabular-nums whitespace-nowrap";
                coins.title = `${term("coins", true)} of ${team.name}${team.pending ? ", + pending" : ""}`;
                buttons.append(coins);
            }
            if (flag) {
                buttons.append(smallButton("Fine", () => this.approveFlag(flag), "btn-ghost"));
            }
            if (this.winnerTakesAll) {
                if (claimed.has(team.id)) {
                    buttons.append(smallButton("Unclaim", () => this.send(routePointId, "unclaim", team.id), "btn-ghost"));
                }
                const leading = this.holdsHighest(routePointId, team.id);
                const short = this.wtaCost(routePointId, 1, team.id) > (this.teams.get(team.id)?.coins ?? 0);
                // A top-up the team cannot afford is not offered; a claim it cannot afford burns
                // (claiming mandatory) or is not offered either (claiming optional).
                if (this.raiseRoom(routePointId, team.id) >= 1 && !(short && (leading || !this.claimsMandatory))) {
                    const burns = !leading && short && this.burnRule(routePointId, team.id).cost !== "claim_anyway";
                    buttons.append(smallButton(burns ? "Burn" : leading ? "Top up" : "Claim",
                        () => this.send(routePointId, "claim", team.id), burns ? "btn-error" : "btn-primary"));
                }
            } else if (claimed.has(team.id)) {
                buttons.append(smallButton("Unclaim", () => this.send(routePointId, "unclaim", team.id), "btn-ghost"));
            } else if (!full) {
                const cost = this.claimCost(routePointId, team.id);
                buttons.append(smallButton(cost > 0 ? `Claim · ${cost} 🪙` : "Claim",
                    () => this.send(routePointId, "claim", team.id), "btn-primary"));
            }
            row.append(name, buttons);
            list.append(row);
        }
        return list;
    }

    /**
     * Winner takes all: pick how much more than the highest claim to claim,
     * then claim. When another team claimed in between, pick again.
     */
    async sendRaise(routePointId, teamId = null) {
        const name = this.map.routePoints.get(routePointId)?.data.name ?? `this ${term("route_point")}`;
        const teamName = teamId === null || teamId === this.myTeam ? null : this.teams.get(teamId)?.name;
        let highest = this.highestClaim(routePointId);
        this.pending.add(routePointId);
        this.render(routePointId);
        try {
            while (true) {
                const team = teamId ?? this.myTeam;
                const coins = this.teams.get(team)?.coins ?? 0;
                const leading = this.holdsHighest(routePointId, team);
                const options = [];
                const cheapest = this.wtaCost(routePointId, 1, team, highest);
                // Only a must to claim makes a team claim (or burn) what it cannot afford;
                // optional, it gets just the claims it can afford below (maybe none).
                const forced = !leading && cheapest > coins && this.claimsMandatory;
                const rule = this.burnRule(routePointId, team);
                const owesTo = this.owesTo(routePointId, team);
                const burnPrice = this.burnPrice(routePointId, cheapest, team);
                if (forced && rule.cost === "claim_anyway") {
                    // Not even the smallest claim is affordable: the team makes it anyway, going below 0.
                    options.push({raise: 1, cost: cheapest, burn: null, owesTo});
                } else if (forced) {
                    // Not even the smallest claim is affordable: the team burns, at that smallest claim only.
                    options.push({raise: 1, cost: cheapest, burn: burnPrice, fixedFee: rule.cost === "fixed_fee", owesTo});
                } else {
                    for (let raise = 1; raise <= this.raiseRoom(routePointId, team); raise++) {
                        const cost = this.wtaCost(routePointId, raise, team, highest);
                        // Only what the team can pay, top-ups too (also through the helpdesk).
                        if (cost <= coins) options.push({raise, cost, burn: null});
                    }
                    // Burn when cheaper: the team may burn instead of making even the smallest claim.
                    if (!leading && this.claimsMandatory && this.burnWhenCheaper && burnPrice < cheapest) {
                        options.push({raise: 1, cost: cheapest, burn: burnPrice, fixedFee: rule.cost === "fixed_fee", owesTo});
                    }
                }
                if (options.length === 0) return;
                const claims = this.claims.get(routePointId) ?? new Map();
                const standing = this.claimingTeams(routePointId).map((t) => ({team: t, amount: claims.get(t.id)}));
                const choice = await askRaise(name, highest, options, teamName, coins, leading, this.claimsMandatory,
                    {claims: standing, room: this.raiseRoom(routePointId, team), myTeam: team,
                        defaultRaise: this.lastRaise.get(team) ?? 1});
                if (choice === null) return;
                const body = new URLSearchParams({raise_by: choice.raise, expected_highest: highest});
                if (choice.burn) body.set("burn", "1");
                if (teamId !== null) body.set("team", teamId);
                let outbid = null;
                const result = await this.post(`${this.config.routePointBaseUrl}${routePointId}/claim`, body, (error) => {
                    if (error.reason !== "outbid") return false;
                    outbid = error.highest;
                    return true;
                });
                if (outbid !== null) {
                    showToast(`Another team just claimed ${name}: the highest claim is now ${outbid}.`,
                        {kind: "alert-warning"});
                    highest = outbid;
                    continue;
                }
                if (result) {
                    this.applyResult(result);
                    // A claim the team picked on the slider; not one forced on it with too few coins.
                    if (result.event_type === "route_point.claim" && result.event_content.cost <= coins) {
                        this.lastRaise.set(team, choice.raise);
                    }
                    if (result.event_type === "route_point.claim" && result.event_content.cost > coins) {
                        const who = teamName ?? "Your team";
                        const to = this.teams.get(result.event_content.paid_to)?.name;
                        showToast(`Not enough ${term("coins")}: ${who} claimed ${name} anyway and `
                            + (to ? holderPaidText(result.event_content, to, "paid the bank")
                                : `paid ${coinsText(result.event_content.cost)} to the bank`) + ".",
                            {kind: "alert-warning"});
                    }
                    if (result.event_type === "route_point.burn") {
                        const who = teamName ?? "Your team";
                        const why = result.event_content.claim_cost > coins ? `Not enough ${term("coins")}: ` : "";
                        const to = this.teams.get(result.event_content.paid_to)?.name;
                        showToast(`${why}${who} ${to ? holderPaidText(result.event_content, to, "burned") : `burned ${coinsText(result.event_content.cost)}`} `
                            + `and did not claim ${name}.`, {kind: "alert-warning"});
                    }
                }
                return;
            }
        } finally {
            this.pending.delete(routePointId);
            this.render(routePointId);
        }
    }

    /**
     * Claim or unclaim. A claim sends the cost the page shows; if the price
     * went up in the meantime, the player is asked whether to claim at the
     * new price. A lower price goes through, with a note.
     */
    async send(routePointId, action, teamId = null) {
        if (teamId === null && !(await this.confirmLocation(routePointId, action))) return;
        if (action === "claim" && this.winnerTakesAll) return this.sendRaise(routePointId, teamId);
        const url = `${this.config.routePointBaseUrl}${routePointId}/${action}`;
        const team = teamId ?? this.myTeam;
        let expected = action === "claim" ? this.claimCost(routePointId, team) : null;
        this.pending.add(routePointId);
        this.render(routePointId);
        try {
            while (true) {
                const body = new URLSearchParams();
                if (teamId !== null) body.set("team", teamId);
                if (expected !== null) body.set("expected_cost", expected);
                let newCost = null;
                const result = await this.post(url, body, (error) => {
                    if (error.reason !== "price_changed") return false;
                    newCost = error.cost;
                    return true;
                });
                if (newCost !== null) {
                    const name = this.map.routePoints.get(routePointId)?.data.name ?? `this ${term("route_point")}`;
                    const again = await askConfirm(
                        `Another team claimed ${name} just before you. Claiming it now costs `
                        + `${coinsText(newCost)} instead of ${coinsText(expected)}.`,
                        {title: "The price went up", confirmLabel: `Claim for ${coinsText(newCost)}`},
                    );
                    if (!again) return;
                    expected = newCost;
                    continue;
                }
                if (result) {
                    // The same event also arrives over the stream; applying it twice is fine.
                    this.applyResult(result);
                    const paid = result.event_content?.cost;
                    if (expected !== null && paid != null && paid < expected) {
                        showToast(`Cheaper than expected: you paid ${coinsText(paid)} instead of ${coinsText(expected)}.`);
                    }
                }
                return;
            }
        } finally {
            this.pending.delete(routePointId);
            this.render(routePointId);
        }
    }
}

/**
 * Winner takes all: ask how much more than `highest` to claim. `options` are
 * {raise, cost, burn, owesTo}: a burn option (`burn` is what the team pays, null for
 * a claim; `owesTo` the team it goes to, null: the bank) comes when the team cannot afford even the smallest claim (then
 * it is the only option) or, with burn when cheaper, when burning costs less
 * than that claim. `coins` is the team's balance. `mandatory`: teams must
 * claim every route point they pass, which the dialog says up front.
 * `claims` are the claims already made ({team, amount}), `room` how much the
 * team may raise and `myTeam` the claiming team's id: they lay out the slider,
 * which starts at `defaultRaise` (the team's last raise) when it can afford it.
 * Resolves {raise, burn}, or null when cancelled.
 */
function askRaise(name, highest, options, teamName = null, coins = 0, leading = false, mandatory = true,
                  {claims = [], room = options.length, myTeam = null, defaultRaise = 1} = {}) {
    const burn = options.find((o) => o.burn !== null);
    // Why there is no walking past: said first in every dialog but the optional top-up.
    const must = mandatory ? [mustClaimNote(name, teamName)] : [];
    const balance = ` ${teamName ?? "You"} ${teamName ? "has" : "have"} ${coinsText(coins)}.`;
    const owes = options.length === 1 && options[0].burn === null && options[0].owesTo !== undefined ? options[0] : null;
    if (owes) {
        const message = `The highest claim on ${name} is ${highest}.` + balance
            + ` That is not enough for even the smallest claim, so ${teamName ?? "your team"} claims ${highest + 1} `
            + `anyway, going below 0, and pays ${coinsText(owes.cost)} to ${owes.owesTo ?? "the bank"}.`;
        return openDialog({
            title: `Claim ${name}`, body: [...must, textElement("p", highest === 0 ? message.replace(
                `The highest claim on ${name} is 0.`, `Nobody claimed ${name} yet.`) : message)],
            actions: [{label: "Cancel", value: () => null},
                {label: `Claim ${highest + 1} (${coinsText(owes.cost)})`, value: () => ({raise: 1, burn: false})}],
        });
    }
    const to = burn?.owesTo ? ` to ${burn.owesTo}` : "";
    if (burn && options.length === 1 && burn.cost > coins) {
        const message = (highest === 0 ? `Nobody claimed ${name} yet.` : `The highest claim on ${name} is ${highest}.`)
            + balance + ` That is not enough for even the smallest claim (${coinsText(burn.cost)}), `
            + (burn.fixedFee
                ? `so ${teamName ?? "your team"} pays a flat fee of ${coinsText(burn.burn)}${to} instead and does not claim.`
                : `so ${teamName ?? "your team"} pays those ${coinsText(burn.burn)}${to} instead: it pays the claim but does not get it.`);
        return openDialog({
            title: `Burn at ${name}`, body: [...must, textElement("p", message)],
            actions: [{label: "Cancel", value: () => null}, {label: `Burn ${coinsText(burn.burn)}`, value: () => ({raise: burn.raise, burn: true})}],
        });
    }
    const cheaper = burn ? ` Or pay ${coinsText(burn.burn)}${to} instead: cheaper, but ${teamName ?? "your team"} `
        + "does not claim." : "";
    const message = leading
        ? `${teamName ?? "You"} ${teamName ? "holds" : "hold"} the highest claim on ${name} (${highest}). `
            + `Topping it up is optional.${balance}`
        : (highest === 0 ? `Nobody claimed ${name} yet.` : `The highest claim on ${name} is ${highest}.`)
            + balance + cheaper + (mandatory ? "" : " Claiming is optional.");

    // The slider: the claims already made on the left (locked, with the teams that made them),
    // then each claim the team may make, up to the raise the game allows; the ones it cannot pay are greyed out.
    const byAmount = new Map();
    for (const {team, amount} of claims) byAmount.set(amount, [...(byAmount.get(amount) ?? []), team]);
    // Outbid in between: the new highest claim may not have reached this page yet.
    if (highest > 0 && !byAmount.has(highest)) byAmount.set(highest, []);
    const stops = [...byAmount].sort(([a], [b]) => a - b).map(([value, teams]) => ({value, teams, locked: true}));
    if (stops.length === 0) stops.push({value: 0, teams: [], locked: true});
    for (let raise = 1; raise <= Math.max(room, 1); raise++) {
        const option = options.find((o) => o.burn === null && o.raise === raise);
        stops.push({value: highest + raise, raise, cost: option?.cost ?? null, locked: false, affordable: !!option});
    }
    // Start at the raise the team made last time (`defaultRaise`), or the most it can afford below that.
    const affordable = stops.filter((s) => s.affordable);
    const start = affordable.filter((s) => s.raise <= defaultRaise).at(-1) ?? affordable[0];
    let selected = stops.indexOf(start);
    let claimButton = null;
    const label = () => `Claim (${coinsText(stops[selected].cost)})`;
    const slider = claimSlider(stops, selected, myTeam, (index) => {
        selected = index;
        if (claimButton) claimButton.textContent = label();
    });
    const actions = [{label: "Cancel", value: () => null}];
    if (burn) actions.push({label: `Burn ${coinsText(burn.burn)} (no claim)`, value: () => ({raise: burn.raise, burn: true})});
    actions.push({label: label(), primary: true, ref: (element) => { claimButton = element; },
        value: () => ({raise: stops[selected].raise, burn: false})});
    return openDialog({
        title: `${leading ? "Top up" : "Claim"} ${name}`,
        body: [...(leading ? [] : must), textElement("p", message), slider],
        actions,
    });
}

/**
 * Winner takes all: a slider over the claims on a route point. `stops` are
 * {value, locked, teams} for the claims already made (shown with the teams'
 * icons on the track, not selectable) and {value, raise, cost, affordable} for the claims
 * the team may make. Only affordable stops can be picked; `onChange` gets
 * the index of the picked stop. The numbers go under the track.
 */
function claimSlider(stops, selected, myTeam, onChange) {
    const allowed = stops.map((s, i) => (s.affordable ? i : null)).filter((i) => i !== null);
    const firstOpen = stops.findIndex((s) => !s.locked);
    const pos = (i) => (stops.length === 1 ? 50 : (i / (stops.length - 1)) * 100);
    const div = (style = {}) => {
        const element = document.createElement("div");
        Object.assign(element.style, {position: "absolute"}, style);
        return element;
    };

    const wrapper = document.createElement("div");
    wrapper.style.padding = "0.25rem 1rem 0";
    const rail = document.createElement("div");
    Object.assign(rail.style, {position: "relative", height: "4rem", cursor: "pointer", touchAction: "none",
        userSelect: "none", outline: "none"});
    rail.tabIndex = 0;
    rail.setAttribute("role", "slider");
    rail.setAttribute("aria-label", "Claim");
    rail.setAttribute("aria-valuemin", stops[allowed[0]].value);
    rail.setAttribute("aria-valuemax", stops[allowed.at(-1)].value);
    wrapper.append(rail);

    const trackTop = "1.4rem";
    const line = (from, to, color, height = "4px") => div({left: `${pos(from)}%`, width: `${pos(to) - pos(from)}%`,
        top: trackTop, height, transform: "translateY(-50%)", borderRadius: "999px", background: color});
    // Locked part: grey; the part the team can pick from: lighter, with the pick filled in.
    rail.append(line(0, firstOpen, "color-mix(in oklab, var(--color-base-content) 35%, transparent)"),
        line(firstOpen - 1, stops.length - 1, "var(--color-base-300)"));
    const fill = line(firstOpen - 1, selected, "var(--color-primary)", "6px");
    rail.append(fill);

    // The team names of a claim already made: on hover, or on a tap (which a second tap, or one elsewhere, closes).
    const popover = div({top: 0, zIndex: "10", display: "none", transform: "translate(-50%, calc(-100% - 4px))",
        cursor: "default"});
    popover.className = "bg-base-100 shadow rounded-box px-2 py-1 text-xs flex flex-col gap-0.5";
    let pinned = null;
    const showTeams = (i) => {
        popover.replaceChildren(textElement("span", `Claim ${stops[i].value}`),
            ...stops[i].teams.map((team) => teamChip(team, team.id === myTeam)));
        popover.firstChild.className = "opacity-60";
        popover.style.left = `${pos(i)}%`;
        popover.style.display = "flex";
    };
    const hideTeams = () => {
        pinned = null;
        popover.style.display = "none";
    };

    const stacks = [];  // [stack, its icons]: sized to the room between the stops (fit)
    const ticks = [];
    const numbers = [];  // per stop; those that would crowd each other are hidden (spaceNumbers)
    stops.forEach((stop, i) => {
        // Each stop: its marker on the track (the teams' icons for a claim already made), its number below.
        const marker = div({left: `${pos(i)}%`, top: trackTop, transform: "translate(-50%, -50%)", display: "flex"});
        if (stop.teams?.length) {
            // Several teams with the same claim: stacked, your own team on top, then the first claim.
            const pile = [...stop.teams].sort((a, b) => (b.id === myTeam) - (a.id === myTeam));
            const icons = pile.map((team, j) => {
                const icon = teamIconElement(team);
                icon.removeAttribute("title");
                Object.assign(icon.style, {position: "relative", zIndex: String(pile.length - j)});
                if (team.id === myTeam) icon.style.outline = "2px solid var(--color-base-content)";
                return icon;
            });
            marker.append(...icons);
            marker.style.cursor = "help";
            marker.setAttribute("aria-label", `Claim ${stop.value}: ${stop.teams.map((t) => t.name).join(", ")}`);
            marker.addEventListener("pointerdown", (event) => event.stopPropagation());  // not a pick on the slider
            marker.addEventListener("click", () => {
                if (pinned === i) return hideTeams();
                showTeams(i);
                pinned = i;
            });
            marker.addEventListener("pointerenter", (event) => {
                if (event.pointerType === "mouse" && pinned === null) showTeams(i);
            });
            marker.addEventListener("pointerleave", (event) => {
                if (event.pointerType === "mouse" && pinned === null) popover.style.display = "none";
            });
            stacks.push([marker, icons]);
        } else {
            Object.assign(marker.style, {width: "0.5rem", height: "0.5rem", borderRadius: "999px",
                background: stop.locked ? "var(--color-base-content)" : "var(--color-base-100)",
                border: "1px solid var(--color-base-content)", opacity: stop.locked || stop.affordable ? "1" : "0.3"});
            ticks.push(marker);
        }
        const number = textElement("span", String(stop.value));
        number.className = "text-sm tabular-nums";
        Object.assign(number.style, {position: "absolute", left: `${pos(i)}%`, top: "2.6rem",
            transform: "translateX(-50%)", opacity: stop.locked ? "0.6" : stop.affordable ? "1" : "0.3"});
        if (!stop.locked && !stop.affordable) number.title = marker.title = `Not enough ${term("coins")}`;
        numbers.push(number);
        rail.append(marker, number);
    });

    // Narrow, the numbers would run into each other: show only those with room around them. First the
    // pick, the highest claim so far and both ends, then the rest from left to right, which spaces them evenly.
    const spaceNumbers = () => {
        const width = rail.clientWidth;
        if (!width) return;
        const room = Math.max(...numbers.map((n) => n.offsetWidth)) + 6;
        const order = [selected, firstOpen - 1, firstOpen, stops.length - 1, 0, ...stops.keys()];
        const shown = [];
        for (const i of order) {
            if (shown.includes(i)) continue;
            const x = (pos(i) / 100) * width;
            if (shown.every((j) => Math.abs((pos(j) / 100) * width - x) >= room)) shown.push(i);
        }
        numbers.forEach((n, i) => { n.style.visibility = shown.includes(i) ? "visible" : "hidden"; });
    };

    const thumb = div({top: trackTop, borderRadius: "999px",
        transform: "translate(-50%, -50%)", background: "var(--color-primary)",
        border: "2px solid var(--color-base-content)", boxShadow: "0 1px 3px rgba(0,0,0,0.3)"});
    rail.append(thumb, popover);
    rail.addEventListener("pointerdown", hideTeams);

    // The closer the stops, the smaller the icons, the thumb and the dots: from the map's size down to 12px.
    const fit = () => {
        const gap = rail.clientWidth / Math.max(stops.length - 1, 1);
        if (!gap) return;
        const size = Math.round(Math.max(12, Math.min(TEAM_ICON_SIZE, gap * 0.6)));
        for (const [stack, icons] of stacks) {
            icons.forEach((icon, j) => Object.assign(icon.style, {width: `${size}px`, height: `${size}px`,
                fontSize: `${Math.round(size * 0.55)}px`, borderWidth: size < 16 ? "1px" : "2px",
                marginLeft: j ? `-${Math.round(size * 0.6)}px` : "0"}));
            stack.style.zIndex = "1";
        }
        const dot = Math.max(5, Math.min(8, Math.round(gap * 0.3)));
        for (const tick of ticks) Object.assign(tick.style, {width: `${dot}px`, height: `${dot}px`});
        Object.assign(thumb.style, {width: `${size}px`, height: `${size}px`});
        spaceNumbers();
    };
    new ResizeObserver(fit).observe(rail);
    fit();

    const show = () => {
        thumb.style.left = `${pos(selected)}%`;
        fill.style.width = `${pos(selected) - pos(firstOpen - 1)}%`;
        rail.setAttribute("aria-valuenow", stops[selected].value);
        spaceNumbers();
    };
    const pick = (index) => {
        if (index === selected) return;
        selected = index;
        show();
        onChange(index);
    };
    const nearest = (clientX) => {
        const box = rail.getBoundingClientRect();
        const at = ((clientX - box.left) / box.width) * 100;
        return allowed.reduce((best, i) => (Math.abs(pos(i) - at) < Math.abs(pos(best) - at) ? i : best));
    };
    rail.addEventListener("pointerdown", (event) => {
        rail.setPointerCapture(event.pointerId);
        rail.focus();
        pick(nearest(event.clientX));
    });
    rail.addEventListener("pointermove", (event) => {
        if (rail.hasPointerCapture(event.pointerId)) pick(nearest(event.clientX));
    });
    rail.addEventListener("keydown", (event) => {
        const at = allowed.indexOf(selected);
        const to = {ArrowLeft: at - 1, ArrowDown: at - 1, ArrowRight: at + 1, ArrowUp: at + 1,
            Home: 0, End: allowed.length - 1}[event.key];
        if (to === undefined) return;
        event.preventDefault();
        pick(allowed[Math.max(0, Math.min(allowed.length - 1, to))]);
    });
    show();
    return wrapper;
}

/** Winner takes all, claiming mandatory: the line that says the team has to claim here. */
function mustClaimNote(name, teamName = null) {
    const note = document.createElement("p");
    const strong = textElement("strong", "Claims are mandatory: ");
    note.append(strong, teamName
        ? `${teamName} must claim every ${term("route_point")} it passes, ${name} too, unless it holds the highest claim there.`
        : `you must claim every ${term("route_point")} you pass, ${name} too, unless you hold the highest claim there.`);
    return note;
}

/** A button; `kind` is its daisyUI colour class (Burn buttons are btn-error, so they stand out from Claim). */
function button(label, onClick, kind = "btn-primary") {
    const element = textElement("button", label);
    element.type = "button";
    element.className = `btn ${kind} btn-sm`;
    if (onClick) {
        element.addEventListener("click", onClick);
    } else {
        element.disabled = true;
    }
    return element;
}

/** 1st, 2nd, 3rd, 4th, 11th, 21st: a place in the standings. */
function ordinal(n) {
    const tens = n % 100;
    const suffix = tens >= 11 && tens <= 13 ? "th" : {1: "st", 2: "nd", 3: "rd"}[n % 10] ?? "th";
    return `${n}${suffix}`;
}

/**
 * A team's coins as "34 +6": the coins that are settled, then the pending ones on top
 * (game/coins.py counts pending coins in the balance). Settled can be below 0 when a team
 * spent pending coins. "?" while the game hides this team's coins from you; no "+" part
 * while it hides only the pending ones (pending is null then).
 */
function coinsWithPending(team) {
    if (team.coins == null) return "?";
    if (!team.pending) return `${team.coins}`;
    return `${team.coins - team.pending} +${team.pending}`;
}

function smallButton(label, onClick, kind) {
    const element = button(label, onClick);
    element.className = `btn btn-xs ${kind}`;
    return element;
}

function note(text) {
    const element = textElement("p", text);
    element.className = "opacity-70";
    return element;
}

/** A compact label for a team: a dot in its colour and its name (bold for your own team). */
function teamChip(team, mine = false) {
    const chip = document.createElement("span");
    chip.className = "inline-flex items-center gap-1 whitespace-nowrap";
    const dot = document.createElement("span");
    dot.className = "inline-block rounded-full";
    Object.assign(dot.style, {width: "0.7rem", height: "0.7rem", background: team.color,
        boxShadow: "0 0 0 1px rgba(0,0,0,0.3)"});
    const name = textElement("span", mine ? `${team.name} (you)` : team.name);
    if (mine) name.className = "font-semibold";
    chip.append(dot, name);
    return chip;
}

/** A button in a team's colour. */
function teamButton(team, onClick) {
    const element = button(team.name, onClick);
    element.style.backgroundColor = team.color;
    element.style.borderColor = team.color;
    element.style.marginRight = "0.25rem";
    return element;
}

/** The kind and id of the marker a position (or place) is on: ["bounty", 3]; [null, null] when on none. */
function placeOf(position) {
    for (const kind of ["route_point", "bounty", "challenge"]) {
        if (position?.[kind] != null) return [kind, position[kind]];
    }
    return [null, null];
}

/** Identifies the route point, bounty or challenge of a position, so positions can be grouped and compared. */
function placeKey(position) {
    const [kind, id] = placeOf(position);
    if (kind) return `${kind}:${id}`;
    return `at:${position.latitude},${position.longitude}`;
}

function ageSeconds(timestamp, now = gameNow()) {
    return timestamp ? Math.max(0, (now - new Date(timestamp).getTime()) / 1000) : Infinity;
}

/** A moment as a datetime-local input takes it: "2026-06-01T14:30" in the viewer's time zone. */
function localInputValue(time) {
    const date = new Date(time);
    return new Date(time - date.getTimezoneOffset() * 60 * 1000).toISOString().slice(0, 16);
}

/** A moment in the viewer's time zone: "14:30" today, else "21 Nov, 14:30". */
function dateTimeText(date) {
    const time = date.toLocaleTimeString([], {hour: "2-digit", minute: "2-digit"});
    if (date.toDateString() === new Date(gameNow()).toDateString()) return time;
    return `${date.toLocaleDateString([], {day: "numeric", month: "short"})}, ${time}`;
}

function minutesText(seconds) {
    return seconds < 3600 ? `${Math.round(seconds / 60)} min` : `${Math.round(seconds / 3600)} h`;
}

/** "1 minute", "45 minutes", "1 h 5 min": exact, where minutesText rounds to hours. */
function durationText(minutes) {
    if (minutes < 60) return `${minutes} minute${minutes === 1 ? "" : "s"}`;
    return `${Math.floor(minutes / 60)} h${minutes % 60 ? ` ${minutes % 60} min` : ""}`;
}

/**
 * How current a member's or team's location is ({at, live_until}):
 * - still sharing live, in a game that is `tracking`: "live", or "live · not moved for 4 min" when the phone
 *   sent nothing new (it reports when it moves);
 * - otherwise "just now" or "last seen 7 min ago", stale after STALE_SECONDS.
 */
function liveStatus({at, live_until: liveUntil}, now, tracking) {
    const age = ageSeconds(at, now);
    const sharing = tracking && liveUntil && new Date(liveUntil).getTime() > now && age <= LIVE_QUIET_SECONDS;
    if (sharing) {
        return {text: age < 90 ? "live" : `live · not moved for ${minutesText(age)}`, stale: false};
    }
    if (!Number.isFinite(age)) return {text: "last seen a while ago", stale: true};
    if (age < 45) return {text: "just now", stale: false};
    return {text: `last seen ${minutesText(age)} ago`, stale: age > STALE_SECONDS};
}

/** What to tell a team about how far from a place its GPS was (`distance` in metres; null: no position). */
function gpsText(distance) {
    return distance === null ? "Your GPS tracker doesn't show where your team is."
        : `Your GPS tracker shows you are ${distanceText(distance)} away.`;
}

/** Distance in metres between two {latitude, longitude}; fine at city scale. */
function distanceMeters(a, b) {
    const toRad = Math.PI / 180;
    const x = (b.longitude - a.longitude) * toRad * Math.cos((a.latitude + b.latitude) / 2 * toRad);
    const y = (b.latitude - a.latitude) * toRad;
    return 6371000 * Math.hypot(x, y);
}

/** Distance in metres from point p to the straight line from a to b; fine at city scale. */
function segmentDistanceMeters(p, a, b) {
    return nearestOnSegment(p, a, b).distance;
}

/** The spot nearest to p on the straight line from a to b: {distance (metres), t (0 at a to 1 at b)}. */
function nearestOnSegment(p, a, b) {
    const toRad = Math.PI / 180;
    const scale = Math.cos(p.latitude * toRad);
    const plane = (q) => [(q.longitude - p.longitude) * toRad * scale, (q.latitude - p.latitude) * toRad];
    const [x1, y1] = plane(a);
    const [x2, y2] = plane(b);
    const dx = x2 - x1, dy = y2 - y1;
    const length2 = dx * dx + dy * dy;
    const t = length2 === 0 ? 0 : Math.min(1, Math.max(0, -(x1 * dx + y1 * dy) / length2));
    return {distance: 6371000 * Math.hypot(x1 + t * dx, y1 + t * dy), t};
}

/** Route point id -> the indexes of the options of a reward to pick that claim it (game/rewards.py option_details). */
function rewardClaimIds(choice) {
    const ids = new Map();
    (choice.details ?? []).forEach((parts, index) => {
        for (const id of parts.flatMap((part) => part.route_points ?? [])) {
            if (!ids.has(id)) ids.set(id, []);
            if (!ids.get(id).includes(index)) ids.get(id).push(index);
        }
    });
    return ids;
}

/** Whether a reward's options need more than their words to pick from: a specific quest, or claims. */
function rewardHasDetails(choice) {
    return (choice.details ?? []).some((parts) => parts.some((part) => part.quest || part.kind === "claim"));
}
