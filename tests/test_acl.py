"""RFC 3744 (WebDAV ACL) on a calendar: the properties a client reads, and
whether a grant to a second account with the ACL method works.

The server shapes are those seen on the docker servers on 2026-12-09: sabre/dav
(Baikal, Nextcloud, Davis) with every entry protected and the ACL method
refused, SOGo with an abstract DAV:read, Stalwart with an empty DAV:acl,
DAViCal with an empty grant, Ox without DAV:owner, Zimbra with an empty
supported-privilege-set, Bedework without acl-restrictions.
"""

## DISCLAIMER: those tests are AI-generated

import logging
import re
from unittest.mock import Mock
from xml.sax.saxutils import escape as xml_escape

import pytest
from caldav.collection import Calendar
from caldav.compatibility_hints import FeatureSet
from caldav.lib.error import AuthorizationError, DAVError, DeleteError, NotFoundError
from caldav.lib.url import URL
from lxml import etree

from caldav_server_tester.checks import CheckAcl

D = "{DAV:}"
C = "{urn:ietf:params:xml:ns:caldav}"
HOST = "http://caldav.example.com"
OWNER_PRINCIPAL = f"{HOST}/principals/alice/"
CAL = f"{HOST}/calendars/alice/csc_acl_probe/"
EVENT_PATH = "/calendars/alice/csc_acl_probe/csc_acl_probe_event.ics"
EVENT = f"{HOST}{EVENT_PATH}"
USER_CAL = f"{HOST}/calendars/alice/personal/"
B_URL = f"{HOST}/principals/users/bob/"
## What bob's DAV:principal-URL says: another URL than the one the client has
B_HREF = "/principals/bob/"

NS = 'xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav" xmlns:S="http://example.com/ns/sogo"'

SABRE_TREE = (
    "<D:supported-privilege><D:privilege><D:all/></D:privilege>"
    "<D:supported-privilege><D:privilege><D:read/></D:privilege>"
    "<D:supported-privilege><D:privilege><D:read-acl/></D:privilege></D:supported-privilege>"
    "<D:supported-privilege><D:privilege><D:read-current-user-privilege-set/></D:privilege></D:supported-privilege>"
    "<D:supported-privilege><D:privilege><C:read-free-busy/></D:privilege></D:supported-privilege>"
    "</D:supported-privilege>"
    "<D:supported-privilege><D:privilege><D:write/></D:privilege>"
    "<D:supported-privilege><D:privilege><D:write-content/></D:privilege></D:supported-privilege>"
    "<D:supported-privilege><D:privilege><D:bind/></D:privilege></D:supported-privilege>"
    "</D:supported-privilege>"
    "</D:supported-privilege>"
)
## DAV:all, DAV:read and DAV:write abstract, with private privileges under them
ABSTRACT_READ_TREE = (
    "<D:supported-privilege><D:privilege><D:all/></D:privilege><D:abstract/>"
    "<D:supported-privilege><D:privilege><D:read/></D:privilege><D:abstract/>"
    "<D:supported-privilege><D:privilege><S:viewwhole-public-records/></D:privilege></D:supported-privilege>"
    "<D:supported-privilege><D:privilege><S:viewwhole-private-records/></D:privilege></D:supported-privilege>"
    "<D:supported-privilege><D:privilege><C:read-free-busy/></D:privilege></D:supported-privilege>"
    "</D:supported-privilege>"
    "<D:supported-privilege><D:privilege><D:write/></D:privilege><D:abstract/>"
    "<D:supported-privilege><D:privilege><S:modify-public-records/></D:privilege></D:supported-privilege>"
    "</D:supported-privilege>"
    "</D:supported-privilege>"
)
## SOGo: DAV:read is abstract with nothing under it but an abstract privilege,
## read-free-busy sits beside it
SOGO_TREE = (
    "<D:supported-privilege><D:privilege><D:all/></D:privilege><D:abstract/>"
    "<D:supported-privilege><D:privilege><D:read/></D:privilege><D:abstract/>"
    "<D:supported-privilege><D:privilege><D:read-current-user-privilege-set/></D:privilege><D:abstract/>"
    "</D:supported-privilege></D:supported-privilege>"
    "<D:supported-privilege><D:privilege><C:read-free-busy/></D:privilege></D:supported-privilege>"
    "<D:supported-privilege><D:privilege><D:write/></D:privilege><D:abstract/>"
    "<D:supported-privilege><D:privilege><D:write-content/></D:privilege></D:supported-privilege>"
    "</D:supported-privilege>"
    "</D:supported-privilege>"
)
OWNER_ACE = (
    "<D:ace><D:principal><D:href>/principals/alice/</D:href></D:principal>"
    "<D:grant><D:privilege><D:all/></D:privilege></D:grant><D:protected/></D:ace>"
)
## An entry inherited from the parent, which an ACL request must leave out
INHERITED_ACE = (
    "<D:ace><D:principal><D:all/></D:principal>"
    "<D:grant><D:privilege><C:read-free-busy/></D:privilege></D:grant>"
    "<D:inherited><D:href>/calendars/alice/</D:href></D:inherited></D:ace>"
)
## A stored entry that is neither protected nor inherited, which a restore must keep
OTHER_ACE = (
    "<D:ace><D:principal><D:href>/principals/carol/</D:href></D:principal>"
    "<D:grant><D:privilege><D:read/></D:privilege></D:grant></D:ace>"
)
READ_LEAVES = {
    "{http://example.com/ns/sogo}viewwhole-public-records",
    "{http://example.com/ns/sogo}viewwhole-private-records",
}


def _multistatus(href, prop, status="200 OK"):
    xml = (
        f'<?xml version="1.0"?><D:multistatus {NS}><D:response><D:href>{href}</D:href>'
        f"<D:propstat><D:prop>{prop}</D:prop><D:status>HTTP/1.1 {status}</D:status></D:propstat>"
        "</D:response></D:multistatus>"
    )
    return Mock(status=207, tree=etree.fromstring(xml.encode()), raw=xml)


def _plain(status, raw="", tree=None):
    return Mock(status=status, tree=tree, raw=raw)


def _privileges(container):
    return {child.tag for privilege in container.iter(f"{D}privilege") for child in privilege}


