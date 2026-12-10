"""Feature definitions the tester probes before a caldav release has them.

caldav's ``compatibility_hints.py`` changes only with a caldav release, so a
new probe would otherwise have to wait for one.  The definitions here are
added to ``caldav.compatibility_hints.FeatureSet.FEATURES`` when the package
is imported.  Where caldav already defines a feature, as caldav's master
branch may, caldav's definition wins.

This changes caldav's class for the whole process, not only for the tester.

Once the caldav release that defines a feature is the floor in
``pyproject.toml``, delete it here (see ``docs/RELEASE-HOWTO.md``).
"""

from caldav.compatibility_hints import FeatureSet

FUTURE_FEATURES: dict[str, dict] = {
    ## caldav-server-tester roadmap item 3.3 (RFC 3744), not yet in caldav
    "acl": {
        "description": "RFC 3744 (WebDAV access control) on a calendar: the properties a client reads to learn who may do what there, and the ACL method that changes it.  The subfeatures are probed on a calendar the tester makes for it.  'unknown' by default, as each subfeature: a server not probed is not known to have any of it.",
        "default": {"support": "unknown"},
        "links": ["https://datatracker.ietf.org/doc/html/rfc3744"],
    },
    "acl.current-user-privilege-set": {
        "description": "A calendar has the DAV:current-user-privilege-set property (RFC 3744 section 5.4), and it is plausible: the owner of a calendar it can read and write holds DAV:read and DAV:write there, named or through an aggregate such as DAV:all, or where the server has them abstract, privileges under them (the supported-privilege-set says what an aggregate contains).  It is what a client reads to tell a read-only calendar from a writable one.  'unsupported' when the property is missing, 'broken' when it leaves out read or write, 'ungraceful' when a PROPFIND for it is refused.  'unknown' when it holds only the server's own privileges and no supported-privilege-set naming a standard one says what they contain.",
        "default": {"support": "unknown"},
        "links": ["https://datatracker.ietf.org/doc/html/rfc3744#section-5.4"],
    },
    "acl.read": {
        "description": "A calendar has the DAV:acl property (RFC 3744 section 5.5), its access control entries.  The behaviour counts them, and the protected and inherited ones.  An empty one is fine where a grant made with the ACL method then shows up in it (Stalwart lists no entry for the owner, but lists such a grant), the behaviour saying so; empty with no such grant seen is 'unknown', as a stub answering an empty DAV:acl looks the same (Zimbra, which refuses the grant).  'quirk' when an entry names its principal as an href to a property rather than as a principal (sabre/dav does so on principal resources, as '<href>/dav/{DAV:}owner/</href>', not on calendars).  'unsupported' when it is missing (Xandikos, Radicale), 'ungraceful' when a PROPFIND for it is refused.",
        "default": {"support": "unknown"},
        "links": ["https://datatracker.ietf.org/doc/html/rfc3744#section-5.5"],
    },
    "acl.owner": {
        "description": "A calendar has the DAV:owner property (RFC 3744 section 5.1), the href of its owner's principal.  The behaviour says where that is another URL than the current-user-principal's.  'unsupported' when it is missing or empty (Ox), 'ungraceful' when a PROPFIND for it is refused.",
        "default": {"support": "unknown"},
        "links": ["https://datatracker.ietf.org/doc/html/rfc3744#section-5.1"],
    },
    "acl.supported-privilege-set": {
        "description": "A calendar has the DAV:supported-privilege-set property (RFC 3744 section 5.3): the privileges an ACL may name, which aggregates contain which, and which are abstract, so no entry may name them.  A client granting a privilege needs it: where DAV:read is abstract, read access is granted by naming the privileges under it.  The behaviour lists the standard privileges that are abstract (SOGo has DAV:read and DAV:write abstract, with nothing under DAV:read that is not).  'unsupported' when it is missing (Xandikos, Radicale) or empty (Zimbra), 'ungraceful' when a PROPFIND for it is refused.",
        "default": {"support": "unknown"},
        "links": ["https://datatracker.ietf.org/doc/html/rfc3744#section-5.3"],
    },
    "acl.acl-restrictions": {
        "description": "A calendar has the DAV:acl-restrictions property (RFC 3744 section 5.6), which says what ACLs the server refuses: grant-only (no deny entries), no-invert, deny-before-grant, required-principal.  The extra key values lists those it has; an empty property (CCS) has none.  'unsupported' when it is missing (Bedework, Xandikos, Radicale), 'ungraceful' when a PROPFIND for it is refused.",
        "default": {"support": "unknown"},
        "extra_keys": {"values": "The restrictions the property lists."},
        "links": ["https://datatracker.ietf.org/doc/html/rfc3744#section-5.6"],
    },
    "acl.write": {
        "description": "The owner of a calendar can change its ACL with the ACL method (RFC 3744 section 8.1): a request adding an entry that grants a second user read access (DAV:read, or the privileges under it where it is abstract), the entries neither protected nor inherited kept, is accepted, and the entry is in the DAV:acl read back.  Probed only with a second account configured, whose DAV:principal-URL names it in the entry, on a calendar the tester makes, whose ACL is put back afterwards.  'quirk' when it is accepted only with the protected entries repeated in the request, which section 8.1 has a client leave out, when the entry takes effect but is not in DAV:acl, or when a request leaving the entry out keeps it and only sending it with an empty grant takes it away (DAViCal).  'unsupported' when the request is refused with 405 or 501, or with another 4xx naming no precondition about the request: sabre/dav (Baikal, Nextcloud, Davis) answers 409 no-ace-conflict without the protected entries and 403 with them, as it shares calendars through the calendarserver sharing extension instead; SOGo answers 405.  'unknown' when it is refused with 400 (Zimbra) or a precondition about the request the tester built (section 8.1.1: recognized-principal, no-abstract, not-supported-privilege, an ACE conflict and the like; Cyrus answers 403 recognized-principal for any principal), the behaviour naming it, as the fault may be the tester's; also when the second account's principal-URL cannot be read, or whether the grant was taken away again got no answer (the calendar is deleted then).  'ungraceful' when it fails with another server error, 'broken' when it is accepted and does nothing, or no ACL request takes the entry away again, for a grant of read or of read-free-busy.  Where it is not supported, its subfeatures are not probed.",
        "default": {"support": "unknown"},
        "links": ["https://datatracker.ietf.org/doc/html/rfc3744#section-8.1"],
    },
    "acl.write.effective": {
        "description": "A grant of read access to a second user with the ACL method (see acl.write) takes effect: that user can then GET an event in the calendar, with its data, which it could not before.  RFC 3744 does not say how an entry on a collection applies to what it holds; this asks for the plain case.  'unsupported' when the grant is accepted but the user still cannot read the event; 'broken' when the user gets only a placeholder of it, without its SUMMARY, DESCRIPTION or LOCATION.  'unknown' when the user can read it before any grant, or a GET of it gets no answer, or no event the second time.",
        "default": {"support": "unknown"},
        "links": ["https://datatracker.ietf.org/doc/html/rfc3744#section-8.1"],
    },
    "acl.write.read-free-busy": {
        "description": "CALDAV:read-free-busy (RFC 4791 section 6.1.1) can be granted alone with the ACL method, and does what it is for: a second user granted it gets the calendar's busy time from a free-busy-query (a FREEBUSY period over the event), and nothing of the events.  RFC 4791 has a server support it.  Judged on what the user sees of an event with a marker value in SUMMARY, DESCRIPTION, LOCATION, an ATTENDEE and a VALARM's DESCRIPTION: a placeholder in its place (a SUMMARY of 'Busy') is fine.  'unsupported' when it is not in the supported-privilege-set, or the grant is refused (graded as for acl.write) or gives no busy time; 'broken' when a marker shows in a GET, calendar-multiget or calendar-query answer, or when a calendar-query text-match finds the event by a marker value and not by one a character off, so the values can be guessed (the behaviour names the request and the field).  'unknown' where a free-busy-query does not work for the owner, where the event shows before any grant, where any of those requests gets no answer and nothing leaks, or where the second user gets the busy time before any grant and nothing leaks (CCS gives it to every authenticated user).",
        "default": {"support": "unknown"},
        "links": ["https://datatracker.ietf.org/doc/html/rfc4791#section-6.1.1"],
    },
    ## caldav-server-tester roadmap item 4.1, not yet in caldav
    "search.text.negate": {
        "description": "A text-match with negate-condition=\"yes\" (RFC 4791 section 9.7.5) matches where the same text-match without it does not: a prop-filter on SUMMARY with a negated text-match finds the events whose SUMMARY does not contain the text.  'unsupported' when the attribute is ignored and the un-negated result set comes back: the complement of what was asked for, which nothing in the answer gives away.  'broken' when another set comes back, such as every event or none; 'ungraceful' when the query is refused.  'unknown' where a plain text-match does not find just the one event it should, so there is nothing to compare with (Ox and Robur ignore it, Bedework 3 and 5 find nothing).  SOGo ignores it too, except on UID, so its 'unsupported' was measured by hand on a UID text-match rather than by the probe.  Events with a CLASS other than PUBLIC are not counted: Zimbra matches no text-match against them, plain or negated.  Where it is not set, it takes the value of search.text, as sub-features do.  Correctness of a library path depends on it, but the library does not consult this hint yet: where search.text is supported, a todo search with include_completed=False sends a negated text-match on STATUS to the server.  search() checks the negated operators (!contains, !=) client-side whatever this says (https://github.com/python-caldav/caldav/issues/568).",
        "default": {"support": "full"},
        "links": ["https://datatracker.ietf.org/doc/html/rfc4791#section-9.7.5"],
    },
    ## caldav PR 885 (https://github.com/python-caldav/caldav/pull/885)
    "freebusy-query.floating": {
        "description": "A free-busy-query (RFC 4791 section 7.10) places all-day events and events at a floating time in the time zone of the calendar's calendar-timezone property (section 5.2.2), as section 7.3 requires where the property is set, and also looks for them there.  'quirk' when it places them there but looks for them as if they were in UTC, so a range they overlap in that time zone only leaves them out (sabre/dav: Nextcloud, Baikal, Davis; also DAViCal); Calendar.freebusy_request() works around it by asking for a day more on each side and cutting the answer back (since https://github.com/python-caldav/caldav/pull/885; Principal.freebusy_request(), the RFC 6638 query through the schedule outbox, does not).  'unsupported' when it places them in another time zone, such as UTC.  'unknown' when the calendar-timezone property can't be set.",
        "default": {"support": "full"},
        "links": [
            "https://datatracker.ietf.org/doc/html/rfc4791#section-7.3",
            "https://datatracker.ietf.org/doc/html/rfc4791#section-7.10",
            "https://datatracker.ietf.org/doc/html/rfc4791#section-5.2.2",
        ],
    },
    "create-calendar.default-opaque": {
        "type": "server-observation",
        "description": "A newly created calendar is opaque: its schedule-calendar-transp property is missing, which RFC 6638 section 9.1 has taken as opaque, or is opaque, so its events count as busy time.  False when the server creates calendars transparent (Bedework 3), so their events are no busy time in a free-busy-query until the property is set to opaque.  RFC 6638 does not say what a new calendar should get, so this is an observation, not a feature; whether the property can be set is freebusy-query.schedule-calendar-transp.",
        "default": {"value": True},
        "links": ["https://datatracker.ietf.org/doc/html/rfc6638#section-9.1"],
    },
    "freebusy-query.schedule-calendar-transp": {
        "description": "The schedule-calendar-transp property of a calendar (RFC 6638 section 9.1) can be set to both transparent and opaque, is read back as set, and is respected by a free-busy-query (RFC 4791 section 7.10): the events of a transparent calendar are no busy time, those of an opaque one are.  'ungraceful' when setting a value is refused (RFC 6638 allows the property to be protected; Xandikos answers 403), 'unsupported' when a value set is not read back, or is read back but the busy time does not follow it (Baikal, Nextcloud, Davis, Cyrus, CCS): the property is meant for the busy time of RFC 6638, so the REPORT need not follow it.  'broken' when setting one value stores the other (Bedework 3: setting transparent, answered with success, makes a calendar opaque).  The behaviour says which value.  The same through the schedule outbox is scheduling.freebusy-query.schedule-calendar-transp.  What a new calendar has to begin with is create-calendar.default-opaque.",
        "default": {"support": "full"},
        "links": [
            "https://datatracker.ietf.org/doc/html/rfc6638#section-9.1",
            "https://datatracker.ietf.org/doc/html/rfc4791#section-7.10",
        ],
    },
    "scheduling.freebusy-query.schedule-calendar-transp": {
        "description": "The schedule-calendar-transp property of a calendar (RFC 6638 section 9.1) can be set to both transparent and opaque, is read back as set, and is respected where that section is about: the owner's busy time as a free-busy request through the schedule outbox (section 5) gives it, so the events of a transparent calendar are no busy time of the owner, those of an opaque one are.  Graded as freebusy-query.schedule-calendar-transp, the same for the free-busy-query REPORT, except that a value read back but not followed by the busy time is 'broken' here.  'unknown' with only one user configured, where that user is already busy at the time of the probe's event, and where the event is busy under neither value, as a server may count only the calendars in the free-busy set of the inbox; a refused, lost or wrongly stored value is still graded then.",
        "default": {"support": "full"},
        "links": [
            "https://datatracker.ietf.org/doc/html/rfc6638#section-9.1",
            "https://datatracker.ietf.org/doc/html/rfc6638#section-5",
        ],
    },
    ## caldav branch chore/hints-2026-11-22, not yet a PR
    "sync-token.deleted-rdate": {
        "description": "A sync token issued before an event with RDATE and no RRULE was deleted is still accepted after the delete (RFC 6578 section 3.5.2; whether the delete is reported is sync-token.delete).  Not under sync-token.delete: Bedework 5 does not report deletions, yet its tokens keep working.  'ungraceful' when every such older token is refused with an error that does not name DAV:valid-sync-token (OX App Suite 7.10.6: 400, CAL-4002 'Invalid recurrence rule [rule null]', as it stores such an event as a series without a rule), so incremental sync of that calendar never works again; get_objects_by_sync_token() falls back to a full listing.  An event with both RRULE and RDATE is not affected.",
        "default": {"support": "full"},
        "links": ["https://datatracker.ietf.org/doc/html/rfc6578#section-3.5.2"],
    },
    ## caldav PR 867 (https://github.com/python-caldav/caldav/pull/867)
    "search.recurrences.exception": {
        "description": "A search handles the exceptions of a recurrence set (the components with a RECURRENCE-ID) as it handles any other component.  The children say in what way it does not",
        "default": {"support": "full"},
    },
    "search.recurrences.exception.in-calendar-data": {
        "description": "A search returns a recurring object with all its components: the exceptions (the components with a RECURRENCE-ID) along with the master, as a GET has them.  RFC 4791 section 9.6 makes a calendar-data element with no children ask for the whole object.  'unsupported' when the calendar-data of a search holds the master only (Bedework 3.10 and 5): a client expanding the recurrence set itself then gets each moved or changed occurrence as a plain one.  search() then loads the recurring objects it found again with a multiget",
        "default": {"support": "full"},
        "links": ["https://datatracker.ietf.org/doc/html/rfc4791#section-9.6"],
    },
    ## caldav PR 864 (https://github.com/python-caldav/caldav/pull/864)
    "save-load.icalendar.attendee-once": {
        "description": "Each ATTENDEE of an event comes back once.  'quirk' with behaviour 'stored twice' when every ATTENDEE line comes back twice, as an exact copy (Bedework 5, with or without ORGANIZER, RRULE or PARTSTAT); vcal.fix() drops an exact copy of an ATTENDEE line in the same component whenever iCalendar text is set on an object, whatever this hint says, so a client sees each attendee once.  'broken' when an attendee comes back twice with lines that differ, which the library keeps.",
        "default": {"support": "full"},
    },
    ## caldav PR 861 (https://github.com/python-caldav/caldav/pull/861)
    "url.encode-at.encoded.href": {
        "description": "Whether '%40' resolves in an href inside a REPORT body (a calendar-multiget), as it does in the request path.  RFC4918 section 8.3 makes such an href a URI reference, so the server should decode it as it decodes the path.  'unsupported' is the Robur case: a GET of '.../foo%40example.com.ics' serves the object, a multiget naming the same href answers 404, and a multiget naming '.../foo@example.com.ics' finds it.",
        "default": {"support": "full"},
    },
    "move": {
        "description": "WebDAV MOVE (RFC 4918 section 9.9) of a calendar object into another calendar of the same principal: the object ends up in the target only.  RFC 4918 says every WebDAV resource MUST support MOVE.  Without it, a client moves by copying and deleting, which fails where save.duplicate-uid.cross-calendar is not supported.  See https://github.com/python-caldav/caldav/issues/841",
        ## Not derived from move.overwrite and move.if-match: a server ignoring them still moves.
        "default": {"support": "full"},
    },
    "move.overwrite": {
        "description": "A MOVE honours 'Overwrite: F' (RFC 4918 section 10.6): it refuses to replace an object at the destination, and moves onto a free name as without the header.  Derived from the two subfeatures."
    },
    "move.overwrite.existing": {
        "description": "A MOVE with 'Overwrite: F' onto an object that already exists at the destination fails with 412 and changes nothing, as RFC 4918 section 10.6 requires.  Where unsupported, the MOVE replaces the object at the destination.  'ungraceful' when it is refused with another status (GMX: 405) and nothing is moved."
    },
    "move.overwrite.free-name": {
        "description": "A MOVE with 'Overwrite: F' onto a name that is free at the destination moves the object, as one without the header does.  'broken' when it is refused (Bedework 3.10 and 5: 412), so the header can only be sent where the name is known to be taken."
    },
    "move.if-match": {
        "description": "A MOVE with an If-Match the object no longer has fails with 412 and moves nothing (RFC 9110 section 13.1.1).  Where unsupported, a MOVE cannot guard against an object changed since it was read."
    },
    "save-load.event.recurrences.rdate": {
        "description": "An event's RDATE (RFC 5545 section 3.8.5.2), occurrences given by date rather than by an RRULE, is stored.  'unsupported' when it is dropped (Zimbra drops every RDATE, and keeps an RRULE), 'broken' when it is stored with other dates.",
        "links": ["https://datatracker.ietf.org/doc/html/rfc5545#section-3.8.5.2"],
    },
    ## caldav PR 848 (https://github.com/python-caldav/caldav/pull/848)
    "save-load.todo.status": {
        "description": "Each STATUS RFC 5545 section 3.8.1.11 gives a task (NEEDS-ACTION, IN-PROCESS, COMPLETED, CANCELLED) is stored as sent.  'unsupported' when one is dropped or stored as another, 'ungraceful' when a task with one is refused, the worse of the two where both apply; the extra keys say which.  Zimbra refuses CANCELLED.  The statuses RFC 10051 adds are save-load.todo.status.rfc10051.",
        "default": {"support": "full"},
        "extra_keys": {
            "values": "The statuses stored as sent.",
            "map": "A status, to the one stored instead.",
            "refused": "The statuses a task is refused with.",
        },
        "links": ["https://datatracker.ietf.org/doc/html/rfc5545#section-3.8.1.11"],
    },
    "save-load.todo.status.rfc10051": {
        "description": "The statuses RFC 10051 adds for a task, PENDING and FAILED, are stored as sent.  Graded and keyed as save-load.todo.status.  A profile stating save-load.todo.status states this one too: without it, this feature would answer with the parent's node, values and all.  A server not advertising RFC 10051 (supported-task-modes) need not keep them, and the behaviour says so: Ox drops both, Zimbra stores both as NEEDS-ACTION, and neither advertises it.  'unknown' by default, as for supported-task-modes: an optional extension is not assumed on a server not probed.",
        "default": {"support": "unknown"},
        "extra_keys": {
            "values": "The statuses stored as sent.",
            "map": "A status, to the one stored instead.",
            "refused": "The statuses a task is refused with.",
        },
        "links": ["https://datatracker.ietf.org/doc/html/rfc10051"],
    },
    "save-load.todo.priority": {
        "description": "Each PRIORITY from 0 to 9 (RFC 5545 section 3.8.1.9) is stored as sent.  PRIORITY:0 means no priority given, so a server dropping it changes nothing.  'unsupported' when one is dropped or stored as another, 'ungraceful' when a task with one is refused, the worse of the two where both apply; the extra keys say which, with the priorities as integers.  Ox keeps 1, 5 and 9 only: it stores 2 as 1, 0 and 3 to 6 as 5, and 7 and 8 as 9.",
        "default": {"support": "full"},
        "extra_keys": {
            "values": "The priorities stored as sent.",
            "map": "A priority, to the one stored instead.",
            "refused": "The priorities a task is refused with.",
        },
        "links": ["https://datatracker.ietf.org/doc/html/rfc5545#section-3.8.1.9"],
    },
    "supported-task-modes": {
        "description": "The server advertises the CALDAV:supported-task-mode-set property (RFC 10051 section 13.1) on the calendar home or a calendar, which is how it says it supports RFC 10051.  Without it a client must assume the server does not.  'unsupported' when neither has it (Ox, Zimbra); the extra key values lists the TASK-MODE values advertised.  'unknown' by default: few servers advertise it, but one not probed is not known to lack it.",
        "default": {"support": "unknown"},
        "extra_keys": {"values": "The TASK-MODE values the property lists."},
        "links": ["https://datatracker.ietf.org/doc/html/rfc10051#section-13.1"],
    },
    "save-load.icalendar.x-parameter": {
        "description": "An X- parameter (RFC 5545 section 3.2) on a standard property is stored with it, in an event and in a task.  'unsupported' when it is dropped (Ox and Zimbra drop SUMMARY's); the behaviour names the first component it was dropped from.",
        "default": {"support": "full"},
        "links": ["https://datatracker.ietf.org/doc/html/rfc5545#section-3.2"],
    },
    "save-load.todo.alarm": {
        "description": "A task's VALARM is stored as sent: its TRIGGER, relative to the task's DTSTART, and its DESCRIPTION.  A property the server adds to the VALARM, such as a UID, is fine.  'unsupported' when the VALARM is dropped.  'broken' when it is kept but rewritten (Ox makes the TRIGGER absolute, so the alarm no longer follows the task when it is moved), the behaviour saying what was changed: the alarm is still there, but not the one sent, which is worse than a missing one.",
        "default": {"support": "full"},
        "links": [
            "https://datatracker.ietf.org/doc/html/rfc5545#section-3.6.6",
            "https://datatracker.ietf.org/doc/html/rfc5545#section-3.8.6.3",
        ],
    },
    "multiget.deleted": {
        "description": "A calendar-multiget naming an object that was deleted answers it as missing, as a GET does.  'broken' when it still returns the object's data after the DELETE succeeded and a GET answers 404, so a client fetching by multiget sees deleted objects.",
        "default": {"support": "full"},
    },
    ## caldav PR 850 (https://github.com/python-caldav/caldav/pull/850)
    "save-load.icalendar.olson-tzid": {
        "description": "An object whose TZID names a time zone of the tz database (\"Olson\" names, such as Europe/Berlin) is placed in that time zone without a VTIMEZONE for it.  RFC 5545 section 3.6.5 requires the VTIMEZONE, so the default is 'unsupported', and a client should send one; where 'full', it may leave the VTIMEZONE out and keep the object small.  The probe stores an event with TZID=Asia/Tokyo and no VTIMEZONE, and compares where time-range searches in UTC find it with where they find the same event carrying its VTIMEZONE and one at 12:00 UTC.  'full' when it is placed as the event with the VTIMEZONE is, so the verdict says whether the bare TZID is read as the zoned one; whether a zoned time is placed right is search.time-range.event.tzid.  'unsupported' when it is placed as UTC or elsewhere, 'ungraceful' when the event is refused.  'fragile' where the reading depends on circumstances, such as the client (Synology's web UI).  The behaviour notes whether the server adds a VTIMEZONE of its own.  A client of the server may still misread a bare TZID where the server does not: Synology's web UI was reported to read it as UTC (https://github.com/python-caldav/caldav/issues/849).  See also save-load.icalendar.vtimezone, whether a VTIMEZONE sent is kept.",
        "default": {"support": "unsupported"},
        "links": ["https://datatracker.ietf.org/doc/html/rfc5545#section-3.6.5"],
    },
    ## caldav PR (search.time-range.*.overlap, search.time-range.event.tzid)
    "search.time-range.event.overlap": {
        "description": "An event is found by a time-range search overlapping it without containing its DTSTART: a range inside the event, and one straddling its DTEND.  RFC 4791 section 9.9 has a VEVENT overlap a range when (start < DTEND AND end > DTSTART).  'unsupported' when only events starting inside the range are found (Robur).  The library widens every time-range search by a day and filters the result client-side by default, which hides this for events shorter than about a day.",
        "default": {"support": "full"},
        "links": ["https://datatracker.ietf.org/doc/html/rfc4791#section-9.9"],
    },
    "search.time-range.todo.overlap": {
        "description": "A task with DTSTART and DUE is found by a time-range search overlapping it without containing its DTSTART: a range inside the task, and one straddling its DUE.  RFC 4791 section 9.9 has such a VTODO overlap a range when ((start <= DTSTART OR start < DUE) AND (end > DTSTART OR end >= DUE)).  'unsupported' when only tasks starting inside the range are found.  The task counterpart of search.time-range.event.overlap; journals have no end and are not probed.",
        "default": {"support": "full"},
        "links": ["https://datatracker.ietf.org/doc/html/rfc4791#section-9.9"],
    },
    "search.time-range.event.tzid": {
        "description": "An event whose times carry a TZID, with the VTIMEZONE RFC 5545 requires, is found by a time-range search around its time in UTC.  The probe stores one at 12:00 Asia/Tokyo (03:00 UTC).  'unsupported' when it is placed at another time, the behaviour saying where (read as UTC, say); 'broken' when it is found only by a range that also reaches its local time read as UTC (Infomaniak: the search seems to preselect by the time with its TZID dropped, then check it properly).  The library widens every time-range search by a day and filters the result client-side by default, which hides this.  See also save-load.icalendar.olson-tzid, the same without the VTIMEZONE.",
        "default": {"support": "full"},
        "links": ["https://datatracker.ietf.org/doc/html/rfc4791#section-9.9"],
    },
    ## caldav PR (feat/tzid-link)
    "save-load.icalendar.tzid-link": {
        "description": "An object whose TZID is a link name of the tz database (Europe/Oslo, a link to Europe/Berlin since tzdata 2022b; Asia/Calcutta, to Asia/Kolkata), sent with its VTIMEZONE, is stored with that TZID.  'ungraceful' when it is refused: Bedework 5 answers 403 with valid-calendar-object-resource and unknownTimezone, as its time zone service knows each zone by the TZID inside its definition only, and the definition of a link carries its target's.  save() then sends the zone the link points to instead, which keeps every time since 1970 where it was (before 1970 a link may have had rules of its own); save(raw_data=...) does not.  'quirk' when the TZID is stored as the zone it points to, the behaviour saying so.  'unsupported' when it comes back as another TZID while an event in the zone it points to keeps its own.",
        "default": {"support": "full"},
        "links": ["https://data.iana.org/time-zones/tz-link.html"],
    },
    ## caldav PR (feat/todo-dtstart-hint)
    "save-load.todo.dtstart-without-due": {
        "description": "A task with a DTSTART and no DUE (RFC 5545 section 3.6.2 allows either alone) is stored with its DTSTART.  'unsupported' when the DTSTART is dropped, the behaviour saying whether it is kept beside a DUE: Zimbra drops it, but keeps it where the task also has a DUE.",
        "default": {"support": "full"},
        "links": ["https://datatracker.ietf.org/doc/html/rfc5545#section-3.6.2"],
    },
}


def register() -> list[str]:
    """Add the definitions caldav lacks to its feature tree; returns their names."""
    added = [name for name in FUTURE_FEATURES if name not in FeatureSet.FEATURES]
    for name in added:
        FeatureSet.FEATURES[name] = dict(FUTURE_FEATURES[name])
    if added:
        ## find_feature() and feature_tree() cache the tree: a parent looked up
        ## before now would never list its new child.
        for definition in FeatureSet.FEATURES.values():
            definition.pop("subfeatures", None)
        if "_feature_tree" in vars(FeatureSet):
            del FeatureSet._feature_tree
    return added
