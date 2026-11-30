"""How long a native worker run's Boat VM lives, and when the run's relay renews it.

Every VM starts with Boat's lifetime of boat_run.INITIAL_TTL seconds (`boat new --ttl`). While the run's child is
still working, its relay (boat_relay.py) renews it: once the time left is at most `renew_before_expiry`, it runs
`boat extend VM --ttl EXTEND_BY`, which sets the time left to `extend_by`. It renews only while the run is starting
or active, a T3 thread bound to the run's provider instance is running, and the VM is younger than `max_lifetime`,
which bounds what a run can cost.

Settings, each resolved on its own: the defaults below, then the profile's `vm_lifetime` section, then the project
stub's `git config --local boat.vm.<key>`. A value is a positive integer of seconds, optionally followed by `s`, `m`
or `h`.
"""
import re

DEFAULTS = {"renew_before_expiry": 15 * 60, "extend_by": 60 * 60, "max_lifetime": 12 * 60 * 60}
GIT_KEYS = {"renew_before_expiry": "renew-before-expiry", "extend_by": "extend-by", "max_lifetime": "max-lifetime"}
UNITS = {"": 1, "s": 1, "m": 60, "h": 3600}
DURATION = re.compile(r"([0-9]+)([smh]?)", re.ASCII)


def parse_duration(value):
    """Seconds from a positive integer, or a text of a positive integer optionally followed by s, m or h."""
    if isinstance(value, int) and not isinstance(value, bool):
        seconds = value
    elif isinstance(value, str) and (match := DURATION.fullmatch(value)):
        seconds = int(match.group(1)) * UNITS[match.group(2)]
    else:
        raise ValueError(f"{value!r} is not a duration: give a positive number of seconds, or a positive number "
                         "followed by s, m or h (such as 15m)")
    if seconds <= 0:
        raise ValueError(f"{value!r} is not a positive duration")
    return seconds


def decide(now, created, archive_after, settings, turn_running):
    """Whether to renew the VM now (all times in epoch seconds): a turn of the run is running (None, when T3 could
    not tell, counts as running; `max_lifetime` bounds the cost), the VM is younger than `max_lifetime`, it has not
    expired yet, and at most `renew_before_expiry` seconds are left."""
    if turn_running is False:
        return False
    if now - created >= settings["max_lifetime"]:
        return False
    left = archive_after - now
    return 0 < left <= settings["renew_before_expiry"]


def git_name(key):
    return "boat.vm." + GIT_KEYS[key]


def resolve(profile_section, git_values):
    """The run's settings in seconds: DEFAULTS, overridden per key by the profile's `vm_lifetime` section, then by
    the project's git values (keyed like DEFAULTS). Raises ValueError naming the key of an invalid value."""
    settings = dict(DEFAULTS)
    for source, values, name in (("profile", profile_section or {}, lambda key: "vm_lifetime." + key),
                                 ("git", git_values or {}, git_name)):
        for key, value in values.items():
            if key not in DEFAULTS:
                raise ValueError(f"{'vm_lifetime.' + str(key) if source == 'profile' else key} is not a VM "
                                 f"lifetime setting; the settings are {', '.join(DEFAULTS)}")
            try:
                settings[key] = parse_duration(value)
            except ValueError as error:
                raise ValueError(f"{name(key)}: {error}") from None
    if settings["renew_before_expiry"] >= settings["extend_by"]:
        raise ValueError(f"renew_before_expiry ({settings['renew_before_expiry']} s) must be shorter than extend_by "
                         f"({settings['extend_by']} s), or each renewal would leave the VM no more time than it "
                         f"had; set them in the profile's vm_lifetime section or with git config --local "
                         f"{git_name('renew_before_expiry')} and {git_name('extend_by')}")
    return settings
