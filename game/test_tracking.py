import math
from datetime import UTC, datetime, timedelta
from unittest import TestCase

from game.tracking import (
    Bounds,
    Estimate,
    Fix,
    Marker,
    distance_m,
    is_poor_while_good_is_recent,
    nearest_marker,
    plausible,
    smooth,
    team_position,
)

NOW = datetime(2026, 11, 19, 12, 0, tzinfo=UTC)
# Den Haag Centraal; 0.001° latitude is about 111 m, 0.001° longitude here about 68 m.
LAT, LON = 52.0800, 4.3250


def fix(lat=LAT, lon=LON, accuracy=10, seconds_ago=0):
    return Fix(lat, lon, accuracy, NOW - timedelta(seconds=seconds_ago))


class DistanceTests(TestCase):
    def test_distance(self):
        self.assertAlmostEqual(distance_m(LAT, LON, LAT + 0.001, LON), 111, delta=1)
        self.assertAlmostEqual(distance_m(LAT, LON, LAT, LON + 0.001), 68.5, delta=1)

    def test_bounds(self):
        bounds = Bounds.around([(52.0, 4.2), (52.1, 4.4)])
        self.assertEqual(bounds.distance_m(52.05, 4.3), 0)
        self.assertAlmostEqual(bounds.distance_m(52.2, 4.3), 11_120, delta=50)
        self.assertIsNone(Bounds.around([]))


class PlausibleTests(TestCase):
    def assertDropped(self, result, reason):
        self.assertEqual(result, (False, reason))

    def test_first_fix_is_accepted(self):
        self.assertEqual(plausible(fix(), None, NOW), (True, ""))

    def test_inaccurate_old_and_far_fixes_are_dropped(self):
        self.assertDropped(plausible(fix(accuracy=600), None, NOW), "inaccurate")
        self.assertDropped(plausible(fix(seconds_ago=11 * 60), None, NOW), "too old")
        bounds = Bounds.around([(LAT, LON)])
        self.assertDropped(plausible(fix(lat=LAT + 0.5), None, NOW, bounds), "far from the map")
        self.assertTrue(plausible(fix(lat=LAT + 0.1), None, NOW, bounds)[0])

    def test_fixes_that_are_no_place_on_earth_are_dropped(self):
        nan, inf = float("nan"), float("inf")
        for bad in (fix(lat=nan), fix(lon=inf), fix(lat=91), fix(lon=-181), fix(accuracy=nan), fix(accuracy=-1)):
            with self.subTest(fix=bad):
                # NaN would pass every other check, also against a previous fix.
                self.assertDropped(plausible(bad, fix(seconds_ago=60), NOW), "invalid")

    def test_fixes_without_accuracy_are_accepted(self):
        self.assertTrue(plausible(fix(accuracy=None), None, NOW)[0])

    def test_out_of_order_fix_is_dropped(self):
        self.assertDropped(plausible(fix(seconds_ago=30), fix(seconds_ago=10), NOW), "out of order")
        # Ordering is by the last fix taken, even when the smoothed position is older.
        self.assertDropped(plausible(fix(seconds_ago=30), fix(seconds_ago=60), NOW,
                                     last_at=NOW - timedelta(seconds=10)), "out of order")

    def test_train_speed_is_fine_but_jumps_are_not(self):
        previous = fix(seconds_ago=60)
        # 3 km in a minute: 180 km/h.
        self.assertTrue(plausible(fix(lat=LAT + 0.027), previous, NOW)[0])
        # 10 km in a minute: 600 km/h.
        self.assertDropped(plausible(fix(lat=LAT + 0.09), previous, NOW), "impossible speed")

    def test_moves_within_gps_error_are_not_speed_checked(self):
        previous = fix(accuracy=100, seconds_ago=1)
        self.assertTrue(plausible(fix(lat=LAT + 0.003, accuracy=100), previous, NOW)[0])
        self.assertDropped(plausible(fix(lat=LAT + 0.01), fix(), NOW), "impossible speed")


def offset(north_m=0.0, east_m=0.0):
    """The point `north_m` and `east_m` metres from Den Haag Centraal."""
    return LAT + north_m / 111_195, LON + east_m / (111_195 * math.cos(math.radians(LAT)))


def track(points, estimate=None):
    """Smooth (seconds_ago, north_m, east_m, accuracy) fixes in order; returns every estimate."""
    estimates = []
    for seconds_ago, north_m, east_m, accuracy in points:
        lat, lon = offset(north_m, east_m)
        estimate = smooth(estimate, fix(lat, lon, accuracy, seconds_ago))
        estimates.append(estimate)
    return estimates