class FakeAclServer:
    """One calendar, its owner and a second account (bob).

    ``props`` overrides the XML inside a property; a value of None makes it
    missing (404 in the propstat), ``refused`` lists the properties a PROPFIND
    is refused for (403).  ``acl_method``: accept, sabre (409 without the
    protected entries, then 403), need-protected (409 without them, accepted
    with them), refuse (403), recognized (403 with the recognized-principal
    precondition), 400, 405, 500, 501, sticky (accepts a grant, but no request
    takes it away again), sticky-fb (as sticky, for a grant of read-free-busy
    alone), davical (an entry left out of a request stays, one sent with an
    empty grant grants nothing).  ``show``: an accepted entry is in DAV:acl
    read back; ``effective``: it lets bob in; ``revoke_lag``: how many reads
    of DAV:acl a revoke takes to show and take effect.  ``empty_acl``: DAV:acl
    lists no entry but bob's; ``inherited``: it lists an inherited entry.
    ``read_mode``: what a DAV:read grant shows bob, the event (full), a
    placeholder, or the event once and then nothing (once).  ``fb_mode``: what
    read-free-busy alone shows bob besides the busy time: none (every other
    request refused), reads (the whole event), placeholder (a "Busy"
    placeholder, and a text-match runs on it), alarm_oracle (the placeholder on
    GET; the REPORTs add the VALARM, and a text-match runs on the real
    event), oracle (placeholders, but a text-match runs on the real event),
    unfiltered (placeholders, and a text-match matches anything), href (GET
    refused, a REPORT names the event's href with its data refused),
    get-unanswered (placeholders, the GET answered 502), text-unanswered
    (placeholders, a text-match answered 500), error (500 to everything).
    ``fb_empty``: a free-busy-query answers a VFREEBUSY without a period.
    ``leak_before``: the REPORTs show the VALARM before any grant.
    ``get_unanswered_after_revoke``: bob's GET answers 502 once a grant was
    taken away.  ``acl_explode_at``: the n-th PROPFIND for DAV:acl raises a
    ValueError, an error of the client.  Errors of the ACL method listed in
    ``unanswered`` come after the request took effect.  ``revoke_fails``: how
    each ACL request leaving bob's entry out, or sending it empty, fails, in
    order, before it takes effect: unanswered (502), refused (403) or
    interrupted (Ctrl-C), or ok for one that goes through as without
    ``revoke_fails``; ones after the last succeed.  ``after_delete``: what
    a PROPFIND of the calendar answers after its DELETE: a status, or missing
    (it is still there, without the property).  ``grant_status``: what a grant
    that takes effect is answered with.
    """

    def __init__(
        self,
        tree=SABRE_TREE,
        cups="<D:privilege><D:read/></D:privilege><D:privilege><D:write/></D:privilege>",
        acl_extra="",
        props=None,
        refused=(),
        acl_method="accept",
        show=True,
        effective=True,
        readable_before=False,
        fb_before=False,
        fb_mode="none",
        fb_works=True,
        read_mode="full",
        leak_before=False,
        unanswered=(),
        revoke_lag=0,
        empty_acl=False,
        inherited=False,
        fb_empty=False,
        get_unanswered_after_revoke=False,
        acl_explode_at=None,
        revoke_fails=(),
        after_delete=404,
        grant_status=200,
    ):
        self.tree, self.cups, self.acl_extra = tree, cups, acl_extra
        self.props = props or {}
        self.refused = set(refused)
        self.acl_method, self.show, self.effective = acl_method, show, effective
        self.readable_before, self.fb_before, self.fb_mode, self.fb_works = (
            readable_before,
            fb_before,
            fb_mode,
            fb_works,
        )
        self.read_mode, self.leak_before = read_mode, leak_before
        self.revoke_lag, self.empty_acl, self.inherited, self.fb_empty = revoke_lag, empty_acl, inherited, fb_empty
        self.get_unanswered_after_revoke, self.acl_explode_at = get_unanswered_after_revoke, acl_explode_at
        self.revoke_fails = list(revoke_fails)
        self.after_delete, self.grant_status = after_delete, grant_status
        self.deleted = False
        self.lagging = None  ## [privileges, reads left] of a revoke not in effect yet
        self.revoked = False
        self.acl_reads = 0
        self.reads_shown = 0
        self.headers = []
        self.cal = None
        self.stored = None  ## the iCalendar data of the probe event
        self.unanswered = set(unanswered)
        self.b_entry = None  ## the privileges of a stored entry naming bob, None for none
        self.stored_other = bool(acl_extra)
        self.acl_bodies = []
        self.requests = []

    ## the properties
    def _prop(self, name):
        if name in self.props:
            return self.props[name]
        if name == "current-user-privilege-set":
            return f"<D:current-user-privilege-set>{self.cups}</D:current-user-privilege-set>"
        if name == "acl":
            bob = ""
            if (self.b_entry is not None or self.lagging) and self.show:
                privs = "".join(f"<D:privilege><{_prefixed(p)}/></D:privilege>" for p in sorted(self.granted))
                bob = f"<D:ace><D:principal><D:href>{B_HREF}</D:href></D:principal><D:grant>{privs}</D:grant></D:ace>"
            if self.lagging:
                self.lagging[1] -= 1
                if self.lagging[1] <= 0:
                    self.lagging = None
            other = OTHER_ACE if self.stored_other else ""
            inherited = INHERITED_ACE if self.inherited else ""
            owner = "" if self.empty_acl else OWNER_ACE
            return f"<D:acl>{owner}{inherited}{other}{bob}</D:acl>"
        if name == "owner":
            return "<D:owner><D:href>/principals/alice/</D:href></D:owner>"
        if name == "supported-privilege-set":
            return f"<D:supported-privilege-set>{self.tree}</D:supported-privilege-set>"
        if name == "acl-restrictions":
            return "<D:acl-restrictions><D:grant-only/><D:no-invert/></D:acl-restrictions>"
        if name == "principal-URL":
            return f"<D:principal-URL><D:href>{B_HREF}</D:href></D:principal-URL>"
        raise AssertionError(name)

    def _propfind(self, url, body):
        root = etree.fromstring(body.encode())
        [prop] = root.findall(f"{D}prop")
        [asked] = list(prop)
        name = etree.QName(asked).localname
        if name == "acl":
            self.acl_reads += 1
            if self.acl_explode_at is not None and self.acl_reads >= self.acl_explode_at:
                raise ValueError("the client failed on the answer")
        if name in self.unanswered:
            raise DAVError(url=url, reason="Bad Gateway", status=502)
        if name in self.refused:
            raise AuthorizationError(url=url, reason="Forbidden", status=403)
        value = self._prop(name)
        if value is None:
            return _multistatus(url, f"<D:{name}/>", "404 Not Found")
        return _multistatus(url, value)

    ## the ACL method
    def _acl(self, url, body):
        assert url == CAL, f"an ACL request to {url}, not the probe calendar"
        self.acl_bodies.append(body)
        root = etree.fromstring(body.encode())
        aces = root.findall(f"{D}ace")
        with_protected = any(ace.find(f"{D}protected") is not None for ace in aces)
        method = self.acl_method
        if method in ("sabre", "need-protected") and not with_protected:
            raise_tree = etree.fromstring(b'<D:error xmlns:D="DAV:"><D:no-ace-conflict/></D:error>')
            return _plain(409, "<D:error/>", raise_tree)
        if method in ("sabre", "refuse"):
            raise AuthorizationError(url=url, reason="Forbidden", status=403)
        if method == "recognized":
            raise_tree = etree.fromstring(b'<D:error xmlns:D="DAV:"><D:recognized-principal/></D:error>')
            return _plain(403, "<D:error/>", raise_tree)
        if method in ("400", "405", "500", "501"):
            return _plain(int(method))
        bob = None
        other = False
        for ace in aces:
            href = ace.find(f"{D}principal/{D}href")
            if href is not None and href.text == B_HREF:
                bob = (bob or set()) | _privileges(ace.find(f"{D}grant"))
            if href is not None and href.text == "/principals/carol/":
                other = True
        if self.stored_other:
            assert other, "the entry that was there before the probe was dropped"
        if self.granted and not bob and self.revoke_fails:
            how = self.revoke_fails.pop(0)
            if how == "interrupted":
                raise KeyboardInterrupt
            if how == "unanswered":
                raise DAVError(url=url, reason="Bad Gateway", status=502)
            if how != "ok":
                raise AuthorizationError(url=url, reason="Forbidden", status=403)
        sticky = method == "sticky" or method == "sticky-fb" and self.granted == {f"{C}read-free-busy"}
        if (sticky or method == "davical") and bob is None or sticky and not bob:
            return self._answer()
        if self.granted and not bob:
            self.revoked = True
            if self.revoke_lag:
                self.lagging = [set(self.granted), self.revoke_lag]
        self.b_entry = bob
        if bob and self.grant_status != 200:
            return _plain(self.grant_status)
        return self._answer()

    def _answer(self):
        """An ACL request took effect: 200, or no answer"""
        if "ACL" in self.unanswered:
            raise DAVError(url=CAL, reason="Bad Gateway", status=502)
        return _plain(200)

    @property
    def granted(self):
        """The privileges bob holds through a stored entry"""
        if self.lagging:
            return self.lagging[0]
        return self.b_entry or set()

    def store(self, ical):
        self.stored = ical
        return Mock(url=EVENT)

    ## what bob can do
    def _bob_view(self):
        """What bob sees of the event: full, placeholder, alarm_oracle, oracle,
        unfiltered, error, or None for nothing"""
        if self.readable_before:
            return "full"
        if self.leak_before and not self.granted:
            return "alarm_oracle"
        if not self.effective:
            return None
        if "{DAV:}read" in self.granted or READ_LEAVES <= self.granted:
            if self.read_mode == "once":
                self.reads_shown += 1
                return "full" if self.reads_shown == 1 else None
            return self.read_mode
        if f"{C}read-free-busy" in self.granted:
            return {"none": None, "reads": "full"}.get(self.fb_mode, self.fb_mode)
        return None

    def _bob_free_busy(self):
        if self.fb_before:
            return True
        if not self.effective or not self.fb_works:
            return False
        if self.fb_mode == "error" and f"{C}read-free-busy" in self.granted:
            return None
        return bool(self.granted & {"{DAV:}read", f"{C}read-free-busy"} or READ_LEAVES <= self.granted)

    def _shown_data(self, view):
        if view == "full":
            return self.stored
        placeholder = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\nUID:csc_acl_probe_event\r\n"
            "SUMMARY:Busy\r\nCLASS:CONFIDENTIAL\r\n"
        )
        if view == "alarm_oracle":
            placeholder += re.search(r"BEGIN:VALARM.*END:VALARM\r\n", self.stored, re.S).group(0)
        return placeholder + "END:VEVENT\r\nEND:VCALENDAR\r\n"

    def _text_match(self, view, body):
        root = etree.fromstring(body.encode())
        prop_filter = next(root.iter(f"{C}prop-filter"))
        name, text = prop_filter.get("name"), prop_filter.find(f"{C}text-match").text
        if view == "unfiltered":
            return True
        data = self.stored if view in ("full", "alarm_oracle", "oracle") else self._shown_data(view)
        data = re.sub(r"\r?\n[ \t]", "", data)
        return any(re.match(rf"{name}[;:]", line) and text.lower() in line.lower() for line in data.splitlines())

    def _bob_report(self, body):
        if "free-busy-query" in body:
            busy = self._bob_free_busy()
            if busy is None:
                return _plain(500)
            if busy:
                start = re.search(r"DTSTART:(\S+)", self.stored).group(1)
                end = re.search(r"DTEND:(\S+)", self.stored).group(1)
                period = "" if self.fb_empty else f"FREEBUSY:{start}/{end}\r\n"
                return _plain(200, f"BEGIN:VCALENDAR\r\nBEGIN:VFREEBUSY\r\n{period}END:VFREEBUSY\r\nEND:VCALENDAR\r\n")
            raise AuthorizationError(url=CAL, reason="Forbidden", status=403)
        view = self._bob_view()
        if view is None:
            raise AuthorizationError(url=CAL, reason="Forbidden", status=403)
        if view == "error" or view == "text-unanswered" and "text-match" in body:
            return _plain(500)
        if view == "href":
            ## Stalwart: the event's href, its calendar-data refused
            xml = (
                f'<?xml version="1.0"?><D:multistatus {NS}><D:response><D:href>{EVENT_PATH}</D:href>'
                "<D:propstat><D:prop><C:calendar-data/></D:prop><D:status>HTTP/1.1 403 Forbidden</D:status>"
                "</D:propstat></D:response></D:multistatus>"
            )
            return Mock(status=207, tree=etree.fromstring(xml.encode()), raw=xml)
        if "text-match" in body:
            hit = self._text_match(view, body)
            prop = '<D:getetag>"1"</D:getetag>'
        else:
            assert "calendar-multiget" in body or "calendar-query" in body, body
            hit = True
            prop = f"<C:calendar-data>{xml_escape(self._shown_data(view))}</C:calendar-data>"
        responses = (
            f"<D:response><D:href>{EVENT_PATH}</D:href><D:propstat><D:prop>{prop}</D:prop>"
            "<D:status>HTTP/1.1 200 OK</D:status></D:propstat></D:response>"
            if hit
            else ""
        )
        xml = f'<?xml version="1.0"?><D:multistatus {NS}>{responses}</D:multistatus>'
        return Mock(status=207, tree=etree.fromstring(xml.encode()), raw=xml)

    def request(self, who, url, method="GET", body="", headers=None):
        self.requests.append((who, method, url))
        self.headers.append((who, method, dict(headers or {})))
        if self.deleted and url == CAL:
            if self.after_delete == "missing":
                return _multistatus(url, "<D:acl/>", "404 Not Found")
            if self.after_delete == 403:
                raise AuthorizationError(url=url, reason="Forbidden", status=403)
            if self.after_delete == 404:
                raise NotFoundError(url=url, reason="Not Found", status=404)
            return _plain(self.after_delete)
        if method == "PROPFIND":
            return self._propfind(url, body)
        if method == "ACL":
            assert who == "owner"
            return self._acl(url, body)
        if who == "bob" and method == "GET":
            assert url == EVENT
            view = self._bob_view()
            if view == "get-unanswered" or self.get_unanswered_after_revoke and self.revoked:
                raise DAVError(url=url, reason="Bad Gateway", status=502)
            if view == "error":
                return _plain(500)
            if view == "href":
                raise AuthorizationError(url=url, reason="Forbidden", status=403)
            if view is not None:
                return _plain(200, self._shown_data("full" if view == "full" else "placeholder"))
            raise AuthorizationError(url=url, reason="Forbidden", status=403)
        if who == "bob" and method == "REPORT":
            assert url == CAL, url
            return self._bob_report(body)
        raise AssertionError(f"unexpected {method} {url} by {who}")


