"""Goals: what they measure (game/measures.py), where teams stand and how their points follow the map."""
import random
from unittest import TestCase as PlainTestCase

from django.contrib.auth.models import User
from django.urls import reverse
from django.utils.html import escape

from game.copying import copy_game
from game.measures import (
    MapIndex,
    big_zones,
    interchanges,
    largest_cluster,
    lines,
    measure,
    property_labels,
    route_points,
    snake,
    zones,
)
from game.models import Claim, Game, GameAction, ScoreEntry, Team
from game.resetting import reset_game
from game.test_setup import SetupTestCase
from game.testing import game_url, place_choice, place_keys, set_feature_settings
from game.tests import GameTestBase
from goals.models import Goal, GoalSettings, GoalTally
from goals.scoring import TRACK_EVENT, standings, track_goals
from goals.specs import SPECS
from maps.models import RoutePoint, Zone


def row(point, zone=1, lines=(), neighbours=()):
    # Keys are plain strings to the measures: these use the line names as keys.
    return {"id": point, "zone_id": zone, "lines": [{"id": line, "name": str(line)} for line in lines],
            "line_keys": [str(line) for line in lines],
            "neighbours": [{"id": nb, "name": str(nb)} for nb in neighbours]}


class MeasureTests(PlainTestCase):
    # A line 1-2-3-4 and a separate pair 5-6; 2 and 5 are interchanges.
    INDEX = MapIndex.of([
        row(1, neighbours=[2]), row(2, lines=[10, 11], neighbours=[3]), row(3, zone=2, neighbours=[4]),
        row(4, zone=2), row(5, zone=3, lines=[10, 12], neighbours=[6]), row(6, zone=3),
    ])

    def test_links_count_both_ways(self):
        self.assertEqual(self.INDEX.neighbours[2], {1, 3})
        self.assertEqual(self.INDEX.neighbours[4], {3})

    def test_largest_cluster_follows_held_neighbours_only(self):
        self.assertEqual(largest_cluster(frozenset({1, 2, 3, 5, 6}), self.INDEX), 3)
        # Without 2 the line breaks in two.
        self.assertEqual(largest_cluster(frozenset({1, 3, 4}), self.INDEX), 2)
        self.assertEqual(largest_cluster(frozenset(), self.INDEX), 0)

    def test_a_snake_is_the_longest_path_that_visits_nothing_twice(self):
        # A T: 1-2-3-4 with a branch 2-5-6. The cluster has 6 route points; the longest snake 6-5-2-3-4 has 5.
        t = MapIndex.of([row(1, neighbours=[2]), row(2, neighbours=[3, 5]), row(3, neighbours=[4]), row(4),
                         row(5, neighbours=[6]), row(6)])
        self.assertEqual(snake(frozenset({1, 2, 3, 4, 5, 6}), t), 5)
        self.assertEqual(largest_cluster(frozenset({1, 2, 3, 4, 5, 6}), t), 6)
        self.assertEqual(snake(frozenset({1, 3, 4}), t), 2)
        self.assertEqual(snake(frozenset({4}), t), 1)
        self.assertEqual(snake(frozenset(), t), 0)

    def test_a_snake_may_go_round_a_loop_once(self):
        # A loop 1-2-3-4-1 with tails 1-5 and 3-6: 5-1-2-3-4 goes round, but 5 and 6 cannot both join.
        loop = MapIndex.of([row(1, neighbours=[2, 4, 5]), row(2, neighbours=[3]), row(3, neighbours=[4, 6]), row(4),
                            row(5), row(6)])
        self.assertEqual(snake(frozenset({1, 2, 3, 4, 5, 6}), loop), 5)
        self.assertEqual(snake(frozenset({1, 2, 3, 4}), loop), 4)

    def test_a_snake_on_a_map_like_network_is_long(self):
        # 150 route points scattered over a square, each linked to its 4 nearest: like a city's network. A plain
        # depth-first search got lost in its first branches and found 85; growing snakes finds 112.
        rng = random.Random(1)
        spots = [(rng.random(), rng.random()) for _ in range(150)]
        links = {point: [] for point in range(150)}
        for point, (x, y) in enumerate(spots):
            near = sorted(range(150), key=lambda other: (spots[other][0] - x) ** 2 + (spots[other][1] - y) ** 2)
            links[point] = near[1:5]
        network = MapIndex.of([row(point, neighbours=links[point]) for point in range(150)])
        self.assertGreaterEqual(snake(frozenset(range(150)), network), 110)

    def test_a_snake_on_a_big_tangle_stops_at_its_budget(self):
        # A 6x6 grid: the search runs out of steps, still gives a snake, and the same one every time.
        grid = MapIndex.of([row(r * 6 + c, neighbours=[p for p in (r * 6 + c + 1 if c < 5 else None,
                                                                    r * 6 + c + 6 if r < 5 else None) if p])
                            for r in range(6) for c in range(6)])
        held = frozenset(range(36))
        found = snake(held, grid, budget=500)
        self.assertGreater(found, 6)
        self.assertEqual(found, snake(held, grid, budget=500))
        self.assertEqual(snake(held, grid), 36)

    def test_zones_count_each_zone_once(self):
        self.assertEqual(zones(frozenset({1, 2, 3, 4}), self.INDEX), 2)

    def test_big_zones_count_each_big_zone_once(self):
        # Zones 1 and 2 lie in big zone West, zone 3 in East; zone 4 has no big zone and counts for none.
        index = MapIndex.of([{**row(1), "zone__big_zone": "West"}, {**row(2, zone=2), "zone__big_zone": "West"},
                             {**row(3, zone=3), "zone__big_zone": "East"}, {**row(4, zone=4), "zone__big_zone": ""}])
        self.assertEqual(zones(frozenset({1, 2, 4}), index), 3)
        self.assertEqual(big_zones(frozenset({1, 2, 4}), index), 1)
        self.assertEqual(big_zones(frozenset({1, 2, 3}), index), 2)
        self.assertEqual(measure("big_zone", ["West"], frozenset({1, 2, 3}), index), 2)

    def test_interchanges_have_more_than_one_line(self):
        self.assertEqual(interchanges(frozenset({1, 2, 3, 5}), self.INDEX), 2)

    def test_lines_count_each_line_once(self):
        # 1 is on no line; 2 and 5 share line 10.
        self.assertEqual(lines(frozenset({1, 2, 5}), self.INDEX), 3)
        self.assertEqual(lines(frozenset({1}), self.INDEX), 0)

    def test_targeted_measures_count_the_route_points_named(self):
        index = MapIndex.of([
            {**row(1, lines=[10]), "key": "Central", "zone__key": "Centre", "properties": {"museum": True}},
            {**row(2, lines=[11]), "key": "Zoo", "zone__key": "Centre", "properties": {"type": "metro"}},
            {**row(3, zone=2, lines=[10]), "key": "Pier", "zone__key": "Sea", "properties": {"museum": False}},
        ])
        held = frozenset({1, 2, 3})
        self.assertEqual(measure("line", ["10"], held, index), 2)
        self.assertEqual(measure("zone", ["Sea"], held, index), 1)
        self.assertEqual(measure("property", ["museum", "type: metro"], held, index), 2)
        self.assertEqual(measure("stops", ["Central", "Pier", "Gone"], frozenset({1, 2}), index), 1)
        self.assertEqual(measure("route_points", [], held, index), 3)

    def test_a_connection_needs_a_held_chain_from_one_list_to_the_other(self):
        # A chain 1-2-3-4 (Amsterdam has 1 and 5, Haarlem has 4) and a pair 5-6.
        index = MapIndex.of([
            {**row(1, neighbours=[2]), "key": "Amsterdam C"}, {**row(2, neighbours=[3]), "key": "Sloterdijk"},
            {**row(3, neighbours=[4]), "key": "Halfweg"}, {**row(4), "key": "Haarlem"},
            {**row(5, neighbours=[6]), "key": "Amsterdam Zuid"}, {**row(6), "key": "Schiphol"},
        ])
        amsterdam, haarlem = ["Amsterdam C", "Amsterdam Zuid"], ["Haarlem"]
        self.assertEqual(measure("connect", amsterdam, frozenset({1, 2, 3, 4}), index, haarlem), 1)
        # Without Halfweg the chain breaks.
        self.assertEqual(measure("connect", amsterdam, frozenset({1, 2, 4, 5, 6}), index, haarlem), 0)
        # Either Amsterdam station may start it.
        self.assertEqual(measure("connect", amsterdam, frozenset({5, 6}), index, ["Schiphol"]), 1)
        self.assertEqual(measure("connect", ["Halfweg"], frozenset({3}), index, ["Halfweg"]), 1)
        self.assertEqual(measure("connect", amsterdam, frozenset(), index, haarlem), 0)

    def test_property_labels(self):
        self.assertEqual(property_labels({"museum": True, "type": "metro", "floors": 3, "closed": False,
                                          "note": "", "tags": ["a"], "none": None}),
                         {"museum", "type: metro", "floors: 3"})
        self.assertEqual(property_labels(None), set())

    def test_route_points(self):
        self.assertEqual(route_points(frozenset({1, 4, 6}), self.INDEX), 3)

    def test_links_to_other_maps_or_itself_are_left_out(self):
        index = MapIndex.of([row(1, neighbours=[1, 99]), {**row(2), "neighbours": ["3"]}])
        self.assertEqual(index.neighbours, {1: frozenset(), 2: frozenset()})