def off_by(estimate, north_m=0.0, east_m=0.0):
    return distance_m(*offset(north_m, east_m), estimate.latitude, estimate.longitude)


class SmoothTests(TestCase):
    def moved(self, estimate):
        return distance_m(LAT, LON, estimate.latitude, estimate.longitude)

    def standing(self, until_seconds_ago=0, accuracy=10):
        """A minute of GPS fixes every 5 s while standing still, with a little noise."""
        noise = [(3, -2), (-4, 1), (2, 4), (-1, -3)]
        points = [
            (until_seconds_ago + 60 - 5 * i, *noise[i % 4], accuracy) for i in range(13)
        ]
        return track(points)[-1]

    def test_first_fix_is_the_estimate(self):
        estimate = smooth(None, fix(accuracy=12))
        self.assertEqual((estimate.latitude, estimate.accuracy_m), (LAT, 12))

    def test_a_poor_fix_right_after_good_ones_barely_moves_it(self):
        # The station case: GPS on the platform, then Wi-Fi 330 m away.
        good = self.standing(until_seconds_ago=15)
        wifi = smooth(good, fix(lat=LAT - 0.0025, lon=LON + 0.003, accuracy=60))
        self.assertLess(self.moved(wifi), 40)

    def test_a_precise_fix_after_a_while_moves_it_almost_all_the_way(self):
        start = smooth(None, fix(accuracy=10, seconds_ago=120))
        moved = smooth(start, fix(lat=LAT + 0.005, accuracy=10))  # 556 m further
        self.assertGreater(self.moved(moved), 0.9 * 556)

    def test_age_counts(self):
        # The same vague fix moves an older estimate further.
        far = dict(lat=LAT + 0.0005, accuracy=60)
        fresh = smooth(self.standing(until_seconds_ago=5), fix(**far))
        older = smooth(self.standing(until_seconds_ago=60), fix(**far))
        self.assertLess(self.moved(fresh), self.moved(older))
        # After STALE_AFTER the old estimate is dropped altogether.
        stale = smooth(smooth(None, fix(accuracy=10, seconds_ago=400)), fix(lat=LAT + 0.003, accuracy=60))
        self.assertAlmostEqual(self.moved(stale), 333, delta=2)

    def test_accuracy_counts(self):
        start = self.standing(until_seconds_ago=10)
        precise = smooth(start, fix(lat=LAT + 0.0005, accuracy=10))
        vague = smooth(start, fix(lat=LAT + 0.0005, accuracy=80))
        self.assertGreater(self.moved(precise), 2 * self.moved(vague))

    def test_poor_fixes_are_skipped_while_a_good_one_is_recent(self):
        good = Estimate(LAT, LON, 10 ** 2, NOW - timedelta(seconds=30))
        self.assertTrue(is_poor_while_good_is_recent(fix(accuracy=200), good))
        self.assertFalse(is_poor_while_good_is_recent(fix(accuracy=40), good))
        self.assertFalse(is_poor_while_good_is_recent(fix(accuracy=200), None))
        old = Estimate(LAT, LON, 10 ** 2, NOW - timedelta(minutes=3))
        self.assertFalse(is_poor_while_good_is_recent(fix(accuracy=200), old))

    def test_state_round_trips(self):
        estimate = smooth(self.standing(until_seconds_ago=5), fix(lat=LAT + 0.003))  # held back
        self.assertIsNotNone(estimate.pending)
        copy = Estimate.from_state(estimate.latitude, estimate.longitude, estimate.variance, estimate.at,
                                   estimate.state())
        self.assertEqual(copy, estimate)
        self.assertEqual(Estimate.from_state(LAT, LON, 100, NOW, None), Estimate(LAT, LON, 100, NOW))


