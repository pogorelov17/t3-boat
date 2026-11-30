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


if __name__ == "__main__":
    unittest.main()