class GoalTestBase(GameTestBase):
    def setUp(self):
        super().setUp()
        self.desk = User.objects.create_user("desk", password="pw-desk-123")
        self.game.helpdesk.add(self.desk)
        self.game.claim_capacity = None
        self.game.save()
        zone = Zone.objects.create(map=self.map, name="Z2", big_zone="B", geometry={}, properties={})
        self.next_point = RoutePoint.objects.create(
            map=self.map, zone=zone, name="North", lines=[{"id": 1, "name": "1"}, {"id": 2, "name": "2"}],
            neighbours=[{"id": self.point.id, "name": "Central"}], latitude=52.1, longitude=4.3, properties={},
        )
        self.cluster = Goal.objects.create(game=self.game, measure="largest_cluster", multiplier=3)
        self.zones = Goal.objects.create(game=self.game, measure="zones", multiplier=1)

    def claim(self, team, point, amount=0):
        Claim.objects.create(game=self.game, team=team, route_point=point, amount=amount)


class StandingsTests(GoalTestBase):
    def test_every_team_stands_on_every_goal(self):
        self.claim(self.red, self.point)
        self.claim(self.red, self.next_point)
        self.claim(self.blue, self.point)
        cluster, zone_count = standings(self.game)
        self.assertEqual(cluster["teams"], {self.red.id: {"value": 2, "points": 6},
                                            self.blue.id: {"value": 1, "points": 3}})
        self.assertEqual(zone_count["teams"][self.red.id], {"value": 2, "points": 2})
        self.assertEqual(cluster["name"], "")

    def test_only_the_highest_claim_counts_in_winner_takes_all(self):
        self.game.claim_mode = Game.ClaimMode.WINNER_TAKES_ALL
        self.game.save()
        self.claim(self.red, self.point, 2)
        self.claim(self.blue, self.point, 3)
        self.assertEqual(standings(self.game)[0]["teams"][self.red.id]["value"], 0)

    def test_the_state_and_the_standings_call_give_them_to_players(self):
        self.claim(self.blue, self.point)
        self.client.force_login(self.alice)
        state = self.client.get(game_url(self, "game.state")).json()
        self.assertTrue(state["goals_enabled"])
        self.assertEqual(state["goals"][0]["teams"][str(self.blue.id)]["points"], 3)
        goals = self.client.get(game_url(self, "goals.standings")).json()["goals"]
        self.assertEqual(goals, state["goals"])

    def test_switched_off_they_show_nowhere(self):
        set_feature_settings(self.game, GoalSettings, enabled=False)
        self.client.force_login(self.alice)
        self.assertNotIn("goals", self.client.get(game_url(self, "game.state")).json())
        self.assertEqual(self.client.get(game_url(self, "goals.standings")).json(), {"goals": []})


