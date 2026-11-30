"""Worker VM lifetime settings and the renewal decision (lib/vm_lifetime.py)."""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
import vm_lifetime


class DurationTests(unittest.TestCase):
    def test_seconds_minutes_and_hours_are_read_as_seconds(self):
        for value, seconds in (("900", 900), ("15m", 900), ("1h", 3600), ("30s", 30), (900, 900)):
            with self.subTest(value=value):
                self.assertEqual(vm_lifetime.parse_duration(value), seconds)

    def test_zero_negative_unparseable_and_unknown_units_are_refused(self):
        for value in ("0", "-5m", "abc", "1d", "", "0m", " 5m", "5 m", "1.5h", 0, -60, True, None, 1.5):
            with self.subTest(value=value), self.assertRaises(ValueError):
                vm_lifetime.parse_duration(value)


class ResolveTests(unittest.TestCase):
    def test_the_defaults(self):
        self.assertEqual(vm_lifetime.resolve({}, {}),
                         {"renew_before_expiry": 900, "extend_by": 3600, "max_lifetime": 43200})
        self.assertEqual(vm_lifetime.resolve(None, {}), vm_lifetime.DEFAULTS)

    def test_a_profile_value_overrides_only_its_own_key(self):
        self.assertEqual(vm_lifetime.resolve({"extend_by": "2h"}, {}),
                         {"renew_before_expiry": 900, "extend_by": 7200, "max_lifetime": 43200})

    def test_a_git_value_beats_the_profile_for_its_own_key_only(self):
        settings = vm_lifetime.resolve({"max_lifetime": "8h", "extend_by": "2h"}, {"max_lifetime": "6h"})
        self.assertEqual(settings, {"renew_before_expiry": 900, "extend_by": 7200, "max_lifetime": 21600})

    def test_renewing_no_earlier_than_the_extension_is_refused_and_named(self):
        for profile, git in (({"renew_before_expiry": "1h"}, {}), ({}, {"renew_before_expiry": "2h"}),
                             ({"extend_by": "10m"}, {})):
            with self.subTest(profile=profile, git=git), \
                    self.assertRaisesRegex(ValueError, "renew_before_expiry"):
                vm_lifetime.resolve(profile, git)

    def test_an_invalid_profile_value_names_its_profile_key(self):
        for key in vm_lifetime.DEFAULTS:
            for value in ("0", "-5m", "abc", "1d"):
                with self.subTest(key=key, value=value), \
                        self.assertRaisesRegex(ValueError, rf"vm_lifetime\.{key}\b"):
                    vm_lifetime.resolve({key: value}, {})

    def test_an_invalid_git_value_names_its_git_key(self):
        for key, name in vm_lifetime.GIT_KEYS.items():
            for value in ("0", "-5m", "abc", "1d", ""):
                with self.subTest(key=key, value=value), \
                        self.assertRaisesRegex(ValueError, rf"boat\.vm\.{name}\b"):
                    vm_lifetime.resolve({}, {key: value})

    def test_an_unknown_setting_is_refused(self):
        with self.assertRaisesRegex(ValueError, "vm_lifetime.renew_every"):
            vm_lifetime.resolve({"renew_every": "1h"}, {})


class DecideTests(unittest.TestCase):
    SETTINGS = {"renew_before_expiry": 900, "extend_by": 3600, "max_lifetime": 43200}
    CREATED = 1_000_000.0

    def decide(self, age, left, running=True):
        now = self.CREATED + age
        return vm_lifetime.decide(now, self.CREATED, now + left, self.SETTINGS, running)

    def test_a_running_turn_renews_a_young_vm_that_has_little_time_left(self):
        for left in (900, 600, 1):
            with self.subTest(left=left):
                self.assertTrue(self.decide(3000, left))

    def test_no_renewal_when_the_turn_is_not_running(self):
        self.assertFalse(self.decide(3000, 600, running=False))

    def test_no_renewal_once_the_vm_reaches_its_maximum_lifetime(self):
        for age in (43200, 50000):
            with self.subTest(age=age):
                self.assertFalse(self.decide(age, 600))
        self.assertTrue(self.decide(43199, 600))

    def test_no_renewal_while_more_than_renew_before_expiry_is_left(self):
        for left in (901, 3000):
            with self.subTest(left=left):
                self.assertFalse(self.decide(600, left))

    def test_no_renewal_once_the_vm_has_expired(self):
        for left in (0, -60):
            with self.subTest(left=left):
                self.assertFalse(self.decide(3700, left))

    def test_an_unknown_turn_status_counts_as_running(self):
        self.assertTrue(self.decide(3000, 600, running=None))
        self.assertFalse(self.decide(600, 3000, running=None))


if __name__ == "__main__":
    unittest.main()
