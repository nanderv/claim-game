/*
 * MapTools adds a button under the map's zoom buttons on a game page
 * (MapSettings, map-settings.js, adds another group below them):
 *
 * - "My team": centres the map on your team's position.
 *
 * It also fills two parts of the page's views (game_view.html):
 * - Scores: every team with its points and coins and a button to find it on the map (when you
 *   may see where it is). The helpdesk can give or take points and coins there.
 * - Challenges (in Missions, or the helpdesk's view): the dropped challenges with their reward,
 *   whether they have a location, and whether they are open or won (those that did not drop yet
 *   are secret; the helpdesk sees how many). Open ones on the map link to it, the others open
 *   their description in a dialog. The helpdesk awards open ones here, also those without a
 *   location, and teams report the ones without one.
 *
 * What is nearby the situation card shows (situation.js); MapTools tells it when the game
 * changed ("game:changed"), along with redrawing its own parts.
 *
 * "Your position" is your team's position (GameLayer.positions), not the
 * phone's own GPS.
 */
"use strict";


const TARGET_ICON = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><circle cx="12" cy="12" r="7"/><circle cx="12" cy="12" r="2"/><path d="M12 2v3M12 19v3M2 12h3M19 12h3"/></svg>';

class MapTools {
    constructor(layer) {
        this.layer = layer;
        // The layer the scores come from: the game as it is now, or as it was at the moment the
        // helpdesk looks back at (showScoresOf).
        this.shown = layer;
        this.scoresNote = "";
        this.map = layer.map;
        // The standings live in the Scores view of the page (game_view.html, views.js).
        this.teamsPanel = document.getElementById("view-scores");
        // The challenges live in the Missions view, or the helpdesk's (game_view.html).
        this.challengesPanel = document.getElementById("challenges-body");
        this.renderQueued = false;

        const bar = document.createElement("div");
        bar.className = "leaflet-bar";
        this.focusButton = mapButton(TARGET_ICON, "Show my team", () => this.focusOnTeam());
        bar.append(this.focusButton);
        this.map.addPanel(bar, "topleft");

        // Keep the list current when claims and positions change.
        layer.onChange = () => this.queueRender();

        // Scores and Challenges show from the start. (In their old map panels they were drawn when
        // opened; now the game's first state is in before MapTools starts, so no change would draw them.)
        this.queueRender();
    }

    updateButtons() {
        // The helpdesk has no team to focus on.
        showMapButton(this.focusButton, this.layer.myTeam !== null);
    }

    myPosition() {
        return this.layer.myTeam === null ? null : this.layer.positions.get(this.layer.myTeam) ?? null;
    }

    focusOnTeam() {
        const position = this.myPosition();
        if (!position) {
            showMessage("Your team has no position yet.");
            return;
        }
        this.focusOn(position);
    }

    focusOn(position) {
        showMap();
        const zoom = Math.max(this.map.leaflet.getZoom(), PLACE_ZOOM);
        this.map.leaflet.setView([position.latitude, position.longitude], zoom);
    }

    /** Show the scores of another layer (timeline.js), with a note that says so. */
    showScoresOf(layer, note = "") {
        this.shown = layer;
        this.scoresNote = note;
        this.queueRender();
    }