class FollowingTests(TestCase):
    """Players on foot, on trains and in tunnels, with phones that bounce."""

    def test_a_walker_turning_at_will_is_followed_closely(self):
        # 1.5 m/s, turning or stopping every 20 s, fixes every 5 s.
        legs = [(1, 0), (0, 1), (0, 0), (-1, 0), (0, -1), (1, 0)]
        points, truth, north, east = [], [], 0.0, 0.0
        for i in range(36):
            step_n, step_e = legs[i // 4 % len(legs)]
            north, east = north + 7.5 * step_n, east + 7.5 * step_e
            points.append((180 - 5 * i, north + (-1) ** i * 6, east, 10))
            truth.append((north, east))
        worst = max(off_by(e, *t) for e, t in zip(track(points), truth))
        self.assertLess(worst, 30)

    def test_a_runner_turning_back_is_not_held_back(self):
        points = [(120 - 5 * i, 20 * (i if i <= 12 else 24 - i), 0, 10) for i in range(24)]
        estimates = track(points)
        self.assertTrue(all(e.pending is None for e in estimates))
        self.assertLess(off_by(estimates[-1], 20 * 1), 30)

    def test_a_train_is_followed_without_lag(self):
        # 20 m/s (72 km/h), a fix every 5 s.
        points = [(120 - 5 * i, 100 * i, 0, 10) for i in range(25)]
        estimates = track(points)
        self.assertLess(max(off_by(e, 100 * i) for i, e in enumerate(estimates) if i >= 4), 20)

    def test_a_train_coming_out_of_a_tunnel_is_found_at_once(self):
        moving = track([(300 - 5 * i, 100 * i, 0, 10) for i in range(13)])[-1]  # until 240 s ago
        # Two minutes without a fix, then 2.4 km further on.
        out = smooth(moving, fix(*offset(100 * 12 + 2400), accuracy=15, seconds_ago=120))
        self.assertIsNone(out.pending)
        self.assertLess(off_by(out, 100 * 12 + 2400), 30)

    def test_a_single_bounce_is_held_back_and_raises_the_jitter(self):
        steady = SmoothTests.standing(None, until_seconds_ago=10)
        bounce = smooth(steady, fix(*offset(300), accuracy=15, seconds_ago=5))
        self.assertIsNotNone(bounce.pending)
        self.assertEqual((bounce.latitude, bounce.longitude), (steady.latitude, steady.longitude))
        back = smooth(bounce, fix())
        self.assertIsNone(back.pending)
        self.assertLess(off_by(back), 10)
        self.assertGreater(back.accuracy_m, 50)  # the bounce made this phone less trusted

    def test_a_phone_that_keeps_bouncing_stays_put(self):
        points = [
            (300 - 5 * i, 300 if i % 4 == 3 else (-1) ** i * 5, 0, 15 if i % 4 == 3 else 10)
            for i in range(60)
        ]
        estimates = track(points)
        self.assertLess(max(off_by(e) for e in estimates), 30)
        self.assertGreater(estimates[-1].accuracy_m, 50)

    def test_wifi_fallback_is_held_back_even_where_a_train_could_be(self):
        # Under a station roof: GPS, Wi-Fi 330 m away, GPS, Wi-Fi, every 15 s.
        # 330 m in 15 s is train speed, but a fix six times vaguer than the
        # GPS we just had, and that far off, is most likely Wi-Fi.
        steady = SmoothTests.standing(None, until_seconds_ago=45)
        estimates = track([(30, -280, 205, 60), (15, 0, 0, 10), (0, -280, 205, 60)], steady)
        self.assertTrue(all(e.pending is not None for e in estimates[::2]))
        self.assertLess(max(off_by(e) for e in estimates), 10)

    def test_vague_fixes_that_agree_are_a_real_move(self):
        # Walking out of GPS reach: Wi-Fi only from then on, but consistently.
        steady = SmoothTests.standing(None, until_seconds_ago=30)
        moved = track([(15, 300, 0, 60), (0, 310, 0, 60)], steady)
        self.assertIsNotNone(moved[0].pending)
        self.assertIsNone(moved[1].pending)
        self.assertLess(off_by(moved[1], 310), 60)

    def test_two_agreeing_fixes_are_a_real_jump(self):
        steady = SmoothTests.standing(None, until_seconds_ago=10)
        first = smooth(steady, fix(*offset(500), seconds_ago=5))
        second = smooth(first, fix(*offset(510)))
        self.assertIsNone(second.pending)
        self.assertLess(off_by(second, 510), 15)

    def test_the_jitter_wears_off(self):
        steady = SmoothTests.standing(None, until_seconds_ago=70)
        bounced = track([(65, 300, 0, 15), (60, 0, 0, 10)], steady)[-1]
        calm = track([(55 - 5 * i, 0, 0, 10) for i in range(12)], bounced)[-1]
        self.assertLess(calm.accuracy_m, bounced.accuracy_m / 3)


class TeamPositionTests(TestCase):
    def test_no_fixes_or_only_stale_ones(self):
        self.assertIsNone(team_position([], NOW))
        self.assertIsNone(team_position([fix(seconds_ago=6 * 60)], NOW))

    def test_single_member(self):
        result = team_position([fix(accuracy=20, seconds_ago=5)], NOW)
        self.assertEqual((result.latitude, result.longitude, result.accuracy_m, result.members), (LAT, LON, 20, 1))

    def test_members_close_together_are_averaged(self):
        result = team_position([fix(), fix(lat=LAT + 0.0002)], NOW)
        self.assertAlmostEqual(result.latitude, LAT + 0.0001)
        self.assertEqual(result.members, 2)
        self.assertAlmostEqual(result.accuracy_m, 10 / 2 ** 0.5)

    def test_precise_and_fresh_fixes_weigh_more(self):
        precise = team_position([fix(accuracy=10), fix(lat=LAT + 0.001, accuracy=100)], NOW)
        self.assertLess(precise.latitude - LAT, 0.0001)
        fresh = team_position([fix(), fix(lat=LAT + 0.001, seconds_ago=60)], NOW)
        self.assertLess(fresh.latitude - LAT, 0.0001)

    def test_a_far_member_pulls_only_a_little(self):
        # Three members together, one 2 km away: the far one hardly counts.
        far = LAT + 0.02
        result = team_position([fix(lat=far), fix(), fix(lat=LAT + 0.0001), fix(lat=LAT - 0.0001)], NOW)
        self.assertEqual(result.members, 3)
        self.assertLess(distance_m(LAT, LON, result.latitude, result.longitude), 15)

    def test_between_two_the_surer_one_leads_not_the_newest(self):
        # A bouncy phone (high accuracy_m from its jitter) reports often; the
        # steady one has been quiet for half a minute but is still sharing.
        steady = Fix(LAT, LON, 10, NOW - timedelta(seconds=30), live=True)
        bouncy = Fix(*offset(300), 120, NOW, live=True)
        result = team_position([steady, bouncy], NOW)
        self.assertLess(distance_m(LAT, LON, result.latitude, result.longitude), 60)
        # The other way round, the team follows the steady phone too.
        steady_new = Fix(*offset(300), 10, NOW, live=True)
        bouncy_old = Fix(LAT, LON, 120, NOW - timedelta(seconds=30), live=True)
        result = team_position([steady_new, bouncy_old], NOW)
        self.assertLess(off_by(result, 300), 60)

    def test_quiet_live_members_count_longer_than_single_locations(self):
        quiet_live = Fix(LAT, LON, 10, NOW - timedelta(minutes=10), live=True)
        self.assertIsNotNone(team_position([quiet_live], NOW))
        single = Fix(LAT, LON, 10, NOW - timedelta(minutes=10))
        self.assertIsNone(team_position([single], NOW))

    def test_a_quiet_member_counts_less_than_a_fresh_one(self):
        quiet = Fix(LAT, LON, 10, NOW - timedelta(minutes=2))
        fresh = Fix(*offset(150), 10, NOW)
        result = team_position([quiet, fresh], NOW)
        self.assertLess(off_by(result, 150), 30)

    def test_team_standing_still_does_not_vanish(self):
        # Two quiet members 1 km apart: the team is where the newer one is, not in between.
        result = team_position([fix(seconds_ago=180), fix(lat=LAT + 0.01, seconds_ago=240)], NOW)
        self.assertEqual((result.latitude, result.at), (LAT, NOW - timedelta(seconds=180)))

    def test_on_a_train_the_freshest_member_leads(self):
        # 20 m/s: a member heard from 20 s ago is 400 m behind the one heard from now.
        result = team_position([Fix(*offset(400), 10, NOW, live=True),
                                Fix(LAT, LON, 10, NOW - timedelta(seconds=20), live=True)], NOW)
        self.assertLess(off_by(result, 400), 30)


class NearestMarkerTests(TestCase):
    def test_nearest_within_radius(self):
        central = Marker("route_point", 1, LAT, LON)
        statue = Marker("bounty", 2, LAT + 0.001, LON)
        marker, distance = nearest_marker(LAT + 0.0008, LON, [central, statue])
        self.assertEqual(marker, statue)
        self.assertAlmostEqual(distance, 22, delta=1)
        self.assertEqual(nearest_marker(LAT + 0.01, LON, [central, statue]), (None, None))
