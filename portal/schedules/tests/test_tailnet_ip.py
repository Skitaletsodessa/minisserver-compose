"""Task 39 pilot: a child device may be identified by its tailnet address (100.64.0.0/10); the infrastructure's tailnet addresses stay protected."""
import unittest
from sched import child_invariants as ci


class TailnetIp(unittest.TestCase):
    def test_a_tailnet_address_may_be_a_child_device(self):
        self.assertIsNone(ci.device_ip_problem("100.99.100.109"))
        self.assertIsNone(ci.device_ip_problem("192.168.31.60"))

    def test_infrastructure_and_non_private_addresses_are_still_refused(self):
        for ip in ("100.76.61.8", "100.83.121.55", "192.168.31.2", "8.8.8.8", "127.0.0.1", "169.254.1.1", "224.0.0.1", "100.128.0.1", "fd7a:115c:a1e0::1", "x"):
            self.assertIsNotNone(ci.device_ip_problem(ip), ip)


if __name__ == "__main__":
    unittest.main()