    renderTeams() {
        if (!this.teamsPanel) return;

        const teams = this.shown.standings();
        // A single goal needs no list of its own: each team's row says where it stands.
        const goals = this.shown.goalsEnabled ? this.shown.goals : [];
        const onlyGoal = goals.length === 1 ? goals[0] : null;
        // At 1 point each, with no points from anywhere else, that would only repeat the points.
        const goalColumn = onlyGoal && !(onlyGoal.multiplier === 1 && this.shown.onlyGoalPoints());
        const list = this.standingsTable(teams, goalColumn ? onlyGoal : null);
        const title = textElement("h2", "Teams");
        title.className = "font-semibold";
        const parts = [title];
        if (this.scoresNote) {
            const when = textElement("p", this.scoresNote);
            when.className = "text-sm font-semibold bg-warning text-warning-content rounded px-2 py-1 mt-1";
            parts.push(when);
        }
        if (this.shown.isHelpdesk) {
            // Where the helpdesk gives or takes points and coins by hand: say so, it is easy to miss.
            const hint = textElement("p", `Tap a number with ± to give or take ${term("points")} or ${term("coins")}.`);
            hint.className = "text-sm opacity-70";
            parts.push(hint);
        }
        this.teamsPanel.replaceChildren(...parts, list);
        if (this.shown.othersPointsUnknown() && !(this.shown.scoresHidden && !this.shown.seesAll)) {
            const note = textElement("p", `Other teams' ${term("points")} show once the helpdesk reveals them: `
                + "quests they played in secret are not in them yet.");
            note.className = "mt-2 opacity-70";
            this.teamsPanel.append(note);
        }
        if (this.shown.scoresHidden && !this.shown.seesAll) {
            const note = textElement("p", `The helpdesk hid the other teams' ${term("points")} for now.`);
            note.className = "mt-2 opacity-70";
            this.teamsPanel.append(note);
        }
        // Points the helpdesk gave or took by hand show apart, so a team sees why its points
        // are not what it stands at on the goals.
        if (teams.some((team) => this.shown.adjustmentOf(team.id) !== 0)) {
            const note = textElement("p", `🛠 ${term("points", true)} the helpdesk gave or took by hand.`);
            note.className = "mt-2 opacity-70";
            this.teamsPanel.append(note);
        }
        if (onlyGoal) {
            const caption = document.createElement("div");
            caption.className = "mt-2 flex items-center gap-1";
            const text = textElement("span", `Goal: ${goalCaption(onlyGoal)}`);
            text.className = "opacity-70";
            caption.append(text, showOnMapButton(this.shown, goalSpec(onlyGoal), this.shown.myTeam, goalCaption(onlyGoal)));
            highlightOnHover(caption, this.shown, goalSpec(onlyGoal));
            this.teamsPanel.append(caption);
        } else if (goals.length > 1) {
            this.teamsPanel.append(this.goalsList(goals));
        }
        dropStaleHighlight(this.shown);
    }

    /** Where every team stands on each goal: its measure, and the points it would score now. */
    goalsList(goals) {
        const section = document.createElement("div");
        section.className = "mt-3";
        section.append(textElement("strong", "Goals"));
        for (const goal of goals) {
            const block = document.createElement("div");
            block.className = "mt-1";
            const title = document.createElement("div");
            title.className = "flex items-center gap-1";
            const text = textElement("span", goalCaption(goal));
            text.className = "font-semibold";
            if (goal.name) text.title = goalTitle(goal);
            title.append(text, showOnMapButton(this.shown, goalSpec(goal), this.shown.myTeam, goalCaption(goal)));
            highlightOnHover(title, this.shown, goalSpec(goal));
            block.append(title);
            const hidden = (team) => this.shown.scoreHidden(team.id);
            const rows = [...this.shown.teams.values()]
                .map((team) => ({team, ...(goal.teams[team.id] ?? {value: 0, points: 0})}))
                .sort((a, b) => (hidden(a.team) || hidden(b.team) ? 0 : b.points - a.points)
                    || a.team.name.localeCompare(b.team.name));
            for (const {team, value, points} of rows) {
                const row = document.createElement("div");
                row.className = "flex items-center gap-2";
                const swatch = document.createElement("span");
                swatch.className = "inline-block w-3 h-3 rounded-full shrink-0";
                swatch.style.backgroundColor = team.color;
                const name = textElement("span", team.name);
                name.className = "flex-1 truncate";
                const amount = textElement("span", hidden(team) ? "⭐ ?" : goalAmount(goal, value, points));
                amount.className = "tabular-nums shrink-0";
                // A goal about what a team holds (a cluster) shows each team's own part.
                row.append(swatch, name, amount,
                    showOnMapButton(this.shown, goalSpec(goal), team.id, `${goalCaption(goal)}: ${team.name}`));
                // A team's row lights up its own part, for goals about what a team holds (a cluster).
                highlightOnHover(row, this.shown, goalSpec(goal), team.id);
                block.append(row);
            }
            section.append(block);
        }
        return section;
    }