def _prefixed(clark):
    ns, local = clark[1:].split("}")
    prefix = {"DAV:": "D", "urn:ietf:params:xml:ns:caldav": "C", "http://example.com/ns/sogo": "S"}[ns]
    return f"{prefix}:{local}"


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    monkeypatch.setattr(CheckAcl, "EFFECT_WAITS", ())


def _run(
    server=None,
    *,
    second=True,
    create=True,
    freebusy=True,
    delete_fails=False,
    delete_calendar="full",
    real_calendar=False,
):
    server = server or FakeAclServer()
    owner = Mock()
    owner.request.side_effect = lambda *a, **k: server.request("owner", *a, **k)
    bob = Mock()
    bob.request.side_effect = lambda *a, **k: server.request("bob", *a, **k)
    cal = Mock(url=CAL)
    cal.add_event.side_effect = lambda ical, *a, **k: server.store(ical)
    server.cal = cal

    def delete(*args, wipe=None):
        ## delete_fails: True for a refusal, "silent" for a success that is none, "interrupted" for a Ctrl-C,
        ## "unanswered" for a 502 after the server deleted it
        server.requests.append(("owner", "DELETE", CAL))
        if delete_fails == "interrupted":
            raise KeyboardInterrupt
        if delete_fails == "unanswered":
            server.deleted = True
            raise DAVError(url=CAL, reason="Bad Gateway", status=502)
        if delete_fails is True:
            raise DeleteError(url=CAL, reason="Forbidden", status=403)
        server.deleted = not delete_fails
        return Mock(status=204)

    cal.delete.side_effect = delete
    if real_calendar:
        ## caldav's own delete(), which may only empty the calendar
        owner.is_async_client = False
        owner.url = URL.objectify(HOST)
        owner.features = FeatureSet({"delete-calendar": {"support": delete_calendar}})
        owner.delete.side_effect = delete
        real = Calendar(client=owner, url=CAL)
        real.search = real.get_events = lambda *a, **k: []
        cal.delete.side_effect = real.delete
    principal = Mock(url=OWNER_PRINCIPAL)
    principal.calendars.return_value = []
    principal.make_calendar.return_value = cal
    owner.principal.return_value = principal
    checker = Mock()
    checker._client_obj = owner
    checker.principal = principal
    checker.calendar = Mock(url=USER_CAL)
    checker.extra_principals = [Mock(url=B_URL, client=bob)] if second else []
    checker.debug_mode = None
    checker._features_checked = FeatureSet(
        {
            "create-calendar": {"support": "full" if create else "unsupported"},
            "delete-calendar": {"support": delete_calendar},
            "freebusy-query": {"support": "full" if freebusy else "ungraceful"},
        }
    )
    checker.features_checked = checker._features_checked
    check = CheckAcl(checker)
    check.expected_features = FeatureSet()
    checker.server, checker.cal, checker.check = server, cal, check
    check._run_check()
    return checker


