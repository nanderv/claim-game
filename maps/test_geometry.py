"""Which zone a point is in (maps/geometry.py)."""
from types import SimpleNamespace

from django.test import SimpleTestCase

from maps.geometry import big_zone_at, contains


def square(west, south, east, north):
    return [[west, south], [east, south], [east, north], [west, north], [west, south]]


class ContainsTests(SimpleTestCase):
    polygon = {"type": "Polygon", "coordinates": [square(4.0, 52.0, 5.0, 53.0), square(4.4, 52.4, 4.6, 52.6)]}

    def test_polygon_with_a_hole(self):
        self.assertTrue(contains(self.polygon, 52.2, 4.2))
        self.assertFalse(contains(self.polygon, 52.5, 4.5))  # in the hole
        self.assertFalse(contains(self.polygon, 53.5, 4.5))
        self.assertFalse(contains(self.polygon, 52.5, 5.5))  # latitude and longitude not swapped

    def test_multipolygon_and_wrappers(self):
        multi = {"type": "MultiPolygon", "coordinates": [[square(0, 0, 1, 1)], [square(4, 52, 5, 53)]]}
        self.assertTrue(contains(multi, 52.5, 4.5))
        self.assertTrue(contains({"type": "Feature", "geometry": multi}, 0.5, 0.5))
        self.assertTrue(contains({"type": "FeatureCollection", "features": [{"type": "Feature", "geometry": multi}]},
                                 0.5, 0.5))
        self.assertTrue(contains({"type": "GeometryCollection", "geometries": [self.polygon]}, 52.2, 4.2))

    def test_anything_else_contains_nothing(self):
        for geometry in ({}, None, {"type": "Point", "coordinates": [4.5, 52.5]}, {"type": "Polygon"},
                         {"type": "Polygon", "coordinates": []}, {"type": "Polygon", "coordinates": [[[1]]]}):
            self.assertFalse(contains(geometry, 52.5, 4.5))

    def test_big_zone_at(self):
        zones = [SimpleNamespace(big_zone="", geometry=self.polygon),
                 SimpleNamespace(big_zone="Centrum", geometry=self.polygon)]
        self.assertEqual(big_zone_at(zones, 52.2, 4.2), "Centrum")
        self.assertEqual(big_zone_at(zones, 60, 4.2), "")
