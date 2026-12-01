import unittest

import helpers  # noqa: F401
import verify_email as V


def res(mx=(), has_a=False, nx=False, checked=True):
    return lambda d: {"mx": list(mx), "has_a": has_a, "nxdomain": nx, "checked": checked}


class Verify(unittest.TestCase):
    def test_syntax(self):
        for bad in ["", "plain", "a@b", "a..b@c.com", ".a@c.com", "a@-c.com", "a b@c.com"]:
            self.assertEqual(V.verify(bad, resolver=res([(10, "mx.c.com")]))["status"], "invalid", bad)

    def test_typo_and_noreply(self):
        self.assertEqual(V.verify("bob@gmial.com", resolver=res([(10, "x")]))["status"], "invalid")
        self.assertEqual(V.verify("noreply@shop.com", resolver=res([(10, "x")]))["status"], "invalid")

    def test_ok(self):
        r = V.verify("owner@shop.com", resolver=res([(20, "b.mx"), (10, "a.mx")]))
        self.assertEqual((r["status"], r["usable"], r["mx"]), ("ok", True, ["a.mx", "b.mx"]))

    def test_role_is_ok_with_note(self):
        r = V.verify("info@shop.com", resolver=res([(10, "a.mx")]))
        self.assertTrue(r["usable"])
        self.assertIn("role", r["notes"][0])

    def test_dns_outcomes(self):
        self.assertEqual(V.verify("a@nope.com", resolver=res(nx=True))["status"], "no_domain")
        self.assertEqual(V.verify("a@nomx.com", resolver=res())["status"], "no_domain")
        r = V.verify("a@aonly.com", resolver=res(has_a=True))
        self.assertEqual((r["status"], r["usable"]), ("ok_a_only", False))
        self.assertEqual(V.verify("a@null.com", resolver=res([(0, "")]))["status"], "invalid")
        self.assertEqual(V.verify("a@x.com", resolver=res(checked=False))["status"], "unknown")

    def test_probe_off_by_default(self):
        called = []
        V.verify("a@shop.com", resolver=res([(10, "a.mx")]), prober=lambda *a, **k: called.append(1))
        self.assertEqual(called, [])

    def test_probe_reject(self):
        r = V.verify("a@shop.com", resolver=res([(10, "a.mx")]), do_smtp_probe=True,
                     prober=lambda e, mx, **k: ("reject", "550 no such user"))
        self.assertEqual((r["status"], r["usable"]), ("invalid", False))


if __name__ == "__main__":
    unittest.main()
