"""29.12.2026: the owner took a dead site off watch, and its incident could only be closed by a recovery."""
import pytest

from notification_center import off_watch
from notification_center.core import ValidationError
from notification_center.incident_card import render
from test_repair_pull_http import api, incident  # noqa: F401  (fixture)


def test_the_owners_word_ends_the_incident_without_claiming_recovery(api):
    center, _, _ = api
    inc = incident(center)
    with pytest.raises(ValidationError):
        center.resolve(inc, 'owner:thread')  # the gate for recovery stays
    closed = off_watch.close(center, inc, 'owner:thread')
    assert closed['state'] == 'resolved'
    assert not center._connection.execute(
        "SELECT 1 FROM deliveries WHERE incident_id=? AND status='queued'", (inc,)).fetchone()
    text, _ = render({'incident': closed}, None)
    assert off_watch.NOTE in text and 'подтвердил восстановление' not in text
    assert off_watch.close(center, inc, 'owner:thread')['updated_at'] == closed['updated_at']


def test_only_the_owner_takes_a_thing_off_watch(api):
    center, _, _ = api
    inc = incident(center)
    with pytest.raises(ValidationError):
        off_watch.close(center, inc, 'repair-worker')
    assert center.get_incident(inc)['state'] == 'open'


def test_a_recovered_incident_is_not_off_watch():
    assert not off_watch.is_off_watch({'state': 'resolved', 'operator_note': None})
