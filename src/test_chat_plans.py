import copy
import json
import tempfile
from pathlib import Path
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch

import chat_plans as plans


class CalendarOptions(unittest.TestCase):
    def setUp(self):
        self.state = {"plans": {}, "outbox": []}
        self.real_save = plans.save
        self.now = datetime.fromisoformat("2026-12-28T19:00:00+00:00")
        self.messages = [
            {"me": False, "text": "Are we meeting up?", "time": "2026-12-28T14:06:33+00:00"},
            {"me": True, "text": "hey! yes any chance you are still around on the 2nd? "
             "otherwise 31st mid-late afternoon could likely work", "time": "2026-12-28T15:42:56+00:00"},
            {"me": True, "text": "or 1st evening!", "time": "2026-12-28T17:53:25+00:00"},
        ]
        self.options = [
            dict(title="Meet Maxi Purewal", day=day, start="", end="", place="", accept=index,
                 evidence=index, date_quote=quote, scope="personal", sole=False, tentative=True,
                 window=window, before="")
            for day, quote, index, window in [
                ("2027-01-02", "2nd", 1, "unknown"),
                ("2026-12-31", "31st", 1, "late_afternoon"),
                ("2027-01-01", "1st", 2, "short_evening"),
            ]
        ]
        self.events = {}
        self.client = SimpleNamespace(tools=SimpleNamespace(proxy=self.proxy))
        self.writes = []
        for name, value in (("classify", self.classify), ("calendar_events", self.calendar),
                            ("call", self.write), ("save", lambda state: None),
                            ("work_connected", lambda client: False)):
            mock = patch.object(plans, name, value)
            mock.start()
            self.addCleanup(mock.stop)

    def classify(self, messages, now, pending, comparison=None):
        if comparison is not None:
            return {"duplicate_ids": []}
        self.pending = pending
        return copy.deepcopy(self.result)

    def calendar(self, client, day, use_work):
        return [(plans.PRIVATE, event) for event in self.events.values()
                if next(iter(event["start"].values()))[:10] == str(day)]

    def write(self, client, tool, **args):
        self.assertEqual(args["calendar_id"], plans.PRIVATE)
        self.assertEqual(args["send_updates"], "none")
        self.assertNotIn("attendees", args)
        self.writes.append(tool)
        if tool.endswith("CREATE_EVENT"):
            self.assertFalse(args["create_meeting_room"])
            self.assertTrue(args["exclude_organizer"])
            start = args.get("start_datetime", args.get("start_date"))
            end = args.get("end_datetime", args.get("end_date"))
            field = "dateTime" if "start_datetime" in args else "date"
            day = start[:10]
            if day in self.events:
                day = "choice" + str(len(self.events))
            self.assertNotIn(day, self.events)
            event = {"id": day, "extendedProperties": args["extended_properties"]}
        else:
            self.assertTrue(tool.endswith("PATCH_EVENT"))
            start, end = args["start_time"], args["end_time"]
            field = "dateTime"
            day = args["event_id"]
            event = self.events[day]
        event.update(start={field: start}, end={field: end}, summary=args["summary"],
                     transparency=args["transparency"], etag=str(len(self.writes)))
        self.events[day] = event
        return event

    def proxy(self, **args):
        self.assertEqual(args["connected_account_id"], plans.PERSONAL_ACCOUNT)
        day = args["endpoint"].split("/")[-1]
        self.assertEqual(args["parameters"][0]["value"], self.events[day]["etag"])
        if args["method"] == "PATCH":
            self.assertNotIn("attendees", args["body"])
            self.assertEqual(args["parameters"][1]["value"], "none")
            self.writes.append("PATCH")
            self.events[day].update(args["body"], etag=str(len(self.writes)))
            return SimpleNamespace(status=200)
        self.assertEqual(args["method"], "DELETE")
        del self.events[day]
        self.writes.append("DELETE")
        return SimpleNamespace(status=204)

    def run_scan(self, result):
        self.result = result
        plans.record(self.client, self.state, "b30", str(len(self.messages)),
                     self.messages, "Messenger", self.now)

    def confirm(self, text="Yes, let's do the 1st at 7pm!"):
        self.messages.append({"me": False, "text": text, "time": "2026-12-28T19:10:00+00:00"})
        selected = dict(self.options[2], tentative=False, start="19:00", end="21:00")
        self.run_scan({"options": [selected], "resolution": {
            "basis": "explicit", "index": len(self.messages) - 1, "support": 2, "support_quote": self.messages[2]["text"],
            "quote": text, "release": ["2026-12-31", "2027-01-02"]}})

    def same_day(self):
        self.messages[2]["text"] = "1st, 3:30-4:30pm or 5-6pm?"
        options = [dict(self.options[2], start=start, end=end, time_quote=quote)
                   for start, end, quote in [("15:30", "16:30", "3:30-4:30pm"), ("17:00", "18:00", "5-6pm")]]
        self.run_scan({"options": options})
        return options

    def test_add_second_time_in_followup(self):
        self.messages[2]["text"] = "1st at 3:30-4:30pm?"
        first = dict(self.options[2], start="15:30", end="16:30", time_quote="3:30-4:30pm")
        self.run_scan(first)
        group = self.state["plans"]["b30"]["2027-01-01"]["group"]
        self.messages.append({"me": True, "text": "1st at 5-6pm also works", "time": "2026-12-28T19:10:00+00:00"})
        later = dict(first, accept=3, evidence=3, start="17:00", end="18:00", time_quote="5-6pm")
        self.run_scan({"options": [later], "group": group})
        self.assertEqual(len(self.events), 2)
        self.assertEqual(len(self.writes), 2)
        self.run_scan({"options": [first, later], "group": group})
        self.assertEqual(len(self.writes), 2)

    def test_same_day_selection_and_replay(self):
        options = self.same_day()
        self.run_scan({"options": options[::-1]})
        self.assertEqual(len(self.writes), 2)
        self.assertEqual(len(self.state["outbox"]), 2)
        first, second = self.events.values()
        self.assertNotEqual(first["extendedProperties"], second["extendedProperties"])
        self.assertEqual(first["end"]["dateTime"][11:16], "16:30")
        self.assertEqual(second["end"]["dateTime"][11:16], "18:00")
        with patch.object(plans, "Composio", return_value=self.client):
            for note in self.state["outbox"]:
                self.assertTrue(plans.notice_current(self.state, note))
        self.messages.append({"me": False, "text": "The second works!", "time": "2026-12-28T19:10:00+00:00"})
        decision = {"options": [dict(options[1], tentative=False, option_id=second["id"])],
                    "resolution": {"basis": "explicit", "index": 3, "support": 2,
                                   "support_quote": self.messages[2]["text"], "quote": self.messages[3]["text"],
                                   "release": [first["id"]]}}
        self.run_scan(decision)
        self.assertEqual(list(self.events.values()), [second])
        self.assertEqual(second["summary"], self.options[2]["title"])
        self.assertIn("15:30", self.state["outbox"][-1])
        self.run_scan({"options": options})
        self.assertEqual(len(self.writes), 4)

    def test_same_day_protect_independent_change(self):
        options = self.same_day()
        first, second = self.events.values()
        first["etag"] = "edited"
        self.messages.append({"me": False, "text": "Later is good", "time": "2026-12-28T19:10:00+00:00"})
        self.run_scan({"options": [dict(options[1], tentative=False, option_id=second["id"])],
                       "resolution": {"basis": "explicit", "index": 3, "support": 2,
                                      "support_quote": self.messages[2]["text"], "quote": self.messages[3]["text"],
                                      "release": [first["id"]]}})
        self.assertEqual(len(self.writes), 3)
        self.assertEqual(first["etag"], "edited")
        self.assertEqual(second["summary"], self.options[2]["title"])

    def test_same_day_direct_edit(self):
        self.same_day()
        first, second = self.events.values()
        with tempfile.TemporaryDirectory() as folder, patch.object(plans, "STATE", Path(folder) / "state.json"):
            with patch.object(plans, "save", self.real_save):
                plans.save(self.state)
                updated = plans.edit_tracked(self.client, "b30", "2027-01-01", second["id"],
                                             second["etag"], start="17:15", duration_minutes=45)
                self.assertEqual(updated["start"], "17:15")
                self.assertEqual(first["start"]["dateTime"][11:16], "15:30")
                self.assertTrue(plans.unchanged_hold(second, updated, "b30"))
                self.assertEqual(second["end"]["dateTime"][11:16], "18:00")
                self.assertEqual(len(self.writes), 3)

    def test_same_day_ambiguous_and_missing_evidence(self):
        self.messages[2]["text"] = "1st, 3:30-4:30pm or 5-6pm?"
        option = dict(self.options[2], start="15:30", end="16:30", time_quote="3:30-4:30pm")
        self.run_scan({"options": [option, dict(option, start="17:00", end="18:00")]})
        self.run_scan({"options": [option, dict(option, start="", time_quote="5-6pm")]})
        self.assertFalse(self.writes)

    def test_manual_pause_requires_separate_arrangement(self):
        pause = {"group": "paused", "proposal": self.messages[1]["time"], "day": "2026-12-31"}
        with patch.object(plans, "paused_plan", return_value=pause):
            self.run_scan(self.options[1])
            self.assertTrue(self.pending[0]["paused"])
            self.run_scan(self.options[2])
            self.run_scan(dict(self.options[1], independent_of="paused"))
            self.assertFalse(self.writes)
            self.state["plans"]["b30"] = {"2027-01-01": dict(self.options[2], id="removed",
                released=True, proposal=pause["proposal"], group="paused")}
            self.run_scan(dict(self.options[2], start="12:00", independent_of="paused"))
            self.assertEqual(len(self.writes), 1)
            self.assertTrue(self.state["plans"]["b30"]["2027-01-01"]["released"])

    def test_local_override_only_allows_a_fresh_offer_from_damon(self):
        pause = dict(group="paused", day="2026-12-31", proposal=self.messages[1]["time"], pause_scope="offer")
        result = dict(new_offer_for="paused", options=[self.options[2]])
        with patch.object(plans, "paused_plan", return_value=pause):
            self.run_scan(dict(result, options=[self.options[1]]))
            self.messages[2]["me"] = False
            self.run_scan(result)
            self.messages[2]["me"] = True
            self.messages[2]["new"] = False
            self.run_scan(result)
            self.messages[2]["new"] = True
            for scope in ("all", "tentative"):
                pause["pause_scope"] = scope
                self.run_scan(result)
            self.assertFalse(self.writes)
            pause["pause_scope"] = "offer"
            self.run_scan(result)
            self.assertEqual(len(self.writes), 1)
            self.assertTrue(self.events["2027-01-01"]["summary"].endswith("?"))

    def test_pause_scopes_and_duplicate_notice(self):
        self.messages[2]["text"] = "1st, 3:30-4:30pm or 5-6pm?"
        self.messages.append(dict(me=False, text="The earlier one works!", new=True,
                                  time="2026-12-28T19:10:00+00:00"))
        pause = dict(group="paused", day="2027-01-01", proposal=self.messages[2]["time"])
        decision = dict(paused_group="paused", options=[dict(
            self.options[2], tentative=False, start="15:30", end="16:30", time_quote="3:30-4:30pm")],
            resolution=dict(basis="explicit", index=3, support=2, quote=self.messages[3]["text"],
                            support_quote=self.messages[2]["text"], release=[]))
        withdrawn = dict(self.options[2], id="removed", released=True, proposal=pause["proposal"], group="paused")
        self.state["plans"]["b30"] = {"2027-01-01": withdrawn}
        with patch.object(plans, "paused_plan", return_value=pause):
            self.run_scan(decision)
            self.run_scan(decision)
            self.assertFalse(self.writes)
            notice, = self.state["outbox"]
            self.assertIn("pause", notice)
            with patch.object(plans, "conversation", return_value=(None, None, self.messages)), \
                    patch.object(plans, "duplicate", side_effect=[False, True]), \
                    patch.object(plans, "datetime", wraps=datetime) as clock, \
                    patch.object(plans, "Composio", return_value=self.client):
                clock.now.return_value = self.now
                self.assertTrue(plans.notice_current(self.state, notice))
                self.assertFalse(plans.notice_current(self.state, notice))
            pause["pause_scope"] = "all"
            self.run_scan(decision)
            self.assertFalse(self.writes)
            pause["pause_scope"] = "tentative"
            self.assertFalse(plans.notice_current(self.state, notice))
            for invalid in (dict(tentative=True), dict(time_quote="invented"), dict(option_id="removed")):
                self.run_scan(dict(decision, options=[dict(decision["options"][0], **invalid)]))
            self.run_scan(dict(decision, resolution=dict(decision["resolution"], release=["removed"])))
            self.assertFalse(self.writes)
            self.run_scan(decision)
            self.run_scan(decision)
            self.assertEqual(len(self.writes), 1)
            event, = self.events.values()
            self.assertEqual(event["start"]["dateTime"][11:16], "15:30")
            self.assertEqual(event["end"]["dateTime"][11:16], "16:30")
            self.assertTrue(withdrawn["released"])
            self.assertEqual(pause["pause_scope"], "tentative")

    def test_separate_options_and_replay(self):
        self.run_scan({"options": self.options[:2]})
        self.run_scan({"options": self.options})
        self.run_scan({"options": self.options})
        self.assertEqual(len(self.writes), 3)
        self.assertEqual(len(self.state["outbox"]), 3)
        for day, start, end in [("2026-12-31", "15:00", "17:00"), ("2027-01-01", "18:00", "21:00")]:
            event = self.events[day]
            self.assertEqual(event["start"]["dateTime"][11:16], start)
            self.assertEqual(event["end"]["dateTime"][11:16], end)
            self.assertEqual(event["transparency"], "opaque")
            self.assertEqual(event["extendedProperties"]["private"]["iris_plan"], plans.digest("b30" + day))
        self.assertEqual(self.events["2027-01-02"]["transparency"], "transparent")
        self.assertEqual(self.events["2027-01-02"]["end"], {"date": "2027-01-03"})

    def test_existing_markers_and_resolution(self):
        self.run_scan({"options": self.options})
        self.state = {"plans": {}, "outbox": []}
        self.run_scan({"options": self.options})
        self.assertEqual(len(self.writes), 3)
        self.assertFalse(self.state["outbox"])
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "import.json"
            path.write_text(json.dumps({"b30": {
                p["day"]: dict(day=p["day"], id=p["day"], title=p["title"], scope=p["scope"],
                               group="one", tentative=True, hold=True, etag=self.events[p["day"]]["etag"],
                               proposal=self.messages[p["evidence"]]["time"]) for p in self.options}}))
            with patch.object(plans, "IMPORT", path):
                plans.import_holds(self.state)
                plans.import_holds(self.state)
        self.run_scan({"options": self.options})
        self.assertEqual(len(self.writes), 3)
        self.confirm()
        self.assertEqual(list(self.events), ["2027-01-01"])
        self.assertEqual(self.events["2027-01-01"]["summary"], "Meet Maxi Purewal")
        self.assertEqual(len(self.state["outbox"]), 3)
        self.run_scan({"options": self.options})
        self.assertEqual(len(self.writes), 6)

    def test_manual_changes_and_removals(self):
        self.run_scan({"options": self.options})
        self.events["2026-12-31"]["etag"] = "edited"
        del self.events["2027-01-02"]
        self.run_scan({"options": self.options})
        self.confirm()
        self.assertEqual(len(self.writes), 4)
        self.assertIn("2026-12-31", self.events)
        self.assertNotIn("2027-01-02", self.events)

    def test_unrelated_group_and_uncertain_choice(self):
        self.run_scan({"options": self.options})
        self.state["plans"]["b30"]["2026-12-31"]["group"] = "another"
        self.messages.append({"me": False, "text": "Maybe 1st at 7pm?"})
        self.run_scan(None)
        self.assertEqual(len(self.events), 3)
        self.confirm()
        self.assertIn("2026-12-31", self.events)
        self.assertNotIn("2027-01-02", self.events)

    def test_bad_evidence_and_work_guard(self):
        self.run_scan({"options": [self.options[0], dict(self.options[1], evidence=2)]})
        self.run_scan({"options": [dict(p, scope="work") for p in self.options]})
        self.run_scan({"options": [dict(p, evidence=-1) for p in self.options]})
        self.assertFalse(self.writes)

    def test_legacy_single_plan_and_removal(self):
        self.run_scan(self.options[0])
        self.state["plans"]["b30"] = self.state["plans"]["b30"]["2027-01-02"]
        self.events.clear()
        self.run_scan(self.options[0])
        self.assertEqual(len(self.writes), 1)

    def narrow(self):
        self.run_scan({"options": self.options})
        self.messages.extend([
            {"me": False, "text": "31st afternoon?", "time": "2026-12-28T23:08:16+00:00"},
            {"me": False, "text": "Where would you want to meet?", "time": "2026-12-28T23:08:22+00:00"},
        ])
        return {"preference": {"day": "2026-12-31", "proposal": 1, "quote": "31st afternoon?", "evidence": 3,
                               "followups": [{"index": 4, "quote": self.messages[4]["text"]}]}}

    def test_selection_followed_by_logistics(self):
        self.narrow()
        day = "2026-12-31"
        original = copy.deepcopy(self.events[day])
        result = {"options": [dict(self.options[1], tentative=False)], "resolution": {
            "basis": "selection_with_logistics", "index": 3, "quote": self.messages[3]["text"],
            "support": 1, "support_quote": self.messages[1]["text"],
            "followups": [{"index": 4, "quote": self.messages[4]["text"]}],
            "release": ["2027-01-01", "2027-01-02"]}}
        for changes in ({"followups": []}, {"support": 2, "support_quote": self.messages[2]["text"]},
                        {"quote": "31st"}, {"support_quote": "invented"}):
            self.run_scan(dict(result, resolution=dict(result["resolution"], **changes)))
        self.assertEqual(len(self.events), 3)
        self.assertTrue(self.state["plans"]["b30"][day]["tentative"])
        self.run_scan(copy.deepcopy(result))
        self.run_scan(copy.deepcopy(result))
        self.assertEqual(self.events, {day: original})
        self.assertFalse(self.state["plans"]["b30"][day]["tentative"])
        self.assertTrue(self.state["plans"]["b30"][day]["estimated"])
        self.assertEqual(self.writes.count("DELETE"), 2)

    def test_venue_followup_and_confirmation(self):
        preference = self.narrow()
        before = copy.deepcopy(self.events)
        day = "2026-12-31"
        item = self.state["plans"]["b30"][day]
        proposal = item["proposal"]
        self.run_scan(preference)
        self.run_scan(preference)
        self.run_scan({"options": [dict(self.options[1], tentative=False)]})
        self.assertEqual(len(self.writes), 4)
        self.assertEqual(len(self.state["outbox"]), 4)
        self.assertEqual(item["proposal"], proposal)
        self.assertEqual(item["preferred_at"], self.messages[3]["time"])
        self.assertEqual(item["etag"], self.events[day]["etag"])
        self.assertTrue(item["tentative"])
        self.assertIn("31st afternoon?", self.events[day]["description"])
        self.assertIn("Where would you want to meet?", self.events[day]["description"])
        before[day].update(etag=item["etag"], description=self.events[day]["description"])
        self.assertEqual(self.events, before)
        self.messages.extend([
            {"me": True, "text": "Yes, let's do 31st at 3pm!", "time": "2026-12-28T23:10:00+00:00"},
            {"me": True, "text": "Where should we meet?", "time": "2026-12-28T23:10:01+00:00"},
        ])
        confirmed = dict(self.options[1], accept=5, evidence=3, tentative=False, start="15:00", end="17:00")
        result = {"options": [confirmed], "resolution": {
            "basis": "explicit", "support": 3, "support_quote": self.messages[3]["text"],
            "followups": [{"index": 6, "quote": self.messages[6]["text"]}],
            "index": 5, "quote": self.messages[5]["text"], "release": ["2027-01-01", "2027-01-02"]}}
        self.run_scan(result)
        self.run_scan(result)
        self.assertEqual(len(self.writes), 7)
        self.assertEqual(list(self.events), [day])
        self.assertEqual(self.events[day]["summary"], "Meet Maxi Purewal")
        self.assertEqual(self.state["plans"]["b30"][day]["proposal"], proposal)

    def test_batched_choice_with_shifted_indices_and_user_entry(self):
        day, other = "2027-01-03", "2027-01-02"
        self.messages = [
            dict(me=False, text="Lunch this weekend?", time="2026-12-28T15:30:00+00:00"),
            dict(me=True, text="Saturday or Sunday?", time="2026-12-28T15:40:00+00:00"),
            dict(me=False, text="Sunday works!", time="2026-12-28T16:01:00+00:00", new=True),
            dict(me=False, text="Somewhere inexpensive please", time="2026-12-28T16:02:00+00:00", new=True),
        ]
        option = dict(self.options[0], day=day, title="Lunch with a friend", date_quote="Sunday", window="lunch")
        self.events[other] = dict(id="personal", etag="original", summary="Lunch?", start={"date": other})
        original = copy.deepcopy(self.events[other])
        with patch.object(plans, "duplicate", side_effect=lambda *args: bool(args[-1])):
            self.run_scan({"options": [dict(option, day=other, date_quote="Saturday"), option]})
        item = self.state["plans"]["b30"][day]
        self.assertTrue(item["tentative"])
        result = {"options": [dict(option, accept=0, evidence=0, tentative=False)], "resolution": {
            "basis": "explicit", "index": 1, "quote": self.messages[2]["text"], "support": 0,
            "support_quote": self.messages[1]["text"], "release": [other],
            "followups": [{"index": 2, "quote": self.messages[3]["text"]}]}}
        for changes in ({"quote": "Sunday"}, {"support_quote": "Sunday?"}, {"followups": []},
                        {"followups": [{"index": 3, "quote": self.messages[3]["text"]}]}):
            self.run_scan(dict(result, resolution=dict(result["resolution"], **changes)))
            self.assertTrue(item["tentative"])
        self.run_scan(result)
        self.assertEqual(self.pending[0]["other_calendar_entries"][0]["id"], "personal")
        self.assertFalse(item["tentative"])
        self.assertTrue(item["estimated"])
        self.assertEqual(len(self.state["outbox"]), 2)
        with patch.object(plans, "Composio", return_value=self.client):
            self.assertTrue(plans.notice_current(self.state, self.state["outbox"][-1]))
        self.run_scan(result)
        self.assertEqual(len(self.state["outbox"]), 2)
        self.assertEqual(self.events[other], original)
        self.assertEqual(self.writes, ["GOOGLECALENDAR_CREATE_EVENT"])
        with patch.object(plans, "Composio", return_value=self.client):
            self.assertFalse(plans.notice_current(self.state, self.state["outbox"][0]))

    def test_queued_notice_checks_live_revision(self):
        self.run_scan(self.options[0])
        note = self.state["outbox"][0]
        with patch.object(plans, "Composio", return_value=self.client):
            self.assertTrue(plans.notice_current(self.state, note))
            self.events["2027-01-02"]["etag"] = "independent edit"
            self.assertFalse(plans.notice_current(self.state, note))

    def test_preference_guards(self):
        preference = self.narrow()
        day = "2026-12-31"
        event = self.events[day]
        item = self.state["plans"]["b30"][day]
        event["etag"] = "edited"
        self.run_scan(preference)
        event["etag"] = item["etag"]
        item["preferred_at"] = "2026-12-28T23:08:16.000Z"
        self.run_scan(None)
        del item["preferred_at"]
        self.messages[3]["text"] = "31st or 1st?"
        self.run_scan(preference)
        self.messages[3]["text"] = "31st won't work"
        self.run_scan(preference)
        self.messages[3]["text"] = "31st afternoon?"
        self.messages.append({"me": False, "text": "Actually, cancel that"})
        self.run_scan(preference)
        self.assertEqual(len(self.writes), 3)

    def test_preference_weekday_existing_description(self):
        self.narrow()
        self.messages[3]["text"] = "Friday works better for me"
        day = "2027-01-01"
        self.events[day]["description"] = "Existing notes"
        self.run_scan({"preference": {"day": day, "proposal": 2, "evidence": 3, "quote": "Friday",
                                      "followups": [{"index": 4, "quote": self.messages[4]["text"]}]}})
        self.assertEqual(len(self.writes), 4)
        self.assertTrue(self.events[day]["description"].startswith("Existing notes\n\n"))
        self.assertEqual(len(self.events), 3)

    def test_indirect_choice_and_logistics(self):
        result = self.narrow()
        self.messages[3]["text"] = "The earlier afternoon is easier for me"
        self.messages[4]["text"] = "I can come your way. Which station is closest?"
        choice = result["preference"]
        choice.update(quote=self.messages[3]["text"],
                      followups=[{"index": 4, "quote": self.messages[4]["text"]}])
        self.run_scan(result)
        self.assertEqual(len(self.writes), 4)
        self.assertEqual(len(self.events), 3)
        event = self.events[choice["day"]]
        self.assertIn(self.messages[4]["text"], event["description"])
        self.assertEqual(event["start"]["dateTime"][11:16], "15:00")

    def test_null_decision_and_stale_evidence(self):
        result = self.narrow()
        self.messages.pop()
        self.run_scan(None)
        self.assertEqual(len(self.writes), 3)
        self.messages.append({"me": False, "text": "Actually, I can't make that",
                              "time": "2026-12-28T23:10:00+00:00"})
        self.run_scan(result)
        self.run_scan(None)
        self.assertEqual(len(self.writes), 3)

    def test_estimate_venue_and_agreed_time(self):
        self.run_scan({"options": self.options})
        self.messages.append({"me": False, "text": "Let's pencil in the first at the station",
                              "time": "2026-12-28T23:10:00+00:00"})
        day = "2027-01-01"
        selected = dict(self.options[2], title="Catch up with Maxi", tentative=False, place="Station")
        resolution = {"basis": "explicit", "index": 3, "quote": self.messages[3]["text"], "support": 2,
                      "support_quote": self.messages[2]["text"], "release": []}
        self.run_scan({"options": [selected], "resolution": resolution})
        event = self.events[day]
        self.assertEqual(event["location"], "Station")
        self.assertEqual(event["start"]["dateTime"][11:16], "18:00")
        self.assertEqual(event["summary"], "Catch up with Maxi?")
        self.assertFalse(self.state["plans"]["b30"][day]["tentative"])
        self.run_scan(dict(selected, start="19:00", end="21:00"))
        self.assertEqual(event["start"]["dateTime"][11:16], "19:00")
        self.run_scan(dict(selected, start="20:00", place="Elsewhere"))
        self.assertEqual(event["start"]["dateTime"][11:16], "19:00")
        self.assertEqual(event["location"], "Station")

    def test_missing_or_fabricated_evidence(self):
        result = self.narrow()
        for changes in ({"proposal": 2}, {"quote": "invented"}, {"followups": []},
                        {"evidence": 1}, {"day": "2027-01-01"}):
            self.run_scan({"preference": dict(result["preference"], **changes)})
        self.assertEqual(len(self.writes), 3)


    def test_single_additional_option_joins_only_the_identified_group(self):
        self.run_scan({"options": self.options[:2]})
        group = self.state["plans"]["b30"]["2026-12-31"]["group"]
        self.run_scan({"options": [self.options[2]], "group": "not-tracked"})
        self.assertEqual(len(self.events), 2)
        self.run_scan({"options": [self.options[2]], "group": group})
        self.assertEqual(self.state["plans"]["b30"]["2027-01-01"]["group"], group)
        self.confirm()
        self.assertEqual(list(self.events), ["2027-01-01"])

    def test_direct_edit_during_review_reloads_saved_revision(self):
        self.narrow()
        day = "2026-12-31"
        item = self.state["plans"]["b30"][day]
        with tempfile.TemporaryDirectory() as folder, patch.object(plans, "STATE", Path(folder) / "state.json"):
            with patch.object(plans, "save", self.real_save):
                plans.save(self.state)
                def during_review(*args):
                    plans.edit_tracked(self.client, "b30", day, item["id"], item["etag"], duration_minutes=240)
                    return None

                with patch.object(plans, "classify", during_review), plans.locked_state() as (state, lock):
                    with self.assertRaisesRegex(RuntimeError, "changed during review"):
                        plans.record(self.client, state, "b30", "new", self.messages, "Messenger", self.now, lock)
                    self.assertEqual(state["plans"]["b30"][day]["duration_minutes"], 240)
                    self.assertEqual(state["plans"]["b30"][day]["etag"], self.events[day]["etag"])

    def test_direct_edit_then_logistics_without_original_date(self):
        self.narrow()
        day = "2026-12-31"
        event = self.events[day]
        item = self.state["plans"]["b30"][day]
        item.update(tentative=False, estimated=True)
        with tempfile.TemporaryDirectory() as folder, patch.object(plans, "STATE", Path(folder) / "state.json"):
            with patch.object(plans, "save", self.real_save):
                plans.save(self.state)
                saved = plans.edit_tracked(self.client, "b30", day, item["id"], item["etag"],
                                           start="14:00", duration_minutes=240, title="Meet Maxi")
                self.assertEqual(saved["etag"], event["etag"])
                self.assertEqual(saved["start"], "14:00")
                with self.assertRaises(ValueError):
                    plans.edit_tracked(self.client, "b30", day, item["id"], item["etag"], remove=True)
                self.state = json.loads(plans.STATE.read_text())
                self.assertEqual(self.state["plans"]["b30"][day], saved)
        self.messages = [
            {"me": True, "text": "Shall we aim for 3 at Hyde Park Corner?", "time": "2026-12-29T16:17:00Z"},
            {"me": False, "text": "Great idea", "time": "2026-12-29T16:23:00Z"}]
        self.now = datetime.fromisoformat("2026-12-29T16:30:00Z")
        details = dict(id=item["id"], start="15:00", place="Hyde Park Corner",
                       evidence=[dict(index=0, quote="aim for 3"), dict(index=1, quote="Great idea")])
        for invalid in (dict(details, id="unrelated"), dict(details, evidence=[dict(index=1, quote="invented")])):
            self.run_scan({"logistics": invalid})
        self.assertEqual(len(self.writes), 4)
        self.run_scan({"logistics": details})
        self.run_scan({"logistics": details})
        self.assertEqual(len(self.writes), 5)
        self.assertEqual(event["start"]["dateTime"][11:16], "15:00")
        self.assertEqual(event["end"]["dateTime"][11:16], "19:00")
        self.assertEqual(event["location"], "Hyde Park Corner")
        self.assertEqual(event["summary"], "Meet Maxi")
        self.assertEqual(len(self.events), 3)
        item = self.state["plans"]["b30"][day]
        self.assertEqual(item["etag"], event["etag"])
        self.assertFalse(item["estimated"])
        self.assertFalse(item["hold"])
        self.messages.append({"me": False, "text": "4 instead?", "time": "2026-12-29T16:25:00Z"})
        event["etag"] = "independent"
        self.run_scan({"logistics": dict(details, start="16:00", evidence=[dict(index=2, quote="4 instead?")])})
        self.assertEqual(len(self.writes), 5)
        self.assertFalse(next(p for p in self.pending if p["day"] == day)["editable"])

    def test_group_context_is_read_only(self):
        self.narrow()
        day = "2026-12-31"
        item = self.state["plans"]["b30"][day]
        item.update(tentative=False)
        history = copy.deepcopy(self.messages)
        self.messages = [dict(me=False, text="We said 3", time="2026-12-28T18:00:00Z")]
        self.result = {"logistics": dict(id=item["id"], start="15:00",
                                        evidence=[dict(index=0, quote="We said 3")])}
        count = len(self.writes)
        with patch.object(plans, "conversation", return_value=(None, None, history)):
            plans.record(self.client, self.state, "b50", self.messages[0]["time"], self.messages,
                         "Messenger", self.now, participants={"b50": {"friend", "other"}, "b30": {"friend"}})
        context = next(entry for entry in self.pending if entry["id"] == item["id"])
        self.assertEqual(context["conversation"], history)
        self.assertTrue(context["context_only"])
        self.assertFalse(context["editable"])
        self.assertEqual(count, len(self.writes))
        self.assertNotIn("b50", self.state["plans"])

    def test_new_logistics_after_independent_retime(self):
        self.narrow()
        day = "2026-12-31"
        item = self.state["plans"]["b30"][day]
        item.update(tentative=False, estimated=True, duration_minutes=180)
        event = self.events[day]
        event.update(etag="changed", updated="2026-12-29T12:58:37Z",
                     start={"dateTime": day + "T13:00:00Z"}, end={"dateTime": day + "T15:00:00Z"},
                     organizer={"self": True, "email": plans.PRIVATE}, status="confirmed",
                     description="Keep my note")
        self.now = datetime.fromisoformat("2026-12-29T15:00:00Z")
        self.messages = [
            dict(me=True, text="One or half one?", time="2026-12-29T14:00:00Z", new=False),
            dict(me=False, text="Let's pencil in the latter", time="2026-12-29T14:05:00Z", new=True),
            dict(me=True, text="Works for me", time="2026-12-29T14:06:00Z", new=True)]
        details = dict(id=item["id"], start="13:30", provisional=True, reconcile=True,
                       evidence=[dict(index=i, quote=m["text"]) for i, m in enumerate(self.messages)])
        count = len(self.writes)
        for invalid in (dict(details, reconcile=False), dict(details, place="New place"),
                        dict(details, evidence=details["evidence"][1:2])):
            self.run_scan({"logistics": invalid})
        event["updated"] = "2026-12-29T14:07:00Z"
        self.run_scan({"logistics": details})
        event["updated"] = "2026-12-29T12:58:37Z"
        with patch.object(plans, "duplicate", return_value=True):
            self.run_scan({"logistics": details})
        with patch.object(plans, "paused_plan", return_value={"group": item["group"]}):
            self.run_scan({"logistics": details})
        self.assertEqual(len(self.writes), count)
        self.run_scan({"logistics": details})
        self.run_scan({"logistics": details})
        self.assertEqual(len(self.writes), count + 1)
        self.assertEqual(event["start"]["dateTime"][11:16], "13:30")
        self.assertEqual(event["end"]["dateTime"][11:16], "15:30")
        self.assertEqual(event["description"], "Keep my note")
        updated = self.state["plans"]["b30"][day]
        self.assertEqual(updated["etag"], event["etag"])
        self.assertEqual(updated["duration_minutes"], 120)
        self.assertTrue(updated["estimated"])
        self.assertFalse(updated["tentative"])

    def test_direct_etag_race(self):
        self.narrow()
        day = "2026-12-31"
        item = self.state["plans"]["b30"][day]
        with tempfile.TemporaryDirectory() as folder, patch.object(plans, "STATE", Path(folder) / "state.json"):
            plans.STATE.write_text(json.dumps(self.state))
            self.client.tools.proxy = lambda **kwargs: SimpleNamespace(status=412)
            with self.assertRaises(ValueError):
                plans.edit_tracked(self.client, "b30", day, item["id"], item["etag"], duration_minutes=240)
            self.assertEqual(json.loads(plans.STATE.read_text()), self.state)

    def test_intervening_revision_after_patch_is_not_adopted(self):
        self.narrow()
        day = "2026-12-31"
        item = self.state["plans"]["b30"][day]

        def concurrent_edit(**args):
            self.proxy(**args)
            event = self.events[day]
            response = SimpleNamespace(status=200, data={"etag": event["etag"]})
            event.update(etag="other", reminders={"useDefault": False})
            return response

        self.client.tools.proxy = concurrent_edit
        with tempfile.TemporaryDirectory() as folder, patch.object(plans, "STATE", Path(folder) / "state.json"):
            self.real_save(self.state)
            with self.assertRaisesRegex(ValueError, "changed after update"):
                plans.edit_tracked(self.client, "b30", day, item["id"], item["etag"], duration_minutes=240)
            self.assertEqual(json.loads(plans.STATE.read_text()), self.state)

    def test_reviewed_direct_edit(self):
        self.run_scan({"options": [self.options[0]]})
        day = "2027-01-02"
        item = self.state["plans"]["b30"][day]
        event = self.events[day]
        event.update(etag="different", organizer={"self": True, "email": plans.PRIVATE},
                     summary="Meet Anish", location="Station", description="Keep this",
                     start={"dateTime": day + "T20:30:00Z"}, end={"dateTime": day + "T22:30:00Z"},
                     transparency="opaque")
        args = (self.client, "b30", day, item["id"], event["etag"])
        reviewed = dict(tracked_etag=item["etag"], reviewed_event=copy.deepcopy(event))
        with tempfile.TemporaryDirectory() as folder, patch.object(plans, "STATE", Path(folder) / "state.json"), \
                patch.object(plans, "save", self.real_save):
            plans.save(self.state)
            for changes in ({}, {"tracked_etag": "wrong"}, {"reviewed_event": {}}, {"remove": True}):
                with self.assertRaises(ValueError):
                    plans.edit_tracked(*args, **(dict(reviewed, **changes) if changes else {}))
            with self.assertRaises(ValueError):
                plans.patch_hold(self.client, plans.PRIVATE, event, {}, plans.date.fromisoformat(day), False)
            for changes in ({"etag": "newer"}, {"location": "Elsewhere"}, {"attendees": [{}]},
                            {"organizer": {"self": False}}, {"recurringEventId": "series"}):
                event.update(changes)
                with self.assertRaises(ValueError):
                    plans.edit_tracked(*args, **reviewed, start="21:00")
                event.clear()
                event.update(copy.deepcopy(reviewed["reviewed_event"]))
            self.assertEqual(json.loads(plans.STATE.read_text()), self.state)
            self.assertEqual(len(self.writes), 1)
            saved = plans.edit_tracked(*args, **reviewed, start="21:00", estimated=False)
            self.assertEqual(len(self.writes), 2)
            self.assertEqual(saved, json.loads(plans.STATE.read_text())["plans"]["b30"][day])
            self.assertEqual((saved["start"], saved["duration_minutes"], saved["place"]), ("21:00", 120, "Station"))
            self.assertEqual(event["description"], "Keep this")
            self.assertEqual(event["end"]["dateTime"], day + "T23:00:00+00:00")
            self.assertEqual(saved["etag"], event["etag"])
            with self.assertRaises(ValueError):
                plans.edit_tracked(*args, **reviewed, start="21:00")
            self.assertEqual(len(self.writes), 2)

    def test_reviewed_revision_without_calendar_write(self):
        self.narrow()
        day = "2026-12-31"
        item = self.state["plans"]["b30"][day]
        event = self.events[day]
        event.update(etag="later", organizer={"self": True, "email": plans.PRIVATE},
                     start={"dateTime": day + "T15:15:00Z"}, end={"dateTime": day + "T18:30:00Z"})
        with tempfile.TemporaryDirectory() as folder, patch.object(plans, "STATE", Path(folder) / "state.json"), \
                patch.object(plans, "save", self.real_save):
            plans.save(self.state)
            before = len(self.writes)
            saved = plans.edit_tracked(self.client, "b30", day, item["id"], event["etag"],
                                       tracked_etag=item["etag"], reviewed_event=copy.deepcopy(event))
            self.assertEqual(before, len(self.writes))
            self.assertEqual((saved["start"], saved["duration_minutes"]), ("15:15", 195))
            self.assertTrue(saved["tentative"])
            self.assertEqual(saved, json.loads(plans.STATE.read_text())["plans"]["b30"][day])

    def test_out_of_office_is_metadata(self):
        event = dict(summary="Away", start={"dateTime": "2026-12-31T12:00:00Z"}, eventType="outOfOffice")
        self.assertFalse(plans.blocks_time(event))
        self.assertTrue(plans.blocks_time(dict(event, eventType="default", summary="Out of office")))


