"""Task 40 (2026-12-23): a plug or vacuum plan that left the house is removed as an entity: admin only, audited, nothing rendered afterwards."""
import json
import os
import unittest

from tests.helpers import Env


class RemoveEntity(unittest.TestCase):
    def setUp(self):
        self.e = Env()
        r = self.e.req("POST", "/v1/entities", json={"id": "vacuum_gone", "name": "Gone", "ha_target": "script.vacuum_gone_plan", "like": "vacuum_livingroom", "kind": "vacuum_plan"})
        self.assertEqual(r.status_code, 201, r.text)

    def test_remove_deletes_the_entity_and_audits_the_definition(self):
        r = self.e.req("DELETE", "/v1/entities/vacuum_gone")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertNotIn("vacuum_gone", [x["id"] for x in self.e.req("GET", "/v1/entities").json()["entities"]])
        self.assertEqual(self.e.req("GET", "/v1/schedules/vacuum_gone").status_code, 404)
        row = next(x for x in self.e.req("GET", "/v1/audit?limit=5").json()["audit"] if x["action"] == "entity_remove")
        self.assertEqual(row["entity"], "vacuum_gone")
        self.assertEqual(row["before"]["entity"]["ha_target"], "script.vacuum_gone_plan")
        meta = json.load(open(os.path.join(self.e.store.out, "render.json")))
        self.assertFalse([f for f in meta["files"] if "vacuum_gone" in f])
        self.assertTrue(self.e.store.verify_audit()[0])

    def test_roles_unknown_and_child_devices(self):
        for role in ("household", "readonly"):
            self.assertEqual(self.e.req("DELETE", "/v1/entities/vacuum_gone", role=role).status_code, 403)
        self.assertEqual(self.e.req("DELETE", "/v1/entities/nope").status_code, 404)
        kids = [x["id"] for x in self.e.req("GET", "/v1/entities").json()["entities"] if x["kind"] not in ("plug", "vacuum_plan")]
        for k in kids:
            self.assertEqual(self.e.req("DELETE", "/v1/entities/" + k).status_code, 422)


if __name__ == "__main__":
    unittest.main()