    /**
     * The standings as a table, so every team's numbers line up under one header: ⭐ points,
     * 🪙 coins (when the game has them), 🛠 points given or taken by hand (when there are any)
     * and 🎯 the only goal (`goal`, when it says more than the points). For the helpdesk the
     * points and coins are buttons that give or take them by hand.
     */
    standingsTable(teams, goal = null) {
        const layer = this.shown;
        const byHand = teams.some((team) => layer.adjustmentOf(team.id) !== 0);
        const columns = [
            {icon: "⭐", label: term("points", true), cell: (team) => `${layer.scoreOf(team.id) ?? "?"}`,
                adjust: (team) => layer.adjustScore(team)},
            ...(layer.coinsEnabled ? [{icon: "🪙", label: term("coins", true), cell: (team) => coinsWithPending(team),
                title: (team) => (team.coins == null ? `The game hides the other teams' ${term("coins")}`
                    : team.pending ? `${team.coins - team.pending}, and ${team.pending} pending on top` : null),
                adjust: (team) => layer.adjustCoins(team)}] : []),
            ...(byHand ? [{icon: "🛠", label: `${term("points", true)} the helpdesk gave or took by hand`,
                cell: (team) => { const n = layer.adjustmentOf(team.id); return n > 0 ? `+${n}` : `${n}`; }}] : []),
            ...(goal ? [{icon: "🎯", label: `On the goal: ${goalCaption(goal)}`, cell: (team) => {
                const standing = goal.teams[team.id] ?? {value: 0, points: 0};
                return layer.scoreHidden(team.id) ? "?" : goalAmount(goal, standing.value, standing.points).replace(/^⭐ /, "");
            }}] : []),
        ];

        const table = document.createElement("table");
        table.className = "table table-sm mt-1";
        const head = document.createElement("tr");
        const nameHead = textElement("th", "Team");
        nameHead.colSpan = 2;
        nameHead.className = "px-1";
        head.append(nameHead);
        for (const column of columns) {
            const th = textElement("th", column.icon);
            th.className = "text-right px-1";
            th.title = column.label;
            th.setAttribute("aria-label", column.label);
            head.append(th);
        }
        const locateHead = document.createElement("th");
        locateHead.setAttribute("aria-label", "Show on the map");
        head.append(locateHead);
        const thead = document.createElement("thead");
        thead.append(head);

        const body = document.createElement("tbody");
        for (const team of teams) {
            const row = document.createElement("tr");
            const place = layer.placeOf(team.id);
            const rank = textElement("td", place == null ? "" : `${place}.`);
            rank.className = "tabular-nums opacity-60 w-0 px-1";
            const nameCell = document.createElement("td");
            nameCell.className = "w-full max-w-0";
            const name = document.createElement("div");
            name.className = "flex items-center gap-2 font-semibold";
            const swatch = document.createElement("span");
            swatch.className = "inline-block w-3 h-3 rounded-full shrink-0";
            swatch.style.backgroundColor = team.color;
            const label = textElement("span", team.id === layer.myTeam ? `${team.name} (you)` : team.name);
            label.className = "truncate";
            name.append(swatch, label);
            nameCell.append(name);
            row.append(rank, nameCell);
            for (const column of columns) {
                const td = document.createElement("td");
                td.className = "text-right tabular-nums whitespace-nowrap px-1";
                const text = column.cell(team);
                const title = column.title?.(team) ?? column.label;
                if (column.adjust && layer.isHelpdesk) {
                    const button = textElement("button", `${text} ±`);
                    button.type = "button";
                    button.className = "btn btn-sm btn-outline tabular-nums w-full justify-end";
                    button.title = `Give or take ${team.name}'s ${column.label.toLowerCase()}`;
                    button.setAttribute("aria-label", `${column.label}: ${text}. ${button.title}`);
                    button.addEventListener("click", () => column.adjust(team));
                    td.append(button);
                } else {
                    td.append(text);
                    td.title = title;
                }
                if (column.icon === "🎯") highlightOnHover(td, layer, goalSpec(goal), team.id);
                row.append(td);
            }
            const locate = document.createElement("td");
            locate.className = "w-0 px-0";
            locate.append(this.locateButton(team));
            row.append(locate);
            body.append(row);
        }
        table.append(thead, body);
        return table;
    }

    /** A button that shows a team on the map, or a disabled one when its position is not known. */
    locateButton(team) {
        const position = this.shown.positions.get(team.id);
        const locate = document.createElement("button");
        locate.type = "button";
        locate.className = "btn btn-ghost btn-sm btn-square";
        locate.innerHTML = TARGET_ICON; // a constant icon, never user data
        if (position) {
            locate.title = `Show ${team.name} on the map`;
            locate.addEventListener("click", () => this.focusOn(position));
        } else {
            locate.disabled = true;
            locate.title = `${team.name}'s position is not known or not visible to you`;
        }
        locate.setAttribute("aria-label", locate.title);
        return locate;
    }

    queueRender() {
        this.updateButtons();
        if (this.renderQueued) return;
        this.renderQueued = true;
        // Many changes come in at once (e.g. a resync); draw once after them.
        setTimeout(() => {
            this.renderQueued = false;
            document.dispatchEvent(new CustomEvent("game:changed"));
            this.renderTeams();
            this.renderChallenges();
        });
    }