class CalendarInputs(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "state.json"
        self.now = datetime.now(plans.LONDON)
        self.stamp = self.now.isoformat()
        self.state = {"Beeper": self.stamp, "Gmail": self.stamp, "plans": {}, "seen": {}, "outbox": []}
        self.chats = []
        self.history = {}
        self.mail = []
        self.calls = []
        self.client = SimpleNamespace(tools=SimpleNamespace(execute=self.execute))
        for name, value in (("STATE", self.path), ("IMPORT", self.path.with_suffix(".missing")),
                            ("Composio", lambda: self.client), ("read_chat", self.read),
                            ("classify", self.classify)):
            mock = patch.object(plans, name, value)
            mock.start()
            self.addCleanup(mock.stop)

    def add_chat(self, number, text):
        item = {"id": str(number), "timestamp": self.stamp, "text": text}
        self.history[str(number)] = [item, {"id": "older", "isSender": True,
            "timestamp": self.stamp, "text": "Shall we do 31st?"}]
        self.chats.append({"localChatID": str(number), "network": "Messenger", "preview": item})

    def read(self, path):
        if path == "/chats":
            return self.chats
        self.assertTrue(path.endswith("/history"))
        return self.history[path.split("/")[2]]

    def execute(self, tool, **kwargs):
        self.assertEqual(kwargs["connected_account_id"], plans.GMAIL_ACCOUNT)
        args = kwargs["arguments"]
        if tool == "GMAIL_FETCH_EMAILS":
            if args.get("page_token"):
                data = {"messages": self.mail}
            else:
                data = {"messages": self.mail[:1], "nextPageToken": "another"}
        else:
            self.assertEqual(tool, "GMAIL_FETCH_MESSAGE_BY_THREAD_ID")
            self.assertEqual(args["thread_id"], "thread")
            data = {"messages": self.mail}
        return {"successful": True, "data": data}

    def classify(self, messages, now, pending):
        self.calls.append((messages, pending))
        return None

    def test_short_replies_once_with_context_and_privacy(self):
        self.add_chat(1, "That suits me")
        self.add_chat(2, "Aha")
        self.chats[-1]["title"] = "Iris from work"
        self.history["2"].pop()
        for number, boundary in enumerate(({"id": next(iter(plans.IRIS_ROOMS)), "title": "Renamed"}, {"isReadOnly": True},
                                           {"network": "Beeper"}), 3):
            self.add_chat(number, "Private")
            self.chats[-1].update(boundary)
        self.mail = [dict(threadId="thread", messageId=mid, messageText=text, labelIds=labels)
                     for mid, text, labels in [("a", "31st?", ["SENT"]), ("b", "Fine", []),
                                               ("c", "Private", ["DRAFT"])]]
        self.state["plans"]["b1"] = {"2099-01-01": {"day": "2099-01-01", "hold": True}}
        plans.scan(self.state)
        plans.scan(json.loads(self.path.read_text()))
        self.assertEqual(len(self.calls), 3)
        self.assertEqual([m["text"] for m in self.calls[0][0]], ["Shall we do 31st?", "That suits me"])
        self.assertEqual(self.calls[0][1][0]["day"], "2099-01-01")
        self.assertEqual([m["text"].strip() for m in self.calls[2][0]], ["31st?", "Fine"])
        self.assertEqual(self.state["seen"]["gthread"], "b")
        new = {"id": "next", "timestamp": self.stamp, "text": "Perfectly fine"}
        self.history["1"].insert(0, new)
        self.chats[0]["preview"] = new
        plans.scan(self.state)
        self.assertEqual(len(self.calls), 4)

    def test_activity_boundary_includes_all_new_messages_with_equal_timestamps(self):
        self.add_chat(1, "Proposal")
        plans.scan(self.state)
        first = dict(id="new1", timestamp=self.stamp, text="That works")
        last = dict(id="new2", timestamp=self.stamp, text="Where?")
        self.history["1"][:0] = [last, first]
        self.chats[0]["preview"] = last
        plans.scan(self.state)
        plans.scan(self.state)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual([m["new"] for m in self.calls[-1][0]], [False, False, True, True])
        self.assertEqual(self.state["beeper_ids"]["b1"], "new2")

    def test_stale_read_and_failure_do_not_block_later_items(self):
        self.add_chat(1, "One")
        self.add_chat(2, "Two")
        self.add_chat(3, "Three")
        fresh = self.history["1"].pop(0)
        def classify(messages, now, pending):
            if messages[-1]["text"] == "Two":
                raise TimeoutError
            return self.classify(messages, now, pending)

        with patch.object(plans, "classify", classify):
            plans.scan(self.state)
        self.assertEqual(set(self.state["queue"]), {"b1", "b2"})
        self.assertEqual(len(self.calls), 1)
        self.chats.clear()
        self.history["1"].insert(0, fresh)
        state = json.loads(self.path.read_text())
        plans.scan(state)
        self.assertFalse(state["queue"])
        self.assertEqual(len(self.calls), 3)

    def test_calendar_failure_reuses_only_the_same_decision(self):
        self.add_chat(1, "Fine")
        with patch.object(plans, "classify", return_value={"options": []}) as model:
            with patch.object(plans, "validate", side_effect=RuntimeError):
                model.return_value = {"options": [{}]}
                plans.scan(self.state)
            state = json.loads(self.path.read_text())
            plans.scan(state)
            self.assertEqual(model.call_count, 1)
            self.assertFalse(state["queue"])
            self.assertFalse(state["decisions"])

    def test_locked_checkpoint_and_private_diagnostics(self):
        self.add_chat(1, "Sensitive conversation")
        self.state["plans"]["b1"] = {"2099-01-01": {"day": "2099-01-01", "title": "Private plan"}}
        plans.save(self.state)
        with plans.locked_state() as (state, lock):
            plans.scan(state, lock)
        saved = json.loads(self.path.read_text())
        self.assertFalse(saved["queue"])
        self.assertFalse(saved["decisions"])
        self.assertEqual(saved["beeper_ids"]["b1"], "1")
        raw = self.path.with_suffix(".audit.jsonl").read_text()
        for private in ("Sensitive conversation", "Private plan", "2099-01-01", "Shall we do"):
            self.assertNotIn(private, raw)
        rows = [json.loads(line) for line in raw.splitlines()]
        self.assertEqual([row["stage"] for row in rows if "chat" in row],
                         ["reading", "context", "model_started", "model_null", "checkpoint"])
        self.assertEqual(self.path.with_suffix(".audit.jsonl").stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.path.with_suffix(".audit.key").stat().st_mode & 0o777, 0o600)

    def test_invalid_evidence_retried_once_across_scans(self):
        self.add_chat(1, "Private message")
        invalid = {"options": [{"day": self.now.date().isoformat(), "accept": 0, "evidence": 0,
                                "date_quote": "Invented evidence"}]}
        with patch.object(plans, "classify", return_value=invalid) as model:
            plans.save(self.state)
            for attempt in range(3):
                with plans.locked_state() as (state, lock):
                    plans.scan(state, lock)
                    self.assertEqual("b1" in state["queue"], attempt == 0)
                    self.assertEqual("b1" in state["seen"], attempt != 0)
                    self.assertFalse(state["decisions"])
            self.assertEqual(model.call_count, 2)
        raw = self.path.with_suffix(".audit.jsonl").read_text()
        self.assertNotIn("Invented evidence", raw)
        self.assertNotIn("Private message", raw)
        stages = [json.loads(row)["stage"] for row in raw.splitlines()]
        self.assertEqual(stages.count("date_quote"), 2)
        self.assertEqual(stages.count("evidence_retry"), 1)
        self.assertEqual(stages.count("evidence_rejected"), 1)
        self.assertEqual(stages.count("checkpoint"), 1)