def _verdict(checker, feature):
    return checker._features_checked.is_supported(feature, return_type=dict)


def _support(checker, feature):
    return checker._features_checked.is_supported(feature, str)


## The properties


def test_sabre_like_properties_are_all_there():
    checker = _run(second=False)
    for feature in (
        "acl.current-user-privilege-set",
        "acl.read",
        "acl.owner",
        "acl.supported-privilege-set",
        "acl.acl-restrictions",
    ):
        assert _support(checker, feature) == "full", feature
    assert _verdict(checker, "acl.acl-restrictions")["values"] == ["grant-only", "no-invert"]


def test_the_read_probes_run_on_a_calendar_of_the_tools_own():
    checker = _run(second=False)
    assert {url for _, method, url in checker.server.requests if method == "PROPFIND"} == {CAL}
    checker.cal.delete.assert_called()


def test_without_a_calendar_of_its_own_the_test_calendar_is_only_read():
    checker = _run(create=False)
    assert _support(checker, "acl.current-user-privilege-set") == "full"
    assert not checker.server.acl_bodies
    assert {url for _, method, url in checker.server.requests if method == "PROPFIND"} == {USER_CAL}
    assert _support(checker, "acl.write") == "unknown"
    checker.calendar.delete.assert_not_called()


def test_privileges_missing_are_unsupported():
    checker = _run(FakeAclServer(props={"current-user-privilege-set": None}), second=False)
    assert _support(checker, "acl.current-user-privilege-set") == "unsupported"


def test_an_owner_without_write_is_broken():
    checker = _run(FakeAclServer(cups="<D:privilege><D:read/></D:privilege>"), second=False)
    verdict = _verdict(checker, "acl.current-user-privilege-set")
    assert verdict["support"] == "broken"
    assert "write" in verdict["behaviour"]


def test_an_empty_privilege_set_is_broken():
    checker = _run(FakeAclServer(cups=""), second=False)
    assert _support(checker, "acl.current-user-privilege-set") == "broken"


def test_dav_all_alone_is_read_and_write():
    """Section 5.4 wants the aggregate's contents listed too; Baikal leaves out DAV:all"""
    checker = _run(FakeAclServer(cups="<D:privilege><D:all/></D:privilege>"), second=False)
    assert _support(checker, "acl.current-user-privilege-set") == "full"


def test_an_aggregate_from_the_tree_counts():
    """write-content alone is the right to change the objects"""
    cups = "<D:privilege><D:read/></D:privilege><D:privilege><D:write-content/></D:privilege>"
    checker = _run(FakeAclServer(cups=cups), second=False)
    assert _support(checker, "acl.current-user-privilege-set") == "full"


def test_the_leaves_of_an_abstract_read_count_as_read():
    """SOGo"""
    cups = (
        "<D:privilege><S:viewwhole-public-records/></D:privilege>"
        "<D:privilege><S:viewwhole-private-records/></D:privilege>"
        "<D:privilege><S:modify-public-records/></D:privilege>"
    )
    checker = _run(FakeAclServer(tree=ABSTRACT_READ_TREE, cups=cups), second=False)
    assert _support(checker, "acl.current-user-privilege-set") == "full"


def test_private_privileges_only_without_a_tree_is_unknown():
    cups = "<D:privilege><S:viewwhole-public-records/></D:privilege>"
    checker = _run(FakeAclServer(cups=cups, props={"supported-privilege-set": None}), second=False)
    assert _support(checker, "acl.current-user-privilege-set") == "unknown"


def test_an_empty_acl_is_full_where_a_grant_shows_up_in_it():
    """Stalwart: the owner's privileges are in no entry, and a grant shows up"""
    checker = _run(FakeAclServer(empty_acl=True))
    verdict = _verdict(checker, "acl.read")
    assert verdict["support"] == "full"
    assert "empty" in verdict["behaviour"]


def test_an_empty_acl_alone_is_unknown():
    """Without a grant showing up in it, an empty DAV:acl may be a stub"""
    checker = _run(FakeAclServer(props={"acl": "<D:acl/>"}), second=False)
    verdict = _verdict(checker, "acl.read")
    assert verdict["support"] == "unknown"
    assert "empty" in verdict["behaviour"]


def test_an_empty_acl_where_the_grant_is_refused_is_unknown():
    """Zimbra"""
    checker = _run(FakeAclServer(empty_acl=True, acl_method="refuse"))
    assert _support(checker, "acl.read") == "unknown"


def test_comments_in_privileges_are_skipped():
    cups = "<D:privilege><!-- all of it --><D:read/></D:privilege><D:privilege><D:write/></D:privilege>"
    acl = "<D:acl><D:ace><D:principal><D:href>/principals/alice/</D:href></D:principal><D:grant><D:privilege><!-- x --><D:all/></D:privilege></D:grant></D:ace></D:acl>"
    checker = _run(FakeAclServer(cups=cups, props={"acl": acl}), second=False)
    assert _support(checker, "acl.current-user-privilege-set") == "full"
    assert _support(checker, "acl.read") == "full"


def test_a_tree_of_private_privileges_only_counts_as_no_tree():
    tree = "<D:supported-privilege><D:privilege><S:viewwhole-public-records/></D:privilege></D:supported-privilege>"
    cups = "<D:privilege><S:viewwhole-public-records/></D:privilege>"
    checker = _run(FakeAclServer(tree=tree, cups=cups), second=False)
    assert _support(checker, "acl.current-user-privilege-set") == "unknown"


def test_a_privilege_under_itself_does_not_loop():
    tree = (
        "<D:supported-privilege><D:privilege><D:read/></D:privilege><D:abstract/>"
        "<D:supported-privilege><D:privilege><D:read/></D:privilege><D:abstract/></D:supported-privilege>"
        "</D:supported-privilege>"
    )
    checker = _run(FakeAclServer(tree=tree))
    assert _support(checker, "acl.write") in ("full", "quirk", "unsupported")


def test_a_missing_acl_is_unsupported():
    checker = _run(FakeAclServer(props={"acl": None}), second=False)
    assert _support(checker, "acl.read") == "unsupported"


def test_an_empty_grant_is_tolerated():
    """DAViCal grants 'authenticated' nothing at all, a DTD violation"""
    acl = f"<D:acl>{OWNER_ACE}<D:ace><D:principal><D:authenticated/></D:principal><D:grant/></D:ace></D:acl>"
    checker = _run(FakeAclServer(props={"acl": acl}), second=False)
    assert _support(checker, "acl.read") == "full"


def test_self_on_a_calendar_is_tolerated():
    """SOGo, Cyrus: DAV:self matches only on principals (section 5.5.1)"""
    acl = "<D:acl><D:ace><D:principal><D:self/></D:principal><D:grant><D:privilege><D:all/></D:privilege></D:grant></D:ace></D:acl>"
    checker = _run(FakeAclServer(props={"acl": acl}), second=False)
    assert _support(checker, "acl.read") == "full"


def test_an_owner_property_written_as_an_href_is_a_quirk():
    """sabre/dav, on principal resources only: the owner entry comes back as
    <href>/dav/{DAV:}owner/</href>; no server does it on a calendar"""
    acl = (
        "<D:acl><D:ace><D:principal><D:href>/dav/{DAV:}owner/</D:href></D:principal>"
        "<D:grant><D:privilege><D:all/></D:privilege></D:grant><D:protected/></D:ace></D:acl>"
    )
    checker = _run(FakeAclServer(props={"acl": acl}), second=False)
    verdict = _verdict(checker, "acl.read")
    assert verdict["support"] == "quirk"
    assert "{DAV:}owner" in verdict["behaviour"]