class ScoringTests(GoalTestBase):
    def points(self, team):
        return sum(ScoreEntry.objects.filter(team=team).values_list("points", flat=True))

    def test_the_points_follow_the_map_up_and_down(self):
        self.claim(self.red, self.point)
        self.claim(self.red, self.next_point)
        action = track_goals(self.game)
        self.assertEqual(action.event_type, TRACK_EVENT)
        self.assertEqual(action.event_content["goals"], [self.cluster.id, self.zones.id])
        self.assertEqual(self.points(self.red), 6 + 2)
        # Nothing changed: nothing written.
        self.assertIsNone(track_goals(self.game))
        Claim.objects.filter(team=self.red, route_point=self.next_point).delete()
        track_goals(self.game)
        self.assertEqual(self.points(self.red), 3 + 1)
        self.assertEqual(list(ScoreEntry.objects.order_by("id").values_list("points", flat=True)), [6, 2, -3, -1])

    def test_a_claim_and_an_unclaim_update_the_score(self):
        self.client.force_login(self.desk)
        url = game_url(self, "game.claim_route_point", self.point.id, role="helpdesk")
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(url, {"team": self.blue.id})
        self.assertEqual(self.points(self.blue), 3 + 1)
        unclaim = game_url(self, "game.unclaim_route_point", self.point.id, role="helpdesk")
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(unclaim, {"team": self.blue.id})
        self.assertEqual(self.points(self.blue), 0)

    def test_switched_off_the_points_stay_as_they_are(self):
        self.claim(self.red, self.point)
        track_goals(self.game)
        set_feature_settings(self.game, GoalSettings, enabled=False)
        self.client.force_login(self.desk)
        unclaim = game_url(self, "game.unclaim_route_point", self.point.id, role="helpdesk")
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(unclaim, {"team": self.red.id})
        self.assertEqual(self.points(self.red), 3 + 1)

    def test_a_reset_starts_the_tally_over(self):
        self.game.simulated = True
        self.game.save()
        self.claim(self.red, self.point)
        track_goals(self.game)
        reset_game(self.game)
        self.assertFalse(GoalTally.objects.exists())
        self.assertFalse(GameAction.objects.filter(event_type=TRACK_EVENT).exists())
        self.claim(self.red, self.point)
        track_goals(self.game)
        self.assertEqual(self.points(self.red), 3 + 1)

    def test_a_copy_takes_the_goals_without_their_points(self):
        Goal.objects.filter(measure="zones").update(name="Spread out")
        self.claim(self.red, self.point)
        track_goals(self.game)
        copy = copy_game(self.game, name="Copy")
        self.assertEqual(list(Goal.objects.filter(game=copy).values_list("name", "measure", "multiplier")),
                         [("", "largest_cluster", 3), ("Spread out", "zones", 1)])
        self.assertFalse(GoalTally.objects.filter(goal__game=copy).exists())
        self.assertFalse(Goal.objects.filter(game=copy_game(self.game, name="Bare", goals=False)).exists())


