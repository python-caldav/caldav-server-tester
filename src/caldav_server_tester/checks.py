import contextlib
import copy
import inspect
import logging
import math
import os
import re
import time
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import NamedTuple
from urllib.parse import quote, unquote, urlsplit, urlunsplit
from xml.etree import ElementTree
from xml.sax.saxutils import escape as xml_escape
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import icalendar
from caldav.calendarobjectresource import CalendarObjectResource, Event, Journal, Todo, _quote_uid
from caldav.collection import Principal
from caldav.compatibility_hints import FeatureSet
from caldav.davobject import DAVObject
from caldav.elements import cdav, dav, ical
from caldav.elements.base import BaseElement
from caldav.lib.auth import extract_auth_types
from caldav.lib.error import (
    UID_CONFLICT_PRECONDITIONS,
    AuthorizationError,
    DAVError,
    NotFoundError,
    PropsetError,
    PutError,
    RateLimitError,
    ReportError,
    UidConflictError,
    parse_preconditions,
)
from caldav.lib.http_sync import CaseInsensitiveDict
from caldav.lib.namespace import ns
from caldav.lib.python_utilities import to_local
from caldav.search import CalDAVSearcher
from lxml import etree

from .checks_base import Check, asynchronous_delay, is_worse, wait_for_search_index

utc = timezone.utc

## cal_id under which PrepareCalendar creates its test calendar (and, with the
## _tasks/_journals suffixes, the dedicated task/journal calendars).  Single
## source of truth: checker.cleanup_test_data() needs the same id to find
## leftovers without re-running the checks.
TEST_CALENDAR_CAL_ID = "caldav-server-checker-calendar"
## The checker calendar's name where the server profile names none
TEST_CALENDAR_NAME = "Calendar for checking server feature support"
## What CheckProppatchDelay renames the checker calendar to, for a moment
PROPPATCH_PROBE_NAME = "csc proppatch probe "

## UIDs of the two probe objects PrepareCalendar deliberately PUTs far in the
## past (year 2000) to detect sliding-window servers.  Referenced by the
## old-date / unlimited-time-range checks here and by the cleanup fallback in
## checker.py (ServerQuirkChecker.HIDDEN_PROBE_UIDS).
OLDDATE_EVENT_UID = "csc_olddate_event"
OLDDATE_TASK_UID = "csc_olddate_task"

## The synchronous-write probe writes and removes this one within the run; the csc_
## prefix keeps it inside the cleanup sweep should the run die in between.
WRITE_DELAY_UID = "csc_write_delay_probe"

## UIDs of the url.encode-at probe objects.  The '@' has to be in the UID rather
## than relying on one in the username: it is the only way to guarantee the
## object's path contains an '@' on every server.  PrepareCalendar._check_encode_at
## PUTs these objects itself rather than going through save_object(), which would
## quote the '@' away.  Both keep the csc_ prefix so the cleanup sweep finds them.
##
## The second one exists only for the identity axis of the probe: it is PUT at
## the '%40' spelling of the *first* one's path, so that re-reading the literal
## path says whether the two spellings named one resource or two.  It carries a
## UID of its own rather than reusing the first, because a server that enforces
## UID uniqueness within a collection would reject the duplicate and the probe
## would learn nothing.  It is removed again as soon as the question is answered.
ENCODE_AT_UID = "csc_encode_at@example.com"
ENCODE_AT_ALIAS_UID = "csc_encode_at_alias@example.com"

## The collection axis of the same probe.  ``@`` in a *calendar id* rather than
## in an object name: the ownCloud/Nextcloud shape the feature exists for is a
## calendar-home-set (/remote.php/dav/calendars/user@example.com/), not an
## object file name, and a server may route a username-bearing collection
## segment quite differently from an .ics.  The probe calendars are created and
## deleted within the run; the csc_ prefix keeps them inside
## checker.PROBE_CALENDAR_PREFIXES so a sweep finds any that survive a crash.
##
## The object PUT inside them carries no '@' of its own - it is there only to
## give the two collections something to hold apart, and an '@' in its name too
## would confound the two axes.
ENCODE_AT_CAL_ID = "csc_encode_at_cal@example.com"
ENCODE_AT_IN_COLLECTION_UID = "csc_encode_at_in_collection"

## Every UID the encode-at probes PUT.  ``_resolved_uid`` matches the body
## against all of them: which one came back is the whole signal, and a UID it
## does not know about would read as "this URL reached nothing".
ENCODE_AT_PROBE_UIDS = (ENCODE_AT_UID, ENCODE_AT_ALIAS_UID, ENCODE_AT_IN_COLLECTION_UID)

## Bodies for the requests the encode-at probes issue directly rather than
## through the library, which would normalise the spelling they are about.
## Deliberately no DAV:displayname: a display name relocates the collection on
## some servers (Zimbra, OX), and this probe is about the URL it was asked for.
ENCODE_AT_MKCALENDAR_BODY = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<C:mkcalendar xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav">'
    "<D:set><D:prop/></D:set>"
    "</C:mkcalendar>"
)
ENCODE_AT_MKCOL_BODY = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<D:mkcol xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav">'
    "<D:set><D:prop><D:resourcetype><D:collection/><C:calendar/></D:resourcetype></D:prop></D:set>"
    "</D:mkcol>"
)
ENCODE_AT_PROPFIND_BODY = (
    '<?xml version="1.0" encoding="utf-8"?><D:propfind xmlns:D="DAV:"><D:prop><D:displayname/></D:prop></D:propfind>'
)

## save-load.stable-url: an object stored under a name that is not its UID
STABLE_URL_PROBE_UID = "csc_stable_url_probe"
STABLE_URL_PROBE_NAME = "csc_stable_url_probe_name.ics"


## What the report calls a creation answered by a status-less multistatus.
## Kept as a constant because the same string is what the server profiles
## record (caldav.compatibility_hints, bedework_5_0_0), and a --diff between
## the two is only readable while they spell it the same way.
EMPTY_207_BEHAVIOUR = "empty-207"


def is_statusless_multistatus(response) -> bool:
    """Does this 207 report nothing whatsoever about what it did?

    RFC 4918 section 13 requires every ``DAV:response`` to carry either a
    ``DAV:status`` or at least one ``DAV:propstat``.  Bedework 5 answers a
    property-less MKCALENDAR with a multistatus whose single response holds
    nothing but the href of the collection it created, which says neither that
    the creation succeeded nor that it failed.  The library reads it as the
    success it turns out to be, so the only place the violation is visible is
    the raw response.

    A body with several responses is not this shape even if one of them is
    status-less: the answer as a whole then does report something, and
    whatever is going on there is not what Bedework does.
    """
    if getattr(response, "status", None) != 207 or getattr(response, "tree", None) is None:
        return False
    responses = response.tree.findall(".//" + dav.Response.tag)
    if len(responses) != 1:
        return False
    bare = responses[0]
    return bare.find(dav.Status.tag) is None and bare.find(dav.PropStat.tag) is None


## What the report calls expanded instances answered in DAV:responses of their
## own under one href.  Spelled the same in bedework_5_0_0, for the same reason
## as EMPTY_207_BEHAVIOUR.
RESPONSE_PER_INSTANCE_BEHAVIOUR = (
    "response-per-instance: each expanded instance comes in a DAV:response of its own, "
    "all under the same href, in violation of RFC 4918 section 14.24"
)


def has_repeated_hrefs(response) -> bool:
    """Does one href appear in more than one DAV:response of this multistatus?

    RFC 4918 section 14.24 forbids it.  Bedework 5 answers an expanded
    calendar-query with one response per recurrence instance, all under the
    href of the resource; the library merges them, so only the raw response
    shows it.
    """
    if getattr(response, "tree", None) is None:
        return False
    hrefs = [
        (href.text or "").strip()
        for r in response.tree.findall(".//" + dav.Response.tag)
        if (href := r.find(dav.Href.tag)) is not None
    ]
    return len(hrefs) != len(set(hrefs))


class EncodeAtObservation(NamedTuple):
    """What one axis of the ``url.encode-at`` probe managed to observe.

    Three axes ask the same question of three different things a path can
    embed an ``@``: an object name, a calendar id, and the username inside a
    principal or calendar-home-set path.  They share the three subfeatures
    rather than getting keys of their own - the client acts on one verdict per
    subfeature, and inventing ``url.encode-at.identity.collection`` before any
    server has been seen to differ between the axes would be modelling a
    distinction nobody has observed.

    A field left ``None`` is a question this axis could not answer, and stays
    out of the merge entirely: an axis that saw nothing must not outvote one
    that saw something.  ``behaviour`` is recorded either way, so a profile
    read by a human says what happened even where nothing could be graded.
    """

    axis: str
    behaviour: str
    literal: str | None = None
    encoded: str | None = None
    identity: str | None = None
    key: str = ""


def _object_axis(behaviour, literal=None, encoded=None, identity=None) -> EncodeAtObservation:
    """An observation about an '@' in an object name."""
    return EncodeAtObservation("object paths", behaviour, literal, encoded, identity, "object")


def _collection_axis(behaviour, literal=None, encoded=None, identity=None) -> EncodeAtObservation:
    """An observation about an '@' in a calendar id."""
    return EncodeAtObservation("calendar paths", behaviour, literal, encoded, identity, "collection")


def _principal_axis(behaviour, literal=None, encoded=None, identity=None) -> EncodeAtObservation:
    """An observation about an '@' in the username, as a server-given path spells it."""
    return EncodeAtObservation("principal paths", behaviour, literal, encoded, identity, "principal")


def url_object(cal, uid, obj_class=None):
    """Construct a calendar object bound to its direct ``<uid>.ics`` URL.

    Several checks reach an object by the URL the client PUT it at
    (``cal.url`` joined with ``uid`` + ``.ics``) instead of via search/REPORT —
    e.g. to load objects a sliding window hides from listings, or to probe a
    non-existent resource.  This centralises that construction so the ``.ics``
    URL convention lives in exactly one place.  ``obj_class`` defaults to
    ``Event``, resolved at call time so tests can patch ``checks.Event``.
    """
    if obj_class is None:
        obj_class = Event
    ## Quote the UID exactly as the library does when it PUTs an object
    ## (_generate_url -> _quote_uid), or this "direct URL" addresses a resource
    ## that is not there for any UID containing a character needing escaping.
    ## _quote_uid branches on at_spelling_to_mint(features), so the features must
    ## be passed or the two spellings diverge: the library PUTs to the literal
    ## "@" URL while this builds the "%40" one, on exactly the servers the
    ## url.encode-at probes exist for.
    features = cal.client.features if cal.client is not None else None
    return obj_class(cal.client, url=cal.url.join(_quote_uid(uid, features) + ".ics"), parent=cal)


def resolve_cu_address(principal):
    """Resolve a principal's calendar-user address for the scheduling probes.

    Prefers the calendar-user-address-set value (``get_vcal_address``); falls
    back to a ``mailto:`` built from the account username when that looks like an
    email address.  Returns ``None`` when neither yields a usable address.  The
    three RFC6638 scheduling checks all need this same resolution for the
    attendee principal.
    """
    try:
        return principal.get_vcal_address()
    except Exception:
        username = getattr(principal.client, "username", None)
        return "mailto:" + username if username and "@" in str(username) else None


def _base_year(now=None):
    """The calendar year the reusable test fixtures live in: *next* year.

    Historically all fixtures were placed in year 2000 to avoid clashing with
    real calendar content when the only available calendar is a production one.
    That backfires on servers that restrict the search window: OX App Suite, for
    instance, only exposes objects within roughly ``[now - 1 month, now + 18
    months]`` and silently hides everything outside it (verified empirically) -
    so the year-2000 fixtures are invisible to search/REPORT there and every
    fixture-dependent check misfires.

    Placing the fixtures in the *next calendar year* keeps them in the
    near future: at most ~14 months ahead (a January run), comfortably inside
    OX's window, and always in the future so OX's past-edge never hides a fresh
    fixture.  The base year is stable within a calendar year (it only changes on
    Jan 1), which keeps the ``--no-cleanup`` reuse feature effective.

    A few checks deliberately keep year-2000 *probe* objects to detect exactly
    this sliding-window behaviour (see ``csc_olddate_*`` and
    ``search.unlimited-time-range`` / ``search.time-range.*.old-dates``).
    """
    now = now or datetime.now(tz=utc)
    return now.year + 1


def _filter_fixture_window(objects, base_year):
    """Keep only objects whose (start/due/end) date falls in the fixture year.

    The fixtures all live within ``base_year`` (see :func:`_base_year`); this
    filters a calendar listing down to the reusable test set, excluding both
    unrelated real content and the year-2000 old-date probes.
    """

    def asdate(foo):
        ## datetime is a subclass of date, so we use exact type check to exclude datetime
        return foo if isinstance(foo, date) and not isinstance(foo, datetime) else foo.date()

    def dt(obj):
        """a datetime from the object, if applicable, otherwise 1980"""
        x = obj.component
        if "dtstart" in x:
            return x.start
        if "due" in x or "dtend" in x:
            return x.end
        return date(1980, 1, 1)

    def d(obj):
        return asdate(dt(obj))

    return (x for x in objects if date(base_year, 1, 1) <= d(x) <= date(base_year + 1, 1, 1))


class CheckGetCurrentUserPrincipal(Check):
    """
    Checks support for get-current-user-principal
    """

    features_to_be_checked = {"get-current-user-principal"}
    depends_on = set()

    def _run_check(self):
        ## ServerQuirkChecker.__init__ already fetched a working principal, so a
        ## failure when we re-fetch here is almost certainly transient (503, TLS,
        ## ConnectionError), not "unsupported".  Retry once; if it still fails,
        ## keep the principal we already have (so downstream checks aren't
        ## crippled by a momentary blip), mark the feature "unknown" with a note,
        ## and warn on STDERR.
        last_exc = None
        for _attempt in range(2):
            try:
                self.checker.principal = self.client.principal()
                last_exc = None
                break
            except AssertionError:
                raise
            except Exception as exc:
                ## answer-checked: kept for the unknown graded below
                last_exc = exc
        if last_exc is not None:
            logging.warning(
                "current-user-principal lookup failed (%s); the initial connection succeeded, "
                "so this is most likely a transient error — marking get-current-user-principal "
                "as unknown rather than unsupported.",
                last_exc,
            )
            self.set_feature(
                "get-current-user-principal",
                {"support": "unknown", "behaviour": f"lookup failed, possibly a transient error: {last_exc}"},
            )
            return self.checker.principal

        ## Verify the URL the server returned is actually reachable.
        ## Some servers (observed on Infomaniak/kSuite sabre/dav 4.3.1) advertise
        ## a principal URL via current-user-principal but that URL itself 404s,
        ## making the feature useless.
        principal_url_broken = False
        try:
            response = self.client.propfind(
                self.checker.principal.url,
                props='<?xml version="1.0"?><D:propfind xmlns:D="DAV:"><D:prop><D:resourcetype/></D:prop></D:propfind>',
            )
            if response.status == 404:
                principal_url_broken = True
        except NotFoundError:
            principal_url_broken = True
        if principal_url_broken:
            logging.warning(
                "Server returned current-user-principal URL %s but PROPFIND on it returns 404. "
                "This is a server bug that violates RFC5397 — the advertised principal URL does not exist. "
                "All checks that require a working principal will be skipped.",
                self.checker.principal.url,
            )
            self.set_feature(
                "get-current-user-principal",
                {"support": "broken", "behaviour": "server returns an inaccessible principal URL"},
            )
            self.checker.principal = None
            return self.checker.principal

        self.set_feature("get-current-user-principal")
        return self.checker.principal


class _AuthChallenge(NamedTuple):
    """What an unauthenticated request answered.

    Read off the response while the throwaway session that made it is still
    open, so the grading never touches a response whose connection has gone.
    ``challenge`` is the WWW-Authenticate header, empty when there was none.
    """

    status_code: int
    challenge: str


class CheckWWWAuthenticate(Check):
    """Does a 401 from this server name an authentication scheme we can use?

    Two questions, because a client that cannot connect wants to know which
    one went wrong.  RFC7235 section 3.1 requires every 401 to carry a
    ``WWW-Authenticate`` header saying how to authenticate; a server that omits
    it leaves the client with nothing to negotiate, so the caldav library
    builds no auth object, the credentials it was handed are never transmitted,
    and the bare 401 reaches the caller as an ``AuthorizationError`` that looks
    exactly like a rejected password.  Yahoo Calendar does this - see
    https://github.com/python-caldav/caldav/issues/713.  A server that *does*
    send the header may still name only schemes the library has no
    implementation for, which fails one step later with the same practical
    result; that is the second feature.

    Either way the cure is to pin the scheme in the configuration rather than
    negotiate it, which is why the schemes the server offers are recorded.

    Note what this check cannot do: a run only reaches it on a server the tool
    already authenticated against, so on an affected server it reports *why*
    the scheme had to be pinned rather than discovering the problem for
    somebody who has not pinned it yet - that run dies in the library, before
    any check runs.
    """

    features_to_be_checked = {"auth.www-authenticate", "auth.www-authenticate.usable-scheme"}
    depends_on = set()

    ## The schemes the library can build an auth object for - see
    ## BaseDAVClient._build_auth_from_401, whose NotImplementedError names
    ## exactly these three.  Deliberately not asked via select_auth_type():
    ## that answers "which scheme should *this* connection use", which depends
    ## on whether a username was configured, and a server feature must not come
    ## out differently because of how the run was invoked.
    LIBRARY_AUTH_SCHEMES = frozenset({"basic", "digest", "bearer"})

    ## A PROPFIND for one live property: a request an anonymous caller is not
    ## normally allowed to make, and cheap for the server to refuse.  A GET
    ## would be answered by a login page on the servers that sit behind a web
    ## frontend.
    UNAUTHENTICATED_PROPFIND = (
        '<?xml version="1.0" encoding="utf-8" ?>'
        '<D:propfind xmlns:D="DAV:"><D:prop><D:resourcetype/></D:prop></D:propfind>'
    )

    def _run_check(self) -> None:
        try:
            answer = self._propfind_without_credentials()
        except Exception as e:
            self._nothing_was_asked(f"request failed: {e}")
            return

        if answer.status_code != 401:
            ## Not a violation: the server never got to the point of naming a
            ## scheme.  Either it serves anonymous callers, or it refuses them
            ## some other way (Robur answers 403 for everything it dislikes).
            self._nothing_was_asked(f"an unauthenticated PROPFIND was answered {answer.status_code}, not 401")
            return

        if not answer.challenge:
            logging.warning(
                "Server answers 401 without a WWW-Authenticate header, breaching RFC7235 section 3.1. "
                "A client that negotiates authentication from that header - the caldav library included - "
                "never transmits the password at all, so this server can only be reached with the "
                "authentication scheme pinned in the configuration, as it evidently is for this run."
            )
            self.set_feature(
                "auth.www-authenticate",
                {"support": "unsupported", "behaviour": "401 carries no WWW-Authenticate header"},
            )
            self.set_feature(
                "auth.www-authenticate.usable-scheme",
                {"support": "unknown", "behaviour": "the server named no scheme to judge"},
            )
            return

        offered = sorted(extract_auth_types(answer.challenge))
        self.set_feature("auth.www-authenticate", {"support": "full", "behaviour": f"offers {answer.challenge}"})

        if set(offered) & self.LIBRARY_AUTH_SCHEMES:
            self.set_feature(
                "auth.www-authenticate.usable-scheme",
                {"support": "full", "behaviour": f"offers {', '.join(offered)}"},
            )
            return

        logging.warning(
            "Server answers 401 offering only %s.  The caldav library implements basic, digest and "
            "bearer, so negotiating from this challenge cannot succeed and the scheme has to be "
            "pinned in the configuration.",
            ", ".join(offered),
        )
        self.set_feature(
            "auth.www-authenticate.usable-scheme",
            {"support": "unsupported", "behaviour": f"offers only {', '.join(offered)}"},
        )

    def _nothing_was_asked(self, behaviour) -> None:
        """Record both features unprobed: no 401 came back, so neither question
        was put to the server."""
        for feature in self.features_to_be_checked:
            self.set_feature(feature, {"support": "unknown", "behaviour": behaviour})

    def _propfind_without_credentials(self) -> _AuthChallenge:
        """PROPFIND the CalDAV URL with the credentials deliberately left off.

        By ``_raw_request``, whose throwaway session matters here: the client's
        own carries cookies, so a server that handed one out during the
        authenticated connect would answer this as the logged-in user, and the
        probe would grade it "unknown" - an abstention that reads like a
        considered one.  Everything else the user configured goes along, so the
        probe is the request the rest of the run makes, minus the credentials.
        """
        client = self.client
        response = self._raw_request(
            "PROPFIND",
            str(client.url),
            data=self.UNAUTHENTICATED_PROPFIND,
            headers={"Content-Type": 'application/xml; charset="utf-8"', "Depth": "0"},
        )
        ## Case-insensitively, so that a response object whose headers are a
        ## plain dict is read the same as the library's own.
        challenge = CaseInsensitiveDict(response.headers).get("WWW-Authenticate", "") or ""
        return _AuthChallenge(response.status_code, challenge.strip())


class CheckWellKnown(Check):
    """Check that /.well-known/caldav discovery works per RFC 6764 section 5.

    Makes a GET to /.well-known/caldav on the server's host (without following redirects)
    and verifies the server responds with a 3xx redirect or 200 OK.

    Marked unknown for localhost/test servers where well-known is not applicable.

    Both requests go out by ``_raw_request``, with the proxy, timeout and TLS
    settings of the rest of the run, so a self-signed test server or a proxy
    does not pass for a server without discovery.
    """

    features_to_be_checked = {"well-known"}
    depends_on = set()

    def _run_check(self) -> None:
        import urllib.parse

        parsed = urllib.parse.urlparse(str(self.client.url))
        host = parsed.hostname or ""

        if host in ("localhost", "127.0.0.1", "::1") or not host:
            self.set_feature("well-known", {"support": "unknown", "behaviour": "localhost — well-known not applicable"})
            return

        scheme = parsed.scheme or "https"
        port = parsed.port
        if port and ((scheme == "https" and port != 443) or (scheme == "http" and port != 80)):
            base = f"{scheme}://{host}:{port}"
        else:
            base = f"{scheme}://{host}"
        well_known_url = f"{base}/.well-known/caldav"

        try:
            response = self._raw_request("GET", well_known_url, allow_redirects=False)
        except Exception as e:
            self.set_feature("well-known", {"support": "unknown", "behaviour": f"request failed: {e}"})
            return

        def points_at_caldav(target):
            """Does an OPTIONS on `target` advertise calendar-access?

            Returns True, False, or None when the question could not be put.
            RFC 4791 section 5.1 requires a CalDAV server to advertise
            ``calendar-access`` in the DAV: response header, so this is what
            tells a real discovery endpoint from a login page or an SPA that
            answers 200 for every path.
            """
            try:
                probe = self._raw_request("OPTIONS", target, allow_redirects=True)
            except Exception:
                return None
            return "calendar-access" in probe.headers.get("DAV", "").lower()

        if response.status_code in (301, 302, 303, 307, 308):
            location = response.headers.get("Location", "")
            if not location:
                self.set_feature(
                    "well-known",
                    {"support": "unsupported", "behaviour": f"{response.status_code} with no Location header"},
                )
                return
            target = urllib.parse.urljoin(well_known_url, location)
            verdict = points_at_caldav(target)
            if verdict is None:
                self.set_feature(
                    "well-known",
                    {"support": "unknown", "behaviour": f"redirects to {location}, which could not be reached"},
                )
            elif verdict:
                self.set_feature("well-known", {"support": "full", "behaviour": f"redirects to {location}"})
            else:
                self.set_feature(
                    "well-known",
                    {
                        "support": "unsupported",
                        "behaviour": f"redirects to {location}, which does not advertise calendar-access",
                    },
                )
        elif response.status_code == 200:
            verdict = points_at_caldav(well_known_url)
            if verdict is None:
                self.set_feature(
                    "well-known",
                    {"support": "unknown", "behaviour": "200 OK, but the endpoint could not be re-probed"},
                )
            elif verdict:
                self.set_feature(
                    "well-known", {"support": "full", "behaviour": "returns 200 OK directly at /.well-known/caldav"}
                )
            else:
                self.set_feature(
                    "well-known",
                    {
                        "support": "unsupported",
                        "behaviour": "200 OK at /.well-known/caldav, but it does not advertise calendar-access",
                    },
                )
        elif response.status_code == 404:
            self.set_feature("well-known", False)
        else:
            self.set_feature(
                "well-known",
                {"support": "unknown", "behaviour": f"unexpected status {response.status_code}"},
            )


class CheckPropfindAllprop(Check):
    """
    Checks the PROPFIND method on three independent levels:
      * propfind                       - a PROPFIND for a named property returns
                                         a multistatus response
      * propfind.allprop               - an <D:allprop/> PROPFIND returns a
                                         multistatus response
      * propfind.allprop.resourcetype  - that allprop response includes the
                                         DAV:resourcetype live property
      * propfind.principal-depth-1     - a Depth: 1 PROPFIND on the principal
                                         returns a multistatus response

    RFC4918 section 9.1 lists resourcetype among the live properties an allprop
    request should return; a few servers (e.g. Bedework) omit it.  The allprop
    features are probed separately so that a server which merely omits
    resourcetype is not mistaken for one that does not support PROPFIND at
    all.  Replaces the old
    'propfind_allprop_failure' flag.

    RFC3744 does not require a principal to be a collection; GMX answers a
    Depth: 1 PROPFIND on its principal with 400.  The library lists the
    principal at depth 1 when there is no calendar-home-set.
    """

    depends_on = {CheckGetCurrentUserPrincipal}
    features_to_be_checked = {
        "propfind",
        "propfind.allprop",
        "propfind.allprop.resourcetype",
        "propfind.principal-depth-1",
    }

    XML_HEAD = '<?xml version="1.0" encoding="UTF-8"?>'

    def _run_check(self) -> None:
        principal = getattr(self.checker, "principal", None)
        ## Fall back to the root URL when the principal URL is broken/unavailable.
        ## We know root supports PROPFIND because that is where current-user-principal
        ## was fetched from (or the auth check happened).
        url = principal.url if principal is not None else self.client.url
        self._check_principal_depth1(principal)

        ## propfind: a PROPFIND for a named property returns a multistatus
        named = self._propfind(
            url,
            f'{self.XML_HEAD}<D:propfind xmlns:D="DAV:"><D:prop><D:resourcetype/></D:prop></D:propfind>',
        )
        self.set_feature("propfind", named is not None and "multistatus" in named)

        ## propfind.allprop: an <D:allprop/> PROPFIND returns a multistatus
        allprop = self._propfind(
            url,
            f'{self.XML_HEAD}<D:propfind xmlns:D="DAV:"><D:allprop/></D:propfind>',
        )
        if allprop is None:
            self.set_feature("propfind.allprop", False)
            self.set_feature("propfind.allprop.resourcetype", False)
            return
        self.set_feature("propfind.allprop", "multistatus" in allprop)
        ## propfind.allprop.resourcetype: that allprop response includes resourcetype
        self.set_feature("propfind.allprop.resourcetype", "resourcetype" in allprop)

    def _check_principal_depth1(self, principal) -> None:
        """Probe propfind.principal-depth-1 (unknown without a principal)."""
        if principal is None:
            self.set_feature("propfind.principal-depth-1", {"support": "unknown"})
            return
        try:
            response = self.client.propfind(
                principal.url,
                props=f'{self.XML_HEAD}<D:propfind xmlns:D="DAV:"><D:prop><D:resourcetype/></D:prop></D:propfind>',
                depth=1,
            )
        except (DAVError, AuthorizationError) as e:
            self.set_feature(
                "propfind.principal-depth-1",
                {"support": "unsupported", "behaviour": f"raised {type(require_answer(e)).__name__}"},
            )
            return
        raw = to_local(response.raw) or ""
        if 200 <= response.status < 300 and "multistatus" in raw:
            self.set_feature("propfind.principal-depth-1", True)
        elif response.status == 429 or response.status in TRANSIENT_STATUSES:
            self.set_feature(
                "propfind.principal-depth-1",
                {"support": "unknown", "behaviour": f"cannot test, HTTP {response.status}"},
            )
        else:
            self.set_feature(
                "propfind.principal-depth-1",
                {"support": "unsupported", "behaviour": f"HTTP {response.status}"},
            )

    def _propfind(self, url, body):
        """Return the decoded raw response of a PROPFIND, or None on error."""
        try:
            response = self.client.propfind(url, props=body)
        except (DAVError, AuthorizationError):
            return None
        return to_local(response.raw)


class CheckMakeDeleteCalendar(Check):
    """
    Checks (relatively) thoroughly that it's possible to create a calendar and delete it
    """

    features_to_be_checked = {
        "get-current-user-principal.has-calendar",
        "create-calendar.auto",
        "create-calendar",
        "create-calendar.set-displayname",
        "create-calendar.stable-url",
        "propfind.displayname",
        "delete-calendar",
        "delete-calendar.free-namespace",
        "synchronous-write.create-calendar",
        "synchronous-write.delete-calendar",
    }
    depends_on = {CheckGetCurrentUserPrincipal}

    def __init__(self, checker):
        super().__init__(checker)
        ## The longest settle time seen per synchronous-write child, as
        ## (seconds, behaviour, extra keys); a run creates and deletes several
        ## calendars, and the slowest one is what a client has to wait for.
        self._settle_samples = {}
        ## Why a child could not be timed, where something more specific than
        ## "nothing was created and deleted" is known.
        self._settle_unknown = {}

    def _sample_settle_delay(self, feature, waited, behaviour, **extra):
        """Note how long a calendar creation or deletion took to show.

        Timing is synchronous-write's question, not create-calendar's or
        delete-calendar's: their own grade (mkcol-required, fragile, ...) says
        whether the request goes through, this says when it is visible.
        Recorded once, by _record_settle_delays, so that a quick first sample
        is not reported (and compared with the profile) before a slow one.
        """
        if waited >= self._settle_samples.get(feature, (-1,))[0]:
            self._settle_samples[feature] = (waited, behaviour, extra)

    def _record_settle_delays(self):
        for feature in ("synchronous-write.create-calendar", "synchronous-write.delete-calendar"):
            if feature not in self._settle_samples:
                reason = self._settle_unknown.get(feature, "no calendar was created and deleted to time")
                self.set_feature(feature, {"support": "unknown", "behaviour": reason})
                continue
            waited, behaviour, extra = self._settle_samples[feature]
            if waited:
                self.set_feature(feature, {"support": "unsupported", "behaviour": behaviour, "delay": waited, **extra})
            else:
                self.set_feature(feature, True)

    ## The cal_id the make/delete probe uses.  Prefixed so the cleanup sweep
    ## recognises it (see checker.PROBE_CALENDAR_PREFIXES).
    MKDEL_CAL_ID = "caldav-server-checker-mkdel-test"
    ## The cal_id looked at to see whether a server makes a calendar on
    ## access.  Where it does, the calendar is deleted again; prefixed for the
    ## sweep, should that fail.
    AUTO_CREATE_CAL_ID = "caldav-server-checker-auto-create-test"

    @staticmethod
    def _with_empty_207(behaviour, empty_207) -> str:
        """Append the empty-207 note to a behaviour text that has a worse
        thing to say first.  Two observations, one free-text field."""
        return f"{behaviour}; {EMPTY_207_BEHAVIOUR}" if empty_207 else behaviour

    def _try_make_calendar(self, cal_id, **kwargs):
        """
        Does some attempts on creating and deleting calendars, and sets some
        flags - while others should be set by the caller.

        Note: this probe deliberately does NOT set a display name.  The
        display-name behaviour (and its coupling to the calendar URL on some
        servers) is checked separately and deterministically in
        _check_set_displayname(), so that a display-name-triggered calendar
        relocation cannot pollute the create/delete/free-namespace detection
        here.
        """
        calmade = False

        ## In case calendar already exists ... wipe it first
        try:
            self.checker.principal.calendar(cal_id=cal_id).delete()
        except Exception:
            pass

        ## create the calendar.  The raw creation responses are kept because
        ## the answer itself can be a quirk the library has to paper over -
        ## see is_statusless_multistatus() - and make_calendar() hands back
        ## the calendar, not what the server said while making it.
        with self.checker.record_responses(("MKCALENDAR", "MKCOL")) as creation_responses:
            cal, attempts, error = self.make_calendar_with_retries(cal_id, **kwargs)
        empty_207 = any(is_statusless_multistatus(r) for r in creation_responses)
        if cal is None:
            ## calendar creation created an exception.  Maybe the calendar exists?
            cal = self.checker.principal.calendar(cal_id=cal_id)
            if not self._calendar_is_accessible(cal):
                cal = None
            if not cal:
                ## cal not made and does not exist, exception thrown.
                return False
            self._settle_unknown.setdefault(
                "synchronous-write.create-calendar", "creation raised, so how long it took to show was not seen"
            )
        else:
            ## MKCALENDAR returned without error, but we must be sure the
            ## collection is actually usable - poll for it (handles async creation,
            ## see _poll_calendar) rather than concluding creation failed on the
            ## first 404.
            cal, waited = self._poll_calendar(cal_id=cal_id, timeout=self.checker.delay_probe_timeout)
            if cal is None:
                ## MKCALENDAR was accepted; the collection just never showed up
                ## within the timeout.  That is the only failure mode a leftover
                ## from a previous run can speak to - see _probe_make_delete.
                self._make_timed_out = True
                return False
            calmade = True
            if attempts > 1:
                ## Creation failed and then worked, with nothing done in
                ## between: non-deterministic, which is what "fragile" says -
                ## and it says no more than that.  The cause may be a timing
                ## window, a cap on how many calendars an account may have, or
                ## something deterministic nobody has probed for yet (a cal_id
                ## length limit, say).  A client can only try a few times and
                ## hope, which is what _make_calendar_with_retries did.
                behaviour = f"creating a calendar failed {attempts - 1} time(s) before it succeeded ({error})"
                if waited:
                    behaviour += f", and was not queryable until ~{waited}s after that"
                self.set_feature(
                    "create-calendar", {"support": "fragile", "behaviour": self._with_empty_207(behaviour, empty_207)}
                )
            elif empty_207:
                ## The creation worked and the calendar is there; all that is
                ## wrong is what the server said about it.  "quirk" rather than
                ## "full" so the report carries the violation, and rather than
                ## anything worse because a client using this library never
                ## notices it.
                self.set_feature("create-calendar", {"support": "quirk", "behaviour": EMPTY_207_BEHAVIOUR})
            else:
                self.set_feature("create-calendar")
            self._sample_settle_delay(
                "synchronous-write.create-calendar",
                waited,
                f"a new calendar is not queryable until ~{waited}s after it was created",
            )

        assert cal

        self.set_feature("delete-calendar", self._probe_delete(cal, cal_id))
        return calmade

    ## What the calendar being deleted was, for the behaviour texts.  The two
    ## situations grade the same way but are worth telling apart in the report:
    ## the second is the one a client provokes by tearing a calendar down and
    ## making it again, and it is the only one Cyrus fails.
    FRESHLY_CREATED = "a recently created calendar"
    RE_CREATED = "a calendar re-created on a just-deleted id"

    def _probe_delete(self, cal, cal_id, context=FRESHLY_CREATED):
        """DELETE a calendar and grade what the server made of it.

        Returns a value for the ``delete-calendar`` feature - ``True`` for a
        server that just deletes it, otherwise a dict.  Used for both the
        ordinary delete probe and the re-created one, so that the two cannot
        drift apart in their grading.
        """
        try:
            ## Use DAVObject.delete directly to bypass Calendar.delete()
            ## workarounds - we want to test the server's raw DELETE behavior
            DAVObject.delete(cal)
        except (DAVError, OSError) as e:
            ## answer-checked: _grade_failing_delete classifies it and every
            ## retry's, grading a DELETE nobody answered unknown in place
            return self._grade_failing_delete(cal, cal_id, e, context)

        ## Delete throw no exceptions, but was the calendar deleted?
        gone = self._calendar_gone(cal)
        if gone is None:
            self._settle_unknown.setdefault(
                "synchronous-write.delete-calendar",
                "a deletion cannot be observed on a server that creates calendars on access"
                if self.checker.features_checked.is_supported("create-calendar.auto")
                else "the calendar could not be looked up after the DELETE",
            )
            ## Nothing observable on a server that auto-creates a calendar on
            ## access, and the long-standing reading is to take a clean DELETE
            ## at its word there.  The honest answer needs the probe the
            ## comment below has been proposing: put objects in the calendar,
            ## delete it, and see whether they come back with it.
            return True
        if gone:
            ## Calendar probably deleted OK.
            ## (in the case of non_existing_calendar_found, we should add
            ## some events to the calendar, delete the calendar and make
            ## sure no events are found on a new calendar with same ID)
            self._sample_settle_delay("synchronous-write.delete-calendar", 0, "")
            return True

        ## Calendar not deleted yet.  The server may delete it
        ## asynchronously, so poll for up to ~10s rather than flatly
        ## sleeping the whole time — most async deletes finish well under
        ## that, and the final verdict is the same either way.
        probe, waited = self._poll_calendar(cal=cal, until_accessible=False, timeout=self.checker.delay_probe_timeout)
        if probe is not None:
            ## Calendar not deleted, but no exception thrown.
            ## Perhaps it's a "move to thrashbin"-regime on the server
            return {"support": "unknown", "behaviour": "move to trashbin?"}
        ## Calendar was deleted, it just took some time.  The DELETE itself
        ## works - the client's single request was enough, where fragile means
        ## it has to go out again (see _grade_failing_delete) - and the wait is
        ## an asynchronous write.
        self._sample_settle_delay(
            "synchronous-write.delete-calendar",
            waited,
            f"a deleted calendar is still queryable for ~{waited}s",
        )
        return True

    def _grade_failing_delete(self, cal, cal_id, error, context):
        """The DELETE raised - find out whether it did anything anyway.

        An error is not evidence that the calendar is still there: a server may
        report one and carry the deletion out regardless, and re-issuing the
        DELETE against it then just collects 404s until the probe gives up and
        calls deletion unsupported.  So look before retrying, and keep looking
        between the retries - a delete that lands late is the same thing
        happening slowly.

        A DELETE nobody answered (a gateway, an overload, rate limiting, a lost
        connection) is retried the same way, but is no evidence of anything:
        where no DELETE got an answer, the verdict is unknown.  The check goes
        on rather than stopping there, since every other check needs its
        verdicts, and the calendar is left as a refused DELETE leaves it.
        """
        ## The first error the server answered with: what a verdict cites
        answer = None if unanswered(error) else error
        waited = 0
        while True:
            gone = self._calendar_gone(cal)
            if gone:
                if answer is None:
                    return {
                        "support": "unknown",
                        "behaviour": f"cannot test, deleting {context} got no answer from the server, "
                        f"but the calendar is deleted ({error})",
                    }
                ## Deleted after all.  The client cannot tell that from the
                ## response, so it has to catch the error and check - which is
                ## what "ungraceful" means.
                behaviour = f"deleting {context} answers an error, but the calendar is deleted ({answer})"
                ## How long it took to go is a settle time like any other.
                self._sample_settle_delay(
                    "synchronous-write.delete-calendar",
                    waited,
                    f"a deleted calendar is still queryable for ~{waited}s",
                )
                return {"support": "ungraceful", "behaviour": behaviour}
            if waited >= self.checker.delay_probe_timeout:
                if gone is None:
                    ## Nothing was observed either way, so nothing is claimed.
                    return {
                        "support": "unknown",
                        "behaviour": (
                            f"deleting {context} keeps answering an error, and whether the calendar went "
                            f"away cannot be seen: this server auto-creates calendars on access, or a "
                            f"lookup got no answer ({error})"
                        ),
                    }
                if answer is None:
                    return {
                        "support": "unknown",
                        "behaviour": f"cannot test, deleting {context} got no answer from the server "
                        f"for ~{waited}s ({error})",
                    }
                return False
            time.sleep(1)
            waited += 1
            try:
                DAVObject.delete(cal)
            except (DAVError, OSError) as exc:
                if answer is None and not unanswered(exc):
                    answer = exc
                continue
            if answer is None:
                return {
                    "support": "unknown",
                    "behaviour": f"cannot test, deleting {context} got no answer from the server "
                    f"for ~{waited}s before it succeeded ({error})",
                }
            ## A retry did it, so the outcome is non-deterministic - which is
            ## what "fragile" says, and all it says: asking again a few times is
            ## what a client can do about it, not a diagnosis of why it failed.
            ## "quirk" would be the wrong word here, since a quirk goes through
            ## on the one request that was sent.
            return {
                "support": "fragile",
                "behaviour": f"deleting {context} raises for ~{waited}s before it succeeds ({answer})",
                "delay": waited,
            }

    def _calendar_gone(self, cal):
        """Is this calendar gone?  ``None`` where the server cannot say.

        Asks the calendar object we are holding rather than re-deriving a URL
        from the cal_id: a server that relocates a collection on creation
        (Zimbra, OX - see create-calendar.stable-url) keeps at best an alias
        there, so the cal_id answers a different question than the one asked.

        Gone is a 404 or 410, or whatever the server answered a lookup of a
        calendar that never existed with (Robur: 403).  Any other error, a
        500 say, does not show the calendar gone.

        ``None`` is the answer on a server that auto-creates a calendar on
        access, where every lookup succeeds and "still there" is therefore not
        an observation, where the lookup got no answer, and where it got an
        error that does not show the calendar gone.  Callers must not read that
        as "still there" - which is why this returns three values and not two.
        """
        if self.checker.features_checked.is_supported("create-calendar.auto"):
            return None
        try:
            cal.events()
        except (DAVError, OSError) as exc:
            answer = refusal_status(exc)
            return True if answer in (404, 410, getattr(self, "_missing_answer", 404)) else None
        return False

    def _run_check(self):
        ## This check is where the server's own write delay is measured, so it
        ## runs with the configured delay suspended - see
        ## ServerQuirkChecker.without_write_delay.  With the sleep in place the
        ## calendar has always materialised by the time the poll runs, and the
        ## two features the delay was configured because of come out "full".
        with self.checker.without_write_delay():
            self._probe_make_delete()
        ## The set-displayname behaviour can only be probed by creating a
        ## calendar with a name, so it is gated on create-calendar; when that is
        ## unsupported, the two set-displayname* features collapse under the
        ## create-calendar status.  But propfind.displayname is an ordinary
        ## PROPFIND that works on any existing calendar and has no checked parent
        ## to collapse under, so we must always probe it - against the freshly
        ## created probe calendar when we can, against an existing one otherwise.
        if self.takes_effect("create-calendar"):
            self._check_set_displayname()
        else:
            existing = self._find_existing_calendar()
            if existing is not None:
                self._probe_propfind_displayname(existing, name_was_set=False)
            else:
                self.set_feature(
                    "propfind.displayname",
                    {"support": "unknown", "behaviour": "no calendar available to probe"},
                )
        self._record_settle_delays()

    def _probe_free_namespace(self, cal_id, timeout=5, method=None):
        """Did the DELETE free up the calendar id for re-use?

        Called with a ``cal_id`` that ``_try_make_calendar`` has just created and
        deleted: re-creating it now answers the question inside this run.  A
        server that keeps the name reserved - Nextcloud moves the calendar to a
        trashbin that has to be emptied by hand - refuses that MKCALENDAR while
        still accepting a fresh id, and that difference is the whole signal.  So
        a failure is only reported as "not freed" when a fresh id succeeds; when
        neither works the server is refusing to create calendars for some
        unrelated reason and the feature is left unknown rather than blamed on
        the namespace.

        ``method`` is whatever created the calendar in the first place, and both
        the retry and the fresh-id control have to use it: a server that only
        answers MKCOL would otherwise be asked with MKCALENDAR here, fail for
        that reason alone, and be recorded as keeping the name reserved.
        """
        kwargs = {} if method is None else {"method": method}
        feature = "delete-calendar.free-namespace"
        ## takes_effect, not is_supported: neither a fragile delete nor an
        ## ungraceful one is evidence that deletion is unavailable - the
        ## calendar did go away - so the namespace question is still worth
        ## asking, and a re-creation that fails is reported as unknown below
        ## anyway.  Without this the probe self-skipped on every server graded
        ## fragile, which used to be an argument for grading a retryable delete
        ## 'quirk' instead of describing it accurately.
        if not self.takes_effect("delete-calendar"):
            self.set_feature(feature, {"support": "unknown", "behaviour": "cannot test, delete-calendar not supported"})
            return

        waited = 0
        while True:
            try:
                cal = self.checker.principal.make_calendar(cal_id=cal_id, **kwargs)
            except DAVError as e:
                last_error = e
            else:
                ## Freed - immediately, or after a short wait on a server that
                ## processes the delete asynchronously.  Either way the client
                ## can re-use the id.
                self.set_feature(feature, True)
                self._probe_delete_after_recreate(cal, cal_id, **kwargs)
                return
            if waited >= timeout:
                break
            time.sleep(1)
            waited += 1

        fresh_id = "testcalendar-" + str(uuid.uuid4())
        ## With the retries: this control is what decides between "the name is
        ## still reserved" and "this server is refusing creations for some
        ## unrelated reason", so a single unlucky attempt must not settle it.
        control, _attempts, _error = self.make_calendar_with_retries(fresh_id, **kwargs)
        if control is None:
            self.set_feature(
                feature,
                {
                    "support": "unknown",
                    "behaviour": f"cannot test, creating a calendar failed for both the deleted and a fresh cal_id ({last_error})",
                },
            )
        else:
            self._discard_calendar(fresh_id)
            self.set_feature(feature, False)

    def _probe_delete_after_recreate(self, cal, cal_id, **kwargs):
        """Can a calendar re-created on a just-deleted id be deleted again?

        This is the shape a client hits routinely - a test suite tearing its
        calendar down and making it again, a user who deletes a calendar and
        re-adds it - and it is *not* what the ordinary delete probe measures,
        where the id had never been in use.  Cyrus answers 500 to this DELETE
        for about a second while the previous delete settles, and deletes a
        fresh id cleanly every time - its delayed-delete path stamps the
        DELETED.* mailbox name with a whole-second timestamp, so two deletes
        of one name inside the same second collide:
        https://github.com/cyrusimap/cyrus-imapd/issues/6383

        The distinction used to be invisible, and worse than invisible: the
        probe wipes its fixed cal_id before creating it, so it fell into this
        case whenever a previous run had left a calendar behind, and the same
        command graded the same server 'quirk' one run and 'full' the next.

        ``cal`` is the re-created calendar the free-namespace probe is already
        holding, so the first attempt needs no calendar of its own; each
        further attempt costs one create/delete pair.  A verdict is recorded
        only where it is worse news than what the ordinary probe found - see
        record_worse - so this probe can never make a server look better than
        it was measured to be.
        """
        timeout = self.checker.delay_probe_timeout
        for attempt in range(self.RETRY_ATTEMPTS):
            if attempt:
                cal, attempts, error = self.make_calendar_with_retries(cal_id, **kwargs)
                if cal is None:
                    ## Re-creation stopped working; free-namespace has already
                    ## answered that question, and this probe has no verdict.
                    return
                if attempts > 1:
                    ## Creating it took more than one ask, which is a fragility
                    ## of creation and would otherwise go unreported: the
                    ## ordinary create probe has finished by now.
                    self.record_worse(
                        "create-calendar",
                        {
                            "support": "fragile",
                            "behaviour": f"creating a calendar failed {attempts - 1} time(s) before it succeeded ({error})",
                        },
                    )
            ## The collection has to be there before its deletion can be
            ## probed: on an asynchronous server a calendar that is merely not
            ## published yet looks exactly like one a failing DELETE removed.
            settled, waited = self._poll_calendar(cal=cal, timeout=timeout)
            if settled is not None:
                self._sample_settle_delay(
                    "synchronous-write.create-calendar",
                    waited,
                    f"a re-created calendar is not queryable until ~{waited}s after it was created",
                )
            if settled is None:
                ## Never turned up.  Not this probe's question - but it may yet
                ## turn up after we stop watching, so do not walk away from it.
                self._discard_calendar(cal_id, cal=cal)
                return
            verdict = self._probe_delete(settled, cal_id, context=self.RE_CREATED)
            if verdict is True:
                continue
            if verdict is False:
                ## Not "unsupported": the ordinary probe just watched this
                ## server delete a fresh calendar.  What is unreliable is
                ## re-using the name, and that is a fragility, not an absence.
                ## The delay is a lower bound - the probe stopped waiting, the
                ## server did not stop failing.
                verdict = {
                    "support": "fragile",
                    "behaviour": f"deleting {self.RE_CREATED} kept failing for the ~{timeout}s it was retried",
                    "delay": timeout,
                    "delay-is-lower-bound": True,
                }
            self.record_worse("delete-calendar", verdict)
            self._discard_calendar(cal_id, cal=settled)
            return

    def _discard_calendar(self, cal_id, cal=None):
        """Throw away a calendar that was created only to answer a probe.

        Pass ``cal`` whenever the caller is holding the calendar
        ``make_calendar()`` returned: a server that relocates a collection on
        creation (Zimbra, OX - see create-calendar.stable-url) keeps at best an
        alias at the requested cal_id, so re-deriving the URL from it can miss
        the very calendar this is meant to remove.

        Retries, because on a server with Cyrus's re-creation window the first
        DELETE of a just-created probe calendar is the one that fails - and a
        swallowed failure here leaks a calendar that makes the *next* run probe
        a different situation than this one did.
        """
        for attempt in range(self.RETRY_ATTEMPTS):
            cal = cal if cal is not None else self.checker.principal.calendar(cal_id=cal_id)
            if not self._calendar_is_accessible(cal):
                return
            try:
                DAVObject.delete(cal)
                return
            except Exception:
                if attempt + 1 < self.RETRY_ATTEMPTS:
                    time.sleep(1)

    def _remove_auto_created(self, cal) -> None:
        """Delete the calendar the create-calendar.auto lookup made, if it
        provably is that: listed under the probe's own cal_id, and empty.

        A server could as well map an unknown path onto a calendar that
        exists - one of the user's - and the lookup alone cannot tell the
        two apart.  Where in doubt it stays; its cal_id is in the sweep.
        """
        try:
            listed = any(
                unquote(urlsplit(str(other.url)).path).rstrip("/").rsplit("/", 1)[-1] == self.AUTO_CREATE_CAL_ID
                for other in self.checker.principal.calendars()
            )
            if listed and not list(cal.get_objects()):
                cal.delete()
        except Exception:
            pass

    def _probe_make_delete(self):
        try:
            cal = self.checker.principal.calendar(cal_id=self.AUTO_CREATE_CAL_ID)
            cal.events()
            self.set_feature("create-calendar.auto")
            self._remove_auto_created(cal)
        except DAVError as exc:
            ## Any DAV-level error (404 NotFound, 403 robur, ReportError, or the
            ## 500 some servers return) just means the non-existent calendar was
            ## not auto-created.  Catch the DAVError base class so a 500 doesn't
            ## escape and abort the rest of the make/delete probing below - nor
            ## a 503, which says nothing either way.
            if refusal_status(exc) is None:
                self.set_feature("create-calendar.auto", {"support": "unknown", "behaviour": f"cannot test ({exc})"})
            else:
                self.set_feature("create-calendar.auto", False)
                ## How this server says a calendar is not there, which is what
                ## shows a deleted one gone (see _calendar_gone)
                self._missing_answer = refusal_status(exc)

        ## Check on "no_default_calendar" flag
        try:
            cals = self.checker.principal.calendars()
            calname = cals[0].get_display_name()
            self.set_feature("get-current-user-principal.has-calendar", True)
        except Exception as exc:
            ## Graded in place: the make/delete probing below must go on
            if unanswered(exc):
                self.set_feature(
                    "get-current-user-principal.has-calendar",
                    {"support": "unknown", "behaviour": f"cannot test, no answer from the server ({exc})"},
                )
            else:
                self.set_feature("get-current-user-principal.has-calendar", False)

        ## _try_make_calendar creates the fixed cal_id and deletes it again, so
        ## re-creating that same id afterwards is what tells us whether the
        ## delete freed the namespace - see _probe_free_namespace.  (This used to
        ## be inferred from whether the fixed id could be created at all, i.e.
        ## from whether a *previous* run's leftover had been freed: no evidence
        ## at all on a first run, and any transient MKCALENDAR failure was
        ## recorded as "the namespace is not freed on delete".)
        ## A calendar sitting under our own stable cal_id before we start is
        ## evidence in its own right, and the only evidence available for a
        ## delay longer than we are willing to wait for.  A previous run created
        ## it, gave up polling, and so never came back to delete it - which means
        ## MKCALENDAR did take effect, just later than anyone watched.  Read it
        ## before _try_make_calendar wipes the id, or the evidence is destroyed
        ## before it is used.
        leftover = self._calendar_is_accessible(self.checker.principal.calendar(cal_id=self.MKDEL_CAL_ID))

        self._make_timed_out = False
        makeret = self._try_make_calendar(cal_id=self.MKDEL_CAL_ID)
        if makeret:
            self._probe_free_namespace(self.MKDEL_CAL_ID)
            return
        ## Only a creation that was *accepted and never materialised* is what a
        ## leftover explains.  A refused MKCALENDAR is a different failure, and
        ## the MKCOL retry below is the answer to it - short-circuiting here
        ## would report a server that simply wants MKCOL as a slow one.
        if leftover and self._make_timed_out:
            ## Creation "failed" this run too, but we know it does not really
            ## fail.  Reporting unsupported here would be wrong twice over: it
            ## mis-describes the server, and the two further cal_ids tried below
            ## would leak two more orphans on a server that is merely slow.
            timeout = self.checker.delay_probe_timeout
            self.set_feature("create-calendar")
            self._sample_settle_delay(
                "synchronous-write.create-calendar",
                timeout,
                f"a new calendar takes longer than the {timeout}s polled for "
                f"(a calendar from a previous run was found, so MKCALENDAR does take effect)",
                **{"delay-is-lower-bound": True},
            )
            _cannot = "cannot test, the calendar did not materialise within the timeout"
            self.set_feature("delete-calendar", {"support": "unknown", "behaviour": _cannot})
            self.set_feature("delete-calendar.free-namespace", {"support": "unknown", "behaviour": _cannot})
            return
        features = self.checker.features_checked
        if (
            leftover
            and not features.is_supported("create-calendar.auto")
            and features.is_supported("delete-calendar", str) == "unsupported"
        ):
            ## A previous run made the calendar at the fixed cal_id, and this
            ## run has just failed to delete it.  On such a server (Synology)
            ## the fresh cal_id below would stay for good, one more on every
            ## run, so the leftover is taken as the evidence that creation
            ## works.  Not where every cal_id answers (create-calendar.auto),
            ## and not on a delete merely unknown: there a calendar at the
            ## cal_id says nothing about an earlier run.
            self.set_feature("create-calendar")
            self._settle_unknown["synchronous-write.create-calendar"] = (
                "not timed: calendars cannot be deleted here, so the calendar a previous run made is used"
            )
            self.set_feature(
                "delete-calendar.free-namespace",
                {"support": "unknown", "behaviour": "cannot test, delete-calendar not supported"},
            )
            return
        ## The fixed cal_id could not be created at all; a fresh unique cal_id
        ## tells us whether calendar creation works in the first place.
        unique_id = "testcalendar-" + str(uuid.uuid4())
        makeret = self._try_make_calendar(cal_id=unique_id)
        if makeret:
            ## Creation works, so the fixed id is what the server objects to.
            ## Do NOT ask the namespace question about that id: this run never
            ## created it, so it never deleted it either, and re-creating it
            ## now only reports whether a *previous* run's leftover has been
            ## freed - the very inference this probe exists to stop making.
            ## The fresh id, on the other hand, was just created and deleted by
            ## _try_make_calendar, so it can answer the question properly.
            self._probe_free_namespace(unique_id)
            return
        makeret = self._try_make_calendar(cal_id=unique_id, method="mkcol")
        if makeret:
            ## The fixed cal_id has only ever been tried with MKCALENDAR, which
            ## on this server fails by construction - so its failure says
            ## nothing about the namespace.  Create and delete it with MKCOL
            ## and ask the question properly.
            ##
            ## The delete-calendar gate is not a duplicate of the one inside
            ## _probe_free_namespace, however alike they read: this one is what
            ## stops the probe creating yet another calendar on a server that
            ## has just demonstrated it will not delete one.  Both ask the same
            ## question through takes_effect, so the rule lives in one place
            ## even though it is applied in two.
            if not self.takes_effect("delete-calendar"):
                self.set_feature(
                    "delete-calendar.free-namespace",
                    {"support": "unknown", "behaviour": "cannot test, delete-calendar not supported"},
                )
            elif self._try_make_calendar(cal_id=self.MKDEL_CAL_ID, method="mkcol"):
                self._probe_free_namespace(self.MKDEL_CAL_ID, method="mkcol")
            else:
                self.set_feature(
                    "delete-calendar.free-namespace",
                    {
                        "support": "unknown",
                        "behaviour": "cannot test, the probe cal_id could not be created with MKCOL either",
                    },
                )
            ## Recorded last, because every _try_make_calendar above records a
            ## create-calendar verdict of its own and set_feature merges: a
            ## plain "full" landing on top of this node would leave
            ## quirk+"mkcol-required" as full+"mkcol-required", and the library
            ## selects MKCOL for exactly quirk+"mkcol-required" (see
            ## caldav.collection) - so it would go back to sending MKCALENDAR
            ## at a server that answers 405 to it.  Any worse support one of
            ## those probes found is kept; the behaviour text is what matters
            ## here and it has to survive either way.
            support = self.checker.features_checked.is_supported("create-calendar", str)
            self.set_feature(
                "create-calendar",
                {"support": support if is_worse(support, "quirk") else "quirk", "behaviour": "mkcol-required"},
            )
        else:
            self.set_feature("create-calendar", False)
            self.set_feature(
                "delete-calendar", {"support": "unknown", "behaviour": "cannot test, create-calendar not supported"}
            )
            self.set_feature(
                "delete-calendar.free-namespace",
                {"support": "unknown", "behaviour": "cannot test, create-calendar not supported"},
            )

    def _displayname_verdict_is_measurable(self):
        """Whether a "did the display name stick?" verdict means anything here.

        The probe answers that question by reading DAV:displayname back off the
        server's calendar listing.  On a server that does not serve the property
        (propfind.displayname unsupported or broken) no name can ever match, so
        a "did not stick" reading says nothing about set-displayname support -
        it only restates that the property is unreadable.
        """
        return self.checker._features_checked.is_supported("propfind.displayname", str) in ("full", "quirk")

    def _probe_propfind_displayname(self, cal, name_was_set=True):
        """Probe ``propfind.displayname`` against an existing calendar collection.

        Reading the ``DAV:displayname`` property is an ordinary PROPFIND on any
        collection - it does not require us to have created the calendar - so we
        can determine this even on servers that refuse calendar creation.

        ``name_was_set`` says whether *we* put a display name on this collection.
        On the fallback path we probe an arbitrary calendar of the user's, which
        may simply not have one - reading that back as "broken" would blame the
        server for the absence of a property nobody set.
        """
        try:
            ## Not get_display_name(): it reads with use_cached=True and may
            ## answer from the cache without issuing the PROPFIND this feature
            ## is about.
            fetched = cal.get_property(dav.DisplayName(), use_cached=False)
        except DAVError as e:
            ## The server answered, with an error.  Catchable, so "ungraceful".
            ## No answer is unknown, recorded here rather than raised: the
            ## caller has a probe calendar to delete.
            self.set_feature("propfind.displayname", graded_refusal(e, f"the PROPFIND fails ({{answer}}): {e}"))
            return
        except Exception as e:
            ## A dropped connection or a client-side failure says nothing about
            ## whether the server supports the property.
            self.set_feature("propfind.displayname", {"support": "unknown", "behaviour": str(e)})
            return
        if fetched is not None:
            self.set_feature("propfind.displayname", True)
        elif name_was_set:
            self.set_feature(
                "propfind.displayname",
                {"support": "broken", "behaviour": "PROPFIND returns no displayname value"},
            )
        else:
            self.set_feature(
                "propfind.displayname",
                {
                    "support": "unknown",
                    "behaviour": "the calendar probed has no display name set, so nothing could be read back",
                },
            )

    def _find_existing_calendar(self):
        """Return some existing calendar to probe read-only properties against.

        Prefer a user-configured test calendar (``--caldav-calendar``, exposed as
        the ``test-calendar.compatibility-tests`` name); otherwise fall back to
        the first calendar the principal exposes.  Returns None if none is found.
        """
        cal_info = self.checker.expected_features.is_supported("test-calendar.compatibility-tests", dict)
        name = cal_info.get("name") if isinstance(cal_info, dict) else None
        if name:
            try:
                cal = self.checker.principal.calendar(name=name)
                cal.get_display_name()  ## force a request so a missing calendar raises
                return cal
            except Exception:
                pass
        try:
            cals = self.checker.principal.calendars()
        except Exception:
            return None
        return cals[0] if cals else None

    def _check_set_displayname(self):
        """Deterministically probe display-name support and calendar-URL stability.

        Three things are checked:

        * ``create-calendar.set-displayname`` - does a display name given at
          creation time stick?
        * ``create-calendar.stable-url`` - after the calendar is created, is it
          still addressable at the *requested* cal_id URL, or did the server
          assign a different canonical URL?  We create with a UNIQUE display name,
          look the calendar up by that name to get its canonical URL, and compare
          the canonical URL's final path segment to the requested cal_id:

            - segment == cal_id  -> URL stable      (supported)
            - segment != cal_id  -> URL not stable  (unsupported)

          The same server-agnostic comparison covers both known offenders with no
          special-casing: Zimbra relocates the collection to a display-name-derived
          path, and OX hands out an opaque ``cal://0/NNN`` (base64-segment)
          canonical URL.  In both cases the canonical segment differs from the
          requested cal_id, so both report ``unsupported`` and the consuming
          library is expected to adopt the canonical URL after creation.
        * ``propfind.displayname`` - can DAV:displayname be read back via PROPFIND?

        Zimbra quirks deliberately NOT probed here (each could merit its own
        dedicated probe one day; mirrored in the ``zimbra_8_8`` and
        ``zimbra_10_1`` entries of caldav's ``compatibility_hints.py``):

        * The calendar URL only becomes unstable when a display name is supplied
          at creation - a nameless MKCALENDAR stays put at the requested cal_id.
          That is *why* this probe must create *with* a name to observe the
          instability at all.
        * Even when the calendar *collection* is reachable at the requested cal_id
          (Zimbra keeps a collection-level alias there, answering PROPFIND/REPORT),
          child object resources under it are NOT: a GET on
          ``.../<cal_id>/<uid>.ics`` 404s while the object is only retrievable
          under the canonical relocated URL.  So collection reachability at the
          cal_id is a misleading signal for URL stability - we compare canonical
          URLs instead, and the library must re-point to the canonical URL so that
          later object operations resolve.
        """
        cal_id = "caldav-server-checker-displayname-test"
        unique_name = "csc-displayname-" + str(uuid.uuid4())

        def _segment(cal):
            return str(cal.url).rstrip("/").rsplit("/", 1)[-1]

        def _find_by_displayname(name):
            try:
                cals = self.checker.principal.calendars()
            except Exception:
                return None
            for c in cals:
                try:
                    if c.get_display_name() == name:
                        return c
                except Exception:
                    pass
            return None

        def _calendar_urls():
            """Canonical URLs of every calendar the principal lists, or None.

            None means the listing itself failed - which is not evidence about
            any URL, and must not be read as "no other URL exists".
            """
            try:
                return {str(c.url).rstrip("/") for c in self.checker.principal.calendars()}
            except Exception:
                return None

        def _cleanup():
            try:
                self.checker.principal.calendar(cal_id=cal_id).delete()
            except Exception:
                pass
            leftover = _find_by_displayname(unique_name)
            if leftover is not None:
                try:
                    leftover.delete()
                except Exception:
                    pass

        ## clean slate
        _cleanup()

        def _fallback_displayname(reason):
            ## We can't probe the set-displayname behaviour (which requires
            ## creating a usable calendar with a name) - those two features
            ## collapse under the parent create-calendar status.  But reading
            ## DAV:displayname is an ordinary PROPFIND, so we can still probe
            ## propfind.displayname against an existing calendar.
            ## (propfind.displayname has no checked parent, so it must be set
            ## explicitly either way, or the post-check assertion in run_check()
            ## trips on it.)
            unknown = {"support": "unknown", "behaviour": reason}
            self.set_feature("create-calendar.set-displayname", unknown)
            self.set_feature("create-calendar.stable-url", unknown)
            existing = self._find_existing_calendar()
            if existing is not None:
                self._probe_propfind_displayname(existing, name_was_set=False)
            else:
                self.set_feature("propfind.displayname", unknown)

        ## Snapshot the collection list before creating, so a relocated calendar
        ## can be identified by its arrival even when the display name is no help.
        before_urls = _calendar_urls()

        probe, _attempts, _error = self.make_calendar_with_retries(cal_id=cal_id, name=unique_name)
        if probe is None:
            ## Couldn't create the probe calendar (e.g. a server that needs mkcol
            ## or refuses a name= at creation).
            _fallback_displayname("could not create probe calendar")
            return

        ## Wait for the calendar to materialise before reading anything off it
        ## (creation may be async, see _poll_calendar_accessible).  On Zimbra/OX
        ## the requested cal_id resolves as a collection-level alias, so this poll
        ## returns quickly even when the *canonical* URL is elsewhere.
        probe_cal, waited = self._poll_calendar(cal_id=cal_id)
        if probe_cal is not None:
            self._sample_settle_delay(
                "synchronous-write.create-calendar",
                waited,
                f"a new calendar is not queryable until ~{waited}s after it was created",
            )

        ## Locate the calendar by the unique display name to discover its
        ## *canonical* URL - this is where the server really put it, and the only
        ## reliable signal for URL stability (the cal_id alias is not, see the
        ## docstring's Zimbra quirks).
        located = _find_by_displayname(unique_name)

        if located is None:
            ## The name was not found under any calendar.  Either creation never
            ## materialised, or the display name did not stick.
            if probe_cal is None:
                _fallback_displayname("probe calendar did not become queryable")
                ## set-displayname is genuinely unprobed, but stable-url is not:
                ## the calendar was created and the requested cal_id does not
                ## resolve, which is what an unstable URL looks like from here.
                self.set_feature(
                    "create-calendar.stable-url",
                    {
                        "support": "unsupported",
                        "behaviour": "the calendar was created, but the requested cal_id never became reachable",
                    },
                )
                _cleanup()
                return
            ## cal_id is reachable but the name is not retained, so the name is
            ## no route to the canonical URL.  Rather than inferring stability
            ## from two named servers' habits, look for a collection that arrived
            ## since the snapshot: that is where the server actually put it.
            self._probe_propfind_displayname(probe_cal)
            if self._displayname_verdict_is_measurable():
                self.set_feature("create-calendar.set-displayname", False)
            else:
                ## The name could not be read back at all, so "it did not stick"
                ## is not something this probe actually observed.
                self.set_feature(
                    "create-calendar.set-displayname",
                    {
                        "support": "unknown",
                        "behaviour": "DAV:displayname is not readable on this server, so the name could not be verified",
                    },
                )
            after_urls = _calendar_urls()
            arrived = (after_urls - before_urls) if (after_urls is not None and before_urls is not None) else set()
            relocated = [u for u in arrived if u.rsplit("/", 1)[-1] != cal_id]
            if relocated:
                self.set_feature(
                    "create-calendar.stable-url",
                    {
                        "support": "unsupported",
                        "behaviour": f"the calendar was created at a different URL ({relocated[0]})",
                    },
                )
            else:
                ## Reachable at the requested cal_id, and nothing indicates it is
                ## served anywhere else.  That is the stable case.
                self.set_feature("create-calendar.stable-url", True)
            _cleanup()
            return

        try:
            ## The name stuck.  Read DAV:displayname off the located calendar and
            ## decide stability purely by comparing its canonical URL segment to
            ## the requested cal_id - identical handling for stable servers,
            ## Zimbra (display-name-derived segment) and OX (opaque base64 segment).
            self._probe_propfind_displayname(located)
            self.set_feature("create-calendar.set-displayname", True)
            if _segment(located) == cal_id:
                self.set_feature("create-calendar.stable-url", True)
            else:
                self.set_feature(
                    "create-calendar.stable-url",
                    {
                        "support": "unsupported",
                        "behaviour": (
                            f"the created calendar's canonical URL segment is "
                            f"{_segment(located)!r}, not the requested {cal_id!r}; "
                            "clients must adopt the canonical URL after creation"
                        ),
                    },
                )
        finally:
            _cleanup()


class PrepareCalendar(Check):
    """
    This "check" doesn't check anything, but ensures the calendar has some known events
    """

    depends_on = {CheckMakeDeleteCalendar}
    features_to_be_checked = {
        "save-load.event.recurrences",
        "save-load.event.recurrences.count",
        "save-load.event.recurrences.exception",
        "search.recurrences.exception.in-calendar-data",
        "save-load.todo.recurrences",
        "save-load.todo.recurrences.count",
        "save-load.event",
        "save-load.todo",
        "save-load.todo.mixed-calendar",
        "save-load.journal",
        "save-load.journal.mixed-calendar",
        "save-load.get-by-url",
        "save-load.stable-url",
        "url.encode-at.identity",
        "url.encode-at.literal.object",
        "url.encode-at.literal.collection",
        "url.encode-at.literal.principal",
        "url.encode-at.encoded",
    }

    def _find_or_create_calendar(self, cal_id, name, test_cal_info):
        """Find or create the main test calendar; set up self.checker.calendar.

        Records ``checker.calendar_was_created`` so cleanup() knows whether it may
        delete the whole calendar.  A calendar found by user-supplied display name
        (``--caldav-calendar``) is a real user calendar we must never delete; a
        calendar found under our own ``cal_id`` is a leftover from a previous run
        that we own, and a freshly created calendar is ours too.
        """
        user_specified = "name" in test_cal_info
        try:
            if user_specified:
                calendar = self.checker.principal.calendar(name=name)
            else:
                calendar = self._own_calendar(cal_id)
            ## At least one out of those two will raise NotFoundError if calendar doesn't exist
            calendar.get_display_name()
            calendar.events()
            ## Found an existing calendar: we own it (safe to delete) only when it
            ## lives under our cal_id, not when the user pointed us at it by name.
            self.checker.calendar_was_created = not user_specified
        except Exception:
            ## takes_effect, not is_supported: a creation graded fragile or
            ## ungraceful does create calendars, and aborting the whole run on
            ## it would report "this server cannot create calendars" about a
            ## server that can - see checks_base.takes_effect.
            if not self.takes_effect("create-calendar"):
                raise RuntimeError(
                    "Server does not support calendar creation and no existing test calendar was found. "
                    "Specify a calendar to use with --caldav-calendar <display-name>."
                )
            ## With the retries: this is the caller a fragile creation used to
            ## abort the run in, and surviving one unlucky MKCALENDAR is the
            ## whole point of grading a server fragile rather than unsupported.
            calendar, _attempts, error = self.make_calendar_with_retries(cal_id=cal_id, name=name)
            if calendar is None:
                raise error if error is not None else RuntimeError(f"could not create the test calendar {cal_id}")
            self.checker.calendar_was_created = True
            ## Some servers (Infomaniak/SabreDAV) create calendars asynchronously:
            ## the collection 404s for a few seconds after MKCALENDAR returns.
            ## Wait for it to materialise before the fixture-loading checks start
            ## using it (CheckMakeDeleteCalendar already detected this and recorded
            ## it on synchronous-write.create-calendar).  Poll the object
            ## make_calendar() handed back rather than re-resolving the cal_id -
            ## the created calendar does not necessarily live there (see
            ## create-calendar.stable-url).
            self._poll_calendar(cal=calendar)

        self.checker.calendar = calendar
        self.checker.tasklist = calendar
        self.checker.journallist = calendar

    ## UID of the object _own_calendar writes to tell a ghost from a calendar;
    ## the csc_ prefix keeps it inside the cleanup sweep should the run die.
    GHOST_PROBE_UID = "csc_ghost_probe"

    def _own_calendar(self, cal_id, component=Event):
        """The calendar an earlier run left under one of our cal_ids.

        Raises NotFoundError when there is none, and also for a ghost.  Zimbra
        10 relocates a calendar created with a display name, and for a while
        after the relocated calendar is deleted the old path still resolves -
        to an empty calendar, absent from the listing, answering 500 to every
        PUT.  A DELETE of it changes nothing, but a MKCALENDAR at the cal_id
        replaces it.

        A calendar the principal lists, by path or by display name, is used as
        listed: where the cal_id is a ghost, the listed one is the live one.
        One that is not listed - or whose listing fails - is put to a write of
        ``component``, and is a ghost only when that fails, so a calendar that
        works is never replaced, whatever the server's listing says.
        """
        calendar = self.checker.principal.calendar(cal_id=cal_id)
        name = calendar.get_display_name()
        listed = self._listed_calendar(calendar, name)
        if listed is not None:
            return listed
        try:
            probe = calendar.save_object(
                component, uid=self.GHOST_PROBE_UID, summary="ghost probe", dtstart=datetime.now(utc)
            )
        except Exception as e:
            raise NotFoundError(f"{calendar.url} answers, but is not listed and refuses a write: {e}") from e
        with contextlib.suppress(Exception):
            probe.delete()
        return calendar

    def _listed_calendar(self, calendar, name):
        """The calendar the principal lists at ``calendar``'s path, or else
        under display name ``name``; None when there is none or the listing
        fails.  A listed calendar whose name cannot be read is skipped."""
        try:
            listed = list(self.checker.principal.calendars())
        except Exception:
            return None

        def path(cal):
            return unquote(urlsplit(str(cal.url)).path).rstrip("/")

        for other in listed:
            if path(other) == path(calendar):
                return calendar
        if name:
            for other in listed:
                try:
                    if other.get_display_name() == name:
                        return other
                except Exception:
                    continue
        return None

    def _prepare_task_calendar(self, cal_id, name, add_if_not_existing):
        """Handle task calendar setup and save-load.todo / save-load.todo.mixed-calendar features."""
        base = self.checker.fixture_base_year
        try:
            task_with_dtstart = add_if_not_existing(
                Todo,
                summary="task with a dtstart",
                uid="csc_simple_task1",
                dtstart=date(base, 1, 7),
            )
            task_with_dtstart.load()
            self.set_feature("save-load.todo")
            self.set_feature("save-load.todo.mixed-calendar")
        except Exception as mixed_exc:
            ## A save nobody answered says nothing about the mixed calendar,
            ## but the setup goes on in a calendar of its own all the same
            mixed = self._mixed_calendar(mixed_exc)
            try:
                tasklist = self._configured_task_list()
            except DAVError as e:
                ## answer-checked: only unknown is graded; checker.tasklist stays
                ## the event calendar
                self.set_feature(
                    "save-load.todo",
                    {"support": "unknown", "behaviour": f"cannot test, the configured task list was not found ({e})"},
                )
                return False
            if tasklist is None:
                try:
                    tasklist = self._own_calendar(f"{cal_id}_tasks", Todo)
                    tasklist.todos()
                except Exception:
                    tasklist = self.checker.principal.make_calendar(
                        cal_id=f"{cal_id}_tasks",
                        name=f"{name} - tasks",
                        supported_calendar_component_set=["VTODO"],
                    )
            self.checker.tasklist = tasklist
            try:
                task_with_dtstart = add_if_not_existing(
                    Todo,
                    summary="task with a dtstart",
                    uid="csc_simple_task1",
                    dtstart=date(base, 1, 7),
                )
            except DAVError as e:
                self.set_feature("save-load.todo", self._todo_refused(e, mixed_exc, tasklist))
                return False

            task_with_dtstart.load()
            self.set_feature("save-load.todo")
            self.set_feature("save-load.todo.mixed-calendar", mixed)
        return True

    def _configured_task_list(self):
        """The task list the configuration names, or None.

        A server may take tasks only in a task list made outside CalDAV - on
        Bedework 5 every calendar a client creates is VEVENT-only.  The
        ``tasks`` key of ``test-calendar.compatibility-tests`` names one, by
        ``cal_id``, ``cal_url`` or ``name`` (as ``principal.calendar()``
        takes them).  The tester stores its task fixtures there and never
        deletes it; see ``ServerQuirkChecker.configured_task_list``.
        """
        lookup = self.checker.configured_task_list_lookup()
        if not lookup:
            return None
        tasklist = self.checker.principal.calendar(**lookup)
        self.checker.configured_task_list = tasklist
        return tasklist

    def _todo_refused(self, exc, mixed_exc, tasklist):
        """``save-load.todo`` where the task calendar refused a task with
        ``exc``, after the event calendar refused it with ``mixed_exc``.

        A failed save is ``ungraceful``.  But where the calendar made for
        tasks reports a component set without VTODO - the server ignored the
        restriction it was asked for, as Bedework 5 does - no calendar a
        client can make takes a VTODO.  That is not ``unsupported``: the
        server may take tasks in a task list it provides itself, or one made
        in its web UI, which the probe has no way to find.  So ``fragile``.
        It takes both saves refused by the server: one nobody answered says
        nothing about where a task may go.

        A task list the configuration names is ``unknown`` where it cannot be
        read or does not hold VTODO: the configuration is wrong, which says
        nothing about the server."""
        verdict = graded_refusal(exc, "saving a task is refused ({answer})")
        if verdict["support"] != "ungraceful" or refusal_status(mixed_exc) is None:
            return verdict
        components = reported_components(tasklist)
        if tasklist is self.checker.configured_task_list and (
            components is None or components and "VTODO" not in components
        ):
            problem = f"only holds {', '.join(components)}" if components else "could not be read - does it exist?"
            return {
                "support": "unknown",
                "behaviour": f"cannot test, the configured task list refuses a task ({refusal_status(exc)}) and {problem}",
            }
        if not components or "VTODO" in components:
            return verdict
        return {
            "support": "fragile",
            "behaviour": (
                "no calendar the tester can make takes a VTODO: the event calendar refuses one, and one asked "
                f"to hold VTODO only holds {', '.join(components)} (the requested component set is ignored) "
                f"and refuses it ({refusal_status(exc)}); a task list the server provides, or one made "
                "outside CalDAV, may still take tasks - name it under 'tasks' in "
                "test-calendar.compatibility-tests to have it used"
            ),
        }

    @staticmethod
    def _mixed_calendar(exc):
        """``save-load.*.mixed-calendar`` where saving to the event calendar
        raised ``exc``: unsupported, or unknown where nobody answered"""
        if unanswered(exc):
            return {"support": "unknown", "behaviour": f"cannot test, the save got no answer ({exc})"}
        return False

    def _prepare_journal_calendar(self, cal_id, name, add_if_not_existing):
        """Handle journal calendar setup and save-load.journal / save-load.journal.mixed-calendar features."""
        base = self.checker.fixture_base_year
        try:
            simple_journal = add_if_not_existing(
                Journal,
                summary="simple journal entry",
                uid="csc_simple_journal1",
                dtstart=date(base, 1, 11),
            )
            simple_journal.load()
            self.set_feature("save-load.journal")
            self.set_feature("save-load.journal.mixed-calendar")
        except Exception as mixed_exc:
            mixed = self._mixed_calendar(mixed_exc)
            journallist = None
            try:
                journallist = self._own_calendar(f"{cal_id}_journals", Journal)
                journallist.journals()
            except Exception:
                ## answer-checked: none there yet; making one is graded below
                try:
                    journallist = self.checker.principal.make_calendar(
                        cal_id=f"{cal_id}_journals",
                        name=f"{name} - journals",
                        supported_calendar_component_set=["VJOURNAL"],
                    )
                except Exception as exc:
                    self.set_feature(
                        "save-load.journal",
                        False
                        if refusal_status(exc) is not None
                        else {"support": "unknown", "behaviour": f"cannot test, no journal calendar ({exc})"},
                    )
                    journallist = None
            if journallist is not None:
                self.checker.journallist = journallist
                try:
                    simple_journal = add_if_not_existing(
                        Journal,
                        summary="simple journal entry",
                        uid="csc_simple_journal1",
                        dtstart=date(base, 1, 11),
                    )
                    simple_journal.load()
                    self.set_feature("save-load.journal")
                    self.set_feature("save-load.journal.mixed-calendar", mixed)
                except Exception as exc:
                    ## A caldav error or a lost connection is classified; the
                    ## client failing on what came back is graded as before
                    self.set_feature(
                        "save-load.journal",
                        graded_refusal(exc, "saving a journal fails ({answer})")
                        if isinstance(exc, (DAVError, OSError))
                        else "ungraceful",
                    )

    def _add_without_end(self, add_if_not_existing, **kwargs):
        """Add a VEVENT with neither DTEND nor DURATION, as RFC 5545 allows.

        iCloud refuses one (see CheckEventWithoutDtend), which must not end the
        setup: a refused all-day fixture gets the one-day DTEND RFC 5545 section
        3.6.1 implies, and the timed one, which no check reads, is skipped.  A
        gateway error or no answer is raised as before.
        """
        try:
            return add_if_not_existing(Event, **kwargs)
        except (DAVError, AuthorizationError) as exc:
            if refusal_status(exc) is None:
                raise
            if isinstance(kwargs["dtstart"], datetime):
                logging.warning("Server refused %s, an event without an end (%s); skipped", kwargs["uid"], exc)
                return None
            logging.warning("Server refused %s, an event without an end (%s); adding DTEND", kwargs["uid"], exc)
            return add_if_not_existing(Event, dtend=kwargs["dtstart"] + timedelta(days=1), **kwargs)

    def _store_recurrence_with_exception(self, calendar, add_if_not_existing, base):
        """Store a monthly event with one exception, and grade
        save-load.event.recurrences.exception on how it comes back.

        The server should keep the master and the exception VEVENT together as
        one calendar object resource.  Split into separate objects, or already
        expanded into more VEVENTs, client-side expansion goes wrong.

        Only what the server answered is graded: a PUT that fails without an
        answer (a dropped connection, a gateway) and a failed listing say
        nothing about the feature and are "unknown", with the reason.

        What is stored is read by a GET, as the listing is a search: Bedework
        3.10 and 5 leave the exception out of the calendar-data of a search
        while a GET has it.  The listing against the GET grades
        search.recurrences.exception.in-calendar-data.
        """
        feature = "save-load.event.recurrences.exception"
        in_search = "search.recurrences.exception.in-calendar-data"
        exception_uid = "csc_monthly_recurring_with_exception"
        try:
            add_if_not_existing(
                Event,
                f"""BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//tobixen//Caldav-Server-Tester//en_DK
BEGIN:VEVENT
UID:csc_monthly_recurring_with_exception
DTSTART:{base}0113T120000Z
DTEND:{base}0113T130000Z
DTSTAMP:20240429T181103Z
RRULE:FREQ=MONTHLY
SUMMARY:Monthly recurring with exception
END:VEVENT
BEGIN:VEVENT
UID:csc_monthly_recurring_with_exception
RECURRENCE-ID:{base}0213T120000Z
DTSTART:{base}0213T120000Z
DTEND:{base}0213T130000Z
DTSTAMP:20240429T181103Z
SUMMARY:February recurrence with different summary
END:VEVENT
END:VCALENDAR""",
            )
        except (DAVError, OSError) as e:
            self.set_feature(
                feature, graded_refusal(e, "a master VEVENT with an exception VEVENT is refused ({answer})")
            )
            self.set_feature(in_search, {"support": "unknown", "behaviour": "cannot test, the event was not stored"})
            return

        try:
            listing = calendar.events()
        except Exception as e:
            self.set_feature(
                feature, {"support": "unknown", "behaviour": f"cannot test, listing the calendar failed ({e})"}
            )
            self.set_feature(in_search, {"support": "unknown", "behaviour": "cannot test, the listing failed"})
            return

        def _uid(obj):
            ## The listing covers the whole test calendar: an object somebody
            ## else left there that does not parse is not ours to grade
            try:
                return obj.icalendar_component.get("UID")
            except Exception:
                return None

        def _vevents(obj):
            return len([c for c in obj.icalendar_instance.subcomponents if c.name == "VEVENT"])

        ours = [obj for obj in listing if _uid(obj) == exception_uid]
        if not ours:
            self.set_feature(
                feature, {"support": "unknown", "behaviour": "cannot test, the stored event is not in the listing"}
            )
            self.set_feature(in_search, {"support": "unknown", "behaviour": "cannot test, nothing listed"})
            return
        if len(ours) > 1:
            self.set_feature(
                feature,
                {
                    "support": "unsupported",
                    "behaviour": f"the exception is stored as a separate object ({len(ours)} objects with the UID)",
                },
            )
            self.set_feature(
                in_search, {"support": "unknown", "behaviour": "cannot test, the exception is stored apart"}
            )
            return

        listed = _vevents(ours[0])
        try:
            _load_by_get(ours[0])
        except Exception as e:
            self.set_feature(
                feature, {"support": "unknown", "behaviour": f"cannot test, a GET of the stored event failed ({e})"}
            )
            self.set_feature(in_search, {"support": "unknown", "behaviour": "cannot test, the GET failed"})
            return
        stored = _vevents(ours[0])
        if stored == 2:
            self.set_feature(feature)
        else:
            self.set_feature(
                feature,
                {
                    "support": "unsupported",
                    "behaviour": f"stored as one object with {stored} VEVENTs instead of 2",
                },
            )
            self.set_feature(in_search, {"support": "unknown", "behaviour": "cannot test, the exception is not stored"})
            return
        if listed == stored:
            self.set_feature(in_search)
        elif listed == 1:
            self.set_feature(
                in_search,
                {"support": "unsupported", "behaviour": "the calendar-data of a search holds the master only"},
            )
        else:
            self.set_feature(
                in_search,
                {
                    "support": "unsupported",
                    "behaviour": f"the calendar-data of a search holds {listed} VEVENTs where a GET has {stored}",
                },
            )

    def _create_test_events(self, calendar, cal_id, name, add_if_not_existing):
        """Create all the test event/task/journal objects in the calendar.

        All fixtures live in ``base`` (next calendar year, see :func:`_base_year`)
        so they stay inside the search window of sliding-window servers.  The
        relative month/day offsets are unchanged from when the fixtures lived in
        year 2000, so every fixture-dependent check keeps the same arithmetic -
        only the year differs.

        A server that cannot store a VTODO anywhere gets the task fixtures
        skipped, with save-load.todo graded and its children left to collapse
        under it; everything else is provisioned as usual.
        """
        base = self.checker.fixture_base_year
        ## Some servers have nowhere to put a VTODO at all: Bedework 5 answers
        ## "200 ok" for supported-calendar-component-set on MKCALENDAR,
        ## extended MKCOL and PROPPATCH alike and then ignores it, so every
        ## calendar a client can create is VEVENT-only and a VTODO PUT into it
        ## is 403.  _prepare_task_calendar then grades save-load.todo, the
        ## children collapse under that verdict, and the task fixtures below are
        ## skipped - events and journals are unaffected, and used to go
        ## unmeasured along with them.
        todo_ok = self._prepare_task_calendar(cal_id, name, add_if_not_existing)

        self._prepare_journal_calendar(cal_id, name, add_if_not_existing)

        simple_event = add_if_not_existing(
            Event,
            summary="simple event with a start time and an end time",
            uid="csc_simple_event1",
            dtstart=datetime(base, 1, 1, 12, 0, 0, tzinfo=utc),
            dtend=datetime(base, 1, 1, 13, 0, 0, tzinfo=utc),
        )
        simple_event.load()
        self.set_feature("save-load.event")

        non_duration_event = self._add_without_end(
            add_if_not_existing,
            summary="event with a start time but no end time",
            uid="csc_simple_event2",
            dtstart=datetime(base, 1, 2, 12, 0, 0, tzinfo=utc),
        )

        one_day_event = self._add_without_end(
            add_if_not_existing,
            summary="event with a start date but no end date",
            uid="csc_simple_event3",
            dtstart=date(base, 1, 3),
        )

        two_days_event = add_if_not_existing(
            Event,
            summary="event with a start date and end date",
            uid="csc_simple_event4",
            dtstart=date(base, 1, 4),
            dtend=date(base, 1, 6),
        )

        event_with_categories = add_if_not_existing(
            Event,
            summary="event with categories",
            uid="csc_event_with_categories",
            categories="hands,feet,head",
            dtstart=datetime(base, 1, 7, 12, 0, 0),
            dtend=datetime(base, 1, 7, 13, 0, 0),
        )

        event_with_class = add_if_not_existing(
            Event,
            summary="event with confidential class",
            uid="csc_event_with_class",
            dtstart=datetime(base, 1, 16, 12, 0, 0, tzinfo=utc),
            dtend=datetime(base, 1, 16, 13, 0, 0, tzinfo=utc),
            class_="CONFIDENTIAL",
        )

        event_with_duration = add_if_not_existing(
            Event,
            summary="event with duration instead of dtend",
            uid="csc_event_with_duration",
            dtstart=datetime(base, 1, 17, 12, 0, 0, tzinfo=utc),
            duration=timedelta(hours=1),
        )

        ## Every task fixture is skipped when there is nowhere to store a VTODO;
        ## see todo_ok above.  A check that consumes them has nothing to find,
        ## so what it would grade has to collapse under an ungood todo verdict
        ## rather than be read off an empty search.
        if todo_ok:
            task_with_due = add_if_not_existing(
                Todo,
                summary="task with a due date",
                uid="csc_simple_task2",
                due=date(base, 1, 8),
            )

            task_with_dtstart_and_due = add_if_not_existing(
                Todo,
                summary="task with a dtstart time and due time",
                uid="csc_simple_task3",
                dtstart=datetime(base, 1, 9, 12, 0, 0, tzinfo=utc),
                due=datetime(base, 1, 9, 13, 0, 0, tzinfo=utc),
            )

            ## Task with DTSTART + DURATION (no DUE): used by CheckOpenTimeRangeSearch
            ## for two tests:
            ## 1. Duration overlap: DTSTART=<base>-01-18T12:00Z, DURATION=PT2H → ends at 14:00Z.
            ##    Searches overlapping the interval [12:00, 14:00] should return this task.
            ##    RFC4791 section 9.9: VTODO overlaps [start, end] if DTSTART+DURATION > start.
            ## 2. Open-start filtering: DTSTART=<base>-01-18 is after end=<base>-01-15, so this
            ##    task must NOT be returned by an end-only search with end=<base>-01-15.
            add_if_not_existing(
                Todo,
                summary="task with dtstart and duration (no due)",
                uid="csc_task_with_duration",
                dtstart=datetime(base, 1, 18, 12, 0, 0, tzinfo=utc),
                duration=timedelta(hours=2),
            )

        ## TODO: there are more variants to be tested - dtstart date and due date,
        ## only duration, no time spec at all, ...

        try:
            event_with_alarm = add_if_not_existing(
                Event,
                summary="event with alarm",
                uid="csc_event_with_alarm",
                dtstart=datetime(base, 1, 10, 8, 0, 0, tzinfo=utc),
                dtend=datetime(base, 1, 10, 9, 0, 0, tzinfo=utc),
                alarm_trigger=timedelta(minutes=-15),
                alarm_action="DISPLAY",
            )
        except Exception:
            ## Some servers reject events with alarms or old dates
            logging.warning("Server rejected event with alarm")

        recurring_event = add_if_not_existing(
            Event,
            summary="monthly recurring event",
            uid="csc_monthly_recurring_event",
            rrule={"FREQ": "MONTHLY"},
            dtstart=datetime(base, 1, 12, 12, 0, 0, tzinfo=utc),
            dtend=datetime(base, 1, 12, 13, 0, 0, tzinfo=utc),
        )
        recurring_event.load()
        self.set_feature("save-load.event.recurrences")

        ## All-day (VALUE=DATE) recurring event, used to test whether the server
        ## handles implicit recurrence for all-day events.  Uses a MONTHLY (not
        ## yearly) rrule so the second occurrence (<base>-03-01) stays close to the
        ## master (<base>-02-01) and inside sliding-window servers' search windows -
        ## a yearly rrule would put the second occurrence ~2 years out, outside
        ## e.g. OX's window, producing a false "broken for all-day events" verdict.
        self._add_without_end(
            add_if_not_existing,
            summary="monthly recurring all-day event",
            uid="csc_monthly_recurring_allday_event",
            rrule={"FREQ": "MONTHLY"},
            dtstart=date(base, 2, 1),
        )

        event_with_rrule_and_count = add_if_not_existing(
            Event,
            f"""BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//Example Corp.//CalDAV Client//EN
BEGIN:VEVENT
UID:csc_weeklymeeting
DTSTAMP:{base}0113T151313Z
DTSTART:{base}0120T140000Z
DTEND:{base}0120T150000Z
SUMMARY:Weekly meeting for three weeks
RRULE:FREQ=WEEKLY;COUNT=3
END:VEVENT
END:VCALENDAR""",
        )
        event_with_rrule_and_count.load()
        component = event_with_rrule_and_count.component
        rrule = component.get("RRULE", None)
        count = rrule and rrule.get("COUNT")
        self.set_feature("save-load.event.recurrences.count", count == [3])

        if todo_ok:
            try:
                recurring_task = add_if_not_existing(
                    Todo,
                    summary="monthly recurring task",
                    uid="csc_monthly_recurring_task",
                    rrule={"FREQ": "MONTHLY"},
                    dtstart=datetime(base, 1, 12, 12, 0, 0, tzinfo=utc),
                    due=datetime(base, 1, 12, 13, 0, 0, tzinfo=utc),
                )
                recurring_task.load()
                self.set_feature("save-load.todo.recurrences")
            except DAVError as exc:
                self.set_feature(
                    "save-load.todo.recurrences", graded_refusal(exc, "saving a recurring task fails ({answer})")
                )

            try:
                task_with_rrule_and_count = add_if_not_existing(
                    Todo,
                    f"""BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//Example Corp.//CalDAV Client//EN
BEGIN:VTODO
UID:csc_recurring_count_task
DTSTAMP:{base}0113T151313Z
DTSTART:{base}0119T065500Z
STATUS:NEEDS-ACTION
DURATION:PT10M
SUMMARY:Weekly task to be done three times
RRULE:FREQ=WEEKLY;BYDAY=MO;COUNT=3
CATEGORIES:CHORE
PRIORITY:3
END:VTODO
END:VCALENDAR""",
                )
                task_with_rrule_and_count.load()
                component = task_with_rrule_and_count.component
                rrule = component.get("RRULE", None)
                count = rrule and rrule.get("COUNT")
                self.set_feature("save-load.todo.recurrences.count", count == [3])
            except DAVError as exc:
                self.set_feature(
                    "save-load.todo.recurrences.count",
                    graded_refusal(exc, "saving a recurring task with COUNT fails ({answer})"),
                )

        self._store_recurrence_with_exception(calendar, add_if_not_existing, base)

        ## A second recurrence-with-exception event, identical in shape to the one
        ## above but additionally carrying SEQUENCE on both the master and the
        ## override - as real-world clients (e.g. Thunderbird) always do.  Some
        ## servers (observed on Stalwart) only suppress the exception-overridden
        ## occurrence during server-side expand when SEQUENCE is *absent*; with
        ## SEQUENCE present they return both the original occurrence and the
        ## override.  CheckRecurrenceSearch uses this fixture to detect that and
        ## downgrade search.recurrences.expanded.exception to "fragile".
        ## Placed on the 14th so its occurrences never collide with the
        ## SEQUENCE-less exception event (13th) or the plain recurring event (12th).
        try:
            add_if_not_existing(
                Event,
                f"""BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//tobixen//Caldav-Server-Tester//en_DK
BEGIN:VEVENT
UID:csc_monthly_recurring_with_exception_seq
DTSTART:{base}0114T120000Z
DTEND:{base}0114T130000Z
DTSTAMP:20240429T181103Z
SEQUENCE:1
RRULE:FREQ=MONTHLY
SUMMARY:Monthly recurring with exception (seq)
END:VEVENT
BEGIN:VEVENT
UID:csc_monthly_recurring_with_exception_seq
RECURRENCE-ID:{base}0214T120000Z
DTSTART:{base}0214T120000Z
DTEND:{base}0214T130000Z
DTSTAMP:20240429T181103Z
SEQUENCE:1
SUMMARY:February recurrence with different summary (seq)
END:VEVENT
END:VCALENDAR""",
            )
        except DAVError:
            pass

        self._create_olddate_probes()

    def _create_olddate_probes(self):
        """Create the persistent year-2000 probe objects.

        The reusable fixtures live in the near future (next year) so that
        sliding-window servers can see them, but a couple of checks still need
        an object that is *intentionally* far in the past, to detect whether the
        server hides far-past objects from search:

        * ``csc_olddate_event`` (2000-01-01) - used by
          ``search.time-range.event.old-dates`` and ``search.unlimited-time-range``.
        * ``csc_olddate_task`` (2000-01-09) - used by
          ``search.time-range.todo.old-dates``.

        These are PUT unconditionally (idempotent overwrite by UID) rather than
        via the near-future reuse machinery, since they fall outside the fixture
        window and would never be matched there.  They are excluded from the
        comp-type reference sets by :func:`_filter_fixture_window`.
        """
        try:
            self.checker.calendar.save_object(
                Event,
                summary="old-date probe event (year 2000)",
                uid=OLDDATE_EVENT_UID,
                dtstart=datetime(2000, 1, 1, 12, 0, 0, tzinfo=utc),
                dtend=datetime(2000, 1, 1, 13, 0, 0, tzinfo=utc),
            )
        except Exception:
            logging.warning("Server rejected the year-2000 old-date probe event")
        try:
            self.checker.tasklist.save_object(
                Todo,
                summary="old-date probe task (year 2000)",
                uid=OLDDATE_TASK_UID,
                dtstart=datetime(2000, 1, 9, 12, 0, 0, tzinfo=utc),
                due=datetime(2000, 1, 9, 13, 0, 0, tzinfo=utc),
            )
        except Exception:
            logging.warning("Server rejected the year-2000 old-date probe task")

    def _check_get_by_url(self, calendar):
        """Check if GET requests to server-reported calendar object URLs work."""
        ## Tests the URL returned by the server (via PROPFIND/REPORT), not the
        ## client-constructed PUT URL - some servers (e.g. Zimbra) accept PUTs
        ## to client URLs but return different URLs that fail on GET.
        try:
            server_event = calendar.object_by_uid("csc_simple_event1")
            r = self.client.request(str(server_event.url))
            status = require_answered_status(r.status, "a GET of the object's URL")
            self.set_feature("save-load.get-by-url", status != 404)
        except Exception:
            self.set_feature("save-load.get-by-url", None)

    def _encode_at_request(self, send):
        """Issue one encode-at probe request and triage what came back.

        Returns the response when the server answered affirmatively, ``False``
        when it said no, and ``None`` when it said nothing either way.  All
        four probe requests - the read, the PROPFIND, the PUT and the
        MKCALENDAR/MKCOL - go through here, because they used to each grow
        their own rule and the divergence is not cosmetic: "the server refuses
        a literal '@'" is copied into a server profile and makes the client
        rewrite every such URL from then on.

        * every 4xx is a miss, not only 404 - a server answering a
          percent-encoded path with ``400 Bad Request`` has still failed to
          resolve it;
        * a 5xx is not a miss: that is the server breaking, not the spelling
          failing, and so is a dropped connection, a timeout or a DNS failure,
          and rate limiting (429), the one 4xx that says nothing about the URL;
        * ``AuthorizationError`` (401/403) and ``NotFoundError`` are raised by
          the client *before* a response object exists, so they never show up
          as a status.  Both are misses - this suite documents servers (Robur)
          that answer 403 where others answer 404.
        """
        try:
            response = send()
        except (AuthorizationError, NotFoundError) as exc:
            ## ...unless a 401 on a session already logged in, which is no answer
            return False if refusal_status(exc) is not None else None
        except Exception:
            return None
        if response.status >= 500 or response.status == 429:
            return None
        if response.status >= 400:
            return False
        return response

    def _encode_at_ok(self, send):
        """``_encode_at_request`` reduced to True / False / None."""
        outcome = self._encode_at_request(send)
        return outcome if outcome is None or outcome is False else True

    def _resolved_uid(self, url):
        """Which probe object a GET on ``url`` reaches.

        Returns the UID found, ``False`` when the URL does not reach a probe
        object at all, and ``None`` when the request said nothing either way.

        Triaged by ``_encode_at_request``, with one addition the other three
        do not need: a 2xx only counts when the body actually carries one of
        the probe UIDs.  A server that answers 200 for any child path - the
        class this suite probes as ``non-existing-raises-not-found`` broken -
        would otherwise look like it resolved whatever we asked for.
        """
        response = self._encode_at_request(lambda: self.client.request(url))
        if response is None or response is False:
            return response
        try:
            body = to_local(response.raw)
        except Exception:
            return None
        for uid in ENCODE_AT_PROBE_UIDS:
            if uid in body:
                return uid
        return False

    def _probe_ical(self, uid, label, todo=False):
        """The one-event calendar the PUT-based probes store, in the fixture
        window; with ``todo``, a task due when the event would end."""
        year = self.checker.fixture_base_year
        component = "VTODO" if todo else "VEVENT"
        return (
            "BEGIN:VCALENDAR\r\n"
            "VERSION:2.0\r\n"
            f"PRODID:-//caldav-server-tester//{label} probe//EN\r\n"
            f"BEGIN:{component}\r\n"
            f"UID:{uid}\r\n"
            f"DTSTAMP:{year}0119T120000Z\r\n"
            f"DTSTART:{year}0119T120000Z\r\n"
            f"{'DUE' if todo else 'DTEND'}:{year}0119T130000Z\r\n"
            f"SUMMARY:{label} probe\r\n"
            f"END:{component}\r\n"
            "END:VCALENDAR\r\n"
        )

    def _put_probe_object(self, url, uid):
        """PUT an encode-at probe object at ``url``.

        ``True`` when the server took it, ``False`` when it refused it (the
        ownCloud shape this probe exists for), and ``None`` when the request
        said nothing either way - ``_encode_at_request`` draws that line.
        """
        ical = self._probe_ical(uid, "url.encode-at")
        return self._encode_at_ok(lambda: self.client.put(url, ical, {"Content-Type": "text/calendar; charset=utf-8"}))

    def _record_encode_at(self, *observations):
        """Write what the axes saw into the ``url.encode-at`` subfeatures.

        ``literal`` gets one key per axis.  That used to be merged like the
        other two, on the reasoning that the spelling of a path segment is
        decided well below whatever the segment happens to name, so no server
        would ever differ between the axes.  Stalwart does: it re-encodes an
        ``@`` in an object name and serves a calendar path under whichever
        spelling it was asked for.  Merged, that came out ``fragile``, which
        says "somewhere this does not work" and leaves the one consumer - the
        ownCloud home-set hack, which is about a *principal* path - no way to
        know whether the verdict was about the segment it cares about.

        ``identity`` and ``encoded`` stay shared, because no server has been
        seen to differ on them.  Where their axes disagree the result is
        ``fragile`` and a warning asking for a report: that report is what
        justified splitting ``literal``, and it is what would justify
        splitting either of these.  Splitting one on anything less would be
        modelling a distinction nobody has observed.

        A subfeature no axis observed is recorded ``unknown`` rather than
        filled in from a sibling - each has its own default, and compare()
        skips an unknown, so it says "not observed" and claims nothing.
        """
        observations = [o for o in observations if o is not None]
        prose = "; ".join(f"{o.axis}: {o.behaviour}" for o in observations if o.behaviour)
        self._record_encode_at_literal(observations)
        for name in ("identity", "encoded"):
            seen = [(o.axis, getattr(o, name)) for o in observations if getattr(o, name)]
            levels = {level for _, level in seen}
            if not levels:
                support, note = "unknown", prose
            elif len(levels) == 1:
                support, note = levels.pop(), prose
            else:
                ## A server that treats an '@' in an object name differently
                ## from one in a calendar id (or in a principal path) was
                ## expected never to turn up - the spelling of a path segment
                ## is normally decided in one place, well below whatever the
                ## segment happens to name.  One did, on the reachability of
                ## the literal spelling, and that is exactly why
                ## url.encode-at.literal now has per-axis children.  If this
                ## warning fires for identity or encoded, THAT is the same
                ## evidence for splitting those
                ## (url.encode-at.identity.object / .collection); until then
                ## the split would be modelling a distinction nobody has seen,
                ## and 'fragile' plus the behaviour text says what was observed
                ## without inventing a shape for it.
                disagreement = ", ".join(f"{axis} {level}" for axis, level in seen)
                support = "fragile"
                note = f"the axes disagree ({disagreement})"
                if prose:
                    note = f"{note}; {prose}"
                logging.warning(
                    "url.encode-at.%s: the axes disagree (%s). This was not expected to happen on any "
                    "real server - please report it, as it is the evidence needed to split this feature "
                    "into per-axis subfeatures. Recording 'fragile'.",
                    name,
                    disagreement,
                )
            node = {"support": support}
            if note:
                node["behaviour"] = note
            self.set_feature(f"url.encode-at.{name}", node)

    ## The three axes, in the order their subfeature keys are written.  Named
    ## here rather than taken from the observations, so that an axis which
    ## returned nothing at all still gets its "unknown" written: the checker
    ## asserts that every declared feature was set, and a silently absent key
    ## would read as "the default applies" rather than "nobody looked".
    ENCODE_AT_AXIS_KEYS = ("object", "collection", "principal")

    def _record_encode_at_literal(self, observations):
        """One ``url.encode-at.literal.<axis>`` per axis, no merging.

        An axis that reached no verdict records ``unknown`` and keeps its
        behaviour text, so the profile still says what was seen where nothing
        could be graded.
        """
        by_key = {o.key: o for o in observations if o.key}
        for key in self.ENCODE_AT_AXIS_KEYS:
            observation = by_key.get(key)
            support = observation.literal if observation is not None and observation.literal else "unknown"
            node = {"support": support}
            if observation is not None and observation.behaviour:
                node["behaviour"] = observation.behaviour
            self.set_feature(f"url.encode-at.literal.{key}", node)

    def _delete_probe(self, url, what):
        """Best-effort removal of a probe resource; a leftover is a warning, not a failure."""
        try:
            self.client.delete(url)
        except Exception:
            logging.warning("Could not delete the url.encode-at probe %s at %s", what, url)

    def _delete_probe_object(self, url):
        self._delete_probe(url, "object")

    ## ------------------------------------------------------------------
    ## Axis 1: an '@' in an object name
    ## ------------------------------------------------------------------

    def _probe_encode_at_object_identity(self, literal_url, encoded_url, encoded_resolved_first):
        """One resource, or two?  Writes a second object and sees what moves.

        PUTs a *second* object at the ``%40`` spelling of the same path and
        re-reads the literal one.  If the literal path now yields the second
        object the server aliases the two spellings; if it still yields the
        first they are two resources, and any client that rewrites one spelling
        into the other is silently writing to one and reading from the other.

        **Entered whether or not ``%40`` resolved to begin with**, and that is
        the whole point.  A conformant server - two spellings, two resources -
        answers 404 at ``%40`` for the simple reason that nothing was ever
        written there, which is indistinguishable from a server that cannot
        serve the encoded spelling at all.  Reading the first as the second is
        how the conformant case became unobservable: it fell through to the
        library default, which says the two spellings are one.  On the one
        class of server where that is wrong, the client was then told it could
        rewrite freely.  So the alias object is written either way, and what
        happens to it decides both axes:

        * the write lands and the literal path still holds the first object -
          two resources, and ``%40`` demonstrably resolves;
        * the write lands and the literal path now holds the second - one
          resource under two names;
        * the write is refused, and ``%40`` had not resolved before either -
          the encoded spelling is unusable, and identity is unobservable
          rather than "the same".

        ``encoded_resolved_first`` is whether ``%40`` served the object back
        before any of this: it is what separates "refused a second object"
        (identity unknown, encoded still fine) from "will not take an object at
        that spelling at all" (encoded unsupported).

        Cleans up after itself: the second object is deleted where it turned
        out to be a resource of its own, and the first is re-PUT where the
        server overwrote it, so the fixture survives either outcome.
        """
        both = "both spellings resolve" if encoded_resolved_first else "only the literal spelling resolved"
        alias_put = self._put_probe_object(encoded_url, ENCODE_AT_ALIAS_UID)
        if not alias_put:
            if alias_put is None:
                return _object_axis(
                    f"{both}, and the second probe object could not be PUT to the '%40' spelling, so it is unknown whether the two name the same resource",
                    literal="full",
                    encoded="full" if encoded_resolved_first else None,
                )
            if encoded_resolved_first:
                return _object_axis(
                    "both spellings resolve, but the server would not take a second object at the '%40' spelling, so it is unknown whether they name the same resource",
                    literal="full",
                    encoded="full",
                )
            return _object_axis(
                "the server serves an object under the literal '@' spelling and refuses to store one under '%40'",
                literal="full",
                encoded="unsupported",
            )

        landed = self._resolved_uid(encoded_url)
        literal_now = self._resolved_uid(literal_url)

        if landed != ENCODE_AT_ALIAS_UID:
            ## The second PUT went somewhere we cannot account for; say so
            ## rather than reading the literal path as evidence of anything.
            observation = _object_axis(
                f"{both}, but the second probe object did not turn up at the '%40' spelling it was PUT to",
                literal="full",
                encoded="full" if encoded_resolved_first else None,
            )
        elif literal_now == ENCODE_AT_ALIAS_UID:
            observation = _object_axis(
                "both spellings resolve and reach the same resource - lenient rather than conformant, but nothing a client has to work around",
                literal="full",
                encoded="full",
                identity="unsupported",
            )
        elif literal_now == ENCODE_AT_UID:
            ## Two objects, two spellings, each holding its own: the encoded
            ## spelling resolved here even if it had nothing to serve before.
            self._delete_probe_object(encoded_url)
            return _object_axis(
                "both spellings resolve and name two different resources, which is what RFC3986 says they are",
                literal="full",
                encoded="full",
                identity="full",
            )
        else:
            observation = _object_axis(
                f"{both}, but after writing to the '%40' spelling the literal one reached neither probe object",
                literal="full",
                encoded="full" if encoded_resolved_first else None,
            )

        ## Aliased (or undeterminable): the second PUT may have landed on the
        ## fixture itself, so put the original content back.
        self._put_probe_object(literal_url, ENCODE_AT_UID)
        return observation

    def _probe_encode_at_object(self, calendar):
        """The object axis: an ``@`` in the name of an ``.ics`` inside a calendar.

        *Reachability* - which spellings resolve at all.  RFC3986 section 3.3
        makes ``@`` a legal ``pchar``, so no producer has to encode it, yet
        servers disagree about whether the encoded spelling reaches the same
        path.  Probed by establishing the object at the literal ``@`` URL and
        GETting both spellings.

        *Identity* - when both resolve, whether they are one resource or two.
        Section 2.2 makes ``@`` reserved and section 6.2.2.2 licenses decoding
        only *unreserved* octets, so "two" is the conformant reading; a server
        that aliases them is being lenient.  This axis only matters because
        clients rewrite spellings - the library's ownCloud calendar-home-set
        heuristic does - and on a "two resources" server that rewriting means
        writing one object and reading another.  Probed by writing a second
        object at the ``%40`` spelling and re-reading the literal one.

        The probe PUTs its own objects rather than reusing a fixture, because
        the library's ``save_object()`` runs the UID through ``_quote_uid()``
        and would silently place it at the ``%40`` URL - leaving us comparing a
        spelling we never wrote to against one we did, which is how an earlier
        draft of this check could report "the client must encode" for a server
        that simply stores path segments verbatim.

        Not this probe's business: a server that stores the object under one
        spelling and later *reports* it under the other.  That is a flavour of
        ``save-load.stable-url`` and is probed there.
        """
        try:
            literal_url = str(calendar.url.join(ENCODE_AT_UID + ".ics"))
            encoded_url = str(calendar.url.join(quote(ENCODE_AT_UID) + ".ics"))

            ## Start from a known-empty pair of URLs.  An alias object left by
            ## an aborted run (or by a DELETE the server only pretended to
            ## honour) is otherwise read as "'%40' does not reach an object
            ## stored under a literal '@'" - which is false: '%40' plainly
            ## reached an object, just not the one this run wrote.
            self._delete_probe_object(encoded_url)
            self._delete_probe_object(literal_url)

            literal_put = self._put_probe_object(literal_url, ENCODE_AT_UID)
            if literal_put is None:
                return _object_axis("the PUT to the literal '@' path could not be completed")
            if not literal_put:
                ## The server would not create a resource at the literal
                ## spelling.  If it takes the encoded one instead, that alone
                ## is the actionable fact; we can say nothing about how a
                ## literally-stored resource would have behaved.
                encoded_put = self._put_probe_object(encoded_url, ENCODE_AT_UID)
                if encoded_put is None:
                    return _object_axis("the PUT to the '%40' path could not be completed")
                if not encoded_put:
                    return _object_axis("the server accepted the probe object under neither spelling")
                if self._resolved_uid(encoded_url) == ENCODE_AT_UID:
                    return _object_axis(
                        "the server refused a PUT to the literal '@' path and accepted the '%40' one",
                        literal="unsupported",
                        encoded="full",
                    )
                return _object_axis(
                    "the server refused the literal '@' path and did not serve back what it accepted under '%40'",
                )

            literal_uid = self._resolved_uid(literal_url)
            encoded_uid = self._resolved_uid(encoded_url)

            if literal_uid is None or encoded_uid is None:
                return _object_axis("the url.encode-at probe requests could not be completed")
            if literal_uid == ENCODE_AT_UID:
                ## Both resolve, or only the literal one - either way the
                ## question is now whether a write to '%40' is a write to the
                ## same resource, and that is the same experiment.
                return self._probe_encode_at_object_identity(
                    literal_url, encoded_url, encoded_resolved_first=encoded_uid == ENCODE_AT_UID
                )
            if encoded_uid == ENCODE_AT_UID:
                ## The PUT went to the literal path and only the encoded one
                ## serves it back: whatever the server did internally, '%40' is
                ## the spelling that reaches the object.
                return _object_axis(
                    "an object PUT to the literal '@' path is reachable only under '%40'",
                    literal="unsupported",
                    encoded="full",
                )
            ## Neither spelling served it back.  A write delay looks exactly
            ## like this, so this is not evidence that '@' paths are unusable -
            ## it is simply not an answer.
            return _object_axis(
                "the probe object was not reachable under either spelling after it was stored",
            )
        except Exception:
            return _object_axis("the url.encode-at object probe could not be carried out")

    ## ------------------------------------------------------------------
    ## Axis 2: an '@' in a calendar id
    ## ------------------------------------------------------------------

    def _propfind_resolves(self, url):
        """Whether a PROPFIND on ``url`` reaches a collection.

        ``True``/``False``/``None`` on ``_encode_at_request``'s terms.  A GET
        would not do here - plenty of servers answer 405 for a GET on a
        collection whether or not it exists.
        """
        return self._encode_at_ok(lambda: self.client.propfind(url, ENCODE_AT_PROPFIND_BODY, 0))

    def _mkcalendar_probe(self, url):
        """Create a probe calendar at exactly ``url``.

        ``True``/``False``/``None`` on ``_encode_at_request``'s terms.
        Issued straight at the URL rather than through ``make_calendar()``,
        which builds the path from a ``cal_id`` and would decide the spelling
        this probe is asking about.  MKCOL is used where
        ``create-calendar`` was probed as ``mkcol-required``: asking a server
        that only answers MKCOL with MKCALENDAR fails by construction and
        would be read as "it will not take a calendar at that spelling".
        """
        node = self.checker.features_checked.is_supported("create-calendar", return_type=dict)
        mkcol = isinstance(node, dict) and node.get("behaviour") == "mkcol-required"
        if mkcol:
            return self._encode_at_ok(lambda: self.client.mkcol(url, ENCODE_AT_MKCOL_BODY))
        return self._encode_at_ok(lambda: self.client.mkcalendar(url, ENCODE_AT_MKCALENDAR_BODY))

    def _delete_probe_collection(self, url):
        self._delete_probe(url, "calendar")

    def _probe_encode_at_collection_identity(self, literal_url, encoded_url):
        """One collection, or two?  Called with a calendar created at ``literal_url``.

        An object is stored in it and then asked for through the ``%40``
        spelling of the *collection* segment.  If it comes back, the two
        spellings are one collection and there is nothing more to establish.
        If it does not, that is not yet an answer: the encoded spelling may
        name a different collection which simply does not exist yet, or it may
        not resolve at all.  Creating a second calendar there separates the
        two, exactly as the second object PUT does on the object axis - and
        that disambiguation is needed on *every* path out of here, not only
        where the object was stored successfully.  A bare PROPFIND on ``%40``
        used to decide it where nothing could be stored, which made a
        conformant server (nothing has been created at ``%40``, so it 404s)
        and a merely slow one (the ``synchronous-write.create-calendar`` delay
        this suite already probes) come out ``encoded: unsupported``.

        A write that said nothing either way - a 5xx, a dropped connection -
        is not a refusal: the object may be there regardless, so it is asked
        for anyway, and an object that comes back through ``%40`` settles
        identity whatever the PUT thought of itself.
        """
        literal_obj = literal_url + ENCODE_AT_IN_COLLECTION_UID + ".ics"
        encoded_obj = encoded_url + ENCODE_AT_IN_COLLECTION_UID + ".ics"

        stored = self._put_probe_object(literal_obj, ENCODE_AT_IN_COLLECTION_UID)
        if stored is not False:
            seen = self._resolved_uid(encoded_obj)
            if seen == ENCODE_AT_IN_COLLECTION_UID:
                return _collection_axis(
                    "an object stored through the literal '@' spelling of the calendar path is served back through '%40' - one collection under two names",
                    literal="full",
                    encoded="full",
                    identity="unsupported",
                )
            if stored and seen is None:
                return _collection_axis(
                    "a calendar exists at the literal '@' path, but reading its contents through the '%40' spelling could not be completed",
                    literal="full",
                )

        ## Either nothing could be stored, or the object did not come back
        ## through '%40'.  Neither says yet that the encoded spelling fails:
        ## it may name a collection of its own that does not exist.
        missing = (
            "no object could be stored in it"
            if stored is False
            else (
                "storing an object in it could not be completed" if stored is None else "it does not serve that object"
            )
        )
        second = self._mkcalendar_probe(encoded_url)
        if second is None:
            return _collection_axis(
                f"a calendar exists at the literal '@' path and {missing} through '%40', and creating a calendar of its own there could not be completed",
                literal="full",
            )
        if not second:
            ## Refused - but "there is already a collection here" is a refusal
            ## too (RFC4918 makes that a 405), and it means the opposite of
            ## "this spelling does not work".  A PROPFIND separates the two:
            ## the only collection that can be there is the one just created
            ## under '@', so an answer means the spelling resolves after all.
            if self._propfind_resolves(encoded_url):
                return _collection_axis(
                    f"the '%40' spelling answers for the calendar created under '@' but {missing}, so it is unknown whether they name the same collection",
                    literal="full",
                    encoded="full",
                )
            return _collection_axis(
                "the '%40' spelling of the calendar path neither serves the contents of the calendar created under '@' nor accepts a calendar of its own",
                literal="full",
                encoded="unsupported",
            )

        if not stored:
            ## A calendar of its own was accepted at '%40', so that spelling
            ## works - but there is no object of ours in the first one to
            ## compare against, so identity stays out of reach.
            return _collection_axis(
                f"both spellings of the calendar path take a calendar of their own, but {missing}, so it is unknown whether they name the same collection",
                literal="full",
                encoded="full",
            )

        still_literal = self._resolved_uid(literal_obj)
        now_encoded = self._resolved_uid(encoded_obj)
        if still_literal is None or now_encoded is None:
            return _collection_axis(
                "a calendar was created at both spellings of the path, but reading them back could not be completed",
                literal="full",
                encoded="full",
            )
        if now_encoded == ENCODE_AT_IN_COLLECTION_UID:
            ## The second MKCALENDAR was accepted and yet the object written
            ## through the first spelling shows up through the second: the
            ## server took the request as naming the collection it already had.
            return _collection_axis(
                "a second calendar was accepted at the '%40' spelling, but it serves the object stored through '@' - one collection under two names",
                literal="full",
                encoded="full",
                identity="unsupported",
            )
        if still_literal == ENCODE_AT_IN_COLLECTION_UID:
            return _collection_axis(
                "the two spellings of the calendar path are two separate collections, each holding its own objects",
                literal="full",
                encoded="full",
                identity="full",
            )
        return _collection_axis(
            "a calendar was created at both spellings of the path, but the object stored in the first one was gone afterwards",
            literal="full",
            encoded="full",
        )

    def _probe_encode_at_collection(self):
        """The collection axis: an ``@`` in a calendar id rather than an object name.

        This is the shape the feature exists for.  The ownCloud/Nextcloud
        calendar-home-set the library has a workaround for is
        ``/remote.php/dav/calendars/user@example.com/`` - a *collection*
        segment carrying an email address - and a server may route that quite
        differently from an ``.ics`` file name, which is all the object axis
        can speak for.

        Creates a calendar of its own rather than looking at the real
        calendar-home-set, because the question is what the server does with a
        spelling *the client chose*, and because the home-set is not ours to
        experiment on.  Returns ``None`` when there is nothing to be learnt:
        no principal, or a server that cannot create and delete calendars, in
        which case the probe would either fail by construction or leak a
        calendar it cannot clean up.
        """
        if self.feature_ungood("create-calendar") or self.feature_ungood("delete-calendar"):
            return _collection_axis(
                "not probed: the server does not support creating and deleting calendars, so a probe calendar could not be made and cleaned up"
            )
        try:
            home = self.checker.principal.calendar_home_set.url
            literal_url = str(home.join(ENCODE_AT_CAL_ID + "/"))
            encoded_url = str(home.join(quote(ENCODE_AT_CAL_ID) + "/"))
        except Exception:
            return None
        if literal_url == encoded_url:
            ## Nothing to compare - the two spellings came out the same, so
            ## whatever built them normalised one into the other.
            return None

        try:
            ## Clear both spellings first, for the same reason the object axis
            ## does: a calendar left at '%40' by an aborted run would be read
            ## as the encoded spelling resolving on its own.
            self._delete_probe_collection(encoded_url)
            self._delete_probe_collection(literal_url)

            made = self._mkcalendar_probe(literal_url)
            if made is None:
                ## A 5xx or a dropped connection may well have created the
                ## collection anyway; every other exit from here deletes both
                ## spellings, and this one used to leak a calendar with an '@'
                ## in its name into the user's account.
                self._delete_probe_collection(literal_url)
                return _collection_axis("creating a calendar at the literal '@' path could not be completed")
            if not made and self._propfind_resolves(literal_url):
                ## "There is already a collection here" is a refusal too
                ## (RFC4918 makes that a 405), and it means the opposite of
                ## "the server will not take an '@' in a calendar path".  The
                ## only collection that can be here is a leftover of ours the
                ## DELETE above did not manage to remove - so carry on with it,
                ## which also gets it cleaned up on the way out.
                made = True
            if not made:
                alternative = self._mkcalendar_probe(encoded_url)
                try:
                    if alternative is None:
                        return _collection_axis("creating a calendar at the '%40' path could not be completed")
                    if not alternative:
                        return _collection_axis("the server accepted a probe calendar under neither spelling")
                    if self._propfind_resolves(encoded_url):
                        return _collection_axis(
                            "the server refused a calendar at the literal '@' path and accepted one at '%40'",
                            literal="unsupported",
                            encoded="full",
                        )
                    return _collection_axis(
                        "the server refused a calendar at the literal '@' path and did not answer for the one it accepted at '%40'"
                    )
                finally:
                    self._delete_probe_collection(encoded_url)

            try:
                return self._probe_encode_at_collection_identity(literal_url, encoded_url)
            finally:
                self._delete_probe_collection(encoded_url)
                self._delete_probe_collection(literal_url)
        except Exception:
            return _collection_axis("the url.encode-at collection probe could not be carried out")

    ## ------------------------------------------------------------------
    ## Axis 3: an '@' in the username, as it appears in a server-given path
    ## ------------------------------------------------------------------

    def _encode_at_principal_urls(self):
        """The two spellings of a server-given path that embeds the username's ``@``.

        Returns ``(literal_url, encoded_url, minted)`` where ``minted`` is
        ``"literal"`` or ``"encoded"`` - which of the two the server itself
        handed out - or ``None`` when the question does not arise: a username
        without an ``@``, no principal, or a principal and calendar-home-set
        whose paths do not carry the username at all (plenty of servers address
        the principal by an opaque id).

        ``minted`` is what makes the axis gradeable.  Nothing is ever created
        at the *other* spelling, so a miss there is no evidence at all; see
        ``_probe_encode_at_principal``.

        Only the *path* is looked at.  An ``@`` in the authority is userinfo,
        a different production entirely, and rewriting it would change which
        credentials the request carries rather than which resource it names.
        """
        username = getattr(self.client, "username", None)
        if not username or "@" not in username:
            return None
        principal = getattr(self.checker, "principal", None)
        if principal is None:
            return None

        candidates = []
        for get in (lambda: principal.url, lambda: principal.calendar_home_set.url):
            try:
                candidates.append(str(get()))
            except Exception:
                pass

        for candidate in candidates:
            parts = urlsplit(candidate)
            if "@" in parts.path:
                minted = "literal"
                literal_path, encoded_path = parts.path, parts.path.replace("@", "%40")
            elif "%40" in parts.path:
                minted = "encoded"
                literal_path, encoded_path = parts.path.replace("%40", "@"), parts.path
            else:
                continue
            return (
                urlunsplit(parts._replace(path=literal_path)),
                urlunsplit(parts._replace(path=encoded_path)),
                minted,
            )
        return None

    def _probe_encode_at_principal(self):
        """The username axis: is a server-given path with an ``@`` reachable both ways?

        Read-only, and deliberately no identity verdict.  Identity means "two
        spellings, two resources", and establishing that takes writing a second
        resource at the other spelling - which here would mean creating a
        second principal.  What can be observed is reachability, and that is
        the half that bites: the ownCloud workaround exists because a server
        hands out a calendar-home-set containing a literal ``@`` and then
        refuses to serve it.

        **Only the spelling the server itself minted is graded, and only
        downwards when the other one answered.**  The other spelling names
        nothing this run created, so on an RFC3986-conformant server it is the
        path of a principal that was never made and 404s for that reason alone
        - exactly the confusion the object axis was rewritten to avoid, and
        worse here, since ``encoded: unsupported`` makes the client mint a
        literal ``@`` for every URL from then on.  So:

        * the minted spelling answers - it works, and that is a fact about
          the server, not about a resource we invented;
        * the other spelling answers too - it works as well: nothing was ever
          created there, so the only way it can answer is if the server treats
          the two as the same path;
        * the other spelling misses - no vote, prose only;
        * the minted spelling misses while the other answers - the ownCloud
          breakage: a server refusing to serve the path it handed out;
        * neither answers - the path is unreachable for some reason that is
          not about spelling, and nothing is graded.
        """
        urls = self._encode_at_principal_urls()
        if urls is None:
            return None
        literal_url, encoded_url, minted = urls
        literal = self._propfind_resolves(literal_url)
        encoded = self._propfind_resolves(encoded_url)
        if literal is None or encoded is None:
            return _principal_axis("the PROPFINDs on the two spellings of the principal path could not be completed")
        if literal and encoded:
            return _principal_axis(
                "the server-given path carrying the username's '@' answers under both spellings (whether they are one resource or two is not observable here)",
                literal="full",
                encoded="full",
            )
        if not literal and not encoded:
            return _principal_axis("neither spelling of the server-given path carrying the username's '@' answered")

        answered, other = ("literal", "encoded") if literal else ("encoded", "literal")
        spelling = {"literal": "'@'", "encoded": "'%40'"}
        if answered == minted:
            ## The other spelling missed.  It names a principal nobody ever
            ## created, so on a conformant server that miss is expected and
            ## says nothing about whether the spelling would resolve.
            return _principal_axis(
                f"the server-given path carrying the username's '@' answers under the {spelling[minted]} "
                f"spelling it was handed out in; the {spelling[other]} spelling of it does not, which on a "
                "server that keeps the two apart says nothing, since no principal was ever created there",
                **{minted: "full"},
            )
        ## The server will not serve the path it minted, and the other
        ## spelling of it will.  That is the ownCloud breakage, and it is the
        ## one thing on this axis that can be graded downwards.
        return _principal_axis(
            f"the server hands out a path carrying the username's '@' spelled {spelling[minted]} and then "
            f"serves it only under {spelling[answered]}",
            **{minted: "unsupported", answered: "full"},
        )

    def _check_encode_at(self, calendar):
        """Probe ``url.encode-at``: how does the server treat ``@`` versus ``%40``?

        Two orthogonal questions - which spellings resolve, and whether they
        name one resource or two - asked of three different things a path can
        embed an ``@`` in: an object name, a calendar id, and the username
        inside a path the server itself handed out.  ``_record_encode_at``
        writes what the three saw: ``literal`` gets a key per axis, since
        Stalwart answers it one way for an object name and another for a
        calendar path, while ``identity`` and ``encoded`` are still shared and
        come out ``fragile`` where the axes disagree, rather than letting one
        of them silently win.

        Best-effort throughout: PrepareCalendar provisions the fixtures every
        later check depends on, so nothing in here may raise, and anything
        undeterminable is reported ``unknown`` rather than guessed at.
        """
        self._record_encode_at(
            self._probe_encode_at_object(calendar),
            self._probe_encode_at_collection(),
            self._probe_encode_at_principal(),
        )

    def _check_stable_url(self, calendar):
        """May a client compare a searched object's URL with one it constructed?

        It may when the server reports the object at ``<collection>/<uid>.ics``
        under the collection address the client is holding.  Two different
        things take that away, and they are asked separately here.

        The server may rename the resource - then no client can construct its
        URL at all, and that is this probe's own observation.

        Or the *collection* may have more than one address.  OX serves every
        calendar both at the requested cal_id and at an opaque canonical
        ``cal://0/NNN`` path, and reports objects under the canonical one, so a
        constructed URL matches only when the client happens to hold that
        address - and the library hands out either, depending on how the
        Calendar was obtained: ``make_calendar()`` adopts the canonical URL and
        a listing reports it, while ``principal.calendar(cal_id=...)`` is pure
        URL arithmetic and never round-trips.  Comparing the two URLs is
        therefore not a question about the *server* at all, and this probe used
        to do exactly that: a run that created the test calendar called OX
        stable and a run that found it again by cal_id called the same server
        unstable.

        So that half is read from ``create-calendar.stable-url``, which probes
        it deterministically by creating a calendar and comparing the canonical
        URL segment with the requested cal_id.  Where it says the collection
        was relocated, a client cannot rely on a constructed object URL either,
        whichever address this particular run ended up with.
        """
        stored_as = "csc_simple_event1.ics"
        try:
            server_event = calendar.object_by_uid(stored_as[: -len(".ics")])
            reported_url = str(server_event.url)
            reported_as = unquote(urlsplit(reported_url).path).rstrip("/").rsplit("/", 1)[-1]
        except Exception:
            self.set_feature("save-load.stable-url", None)
            return

        if reported_as != stored_as:
            self.set_feature(
                "save-load.stable-url",
                {
                    "support": "unsupported",
                    "behaviour": (
                        f"the object stored as {stored_as!r} is reported under the name "
                        f"{reported_as!r}; a client cannot construct the URL of an object it saved"
                    ),
                },
            )
            return

        ## An actual negative observation, not merely the absence of one: a
        ## collection nobody managed to probe must not cost this feature its
        ## verdict.  is_supported() alone cannot tell the two apart - it walks
        ## UP the dotted tree when a feature is unset, so on a server where
        ## calendars cannot be created at all it answers for the *parent*
        ## create-calendar, and this probe would report a relocation that was
        ## never looked for.  So ask first whether the sub-feature was recorded.
        recorded = self.checker.features_checked.dotted_feature_set_list()
        relocation = recorded.get("create-calendar.stable-url") or {}
        relocated = relocation.get("support") in ("unsupported", "broken", "ungraceful")

        ## Before the collection's address: a rename is the more specific
        ## thing to say, and only this tells that the name is forced
        renamed = self._probe_stored_name(calendar)
        if renamed is not None:
            stored_name, reported_name = renamed
            forced = reported_name == f"{STABLE_URL_PROBE_UID}.ics"
            consequence = (
                "only the name <uid>.ics can be constructed"
                if forced
                else "a client cannot construct the URL of an object it saved"
            )
            node = {
                "support": "unsupported",
                "behaviour": (
                    f"the object stored as {stored_name!r} is reported under the name {reported_name!r}; {consequence}"
                ),
            }
            if relocated:
                ## Zimbra: the name is forced, and the collection moved too -
                ## '<cal_id>/<uid>.ics' 404s under the alias left behind
                node["behaviour"] += (
                    "; the collection does not stay at the address it was created at either "
                    "(create-calendar.stable-url)"
                )
            if forced:
                ## every object is named <uid>.ics, so a GET of <uid>.ics that
                ## misses means the object is not there
                node["forces_uid_ics"] = True
            self.set_feature("save-load.stable-url", node)
            return

        ## Ox keeps an event's name and names a task <uid>.ics
        task_name = self._task_reported_name()
        tasks_renamed = task_name == f"{STABLE_URL_PROBE_UID}.ics"
        task_note = (
            f"a task stored as {STABLE_URL_PROBE_NAME!r} is reported as <uid>.ics, while an event keeps its name"
        )
        if task_name is not None and not tasks_renamed:
            self.set_feature(
                "save-load.stable-url",
                {
                    "support": "unsupported",
                    "behaviour": (
                        f"a task stored as {STABLE_URL_PROBE_NAME!r} is reported under the name {task_name!r}, "
                        "while an event keeps its name; a client cannot construct the URL of a task it saved"
                    ),
                },
            )
            return
        if relocated:
            ## Quote what create-calendar.stable-url observed rather than
            ## restating one server's flavour of it: OX leaves a second working
            ## address behind, Zimbra leaves an alias that 404s on child
            ## objects.  Both make a constructed object URL unreliable, but
            ## "served at more than one address" is only true of the first.
            observed = relocation.get("behaviour")
            self.set_feature(
                "save-load.stable-url",
                {
                    "support": "unsupported",
                    "behaviour": (
                        "the object keeps the name it was stored under, but the collection does "
                        "not stay at the address it was created at (create-calendar.stable-url"
                        + (f": {observed}" if observed else "")
                        + "), so a constructed object URL resolves only from the address the "
                        "server reports objects under, and a client may be holding another one"
                        + (f"; {task_note}" if tasks_renamed else "")
                    ),
                    **({"uid_ics_components": ["VTODO"]} if tasks_renamed else {}),
                },
            )
            return

        if tasks_renamed:
            self.set_feature(
                "save-load.stable-url",
                {"support": "unsupported", "behaviour": task_note, "uid_ics_components": ["VTODO"]},
            )
            return

        client_url = calendar.url.join(stored_as)
        self.set_feature("save-load.stable-url", server_event.url.canonical() == client_url.canonical())

    def _probe_stored_name(self, calendar, todo=False):
        """Does the server keep the name an object was PUT under?

        Storing ``<uid>.ics`` cannot tell a server that keeps the name from
        one that names every object ``<uid>.ics``, as the two agree.  So an
        object is stored under a name that is not its UID, and looked up by
        UID.  Returns ``(stored name, reported name)`` if the server named it
        otherwise, and ``None`` if it kept the name or the probe could not
        tell (a refused PUT, a lookup that finds nothing).

        A redirect the client did not follow names the object too: Zimbra
        answers a PUT under another name with a 302 to ``<uid>.ics`` and
        stores nothing.  caldav repeats the PUT there, but not on another
        port, and the docker image redirects to its internal one.  The name
        is read from the Location, whatever its host and port.
        """
        ical = self._probe_ical(STABLE_URL_PROBE_UID, "save-load.stable-url", todo=todo)
        urls = [calendar.url.join(STABLE_URL_PROBE_NAME), calendar.url.join(f"{STABLE_URL_PROBE_UID}.ics")]
        try:
            response = self.client.put(str(urls[0]), ical, {"Content-Type": "text/calendar; charset=utf-8"})
            location = response.headers.get("Location")
            if 300 <= response.status < 400 and location:
                ## only an object's name; a login page or the like says nothing
                if not urlsplit(location).path.endswith(".ics"):
                    return None
                reported = location
            else:
                reported = str(calendar.object_by_uid(STABLE_URL_PROBE_UID).url)
                ## where the server has it, which need not be under the
                ## address this run holds (Zimbra's cal_id alias)
                urls.append(reported)
            reported_name = unquote(urlsplit(reported).path).rstrip("/").rsplit("/", 1)[-1]
            urls.append(calendar.url.join(reported_name))
        except Exception:
            return None
        finally:
            for url in urls:
                try:
                    self.client.delete(str(url))
                except Exception:
                    pass
        if reported_name == STABLE_URL_PROBE_NAME:
            return None
        return STABLE_URL_PROBE_NAME, reported_name

    def _task_reported_name(self):
        """The name a task PUT under another name is reported under, where the server renamed it, else None"""
        tasklist = getattr(self.checker, "tasklist", None)
        if tasklist is None:
            return None
        renamed = self._probe_stored_name(tasklist, todo=True)
        return renamed[1] if renamed is not None else None

    @staticmethod
    def _fixtures_by_uid(objects, base):
        """Map UID to object for what a previous run left in the fixture window.

        Journals go through the window like events and tasks do: a server
        ignoring the comp-filter (Infomaniak) answers the journal listing with
        the whole calendar, year-2000 probes included, and only the window
        keeps those out of the stale-fixture sweep.
        """
        return {obj.component["uid"]: obj for obj in _filter_fixture_window(objects, base)}

    def _delete_stale_fixtures(self, object_by_uid):
        """Delete leftover fixtures from previous runs that aren't in the current set.

        Only objects whose UID starts with ``csc_`` are removed.  ``object_by_uid``
        may legitimately contain real user data when ``--caldav-calendar`` points
        the tool at a production calendar (a real event, task or journal dated
        in the fixture base year that survived the ``add_if_not_existing``
        pops); deleting those would be silent, permanent data loss.  All fixtures
        the tool creates use the ``csc_`` prefix, so the prefix check is sufficient
        to tell ours apart from the user's.  The year-2000 old-date probes fall
        outside the fixture window and are excluded by ``_filter_fixture_window``,
        so they are never in ``object_by_uid`` to begin with.
        """
        for uid, obj in object_by_uid.items():
            if not str(uid).startswith("csc_"):
                continue
            logging.warning("Deleting stale fixture object with UID %s", uid)
            obj.delete()

    def _run_check(self):
        ## NOTE: Any objects created here with a UID starting with "csc_" will be
        ## cleaned up by the csc_* fallback in checker.cleanup(). For servers that
        ## support calendar deletion, the whole calendar is deleted instead.
        ## If you add new objects here, make sure their UIDs start with "csc_".

        ## The reusable fixtures live in next calendar year (see _base_year): near
        ## enough to stay inside sliding-window servers' search windows, stable
        ## enough that the --no-cleanup reuse feature works for a whole year.
        base = _base_year()
        self.checker.fixture_base_year = base

        cal_id = TEST_CALENDAR_CAL_ID
        test_cal_info = self.checker.expected_features.is_supported(
            "test-calendar.compatibility-tests", return_type=dict
        )
        name = test_cal_info.get("name", TEST_CALENDAR_NAME)

        self._find_or_create_calendar(cal_id, name, test_cal_info)
        calendar = self.checker.calendar

        ## TODO: replace this with one search if possible(?)
        ## Some servers (e.g. CCS) reject time-range queries for some dates
        ## (min-date-time restriction), so fall back to empty lists.
        ## The range only needs to span the fixtures (Jan 1 - Feb 13); we stop at
        ## March 1 rather than year-end so the *end* bound also stays inside a
        ## sliding window (OX rejects a query whose end is >~18 months ahead).
        try:
            events_in_window = calendar.search(event=True, start=datetime(base, 1, 1), end=datetime(base, 3, 1))
        except (AuthorizationError, DAVError):
            events_in_window = []
        try:
            tasks_in_window = calendar.search(todo=True, start=datetime(base, 1, 1), end=datetime(base, 3, 1))
        except (AuthorizationError, DAVError):
            tasks_in_window = []
        ## Some servers silently return empty for time-range queries.  Fall back
        ## to listing all objects and filtering by date so existing fixtures from
        ## a previous run are detected and not re-PUT.
        if not events_in_window and not tasks_in_window:
            try:
                events_in_window = calendar.events()
            except (AuthorizationError, DAVError):
                pass
            try:
                tasks_in_window = self.checker.tasklist.todos()
            except (AuthorizationError, DAVError):
                pass
        try:
            journals_in_window = calendar.journals()
        except (AuthorizationError, DAVError):
            journals_in_window = []

        object_by_uid = self._fixtures_by_uid(events_in_window + tasks_in_window + journals_in_window, base)

        def add_if_not_existing(*largs, **kwargs):
            if largs[0] == Todo:
                cal = self.checker.tasklist
            elif largs[0] == Journal:
                cal = self.checker.journallist
            else:
                cal = self.checker.calendar
            if "uid" in kwargs:
                uid = kwargs["uid"]
            elif not kwargs:
                uid = re.search("UID:(.*)\n", largs[1]).group(1)
            if uid in object_by_uid:
                return object_by_uid.pop(uid)
            try:
                return cal.save_object(*largs, **kwargs)
            except PutError as put_exc:
                ## 409 Conflict: object exists but is hidden from search
                ## (e.g. OX's sliding window hides old objects from REPORT/PROPFIND).
                ## Try to load the existing object by constructing its URL directly.
                obj_class = largs[0]
                existing = url_object(cal, uid, obj_class)
                try:
                    existing.load()
                except NotFoundError:
                    ## Not there either: the PUT was refused, and its error tells why.
                    raise put_exc from None
                return existing

        self._create_test_events(calendar, cal_id, name, add_if_not_existing)

        self._delete_stale_fixtures(object_by_uid)
        if not self.checker.calendar.events():
            logging.error("Calendar appears empty after PrepareCalendar; subsequent checks may be unreliable")
        ## Not asserting on tasklist.todos() here - on servers with broken
        ## comp-type filtering (e.g. Bedework), todos() returns empty even
        ## though todos were saved successfully (verified via load() above).

        self._check_get_by_url(calendar)
        self._check_stable_url(calendar)
        self._check_encode_at(calendar)


class CheckSupportedComponentSet(Check):
    """
    Grades the supported-calendar-component-set property two ways, and the
    MKCALENDAR that sets it two.

    RFC 4791 section 5.2.3 makes the property optional.  Where a calendar has
    it, storing a component type it does not list "MUST result in an error"
    (the CALDAV:supported-calendar-component precondition of section 5.3.2.1);
    where it has none, "the server MUST accept all component types".  Section
    5.3.1.1 has a MKCALENDAR whose property cannot be set answer 207 with
    403/409 for that property and create nothing.  So four questions, kept
    apart because servers answer them independently:

      * ``supported-components.property-exists`` - does the *test* calendar
        report the property?  Absent is conformant, never a failure.
      * ``supported-components.honoured`` - does a calendar take exactly the
        types it lists, and every type where it lists none?  Measured on a
        calendar the probe has asked to be VTODO-only (a VEVENT, a VTODO and a
        VJOURNAL saved into it), and, where the test calendar has no property, from
        what PrepareCalendar found out about it.  A calendar that reports
        [VTODO] and still takes a VEVENT is "broken" (Bedework 3.10, DAViCal,
        Stalwart); so is one that reports nothing and refuses a type, though
        the restriction it was asked for is in force.
      * ``create-calendar.with-supported-component-types`` - does MKCALENDAR
        naming {VTODO} give a calendar with that set?  Bedework 5 and SOGo
        answer the request and then ignore it, which is "unsupported".
      * ``...with-supported-component-types.multiple`` - the same naming
        {VEVENT, VTODO}.  CCS refuses it the section 5.3.1.1 way, which is
        conformant but "unsupported"; Bedework 3.10 is said to report one
        concatenated name, which is "broken".  Independent of
        ``save-load.todo.mixed-calendar``, which asks about the default
        calendar.  Measured whenever the {VTODO} calendar could be
        created, even where the parent is graded negative.

    ``with_fallback=False`` when reading the property: the fallback answers
    with the RFC default set for a server that reports nothing, which is the
    right answer for a client and the wrong one for a probe.

    Like save.etag.matches-stored, the child features are conditions, not
    modes, so "rewrites it or not" never became a feature of its own.
    ``supported-components`` itself is a grouping node nothing may set, hence
    both of its children are set explicitly on every path.
    """

    depends_on = {CheckMakeDeleteCalendar, PrepareCalendar}
    FEATURE = "create-calendar.with-supported-component-types"
    MULTIPLE = FEATURE + ".multiple"
    EXISTS = "supported-components.property-exists"
    HONOURED = "supported-components.honoured"
    features_to_be_checked = {FEATURE, MULTIPLE, EXISTS, HONOURED}

    ## The cal_ids the probe uses.  Prefixed so the cleanup sweep recognises
    ## them (see checker.PROBE_CALENDAR_PREFIXES).
    CAL_ID = "caldav-server-checker-compset-test"
    CAL_ID_MULTIPLE = "caldav-server-checker-compset-multi-test"

    ## What the probe calendar is asked to hold, and the component type that
    ## restriction excludes.  VTODO rather than VJOURNAL because a server that
    ## can only do one of them does VTODO (and save-load.todo is measured
    ## anyway, so a failure here has a neighbour to be read against).
    RESTRICTION = ["VTODO"]
    WRONG_TYPE = "VEVENT"
    SEVERAL = ["VEVENT", "VTODO"]

    ## A save-load.*.mixed-calendar verdict that says the test calendar
    ## refused the type.
    _REFUSED_BY_TEST_CALENDAR = ("unsupported", "ungraceful", "broken")

    def _run_check(self) -> None:
        reported = reported_components(getattr(self.checker, "calendar", None))
        self._set_exists(reported)

        honoured = None
        ## No calendar can be created, so there is nothing to restrict: the
        ## creation features collapse under create-calendar's own verdict, the
        ## way the set-displayname features do.  takes_effect(), not
        ## is_supported(): a creation that is merely fragile or rude still
        ## produces a calendar to look at.
        if self.takes_effect("create-calendar"):
            ## A leftover from an interrupted run would answer the wrong
            ## question - it may well be a calendar this probe created
            ## *unrestricted* as its own control below.
            self._delete_probe_calendars()
            try:
                honoured = self._probe()
            finally:
                self._delete_probe_calendars()
        ## What PrepareCalendar found out about the test calendar is evidence
        ## only where no probe calendar could be made to look at: its flag is
        ## set by any failure of its first save, a gateway error included.
        self._set_honoured(honoured, self._test_calendar_refuses(reported) if honoured is None else [])

    ## property-exists, on the test calendar

    def _set_exists(self, reported) -> None:
        if reported is None:
            self.set_feature(
                self.EXISTS,
                {"support": "unknown", "behaviour": "the test calendar's component set could not be read"},
            )
        else:
            self.set_feature(self.EXISTS, bool(reported))

    ## honoured

    def _test_calendar_refuses(self, reported):
        """The types PrepareCalendar found the test calendar refusing, where it
        reports no property - and so has to take every type."""
        if reported is None or reported:
            return []
        refused = []
        for component in ("todo", "journal"):
            feature = f"save-load.{component}.mixed-calendar"
            if self.checker.features_checked.is_supported(feature, str) in self._REFUSED_BY_TEST_CALENDAR:
                refused.append(component.upper())
        return refused

    def _set_honoured(self, probed, refused_by_test_calendar) -> None:
        """Set ``honoured`` from the probe calendar's verdict, or - where there
        was none (``None``) - from the test calendar's, inferred."""
        if probed is None and refused_by_test_calendar:
            probed = {
                "support": "broken",
                "behaviour": (
                    "inferred from save-load.*.mixed-calendar: the test calendar reports no component set, "
                    f"which means every type is accepted, yet it refuses {', '.join(refused_by_test_calendar)}"
                ),
            }
        if probed is None:
            probed = {
                "support": "unknown",
                "behaviour": "cannot test, no calendar with a component set could be created",
            }
        self.set_feature(self.HONOURED, probed)

    def _grade_honoured(self, reported, stored):
        """Does the probe calendar take exactly what it lists?

        ``stored`` maps a component type to what saving one did: ``"stored"``,
        ``"refused"``, a 5xx status the server broke on, or ``None``.
        """
        if reported is None:
            return {
                "support": "unknown",
                "behaviour": "cannot test, the probe calendar's component set could not be read",
            }
        listed = set(reported) if reported else None
        mismatches = []
        for component, outcome in stored.items():
            if outcome not in ("stored", "refused"):
                continue
            takes = listed is None or component in listed
            if (outcome == "stored") == takes:
                continue
            if listed is None:
                mismatches.append(
                    f"the calendar lists no component set, which means every type is accepted, "
                    f"yet a {component} was refused"
                )
            elif outcome == "stored":
                mismatches.append(
                    f"a {'-'.join(self.RESTRICTION)}-only calendar reports {sorted(listed)}, "
                    f"and a {component} can be saved to it"
                )
            else:
                mismatches.append(f"a {component} the calendar lists ({sorted(listed)}) was refused")
        if mismatches:
            return {"support": "broken", "behaviour": "; ".join(mismatches)}
        failed = {c: o for c, o in stored.items() if isinstance(o, int) and not isinstance(o, bool)}
        if failed:
            what = ", ".join(f"{c} with {o}" for c, o in failed.items())
            return {"support": "ungraceful", "behaviour": f"saving fails rather than being refused: {what}"}
        if any(outcome is None for outcome in stored.values()):
            return {"support": "unknown", "behaviour": "saving failed without a refusal, so obedience was not tested"}
        return True

    ## MKCALENDAR naming {VTODO}, and {VEVENT, VTODO}

    def _probe(self):
        """The creation features are set here; returns the verdict on
        ``honoured`` from the probe calendar, ``None`` where there was no
        calendar to look at."""
        cal, _attempts, error = self.make_calendar_with_retries(
            self.CAL_ID, supported_calendar_component_set=self.RESTRICTION
        )
        if cal is None:
            self.set_feature(self.FEATURE, self._grade_refused_creation(error))
            return None

        ## Some servers process MKCALENDAR asynchronously; poll on the calendar
        ## object the library handed back rather than on the cal_id, which is
        ## not the collection's address on a server that relocates it (see
        ## create-calendar.stable-url).
        cal, _waited = self._poll_calendar(cal=cal, timeout=self.checker.delay_probe_timeout)
        if cal is None:
            self.set_feature(
                self.FEATURE,
                {
                    "support": "unknown",
                    "behaviour": "the restricted calendar was accepted but never became queryable",
                },
            )
            return None

        reported = reported_components(cal)
        ## VJOURNAL as well: it is the type the most servers refuse outright, so
        ## where the calendar reports no set (every type must then be taken) it
        ## is the one that shows the property is missing for a reason.
        stored = {component: self._store(cal, component) for component in ("VEVENT", "VTODO", "VJOURNAL")}
        self.set_feature(self.FEATURE, self._grade_creation(reported, stored[self.WRONG_TYPE]))
        ## Out of the way before the second: a provider with a calendar quota
        ## would otherwise refuse that one for a reason of its own.
        self._delete_probe_calendars()
        self._probe_several()
        return self._grade_honoured(reported, stored)

    def _grade_refused_creation(self, error):
        """The MKCALENDAR carrying the component set was refused - by this
        server, or only because of the component set?

        The control is the same cal_id without the restriction: a server that
        creates it then is refusing the component set specifically, which is
        what "ungraceful" describes.  One that refuses either way is refusing
        to create calendars for a reason of its own, and create-calendar is the
        feature that gets to say so - nothing is claimed here.
        """
        control, _attempts, control_error = self.make_calendar_with_retries(self.CAL_ID)
        if control is None:
            return {
                "support": "unknown",
                "behaviour": f"cannot test, creating the probe calendar failed with and without the component set ({control_error})",
            }
        return {
            "support": "ungraceful",
            "behaviour": f"MKCALENDAR is refused when it carries a component set ({error})",
        }

    def _grade_creation(self, reported, wrong_type_outcome):
        """Did MKCALENDAR naming {VTODO} give a VTODO-only calendar?

        What the calendar reports decides.  Where it reports nothing (or could
        not be read), whether the wrong type is refused does: the restriction
        asked for is then in force, which is what a client needs to know, even
        though an absent property is not what RFC 4791 section 5.2.3 has a
        restricted calendar look like - that is ``honoured``'s business.
        """
        asked = f"asked for {self.RESTRICTION}"
        if reported:
            ## VFREEBUSY is not a type anything is stored as - Zimbra lists it
            ## next to VTODO - so it says nothing about the restriction.
            if set(reported) - set(self.RESTRICTION) - {"VFREEBUSY"} or not set(self.RESTRICTION) <= set(reported):
                return {
                    "support": "unsupported",
                    "behaviour": f"the component set is not honoured at creation: {asked}, the calendar reports {sorted(reported)}",
                }
            return True
        advertises = "its component set cannot be read" if reported is None else "it reports no component set"
        if wrong_type_outcome == "refused":
            return {
                "support": "full",
                "behaviour": f"the restriction is in force but not reported ({advertises})",
            }
        if wrong_type_outcome == "stored":
            return {
                "support": "unsupported",
                "behaviour": f"the restriction is ignored: {asked}, {advertises}, and a {self.WRONG_TYPE} can be saved to the calendar",
            }
        if wrong_type_outcome is None:
            return {
                "support": "unknown",
                "behaviour": f"cannot test, {advertises} and saving a {self.WRONG_TYPE} failed without a refusal",
            }
        return {
            "support": "ungraceful",
            "behaviour": f"saving a {self.WRONG_TYPE} fails with {wrong_type_outcome} rather than a refusal; {advertises}",
        }

    def _probe_several(self) -> None:
        cal, _attempts, error = self.make_calendar_with_retries(
            self.CAL_ID_MULTIPLE, supported_calendar_component_set=self.SEVERAL
        )
        if cal is None:
            self.set_feature(self.MULTIPLE, self._grade_refused_several(error))
            return
        cal, _waited = self._poll_calendar(cal=cal, timeout=self.checker.delay_probe_timeout)
        if cal is None:
            self.set_feature(
                self.MULTIPLE,
                {"support": "unknown", "behaviour": "the calendar was accepted but never became queryable"},
            )
            return
        reported = reported_components(cal)
        stored = {component: self._store(cal, component) for component in self.SEVERAL}
        self.set_feature(self.MULTIPLE, self._grade_several(reported, stored))

    def _grade_refused_several(self, error):
        """A MKCALENDAR naming several types was refused.  207 with 403/409 on
        the property, nothing created, is what RFC 4791 section 5.3.1.1 has a
        server do that cannot set it: conformant, but the feature is not
        there.  Anything else is a server failing on the request."""
        status = dav_error_status(error) or getattr(error, "status", None)
        if status == 207:
            refusal = self._component_set_refusal(getattr(error, "body", None))
            if refusal:
                return {
                    "support": "unsupported",
                    "behaviour": (
                        f"MKCALENDAR naming {self.SEVERAL} is refused as RFC 4791 section 5.3.1.1 has it: "
                        f"207, {refusal} on the property, no calendar created"
                    ),
                }
        return graded_refusal(error, f"MKCALENDAR naming {self.SEVERAL} fails with {{answer}}")

    @staticmethod
    def _component_set_refusal(body):
        """The 403 or 409 a 207 reply gives the supported-calendar-component-set
        property, or ``None`` when the reply is unreadable or refuses something
        else."""
        if not body:
            return None
        try:
            root = ElementTree.fromstring(body)
        except ElementTree.ParseError:
            return None
        for propstat in root.iter("{DAV:}propstat"):
            props = [el.tag for el in propstat.iter() if el.tag.endswith("supported-calendar-component-set")]
            status = propstat.findtext("{DAV:}status") or ""
            refused = re.search(r"\s(403|409)\b", status)
            if props and refused:
                return refused.group(1)
        return None

    def _grade_several(self, reported, stored):
        if reported:
            missing = [c for c in self.SEVERAL if c not in reported]
            if missing:
                return {
                    "support": "broken",
                    "behaviour": f"asked for {self.SEVERAL}, the calendar reports {sorted(reported)}",
                }
        refused = [c for c, o in stored.items() if o == "refused"]
        if refused:
            return {
                "support": "broken",
                "behaviour": f"the calendar was created, but a {' and a '.join(refused)} named in its set was refused",
            }
        failed = {c: o for c, o in stored.items() if isinstance(o, int) and not isinstance(o, bool)}
        if failed:
            what = ", ".join(f"{c} with {o}" for c, o in failed.items())
            return {"support": "ungraceful", "behaviour": f"saving a type named in the set fails: {what}"}
        if any(outcome is None for outcome in stored.values()):
            return {"support": "unknown", "behaviour": "saving failed without a refusal, so the set was not verified"}
        return True

    ## Saving

    def _store(self, cal, component):
        """What saving a ``component`` into ``cal`` did.

        ``"stored"`` (and the object is taken out again: the calendar is deleted
        at the end of the check, but a server that cannot delete a calendar
        would keep it), ``"refused"`` for an authorisation error or a 4xx,
        the status for a 5xx the server software is to blame for, and ``None``
        where it failed without saying anything - a gateway, an error carrying
        no status - since that says nothing about the restriction either way.
        """
        uid = f"csc_compset_{uuid.uuid4()}"
        ## _base_year() rather than checker.fixture_base_year: that attribute is
        ## set by PrepareCalendar, but only for the checks that depend on it.
        year = _base_year()
        try:
            if component == "VEVENT":
                obj = cal.save_event(
                    dtstart=datetime(year, 1, 8, 10, 0, tzinfo=utc),
                    dtend=datetime(year, 1, 8, 11, 0, tzinfo=utc),
                    summary="component set probe",
                    uid=uid,
                )
            elif component == "VTODO":
                obj = cal.save_todo(summary="component set probe", uid=uid)
            else:
                obj = cal.save_journal(summary="component set probe", uid=uid)
        except AuthorizationError as exc:
            return "refused" if refusal_status(exc) is not None else None
        except DAVError as exc:
            status = dav_error_status(exc)
            if status is not None and 400 <= status < 500:
                return "refused"
            return status if is_server_failure(status) else None
        except Exception as exc:
            logging.warning("The component-set probe could not save a %s (uid %s): %s", component, uid, exc)
            return None
        try:
            obj.delete()
        except (DAVError, AuthorizationError):
            logging.warning("Could not delete the %s the component-set probe saved (uid %s)", component, uid)
        return "stored"

    def _delete_probe_calendars(self) -> None:
        for cal_id in (self.CAL_ID, self.CAL_ID_MULTIPLE):
            try:
                DAVObject.delete(self.checker.principal.calendar(cal_id=cal_id))
            except Exception:
                pass


class CheckTodoNoDtstartSearch(Check):
    """
    Checks whether a VTODO without DTSTART (but with DUE) is returned by a
    closed date-range search.  RFC5545 / RFC4791 section 9.9 say such a task
    should be found (it has a defined end), but some servers (Davical, Stalwart,
    Synology) skip any task lacking DTSTART.  Replaces the old
    'vtodo_datesearch_nodtstart_task_is_skipped' flag.

    The same search checks a VTODO with neither DTSTART nor DUE, which section
    9.9 has overlap every range.  Zimbra finds the first but not the second.
    Replaces the old 'vtodo_datesearch_notime_task_is_skipped' flag.

    Uses the PrepareCalendar fixture csc_simple_task2 (DUE=<base>-01-08, no
    DTSTART) and a closed window around it.  The undated task is the probe's
    own, stored under a fresh UID and deleted again: a compliant server returns
    it in every closed range, so as a shared fixture it would break the exact
    counts of other todo probes.
    """

    depends_on = {PrepareCalendar}
    features_to_be_checked = {"search.time-range.todo.no-dtstart", "search.time-range.todo.no-dtstart.no-due"}

    def _run_check(self) -> None:
        feature = "search.time-range.todo.no-dtstart"
        no_due = "search.time-range.todo.no-dtstart.no-due"
        tasklist = getattr(self.checker, "tasklist", None)
        if tasklist is None:
            ## Nothing was probed, and this feature's default is "full" - so
            ## returning here would publish a positive verdict about a server
            ## nobody asked anything.
            self.set_feature(feature, {"support": "unknown", "behaviour": "no task calendar to probe against"})
            return
        ## If generic todo time-range search is broken or unsupported (e.g. Bedework),
        ## the server returns all objects regardless of the date filter, so finding
        ## csc_simple_task2 tells us nothing about no-DTSTART handling specifically.
        ## Leave the feature unset so the parent status propagates.
        if not self.checker.features_checked.is_supported("search.time-range.todo"):
            return
        ## Use the same base year PrepareCalendar placed the fixtures in, not a
        ## fresh _base_year(), so a run that crosses New Year's midnight still
        ## searches the window the fixtures actually live in.
        base = self.checker.fixture_base_year
        undated_uid = f"csc_task_without_dt_{uuid.uuid4().hex[:8]}"
        try:
            undated = tasklist.add_todo(uid=undated_uid, summary="task without dtstart and due")
        except (DAVError, AuthorizationError) as e:
            undated = None
            self.set_feature(
                no_due, {"support": "unknown", "behaviour": f"cannot test, the undated task could not be stored ({e})"}
            )
        try:
            self._search(tasklist, base, feature, no_due, undated and undated_uid)
        finally:
            if undated is not None:
                try:
                    undated.delete()
                except Exception:
                    pass

    def _search(self, tasklist, base, feature, no_due, undated_uid) -> None:
        try:
            results = tasklist.search(
                todo=True,
                start=datetime(base, 1, 1, tzinfo=utc),
                end=datetime(base, 1, 31, tzinfo=utc),
                include_completed=True,
                ## Measure the server, not the library: without these the client
                ## post-filters the result by its own reading of RFC4791 9.9, and
                ## post-filtering can only drop rows - so the probe would blame
                ## the server for the client's filter.
                post_filter=False,
                compatibility_workarounds=False,
            )
        except (DAVError, AuthorizationError) as e:
            ## The server raised rather than quietly answering wrong, so the
            ## client can catch it.  Leaving it unset instead would let this
            ## feature's "full" default stand as an observation nobody made.
            require_answer(e)
            self.set_feature(feature, {"support": "ungraceful", "behaviour": str(e)})
            return
        found = any("csc_simple_task2" in (getattr(o, "data", "") or "") for o in results)
        self.set_feature(feature, found)
        if undated_uid:
            self.set_feature(no_due, any(undated_uid in (getattr(o, "data", "") or "") for o in results))


class CheckTodoUncomplete(Check):
    """
    Checks whether a completed task can be made pending again.

    Todo.uncomplete() saves the task back with STATUS:NEEDS-ACTION and without
    COMPLETED.  GMX was found keeping such a task completed.  Replaces the old
    'vtodo-cannot-be-uncompleted' flag.

    The task is stored pending and then completed, as a client would do it:
    Bedework 5 refuses to store a new task that is already completed (403).
    """

    depends_on = {PrepareCalendar}
    features_to_be_checked = {"save-load.todo.uncomplete"}

    def _run_check(self) -> None:
        feature = "save-load.todo.uncomplete"
        tasklist = getattr(self.checker, "tasklist", None)
        if tasklist is None:
            self.set_feature(feature, {"support": "unknown", "behaviour": "no task calendar to probe against"})
            return
        ## Where tasks cannot be stored (or nobody knows whether they can, as
        ## on Bedework), leave it unset so the parent status propagates.
        if not self.checker.features_checked.is_supported("save-load.todo"):
            return
        try:
            task = tasklist.add_todo(
                uid=f"csc_uncomplete_task_{uuid.uuid4().hex[:8]}", summary="completed task to be made pending again"
            )
        except (DAVError, AuthorizationError) as exc:
            self.set_feature(
                feature, {"support": "unknown", "behaviour": f"cannot test, the task could not be stored ({exc})"}
            )
            return
        try:
            try:
                task.complete()
            except (DAVError, AuthorizationError) as exc:
                self.set_feature(
                    feature,
                    {"support": "unknown", "behaviour": f"cannot test, the task could not be completed ({exc})"},
                )
                return
            try:
                task.uncomplete()
            except (DAVError, AuthorizationError) as exc:
                self.set_feature(feature, graded_refusal(exc, "saving the task back as pending is refused ({answer})"))
                return
            task.load()
            ical = task.icalendar_component
            status = str(ical.get("STATUS", "NEEDS-ACTION"))
            if status == "COMPLETED":
                self.set_feature(
                    feature,
                    {
                        "support": "unsupported",
                        "behaviour": "the task is saved as pending, but loads back with STATUS:COMPLETED",
                    },
                )
            elif "COMPLETED" in ical:
                self.set_feature(
                    feature,
                    {
                        "support": "unsupported",
                        "behaviour": f"the task loads back with STATUS:{status}, but keeps its COMPLETED timestamp",
                    },
                )
            else:
                self.set_feature(feature)
        finally:
            try:
                task.delete()
            except Exception:
                pass


def dav_error_status(exc):
    """The HTTP status a ``DAVError`` carries, when it carries one at all.

    caldav 3.7 keeps it as ``status`` where the error came from a response.
    Older ways of raising carry it in the message only: ``DAVObject`` raises
    ``SomeError(errmsg(response))``, and ``errmsg`` renders ``"<status>
    <reason>\n\n<body>"`` into what the exception then stores as its ``url``;
    a ``ResponseError`` starts with the status line, ``"HTTP/1.1 <status>"``.
    So the status is read back off that string where there is no attribute,
    and anything that does not start with one gives ``None``.

    Worth the ugliness because a 5xx means the server broke, not that it
    answered the wrong error - and this suite's verdicts are copied into
    server profiles, where "answers 403 instead of 404" is read as a
    statement about the server rather than about the minute it was probed.
    """
    status = getattr(exc, "status", None)
    if isinstance(status, int):
        return status
    match = re.match(r"\s*(?:HTTP/[\d.]+\s+)?(\d{3})\b", str(getattr(exc, "url", "") or ""))
    if not match:
        return None
    return int(match.group(1))


## A gateway in front of the server (502, 504), or the server saying it is
## overloaded (503): no statement about the software behind it.  Any other 5xx
## is that software failing on what a probe asked - almost always a bug met
## rather than a bad moment - and is graded "ungraceful".
TRANSIENT_STATUSES = frozenset({502, 503, 504})


def refusal_status(exc):
    """The status the server refused a request with, or None for a gateway, an
    overload, rate limiting or no answer, which say nothing about the request.

    An error that is not a ``DAVError`` - a lost connection, a timeout - got
    no answer.  A ``DAVError`` without a status did: caldav keeps the status of
    every error response, so one without is the client refusing what came back
    (no iCalendar data, an inconsistent object) and is named by its class.
    """
    if not isinstance(exc, DAVError) or isinstance(exc, RateLimitError):
        return None
    status = dav_error_status(exc)
    if isinstance(exc, AuthorizationError):
        ## Raised alike for 401 and 403, carrying the URL rather than the
        ## status in the message; where caldav kept no status either, only the
        ## reason tells them apart.  A 401 on a session that is already
        ## authenticated is no answer to the request: iCloud answers 401 to
        ## anything for a while after a run of 429s.
        if status == 401 or status is None and exc.reason == "Unauthorized":
            return None
        return status or "401/403"
    if status is None:
        ## A NotFoundError is raised for a 404 only, also where the message
        ## carries no status
        return 404 if isinstance(exc, NotFoundError) else type(exc).__name__
    if status == 429 or status in TRANSIENT_STATUSES:
        return None
    return status


def require_answer(exc):
    """``exc``, when the server answered with it; raised again when it did not.

    For a handler about to grade a caught ``DAVError``: a gateway, an overload,
    rate limiting or a lost connection is no statement about the feature, and
    a verdict drawn from it would end up in a server profile.  Raised, it ends
    the check, and ``Check.run_check`` records what the check had not probed
    yet as unknown.

    A handler catching any ``Exception`` may pass what it caught: an error
    that is neither a caldav error nor a failed connection (an ``OSError``,
    which the HTTP libraries' errors are) is the client failing on what came
    back, an answer, and is returned like one.
    """
    if unanswered(exc):
        raise exc
    return exc


def unanswered(exc) -> bool:
    """Whether ``exc`` is a request that got no answer: a lost connection, a
    gateway, an overload, rate limiting or a stale-session 401.  Not the
    client failing on what came back, which is an error of any other kind."""
    return isinstance(exc, (DAVError, OSError)) and refusal_status(exc) is None


def require_answered_status(status, what):
    """``status``, the status a request came back with, where it is an
    answer; raised as a ``DAVError``, as caldav would raise it, where a
    gateway, an overload or rate limiting answered instead.  ``what`` names
    the request."""
    if status == 429 or status in TRANSIENT_STATUSES:
        raise DAVError(f"{what} answered {status}", status=status)
    return status


def no_second_calendar(exc):
    """Why a probe needing a second calendar cannot test, where making one
    raised ``exc``"""
    if refusal_status(exc) is None:
        return f"cannot test, making a second calendar got no answer from the server ({exc})"
    return "cannot test, have access to only one calendar"


def reported_components(cal):
    """The component set ``cal`` reports: a list, ``[]`` when the property
    is absent, ``None`` when it could not be read.

    ``with_fallback=False``: the fallback answers with the RFC default set
    for a server that reports nothing, which is the right answer for a client
    and the wrong one for a probe."""
    if cal is None:
        return None
    try:
        return list(cal.get_supported_components(with_fallback=False))
    except (DAVError, AuthorizationError) as exc:
        ## The library raises a PropfindError carrying no status for an
        ## absent property; a failed PROPFIND carries one.
        return None if (dav_error_status(exc) or getattr(exc, "status", None)) else []


def graded_refusal(exc, refused):
    """``refused`` (with ``{answer}`` for the status) where the server
    answered; unknown where it did not, which must not end up in a profile."""
    answer = refusal_status(exc)
    if answer is None:
        return {
            "support": "unknown",
            "behaviour": f"cannot test, the request failed without an answer from the server ({exc})",
        }
    return {"support": "ungraceful", "behaviour": refused.format(answer=answer)}


def is_server_failure(status) -> bool:
    """A 5xx the server software is to blame for, rather than a gateway or overload."""
    return status is not None and status >= 500 and status not in TRANSIENT_STATUSES


class CheckNonExistingResource(Check):
    """
    Checks what happens when something that does not exist is looked up.  The
    expected behaviour is a 404 (NotFoundError); some servers answer 403
    instead (e.g. Robur, probably to avoid leaking whether a resource exists).
    Replaces the old 'non_existing_raises_other' flag.

    A missing calendar *object* and a missing calendar *collection* get separate
    features, because servers do not necessarily treat them alike - and neither
    does the caldav library.  What we can observe is the exception the client
    ends up raising, not the raw status code: ``load()`` retries a failed GET as
    a calendar-multiget REPORT against the parent calendar, so a server
    answering 403 on the object URL still raises NotFoundError if it reports the
    missing href with a 404 inside the multistatus (Robur does exactly that).  A
    missing collection has no such fallback, hence the difference.
    """

    depends_on = {PrepareCalendar, CheckMakeDeleteCalendar}
    features_to_be_checked = {
        "non-existing-raises-not-found.object",
        "non-existing-raises-not-found.collection",
    }

    ## Prefixed so the cleanup sweep would recognise it, in the unlikely event
    ## that a server creates it behind our back (see PROBE_CALENDAR_PREFIXES).
    MISSING_CAL_ID = "caldav-server-checker-does-not-exist"

    def _run_check(self) -> None:
        self._probe_missing_object()
        self._probe_missing_collection()

    NO_ERROR = {"support": "broken", "behaviour": "no error raised for a non-existing resource"}

    @staticmethod
    def _deviation_or_outage(exc, deviation):
        """Classify a DAVError as a deviation from the RFC, a server failure, or a bad minute.

        ``deviation`` is the behaviour text for the first, with ``{name}``
        standing in for the exception class.
        """
        if refusal_status(exc) is None:
            return {"support": "unknown", "behaviour": f"cannot test, no answer from the server ({exc})"}
        status = dav_error_status(exc)
        if is_server_failure(status):
            return {
                "support": "ungraceful",
                "behaviour": f"the server answered {status} ({type(exc).__name__})",
            }
        if status is not None and status >= 500:
            return {
                "support": "unknown",
                "behaviour": f"cannot test, the server answered {status} ({type(exc).__name__}) - possibly transient",
            }
        return {"support": "unsupported", "behaviour": deviation.format(name=type(exc).__name__)}

    def _probe_missing_object(self) -> None:
        feature = "non-existing-raises-not-found.object"
        cal = self.checker.calendar
        missing = url_object(cal, "csc_does_not_exist_probe")

        ## Ask the server first, with the library's rescue switched off:
        ## load() retries a failed GET as a calendar-multiget REPORT against
        ## the parent collection, and a server that answers 403 for anything
        ## non-existing (Robur) is reported as a 404 inside that multistatus.
        ## Probing through the rescue can therefore only ever observe "full".
        raw_error = None
        try:
            missing.load(multiget_fallback=False)
        except NotFoundError:
            self.set_feature(feature, True)
            return
        except DAVError as e:
            ## AuthorizationError (a DAVError subclass) is the common case: a
            ## 403 rather than a 404, which is a legitimate choice.
            raw_error = type(require_answer(e)).__name__
        else:
            self.set_feature(feature, self.NO_ERROR)
            return

        ## The server did not answer 404 - but the caller may still get the
        ## NotFoundError it expects, out of the multiget fallback.  That is a
        ## quirk rather than a breakage: nothing downstream has to care.
        try:
            missing.load()
        except NotFoundError:
            self.set_feature(
                feature,
                {
                    "support": "quirk",
                    "behaviour": f"a direct lookup raises {raw_error}; the NotFoundError comes out of load()'s calendar-multiget fallback, where the server reports the missing href with an inner 404",
                },
            )
        except DAVError as e:
            self.set_feature(feature, self._deviation_or_outage(e, "raises {name} instead of NotFoundError"))
        else:
            self.set_feature(feature, self.NO_ERROR)

    def _probe_missing_collection(self) -> None:
        feature = "non-existing-raises-not-found.collection"
        ## On a server that creates calendars on first access, looking up a
        ## non-existing calendar would create the very thing we are probing for.
        ## Record it unknown rather than leaving it unset: its sibling says
        ## nothing about it, so there is nothing to fall back on.
        if self.checker.features_checked.is_supported("create-calendar.auto"):
            self.set_feature(
                feature,
                {
                    "support": "unknown",
                    "behaviour": "not probed: the server creates calendars on first access, so looking one up would create it",
                },
            )
            return
        ## ...and "we never found out whether it auto-creates" is not licence to
        ## try: is_supported() is False for unknown just as for unsupported, so
        ## a CheckMakeDeleteCalendar that raised would let the probe create the
        ## very calendar it then reports as non-existing.
        if self.feature_undeterminated("create-calendar.auto"):
            self.set_feature(
                feature,
                {
                    "support": "unknown",
                    "behaviour": "not probed: create-calendar.auto was never established, so a lookup might create the calendar",
                },
            )
            return
        missing = self.checker.principal.calendar(cal_id=self.MISSING_CAL_ID)
        try:
            missing.get_events()
        except NotFoundError:
            self.set_feature(feature, True)
        except DAVError as e:
            self.set_feature(
                feature,
                self._deviation_or_outage(e, "a non-existing calendar raises {name} instead of NotFoundError"),
            )
        else:
            self.set_feature(
                feature,
                {"support": "broken", "behaviour": "no error raised for a non-existing calendar"},
            )


class CheckSynchronousWrite(Check):
    """Is a write observable once the server has answered it with success?

    Servers like Infomaniak/SabreDAV process writes asynchronously: a PUT
    returns before the object can be read back.  The CalDAV library's answer is
    ``synchronous-write`` declared unsupported with a ``delay`` - sleep after
    every write - but that value has to be put into a server profile by hand,
    and until somebody measures it the tester mis-probes the server instead of
    reporting it as slow.  This check makes it an observation rather than only
    a setting.

    It PUTs one object and times how long it takes to become readable *by direct
    GET*.  Not by search: a search read-back would re-measure ``search-cache``,
    which is a different peculiarity with a different remedy, and a server can
    have either without the other.  Nothing is polled unless the first read-back
    fails, so a synchronous server pays one extra GET and no waiting at all.

    Only a delayed save-load makes writes ``unsupported``, and its ``delay``
    is the save-load delay alone.  Calendar delays are recorded on
    ``synchronous-write.create-calendar`` and ``.delete-calendar`` by the
    calendar probe (they are only noted here): a blanket
    post-write sleep sized to them would slow every PUT for the sake of the
    odd MKCALENDAR.
    ``fragile`` - asynchronous, but too fast to catch - is never reported: one
    probe cannot tell it from ``full``.
    """

    depends_on = {PrepareCalendar}
    features_to_be_checked = {"synchronous-write"}

    def _configured(self):
        """The delay the server profile asks a client to sleep, or 0."""
        return self.checker.configured_write_delay

    def _passthrough(self, why):
        """Report the configured value when the delay could not be observed.

        A configured value is the best guess available when nothing can be
        probed - but it is a guess, and the observed feature set is otherwise a
        record of observations, so it says so rather than reading as one.
        """
        configured = self._configured()
        if not configured:
            self.set_feature("synchronous-write", {"support": "unknown", "behaviour": why})
            return
        self.set_feature(
            "synchronous-write",
            {
                "support": self.checker.expected_features.is_supported("synchronous-write", str),
                "behaviour": f"writes processed asynchronously; waiting ~{configured}s after every write",
                "delay": configured,
                "note": f"passed through from the server profile, not probed ({why})",
            },
        )

    def _measure_save_load(self):
        """Seconds until a freshly PUT object is readable, or None if never.

        Returns 0 on a server that answers immediately, which is the interesting
        common case: it is what tells "no delay" apart from "not measured".
        """
        cal = self.checker.calendar
        ## Same year as the reusable fixtures, but computed rather than read off
        ## the checker: the probe never searches for this object (it is fetched
        ## by direct URL and deleted again), so it is not tied to whatever
        ## PrepareCalendar settled on.
        base = _base_year()
        try:
            cal.save_object(
                Event,
                summary="synchronous-write probe",
                uid=WRITE_DELAY_UID,
                dtstart=datetime(base, 1, 1, 9, 0, 0, tzinfo=utc),
                dtend=datetime(base, 1, 1, 10, 0, 0, tzinfo=utc),
            )
        except (DAVError, AuthorizationError):
            return None

        obj = url_object(cal, WRITE_DELAY_UID, Event)
        waited = 0
        while True:
            try:
                obj.load()
                return waited
            except DAVError:
                if waited >= self.checker.delay_probe_timeout:
                    return None
                time.sleep(1)
                waited += 1

    def _cleanup(self):
        try:
            url_object(self.checker.calendar, WRITE_DELAY_UID, Event).delete()
        except Exception:
            pass

    def _run_check(self):
        if self.checker.calendar is None:
            self._passthrough("no calendar to write to")
            return

        ## Measuring the delay with the delay in place measures nothing: the
        ## sleep has already happened by the time the read-back is issued.
        with self.checker.without_write_delay():
            try:
                save_load = self._measure_save_load()
            finally:
                self._cleanup()

        if save_load is None:
            self._passthrough("the probe object never became readable")
            return

        ## What the calendar lifecycle probe measured, if it ran.  A retried
        ## request is not an asynchronous one, so fragile delays do not count.
        checked = self.checker.features_checked
        create = asynchronous_delay(checked.is_supported("synchronous-write.create-calendar", dict))
        delete = asynchronous_delay(checked.is_supported("synchronous-write.delete-calendar", dict))

        notes = []
        if save_load:
            notes.append(f"a new object takes ~{save_load}s to become readable")
        if create:
            notes.append(f"create-calendar takes ~{create}s")
        if delete:
            notes.append(f"delete-calendar takes ~{delete}s")

        if save_load:
            ## An object write is not observable on return, which is what a
            ## blanket post-write sleep is for.
            self.set_feature(
                "synchronous-write",
                {
                    "support": "unsupported",
                    "behaviour": "; ".join(notes) + " - consider configuring a delay for this server",
                    "delay": save_load,
                    "save-load-delay": save_load,
                },
            )
            return

        ## Delayed collection writes alone do not make writes asynchronous:
        ## synchronous-write.create-calendar and .delete-calendar record those
        ## delays themselves, and the library waits for them there.
        self.set_feature("synchronous-write", {"support": "full", "save-load-delay": save_load})


def _load_by_get(obj):
    """Load ``obj`` by a GET and nothing else.

    caldav's load() falls back to a calendar-multiget, and after a 404 to a
    search by UID.  A caldav without load(fallbacks=...) still does the
    latter: there only the multiget is turned off.
    """
    if "fallbacks" in inspect.signature(CalendarObjectResource.load).parameters:
        return obj.load(fallbacks=False)
    return obj.load(multiget_fallback=False)


@contextlib.contextmanager
def proppatch_wait(client, node):
    """Run a block with the library waiting after a PROPPATCH as ``node`` says.

    The library reads ``synchronous-write.proppatch`` off the features the
    client holds - during a check, what has been observed so far - so the
    block gets a copy with that one feature replaced.
    """
    saved = client.features
    replaced = FeatureSet(saved)
    replaced.copy_feature_set({"synchronous-write.proppatch": node}, collapse=False)
    client.features = replaced
    try:
        yield
    finally:
        client.features = saved


def proppatch_margin(check, measured) -> int:
    """How long to let the library wait after a PROPPATCH during a probe.

    Neither the delay measured in this run (one sample of a delay that
    varies) nor the configured one can be trusted alone, and waiting too
    little makes a written property look read-only - so the larger of
    twice the measured delay and the configured one.
    """
    configured = asynchronous_delay(check.checker.expected_features.is_supported("synchronous-write.proppatch", dict))
    return max(2 * (measured or 0), configured)


class _Remove(BaseElement):
    tag = ns("D", "remove")


def remove_property(cal, element) -> None:
    """PROPPATCH-remove ``element`` (a class) from ``cal``.

    How a probe puts back a property the calendar did not have: setting it
    to an empty value leaves an empty property, which is not what was there.
    The library has no call for it, so the request is built here.  Raises
    PropsetError when the server refuses.
    """
    root = dav.PropertyUpdate() + (_Remove() + (dav.Prop() + element()))
    response = cal.client.proppatch(str(cal.url), DAVObject._build_xml_body(cal, root))
    if response.status >= 400 or (response.status == 207 and not response.all_statuses_ok()):
        raise PropsetError(f"removing {element.tag} answered {response.status}")


def restore_property(cal, element, original) -> None:
    """Put ``element`` back to ``original``, removing it where that is None."""
    if original is None:
        remove_property(cal, element)
    else:
        cal.set_properties([element(original)])


class CheckProppatchDelay(Check):
    """Is a PROPPATCH observable once the server has answered it?

    Infomaniak answers a PROPPATCH at once, but PROPFIND keeps returning the
    old display name for ~10s, while a PUT is readable immediately - so
    CheckSynchronousWrite, which times a PUT, cannot see it.  The library
    waits for such a server when ``synchronous-write.proppatch`` carries a
    ``delay``, and this check measures that delay.

    It renames the calendar and times how long PROPFIND keeps showing the old
    name, with both the sleep after every write and the library's own wait
    suspended, then puts the name back.  The display name is used because
    every server stores it; the colour and order probes depend on this check,
    so the library waits for their writes too.
    """

    depends_on = {PrepareCalendar}
    features_to_be_checked = {"synchronous-write.proppatch"}

    def _timeout(self):
        ## Infomaniak takes ~10-11s, so the general 10s floor is not enough;
        ## and as with the other delay probes, wait out twice what is configured.
        own = self.expected_features.is_supported("synchronous-write.proppatch", dict).get("delay") or 0
        return max(30, self.checker.delay_probe_timeout, 2 * own)

    def _display_name(self, cal):
        return cal.get_properties([dav.DisplayName()]).get(dav.DisplayName.tag)

    def _run_check(self):
        cal = self.checker.calendar
        feature = "synchronous-write.proppatch"
        if cal is None:
            self.set_feature(feature, {"support": "unknown", "behaviour": "no calendar to write to"})
            return
        original = self._display_name(cal)
        if original and original.startswith(PROPPATCH_PROBE_NAME):
            ## A run killed between the rename and the restore left this
            ## behind; restoring it would keep it for good
            original = self.expected_features.is_supported("test-calendar.compatibility-tests", dict).get(
                "name", TEST_CALENDAR_NAME
            )
        probe = f"{PROPPATCH_PROBE_NAME}{uuid.uuid4().hex[:8]}"
        waited = 0
        try:
            with self.checker.without_write_delay(), proppatch_wait(cal.client, {"support": "full"}):
                try:
                    cal.set_properties([dav.DisplayName(probe)])
                except (DAVError, AuthorizationError) as e:
                    self.set_feature(feature, {"support": "unknown", "behaviour": f"cannot set the display name ({e})"})
                    return
                ## Wall-clock time, not a count of sleeps: each PROPFIND
                ## takes a fraction of a second too, and counting only the
                ## sleeps read Infomaniak's ~10s as 7.
                start = time.monotonic()
                stale = False
                while self._display_name(cal) == original:
                    stale = True
                    if time.monotonic() - start >= self._timeout():
                        self.set_feature(
                            feature,
                            {
                                "support": "unknown",
                                "behaviour": f"the display name did not change in {self._timeout()}s",
                            },
                        )
                        return
                    time.sleep(1)
                ## Only a stale read makes it a delay: the first read-back's
                ## own latency would otherwise round every server up to 1s.
                waited = math.ceil(time.monotonic() - start) if stale else 0
            if waited:
                self.set_feature(
                    feature,
                    {
                        "support": "unsupported",
                        "behaviour": f"a PROPPATCH takes ~{waited}s to show in PROPFIND",
                        "delay": waited,
                    },
                )
            else:
                self.set_feature(feature, True)
        finally:
            ## After the verdict is recorded, so the library waits for this
            ## write: the next probe must not see the probe name.  With the
            ## same margin as CheckCalendarProperties, for the same reason.
            try:
                with contextlib.ExitStack() as stack:
                    if margin := proppatch_margin(self, waited):
                        stack.enter_context(proppatch_wait(cal.client, {"support": "unsupported", "delay": margin}))
                    restore_property(cal, dav.DisplayName, original)
            except (DAVError, AuthorizationError):
                logging.warning("Could not restore the display name of %s after probing it", cal.url)


class CheckMutable(Check):
    """
    Checks whether the server allows modification of existing calendar objects.

    Modifies the SUMMARY of csc_simple_event1, saves it, reloads it, and
    verifies the server accepted the update.  Replaces the old 'no_overwrite'
    compatibility flag.
    """

    depends_on = {PrepareCalendar}
    features_to_be_checked = {"save-load.mutable"}

    def _run_check(self) -> None:
        cal = self.checker.calendar
        uid = "csc_simple_event1"

        ## OX answers a UID calendar-query with 403 Forbidden rather than a 404,
        ## so fall back to a direct-URL GET on any lookup failure.
        try:
            event = cal.event_by_uid(uid)
        except (NotFoundError, AuthorizationError, DAVError):
            event = url_object(cal, uid)
            event.load()

        vevent = event.icalendar_instance.walk("VEVENT")[0]
        original_summary = str(vevent.get("SUMMARY", ""))
        modified_summary = original_summary + " (mutable-check)"

        try:
            vevent["SUMMARY"] = modified_summary
            event.save()
            event.load()

            vevent_reloaded = event.icalendar_instance.walk("VEVENT")[0]
            current_summary = str(vevent_reloaded.get("SUMMARY", ""))

            if current_summary == modified_summary:
                self.set_feature("save-load.mutable")
            else:
                self.set_feature(
                    "save-load.mutable",
                    {"support": "broken", "behaviour": "modification not reflected after save and reload"},
                )
        except (DAVError, AuthorizationError) as exc:
            require_answer(exc)
            self.set_feature("save-load.mutable", False)
        finally:
            try:
                vevent_restore = event.icalendar_instance.walk("VEVENT")[0]
                vevent_restore["SUMMARY"] = original_summary
                event.save()
            except Exception:
                pass


class CheckCalendarProperties(Check):
    """
    Checks support for the nonstandard Apple/Mozilla calendar collection
    properties calendar-color and calendar-order.

    These are not described by RFC4791/RFC5545 but are supported by quite some
    server implementations.  Replaces the old 'calendar_color' / 'calendar_order'
    compatibility flags.

    Each property is probed by setting two distinct values in turn and reading
    them back, which tells the four cases apart:
      * the stored value tracks the input verbatim -> full
      * the stored value tracks the input but the server transformed it (e.g. a
        colour name normalised to its hex form) -> full, with a behaviour note
      * the same value comes back regardless of what was set (the property is
        effectively read-only) -> broken, with a behaviour note (but
        unsupported for calendar-color.name, see below)
      * the answers differ, but neither is what was written and both are
        values the property showed earlier, in this probe or another (a server
        replaying old state, which depends on the writes in between) -> fragile
      * nothing is stored, or the server rejects the property with an error ->
        unsupported (rejecting a nonstandard extension is not an RFC breach)

    calendar-color is probed with a hex value, its de facto format.  Colour
    names ("blue") are probed as calendar-color.name.  A server that ignores
    them - the same, unchanged colour keeps coming back - is graded
    unsupported there rather than broken, as hex is all a client can count
    on anyway.  Rejecting or dropping them is unsupported as for any property.
    """

    ## CheckProppatchDelay first: once the delay is recorded, the library
    ## waits out each set_properties() below, and the read-backs see the
    ## new value instead of grading the property read-only.
    depends_on = {PrepareCalendar, CheckProppatchDelay}
    features_to_be_checked = {"calendar-color", "calendar-color.name", "calendar-order"}
    _seen_values: dict[str, set]
    _originals: dict

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._seen_values = {}
        ## What each property was before the first probe of it: the colour
        ## probes share one, and a server applying the restore late would
        ## hand the second probe the first one's probe value instead
        self._originals = {}

    def _run_check(self) -> None:
        cal = self.checker.calendar
        ## The measured delay is one sample of a delay that varies (2-11s on
        ## Infomaniak); the library stops waiting as soon as the value changes,
        ## so a generous margin costs a quick server nothing.
        measured = asynchronous_delay(self.checker.features_checked.is_supported("synchronous-write.proppatch", dict))
        with contextlib.ExitStack() as stack:
            if margin := proppatch_margin(self, measured):
                stack.enter_context(proppatch_wait(cal.client, {"support": "unsupported", "delay": margin}))
            self._probe("calendar-color", ical.CalendarColor, "#FF0000FF", "#00FF00FF", cal)
            self._probe("calendar-color.name", ical.CalendarColor, "blue", "green", cal, read_only="unsupported")
            self._probe("calendar-order", ical.CalendarOrder, "12", "34", cal)

    def _probe(self, feature, element, v1, v2, cal, read_only="broken") -> None:
        ## The probe works by *writing* the property, so whatever was there
        ## first has to go back.  --caldav-calendar may well point at the
        ## user's real calendar (it is the documented mode for servers without
        ## MKCALENDAR), and silently repainting it would be exactly the kind of
        ## damage the rest of this tool takes care to avoid.
        if element.tag in self._originals:
            original = self._originals[element.tag]
        else:
            try:
                original = cal.get_properties([element()]).get(element.tag)
            except (DAVError, AuthorizationError) as exc:
                ## Without the value it had, it cannot be put back: not written
                self.set_feature(
                    feature,
                    {"support": "unknown", "behaviour": f"cannot test, the value to put back cannot be read ({exc})"},
                )
                return
            self._originals[element.tag] = original
        ## every value this property has shown so far, in this probe or an
        ## earlier one: a server that answers a write with one of them has
        ## not stored what was written, nor a version of it
        seen = self._seen_values.setdefault(element.tag, set())
        seen.add(original)
        try:
            got1 = self._set_get(element, v1, cal)
            got2 = self._set_get(element, v2, cal)
        except (DAVError, AuthorizationError) as exc:
            ## The server declined the nonstandard property with an error.
            require_answer(exc)
            self.set_feature(feature, False)
            return
        finally:
            self._restore(element, original, cal)
        known = set(seen)
        seen.update((got1, got2))
        if not got1 and not got2:
            ## The property was silently dropped.
            self.set_feature(feature, False)
        elif got1 == v1 and got2 == v2:
            ## Round-trips verbatim.
            self.set_feature(feature, True)
        elif got1 != got2 and got1 in known and got2 in known:
            ## Neither answer is what was written, yet they differ: the
            ## server replays values it showed before, depending on the
            ## writes that went in between (OX App Suite, for names).
            self.set_feature(
                feature,
                {
                    "support": "fragile",
                    "behaviour": f"answers {v1!r} and {v2!r} with colours shown before ({got1!r}, then {got2!r})",
                },
            )
        elif got1 != got2:
            ## The stored value tracks the input but was transformed by the
            ## server (e.g. the colour name "blue" normalised to a hex value).
            self.set_feature(
                feature,
                {"support": "full", "behaviour": f"value normalised ({v1!r} stored as {got1!r})"},
            )
        else:
            ## The input has no effect: the same value comes back no matter
            ## what we set: read-only.
            self.set_feature(
                feature,
                {"support": read_only, "behaviour": f"read-only (set {v1!r}/{v2!r}, got {got1!r}/{got2!r})"},
            )

    def _set_get(self, element, value, cal):
        cal.set_properties([element(value)])
        return cal.get_properties([element()]).get(element.tag)

    def _restore(self, element, original, cal) -> None:
        """Put the property back the way the probe found it.

        A calendar that had no such property has it removed again; a server
        that refuses leaves us no better option than the warning.
        """
        try:
            restore_property(cal, element, original)
        except (DAVError, AuthorizationError):
            logging.warning(
                "Could not restore %s on %s after probing it; it may be left at the probe value",
                element.tag,
                getattr(cal, "url", "the calendar"),
            )


class CheckIfMatchOptional(Check):
    """
    Checks whether an existing object can be repeatedly overwritten by a fresh
    PUT that carries no If-Match etag.

    OX App Suite enforces optimistic concurrency and rejects such a blind
    overwrite with 409 Conflict (it tolerates the first overwrite, then refuses
    subsequent no-If-Match PUTs).  An etag-conditional save() still works, so
    save-load.mutable stays full - this is a distinct, finer capability.
    """

    depends_on = {PrepareCalendar}
    features_to_be_checked = {"save-load.mutable.if-match-optional"}

    def _run_check(self) -> None:
        cal = self.checker.calendar
        uid = "csc_put_overwrite"
        ts = (datetime.now(tz=utc) + timedelta(days=30)).strftime("%Y%m%dT%H%M%SZ")
        end = (datetime.now(tz=utc) + timedelta(days=30, hours=1)).strftime("%Y%m%dT%H%M%SZ")
        data = (
            "BEGIN:VCALENDAR\nVERSION:2.0\nPRODID:-//caldav-server-tester//EN\n"
            f"BEGIN:VEVENT\nUID:{uid}\nDTSTAMP:{ts}\nDTSTART:{ts}\nDTEND:{end}\n"
            "SUMMARY:put-overwrite check\nEND:VEVENT\nEND:VCALENDAR\n"
        )
        ## Use a dedicated, freshly-created object so the result is independent of
        ## how many times the shared probe events have already been PUT.
        try:
            cal.add_event(data)
        except (DAVError, PutError):
            self.set_feature("save-load.mutable.if-match-optional", None)
            return

        try:
            ## Two blind (no If-Match) overwrites - servers that enforce optimistic
            ## concurrency (e.g. OX) tolerate the first then reject the second with 409.
            for _ in range(2):
                Event(cal.client, data=data, parent=cal).save()
            self.set_feature("save-load.mutable.if-match-optional")
        except (DAVError, PutError) as exc:
            require_answer(exc)
            self.set_feature("save-load.mutable.if-match-optional", False)
        finally:
            try:
                url_object(cal, uid).delete()
            except Exception:
                pass


## RFC 9110 section 8.8.3: entity-tag = [ "W/" ] DQUOTE *etagc DQUOTE
ENTITY_TAG = re.compile(r'(W/)?"[^"]*"')
## The opaque-tag of RFC 9110 section 8.8.3 without its quotes: etagc only
BARE_ETAG = re.compile(r"[\x21\x23-\x7e\x80-\xff]+")


class _StatusOnly(NamedTuple):
    """An answer the client raised rather than returned: its status, and the
    preconditions of its DAV:error body, are all there is."""

    status: int
    preconditions: tuple = ()
    body: bytes | None = None


class _Unauthorized(int):
    """An authorization refusal whose status the client did not keep: compares
    as 403, and says "401/403" in text.  A recognisable 401 never gets here, it
    is no answer (see refusal_status)."""

    def __new__(cls):
        return super().__new__(cls, 403)

    def __str__(self):
        return "401/403"

    def __format__(self, spec):
        return format(str(self), spec)


class _RawPut:
    """PUTs that bypass save(), for probes that need the raw answer: the
    library hides headers, statuses and preconditions a probe has to see."""

    ## Names the probe in the objects it stores, should one be left behind
    LABEL = "put-etag"
    ## The checker attribute holding the calendar the probe stores in
    CALENDAR = "calendar"

    def _url(self, name):
        return str(getattr(self.checker, self.CALENDAR).url.join(f"{name}.ics"))

    def _ical(self, uid, summary=None, floating=False, extra="", vtimezone=None, todo=False, tzid=None):
        """An event at the fixture year's 20 January 12:00 UTC, or at 12:00
        wherever the user is with ``floating``, or in the time zone of the
        ``vtimezone`` text, which goes along, or in the ``tzid`` one, without
        a VTIMEZONE; ``extra`` is more lines.  With ``todo``, a task starting
        then and due an hour later."""
        year = self.checker.fixture_base_year
        if vtimezone:
            tzid = re.search(r"^TZID:(.*)$", vtimezone, re.MULTILINE)[1].strip()
        utc = "" if floating or tzid else "Z"
        tzid = f";TZID={tzid}" if tzid else ""
        component = "VTODO" if todo else "VEVENT"
        return (
            "BEGIN:VCALENDAR\r\n"
            "VERSION:2.0\r\n"
            f"PRODID:-//caldav-server-tester//{self.LABEL} probe//EN\r\n"
            f"{vtimezone or ''}"
            f"BEGIN:{component}\r\n"
            f"UID:{uid}\r\n"
            f"DTSTAMP:{year}0120T120000Z\r\n"
            f"DTSTART{tzid}:{year}0120T120000{utc}\r\n"
            f"{'DUE' if todo else 'DTEND'}{tzid}:{year}0120T130000{utc}\r\n"
            f"SUMMARY:{summary or self.LABEL + ' probe'}\r\n"
            f"{extra}"
            f"END:{component}\r\n"
            "END:VCALENDAR\r\n"
        )

    def _get(self, url):
        """The answer to a GET, or None where it failed."""
        try:
            response = self.client.request(url)
        except (DAVError, OSError):
            return None
        return response if self._ok(response) else None

    def _get_status(self, url):
        """The status a GET of ``url`` answers with, None for no answer."""
        try:
            return self._status(self.client.request(url))
        except (DAVError, OSError):
            return None

    def _get_etag(self, url):
        """The ETag header a GET answers with, or None."""
        response = self._get(url)
        return response.headers.get("Etag") if response is not None else None

    @staticmethod
    def _answer(request, *args):
        try:
            return request(*args)
        except AuthorizationError as exc:
            ## 401/403 are raised before a response exists, but they are answers
            ## - except a 401 on a session already logged in.
            if refusal_status(exc) is None:
                return None
            return _StatusOnly(
                dav_error_status(exc) or _Unauthorized(),
                tuple(getattr(exc, "preconditions", ())),
                getattr(exc, "body", None),
            )
        except (DAVError, OSError):
            ## Rate limited for longer than the client waits, or no answer at all.
            return None

    def _put(self, url, ical, if_match=None, if_none_match=None):
        headers = {"Content-Type": "text/calendar; charset=utf-8"}
        if if_match is not None:
            headers["If-Match"] = if_match
        if if_none_match is not None:
            headers["If-None-Match"] = if_none_match
        return self._answer(self.client.put, url, ical, headers)

    def _delete_if_match(self, url, etag):
        return self._answer(self.client.delete, url, {"If-Match": etag})

    def _delete(self, url):
        try:
            self.client.delete(url)
        except Exception:
            pass

    @staticmethod
    def _status(response):
        """The status of an answer that says something about the server: None
        for no answer, and for a gateway, overload or rate-limit status."""
        if response is None or response.status == 429 or response.status in TRANSIENT_STATUSES:
            return None
        return response.status

    @staticmethod
    def _graded(support, *notes):
        return {"support": support, "behaviour": "; ".join(notes)} if notes else support

    @staticmethod
    def _ok(response) -> bool:
        return response is not None and 200 <= response.status < 300

    @staticmethod
    def _preconditions(response):
        """The precondition tags of the DAV:error body of an answer."""
        if isinstance(response, _StatusOnly):
            return response.preconditions
        return tuple(parse_preconditions(getattr(response, "raw", None)))


class CheckPutEtag(_RawPut, Check):
    """
    Checks the ETag header a PUT answers with, and whether a conditional PUT
    carrying it is accepted; then whether the ``*`` conditions are honoured.

    Bedework 5 percent-encodes the quotes in its PUT response (``%22...%22``,
    where a GET gives the quoted form) and refuses the encoded form in If-Match
    with 412.  The CalDAV library decodes that shape, so save() hides it and
    the probe reads the raw response.

    RFC 9110 section 13.1.1 has ``If-Match: *`` hold where the object exists,
    and section 13.1.2 ``If-None-Match: *`` where it does not, so each is tried
    on an existing object and on a missing one.  Bedework (3 and 5) has
    If-Match backwards: 412 on the existing object, 201 on the missing one.
    Zimbra compares ``*`` as a literal etag, so If-Match: * never holds and
    If-None-Match: * always does - it overwrites, and so does SOGo, which
    ignores both.  Bedework refuses If-None-Match: * on an existing object
    with 412 for the same UID, but with 500 for another one, which is what a
    new object saved under a taken name carries; so where the same UID got
    412, another UID is tried too.  The library sends If-None-Match: * on save(no_overwrite=True)
    where save.if-none-match is full, so refusing to create is worse than
    overwriting: every such save of a new object would fail.
    """

    depends_on = {PrepareCalendar}
    WILDCARD = "save-load.mutable.if-match-wildcard"
    IF_NONE_MATCH = "save.if-none-match"
    STORED = "save.etag.matches-stored"
    features_to_be_checked = {"save.etag", STORED, WILDCARD, IF_NONE_MATCH}
    ## One missing object per condition: an If-Match: * that is ignored or
    ## backwards creates its object, which would then exist for the other.
    MISSING = ("csc_put_etag_missing_1", "csc_put_etag_missing_2")

    def _run_check(self) -> None:
        url = self._url("csc_put_etag")
        ical = self._ical("csc_put_etag")
        created = self._put(url, ical)
        if not self._ok(created):
            for feature in self.features_to_be_checked:
                self.set_feature(feature, None)
            return
        try:
            ## Read back before _grade_etag PUTs again: what an update adds
            ## (LAST-MODIFIED, SEQUENCE) says nothing about the create's ETag
            stored = self._get(url)
            self._grade_etag(url, ical, created.headers.get("Etag"))
            ## Whether an unusable ETag matches the stored object is moot:
            ## left to derive from save.etag
            if self.checker._features_checked.is_supported("save.etag", str) != "broken":
                self.set_feature(self.STORED, self._grade_stored(stored, ical, created.headers.get("Etag")))
            ## A run that died half-way may have left a "missing" object behind.
            for name in self.MISSING:
                self._delete(self._url(name))
            self.set_feature(self.WILDCARD, self._grade_wildcard(url, ical))
            self.set_feature(self.IF_NONE_MATCH, self._grade_if_none_match(url, ical))
        finally:
            for probe_url in (url, *map(self._url, self.MISSING)):
                self._delete(probe_url)

    def _grade_stored(self, response, ical, etag):
        """RFC 4791 section 5.3.4 lets a server store an object otherwise than
        sent, but then it MUST NOT answer the PUT with a strong ETag."""
        if response is None:
            return self._graded("unknown", "cannot test, the object could not be read back")
        ## The library turns CRLF into LF in .raw, and keeps the bytes as
        ## received beside it; without them, line endings can't be compared
        body = getattr(response, "_raw_body", None)
        if isinstance(body, bytes) and body:
            stored = body.decode("utf-8", "replace")
        else:
            stored = response.raw if isinstance(response.raw, str) else response.raw.decode("utf-8", "replace")
            ical = ical.replace("\r\n", "\n")
            stored = stored.replace("\r\n", "\n")
        if stored == ical:
            return "full"
        what = self._difference(ical, stored)
        if etag and not etag.startswith("W/"):
            return self._graded("broken", f"stored with {what}, yet the PUT answered with a strong ETag")
        return self._graded("full", f"stored with {what}, and the PUT answered without a strong ETag")

    @staticmethod
    def _difference(sent, stored):
        """What the server changed, in a few words."""

        def names(lines):
            return [re.split(r"[;:]", line, maxsplit=1)[0].upper() for line in lines]

        if sent.replace("\r\n", "\n") == stored.replace("\r\n", "\n"):
            return "other line endings"
        notes = ["other line endings"] if ("\r\n" in sent) != ("\r\n" in stored) else []
        sent_lines, stored_lines = unfolded_lines(sent), unfolded_lines(stored)
        if sent_lines == stored_lines:
            return ", ".join([*notes, "other folding"])
        added = [n for n in dict.fromkeys(names(stored_lines)) if n not in names(sent_lines)]
        removed = [n for n in dict.fromkeys(names(sent_lines)) if n not in names(stored_lines)]
        changed = [n for line in sent_lines if line not in stored_lines for n in names([line]) if n not in removed]
        if added:
            notes.append(f"{' and '.join(added)} added")
        if removed:
            notes.append(f"{' and '.join(removed)} removed")
        if changed:
            notes.append(f"{' and '.join(dict.fromkeys(changed))} changed")
        if not (added or removed or changed):
            notes.append("its properties reordered")
        return ", ".join(notes)

    def _grade_wildcard(self, url, ical):
        """``If-Match: *`` on the existing object grades; the missing object
        tells "never holds" from "holds backwards"."""
        existing = self._status(self._put(url, ical, if_match="*"))
        name = self.MISSING[0]
        absent = self._status(self._put(self._url(name), self._ical(name), if_match="*"))
        notes = []
        creates = absent is not None and 200 <= absent < 300
        if existing is None:
            return self._graded("unknown", "cannot test, If-Match: * on an existing object got no answer", *notes)
        if existing == 412:
            if creates:
                return self._graded(
                    "broken",
                    "If-Match: * holds backwards: refused with 412 on an existing object, and creates a missing object",
                    *notes,
                )
            if absent is None:
                notes.insert(
                    0, "If-Match: * on a missing object got no answer, so holding backwards (broken) is not ruled out"
                )
            return self._graded("unsupported", *notes)
        if not 200 <= existing < 300:
            ## A 403 included: the same PUT went through unconditionally a
            ## moment ago, so what is refused is the condition.
            return self._graded("ungraceful", f"If-Match: * on an existing object answered {existing}", *notes)
        if creates:
            return self._graded("broken", f"If-Match: * is ignored: it created a missing object ({absent})", *notes)
        if absent is not None and absent != 412:
            notes.insert(0, f"If-Match: * on a missing object answered {absent} rather than 412")
        return self._graded("full", *notes)

    def _grade_if_none_match(self, url, ical):
        """``If-None-Match: *`` must refuse the existing object with 412 and
        create the missing one."""
        existing = self._status(self._put(url, ical, if_none_match="*"))
        name = self.MISSING[1]
        absent = self._status(self._put(self._url(name), self._ical(name), if_none_match="*"))
        overwrote = existing is not None and 200 <= existing < 300
        if existing is None:
            return self._graded("unknown", "cannot test, If-None-Match: * on an existing object got no answer")
        if absent == 412:
            if overwrote:
                return self._graded(
                    "broken",
                    "If-None-Match: * holds backwards: it overwrote an existing object and refused to create a missing object",
                )
            return self._graded("broken", "If-None-Match: * refused to create a missing object")
        if overwrote:
            return self._graded("unsupported", "If-None-Match: * overwrote an existing object")
        if existing != 412:
            ## The object is kept, but the library reads only 412 as "exists".
            return self._graded(
                "ungraceful", f"If-None-Match: * on an existing object answered {existing} rather than 412"
            )
        ## A new object saved under a taken name has another UID.  Bedework (3
        ## and 5) refuses the same UID with 412, and another one with 500.
        other = self._status(self._put(url, self._ical("csc_put_etag_other"), if_none_match="*"))
        if other is not None and 200 <= other < 300:
            return self._graded("unsupported", "If-None-Match: * overwrote an existing object with another UID")
        if other is not None and other != 412:
            return self._graded(
                "ungraceful",
                f"If-None-Match: * on an existing object answered {other} rather than 412, for another UID",
            )
        if other is None:
            ## Graded full, one dropped answer would hide Bedework's 500
            return self._graded(
                "unknown",
                "If-None-Match: * on an existing object got no answer for another UID, "
                "so refusing it otherwise than with 412 (ungraceful) is not ruled out",
            )
        if absent is None:
            ## Graded full, the library would send it on every new object
            return self._graded(
                "unknown",
                "If-None-Match: * on a missing object got no answer, so refusing to create (broken) is not ruled out",
            )
        if not 200 <= absent < 300:
            return self._graded("ungraceful", f"If-None-Match: * on a missing object answered {absent}")
        return "full"

    NO_ANSWER = {"support": "unknown", "behaviour": "cannot test, the If-Match PUT got no answer from the server"}

    def _grade_etag(self, url, ical, etag) -> None:
        if not etag:
            ## RFC 9110 lets a PUT response leave it out; nothing to grade.
            self.set_feature("save.etag", None)
            return
        if ENTITY_TAG.fullmatch(etag):
            ## Before the replay, which may change the etag
            get_etag = self._get_etag(url)
            replay = self._put(url, ical, etag)
            weak = etag.startswith("W/")
            if weak and (self._ok(replay) or (replay is not None and replay.status == 412)):
                ## RFC 9110 section 13.1.1 compares If-Match strongly, so a weak
                ## etag can never match: a 412 is the server following the RFC,
                ## and the library never sends one anyway.  Where a GET gives a
                ## strong one that holds (GMX), a client keeping the PUT etag
                ## has lost its lost-update protection.
                if self._ok(replay):
                    ## A server comparing weakly took it; the object may have a new etag
                    get_etag = self._get_etag(url)
                if (
                    get_etag
                    and ENTITY_TAG.fullmatch(get_etag)
                    and not get_etag.startswith("W/")
                    and self._ok(self._put(url, ical, get_etag))
                ):
                    self.set_feature("save.etag", {"support": "quirk", "behaviour": "weak on PUT, strong on GET"})
                    return
                self.set_feature(
                    "save.etag",
                    {
                        "support": "full",
                        "behaviour": f"weak etag {etag}, which If-Match cannot match (RFC 9110 section 13.1.1)",
                    },
                )
            elif self._ok(replay):
                if get_etag and get_etag != etag:
                    ## RFC 4791 section 5.3.4: a PUT etag says the object is stored as sent
                    self.set_feature(
                        "save.etag",
                        {"support": "full", "behaviour": "a GET gives another etag than the PUT"},
                    )
                else:
                    self.set_feature("save.etag")
            elif self._status(replay) is None:
                self.set_feature("save.etag", self.NO_ANSWER)
            else:
                answer = replay.status
                self.set_feature(
                    "save.etag",
                    {"support": "broken", "behaviour": f"the PUT etag {etag} is refused in If-Match ({answer})"},
                )
            return
        if etag.startswith(("%22", "W/%22")):
            ## Not an entity-tag RFC 9110 allows, but the CalDAV library decodes
            ## a leading %22, so where the decoded form is taken back a client
            ## gets a working etag: a quirk.  Refused decoded too, nothing helps.
            decoded = self._put(url, ical, unquote(etag))
            if self._ok(decoded):
                self.set_feature("save.etag", {"support": "quirk", "behaviour": "percent-encoded"})
            elif self._status(decoded) is None:
                self.set_feature("save.etag", self.NO_ANSWER)
            else:
                self.set_feature(
                    "save.etag",
                    {"support": "broken", "behaviour": "percent-encoded; the decoded etag is refused in If-Match too"},
                )
            return
        if BARE_ETAG.fullmatch(etag):
            ## An entity-tag without its quotes (Robur).  caldav after 3.7.0
            ## quotes a bare ETag header itself (python-caldav/caldav e2bcb7c8),
            ## so where the quoted form is taken back a client gets a working
            ## etag: a quirk.
            quoted = self._put(url, ical, f'"{etag}"')
            if self._ok(quoted):
                self.set_feature("save.etag", {"support": "quirk", "behaviour": "unquoted"})
            elif self._status(quoted) is None:
                self.set_feature("save.etag", self.NO_ANSWER)
            else:
                self.set_feature(
                    "save.etag",
                    {"support": "broken", "behaviour": "unquoted; the quoted etag is refused in If-Match too"},
                )
            return
        self.set_feature("save.etag", {"support": "broken", "behaviour": f"malformed etag {etag!r}"})


## RFC 4791 section 5.3.2.1


class CheckNoUidConflict(_RawPut, Check):
    """
    Checks whether a PUT of an object whose UID another object resource in
    the calendar already holds is refused.

    RFC 4791 section 5.3.2.1 requires it, with the CALDAV:no-uid-conflict
    precondition (Cyrus names RFC 6638's CALDAV:unique-scheduling-object-resource
    instead); 403 or 409 with it, the statuses RFC 4918 section 16 gives a
    failed precondition, is 'full'.  Xandikos and Stalwart answer 412
    with it: a 'quirk', since the library goes by the body.

    A refusal without the precondition is a 'quirk' only where it is
    confirmed to be about the UID: nothing was stored at the URL, and the
    same PUT with another UID goes through.  The library does the first of
    those checks itself before it raises UidConflictError.  A bare 403 is
    'ungraceful' all the same - a read-only calendar answers it too - as is
    any other bare status outside 4xx, and any refusal failing either check
    (one of them getting no answer leaves it 'unknown').  The extra keys 'status'
    and 'precondition' say what a 'quirk' is.

    The parent is graded by a plain PUT, save.no-uid-conflict.if-none-match
    by one carrying If-None-Match: *, as save(no_overwrite=True) sends it
    where save.if-none-match holds (Bedework answers that with a bare 412,
    a plain PUT with 403 and the precondition).  That PUT goes to a URL
    no run used before: the plain one's was just deleted, and a server that
    is slow to delete (Robur, now and then) refuses If-None-Match: * there
    with a bare 412.
    save.no-uid-conflict.href-given says whether the precondition names the
    object holding the UID.
    """

    depends_on = {PrepareCalendar, CheckPutEtag}
    LABEL = "no-uid-conflict"
    FEATURE = "save.no-uid-conflict"
    IF_NONE_MATCH = "save.no-uid-conflict.if-none-match"
    HREF = "save.no-uid-conflict.href-given"
    features_to_be_checked = {FEATURE, IF_NONE_MATCH, HREF}
    UID = "csc_no_uid_conflict"
    ## The object holding the UID and the plain PUT's; the If-None-Match one's
    ## gets a uuid after INM_NAME
    NAMES = ("csc_no_uid_conflict_1", "csc_no_uid_conflict_2")
    INM_NAME = "csc_no_uid_conflict_inm_"
    ## The statuses RFC 4918 section 16 gives a failed precondition
    RFC_REFUSALS = frozenset({403, 409})

    def _run_check(self) -> None:
        first, second = map(self._url, self.NAMES)
        inm = self._url(self.INM_NAME + uuid.uuid4().hex)
        ## A run that died half-way may have left the second object behind.
        self._delete(second)
        try:
            if not self._ok(self._put(first, self._ical(self.UID))):
                for feature in (self.FEATURE, self.IF_NONE_MATCH, self.HREF):
                    self.set_feature(feature, None)
                return
            hrefs = []
            self.set_feature(self.FEATURE, self._probe(second, None, hrefs))
            ## Only where the server handles If-None-Match: *, or a 412 may be about the
            ## header.  Elsewhere the library never sends it, and the child is left to
            ## say what the parent says.
            if self.checker._features_checked.is_supported("save.if-none-match", str) in ("full", "quirk"):
                self.set_feature(self.IF_NONE_MATCH, self._probe(inm, "*", hrefs))
            ## Explicitly unknown without a precondition: the parent's grade says nothing about it
            self.set_feature(self.HREF, ("full" if all(hrefs) else "unsupported") if hrefs else None)
        finally:
            for url in (first, second, inm):
                self._delete(url)

    def _probe(self, url, if_none_match, hrefs):
        """The grade of a PUT of a second object with the UID to ``url``.
        Whether a refusal with the precondition names the holder is
        appended to ``hrefs``."""
        try:
            response = self._put(url, self._ical(self.UID), if_none_match=if_none_match)
            return self._grade(response, url, if_none_match, hrefs)
        finally:
            self._delete(url)

    def _grade(self, response, url, if_none_match, hrefs):
        status = self._status(response)
        if status is None:
            return self._graded("unknown", "cannot test, a second object with the same UID got no answer")
        if 200 <= status < 300:
            return self._graded("unsupported", f"a second object with the same UID was stored ({status})")
        if UID_CONFLICT_PRECONDITIONS.intersection(self._preconditions(response)):
            hrefs.append(UidConflictError(body=self._body(response)).href is not None)
            if status in self.RFC_REFUSALS:
                return "full"
            return self._quirk(status, True, f"refused with {status} and the precondition")
        if status == 403:
            return self._graded("ungraceful", f"refused with {status}, without the precondition: may be anything")
        if not 400 <= status < 500:
            return self._graded("ungraceful", f"a second object with the same UID was answered with {status}")
        stored = self._get_status(url)
        if stored is None:
            return self._graded("unknown", f"refused with a bare {status}, and a GET of the URL got no answer")
        if stored != 404:
            return self._graded("ungraceful", f"refused with a bare {status}, yet a GET of the URL answered {stored}")
        other = self._put(url, self._ical(self.UID + "-other"), if_none_match=if_none_match)
        if self._status(other) is None:
            return self._graded(
                "unknown", f"refused with a bare {status}, and the same PUT with another UID got no answer"
            )
        if not self._ok(other):
            return self._graded(
                "ungraceful",
                f"refused with a bare {status}, and so was the same PUT with another UID ({self._status(other)})",
            )
        return self._quirk(status, False, f"refused with a bare {status}")

    @staticmethod
    def _quirk(status, precondition, behaviour):
        return {"support": "quirk", "status": int(status), "precondition": precondition, "behaviour": behaviour}

    @staticmethod
    def _body(response):
        return response.body if isinstance(response, _StatusOnly) else getattr(response, "raw", None)


class CheckDeleteIfMatch(_RawPut, Check):
    """
    Checks whether a DELETE carrying an If-Match etag the object no longer
    has is refused, and one carrying the current etag goes through.

    RFC 9110 section 13.1.1 has the server refuse it with 412.  SOGo refuses
    a stale If-Match on PUT, but on DELETE it deletes the object anyway.
    The etags are read with GET, as delete(if_match=True) sends the one the
    object was loaded with.

    On an object that does not exist, a DELETE answers 404, and RFC 9110
    section 13.2.1 has the server ignore an If-Match there, since the DELETE
    fails anyway: 404, not 412.
    Baikal and Robur answer 412, so delete(if_match=True) on an object
    someone else deleted reads as an etag mismatch.
    """

    depends_on = {PrepareCalendar}
    LABEL = "delete-if-match"
    FEATURE = "delete.if-match"
    PLAIN = "delete.missing"
    MISSING = "delete.missing.if-match"
    features_to_be_checked = {FEATURE, PLAIN, MISSING}

    def _run_check(self) -> None:
        self._grade_missing()
        url = self._url("csc_delete_if_match")
        ical = self._ical("csc_delete_if_match")
        try:
            if not self._ok(self._put(url, ical)):
                self.set_feature(self.FEATURE, None)
                return
            stale = self._get_etag(url)
            changed = self._put(url, self._ical("csc_delete_if_match", summary=f"{self.LABEL} probe changed"))
            current = self._get_etag(url) if self._ok(changed) else None
            self.set_feature(self.FEATURE, self._grade(url, stale, current))
        finally:
            self._delete(url)

    def _grade(self, url, stale, current):
        for etag in (stale, current):
            if not etag or not ENTITY_TAG.fullmatch(etag) or etag.startswith("W/"):
                return self._graded("unknown", "cannot test, no strong etag for the object")
        if stale == current:
            return self._graded("unknown", "cannot test, the etag did not change when the object did")
        status = self._status(self._delete_if_match(url, stale))
        if status is None:
            return self._graded("unknown", "cannot test, a DELETE with a stale If-Match got no answer")
        if 200 <= status < 300:
            stored = self._get_status(url)
            if stored is None:
                return self._graded(
                    "unknown", f"cannot test, a DELETE with a stale If-Match answered {status}, and a GET got no answer"
                )
            if stored in (404, 410):
                return self._graded("broken", f"a DELETE with a stale If-Match deleted the object ({status})")
            if not 200 <= stored < 300:
                return self._graded(
                    "unknown",
                    f"cannot test, a DELETE with a stale If-Match answered {status}, and a GET answered {stored}",
                )
            return self._graded("ungraceful", f"a DELETE with a stale If-Match answered {status}, but kept the object")
        if status != 412:
            return self._graded("ungraceful", f"a DELETE with a stale If-Match answered {status} rather than 412")
        status = self._status(self._delete_if_match(url, current))
        if status is None:
            return self._graded("unknown", "cannot test, a DELETE with the current If-Match got no answer")
        if status == 412:
            return self._graded("unsupported", "a DELETE with the current If-Match is refused with 412 too")
        if not 200 <= status < 300:
            return self._graded("ungraceful", f"a DELETE with the current If-Match answered {status}")
        return "full"

    def _grade_missing(self) -> None:
        """A DELETE of a missing object, plain and with If-Match."""
        url = self._url("csc_delete_if_match_missing")
        status = self._status(self._answer(self.client.delete, url))
        if status is None:
            self.set_feature(
                self.PLAIN, self._graded("unknown", "cannot test, a DELETE of a missing object got no answer")
            )
        elif status == 404:
            self.set_feature(self.PLAIN)
        elif 200 <= status < 300:
            self.set_feature(self.PLAIN, self._graded("unsupported", f"a DELETE of a missing object answered {status}"))
        else:
            self.set_feature(self.PLAIN, self._graded("ungraceful", f"a DELETE of a missing object answered {status}"))
        ## RFC 9110 section 13.2.1 has the condition ignored where the request
        ## would fail without it, so the plain DELETE's failure is the answer
        plain, status = status, self._status(self._delete_if_match(url, '"csc-never-issued"'))
        if status is None:
            verdict = self._graded("unknown", "cannot test, a DELETE with If-Match on a missing object got no answer")
        elif plain is not None and 200 <= plain < 300:
            verdict = self._graded("unknown", f"cannot test, a plain DELETE of a missing object answered {plain}")
        elif status == 404:
            verdict = "full"
        elif status == plain:
            verdict = self._graded("full", f"answered {status}, as a plain DELETE of a missing object is")
        elif status == 412:
            verdict = self._graded("unsupported", "a DELETE with If-Match on a missing object answered 412")
        else:
            verdict = self._graded("ungraceful", f"a DELETE with If-Match on a missing object answered {status}")
        self.set_feature(self.MISSING, verdict)


def unfolded_lines(ical):
    """The content lines of an iCalendar text, unfolded (RFC 5545 section 3.1)."""
    return re.sub(r"\r?\n[ \t]", "", ical).splitlines()


def component_lines(ical, name):
    """The content lines of the first ``name`` component, BEGIN and END left out."""
    lines = unfolded_lines(ical)
    try:
        start = lines.index(f"BEGIN:{name}")
        return lines[start + 1 : lines.index(f"END:{name}", start)]
    except ValueError:
        return []


class _RoundTrip(_RawPut):
    """Stores the object ``_body()`` gives, reads it back, and has ``_grade()``
    judge the server's own text.  Refused is "ungraceful".

    One object for each of ``COMPONENTS``, the first verdict that is not
    "full" being the feature's.  A task goes to the task calendar, which is
    the event calendar where the two mix, and is not probed where tasks cannot
    be stored: a save-load.todo feature probing tasks only is then left unset,
    so save-load.todo's status propagates to it, and any other is "unknown",
    as is every one where there is no task calendar at all."""

    ## The probe object's UID and name, and what it is, for the behaviour notes
    UID = "csc_round_trip"
    WHAT = "the event"
    ## More lines for the VEVENT or VTODO
    EXTRA = ""
    COMPONENTS = ("VEVENT",)
    ## The one being probed
    component = "VEVENT"
    CANNOT_STORE = "tasks cannot be stored"

    @property
    def uid(self):
        """The UID and name of the object probed now: one per component, so a
        task never lands where the event was just deleted"""
        return self.UID if len(self.COMPONENTS) == 1 else f"{self.UID}_{self.component.lower()}"

    def _body(self):
        return self._ical(self.uid, extra=self.EXTRA, todo=self.component == "VTODO")

    def _run_check(self) -> None:
        verdict, skipped = None, None
        for component in self.COMPONENTS:
            if component == "VTODO":
                skipped = self._tasks_unstorable()
                if skipped:
                    continue
            self.component = component
            verdict = self._round_trip()
            if verdict != "full":
                if len(self.COMPONENTS) > 1 and isinstance(verdict, dict):
                    kind = "a task" if component == "VTODO" else "an event"
                    verdict = {**verdict, "behaviour": f"{verdict['behaviour']}, in {kind}"}
                break
        if verdict == "full" and skipped:
            verdict = self._graded("full", f"probed in an event only, {skipped}")
        elif verdict is None and (skipped != self.CANNOT_STORE or not self.FEATURE.startswith("save-load.todo.")):
            verdict = self._graded("unknown", f"cannot test, {skipped}")
        if verdict is not None:
            self.set_feature(self.FEATURE, verdict)

    def _tasks_unstorable(self):
        """Why no task can be probed, or None where one can"""
        if getattr(self.checker, "tasklist", None) is None:
            return "there is no task calendar"
        if not self.checker.features_checked.is_supported("save-load.todo"):
            return self.CANNOT_STORE
        return None

    def _round_trip(self):
        url = self._url(self.uid)
        try:
            status = self._status(self._put(url, self._body()))
            if status is None:
                return self._graded("unknown", f"cannot test, {self.WHAT} got no answer")
            if not 200 <= status < 300:
                return self._graded("ungraceful", f"{self.WHAT} is refused ({status})")
            response = self._answer(self.client.request, url)
            if self._ok(response):
                return self._grade(response.raw)
            return self._unreadable(self._status(response))
        finally:
            self._delete(url)

    @property
    def CALENDAR(self):
        return "tasklist" if self.component == "VTODO" else "calendar"

    def _unreadable(self, status):
        """The verdict where the stored object cannot be read back"""
        answer = f" ({status})" if status else ""
        return self._graded("unknown", f"cannot test, {self.WHAT} could not be read back{answer}")

    def _kept(self, raw, name):
        """``_grade()`` for a probe asking whether property ``name`` is kept"""
        if any(re.match(rf"{name}[;:]", line, re.IGNORECASE) for line in component_lines(raw, self.component)):
            return "full"
        return self._graded("unsupported", f"{name} is dropped")


class CheckFloatingEvent(_RoundTrip, Check):
    """
    Checks whether an event with a floating DTSTART and DTEND (RFC 5545
    section 3.3.5: neither TZID nor 'Z') is stored floating.

    SOGo adds a VTIMEZONE for Etc/UTC and gives the times TZID=Etc/UTC.  The
    server's own text is read rather than a parsed object: the icalendar
    library writes a TZID=Etc/UTC time back with a 'Z', which the section
    forbids, so a re-serialised object would look broken where SOGo's is not.
    """

    depends_on = {PrepareCalendar}
    LABEL = "floating"
    FEATURE = "save-load.event.floating"
    features_to_be_checked = {FEATURE}
    UID = "csc_floating_event"
    WHAT = "an event with a floating time"
    PROPERTY = re.compile(r"(DTSTART|DTEND)((?:;[^:]*)?):(.*)")

    def _body(self):
        return self._ical(self.uid, floating=True)

    def _grade(self, raw):
        times = [match.groups() for match in map(self.PROPERTY.fullmatch, component_lines(raw, "VEVENT")) if match]
        if not times:
            return self._graded("unknown", "cannot test, the event came back without DTSTART")
        for _, params, value in times:
            tzid = re.search(r";TZID=([^;]*)", params, re.IGNORECASE)
            if tzid and value.endswith("Z"):
                return self._graded(
                    "broken",
                    f"a floating time is stored with TZID={tzid[1]} and a 'Z' both, which RFC 5545 section 3.3.5 forbids",
                )
            if tzid:
                return self._graded("unsupported", f"a floating time is stored with TZID={tzid[1]}")
            if value.endswith("Z"):
                return self._graded("unsupported", "a floating time is stored as UTC")
        return "full"


class CheckAttendeeParams(_RoundTrip, Check):
    """
    Checks whether the parameters of an ATTENDEE are stored as sent.

    A parameter added with RFC 5545's default value changes nothing, nor does
    SCHEDULE-STATUS, which RFC 6638 has the server set.  SOGo adds RSVP=TRUE,
    where the default is FALSE.  The event has no ORGANIZER, so it is not a
    scheduling object resource and the server has no iTIP reason to touch it.
    """

    depends_on = {PrepareCalendar}
    LABEL = "attendee-params"
    FEATURE = "save-load.icalendar.attendee-params"
    features_to_be_checked = {FEATURE}
    UID = "csc_attendee_params"
    WHAT = "an event with attendees"
    ## RFC 5545 section 3.2
    DEFAULTS = {"PARTSTAT": "NEEDS-ACTION", "ROLE": "REQ-PARTICIPANT", "CUTYPE": "INDIVIDUAL", "RSVP": "FALSE"}
    ## RFC 6638 section 7.3
    SERVER_SET = {"SCHEDULE-STATUS"}
    ATTENDEES = {
        "mailto:csc-bob@attendee.example.com": {"CN": "Bob"},
        "mailto:csc-ase@attendee.example.com": {"CN": "Åse", "PARTSTAT": "ACCEPTED"},
    }

    EXTRA = "".join(
        "ATTENDEE" + "".join(f";{name}={value}" for name, value in params.items()) + f":{address}\r\n"
        for address, params in ATTENDEES.items()
    )

    @staticmethod
    def _parse(line):
        """The address and parameters of an ATTENDEE line."""
        match = re.fullmatch(r"ATTENDEE((?:;(?:[^:;\"]|\"[^\"]*\")*)*):(.*)", line, re.IGNORECASE)
        if not match:
            return None, {}
        params = {}
        for param in re.findall(r';((?:[^;"]|"[^"]*")*)', match[1]):
            name, _, value = param.partition("=")
            params[name.upper()] = value.strip('"')
        return match[2].lower(), params

    def _grade(self, raw):
        stored = dict(
            self._parse(line) for line in component_lines(raw, "VEVENT") if line.upper().startswith("ATTENDEE")
        )
        changes, defaults = [], []
        for address, sent in self.ATTENDEES.items():
            if address not in stored:
                changes.append(f"ATTENDEE {address} is dropped")
                continue
            got = stored[address]
            for name, value in sent.items():
                if name not in got:
                    changes.append(f"{name}={value} is dropped")
                elif got[name] != value and not (name != "CN" and got[name].upper() == value.upper()):
                    changes.append(f"{name}={value} is changed to {got[name]}")
            for name, value in got.items():
                if name in sent:
                    continue
                note = f"{name}={value} is added"
                if name in self.SERVER_SET or self.DEFAULTS.get(name) == value.upper():
                    defaults.append(f"{name}={value}" if name in self.SERVER_SET else note)
                else:
                    changes.append(note)
        ## Each attendee may get the same addition; say it once
        changes, defaults = list(dict.fromkeys(changes)), list(dict.fromkeys(defaults))
        if changes:
            return self._graded("unsupported", *changes, *defaults)
        return self._graded("full", *defaults)


class CheckAttendeeOnce(_RoundTrip, Check):
    """
    Checks whether each ATTENDEE of an event comes back once.  Bedework 5
    stores every ATTENDEE twice, as an exact copy; caldav drops such a copy
    when it reads the data, so that is a quirk.  Copies that differ are
    broken.  A dropped attendee is attendee-params' business: unknown here.
    """

    depends_on = {PrepareCalendar}
    LABEL = "attendee-once"
    FEATURE = "save-load.icalendar.attendee-once"
    features_to_be_checked = {FEATURE}
    UID = "csc_attendee_once"
    WHAT = "an event with attendees"
    EXTRA = CheckAttendeeParams.EXTRA

    def _grade(self, raw):
        stored = [line for line in component_lines(raw, "VEVENT") if line.upper().startswith("ATTENDEE")]
        by_address = {}
        for line in stored:
            address, _ = CheckAttendeeParams._parse(line)
            by_address.setdefault(address, []).append(line)
        sent = list(CheckAttendeeParams.ATTENDEES)
        if not set(sent) <= set(by_address):
            return self._graded("unknown", "cannot test, the attendees are not all stored")
        ## An attendee the server adds (the owner, say) is not graded
        copies = {address: by_address[address] for address in sent if len(by_address[address]) > 1}
        if not copies:
            return "full"
        if any(len(set(lines)) > 1 for lines in copies.values()):
            return self._graded("broken", "an ATTENDEE comes back more than once, the copies differing")
        counts = {len(lines) for lines in copies.values()}
        times = "twice" if counts == {2} else " or ".join(f"{n} times" for n in sorted(counts))
        if len(copies) < len(sent):
            return self._graded("quirk", f"stored {times}: {', '.join(sorted(copies))}")
        return self._graded("quirk", f"stored {times}")


class CheckParticipant(_RoundTrip, Check):
    """
    Checks whether a PARTICIPANT component (RFC 9073 section 7.1) inside a
    VEVENT is stored.  CCS and Bedework 3 refuse the event with 403, robur
    with 400, GMX and Ox with 500 (and Zimbra, reportedly).
    """

    depends_on = {PrepareCalendar}
    LABEL = "participant"
    FEATURE = "save-load.icalendar.participant"
    features_to_be_checked = {FEATURE}
    UID = "csc_participant_event"
    WHAT = "an event with a PARTICIPANT"
    ## UID and PARTICIPANT-TYPE are the properties section 7.1 requires
    EXTRA = (
        "BEGIN:PARTICIPANT\r\n"
        "UID:csc_participant_1\r\n"
        "PARTICIPANT-TYPE:ACTIVE\r\n"
        "CALENDAR-ADDRESS:mailto:csc-participant@attendee.example.com\r\n"
        "END:PARTICIPANT\r\n"
    )

    def _grade(self, raw):
        if "BEGIN:PARTICIPANT" in (line.upper() for line in component_lines(raw, "VEVENT")):
            return "full"
        return self._graded("unsupported", "the event is stored without its PARTICIPANT")


class CheckVtimezone(_RoundTrip, Check):
    """
    Checks whether the VTIMEZONE sent with an event comes back with it.  CCS
    returns the event's TZID without the VTIMEZONE that defines it.

    Europe/Berlin rather than a zone such as Europe/Oslo: Bedework 5 refuses
    TZIDs that are tzdata link names, which would hide what is asked here.
    """

    depends_on = {PrepareCalendar}
    LABEL = "vtimezone"
    FEATURE = "save-load.icalendar.vtimezone"
    features_to_be_checked = {FEATURE}
    UID = "csc_vtimezone_event"
    WHAT = "an event with a VTIMEZONE"
    VTIMEZONE = (
        "BEGIN:VTIMEZONE\r\n"
        "TZID:Europe/Berlin\r\n"
        "BEGIN:DAYLIGHT\r\n"
        "TZOFFSETFROM:+0100\r\n"
        "TZOFFSETTO:+0200\r\n"
        "TZNAME:CEST\r\n"
        "DTSTART:19700329T020000\r\n"
        "RRULE:FREQ=YEARLY;BYMONTH=3;BYDAY=-1SU\r\n"
        "END:DAYLIGHT\r\n"
        "BEGIN:STANDARD\r\n"
        "TZOFFSETFROM:+0200\r\n"
        "TZOFFSETTO:+0100\r\n"
        "TZNAME:CET\r\n"
        "DTSTART:19701025T030000\r\n"
        "RRULE:FREQ=YEARLY;BYMONTH=10;BYDAY=-1SU\r\n"
        "END:STANDARD\r\n"
        "END:VTIMEZONE\r\n"
    )

    def _body(self):
        return self._ical(self.uid, vtimezone=self.VTIMEZONE)

    def _grade(self, raw):
        dtstart = next((line for line in component_lines(raw, "VEVENT") if line.upper().startswith("DTSTART")), "")
        tzid = re.search(r";TZID=([^;:]*)", dtstart, re.IGNORECASE)
        if not tzid:
            return self._graded("unknown", "cannot test, the event came back without a TZID")
        tzid = tzid[1].strip('"')
        defined, inside = set(), False
        for line in unfolded_lines(raw):
            if line.upper() in ("BEGIN:VTIMEZONE", "END:VTIMEZONE"):
                inside = line.upper() == "BEGIN:VTIMEZONE"
            elif inside and line.upper().startswith("TZID:"):
                defined.add(line[len("TZID:") :])
        if tzid in defined:
            return "full"
        return self._graded("unsupported", f"the event comes back with TZID={tzid} but no VTIMEZONE for it")


class CheckTzidLink(_RoundTrip, Check):
    """
    Checks whether an event whose TZID is a tz database link name, sent with
    its VTIMEZONE, is stored with that TZID.  Europe/Oslo has been a link to
    Europe/Berlin since tzdata 2022b.  Bedework 5 refuses it with 403
    unknownTimezone: its time zone service knows a zone only by the TZID
    inside its definition, and a link's definition carries its target's.

    A refusal, or a TZID other than either coming back ("unsupported"), counts
    only where the same event in Europe/Berlin is stored, and is read back as
    Europe/Berlin in the second case.
    """

    depends_on = {PrepareCalendar}
    LABEL = "tzid-link"
    FEATURE = "save-load.icalendar.tzid-link"
    features_to_be_checked = {FEATURE}
    UID = "csc_tzid_link_event"
    WHAT = "an event in Europe/Oslo"
    LINK = "Europe/Oslo"
    TARGET = "Europe/Berlin"

    def _body(self, tzid=LINK):
        return self._ical(self.uid, vtimezone=CheckVtimezone.VTIMEZONE.replace(self.TARGET, tzid))

    def _round_trip(self):
        verdict = super()._round_trip()
        support = verdict["support"] if isinstance(verdict, dict) else verdict
        if support not in ("ungraceful", "unsupported"):
            return verdict
        ## The control: the same event in the zone the link points to
        url = self._url(f"{self.uid}_control")
        try:
            status = self._status(self._put(url, self._body(self.TARGET)))
            if status is None:
                return self._graded("unknown", f"cannot test, an event in {self.TARGET} got no answer")
            if not 200 <= status < 300:
                return self._graded("unknown", f"cannot test, an event in {self.TARGET} is refused too ({status})")
            if support == "ungraceful":
                return verdict
            response = self._answer(self.client.request, url)
            if not self._ok(response):
                return self._unreadable(self._status(response))
            tzid = self._tzid(response.raw)
            if tzid != self.TARGET:
                return self._graded(
                    "unknown", f"cannot test, every TZID is renamed: {self.TARGET} comes back as TZID={tzid}"
                )
            return verdict
        finally:
            self._delete(url)

    @staticmethod
    def _tzid(raw):
        """The TZID of the event's DTSTART, or None"""
        dtstart = next((line for line in component_lines(raw, "VEVENT") if line.upper().startswith("DTSTART")), "")
        tzid = re.search(r";TZID=([^;:]*)", dtstart, re.IGNORECASE)
        return tzid[1].strip('"') if tzid else None

    def _grade(self, raw):
        tzid = self._tzid(raw)
        if not tzid:
            return self._graded("unknown", "cannot test, the event came back without a TZID")
        if tzid == self.LINK:
            return "full"
        if tzid == self.TARGET:
            return self._graded("quirk", f"stored as TZID={self.TARGET}, the zone {self.LINK} points to")
        return self._graded("unsupported", f"the event comes back with TZID={tzid}")


class CheckXProperty(_RoundTrip, Check):
    """
    Checks whether an X- property (RFC 5545 section 3.8.8.2) is stored, in an
    event and in a task.  Ox keeps it in an event and drops it from a task.
    """

    depends_on = {PrepareCalendar}
    LABEL = "x-property"
    FEATURE = "save-load.icalendar.x-property"
    features_to_be_checked = {FEATURE}
    UID = "csc_x_property_event"
    WHAT = "an object with an X- property"
    EXTRA = "X-CALDAV-SERVER-TESTER:kept\r\n"
    COMPONENTS = ("VEVENT", "VTODO")

    def _grade(self, raw):
        return self._kept(raw, "X-CALDAV-SERVER-TESTER")


class CheckUnknownProperty(_RoundTrip, Check):
    """
    Checks whether a property that is neither in RFC 5545 nor an X- one is
    stored, using ESTIMATED-DURATION on a task.  Ox drops it.
    """

    depends_on = {PrepareCalendar}
    LABEL = "unknown-property"
    FEATURE = "save-load.icalendar.unknown-property"
    features_to_be_checked = {FEATURE}
    UID = "csc_unknown_property_task"
    WHAT = "a task with ESTIMATED-DURATION"
    COMPONENTS = ("VTODO",)
    EXTRA = "ESTIMATED-DURATION:PT2H\r\n"

    def _grade(self, raw):
        return self._kept(raw, "ESTIMATED-DURATION")


class CheckTodoDtstartWithoutDue(_RoundTrip, Check):
    """
    Checks whether a task with a DTSTART and no DUE is stored with its
    DTSTART.  RFC 5545 section 3.6.2 allows either alone.  Zimbra drops the
    DTSTART of such a task, and keeps both where there is a DUE.  Where it is
    dropped, the same task with its DUE says which of the two this is.
    """

    depends_on = {PrepareCalendar}
    LABEL = "todo-dtstart"
    FEATURE = "save-load.todo.dtstart-without-due"
    features_to_be_checked = {FEATURE}
    UID = "csc_todo_dtstart_without_due"
    WHAT = "a task with a DTSTART and no DUE"
    COMPONENTS = ("VTODO",)

    def _body(self):
        return re.sub(r"\r\nDUE[^\r\n]*", "", self._ical(self.uid, todo=True))

    def _grade(self, raw):
        verdict = self._kept(raw, "DTSTART")
        if verdict == "full":
            return verdict
        kept = self._kept_with_due()
        if kept is None:
            return verdict
        return self._graded(
            "unsupported",
            "the DTSTART is dropped; with a DUE, both are kept" if kept else "the DTSTART is dropped, with a DUE too",
        )

    def _kept_with_due(self):
        """Whether the same task with its DUE keeps its DTSTART; None where that cannot be told"""
        uid = f"{self.uid}_control"
        url = self._url(uid)
        try:
            if not self._ok(self._put(url, self._ical(uid, todo=True))):
                return None
            response = self._answer(self.client.request, url)
            if not self._ok(response):
                return None
            return self._kept(response.raw, "DTSTART") == "full"
        finally:
            self._delete(url)


class CheckTodoAttendee(_RoundTrip, Check):
    """
    Checks whether a task with an ATTENDEE is stored with it.  Ox answers the
    PUT with 201 and the GET with 404: the task is gone, which is "broken",
    since the server said it was stored.  A 404 counts only where the same
    task without the ATTENDEE reads back.  There is no ORGANIZER, so the
    server has no scheduling reason to touch it.
    """

    depends_on = {PrepareCalendar}
    LABEL = "todo-attendee"
    FEATURE = "save-load.todo.attendee"
    features_to_be_checked = {FEATURE}
    UID = "csc_attendee_task"
    WHAT = "a task with an ATTENDEE"
    COMPONENTS = ("VTODO",)
    EXTRA = "ATTENDEE;CN=Bob:mailto:csc-bob@attendee.example.com\r\n"

    def _grade(self, raw):
        return self._kept(raw, "ATTENDEE")

    def _unreadable(self, status):
        if status == 404 and self._plain_task_kept():
            return self._graded("broken", "the task is accepted, then gone (404)")
        return super()._unreadable(status)

    def _plain_task_kept(self):
        """Whether the same task without the ATTENDEE can be read back"""
        uid = f"{self.UID}_control"
        url = self._url(uid)
        try:
            if not self._ok(self._put(url, self._ical(uid, todo=True))):
                return False
            return self._ok(self._answer(self.client.request, url))
        finally:
            self._delete(url)


class CheckCompletedWithoutStatus(_RoundTrip, Check):
    """
    Checks whether a task with COMPLETED but no STATUS keeps its COMPLETED.
    Ox drops it.
    """

    depends_on = {PrepareCalendar}
    LABEL = "completed-without-status"
    FEATURE = "save-load.todo.completed-without-status"
    features_to_be_checked = {FEATURE}
    UID = "csc_completed_task"
    WHAT = "a task with COMPLETED but no STATUS"
    COMPONENTS = ("VTODO",)

    @property
    def EXTRA(self):
        return f"COMPLETED:{self.checker.fixture_base_year}0120T130000Z\r\n"

    def _grade(self, raw):
        return self._kept(raw, "COMPLETED")


## An RFC 5545 section 3.3.6 duration, e.g. -PT15M or -P0DT0H15M0S
DURATION = re.compile(r"([+-]?)P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?", re.IGNORECASE)


def _duration_seconds(text):
    """The seconds an RFC 5545 duration spans, signed; None where ``text`` is none."""
    match = DURATION.fullmatch(text.strip())
    if not match or text.strip().upper().rstrip("T").endswith("P"):
        return None
    sign, weeks, days, hours, minutes, seconds = match.groups()
    total = sum(int(n or 0) * f for n, f in zip((weeks, days, hours, minutes, seconds), (604800, 86400, 3600, 60, 1)))
    return -total if sign == "-" else total


class CheckTodoAlarm(_RoundTrip, Check):
    """
    Checks whether a task's VALARM is stored as sent: its ACTION, its
    relative TRIGGER and its DESCRIPTION.  Ox makes the TRIGGER absolute,
    so the alarm no longer follows the task when it is moved, and puts
    "Open-XChange" in the DESCRIPTION; it keeps an event's VALARM as sent
    (seen by hand, not probed here).  A property the server adds to the
    VALARM, such as a UID, is fine, and so is the same TRIGGER written
    another way: -P0DT0H15M0S, or with RELATED=START or VALUE=DURATION,
    the defaults.
    """

    depends_on = {PrepareCalendar}
    LABEL = "todo-alarm"
    FEATURE = "save-load.todo.alarm"
    features_to_be_checked = {FEATURE}
    UID = "csc_alarm_task"
    WHAT = "a task with a VALARM"
    COMPONENTS = ("VTODO",)
    SENT = {"ACTION": "DISPLAY", "TRIGGER": "-PT15M", "DESCRIPTION": "caldav-server-tester alarm"}
    ## Parameters that change nothing: RFC 5545's defaults, and a language
    HARMLESS = {"TRIGGER": {"RELATED=START", "VALUE=DURATION"}, "DESCRIPTION": {"LANGUAGE"}}
    EXTRA = (
        "BEGIN:VALARM\r\n"
        f"ACTION:{SENT['ACTION']}\r\n"
        f"DESCRIPTION:{SENT['DESCRIPTION']}\r\n"
        f"TRIGGER:{SENT['TRIGGER']}\r\n"
        "END:VALARM\r\n"
    )

    def _kept(self, name, params, value):
        harmless = self.HARMLESS.get(name, set())
        if any(p.upper() not in harmless and p.split("=")[0].upper() not in harmless for p in params.split(";") if p):
            return False
        if name != "TRIGGER":
            return value == self.SENT[name]
        ## An absolute TRIGGER is no duration: None, and so not the one sent
        return _duration_seconds(value) == _duration_seconds(self.SENT[name])

    def _grade(self, raw):
        alarm = component_lines(raw, "VALARM")
        if not alarm:
            return self._graded("unsupported", "the VALARM is dropped")
        changes = []
        for name, sent in self.SENT.items():
            stored = next(
                (m for m in (re.fullmatch(rf"{name}(?:;([^:]*))?:(.*)", line, re.IGNORECASE) for line in alarm) if m),
                None,
            )
            params = stored and (stored[1] or "")
            if stored and self._kept(name, params, stored[2]):
                continue
            whose = "its" if changes else "the alarm's"
            if stored is None:
                changes.append(f"{whose} {name} is dropped")
            else:
                text = f"{name};{params}:{stored[2]}" if params else stored[2]
                was = f" {sent}" if name == "TRIGGER" else ""
                changes.append(f"{whose} {name}{was} is stored as {text}")
        return self._graded("broken", "; ".join(changes)) if changes else "full"


class _ValueSweep(_RoundTrip):
    """Stores a task with each of ``VALUES`` for property ``NAME`` in turn, and
    records which are kept, which are stored as another, and which are
    refused: ``values``, ``map`` and ``refused`` in the verdict."""

    COMPONENTS = ("VTODO",)
    NAME = ""
    VALUES = ()
    ## A value whose property may be dropped without changing the meaning
    SAME_AS_ABSENT = None

    @property
    def uid(self):
        return f"{self.UID}_{str(self.value).lower()}"

    @property
    def WHAT(self):
        return str(self.value)

    @property
    def EXTRA(self):
        return f"{self.NAME}:{self.value}\r\n"

    def _grade(self, raw):
        for line in component_lines(raw, self.component):
            match = re.match(rf"{self.NAME}(?:;[^:]*)?:(.*)", line, re.IGNORECASE)
            if match:
                stored = match[1].strip().upper()
                if isinstance(self.value, int) and stored.isdigit():
                    stored = int(stored)
                return ("stored", stored)
        return ("stored", None)

    def _run_check(self) -> None:
        skipped = self._tasks_unstorable()
        if skipped:
            if skipped != self.CANNOT_STORE:
                self.set_feature(self.FEATURE, self._graded("unknown", f"cannot test, {skipped}"))
            return
        self.component = "VTODO"
        kept, mapped, refused, notes = [], {}, [], []
        for value in self.VALUES:
            self.value = value
            verdict = self._round_trip()
            if isinstance(verdict, tuple):
                stored = verdict[1]
                if stored == value:
                    kept.append(value)
                elif stored is None and value == self.SAME_AS_ABSENT:
                    kept.append(value)
                    notes.append(f"{value} is dropped, which means the same")
                elif stored is None:
                    notes.append(f"{value} is dropped")
                else:
                    mapped[value] = stored
                    notes.append(f"{value} is stored as {stored}")
            elif verdict.get("support") == "ungraceful":
                refused.append(value)
                notes.append(verdict["behaviour"])
            else:
                self.set_feature(self.FEATURE, verdict)
                return
        if len(kept) == len(self.VALUES):
            self.set_feature(self.FEATURE, self._graded("full", *notes))
            return
        support = "ungraceful" if refused else "unsupported"
        self.set_feature(
            self.FEATURE,
            {**self._graded(support, *notes, *self._unkept_notes()), "values": kept, "map": mapped, "refused": refused},
        )

    def _unkept_notes(self):
        """More to say where not every value is kept"""
        return []


class CheckTodoStatus(_ValueSweep, Check):
    """
    Checks which of RFC 5545's four STATUS values a task keeps.  Zimbra
    refuses CANCELLED.
    """

    depends_on = {PrepareCalendar}
    LABEL = "todo-status"
    FEATURE = "save-load.todo.status"
    features_to_be_checked = {FEATURE}
    UID = "csc_status_task"
    NAME = "STATUS"
    VALUES = ("NEEDS-ACTION", "IN-PROCESS", "COMPLETED", "CANCELLED")


class CheckSupportedTaskModes(Check):
    """
    Checks whether the server advertises RFC 10051 with the
    CALDAV:supported-task-mode-set property (section 13.1), on the calendar
    home or the task calendar.  Without it, a client must assume the server
    does not support RFC 10051.  Neither Ox nor Zimbra has it.
    """

    depends_on = {PrepareCalendar}
    FEATURE = "supported-task-modes"
    features_to_be_checked = {FEATURE}
    BODY = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<D:propfind xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav">'
        "<D:prop><C:supported-task-mode-set/></D:prop></D:propfind>"
    )
    SET = "{urn:ietf:params:xml:ns:caldav}supported-task-mode-set"
    MODE = "{urn:ietf:params:xml:ns:caldav}supported-task-mode"

    def _run_check(self) -> None:
        urls = []
        try:
            urls.append(self.checker.principal.calendar_home_set.url)
        except Exception:  ## no principal, or a home-set PROPFIND that failed: ask the calendar alone
            pass
        if getattr(self.checker, "tasklist", None) is not None:
            urls.append(self.checker.tasklist.url)
        answered = False
        for url in urls:
            try:
                response = self.client.request(str(url), "PROPFIND", self.BODY, {"Depth": "0"})
            except (DAVError, OSError):
                continue
            if response.status != 207 or response.tree is None:
                continue
            answered = True
            modes = self._modes(response.tree)
            if modes:
                self.set_feature(self.FEATURE, {"support": "full", "values": modes})
                return
        if not answered:
            self.set_feature(
                self.FEATURE, {"support": "unknown", "behaviour": "cannot test, the PROPFIND for it failed"}
            )
            return
        self.set_feature(
            self.FEATURE,
            {
                "support": "unsupported",
                "behaviour": "neither the calendar home nor a calendar has CALDAV:supported-task-mode-set",
            },
        )

    def _modes(self, tree):
        """The modes listed in a property answered with 200; an empty set lists none"""
        for propstat in tree.findall(f".//{dav.PropStat.tag}"):
            status = propstat.find(dav.Status.tag)
            if status is None or " 200 " not in f"{status.text} ":
                continue
            for found in propstat.iter(self.SET):
                return [(m.text or "").strip() for m in found.iter(self.MODE)]
        return []


class CheckTodoStatusRfc10051(_ValueSweep, Check):
    """
    Checks whether a task keeps the statuses RFC 10051 adds, PENDING and
    FAILED.  Ox drops them; Zimbra stores them as NEEDS-ACTION.  Neither
    advertises RFC 10051, which the behaviour then says.
    """

    depends_on = {PrepareCalendar, CheckSupportedTaskModes}
    LABEL = "todo-status-rfc10051"
    FEATURE = "save-load.todo.status.rfc10051"
    features_to_be_checked = {FEATURE}
    UID = "csc_status_rfc10051_task"
    NAME = "STATUS"
    VALUES = ("PENDING", "FAILED")

    def _unkept_notes(self):
        recorded = self.checker.features_checked.dotted_feature_set_list().get(CheckSupportedTaskModes.FEATURE) or {}
        if recorded.get("support") == "unsupported":
            return ["the server does not advertise RFC 10051"]
        if recorded.get("support") == "full":
            return ["although the server advertises RFC 10051"]
        return []


class CheckTodoPriority(_ValueSweep, Check):
    """
    Checks which PRIORITY values, 0 to 9, a task keeps.  Ox keeps 1, 5 and 9
    only.  PRIORITY:0 is no priority given, so dropping it changes nothing.
    """

    depends_on = {PrepareCalendar}
    LABEL = "todo-priority"
    FEATURE = "save-load.todo.priority"
    features_to_be_checked = {FEATURE}
    UID = "csc_priority_task"
    NAME = "PRIORITY"
    VALUES = tuple(range(10))
    SAME_AS_ABSENT = 0


class CheckXParameter(_RoundTrip, Check):
    """
    Checks whether an X- parameter on a standard property (SUMMARY) is
    stored, in an event and then in a task.  Ox and Zimbra drop it, so the
    task is not probed there: the verdict names the first component that
    lost it.
    """

    depends_on = {PrepareCalendar}
    LABEL = "x-parameter"
    FEATURE = "save-load.icalendar.x-parameter"
    features_to_be_checked = {FEATURE}
    UID = "csc_x_parameter"
    WHAT = "an object with an X- parameter"
    COMPONENTS = ("VEVENT", "VTODO")

    def _body(self):
        return super()._body().replace("\r\nSUMMARY:", "\r\nSUMMARY;X-CALDAV-SERVER-TESTER=kept:", 1)

    def _grade(self, raw):
        for line in component_lines(raw, self.component):
            if re.match(r"SUMMARY[;:]", line, re.IGNORECASE):
                if re.search(r";X-CALDAV-SERVER-TESTER=\"?kept\"?[;:]", line, re.IGNORECASE):
                    return "full"
                return self._graded("unsupported", "X-CALDAV-SERVER-TESTER on SUMMARY is dropped")
        return self._graded("unknown", "cannot test, the object came back without SUMMARY")


## An RDATE value's start: a DATE-TIME, or a PERIOD by its first half
RDATE_VALUE = re.compile(r"(\d{8}T\d{6})(Z?)(?:/.*)?")


def _rdate_instants(line):
    """The occurrences an RDATE line gives, in UTC as YYYYMMDDTHHMMSSZ; a value
    that is no DATE-TIME (a DATE, or a TZID this machine does not know) is
    kept as written, so it compares unequal."""
    head, _, values = line.partition(":")
    tzid = re.search(r";TZID=\"?([^;:\"]+)", head, re.IGNORECASE)
    try:
        zone = ZoneInfo(tzid[1]) if tzid else None
    except (ZoneInfoNotFoundError, ValueError):
        zone = None
        tzid = None
    out = []
    for value in values.split(","):
        match = RDATE_VALUE.fullmatch(value.strip().upper())
        if not match or (not match[2] and zone is None):
            out.append(value.strip().upper())
            continue
        moment = datetime.strptime(match[1], "%Y%m%dT%H%M%S")
        moment = moment.replace(tzinfo=utc) if match[2] else moment.replace(tzinfo=zone).astimezone(utc)
        out.append(moment.strftime("%Y%m%dT%H%M%SZ"))
    return out


class CheckRdate(_RoundTrip, Check):
    """
    Checks whether an event's RDATE (RFC 5545 section 3.8.5.2), two more
    occurrences besides DTSTART, is stored.  The dates may come back on one
    line or several, in a time zone, as periods, or with DTSTART among them.
    Zimbra drops every RDATE, while it keeps an RRULE.
    """

    depends_on = {PrepareCalendar}
    LABEL = "rdate"
    FEATURE = "save-load.event.recurrences.rdate"
    features_to_be_checked = {FEATURE}
    UID = "csc_rdate"
    WHAT = "an event with an RDATE"

    @property
    def _sent(self):
        year = self.checker.fixture_base_year
        return [f"{year}0127T120000Z", f"{year}0203T120000Z"]

    @property
    def EXTRA(self):
        return f"RDATE:{','.join(self._sent)}\r\n"

    def _grade(self, raw):
        lines = [line for line in component_lines(raw, "VEVENT") if re.match(r"RDATE[;:]", line, re.IGNORECASE)]
        if not lines:
            return self._graded("unsupported", "the RDATE is dropped")
        stored = {instant for line in lines for instant in _rdate_instants(line)}
        stored.discard(f"{self.checker.fixture_base_year}0120T120000Z")  # DTSTART, which RFC 5545 lets an RDATE repeat
        if stored == set(self._sent):
            return "full"
        return self._graded("broken", f"the RDATE {','.join(self._sent)} is stored as {'; '.join(lines)}")


class CheckAttendeePartstat(Check):
    """
    Checks whether an attendee's PARTSTAT can be modified via a direct PUT.

    OX App Suite forbids this (403 Forbidden, even with a matching etag) and
    expects the change to be made through iTIP scheduling instead.
    """

    depends_on = {PrepareCalendar}
    features_to_be_checked = {"save-load.mutable.attendee-partstat"}

    def _run_check(self) -> None:
        cal = self.checker.calendar
        start = datetime.now(tz=utc) + timedelta(days=30)
        try:
            ev = cal.add_event(
                uid="csc_attendee_partstat",
                dtstart=start,
                dtend=start + timedelta(hours=1),
                summary="attendee partstat check",
                ical_fragment=("ATTENDEE;ROLE=OPT-PARTICIPANT;PARTSTAT=TENTATIVE:MAILTO:csc-attendee@example.com"),
            )
        except (DAVError, PutError):
            self.set_feature("save-load.mutable.attendee-partstat", None)
            return

        try:
            ev.change_attendee_status(attendee="csc-attendee@example.com", PARTSTAT="ACCEPTED")
        except Exception:
            self.set_feature("save-load.mutable.attendee-partstat", None)
            try:
                ev.delete()
            except Exception:
                pass
            return

        try:
            ev.save()
            self.set_feature("save-load.mutable.attendee-partstat")
        except (DAVError, AuthorizationError) as exc:
            require_answer(exc)
            self.set_feature("save-load.mutable.attendee-partstat", False)
        finally:
            try:
                ev.delete()
            except Exception:
                pass


class CheckEventWithoutSummary(Check):
    """
    Checks whether a VEVENT without a SUMMARY can be stored.

    RFC 5545 section 3.6.1 makes SUMMARY optional.  Bedework 5 refuses such an
    event with 500 missingeventproperty; nothing else in the tester notices,
    since every other probe gives its events a summary.
    """

    depends_on = {PrepareCalendar}
    features_to_be_checked = {"save-load.event.no-summary"}

    def _run_check(self) -> None:
        cal = self.checker.calendar
        start = datetime.now(tz=utc) + timedelta(days=30)
        try:
            ev = cal.add_event(uid="csc_no_summary", dtstart=start, dtend=start + timedelta(hours=1))
        except (DAVError, AuthorizationError) as exc:
            self.set_feature(
                "save-load.event.no-summary",
                graded_refusal(
                    exc,
                    "a VEVENT without SUMMARY is refused ({answer}), though RFC 5545 section 3.6.1 makes SUMMARY optional",
                ),
            )
            return
        try:
            ev.load()
            self.set_feature("save-load.event.no-summary")
        except NotFoundError:
            self.set_feature(
                "save-load.event.no-summary",
                {"support": "unsupported", "behaviour": "a VEVENT without SUMMARY is accepted but not stored"},
            )
        except (DAVError, AuthorizationError) as exc:
            self.set_feature(
                "save-load.event.no-summary",
                graded_refusal(exc, "a VEVENT without SUMMARY is accepted, but reading it back fails ({answer})"),
            )
        finally:
            try:
                ev.delete()
            except Exception:
                pass


class CheckEventWithoutDtend(Check):
    """
    Checks whether a VEVENT with neither DTEND nor DURATION can be stored.

    RFC 5545 section 3.6.1 allows one: an event on a date lasts that day, an
    event at a date-time ends when it starts.  iCloud refuses both (404).
    PrepareCalendar works around such a refusal for its own fixtures, so this
    is the probe that reports it.  Both kinds are probed, and the worse
    verdict is kept.
    """

    depends_on = {PrepareCalendar}
    features_to_be_checked = {"save-load.event.no-dtend"}

    def _probe(self, uid, dtstart, kind):
        """None if the event is stored, else the verdict."""
        try:
            ev = self.checker.calendar.add_event(uid=uid, summary=f"event {kind}, without an end", dtstart=dtstart)
        except (DAVError, AuthorizationError) as exc:
            return graded_refusal(
                exc,
                f"a VEVENT {kind} and neither DTEND nor DURATION is refused ({{answer}}), "
                "though RFC 5545 section 3.6.1 allows it",
            )
        try:
            ev.load()
        except NotFoundError:
            return {"support": "unsupported", "behaviour": f"a VEVENT {kind} and no end is accepted but not stored"}
        except (DAVError, AuthorizationError) as exc:
            return graded_refusal(
                exc, f"a VEVENT {kind} and no end is accepted, but reading it back fails ({{answer}})"
            )
        finally:
            try:
                ev.delete()
            except Exception:
                pass
        return None

    def _run_check(self) -> None:
        start = datetime.now(tz=utc).replace(microsecond=0) + timedelta(days=30)
        verdicts = [
            verdict
            for verdict in (
                self._probe("csc_no_dtend", start, "with a start time"),
                self._probe("csc_no_dtend_allday", start.date(), "on a date"),
            )
            if verdict is not None
        ]
        if not verdicts:
            self.set_feature("save-load.event.no-dtend")
            return
        ## The worse verdict wins; with both refused, both are described.
        verdict = verdicts[0]
        if len(verdicts) == 2:
            if is_worse(verdicts[1]["support"], verdict["support"]):
                verdict = verdicts[1]
            verdict = {**verdict, "behaviour": "; ".join(v["behaviour"] for v in verdicts)}
        self.set_feature("save-load.event.no-dtend", verdict)


class CheckRescheduleRecurrenceSeries(Check):
    """
    Checks whether the whole of a recurring event can be rescheduled - i.e. the
    master VEVENT's DTSTART moved (re-anchoring the series) - while a detached
    exception VEVENT (with RECURRENCE-ID) is attached.

    The probe PUTs the rescheduled series back with a matching If-Match etag, so
    it is independent of save-load.mutable.if-match-optional.  OX App Suite
    rejects this re-anchoring with 409 Conflict even with the etag, although
    rescheduling an exception-free recurring event works fine there.  Exercised
    in the wild by ``save(all_recurrences=True)`` after a dtstart/dtend change.
    """

    depends_on = {PrepareCalendar}
    features_to_be_checked = {"save-load.event.recurrences.exception.reschedule"}

    def _run_check(self) -> None:
        feature = "save-load.event.recurrences.exception.reschedule"

        ## Only meaningful when the server keeps master + exception together;
        ## otherwise there is no series to re-anchor.
        if not self.feature_checked("save-load.event.recurrences.exception"):
            self.set_feature(feature, None)
            return

        cal = self.checker.calendar
        uid = "csc_reschedule_series"

        ## A safe day-of-month (<= 28) so the MONTHLY recurrence is well defined,
        ## comfortably in the future so OX's sliding window keeps it visible.
        start = (datetime.now(tz=utc) + timedelta(days=45)).replace(day=10, hour=12, minute=0, second=0, microsecond=0)
        if start.month == 12:
            second = start.replace(year=start.year + 1, month=1)
        else:
            second = start.replace(month=start.month + 1)

        def f(dt):
            return dt.strftime("%Y%m%dT%H%M%SZ")

        def ics(master_start, rid, exc_start, sequence):
            hour = timedelta(hours=1)
            return (
                "BEGIN:VCALENDAR\nVERSION:2.0\nPRODID:-//caldav-server-tester//EN\n"
                f"BEGIN:VEVENT\nUID:{uid}\nDTSTAMP:{f(start)}\n"
                f"DTSTART:{f(master_start)}\nDTEND:{f(master_start + hour)}\n"
                f"SEQUENCE:{sequence}\nRRULE:FREQ=MONTHLY\n"
                "SUMMARY:reschedule series check\nEND:VEVENT\n"
                f"BEGIN:VEVENT\nUID:{uid}\nDTSTAMP:{f(start)}\n"
                f"RECURRENCE-ID:{f(rid)}\n"
                f"DTSTART:{f(exc_start)}\nDTEND:{f(exc_start + hour)}\n"
                f"SEQUENCE:{sequence}\nSUMMARY:exception occurrence\nEND:VEVENT\n"
                "END:VCALENDAR\n"
            )

        original = ics(start, second, second, 0)
        ## Re-anchor the whole series one hour later; the exception's RECURRENCE-ID
        ## is shifted to keep lining up with the moved series.
        rescheduled = ics(
            start + timedelta(hours=1),
            second + timedelta(hours=1),
            second + timedelta(hours=1),
            1,
        )

        try:
            cal.add_event(original)
        except (DAVError, PutError):
            self.set_feature(feature, None)
            return

        def master_dtstart(o):
            """The DTSTART of the master VEVENT - the one without a RECURRENCE-ID.

            Normalised to UTC: a server is free to hand the instant back in any
            zone, and comparing wall-clock times would read that as a refusal.
            """
            for comp in o.icalendar_instance.subcomponents:
                if comp.name != "VEVENT" or "RECURRENCE-ID" in comp:
                    continue
                dt = comp["DTSTART"].dt
                return dt.astimezone(utc) if getattr(dt, "tzinfo", None) else None
            return None

        try:
            ## Reload to obtain a fresh etag, then PUT the rescheduled series with
            ## that etag (If-Match), isolating this from if-match-optional.
            obj = url_object(cal, uid)
            obj.load()
            if not obj.etag:
                self.set_feature(feature, None)
                return
            obj.data = rescheduled
            obj.save()
            ## Read it back.  A server that accepts the PUT and silently drops the
            ## re-anchoring is the data-loss case this feature exists to name, and
            ## "the PUT did not raise" cannot tell it from success.
            obj.load()
            if master_dtstart(obj) == start + timedelta(hours=1):
                self.set_feature(feature)
            else:
                self.set_feature(
                    feature,
                    {
                        "support": "unsupported",
                        "behaviour": "the PUT was accepted but the master DTSTART did not move",
                    },
                )
        except DAVError as e:
            ## The server refused (OX answers 409 Conflict even with a matching
            ## etag).  It raised rather than quietly ignoring us, so the client
            ## can catch it: that is "ungraceful", not "unsupported".
            require_answer(e)
            self.set_feature(feature, {"support": "ungraceful", "behaviour": str(e)})
        finally:
            try:
                url_object(cal, uid).delete()
            except Exception:
                pass


class CheckCancelledRecurrenceException(Check):
    """
    Checks whether an exception VEVENT (with RECURRENCE-ID) marked
    STATUS:CANCELLED is stored as such, beside its master.

    That is what caldav's ``cancel()`` makes of a single occurrence: one that
    was planned but will not take place, and is still shown as cancelled.
    Zimbra stores it as an EXDATE on the master instead, so the occurrence is
    gone rather than cancelled.
    """

    depends_on = {PrepareCalendar}
    features_to_be_checked = {"save-load.event.recurrences.exception.cancelled"}

    FEATURE = "save-load.event.recurrences.exception.cancelled"

    @staticmethod
    def _verdict(obj, rid):
        """None if the cancelled exception came back as such, else the verdict."""

        def is_rid(dt):
            """Floating time (no zone) is compared as the UTC wall clock it was sent as."""
            if getattr(dt, "tzinfo", None):
                return dt.astimezone(utc) == rid
            return dt == rid.replace(tzinfo=None)

        master = None
        for comp in obj.icalendar_instance.subcomponents:
            if comp.name != "VEVENT":
                continue
            if "RECURRENCE-ID" not in comp:
                master = comp
            elif is_rid(comp["RECURRENCE-ID"].dt):
                status = str(comp.get("STATUS", "")).upper()
                if status == "CANCELLED":
                    return None
                return {
                    "support": "unsupported",
                    "behaviour": f"STATUS:CANCELLED on the exception comes back as {status or 'no STATUS'}",
                }
        exdates = master.get("EXDATE", []) if master is not None else []
        if not isinstance(exdates, list):
            exdates = [exdates]
        if any(is_rid(d.dt) for x in exdates for d in x.dts):
            return {"support": "unsupported", "behaviour": "turned into an EXDATE"}
        return {"support": "unsupported", "behaviour": "the cancelled exception is dropped"}

    def _run_check(self) -> None:
        feature = self.FEATURE
        ## Only meaningful when the server keeps master and exception together
        if not self.feature_checked("save-load.event.recurrences.exception"):
            self.set_feature(feature, None)
            return

        cal = self.checker.calendar
        uid = "csc_cancelled_exception"
        ## in the future, so a sliding window (OX) keeps it visible
        start = (datetime.now(tz=utc) + timedelta(days=45)).replace(hour=12, minute=0, second=0, microsecond=0)
        rid = start + timedelta(days=1)

        def f(dt):
            return dt.strftime("%Y%m%dT%H%M%SZ")

        hour = timedelta(hours=1)
        data = (
            "BEGIN:VCALENDAR\nVERSION:2.0\nPRODID:-//caldav-server-tester//EN\n"
            f"BEGIN:VEVENT\nUID:{uid}\nDTSTAMP:{f(start)}\n"
            f"DTSTART:{f(start)}\nDTEND:{f(start + hour)}\n"
            "RRULE:FREQ=DAILY;COUNT=3\nSUMMARY:cancelled exception check\nEND:VEVENT\n"
            f"BEGIN:VEVENT\nUID:{uid}\nDTSTAMP:{f(start)}\nRECURRENCE-ID:{f(rid)}\n"
            f"DTSTART:{f(rid)}\nDTEND:{f(rid + hour)}\nSEQUENCE:1\nSTATUS:CANCELLED\n"
            "SUMMARY:cancelled exception check\nEND:VEVENT\nEND:VCALENDAR\n"
        )
        try:
            cal.add_event(data)
        except (DAVError, AuthorizationError) as exc:
            self.set_feature(
                feature, graded_refusal(exc, "an exception VEVENT with STATUS:CANCELLED is refused ({answer})")
            )
            return
        try:
            obj = url_object(cal, uid)
            obj.load()
            self.set_feature(feature, self._verdict(obj, rid) or True)
        except (DAVError, AuthorizationError) as exc:
            self.set_feature(
                feature,
                graded_refusal(exc, "the cancelled exception is accepted, but reading it back fails ({answer})"),
            )
        finally:
            try:
                url_object(cal, uid).delete()
            except Exception:
                pass


class CheckSearch(Check):
    depends_on = {PrepareCalendar}
    features_to_be_checked = {
        "search.time-range.event",
        "search.time-range.event.old-dates",
        "search.text.category",
        "search.text.uid",
        "search.time-range.todo",
        "search.time-range.todo.old-dates",
        "search.comp-type",
        "search.comp-type.optional",
        "search.time-range.comp-type-optional",
        "search.text.comp-type-optional",
        "search.combined-is-logical-and",
        "search.unlimited-time-range",
    }  ## TODO: we can do so much better than this

    def _probe_text_uid(self):
        """search.text.uid: does a calendar-query with a UID filter answer
        the one object with that UID?

        iCloud answers any UID filter with 412 (caldav issue 783); a server
        ignoring the filter returns the whole calendar.  Uses the fixture
        event csc_event_with_categories, which no other UID contains.
        """
        uid = "csc_event_with_categories"
        try:
            events = self.checker.calendar.search(uid=uid, event=True, post_filter=False)
        except (ReportError, AuthorizationError, DAVError) as exc:
            require_answer(exc)
            self.set_feature("search.text.uid", "ungraceful")
            return
        if len(events) == 1 and str(events[0].icalendar_component.get("UID")) == uid:
            self.set_feature("search.text.uid", True)
        elif len(events) > 1:
            self.set_feature(
                "search.text.uid",
                {"support": "unsupported", "behaviour": "objects not matching the UID come back"},
            )
        else:
            self.set_feature(
                "search.text.uid",
                {"support": "broken", "behaviour": "the object is not found by its UID"},
            )

    def _check_time_range_with_recent_data(self, cal, tasklist):
        """Test time-range searches using temporary near-future objects.

        Some servers (e.g. CCS) enforce min-date-time restrictions and
        reject queries for old dates, but work fine with recent dates.
        This check distinguishes "time-range unsupported" from
        "time-range works but only for recent dates".
        """
        now = datetime.now(tz=utc)
        tomorrow = now + timedelta(days=1)
        day_after = now + timedelta(days=2)
        recent_event = None
        recent_task = None
        ## Use unique UIDs to avoid conflicts on servers that enforce unique
        ## UIDs across calendars (e.g. Nextcloud with unique_calendar_ids)
        recent_uid_suffix = uuid.uuid4().hex[:8]

        ## Test event time-range with a recent event
        try:
            recent_event = cal.save_object(
                Event,
                summary="recent time-range check event",
                uid=f"csc_recent_timerange_event_{recent_uid_suffix}",
                dtstart=datetime(tomorrow.year, tomorrow.month, tomorrow.day, 12, 0, 0, tzinfo=utc),
                dtend=datetime(tomorrow.year, tomorrow.month, tomorrow.day, 13, 0, 0, tzinfo=utc),
            )
            events = cal.search(
                start=datetime(tomorrow.year, tomorrow.month, tomorrow.day, 11, 0, 0, tzinfo=utc),
                end=datetime(day_after.year, day_after.month, day_after.day, 0, 0, 0, tzinfo=utc),
                event=True,
                post_filter=False,
            )
            self.set_feature("search.time-range.event", len(events) >= 1)
        except (AuthorizationError, DAVError) as exc:
            require_answer(exc)
            self.set_feature("search.time-range.event", "ungraceful")
        finally:
            if recent_event:
                try:
                    recent_event.delete()
                except Exception:
                    pass

        ## Test todo time-range with a recent task
        try:
            recent_task = tasklist.save_object(
                Todo,
                summary="recent time-range check task",
                uid=f"csc_recent_timerange_task_{recent_uid_suffix}",
                dtstart=datetime(tomorrow.year, tomorrow.month, tomorrow.day, 12, 0, 0, tzinfo=utc),
                due=datetime(tomorrow.year, tomorrow.month, tomorrow.day, 13, 0, 0, tzinfo=utc),
            )
            tasks = tasklist.search(
                start=datetime(tomorrow.year, tomorrow.month, tomorrow.day, 11, 0, 0, tzinfo=utc),
                end=datetime(day_after.year, day_after.month, day_after.day, 0, 0, 0, tzinfo=utc),
                todo=True,
                include_completed=True,
                post_filter=False,
            )
            self.set_feature("search.time-range.todo", len(tasks) >= 1)
        except (AuthorizationError, DAVError) as exc:
            require_answer(exc)
            self.set_feature("search.time-range.todo", "ungraceful")
        finally:
            if recent_task:
                try:
                    recent_task.delete()
                except Exception:
                    pass

    def _comptype_search_calendars(self):
        """The distinct calendars PrepareCalendar populated.

        Events, tasks and journals may all live in one calendar, or be split
        across up to three (e.g. servers that reject VTODO/VJOURNAL in a mixed
        calendar get a dedicated ``..._tasks`` / ``..._journals`` calendar).
        """
        cals = []
        for c in (self.checker.calendar, self.checker.tasklist, getattr(self.checker, "journallist", None)):
            if c is not None and not any(c is seen for seen in cals):
                cals.append(c)
        return cals

    def _probe_comptype(self):
        """Set ``search.comp-type``: when a calendar-query DOES specify a
        component type, does the server return only objects of that type?

        Per RFC4791 the server MUST filter a calendar-query by the requested
        component type.  Some servers misclassify (e.g. Bedework returns
        VTODOs for a VEVENT query) or ignore the comp-filter entirely and
        return everything.  When that happens the library falls back to
        client-side filtering, so we send the query with
        ``compatibility_workarounds=False`` to observe the raw server
        behaviour rather than the workaround.

        Supported (``full``) means every comp-type-specific query returned
        only objects of the requested type, across every distinct calendar the
        checker populated.  When a typed query returns wrong-typed objects we
        use the comp-type-LESS listing of the same calendar as ground truth to
        tell two very different behaviours apart:

        * ``unsupported`` - the server silently ignores the comp-filter and
          returns the whole calendar regardless of the requested type.  The
          right-typed objects are all still there, so the library recovers the
          correct result by post-filtering; the server-side feature is simply
          absent.  (Open-Xchange behaves this way.)
        * ``broken`` - a typed query *drops* correctly-typed objects that the
          calendar demonstrably contains (e.g. Bedework returns nothing for a
          VTODO query), so the filter actively produces wrong results that the
          client cannot recover from.

        If no typed query returns anything (nothing to judge from) the result
        is left ``unknown``.
        """
        wanted = {
            "VEVENT": {"event": True},
            "VTODO": {"todo": True, "include_completed": True},
            "VJOURNAL": {"journal": True},
        }
        base = self.checker.fixture_base_year
        try:
            seen_any = False
            mismatches = set()
            ## a typed query dropped correctly-typed objects that the calendar
            ## demonstrably contains -> the filter actively breaks results
            data_loss = set()
            ## a typed query returned wrong-typed objects but still all the
            ## right-typed ones -> the filter is silently ignored (unsupported)
            filter_ignored = False
            for c in self._comptype_search_calendars():
                ## The comp-type-LESS listing is the ground truth for what this
                ## calendar holds, and for each object's real component type.
                try:
                    bare = list(
                        _filter_fixture_window(c.search(post_filter=False, compatibility_workarounds=False), base)
                    )
                except Exception as exc:
                    require_answer(exc)
                    bare = None
                present: dict[str, set[str]] = {}
                for obj in bare or []:
                    present.setdefault(obj.component.name, set()).add(str(obj.url))
                have_truth = bool(present)
                for comp_name, kwargs in wanted.items():
                    try:
                        results = list(
                            _filter_fixture_window(
                                c.search(post_filter=False, compatibility_workarounds=False, **kwargs), base
                            )
                        )
                    except Exception as exc:
                        ## The server may refuse to search for a component type
                        ## it does not support at all (e.g. VJOURNAL on CCS); it
                        ## cannot misclassify what it won't search for, so skip
                        ## it as a reference.  Not where it did not answer.
                        require_answer(exc)
                        continue
                    typed_urls = {str(obj.url) for obj in results}
                    wrong = {str(obj.url) for obj in results if obj.component.name != comp_name}
                    if results:
                        seen_any = True
                    for obj in results:
                        if obj.component.name != comp_name:
                            mismatches.add(f"a {comp_name} query returned a {obj.component.name}")
                    if have_truth:
                        seen_any = True
                        missing = present.get(comp_name, set()) - typed_urls
                        if missing:
                            data_loss.add(
                                f"a {comp_name} query dropped {len(missing)} object(s) of that "
                                "type present in the calendar"
                            )
                        if wrong:
                            filter_ignored = True
                    elif wrong:
                        ## No comp-type-less reference to judge from; fall back to
                        ## the old, conservative reading (any wrong type = broken).
                        data_loss.add(
                            f"a {comp_name} query returned a wrong-typed object (no comp-type-less reference)"
                        )
            if not seen_any:
                self.set_feature("search.comp-type", None)
            elif data_loss:
                self.set_feature(
                    "search.comp-type",
                    {"support": "broken", "behaviour": "; ".join(sorted(mismatches | data_loss))},
                )
            elif filter_ignored:
                self.set_feature(
                    "search.comp-type",
                    {
                        "support": "unsupported",
                        "behaviour": "comp-filter silently ignored - server returns the whole "
                        "calendar regardless of the requested component type: " + "; ".join(sorted(mismatches)),
                    },
                )
            else:
                self.set_feature("search.comp-type")
        except Exception as exc:
            require_answer(exc)
            self.set_feature("search.comp-type", {"support": "ungraceful"})

    def _probe_comptype_optional(self):
        """Set ``search.comp-type.optional``: when a calendar-query omits the
        component type, does the server still return every object?

        The reference set is what the comp-type-*specific* queries (events +
        todos + journals) return across every distinct calendar the checker
        populated.  An earlier version compared a single-calendar comp-type-less
        search against a global object counter that aggregated objects across the
        event/task/journal calendars (and could include objects that failed to
        save), producing spurious "fragile"/"ungraceful" verdicts on every server
        that stores journals or tasks in a separate calendar.
        See https://github.com/python-caldav/caldav/issues/681

        This must be tested WITHOUT a time-range: a comp-type-less query that
        carries a time-range is a separate feature
        (search.time-range.comp-type-optional below), because RFC4791 section 9.7
        forbids a CALDAV:time-range directly under VCALENDAR.
        ``compatibility_workarounds=False`` makes the library send the bare
        comp-type-less query verbatim instead of splitting it per component type.
        """
        base = self.checker.fixture_base_year
        try:
            bare_urls = set()
            typed_urls = set()
            typed_todo_urls = set()
            for c in self._comptype_search_calendars():
                for obj in _filter_fixture_window(c.search(post_filter=False, compatibility_workarounds=False), base):
                    bare_urls.add(str(obj.url))
                for kwargs in (
                    {"event": True},
                    {"todo": True, "include_completed": True},
                    {"journal": True},
                ):
                    try:
                        for obj in _filter_fixture_window(c.search(post_filter=False, **kwargs), base):
                            url = str(obj.url)
                            typed_urls.add(url)
                            if "todo" in kwargs:
                                typed_todo_urls.add(url)
                    except Exception as exc:
                        ## A component type the server does not support at all
                        ## (e.g. VJOURNAL on CCS) - just skip it as a reference.
                        ## Not where it did not answer.
                        require_answer(exc)

            if not bare_urls:
                self.set_feature(
                    "search.comp-type.optional",
                    {
                        "support": "unsupported",
                        "description": "search that does not include comptype yields nothing",
                    },
                )
            elif typed_urls <= bare_urls:
                ## the comp-type-less query returned (at least) everything the
                ## comp-type-specific queries returned
                self.set_feature("search.comp-type.optional")
            elif typed_todo_urls and not (typed_todo_urls <= bare_urls):
                self.set_feature(
                    "search.comp-type.optional",
                    {
                        "support": "fragile",
                        "description": "search that does not include comptype does not yield tasks",
                    },
                )
            else:
                self.set_feature(
                    "search.comp-type.optional",
                    {
                        "support": "fragile",
                        "description": "unexpected results from date-search without comp-type",
                    },
                )
        except Exception as exc:
            require_answer(exc)
            self.set_feature("search.comp-type.optional", {"support": "ungraceful"})

    def _run_check(self):
        cal = self.checker.calendar
        tasklist = self.checker.tasklist
        base = self.checker.fixture_base_year

        ## First, test time-range with recent dates (near-future).
        ## This determines the base search.time-range.event/todo support.
        self._check_time_range_with_recent_data(cal, tasklist)

        ## Then test with old dates (year 2000) for the .old-dates sub-feature,
        ## using the dedicated csc_olddate_* probes that PrepareCalendar PUT far
        ## in the past.  Servers with a sliding window (e.g. OX) hide those.
        ##
        ## "Works" means BOTH: the old-date probe is returned, AND a definite
        ## near-future object is correctly EXCLUDED.  Checking only presence is
        ## fooled two ways: a next-year DUE-only task is open-start (-inf..DUE) on
        ## some servers (Zimbra) and legitimately overlaps a year-2000 range, while
        ## a server with broken VTODO time-range (OX) ignores the range and returns
        ## every task - so the probe is trivially "present".  Requiring a
        ## definite-future fixture (csc_simple_event1 / csc_simple_task3, both with
        ## an explicit next-year DTSTART) to be absent rules both out.
        def _found(objs, uid):
            for o in objs:
                try:
                    if str(o.icalendar_component.get("UID", "")) == uid:
                        return True
                except Exception:
                    pass
            return False

        try:
            events = cal.search(
                start=datetime(2000, 1, 1, tzinfo=utc),
                end=datetime(2000, 1, 2, tzinfo=utc),
                event=True,
                post_filter=False,
            )
            old_event_ok = _found(events, OLDDATE_EVENT_UID) and not _found(events, "csc_simple_event1")
            self.set_feature("search.time-range.event.old-dates", old_event_ok)
        except (AuthorizationError, DAVError) as exc:
            require_answer(exc)
            self.set_feature("search.time-range.event.old-dates", "ungraceful")

        ## Where todo time-range search is ungood there is nothing to build on -
        ## on a server that stores no VTODO this search finds nothing whatever
        ## the dates - so old-dates collapses under that verdict.
        if not self.feature_ungood("search.time-range.todo"):
            try:
                tasks = tasklist.search(
                    start=datetime(2000, 1, 9, tzinfo=utc),
                    end=datetime(2000, 1, 10, tzinfo=utc),
                    todo=True,
                    include_completed=True,
                    post_filter=False,
                )
                old_todo_ok = _found(tasks, OLDDATE_TASK_UID) and not _found(tasks, "csc_simple_task3")
                self.set_feature("search.time-range.todo.old-dates", old_todo_ok)
            except (AuthorizationError, DAVError) as exc:
                require_answer(exc)
                self.set_feature("search.time-range.todo.old-dates", "ungraceful")

        ## search.text.category
        try:
            events = cal.search(category="hands", event=True, post_filter=False)
            self.set_feature("search.text.category", len(events) == 1)
        except (ReportError, AuthorizationError, DAVError) as exc:
            require_answer(exc)
            self.set_feature("search.text.category", "ungraceful")
        self._probe_text_uid()
        ## search.combined - category "hands" AND a time-range.  Uses the
        ## in-window "hands" fixture (csc_event_with_categories, <base>-01-07), so
        ## it works regardless of old-date support; only category search is needed.
        if self.feature_checked("search.text.category"):
            try:
                events1 = cal.search(
                    category="hands",
                    event=True,
                    start=datetime(base, 1, 1, 11, 0, 0),
                    end=datetime(base, 1, 13, 14, 0, 0),
                    post_filter=False,
                )
                events2 = cal.search(
                    category="hands",
                    event=True,
                    start=datetime(base, 1, 1, 9, 0, 0),
                    end=datetime(base, 1, 6, 14, 0, 0),
                    post_filter=False,
                )
                self.set_feature("search.combined-is-logical-and", len(events1) == 1 and len(events2) == 0)
            except (AuthorizationError, DAVError) as exc:
                require_answer(exc)
                self.set_feature("search.combined-is-logical-and", "ungraceful")
        else:
            ## Can't test combined search without category search support
            self.set_feature("search.combined-is-logical-and", None)

        ## search.comp-type: does a query that DOES specify a component type
        ## return only objects of that type? (see _probe_comptype for details)
        self._probe_comptype()

        ## search.comp-type.optional (see _probe_comptype_optional for details)
        self._probe_comptype_optional()

        ## search.time-range.comp-type-optional: does the server accept a
        ## calendar-query that carries a time-range but does NOT specify a
        ## component type?  RFC4791 section 9.7 only allows a CALDAV:time-range
        ## inside a comp-filter for VEVENT/VTODO/VJOURNAL/VFREEBUSY/VALARM, never
        ## directly under VCALENDAR - so 'unsupported' here is FULLY RFC-COMPLIANT
        ## and not a server defect (SabreDAV-based servers such as Baikal reject it
        ## with HTTP 400 "You cannot add time-range filters on the VCALENDAR
        ## component").  compatibility_workarounds=False sends the raw query so we
        ## observe the server's actual reaction rather than the library's
        ## per-component-type split.  Recent dates are used to avoid conflating with
        ## old-date restrictions.  See
        ## https://github.com/python-caldav/caldav/issues/681
        ## We must verify that a known in-range object is actually RETURNED, not
        ## merely that the query did not raise: some servers (e.g. SOGo) accept the
        ## query without error but silently return nothing when no component type is
        ## given, which is not real support.
        now = datetime.now(tz=utc)
        tr_uid = f"csc_tr_comptype_optional_{uuid.uuid4().hex[:8]}"
        tr_event = None
        try:
            tr_event = cal.save_object(
                Event,
                summary="time-range comp-type-optional check event",
                uid=tr_uid,
                dtstart=datetime(now.year, now.month, now.day, 12, 0, 0, tzinfo=utc) + timedelta(days=1),
                dtend=datetime(now.year, now.month, now.day, 13, 0, 0, tzinfo=utc) + timedelta(days=1),
            )
            objects = cal.search(
                start=now,
                end=now + timedelta(days=2),
                post_filter=False,
                compatibility_workarounds=False,
            )
            if any(tr_uid in o.data for o in objects):
                self.set_feature("search.time-range.comp-type-optional")
            else:
                self.set_feature(
                    "search.time-range.comp-type-optional",
                    {
                        "support": "unsupported",
                        "description": "comp-type-less time-range query returns nothing (server silently ignores it or requires a component type)",
                    },
                )
        except (ReportError, AuthorizationError, DAVError) as exc:
            require_answer(exc)
            self.set_feature(
                "search.time-range.comp-type-optional",
                {
                    "support": "unsupported",
                    "description": "server rejects a time-range filter in a query without a component type (RFC4791 section 9.7 compliant)",
                },
            )
        finally:
            if tr_event:
                try:
                    tr_event.delete()
                except Exception:
                    pass

        ## search.text.comp-type-optional: does a prop-filter (here CATEGORIES) work
        ## without a component type?  Placed under VCALENDAR the prop-filter targets
        ## VCALENDAR's own properties (which lack CATEGORIES), so servers typically
        ## match nothing.  Only meaningful when category search itself works; otherwise
        ## the result would be ambiguous.  compatibility_workarounds=False sends the raw
        ## comp-type-less query.  See https://github.com/python-caldav/caldav/issues/681
        if self.feature_checked("search.text.category"):
            pf_uid = f"csc_pf_comptype_optional_{uuid.uuid4().hex[:8]}"
            pf_cat = f"csccat{uuid.uuid4().hex[:8]}"
            pf_event = None
            try:
                pf_event = cal.save_object(
                    Event,
                    summary="prop-filter comp-type-optional check event",
                    uid=pf_uid,
                    categories=pf_cat,
                    dtstart=datetime(now.year, now.month, now.day, 12, 0, 0, tzinfo=utc) + timedelta(days=1),
                    dtend=datetime(now.year, now.month, now.day, 13, 0, 0, tzinfo=utc) + timedelta(days=1),
                )
                objects = cal.search(
                    category=pf_cat,
                    post_filter=False,
                    compatibility_workarounds=False,
                )
                if any(pf_uid in o.data for o in objects):
                    self.set_feature("search.text.comp-type-optional")
                else:
                    self.set_feature(
                        "search.text.comp-type-optional",
                        {
                            "support": "unsupported",
                            "description": "comp-type-less prop-filter query returns nothing (prop-filter under VCALENDAR matches no component property)",
                        },
                    )
            except (ReportError, AuthorizationError, DAVError) as exc:
                require_answer(exc)
                self.set_feature(
                    "search.text.comp-type-optional",
                    {
                        "support": "unsupported",
                        "description": "server rejects a prop-filter in a query without a component type",
                    },
                )
            finally:
                if pf_event:
                    try:
                        pf_event.delete()
                    except Exception:
                        pass
        else:
            self.set_feature(
                "search.text.comp-type-optional",
                {
                    "support": "unknown",
                    "description": "cannot test - category/text search not supported by this server",
                },
            )

        ## search.unlimited-time-range: does a REPORT without a time range return all
        ## objects regardless of date?  We look for two probes PrepareCalendar placed:
        ##   * csc_olddate_event - a non-recurring event far in the past (year 2000)
        ##   * csc_simple_event1 - a non-recurring fixture in the near future (next year)
        ## A truly unlimited server returns both.  A sliding-window server (e.g. OX)
        ## returns the near-future fixture but hides the far-past probe -> broken.  A
        ## server with a window so tight it even hides next-year objects is recorded
        ## with that more severe behaviour (and a loud warning), since that makes the
        ## near-future fixtures - and therefore most fixture-dependent checks - unreliable.
        ## Uses _request_report_build_resultlist directly to bypass the
        ## search.unlimited-time-range workaround in search.py, so the actual server
        ## behaviour is observed.
        try:
            searcher = CalDAVSearcher(comp_class=Event)
            xml, comp_class = searcher.build_search_xml_query()
            _, objects = cal._request_report_build_resultlist(xml, comp_class)
            ## Match on the iCalendar UID, not o.id: on URL-canonicalizing servers
            ## (e.g. OX) o.id is the server's internal URL id, not the UID.
            uids = set()
            for o in objects:
                try:
                    uids.add(str(o.icalendar_component.get("UID", "")))
                except Exception:
                    pass
            found_old = OLDDATE_EVENT_UID in uids
            found_next = "csc_simple_event1" in uids
            if found_old and found_next:
                self.set_feature("search.unlimited-time-range")
            elif found_next:
                ## Returned the near-future fixture but not the far-past probe:
                ## classic sliding time window (broken, not unsupported).
                self.set_feature(
                    "search.unlimited-time-range",
                    {
                        "support": "broken",
                        "behaviour": "far-past objects (year 2000) are outside the search window",
                    },
                )
            elif objects:
                ## Did not even return the next-year fixture: the window is tighter
                ## than ~14 months ahead, so the near-future fixtures are unreliable.
                logging.error(
                    "search.unlimited-time-range: even next-year fixtures are outside this "
                    "server's search window - fixture-dependent check results are unreliable."
                )
                self.set_feature(
                    "search.unlimited-time-range",
                    {
                        "support": "broken",
                        "behaviour": "even next-year objects are outside the search window; "
                        "fixture-dependent checks are unreliable on this server",
                    },
                )
            else:
                ## Server returned nothing at all for a no-time-range search
                self.set_feature("search.unlimited-time-range", "unsupported")
        except (AuthorizationError, DAVError) as exc:
            require_answer(exc)
            self.set_feature("search.unlimited-time-range", "ungraceful")


class CheckIsNotDefined(Check):
    """
    Checks if the server supports is-not-defined searches (RFC4791 section 9.7.4).

    Tests whether searching for objects where a property is not defined works.
    Some servers support this for some properties but not others (e.g. DAViCal
    supports it for CLASS but not for CATEGORIES).
    """

    depends_on = {CheckSearch}
    features_to_be_checked = {
        "search.is-not-defined",
        "search.is-not-defined.category",
        "search.is-not-defined.class",
        "search.is-not-defined.dtend",
    }

    def _run_check(self):
        cal = self.checker.calendar

        ## Test no_category: csc_event_with_categories has CATEGORIES set,
        ## other events don't.  no_category=True should exclude it.
        category_works = None
        try:
            events_no_cat = cal.search(event=True, no_category=True, post_filter=False)
            uids = set()
            for e in events_no_cat:
                try:
                    uids.add(str(e.component.get("uid", "")))
                except Exception:
                    pass
            has_cat_event = "csc_event_with_categories" in uids
            if not has_cat_event and len(events_no_cat) >= 1:
                category_works = True
            else:
                category_works = False
        except (ReportError, AuthorizationError, DAVError) as exc:
            require_answer(exc)
            category_works = "ungraceful"

        ## Set the category-specific sub-feature
        if category_works == "ungraceful":
            self.set_feature("search.is-not-defined.category", "ungraceful")
        elif category_works is True:
            self.set_feature("search.is-not-defined.category")
        else:
            self.set_feature("search.is-not-defined.category", False)

        ## Test no_class: csc_event_with_class has CLASS:CONFIDENTIAL set,
        ## other events don't.  no_class=True should exclude it.
        class_works = None
        try:
            events_no_class = cal.search(event=True, no_class=True, post_filter=False)
            class_uids = set()
            for e in events_no_class:
                try:
                    class_uids.add(str(e.component.get("uid", "")))
                except Exception:
                    pass
            has_class_event = "csc_event_with_class" in class_uids
            if not has_class_event and len(events_no_class) >= 1:
                class_works = True
            else:
                class_works = False
        except (ReportError, AuthorizationError, DAVError) as exc:
            require_answer(exc)
            class_works = "ungraceful"

        ## Set the class-specific sub-feature
        if class_works == "ungraceful":
            self.set_feature("search.is-not-defined.class", "ungraceful")
        elif class_works is True:
            self.set_feature("search.is-not-defined.class")
        else:
            self.set_feature("search.is-not-defined.class", False)

        ## Test no_dtend: csc_event_with_duration uses DURATION (no DTEND),
        ## while csc_simple_event1 has explicit DTEND.
        ## no_dtend=True should include duration events and exclude dtend events.
        dtend_works = None
        try:
            events_no_dtend = cal.search(event=True, no_dtend=True, post_filter=False)
            dtend_uids = set()
            for e in events_no_dtend:
                try:
                    dtend_uids.add(str(e.component.get("uid", "")))
                except Exception:
                    pass
            has_dtend_event = "csc_simple_event1" in dtend_uids
            has_no_dtend_event = "csc_event_with_duration" in dtend_uids
            if not has_dtend_event and has_no_dtend_event:
                dtend_works = True
            else:
                dtend_works = False
        except (ReportError, AuthorizationError, DAVError) as exc:
            require_answer(exc)
            dtend_works = "ungraceful"

        ## Set the dtend-specific sub-feature
        if dtend_works == "ungraceful":
            self.set_feature("search.is-not-defined.dtend", "ungraceful")
        elif dtend_works is True:
            self.set_feature("search.is-not-defined.dtend")
        else:
            self.set_feature("search.is-not-defined.dtend", False)

        ## Determine overall is-not-defined support from sub-features
        results = {
            "category": category_works,
            "class": class_works,
            "dtend": dtend_works,
        }
        if all(v == "ungraceful" for v in results.values()):
            self.set_feature("search.is-not-defined", "ungraceful")
        elif all(v is True for v in results.values()):
            self.set_feature("search.is-not-defined")
        elif any(v is True for v in results.values()):
            working = [k for k, v in results.items() if v is True]
            self.set_feature(
                "search.is-not-defined",
                {"support": "fragile", "details": f"works for {', '.join(working)} but not all properties"},
            )
        else:
            self.set_feature("search.is-not-defined", False)


## A VTIMEZONE for Asia/Tokyo, which has no daylight saving time and is far
## from the zones servers tend to run in
TOKYO_VTIMEZONE = (
    "BEGIN:VTIMEZONE\r\n"
    "TZID:Asia/Tokyo\r\n"
    "BEGIN:STANDARD\r\n"
    "TZOFFSETFROM:+0900\r\n"
    "TZOFFSETTO:+0900\r\n"
    "TZNAME:JST\r\n"
    "DTSTART:19700101T000000\r\n"
    "END:STANDARD\r\n"
    "END:VTIMEZONE\r\n"
)


class _TimeRangeProbe:
    """Time-range searches on the fixture year's 20 January, as the server
    answers them: no post-filter, no workarounds.  The probe objects are at
    12:00 to 13:00 there (``_ical``).  A window reading where one is placed
    (TOKYO, UTC and the overlap probe's) contains its DTSTART, since Robur
    only finds what starts inside the range, and stays clear of its end,
    since DAViCal and SOGo find an object in a range starting there.  The
    others are there to tell placements apart: an EARLY one finds an object
    placed an hour early, MIDDLE one between Tokyo time and UTC, BOTH and
    ANYWHERE span several placements.  A window is a start after 00:00 UTC
    and a length."""

    ## 12:00 in Tokyo is 03:00 UTC
    TOKYO = (timedelta(hours=2, minutes=45), timedelta(minutes=30))
    TOKYO_EARLY = (timedelta(hours=2, minutes=15), timedelta(minutes=30))
    UTC = (timedelta(hours=11, minutes=45), timedelta(minutes=30))
    UTC_EARLY = (timedelta(hours=11, minutes=15), timedelta(minutes=30))
    MIDDLE = (timedelta(hours=4, minutes=15), timedelta(hours=7, minutes=30))
    BOTH = (timedelta(hours=2, minutes=45), timedelta(hours=9, minutes=30))
    ## Noon anywhere from UTC-12 to UTC+14
    ANYWHERE = (timedelta(hours=-12), timedelta(days=2))

    REFERENCE_UID = "csc_time_range_reference"
    MISPLACED = "cannot test, the time-range search does not place an event at 12:00 UTC right"

    def _placed_in_utc(self, hits, windows):
        """Whether ``hits``, which of ``windows`` found the reference event at
        12:00 UTC, are what a search placing it right answers.  Bedework 3
        answers with other objects than the ones in the range."""
        found = dict(zip(windows, hits))
        return found[self.UTC] and not found[self.TOKYO]

    def _uids_found(self, window, todo=False):
        """The UIDs a search over ``window`` finds, among the events, or the
        tasks with ``todo``"""
        start = datetime(self.checker.fixture_base_year, 1, 20, tzinfo=utc) + window[0]
        calendar = self.checker.tasklist if todo else self.checker.calendar
        kind = {"todo": True, "include_completed": True} if todo else {"event": True}
        objects = calendar.search(
            start=start,
            end=start + window[1],
            post_filter=False,
            compatibility_workarounds=False,
            **kind,
        )
        uids = set()
        for obj in objects:
            try:
                uids.add(str(obj.component.get("UID")))
            except Exception:
                ## Another object, one the library cannot parse
                pass
        return uids


class CheckOlsonTzid(_TimeRangeProbe, _RoundTrip, Check):
    """
    Checks whether an event with a TZID from the tz database and no VTIMEZONE,
    which RFC 5545 section 3.6.5 requires, is placed in that time zone.  See
    https://github.com/python-caldav/caldav/issues/849

    The server's reading is judged by time-range searches in UTC, comparing
    the event with two more: the same one carrying its VTIMEZONE, and one at
    12:00 UTC.  Found by the same searches as the first, the TZID is
    understood; as the second, it is read as UTC.  Comparing rather than
    expecting fixed answers copes with a search placing zoned times wrong
    (Infomaniak, search.time-range.event.tzid) or finding only what starts
    inside the range (Robur, search.time-range.event.overlap).  Where the
    two cannot be told apart, nothing can: Xandikos' index drops the TZID
    once it answers a query, so a time lands in the server's own zone either
    way.  Whether the server adds a VTIMEZONE of its own goes in the
    behaviour.
    """

    depends_on = {PrepareCalendar, CheckSearch}
    LABEL = "olson-tzid"
    FEATURE = "save-load.icalendar.olson-tzid"
    features_to_be_checked = {FEATURE}
    UID = "csc_olson_tzid_event"
    WHAT = "an event with a TZID but no VTIMEZONE"
    TZID = "Asia/Tokyo"
    CONTROL_UID = "csc_olson_tzid_control"
    REFERENCE_UID = "csc_olson_tzid_reference"
    VTIMEZONE = TOKYO_VTIMEZONE
    WINDOWS = (
        _TimeRangeProbe.TOKYO_EARLY,
        _TimeRangeProbe.TOKYO,
        _TimeRangeProbe.UTC_EARLY,
        _TimeRangeProbe.UTC,
        _TimeRangeProbe.BOTH,
        _TimeRangeProbe.ANYWHERE,
    )

    def _run_check(self) -> None:
        if not self.feature_check_result("search.time-range.event"):
            self.set_feature(self.FEATURE, self._graded("unknown", "cannot test, time-range search does not work"))
            return
        super()._run_check()

    def _body(self):
        return self._ical(self.uid, tzid=self.TZID)

    def _grade(self, raw):
        added = any(line.upper() == "BEGIN:VTIMEZONE" for line in unfolded_lines(raw))
        notes = [f"the server adds a VTIMEZONE for {self.TZID}"] if added else []
        others = (
            (self.CONTROL_UID, self._ical(self.CONTROL_UID, vtimezone=self.VTIMEZONE), "with its VTIMEZONE"),
            (self.REFERENCE_UID, self._ical(self.REFERENCE_UID), "at 12:00 UTC"),
        )
        urls = []
        try:
            for uid, body, what in others:
                urls.append(self._url(uid))
                if not self._ok(self._put(urls[-1], body)):
                    return self._graded("unknown", f"cannot test, the same event {what} could not be stored")
            try:
                found = [self._uids_found(window) for window in self.WINDOWS]
            except (DAVError, OSError) as exc:
                return self._graded("unknown", f"cannot test, the time-range search fails ({exc})")
        finally:
            for url in urls:
                self._delete(url)
        bare, control, reference = (
            tuple(uid in uids for uids in found) for uid in (self.uid, self.CONTROL_UID, self.REFERENCE_UID)
        )
        if not any(bare):
            ## May be a search index lagging behind the PUT
            return self._graded("unknown", "cannot test, the time-range search does not find the event")
        if not self._placed_in_utc(reference, self.WINDOWS):
            return self._graded("unknown", self.MISPLACED)
        if control == reference:
            return self._graded(
                "unknown",
                "cannot test, the time-range search does not tell the event at Tokyo time, VTIMEZONE and all, "
                "from one at 12:00 UTC",
            )
        if bare == control:
            return self._graded("full", *notes)
        if bare == reference:
            return self._graded("unsupported", f"TZID={self.TZID} without a VTIMEZONE is read as UTC", *notes)
        reading = f"TZID={self.TZID} without a VTIMEZONE is read as neither Tokyo time nor UTC"
        return self._graded("unsupported", reading, *notes)


class CheckTimeRangeTzid(_TimeRangeProbe, _RawPut, Check):
    """
    Checks whether a time-range search places an event with TZID=Asia/Tokyo,
    and the VTIMEZONE for it, at its time in UTC.  Infomaniak finds one only
    by a range also reaching its local time read as UTC, as if the search
    preselected by the time with the TZID dropped and then checked it
    properly.  An event at 12:00 UTC goes along, and where the search does
    not place that one right, nothing can be told.  save-load.icalendar.olson-tzid
    is the same without the VTIMEZONE.
    """

    depends_on = {PrepareCalendar, CheckSearch}
    LABEL = "time-range-tzid"
    FEATURE = "search.time-range.event.tzid"
    features_to_be_checked = {FEATURE}
    UID = "csc_time_range_tzid_event"

    def _run_check(self) -> None:
        self.set_feature(self.FEATURE, self._placed())

    def _placed(self):
        if not self.feature_check_result("search.time-range.event"):
            return self._graded("unknown", "cannot test, time-range search does not work")
        windows = (self.TOKYO_EARLY, self.TOKYO, self.UTC_EARLY, self.UTC, self.MIDDLE, self.BOTH, self.ANYWHERE)
        objects = (
            (self.UID, self._ical(self.UID, vtimezone=TOKYO_VTIMEZONE), "the event"),
            (self.REFERENCE_UID, self._ical(self.REFERENCE_UID), "the same event at 12:00 UTC"),
        )
        urls = []
        try:
            for uid, body, what in objects:
                urls.append(self._url(uid))
                if not self._ok(self._put(urls[-1], body)):
                    return self._graded("unknown", f"cannot test, {what} could not be stored")
            try:
                found = [self._uids_found(window) for window in windows]
            except (DAVError, OSError) as exc:
                return self._graded("unknown", f"cannot test, the time-range search fails ({exc})")
        finally:
            for url in urls:
                self._delete(url)
        if not self._placed_in_utc([self.REFERENCE_UID in uids for uids in found], windows):
            return self._graded("unknown", self.MISPLACED)
        tokyo_early, tokyo, utc_early, as_utc, middle, both, anywhere = (self.UID in uids for uids in found)
        if tokyo and as_utc:
            return self._graded(
                "unknown", "cannot test, the time-range search finds the event both as Tokyo time and as UTC"
            )
        ## An hour off either way is found by the window next to the right one
        if tokyo and not tokyo_early:
            return "full"
        if as_utc and not utc_early:
            return self._graded("unsupported", "an event at 12:00 Asia/Tokyo is read as 12:00 UTC")
        if both and not (tokyo or as_utc or middle):
            return self._graded(
                "broken",
                "an event at 12:00 Asia/Tokyo is found only by a range also reaching 12:00 UTC, "
                "its local time read as UTC",
            )
        if anywhere:
            return self._graded("unsupported", "an event at 12:00 Asia/Tokyo is read as neither Tokyo time nor UTC")
        return self._graded("unknown", "cannot test, the time-range search does not find the event")


class CheckTimeRangeOverlap(_TimeRangeProbe, _RawPut, Check):
    """
    Checks whether a time-range search finds an event, and a task with
    DTSTART and DUE, overlapping the range without starting inside it: a
    range inside the object, and one straddling its end.  RFC 4791 section
    9.9 has an object found where it overlaps the range; Robur only finds
    the ones whose DTSTART is in it.  Journals have no end, and are not
    probed.
    """

    depends_on = {PrepareCalendar, CheckSearch}
    LABEL = "time-range-overlap"
    EVENT = "search.time-range.event.overlap"
    TODO = "search.time-range.todo.overlap"
    features_to_be_checked = {EVENT, TODO}
    ## The objects are at 12:00 to 13:00 UTC
    AT_START = (timedelta(hours=11, minutes=45), timedelta(minutes=30))
    INSIDE = (timedelta(hours=12, minutes=15), timedelta(minutes=30))
    AT_END = (timedelta(hours=12, minutes=45), timedelta(minutes=30))

    def _run_check(self) -> None:
        self.set_feature(self.EVENT, self._overlap(todo=False))
        self.set_feature(self.TODO, self._overlap(todo=True))

    def _overlap(self, todo):
        kind = "task" if todo else "event"
        if todo and getattr(self.checker, "tasklist", None) is None:
            return self._graded("unknown", "cannot test, there is no task calendar")
        if not self.feature_check_result(f"search.time-range.{'todo' if todo else 'event'}"):
            return self._graded("unknown", f"cannot test, time-range search for {kind}s does not work")
        self.CALENDAR = "tasklist" if todo else "calendar"
        uid = f"csc_time_range_overlap_{kind}"
        url = self._url(uid)
        try:
            if not self._ok(self._put(url, self._ical(uid, todo=todo))):
                return self._graded("unknown", f"cannot test, the {kind} could not be stored")
            try:
                at_start, inside, at_end = (
                    uid in self._uids_found(window, todo) for window in (self.AT_START, self.INSIDE, self.AT_END)
                )
            except (DAVError, OSError) as exc:
                return self._graded("unknown", f"cannot test, the time-range search fails ({exc})")
        finally:
            self._delete(url)
        if not at_start:
            return self._graded(
                "unknown",
                f"cannot test, the time-range search does not find the {kind} by a range containing its start",
            )
        if inside and at_end:
            return "full"
        if not inside and not at_end:
            return self._graded("unsupported", f"only {kind}s starting inside the range are found")
        if not inside:
            return self._graded("unsupported", f"a {kind} is not found by a range inside it")
        return self._graded(
            "unsupported", f"a {kind} is not found by a range straddling its {'DUE' if todo else 'DTEND'}"
        )


class CheckAlarmSearch(Check):
    depends_on = {CheckSearch}
    features_to_be_checked = {"search.time-range.alarm"}

    def _run_check(self):
        cal = self.checker.calendar
        base = self.checker.fixture_base_year

        ## Check that the alarm event was created successfully
        try:
            obj = cal.object_by_uid("csc_event_with_alarm")
        except Exception as exc:
            require_answer(exc)
            self.set_feature("search.time-range.alarm", False)
            return

        ## The alarm event has dtstart <base>-01-10 08:00 and a -15min alarm,
        ## so the alarm triggers at 07:45.

        ## Search that SHOULD find the alarm (07:40-07:55 covers 07:45)
        try:
            events = cal.search(
                event=True,
                alarm_start=datetime(base, 1, 10, 7, 40, tzinfo=utc),
                alarm_end=datetime(base, 1, 10, 7, 55, tzinfo=utc),
                post_filter=False,
            )
        except (AuthorizationError, DAVError) as exc:
            require_answer(exc)
            self.set_feature("search.time-range.alarm", "ungraceful")
            return

        if len(events) != 1:
            self.set_feature("search.time-range.alarm", False)
            return

        ## Search that should NOT find the alarm (08:00-08:15 is after trigger)
        try:
            events = cal.search(
                event=True,
                alarm_start=datetime(base, 1, 10, 8, 0, tzinfo=utc),
                alarm_end=datetime(base, 1, 10, 8, 15, tzinfo=utc),
                post_filter=False,
            )
        except (AuthorizationError, DAVError) as exc:
            require_answer(exc)
            self.set_feature("search.time-range.alarm", "ungraceful")
            return

        self.set_feature("search.time-range.alarm", len(events) == 0)


class CheckRecurrenceSearch(Check):
    depends_on = {CheckSearch}
    features_to_be_checked = {
        "search.recurrences.includes-implicit.todo",
        "search.recurrences.includes-implicit.todo.pending",
        "search.recurrences.includes-implicit.event",
        "search.recurrences.includes-implicit.infinite-scope",
        "search.recurrences.expanded.todo",
        "search.recurrences.expanded.event",
        "search.recurrences.expanded.exception",
    }

    def _run_check(self):
        cal = self.checker.calendar
        tl = self.checker.tasklist
        base = self.checker.fixture_base_year

        ## Precondition: basic event time-range search must return exactly the
        ## one recurring event in Jan <base>.  The two ways it can fail are not
        ## the same thing, and are not graded the same way.
        try:
            events = cal.search(
                start=datetime(base, 1, 12, tzinfo=utc),
                end=datetime(base, 1, 13, tzinfo=utc),
                event=True,
                post_filter=False,
            )
        except (AuthorizationError, DAVError) as exc:
            ## The server rejected the range outright (e.g. CCS, which enforces a
            ## min/max-date-time).  It raised rather than answering wrongly, so
            ## this is "ungraceful" - the same reading the far-future probe below
            ## gives the very same 403.
            require_answer(exc)
            for feat in self.features_to_be_checked:
                self.set_feature(feat, "ungraceful")
            return
        if len(events) != 1:
            ## The search answered, but with the wrong objects - broken comp-type
            ## filtering (e.g. Bedework) returns extra ones.  That is a silent
            ## wrong answer, which is what "unsupported" means here.
            for feat in self.features_to_be_checked:
                self.set_feature(feat, False)
            return

        ## Whether a VTODO time-range search reliably returns just the one recurring
        ## todo.  Some servers (e.g. OX) ignore the time-range for VTODOs and return
        ## every task, so the todo recurrence sub-features can't be measured there.
        ## We mark those todo sub-features unsupported but STILL run the
        ## event-recurrence checks below (event time-range may work fine).
        todo_testable = False
        if self.checker.features_checked.is_supported("search.time-range.todo"):
            try:
                todos = tl.search(
                    start=datetime(base, 1, 12, tzinfo=utc),
                    end=datetime(base, 1, 13, tzinfo=utc),
                    todo=True,
                    include_completed=True,
                    post_filter=False,
                )
                todo_testable = len(todos) == 1
            except (AuthorizationError, DAVError):
                pass  ## not testable, so unknown: no verdict either way
        if not todo_testable:
            logging.warning(
                "Recurring-todo precondition not met (VTODO time-range search unreliable in Jan %d); "
                "todo recurrence sub-features reported unknown",
                base,
            )

        events = cal.search(
            start=datetime(base, 2, 12, tzinfo=utc),
            end=datetime(base, 2, 13, tzinfo=utc),
            event=True,
            post_filter=False,
        )
        implicit_datetime = len(events) == 1
        ## Also check all-day (VALUE=DATE) recurring events: the monthly all-day
        ## event (DTSTART;VALUE=DATE:<base>-02-01) should have its second occurrence
        ## found in the <base>-03-01 range.  A monthly rrule keeps that occurrence
        ## near (and inside sliding-window servers' search windows).
        try:
            allday_events = cal.search(
                start=datetime(base, 3, 1, tzinfo=utc),
                end=datetime(base, 3, 2, tzinfo=utc),
                event=True,
                post_filter=False,
            )
            implicit_allday = len(allday_events) == 1
            allday_raised = False
        except (AuthorizationError, DAVError) as exc:
            ## Don't fold a raise into the datetime verdict: the server refusing
            ## the all-day query is not evidence that all-day recurrence works.
            require_answer(exc)
            implicit_allday = False
            allday_raised = True
        if allday_raised:
            self.set_feature(
                "search.recurrences.includes-implicit.event",
                {
                    "support": "ungraceful",
                    "behaviour": "the all-day (VALUE=DATE) recurrence query was rejected",
                },
            )
        elif implicit_datetime and not implicit_allday:
            ## Datetime recurring events work but all-day (VALUE=DATE) events do not.
            self.set_feature(
                "search.recurrences.includes-implicit.event",
                {"support": "fragile", "behaviour": "broken for all-day (VALUE=DATE) events"},
            )
        else:
            self.set_feature("search.recurrences.includes-implicit.event", implicit_datetime)

        if todo_testable:
            todos1 = tl.search(
                start=datetime(base, 2, 12, tzinfo=utc),
                end=datetime(base, 2, 13, tzinfo=utc),
                todo=True,
                include_completed=True,
                post_filter=False,
            )
            self.set_feature("search.recurrences.includes-implicit.todo", len(todos1) == 1)
            if todos1:
                todos2 = tl.search(
                    start=datetime(base, 2, 12, tzinfo=utc),
                    end=datetime(base, 2, 13, tzinfo=utc),
                    todo=True,
                    post_filter=False,
                )
                self.set_feature("search.recurrences.includes-implicit.todo.pending", len(todos2) == 1)
            else:
                self.set_feature("search.recurrences.includes-implicit.todo.pending", False)
        else:
            ## The VTODO time-range precondition was never established - either the
            ## server has no todo time-range search, or the probe query came back
            ## with the wrong objects.  Either way nothing was observed about todo
            ## *recurrence*, and not observed is not observed-not-to-work.
            self.set_feature("search.recurrences.includes-implicit.todo", "unknown")
            self.set_feature("search.recurrences.includes-implicit.todo.pending", "unknown")

        exception = cal.search(
            start=datetime(base, 2, 13, 11, tzinfo=utc),
            end=datetime(base, 2, 13, 13, tzinfo=utc),
            event=True,
            post_filter=False,
        )
        if len(exception) != 1:
            ## Can't reliably check expansion/exception features.  The
            ## includes-implicit.{event,todo,todo.pending} features were already
            ## set above; set the remaining (still-unmeasured) ones unsupported.
            ## (A blanket "if not feature_checked" loop would wrongly skip features
            ## whose spec default is "full", since is_supported() returns the
            ## default for an as-yet-unset feature.)
            for feat in (
                "search.recurrences.includes-implicit.infinite-scope",
                "search.recurrences.expanded.event",
                "search.recurrences.expanded.todo",
                "search.recurrences.expanded.exception",
            ):
                self.set_feature(feat, False)
            return
        ## Far-future occurrence of the monthly recurring event, to test whether
        ## implicit recurrence has an unlimited scope.  The probe is ~45 years
        ## ahead of the fixture (base+45, on the 12th to hit a monthly occurrence)
        ## - kept relative to the base year so the gap stays large no matter when
        ## the suite runs; a fixed year would shrink to ~18 years once the fixtures
        ## moved to the near future, letting bounded-expansion servers (e.g. Zimbra)
        ## look falsely "infinite".  Servers that enforce a max-date-time (e.g. CCS)
        ## reject the query outright with 403 - that is an error, not a silent
        ## non-answer, so it is "ungraceful" rather than "unsupported".
        try:
            far_future_recurrence = cal.search(
                start=datetime(base + 45, 3, 12, tzinfo=utc),
                end=datetime(base + 45, 3, 13, tzinfo=utc),
                event=True,
                post_filter=False,
            )
            self.set_feature("search.recurrences.includes-implicit.infinite-scope", len(far_future_recurrence) == 1)
        except (AuthorizationError, DAVError) as exc:
            require_answer(exc)
            self.set_feature("search.recurrences.includes-implicit.infinite-scope", "ungraceful")

        ## server-side expansion
        events = cal.search(
            start=datetime(base, 2, 12, tzinfo=utc),
            end=datetime(base, 2, 13, tzinfo=utc),
            event=True,
            server_expand=True,
            post_filter=False,
        )
        ## Graded once, further down: set_feature() compares against the
        ## expected profile on every call, so a "full" later turned "quirk"
        ## would be logged as a mismatch.
        expanded_event = len(events) == 1 and events[0].component["dtstart"] == datetime(
            base, 2, 12, 12, 0, 0, tzinfo=utc
        )
        expanded = {"support": "full" if expanded_event else "unsupported"}
        ## Recorded in the finally: every search below can raise, and
        ## run_check's handler would then write this measured verdict down
        ## as unknown.
        try:
            if todo_testable:
                ## The task calendar, not the event calendar: on servers that keep
                ## tasks in a separate collection this search finds nothing in cal
                ## and the feature is reported unsupported for no reason.
                todos = tl.search(
                    start=datetime(base, 2, 12, tzinfo=utc),
                    end=datetime(base, 2, 13, tzinfo=utc),
                    todo=True,
                    server_expand=True,
                    post_filter=False,
                )
                self.set_feature(
                    "search.recurrences.expanded.todo",
                    len(todos) == 1 and todos[0].component["dtstart"] == datetime(base, 2, 12, 12, 0, 0, tzinfo=utc),
                )
            else:
                ## Unmeasured for the same reason as the two above.
                self.set_feature("search.recurrences.expanded.todo", "unknown")
            exception = cal.search(
                start=datetime(base, 2, 13, 11, tzinfo=utc),
                end=datetime(base, 2, 13, 13, tzinfo=utc),
                event=True,
                server_expand=True,
                post_filter=False,
            )
            self.set_feature(
                "search.recurrences.expanded.exception",
                len(exception) == 1
                and exception[0].component["dtstart"] == datetime(base, 2, 13, 12, 0, 0, tzinfo=utc)
                and exception[0].component["summary"] == "February recurrence with different summary"
                and getattr(exception[0].component.get("RECURRENCE-ID"), "dt", None)
                == datetime(base, 2, 13, 12, tzinfo=utc),
            )

            ## The exception above carries no SEQUENCE.  A second fixture
            ## (csc_monthly_recurring_with_exception_seq, on the 14th) is identical but
            ## carries SEQUENCE on both components, as real-world clients always do.
            ## Some servers (Stalwart) suppress the exception-overridden occurrence
            ## during server-side expand only when SEQUENCE is absent; with SEQUENCE
            ## present they return both the original occurrence and the override.  If
            ## the SEQUENCE-less variant worked but the SEQUENCE one does not, the
            ## feature is fragile rather than fully supported.
            if self.checker.features_checked.is_supported("search.recurrences.expanded.exception"):
                seq_exception = cal.search(
                    start=datetime(base, 2, 14, 11, tzinfo=utc),
                    end=datetime(base, 2, 14, 13, tzinfo=utc),
                    event=True,
                    server_expand=True,
                    post_filter=False,
                )
                seq_ok = (
                    len(seq_exception) == 1
                    and seq_exception[0].component["dtstart"] == datetime(base, 2, 14, 12, 0, 0, tzinfo=utc)
                    and seq_exception[0].component["summary"] == "February recurrence with different summary (seq)"
                    and getattr(seq_exception[0].component.get("RECURRENCE-ID"), "dt", None)
                    == datetime(base, 2, 14, 12, tzinfo=utc)
                )
                if not seq_ok:
                    self.set_feature(
                        "search.recurrences.expanded.exception",
                        {
                            "support": "fragile",
                            "behaviour": "server-side expand fails to suppress the exception-overridden occurrence when SEQUENCE is present",
                        },
                    )

            ## RFC 4791 §9.6.5: non-initial expanded instances MUST include RECURRENCE-ID;
            ## the initial instance MAY omit it.  Query a range covering both the regular
            ## Feb 12 occurrence and the Feb 13 exception to detect servers that omit
            ## RECURRENCE-ID on the initial instance, and annotate the expanded.event feature.
            ## RFC 4791 section 7.8.3 answers every expanded instance of a resource
            ## in one DAV:response; Bedework 5 answers one response per instance,
            ## all under the same href.  The library merges those, so it is read off
            ## the raw REPORT.  Feb 12 - Mar 13 holds two instances of the monthly
            ## recurring event - the query below spans two resources with one
            ## instance each, and so can never repeat an href.
            with self.checker.record_responses(("REPORT",)) as reports:
                try:
                    cal.search(
                        start=datetime(base, 2, 12, tzinfo=utc),
                        end=datetime(base, 3, 13, tzinfo=utc),
                        event=True,
                        server_expand=True,
                        post_filter=False,
                    )
                except (AuthorizationError, DAVError):
                    pass
            if expanded_event and any(has_repeated_hrefs(r) for r in reports):
                expanded = {"support": "quirk", "behaviour": RESPONSE_PER_INSTANCE_BEHAVIOUR}

            multi = cal.search(
                start=datetime(base, 2, 12, tzinfo=utc),
                end=datetime(base, 2, 14, tzinfo=utc),
                event=True,
                server_expand=True,
                post_filter=False,
            )
            if len(multi) == 2:
                initial = next(
                    (e for e in multi if e.component["dtstart"] == datetime(base, 2, 12, 12, 0, 0, tzinfo=utc)),
                    None,
                )
                if initial is not None and getattr(initial.component.get("RECURRENCE-ID"), "dt", None) is None:
                    note = "initial occurrence lacks RECURRENCE-ID; RFC 4791 §9.6.5 permits this — clients must fall back to DTSTART"
                    expanded["behaviour"] = "; ".join(filter(None, (expanded.get("behaviour"), note)))
        finally:
            self.set_feature("search.recurrences.expanded.event", expanded)


class CheckCaseSensitiveSearch(Check):
    """
    Checks if the server supports case-sensitive and case-insensitive text searches.

    RFC4791 section 9.7.5 specifies that i;ascii-casemap MUST be the default collation,
    and section 7.5 says servers are REQUIRED to support i;octet (case-sensitive).

    The PrepareCalendar check created an event with summary "simple event
    with a start time and an end time" (uid csc_simple_event1), the only
    fixture with that word.  The probe searches, with each collation, for a
    word no event has, and for "Simple", "simple" and "SIMPLE".  A server
    ignoring the text-match (Robur, SOGo) answers with whatever it lists:
    an answer to the word no event has, or one holding an event without
    "simple" in its SUMMARY, whatever the case, makes the verdicts of that
    collation and the ones after it unknown.  So does an exact-case "simple"
    finding nothing (Bedework, whole-value matching as in Zimbra, a search
    index not caught up yet), as that has to match under both collations.
    """

    depends_on = {CheckSearch}
    SENSITIVE = "search.text.case-sensitive"
    INSENSITIVE = "search.text.case-insensitive"
    features_to_be_checked = {SENSITIVE, INSENSITIVE}
    TEXT = "simple"
    NO_MATCH = "cscnomatchprobe"

    @staticmethod
    def _search(cal, text=None, case_sensitive=True):
        ## post_filter=False to test server-side behaviour
        searcher = CalDAVSearcher(event=True)
        if text is not None:
            searcher.add_property_filter("SUMMARY", text, case_sensitive=case_sensitive)
        return searcher.search(cal, post_filter=False)

    @classmethod
    def _uids_without_text(cls, objects):
        """UIDs of the objects whose SUMMARY lacks the text, in any case"""
        without = []
        for o in objects:
            component = o.icalendar_component
            if cls.TEXT not in str(component.get("SUMMARY", "")).lower():
                without.append(str(component.get("UID", "")))
        return without

    @classmethod
    def _ignored(cls, answers):
        """The unknown verdict where one of ``answers`` (search text to the
        objects found) shows the text-match ignored; None where none does"""
        for text, objects in answers:
            wrong = [str(o.icalendar_component.get("UID", "")) for o in objects]
            if text != cls.NO_MATCH:
                wrong = cls._uids_without_text(objects)
            if wrong:
                return {
                    "support": "unknown",
                    "behaviour": f"cannot test, a text-match on SUMMARY is ignored: searching for {text!r} "
                    f"found {len(wrong)} events without it: {', '.join(sorted(wrong)[:5])}",
                }
        return None

    def _finds_nothing(self, listed):
        if listed is None:
            seen = "the calendar could not be listed"
        elif len(self._uids_without_text(listed)) < len(listed):
            seen = "an unfiltered listing has it"
        else:
            seen = "an unfiltered listing does not have it either"
        return {
            "support": "unknown",
            "behaviour": f"cannot test, a text-match on SUMMARY for {self.TEXT!r} finds nothing ({seen})",
        }

    def _run_check(self):
        cal = self.checker.calendar

        try:
            listed = self._search(cal)
        except (ReportError, DAVError) as e:
            require_answer(e)
            listed = None

        ## Case-sensitive search (i;octet collation): "Simple" (uppercase S)
        ## should NOT match "simple event ...", "simple" should.
        octet_refused = False
        try:
            answers = [(text, self._search(cal, text)) for text in (self.NO_MATCH, "Simple", self.TEXT)]
        except (ReportError, DAVError) as e:
            require_answer(e)
            self.set_feature(self.SENSITIVE, {"support": "ungraceful", "behaviour": f"{type(e).__name__}: {e}"})
            octet_refused = True
        else:
            ignored = self._ignored(answers)
            if ignored:
                self.set_feature(self.SENSITIVE, ignored)
                self.set_feature(self.INSENSITIVE, ignored)
                return
            results_sensitive, results_sensitive_match = answers[1][1], answers[2][1]
            if not results_sensitive_match:
                self.set_feature(self.SENSITIVE, self._finds_nothing(listed))
                self.set_feature(self.INSENSITIVE, self._finds_nothing(listed))
                return
            self.set_feature(self.SENSITIVE, len(results_sensitive) == 0)

        ## Case-insensitive search (i;ascii-casemap collation): "SIMPLE"
        ## should match "simple event ..." when case_sensitive=False.  With
        ## i;octet refused, nothing showed yet that "simple" is found at all.
        texts = [self.NO_MATCH, "SIMPLE"] + ([self.TEXT] if octet_refused else [])
        try:
            answers = [(text, self._search(cal, text, case_sensitive=False)) for text in texts]
        except (ReportError, DAVError) as e:
            require_answer(e)
            self.set_feature(self.INSENSITIVE, {"support": "ungraceful", "behaviour": f"{type(e).__name__}: {e}"})
            return
        ignored = self._ignored(answers)
        if ignored:
            self.set_feature(self.INSENSITIVE, ignored)
        elif octet_refused and not answers[2][1]:
            self.set_feature(self.INSENSITIVE, self._finds_nothing(listed))
        else:
            self.set_feature(self.INSENSITIVE, len(answers[1][1]) >= 1)


class CheckSubstringSearch(Check):
    """
    Checks if the server supports substring text search (text-match with
    match-type="contains").

    Some servers (e.g. Zimbra) accept the REPORT but only do exact match,
    ignoring the contains match-type.
    """

    depends_on = {CheckSearch}
    features_to_be_checked = {
        "search.text.substring",
    }

    def _run_check(self):
        cal = self.checker.calendar

        try:
            ## First, verify text search works at all by searching for
            ## the full summary (should match regardless of substring support)
            searcher_exact = CalDAVSearcher(event=True)
            searcher_exact.add_property_filter("SUMMARY", "simple event with a start time and an end time")
            results_exact = searcher_exact.search(cal, post_filter=False)

            if len(results_exact) != 1:
                ## Text search doesn't filter properly, can't determine
                ## substring support
                self.set_feature("search.text.substring", None)
                return

            ## Now search for a substring of the same summary
            searcher_sub = CalDAVSearcher(event=True)
            searcher_sub.add_property_filter("SUMMARY", "simple event")
            results_sub = searcher_sub.search(cal, post_filter=False)

            self.set_feature("search.text.substring", len(results_sub) == 1)
        except (ReportError, DAVError) as e:
            require_answer(e)
            self.set_feature(
                "search.text.substring",
                {"support": "ungraceful", "behaviour": f"{type(e).__name__}: {e}"},
            )


class CheckNegatedTextSearch(Check):
    """
    Checks whether a text-match with negate-condition="yes" (RFC 4791
    section 9.7.5) is honoured: a prop-filter on SUMMARY with a negated
    text-match should find the events whose SUMMARY does not contain the text.

    A server ignoring the attribute returns the un-negated result set, the
    complement of what was asked for.  The probe stores an event whose
    SUMMARY is one word found in no other summary, so a server matching
    whole values only (Zimbra) or whole words (Stalwart) finds it alone, and
    compares three answers: every event, a plain text-match for that word,
    and the same text-match negated.  Where the plain text-match does not
    find just that event (Ox, SOGo and Robur ignore it, Bedework 3 and 5
    find nothing), there is nothing to compare with.  Raw queries, so
    neither the library's client-side filter nor its workarounds get in
    between.  The collation is left to the server: which ones work is
    search.text.case-*.
    """

    depends_on = {CheckSearch}
    FEATURE = "search.text.negate"
    features_to_be_checked = {FEATURE}
    TARGET = "csc_negate_probe"
    TEXT = "cscnegateprobe"
    INDEX_WAITS = (1, 2, 4)

    def _query(self, negate=None):
        """A calendar-query for the events, filtered on SUMMARY unless ``negate`` is None"""
        comp = cdav.CompFilter("VEVENT")
        if negate is not None:
            match = cdav.TextMatch(self.TEXT, negate=negate)
            del match.attributes["collation"]
            comp += cdav.PropFilter("SUMMARY") + match
        return cdav.CalendarQuery() + [
            dav.Prop() + [cdav.CalendarData()],
            cdav.Filter() + (cdav.CompFilter("VCALENDAR") + comp),
        ]

    def _summaries(self, negate=None):
        """UID to SUMMARY of the events a query finds; None for an event the
        negated query need not find: one without a SUMMARY, or with a CLASS
        other than PUBLIC"""
        _, objects = self.checker.calendar._request_report_build_resultlist(self._query(negate), Event)
        found = {}
        for o in objects:
            component = o.icalendar_component
            summary = component.get("SUMMARY")
            public = str(component.get("CLASS", "PUBLIC")).upper() == "PUBLIC"
            found[str(component.get("UID", ""))] = str(summary) if summary is not None and public else None
        return found

    def _unknown(self, why):
        self.set_feature(self.FEATURE, {"support": "unknown", "behaviour": f"cannot test, {why}"})

    def _run_check(self):
        start = datetime.now(tz=utc).replace(microsecond=0) + timedelta(days=1)
        try:
            event = self.checker.calendar.add_event(
                uid=self.TARGET, summary=self.TEXT, dtstart=start, dtend=start + timedelta(hours=1)
            )
        except (DAVError, AuthorizationError) as e:
            require_answer(e)
            self._unknown(f"the probe event could not be stored: {type(e).__name__}: {e}")
            return
        try:
            self._grade()
        finally:
            try:
                event.delete()
            except (DAVError, AuthorizationError):
                logging.warning("%s: could not delete the probe event %s", self.FEATURE, self.TARGET)

    def _grade(self):
        try:
            ## Before the listing too: Bedework 3 lags in plain listings
            wait_for_search_index()
            every = self._summaries()
            plain = self._summaries(negate=False)
            ## Stalwart indexes a new object for text search a moment after
            ## storing it: the probe event is missing for a second or so
            for wait in self.INDEX_WAITS:
                if plain:
                    break
                time.sleep(wait)
                plain = self._summaries(negate=False)
        except (ReportError, DAVError) as e:
            require_answer(e)
            self._unknown(f"a plain text-match failed: {type(e).__name__}: {e}")
            return
        if set(plain) != {self.TARGET}:
            self._unknown(f"a plain text-match on SUMMARY found {sorted(plain) or 'nothing'}, not just {self.TARGET}")
            return
        ## Events without a SUMMARY match neither query (RFC 4791 section
        ## 9.7.2 wants the property defined), but are not held against a
        ## server.  Nor are CONFIDENTIAL or PRIVATE ones: Zimbra matches no
        ## text-match against them, plain or negated, which says nothing
        ## about negate-condition.
        expected = {uid for uid, summary in every.items() if summary is not None and uid != self.TARGET}
        if self.TARGET not in every or not expected:
            self._unknown("listing the events did not give the target and another event with a SUMMARY")
            return
        try:
            negated = set(self._summaries(negate=True))
        except (ReportError, DAVError) as e:
            require_answer(e)
            self.set_feature(
                self.FEATURE,
                {"support": "ungraceful", "behaviour": f"a negated text-match failed: {type(e).__name__}: {e}"},
            )
            return
        if self.TARGET not in negated and expected <= negated:
            self.set_feature(self.FEATURE)
        elif negated == {self.TARGET}:
            self.set_feature(
                self.FEATURE,
                {
                    "support": "unsupported",
                    "behaviour": "negate-condition is ignored: the un-negated result set comes back",
                },
            )
        elif self.TARGET in negated and expected <= negated:
            self.set_feature(
                self.FEATURE,
                {"support": "broken", "behaviour": "a negated text-match finds every event, the matching one too"},
            )
        elif not negated:
            self.set_feature(self.FEATURE, {"support": "broken", "behaviour": "a negated text-match finds nothing"})
        else:
            missing = sorted(expected - negated)
            wrong = " and the matching event" if self.TARGET in negated else ""
            self.set_feature(
                self.FEATURE,
                {
                    "support": "broken",
                    "behaviour": f"a negated text-match finds {len(negated)} events{wrong}, "
                    f"missing {len(missing)} of the {len(expected)} not matching: {', '.join(missing[:5])}",
                },
            )


class CheckPrincipalSearch(Check):
    """
    Checks if the server supports principal search operations.

    Uses DAVClient.search_principals() which sends a
    DAV:principal-property-search REPORT.
    """

    depends_on = {CheckGetCurrentUserPrincipal}
    features_to_be_checked = {
        "principal-search",
        "principal-search.by-name.self",
        "principal-search.list-all",
    }

    def _run_check(self):
        principal = self.checker.principal
        if not principal:
            self.set_feature("principal-search", False)
            return

        ## Get the display name of the current principal for self-search.
        ## Fall back to the username if no display name is available.
        try:
            search_name = principal.get_display_name()
        except Exception:
            search_name = None
        if not search_name:
            search_name = getattr(self.client, "username", None)

        any_search_worked = False
        any_ungraceful = False

        ## Use search_principals (v3.0+) or principals (v2.x) method
        _search_principals = getattr(self.client, "search_principals", None) or getattr(self.client, "principals", None)
        if not _search_principals:
            self.set_feature("principal-search", False)
            self.set_feature("principal-search.by-name.self", False)
            self.set_feature("principal-search.list-all", False)
            return

        ## principal-search.by-name.self: search for own principal by name
        if search_name:
            try:
                results = _search_principals(name=search_name)
                found_self = any(isinstance(r, Principal) for r in results)
                self.set_feature("principal-search.by-name.self", found_self)
                if found_self:
                    any_search_worked = True
            except (ReportError, DAVError) as exc:
                require_answer(exc)
                self.set_feature("principal-search.by-name.self", "ungraceful")
                any_ungraceful = True
        else:
            self.set_feature("principal-search.by-name.self", None)

        ## principal-search.list-all: list all principals without filter
        try:
            results = _search_principals()
            found_any = len(results) >= 1
            self.set_feature("principal-search.list-all", found_any)
            if found_any:
                any_search_worked = True
        except (ReportError, DAVError) as exc:
            require_answer(exc)
            self.set_feature("principal-search.list-all", "ungraceful")
            any_ungraceful = True

        ## principal-search: overall support derived from sub-features
        if any_search_worked:
            self.set_feature("principal-search")
        elif any_ungraceful:
            self.set_feature("principal-search", "ungraceful")
        else:
            self.set_feature("principal-search", False)


class CheckDuplicateEvent(Check):
    """
    Checks whether two events with identical content but different UIDs can
    coexist in the same calendar.  A few servers (Bedework) reject or
    de-duplicate such an event ("duplicates not allowed even with a different
    UID").  Replaces the old 'duplicates_not_allowed' flag.
    """

    depends_on = {PrepareCalendar}
    features_to_be_checked = {"save.duplicate-event"}

    def _run_check(self) -> None:
        feature = "save.duplicate-event"
        cal = self.checker.calendar
        src_uid = "csc_simple_event1"
        dup_uid = "csc_duplicate_event_probe"

        ## Reuse the PrepareCalendar fixture; fall back to a direct-URL load.
        try:
            event1 = cal.event_by_uid(src_uid)
        except (NotFoundError, AuthorizationError, DAVError):
            event1 = url_object(cal, src_uid)
        try:
            event1.load()
        except (NotFoundError, AuthorizationError, DAVError):
            return  ## cannot probe without the source fixture

        ## Same content, different UID.
        dup_data = event1.data.replace(src_uid, dup_uid)
        if dup_uid not in dup_data:
            return

        saved = None
        try:
            try:
                saved = cal.save_event(dup_data)
            except (DAVError, AuthorizationError) as exc:
                ## The server rejected the duplicate with an error.
                require_answer(exc)
                self.set_feature(feature, {"support": "ungraceful"})
                return
            ## Did the duplicate persist as a separate object?
            try:
                saved.load()
                persisted = dup_uid in saved.data
            except (NotFoundError, AuthorizationError, DAVError) as exc:
                require_answer(exc)
                persisted = False
            self.set_feature(feature, persisted)
        finally:
            if saved is not None:
                try:
                    saved.delete()
                except Exception:
                    pass


class CheckDuplicateUID(Check):
    """
    Checks how server handles events with duplicate UIDs across calendars.

    Some servers allow the same UID in different calendars (treating them
    as separate entities), while others may throw errors or silently ignore
    duplicates.

    Tests:
    - save.duplicate-uid.cross-calendar: Can events with same UID exist in different calendars?
    """

    depends_on = {PrepareCalendar}
    features_to_be_checked = {"save.duplicate-uid.cross-calendar"}

    def _run_check(self) -> None:
        cal1 = self.checker.calendar
        base = self.checker.fixture_base_year

        ## Reuse an event from PrepareCalendar instead of creating a new one
        test_uid = "csc_simple_event1"

        try:
            ## Get existing event from first calendar (created by PrepareCalendar).
            ## Fall back to direct URL lookup if the server's REPORT/search can't
            ## find the event (indexing delay, canonicalized URL) or refuses the
            ## query outright (OX answers a UID calendar-query with 403 Forbidden).
            try:
                event1 = cal1.event_by_uid(test_uid)
            except (NotFoundError, AuthorizationError, DAVError):
                event1 = url_object(cal1, test_uid)
            event1.load()  ## csc_simple_event1 now lives in the near future (next year)

            ## Get the event data for reuse in cal2
            event_ical = event1.data

            try:
                cal2 = self.second_calendar("csc_duplicate_uid_cal2")
            except DAVError as e:
                self.set_feature(
                    "save.duplicate-uid.cross-calendar",
                    {"support": "unknown", "behaviour": no_second_calendar(e)},
                )
                return

            try:
                ## Try to save event with same UID to second calendar
                event2 = cal2.save_object(Event, event_ical)

                ## Check if the event actually exists in cal2
                events_in_cal2 = list(_filter_fixture_window(cal2.events(), base))

                ## Check if event still exists in cal1 (Zimbra moves it instead of copying)
                event_was_moved = not _holds(cal1, str(event1.url).rstrip("/").rsplit("/", 1)[-1])

                if len(events_in_cal2) == 0:
                    ## Server silently ignored the duplicate
                    self.set_feature(
                        "save.duplicate-uid.cross-calendar", {"support": "unsupported", "behaviour": "silently-ignored"}
                    )
                elif len(events_in_cal2) == 1 and event_was_moved:
                    ## Server moved the event instead of creating a duplicate (Zimbra behavior)
                    self.set_feature(
                        "save.duplicate-uid.cross-calendar",
                        {"support": "unsupported", "behaviour": "moved-instead-of-copied"},
                    )
                    ## Move event back to cal1 to avoid breaking other tests
                    cal1.save_event(event2.data)
                elif len(events_in_cal2) == 1:
                    if events_in_cal2[0].component["uid"] != test_uid:
                        logging.error("Unexpected UID in duplicate-uid cross-calendar test; skipping")
                        return
                    ## Server accepted the duplicate
                    ## Verify they are treated as separate entities.
                    event1 = cal1.event_by_uid(test_uid)
                    event1.load()

                    ## Store original summary to check later
                    original_summary = str(event1.icalendar_instance.walk("vevent")[0].get("summary", ""))

                    ## Modify event in cal2 and verify cal1's event is unchanged
                    event2.icalendar_instance.walk("vevent")[0]["summary"] = "Modified in Cal2"
                    event2.save()

                    event1.load()
                    current_summary = str(event1.icalendar_instance.walk("vevent")[0].get("summary", ""))
                    if current_summary == original_summary:
                        self.set_feature("save.duplicate-uid.cross-calendar", True)
                    else:
                        self.set_feature(
                            "save.duplicate-uid.cross-calendar",
                            {
                                "support": "fragile",
                                "behaviour": "Modifying duplicate in one calendar affects the other",
                            },
                        )
                else:
                    self.set_feature(
                        "save.duplicate-uid.cross-calendar",
                        {"support": "fragile", "behaviour": f"Unexpected: {len(events_in_cal2)} events in cal2"},
                    )

            except (DAVError, AuthorizationError) as e:
                ## Server rejected the duplicate with an error
                require_answer(e)
                self.set_feature(
                    "save.duplicate-uid.cross-calendar",
                    {"support": "ungraceful", "behaviour": f"Server error: {type(e).__name__}"},
                )
            finally:
                ## Cleanup
                try:
                    cal2.delete()
                except Exception:
                    pass

        finally:
            ## No need to cleanup test event - it's owned by PrepareCalendar
            pass


class CheckSyncToken(Check):
    """
    Checks support for RFC6578 sync-collection reports (sync tokens)

    Tests for four known issues:
    1. No sync token support at all
    2. Time-based sync tokens (second-precision, requires sleep between ops)
    3. Fragile sync tokens (returns extra content, race conditions)
    4. Sync breaks on delete (server fails after object deletion)
    5. A token the server never issued isn't refused with DAV:valid-sync-token
    6. A token stops working once an RDATE-only event is deleted (OX App Suite)
    """

    depends_on = {PrepareCalendar}
    features_to_be_checked = {
        "sync-token",
        "sync-token.delete",
        "sync-token.invalid-token",
        "sync-token.deleted-rdate",
    }

    ## Tests 5 and 6 run on a calendar of their own, see _check_tokens
    OWN_CALENDAR = "csc_sync_token_cal"

    ## Tokens no server has issued: a URI, the form RFC 6578 section 3.2
    ## gives a token, and a 40-digit hex string, the form of a Xandikos
    ## token, which Xandikos treats differently from a malformed one
    NEVER_ISSUED_TOKENS = ("http://example.invalid/never-issued", "0" * 40)

    def _token_answer(self, cal, token) -> tuple[str, str]:
        """Send a sync-collection REPORT with ``token``, and grade the answer as a
        refusal: 'full' for a 401/403 with DAV:valid-sync-token, 'quirk' for
        another status with it, 'ungraceful' for an error without it, and
        'broken' for no error at all; with what was seen.

        The REPORT is sent through the low-level client, which raises only for a
        401/403 and otherwise hands back the response, so the status and the
        precondition can be read here.
        """
        query = self.client._build_sync_collection_body(sync_token=token, props=["getetag"])
        try:
            response = self.client.report(str(cal.url), query, depth=0)
        except AuthorizationError as e:
            require_answer(e)
            if dav.ValidSyncToken.tag in e.preconditions:
                return "full", "401/403 with valid-sync-token"
            return "ungraceful", "401/403 without valid-sync-token"
        except DAVError as e:
            require_answer(e)
            return "ungraceful", f"{type(e).__name__}"
        status = response.status
        if status == 429 or status in TRANSIENT_STATUSES:
            ## No answer to the token: raised like one caldav would raise
            raise ReportError(f"sync-collection answered {status}", status=status)
        if 200 <= status < 300:
            return "broken", f"{status}, no error"
        if dav.ValidSyncToken.tag in parse_preconditions(response.raw):
            return "quirk", f"{status} with valid-sync-token"
        return "ungraceful", f"{status} without valid-sync-token"

    def _check_tokens(self, cal) -> None:
        """Tests 5 and 6, on a calendar of their own where one can be made.

        A server failing sync-token.deleted-rdate refuses every token older than
        the delete of an RDATE-only event, never-issued ones included - and the
        RDATE probe leaves such a tombstone on the checker's calendar.  On a
        fresh calendar test 5 runs before test 6 puts one there.  Where there is
        none (no second calendar, or none that can be deleted, so an earlier
        run's is reused), test 5 is only graded where the server is expected to
        handle such deletes; otherwise 'unknown', the same every run.
        """
        try:
            own, why = self.second_calendar(self.OWN_CALENDAR), None
        except (DAVError, AuthorizationError) as e:
            own, why = None, no_second_calendar(e)
        fresh = own is not None and self.checker.features_checked.is_supported("delete-calendar", str) != "unsupported"
        try:
            if fresh or self.expected_features.is_supported("sync-token.deleted-rdate", str) == "full":
                self._check_invalid_token(own if fresh else cal)
            else:
                self.set_feature(
                    "sync-token.invalid-token",
                    {
                        "support": "unknown",
                        "behaviour": "no fresh calendar, and a deleted RDATE-only event may break every older token",
                    },
                )
            if own is None:
                self.set_feature("sync-token.deleted-rdate", {"support": "unknown", "behaviour": why})
            else:
                self._check_deleted_rdate(own)
        finally:
            if fresh:
                with contextlib.suppress(Exception):
                    own.delete()

    def _check_deleted_rdate(self, cal) -> None:
        """Test 6: does a token survive the delete of an event with RDATE and no RRULE?

        OX App Suite stores such an event as a series without a rule, and once it
        is deleted answers every older token with a bare 400.
        """
        base = self.checker.fixture_base_year
        ical = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//caldav-server-tester//EN\r\n"
            "BEGIN:VEVENT\r\nUID:csc_sync_deleted_rdate\r\nDTSTAMP:20200101T000000Z\r\n"
            f"DTSTART:{base}0301T120000Z\r\nDURATION:PT1H\r\n"
            f"RDATE:{base}0308T120000Z,{base}0315T120000Z\r\n"
            "SUMMARY:sync-token.deleted-rdate probe\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
        )
        try:
            event = cal.save_object(Event, ical=ical)
            token = cal.get_objects(disable_fallback=True).sync_token
        except (DAVError, AuthorizationError, ReportError) as e:
            self.set_feature(
                "sync-token.deleted-rdate",
                {"support": "unknown", "behaviour": f"could not set up the probe: {type(e).__name__}"},
            )
            return
        if self.checker.features_checked.is_supported("sync-token", dict).get("behaviour") == "time-based":
            time.sleep(1)
        try:
            event.delete()
        except (DAVError, AuthorizationError) as e:
            self.set_feature(
                "sync-token.deleted-rdate",
                {"support": "unknown", "behaviour": f"could not delete the probe event: {type(e).__name__}"},
            )
            return
        grade, what = self._token_answer(cal, token)
        if grade == "broken":
            self.set_feature("sync-token.deleted-rdate", True)
        else:
            ## a refusal naming valid-sync-token still tells the client to start over
            support = "quirk" if grade in ("full", "quirk") else "ungraceful"
            self.set_feature(
                "sync-token.deleted-rdate",
                {"support": support, "behaviour": f"a token older than the delete gets {what}"},
            )

    def _check_invalid_token(self, cal) -> None:
        """Probe how the server refuses a sync token it never issued.

        RFC 6578 section 3.2 refuses it with the DAV:valid-sync-token
        precondition, and RFC 4918 section 16 suggests a 403 for a request
        that will always fail.  See _token_answer for how the answer is read: it
        tells a 412 with the precondition from a 500 without it.
        """
        support = "full"
        observed = []
        for token in self.NEVER_ISSUED_TOKENS:
            grade, what = self._token_answer(cal, token)
            if grade == "full":
                continue
            observed.append(f"{token!r}: {what}")
            if is_worse(grade, support):
                support = grade
        if observed:
            self.set_feature("sync-token.invalid-token", {"support": support, "behaviour": "; ".join(observed)})
        else:
            self.set_feature("sync-token.invalid-token", True)

    def _run_check(self) -> None:
        cal = self.checker.calendar
        base = self.checker.fixture_base_year

        ## Test 1: Check if sync tokens are supported at all
        ## Use disable_fallback=True to detect true server support
        try:
            my_objects = cal.get_objects(disable_fallback=True)
            sync_token = my_objects.sync_token

            if not sync_token or sync_token == "":
                self.set_feature("sync-token", False)
                return

            ## Initially assume full support
            sync_support = "full"
            sync_behaviour = None
        except (ReportError, DAVError, AttributeError) as e:
            if isinstance(e, DAVError):
                require_answer(e)
            self.set_feature(
                "sync-token",
                {"support": "ungraceful", "behaviour": f"Server error on sync-collection REPORT: {type(e).__name__}"},
            )
            return

        ## Test 2 & 3: Check for time-based and fragile sync tokens
        ## Use unique UID for sync test since this test deletes the event
        ## (Nextcloud trashbin bug - see https://github.com/nextcloud/server/issues/30096)
        test_uid = f"csc_sync_test_event_{int(time.time() * 1000)}"

        ## Create a new event
        test_event = None
        try:
            test_event = cal.save_object(
                Event,
                summary="Sync token test event",
                uid=test_uid,
                dtstart=datetime(base, 4, 1, 12, 0, 0, tzinfo=utc),
                dtend=datetime(base, 4, 1, 13, 0, 0, tzinfo=utc),
            )

            ## Get objects with new sync token
            my_objects = cal.get_objects(disable_fallback=True)
            sync_token1 = my_objects.sync_token

            ## Immediately check for changes (should be none)
            my_changed_objects = cal.get_objects_by_sync_token(sync_token=sync_token1, disable_fallback=True)
            immediate_count = len(list(my_changed_objects))

            if immediate_count > 0:
                ## Fragile sync tokens return extra content
                sync_support = "fragile"

            ## Test for time-based sync tokens
            ## Modify the event within the same second
            test_event.icalendar_instance.subcomponents[0]["SUMMARY"] = "Modified immediately"
            test_event.save()

            ## Check for changes immediately (time-based tokens need sleep(1))
            my_changed_objects = cal.get_objects_by_sync_token(sync_token=sync_token1, disable_fallback=True)
            changed_count_no_sleep = len(list(my_changed_objects))

            if changed_count_no_sleep == 0:
                ## Might be time-based, wait a second and try again
                time.sleep(1)
                test_event.icalendar_instance.subcomponents[0]["SUMMARY"] = "Modified after sleep"
                test_event.save()
                time.sleep(1)

                my_changed_objects = cal.get_objects_by_sync_token(sync_token=sync_token1, disable_fallback=True)
                changed_count_with_sleep = len(list(my_changed_objects))

                if changed_count_with_sleep >= 1:
                    sync_behaviour = "time-based"
                else:
                    ## Sync tokens might be completely broken
                    sync_support = "broken"

            ## Set the sync-token feature with support and behaviour
            if sync_behaviour:
                self.set_feature("sync-token", {"support": sync_support, "behaviour": sync_behaviour})
            else:
                self.set_feature("sync-token", {"support": sync_support})

            ## Test 4: Check if sync breaks on delete
            sync_token2 = my_changed_objects.sync_token

            ## Sleep if needed
            if sync_behaviour == "time-based":
                time.sleep(1)

            ## Delete the test event
            test_event.delete()
            test_event = None  ## Mark as deleted

            if sync_behaviour == "time-based":
                time.sleep(1)

            try:
                my_changed_objects = cal.get_objects_by_sync_token(sync_token=sync_token2, disable_fallback=True)
                ## RFC 6578 3.2: a removed member comes back as a <response> of its
                ## own with status 404, and the library builds an object for every
                ## <response> in the multistatus - so a server that reports the
                ## deletion yields at least one changed object here.  Not raising is
                ## not the same as reporting it: a server that answers 207 with an
                ## empty multistatus has silently dropped the deletion, and a client
                ## syncing incrementally never learns the object is gone.
                deleted_count = len(list(my_changed_objects))
                if deleted_count:
                    self.set_feature("sync-token.delete", True)
                else:
                    self.set_feature(
                        "sync-token.delete",
                        {
                            "support": "unsupported",
                            "behaviour": "the sync-collection report after a delete listed no changes",
                        },
                    )
            except (ReportError, DAVError) as e:
                ## Some servers (like sabre-based) return "418 I'm a teapot" or other
                ## errors.  The sync does not silently come back wrong, it raises - so
                ## this is "ungraceful", the same grading Test 1 above gives its own
                ## failed REPORT.
                require_answer(e)
                self.set_feature(
                    "sync-token.delete", {"support": "ungraceful", "behaviour": f"sync fails after deletion: {e}"}
                )
        finally:
            ## Ensure cleanup even if an exception occurred
            if test_event is not None:
                try:
                    test_event.delete()
                except Exception:
                    pass

        ## Tests 5 and 6: a token the server never issued, and one older than
        ## the delete of an RDATE-only event.  Last, so a crash in them can't
        ## cost the results above
        self._check_tokens(cal)


class _RawSync:
    """Raw sync-collection REPORTs on the probe calendar, for probes that
    need what the library's parser leaves out: statuses, the 507 marker,
    and a member listed twice.  Set ``cal_url``, ``collection_path`` and
    ``time_based`` before use."""

    ## _entries' stand-in for the collection listed as one of its own members
    COLLECTION = "collection"

    def _setup_sync(self) -> bool:
        """False where sync-collection is not supported well enough to probe."""
        sync = self.checker.features_checked.is_supported("sync-token", return_type=dict)
        if sync.get("support") not in ("full", "fragile"):
            return False
        self.time_based = sync.get("behaviour") == "time-based"
        self.cal_url = self.checker.calendar.url.canonical()
        self.collection_path = unquote(self.cal_url.path).rstrip("/")
        return True

    def _tick(self) -> None:
        """Time-based tokens tell apart only changes a second apart."""
        if self.time_based:
            time.sleep(1)

    def _name(self, url):
        return unquote(url.path).rstrip("/").rsplit("/", 1)[-1]

    def _is_collection(self, url):
        ## The request-URI may come back without its trailing slash, and on
        ## OX by another path; members of a calendar are never collections
        path = unquote(url.path)
        return path.endswith("/") or path.rstrip("/") == self.collection_path

    def _report(self, token, limit):
        """One raw sync-collection REPORT on the calendar.

        Returns the names of the members it names (changed or removed, and
        COLLECTION for the collection itself), whether it carries the section
        3.6 507 marker for the collection, and its token.
        """
        (entries, truncated, new_token) = self._entries(token, limit)
        return ({name for (name, _) in entries}, truncated, new_token)

    def _entries(self, token, limit=None):
        """Like _report, but every entry in the order given, with its status:
        the number of a response-level DAV:status (404 for a removed member),
        or None for an entry with properties (a changed member)."""
        body = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<D:sync-collection xmlns:D="DAV:">'
            f"<D:sync-token>{xml_escape(token)}</D:sync-token>"
            "<D:sync-level>1</D:sync-level>"
            + (f"<D:limit><D:nresults>{limit}</D:nresults></D:limit>" if limit else "")
            + "<D:prop><D:getetag/></D:prop></D:sync-collection>"
        )
        response = self.client.report(str(self.cal_url), body, depth=0)
        if limit and response.status == 507 and "number-of-matches-within-limits" in str(response.raw):
            raise LimitRefused()
        if response.status not in (200, 207) or response.tree is None:
            raise ReportError(f"sync-collection answered {response.status}", status=response.status)
        (entries, truncated) = self._parse_entries(response)
        new_token = response.tree.find(f".//{dav.SyncToken.tag}")
        return (entries, truncated, new_token.text if new_token is not None else None)

    def _parse_entries(self, response, propstat_status=False):
        """The members a multistatus names, each with its response-level
        status (None where it has properties), and whether it carries a 507
        for the collection.  With ``propstat_status``, an entry whose
        propstats all fail takes the first propstat's status instead."""
        entries = []
        truncated = False
        for elem in response.tree.iter(dav.Response.tag):
            href = elem.find(dav.Href.tag)
            if href is None or not href.text:
                continue
            url = self.cal_url.join(href.text)
            is_collection = self._is_collection(url)
            status = elem.find(dav.Status.tag)
            if status is not None and " 507" in (status.text or ""):
                truncated |= is_collection
                continue
            if status is None and propstat_status:
                failed = elem.findall(f"{dav.PropStat.tag}/{dav.Status.tag}")
                if failed and not any(re.search(r" 2\d\d\b", f.text or "") for f in failed):
                    status = failed[0]
            code = re.search(r" (\d{3})", status.text or "") if status is not None else None
            entries.append((self.COLLECTION if is_collection else self._name(url), int(code[1]) if code else None))
        return (entries, truncated)


class LimitRefused(Exception):
    """A sync-collection with DAV:limit failed as RFC 6578 section 3.7 says
    a server that cannot truncate must: DAV:number-of-matches-within-limits."""


class CheckSyncTokenLimit(_RawSync, Check):
    """
    Checks DAV:limit in a sync-collection report (RFC 6578 section 3.7), and
    following the checkpoint token of a truncated reply (section 3.6).

    The CalDAV library never sends DAV:limit, but a server may truncate on its
    own: Stalwart caps every report at its maxResults setting (default 2000),
    the same code path as a client limit.  Its checkpoint of a truncated
    initial sync (empty token) skips the remaining members, while paging from
    an issued token works, so the two are probed separately.  Xandikos cuts
    the reply at the limit without a 507 and hands out its newest token.
    https://github.com/pycalendar/calendaring-sync/pull/19

    A member is lost when it is in neither the pages nor one unlimited report
    from the last page's token.  The raw reply is parsed here, since the
    library's parser only learned the 507 marker after caldav 3.4.  Members
    are told apart by name, and the collection by its trailing slash too:
    OX names the calendar by another path in every href.
    """

    depends_on = {CheckSyncToken}
    INITIAL = "sync-token.limit.initial-sync"
    features_to_be_checked = {"sync-token.limit", INITIAL}
    ## At least NRESULTS, and few enough pages on a big calendar
    NRESULTS = 2
    MAX_PAGES = 20
    UIDS = ("csc_sync_limit_1", "csc_sync_limit_2", "csc_sync_limit_3")
    COLLECTION_NOTE = "lists the collection itself as a member"
    CUT = "the reply is cut at DAV:limit without a 507"
    STUCK = "a 507 without a new token"
    OUT_OF_PAGES = f"still truncated after {MAX_PAGES} pages"
    REFUSED = "refused with 507 number-of-matches-within-limits"

    def _run_check(self) -> None:
        if not self._setup_sync():
            return
        cal = self.checker.calendar
        created = []
        try:
            try:
                token = self._report("", limit=None)[2]
            except (DAVError, ReportError) as e:
                require_answer(e)
                for feature in self.features_to_be_checked:
                    self.set_feature(feature, {"support": "ungraceful", "behaviour": f"sync-collection failed: {e}"})
                return
            self._tick()
            for i, uid in enumerate(self.UIDS):
                created.append(
                    cal.save_object(
                        Event,
                        summary="Sync limit test event",
                        uid=uid,
                        dtstart=datetime(self.checker.fixture_base_year, 4, 2, 10 + i, tzinfo=utc),
                        dtend=datetime(self.checker.fixture_base_year, 4, 2, 11 + i, tzinfo=utc),
                    )
                )
            self._tick()
            changed = {self._name(obj.url) for obj in created}
            self.set_feature("sync-token.limit", self._grade(token, changed, "changes"))
            children = (cal.url.join(url) for (url, _, _) in cal.children())
            live = {self._name(url) for url in children if not self._is_collection(url)}
            self.set_feature(self.INITIAL, self._grade("", live, "members"))
        finally:
            for obj in created:
                try:
                    obj.delete()
                except Exception:
                    pass

    def _grade(self, token, expected, what):
        limit = max(self.NRESULTS, math.ceil(len(expected) / (self.MAX_PAGES // 2)))
        try:
            (seen, truncated, notes) = self._follow(token, limit)
        except LimitRefused:
            return {"support": "unsupported", "behaviour": self.REFUSED}
        except (DAVError, ReportError) as e:
            require_answer(e)
            return {"support": "ungraceful", "behaviour": f"sync-collection with DAV:limit failed: {e}"}
        missing = expected - seen
        if missing:
            how = (
                "the checkpoint token skips them"
                if truncated
                else f"the reply is cut at {limit} without a 507, and the token skips them"
            )
            notes = [note for note in notes if note != self.CUT]
            notes.insert(0, f"{len(missing)} of {len(expected)} {what} are never reported: {how}")
            return {"support": "broken", "behaviour": "; ".join(notes)}
        if not truncated and self.CUT not in notes:
            notes.insert(0, "DAV:limit is ignored")
            return {"support": "unsupported", "behaviour": "; ".join(notes)}
        ## Nothing lost, but caldav stops paging early here and reports an
        ## incomplete result; the next sync brings the rest.
        if any(note in notes for note in (self.CUT, self.STUCK, self.OUT_OF_PAGES)):
            return {"support": "fragile", "behaviour": "; ".join(notes)}
        return {"support": "full", "behaviour": "; ".join(notes)} if notes else "full"

    def _follow(self, token, limit):
        """Page a report limited to ``limit`` from ``token`` by its
        checkpoints, then make one unlimited report from the last token.

        Returns the URLs reported, whether any page was truncated, and notes
        on what the server did beside the RFC.
        """
        seen = set()
        truncated_any = False
        notes = []
        for page in range(self.MAX_PAGES):
            (members, truncated, new_token) = self._report(token, limit=limit)
            if self.COLLECTION in members and self.COLLECTION_NOTE not in notes:
                notes.append(self.COLLECTION_NOTE)
            members.discard(self.COLLECTION)
            if page == 0 and not truncated and len(members) == limit:
                notes.append(self.CUT)
            seen |= members
            truncated_any |= truncated
            if truncated and (not new_token or new_token == token):
                notes.append(self.STUCK)
            if not truncated or not new_token or new_token == token:
                token = new_token or token
                break
            token = new_token
        else:
            notes.append(self.OUT_OF_PAGES)
        ## The unlimited report is paged too: a server may cap every reply
        for _page in range(self.MAX_PAGES):
            (members, truncated, new_token) = self._report(token, limit=None)
            seen |= members - {self.COLLECTION}
            if not truncated or not new_token or new_token == token:
                break
            token = new_token
        return (seen, truncated_any, notes)


class CheckSyncMembers(_RawPut, _RawSync, Check):
    """
    Checks which members a sync-collection report lists.

    RFC 6578 section 3.4: an initial sync (empty token) lists the current
    members and MUST NOT list removed ones; Radicale lists deleted members
    with a 404, Stalwart also lists the collection itself.  Section 3.5.2: a
    member created and deleted between two reports MUST be reported as
    removed; Xandikos leaves it out, so a client never learns what became of
    its own create, and so does Stalwart unless a member it had at the token
    changed in the same interval.  Sections 3.5.1 and 3.2: a member deleted
    and re-created at one href is reported once, as changed; Stalwart reports
    it as removed and then changed.
    https://github.com/PyCalendar/calendaring-sync/blob/c40782bc7afe7b350fe63bf27ef13374c280ea8b/docs/reference/server-compatibility.rst
    """

    depends_on = {CheckSyncToken}
    LABEL = "sync-members"
    INITIAL = "sync-token.initial-sync"
    TRANSIENT = "sync-token.delete.created-and-deleted"
    RECREATED = "sync-token.recreated"
    features_to_be_checked = {INITIAL, TRANSIENT, RECREATED}
    KEEP = "csc_sync_members_keep"
    GONE = "csc_sync_members_gone"
    SHORT_LIVED = "csc_sync_members_transient"
    AGAIN = "csc_sync_members_recreated"

    def _run_check(self) -> None:
        self._graded_here = set()
        if not self._setup_sync():
            return
        names = (self.KEEP, self.GONE, self.SHORT_LIVED, self.AGAIN)
        for name in names:
            self._delete(self._url(name))
        try:
            self._probe()
        except (DAVError, ReportError) as e:
            ## A report failing later leaves the verdicts the earlier ones gave
            require_answer(e)
            for feature in self.features_to_be_checked - self._graded_here:
                self.set_feature(feature, {"support": "ungraceful", "behaviour": f"sync-collection failed: {e}"})
        finally:
            for name in names:
                self._delete(self._url(name))

    def set_feature(self, feature, value=True):
        self._graded_here.add(feature)
        super().set_feature(feature, value)

    def _store(self, name, summary=None) -> bool:
        return self._ok(self._put(self._url(name), self._ical(name, summary=summary)))

    def _probe(self) -> None:
        if not all(self._store(name) for name in (self.KEEP, self.AGAIN, self.GONE)):
            for feature in self.features_to_be_checked:
                self.set_feature(feature, self._graded("unknown", "cannot test, the probe objects could not be stored"))
            return
        self._tick()
        self._delete(self._url(self.GONE))
        self._tick()
        (entries, _, token) = self._entries("")
        self.set_feature(self.INITIAL, self._grade_initial(entries))
        self._tick()
        short_lived = self._store(self.SHORT_LIVED)
        self._tick()
        self._delete(self._url(self.SHORT_LIVED))
        self._tick()
        ## An interval of its own: Stalwart reports the short-lived member
        ## only where a member it already had changed in the same interval
        (entries, _, token) = self._entries(token)
        if short_lived:
            self.set_feature(self.TRANSIENT, self._grade_transient(self._statuses(entries, self.SHORT_LIVED)))
        else:
            self.set_feature(self.TRANSIENT, self._graded("unknown", "cannot test, the object could not be stored"))
        self._tick()
        self._delete(self._url(self.AGAIN))
        self._tick()
        ## Nextcloud's trashbin keeps a deleted object's UID and refuses it
        recreated = self._store(self.AGAIN, summary=f"{self.LABEL} probe again")
        self._tick()
        (entries, _, _) = self._entries(token)
        if recreated:
            self.set_feature(self.RECREATED, self._grade_recreated(self._statuses(entries, self.AGAIN)))
        else:
            self.set_feature(
                self.RECREATED, self._graded("unknown", "cannot test, a deleted object could not be re-created")
            )

    @staticmethod
    def _statuses(entries, name):
        """The statuses a report lists the member ``name`` with, in order."""
        return [status for href, status in entries if href == f"{name}.ics"]

    def _grade_initial(self, entries):
        notes = []
        names = {name for name, _ in entries}
        if any(status == 404 for name, status in entries if name != self.COLLECTION):
            notes.append("lists deleted members with a 404")
        elif f"{self.GONE}.ics" in names:
            notes.append("lists a deleted member")
        if self.COLLECTION in names:
            notes.append("lists the collection itself")
        missing = [name for name in (self.KEEP, self.AGAIN) if f"{name}.ics" not in names]
        if missing:
            return self._graded("broken", f"{len(missing)} current member(s) not listed", *notes)
        return self._graded("quirk", *notes) if notes else "full"

    def _grade_transient(self, statuses):
        if not statuses:
            return self._graded("unsupported", "a member created and deleted between two reports is not reported")
        if statuses[-1] != 404:
            return self._graded("broken", "a member created and deleted between two reports is reported as changed")
        return "full"

    def _grade_recreated(self, statuses):
        if not statuses:
            return self._graded("unsupported", "a member deleted and re-created is not reported")
        changed = [status for status in statuses if status != 404]
        if not changed:
            return self._graded("broken", "a member deleted and re-created is reported as removed only")
        if statuses == [404, *changed] and len(changed) == 1:
            return self._graded("quirk", "reported twice: as removed, then as changed")
        if len(statuses) > 1:
            return self._graded("quirk", f"reported {len(statuses)} times")
        return "full"


class CheckMultiget(_RawPut, _RawSync, Check):
    """
    Checks calendar-multiget for a missing href, and limits on how many
    members a multiget, a Depth: 1 PROPFIND or a calendar-query answers.

    RFC 4791 section 7.9 gives every requested href an entry, a 404 for a
    missing one; Baikal leaves it out.  Stalwart answers at most its
    WebDav.maxResults (2000 by default) members with a 507 for the collection,
    even to a multiget that asked for fewer than it holds, and to a
    calendar-query matching more.  None of the requests has a
    client-side limit to provoke that with, so the probe has to store more
    objects than the server's limit: CALDAV_SERVER_TESTER_LIMIT_OBJECTS says
    how many, and without it the limits are not probed.

    It also checks that a multiget answers a deleted object as missing (Zimbra
    does not), and that it finds an object named by a ``%40`` href: Robur
    serves the object at that URL, but a multiget naming it answers 404
    (url.encode-at.encoded.href).
    """

    depends_on = {PrepareCalendar}
    LABEL = "multiget"
    MISSING_HREF = "multiget.missing-href"
    DELETED = "multiget.deleted"
    LIMIT = "multiget.limit"
    PROPFIND_LIMIT = "propfind.limit"
    SEARCH_LIMIT = "search.limit"
    ENCODED_HREF = "url.encode-at.encoded.href"
    features_to_be_checked = {MISSING_HREF, DELETED, LIMIT, PROPFIND_LIMIT, SEARCH_LIMIT, ENCODED_HREF}
    ENV = "CALDAV_SERVER_TESTER_LIMIT_OBJECTS"
    PRESENT = "csc_multiget_present"
    ABSENT = "csc_multiget_missing"
    GONE = "csc_multiget_deleted"
    AT = "csc_multiget_at@example.invalid"
    PROPFIND = (
        '<?xml version="1.0" encoding="utf-8"?><D:propfind xmlns:D="DAV:"><D:prop><D:getetag/></D:prop></D:propfind>'
    )

    def _run_check(self) -> None:
        self.cal_url = self.checker.calendar.url.canonical()
        self.collection_path = unquote(self.cal_url.path).rstrip("/")
        present = self._url(self.PRESENT)
        self._delete(self._url(self.ABSENT))
        try:
            if self._ok(self._put(present, self._ical(self.PRESENT))):
                self.missing = self._grade_missing()
                self.set_feature(self.MISSING_HREF, self.missing)
            else:
                self.set_feature(self.MISSING_HREF, None)
        finally:
            self._delete(present)
        self.set_feature(self.DELETED, self._grade_deleted())
        self.set_feature(self.ENCODED_HREF, self._grade_encoded_href())
        count = self._object_count()
        if not count:
            for feature in (self.LIMIT, self.PROPFIND_LIMIT, self.SEARCH_LIMIT):
                self.set_feature(
                    feature, {"support": "unknown", "behaviour": f"not probed: set {self.ENV} to a number of objects"}
                )
            return
        self._probe_limits(count)

    def _object_count(self) -> int:
        try:
            return max(0, int(os.environ.get(self.ENV, "0")))
        except ValueError:
            return 0

    def _multiget(self, names):
        return self._multiget_paths(urlsplit(self._url(name)).path for name in names)

    def _multiget_paths(self, paths):
        hrefs = "".join(f"<D:href>{xml_escape(path)}</D:href>" for path in paths)
        body = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<C:calendar-multiget xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav">'
            f"<D:prop><D:getetag/></D:prop>{hrefs}</C:calendar-multiget>"
        )
        response = self.client.report(str(self.cal_url), body, depth=1)
        if response.status not in (200, 207) or response.tree is None:
            raise ReportError(f"calendar-multiget answered {response.status}", status=response.status)
        return self._parse_entries(response, propstat_status=True)

    def _grade_missing(self):
        try:
            (entries, _) = self._multiget((self.PRESENT, self.ABSENT))
        except (DAVError, ReportError) as e:
            require_answer(e)
            return self._graded("ungraceful", f"a multiget naming a missing object failed: {e}")
        statuses = [status for name, status in entries if name == f"{self.ABSENT}.ics"]
        if not statuses:
            return self._graded("unsupported", "a missing href is left out of the multistatus")
        if statuses[0] is None or 200 <= statuses[0] < 300:
            answer = "properties" if statuses[0] is None else statuses[0]
            return self._graded("broken", f"a missing href is answered with {answer}, as if it existed")
        if statuses[0] != 404:
            return self._graded("full", f"a missing href is answered with {statuses[0]}")
        return "full"

    def _grade_deleted(self):
        """Zimbra answers a GET of a deleted object with 404 and a multiget of it with the old data"""
        missing = getattr(self, "missing", None)
        if isinstance(missing, dict) and missing.get("support") == "broken":
            return self._graded("unknown", "cannot test, a missing href is answered as if it existed too")
        gone = self._url(self.GONE)
        try:
            if not self._ok(self._put(gone, self._ical(self.GONE))):
                return None
            if not self._ok(self._answer(self.client.delete, gone)):
                return self._graded("unknown", "cannot test, the object could not be deleted")
            if self._status(self._answer(self.client.request, gone)) != 404:
                return self._graded("unknown", "cannot test, a GET of the deleted object did not answer 404")
            (entries, _) = self._multiget((self.GONE,))
        except (DAVError, ReportError) as e:
            return self._graded("unknown", f"cannot test, the multiget failed: {e}")
        finally:
            self._delete(gone)
        if any(name == f"{self.GONE}.ics" and status is None for name, status in entries):
            return self._graded("broken", "a deleted object is still returned by a multiget, while a GET answers 404")
        return "full"

    def _grade_encoded_href(self):
        """Robur decodes a %40 in the request path, but not in a multiget href"""
        missing = getattr(self, "missing", None)
        if isinstance(missing, dict) and missing.get("support") == "broken":
            return self._graded("unknown", "cannot test, a missing href is answered as if it existed too")
        parts = urlsplit(self._url(self.AT))
        ## Every @ of the path is spelled each way, the collection's too: that
        ## is what caldav's at_spelling_for_report_href does with the verdict
        encoded = parts.path.replace("@", "%40")
        url = urlunsplit(parts._replace(path=encoded))
        try:
            if not self._ok(self._put(url, self._ical(self.AT))):
                return self._graded("unknown", "cannot test, the object could not be stored at its %40 URL")
            if self._get(url) is None:
                return self._graded("unknown", "cannot test, a GET of the %40 URL failed")
            found_encoded = self._multiget_finds(encoded)
            found_literal = self._multiget_finds(encoded.replace("%40", "@"))
        finally:
            self._delete(url)
        if found_encoded is True:
            return "full"
        if found_literal is not True:
            return self._graded("unknown", "cannot test, a multiget found the object under neither spelling")
        if found_encoded is None:
            return self._graded("ungraceful", "a multiget naming a %40 href failed; the literal @ finds the object")
        return self._graded(
            "unsupported", "a %40 in a multiget href is not decoded: only the literal @ finds the object"
        )

    def _multiget_finds(self, path):
        """Whether a multiget naming ``path`` returns the @ object; None where it failed"""
        try:
            (entries, _) = self._multiget_paths((path,))
        except (DAVError, ReportError):
            return None
        return any(n == f"{self.AT}.ics" and status is None for n, status in entries)

    def _probe_limits(self, count) -> None:
        names = [f"csc_limit_{i:05d}" for i in range(count)]
        try:
            stored = sum(self._ok(self._put(self._url(name), self._ical(name))) for name in names)
            if stored < count:
                for feature in (self.LIMIT, self.PROPFIND_LIMIT, self.SEARCH_LIMIT):
                    self.set_feature(
                        feature, self._graded("unknown", f"cannot test, only {stored} of {count} objects were stored")
                    )
                return
            mine = {f"{name}.ics" for name in names}
            requests = (
                (self.LIMIT, lambda: self._multiget(names)),
                (self.PROPFIND_LIMIT, self._propfind),
                (self.SEARCH_LIMIT, self._calendar_query),
            )
            for feature, request in requests:
                try:
                    (entries, truncated) = request()
                except (DAVError, ReportError) as e:
                    ## A server refusing the whole listing; Stalwart lists up
                    ## to its limit and adds a 507 for the collection instead
                    require_answer(e)
                    if re.search(r"answered 507\b", str(e)) or dav_error_status(e) == 507:
                        verdict = self._graded("unsupported", f"the whole answer was a 507, with {count} objects")
                    else:
                        verdict = self._graded("ungraceful", f"failed with {count} objects: {e}")
                    self.set_feature(feature, verdict)
                    continue
                seen = len({name for name, status in entries if name in mine and status is None})
                ## A cap counts the calendar's other members too
                listed = len({name for name, status in entries if name != self.COLLECTION and status is None})
                self.set_feature(feature, self._grade_limit(seen, count, truncated, listed))
        finally:
            for name in names:
                self._delete(self._url(name))

    def _calendar_query(self):
        """Every event in the calendar, raw for the same reason as the multiget"""
        body = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<C:calendar-query xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav">'
            "<D:prop><D:getetag/></D:prop>"
            '<C:filter><C:comp-filter name="VCALENDAR"><C:comp-filter name="VEVENT"/></C:comp-filter></C:filter>'
            "</C:calendar-query>"
        )
        response = self.client.report(str(self.cal_url), body, depth=1)
        if response.status not in (200, 207) or response.tree is None:
            raise ReportError(f"calendar-query answered {response.status}", status=response.status)
        return self._parse_entries(response, propstat_status=True)

    def _propfind(self):
        ## Raw, as for the multiget: caldav's propfind() parses at once and
        ## raises on the collection's 507, hiding the members listed before it
        response = self.client.request(str(self.cal_url), "PROPFIND", self.PROPFIND, {"Depth": "1"})
        if response.status not in (200, 207) or response.tree is None:
            raise ReportError(f"PROPFIND answered {response.status}", status=response.status)
        return self._parse_entries(response)

    def _grade_limit(self, seen, count, truncated, listed):
        if seen >= count:
            return self._graded("full", f"no limit up to {count} objects")
        if truncated:
            return self._graded("unsupported", f"stops at {listed} members, with a 507")
        return self._graded("broken", f"lists {seen} of {count} objects, without a 507")


class CheckFreeBusyQuery(Check):
    """
    Checks support for RFC4791 free/busy-query REPORT

    Tests if the server supports free/busy queries as specified in RFC4791 section 7.10.
    The free/busy query allows clients to retrieve free/busy information for a time range.
    """

    depends_on = {PrepareCalendar}
    features_to_be_checked = {
        "freebusy-query",
    }

    def _run_check(self) -> None:
        cal = self.checker.calendar
        base = self.checker.fixture_base_year

        try:
            ## Try to perform a simple freebusy query
            ## Use the fixture month (next year, Jan) which overlaps the fixtures
            ## and stays inside sliding-window servers' search windows
            start = datetime(base, 1, 1, 0, 0, 0, tzinfo=utc)
            end = datetime(base, 1, 31, 23, 59, 59, tzinfo=utc)

            freebusy = cal.freebusy_request(start, end)

            ## If we got here without exception, the feature is supported
            ## Verify we got a valid freebusy object
            if freebusy and hasattr(freebusy, "vobject_instance"):
                self.set_feature("freebusy-query", True)
            else:
                self.set_feature(
                    "freebusy-query",
                    {"support": "unsupported", "behaviour": "freebusy query returned invalid or empty response"},
                )
        except (ReportError, DAVError, NotFoundError) as e:
            ## Server doesn't support freebusy queries
            ## Common responses: 500 Internal Server Error, 501 Not Implemented
            require_answer(e)
            self.set_feature("freebusy-query", {"support": "ungraceful", "behaviour": f"freebusy query failed: {e}"})
        except Exception as e:
            ## Unexpected error, or a lost connection
            require_answer(e)
            self.set_feature(
                "freebusy-query",
                {"support": "broken", "behaviour": f"unexpected error during freebusy query: {e}"},
            )


class _ScheduleCalendarTransp(BaseElement):
    tag = ns("C", "schedule-calendar-transp")


class _Opaque(BaseElement):
    tag = ns("C", "opaque")


class _Transparent(BaseElement):
    tag = ns("C", "transparent")


class CheckScheduleCalendarTransp(Check):
    """
    Checks the schedule-calendar-transp property of RFC 6638 section 9.1.

    Two things are found out in a new calendar.  What it has to begin with is
    an observation, not a feature: the RFC has a calendar without the property
    counted as opaque, but leaves it to the server what a new calendar gets,
    and Bedework 3 makes them transparent.  Then whether the property can be
    set to transparent and to opaque, is read back as set, and is respected:
    the events of a transparent calendar are no busy time in a free-busy-query
    (RFC 4791 section 7.10), those of an opaque one are.  The calendar is left
    opaque, the value set last.  The property is meant for the busy time of
    RFC 6638, so a REPORT ignoring it is only unsupported; the outbox is
    CheckScheduleCalendarTranspScheduling.
    """

    depends_on = {PrepareCalendar, CheckFreeBusyQuery, CheckMakeDeleteCalendar}
    OBSERVATION = "create-calendar.default-opaque"
    FEATURE = "freebusy-query.schedule-calendar-transp"
    features_to_be_checked = {OBSERVATION, FEATURE}
    CALENDAR_ID = "csc_schedule_calendar_transp"
    UID = "csc_schedule_calendar_transp_event"
    VALUES = (("transparent", _Transparent, False), ("opaque", _Opaque, True))
    ## A problem with each value, the worst decides
    REFUSED, NOT_KEPT, WRONG = "ungraceful", "unsupported", "broken"
    ## The property is meant for the busy time of RFC 6638, which a
    ## free-busy-query REPORT of RFC 4791 need not follow
    NOT_RESPECTED = "unsupported"
    ## Whether the busy time asked for is that of a whole user rather than of
    ## the calendar alone: other calendars may then be busy too, and this one
    ## may not count at all
    WHOLE_USER = False

    def _run_check(self) -> None:
        ## Without a free-busy-query REPORT, only the observation is made
        report = self.feature_check_result("freebusy-query")
        if not self.takes_effect("create-calendar"):
            if report:
                self.set_feature(self.FEATURE, self._unknown("a new calendar cannot be created"))
            return
        try:
            cal = self.second_calendar(self.CALENDAR_ID)
        except (DAVError, AuthorizationError) as exc:
            require_answer(exc)
            if report:
                self.set_feature(self.FEATURE, self._unknown("a new calendar cannot be created"))
            return
        try:
            ## Where calendars can't be deleted, second_calendar() hands back
            ## the one an earlier run left, with whatever that run set
            if self.checker.features_checked.is_supported("delete-calendar", str) != "unsupported":
                value = self._read(cal)
                if value is not None:
                    self.set_feature(self.OBSERVATION, value != "transparent")
            if report:
                self.set_feature(self.FEATURE, self._probe(cal))
        finally:
            with contextlib.suppress(Exception):
                cal.delete()

    @staticmethod
    def _unknown(why):
        return {"support": "unknown", "behaviour": f"cannot test, {why}"}

    @staticmethod
    def _refusal(exc):
        """The status a PROPPATCH is refused with: the one of the propstat,
        where a 207 carries it, as Xandikos' 403 does"""
        inner = re.search(r"<(?:\w+:)?status>HTTP/[\d.]+ (\d{3})", str(exc))
        return int(inner.group(1)) if inner else refusal_status(exc)

    @staticmethod
    def _read(cal):
        """'opaque', 'transparent', '' where the property is missing, None
        where it can't be read"""
        try:
            answer = cal.get_properties([_ScheduleCalendarTransp()], parse_props=False).get(_ScheduleCalendarTransp.tag)
        except (DAVError, AuthorizationError) as exc:
            require_answer(exc)
            return None
        tags = [child.tag for child in answer] if answer is not None else []
        for value, element, _ in CheckScheduleCalendarTransp.VALUES:
            if element.tag in tags:
                return value
        return ""

    def _probe(self, cal):
        ## Only PrepareCalendar sets fixture_base_year
        year = getattr(self.checker, "fixture_base_year", None) or _base_year()
        start = datetime(year, 1, 15, 9, tzinfo=utc)
        if self.WHOLE_USER:
            try:
                if self._busy(cal, start, start + timedelta(hours=3)):
                    return self._unknown("the user is already busy at the time of the probe's event")
            except DAVError as exc:
                require_answer(exc)
                return self._unknown(f"the free-busy request fails: {exc}")
            except ValueError as exc:
                return self._unknown(f"the answer to the free-busy request cannot be read: {exc}")
        try:
            cal.add_event(
                "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//caldav-server-tester//transp probe//EN\r\n"
                f"BEGIN:VEVENT\r\nUID:{self.UID}\r\nDTSTAMP:{year}0101T000000Z\r\nSUMMARY:{self.UID}\r\n"
                f"TRANSP:OPAQUE\r\nDTSTART:{year}0115T100000Z\r\nDTEND:{year}0115T110000Z\r\n"
                "END:VEVENT\r\nEND:VCALENDAR\r\n"
            )
        except (DAVError, AuthorizationError) as exc:
            require_answer(exc)
            return self._unknown("an event cannot be stored")
        problems, answers = [], []
        for value, element, busy in self.VALUES:
            before = self._read(cal)
            try:
                cal.set_properties([_ScheduleCalendarTransp() + element()])
            except (DAVError, AuthorizationError) as exc:
                require_answer(exc)
                problem, note = self.REFUSED, f"setting {value} is refused with {self._refusal(exc)}"
            else:
                time.sleep(getattr(CalDAVSearcher, "_csc_search_delay", 0) or 0)
                try:
                    is_busy = bool(self._busy(cal, start, start + timedelta(hours=3)))
                except DAVError as exc:
                    require_answer(exc)
                    return self._unknown(f"the free-busy-query fails: {exc}")
                except ValueError as exc:
                    return self._unknown(f"the answer to the free-busy-query cannot be read: {exc}")
                answers.append(is_busy)
                after = self._read(cal)
                ## A calendar without the property is opaque (RFC 6638 section 9.1)
                if after and after not in (value, before or "opaque"):
                    ## Bedework 3 makes a transparent calendar opaque
                    problem, note = self.WRONG, f"setting {value} makes the calendar {after}"
                elif after is None:
                    problem, note = self.NOT_KEPT, f"{value} cannot be read back"
                elif after != value:
                    problem, note = self.NOT_KEPT, f"{value} is not kept"
                elif is_busy != busy:
                    if self.WHOLE_USER and not any(answers) and value == self.VALUES[-1][0]:
                        ## busy under neither value: what the PROPPATCH and the
                        ## read back found still holds, the busy time says nothing
                        if not problems:
                            return self._unknown(
                                "the event is never busy, so the calendar may not count towards the busy time at all"
                            )
                        continue
                    problem, note = self.NOT_RESPECTED, f"{value} is kept, but the event is {'not ' * busy}busy"
                else:
                    continue
            problems.append((problem, note))
        support = "full"
        for problem, _ in problems:
            if is_worse(problem, support):
                support = problem
        if support == "full":
            return "full"
        return {"support": support, "behaviour": "; ".join(note for _, note in problems)}

    def _busy(self, cal, start, end):
        return _free_busy_query(cal, start, end)


def _with_zone(moment, tzid):
    """icalendar 7 leaves the TZID of a FREEBUSY period to the reader"""
    if not isinstance(moment, datetime) or moment.tzinfo or not tzid:
        return moment
    try:
        return moment.replace(tzinfo=ZoneInfo(str(tzid)))
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return moment


def busy_periods(raw):
    """(start, end) of the periods with busy time in the answer to a
    free-busy-query, in UTC; those that can't be placed are left out."""
    periods = []
    for component in icalendar.Calendar.from_ical(raw).walk("VFREEBUSY"):
        ## Radicale 3.2.3 to 3.8.1 sends one VFREEBUSY per busy time
        if "FBTYPE" in component:
            periods.append((component.decoded("DTSTART"), component.decoded("DTEND")))
        value = component.get("FREEBUSY", [])
        for period in value if isinstance(value, list) else [value]:
            if period.params.get("FBTYPE", "BUSY") != "FREE":
                start, end = (_with_zone(moment, period.params.get("TZID")) for moment in (period.start, period.end))
                periods.append((start, end))
    return [
        (start.astimezone(utc), end.astimezone(utc))
        for start, end in periods
        if isinstance(start, datetime) and start.tzinfo and isinstance(end, datetime) and end.tzinfo
    ]


def _free_busy_query(cal, start, end):
    """The busy periods a free-busy-query for start to end reports; ValueError
    where the answer can't be read."""
    answer = cal._query(cdav.FreeBusyQuery() + [cdav.TimeRange(start, end)], 1, "report")
    try:
        return busy_periods(answer.raw)
    except Exception as exc:
        raise ValueError(repr(exc)) from exc


class CheckFreeBusyFloating(Check):
    """
    Checks where a free-busy-query (RFC 4791 section 7.10) places all-day
    events and events at a floating time.

    Section 7.3 requires the calendar-timezone property of the calendar for
    both where it is set; the probe sets it to Pacific/Marquesas in a new
    calendar, which no server is likely to use where it ignores the property.
    Two things are told apart: whether the busy time is placed in that time
    zone, and whether the server also looks for the event in it.  sabre/dav
    (Nextcloud, Baikal, Davis) and DAViCal do the first and not the second,
    so a range the event overlaps in that time zone only comes back empty: a
    'quirk', as asking for a day more on each side finds it.  Where it is
    placed as if in UTC, nothing helps.
    """

    depends_on = {PrepareCalendar, CheckFreeBusyQuery, CheckMakeDeleteCalendar}
    FEATURE = "freebusy-query.floating"
    features_to_be_checked = {FEATURE}
    CALENDAR_ID = "csc_freebusy_floating"
    ZONE = "Pacific/Marquesas"
    VTIMEZONE = (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//caldav-server-tester//free-busy probe//EN\r\n"
        f"BEGIN:VTIMEZONE\r\nTZID:{ZONE}\r\nBEGIN:STANDARD\r\nDTSTART:19700101T000000\r\n"
        "TZOFFSETFROM:-0930\r\nTZOFFSETTO:-0930\r\nEND:STANDARD\r\nEND:VTIMEZONE\r\n"
        "END:VCALENDAR\r\n"
    )

    ## What is stored on a day in January: what it is, its UID, its day, its
    ## DTSTART and DTEND, the hours from and to which it lasts, and the half
    ## hours asked for, which are its first and its last.  All hours are after
    ## the start of the day.
    EVENTS = (
        (
            "an all-day event",
            "csc_freebusy_allday",
            20,
            "DTSTART;VALUE=DATE:{0}0120\r\nDTEND;VALUE=DATE:{0}0121\r\n",
            (0, 24),
            (0, 23.5),
        ),
        (
            "an event at a floating time",
            "csc_freebusy_floating_event",
            25,
            "DTSTART:{0}0125T200000\r\nDTEND:{0}0125T210000\r\n",
            (20, 21),
            (20, 20.5),
        ),
    )
    ## Pacific/Marquesas is nine and a half hours behind UTC
    OFFSET = 9.5
    PLACED, SELECTED_ELSEWHERE, IN_UTC = "placed", "left out", "placed in UTC"
    ELSEWHERE, NOT_REPORTED = "placed in another time zone", "not reported at a time that can be placed"

    def _run_check(self) -> None:
        if not self.feature_check_result("freebusy-query"):
            return
        try:
            cal = self.second_calendar(self.CALENDAR_ID) if self.takes_effect("create-calendar") else None
        except (DAVError, AuthorizationError):
            cal = None
        if cal is None:
            self.set_feature(self.FEATURE, self._unknown("a new calendar cannot be created"))
            return
        try:
            self.set_feature(self.FEATURE, self._probe(cal))
        finally:
            with contextlib.suppress(Exception):
                cal.delete()

    @staticmethod
    def _unknown(why):
        return {"support": "unknown", "behaviour": f"cannot test, {why}"}

    def _ical(self, uid, times):
        year = self.checker.fixture_base_year
        return (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//caldav-server-tester//free-busy probe//EN\r\n"
            f"BEGIN:VEVENT\r\nUID:{uid}\r\nDTSTAMP:{year}0101T000000Z\r\nSUMMARY:{uid}\r\nTRANSP:OPAQUE\r\n"
            f"{times.format(year)}END:VEVENT\r\nEND:VCALENDAR\r\n"
        )

    def _probe(self, cal):
        try:
            cal.set_properties([cdav.CalendarTimeZone(self.VTIMEZONE)])
        except (DAVError, AuthorizationError) as exc:
            require_answer(exc)
            return self._unknown("calendar-timezone cannot be set")
        zone = cal.get_properties([cdav.CalendarTimeZone()]).get(cdav.CalendarTimeZone.tag)
        if self.ZONE not in str(zone):
            return self._unknown("calendar-timezone is not kept")
        ## Bedework 3 creates calendars transparent: create-calendar.default-opaque
        with contextlib.suppress(DAVError, AuthorizationError):
            cal.set_properties([_ScheduleCalendarTransp() + _Opaque()])
        try:
            for _, uid, _, times, *_ in self.EVENTS:
                cal.add_event(self._ical(uid, times))
        except (DAVError, AuthorizationError) as exc:
            require_answer(exc)
            return self._unknown("an event cannot be stored")
        time.sleep(getattr(CalDAVSearcher, "_csc_search_delay", 0) or 0)
        try:
            kinds = {what: self._kind(cal, day, *hours) for what, _, day, _, *hours in self.EVENTS}
        except DAVError as exc:
            require_answer(exc)
            return self._unknown(f"the free-busy-query fails: {exc}")
        except ValueError as exc:
            return self._unknown(f"the answer to the free-busy-query cannot be read: {exc}")
        return self._grade(kinds)

    def _kind(self, cal, day, lasts, asked):
        start = datetime(self.checker.fixture_base_year, 1, day, tzinfo=utc)

        def at(hours):
            return start + timedelta(hours=hours)

        def placed(periods, offset):
            return any(begin == at(lasts[0] + offset) for begin, _ in periods)

        ## UTC+14 to UTC-12, with the first and the last hour of the event in both
        periods = self._busy(cal, at(lasts[0] - 14), at(lasts[1] + 12))
        if not periods:
            return self.NOT_REPORTED
        if placed(periods, self.OFFSET):
            ranges = [(at(hour + self.OFFSET), at(hour + 0.5 + self.OFFSET)) for hour in asked]
            return self.PLACED if all(self._busy(cal, *range_) for range_ in ranges) else self.SELECTED_ELSEWHERE
        return self.IN_UTC if placed(periods, 0) else self.ELSEWHERE

    _busy = staticmethod(lambda cal, start, end: _free_busy_query(cal, start, end))

    def _grade(self, kinds):
        if set(kinds.values()) == {self.NOT_REPORTED}:
            return self._unknown("the free-busy-query has none of the events at a time that can be placed")
        wrong = {what: kind for what, kind in kinds.items() if kind != self.PLACED}
        if not wrong:
            return "full"
        notes = "; ".join(
            f"{what} is {kind} of a range overlapping it in the calendar's time zone only"
            if kind == self.SELECTED_ELSEWHERE
            else f"{what} is {kind}"
            for what, kind in wrong.items()
        )
        quirk = set(wrong.values()) == {self.SELECTED_ELSEWHERE}
        return {"support": "quirk" if quirk else "unsupported", "behaviour": notes}


class CheckScheduling(Check):
    """
    Checks support for CalDAV Scheduling (RFC6638).

    Calls client.supports_scheduling() to detect whether the server
    advertises scheduling support.
    """

    features_to_be_checked = {"scheduling"}

    def _run_check(self) -> None:
        self.set_feature("scheduling", self.client.supports_scheduling())


class CheckSchedulingDetails(Check):
    """
    Checks RFC6638 scheduling sub-features: mailbox (inbox/outbox),
    calendar-user-address-set, and whether that address set actually carries
    an address.  Depends on CheckScheduling; when scheduling is ungood the
    sub-features are left unrecorded and inherit its verdict at lookup time -
    'unknown' for an unprobed parent, not 'unsupported'.
    """

    depends_on = {CheckScheduling, CheckGetCurrentUserPrincipal}
    features_to_be_checked = {
        "scheduling.mailbox",
        "scheduling.calendar-user-address-set",
        "scheduling.calendar-user-address-set.populated",
    }

    def _run_check(self) -> None:
        if self.feature_ungood("scheduling"):
            return

        principal = self.checker.principal
        if principal is None:
            self.set_feature("scheduling.mailbox", {"support": "unknown"})
            ## .populated is left unrecorded: it inherits the parent's
            ## 'unknown' at lookup time.
            self.set_feature("scheduling.calendar-user-address-set", {"support": "unknown"})
            return

        ## Check inbox + outbox
        try:
            principal.schedule_inbox()
            principal.schedule_outbox()
            self.set_feature("scheduling.mailbox", True)
        except NotFoundError:
            self.set_feature("scheduling.mailbox", False)
        except Exception as e:
            require_answer(e)
            self.set_feature("scheduling.mailbox", {"support": "broken", "behaviour": str(e)})

        ## Check calendar-user-address-set
        try:
            addresses = principal.calendar_user_address_set()
            self.set_feature("scheduling.calendar-user-address-set", True)
            ## The property can be served and still be empty - Xandikos 0.4.7
            ## does that, while advertising calendar-auto-schedule and serving
            ## schedule-inbox/outbox.  The principal then has no address of its
            ## own, and RFC 6638 section 2.4.1 has its URL stand in.
            if addresses:
                self.set_feature("scheduling.calendar-user-address-set.populated", True)
            else:
                self.set_feature(
                    "scheduling.calendar-user-address-set.populated",
                    {
                        "support": "unsupported",
                        "behaviour": "the property is served but empty, so the principal URL is used as the calendar user address",
                    },
                )
        except NotFoundError:
            self.set_feature("scheduling.calendar-user-address-set", False)
            self.set_feature("scheduling.calendar-user-address-set.populated", False)
        except Exception as e:
            require_answer(e)
            self.set_feature(
                "scheduling.calendar-user-address-set",
                {"support": "broken", "behaviour": str(e)},
            )
            self.set_feature("scheduling.calendar-user-address-set.populated", {"support": "unknown"})


class CheckFreeBusyQueryRFC6638(Check):
    """
    Checks support for RFC6638 freebusy query via the schedule outbox (section 4.1).

    POSTs a VFREEBUSY REQUEST to the principal's schedule outbox listing an
    attendee, and checks whether the server responds without error.  When a
    second principal is available (via extra_principals), queries that
    principal's free/busy — a more realistic cross-user scenario.  Reports
    unknown when no second principal is configured, since RFC6638 is a
    multi-user protocol and a self-query would give unreliable results.

    Distinct from CheckFreeBusyQuery which uses a REPORT against a
    calendar collection.  Requires scheduling and scheduling.mailbox.
    """

    depends_on = {CheckSchedulingDetails}
    features_to_be_checked = {"scheduling.freebusy-query"}

    def _run_check(self) -> None:
        if self.feature_ungood("scheduling.mailbox"):
            return

        principal = self.checker.principal
        if principal is None:
            self.set_feature("scheduling.freebusy-query", {"support": "unknown"})
            return

        ## Determine the attendee address to query.
        ## Prefer a second principal (cross-user scenario); fall back to self-query.
        extra_principals = self.checker.extra_principals
        if extra_principals:
            attendee_principal = extra_principals[0]
            attendee_address = resolve_cu_address(attendee_principal)
            if not attendee_address:
                self.set_feature("scheduling.freebusy-query", {"support": "unknown"})
                return
        else:
            ## No second principal — cannot perform a meaningful cross-user probe.
            ## RFC6638 is a multi-user protocol; mark as unknown rather than
            ## testing against ourselves (self-queries may produce false results).
            ## (The early return above already handles the no-scheduling case.)
            self.set_feature(
                "scheduling.freebusy-query",
                {
                    "support": "unknown",
                    "behaviour": "not tested: only one user configured; server claims scheduling support",
                },
            )
            return

        ## This check does not depend on PrepareCalendar, so derive the base year
        ## directly; the near-future range avoids window restrictions on free-busy.
        base = getattr(self.checker, "fixture_base_year", None) or _base_year()
        dtstart = datetime(base, 1, 9, 0, 0, 0, tzinfo=utc)
        dtend = datetime(base, 1, 10, 0, 0, 0, tzinfo=utc)

        try:
            principal.freebusy_request(dtstart, dtend, [attendee_address])
            self.set_feature("scheduling.freebusy-query")
        except (AuthorizationError, DAVError, NotFoundError) as e:
            require_answer(e)
            self.set_feature("scheduling.freebusy-query", {"support": "ungraceful", "behaviour": str(e)})
        except Exception as e:
            require_answer(e)
            self.set_feature("scheduling.freebusy-query", {"support": "broken", "behaviour": str(e)})


class CheckScheduleCalendarTranspScheduling(CheckScheduleCalendarTransp):
    """
    Checks whether schedule-calendar-transp (RFC 6638 section 9.1) is
    respected where that section is about: the owner's busy time, as a
    free-busy request through the schedule outbox (section 5) gives it.

    The calendar is made in the account of a second user, whose busy time is
    asked for; it is graded as the free-busy-query REPORT is, by
    CheckScheduleCalendarTransp.  An event busy under neither value is
    unknown: some servers count only the calendars in the free-busy set of
    the inbox, which a new calendar need not be in.
    """

    depends_on = {CheckFreeBusyQueryRFC6638, CheckMakeDeleteCalendar}
    FEATURE = "scheduling.freebusy-query.schedule-calendar-transp"
    features_to_be_checked = {FEATURE}
    CALENDAR_ID = "csc_schedule_calendar_transp_outbox"
    WHOLE_USER = True
    ## Here the property is what decides
    NOT_RESPECTED = "broken"

    def _run_check(self) -> None:
        if not self.feature_check_result("scheduling.freebusy-query"):
            return
        if not self.checker.extra_principals:
            self.set_feature(self.FEATURE, self._unknown("only one user is configured"))
            return
        attendee = self.checker.extra_principals[0]
        self._attendee = resolve_cu_address(attendee)
        if not self._attendee:
            self.set_feature(self.FEATURE, self._unknown("the second user has no calendar-user address"))
            return
        try:
            cal = self.second_calendar(self.CALENDAR_ID, principal=attendee)
        except (DAVError, AuthorizationError) as exc:
            require_answer(exc)
            self.set_feature(self.FEATURE, self._unknown("the second user cannot create a calendar"))
            return
        try:
            self.set_feature(self.FEATURE, self._probe(cal))
        finally:
            with contextlib.suppress(Exception):
                cal.delete()

    def _busy(self, cal, start, end):
        ## One FreeBusy per recipient, keyed as the server writes the
        ## address, and the errors apart
        try:
            answer = dict(self.checker.principal.freebusy_request(start, end, [self._attendee]))
        except AssertionError as exc:
            ## caldav's check that the answer is a schedule-response
            raise ValueError(f"the answer is no schedule-response: {exc!r}") from exc
        errors = answer.pop("errors", None)
        if len(answer) != 1:
            raise ValueError(f"no busy time for the second user: {errors or answer}")
        try:
            return busy_periods(next(iter(answer.values())).data)
        except Exception as exc:
            raise ValueError(repr(exc)) from exc


class CheckScheduleTag(Check):
    """
    Checks support for the Schedule-Tag response header and property (RFC6638 sections 3.2-3.3).

    Creates a scheduling object resource (a VEVENT with an ORGANIZER property),
    GETs it back and checks whether the server returns a Schedule-Tag response
    header (captured into props by caldav's load()) and exposes the schedule-tag
    DAV property via PROPFIND, as mandated by RFC6638 section 3.2.

    This check is skipped when the server does not advertise CalDAV scheduling
    support, since Schedule-Tag is only required on scheduling object resources.
    """

    depends_on = {CheckSchedulingDetails, PrepareCalendar}
    features_to_be_checked = {"scheduling.schedule-tag"}

    def _run_check(self) -> None:
        if self.feature_ungood("scheduling"):
            return

        ## Resolve the authenticated user's calendar address so that the probe
        ## event has an ORGANIZER that matches the session.  Servers like Stalwart
        ## only assign a Schedule-Tag when the ORGANIZER equals the authenticated
        ## user; a fake address causes the PUT to succeed but return no tag.
        principal = self.checker.principal
        if self.feature_checked("scheduling.calendar-user-address-set"):
            try:
                own_address = str(principal.get_vcal_address())
            except Exception:
                self.set_feature("scheduling.schedule-tag", {"support": "unknown"})
                return
        else:
            username = getattr(self.client, "username", None)
            if not username or "@" not in str(username):
                self.set_feature("scheduling.schedule-tag", {"support": "unknown"})
                return
            own_address = "mailto:" + username

        cal = self.checker.calendar
        probe_uid = f"csc_schedule_tag_probe_{uuid.uuid4().hex}"
        ## Resolve a second attendee address. Prefer a real local account (so
        ## servers like Stalwart trigger full scheduling semantics) and fall back
        ## to a dummy address for single-account setups.
        extra_principals = self.checker.extra_principals
        if extra_principals:
            try:
                attendee_address = str(extra_principals[0].get_vcal_address())
            except Exception:
                attendee_username = getattr(extra_principals[0].client, "username", None)
                attendee_address = (
                    "mailto:" + attendee_username
                    if attendee_username and "@" in str(attendee_username)
                    else "mailto:csc-probe-attendee@example.com"
                )
        else:
            attendee_address = "mailto:csc-probe-attendee@example.com"

        ## Minimal scheduling object resource: a VEVENT with an ORGANIZER property.
        ## Per RFC6638 section 2.3.4, the presence of ORGANIZER makes this a
        ## scheduling object resource and obliges the server to return Schedule-Tag.
        ## The ORGANIZER must match the authenticated user; the second ATTENDEE is a
        ## real local account when available so that servers like Stalwart apply full
        ## scheduling semantics and assign a Schedule-Tag.
        probe_ical = (
            "BEGIN:VCALENDAR\r\n"
            "VERSION:2.0\r\n"
            "PRODID:-//caldav-server-tester//test//EN\r\n"
            "BEGIN:VEVENT\r\n"
            f"UID:{probe_uid}\r\n"
            "DTSTART:20300101T100000Z\r\n"
            "DTEND:20300101T110000Z\r\n"
            "SUMMARY:caldav-server-tester schedule-tag probe\r\n"
            f"ORGANIZER:{own_address}\r\n"
            f"ATTENDEE;RSVP=TRUE;PARTSTAT=NEEDS-ACTION:{own_address}\r\n"
            f"ATTENDEE;RSVP=TRUE;PARTSTAT=NEEDS-ACTION:{attendee_address}\r\n"
            "END:VEVENT\r\n"
            "END:VCALENDAR\r\n"
        )

        try:
            event = cal.add_event(probe_ical)

            ## RFC6638 s3.2: server MUST return Schedule-Tag on successful PUT.
            if event.schedule_tag:
                self.set_feature("scheduling.schedule-tag")
                return

            self.set_feature(
                "scheduling.schedule-tag",
                {
                    "support": "unsupported",
                    "behaviour": "server did not return Schedule-Tag header on GET or via PROPFIND",
                },
            )
        except (DAVError, PutError) as e:
            require_answer(e)
            self.set_feature("scheduling.schedule-tag", {"support": "ungraceful", "behaviour": str(e)})
        except Exception as e:
            require_answer(e)
            self.set_feature("scheduling.schedule-tag", {"support": "broken", "behaviour": str(e)})
        finally:
            try:
                cal.object_by_uid(probe_uid).delete()
            except Exception:
                pass


class CheckSchedulingInboxDelivery(Check):
    """
    Checks two related scheduling features:
      scheduling.mailbox.inbox-delivery – whether incoming iTIP REQUEST messages
        appear in the attendee's schedule-inbox (RFC6638 section 4.1).
      scheduling.auto-schedule – whether the server automatically processes
        iTIP REQUESTs and adds the event to the attendee's calendar without
        requiring explicit inbox acceptance (RFC6638 SCHEDULE-AGENT=SERVER).

    When a second principal is available (via ServerQuirkChecker.extra_principals),
    uses a cross-user probe: the main user invites the second user and checks
    both the inbox and the attendee's calendar.  Reports unknown for both
    features when no second principal is configured, since RFC6638 is a
    multi-user protocol and self-invite results are unreliable (some servers
    skip self-invite delivery entirely, which RFC6638 permits).
    """

    depends_on = {CheckSchedulingDetails, PrepareCalendar}
    features_to_be_checked = {"scheduling.mailbox.inbox-delivery", "scheduling.auto-schedule"}

    def _run_check(self) -> None:
        if self.feature_ungood("scheduling.mailbox"):
            return

        principal = self.checker.principal

        ## Determine own address for composing the probe invite.
        ## Prefer calendar-user-address-set; fall back to the client username
        ## when it is unavailable (mirrors the fix for
        ## https://github.com/python-caldav/caldav/issues/399).
        if self.feature_checked("scheduling.calendar-user-address-set"):
            try:
                own_address = principal.get_vcal_address()
            except Exception:
                self.set_feature("scheduling.mailbox.inbox-delivery", {"support": "unknown"})
                self.set_feature("scheduling.auto-schedule", {"support": "unknown"})
                return
        else:
            username = getattr(self.client, "username", None)
            if not username or "@" not in str(username):
                ## No address source available; cannot compose probe invite.
                self.set_feature("scheduling.mailbox.inbox-delivery", {"support": "unknown"})
                self.set_feature("scheduling.auto-schedule", {"support": "unknown"})
                return
            own_address = "mailto:" + username

        ## Decide probe mode: cross-user (preferred) or self-invite (fallback)
        extra_principals = self.checker.extra_principals
        if extra_principals:
            attendee_principal = extra_principals[0]
            attendee_address = resolve_cu_address(attendee_principal)
            attendees = [attendee_address] if attendee_address else [attendee_principal]
        else:
            ## No second principal — cannot perform a meaningful cross-user probe.
            ## RFC6638 is a multi-user protocol; mark as unknown rather than
            ## testing against ourselves (self-invites may be skipped per RFC6638).
            ## (The early return above already handles the no-scheduling case.)
            behaviour = "not tested: only one user configured; server claims scheduling support"
            self.set_feature("scheduling.mailbox.inbox-delivery", {"support": "unknown", "behaviour": behaviour})
            self.set_feature("scheduling.auto-schedule", {"support": "unknown", "behaviour": behaviour})
            return

        ## Some servers (e.g. sabre/dav / Davis) require the attendee to have at
        ## least one calendar before they will deliver scheduling messages to the
        ## inbox.  Create a temporary calendar for the attendee if needed and
        ## remove it after the probe.
        attendee_temp_cal = None
        if extra_principals:
            try:
                if not attendee_principal.calendars():
                    attendee_temp_cal = attendee_principal.make_calendar(
                        cal_id="csc-inbox-probe-attendee-cal",
                        name="csc-inbox-probe-attendee-cal",
                    )
            except Exception:
                pass

        ## Snapshot attendee inbox before the probe
        try:
            inbox = attendee_principal.schedule_inbox()
            inbox_before = {item.url for item in inbox.get_items()}
        except Exception:
            if attendee_temp_cal:
                try:
                    attendee_temp_cal.delete()
                except Exception:
                    pass
            self.set_feature("scheduling.mailbox.inbox-delivery", {"support": "unknown"})
            self.set_feature("scheduling.auto-schedule", {"support": "unknown"})
            return

        ## Create the probe ical event
        from caldav.lib.vcal import create_ical

        probe_uid = f"csc_inbox_delivery_probe_{uuid.uuid4().hex}"
        ## Use a future date: some servers (e.g. Cyrus) skip iTIP delivery for past events.
        probe_ical = create_ical(
            objtype="VEVENT",
            uid=probe_uid,
            summary="caldav-server-tester inbox-delivery probe",
            dtstart=datetime(2099, 6, 15, 10, 0, 0, tzinfo=utc),
            dtend=datetime(2099, 6, 15, 11, 0, 0, tzinfo=utc),
        )

        ## Use a temporary calendar if possible, fall back to the shared checker calendar
        probe_cal_id = "csc-inbox-delivery-probe"
        ## takes_effect, like every other gate of this shape: a throwaway
        ## calendar is still the right thing to use on a server whose
        ## create/delete is merely unreliable or rude.
        use_temp_calendar = self.takes_effect("create-calendar") and self.takes_effect("delete-calendar")
        if use_temp_calendar:
            try:
                probe_calendar = principal.make_calendar(cal_id=probe_cal_id, name=probe_cal_id)
            except Exception:
                ## answer-checked: no verdict, the probe falls back to the checker's calendar
                use_temp_calendar = False
                probe_calendar = self.checker.calendar
        else:
            probe_calendar = self.checker.calendar

        try:
            probe_calendar.save_with_invites(probe_ical, attendees)
        except Exception as e:
            self.set_feature("scheduling.mailbox.inbox-delivery", {"support": "unknown", "behaviour": str(e)})
            self.set_feature("scheduling.auto-schedule", {"support": "unknown"})
            return

        ## Check if anything new arrived in the attendee inbox.
        ## Poll for up to 30 seconds before concluding that inbox delivery is unsupported:
        ## some servers (e.g. Davis, DAViCal) deliver scheduling messages asynchronously,
        ## and deleting the probe event before polling would race with that delivery.
        ## Only an item carrying the probe's UID counts, and only that one is
        ## deleted: a real invitation landing in the same window is the
        ## user's, and says nothing about the probe's delivery.
        def _ours(item):
            try:
                return probe_uid in str(item.data or "")
            except Exception as exc:
                ## An item read without an answer is no evidence either way
                require_answer(exc)
                return False

        new_items: list = []
        try:
            for _ in range(30):
                new_items = [item for item in inbox.get_items() if item.url not in inbox_before and _ours(item)]
                if new_items:
                    break
                time.sleep(1)
            if new_items:
                ## Clean up the probe's inbox item using the attendee's client
                attendee_client = attendee_principal.client
                for item in new_items:
                    try:
                        DAVObject(client=attendee_client, url=item.url).delete()
                    except Exception:
                        pass
                self.set_feature("scheduling.mailbox.inbox-delivery", True)
            else:
                self.set_feature("scheduling.mailbox.inbox-delivery", False)

            ## Check whether the event was auto-scheduled into the attendee's calendar.
            ## Only detectable with a cross-user probe; report unknown in self-invite mode.
            if extra_principals:
                auto_scheduled = False
                try:
                    auto_scheduled = any(
                        event.icalendar_component.get("UID") == probe_uid
                        for cal in attendee_principal.calendars()
                        for event in cal.get_events()
                    )
                except Exception:
                    pass
                if auto_scheduled:
                    try:
                        for cal in attendee_principal.calendars():
                            for event in cal.get_events():
                                if event.icalendar_component.get("UID") == probe_uid:
                                    event.delete()
                    except Exception:
                        pass
                self.set_feature("scheduling.auto-schedule", auto_scheduled)
            else:
                self.set_feature("scheduling.auto-schedule", {"support": "unknown"})
        except Exception as e:
            self.set_feature("scheduling.mailbox.inbox-delivery", {"support": "unknown", "behaviour": str(e)})
            self.set_feature("scheduling.auto-schedule", {"support": "unknown"})
        finally:
            ## Clean up the probe event/calendar now that polling is done.
            ## This is intentionally done AFTER polling so that async delivery
            ## is not cancelled by deleting the originating event too early.
            if use_temp_calendar:
                try:
                    probe_calendar.delete()
                except Exception:
                    pass
            else:
                try:
                    probe_calendar.object_by_uid(probe_uid).delete()
                except Exception:
                    pass
            ## Clean up the temporary attendee calendar if we created one.
            if attendee_temp_cal:
                try:
                    attendee_temp_cal.delete()
                except Exception:
                    pass


class CheckScheduleTagStablePartstat(Check):
    """
    Verifies that a PARTSTAT-only attendee update does not change the Schedule-Tag
    (RFC6638 section 3.2 requirement).

    Requires a cross-user setup (extra_principals) and auto-schedule behaviour so
    that the probe event lands in the attendee's calendar automatically.  The check
    is skipped (reported as unknown) when either prerequisite is absent.
    """

    depends_on = {CheckScheduleTag, CheckSchedulingInboxDelivery, PrepareCalendar}
    features_to_be_checked = {"scheduling.schedule-tag.stable-partstat"}

    def _run_check(self) -> None:
        if self.feature_ungood("scheduling.schedule-tag"):
            return

        extra_principals = self.checker.extra_principals
        if not extra_principals:
            self.set_feature("scheduling.schedule-tag.stable-partstat", {"support": "unknown"})
            return

        if not self.feature_checked("scheduling.auto-schedule"):
            ## Without auto-schedule the event won't appear in the attendee's
            ## calendar automatically; skip rather than implement full inbox-accept.
            self.set_feature("scheduling.schedule-tag.stable-partstat", {"support": "unknown"})
            return

        principal = self.checker.principal
        attendee_principal = extra_principals[0]

        try:
            own_address = str(principal.get_vcal_address())
        except Exception:
            self.set_feature("scheduling.schedule-tag.stable-partstat", {"support": "unknown"})
            return

        attendee_address = resolve_cu_address(attendee_principal)
        if not attendee_address:
            self.set_feature("scheduling.schedule-tag.stable-partstat", {"support": "unknown"})
            return
        attendee_address = str(attendee_address)

        probe_uid = f"csc_tag_partstat_probe_{uuid.uuid4().hex}"
        probe_ical = (
            "BEGIN:VCALENDAR\r\n"
            "VERSION:2.0\r\n"
            "PRODID:-//caldav-server-tester//test//EN\r\n"
            "BEGIN:VEVENT\r\n"
            f"UID:{probe_uid}\r\n"
            "DTSTART:20300601T100000Z\r\n"
            "DTEND:20300601T110000Z\r\n"
            "SUMMARY:caldav-server-tester schedule-tag partstat-stability probe\r\n"
            f"ORGANIZER:{own_address}\r\n"
            f"ATTENDEE;RSVP=TRUE;PARTSTAT=NEEDS-ACTION:{own_address}\r\n"
            f"ATTENDEE;RSVP=TRUE;PARTSTAT=NEEDS-ACTION:{attendee_address}\r\n"
            "END:VEVENT\r\n"
            "END:VCALENDAR\r\n"
        )

        probe_cal = self.checker.calendar
        try:
            probe_cal.save_with_invites(probe_ical, [principal, attendee_address])
        except Exception as e:
            self.set_feature("scheduling.schedule-tag.stable-partstat", {"support": "unknown", "behaviour": str(e)})
            return

        ## Wait for the event to appear in the attendee's calendar (auto-schedule)
        attendee_event = None
        for _ in range(15):
            try:
                for cal in attendee_principal.calendars():
                    try:
                        attendee_event = cal.event_by_uid(probe_uid)
                        break
                    except Exception:
                        pass
            except Exception:
                pass
            if attendee_event:
                break
            time.sleep(1)

        if attendee_event is None:
            self.set_feature("scheduling.schedule-tag.stable-partstat", {"support": "unknown"})
            self._cleanup(probe_cal, probe_uid, attendee_principal)
            return

        try:
            attendee_event.load()
            tag_before = attendee_event.schedule_tag
            if tag_before is None:
                ## Server doesn't return Schedule-Tag for the attendee copy; can't test stability
                self.set_feature("scheduling.schedule-tag.stable-partstat", {"support": "unknown"})
                return

            attendee_event.change_attendee_status(partstat="ACCEPTED")
            attendee_event.save()
            attendee_event.load()
            tag_after = attendee_event.schedule_tag

            if tag_after is None:
                self.set_feature("scheduling.schedule-tag.stable-partstat", {"support": "unknown"})
            elif tag_before == tag_after:
                self.set_feature("scheduling.schedule-tag.stable-partstat")
            else:
                self.set_feature(
                    "scheduling.schedule-tag.stable-partstat",
                    {
                        "support": "unsupported",
                        "behaviour": f"tag changed after PARTSTAT-only update: {tag_before!r} → {tag_after!r}",
                    },
                )
        except Exception as e:
            self.set_feature("scheduling.schedule-tag.stable-partstat", {"support": "unknown", "behaviour": str(e)})
        finally:
            self._cleanup(probe_cal, probe_uid, attendee_principal)

    def _cleanup(self, probe_cal, probe_uid: str, attendee_principal) -> None:
        try:
            probe_cal.object_by_uid(probe_uid).delete()
        except Exception:
            pass
        try:
            for cal in attendee_principal.calendars():
                try:
                    cal.event_by_uid(probe_uid).delete()
                    break
                except Exception:
                    pass
        except Exception:
            pass


def _holds(calendar, name: str) -> bool:
    """Whether a listing of `calendar` (PROPFIND, depth 1) has an object named `name`.

    A listing, not a GET or a search: Zimbra still answers a request for an
    object's old URL after it has moved, and a search index may lag.
    """
    return any(str(url).rstrip("/").rsplit("/", 1)[-1] == name for url, _, _ in calendar.children())


def grade_move(status: int, *, in_source: bool, in_target: bool) -> bool | dict:
    """The `move` verdict from a MOVE's status and where the object ended up."""
    if status in (405, 501):
        return {"support": "unsupported", "behaviour": f"MOVE answered {status}"}
    if not 200 <= status < 300 or status == 207:  ## a 207 reports a failure (RFC 4918 section 9.9.4)
        return {"support": "ungraceful", "behaviour": f"MOVE answered {status}"}
    if not in_target:
        return {
            "support": "broken",
            "behaviour": f"MOVE answered {status}, but the object is not in the target calendar",
        }
    if in_source:
        return {"support": "fragile", "behaviour": "the object was copied, not moved: it is in both calendars"}
    return True


def grade_precondition(status: int, precondition: str, *, moved: bool) -> bool | dict:
    """`move.overwrite` or `move.if-match` from a MOVE that should have failed with 412,
    and whether it ``moved`` the object anyway."""
    if status == 412:
        return True
    if moved or (200 <= status < 300 and status != 207):  ## a 207 reports a failure
        return {"support": "unsupported", "behaviour": f"a MOVE with {precondition} answered {status}, not 412"}
    return {
        "support": "ungraceful",
        "behaviour": f"a MOVE with {precondition} answered {status}, not 412, and moved nothing",
    }


class CheckMove(Check):
    """
    Checks WebDAV MOVE (RFC 4918 section 9.9) of an object into another calendar,
    and whether it honours `Overwrite: F` and If-Match.

    caldav has no move() yet (https://github.com/python-caldav/caldav/issues/841):
    a client copies and deletes, which fails on servers keeping a UID in one
    calendar only (see save.duplicate-uid.cross-calendar).

    Where an object ended up is read from a listing of each calendar
    (PROPFIND, depth 1) and a GET together, not from a search: Zimbra still
    answers a GET of an object's old URL after it has moved, while Bedework
    3's listings lag behind a MOVE (see _in_source and _in_target).
    """

    depends_on = {PrepareCalendar}
    features_to_be_checked = {"move", "move.overwrite.existing", "move.overwrite.free-name", "move.if-match"}

    def _event(self, uid: str) -> str:
        ts = (datetime.now(tz=utc) + timedelta(days=30)).strftime("%Y%m%dT%H%M%SZ")
        end = (datetime.now(tz=utc) + timedelta(days=30, hours=1)).strftime("%Y%m%dT%H%M%SZ")
        return (
            "BEGIN:VCALENDAR\nVERSION:2.0\nPRODID:-//caldav-server-tester//EN\n"
            f"BEGIN:VEVENT\nUID:{uid}\nDTSTAMP:{ts}\nDTSTART:{ts}\nDTEND:{end}\n"
            "SUMMARY:move check\nEND:VEVENT\nEND:VCALENDAR\n"
        )

    @staticmethod
    def _name(url) -> str:
        return str(url).rstrip("/").rsplit("/", 1)[-1]

    ## A request nobody answered - a gateway, an overload, rate limiting, a
    ## lost connection - raises from here, which ends the check: where the
    ## object is after such a MOVE says nothing about MOVE.
    def _move(self, source: str, destination: str, **headers: str) -> int:
        try:
            status = self.client.request(source, "MOVE", "", {"Destination": destination, **headers}).status
        except DAVError as e:
            return getattr(require_answer(e), "status", None) or 500
        return require_answered_status(status, "MOVE")

    def _moved(self, cal1, cal2, obj) -> bool:
        """Whether ``obj`` left ``cal1``, or turned up in ``cal2`` under its own
        name (Zimbra names every object <uid>.ics, wherever it is put)"""
        name = self._name(obj.url)
        return not self._in_source(cal1, name) or self._in_target(cal2, name)

    ## Where an object is, from a listing and a GET together: Zimbra still answers
    ## a GET of an object's old URL after a MOVE, while Bedework 3's listings are
    ## stale - the source keeps listing a moved object for good, the target lists
    ## it seconds later - although its GET answers right away.
    def _in_source(self, calendar, name: str) -> bool:
        return _holds(calendar, name) and self._get_status(str(calendar.url).rstrip("/") + "/" + name) != 404

    def _in_target(self, calendar, name: str) -> bool:
        return _holds(calendar, name) or self._get_status(str(calendar.url).rstrip("/") + "/" + name) == 200

    def _get_status(self, url: str) -> int | None:
        """The status a GET of ``url`` answers with, None where it is unknown"""
        return self._get(url)[0]

    def _get(self, url: str):
        """(status, body) of a GET of ``url``; the status is None where
        caldav raised an error that does not carry one"""
        try:
            response = self.client.request(url)
        except DAVError as e:
            status = refusal_status(require_answer(e))
            return (status if isinstance(status, int) else None), ""
        return require_answered_status(response.status, "GET"), response.raw or ""

    def _uid_at(self, url: str) -> str | None:
        """The UID of the object a GET of ``url`` answers with, None for none"""
        status, raw = self._get(url)
        found = re.search(r"^UID:(.*?)\r?$", raw, re.MULTILINE) if status and 200 <= status < 300 else None
        return found[1].strip() if found else None

    def _unknown(self, features, why: str) -> None:
        for feature in features:
            self.set_feature(feature, {"support": "unknown", "behaviour": why})

    def _run_check(self) -> None:
        cal1 = self.checker.calendar
        try:
            cal2 = self.second_calendar("csc_move_cal2")
        except DAVError as e:
            self._unknown(self.features_to_be_checked, no_second_calendar(e))
            return
        made = []
        try:
            try:
                first = cal1.add_event(self._event("csc_move_event"))
            except (DAVError, AuthorizationError) as e:
                self._unknown(self.features_to_be_checked, f"could not store an object to move: {type(e).__name__}")
                return
            made.append(first)
            name = self._name(first.url)
            ## No Overwrite header: Bedework refuses every `Overwrite: F` with
            ## 412, onto a free name too, and would look as if it cannot move
            status = self._move(str(first.url), str(cal2.url).rstrip("/") + "/" + name)
            moved = grade_move(status, in_source=self._in_source(cal1, name), in_target=self._in_target(cal2, name))
            self.set_feature("move", moved)
            if moved is not True:
                self._unknown(
                    ("move.overwrite.existing", "move.overwrite.free-name", "move.if-match"), "MOVE itself did not work"
                )
                return
            self._probe_overwrite(cal1, cal2, made)
            self._probe_if_match(cal1, cal2, made)
        finally:
            for obj in made:
                with contextlib.suppress(Exception):
                    obj.delete()
            with contextlib.suppress(Exception):
                cal2.delete()

    def _probe_overwrite(self, cal1, cal2, made: list) -> None:
        """Overwrite: F onto an object already at the destination: 412, and both kept.

        The object at the destination is added the normal way and its own URL is
        the destination: Zimbra names every object <uid>.ics, whatever URL it is put at.
        """
        try:
            free = cal1.add_event(self._event("csc_move_event2_free"))
            made.append(free)
            taken = cal2.add_event(self._event("csc_move_event2_target"))
            second = cal1.add_event(self._event("csc_move_event2"))
            made.append(second)
        except (DAVError, AuthorizationError) as e:
            self._unknown(
                ("move.overwrite.existing", "move.overwrite.free-name"),
                f"could not set up the probe: {type(e).__name__}",
            )
            return
        ## First onto a free name, where `Overwrite: F` must not stop the MOVE
        ## (Bedework refuses it there too, with 412)
        free_status = self._move(str(free.url), str(cal2.url).rstrip("/") + "/" + self._name(free.url), Overwrite="F")
        if self._moved(cal1, cal2, free):
            self.set_feature("move.overwrite.free-name", True)
        else:
            self.set_feature(
                "move.overwrite.free-name",
                {
                    "support": "broken",
                    "behaviour": f"a MOVE with Overwrite: F onto a free name answered {free_status}; one without it works",
                },
            )
        status = self._move(str(second.url), str(taken.url), Overwrite="F")
        moved = self._moved(cal1, cal2, second) or self._uid_at(str(taken.url)) != "csc_move_event2_target"
        self.set_feature(
            "move.overwrite.existing", grade_precondition(status, "Overwrite: F onto an existing object", moved=moved)
        )

    def _probe_if_match(self, cal1, cal2, made: list) -> None:
        """An outdated If-Match: 412, and nothing moved; an object of its own, as a server
        ignoring Overwrite: F has moved the one above"""
        try:
            third = cal1.add_event(self._event("csc_move_event3"))
            made.append(third)
        except (DAVError, AuthorizationError) as e:
            self._unknown(("move.if-match",), f"could not set up the probe: {type(e).__name__}")
            return
        free = str(cal2.url).rstrip("/") + "/csc_move_free.ics"
        ## No Overwrite header, which Bedework refuses on its own (see above)
        status = self._move(str(third.url), free, **{"If-Match": '"csc-outdated"'})
        moved = self._moved(cal1, cal2, third) or self._in_target(cal2, "csc_move_free.ics")
        self.set_feature("move.if-match", grade_precondition(status, "an outdated If-Match", moved=moved))


class CheckTimezone(Check):
    """
    Checks support for non-UTC timezone information in events.

    Tests if the server accepts events with timezone information using zoneinfo.
    Some servers reject events with timezone data (returning 403 Forbidden).
    Related to GitHub issue https://github.com/python-caldav/caldav/issues/372
    """

    depends_on = {PrepareCalendar}
    features_to_be_checked = {
        "save-load.event.timezone",
    }

    def _run_check(self) -> None:
        cal = self.checker.calendar
        base = self.checker.fixture_base_year

        try:
            ## Create an event with a non-UTC timezone (America/Los_Angeles)
            ## Use unique UID since this test deletes the event
            ## (Nextcloud trashbin bug - see https://github.com/nextcloud/server/issues/30096)
            tz = ZoneInfo("America/Los_Angeles")
            event = cal.save_event(
                summary="Timezone test event",
                dtstart=datetime(base, 6, 15, 14, 0, 0, tzinfo=tz),
                dtend=datetime(base, 6, 15, 15, 0, 0, tzinfo=tz),
                uid=f"csc_timezone_test_event_{int(time.time() * 1000)}",
            )

            ## Try to load the event back
            event.load()

            ## Verify the event was saved correctly
            if event.vobject_instance:
                self.set_feature("save-load.event.timezone")
                ## Clean up
                try:
                    event.delete()
                except Exception:
                    pass
            else:
                self.set_feature(
                    "save-load.event.timezone",
                    {"support": "broken", "behaviour": "Event with timezone was saved but could not be loaded"},
                )
        except AuthorizationError as e:
            ## Server rejected the event with a 403 Forbidden
            ## This is the specific issue reported in GitHub #372
            require_answer(e)
            self.set_feature(
                "save-load.event.timezone",
                {"support": "unsupported", "behaviour": f"Server rejected event with timezone (403 Forbidden): {e}"},
            )
        except DAVError as e:
            ## Other DAV error (e.g., 400 Bad Request, 500 Internal Server Error)
            require_answer(e)
            self.set_feature(
                "save-load.event.timezone",
                {"support": "ungraceful", "behaviour": f"Server error when saving event with timezone: {e}"},
            )
        except Exception as e:
            ## Unexpected error, or a lost connection
            require_answer(e)
            self.set_feature(
                "save-load.event.timezone",
                {"support": "broken", "behaviour": f"Unexpected error during timezone test: {e}"},
            )


class CheckRelatedTo(Check):
    """Check if RELATED-TO properties (RFC5545 section 3.8.4.5) are preserved.

    Saves an event with two RELATED-TO lines and loads it back.
    - full: both RELATED-TO lines preserved
    - broken: only the first RELATED-TO line preserved (subsequent ones stripped)
    - unsupported: all RELATED-TO lines stripped
    """

    depends_on = {PrepareCalendar}
    features_to_be_checked = {"save-load.icalendar.related-to"}

    def _run_check(self):
        cal = self.checker.calendar
        base = self.checker.fixture_base_year
        uid = f"csc_related_to_{uuid.uuid4().hex[:8]}"
        test_obj = None
        try:
            test_obj = cal.save_object(
                Event,
                f"""BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//tobixen//Caldav-Server-Tester//en_DK
BEGIN:VEVENT
UID:{uid}
DTSTART:{base}0601T120000Z
DTEND:{base}0601T130000Z
DTSTAMP:{base}0101T000000Z
SUMMARY:event with related-to for feature detection
RELATED-TO;RELTYPE=PARENT:some-parent-uid
RELATED-TO;RELTYPE=SIBLING:some-sibling-uid
END:VEVENT
END:VCALENDAR""",
            )
            test_obj.load()
            count = test_obj.data.count("RELATED-TO")
            if count == 0:
                self.set_feature("save-load.icalendar.related-to", False)
            elif count == 1:
                self.set_feature(
                    "save-load.icalendar.related-to",
                    {
                        "support": "broken",
                        "behaviour": "first RELATED-TO line preserved but subsequent RELATED-TO lines are stripped",
                    },
                )
            else:
                assert count == 2
                self.set_feature("save-load.icalendar.related-to")
        except (AuthorizationError, DAVError) as e:
            require_answer(e)
            self.set_feature("save-load.icalendar.related-to", {"support": "ungraceful", "behaviour": str(e)})
        finally:
            if test_obj:
                try:
                    test_obj.delete()
                except Exception:
                    pass


class CheckOpenTimeRangeSearch(Check):
    """Check open-ended time-range search behaviour for VTODOs and VEVENTs.

    RFC4791 section 9.9: the CALDAV:time-range element's "start" and "end"
    attributes are both optional; if absent, assume -infinity and +infinity
    respectively.  At least one must be present.

    - search.time-range.open.start.duration: components with DTSTART+DURATION (no
      DTEND/DUE) must be found by time-range searches overlapping their computed
      interval.  Tested for both VTODO (csc_task_with_duration) and VEVENT
      (csc_event_with_duration).  If support is asymmetric across component types
      the feature is marked "broken" with a behaviour note; separate per-component
      sub-features may be introduced in a future iteration.

    - search.time-range.open.start: when searching with only an end bound (open
      start, start assumed -infinity), tasks whose DTSTART is after the end bound
      must NOT be returned.  Uses end=<base>-01-01 (all fixture tasks start Jan 8+).

    - search.time-range.open.end: when searching with only a start bound (open end,
      end assumed +infinity), tasks that overlap the start bound must be returned.
      Uses start=<base>-01-09 to find csc_simple_task3 (DTSTART=<base>-01-09T12:00Z,
      DUE=<base>-01-09T13:00Z); per RFC4791 sec 9.9 condition for VTODO with DTSTART+DUE
      and absent end: (start < DUE) OR (start <= DTSTART) → TRUE.
    """

    depends_on = {CheckSearch}
    features_to_be_checked = {
        "search.time-range.open.start.duration",
        "search.time-range.open.start",
        "search.time-range.open.end",
    }

    def _run_check(self):
        if not self.feature_checked("search.time-range.todo"):
            for feat in self.features_to_be_checked:
                self.set_feature(feat, None)
            return

        tasklist = self.checker.tasklist
        cal = self.checker.calendar
        base = self.checker.fixture_base_year

        ## Test 1: Components with DTSTART+DURATION must be found by time-range
        ## searches that overlap their computed interval.
        ## RFC4791 section 9.9:
        ##   VEVENT (duration > 0s): (start < DTSTART+DURATION) AND (end > DTSTART)
        ##   VTODO:  (start <= DTSTART+DURATION) AND ((end > DTSTART) OR (end >= DTSTART+DURATION))

        ## Test 1a: VTODO — csc_task_with_duration (DTSTART=<base>-01-18T12:00Z, DURATION=PT2H → ends 14:00Z).
        ## Two overlap scenarios:
        ##   a) Search [13:00, 15:00]: start inside duration, end after → must match.
        ##   b) Search [11:00, 13:00]: start before DTSTART, end inside duration → must match.
        ## Sanity: csc_simple_task3 (DTSTART=Jan 9) must NOT appear in a Jan-18 search.
        todo_dur_ok = None
        dur_err = None
        try:
            results_a = tasklist.search(
                start=datetime(base, 1, 18, 13, 0, 0, tzinfo=utc),
                end=datetime(base, 1, 18, 15, 0, 0, tzinfo=utc),
                todo=True,
                include_completed=True,
                post_filter=False,
            )
            results_b = tasklist.search(
                start=datetime(base, 1, 18, 11, 0, 0, tzinfo=utc),
                end=datetime(base, 1, 18, 13, 0, 0, tzinfo=utc),
                todo=True,
                include_completed=True,
                post_filter=False,
            )
            found_a = any(r.component.get("UID") == "csc_task_with_duration" for r in results_a)
            found_b = any(r.component.get("UID") == "csc_task_with_duration" for r in results_b)
            not_spurious = not any(r.component.get("UID") == "csc_simple_task3" for r in results_a)
            if not not_spurious:
                ## The server returned csc_simple_task3, whose DTSTART (Jan 9) is
                ## outside the Jan-18 search window: it does not honour the VTODO
                ## time-range at all (tracked separately as
                ## search.time-range.todo.strict).  With the range ignored we
                ## cannot tell whether DTSTART+DURATION is interpreted correctly,
                ## so the VTODO duration result is inconclusive (None), not a
                ## failure - otherwise this feature spuriously reports "broken"
                ## (asymmetric) on every server with a non-strict VTODO time-range
                ## (e.g. Open-Xchange).
                todo_dur_ok = None
            else:
                todo_dur_ok = found_a and found_b
        except (AuthorizationError, DAVError) as e:
            require_answer(e)
            todo_dur_ok = False
            dur_err = str(e)

        ## Test 1b: VEVENT — csc_event_with_duration (DTSTART=<base>-01-17T12:00Z, DURATION=PT1H → ends 13:00Z).
        ## Only run if event time-range search is known to work.
        ## Two overlap scenarios:
        ##   a) Search [12:30, 14:00]: start inside duration, end after → must match.
        ##   b) Search [11:00, 12:30]: start before DTSTART, end inside duration → must match.
        ## Sanity: csc_simple_event1 (Jan 1) must NOT appear in a Jan-17 search.
        event_dur_ok = None
        if self.feature_checked("search.time-range.event"):
            try:
                ev_a = cal.search(
                    start=datetime(base, 1, 17, 12, 30, 0, tzinfo=utc),
                    end=datetime(base, 1, 17, 14, 0, 0, tzinfo=utc),
                    event=True,
                    post_filter=False,
                )
                ev_b = cal.search(
                    start=datetime(base, 1, 17, 11, 0, 0, tzinfo=utc),
                    end=datetime(base, 1, 17, 12, 30, 0, tzinfo=utc),
                    event=True,
                    post_filter=False,
                )
                ev_found_a = any(r.component.get("UID") == "csc_event_with_duration" for r in ev_a)
                ev_found_b = any(r.component.get("UID") == "csc_event_with_duration" for r in ev_b)
                ev_not_spurious = not any(r.component.get("UID") == "csc_simple_event1" for r in ev_a)
                event_dur_ok = ev_found_a and ev_found_b and ev_not_spurious
            except (AuthorizationError, DAVError) as e:
                require_answer(e)
                event_dur_ok = False
                if not dur_err:
                    dur_err = str(e)

        ## Combine VTODO and VEVENT duration results, considering only the
        ## component types that gave a conclusive answer (None = not tested or
        ## inconclusive, e.g. VTODO when the server ignores the time-range).
        conclusive = [r for r in (todo_dur_ok, event_dur_ok) if r is not None]
        if not conclusive:
            ## Nothing conclusive to judge from.
            if dur_err:
                self.set_feature(
                    "search.time-range.open.start.duration", {"support": "ungraceful", "behaviour": dur_err}
                )
            else:
                self.set_feature("search.time-range.open.start.duration", None)
        elif all(conclusive):
            self.set_feature("search.time-range.open.start.duration")
        elif not any(conclusive):
            if dur_err:
                self.set_feature(
                    "search.time-range.open.start.duration", {"support": "ungraceful", "behaviour": dur_err}
                )
            else:
                self.set_feature("search.time-range.open.start.duration", False)
        else:
            ## Genuinely asymmetric: both component types gave a conclusive answer
            ## and they disagree (one finds its DTSTART+DURATION component, the
            ## other does not).
            todo_status = "supported" if todo_dur_ok else "unsupported"
            event_status = "supported" if event_dur_ok else "unsupported"
            self.set_feature(
                "search.time-range.open.start.duration",
                {
                    "support": "broken",
                    "behaviour": f"asymmetric DURATION support: VTODO {todo_status}, VEVENT {event_status}",
                },
            )

        ## Test 2: open-start search (only end bound, start assumed -infinity).
        ## Must not return tasks whose DTSTART is after the end bound.
        ## All fixture tasks have DTSTART on Jan 8 or later, so a search ending
        ## at <base>-01-01 should return none of them.
        ## Uses csc_simple_task3 (DTSTART+DUE) and csc_task_with_duration (DTSTART+DURATION).
        known_future_uids = {"csc_simple_task3", "csc_task_with_duration"}
        try:
            results = tasklist.search(
                end=datetime(base, 1, 1, tzinfo=utc),
                todo=True,
                include_completed=True,
                post_filter=False,
            )
            returned_uids = {r.component.get("UID") for r in results}
            found_future = bool(returned_uids & known_future_uids)
            if found_future:
                self.set_feature(
                    "search.time-range.open.start",
                    {
                        "support": "broken",
                        "behaviour": "tasks with DTSTART after end bound returned when only an end bound is given",
                    },
                )
            else:
                self.set_feature("search.time-range.open.start")
        except (AuthorizationError, DAVError) as e:
            require_answer(e)
            self.set_feature("search.time-range.open.start", {"support": "ungraceful", "behaviour": str(e)})

        ## Test 3: open-end search (only start bound, end assumed +infinity).
        ## RFC4791 sec 9.9: for VTODO with DTSTART+DUE and absent end (+infinity),
        ## condition is (start < DUE) OR (start <= DTSTART).
        ## csc_simple_task3 (DTSTART=<base>-01-09T12:00Z, DUE=<base>-01-09T13:00Z) with
        ## start=<base>-01-09T00:00Z: (Jan 9 < Jan 9T13:00) = TRUE → must be returned.
        try:
            results = tasklist.search(
                start=datetime(base, 1, 9, tzinfo=utc),
                todo=True,
                include_completed=True,
                post_filter=False,
            )
            found = any(r.component.get("UID") == "csc_simple_task3" for r in results)
            self.set_feature("search.time-range.open.end", found)
        except (AuthorizationError, DAVError) as e:
            require_answer(e)
            self.set_feature("search.time-range.open.end", {"support": "ungraceful", "behaviour": str(e)})


class CheckTodoTimeRangeStrict(Check):
    """Check that VTODO time-range searches do not return tasks outside the searched range.

    Motivated by a xandikos bug where having a VTODO with DTSTART+DURATION (no DUE) on
    the calendar caused xandikos's index-fallback logic to also return other tasks whose
    DTSTART+DUE were entirely outside the searched range.

    Two probes:
    1. A freshly created VTODO with DTSTART+DUE in March (next year) must NOT appear in a
       [Jan 9, Jan 10] search.  This exercises the same code path as the xandikos bug
       (index-based filtering of a task with both DTSTART and DUE in the index).
    2. csc_task_with_duration (DTSTART=<base>-01-18, DURATION=PT2H) must NOT appear in the
       same search.  This exercises the DURATION fallback path (no DUE means the server
       must fall back from index-based filtering to a full file check).
    """

    depends_on = {CheckSearch}
    features_to_be_checked = {"search.time-range.todo.strict"}

    def _run_check(self) -> None:
        if not self.feature_checked("search.time-range.todo"):
            self.set_feature("search.time-range.todo.strict", None)
            return

        tasklist = self.checker.tasklist
        base = self.checker.fixture_base_year
        temp_todo = None
        try:
            ## Create a task clearly outside the Jan 9-10 search window.
            ## DTSTART=<base>-03-15 is two months after the range end (Jan 10), so a
            ## correct server must not return it.  Unlike csc_task_future (which was
            ## removed because xandikos returned it erroneously), this task is created
            ## fresh so it is present exactly during this check and then cleaned up.
            temp_todo = tasklist.save_object(
                Todo,
                uid="csc_temp_outside_range",
                summary="temporary task outside search range (should not appear in Jan search)",
                dtstart=datetime(base, 3, 15, 12, 0, 0, tzinfo=utc),
                due=datetime(base, 3, 15, 13, 0, 0, tzinfo=utc),
            )

            results = tasklist.search(
                start=datetime(base, 1, 9, tzinfo=utc),
                end=datetime(base, 1, 10, tzinfo=utc),
                todo=True,
                include_completed=True,
                post_filter=False,
            )
            returned_uids = {r.component.get("UID") for r in results}

            ## Neither the fresh March task nor the pre-existing Jan-18 DURATION task
            ## should appear in a Jan 9-10 search.
            false_positive_uids = returned_uids & {"csc_temp_outside_range", "csc_task_with_duration"}
            if false_positive_uids:
                self.set_feature(
                    "search.time-range.todo.strict",
                    {
                        "support": "broken",
                        "behaviour": f"tasks outside range returned: {sorted(false_positive_uids)}",
                    },
                )
            else:
                self.set_feature("search.time-range.todo.strict")
        except (AuthorizationError, DAVError) as e:
            require_answer(e)
            self.set_feature("search.time-range.todo.strict", {"support": "ungraceful", "behaviour": str(e)})
        finally:
            if temp_todo:
                try:
                    temp_todo.delete()
                except Exception:
                    pass


## RFC 3744 (WebDAV ACL)

DAV_READ = "{DAV:}read"
DAV_WRITE = "{DAV:}write"
DAV_ALL = "{DAV:}all"
READ_FREE_BUSY = "{urn:ietf:params:xml:ns:caldav}read-free-busy"
## Privileges under DAV:read and DAV:write (sections 3.1 to 3.12, RFC 4791
## section 6.1.1) that are not the right to read or change the objects
_NOT_READING = frozenset({"{DAV:}read-acl", "{DAV:}read-current-user-privilege-set", READ_FREE_BUSY})
_NOT_WRITING = frozenset({"{DAV:}write-acl", "{DAV:}write-properties", "{DAV:}unlock", "{DAV:}unbind"})
## Privileges that each are the right to change what a calendar holds
_WRITING = frozenset({DAV_WRITE, "{DAV:}write-content", "{DAV:}bind"})


class _PrivilegeTree:
    """A DAV:supported-privilege-set (RFC 3744 section 5.3): which
    privileges an aggregate contains, and which are abstract.  Read
    leniently: a supported-privilege without a privilege is skipped, an
    empty or missing set gives an empty tree."""

    def __init__(self, element=None):
        self.children: dict[str, list[str]] = {}
        self.abstract: set[str] = set()
        if element is not None:
            for node in element.findall("{DAV:}supported-privilege"):
                self._add(node)

    def _add(self, node):
        privilege = node.find("{DAV:}privilege")
        tags = [child.tag for child in privilege if isinstance(child.tag, str)] if privilege is not None else []
        kids = [self._add(child) for child in node.findall("{DAV:}supported-privilege")]
        if not tags:
            return None
        tag = tags[0]
        self.children.setdefault(tag, []).extend(kid for kid in kids if kid)
        if node.find("{DAV:}abstract") is not None:
            self.abstract.add(tag)
        return tag

    def __bool__(self):
        return bool(self.children)

    def __contains__(self, tag):
        return tag in self.children

    def descendants(self, tag) -> set[str]:
        """``tag`` and every privilege an aggregate ``tag`` contains"""
        found, todo = set(), [tag]
        while todo:
            current = todo.pop()
            if current not in found:
                found.add(current)
                todo.extend(self.children.get(current, ()))
        return found

    def settable(self, tag, _seen=None) -> list[str]:
        """The privileges to name in a grant of ``tag``: itself, or where it
        is abstract (section 5.3: no ACE may name it) the privileges under it
        that are not.  A privilege listed under itself is not followed."""
        if tag not in self.abstract:
            return [tag]
        seen = (_seen or set()) | {tag}
        found = []
        for child in self.children.get(tag, ()):
            if child not in seen:
                found += [p for p in self.settable(child, seen) if p not in found]
        return found

    def is_standard(self) -> bool:
        """Whether it names a privilege of RFC 3744 at all: one of only
        private privileges says nothing about read and write"""
        return any(tag.startswith("{DAV:}") for tag in self.children)

    def held(self, privileges) -> set[str]:
        """Every privilege that ``privileges`` hold, aggregates expanded"""
        found = set()
        for tag in privileges:
            found |= self.descendants(tag)
        if DAV_ALL in privileges:
            found |= {DAV_READ, DAV_WRITE}
        return found

    def holds(self, privileges, tag, not_it) -> bool:
        """Whether ``privileges`` give ``tag``: itself, an aggregate holding
        it, or where ``tag`` is abstract, a privilege under it other than
        ``not_it``"""
        held = self.held(privileges)
        if tag in held:
            return True
        return tag in self.abstract and bool(held & (self.descendants(tag) - {tag} - not_it))


class _Ace(NamedTuple):
    """An access control entry of a DAV:acl (RFC 3744 section 5.5), read
    leniently: a grant without privileges (DAViCal) is an empty grant, an
    entry without a principal has the principal ''."""

    element: object
    principal: str  ## an href's text, or the tag of a pseudo-principal or property
    grant: frozenset
    protected: bool
    inherited: bool


def _parse_acl(element) -> list[_Ace]:
    entries = []
    for ace in element.findall("{DAV:}ace"):
        principal = ace.find("{DAV:}principal")
        if principal is None:
            invert = ace.find("{DAV:}invert")
            principal = invert.find("{DAV:}principal") if invert is not None else None
        who = ""
        named = [child for child in principal if isinstance(child.tag, str)] if principal is not None else []
        if named:
            first = named[0]
            if first.tag == "{DAV:}href":
                who = (first.text or "").strip()
            elif first.tag == "{DAV:}property" and len(first):
                who = first[0].tag
            else:
                who = first.tag
        grant = ace.find("{DAV:}grant")
        privileges = frozenset(_privilege_tags(grant)) if grant is not None else frozenset()
        entries.append(
            _Ace(
                ace,
                who,
                privileges,
                ace.find("{DAV:}protected") is not None,
                ace.find("{DAV:}inherited") is not None,
            )
        )
    return entries


def _privilege_tags(element) -> list[str]:
    """The privileges in the DAV:privilege elements under ``element``,
    comments skipped"""
    return [child.tag for p in element.findall("{DAV:}privilege") for child in p if isinstance(child.tag, str)]


def _href_path(href) -> str:
    return unquote(urlsplit(str(href)).path).rstrip("/")


def _text(raw) -> str:
    """A response body as text"""
    if isinstance(raw, bytes):
        return raw.decode("utf-8", "replace")
    return raw if isinstance(raw, str) else ""


def _unfold(raw) -> str:
    """A response body as text, iCalendar lines unfolded (RFC 5545 section 3.1)"""
    return re.sub(r"(?:\r|&#13;|&#x[dD];)?\n[ \t]", "", _text(raw))


def _local_names(tags) -> str:
    return ", ".join(etree.QName(tag).localname for tag in tags) or "none"


## Preconditions of an ACL request (RFC 3744 section 8.1.1) that are about
## the request the tool built, not about whether the server lets a client
## grant access
_REQUEST_PRECONDITIONS = frozenset(
    f"{{DAV:}}{name}"
    for name in (
        "no-ace-conflict",
        "no-protected-ace-conflict",
        "no-inherited-ace-conflict",
        "deny-before-grant",
        "grant-only",
        "no-invert",
        "no-abstract",
        "not-supported-privilege",
        "missing-required-principal",
        "recognized-principal",
    )
)


class _AclOutcome(NamedTuple):
    """What an ACL request got: ``kind`` is accepted, refused (a 4xx) or
    failed (a server error); ``why`` says what came back, ``status`` and
    ``preconditions`` are those of the last request sent"""

    kind: str
    why: str
    status: object = None
    preconditions: tuple = ()


class CheckAcl(Check):
    """
    Checks RFC 3744 (WebDAV ACL) on a calendar the tool makes for it.

    Reading: the DAV:current-user-privilege-set (is it there, and does the
    owner hold read and write on a calendar of their own), DAV:acl,
    DAV:owner, DAV:supported-privilege-set and DAV:acl-restrictions, each
    asked for alone, so one the server chokes on costs no other.  Where no
    calendar can be made, they are read on the test calendar, which the
    tool has written to, so its user holds read and write there too.
    Nothing else is done to that calendar.

    Writing, only with a second account and on the tool's own calendar: an
    ACL request adds an entry granting the second account's principal-URL
    (section 4.2) read access, DAV:read or the privileges under it where it
    is abstract (SOGo), keeping the entries that are neither protected nor
    inherited (section 8.1).  Then whether the second account can GET an
    event in it, which it could not before, with its data.  Then the same
    with CALDAV:read-free-busy alone, which gives the busy time of a
    free-busy-query and nothing of the events (RFC 4791 section 6.1.1): the
    event carries a marker value in SUMMARY, DESCRIPTION, LOCATION, an
    ATTENDEE and a VALARM's DESCRIPTION, and the second account must find
    none of them in a GET, a calendar-multiget or a calendar-query, nor find
    the event with a calendar-query text-match on a marker value where one
    character off finds nothing.  A placeholder in place of the event (a
    "Busy" SUMMARY) is no leak.  After each grant, the ACL is put back
    (after a refused one, only where it is not as before already), and
    checked, given the same time to take effect as the grant: the entry is
    gone from DAV:acl, and the second account is shut out again.  Where it
    is not, or the check gets no answer, the calendar is deleted, and where
    that fails too, or cannot be confirmed, an error says the calendar may
    be left shared.  The calendar is deleted at the end in any case.  The
    ACL method is only ever sent to the tool's own calendar.
    """

    depends_on = {PrepareCalendar, CheckMakeDeleteCalendar, CheckFreeBusyQuery}
    CUPS = "acl.current-user-privilege-set"
    ACL = "acl.read"
    OWNER = "acl.owner"
    SUPPORTED = "acl.supported-privilege-set"
    RESTRICTIONS = "acl.acl-restrictions"
    WRITE = "acl.write"
    EFFECTIVE = "acl.write.effective"
    FREE_BUSY = "acl.write.read-free-busy"
    features_to_be_checked = {CUPS, ACL, OWNER, SUPPORTED, RESTRICTIONS, WRITE, EFFECTIVE, FREE_BUSY}
    CALENDAR_ID = "csc_acl_probe"
    UID = "csc_acl_probe_event"
    PROPERTIES = ("current-user-privilege-set", "acl", "owner", "supported-privilege-set", "acl-restrictions")
    RESTRICTION_NAMES = ("grant-only", "no-invert", "deny-before-grant", "required-principal")
    ## Seconds to wait, one after the other, for a grant to take effect
    EFFECT_WAITS = (1, 2)
    ## A value in each field of the event that read-free-busy must not show
    MARKERS = {
        "SUMMARY": "CscAclSummary7f3",
        "DESCRIPTION": "CscAclDescription9a1",
        "LOCATION": "CscAclLocation2b8",
        "ATTENDEE": "csc-acl-attendee-4c6",
        "VALARM DESCRIPTION": "CscAclAlarm5d0",
    }
    ## The fields a calendar-query text-match is tried on
    TEXT_MATCHED = ("SUMMARY", "DESCRIPTION", "LOCATION", "ATTENDEE")

    def _run_check(self):
        cal, own = self._calendar()
        if cal is None:
            for feature in (self.CUPS, self.ACL, self.OWNER, self.SUPPORTED, self.RESTRICTIONS, self.WRITE):
                self.set_feature(feature, self._unknown("there is no calendar to ask"))
            return
        self._cal = cal
        self._own_url = cal.url if own else None
        self._granted = self._deleted = self._left_shared = self._unconfirmed = self._acl_empty = False
        ## The state of a grant not yet checked to be taken away, for the
        ## cleanup after an interrupt (Ctrl-C)
        self._outstanding = None
        try:
            event = self._store_event(cal) if own else None
            found = self._read_properties(cal)
            if not own:
                why = "the tool could not make a calendar of its own, whose ACL it may change"
            elif not self.checker.extra_principals:
                why = "no second account is configured"
            elif event is None:
                why = "the probe event could not be stored"
            elif found["acl"] is None:
                why = "DAV:acl cannot be read, so the ACL could not be put back"
            else:
                why = None
            if why:
                self.set_feature(self.WRITE, self._unknown(why))
            else:
                self._write_probes(cal, event, found)
        finally:
            if self._outstanding and not self._deleted and not self._left_shared:
                self._delete_shared(self._outstanding)
            ## A calendar _delete_shared() could not delete is not tried again:
            ## caldav's default delete() may only empty it
            elif own and not self._deleted and not self._left_shared:
                try:
                    cal.delete()
                except Exception as exc:
                    if self._granted:
                        logging.error(
                            "%s: the calendar %s (%s) could not be deleted after the ACL probe (%s); its ACL was "
                            "put back and checked, but remove it by hand",
                            self.WRITE,
                            self.CALENDAR_ID,
                            cal.url,
                            exc,
                        )

    @staticmethod
    def _unknown(why):
        return {"support": "unknown", "behaviour": f"cannot test, {why}"}

    def _calendar(self):
        """A calendar of the tool's own, and True; the test calendar, and
        False, where none can be made"""
        if self.takes_effect("create-calendar"):
            try:
                return self.second_calendar(self.CALENDAR_ID), True
            except (DAVError, AuthorizationError) as exc:
                require_answer(exc)
        return getattr(self.checker, "calendar", None), False

    def _ical(self, attendee=True):
        marker = self.MARKERS
        lines = [
            "BEGIN:VCALENDAR",
            "VERSION:2.0",
            "PRODID:-//python-caldav//caldav-server-tester//EN",
            "BEGIN:VEVENT",
            f"UID:{self.UID}",
            f"DTSTAMP:{datetime.now(tz=utc):%Y%m%dT%H%M%SZ}",
            f"DTSTART:{self._start:%Y%m%dT%H%M%SZ}",
            f"DTEND:{self._start + timedelta(hours=1):%Y%m%dT%H%M%SZ}",
            f"SUMMARY:{marker['SUMMARY']}",
            f"DESCRIPTION:{marker['DESCRIPTION']}",
            f"LOCATION:{marker['LOCATION']}",
        ]
        if attendee:
            lines.append(f"ATTENDEE;PARTSTAT=NEEDS-ACTION:mailto:{marker['ATTENDEE']}@example.invalid")
        lines += [
            "BEGIN:VALARM",
            "ACTION:DISPLAY",
            f"DESCRIPTION:{marker['VALARM DESCRIPTION']}",
            "TRIGGER:-PT15M",
            "END:VALARM",
            "END:VEVENT",
            "END:VCALENDAR",
            "",
        ]
        return "\r\n".join(lines)

    def _store_event(self, cal):
        """The probe event, with a marker in each private field.  Where it is
        refused with an ATTENDEE (a server scheduling it), it is stored
        without one."""
        self._start = datetime.now(tz=utc).replace(minute=0, second=0, microsecond=0) + timedelta(days=1)
        for attendee in (True, False):
            try:
                return cal.add_event(self._ical(attendee))
            except (DAVError, AuthorizationError) as exc:
                require_answer(exc)
        return None

    ## Reading

    def _propfind(self, client, url, name):
        """``(element, None)`` for a property answered with 200; ``(None,
        what)`` for one that is missing or refused, ``what`` saying which:
        'missing', or the status it was refused with.  Raises where the
        server did not answer."""
        body = (
            '<?xml version="1.0" encoding="utf-8"?>'
            f'<D:propfind xmlns:D="DAV:"><D:prop><D:{name}/></D:prop></D:propfind>'
        )
        headers = {"Depth": "0", "Content-Type": 'application/xml; charset="utf-8"'}
        try:
            response = client.request(str(url), "PROPFIND", body, headers)
        except (DAVError, OSError) as exc:
            require_answer(exc)
            return None, refusal_status(exc)
        status = require_answered_status(response.status, f"a PROPFIND for DAV:{name}")
        if status != 207 or response.tree is None:
            return None, status
        tag = f"{{DAV:}}{name}"
        for propstat in response.tree.iter("{DAV:}propstat"):
            found = propstat.find(f"{{DAV:}}prop/{tag}")
            if found is None:
                continue
            state = propstat.find("{DAV:}status")
            if state is not None and " 200" in f" {state.text}":
                return found, None
            return None, "missing"
        return None, "missing"

    def _read_properties(self, cal):
        """Ask for each property, and grade them; the elements answered"""
        found, why = {}, {}
        for name in self.PROPERTIES:
            found[name], why[name] = self._propfind(self.client, cal.url, name)
        tree = _PrivilegeTree(found["supported-privilege-set"])
        self._tree = tree
        for feature, name, grade in (
            (self.CUPS, "current-user-privilege-set", lambda e: self._grade_cups(e, tree)),
            (self.ACL, "acl", self._grade_acl_read),
            (self.OWNER, "owner", self._grade_owner),
            (self.SUPPORTED, "supported-privilege-set", lambda e: self._grade_tree(e, tree)),
            (self.RESTRICTIONS, "acl-restrictions", self._grade_restrictions),
        ):
            if found[name] is not None:
                self.set_feature(feature, grade(found[name]))
            elif why[name] == "missing":
                self.set_feature(feature, {"support": "unsupported", "behaviour": f"DAV:{name} is missing"})
            else:
                self.set_feature(
                    feature,
                    {"support": "ungraceful", "behaviour": f"a PROPFIND for DAV:{name} is refused with {why[name]}"},
                )
        return {"acl": found["acl"], "tree": tree}

    @staticmethod
    def _grade_cups(element, tree):
        held = set(_privilege_tags(element))
        reads = tree.holds(held, DAV_READ, _NOT_READING)
        writes = any(tree.holds(held, tag, _NOT_WRITING) for tag in _WRITING)
        if reads and writes:
            return {"support": "full"}
        lacking = " and ".join(name for name, has in (("read", reads), ("write", writes)) if not has)
        if not tree.is_standard() and any(not tag.startswith("{DAV:}") for tag in held):
            return {
                "support": "unknown",
                "behaviour": f"cannot test, the privileges are the server's own ({_local_names(sorted(held))}), "
                "with no supported-privilege-set to say what they contain",
            }
        return {
            "support": "broken",
            "behaviour": f"the owner of a calendar it can read and write holds no {lacking} "
            f"by its current-user-privilege-set ({_local_names(sorted(held))})",
        }

    def _grade_acl_read(self, element):
        verdict = self._grade_acl(element)
        self._acl_empty = verdict["support"] == "unknown"
        return verdict

    @staticmethod
    def _grade_acl(element):
        entries = _parse_acl(element)
        if not entries:
            ## Stalwart: the owner's own privileges are in no entry.  Legal,
            ## but a stub answering <acl/> looks the same: full only once a
            ## grant shows up in it (_write_probes)
            return {
                "support": "unknown",
                "behaviour": "cannot test, DAV:acl is empty: the owner's own privileges are in no entry, and no "
                "grant was seen to show up in it",
            }
        odd = [e.principal for e in entries if "{" in e.principal and not e.principal.startswith("{")]
        counts = (
            f"{len(entries)} {'entry' if len(entries) == 1 else 'entries'}, {sum(e.protected for e in entries)} protected, "
            f"{sum(e.inherited for e in entries)} inherited"
        )
        if odd:
            return {
                "support": "quirk",
                "behaviour": f"an entry names its principal as an href to a property, not a principal: "
                f"{', '.join(sorted(set(odd)))} ({counts})",
            }
        return {"support": "full", "behaviour": counts}

    def _grade_owner(self, element):
        href = element.find("{DAV:}href")
        if href is None or not (href.text or "").strip():
            return {"support": "unsupported", "behaviour": "DAV:owner is empty"}
        own = getattr(self.checker.principal, "url", None)
        if own is not None and _href_path(href.text) != _href_path(own):
            return {
                "support": "full",
                "behaviour": f"DAV:owner names {href.text.strip()}, not the current-user-principal {own}",
            }
        return {"support": "full"}

    @staticmethod
    def _grade_tree(element, tree):
        if not tree:
            return {"support": "unsupported", "behaviour": "DAV:supported-privilege-set is empty"}
        abstract = sorted(tree.abstract & {DAV_ALL, DAV_READ, DAV_WRITE, "{DAV:}read-acl", "{DAV:}write-acl"})
        if abstract:
            return {"support": "full", "behaviour": f"abstract: {_local_names(abstract)}"}
        return {"support": "full"}

    def _grade_restrictions(self, element):
        values = [name for name in self.RESTRICTION_NAMES if element.find(f"{{DAV:}}{name}") is not None]
        return {"support": "full", "values": values}

    ## Writing

    def _principal_url(self, principal):
        """The href an entry has to name the principal by (section 4.2);
        None where its DAV:principal-URL cannot be read"""
        try:
            found, _ = self._propfind(principal.client, principal.url, "principal-URL")
        except (DAVError, OSError):
            found = None
        href = found.find("{DAV:}href") if found is not None else None
        if href is not None and (href.text or "").strip():
            return href.text.strip()
        return None

    @staticmethod
    def _fetch(client, method, url, body="", headers=None, success=(200,)):
        """``(True, response)`` where the request is answered with a status
        in ``success``; ``(False, None)`` where it is refused or nothing is
        found; ``(None, None)`` where there is no answer, or another"""
        try:
            response = client.request(url, method, body, headers or {})
        except (DAVError, OSError) as exc:
            if unanswered(exc):
                return None, None
            return (False if isinstance(exc, (AuthorizationError, NotFoundError)) else None), None
        if response.status in success:
            return True, response
        if response.status in (401, 403, 404):
            return False, None
        return None, None

    def _access(self, client, method, url, body="", headers=None, sign=""):
        """True where the request is answered with 200 and ``sign`` in the
        body, False where it is refused or nothing is found; None where
        there is no answer, or another"""
        ok, response = self._fetch(client, method, url, body, headers)
        if ok:
            return sign in _text(response.raw)
        return ok

    def _reads(self, client, url):
        return self._access(client, "GET", url, sign=self.UID)

    def _visible(self, text):
        """The fields whose marker is in ``text``, an answer's body"""
        text = _unfold(text).lower()
        return [field for field, marker in self.MARKERS.items() if marker.lower() in text]

    def _shown(self, client, method, url, body="", headers=None):
        """What an answer shows of the event: the fields whose marker it
        has, an empty list for the event without them (a placeholder);
        False where it is refused or shows nothing; None where there is no
        answer, or another"""
        ok, response = self._fetch(client, method, url, body, headers, success=(200, 207))
        if not ok:
            return ok
        fields = self._visible(response.raw)
        ## Not the bare UID: an href holds it too (Stalwart)
        if fields or f"UID:{self.UID}" in _unfold(response.raw):
            return fields
        return False

    def _report(self, client, url, body):
        headers = {"Depth": "1", "Content-Type": 'application/xml; charset="utf-8"'}
        return client, "REPORT", str(url), '<?xml version="1.0" encoding="utf-8"?>' + body, headers

    def _query(self, inner, props):
        return (
            f'<C:calendar-query xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav"><D:prop>{props}</D:prop>'
            f'<C:filter><C:comp-filter name="VCALENDAR"><C:comp-filter name="VEVENT">{inner}'
            "</C:comp-filter></C:comp-filter></C:filter></C:calendar-query>"
        )

    def _finds(self, client, cal_url, event_url, field, value):
        """Whether a calendar-query text-match on ``field`` finds the event;
        None where there is no answer"""
        inner = f'<C:prop-filter name="{field}"><C:text-match>{xml_escape(value)}</C:text-match></C:prop-filter>'
        ok, response = self._fetch(*self._report(client, cal_url, self._query(inner, "<D:getetag/>")), success=(207,))
        if not ok:
            return ok
        tree = response.tree
        if tree is None:
            try:
                tree = etree.fromstring(_text(response.raw).encode())
            except etree.XMLSyntaxError:
                return None
        name = _href_path(event_url).rsplit("/", 1)[-1]
        for found in tree.iter("{DAV:}response"):
            href = found.find("{DAV:}href")
            status = found.find("{DAV:}status")
            if status is not None and " 200" not in f" {status.text}":
                continue
            if href is not None and _href_path(href.text or "").rsplit("/", 1)[-1] == name:
                return True
        return False

    def _exposure(self, client, cal_url, event_url):
        """What the second account sees of the event: ``channels`` maps a
        request to what it shows (see ``_shown``), ``oracle`` lists the
        fields a text-match on the marker finds the event by, where one
        character off does not"""
        start = self._start - timedelta(hours=1)
        end = self._start + timedelta(hours=2)
        time_range = f'<C:time-range start="{start:%Y%m%dT%H%M%SZ}" end="{end:%Y%m%dT%H%M%SZ}"/>'
        multiget = (
            '<C:calendar-multiget xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav">'
            f"<D:prop><D:getetag/><C:calendar-data/></D:prop><D:href>{xml_escape(urlsplit(event_url).path)}</D:href>"
            "</C:calendar-multiget>"
        )
        channels = {
            "GET": self._shown(client, "GET", event_url),
            "calendar-multiget": self._shown(*self._report(client, cal_url, multiget)),
            "calendar-query": self._shown(
                *self._report(client, cal_url, self._query(time_range, "<D:getetag/><C:calendar-data/>"))
            ),
        }
        oracle, unanswered = [], []
        for field in self.TEXT_MATCHED:
            marker = self.MARKERS[field]
            hit = self._finds(client, cal_url, event_url, field, marker)
            near = self._finds(client, cal_url, event_url, field, marker[:-1] + "x") if hit else False
            if hit is None or near is None:
                unanswered.append(f"a text-match on {field}")
            elif hit and near is False:
                oracle.append(field)
        return {"channels": channels, "oracle": oracle, "unanswered": unanswered}

    @staticmethod
    def _leaked(exposure):
        """What ``exposure`` leaks, said in words; '' for nothing"""
        by_fields = {}
        for channel, fields in exposure["channels"].items():
            if isinstance(fields, list) and fields:
                by_fields.setdefault(tuple(fields), []).append(channel)
        said = [f"{', '.join(fields)} through {' and '.join(channels)}" for fields, channels in by_fields.items()]
        if exposure["oracle"]:
            said.append(
                f"a calendar-query text-match on {', '.join(exposure['oracle'])} finds the event by the real "
                "value and not by one a character off, so it can be guessed"
            )
        return "; ".join(said)

    def _free_busy(self, client, url):
        """True where a free-busy-query gives a busy period over the event;
        False where it is refused or gives none; None where there is no
        answer, or another"""
        start = self._start - timedelta(hours=1)
        end = self._start + timedelta(hours=2)
        body = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<C:free-busy-query xmlns:C="urn:ietf:params:xml:ns:caldav">'
            f'<C:time-range start="{start:%Y%m%dT%H%M%SZ}" end="{end:%Y%m%dT%H%M%SZ}"/>'
            "</C:free-busy-query>"
        )
        headers = {"Depth": "1", "Content-Type": 'application/xml; charset="utf-8"'}
        ok, response = self._fetch(client, "REPORT", str(url), body, headers)
        if not ok:
            return ok
        return self._busy_over_event(response.raw)

    def _busy_over_event(self, raw) -> bool:
        """Whether a FREEBUSY period in ``raw`` overlaps the probe event"""
        start, end = self._start, self._start + timedelta(hours=1)
        for line in _unfold(raw).splitlines():
            if not re.match(r"FREEBUSY[;:]", line):
                continue
            for value in line.split(":", 1)[1].split(","):
                try:
                    begin, until = icalendar.vPeriod.from_ical(value.strip())
                except (ValueError, TypeError):
                    continue
                if not isinstance(begin, datetime):
                    continue
                begin = begin if begin.tzinfo else begin.replace(tzinfo=utc)
                if isinstance(until, timedelta):
                    until = begin + until
                elif not isinstance(until, datetime):
                    continue
                until = until if until.tzinfo else until.replace(tzinfo=utc)
                if begin < end and until > start:
                    return True
        return False

    def _poll(self, probe):
        """``probe()``, asked again after each of EFFECT_WAITS until it is True"""
        result = probe()
        for wait in self.EFFECT_WAITS:
            if result:
                break
            time.sleep(wait)
            result = probe()
        return result

    def _names(self, entry, hrefs) -> bool:
        return bool(entry.principal) and _href_path(entry.principal) in hrefs

    @staticmethod
    def _grant_entry(href, privileges):
        ace = etree.Element("{DAV:}ace")
        etree.SubElement(etree.SubElement(ace, "{DAV:}principal"), "{DAV:}href").text = href
        grant = etree.SubElement(ace, "{DAV:}grant")
        for privilege in privileges:
            etree.SubElement(etree.SubElement(grant, "{DAV:}privilege"), privilege)
        return ace

    @staticmethod
    def _preconditions(source):
        tree = getattr(source, "tree", None)
        if tree is not None and getattr(tree, "tag", None) == "{DAV:}error":
            return [child.tag for child in tree if isinstance(child.tag, str)]
        found = getattr(source, "preconditions", None)
        if isinstance(found, (list, tuple)) and found:
            return list(found)
        for body in (getattr(source, "body", None), getattr(source, "raw", None)):
            if isinstance(body, (str, bytes)) and body:
                return parse_preconditions(body)
        return []

    def _send_acl(self, url, entries) -> _AclOutcome:
        """One ACL request with ``entries``, to the tool's own calendar only.
        Raises where it got no answer."""
        if self._own_url is None or _href_path(url) != _href_path(self._own_url):
            raise RuntimeError(f"{self.WRITE}: an ACL request to {url}, which is not the tool's own calendar")
        root = etree.Element("{DAV:}acl", nsmap={"D": "DAV:"})
        for entry in entries:
            root.append(copy.deepcopy(entry))
        body = etree.tostring(root, xml_declaration=True, encoding="utf-8").decode()
        headers = {"Content-Type": 'application/xml; charset="utf-8"'}
        try:
            response = self.client.request(str(url), "ACL", body, headers)
        except (DAVError, OSError) as exc:
            require_answer(exc)
            status, source = refusal_status(exc), exc
        else:
            status = require_answered_status(response.status, "an ACL request")
            source = response
            if 200 <= status < 300:
                return _AclOutcome("accepted", str(status), status)
        ## sabre/dav adds its version, exception class and message to DAV:error
        preconditions = [p for p in self._preconditions(source) if not p.startswith("{http://sabredav.org/ns}")]
        why = f"{status}" + (f" ({_local_names(preconditions)})" if preconditions else "")
        kind = "refused" if isinstance(status, int) and 400 <= status < 500 or status == "401/403" else "failed"
        return _AclOutcome(kind, why, status, tuple(preconditions))

    def _grant(self, state, href, privileges) -> _AclOutcome:
        """Add an entry granting ``privileges`` to ``href``.  Where it is
        refused for a conflict with the protected entries, as sabre/dav does
        where they are left out, it is asked again with them in."""
        entry = self._grant_entry(href, privileges)
        self._granted = True
        self._outstanding = state
        outcome = self._send_acl(state["url"], state["entries"] + [entry])
        if (
            outcome.kind == "refused"
            and "ace-conflict" in outcome.why
            and state["protected"]
            and not state["with_protected"]
        ):
            again = self._send_acl(state["url"], state["protected"] + state["entries"] + [entry])
            if again.kind == "accepted":
                state["with_protected"] = True
                state["entries"] = state["protected"] + state["entries"]
                return again
            return again._replace(why=f"{outcome.why} without the protected entries, {again.why} with them")
        return outcome

    @staticmethod
    def _refusal(outcome, granted):
        """The verdict on a grant of ``granted`` that was not accepted.  405
        and 501 say the method is not there; a 400, or a precondition about
        the request the tool built (section 8.1.1), may be the tool's fault,
        and says nothing either way."""
        named = [p for p in outcome.preconditions if p in _REQUEST_PRECONDITIONS]
        verb = "is refused" if outcome.kind == "refused" else "fails"
        said = f"an ACL request granting {granted} {verb} with {outcome.why}"
        if outcome.status in (405, 501):
            return {"support": "unsupported", "behaviour": said}
        if outcome.status == 400 or named:
            about = f"the precondition {_local_names(named)}" if named else "a 400"
            return {
                "support": "unknown",
                "behaviour": f"cannot test, {said}: {about} may be about the request the tool built, and does not "
                "say whether the server lets a client grant access",
            }
        if outcome.kind == "refused":
            return {"support": "unsupported", "behaviour": said}
        return {"support": "ungraceful", "behaviour": said}

    def _clean(self, state, hrefs, probes, before):
        """True where no entry names the second account and it is shut out
        as before; False where an entry or an access says otherwise; None
        where that cannot be told, for want of an answer"""
        try:
            found, _ = self._propfind(self.client, state["url"], "acl")
        except (DAVError, OSError):
            found = None
        ## An entry with an empty grant grants nothing (DAViCal keeps one)
        if found is not None and any(self._names(e, hrefs) and e.grant for e in _parse_acl(found)):
            return False
        checked = [probe() for name, probe in probes.items() if before.get(name) is False]
        if any(checked):
            return False
        if found is None or any(result is None for result in checked):
            return None
        return True

    def _put_back(self, state, hrefs, probes, before, outcome):
        """Take the grant away, and check it: True, False or None as ``_clean``"""
        if outcome is not None and outcome.kind == "refused" and self._clean(state, hrefs, probes, before):
            return True
        ## Section 8.1: an ACL request without the entry takes it away.  Where
        ## that answers success and the entry stays (DAViCal), it is sent with
        ## an empty grant: <grant/> breaks the DTD of section 5.5 on purpose,
        ## as DAViCal writes such entries itself.
        href = state["href"]
        ## A request without the entry that got no answer is sent once more:
        ## only its answer says whether the server keeps the entry.
        clean = kept = plain = None
        for empty_grant in (False, False, True):
            if plain is not None and not empty_grant:
                continue
            entries = state["entries"] + ([self._grant_entry(href, [])] if empty_grant else [])
            try:
                sent = self._send_acl(state["url"], entries)
            except (DAVError, OSError) as exc:
                logging.error("%s: putting the ACL of %s back failed: %s", self.WRITE, state["url"], exc)
                sent = None
            if not empty_grant:
                plain = sent
            clean = self._poll(lambda: self._clean(state, hrefs, probes, before))
            if clean:
                if empty_grant and kept and plain is not None:
                    if plain.kind == "accepted":
                        state["empty_grant"] = True
                    else:
                        state["revoke_refused"] = plain.why
                return True
            ## The empty grant is a quirk only where DAV:acl still shows the
            ## entry after the request without it; elsewhere it is still
            ## sent, for safety
            if not empty_grant:
                kept = self._in_acl(state["url"], hrefs)
        state["revoke_fault"] = self._revoke_fault(plain, sent, kept)
        return clean

    @staticmethod
    def _revoke_fault(plain, empty, kept=None):
        """What the server made of the requests that left the grant in place:
        ``plain`` without the entry, ``empty`` with an empty grant, either
        None for no answer; ``kept``, whether DAV:acl still showed the entry
        after ``plain``.  None where no answer says anything: that an empty
        grant is refused is no fault, as it breaks the DTD, and where it got
        no answer, whether it would have taken the entry away (DAViCal) is
        not known, unless the entry was gone from DAV:acl already."""
        if empty is None and kept is not False:
            return None
        if plain is not None and plain.kind != "accepted":
            return f"{'is refused' if plain.kind == 'refused' else 'fails'} with {plain.why}"
        if plain is not None or empty is not None and empty.kind == "accepted":
            return "does not take effect"
        return None

    def _restore(self, state, hrefs, probes, before, outcome=None):
        """Put the ACL back after a grant, and check it: True where it is
        back, False where the second account keeps its access, None where
        that could not be told.  Where it is not True, the calendar is
        deleted, or an error says it is left shared."""
        try:
            restored = self._put_back(state, hrefs, probes, before, outcome)
        except Exception as exc:
            logging.error(
                "%s: putting back the ACL of %s (%s) failed with %r; deleting the calendar",
                self.WRITE,
                self.CALENDAR_ID,
                state["url"],
                exc,
            )
            self._delete_shared(state)
            raise
        if restored:
            self._outstanding = None
            return True
        if restored is None:
            logging.error(
                "%s: whether the ACL of %s is back could not be checked (no answer); deleting the calendar",
                self.WRITE,
                state["url"],
            )
        else:
            logging.error(
                "%s: could not put back the ACL of %s: the second account %s keeps its access; deleting the calendar",
                self.WRITE,
                state["url"],
                sorted(hrefs),
            )
        self._delete_shared(state)
        return restored

    def _delete_shared(self, state):
        """Delete the calendar, which may be left shared"""
        sent = still_there = False
        try:
            ## wipe=False: by default caldav only empties the calendar where
            ## deleting one was not found to work, and it would stay shared
            self._cal.delete(wipe=False)
            sent = True
            if not self._poll(lambda: self._gone(state["url"])):
                still_there = True
                raise RuntimeError("the DELETE was answered with success, but the calendar is still there")
            self._deleted = True
        except BaseException as exc:  ## a Ctrl-C too must not leave it unsaid
            ## A check after the DELETE that got no answer, or was
            ## interrupted, says nothing about whether it worked;
            ## nor does a DELETE that got none, or was interrupted
            self._unconfirmed = sent and not still_there or unanswered(exc) or not isinstance(exc, Exception)
            how = "its deletion could not be confirmed" if self._unconfirmed else "it could not be deleted either"
            logging.error(
                "%s: THE CALENDAR %s (%s) MAY BE LEFT SHARED WITH %s: %s (%s). "
                "Remove the entry, or the calendar, by hand.",
                self.WRITE,
                self.CALENDAR_ID,
                state["url"],
                sorted(state["hrefs"]),
                how,
                str(exc) or type(exc).__name__,
            )
            self._left_shared = True
            if not isinstance(exc, Exception):
                raise

    def _gone(self, url) -> bool:
        """Whether a PROPFIND says that the calendar is not there.  Any other
        refusal, or a property that is missing, does not."""
        _, why = self._propfind(self.client, url, "acl")
        return why in (404, 410)

    def _write_probes(self, cal, event, found):
        second = self.checker.extra_principals[0]
        client = second.client
        href = self._principal_url(second)
        if href is None:
            self.set_feature(
                self.WRITE,
                self._unknown(
                    "the second account's DAV:principal-URL cannot be read, and an entry names it (section 4.2)"
                ),
            )
            return
        hrefs = {_href_path(href), _href_path(second.url)}
        if _href_path(getattr(self.checker.principal, "url", "")) in hrefs:
            self.set_feature(self.WRITE, self._unknown("the second account is the same principal as the first"))
            return
        tree = found["tree"]
        entries = _parse_acl(found["acl"])
        state = {
            "url": cal.url,
            ## Section 8.1: an ACL request replaces the entries that are
            ## neither protected nor inherited.  One naming the second account
            ## can only be a leftover of the tool, on its own calendar.
            "entries": [
                e.element for e in entries if not e.protected and not e.inherited and not self._names(e, hrefs)
            ],
            "protected": [e.element for e in entries if e.protected and not e.inherited],
            "href": href,
            "hrefs": hrefs,
            "with_protected": False,
            "empty_grant": False,
            "revoke_refused": None,
            ## What came of the requests that did not take a grant away
            "revoke_fault": None,
        }
        event_url = str(event.url)
        probes = {"read": lambda: self._reads(client, event_url)}
        if self.feature_check_result("freebusy-query"):
            probes["free-busy"] = lambda: self._free_busy(client, cal.url)
        before = {name: probe() for name, probe in probes.items()}

        privileges = tree.settable(DAV_READ) if DAV_READ in tree else [DAV_READ]
        ## SOGo has DAV:read abstract with nothing under it that is not: then
        ## DAV:read itself is asked for, and the answer says what it takes
        abstract = not privileges
        privileges = privileges or [DAV_READ]
        outcome = None
        try:
            outcome = self._grant(state, href, privileges)
            shown = after = content = None
            if outcome.kind == "accepted":
                shown = self._in_acl(state["url"], hrefs)
                if before["read"] is False:
                    after = self._poll(probes["read"])
                    if after:
                        content = self._shown(client, "GET", event_url)
        finally:
            restored = self._restore(state, hrefs, probes, before, outcome)
        if shown and self._acl_empty:
            self.set_feature(
                self.ACL,
                {
                    "support": "full",
                    "behaviour": "DAV:acl is empty: the owner's own privileges are in no entry, and a grant made "
                    "with the ACL method shows up in it",
                },
            )
        self._grade_write(outcome, state, shown, before["read"], after, restored, privileges, abstract, content)
        if outcome.kind != "accepted":
            return
        if not restored:
            self.set_feature(self.FREE_BUSY, self._unknown("the ACL could not be put back after the read grant"))
            return
        self._free_busy_probe(state, href, hrefs, probes, before, tree, client, event_url)

    def _in_acl(self, url, hrefs):
        """Whether DAV:acl names the second account; None where it can't be read"""
        try:
            found, _ = self._propfind(self.client, url, "acl")
        except (DAVError, OSError):
            return None
        if found is None:
            return None
        return any(self._names(e, hrefs) and e.grant for e in _parse_acl(found))

    def _not_restored(self, restored):
        """What came of the calendar, where ``_restore()`` answered False or None"""
        why = "the ACL could not be put back" if restored is False else "whether the ACL is back could not be told"
        if self._left_shared:
            how = "its deletion could not be confirmed" if self._unconfirmed else "the calendar could not be deleted"
            return f"; {why}, and {how}: it may be left shared"
        return f"; {why} (the calendar was deleted instead)"

    def _grade_write(self, outcome, state, shown, before, after, restored, privileges, abstract=False, content=None):
        granted = _local_names(privileges)
        if abstract:
            granted += " (abstract in the supported-privilege-set, with nothing under it that is not)"
        if outcome.kind != "accepted":
            verdict = self._refusal(outcome, granted)
            if not restored:
                verdict["behaviour"] += self._not_restored(restored)
            self.set_feature(self.WRITE, verdict)
            return
        notes = []
        if state["with_protected"]:
            notes.append(
                "accepted only with the protected entries repeated in it, which section 8.1 has a client leave out"
            )
        if state["empty_grant"]:
            notes.append(
                "an ACL request leaving the entry out is answered with success and keeps it, which section 8.1 "
                "has take it away; sending it with an empty grant does"
            )
        if state["revoke_refused"]:
            notes.append(
                f"an ACL request leaving the entry out is refused with {state['revoke_refused']}, while section 8.1 "
                "has it take the entry away; sending it with an empty grant does"
            )
        note = "".join(f"; {n}" for n in notes)
        if restored is None:
            write = self._unknown(
                f"a grant of {granted} is accepted, but whether an ACL request took it away again got no answer"
                f"{self._not_restored(restored)}"
            )
        elif not restored and not state["revoke_fault"]:
            write = self._unknown(
                f"a grant of {granted} is accepted, but whether an ACL request can take it away again is not "
                f"known, as one of them got no answer{self._not_restored(restored)}"
            )
        elif not restored:
            write = {
                "support": "broken",
                "behaviour": f"a grant of {granted} is accepted, but an ACL request taking it away again "
                f"{state['revoke_fault']}{note}{self._not_restored(restored)}",
            }
        elif shown or shown is None and after:
            unread = "" if shown else "; DAV:acl could not be read back after the grant"
            write = {"support": "quirk" if notes or abstract else "full"}
            if notes or abstract or unread:
                write["behaviour"] = f"a grant of {granted} is accepted{note}{unread}"
        elif shown is None:
            write = self._unknown("DAV:acl could not be read back after the grant")
        elif after:
            write = {
                "support": "quirk",
                "behaviour": f"a grant of {granted} is accepted and takes effect, but is not in the DAV:acl read back{note}",
            }
        elif after is False:
            write = {
                "support": "broken",
                "behaviour": f"a grant of {granted} is accepted, but is neither in the DAV:acl read back nor in effect{note}",
            }
        else:
            write = self._unknown("the grant is not in the DAV:acl read back, and whether it took effect is not known")
        self.set_feature(self.WRITE, write)
        if before:
            effective = self._unknown("the second account can read the calendar before any grant")
        elif before is None or after is None:
            effective = self._unknown("the second account's GET of the event got no answer")
        elif after and content:
            effective = {"support": "full"}
        elif after and content == []:
            effective = {
                "support": "broken",
                "behaviour": f"a grant of {granted} lets the second account GET only a placeholder of the event, "
                "without its SUMMARY, DESCRIPTION or LOCATION",
            }
        elif after:
            effective = self._unknown(
                "the second account's GET of the event worked once, and the next got no answer or no event"
            )
        else:
            effective = {
                "support": "unsupported",
                "behaviour": f"a grant of {granted} is accepted, but the second account still cannot read an event",
            }
        self.set_feature(self.EFFECTIVE, effective)

    def _free_busy_probe(self, state, href, hrefs, probes, before, tree, client, event_url):
        if "free-busy" not in probes:
            self.set_feature(self.FREE_BUSY, self._unknown("a free-busy-query does not work for the owner"))
            return
        if tree and READ_FREE_BUSY not in tree:
            self.set_feature(
                self.FREE_BUSY,
                {"support": "unsupported", "behaviour": "CALDAV:read-free-busy is not in the supported-privilege-set"},
            )
            return
        privileges = tree.settable(READ_FREE_BUSY) if READ_FREE_BUSY in tree else [READ_FREE_BUSY]
        cal_url = state["url"]
        earlier = self._leaked(self._exposure(client, cal_url, event_url))
        if earlier:
            self.set_feature(
                self.FREE_BUSY, self._unknown(f"the second account sees the event before any grant: {earlier}")
            )
            return
        outcome = None
        try:
            outcome = self._grant(state, href, privileges)
            busy = exposure = None
            if outcome.kind == "accepted":
                busy = self._poll(probes["free-busy"])
                exposure = self._exposure(client, cal_url, event_url)
        finally:
            restored = self._restore(state, hrefs, probes, before, outcome)
        if outcome is not None and restored is False and state["revoke_fault"]:
            ## Not put back: the grant took effect, whatever it was answered with
            if outcome.kind == "accepted":
                granted = "is accepted"
            else:
                verb = "is refused" if outcome.kind == "refused" else "fails"
                granted = f"{verb} with {outcome.why}, but takes effect"
            self.record_worse(
                self.WRITE,
                {
                    "support": "broken",
                    "behaviour": f"a grant of read-free-busy alone {granted}, but an ACL request taking it away "
                    f"again {state['revoke_fault']}{self._not_restored(restored)}",
                },
            )
        self.set_feature(self.FREE_BUSY, self._grade_free_busy(outcome, before, busy, exposure, restored, state))

    def _grade_free_busy(self, outcome, before, busy, exposure, restored, state):
        if outcome.kind != "accepted":
            verdict = self._refusal(outcome, "read-free-busy alone")
            if not restored:
                verdict["behaviour"] += self._not_restored(restored)
            return verdict
        leaked = self._leaked(exposure)
        channels = exposure["channels"]
        placeholders = [c for c, fields in channels.items() if isinstance(fields, list) and not fields]
        unanswered = [c for c, fields in channels.items() if fields is None] + exposure["unanswered"]
        if leaked:
            verdict = {
                "support": "broken",
                "behaviour": f"a grant of read-free-busy alone shows the second account the event: {leaked}",
            }
        elif before["free-busy"]:
            verdict = self._unknown(
                "the second account gets the busy time before any grant (nothing of the event shows after it)"
            )
        elif before["free-busy"] is None:
            verdict = self._unknown("the second account's free-busy-query got no answer before the grant")
        elif unanswered:
            verdict = self._unknown(
                f"some of the second account's requests for the event got no answer: {', '.join(unanswered)}"
            )
        elif busy:
            verdict = {"support": "full"}
            if placeholders:
                verdict["behaviour"] = (
                    f"the second account gets a placeholder of the event, none of its data, through "
                    f"{' and '.join(placeholders)}"
                )
        elif busy is False:
            verdict = {
                "support": "unsupported",
                "behaviour": "a grant of read-free-busy alone is accepted, but the second account still gets "
                "no busy time for the event",
            }
        else:
            verdict = self._unknown("the second account's free-busy-query got no answer")
        if restored is None:
            verdict = self._unknown(
                f"whether the read-free-busy grant was taken away again got no answer{self._not_restored(restored)}"
            )
        elif not restored:
            verdict = dict(verdict, behaviour=(verdict.get("behaviour") or "works") + self._not_restored(restored))
        return verdict