def test_a_missing_owner_is_unsupported():
    """Ox"""
    checker = _run(FakeAclServer(props={"owner": None}), second=False)
    assert _support(checker, "acl.owner") == "unsupported"


def test_an_empty_owner_is_unsupported():
    checker = _run(FakeAclServer(props={"owner": "<D:owner/>"}), second=False)
    assert _support(checker, "acl.owner") == "unsupported"


def test_an_owner_elsewhere_is_noted():
    owner = "<D:owner><D:href>/principals/somebody-else/</D:href></D:owner>"
    checker = _run(FakeAclServer(props={"owner": owner}), second=False)
    verdict = _verdict(checker, "acl.owner")
    assert verdict["support"] == "full"
    assert "somebody-else" in verdict["behaviour"]


def test_an_empty_supported_privilege_set_is_unsupported():
    """Zimbra"""
    checker = _run(FakeAclServer(props={"supported-privilege-set": "<D:supported-privilege-set/>"}), second=False)
    assert _support(checker, "acl.supported-privilege-set") == "unsupported"


def test_an_abstract_read_is_noted():
    checker = _run(FakeAclServer(tree=ABSTRACT_READ_TREE), second=False)
    verdict = _verdict(checker, "acl.supported-privilege-set")
    assert verdict["support"] == "full"
    assert "abstract" in verdict["behaviour"]


def test_missing_restrictions_are_unsupported():
    """Bedework"""
    checker = _run(FakeAclServer(props={"acl-restrictions": None}), second=False)
    assert _support(checker, "acl.acl-restrictions") == "unsupported"


def test_no_restrictions_at_all_is_full():
    """CCS returns the property empty"""
    checker = _run(FakeAclServer(props={"acl-restrictions": "<D:acl-restrictions/>"}), second=False)
    assert _verdict(checker, "acl.acl-restrictions") == {"support": "full", "values": []}


def test_a_refused_propfind_is_ungraceful():
    checker = _run(FakeAclServer(refused={"acl"}), second=False)
    assert _support(checker, "acl.read") == "ungraceful"
    assert _support(checker, "acl.owner") == "full"


def test_no_answer_ends_the_check_and_still_removes_the_calendar():
    server = FakeAclServer(unanswered={"owner"})
    with pytest.raises(DAVError):
        _run(server, second=False)
    assert not server.acl_bodies
    server.cal.delete.assert_called()


## Writing


def _granted_privileges(body):
    root = etree.fromstring(body.encode())
    for ace in root.findall(f"{D}ace"):
        href = ace.find(f"{D}principal/{D}href")
        if href is not None and href.text == B_HREF:
            return _privileges(ace.find(f"{D}grant"))
    return set()


def test_without_a_second_account_nothing_is_written():
    checker = _run(second=False)
    verdict = _verdict(checker, "acl.write")
    assert verdict["support"] == "unknown"
    assert "second account" in verdict["behaviour"]
    assert not checker.server.acl_bodies


def test_a_grant_that_works():
    checker = _run()
    assert _support(checker, "acl.write") == "full"
    assert _support(checker, "acl.write.effective") == "full"
    assert _support(checker, "acl.write.read-free-busy") == "full"
    server = checker.server
    assert _granted_privileges(server.acl_bodies[0]) == {"{DAV:}read"}
    assert not server.granted, "bob still holds a grant after the probe"
    checker.cal.delete.assert_called()


def test_the_grant_names_the_principal_url():
    """Section 4.2: an entry names the principal by its DAV:principal-URL"""
    checker = _run()
    assert B_HREF in checker.server.acl_bodies[0]
    assert B_URL not in checker.server.acl_bodies[0]


def test_protected_and_inherited_entries_are_left_out_and_the_others_kept():
    server = FakeAclServer(acl_extra=OTHER_ACE, inherited=True)
    checker = _run(server)
    assert _support(checker, "acl.write") == "full"
    for body in server.acl_bodies:
        assert "<D:protected" not in body and "protected/>" not in body
        assert "inherited" not in body and "/calendars/alice/" not in body
        assert "/principals/carol/" in body
    assert not server.granted


def test_sabre_refuses():
    """409 no-ace-conflict without the protected entries, 403 with them"""
    server = FakeAclServer(acl_method="sabre")
    checker = _run(server)
    verdict = _verdict(checker, "acl.write")
    assert verdict["support"] == "unsupported"
    assert "403" in verdict["behaviour"]
    ## the children are not probed: they read as the parent
    assert _support(checker, "acl.write.effective") == "unsupported"
    assert _support(checker, "acl.write.read-free-busy") == "unsupported"
    assert len(server.acl_bodies) == 2
    checker.cal.delete.assert_called()


def test_accepted_only_with_the_protected_entries_is_a_quirk():
    server = FakeAclServer(acl_method="need-protected")
    checker = _run(server)
    verdict = _verdict(checker, "acl.write")
    assert verdict["support"] == "quirk"
    assert "protected" in verdict["behaviour"]
    assert _support(checker, "acl.write.effective") == "full"
    assert not server.granted


@pytest.mark.parametrize(
    "method,support",
    [
        ("405", "unsupported"),
        ("501", "unsupported"),
        ("refuse", "unsupported"),
        ("500", "ungraceful"),
        ("400", "unknown"),
        ("recognized", "unknown"),
    ],
)
def test_a_refusal(method, support):
    checker = _run(FakeAclServer(acl_method=method))
    verdict = _verdict(checker, "acl.write")
    assert verdict["support"] == support
    if method == "recognized":
        assert "recognized-principal" in verdict["behaviour"]
    if method == "400":
        assert "400" in verdict["behaviour"]


def test_without_the_principal_url_nothing_is_granted():
    server = FakeAclServer(props={"principal-URL": None})
    checker = _run(server)
    verdict = _verdict(checker, "acl.write")
    assert verdict["support"] == "unknown"
    assert "principal-URL" in verdict["behaviour"]
    assert not server.acl_bodies


def test_a_hidden_entry_that_works_is_a_quirk():
    server = FakeAclServer(show=False)
    checker = _run(server)
    verdict = _verdict(checker, "acl.write")
    assert verdict["support"] == "quirk"
    assert "DAV:acl" in verdict["behaviour"]
    assert _support(checker, "acl.write.effective") == "full"
    assert not server.granted


def test_accepted_and_ignored_is_broken():
    checker = _run(FakeAclServer(show=False, effective=False))
    assert _support(checker, "acl.write") == "broken"
    assert _support(checker, "acl.write.effective") == "unsupported"


def test_a_grant_that_seems_to_do_nothing_is_still_taken_away():
    """Hidden from DAV:acl and not in effect yet: the entry is stored all the same"""
    server = FakeAclServer(show=False, effective=False)
    _run(server)
    assert server.b_entry is None or not server.b_entry, "the grant was left in place"
    assert B_HREF not in server.acl_bodies[1]


def test_a_grant_is_taken_away_where_the_check_before_it_got_no_answer():
    server = FakeAclServer(readable_before=False, get_unanswered_after_revoke=True)
    checker = _run(server)
    assert not server.granted
    verdict = _verdict(checker, "acl.write")
    assert verdict["support"] == "unknown"
    assert "answer" in verdict["behaviour"]
    ## deleted for safety at once, and nothing more granted
    assert [m for _, m, _ in server.requests].count("DELETE") >= 1
    assert len([b for b in server.acl_bodies if _granted_privileges(b)]) == 1


def test_a_revoke_that_takes_a_moment_is_waited_for(monkeypatch):
    monkeypatch.setattr(CheckAcl, "EFFECT_WAITS", (0, 0))
    server = FakeAclServer(revoke_lag=1)
    checker = _run(server)
    assert _verdict(checker, "acl.write") == {"support": "full"}
    revoke = [body for body in server.acl_bodies if B_HREF in body and not _granted_privileges(body)]
    assert not revoke, "an empty grant was sent though the revoke only took a moment"


