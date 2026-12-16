import adminlock
import pytest


def test_pin_hash_round_trip_and_salted():
    a, b = adminlock.hash_pin("2468"), adminlock.hash_pin("2468")
    assert a != b and adminlock.check_pin("2468", a) and adminlock.check_pin(" 2468 ", b)
    assert not adminlock.check_pin("1357", a) and not adminlock.check_pin("2468", "") and not adminlock.check_pin("2468", "junk")


def test_short_pin_refused():
    with pytest.raises(ValueError):
        adminlock.hash_pin("12")
