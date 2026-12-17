import unittest

import matrix_builder as mb

LOC = "http://datex2.eu/schema/3/locationReferencing"
SIT = "http://datex2.eu/schema/3/situation"

SECTIONS_XML = f"""<c xmlns:q1="{LOC}">
<q1:predefinedLocationReference id="A"><q1:gmlLineString><q1:posList>500000 500000 501000 500000</q1:posList></q1:gmlLineString></q1:predefinedLocationReference>
<q1:predefinedLocationReference id="B"><q1:gmlLineString><q1:posList>501000 500000 502000 500000</q1:posList></q1:gmlLineString></q1:predefinedLocationReference>
</c>"""


def conditions_xml(section, tag, value, extra=""):
    return f"""<c xmlns:q1="{SIT}" xmlns:q2="{LOC}"><q1:situationRecord>
<q1:generalPublicComment><q1:commentType>description</q1:commentType></q1:generalPublicComment>
<q1:locationReference><q2:predefinedLocationReference id="{section}"/></q1:locationReference>
{extra}<q1:{tag}>{value}</q1:{tag}></q1:situationRecord></c>"""


def index(section, tag, value):
    return mb.SectionIndex(mb.parse_sections(SECTIONS_XML), mb.parse_conditions(conditions_xml(section, tag, value)))


class FakeProjection(unittest.TestCase):
    """Routes below are given directly in ISN93 metres."""

    def setUp(self):
        self.real = mb.to_isn93
        mb.to_isn93 = lambda x, y: (x, y)

    def tearDown(self):
        mb.to_isn93 = self.real


class AdjustTest(FakeProjection):
    route = [(500000, 500010), (501000, 500010), (502000, 500010)]  # along A then B

    def test_slippery_half_of_route(self):
        seconds, closed = mb.adjust(1000, self.route, index("A", "weatherRelatedRoadConditionType", "slippery"))
        self.assertFalse(closed)
        self.assertAlmostEqual(seconds, 1125, delta=5)  # half the route at 1.25

    def test_route_elsewhere_is_unchanged(self):
        far = [(500000, 500500), (502000, 500500)]
        self.assertEqual(mb.adjust(1000, far, index("A", "weatherRelatedRoadConditionType", "snow")), (1000, False))

    def test_closed_section(self):
        result = mb.adjust(1000, self.route, index("B", "roadOrCarriagewayOrLaneManagementType", "roadClosed"))
        self.assertEqual(result, (mb.CLOSED_DURATION, True))

    def test_crossing_a_closed_road_is_not_closed(self):
        crossing = [(501500, 499000), (501500, 501000)]
        result = mb.adjust(1000, crossing, index("B", "roadOrCarriagewayOrLaneManagementType", "roadClosed"))
        self.assertEqual(result, (1000, False))

    def test_passing_junctions_of_two_closed_roads_is_not_closed(self):
        # Two closed side roads, each touching the route for about 60 m.
        sections = {"C": [[(500500, 500010), (500500, 501000)]], "D": [[(501500, 500010), (501500, 501000)]]}
        closed = mb.SectionIndex(sections, {"C": {"roadClosed"}, "D": {"roadClosed"}})
        self.assertEqual(mb.adjust(1000, self.route, closed), (1000, False))

    def test_normal_conditions_are_ignored(self):
        self.assertEqual(mb.parse_conditions(conditions_xml("A", "drivingConditionType", "unknown")), {})

    def test_not_serviced_is_not_closed(self):
        xml = conditions_xml("A", "roadOrCarriagewayOrLaneManagementType", "closedPermanentlyForTheWinter")
        self.assertEqual(mb.parse_conditions(xml), {})

    def test_axle_weight_limit_is_not_closed(self):
        limit = "<q1:forVehiclesWithCharacteristicsOf/>"
        xml = conditions_xml("A", "roadOrCarriagewayOrLaneManagementType", "roadClosed", limit)
        self.assertEqual(mb.parse_conditions(xml), {})


class ProjectionTest(unittest.TestCase):
    def test_matches_vegagerdin_geometry(self):
        # First point of section 907220037: OpenLR lat/lon and GML ISN93 coordinates.
        x, y = mb.to_isn93(65.32581, -20.187067)
        self.assertLess(abs(x - 444689.44), 5)
        self.assertLess(abs(y - 536844.39), 5)


class BuildTest(FakeProjection):
    def test_problem_gets_indices_and_matrices(self):
        problem = {
            "vehicles": [{"id": 1, "start": [1, 1], "end": [1, 1]}],
            "jobs": [{"id": 1, "location": [2, 2]}],
            "shipments": [{"pickup": {"location": [2, 2]}, "delivery": {"location": [3, 3]}}],
        }
        route = lambda a, b: (60 * abs(a[0] - b[0]), 1000, [])
        closed = mb.build(problem, route=route, index=mb.SectionIndex({}, {}))
        self.assertEqual(closed, [])
        self.assertEqual(problem["jobs"][0]["location_index"], 0)
        self.assertEqual(problem["shipments"][0]["pickup"]["location_index"], 0)
        self.assertEqual(problem["shipments"][0]["delivery"]["location_index"], 1)
        self.assertEqual(problem["vehicles"][0]["start_index"], 2)
        self.assertEqual(problem["vehicles"][0]["end_index"], 2)
        self.assertEqual(problem["matrices"]["car"]["durations"], [[0, 60, 60], [60, 0, 120], [60, 120, 0]])

    def test_pair_without_route_is_closed(self):
        problem = {"jobs": [{"id": 1, "location": [1, 1]}, {"id": 2, "location": [2, 2]}]}
        route = lambda a, b: None if b == [2, 2] else (60, 1000, [])
        self.assertEqual(mb.build(problem, route=route, index=mb.SectionIndex({}, {})), [(0, 1)])
        self.assertEqual(problem["matrices"]["car"]["durations"], [[0, mb.CLOSED_DURATION], [60, 0]])


if __name__ == "__main__":
    unittest.main()