def test_shown_but_not_in_effect():
    checker = _run(FakeAclServer(effective=False))
    assert _support(checker, "acl.write") == "full"
    assert _support(checker, "acl.write.effective") == "unsupported"


def test_an_abstract_read_is_granted_through_its_leaves():
    """DAV:read itself would be refused with no-abstract"""
    server = FakeAclServer(tree=ABSTRACT_READ_TREE)
    checker = _run(server)
    assert _granted_privileges(server.acl_bodies[0]) == READ_LEAVES | {f"{C}read-free-busy"}
    assert _support(checker, "acl.write.effective") == "full"


def test_readable_before_any_grant_is_unknown():
    checker = _run(FakeAclServer(readable_before=True))
    assert _support(checker, "acl.write") == "full"
    verdict = _verdict(checker, "acl.write.effective")
    assert verdict["support"] == "unknown"
    assert "before" in verdict["behaviour"]


def test_a_restore_that_fails_deletes_the_calendar(caplog):
    server = FakeAclServer(acl_method="sticky")
    with caplog.at_level(logging.ERROR):
        checker = _run(server)
    ## at once, and not again at the end
    assert checker.cal.delete.call_count == 1
    assert len(server.acl_bodies) == 3, "read-free-busy was probed after the calendar was deleted"
    assert "restore" in caplog.text.lower() or "put back" in caplog.text.lower()
    assert "could not" in _verdict(checker, "acl.write")["behaviour"]


def test_a_restore_that_fails_on_an_undeletable_calendar_is_loud(caplog):
    server = FakeAclServer(acl_method="sticky")
    with caplog.at_level(logging.ERROR):
        checker = _run(server, delete_fails=True)
    assert "csc_acl_probe" in caplog.text
    assert "bob" in caplog.text or B_HREF in caplog.text
    assert "MAY BE LEFT SHARED" in caplog.text
    assert "was put back and checked" not in caplog.text
    assert "left shared" in _verdict(checker, "acl.write")["behaviour"]


@pytest.mark.parametrize("support", ["unsupported", "ungraceful", "full"])
def test_a_shared_calendar_is_deleted_and_not_just_emptied(support, caplog):
    """caldav's Calendar.delete() sends no DELETE where delete-calendar was
    not found to work: it empties the calendar, which would stay shared"""
    server = FakeAclServer(acl_method="sticky")
    with caplog.at_level(logging.ERROR):
        checker = _run(server, real_calendar=True, delete_calendar=support)
    assert ("owner", "DELETE", CAL) in server.requests
    assert server.deleted
    assert "MAY BE LEFT SHARED" not in caplog.text
    assert "deleted instead" in _verdict(checker, "acl.write")["behaviour"]


@pytest.mark.parametrize("support", ["unsupported", "full"])
def test_a_shared_calendar_whose_delete_is_refused_is_loud(support, caplog):
    server = FakeAclServer(acl_method="sticky")
    with caplog.at_level(logging.ERROR):
        checker = _run(server, real_calendar=True, delete_calendar=support, delete_fails=True)
    assert "MAY BE LEFT SHARED" in caplog.text
    assert "left shared" in _verdict(checker, "acl.write")["behaviour"]


def test_a_delete_answered_with_success_that_leaves_the_calendar_is_loud(caplog):
    with caplog.at_level(logging.ERROR):
        checker = _run(FakeAclServer(acl_method="sticky"), delete_fails="silent")
    assert "MAY BE LEFT SHARED" in caplog.text
    assert "left shared" in _verdict(checker, "acl.write")["behaviour"]


def test_left_shared_is_said_where_the_restore_could_not_be_checked():
    server = FakeAclServer(readable_before=False, get_unanswered_after_revoke=True)
    behaviour = _verdict(_run(server, delete_fails=True), "acl.write")["behaviour"]
    assert "left shared" in behaviour
    assert "deleted instead" not in behaviour


def test_a_revoke_that_got_no_answer_is_sent_again():
    """and is no sign of a server keeping the entry (DAViCal)"""
    server = FakeAclServer(revoke_fails=["unanswered"])
    checker = _run(server)
    assert _verdict(checker, "acl.write") == {"support": "full"}
    assert not server.granted
    assert not [b for b in server.acl_bodies if B_HREF in b and not _granted_privileges(b)]


def test_a_refused_revoke_is_not_said_to_be_answered_with_success():
    server = FakeAclServer(revoke_fails=["refused"])
    verdict = _verdict(_run(server), "acl.write")
    assert verdict["support"] == "quirk"
    assert "answered with success" not in verdict["behaviour"]
    assert "refused with" in verdict["behaviour"]
    assert "empty grant" in verdict["behaviour"]
    assert not server.granted


def test_revokes_that_never_got_an_answer_are_no_fault_of_the_server():
    """DAV:acl still shows the entry, as no request reached the server"""
    server = FakeAclServer(revoke_fails=["unanswered"] * 3)
    verdict = _verdict(_run(server), "acl.write")
    assert verdict["support"] == "unknown"
    assert "answer" in verdict["behaviour"]
    assert "does not take effect" not in verdict["behaviour"]
    assert "deleted instead" in verdict["behaviour"]
    assert server.deleted


def test_a_revoke_refused_each_time_is_broken_and_names_the_refusal():
    server = FakeAclServer(revoke_fails=["refused"] * 3)
    verdict = _verdict(_run(server), "acl.write")
    assert verdict["support"] == "broken"
    assert "is refused with 403" in verdict["behaviour"]
    assert "does not take effect" not in verdict["behaviour"]
    assert server.deleted


def test_an_empty_grant_refused_after_unanswered_revokes_says_nothing():
    """An empty grant breaks the DTD, so refusing it is no fault"""
    server = FakeAclServer(revoke_fails=["unanswered", "unanswered", "refused"])
    assert _support(_run(server), "acl.write") == "unknown"


def test_unanswered_revokes_of_read_free_busy_do_not_make_the_write_broken():
    server = FakeAclServer()
    send = server._acl

    def acl(url, body):
        if server.granted == {f"{C}read-free-busy"}:
            raise DAVError(url=url, reason="Bad Gateway", status=502)
        return send(url, body)

    server._acl = acl
    checker = _run(server)
    assert _support(checker, "acl.write") == "full"
    assert "put back" in _verdict(checker, "acl.write.read-free-busy")["behaviour"]
    assert server.deleted


@pytest.mark.parametrize("delete_fails", [True, False])
def test_the_free_busy_verdict_says_what_came_of_the_calendar(delete_fails):
    server = FakeAclServer()
    propfind = server._propfind

    def unreadable(url, body):
        if "<D:acl/>" in body and server.revoked and f"{C}read-free-busy" in seen:
            raise DAVError(url=url, reason="Bad Gateway", status=502)
        seen.update(server.granted)
        return propfind(url, body)

    seen = set()
    server._propfind = unreadable
    seen_by_acl = server._acl

    def acl(url, body):
        answer = seen_by_acl(url, body)
        seen.update(server.granted)
        return answer

    server._acl = acl
    verdict = _verdict(_run(server, delete_fails=delete_fails), "acl.write.read-free-busy")
    assert verdict["support"] == "unknown"
    assert ("left shared" in verdict["behaviour"]) is delete_fails
    assert ("deleted" in verdict["behaviour"].replace("could not be deleted", "")) is not delete_fails


@pytest.mark.parametrize("answer,gone", [(404, True), (410, True), (403, False), (500, False), ("missing", False)])
def test_only_not_found_proves_the_calendar_gone(answer, gone, caplog):
    server = FakeAclServer(acl_method="sticky", after_delete=answer)
    with caplog.at_level(logging.ERROR):
        checker = _run(server)
    assert ("MAY BE LEFT SHARED" not in caplog.text) is gone
    assert ("left shared" not in _verdict(checker, "acl.write")["behaviour"]) is gone


