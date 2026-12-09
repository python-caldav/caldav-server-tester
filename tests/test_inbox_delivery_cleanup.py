"""CheckSchedulingInboxDelivery may only delete its own inbox item.

The probe polls the second user's schedule inbox for up to 30 seconds and
used to delete whatever arrived in that time.  A real invitation landing in
the same window would have gone with it; only an item carrying the probe's
UID is the tool's to delete.
"""

## DISCLAIMER: those tests are AI-generated, and haven't been reviewed

from unittest.mock import Mock

import pytest
from caldav.compatibility_hints import FeatureSet

import caldav_server_tester.checks as checks_mod
from caldav_server_tester.checks import CheckSchedulingInboxDelivery

FEATURES = {
    "scheduling.mailbox": {"support": "full"},
    "scheduling.calendar-user-address-set": {"support": "full"},
    "create-calendar": {"support": "full"},
    "delete-calendar": {"support": "full"},
}


def _item(url, data):
    item = Mock()
    item.url = url
    item.data = data
    return item


class _UnreadableItem:
    """An inbox item whose data the server never delivers."""

    def __init__(self, url):
        self.url = url

    @property
    def data(self):
        from caldav.lib.error import DAVError

        raise DAVError("503 Service Unavailable", status=503)


def _probe(monkeypatch, ours_from_poll=1, unreadable=False):
    """Run the probe against an inbox where, after the invitation goes out, a
    real invitation turns up at once and the probe's own item from the
    ``ours_from_poll``-th poll on (never with None).  Returns the URLs the
    probe deleted and the inbox-delivery verdict."""
    monkeypatch.setattr(checks_mod.time, "sleep", lambda _: None)
    removed = []

    class FakeDAVObject:
        def __init__(self, client, url):
            self.url = url

        def delete(self):
            removed.append(self.url)

    monkeypatch.setattr(checks_mod, "DAVObject", FakeDAVObject)

    sent = {}
    probe_calendar = Mock()

    def save_with_invites(ical, attendees):
        sent["ical"] = str(ical)

    probe_calendar.save_with_invites.side_effect = save_with_invites

    old = _item("https://inbox.example.invalid/old.ics", "BEGIN:VCALENDAR\r\nUID:older\r\nEND:VCALENDAR\r\n")
    inbox = Mock()
    polls = []

    def get_items():
        if "ical" not in sent:
            return [old]
        polls.append(1)
        uid = next(line for line in sent["ical"].splitlines() if line.startswith("UID:"))
        ours = _item("https://inbox.example.invalid/ours.ics", f"BEGIN:VCALENDAR\r\n{uid}\r\nEND:VCALENDAR\r\n")
        real = _item(
            "https://inbox.example.invalid/real.ics",
            "BEGIN:VCALENDAR\r\nMETHOD:REQUEST\r\nUID:board-meeting-42\r\nEND:VCALENDAR\r\n",
        )
        if unreadable:
            return [old, _UnreadableItem("https://inbox.example.invalid/ours.ics")]
        if ours_from_poll is None or len(polls) < ours_from_poll:
            return [old, real]
        return [old, real, ours]

    inbox.get_items.side_effect = get_items

    attendee = Mock()
    attendee.get_vcal_address.return_value = "mailto:bob@example.invalid"
    attendee.schedule_inbox.return_value = inbox
    attendee.calendars.return_value = [Mock(get_events=Mock(return_value=[]))]

    checker = Mock()
    checker._features_checked = FeatureSet(FEATURES)
    checker.features_checked = checker._features_checked
    checker.debug_mode = None
    checker.extra_principals = [attendee]
    checker.principal.get_vcal_address.return_value = "mailto:alice@example.invalid"
    checker.principal.make_calendar.return_value = probe_calendar

    CheckSchedulingInboxDelivery(checker)._run_check()
    return removed, checker._features_checked.is_supported("scheduling.mailbox.inbox-delivery", str)


@pytest.mark.parametrize("ours_from_poll", [1, 2])
def test_the_probe_item_is_deleted(monkeypatch, ours_from_poll) -> None:
    """Also where a real invitation came in before it: the poll waits for
    the probe's own item, not for the first new one."""
    deleted, verdict = _probe(monkeypatch, ours_from_poll)
    assert "https://inbox.example.invalid/ours.ics" in deleted
    assert verdict == "full"


@pytest.mark.parametrize("ours_from_poll", [1, 2, None])
def test_an_invitation_arriving_meanwhile_is_left_alone(monkeypatch, ours_from_poll) -> None:
    deleted, _ = _probe(monkeypatch, ours_from_poll)
    assert "https://inbox.example.invalid/real.ics" not in deleted
    assert "https://inbox.example.invalid/old.ics" not in deleted


def test_someone_elses_invitation_is_no_evidence_of_delivery(monkeypatch) -> None:
    _, verdict = _probe(monkeypatch, None)
    assert verdict != "full"


def test_an_inbox_item_read_without_an_answer_is_no_verdict(monkeypatch) -> None:
    """A 503 reading the new item says nothing about delivery: the probe
    must not read it as "not ours" and grade inbox-delivery unsupported."""
    _, verdict = _probe(monkeypatch, unreadable=True)
    assert verdict == "unknown"