    renderChallenges() {
        if (!this.challengesPanel) return;

        const all = [...this.layer.challengeList.values()];
        // Those whose time ran out go last, crossed through: they are over, but not won.
        all.sort((a, b) => ranOut(a) - ranOut(b) || byChallengeId(a, b));
        const counts = {open: 0, won: 0, closed: 0};
        for (const c of all) counts[c.status] += 1;
        // How many can still drop the helpdesk sees by its "Drop challenges" (game.js challengesSection).
        const onMap = all.filter((c) => c.status === "open" && this.map.challenges.has(c.id)).length;
        const where = counts.open === 0 ? "" : onMap === counts.open ? ", all on the map" : `, ${onMap} on the map`;
        const summary = textElement("p", all.length === 0 ? "No challenges have dropped yet."
            : `${counts.open} open${where} · ${counts.won} won${counts.closed ? ` · ${counts.closed} closed` : ""}`);
        summary.className = "opacity-60";

        const list = document.createElement("ul");
        list.className = "divide-y divide-base-300 mt-1";
        for (const challenge of all) list.append(this.challengeRow(challenge));
        this.challengesPanel.replaceChildren(summary, list);
    }

    challengeRow(challenge) {
        const item = document.createElement("li");
        item.className = "py-2";
        if (challenge.status !== "open") item.classList.add("opacity-70");

        const title = document.createElement("div");
        title.className = "flex items-start justify-between gap-2";
        const onMap = this.map.challenges.has(challenge.id);
        const label = challengeLabel(challenge);
        const name = onMap ? this.placeLink("challenge", challenge.id, {...challenge, name: label})
            : this.challengeDialogLink(challenge.id, label);
        name.classList.add("min-w-0", "break-words");
        if (ranOut(challenge)) name.classList.add("line-through");
        const where = textElement("span", challenge.has_location ? "📍 Location" : "No location");
        where.className = `badge badge-sm shrink-0 ${challenge.has_location ? "badge-primary badge-outline" : "badge-ghost"}`;
        where.title = challenge.has_location ? "This challenge is at a spot on the map" : "This challenge has no spot on the map";
        title.append(name, where);

        const reward = rewardText(challenge);
        const details = textElement("p", `${reward ? `Reward: ${reward}` : "No reward set"} · ${this.challengeStatus(challenge)}`);
        details.className = "opacity-70";
        item.append(title, details);
        const clock = challenge.status === "open" ? challengeClock(challenge) : null;
        if (clock) item.append(clock);
        // One team at a time (challenges/attempts.py): who is trying it now.
        const trying = challenge.status === "open" ? this.layer.attemptNote(challenge.id) : null;
        if (trying) item.append(textElement("p", trying));

        if (this.layer.isHelpdesk) {
            const buttons = document.createElement("div");
            buttons.className = "flex flex-wrap gap-1 mt-1";
            if (this.layer.canAwardChallenge(challenge.id)) {
                buttons.append(this.listButton("Award…", "btn-primary",
                    () => this.layer.awardChallenge(challenge.id)));
            }
            if ((challenge.teams ?? []).length > 0) {
                buttons.append(this.listButton("Remove award…", "btn-error",
                    () => this.layer.removeChallengeAward(challenge.id)));
            }
            if (this.layer.challengeAttempt(challenge.id)) {
                buttons.append(this.listButton("Stop attempt…", "btn-warning",
                    () => this.layer.stopAttempt(challenge.id)));
            }
            if (challenge.status === "open") {
                buttons.append(this.listButton("Close…", "",
                    () => this.layer.closeChallenge(challenge.id)));
            } else if (challenge.status === "closed") {
                buttons.append(this.listButton("Reopen…", "",
                    () => this.layer.closeChallenge(challenge.id, true)));
            }
            if (buttons.childElementCount > 0) item.append(buttons);
        }
        // A team reports a challenge it did here too: those without a location are only on this list.
        const report = this.layer.challengeReportActions(challenge.id);
        if (report) item.append(report);
        return item;
    }

    /** The name of a challenge that is not on the map (no location, won or closed), as a link to its description. */
    challengeDialogLink(id, label) {
        const name = textElement("button", `⚑ ${label}`);
        name.type = "button";
        name.className = "link link-hover text-left font-semibold";
        name.title = "Show the description";
        name.addEventListener("click", () => this.showChallenge(id));
        return name;
    }

    /** A challenge's description in a dialog: one that is not on the map has no card to show it on. */
    showChallenge(id) {
        const challenge = this.layer.challengeList.get(id);
        if (!challenge) return;
        const body = challengeDetails(challenge);
        if (!challenge.description) body.unshift(note("This challenge has no description."));
        const clock = challenge.status === "open" ? challengeClock(challenge) : null;
        if (clock) body.push(clock);
        body.push(note(this.challengeStatus(challenge)));
        openDialog({title: challengeLabel(challenge), body, actions: [{label: "Close", primary: true}]});
    }

