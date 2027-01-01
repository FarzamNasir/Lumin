"""The short emails that lead someone from the website to their first issue."""

import pytest

from lumin.delivery.letters import already_signed_up, confirmation

LINK = "https://lumin.test/confirm/a-token"


@pytest.mark.parametrize("has_room", [True, False])
def test_a_confirmation_says_what_happens_next(has_room):
    letter = confirmation("sam@x.test", LINK, has_room)
    assert (letter.to, letter.subject) == ("sam@x.test", "Confirm your address for Lumin")
    for version in (letter.text, letter.html):
        assert LINK in version
        assert "48 hours" in version
        assert ("next morning at 8" in version) is has_room
        assert ("waiting list" in version) is not has_room
    # Mail apps show an unsubscribe button for this, but there's nothing to leave yet.
    assert letter.unsubscribe_url == ""


def test_a_reader_who_signs_up_again_is_told_that_nothing_changed():
    letter = already_signed_up("sam@x.test", "Sam", "https://lumin.test/manage/a-token")
    assert letter.subject == "You're already signed up for Lumin"
    assert "Hi Sam," in letter.text
    assert "https://lumin.test/manage/a-token" in letter.html
    assert already_signed_up("sam@x.test", "", LINK).text.startswith("Hi,")


def test_names_cannot_add_html():
    letter = already_signed_up("sam@x.test", '<img src="x">', LINK)
    assert "<img" not in letter.html
    assert "&lt;img" in letter.html
