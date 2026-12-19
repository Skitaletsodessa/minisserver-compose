"""Task 38 (Ivan 2026-12-19): Minecraft is a third gated target, treated exactly like Roblox - the window opens it, a timed exception opens it, outside both it is
sinkholed by the catch-all. The catalogue's Minecraft entry lacks the Xbox Live / PlayFab / Microsoft-account hosts, so child_render adds SERVICE_EXTRAS."""
import datetime as dt
import unittest

from sched import child_render, model
from tests.test_child_policy import Base, Exceptions

TZ = model.TZ
SD = {"telegram": ["t.me"], "youtube": ["youtube.com"], "roblox": ["roblox.com"], "minecraft": ["minecraft.net", "mojang.com", "minecraft-services.net"]}
IP = "192.168.31.60"
POLICY = {"devices": [{"id": "a", "ip": IP, "name": "a", "mac": "", "rules": [{"id": "w", "days": [1, 2, 3, 4, 5, 6], "start": "16:00", "end": "19:00",
                                                                                "variables": {"opens": "youtube,roblox,minecraft"}}]}],
          "lists": {"allow_always": ["x.example.com"], "allow_weekdays": [], "allow_extra": [], "deny_extra": []}, "always_services": ["telegram"]}
NEEDED = ["minecraft.net", "client.discovery.minecraft-services.net", "20ca2.playfabapi.com", "title.mgt.xboxlive.com", "login.live.com"]


def allowed(lines):
    return {ln.split("^")[0][4:] for ln in lines if ln.startswith("@@||")}


class Render(unittest.TestCase):
    def at(self, h, m=0, day=21):                       # 2026-12-21 is a Monday
        return dt.datetime(2026, 12, day, h, m, tzinfo=TZ)

    def test_inside_the_window_the_minecraft_names_are_allowed_and_outside_they_are_not(self):
        inside = allowed(child_render.render_block(POLICY, SD, self.at(17)))
        for d in ("minecraft.net", "mojang.com", "minecraft-services.net", "playfabapi.com", "xboxlive.com", "login.live.com"):
            self.assertIn(d, inside)
        outside = allowed(child_render.render_block(POLICY, SD, self.at(12)))
        for d in ("minecraft.net", "playfabapi.com", "xboxlive.com", "login.live.com", "youtube.com", "roblox.com"):
            self.assertNotIn(d, outside)
        self.assertIn("t.me", outside)                    # the always-on baseline is untouched

    def test_sunday_has_no_window(self):
        self.assertNotIn("minecraft.net", allowed(child_render.render_block(POLICY, SD, self.at(17, day=27))))

    def test_an_exception_opens_only_minecraft(self):
        ov = [{"client": IP, "target": "minecraft"}]
        a = allowed(child_render.render_block(POLICY, SD, self.at(12), ov))
        self.assertTrue({"minecraft.net", "xboxlive.com", "playfabapi.com"} <= a)
        self.assertFalse({"youtube.com", "roblox.com"} & a)

    def test_the_other_targets_do_not_open_minecraft(self):
        a = allowed(child_render.render_block(POLICY, SD, self.at(12), [{"client": IP, "target": "roblox"}]))
        self.assertIn("roblox.com", a)
        self.assertFalse({"minecraft.net", "xboxlive.com"} & a)

    def test_a_window_without_minecraft_keeps_it_closed(self):
        pol = {**POLICY, "devices": [{**POLICY["devices"][0], "rules": [{**POLICY["devices"][0]["rules"][0], "variables": {"opens": "youtube,roblox"}}]}]}
        a = allowed(child_render.render_block(pol, SD, self.at(17)))
        self.assertIn("youtube.com", a)
        self.assertFalse({"minecraft.net", "xboxlive.com"} & a)

    def test_a_catalogue_without_minecraft_still_opens_the_extras(self):
        sd = {k: v for k, v in SD.items() if k != "minecraft"}
        self.assertIn("xboxlive.com", allowed(child_render.render_block(POLICY, sd, self.at(17))))

    def test_the_extras_stay_narrow(self):                # no general Microsoft/Bing/Edge/Store host may ever be added by accident
        for d in child_render.SERVICE_EXTRAS["minecraft"]:
            self.assertFalse(any(x in d for x in ("bing", "edge", "office", "windows", "store", "msn", "microsoft.com")), d)
        self.assertEqual(set(child_render.SERVICE_EXTRAS), {"minecraft"})


class Service(Exceptions):
    def test_minecraft_is_a_valid_exception_target_and_shows_in_the_status(self):
        r = self.grant("minecraft", minutes=30)
        self.assertEqual(r.status_code, 201, r.text)
        st = self.req("GET", "/v1/child/child_a").json()["status"]
        self.assertIn("minecraft", st["open_services"])
        self.assertEqual(st["state"], "restricted")       # one of three
        for t in ("youtube", "roblox"):
            self.assertEqual(self.grant(t, minutes=30).status_code, 201)
        self.assertEqual(self.req("GET", "/v1/child/child_a").json()["status"]["state"], "open")

    def test_a_window_may_open_minecraft_alone(self):
        g = self.req("GET", "/v1/schedules/child_a")
        r = self.req("PUT", "/v1/schedules/child_a", role="household", headers={"If-Match": g.headers["ETag"]},
                     json={"rules": [{"id": "mc", "days": [1, 2, 3, 4, 5, 6], "start": "16:00", "end": "18:00", "variables": {"opens": "minecraft"}}]})
        self.assertEqual(r.status_code, 200, r.text)

    def test_an_unknown_target_is_still_refused(self):
        self.assertEqual(self.grant("fortnite", minutes=30).status_code, 422)


if __name__ == "__main__":
    unittest.main()