class GoalSetupTests(SetupTestCase):
    def test_the_form_describes_each_measure_and_shows_its_fields(self):
        page = self.client.get(reverse("goals.setup.goal_create", args=[self.game.id]))
        self.assertContains(page, escape(SPECS["snake"].description))
        self.assertContains(page, 'data-specs="connect" hidden>')
        # No measure of a goal takes a number.
        self.assertNotContains(page, 'name="count"')

    def test_add_edit_and_delete_a_goal(self):
        self.assertContains(self.client.get(self.edit_url()), reverse("goals.setup.goal_create", args=[self.game.id]))
        self.client.post(reverse("goals.setup.goal_create", args=[self.game.id]),
                         {"name": "Hubs", "measure": "interchanges", "multiplier": "2"})
        goal = Goal.objects.get(game=self.game)
        self.assertEqual((goal.name, goal.measure, goal.multiplier), ("Hubs", "interchanges", 2))
        self.assertContains(self.client.get(self.edit_url()), "Hubs")
        self.client.post(reverse("goals.setup.goal_edit", args=[self.game.id, goal.id]),
                         {"measure": "zones", "multiplier": "4"})
        goal.refresh_from_db()
        self.assertEqual((goal.name, goal.measure, goal.multiplier), ("", "zones", 4))
        self.client.post(reverse("goals.setup.goal_delete", args=[self.game.id, goal.id]))
        self.assertFalse(Goal.objects.exists())

    def test_a_goal_counts_the_route_points_picked(self):
        zone = Zone.objects.create(map=self.map, name="Z", big_zone="B", geometry={}, properties={})
        for name, properties in (("Central", {"museum": True}), ("Zoo", {})):
            RoutePoint.objects.create(map=self.map, zone=zone, name=name, lines=[], neighbours=[],
                                      latitude=52.0, longitude=4.3, properties=properties)
        url = reverse("goals.setup.goal_create", args=[self.game.id])
        page = self.client.get(url)
        self.assertContains(page, "data-tag-select")
        self.assertContains(page, '<option value="museum">museum</option>', html=True)
        response = self.client.post(url, {"measure": "stops", "multiplier": "1"})
        self.assertContains(response, "Pick at least one.")
        self.client.post(url, {"measure": "stops", "stops": [place_choice(self.game, "Zoo"), place_choice(self.game, "Central")],
                               "properties": ["museum"], "multiplier": "1"})
        goal = Goal.objects.get(game=self.game)
        # Only the kind the measure asks for is kept, by key.
        self.assertEqual(sorted(goal.targets), sorted(place_keys(self.game, "Central", "Zoo")))
        self.client.post(reverse("goals.setup.goal_edit", args=[self.game.id, goal.id]),
                         {"measure": "zones", "stops": [place_choice(self.game, "Zoo")], "multiplier": "1"})
        goal.refresh_from_db()
        self.assertEqual((goal.measure, goal.targets), ("zones", []))

    def test_route_points_can_be_picked_on_the_map(self):
        page = self.client.get(reverse("goals.setup.goal_create", args=[self.game.id]))
        map_url = reverse("map.version_data", args=[self.map.id, 1])  # the game's version
        # The route point fields and every list's select, but not the zones or lines.
        for name in ("stops", "connect_from", "connect_to", "lists-0-stops", "lists-__index__-stops"):
            self.assertRegex(page.content.decode(), rf'<select name="{name}"[^>]*data-route-point-map="{map_url}"')
        self.assertNotRegex(page.content.decode(), r'<select name="zones"[^>]*data-route-point-map')
        self.assertContains(page, "js/route-point-map.js")

    def test_a_goal_on_big_zones_offers_the_big_zones_of_the_map(self):
        for name, big_zone in (("Harbour", "North"), ("Dunes", "North"), ("Old town", "South")):
            zone = Zone.objects.create(map=self.map, name=name, big_zone=big_zone, geometry={}, properties={})
            RoutePoint.objects.create(map=self.map, zone=zone, name=name, lines=[], neighbours=[],
                                      latitude=52.0, longitude=4.3, properties={})
        url = reverse("goals.setup.goal_create", args=[self.game.id])
        page = self.client.get(url)
        self.assertContains(page, '<option value="North">North</option>', html=True, count=1)
        harbour = place_choice(self.game, "Harbour", "zone")
        self.assertContains(page, f'<option value="{harbour}">Harbour</option>', html=True)
        self.client.post(url, {"measure": "big_zone", "big_zones": ["North"],
                               "zones": [place_choice(self.game, "Old town", "zone")], "multiplier": "1"})
        goal = Goal.objects.get(game=self.game)
        self.assertEqual((goal.measure, goal.targets), ("big_zone", ["North"]))

    def test_a_goal_counts_the_lists_reached(self):
        team = Team.objects.create(game=self.game, name="Red", color="#f00")
        zone = Zone.objects.create(map=self.map, name="Z", big_zone="B", geometry={}, properties={})
        points = {name: RoutePoint.objects.create(map=self.map, zone=zone, name=name, lines=[], neighbours=[],
                                                  latitude=52.0, longitude=4.3, properties={})
                  for name in ("Haarlem", "Overveen", "Leiden", "Delft")}
        url = reverse("goals.setup.goal_create", args=[self.game.id])
        self.assertContains(self.client.post(url, {"measure": "lists", "multiplier": "1"}),
                            "Make at least one list.")
        self.client.post(url, {"measure": "lists", "multiplier": "3",
                               "lists-0-name": "Haarlem", "lists-0-stops": [place_choice(self.game, "Haarlem"), place_choice(self.game, "Overveen")],
                               "lists-1-name": "Leiden", "lists-1-stops": [place_choice(self.game, "Leiden")],
                               "lists-2-name": "Delft", "lists-2-stops": [place_choice(self.game, "Delft")]})
        goal = Goal.objects.get(game=self.game)
        self.assertEqual([entry["name"] for entry in goal.lists], ["Haarlem", "Leiden", "Delft"])
        self.assertContains(self.client.get(self.edit_url()), "Haarlem, Leiden, Delft")
        for name in ("Haarlem", "Overveen", "Delft"):
            Claim.objects.create(game=self.game, team=team, route_point=points[name])
        # Two stations in Haarlem reach one town: two towns, three points each.
        (row,) = standings(self.game)
        self.assertEqual((row["lists"], row["teams"][team.id]), (goal.lists, {"value": 2, "points": 6}))
        # The page gets the lists' stations by name: that is how it finds them on the map (highlight.js).
        (row,) = standings(self.game, for_page=True)
        self.assertEqual(row["lists"], [{"name": "Haarlem", "stops": ["Haarlem", "Overveen"]},
                                        {"name": "Leiden", "stops": ["Leiden"]}, {"name": "Delft", "stops": ["Delft"]}])

    def test_a_connection_goal_picks_both_ends(self):
        zone = Zone.objects.create(map=self.map, name="Z", big_zone="B", geometry={}, properties={})
        for name in ("Amsterdam C", "Haarlem"):
            RoutePoint.objects.create(map=self.map, zone=zone, name=name, lines=[], neighbours=[],
                                      latitude=52.0, longitude=4.3, properties={})
        url = reverse("goals.setup.goal_create", args=[self.game.id])
        amsterdam, haarlem = place_choice(self.game, "Amsterdam C"), place_choice(self.game, "Haarlem")
        response = self.client.post(url, {"measure": "connect", "connect_from": [amsterdam],
                                           "multiplier": "10"})
        self.assertContains(response, "Pick at least one.")
        self.assertFalse(Goal.objects.exists())
        self.client.post(url, {"measure": "connect", "connect_from": [amsterdam], "connect_to": [haarlem],
                               "stops": [haarlem], "multiplier": "10"})
        goal = Goal.objects.get(game=self.game)
        self.assertEqual((goal.targets, goal.destinations), ([amsterdam], [haarlem]))
        self.assertContains(self.client.get(self.edit_url()), "Amsterdam C → Haarlem")
        # The map page knows the ends by name (highlight.js, map-tools.js goalTitle).
        state = self.client.get(game_url(self, "game.state")).json()
        self.assertEqual((state["goals"][0]["targets"], state["goals"][0]["destinations"]), (["Amsterdam C"], ["Haarlem"]))
        self.client.post(reverse("goals.setup.goal_edit", args=[self.game.id, goal.id]),
                         {"measure": "stops", "stops": [haarlem], "connect_to": [haarlem],
                          "multiplier": "1"})
        goal.refresh_from_db()
        self.assertEqual((goal.targets, goal.destinations), ([haarlem], []))

    def test_a_goal_counts_when_saved_and_stays_once_it_gave_points(self):
        team = Team.objects.create(game=self.game, name="Red", color="#f00")
        zone = Zone.objects.create(map=self.map, name="Z", big_zone="B", geometry={}, properties={})
        point = RoutePoint.objects.create(map=self.map, zone=zone, name="Central", lines=[], neighbours=[],
                                          latitude=52.0, longitude=4.3, properties={})
        Claim.objects.create(game=self.game, team=team, route_point=point)
        self.client.post(reverse("goals.setup.goal_create", args=[self.game.id]),
                         {"measure": "route_points", "multiplier": "2"})
        goal = Goal.objects.get(game=self.game)
        self.assertEqual(list(ScoreEntry.objects.values_list("team", "points")), [(team.id, 2)])
        # Its points are in the score: it may change, and the score follows, but it stays.
        self.client.post(reverse("goals.setup.goal_edit", args=[self.game.id, goal.id]),
                         {"measure": "route_points", "multiplier": "5"})
        goal.refresh_from_db()
        self.assertEqual(goal.multiplier, 5)
        self.assertEqual(sum(ScoreEntry.objects.values_list("points", flat=True)), 5)
        self.client.post(reverse("goals.setup.goal_delete", args=[self.game.id, goal.id]))
        self.assertTrue(Goal.objects.filter(id=goal.id).exists())

    def test_a_multiplier_is_at_least_one(self):
        response = self.client.post(reverse("goals.setup.goal_create", args=[self.game.id]),
                                    {"measure": "zones", "multiplier": "0"})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Goal.objects.exists())

    def test_others_may_not_set_goals_up(self):
        self.client.force_login(self.player)
        self.assertEqual(self.client.get(reverse("goals.setup.goal_create", args=[self.game.id])).status_code, 403)
