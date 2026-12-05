import unittest

from service.domain import detour_network
from tests.business_support import DeskCase


def segment(source, path, start, end, meters):
    return {"source": source, "details": {"kind": "segment", "segment": path, "start": start, "end": end,
                                           "width": 95, "grade": 6, "meters": meters, "surface": "paved"}}


class DetourRules(unittest.TestCase):
    def test_wheelchair_rejects_loose_surface(self):
        self.assertFalse(detour_network.traversable({"width": 100, "grade": 1, "surface": "loose"}, "wheelchair"))

    def test_conflicting_geometry_is_not_traversable(self):
        first = segment("r1", "k", "a", "b", 600)
        second = segment("r2", "k", "a", "c", 600)
        graph, _ = detour_network.network([first, second], "walker")
        self.assertEqual(graph, {})

    def test_dijkstra_uses_multisegment_route_when_cheaper(self):
        rows = [segment("r1", "k", "a", "b", 600), segment("r2", "m", "b", "c", 200),
                segment("r3", "long", "c", "a", 1200)]
        graph, _ = detour_network.network(rows, "wheelchair")
        length, route = detour_network.shortest(graph, "c", "a", 1000)
        self.assertEqual(length, 800)
        self.assertEqual([step["source"] for step in route], ["r2", "r1"])

    def test_distance_cap_uses_inclusive_boundary(self):
        graph, _ = detour_network.network([segment("r1", "k", "a", "b", 600)], "walker")
        self.assertEqual(detour_network.shortest(graph, "a", "b", 599), (None, []))
        self.assertEqual(detour_network.shortest(graph, "a", "b", 600)[0], 600)

    def test_closure_blocks_route_with_citation(self):
        close = {"source": "hold-a", "details": {"kind": "closure", "segment": "k", "reason": "flood"}}
        rows = [segment("r1", "k", "a", "b", 600), close]
        cited, report = detour_network.evaluate(rows, {"start": "a", "end": "b", "profile": "walker", "maximum": 800})
        self.assertEqual(cited, [close])
        self.assertEqual((report["meters"], report["interrupted"]), (None, ["k"]))

    def test_same_start_and_end_rejected(self):
        with self.assertRaises(ValueError):
            detour_network.parse_query({"start": "a", "end": "a", "profile": "walker"})


class RestrictedClosure(DeskCase):
    def test_private_closure_excludes_route_without_revealing_the_closure(self):
        self.seed()
        restriction = self.case["source"] | {
            "source": "work-order-restricted", "audience": "commercial",
            "details": {"kind": "closure", "segment": "shore", "reason": "repair"},
        }
        self.call("publish-source", restriction)
        answer = self.build()
        self.assertEqual(answer["report"]["status"], "unverified")
        self.assertEqual(answer["report"]["interrupted"], [])
        self.assertEqual(answer["citations"], [])
        self.call("withdraw-source", restriction)
        self.assertStatus(410, "read-answer", self.answer)
