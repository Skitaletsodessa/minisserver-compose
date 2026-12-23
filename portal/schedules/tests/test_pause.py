"""Task 40 (2026-12-23): a whole schedule can be paused - off until switched on, or for 1/3/5/7 days. Stored as the last paused date, expanded into skip dates."""
import datetime as dt
import os
import unittest

from sched import model
from tests.helpers import Env

TZ = model.TZ


class PauseModel(unittest.TestCase):
    RULES = [{"id": "r1", "days": [1, 2, 3, 4, 5, 6, 7], "start": "07:00", "end": "20:00"}]

    def at(self, d, h, m=0):
        return dt.datetime(2026, 12, d, h, m, tzinfo=TZ)

    def test_n_days_count_from_today_while_an_edge_is_ahead_else_from_tomorrow(self):
        self.assertEqual(model.pause_last_date("plug", self.RULES, self.at(23, 6, 0), 1), "2026-12-23")     # 07:00 on-edge still ahead
        self.assertEqual(model.pause_last_date("plug", self.RULES, self.at(23, 6, 0), 3), "2026-12-25")
        self.assertEqual(model.pause_last_date("plug", self.RULES, self.at(23, 13, 0), 1), "2026-12-24")    # nothing left today: tomorrow is day 1
        self.assertEqual(model.pause_last_date("plug", self.RULES, self.at(23, 13, 0), 7), "2026-12-30")
        self.assertEqual(model.pause_last_date("plug", self.RULES, self.at(23, 13, 0), model.PAUSE_OFF), model.PAUSE_FOREVER)

    def test_skip_dates_expand_a_pause(self):
        today = dt.date(2026, 12, 23)
        s = model.skip_dates([{"kind": "pause", "date": "2026-12-25"}], today)
        self.assertEqual(s, {"2026-12-23", "2026-12-24", "2026-12-25"})
        f = model.skip_dates([{"kind": "pause", "date": model.PAUSE_FOREVER}], today)
        self.assertEqual(len(f), model.PAUSE_FOREVER_SPAN + 1)
        self.assertEqual(model.skip_dates([{"kind": "skip_date", "date": "2027-01-02"}], today), {"2027-01-02"})

    def test_validation(self):
        ok = lambda days: model.validate_exception({}, {"kind": "pause", "days": days}, dt.date(2026, 12, 23))[1]
        for d in (1, 3, 5, 7, "off"):
            self.assertFalse(ok(d), d)
        for d in (0, 2, 8, "x", None, True, "7"):
            self.assertTrue(ok(d), d)


class PauseApi(unittest.TestCase):
    def setUp(self):
        self.e = Env()

    def pause(self, eid, days, role="admin"):
        return self.e.req("POST", "/v1/exceptions", role=role, json={"entity_id": eid, "kind": "pause", "days": days})

    def test_pause_off_then_replace_then_resume_and_it_is_rendered_as_skipped_dates(self):
        r = self.pause("plant_rack1", "off")
        self.assertEqual(r.status_code, 201, r.text)
        ex = [x for x in self.e.req("GET", "/v1/exceptions?entity=plant_rack1").json()["exceptions"] if x["kind"] == "pause"]
        self.assertEqual([x["date"] for x in ex], [model.PAUSE_FOREVER])
        snap = next(x for x in self.e.store.snapshot()["entities"] if x["id"] == "plant_rack1")
        self.assertGreaterEqual(len(snap["skip_dates"]), 365)
        self.assertEqual(self.pause("plant_rack1", 3).status_code, 201)                      # a new pause REPLACES the old one
        ex = [x for x in self.e.req("GET", "/v1/exceptions?entity=plant_rack1").json()["exceptions"] if x["kind"] == "pause"]
        self.assertEqual(len(ex), 1)
        last = dt.date.fromisoformat(ex[0]["date"])
        self.assertTrue(dt.datetime.now(TZ).date() <= last <= dt.datetime.now(TZ).date() + dt.timedelta(days=3))
        self.assertEqual(self.e.req("DELETE", "/v1/exceptions/" + ex[0]["id"]).status_code, 204)
        self.assertFalse([x for x in self.e.req("GET", "/v1/exceptions?entity=plant_rack1").json()["exceptions"] if x["kind"] == "pause"])
        self.assertTrue(self.e.store.verify_audit()[0])

    def test_a_pause_works_for_a_vacuum_plan_and_for_a_plug_a_household_may_not_edit(self):
        self.assertEqual(self.pause("vacuum_livingroom", 1).status_code, 201)
        dryer = next(x for x in self.e.req("GET", "/v1/entities").json()["entities"] if x["id"] == "bathroom_towels")
        self.assertFalse(dryer["flags"]["household_editable"])
        self.assertEqual(self.pause("bathroom_towels", 5, role="household").status_code, 201)
        self.assertEqual(self.e.req("POST", "/v1/exceptions", role="household", json={"entity_id": "bathroom_towels", "kind": "skip_date", "date": "2099-01-01"}).status_code, 403)

    def test_refusals(self):
        self.assertEqual(self.pause("plant_rack1", 2).status_code, 422)
        self.assertEqual(self.pause("plant_rack1", 3, role="readonly").status_code, 403)
        self.assertEqual(self.pause("nope", 3).status_code, 404)


if __name__ == "__main__":
    unittest.main()