@pytest.mark.parametrize("support", ["unsupported", "full"])
def test_an_interrupted_revoke_still_deletes_the_calendar(support, caplog):
    """and does not just empty it, see above"""
    server = FakeAclServer(revoke_fails=["interrupted"])
    with caplog.at_level(logging.ERROR), pytest.raises(KeyboardInterrupt):
        _run(server, real_calendar=True, delete_calendar=support)
    assert server.deleted
    assert "MAY BE LEFT SHARED" not in caplog.text


def test_an_interrupted_revoke_on_an_undeletable_calendar_is_loud(caplog):
    server = FakeAclServer(revoke_fails=["interrupted"])
    with caplog.at_level(logging.ERROR), pytest.raises(KeyboardInterrupt):
        _run(server, delete_fails=True)
    assert "MAY BE LEFT SHARED" in caplog.text
    assert "put back and checked" not in caplog.text


def test_an_interrupted_delete_of_a_shared_calendar_is_loud(caplog):
    server = FakeAclServer(acl_method="sticky")
    with caplog.at_level(logging.ERROR), pytest.raises(KeyboardInterrupt):
        _run(server, delete_fails="interrupted")
    assert "MAY BE LEFT SHARED" in caplog.text
    assert "could not be confirmed" in caplog.text


def test_a_delete_that_got_no_answer_is_not_said_to_have_failed(caplog):
    with caplog.at_level(logging.ERROR):
        checker = _run(FakeAclServer(acl_method="sticky"), delete_fails="unanswered")
    assert "MAY BE LEFT SHARED" in caplog.text
    assert "could not be confirmed" in caplog.text
    assert "could not be deleted" not in caplog.text
    assert "could not be confirmed" in _verdict(checker, "acl.write")["behaviour"]


@pytest.mark.parametrize("delete_fails", [True, False])
def test_a_grant_answered_with_an_error_says_what_came_of_the_calendar(delete_fails):
    """The grant fails with a 500 and takes effect all the same"""
    server = FakeAclServer(acl_method="sticky", grant_status=500)
    verdict = _verdict(_run(server, delete_fails=delete_fails), "acl.write")
    assert verdict["support"] == "ungraceful"
    assert ("left shared" in verdict["behaviour"]) is delete_fails
    assert ("deleted instead" in verdict["behaviour"]) is not delete_fails


def test_a_refused_grant_says_nothing_of_the_restore():
    assert "put back" not in _verdict(_run(FakeAclServer(acl_method="refuse")), "acl.write")["behaviour"]


def test_a_lost_answer_during_the_grant_still_restores():
    """The grant takes effect, its answer is lost"""
    server = FakeAclServer(unanswered={"ACL"})
    with pytest.raises(DAVError):
        _run(server)
    assert len(server.acl_bodies) >= 2
    assert not server.granted
    server.cal.delete.assert_called()


def test_a_client_error_during_the_restore_is_logged_and_the_calendar_deleted(caplog):
    ## the third read of DAV:acl: the first, the one after the grant, the restore check
    server = FakeAclServer(acl_explode_at=3)
    with caplog.at_level(logging.ERROR), pytest.raises(ValueError):
        _run(server)
    assert "csc_acl_probe" in caplog.text
    server.cal.delete.assert_called()


def test_a_failed_delete_after_a_grant_is_logged(caplog):
    """A grant taken away and checked is no longer outstanding: the calendar
    is not said to be left shared"""
    with caplog.at_level(logging.ERROR):
        _run(FakeAclServer(), delete_fails=True)
    assert "csc_acl_probe" in caplog.text
    assert "put back and checked" in caplog.text
    assert "MAY BE LEFT SHARED" not in caplog.text


def test_a_failed_delete_without_a_grant_is_quiet(caplog):
    with caplog.at_level(logging.ERROR):
        _run(FakeAclServer(), second=False, delete_fails=True)
    assert not caplog.text


def test_acl_requests_go_to_the_tools_own_calendar_only():
    checker = _run(second=False)
    with pytest.raises(RuntimeError):
        checker.check._send_acl(USER_CAL, [])
    assert not checker.server.acl_bodies


def test_requests_with_a_body_say_its_type():
    server = FakeAclServer()
    _run(server)
    for who, method, headers in server.headers:
        if method in ("PROPFIND", "REPORT", "ACL"):
            assert "Content-Type" in headers, (who, method)


## read-free-busy


def test_the_probe_event_carries_a_marker_in_each_private_field():
    server = FakeAclServer()
    _run(server)
    for field, marker in CheckAcl.MARKERS.items():
        assert marker in server.stored, field
    assert "BEGIN:VALARM" in server.stored
    assert "ATTENDEE" in server.stored and "@example.invalid" in server.stored


def test_read_free_busy_that_also_reads_is_broken():
    checker = _run(FakeAclServer(fb_mode="reads"))
    verdict = _verdict(checker, "acl.write.read-free-busy")
    assert verdict["support"] == "broken"
    for word in ("GET", "SUMMARY", "LOCATION", "ATTENDEE"):
        assert word in verdict["behaviour"]
    assert not checker.server.granted


def test_read_free_busy_with_a_placeholder_only_is_full():
    """A GET answering 200 is no leak where it shows only a busy placeholder"""
    checker = _run(FakeAclServer(fb_mode="placeholder"))
    verdict = _verdict(checker, "acl.write.read-free-busy")
    assert verdict["support"] == "full"
    assert "placeholder" in verdict["behaviour"]


def test_read_free_busy_leaking_the_alarm_and_a_search_oracle():
    """GET gives the placeholder, the REPORTs add the whole
    VALARM, and a text-match runs on the real event"""
    checker = _run(FakeAclServer(fb_mode="alarm_oracle"))
    verdict = _verdict(checker, "acl.write.read-free-busy")
    assert verdict["support"] == "broken"
    behaviour = verdict["behaviour"]
    assert "VALARM DESCRIPTION" in behaviour
    assert "calendar-multiget" in behaviour and "calendar-query" in behaviour
    assert "text-match" in behaviour and "SUMMARY" in behaviour
    assert "GET" not in behaviour, "the GET showed only the placeholder"
    assert not checker.server.granted


def test_read_free_busy_with_a_search_oracle_is_broken():
    checker = _run(FakeAclServer(fb_mode="oracle"))
    verdict = _verdict(checker, "acl.write.read-free-busy")
    assert verdict["support"] == "broken"
    assert "text-match" in verdict["behaviour"]
    assert "VALARM" not in verdict["behaviour"]


def test_a_text_match_that_matches_anything_is_no_oracle():
    checker = _run(FakeAclServer(fb_mode="unfiltered"))
    assert _support(checker, "acl.write.read-free-busy") == "full"


def test_an_href_without_data_is_no_placeholder():
    """Stalwart: the event's URL holds its UID, which says nothing of the data"""
    checker = _run(FakeAclServer(fb_mode="href"))
    assert _verdict(checker, "acl.write.read-free-busy") == {"support": "full"}


def test_read_free_busy_with_the_get_unanswered_is_unknown():
    checker = _run(FakeAclServer(fb_mode="get-unanswered"))
    assert _support(checker, "acl.write.read-free-busy") == "unknown"


def test_read_free_busy_with_a_text_match_unanswered_is_unknown():
    checker = _run(FakeAclServer(fb_mode="text-unanswered"))
    assert _support(checker, "acl.write.read-free-busy") == "unknown"


def test_a_free_busy_answer_without_the_busy_time_is_no_busy_time():
    checker = _run(FakeAclServer(fb_empty=True))
    assert _support(checker, "acl.write.read-free-busy") == "unsupported"


def test_read_free_busy_that_cannot_be_taken_away_makes_the_write_broken():
    server = FakeAclServer(acl_method="sticky-fb")
    checker = _run(server)
    assert _support(checker, "acl.write") == "broken"
    assert "put back" in _verdict(checker, "acl.write.read-free-busy")["behaviour"]


def test_a_read_grant_whose_second_get_is_refused_is_unknown():
    checker = _run(FakeAclServer(read_mode="once"))
    assert _support(checker, "acl.write.effective") == "unknown"


