"""Task 38b (Ivan 2026-12-19): «Заблокировать доступ в сеть» = exception target `block`: the device keeps only the Family Link / Android plumbing, whatever the
windows and other exceptions say; it expires by itself, can be lifted, and a block never touches another child."""
import datetime as dt
import unittest

from sched import child_render, child_invariants, model
from tests.test_child_policy import Base, Exceptions
from tests.test_minecraft import POLICY, SD, IP, TZ, allowed


class Render(unittest.TestCase):
    def at(self, h, m=0, day=21):
        return dt.datetime(2026, 12, day, h, m, tzinfo=TZ)

    def test_a_blocked_device_keeps_only_the_family_link_plumbing(self):
        ov = [{"client": IP, "target": "block"}]
        for hour in (12, 17):                                              # outside AND inside the window
            a = allowed(child_render.render_block(POLICY, SD, self.at(hour), ov))
            self.assertEqual(a, child_render.family_link_only())
            self.assertIn("kidsmanagement-pa.googleapis.com", a)
            self.assertIn("connectivitycheck.gstatic.com", a)
            for gone in ("t.me", "youtube.com", "roblox.com", "minecraft.net", "xboxlive.com", "accuweather.com", "maps.google.com", "x.example.com"):
                self.assertNotIn(gone, a)

    def test_block_beats_every_other_exception_and_is_subset_of_the_invariant(self):
        ov = [{"client": IP, "target": "block"}, {"client": IP, "target": "all"}, {"client": IP, "target": "youtube"}]
        lines = child_render.render_block(POLICY, SD, self.at(17), ov)
        self.assertIn("||*^$client=%s" % IP, lines)                        # the catch-all is there (not lifted by "all")
        self.assertEqual(allowed(lines), child_render.family_link_only())
        self.assertTrue(child_render.family_link_only() < set(child_invariants.REQUIRED_ALWAYS))

    def test_the_partial_block_keeps_the_baseline_and_closes_the_games(self):
        ov = [{"client": IP, "target": "block_partial"}]
        base = allowed(child_render.render_block(POLICY, SD, self.at(12)))                     # a closed device: the always-on baseline
        for hour in (12, 17):                                                                 # outside AND inside the window
            a = allowed(child_render.render_block(POLICY, SD, self.at(hour), ov))
            self.assertEqual(a, base)
            for kept in ("t.me", "x.example.com"):
                self.assertIn(kept, a)
            for gone in ("youtube.com", "roblox.com", "minecraft.net", "xboxlive.com"):
                self.assertNotIn(gone, a)
        both = allowed(child_render.render_block(POLICY, SD, self.at(12), ov + [{"client": IP, "target": "block"}]))
        self.assertEqual(both, child_render.family_link_only())                                # the full block wins over the partial one
        lifted = allowed(child_render.render_block(POLICY, SD, self.at(17), [{"client": IP, "target": "all"}, {"client": IP, "target": "block_partial"}]))
        self.assertEqual(lifted, base)                                                         # also over "all"

    def test_a_block_on_one_device_leaves_the_other_alone(self):
        pol = {**POLICY, "devices": POLICY["devices"] + [{**POLICY["devices"][0], "id": "b", "ip": "192.168.31.61"}]}
        lines = child_render.render_block(pol, SD, self.at(17), [{"client": IP, "target": "block"}])
        other = {ln.split("^")[0][4:] for ln in lines if ln.endswith("$client=192.168.31.61") and ln.startswith("@@||")}
        self.assertIn("minecraft.net", other)
        self.assertIn("t.me", other)

    def test_a_deny_still_wins_on_a_blocked_device(self):
        pol = {**POLICY, "devices": [{**POLICY["devices"][0], "deny_extra": ["time.android.com"]}]}
        a = allowed(child_render.render_block(pol, SD, self.at(12), [{"client": IP, "target": "block"}]))
        self.assertNotIn("time.android.com", a)


class Service(Exceptions):
    def test_block_status_expiry_and_cancel(self):
        r = self.grant("block", minutes=45)
        self.assertEqual(r.status_code, 201, r.text)
        st = self.req("GET", "/v1/child/child_a").json()["status"]
        self.assertEqual((st["state"], st["open_services"], st["open_until"][11:16]), ("blocked", [], "12:45"))
        self.assertEqual(self.req("GET", "/v1/child/child_b").json()["status"]["state"], "closed")      # the other child is untouched (12:00 = outside the window)
        self.assertEqual(self.req("DELETE", "/v1/child/child_a/exceptions/%s" % r.json()["id"], role="household").status_code, 204)
        self.assertEqual(self.req("GET", "/v1/child/child_a").json()["status"]["state"], "closed")

    def test_partial_block_is_a_block_state_too(self):
        r = self.grant("block_partial", minutes=20)
        self.assertEqual(r.status_code, 201, r.text)
        st = self.req("GET", "/v1/child/child_a").json()["status"]
        self.assertEqual((st["state"], st["open_services"], st["open_until"][11:16]), ("blocked", [], "12:20"))
        self.assertEqual(self.grant("block", minutes=10).status_code, 201)                    # both levels may exist; they are separate exceptions
        self.assertEqual(sorted(x["target"] for x in self.req("GET", "/v1/child/child_a").json()["exceptions"]), ["block", "block_partial"])

    def test_block_until_end_of_day_and_for_30_days(self):
        self.assertEqual(self.grant("block", until_end_of_day=True).status_code, 201)
        self.assertEqual(self.req("GET", "/v1/child/child_a").json()["status"]["open_until"][11:16], "23:59")
        r = self.grant("block", minutes=model.BLOCK_MAX_MINUTES)                       # "until I lift it": crosses midnight, allowed for a block only
        self.assertEqual(r.status_code, 201, r.text)
        self.assertEqual(self.grant("block", minutes=model.BLOCK_MAX_MINUTES + 1).status_code, 422)
        self.assertEqual(self.grant("youtube", minutes=model.BLOCK_MAX_MINUTES).status_code, 422)   # every other target still may not cross midnight

    def test_the_snapshot_carries_the_block_and_the_job_would_accept_it(self):
        self.grant("block", minutes=30)
        import json, os
        snap = json.load(open(os.path.join(self.e.store.out, "child-policy.json")))
        dev = [d for d in snap["devices"] if d["id"] == "child_a"][0]
        self.assertEqual([x["target"] for x in dev["exceptions"]], ["block"])
        self.assertEqual(child_invariants.verify_snapshot(snap), [])

    def test_the_status_of_a_window_is_unchanged_without_a_block(self):
        self.set_clock(17, 0)
        self.assertEqual(self.req("GET", "/v1/child/child_a").json()["status"]["state"], "open")
        self.grant("block", minutes=10)
        self.assertEqual(self.req("GET", "/v1/child/child_a").json()["status"]["state"], "blocked")


if __name__ == "__main__":
    unittest.main()