    listButton(label, kind, onClick) {
        const element = textElement("button", label);
        element.type = "button";
        element.className = `btn ${kind} btn-outline btn-xs`;
        element.addEventListener("click", onClick);
        return element;
    }

    /** "Open", "Open · done by Red, Blue" (several teams per challenge), "Won by Red", "Closed …" or "Time ran out". */
    challengeStatus(challenge) {
        const names = (challenge.teams ?? []).map((id) => {
            const team = this.layer.teams.get(id);
            if (!team) return "a team";
            return id === this.layer.myTeam ? `${team.name} (your team)` : team.name;
        });
        if (challenge.status === "open") return names.length ? `Open · done by ${names.join(", ")}` : "Open";
        if (challenge.status === "closed") {
            const done = names.length ? ` · done by ${names.join(", ")}` : "";
            return `${challenge.timed_out ? "Time ran out" : "Closed: no longer handed in"}${done}`;
        }
        return names.length ? `Won by ${names.join(", ")}` : "Won";
    }

    /** The place's name as a link that shows it on the map; bounties get a star, challenges a flag. */
    placeLink(kind, id, data) {
        const mark = {bounty: "★ ", challenge: "⚑ "}[kind] ?? "";
        const name = textElement("button", `${mark}${data.name}`);
        name.type = "button";
        name.className = "link link-hover text-left font-semibold";
        name.title = "Show on the map";
        name.addEventListener("click", () => this.map.showPlace(kind, id));
        return name;
    }
}

/** Whether a challenge closed because its time ran out (challenges/time_limits.py). */
function ranOut({status, timed_out: timedOut}) {
    return status === "closed" && Boolean(timedOut);
}

/** What a goal measures (goals/specs.py), in the game's words. */
function goalTitle({measure, targets = [], destinations = [], lists = []}) {
    const named = targets.join(", ");
    return {
        connect: `From ${named} to ${destinations.join(", ")}`,
        line: `${term("route_points", true)} on ${targets.length === 1 ? "line" : "lines"} ${named}`,
        zone: `${term("route_points", true)} in ${targets.length === 1 ? "zone" : "zones"} ${named}`,
        big_zone: `${term("route_points", true)} in ${targets.length === 1 ? "big zone" : "big zones"} ${named}`,
        property: `${term("route_points", true)} with ${targets.join(" or ")}`,
        stops: `Of ${named}`,
        lists: `Reached: ${lists.map((list) => list.name).join(", ")}`,
        largest_cluster: `Largest cluster of ${term("route_points")}`,
        snake: `Longest snake of ${term("route_points")}`,
        zones: "Zones with a claim",
        big_zones: "Big zones with a claim",
        interchanges: `${term("route_points", true)} with more than one line`,
        lines: "Different lines",
        route_points: term("route_points", true),
    }[measure] ?? measure;
}

/** What a goal measures, as highlight.js takes it. */
function goalSpec(goal) {
    return {measure: goal.measure, targets: goal.targets, destinations: goal.destinations, lists: goal.lists};
}

/** A goal's title: its name, or else what it measures, and its points per unit when they are not 1. */
function goalCaption(goal) {
    const each = goal.multiplier === 1 ? "" : ` · ${goal.multiplier} ${term("points")} each`;
    return `${goal.name || goalTitle(goal)}${each}`;
}

/** What a team stands at on a goal. At 1 point each the measure is the points, so it shows once. */
function goalAmount(goal, value, points) {
    return goal.multiplier === 1 ? `⭐ ${points}` : `${value} → ⭐ ${points}`;
}

/**
 * Show or hide a map button. Its inline `display: flex` (see mapButton) beats the
 * "hidden" class, so this sets the inline style instead.
 */
function showMapButton(element, show) {
    element.style.display = show ? "flex" : "none";
    // A group with no button left would still draw its border and margin: an empty box on the map.
    const bar = element.parentElement;
    if (bar?.classList.contains("leaflet-bar")) {
        bar.style.display = [...bar.children].some((button) => button.style.display !== "none") ? "" : "none";
    }
}

function mapButton(iconSvg, label, onClick) {
    const element = document.createElement("a");
    element.href = "#";
    element.role = "button";
    element.title = label;
    element.setAttribute("aria-label", label);
    element.innerHTML = iconSvg; // a constant icon, never user data
    element.style.display = "flex";
    element.style.alignItems = "center";
    element.style.justifyContent = "center";
    element.addEventListener("click", (event) => {
        event.preventDefault();
        onClick();
    });
    return element;
}
