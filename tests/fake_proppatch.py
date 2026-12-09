"""A PROPPATCH remove for the fake calendars of the property-probe tests.

The probes put back a property a calendar did not have by removing it with
a raw PROPPATCH (``checks.remove_property``); a fake calendar keeping its
properties in a dict drops the named ones from it.
"""

from unittest.mock import Mock


def removing(stored: dict, removed: list | None = None):
    """A ``client.proppatch`` side effect removing from ``stored`` every
    property the body names, and noting it in ``removed``."""

    def proppatch(url, body, *largs):
        text = body.decode() if isinstance(body, bytes) else str(body)
        assert "remove" in text
        for tag in list(stored):
            if tag.split("}")[-1] in text:
                stored.pop(tag)
                if removed is not None:
                    removed.append(tag)
        return Mock(status=207, all_statuses_ok=lambda: True)

    return proppatch