def test_read_free_busy_with_no_answer_is_unknown():
    checker = _run(FakeAclServer(fb_mode="error"))
    assert _support(checker, "acl.write.read-free-busy") == "unknown"


def test_event_data_shown_before_any_grant_is_unknown():
    checker = _run(FakeAclServer(leak_before=True))
    verdict = _verdict(checker, "acl.write.read-free-busy")
    assert verdict["support"] == "unknown"
    assert "before" in verdict["behaviour"]


def test_free_busy_before_any_grant_but_a_leak_after_it_is_broken():
    """A server giving every account the busy time before any grant: a leak after
    the grant still counts"""
    checker = _run(FakeAclServer(fb_before=True, fb_mode="alarm_oracle"))
    assert _support(checker, "acl.write.read-free-busy") == "broken"


def test_a_read_grant_showing_only_a_placeholder_is_not_effective():
    checker = _run(FakeAclServer(read_mode="placeholder"))
    verdict = _verdict(checker, "acl.write.effective")
    assert verdict["support"] == "broken"
    assert "placeholder" in verdict["behaviour"]


def test_read_free_busy_without_effect_is_unsupported():
    checker = _run(FakeAclServer(fb_works=False))
    assert _support(checker, "acl.write.effective") == "full"
    assert _support(checker, "acl.write.read-free-busy") == "unsupported"


def test_read_free_busy_not_in_the_tree_is_unsupported():
    tree = SABRE_TREE.replace(
        "<D:supported-privilege><D:privilege><C:read-free-busy/></D:privilege></D:supported-privilege>", ""
    )
    server = FakeAclServer(tree=tree)
    checker = _run(server)
    verdict = _verdict(checker, "acl.write.read-free-busy")
    assert verdict["support"] == "unsupported"
    assert "supported-privilege-set" in verdict["behaviour"]
    assert len(server.acl_bodies) == 2, "read-free-busy was granted though the server does not list it"


def test_read_free_busy_is_granted_alone():
    server = FakeAclServer()
    _run(server)
    assert _granted_privileges(server.acl_bodies[2]) == {f"{C}read-free-busy"}


def test_free_busy_before_any_grant_is_unknown():
    checker = _run(FakeAclServer(fb_before=True))
    assert _support(checker, "acl.write.read-free-busy") == "unknown"


def test_read_free_busy_without_a_free_busy_query_is_unknown():
    checker = _run(freebusy=False)
    assert _support(checker, "acl.write.read-free-busy") == "unknown"
    assert _support(checker, "acl.write.effective") == "full"


def test_an_abstract_read_with_nothing_under_it_is_granted_as_it_is():
    """SOGo: every privilege under DAV:read is abstract too"""
    server = FakeAclServer(tree=SOGO_TREE)
    checker = _run(server)
    assert _granted_privileges(server.acl_bodies[0]) == {"{DAV:}read"}
    verdict = _verdict(checker, "acl.write")
    assert verdict["support"] == "quirk"
    assert "abstract" in verdict["behaviour"]
    assert _support(checker, "acl.write.effective") == "full"


def test_an_abstract_read_refused_as_abstract_is_unsupported():
    server = FakeAclServer(tree=SOGO_TREE, acl_method="refuse")
    checker = _run(server)
    verdict = _verdict(checker, "acl.write")
    assert verdict["support"] == "unsupported"
    assert "abstract" in verdict["behaviour"]


def test_an_entry_left_out_that_stays_is_taken_away_by_an_empty_grant():
    """DAViCal: an ACL request without the entry answers 200 and keeps it"""
    server = FakeAclServer(acl_method="davical")
    checker = _run(server)
    verdict = _verdict(checker, "acl.write")
    assert verdict["support"] == "quirk"
    assert "empty grant" in verdict["behaviour"]
    assert _support(checker, "acl.write.effective") == "full"
    assert _support(checker, "acl.write.read-free-busy") == "full"
    assert not server.granted
    revoke = [body for body in server.acl_bodies if B_HREF in body and not _granted_privileges(body)]
    assert revoke, "no request took the grant away with an empty grant"


def test_a_calendar_left_shared_is_said_so_once(caplog):
    """The cleanup at the end does not try the deletion of a shared calendar
    again, nor say twice that it may be left shared"""
    server = FakeAclServer(acl_method="sticky")
    with caplog.at_level(logging.ERROR):
        _run(server, delete_fails=True)
    assert server.requests.count(("owner", "DELETE", CAL)) == 1
    assert caplog.text.count("MAY BE LEFT SHARED") == 1


def test_unanswered_revokes_and_an_empty_grant_without_effect_are_broken():
    """The empty grant got an answer, and the entry stays"""
    server = FakeAclServer(acl_method="sticky", revoke_fails=["unanswered", "unanswered"])
    verdict = _verdict(_run(server), "acl.write")
    assert verdict["support"] == "broken"
    assert "does not take effect" in verdict["behaviour"]
    assert server.deleted


def test_an_empty_grant_that_got_no_answer_is_no_fault_of_the_server():
    """DAViCal keeps the entry on a plain revoke; whether the empty grant
    would have taken it away is not known"""
    server = FakeAclServer(acl_method="davical", revoke_fails=["ok", "unanswered"])
    verdict = _verdict(_run(server), "acl.write")
    assert verdict["support"] == "unknown"
    assert "does not take effect" not in verdict["behaviour"]
    assert "deleted instead" in verdict["behaviour"]
    assert server.deleted


def test_a_refused_free_busy_grant_keeps_its_verdict_where_the_restore_got_no_answer():
    server = FakeAclServer()
    send, propfind = server._acl, server._propfind
    refused = []

    def acl(url, body):
        if "read-free-busy" in body:
            refused.append(body)
            raise AuthorizationError(url=url, reason="Forbidden", status=403)
        return send(url, body)

    def unanswered(url, body):
        if refused and "<D:acl/>" in body and not server.deleted:
            raise DAVError(url=url, reason="Bad Gateway", status=502)
        return propfind(url, body)

    server._acl, server._propfind = acl, unanswered
    checker = _run(server)
    verdict = _verdict(checker, "acl.write.read-free-busy")
    assert verdict["support"] == "unsupported"
    assert "is refused with 403" in verdict["behaviour"]
    assert "could not be told" in verdict["behaviour"]
    assert "deleted instead" in verdict["behaviour"]
    assert _support(checker, "acl.write") == "full"


def test_a_failed_free_busy_grant_that_sticks_makes_the_write_broken():
    """The grant answers 500, takes effect all the same, and a revoke
    answered with success does nothing: acl.write is broken, without
    saying that the grant was accepted"""
    server = FakeAclServer(acl_method="sticky-fb")
    send = server._acl

    def acl(url, body):
        answer = send(url, body)
        if "read-free-busy" in body:
            return _plain(500)
        return answer

    server._acl = acl
    checker = _run(server)
    write = _verdict(checker, "acl.write")
    assert write["support"] == "broken"
    assert "fails with 500" in write["behaviour"]
    assert "does not take effect" in write["behaviour"]
    assert "accepted" not in write["behaviour"]
    verdict = _verdict(checker, "acl.write.read-free-busy")
    assert verdict["support"] == "ungraceful"
    assert "could not be put back" in verdict["behaviour"]
    assert server.deleted


def test_a_deletion_that_could_not_be_confirmed_is_not_said_to_have_failed(caplog):
    """The DELETE succeeds; the check after it gets no answer"""
    server = FakeAclServer(acl_method="sticky", after_delete=502)
    with caplog.at_level(logging.ERROR):
        checker = _run(server)
    assert "MAY BE LEFT SHARED" in caplog.text
    assert "could not be confirmed" in caplog.text
    assert "could not be deleted" not in caplog.text
    behaviour = _verdict(checker, "acl.write")["behaviour"]
    assert "could not be confirmed" in behaviour
    assert "could not be deleted" not in behaviour
