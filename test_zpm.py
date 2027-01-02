#!/usr/bin/env python3
"""Offline regression tests. No credentials or actual Zabbix requests."""
import contextlib
from copy import deepcopy
import csv
import io
import json
import os
import re
import shlex
import runpy
from pathlib import Path
import ssl
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request

sys.path.insert(0, str(Path(__file__).resolve().parent))
import zpm


# The fake is programmed with overlapping host names, valid/disabled triggers,
# ineligible problems and an inaccessible trigger. That makes accidental
# broad matching or unsafe cleanup detectable. Calls are recorded separately
# from writes so a read-only test can prove there was no mutation attempt.
class FakeRpc:
    """Stateful mock of the API methods used by the CLI."""
    def __init__(self):
        now = int(time.time())
        self.problems = {}
        self.events = {}
        self.triggers = {}
        # Closed problem events and distinct OK/recovery events model the
        # event.get archive independently of the open problem table.
        self.history = {}
        self.recent = {}
        self.recoveries = {}
        self.history_clock = {}
        self.now = now
        self.calls = []
        self.writes = []
        self.recheck = None
        self.fail_write = None
        self.settings = {"ok_period": "5m"}
        self.settings_denied = False
        # (event, host, description, severity, trigger enabled?, manual close,
        #  suppressed, acknowledged, manual suppression, age in days)
        fixtures = [
            ("11", "nas1", "Connection lost", 4, True, True, False, False, False, 8),
            ("12", "nas10", "Connection lost", 4, True, True, False, False, False, 8),
            ("13", "nas1", "Disk full", 4, True, False, False, True, False, 10),
            ("14", "nas1", "Disabled old check", 3, False, True, False, False, False, 8),
            ("15", "nas1", "Disabled protected check", 3, False, False, False, False, False, 8),
            ("16", "nas1", "Manually suppressed", 2, True, True, True, False, True, 2),
            ("17", "nas1", "Maintenance only", 2, True, True, True, False, False, 2),
            ("18", "nas1", "New problem", 4, True, True, False, False, False, 1),
            ("19", "other", "Hidden metadata", 4, True, True, False, False, False, 8),
        ]
        for eid, host, desc, sev, enabled, close, sup, ack, manual, age in fixtures:
            tid = str(int(eid) + 100)
            self.problems[eid] = {"eventid": eid, "objectid": tid, "name": desc, "clock": str(now-age*86400-10),
                                  "severity": str(sev), "r_eventid": "0", "suppressed": str(int(sup)),
                                  "acknowledged": str(int(ack)), "suppression_data": [
                                      {"userid": "5" if manual else "0", "maintenanceid": "0" if manual else "6"}
                                  ] if sup else []}
            self.events[eid] = {"eventid": eid, "objectid": tid, "hosts": [
                {"hostid": "1", "host": host, "name": host.upper(), "status": "0"}]}
            self.triggers[tid] = {"triggerid": tid, "status": str(int(not enabled)),
                                  "manual_close": str(int(close)), "items": [{"itemid": "1", "status": "0"}],
                                  "hosts": [{"hostid": "1", "status": "0"}]}
        del self.triggers["119"]

    def add_resolved(self, eid, rid, host, age, closed_age, *, recovery_visible=True, desc="Resolved check", recent=False):
        start = self.now - age * 86400
        end = self.now - closed_age * 86400
        self.history[eid] = {"eventid": eid, "objectid": "111", "name": desc,
                             "clock": str(start), "severity": "4", "r_eventid": rid,
                             "value": "1", "hosts": [{"hostid": "1", "host": host,
                                                        "name": host.upper(), "status": "0"}]}
        self.history_clock[rid] = end
        if recent:
            # The server decides which recently recovered problem rows are
            # still visible through problem.get; this is independent of days.
            self.recent[eid] = {**self.history[eid], "r_clock": str(end) if recovery_visible else "0"}
        if recovery_visible:
            self.recoveries[rid] = {"eventid": rid, "clock": str(end), "value": "0"}

    def call(self, method, params):
        self.calls.append((method, params.copy()))
        if method == "settings.get":
            if self.settings_denied:
                raise zpm.ApiError("settings.get: permission denied")
            return self.settings
        # A recheck callback simulates the server changing after the initial
        # planning snapshot but before the targeted per-event revalidation.
        # Returning copies mimics separate HTTP responses.
        if method == "problem.get":
            if self.recheck and params.get("eventids") and len(self.calls) > 3:
                f = self.recheck
                self.recheck = None
                f(self)
            table = {i:p for i,p in self.problems.items() if p["r_eventid"] == "0"}
            if params.get("recent"):
                table.update(self.recent)
            ids = params.get("eventids", list(table))
            return [table[i].copy() for i in ids if i in table]
        if method == "event.get":
            if "r_eventid" in params.get("output", []):
                # event.get history contains both open and recovered problem
                # events. Emulate overlap filtering against their lifetimes.
                all_events = {eid: {**p, **self.events[eid], "value": "1"}
                              for eid,p in self.problems.items() if eid in self.events}
                all_events.update(self.history)
                result=[]
                for eid in params.get("eventids", list(all_events)):
                    if eid not in all_events:
                        continue
                    event=all_events[eid]
                    end=self.history_clock.get(event.get("r_eventid"), self.now)
                    if end < params.get("problem_time_from",0) or int(event["clock"]) > params.get("problem_time_till",self.now):
                        continue
                    if not params.get("time_from",0) <= int(event["clock"]) <= params.get("time_till",self.now):
                        continue
                    result.append(event.copy())
                return result
            if "clock" in params.get("output", []):
                return [self.recoveries[i].copy() for i in params["eventids"] if i in self.recoveries]
            metadata = {**self.events, **self.history}
            return [metadata[i].copy() for i in params["eventids"] if i in metadata]
        if method == "trigger.get":
            return [self.triggers[i].copy() for i in params["triggerids"] if i in self.triggers]
        # Record the attempted mutation before simulating a lost or incorrect
        # confirmation. The caller cannot safely conclude that a failed reply
        # means the request was never applied.
        if method == "event.acknowledge":
            self.writes.append(params.copy())
            if self.fail_write == "timeout":
                raise zpm.ApiError("Timeout waiting for response.")
            if self.fail_write == "wrong_id":
                return {"eventids": ["999999"]}
            return {"eventids": params["eventids"]}
        raise AssertionError(method)


class SuppressionChangeRpc(FakeRpc):
    """Simulate Zabbix applying acknowledged suppression updates after a delay."""
    def __init__(self):
        super().__init__()
        self.problems["16"]["suppression_data"][0]["suppress_until"]="0"
        self.problems["17"]["suppression_data"][0]["suppress_until"]=str(self.now+7200)
        for eid in ("11","16","17"):
            self.problems[eid]["name"]="DNSSEC is disabled"
        self.pending=None
        self.delay_reads=1
        self.fail_stage=None

    def call(self,method,params):
        if method=="problem.get" and self.pending and params.get("eventids"):
            eid,action,expiry,delay=self.pending
            if eid in params["eventids"]:
                if delay:
                    self.pending=(eid,action,expiry,delay-1)
                else:
                    self.pending=None
                    p=self.problems[eid]
                    if action==64:
                        if self.fail_stage=="maintenance_after_unsuppress":
                            p["suppression_data"]=[{"userid":"0","maintenanceid":"6","suppress_until":str(self.now+3600)}]
                        elif self.fail_stage=="recovered_after_unsuppress":
                            p["r_eventid"]="999"
                        else:
                            p["suppressed"]="0"
                            p["suppression_data"]=[]
                    elif action==32:
                        p["suppressed"]="1"
                        p["suppression_data"]=[{"userid":"5","maintenanceid":"0","suppress_until":str(expiry+(60 if self.fail_stage=="wrong_expiry" else 0))}]
        if method=="event.acknowledge":
            action=params["action"] & ~4
            if self.fail_stage=="resuppress_failure" and action==32:
                self.fail_write="timeout"
            if self.fail_stage=="resuppress_interrupted" and action==32:
                self.writes.append(params.copy())
                raise KeyboardInterrupt
            result=super().call(method,params)
            if result.get("eventids")==params["eventids"] and self.fail_stage!="no_unsuppression":
                self.pending=(params["eventids"][0],action,params.get("suppress_until",0),self.delay_reads)
            return result
        return super().call(method,params)


# Exercise the real CLI entrypoint, not a second implementation of its logic.
# Parse the JSON report and verify its exit_code agrees with the return value.
# A fixture can be passed explicitly for tests involving changing state.
def run(args, rpc=None):
    f = FakeRpc() if rpc is None else rpc
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = zpm.main([*args, "--json"], rpc=f)
    report = json.loads(out.getvalue())
    assert report["exit_code"] == code
    return code, report, f


class IsolatedTest(unittest.TestCase):
    def setUp(self):
        # The operator may have real ZPM defaults configured. No regression
        # test should pick them up or depend on the caller's environment.
        env={k:v for k,v in os.environ.items() if not k.startswith(("ZPM_","ZABBIX_")) and k not in ("NO_COLOR", "COLORFGBG", "PAGER")}
        self.environment=patch.dict(os.environ,env,clear=True)
        self.environment.start()
        self.addCleanup(self.environment.stop)
        # Existing script-mode tests must behave identically when invoked
        # from a real console or a CI runner. Interactive tests opt in.
        self.terminal = patch.object(zpm, "interactive_terminal", return_value=False)
        self.terminal.start()
        self.addCleanup(self.terminal.stop)


# Argument/environment resolution has special precedence rules for mutually
# exclusive groups, --all and write consent. Any regression here can widen
# the scope of scripts, so test conflicting/inherited values before API use.
class EnvironmentTests(IsolatedTest):
    def test_text_length_environment_and_cli_overrides(self):
        self.assertEqual(zpm.parse([]).description_length, 80)
        with patch.dict(os.environ, {"ZPM_DESCRIPTION_LENGTH":"120", "ZPM_FULL_TEXT":"1"}):
            self.assertTrue(zpm.parse([]).full_text)
            a=zpm.parse(["--description-length","120"])
            self.assertFalse(a.full_text)
            self.assertEqual(a.description_length,120)
            a=zpm.parse(["--description-length","60"])
            self.assertFalse(a.full_text)
            self.assertEqual(a.description_length,60)
            self.assertTrue(zpm.parse(["--full-text","--description-length","60"]).full_text)
            a=zpm.parse(["--no-full-text"])
            self.assertFalse(a.full_text)
            self.assertEqual(a.description_length,120)
            a=zpm.parse(["--no-full-text","--description-length","60"])
            self.assertFalse(a.full_text)
            self.assertEqual(a.description_length,60)
            self.assertFalse(zpm.parse(["--full-text","--no-full-text"]).full_text)
            self.assertTrue(zpm.parse(["--no-full-text","--full-text"]).full_text)
        with patch.dict(os.environ, {"ZPM_FULL_TEXT":"invalid"}):
            self.assertFalse(zpm.parse(["--no-full-text"]).full_text)
            self.assertEqual(zpm.parse(["--no-full-text"]).description_length,80)
        with patch.dict(os.environ, {"ZPM_DESCRIPTION_LENGTH":"bad"}):
            with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):
                zpm.parse([])
            self.assertIn("ZPM_DESCRIPTION_LENGTH",err.getvalue())
            self.assertEqual(zpm.parse(["--description-length","70"]).description_length,70)
            self.assertTrue(zpm.parse(["--full-text"]).full_text)
        for value in ("0","3","abc","-20"):
            with self.subTest(value=value), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                zpm.parse(["--description-length",value])

    def test_every_boolean_preference_has_negative_override(self):
        # Operations are mutually exclusive choices, not boolean preferences.
        # Every environment-backed on/off setting must accept a negative
        # option so the caller can override a persistent true value.
        parser=zpm.parser()
        for action in parser._actions:
            if isinstance(action, (zpm.argparse._StoreTrueAction, zpm.argparse._StoreFalseAction)):
                self.fail(f"Boolean switch lacks a paired override: {action.option_strings}")
            if isinstance(action,zpm.argparse.BooleanOptionalAction):
                positives=[s for s in action.option_strings if s.startswith("--") and not s.startswith("--no-")]
                for option in positives:
                    self.assertIn("--no-"+option[2:],action.option_strings)
        self.assertEqual(zpm.completion_candidates([],"--no-f"),["--no-full-text"])

    def test_all_scalar_defaults_and_cli_overrides(self):
        env={
            "ZPM_ACTION":"suppress","ZPM_URL":"https://wrong.example/path",
            "ZABBIX_API_URL":"https://older.example/path","ZPM_CA":"old.pem",
            "ZPM_TOKEN_FILE":"old-token.txt","ZPM_TIMEOUT":"45","ZPM_MAX_ACTIONS":"12",
            "ZPM_HOST":"nas1","ZPM_PROBLEM":"Connection lost",
            "ZPM_SEVERITY":"high, disaster","ZPM_STATUS":"active, suppressed",
            "ZPM_EVENT_ID":"11, 12","ZPM_OLDER_THAN":"7d","ZPM_FROM":"2026-11-01",
            "ZPM_TO":"2026-11-30","ZPM_REGEX":"on","ZPM_RELAXED_CA":"yes",
            "ZPM_DRY_RUN":"true","ZPM_MESSAGE":"Test comment","ZPM_DURATION":"2h","ZPM_JSON":"1",
        }
        with patch.dict(os.environ,env):
            a=zpm.parse([])
            self.assertEqual(a.action,"suppress")
            self.assertEqual(a.url,"https://wrong.example/path")
            self.assertEqual(a.ca,"old.pem")
            self.assertEqual(a.token_file,"old-token.txt")
            self.assertEqual(a.timeout,45)
            self.assertEqual(a.max_actions,12)
            self.assertEqual(a.host,"nas1")
            self.assertEqual(a.problem,"Connection lost")
            self.assertEqual(a.severity,[4,5])
            self.assertEqual(a.status,["active","suppressed"])
            self.assertEqual(a.event_id,["11","12"])
            self.assertEqual(a.older_than,7*86400)
            self.assertEqual(a.date_from.isoformat(),"2026-11-01")
            self.assertEqual(a.date_to.isoformat(),"2026-11-30")
            self.assertTrue(a.regex and a.relaxed_ca and a.dry_run and a.json)
            self.assertEqual(a.message,"Test comment")
            self.assertEqual(a.duration,7200)
            a=zpm.parse(["--url","https://right.example/path","--ca","new.pem",
                         "--token-file","new-token.txt","--timeout","15","--max-actions","6",
                         "--host","nas10","--problem","Disk","--severity","warning",
                         "--status","acknowledged","--event-id","13","--older-than","1d",
                         "--from","2026-11-10","--to","2026-11-20","--no-regex",
                         "--no-relaxed-ca","--yes","--message","Other","--duration","permanent","--no-json"])
            self.assertEqual(a.url,"https://right.example/path")
            self.assertEqual(a.ca,"new.pem")
            self.assertEqual(a.token_file,"new-token.txt")
            self.assertEqual(a.timeout,15)
            self.assertEqual(a.max_actions,6)
            self.assertEqual(a.host,"nas10")
            self.assertEqual(a.problem,"Disk")
            self.assertEqual(a.severity,[2])
            self.assertEqual(a.status,["acknowledged"])
            self.assertEqual(a.event_id,["13"])
            self.assertEqual(a.older_than,86400)
            self.assertEqual(a.date_from.isoformat(),"2026-11-10")
            self.assertEqual(a.date_to.isoformat(),"2026-11-20")
            self.assertTrue(a.yes)
            self.assertFalse(a.regex or a.relaxed_ca or a.dry_run or a.json)
            self.assertEqual(a.message,"Other")
            self.assertEqual(a.duration,0)

    def test_operation_flags_and_explicit_operation_precedence(self):
        for action in zpm.ACTIONS:
            env={"ZPM_"+action.upper().replace("-","_"):"1"}
            if action!="list":
                env.update(ZPM_DRY_RUN="1", ZPM_ALL="1")
            if action in zpm.DURATION_ACTIONS:
                env["ZPM_DURATION"]="1h"
            with self.subTest(action=action), patch.dict(os.environ,env,clear=True):
                self.assertEqual(zpm.parse([]).action,action)
        with patch.dict(os.environ,{"ZPM_ACTION":"suppress","ZPM_CLOSE":"1","ZPM_YES":"1","ZPM_DURATION":"2h","ZPM_MESSAGE":"comment"},clear=True):
            a=zpm.parse(["--list"])
            self.assertEqual(a.action,"list")
            self.assertFalse(a.yes)
            self.assertIsNone(a.duration)
            self.assertIsNone(a.message)
            code,r,f=run(["--list"])
            self.assertEqual(code,0)
            self.assertFalse(f.writes)

    def test_environment_yes_and_dry_run_cannot_override_cli(self):
        with patch.dict(os.environ,{"ZPM_ACTION":"close","ZPM_YES":"1","ZPM_HOST":"nas1","ZPM_MAX_ACTIONS":"10"},clear=True):
            code,r,f=run(["--dry-run"])
            self.assertTrue(r["dry_run"])
            self.assertEqual(code,0)
            self.assertFalse(f.writes)
            code,r,f=run(["--list"])
            self.assertEqual(code,0)
            self.assertFalse(f.writes)
        with patch.dict(os.environ,{"ZPM_DRY_RUN":"1","ZPM_EVENT_ID":"11"},clear=True):
            code,r,f=run(["--close","--yes"])
            self.assertEqual(code,0)
            self.assertEqual(f.writes,[{"eventids":["11"],"action":1}])

    def test_explicit_all_and_filter_scope(self):
        with patch.dict(os.environ,{"ZPM_HOST":"nas1","ZPM_SEVERITY":"high","ZPM_REGEX":"1",
                                    "ZPM_PROBLEM":"Connection lost"},clear=True):
            a=zpm.parse(["--close","--all","--dry-run"])
            self.assertTrue(a.all)
            self.assertIsNone(a.host)
            self.assertIsNone(a.problem)
            self.assertIsNone(a.severity)
            self.assertFalse(a.regex)
        with patch.dict(os.environ,{"ZPM_ALL":"1","ZPM_SEVERITY":"high"},clear=True):
            a=zpm.parse(["--close","--host","nas1","--dry-run"])
            self.assertFalse(a.all)
            self.assertEqual(a.host,"nas1")
            self.assertEqual(a.severity,[4])

    def test_invalid_environment_values_are_identified_and_ignored_when_overridden(self):
        invalid=[
            ({"ZPM_OLDER_THAN":"not-a-duration"},"ZPM_OLDER_THAN"),
            ({"ZPM_SEVERITY":"high,not-a-severity"},"ZPM_SEVERITY"),
            ({"ZPM_FROM":"2026-02-29"},"ZPM_FROM"),
            ({"ZPM_EVENT_ID":"11,,12"},"ZPM_EVENT_ID"),
            ({"ZPM_JSON":"maybe"},"ZPM_JSON"),
            ({"ZPM_ACTION":"no-such-action"},"ZPM_ACTION"),
            ({"ZPM_CLOSE":"1","ZPM_LIST":"1"},"Conflicting environment actions"),
            ({"ZPM_EXACT":"1"},"ZPM_EXACT has been removed"),
            ({"ZPM_WILDCARD":"1"},"ZPM_WILDCARD has been removed"),
            ({"ZPM_STATUS":"disabled"},"Ambiguous status disabled"),
            ({"ZPM_ACTION":"close","ZPM_ALL":"1","ZPM_YES":"1","ZPM_DRY_RUN":"1"},"ZPM_YES and ZPM_DRY_RUN"),
        ]
        for env,expected in invalid:
            with self.subTest(env=env),patch.dict(os.environ,env,clear=True),contextlib.redirect_stderr(io.StringIO()) as err:
                f=FakeRpc()
                with self.assertRaises(SystemExit) as exc:
                    zpm.main([],rpc=f)
                self.assertEqual(exc.exception.code,2)
                self.assertIn(expected,err.getvalue())
                self.assertFalse(f.calls)
        with patch.dict(os.environ,{"ZPM_OLDER_THAN":"bad","ZPM_JSON":"bad","ZPM_ACTION":"bad"},clear=True):
            a=zpm.parse(["--list","--older-than","7d","--no-json"])
            self.assertEqual(a.older_than,604800)
            self.assertFalse(a.json)

    def test_matching_environment_and_cli_overrides(self):
        with patch.dict(os.environ,{"ZPM_REGEX":"1","ZPM_HOST":"nas","ZPM_PROBLEM":"Connection|Disk"},clear=True):
            a=zpm.parse([])
            self.assertTrue(a.regex)
            self.assertIsNotNone(a.host_pattern)
            self.assertIsNotNone(a.problem_pattern)
            a=zpm.parse(["--no-regex"])
            self.assertFalse(a.regex or a.partial)
            self.assertIsNotNone(a.host_pattern)
            a=zpm.parse(["--partial"])
            self.assertTrue(a.partial)
            self.assertFalse(a.regex)
            self.assertIsNone(a.host_pattern)
        with patch.dict(os.environ,{"ZPM_PARTIAL":"1","ZPM_HOST":"nas"},clear=True):
            a=zpm.parse([])
            self.assertTrue(a.partial)
            self.assertIsNone(a.host_pattern)
            a=zpm.parse(["--regex"])
            self.assertTrue(a.regex)
            self.assertFalse(a.partial)
            a=zpm.parse(["--no-partial"])
            self.assertFalse(a.partial or a.regex)
            self.assertIsNotNone(a.host_pattern)
            a=zpm.parse(["--list","--all"])
            self.assertFalse(a.partial or a.regex)
            self.assertIsNone(a.host)
        with patch.dict(os.environ,{"ZPM_PARTIAL":"1","ZPM_REGEX":"1"},clear=True):
            with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):
                zpm.parse([])
            self.assertIn("ZPM_REGEX and ZPM_PARTIAL",err.getvalue())
            self.assertTrue(zpm.parse(["--partial"]).partial)
            self.assertTrue(zpm.parse(["--regex"]).regex)
            self.assertFalse(zpm.parse(["--no-regex"]).partial)
        with patch.dict(os.environ,{"ZPM_REGEX":"1"},clear=True):
            code,r,f=run(["--list"])
            self.assertEqual(code,0)
            self.assertEqual(r["matched"],9)
            self.assertFalse(f.writes)
            code,r,f=run(["--close-disabled-hosts","--dry-run"])
            self.assertEqual(code,0)
            self.assertFalse(f.writes)
            a=zpm.parse(["--host","nas1","--no-regex"])
            self.assertFalse(a.regex)
            self.assertIsNotNone(a.host_pattern)
        for retired in ("ZPM_EXACT", "ZPM_WILDCARD"):
            with self.subTest(retired=retired), patch.dict(os.environ,{retired:"1","ZPM_PROBLEM":"Connection"},clear=True):
                f=FakeRpc()
                with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):
                    zpm.main(["--close","--yes"],rpc=f)
                self.assertIn(retired+" has been removed",err.getvalue())
                self.assertFalse(f.calls)
                self.assertTrue(zpm.parse(["--regex"]).regex)
                self.assertFalse(zpm.parse(["--no-regex"]).regex)
                self.assertFalse(zpm.parse(["--list","--all"]).regex)
        with patch.dict(os.environ,{"ZPM_EXACT":"0","ZPM_WILDCARD":"false"},clear=True):
            self.assertFalse(zpm.parse([]).regex)

    def test_connection_aliases_and_negated_booleans(self):
        with patch.dict(os.environ,{"ZABBIX_API_URL":"https://legacy.example/path",
                                    "ZABBIX_CA_FILE":"legacy.pem","ZABBIX_API_TOKEN_FILE":"legacy-token.txt",
                                    "ZPM_RELAXED_CA":"1","ZPM_JSON":"1","ZPM_ALL":"1"},clear=True):
            a=zpm.parse(["--no-relaxed-ca","--no-json","--no-all"])
            self.assertEqual(a.url,"https://legacy.example/path")
            self.assertEqual(a.ca,"legacy.pem")
            self.assertEqual(a.token_file,"legacy-token.txt")
            self.assertFalse(a.relaxed_ca or a.json or a.all)
        with patch.dict(os.environ,{"ZPM_ACTION":"close","ZPM_ALL":"1","ZPM_YES":"1"},clear=True),contextlib.redirect_stderr(io.StringIO()) as err:
            with self.assertRaises(SystemExit):
                zpm.parse(["--no-yes"])
            self.assertIn("requires --yes or --dry-run",err.getvalue())


# CLI tests check selected IDs and every mutating API request, not simply
# whether the final report looks plausible. Revalidation tests modify the
# fake response after planning to ensure stale eligibility is never reused.
class CliTests(IsolatedTest):
    def test_completion_derives_switches_and_known_values_without_api_access(self):
        opts = zpm.completion_candidates([], "")
        expected = {option for action in zpm.parser()._actions
                    if action.help != zpm.argparse.SUPPRESS for option in action.option_strings}
        self.assertEqual(set(opts), expected)
        self.assertEqual(zpm.completion_candidates([], "--cl"),
                         ["--close","--close-disabled-hosts","--close-disabled-items","--close-disabled-triggers"])
        self.assertEqual(zpm.completion_candidates([], "--no-re"), ["--no-regex","--no-relaxed-ca","--no-reverse"])
        self.assertEqual(zpm.completion_candidates(["--status"],"DIS"),
                         ["disabled-trigger","disabled-host","disabled-item"])
        self.assertEqual(zpm.completion_candidates(["--status"],"active,dis"),
                         ["active,disabled-trigger","active,disabled-host","active,disabled-item"])
        self.assertEqual(zpm.completion_candidates(["--status","active"],"dis"),
                         ["disabled-trigger","disabled-host","disabled-item"])
        self.assertEqual(zpm.completion_candidates([],"--status=dis"),
                         ["--status=disabled-trigger","--status=disabled-host","--status=disabled-item"])
        self.assertEqual(zpm.completion_candidates(["--status","="],"dis"),
                         ["disabled-trigger","disabled-host","disabled-item"])
        self.assertEqual(zpm.completion_candidates(["--severity"],"hig"),["High"])
        self.assertEqual(zpm.completion_candidates(["--severity"],"4,dis"),["4,Disaster"])
        self.assertEqual(zpm.completion_candidates(["--severity"],'"Not c'),["Not classified"])
        self.assertEqual(zpm.completion_candidates(["--severity"],"4"),["4"])
        self.assertEqual(zpm.completion_candidates(["--duration"],"per"),["permanent"])
        self.assertEqual(zpm.completion_candidates(["--duration"],"0"),["0"])
        self.assertEqual(zpm.completion_candidates(["--problem","disk"],"--cl"),
                         zpm.completion_candidates([], "--cl"))
        self.assertEqual(zpm.completion_candidates(["--host"],"nas"),[])
        self.assertEqual(zpm.completion_candidates(["--severity"],"INVALID"),[])
        self.assertEqual(zpm.completion_candidates(["--problem","disk"],""),opts)
        # Completion must not depend on configured credentials, defaults or
        # even a valid operation; never execute the user's unfinished line.
        with patch.dict(os.environ, {"ZPM_ACTION":"invalid","ZPM_YES":"yes","ZPM_REGEX":"invalid",
                                    "ZPM_STATUS":"invalid","ZPM_URL":"invalid"}), \
             patch.object(zpm,"config",side_effect=AssertionError("completion accessed config")), \
             contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            f = FakeRpc()
            self.assertEqual(zpm.main(["--_complete","word=dis","--close","--status"],rpc=f),0)
            self.assertEqual(out.getvalue().splitlines(),["disabled-trigger","disabled-host","disabled-item"])
            self.assertEqual(err.getvalue(),"")
            self.assertFalse(f.calls)
            self.assertFalse(f.writes)

    def test_explicit_wildcards_work_even_when_partial_is_default(self):
        # The user's normal environment uses partial matching and an
        # active,resolved listing preference. High* must still match High.
        with patch.dict(os.environ, {"ZPM_PARTIAL":"1","ZPM_STATUS":"active,resolved"}):
            code, report, f = run(["--severity","High*"])
            self.assertEqual(code,0)
            self.assertEqual({row["event_id"] for row in report["problems"]},{"11","12","18"})
            self.assertEqual(zpm.parse(["--severity","High*"]).severity,[4])
            self.assertEqual(zpm.parse(["--severity","h?gh"]).severity,[4])
            self.assertEqual(zpm.parse(["--status","disab*"]).status,
                             ["disabled-trigger","disabled-host","disabled-item"])
            self.assertEqual(zpm.parse(["--severity","h*,warn"]).severity,[4,2])
            self.assertEqual(zpm.parse(["--severity","High*","--no-partial"]).severity,[4])
            self.assertEqual(zpm.parse(["--severity","^high$","--regex"]).severity,[4])
        with patch.dict(os.environ, {"ZPM_PARTIAL":"1","ZPM_STATUS":"disab*","ZPM_SEVERITY":"High*"}):
            a=zpm.parse([])
            self.assertEqual(a.status,["disabled-trigger","disabled-host","disabled-item"])
            self.assertEqual(a.severity,[4])
        self.assertEqual(zpm.parse(["--partial","--severity","High*"]).severity,[4])

    def test_partial_plain_text_and_explicit_wildcards_can_mix_per_filter(self):
        f=FakeRpc()
        f.events["11"]["hosts"][0].update(host="prefixnas1",name="PREFIXNAS1")
        f.problems["11"]["name"]="Remote connection lost"
        tests=[
            (["--host","nas1"],{"11","12"}),
            (["--host","nas1*"],{"12"}),
            (["--host","*nas1"],{"11"}),
            (["--host","nas1?"],{"12"}),
            (["--problem","connection"],{"11","12"}),
            (["--problem","Connection*"],{"12"}),
            (["--problem","*connection*"],{"11","12"}),
            (["--host","nas1*","--problem","lost"],{"12"}),
            (["--host","nas1","--problem","Connection*"],{"12"}),
        ]
        for args,expected in tests:
            with self.subTest(args=args):
                code,report,_=run(["--partial","--event-id","11,12",*args],f)
                self.assertEqual(code,0)
                self.assertEqual({row["event_id"] for row in report["problems"]},expected)
                self.assertFalse(f.writes)
        # Literal wildcard characters now require an escaped regex.
        f.problems["11"]["name"]="Literal * character"
        code,report,_=run(["--regex","--problem",r"\*","--event-id","11,12"],f)
        self.assertEqual({row["event_id"] for row in report["problems"]},{"11"})

    def test_partial_wildcard_expansion_preserves_write_safety(self):
        code,report,f=run(["--partial","--severity","High*","--status","act*","--close","--dry-run"])
        self.assertEqual(code,0)
        self.assertEqual({row["event_id"] for row in report["problems"]},{"11","12","18"})
        self.assertFalse(f.writes)
        with contextlib.redirect_stderr(io.StringIO()) as err:
            f=FakeRpc()
            with self.assertRaises(SystemExit):
                zpm.main(["--partial","--status","*","--close","--yes"],rpc=f)
            self.assertIn("recovered problems are read-only",err.getvalue())
            self.assertFalse(f.calls)

    def test_inherited_recovered_statuses_are_excluded_from_writes_only(self):
        for defaults, mode in [("active,resolved,closed", {}),
                               ("act*,resolv*,clo*", {}),
                               ("act|resolv|clos", {"ZPM_REGEX":"1"}),
                               ("act,resolv,clos", {"ZPM_PARTIAL":"1"})]:
            with self.subTest(defaults=defaults), patch.dict(os.environ, {"ZPM_STATUS":defaults, **mode}):
                self.assertEqual(zpm.parse([]).status, ["active","resolved","closed"])
                a = zpm.parse(["--close","--problem","Connection lost","--dry-run"])
                self.assertEqual(a.status, ["active"])
                self.assertEqual(a.ignored_recovered_statuses, ["resolved","closed"])
                code, report, f = run(["--close","--problem","Connection lost","--dry-run"])
                self.assertEqual(code, 0)
                self.assertEqual({row["event_id"] for row in report["problems"]}, {"11","12"})
                self.assertFalse(f.writes)
                self.assertFalse(any(params.get("recent") for method, params in f.calls if method == "problem.get"))
                self.assertNotIn("closed_history", report)
                self.assertNotIn("recent_resolved", report)
                self.assertEqual(zpm.parse(["--close","--status","acknowledged","--dry-run"]).status, ["acknowledged"])
                self.assertIsNone(zpm.parse(["--close","--all","--dry-run"]).status)

    def test_recovered_only_inherited_or_explicit_write_scope_is_rejected(self):
        for source, argv in [
            ("resolved,closed", ["--close","--yes"]),
            ("resolv*", ["--close","--problem","Connection lost","--yes"]),
            ("active,resolved", ["--close","--status","active,resolved","--yes"]),
            ("active,resolved", ["--close","--status","*","--yes"]),
        ]:
            with self.subTest(source=source, argv=argv), patch.dict(os.environ, {"ZPM_STATUS":source}), \
                 contextlib.redirect_stderr(io.StringIO()) as err:
                f = FakeRpc()
                with self.assertRaises(SystemExit) as exc:
                    zpm.main(argv, rpc=f)
                self.assertEqual(exc.exception.code, 2)
                self.assertIn("read-only", err.getvalue())
                self.assertFalse(f.calls)
                self.assertFalse(f.writes)

    def test_interactive_close_previews_fixed_plan_and_confirms(self):
        f = FakeRpc()
        with patch.dict(os.environ, {"ZPM_STATUS":"active,resolved","ZPM_PARTIAL":"1"}), \
             patch.object(zpm, "interactive_terminal", return_value=True), \
             contextlib.redirect_stdout(io.StringIO()) as out:
            def answer(prompt):
                self.assertIn("2 eligible problems", prompt)
                self.assertIn("| PREVIEW", out.getvalue())
                self.assertIn("Excluded read-only statuses inherited from ZPM_STATUS: resolved.", out.getvalue())
                self.assertIn("planned", out.getvalue())
                self.assertFalse(f.writes)
                # This event appears while the user is reading the preview.
                # The confirmed batch must never add it to the fixed plan.
                f.problems["18"]["name"] = "Connection lost"
                return "y"
            with patch("builtins.input", side_effect=answer) as requested:
                code = zpm.main(["--problem","connection","--close"], rpc=f)
            requested.assert_called_once()
            self.assertEqual(code, 0)
            self.assertEqual({w["eventids"][0] for w in f.writes}, {"11","12"})
            self.assertIn("confirmed: 2", out.getvalue())

    def test_interactive_confirmation_cancellation_and_noninteractive_modes(self):
        for response, expected in [("", zpm.SKIPPED), ("no", zpm.SKIPPED),
                                   ("unexpected", zpm.SKIPPED), (EOFError(), zpm.SKIPPED),
                                   (KeyboardInterrupt(), zpm.INTERRUPTED)]:
            with self.subTest(response=response), patch.object(zpm,"interactive_terminal",return_value=True), \
                 contextlib.redirect_stdout(io.StringIO()) as out:
                f = FakeRpc()
                kwargs = {"side_effect":response} if isinstance(response, BaseException) else {"return_value":response}
                with patch("builtins.input", **kwargs) as requested:
                    self.assertEqual(zpm.main(["--close","--event-id","11"],rpc=f),expected)
                requested.assert_called_once()
                self.assertIn("Cancelled; no problems were changed.",out.getvalue())
                self.assertFalse(f.writes)
        for args in (["--close","--event-id","11","--json"],
                     ["--close","--event-id","11","--raw"]):
            with self.subTest(args=args), patch.object(zpm,"interactive_terminal",return_value=True), \
                 contextlib.redirect_stderr(io.StringIO()), patch("builtins.input") as requested:
                f = FakeRpc()
                with self.assertRaises(SystemExit):
                    zpm.main(args,rpc=f)
                requested.assert_not_called()
                self.assertFalse(f.calls)
        with patch.object(zpm,"interactive_terminal",return_value=True), \
             contextlib.redirect_stdout(io.StringIO()), patch("builtins.input") as requested:
            f = FakeRpc()
            self.assertEqual(zpm.main(["--close","--event-id","11","--dry-run"],rpc=f),0)
            self.assertFalse(f.writes)
            self.assertEqual(zpm.main(["--close","--event-id","11","--yes"],rpc=f),0)
            requested.assert_not_called()
            self.assertEqual(len(f.writes),1)

    def test_interactive_write_checks_limits_scope_and_revalidates_after_confirmation(self):
        with patch.object(zpm,"interactive_terminal",return_value=True), \
             contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            with patch("builtins.input") as requested:
                f = FakeRpc()
                self.assertEqual(zpm.main(["--close","--event-id","11,12","--max-actions","1"],rpc=f),zpm.LIMIT_EXCEEDED)
                self.assertFalse(f.writes)
                self.assertEqual(zpm.main(["--close","--event-id","13"],rpc=f),zpm.SKIPPED)
                with self.assertRaises(SystemExit):
                    zpm.main(["--close"],rpc=f)
                requested.assert_not_called()
            f = FakeRpc()
            def answer(_):
                self.assertFalse(f.writes)
                f.problems["11"]["name"] = "Unrelated issue"
                return "yes"
            with patch("builtins.input",side_effect=answer):
                self.assertEqual(zpm.main(["--close","--problem","Connection lost","--event-id","11"],rpc=f),zpm.SKIPPED)
            self.assertFalse(f.writes)

    def test_regex_searches_anywhere_in_all_four_text_filters(self):
        f = FakeRpc()
        # Reproduce a real disabled-warning disk-space listing, including a
        # description where "disk" is not the first word.
        f.problems["14"].update(name="Disk Space is LOW on /volume1", severity="2")
        f.problems["15"].update(name="Remote disk capacity warning", severity="2")
        f.problems["16"].update(name="Disk Space is LOW on monitored host")
        for pattern in ("disk", "DISK"):
            code, report, f = run(["--status", "disab.*", "--severity", "w.*",
                                   "--problem", pattern, "--regex"], f)
            self.assertEqual(code, 0)
            self.assertEqual({row["event_id"] for row in report["problems"]}, {"14","15"})
            self.assertFalse(f.writes)
        code, report, f = run(["--status", "abled", "--severity", "arn",
                               "--problem", "disk", "--host", "as1", "--regex"], f)
        self.assertEqual(code, 0)
        self.assertEqual({row["event_id"] for row in report["problems"]}, {"14","15"})
        code, report, f = run(["--status", "disab", "--severity", "warn",
                               "--problem", "^disk", "--regex"], f)
        self.assertEqual(code, 0)
        self.assertEqual({row["event_id"] for row in report["problems"]}, {"14"})
        code, report, f = run(["--status", "disab*", "--severity", "warning", "--problem", "disk"], f)
        self.assertEqual(code, 0)
        self.assertEqual(report["matched"], 0)
        code, report, f = run(["--status", "disab*", "--severity", "warning", "--problem", "*disk*"], f)
        self.assertEqual(code, 0)
        self.assertEqual({row["event_id"] for row in report["problems"]}, {"14","15"})

    def test_regex_search_expansion_and_exact_anchors_respect_environment_and_write_safety(self):
        with patch.dict(os.environ, {"ZPM_REGEX":"1","ZPM_STATUS":"disab","ZPM_SEVERITY":"arn"}):
            a = zpm.parse([])
            self.assertEqual(a.status, ["disabled-trigger","disabled-host","disabled-item"])
            self.assertEqual(a.severity, [2])
            a = zpm.parse(["--status", "^disabled-host$", "--severity", "^Warning$"])
            self.assertEqual(a.status, ["disabled-host"])
            self.assertEqual(a.severity, [2])
        # A partial regex can now include recovered categories. The safety
        # guard must inspect the expanded names rather than the input text.
        for search in ("solv", "lose"):
            with self.subTest(search=search), contextlib.redirect_stderr(io.StringIO()) as err:
                f = FakeRpc()
                with self.assertRaises(SystemExit) as exc:
                    zpm.main(["--close", "--status", search, "--regex", "--yes"], rpc=f)
                self.assertEqual(exc.exception.code, 2)
                self.assertIn("recovered problems are read-only", err.getvalue())
                self.assertFalse(f.calls)
        code, report, f = run(["--close", "--host", "nas1", "--problem", "lost",
                               "--regex", "--dry-run"])
        self.assertEqual(code, 0)
        self.assertEqual({row["event_id"] for row in report["problems"]}, {"11","12"})
        self.assertFalse(f.writes)
        code, report, f = run(["--close", "--host", "^nas1$", "--problem", "lost",
                               "--regex", "--dry-run"])
        self.assertEqual(code, 0)
        self.assertEqual({row["event_id"] for row in report["problems"]}, {"11"})
        self.assertFalse(f.writes)

    def test_severity_matching_modes_expand_to_numeric_values_and_filter_rows(self):
        cases = [
            (["--severity", "h*,dis*"], [4, 5], {"11","12","13","18","19"}),
            (["--severity", "W?RNING"], [2], {"16","17"}),
            (["--severity", "warn", "--partial"], [2], {"16","17"}),
            (["--severity", "warning|average", "--regex"], [2, 3], {"14","15","16","17"}),
            (["--severity", "H.{3,4},av.*", "--regex"], [4, 3], {"11","12","13","14","15","18","19"}),
            (["--severity", "2,h*", "--severity", "high"], [2, 4], {"11","12","13","16","17","18","19"}),
            (["--severity", "not*"], [0], set()),
            (["--severity", "not_*"], [0], set()),
            (["--severity", "not classified"], [0], set()),
            (["--severity", "not_classified", "--regex"], [0], set()),
            (["--severity", "not-classified", "--regex"], [0], set()),
            (["--severity", "not classified", "--partial"], [0], set()),
            (["--severity", "not[ ]classified", "--regex"], [0], set()),
        ]
        for args, expected_severities, expected_ids in cases:
            with self.subTest(args=args):
                self.assertEqual(zpm.parse(args).severity, expected_severities)
                code, report, f = run(args)
                self.assertEqual(code, 0)
                self.assertEqual({row["event_id"] for row in report["problems"]}, expected_ids)
                self.assertFalse(f.writes)
        for mode in ([], ["--partial"], ["--regex"]):
            with self.subTest(mode=mode):
                self.assertEqual(zpm.parse(["--severity", "0,1,2,3,4,5", *mode]).severity, list(range(6)))
        self.assertEqual(zpm.parse(["--severity", "*"]).severity, list(range(6)))

    def test_severity_patterns_environment_and_shared_matching_mode(self):
        with patch.dict(os.environ, {"ZPM_SEVERITY":"h*,warn*", "ZPM_STATUS":"disab*"}):
            a = zpm.parse([])
            self.assertEqual(a.severity, [4, 2])
            self.assertEqual(a.status, ["disabled-trigger","disabled-host","disabled-item"])
            self.assertEqual(zpm.parse(["--severity", "5"]).severity, [5])
            self.assertIsNone(zpm.parse(["--all"]).severity)
        with patch.dict(os.environ, {"ZPM_SEVERITY":"high|disaster", "ZPM_REGEX":"1"}):
            self.assertEqual(zpm.parse([]).severity, [4, 5])
            self.assertEqual(zpm.parse(["--severity", "warn*", "--no-regex"]).severity, [2])
        with patch.dict(os.environ, {"ZPM_SEVERITY":"warn", "ZPM_PARTIAL":"1"}):
            self.assertEqual(zpm.parse([]).severity, [2])
        f = FakeRpc()
        code, report, f = run(["--status", "supp.*|act.*", "--severity", "warn.*", "--regex"], f)
        self.assertEqual(code, 0)
        self.assertEqual({row["event_id"] for row in report["problems"]}, {"16","17"})

    def test_invalid_severity_patterns_and_event_id_patterns_fail_before_api(self):
        cases = [
            (["--severity", "war"], "matches no recognised severity"),
            (["--severity", "high,typo*"], "matches no recognised severity"),
            (["--severity", "high,,warning"], "Empty comma-separated"),
            (["--severity", "hi(", "--regex"], "Invalid severity pattern"),
            (["--severity", "6"], "matches no recognised severity"),
            (["--severity", "warn?", "--partial"], "matches no recognised severity"),
            (["--severity", "[45]", "--regex"], "matches no recognised severity"),
            (["--event-id", "11*"], "Expected a positive Zabbix event ID"),
        ]
        for args, expected in cases:
            with self.subTest(args=args), contextlib.redirect_stderr(io.StringIO()) as err:
                f = FakeRpc()
                with self.assertRaises(SystemExit) as exc:
                    zpm.main(["--close", "--yes", *args], rpc=f)
                self.assertEqual(exc.exception.code, 2)
                self.assertIn(expected, err.getvalue())
                self.assertFalse(f.calls)
        with patch.dict(os.environ, {"ZPM_SEVERITY":"typo*"}), contextlib.redirect_stderr(io.StringIO()) as err:
            with self.assertRaises(SystemExit):
                zpm.parse([])
            self.assertIn("ZPM_SEVERITY", err.getvalue())
            self.assertEqual(zpm.parse(["--severity", "h*"]).severity, [4])

    def test_severity_patterns_preserve_dry_run_scope_and_eligibility(self):
        code, report, f = run(["--close", "--severity", "h*", "--dry-run"])
        self.assertEqual(code, 0)
        self.assertEqual({row["event_id"] for row in report["problems"]}, {"11","12","13","18","19"})
        self.assertEqual(report["eligible"], 3)
        self.assertFalse(f.writes)

    def test_disabled_status_patterns_expand_and_select_only_disabled_categories(self):
        disabled = ["disabled-trigger", "disabled-host", "disabled-item"]
        cases = [
            ["--status", "disab*"],
            ["--status", "DISABLED-?*"],
            ["--status", "disabled", "--partial"],
            ["--status", "disabled-.*", "--regex"],
            ["--status", "disabled-(host|item|trigger)", "--regex"],
            ["--status", "disabled-.{4,7}", "--regex"],
            ["--status", "disab*,disabled-host"],
            ["--status", "disab*", "--status", "disabled-item"],
        ]
        for args in cases:
            with self.subTest(args=args):
                self.assertEqual(zpm.parse(args).status, disabled)
                f = FakeRpc()
                self.set_host_disabled(f, "11")
                f.triggers["112"]["items"][0]["status"] = "1"
                code, report, f = run(args, f)
                self.assertEqual(code, 0)
                self.assertEqual({row["event_id"] for row in report["problems"]}, {"11", "12", "14", "15"})
                self.assertEqual({row["status"] for row in report["problems"]}, set(disabled))
                self.assertFalse(f.writes)
                self.assertNotIn("settings.get", [method for method, _ in f.calls])

    def test_status_patterns_mix_with_lists_and_matching_modes(self):
        self.assertEqual(zpm.parse(["--status", "disab*,active,suppressed"]).status,
                         ["disabled-trigger", "disabled-host", "disabled-item", "active", "suppressed"])
        self.assertEqual(zpm.parse(["--status", "disabled-.{4,7},active", "--regex"]).status,
                         ["disabled-trigger", "disabled-host", "disabled-item", "active"])
        self.assertEqual(zpm.parse(["--status", "[^,]+-host,active", "--regex"]).status,
                         ["disabled-host", "active"])
        self.assertEqual(zpm.parse(["--status", "[^^]+-host,active", "--regex"]).status,
                         ["disabled-host", "active"])
        self.assertEqual(zpm.parse(["--status", "active|suppressed", "--regex"]).status,
                         ["active", "suppressed"])
        with patch.dict(os.environ, {"ZPM_STATUS":"disabled-.{4,7},active", "ZPM_REGEX":"1"}):
            self.assertEqual(zpm.parse([]).status,
                             ["disabled-trigger", "disabled-host", "disabled-item", "active"])
            self.assertEqual(zpm.parse(["--status", "suppressed"]).status, ["suppressed"])
            self.assertIsNone(zpm.parse(["--all"]).status)
            self.assertEqual(zpm.parse(["--status", "disab*", "--no-regex"]).status,
                             ["disabled-trigger", "disabled-host", "disabled-item"])
        with patch.dict(os.environ, {"ZPM_STATUS":"disabled", "ZPM_PARTIAL":"1"}):
            self.assertEqual(zpm.parse([]).status, ["disabled-trigger", "disabled-host", "disabled-item"])
        with patch.dict(os.environ, {"ZPM_STATUS":"clo*", "ZPM_HISTORY_DAYS":"90"}):
            a = zpm.parse([])
            self.assertEqual(a.status, ["closed"])
            self.assertEqual(a.history_days, 90)
        self.assertEqual(zpm.parse(["--status", "*"]).status, list(zpm.STATUSES))

    def test_status_any_alias_selection_and_completion(self):
        for mode in ([], ["--partial"], ["--regex"]):
            for value in ("any", "ANY", "active,any"):
                with self.subTest(mode=mode, value=value):
                    self.assertEqual(set(zpm.parse(["--status", value, *mode]).status),
                                     set(zpm.STATUSES))
        self.assertEqual(zpm.parse(["--status", "any", "--history-days", "90"]).history_days, 90)
        with patch.dict(os.environ, {"ZPM_STATUS": "any", "ZPM_HOST": "nas1", "ZPM_HISTORY_DAYS": "45"}):
            a = zpm.parse([])
            self.assertEqual(a.status, list(zpm.STATUSES))
            self.assertEqual(a.host, "nas1")
            self.assertEqual(a.history_days, 45)
            self.assertEqual(zpm.parse(["--status", "active"]).status, ["active"])
        self.assertEqual(zpm.completion_candidates(["--status"], "an"), ["any"])
        self.assertEqual(zpm.completion_candidates([], "--status=an"), ["--status=any"])
        for flag in ("--help", "--help-all", "--help-examples"):
            with contextlib.redirect_stdout(io.StringIO()) as out, self.assertRaises(SystemExit) as exc:
                zpm.parse([flag])
            self.assertEqual(exc.exception.code, 0)
            self.assertIn("any", out.getvalue())
        # The real snapshot path still returns canonical statuses, retains
        # filters and uses both history sources, even with the alias.
        f = zpm.DemoRpc()
        code, report, _ = run(["--status", "any"], f)
        self.assertEqual(code, zpm.OK)
        self.assertEqual({row["status"] for row in report["problems"]}, set(zpm.STATUSES))
        self.assertTrue(report["recent_resolved"])
        self.assertEqual(report["closed_history"]["days"], zpm.DEFAULT_HISTORY_DAYS)
        code, report, _ = run(["--status", "any", "--host", "demo-dns*"], f)
        self.assertEqual(code, zpm.OK)
        self.assertEqual(report["matched"], 2)
        self.assertEqual({row["status"] for row in report["problems"]}, {"suppressed"})
        self.assertEqual(zpm.display_scope(zpm.parse(["--status", "any"]))[0],
                         "Showing: All problem statuses")
        for value in ("any,typo", "any,"):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                zpm.parse(["--status", value])

    def test_status_any_does_not_authorize_unfiltered_write(self):
        with patch.dict(os.environ, {"ZPM_STATUS": "any"}):
            a = zpm.parse(["--close", "--problem", "Connection lost", "--dry-run"])
            self.assertEqual(set(a.status), set(zpm.STATUSES) - zpm.RECOVERED_STATUSES)
            self.assertEqual(set(a.ignored_recovered_statuses), zpm.RECOVERED_STATUSES)
            self.assertIsNone(zpm.parse(["--close", "--all", "--dry-run"]).status)
            with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):
                zpm.parse(["--close", "--yes"])
            self.assertIn("requires --all", err.getvalue())
        # Equivalent broad expressions retain the same safety guard.
        with patch.dict(os.environ, {"ZPM_STATUS": "*"}):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                zpm.parse(["--close", "--yes"])
        f = FakeRpc()
        with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):
            zpm.main(["--status", "any", "--close", "--yes"], rpc=f)
        self.assertIn("recovered problems are read-only", err.getvalue())
        self.assertFalse(f.calls)

    def test_all_severities_do_not_authorize_unfiltered_write(self):
        # Expanded numeric, named, wildcard and regex lists are equivalent.
        for action in ("--close","--disable-trigger","--enable-trigger"):
            for pattern in (["--severity","0,1,2,3,4,5"],
                            ["--severity",",".join(zpm.SEVERITIES)],
                            ["--severity","*"],["--severity",".*","--regex"]):
                with self.subTest(action=action,pattern=pattern):
                    f=FakeRpc()
                    with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):
                        zpm.main([action,"--yes",*pattern],rpc=f)
                    self.assertIn("--all",err.getvalue())
                    self.assertFalse(f.calls)
                    self.assertEqual(zpm.parse([action,"--dry-run","--host","nas1",*pattern]).severity,list(range(6)))
        with patch.dict(os.environ,{"ZPM_SEVERITY":"*"}):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                zpm.parse(["--close","--yes"])
            self.assertTrue(zpm.parse(["--close","--all","--dry-run"]).all)
            self.assertEqual(zpm.parse(["--close","--status","active","--dry-run"]).severity,list(range(6)))
            self.assertEqual(zpm.parse(["--list"]).severity,list(range(6)))

    def test_status_pattern_errors_and_recovered_write_checks_precede_api(self):
        cases = [
            (["--status", "no-such*"], "matches no recognised status"),
            (["--status", "disab*,typo"], "matches no recognised status"),
            (["--status", "disabled-(" ,"--regex"], "Invalid status pattern"),
            (["--status", "disab?","--partial"], "matches no recognised status"),
            (["--status", "disab.*,", "--regex"], "Empty comma-separated"),
            (["--status", "active,,suppressed"], "Empty comma-separated"),
            (["--status", "*"], "recovered problems are read-only"),
            (["--status", "resolv*"], "recovered problems are read-only"),
            (["--status", "clo*"], "recovered problems are read-only"),
        ]
        for args, expected in cases:
            with self.subTest(args=args), contextlib.redirect_stderr(io.StringIO()) as err:
                f = FakeRpc()
                with self.assertRaises(SystemExit) as exc:
                    zpm.main(["--close", "--yes", *args], rpc=f)
                self.assertEqual(exc.exception.code, 2)
                self.assertIn(expected, err.getvalue())
                self.assertFalse(f.calls)
        with patch.dict(os.environ, {"ZPM_STATUS":"typo*"}), contextlib.redirect_stderr(io.StringIO()) as err:
            with self.assertRaises(SystemExit):
                zpm.parse([])
            self.assertIn("ZPM_STATUS", err.getvalue())
            self.assertEqual(zpm.parse(["--status", "active"]).status, ["active"])

    def test_status_expansion_does_not_bypass_category_specific_write_rules(self):
        f = FakeRpc()
        self.set_host_disabled(f, "11")
        f.triggers["112"]["items"][0]["status"] = "1"
        code, report, f = run(["--close-disabled-hosts", "--status", "disab*", "--dry-run"], f)
        self.assertEqual(code, 0)
        self.assertEqual({row["event_id"] for row in report["problems"]}, {"11"})
        self.assertEqual(report["eligible"], 1)
        self.assertFalse(f.writes)
        code, report, f = run(["--close", "--status", "disab*", "--dry-run"], f)
        self.assertEqual(code, 0)
        self.assertEqual(report["eligible"], 0)
        self.assertFalse(f.writes)

    def test_entrypoint_accepts_streams_with_or_without_callable_reconfigure(self):
        # Text streams need not expose TextIOWrapper.reconfigure. Exercise
        # the actual executable entry point, including noncallable attributes,
        # without connecting to Zabbix.
        class NoReconfigure(io.StringIO):
            reconfigure = None

        class Reconfigurable(io.StringIO):
            def __init__(self):
                super().__init__()
                self.calls = []

            def reconfigure(self, **kwargs):
                self.calls.append(kwargs)

        script = str(Path(zpm.__file__).resolve())
        for stream_type in (io.StringIO, NoReconfigure, Reconfigurable):
            with self.subTest(stream_type=stream_type.__name__):
                out, err = stream_type(), stream_type()
                with patch.object(sys, "argv", [script, "--version"]), \
                     contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    with self.assertRaises(SystemExit) as exc:
                        runpy.run_path(script, run_name="__main__")
                self.assertEqual(exc.exception.code, 0)
                self.assertIn(f"v{zpm.VERSION}", out.getvalue())
                self.assertEqual(err.getvalue(), "")
                if stream_type is Reconfigurable:
                    for stream in (out, err):
                        self.assertEqual(stream.calls, [{"encoding": "utf-8", "errors": "replace"}])

    def test_list_filters_accept_commas_separate_tokens_and_repeated_switches(self):
        cases=[
            (["--status","active,suppressed"],["11","12","16","17","18"]),
            (["--status","active","suppressed"],["11","12","16","17","18"]),
            (["--status","active","--status","suppressed"],["11","12","16","17","18"]),
            (["--status=Active, Suppressed"],["11","12","16","17","18"]),
            (["--severity","high,warning"],["11","12","13","16","17","18","19"]),
            (["--severity","high","warning"],["11","12","13","16","17","18","19"]),
            (["--event-id","011,12"],["11","12"]),
            (["--event-id","11","12"],["11","12"]),
            (["--event-id","11,12","--event-id","13"],["11","12","13"]),
            (["--status","active,suppressed","--severity","warning","high",
              "--event-id","11,16","18"],["11","16","18"]),
        ]
        for args,expected in cases:
            with self.subTest(args=args):
                code,r,f=run(args)
                self.assertEqual(code,0)
                self.assertEqual({p["event_id"] for p in r["problems"]},set(expected))
                self.assertFalse(f.writes)

    def test_multi_value_cli_replaces_environment_defaults(self):
        with patch.dict(os.environ,{"ZPM_STATUS":"resolved","ZPM_SEVERITY":"disaster",
                                    "ZPM_EVENT_ID":"19"}):
            a=zpm.parse(["--status","active,suppressed","--severity","high,warning",
                         "--event-id","11","16"])
            self.assertEqual(a.status,["active","suppressed"])
            self.assertEqual(a.severity,[4,2])
            self.assertEqual(a.event_id,["11","16"])

    def test_bad_list_members_fail_before_api_or_write(self):
        for args in (["--status","active,supressed"],["--status","active,,suppressed"],
                     ["--status","active,","suppressed"],["--status",",active"],
                     ["--status","active","not-a-status"],["--severity","high,wrong"],
                     ["--severity","high,"],["--event-id","11,0"],
                     ["--event-id","11","oops"],["--event-id","11,,12"],
                     ["--status","active,resolved"],["--status","active,closed"]):
            with self.subTest(args=args), contextlib.redirect_stderr(io.StringIO()) as err:
                f=FakeRpc()
                with self.assertRaises(SystemExit) as exc:
                    zpm.main(["--close","--yes",*args],rpc=f)
                self.assertEqual(exc.exception.code,2)
                self.assertFalse(f.calls)
                self.assertFalse(f.writes)
                self.assertIn("error:",err.getvalue())

    def test_comma_event_ids_limit_write_preview_to_selected_events(self):
        code,r,f=run(["--close","--event-id","11,12","--dry-run"])
        self.assertEqual(code,0)
        self.assertEqual({p["event_id"] for p in r["problems"]},{"11","12"})
        self.assertFalse(f.writes)

    # The fixture contains nas1 and nas10. Whole-string versus substring
    # matching must be unambiguous in every mode; both text selectors use the
    # same rules, including when both are combined.
    def test_three_matching_modes_on_hosts_and_descriptions(self):
        ids=["--event-id","11","--event-id","12"]
        for args,expected in [
            (["--host","nas1"],{"11"}),
            (["--host","nas"],set()),
            (["--host","NAS1*"],{"11","12"}),
            (["--host","nas?"],{"11"}),
            (["--host","nas[12]"],set()),
            (["--host","nas1","--partial"],{"11","12"}),
            (["--host","nas*","--partial"],{"11","12"}),
            (["--host","nas1.*","--regex"],{"11","12"}),
            (["--host","nas1","--regex"],{"11","12"}),
            (["--host","nas*","--regex"],{"11","12"}),
            (["--host","nas[12]","--regex"],{"11","12"}),
            (["--host","^nas1$","--regex"],{"11"}),
            (["--host","^nas[12]$","--regex"],{"11"}),
            (["--problem","connection lost"],{"11","12"}),
            (["--problem","connection"],set()),
            (["--problem","*connection*"],{"11","12"}),
            (["--problem","Connection l?st"],{"11","12"}),
            (["--problem","connection","--partial"],{"11","12"}),
            (["--problem",r"connection\s+lost","--regex"],{"11","12"}),
            (["--problem","connection","--regex"],{"11","12"}),
            (["--problem","lost","--regex"],{"11","12"}),
            (["--problem","^connection$","--regex"],set()),
            (["--problem",".*lost","--regex"],{"11","12"}),
            (["--host","nas1","--problem","*lost"],{"11"}),
            (["--host","nas1","--problem","lost","--partial"],{"11","12"}),
        ]:
            with self.subTest(args=args):
                code,r,f=run(["--list",*ids,*args])
                self.assertEqual(code,0)
                self.assertEqual({p["event_id"] for p in r["problems"]},expected)
                self.assertFalse(f.writes)
        code,r,f=run(["--list","--regex","--host","nas[0-9]+","--problem",r"connection\s+lost|disk full"])
        self.assertEqual({p["event_id"] for p in r["problems"]},{"11","12","13"})

    # Dotted technical names and brackets in problem descriptions are common.
    # Outside explicit regex mode they must not acquire regex semantics.
    def test_wildcards_leave_regex_metacharacters_literal(self):
        f=FakeRpc()
        for eid,host,desc in (("11","nas1.example.test","Service [A] (1.2) is down *"),
                              ("12","nas1XhomeXlan","Service A 12 is down")):
            f.events[eid]["hosts"][0].update(host=host,name=host.upper())
            f.problems[eid]["name"]=desc
        ids=["--event-id","11","--event-id","12"]
        for args in (["--host","nas1.example.test"],
                     ["--problem","Service [A] (1.2)*"],
                     ["--problem","[A] (1.2)","--partial"],
                     ["--problem",r"\*","--regex"],
                     ["--host",r"nas1\.example\.test","--regex"]):
            with self.subTest(args=args):
                code,r,_=run(["--list",*ids,*args],f)
                self.assertEqual(code,0)
                self.assertEqual({p["event_id"] for p in r["problems"]},{"11"})
        self.assertFalse(f.writes)

    def test_matching_modes_conflict(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            zpm.parse(["--regex","--partial","--host","nas1"])

    def test_invalid_regular_expressions_before_api(self):
        for argv in [["--list","--regex","--host","["],["--list","--regex","--host","*"],["--close","--regex","--problem","(","--yes"]]:
            with self.subTest(argv=argv),contextlib.redirect_stderr(io.StringIO()) as err:
                f=FakeRpc()
                with self.assertRaises(SystemExit) as exc:
                    zpm.main(argv,rpc=f)
                self.assertEqual(exc.exception.code,2)
                self.assertIn("Invalid regular expression",err.getvalue())
                self.assertFalse(f.calls)
        with patch.dict(os.environ,{"ZPM_REGEX":"1","ZPM_HOST":"["}),contextlib.redirect_stderr(io.StringIO()) as err:
            with self.assertRaises(SystemExit):
                zpm.parse(["--list"])
            self.assertIn("ZPM_HOST",err.getvalue())

    # Exercise each matching mode on actual write candidates. Changing a host
    # just before revalidation must produce a skip with zero acknowledge calls.
    def test_matching_modes_write_revalidation(self):
        for args in (["--host","nas1*","--problem","Connection*"],
                     ["--host","nas1","--problem","connection","--partial"],
                     ["--host","nas1.*","--problem","connection.*","--regex"]):
            with self.subTest(args=args):
                f=FakeRpc()
                f.recheck=lambda s:s.events["11"]["hosts"][0].update(host="other",name="Other")
                code,r,f=run(["--close","--event-id","11",*args,"--yes"],f)
                self.assertEqual(code,zpm.SKIPPED)
                self.assertEqual(r["counts"]["skipped"],1)
                self.assertFalse(f.writes)

    def test_read_only_exact_host_and_status_filters(self):
        code, r, f = run(["--list", "--host", "nas1", "--severity", "high", "--older-than", "7d"])
        self.assertEqual(code, 0)
        self.assertEqual({p["event_id"] for p in r["problems"]}, {"11", "13"})
        self.assertFalse(f.writes)
        code, r, f = run(["--list", "--host", "^NAS.*$", "--regex", "--status", "active"])
        self.assertEqual({p["event_id"] for p in r["problems"]}, {"11", "12", "18"})
        self.assertFalse(f.writes)
        code, r, f = run(["--list", "--event-id", "19"])
        self.assertEqual(r["problems"][0]["status"], "unavailable")

    def test_list_accepts_dry_run_and_all(self):
        code, r, f = run(["--list", "--all", "--dry-run", "--relaxed-ca"])
        self.assertEqual(code, 0)
        self.assertEqual(r["action"], "list")
        self.assertEqual(r["matched"], 9)
        self.assertFalse(f.writes)
        self.assertFalse(any(m == "event.acknowledge" for m, _ in f.calls))

    def test_removed_options_and_ambiguous_status_fail_before_api(self):
        for argv in (["--exact"], ["--wildcard"], ["--no-exact"], ["--no-wildcard"],
                     ["--status","disabled"], ["--stat","active"], ["--clos","--all","--yes"]):
            with self.subTest(argv=argv), contextlib.redirect_stderr(io.StringIO()) as err:
                f=FakeRpc()
                with self.assertRaises(SystemExit) as exc:
                    zpm.main(list(argv),rpc=f)
                self.assertEqual(exc.exception.code,2)
                self.assertFalse(f.calls)
                if argv[0]=="--status":
                    self.assertIn("Ambiguous status disabled",err.getvalue())
        code,r,f=run(["--list","--regex"])
        self.assertEqual(code,0)
        self.assertEqual(r["matched"],9)
        self.assertFalse(f.writes)

    def test_help_has_examples(self):
        help_text = zpm.parser().format_help_all()
        self.assertIn("Examples:", help_text)
        example='zpm --problem "*DNSSEC*" --change-suppression-duration --duration 30d'
        self.assertIn(example + " --dry-run",help_text)
        self.assertIn(example + "\n",help_text)
        self.assertNotIn("--exact",help_text)
        self.assertNotIn("--wildcard",help_text)
        self.assertIn("--no-full-text",help_text)
        self.assertIn("Problem and trigger selection:",help_text)
        self.assertIn("--partial",help_text)
        self.assertIn("--regex",help_text)
        self.assertIn("--close-disabled-triggers --dry-run", help_text)
        self.assertIn("--list --host nas1", help_text)
        self.assertIn("--suppress --host nas1 --duration 2h", help_text)

    def test_short_help_aliases_and_full_help_no_api_or_environment(self):
        texts={}
        for flag in ("-h","--help","--help-all","--help-examples"):
            with self.subTest(flag=flag),patch.dict(os.environ,{"ZPM_ACTION":"invalid","ZPM_DURATION":"bad","ZPM_COLOUR_MAP":"bad"}), \
                 contextlib.redirect_stdout(io.StringIO()) as out,contextlib.redirect_stderr(io.StringIO()) as err:
                f=FakeRpc()
                with self.assertRaises(SystemExit) as exc:
                    zpm.main([flag],rpc=f)
                self.assertEqual(exc.exception.code,0)
                self.assertEqual(err.getvalue(),"")
                self.assertFalse(f.calls)
                texts[flag]=out.getvalue()
        short=texts["-h"];full=texts["--help-all"];examples=texts["--help-examples"]
        self.assertEqual(examples,zpm.parser().format_help_examples())
        self.assertIn(zpm.HELP_EXAMPLES.rstrip(),full)
        self.assertIn(zpm.HELP_EXAMPLES.rstrip(),examples)
        self.assertNotIn("Environment defaults:",examples)
        self.assertNotIn("Operations (choose one):",examples)
        self.assertIn("zpm --demo",examples)
        self.assertIn("zpm --suppress --host nas1 --duration 2h --dry-run",examples)
        self.assertIn("time-left[0..1h]=red:blink",examples)
        self.assertLess(len(examples),len(full))
        # Examples in the appearance section must remain safe even when
        # a user has inherited a live write action or production endpoint.
        appearance=examples.split("Output colours and appearance (safe demo):",1)[1]
        self.assertTrue(all(line.strip().startswith("zpm --demo ") for line in appearance.splitlines()
                            if line.strip().startswith("zpm ")))
        listing=examples.split("Listing and filtering:",1)[1].split("Closing and suppression:",1)[0]
        self.assertTrue(all(line.strip().startswith("zpm --list") for line in listing.splitlines()
                            if line.strip().startswith("zpm ")))
        # All help modes must explain the two prerequisites before users
        # reach the bulk of the commands. No secret values are printed.
        for view in (short,full,examples):
            for setting in ("ZPM_URL","ZPM_API_TOKEN","ZPM_TOKEN_FILE","--token-file","api_jsonrpc.php"):
                self.assertIn(setting,view)
        self.assertIn(zpm.LIVE_REQUIREMENTS,short)
        self.assertIn(zpm.LIVE_REQUIREMENTS,full)
        for name in ("ZPM_URL","ZPM_API_TOKEN","ZPM_TOKEN_FILE"):
            self.assertIn("environment variable "+name,short)
            self.assertIn("environment variable "+name,full)
        self.assertLess(short.index("Live mode requires both:"),short.index("Operations (choose one):"))
        self.assertIn("live mode requires both an API URL and access token",examples)
        self.assertLess(examples.index("Connecting to Zabbix"),examples.index("Listing and filtering:"))
        self.assertEqual(short,texts["--help"])
        self.assertEqual(short,zpm.parser().format_help())
        self.assertEqual(full,zpm.parser().format_help_all())
        self.assertNotRegex(full, r"\x1b\[[0-9;]*m")
        self.assertLessEqual(len(short.splitlines()),45)
        self.assertLess(len(short),len(full)//3)
        for flag in ("--list","--close","--suppress","--dry-run","--yes","--host","--problem","--status","--severity","--demo","--help-all","--help-examples"):
            self.assertIn(flag,short)
        for advanced in ("--colour-map","--no-relaxed-ca","--max-actions","--description-length","--no-pager","--close-disabled-triggers"):
            self.assertNotIn(advanced,short)
            self.assertIn(advanced,full)
        for flag in ("--list-disabled-triggers", "--disable-trigger", "--enable-trigger", "--enable-disabled-trigger", "--trigger-id"):
            self.assertIn(flag, short)
            self.assertIn(flag, full)
            self.assertIn(flag, examples)
        self.assertIn("Environment defaults:",full)
        self.assertIn("time-left[0..1h]=red:blink",full)
        self.assertEqual(zpm.completion_candidates([],"--help"),["--help","--help-all","--help-examples"])

    def test_help_paging_interactive_only(self):
        # Simulate a terminal and a redirected output stream without actually
        # altering a console. CLI help must not touch the live Zabbix API.
        class Terminal(io.StringIO):
            def isatty(self):
                return True
        import pydoc
        import shutil
        for flag in ("--help", "-h", "--help-all", "--help-examples"):
            with self.subTest(flag=flag), contextlib.redirect_stdout(Terminal()) as out, \
                 patch("sys.stdin", Terminal()), patch("zpm.interactive_help_pager") as pager, \
                 patch("shutil.get_terminal_size", return_value=os.terminal_size((80,24))):
                f=FakeRpc()
                with self.assertRaises(SystemExit) as exc:
                    zpm.main([flag],rpc=f)
                self.assertEqual(exc.exception.code,0)
                pager.assert_called_once()
                self.assertIn("Examples:",pager.call_args.args[0])
                self.assertIn("--history-days",pager.call_args.args[0])
                self.assertEqual(out.getvalue(),"")
                self.assertFalse(f.calls)
        with contextlib.redirect_stdout(io.StringIO()) as out, patch("sys.stdin",Terminal()), patch("zpm.interactive_help_pager") as pager:
            with self.assertRaises(SystemExit) as exc:
                zpm.main(["--help"],rpc=FakeRpc())
            self.assertEqual(exc.exception.code,0)
            pager.assert_not_called()
            self.assertIn("Examples:",out.getvalue())
            self.assertIn("zpm --help-examples",out.getvalue())
        with contextlib.redirect_stdout(Terminal()) as out, patch("sys.stdin",io.StringIO()), patch("zpm.interactive_help_pager") as pager:
            zpm.parser().print_help()
            pager.assert_not_called()
            self.assertIn("Examples:",out.getvalue())
        with contextlib.redirect_stdout(Terminal()) as out, patch("sys.stdin",Terminal()), patch("zpm.interactive_help_pager",side_effect=OSError("VT unavailable")) as pager, patch("pydoc.pager",side_effect=OSError("pager unavailable")) as fallback, patch("shutil.get_terminal_size",return_value=os.terminal_size((80,24))):
            zpm.parser().print_help()
            pager.assert_called_once()
            fallback.assert_called_once()
            self.assertIn("Examples:",out.getvalue())
        with contextlib.redirect_stdout(Terminal()) as out, patch("sys.stdin",Terminal()), patch("zpm.interactive_help_pager",side_effect=OSError("VT unavailable")), patch("pydoc.pager") as fallback, patch("shutil.get_terminal_size",return_value=os.terminal_size((80,24))):
            zpm.parser().print_help()
            fallback.assert_called_once()

    def test_pager_windows_and_posix_keys(self):
        for codes,action in [("\xe0H","up"),("\xe0P","down"),("\x00I","page_up"),("\xe0Q","page_down"),("\xe0G","home"),("\xe0O","end"),("Q","quit"),("q","quit"),(" ","page_down"),("b","page_up")]:
            with self.subTest(codes=codes):
                keys=iter(codes)
                self.assertEqual(zpm.windows_pager_key(lambda:next(keys)),action)
        for codes,action in [(b"\x1b[A","up"),(b"\x1b[B","down"),(b"\x1b[5~","page_up"),(b"\x1b[6~","page_down"),(b"\x1b[H","home"),(b"\x1b[F","end"),(b"\x1bOH","home"),(b"\x1b[4~","end"),(b"\x1b","quit"),(b"q","quit"),(b" ","page_down")]:
            with self.subTest(codes=codes):
                pending=list(codes)
                with patch("os.read",side_effect=lambda fd,count: bytes([pending.pop(0)]) if pending else b""), patch("select.select",side_effect=lambda *args: ([0],[],[]) if pending else ([],[],[])):
                    self.assertEqual(zpm.posix_pager_key(0),action)
        with patch("os.read",return_value=b""):
            self.assertEqual(zpm.posix_pager_key(0),"quit")

    def test_pager_navigation_bounds_and_screen_restoration(self):
        # Test logical moves with a fake terminal. Capture each frame and prove
        # backward scrolling actually repaints earlier content, not just the
        # key decoder. Verify alternate-screen cleanup on quit and Ctrl+C.
        self.assertEqual(zpm.pager_lines("123456\n\nxy",3),["123","456","","xy"])
        self.assertEqual(zpm.pager_offset(0,"up",12,4),0)
        self.assertEqual(zpm.pager_offset(8,"page_down",12,4),8)
        self.assertEqual(zpm.pager_offset(7,"page_up",12,4),3)
        self.assertEqual(zpm.pager_offset(0,"end",12,4),8)
        self.assertEqual(zpm.pager_offset(8,"home",12,4),0)
        text="\n".join(f"line-{i:02}" for i in range(1,13))
        @contextlib.contextmanager
        def fake_terminal(*args):
            actions=iter(["page_down","down","up","page_up","end","home","quit"])
            yield lambda:next(actions)
        out=io.StringIO()
        with patch("zpm.help_terminal",side_effect=fake_terminal), patch("shutil.get_terminal_size",return_value=os.terminal_size((80,5))):
            zpm.interactive_help_pager(text,out,io.StringIO())
        frames=out.getvalue().split("\x1b[2J\x1b[H")[1:]
        for frame,start in zip(frames,[1,5,6,5,1,9,1]):
            self.assertIn(f"\x1b[1;1Hline-{start:02}",frame)
        self.assertEqual(len(frames),7)
        self.assertTrue(out.getvalue().startswith("\x1b[?1049h\x1b[?25l"))
        self.assertTrue(out.getvalue().endswith("\x1b[0m\x1b[?25h\x1b[?1049l"))
        @contextlib.contextmanager
        def interrupt_terminal(*args):
            def read():
                raise KeyboardInterrupt
            yield read
        out=io.StringIO()
        with patch("zpm.help_terminal",side_effect=interrupt_terminal), patch("shutil.get_terminal_size",return_value=os.terminal_size((80,5))):
            zpm.interactive_help_pager(text,out,io.StringIO())
        self.assertTrue(out.getvalue().endswith("\x1b[0m\x1b[?25h\x1b[?1049l"))

    def test_relative_age_boundaries_and_intersection(self):
        f=FakeRpc()
        # Freeze the clock so exact boundaries cannot flake across seconds.
        for eid, timestamp in {"11":f.now-3600, "12":f.now-3601,
                               "13":f.now-3599, "14":f.now, "15":0,
                               "16":f.now+1, "17":f.now-60}.items():
            f.problems[eid]["clock"]=str(timestamp)
        with patch("zpm.time.time",return_value=f.now):
            code,r,_=run(["--newer-than","1h"],f)
            self.assertEqual(code,zpm.OK)
            self.assertEqual({row["event_id"] for row in r["problems"]},{"11","13","14","17"})
            self.assertEqual(r["age_range"],{"minimum_seconds":None,"maximum_seconds":3600,"inclusive":True})
            _,r,_=run(["--older-than","1m","--newer-than","1h"],f)
            self.assertEqual({row["event_id"] for row in r["problems"]},{"11","13","17"})
            _,r,_=run(["--older-than","1h","--newer-than","1h"],f)
            self.assertEqual({row["event_id"] for row in r["problems"]},{"11"})
            day=zpm.timestamp_utc(f.now)[:10]
            _,r,_=run(["--newer-than","1h","--from",day,"--to",day],f)
            expected={eid for eid in ("11","13","14","17") if zpm.timestamp_utc(int(f.problems[eid]["clock"]))[:10]==day}
            self.assertEqual({row["event_id"] for row in r["problems"]},expected)

    def test_newer_than_revalidation_and_precedence(self):
        f=FakeRpc()
        f.problems["11"]["clock"]=str(f.now-60)
        f.recheck=lambda rpc: rpc.problems["11"].update(clock=str(f.now-3601))
        with patch("zpm.time.time",return_value=f.now):
            code,r,_=run(["--close","--newer-than","1h","--yes"],f)
        self.assertEqual(code,zpm.SKIPPED)
        self.assertEqual(r["counts"]["skipped"],1)
        self.assertFalse(f.writes)
        with patch.dict(os.environ,{"ZPM_NEWER_THAN":"2h","ZPM_ALL":"0"}):
            self.assertEqual(zpm.parse([]).newer_than,7200)
            self.assertEqual(zpm.parse(["--newer-than","1h"]).newer_than,3600)
            self.assertIsNone(zpm.parse(["--demo"]).newer_than)
            self.assertIsNone(zpm.parse(["--all"]).newer_than)
            self.assertIsNone(zpm.parse(["--list-disabled-triggers"]).newer_than)
            self.assertEqual(zpm.parse(["--close","--dry-run"]).newer_than,7200)
        with patch.dict(os.environ,{"ZPM_ALL":"1"}):
            self.assertFalse(zpm.parse(["--newer-than","1h"]).all)
        with patch.dict(os.environ,{"ZPM_NEWER_THAN":"bad"}):
            self.assertEqual(zpm.parse(["--newer-than","1m"]).newer_than,60)
            with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):
                zpm.parse([])
            self.assertIn("ZPM_NEWER_THAN",err.getvalue())

    def test_newer_than_usage_errors_before_api(self):
        for args in (["--newer-than","0"],["--newer-than","0d"],["--newer-than","invalid"],
                     ["--newer-than","3651d"],["--newer-than","-1h"],
                     ["--older-than","2h","--newer-than","1h"],["--all","--newer-than","1h"]):
            with self.subTest(args=args),contextlib.redirect_stderr(io.StringIO()):
                f=FakeRpc()
                with self.assertRaises(SystemExit) as exc:
                    zpm.main(args,rpc=f)
                self.assertEqual(exc.exception.code,2)
                self.assertFalse(f.calls)
        self.assertEqual(zpm.completion_candidates([], "--new"),["--newer-than"])
        self.assertEqual(zpm.completion_candidates(["--newer-than"],"2"),["2h"])
        self.assertIn("--newer-than",zpm.parser().format_help())
        self.assertIn("ZPM_NEWER_THAN",zpm.parser().format_help_all())
        self.assertIn("--older-than 1h --newer-than 24h",zpm.parser().format_help_examples())

    def test_inclusive_date_range(self):
        f=FakeRpc()
        start=zpm.utc_midnight(zpm.iso_date("2026-11-01"))
        end=zpm.utc_midnight(zpm.iso_date("2026-11-30"))+86400
        for eid, timestamp in {"11":start-1,"12":start,"13":end-1,"14":end,"15":0}.items():
            f.problems[eid]["clock"]=str(timestamp)
        ids=["--event-id","11","--event-id","12","--event-id","13","--event-id","14","--event-id","15"]
        code,r,f=run(["--list","--from","2026-11-01","--to","2026-11-30",*ids],f)
        self.assertEqual(code,0)
        self.assertEqual({p["event_id"] for p in r["problems"]},{"12","13"})
        self.assertEqual(r["date_range"],{"from":"2026-11-01","to":"2026-11-30","timezone":"UTC","inclusive":True})
        code,r,f=run(["--list","--from","2026-11-01",*ids],f)
        self.assertEqual({p["event_id"] for p in r["problems"]},{"12","13","14"})
        code,r,f=run(["--list","--to","2026-11-30",*ids],f)
        self.assertEqual({p["event_id"] for p in r["problems"]},{"11","12","13"})
        code,r,f=run(["--list","--from","2026-11-01","--to","2026-11-01",*ids],f)
        self.assertEqual({p["event_id"] for p in r["problems"]},{"12"})
        self.assertFalse(f.writes)

    def test_dates_are_validated_before_requests(self):
        invalid=[
            ["--list","--from","2026-02-29"],
            ["--list","--to","2026-13-01"],
            ["--list","--from","2026-11-31"],
            ["--list","--from","20261101"],
            ["--list","--from","2026-1-01"],
            ["--list","--from","2026-11-30","--to","2026-11-01"],
            ["--close","--all","--to","2026-11-01","--yes"],
        ]
        for argv in invalid:
            with self.subTest(argv=argv), contextlib.redirect_stderr(io.StringIO()):
                f=FakeRpc()
                with self.assertRaises(SystemExit) as exc:
                    zpm.main(argv,rpc=f)
                self.assertEqual(exc.exception.code,2)
                self.assertFalse(f.calls)
        self.assertEqual(zpm.iso_date("2024-02-29").isoformat(),"2024-02-29")

    # Date constraints must be scope, not mere display filters. A changing
    # problem timestamp during the recheck can invalidate the planned write.
    def test_date_range_is_write_filter_and_rechecked(self):
        f=FakeRpc()
        ts=zpm.utc_midnight(zpm.iso_date("2026-11-10"))
        f.problems["11"]["clock"]=str(ts)
        f.problems["12"]["clock"]=str(ts)
        f.recheck=lambda s:s.problems["11"].update(clock=str(ts+60*86400))
        code,r,f=run(["--close","--host","nas1","--from","2026-11-01","--to","2026-11-30","--yes"],f)
        self.assertEqual(code,zpm.SKIPPED)
        self.assertEqual(r["counts"]["skipped"],1)
        self.assertFalse(f.writes)
        # Date bounds alone form an explicit selection scope, with no --all.
        a=zpm.parse(["--close","--to","2026-11-30","--dry-run"])
        self.assertEqual(a.date_to.isoformat(),"2026-11-30")

    def test_dry_run_never_mutates(self):
        code, r, f = run(["--close", "--host", "nas1", "--severity", "high", "--older-than", "7d", "--dry-run"])
        self.assertEqual(code, 0)
        self.assertEqual(r["matched"], 2)
        self.assertEqual(r["eligible"], 1)
        self.assertEqual(r["counts"]["planned"], 1)
        self.assertEqual(r["counts"]["ineligible"], 1)
        self.assertFalse(f.writes)
        self.assertFalse(any(m == "event.acknowledge" for m, _ in f.calls))

    def test_close_only_exact_matches_and_manual_close(self):
        code, r, f = run(["--close", "--host", "nas1", "--severity", "4", "--older-than", "7d", "--yes"])
        self.assertEqual(code, zpm.SKIPPED)
        self.assertEqual(f.writes, [{"eventids": ["11"], "action": 1}])
        self.assertEqual(r["counts"]["confirmed"], 1)
        self.assertEqual(r["counts"]["ineligible"], 1)
        # Verify a fresh exact-ID problem/trigger/host read preceded the write.
        self.assertEqual([m for m, _ in f.calls[-4:]], ["problem.get", "event.get", "trigger.get", "event.acknowledge"])
        self.assertEqual(f.calls[-4][1]["eventids"], ["11"])

    def test_disabled_cleanup_and_reenabled_trigger(self):
        code, r, f = run(["--close-disabled-triggers", "--yes"])
        self.assertEqual(code, zpm.SKIPPED)
        self.assertEqual(f.writes, [{"eventids": ["14"], "action": 1}])
        self.assertEqual(r["counts"]["ineligible"], 1)
        f = FakeRpc()
        f.recheck = lambda s: s.triggers["114"].update(status="0")
        code, r, f = run(["--close-disabled-triggers", "--event-id", "14", "--yes"], f)
        self.assertEqual(code, zpm.SKIPPED)
        self.assertEqual(r["counts"]["skipped"], 1)
        self.assertFalse(f.writes)

    def set_host_disabled(self, f, eid, disabled=True):
        status = "1" if disabled else "0"
        f.events[eid]["hosts"][0]["status"] = status
        f.triggers[str(int(eid)+100)]["hosts"][0]["status"] = status

    # Explicit disabled metadata and missing/inaccessible metadata are not
    # equivalent. The cleanup policy must distinguish these categories.
    def test_disabled_hosts_items_and_unknown_metadata(self):
        f = FakeRpc()
        self.set_host_disabled(f, "11")
        f.triggers["112"]["items"][0]["status"] = "1"
        f.triggers["113"]["items"] = []
        code, r, f = run(["--list"], f)
        by_id = {p["event_id"]:p for p in r["problems"]}
        self.assertEqual(by_id["11"]["status"], "disabled-host")
        self.assertEqual(by_id["12"]["status"], "disabled-item")
        self.assertEqual(by_id["14"]["status"], "disabled-trigger")
        self.assertEqual(by_id["13"]["status"], "unavailable")
        self.assertEqual(by_id["19"]["status"], "unavailable")
        self.assertIn("explicitly disabled", by_id["11"]["reason"])
        self.assertTrue(by_id["12"]["reason"])
        self.assertFalse(f.writes)
        _, r, f = run(["--list", "--status", "disabled-trigger"], f)
        self.assertEqual({p["event_id"] for p in r["problems"]}, {"14","15"})

    def test_disabled_host_and_item_cleanup_is_explicit(self):
        for action, eid, status in [("--close-disabled-hosts","11","disabled-host"),
                                     ("--close-disabled-items","12","disabled-item")]:
            with self.subTest(action=action):
                f = FakeRpc()
                self.set_host_disabled(f,"11")
                f.triggers["112"]["items"][0]["status"] = "1"
                code,r,f = run(["--close","--event-id",eid,"--yes"], f)
                self.assertEqual(code,zpm.SKIPPED)
                self.assertFalse(f.writes)
                code,r,f = run([action,"--dry-run"], f)
                self.assertEqual(code,0)
                self.assertEqual(r["eligible"],1)
                self.assertEqual(r["problems"][0]["status"],status)
                self.assertFalse(f.writes)
                code,r,f = run([action,"--yes"], f)
                self.assertEqual(code,0)
                self.assertEqual(f.writes,[{"eventids":[eid],"action":1}])

    def test_disabled_host_and_item_reenabled_before_write(self):
        for action,eid in [("--close-disabled-hosts","11"),("--close-disabled-items","12")]:
            f = FakeRpc()
            self.set_host_disabled(f,"11")
            f.triggers["112"]["items"][0]["status"]="1"
            if eid=="11":
                f.recheck=lambda s:self.set_host_disabled(s,"11",False)
            else:
                f.recheck=lambda s:s.triggers["112"]["items"][0].update(status="0")
            code,r,f=run([action,"--event-id",eid,"--yes"],f)
            self.assertEqual(code,zpm.SKIPPED)
            self.assertEqual(r["counts"]["skipped"],1)
            self.assertFalse(f.writes)

    def test_mixed_and_unknown_hosts_do_not_qualify_for_host_cleanup(self):
        f=FakeRpc()
        self.set_host_disabled(f,"11")
        f.events["11"]["hosts"].append({"hostid":"2","host":"other","name":"Other","status":"0"})
        f.triggers["111"]["hosts"].append({"hostid":"2","status":"0"})
        # Event and trigger metadata disagree for a second candidate.
        self.set_host_disabled(f,"12")
        f.triggers["112"]["hosts"][0]["status"]="0"
        code,r,f=run(["--close-disabled-hosts","--yes"],f)
        self.assertEqual(code,0)
        self.assertEqual(r["matched"],0)
        self.assertFalse(f.writes)
        code,r,f=run(["--list","--event-id","12"],f)
        self.assertEqual(r["problems"][0]["status"],"unavailable")

    def test_disabled_cleanup_respects_manual_close(self):
        f=FakeRpc()
        self.set_host_disabled(f,"13")
        f.triggers["113"]["items"][0]["status"]="1"
        code,r,f=run(["--close-disabled-hosts","--yes"],f)
        self.assertEqual(code,zpm.SKIPPED)
        self.assertEqual(r["counts"]["ineligible"],1)
        self.assertFalse(f.writes)

    # Includes the original kind of verbose Windows service description.
    # Abbreviation must affect display ONLY; JSON and filtering keep full text.
    def test_description_display_shortened_without_affecting_selection_or_json(self):
        long_text = 'Service "DropboxUpdaterInternalService123.0.6299.144" (DropboxUpdater InternalService 123.0.6299.144 (DropboxUpdaterInternalService123.0.6299.144)) is not running (startup type automatic)'
        f=FakeRpc()
        f.problems["11"]["name"]=long_text
        def listing(*args):
            out=io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(zpm.main(["--list","--event-id","11",*args],rpc=f),0)
            return next(line.rsplit(" | ",1)[1] for line in out.getvalue().splitlines() if line.split(" | ",1)[0].strip()=="11")
        compact=listing()
        self.assertEqual(len(compact),80)
        self.assertIn("...",compact)
        self.assertTrue(compact.startswith('Service "DropboxUpdater'))
        self.assertTrue(compact.endswith("(startup type automatic)"))
        self.assertEqual(listing("--full-text"),long_text)
        with patch.dict(os.environ,{"ZPM_FULL_TEXT":"1","ZPM_DESCRIPTION_LENGTH":"50"}):
            self.assertEqual(listing(),long_text)
            self.assertEqual(listing("--no-full-text"),zpm.display_description(long_text,50))
            self.assertEqual(listing("--no-full-text","--description-length","40"),zpm.display_description(long_text,40))
            code,report,_=run(["--event-id","11","--no-full-text","--json"],f)
            self.assertEqual(code,0)
            self.assertEqual(report["problems"][0]["problem"],long_text)
        self.assertEqual(len(listing("--description-length","50")),50)
        self.assertEqual(listing("--description-length","4"),"...)")
        code,r,_=run(["--list","--event-id","11","--partial","--problem","InternalService 123", "--description-length","40"],f)
        self.assertEqual(code,0)
        self.assertEqual(r["matched"],1)
        self.assertEqual(r["problems"][0]["problem"],long_text)
        self.assertEqual(zpm.display_description("Short description",80),"Short description")
        self.assertEqual(zpm.display_description("A"*80,80),"A"*80)
        self.assertEqual(zpm.display_description("ABC\nDEF",None),"ABC DEF")
        out=io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(zpm.main(["--close","--event-id","11","--dry-run"],rpc=f),0)
        self.assertIn(compact,out.getvalue())
        self.assertFalse(f.writes)

    def test_listing_omits_classification_reasons_but_json_retains_them(self):
        f=FakeRpc()
        self.set_host_disabled(f,"11")
        args=["--list","--event-id","11","--event-id","19"]
        reasons=["All associated hosts are explicitly disabled", "Event or trigger is inaccessible"]
        for mode in ([], ["--raw"]):
            out,err=io.StringIO(),io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                self.assertEqual(zpm.main(args+mode,rpc=f),0)
            self.assertIn("disabled-host",out.getvalue())
            self.assertIn("unavailable",out.getvalue())
            for reason in reasons:
                self.assertNotIn(reason,out.getvalue()+err.getvalue())
        _, report, _ = run(args,f)
        for reason in reasons:
            self.assertTrue(any(reason in row["reason"] for row in report["problems"]))

    def test_write_reports_still_explain_ineligible_events(self):
        f=FakeRpc()
        out=io.StringIO()
        with contextlib.redirect_stdout(out):
            zpm.main(["--close","--event-id","19","--dry-run"],rpc=f)
        self.assertIn("Event or trigger is inaccessible",out.getvalue())
        self.assertFalse(f.writes)

    def test_recovered_or_changed_filter_never_written(self):
        for change in [
            lambda s: s.problems["11"].update(r_eventid="500"),
            lambda s: s.problems["11"].update(severity="2"),
            lambda s: s.events["11"]["hosts"][0].update(host="different", name="Different"),
            lambda s: s.triggers["111"].update(manual_close="0"),
            lambda s: s.triggers["111"]["items"][0].update(status="1"),
        ]:
            with self.subTest(change=change):
                f = FakeRpc()
                f.recheck = change
                code, r, f = run(["--close", "--host", "nas1", "--event-id", "11", "--severity", "high", "--yes"], f)
                self.assertEqual(code, zpm.SKIPPED)
                self.assertEqual(r["counts"]["skipped"], 1)
                self.assertFalse(f.writes)

    # The limit is a batch guard, not a partial-processing instruction. A real
    # over-limit operation must send no writes, and preview must explain why.
    def test_limit_is_all_or_nothing_and_dry_run_reports(self):
        code, r, f = run(["--close", "--all", "--max-actions", "1", "--yes"])
        self.assertEqual(code, zpm.LIMIT_EXCEEDED)
        self.assertTrue(r["limit_exceeded"])
        self.assertFalse(f.writes)
        code, r, f = run(["--close", "--all", "--max-actions", "1", "--dry-run"])
        self.assertEqual(code, 0)
        self.assertTrue(r["limit_exceeded"])
        self.assertFalse(f.writes)

    def test_zero_suppression_duration_alias(self):
        base=["--suppress","--event-id","11","--yes"]
        for args,env in [(["--duration","0"],{}),
                         (["--duration","permanent"],{}),
                         ([],{"ZPM_DURATION":"0"}),
                         (["--duration","0"],{"ZPM_DURATION":"2h"})]:
            with self.subTest(args=args,env=env),patch.dict(os.environ,env):
                code,r,f=run([*base,*args])
                self.assertEqual(code,0)
                self.assertEqual(r["duration_seconds"],0)
                self.assertEqual(f.writes,[{"eventids":["11"],"action":32,"suppress_until":0}])
        with patch.dict(os.environ,{"ZPM_DURATION":"0"}):
            self.assertEqual(zpm.parse([*base,"--duration","2h"]).duration,7200)
            self.assertIsNone(zpm.parse(["--list"]).duration)
        for args in ([*base,"--duration","0s"],[*base,"--duration","0m"],
                     [*base,"--duration","00"],[*base,"--duration","-1"],
                     [*base,"--duration","366d"],[*base],
                     ["--list","--older-than","0"],["--list","--duration","0"],
                     ["--close","--event-id","11","--duration","0","--yes"]):
            with self.subTest(args=args),contextlib.redirect_stderr(io.StringIO()),self.assertRaises(SystemExit):
                zpm.parse(args)

    def test_change_suppression_duration_selects_only_manual_and_verifies(self):
        f=SuppressionChangeRpc()
        args=["--problem","*DNSSEC*","--change-suppression-duration","--duration","30d","--message","Updated duration"]
        # Listing preferences must not hide the correct intrinsic category.
        with patch.dict(os.environ,{"ZPM_STATUS":"active,resolved"}),patch.object(zpm.time,"sleep"):
            code,r,_=run([*args,"--dry-run"],f)
            self.assertEqual(code,0)
            self.assertEqual(r["matched"],2)
            self.assertEqual(r["eligible"],1)
            self.assertIn("Brief unsuppression may trigger alerts",r["suppression_change_warning"])
            self.assertLessEqual(len("WARNING: " + r["suppression_change_warning"]),90)
            self.assertFalse(f.writes)
            code,r,_=run([*args,"--yes"],f)
        self.assertEqual(code,zpm.SKIPPED) # maintenance row reported ineligible
        self.assertEqual(len(f.writes),2)
        self.assertEqual(f.writes[0],{"eventids":["16"],"action":64})
        self.assertEqual(f.writes[1]["action"],36)
        self.assertEqual(f.writes[1]["eventids"],["16"])
        self.assertEqual(f.writes[1]["message"],"Updated duration")
        deadline=f.writes[1]["suppress_until"]
        self.assertGreaterEqual(deadline,f.now+30*86400)
        rows={row["event_id"]:row for row in r["problems"]}
        self.assertEqual(rows["16"]["outcome"],"confirmed")
        self.assertEqual(rows["16"]["suppression_change_stage"],"verified")
        self.assertEqual(rows["16"]["new_suppress_until"],deadline)
        self.assertEqual(rows["16"]["suppress_until"],0)
        self.assertEqual(rows["17"]["outcome"],"ineligible")
        self.assertEqual(f.problems["11"]["suppressed"],"0")
        self.assertEqual(f.problems["17"]["suppression_data"][0]["maintenanceid"],"6")
        self.assertEqual(f.problems["16"]["suppression_data"][0]["suppress_until"],str(deadline))

    def test_change_suppression_permanent_and_protected_scope(self):
        f=SuppressionChangeRpc()
        f.problems["16"]["suppression_data"][0]["suppress_until"]=str(f.now+7200)
        args=["--event-id","16","--change-suppression-duration","--duration","0","--yes"]
        with patch.object(zpm.time,"sleep"):
            code,r,_=run(args,f)
        self.assertEqual(code,0)
        self.assertEqual(f.writes[-1]["suppress_until"],0)
        self.assertEqual(r["problems"][0]["suppression_change_stage"],"verified")
        f.writes.clear()
        code,r,_=run(args,f)
        self.assertEqual(code,zpm.SKIPPED)
        self.assertFalse(f.writes)
        self.assertIn("Already permanently suppressed",r["problems"][0]["detail"])
        # Even with a resolved/active environment default the action alone
        # does not authorize an unfiltered write.
        with patch.dict(os.environ,{"ZPM_STATUS":"active,resolved"}):
            with contextlib.redirect_stderr(io.StringIO()),self.assertRaises(SystemExit):
                zpm.parse(["--change-suppression-duration","--duration","1h","--yes"])
            a=zpm.parse(["--change-suppression-duration","--all","--duration","1h","--yes"])
            self.assertTrue(a.all)
            self.assertIsNone(a.status)
        with patch.dict(os.environ,{"ZPM_CHANGE_SUPPRESSION_DURATION":"1","ZPM_DURATION":"0","ZPM_PROBLEM":"DNSSEC","ZPM_DRY_RUN":"1"}):
            a=zpm.parse([])
            self.assertEqual(a.action,zpm.CHANGE_SUPPRESSION)
            self.assertEqual(a.duration,0)
        code,r,_=run(["--event-id","16","--change-suppression-duration","--duration","1h","--status","active","--dry-run"],f)
        self.assertEqual(r["matched"],0)
        self.assertFalse(f.writes)
        self.assertEqual(zpm.completion_candidates([],"--ch"),["--change-suppression-duration"])

    def test_change_suppression_refuses_overlap_limit_and_concurrent_changes(self):
        args=["--problem","*DNSSEC*","--change-suppression-duration","--duration","1h","--yes"]
        f=SuppressionChangeRpc()
        f.problems["16"]["suppression_data"].append({"userid":"0","maintenanceid":"6","suppress_until":str(f.now+3600)})
        code,r,_=run(args,f)
        self.assertEqual(r["eligible"],0)
        self.assertFalse(f.writes)
        f=SuppressionChangeRpc()
        f.problems["17"]["suppression_data"][0].update(userid="5",maintenanceid="0")
        code,r,_=run([*args,"--max-actions","1"],f)
        self.assertEqual(code,zpm.LIMIT_EXCEEDED)
        self.assertFalse(f.writes)
        f=SuppressionChangeRpc()
        f.recheck=lambda f:f.problems["16"]["suppression_data"][0].update(suppress_until=str(f.now+3600))
        code,r,_=run(args,f)
        self.assertFalse(f.writes)
        self.assertIn("changed since the preview",next(row for row in r["problems"] if row["event_id"]=="16")["detail"])
        f=SuppressionChangeRpc()
        code,r,_=run(["--event-id","16","--suppress","--duration","1h","--yes"],f)
        self.assertEqual(code,zpm.SKIPPED)
        self.assertFalse(f.writes)
        self.assertIn("--change-suppression-duration",r["problems"][0]["detail"])

    def test_change_suppression_confirmation_and_initial_failure(self):
        f=SuppressionChangeRpc()
        out,err=io.StringIO(),io.StringIO()
        args=["--event-id","16","--change-suppression-duration","--duration","1h"]
        def cancel(prompt):
            self.assertIn("--change-suppression-duration",prompt)
            self.assertIn("WARNING: Brief unsuppression may trigger alerts; failure may leave events unsuppressed.",out.getvalue())
            self.assertIn("New suppression: 1 hour",out.getvalue())
            self.assertFalse(f.writes)
            return "n"
        with patch.object(zpm,"interactive_terminal",return_value=True), \
             contextlib.redirect_stdout(out),contextlib.redirect_stderr(err),patch("builtins.input",side_effect=cancel):
            code=zpm.main(args,rpc=f)
        self.assertEqual(code,zpm.SKIPPED)
        self.assertFalse(f.writes)
        f=SuppressionChangeRpc()
        f.fail_write="timeout"
        code,r,_=run([*args,"--yes"],f)
        self.assertEqual(code,zpm.API_FAILURE)
        self.assertEqual(len(f.writes),1)
        self.assertEqual(r["problems"][0]["suppression_change_stage"],"unsuppress_requested")
        self.assertIn("may be unsuppressed",r["problems"][0]["detail"])

    def test_change_suppression_failure_stops_and_reports_stage(self):
        # The newer event 17 would be next only if 16 completed. Make 16
        # newest, so every failure must stop before touching the second one.
        failures=[("no_unsuppression","unsuppress_accepted",1),
                  ("maintenance_after_unsuppress","unsuppress_accepted",1),
                  ("recovered_after_unsuppress","unsuppress_accepted",1),
                  ("resuppress_failure","resuppress_requested",2),
                  ("wrong_expiry","resuppress_accepted",2),
                  ("resuppress_interrupted","resuppress_requested",2)]
        for failure,stage,count in failures:
            with self.subTest(failure=failure),patch.object(zpm,"SUPPRESSION_CHANGE_WAIT_SECONDS",0),patch.object(zpm.time,"sleep"):
                f=SuppressionChangeRpc()
                f.delay_reads=0
                f.fail_stage=failure
                f.problems["16"]["clock"]=str(f.now-100)
                f.problems["17"]["suppression_data"][0].update(userid="5",maintenanceid="0")
                code,r,_=run(["--problem","*DNSSEC*","--change-suppression-duration","--duration","1h","--yes"],f)
                self.assertEqual(code,zpm.INTERRUPTED if failure=="resuppress_interrupted" else zpm.API_FAILURE)
                self.assertEqual(len(f.writes),count)
                self.assertTrue(all(w["eventids"]==["16"] for w in f.writes))
                rows={row["event_id"]:row for row in r["problems"]}
                self.assertEqual(rows["16"]["outcome"],"unconfirmed")
                self.assertEqual(rows["16"]["suppression_change_stage"],stage)
                self.assertIn("unsuppressed",rows["16"]["detail"])
                self.assertEqual(rows["17"]["outcome"],"not_attempted")
                self.assertTrue(r["error"])

    def test_suppress_expiry_message_and_manual_unsuppress(self):
        before = int(time.time())
        code, r, f = run(["--suppress", "--event-id", "11", "--duration", "2h", "--message", "Maintenance", "--yes"])
        self.assertEqual(code, 0)
        request = f.writes[0]
        self.assertEqual(request["action"], 36)
        self.assertEqual(request["message"], "Maintenance")
        self.assertGreaterEqual(request["suppress_until"], before + 7200)
        self.assertLessEqual(request["suppress_until"], int(time.time()) + 7200)
        code, r, f = run(["--suppress", "--event-id", "11", "--duration", "permanent", "--yes"])
        self.assertEqual(f.writes[0]["suppress_until"], 0)
        self.assertEqual(f.writes[0]["action"], 32)
        code, r, f = run(["--unsuppress", "--host", "nas1", "--status", "suppressed", "--yes"])
        self.assertEqual(code, zpm.SKIPPED)
        self.assertEqual(f.writes, [{"eventids": ["16"], "action": 64}])
        self.assertEqual(r["counts"]["ineligible"], 1)

    # Simulate ambiguous failure after submitting a request. Continuing or
    # retrying automatically would risk additional/duplicate changes.
    def test_failure_stops_batch_and_reports_no_retry(self):
        for failure in ("timeout", "wrong_id"):
            with self.subTest(failure=failure):
                f = FakeRpc()
                f.fail_write = failure
                code, r, f = run(["--close", "--event-id", "11", "--event-id", "12", "--yes"], f)
                self.assertEqual(code, zpm.API_FAILURE)
                self.assertEqual(len(f.writes), 1)
                self.assertEqual(r["counts"]["unconfirmed"], 1)
                self.assertEqual(r["counts"]["not_attempted"], 1)
                self.assertIn("Verify actual state", r["error"])

    def test_no_matches_and_unknown_event(self):
        code, r, f = run(["--close", "--host", "no-such-host", "--yes"])
        self.assertEqual(code, 0)
        self.assertEqual(r["matched"], 0)
        self.assertFalse(f.writes)
        code, r, f = run(["--close", "--event-id", "9999", "--yes"])
        self.assertEqual(code, zpm.SKIPPED)
        self.assertEqual(r["unmatched_event_ids"], ["9999"])

    def test_missing_metadata_fail_closed(self):
        code, r, f = run(["--close", "--event-id", "19", "--yes"])
        self.assertEqual(code, zpm.SKIPPED)
        self.assertFalse(f.writes)
        self.assertEqual(r["counts"]["ineligible"], 1)

    def test_argument_errors_do_not_contact_server(self):
        invalid = [
            ["--close"], ["--close", "--yes"], ["--close", "--host", "nas1"],
            ["--close", "--all", "--host", "nas1", "--yes"],
            ["--suppress", "--all", "--yes"], ["--close", "--all", "--duration", "7d", "--yes"],
            ["--close", "--host", "", "--yes"], ["--close", "--host", "nas1", "--yes", "--dry-run"],
            ["--list", "--yes"], ["--list", "--event-id", "0"], ["--close", "--host", "nas1", "--older-than", "0d", "--yes"],
        ]
        for argv in invalid:
            with self.subTest(argv=argv), contextlib.redirect_stderr(io.StringIO()):
                f = FakeRpc()
                with self.assertRaises(SystemExit) as exc:
                    zpm.main(argv, rpc=f)
                self.assertEqual(exc.exception.code, 2)
                self.assertFalse(f.calls)


class ClosedHistoryTests(IsolatedTest):
    # The previously existing tests exercise the normal open-only requests;
    # this archive fixture is deliberately separate so history cannot change
    # the usual candidate set or accidentally authorize a write.
    def history_fixture(self):
        f=FakeRpc()
        f.add_resolved("21","31","nas1",100,1,desc="Disk full (recovered)")
        f.add_resolved("22","32","nas10",60,40)
        f.add_resolved("23","33","nas1",5,2,recovery_visible=False)
        # Missing current trigger/host data does not turn a positively
        # resolved event back into an active or disabled cleanup candidate.
        f.history["23"]["hosts"]=[]
        return f

    def test_default_open_only_and_opt_in_closed_history(self):
        f=self.history_fixture()
        code,r,_=run(["--list"],f)
        self.assertEqual(code,0)
        self.assertEqual(r["matched"],9)
        self.assertNotIn("closed_history",r)
        self.assertFalse(any(m=="event.get" and "r_eventid" in p.get("output",[]) for m,p in f.calls))
        f.calls.clear()
        code,r,_=run(["--list","--status","closed"],f)
        self.assertEqual(code,0)
        by_id={row["event_id"]:row for row in r["problems"]}
        self.assertEqual(set(by_id),{"21","23"})
        self.assertEqual(by_id["21"]["status"],"closed")
        self.assertEqual(by_id["21"]["recovery_event_id"],"31")
        self.assertEqual(by_id["21"]["resolved_utc"],zpm.timestamp_utc(f.now-86400))
        self.assertEqual(by_id["21"]["duration_seconds"],99*86400)
        self.assertIsNone(by_id["23"]["resolved_utc"])
        self.assertIn("timestamp could not be retrieved",by_id["23"]["reason"])
        self.assertEqual(r["closed_history"]["days"],30)
        self.assertFalse(any(m in ("problem.get","trigger.get","event.acknowledge") for m,p in f.calls))
        self.assertFalse(f.writes)

    def test_history_days_filters_and_explicit_ids(self):
        f=self.history_fixture()
        code,r,_=run(["--status","closed","--history-days","90","--host","nas*"],f)
        self.assertEqual({row["event_id"] for row in r["problems"]},{"21","22"})
        self.assertEqual(r["closed_history"]["days"],90)
        code,r,_=run(["--status","closed","--event-id","22"],f)
        self.assertEqual({row["event_id"] for row in r["problems"]},{"22"})
        self.assertTrue(r["closed_history"]["by_event_id"])
        self.assertIsNone(r["closed_history"]["days"])
        # Date filters retain their start-date meaning; an old start and a
        # recent resolution can fall inside the requested date range.
        day=zpm.timestamp_utc(f.now-100*86400)[:10]
        code,r,_=run(["--status","closed","--from",day,"--to",day],f)
        self.assertEqual({row["event_id"] for row in r["problems"]},{"21"})
        code,r,_=run(["--status","closed","--older-than","90d","--problem","*disk*"],f)
        self.assertEqual({row["event_id"] for row in r["problems"]},{"21"})

    def test_newer_than_bounds_closed_history_by_start(self):
        f=self.history_fixture()
        with patch("zpm.time.time",return_value=f.now),patch.dict(os.environ,{"ZPM_HISTORY_DAYS":"7"}):
            code,r,_=run(["--status","closed","--newer-than","90d"],f)
            self.assertEqual(code,zpm.OK)
            self.assertEqual({row["event_id"] for row in r["problems"]},{"22","23"})
            self.assertIsNone(r["closed_history"]["days"])
            q=next(p for m,p in f.calls if m=="event.get" and "r_eventid" in p.get("output",[]))
            self.assertEqual(q["time_from"],f.now-90*86400)
            self.assertEqual(q["time_till"],f.now)
            self.assertNotIn("problem_time_from",q)
            _,r,_=run(["--status","closed","--newer-than","90d","--history-days","30"],f)
            self.assertEqual({row["event_id"] for row in r["problems"]},{"23"})
            self.assertEqual(r["closed_history"]["days"],30)
            f.calls.clear()
            _,r,_=run(["--status","closed","--older-than","30d","--newer-than","90d"],f)
            self.assertEqual({row["event_id"] for row in r["problems"]},{"22"})
            q=next(p for m,p in f.calls if m=="event.get" and "r_eventid" in p.get("output",[]))
            self.assertEqual(q["time_till"],f.now-30*86400)

    def test_start_date_range_overrides_builtin_and_inherited_history_window(self):
        # Regression: event 22 was resolved 40 days ago, outside the previous
        # 30-day cutoff. A date-range lookup must return it. It must not depend
        # on changing a global history preference, and the API's creation-time
        # bounds should match the user's requested inclusive UTC dates.
        f=self.history_fixture()
        day=zpm.timestamp_utc(f.now-60*86400)[:10]
        start=zpm.utc_midnight(zpm.iso_date(day))
        args=["--status","closed","--from",day,"--to",day]
        for env in ({},{"ZPM_HISTORY_DAYS":"7"},{"ZPM_HISTORY_DAYS":"invalid"}):
            with self.subTest(env=env),patch.dict(os.environ,env):
                f.calls.clear()
                code,r,_=run(args,f)
                self.assertEqual(code,0)
                self.assertEqual({row["event_id"] for row in r["problems"]},{"22"})
                self.assertIsNone(r["closed_history"]["days"])
                self.assertTrue(r["closed_history"]["by_start_date"])
                q=next(p for m,p in f.calls if m=="event.get" and "r_eventid" in p.get("output",[]))
                self.assertEqual(q["time_from"],start)
                self.assertEqual(q["time_till"],start+86400-1)
                self.assertNotIn("problem_time_from",q)
                self.assertNotIn("problem_time_till",q)
        # One-sided absolute bounds also override the implicit recovery window.
        _,r,_=run(["--status","closed","--to",day],f)
        self.assertIn("22",{row["event_id"] for row in r["problems"]})
        _,r,_=run(["--status","closed","--from",day],f)
        self.assertIn("22",{row["event_id"] for row in r["problems"]})
        # An explicit CLI history period remains intentional and intersects.
        _,r,_=run([*args,"--history-days","30"],f)
        self.assertEqual(r["matched"],0)
        self.assertEqual(r["closed_history"]["days"],30)
        _,r,_=run([*args,"--history-days","90"],f)
        self.assertEqual(r["matched"],1)
        self.assertEqual(r["closed_history"]["days"],90)
        with patch.dict(os.environ,{"ZPM_FROM":day,"ZPM_TO":day,"ZPM_HISTORY_DAYS":"30"}):
            _,r,_=run(["--status","closed"],f)
            self.assertEqual({row["event_id"] for row in r["problems"]},{"22"})
            self.assertIsNone(r["closed_history"]["days"])
        out=io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(zpm.main(args,rpc=f),0)
        self.assertIn("matching the start date range, regardless of recovery date",out.getvalue())
        self.assertNotIn("last 30 days",out.getvalue())
        self.assertFalse(f.writes)

    def test_mixed_statuses_and_deduplication(self):
        f=self.history_fixture()
        # Simulate event 11 resolving between the open and historical reads.
        f.add_resolved("11","34","nas1",8,0)
        code,r,_=run(["--status","active","--status","closed","--host","nas1"],f)
        by_id={row["event_id"]:row["status"] for row in r["problems"]}
        self.assertEqual(by_id,{"11":"closed","18":"active","21":"closed"})
        self.assertEqual(r["matched"],3)
        self.assertFalse(f.writes)

    def test_environment_and_validation(self):
        with patch.dict(os.environ,{"ZPM_STATUS":"closed","ZPM_HISTORY_DAYS":"90"}):
            a=zpm.parse([])
            self.assertEqual(a.status,["closed"])
            self.assertEqual(a.history_days,90)
            self.assertEqual(zpm.parse(["--history-days","15"]).history_days,15)
            self.assertEqual(zpm.parse(["--status","active"]).history_days,30)
        with patch.dict(os.environ,{"ZPM_HISTORY_DAYS":"invalid"}):
            self.assertEqual(zpm.parse([]).history_days,30)
            with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):
                zpm.parse(["--status","closed"])
            self.assertIn("ZPM_HISTORY_DAYS",err.getvalue())
        for args in (["--close","--status","closed","--yes"],
                     ["--close","--status","active","--status","closed","--dry-run"],
                     ["--suppress","--status","closed","--duration","1h","--yes"],
                     ["--close-disabled-hosts","--status","closed","--yes"],
                     ["--unsuppress","--status","closed","--dry-run"],
                     ["--list","--history-days","10"],
                     ["--status","closed","--history-days","0"],
                     ["--status","closed","--history-days","3651"]):
            with self.subTest(args=args),contextlib.redirect_stderr(io.StringIO()):
                f=self.history_fixture()
                with self.assertRaises(SystemExit) as exc:
                    zpm.main(list(args),rpc=f)
                self.assertEqual(exc.exception.code,2)
                self.assertFalse(f.calls)
                self.assertFalse(f.writes)

    def test_recent_resolved_uses_only_problem_table(self):
        f=self.history_fixture()
        f.add_resolved("21","31","nas1",100,1,desc="Disk full (recovered)",recent=True)
        # Mark the recent recovered event's trigger inaccessible; no trigger
        # query or current eligibility should affect a read-only recovery.
        f.triggers.pop("111")
        with patch.dict(os.environ,{"ZPM_STATUS":"active,resolved","ZPM_HISTORY_DAYS":"invalid"}):
            code,r,_=run([],f)
        self.assertEqual(code,0)
        self.assertTrue(r["recent_resolved"])
        self.assertNotIn("closed_history",r)
        by_id={row["event_id"]:row["status"] for row in r["problems"]}
        self.assertEqual({k for k,v in by_id.items() if v=="resolved"},{"21"})
        recent=next(row for row in r["problems"] if row["event_id"]=="21")
        self.assertEqual(recent["resolved_utc"],zpm.timestamp_utc(f.now-86400))
        self.assertFalse(recent["manual_close"])
        self.assertEqual(sum(m=="problem.get" for m,p in f.calls),1)
        self.assertTrue(next(p for m,p in f.calls if m=="problem.get")["recent"])
        self.assertFalse(any(m=="event.get" and "r_eventid" in p.get("output",[]) for m,p in f.calls))
        f.calls.clear()
        _,r,_=run(["--status","resolved","--host","nas1"],f)
        self.assertEqual([row["event_id"] for row in r["problems"]],["21"])
        self.assertFalse(any(m=="trigger.get" for m,p in f.calls))
        self.assertFalse(f.writes)

    def test_recent_closed_union_and_filters(self):
        f=self.history_fixture()
        f.add_resolved("21","31","nas1",100,1,recent=True)
        f.add_resolved("11","34","nas1",8,0,recent=True)
        _,r,_=run(["--status","active","--status","resolved","--status","closed","--host","nas1"],f)
        by_id={row["event_id"]:row["status"] for row in r["problems"]}
        self.assertEqual(by_id,{"11":"resolved","18":"active","21":"resolved"})
        self.assertEqual(len(by_id),r["matched"])
        _,r,_=run(["--status","resolved","--status","closed","--history-days","90"],f)
        by_id={row["event_id"]:row["status"] for row in r["problems"]}
        self.assertEqual(by_id,{"11":"resolved","21":"resolved","22":"closed","23":"closed"})
        # Closed alone retains the old broad history, including recent rows.
        _,r,_=run(["--status","closed","--event-id","21"],f)
        self.assertEqual(r["problems"][0]["status"],"closed")
        # Explicit dates/IDs restrict recent rows; they never turn a recent
        # request into an older archive lookup.
        day=zpm.timestamp_utc(f.now-60*86400)[:10]
        _,r,_=run(["--status","resolved","--from",day,"--to",day],f)
        self.assertEqual(r["matched"],0)
        _,r,_=run(["--status","resolved","--event-id","22"],f)
        self.assertEqual(r["matched"],0)
        self.assertFalse(f.writes)

    def test_recent_missing_timestamp_and_invalid_combinations(self):
        f=self.history_fixture()
        f.add_resolved("23","33","nas1",5,0,recovery_visible=False,recent=True)
        _,r,_=run(["--status","resolved"],f)
        self.assertEqual(r["matched"],1)
        self.assertIsNone(r["problems"][0]["resolved_utc"])
        self.assertIsNone(r["problems"][0]["duration_seconds"])
        for args in (["--close","--status","resolved","--yes"],
                     ["--suppress","--status","resolved","--yes"],
                     ["--unsuppress","--status","resolved","--dry-run"],
                     ["--status","resolved","--history-days","1"]):
            f.calls.clear()
            with self.subTest(args=args),contextlib.redirect_stderr(io.StringIO()),self.assertRaises(SystemExit):
                zpm.main(args,rpc=f)
            self.assertFalse(f.calls)
        self.assertFalse(f.writes)

    def test_text_history_includes_resolution_time(self):
        f=self.history_fixture()
        out=io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(zpm.main(["--status","closed","--event-id","21"],rpc=f),0)
        self.assertNotIn(" -> ",out.getvalue())
        self.assertIn(" | closed | ",out.getvalue())
        line=next(line for line in out.getvalue().splitlines() if line.startswith("21 "))
        self.assertEqual(line.split(" | ")[1].strip(),zpm.display_timestamp(zpm.timestamp_utc(f.history_clock["31"]),"",True))
        self.assertIn("Showing: Historical closed problems (specified event IDs, regardless of recovery date)",out.getvalue())
        self.assertFalse(f.writes)


class TextOutputTests(IsolatedTest):
    def test_colour_environment_and_completion(self):
        self.assertTrue(zpm.parse([]).colour)
        with patch.dict(os.environ,{"ZPM_COLOUR":"0"}):
            self.assertFalse(zpm.parse([]).colour)
            self.assertTrue(zpm.parse(["--colour"]).colour)
        with patch.dict(os.environ,{"NO_COLOR":"1"}):
            self.assertFalse(zpm.parse([]).colour)
            self.assertTrue(zpm.parse(["--colour"]).colour)
            with patch.dict(os.environ,{"ZPM_COLOUR":"1"}):
                self.assertTrue(zpm.parse([]).colour)
                self.assertFalse(zpm.parse(["--no-colour"]).colour)
        with patch.dict(os.environ,{"ZPM_COLOUR":"invalid"}),contextlib.redirect_stderr(io.StringIO()),self.assertRaises(SystemExit):
            zpm.parse([])
        self.assertEqual(zpm.completion_candidates([],"--col"),["--colour","--colour-map","--colour-theme"])

    def test_colour_map_parse_override_and_validation(self):
        self.assertEqual(zpm.parse([]).colour_map,{})
        with patch.dict(os.environ,{"ZPM_COLOUR_MAP":"active=red,resolved=#00FF00,warning=yellow"}):
            a=zpm.parse(["--colour-map","active=ff454d,resolved=default","--colour-map","High=orange","Not classified=grey"])
            self.assertEqual(a.colour_map,{"active":0xFF454D,"warning":0xFFFF00,"high":0xFFA500,"not-classified":0x808080})
        with patch.dict(os.environ,{"ZPM_COLOUR_MAP":"active=invalid"}):
            self.assertEqual(zpm.parse(["--colour-map","active=green"]).colour_map,{"active":0x00FF00})
            with contextlib.redirect_stderr(io.StringIO()) as err,self.assertRaises(SystemExit):
                zpm.parse([])
            self.assertIn("ZPM_COLOUR_MAP: active",err.getvalue())
        for value in ("unknown=red","active=", "active", "active=123", "active=\x1b[31m", "active=1111111", "active=red,"):
            with self.subTest(value=value),contextlib.redirect_stderr(io.StringIO()),self.assertRaises(SystemExit):
                zpm.parse(["--colour-map",value])
        self.assertEqual(zpm.completion_candidates(["--colour-map"],"act"),["active="])
        self.assertEqual(zpm.completion_candidates(["--colour-map"],"active=re"),["active=red"])
        self.assertEqual(zpm.completion_candidates(["--colour-map"],"active=red,res"),["active=red,resolved="])

    def test_colour_map_wildcards_match_all_known_keys_and_expand_in_order(self):
        a=zpm.parse(["--colour-map","suppressed=grey,disabled-trigger=grey,DISABLED*=grey"])
        self.assertEqual(a.colour_map,{key:0x808080 for key in ("suppressed","disabled-trigger","disabled-host","disabled-item")})
        a=zpm.parse(["--colour-map","disabled*=grey:blink,disabled-????=orange:steady,time*=cyan","--colour-map","disabled-host=default"])
        self.assertEqual(a.colour_map,{"disabled-trigger":0x808080,"disabled-item":0xFFA500,"time":0x00FFFF,"time-left":0x00FFFF,
                                      **dict.fromkeys(zpm.TIME_LEFT_KEYS,0x00FFFF)})
        self.assertEqual(a.blink_map,{"disabled-trigger":True,"disabled-item":False})
        a=zpm.parse(["--colour-map","*=grey"])
        self.assertEqual(a.colour_map,{key:0x808080 for key in zpm.COLOUR_KEYS})
        # Matching is whole-string; the explicit wildcard must describe the
        # desired boundaries even when partial/regex filters are in use.
        for mode in ([],["--partial"],["--regex"]):
            a=zpm.parse([*mode,"--colour-map","time=cyan,warning=yellow,disabled*=grey"])
            self.assertNotIn("time-left",a.colour_map)
            self.assertNotIn("warning-message",a.colour_map)
            self.assertEqual(len(a.colour_map),5)

    def test_colour_map_regex_prefix_and_mixed_delimiters(self):
        a=zpm.parse(["--colour-map",r"regex:^disabled-(host|item)$=grey,regex:^time(?!-left)$=cyan,regex:disabled-(?=trigger$)=orange,warning=yellow"])
        self.assertEqual(a.colour_map,{"disabled-host":0x808080,"disabled-item":0x808080,"disabled-trigger":0xFFA500,"time":0x00FFFF,"warning":0xFFFF00})
        a=zpm.parse(["--colour-map",r"regex:disabled-.{4,7}=grey,regex:^disabled-\S+$=green"])
        self.assertEqual(a.colour_map,{key:0x00FF00 for key in zpm.STATUSES if key.startswith("disabled-")})
        a=zpm.parse(["--colour-map",r"regex:^(active|resolved)$=red:blink,regex:^disabled-[h,i].*$=grey"])
        self.assertEqual(a.colour_map,{"active":0xFF0000,"resolved":0xFF0000,"disabled-host":0x808080,"disabled-item":0x808080})
        self.assertEqual(a.blink_map,{"active":True,"resolved":True})
        # Regex uses case-insensitive search on canonical names, not literal
        # key normalization or automatic glob translation.
        a=zpm.parse(["--colour-map","REGEX:DISABLED=grey"])
        self.assertEqual(len(a.colour_map),3)

    def test_colour_pattern_environment_precedence_and_validation(self):
        with patch.dict(os.environ,{"ZPM_COLOUR_MAP":"disabled*=grey:blink,regex:^time.*=cyan,active=red"}):
            a=zpm.parse(["--regex","--colour-map","regex:^disabled-(trigger|item)$=orange:steady,disabled-host=default,time-left=yellow"])
            self.assertEqual(a.colour_map,{"disabled-trigger":0xFFA500,"disabled-item":0xFFA500,"time":0x00FFFF,"time-left":0xFFFF00,"active":0xFF0000,
                                          **dict.fromkeys(zpm.TIME_LEFT_KEYS,0x00FFFF)})
            self.assertEqual(a.blink_map,{"disabled-trigger":False,"disabled-item":False})
        with patch.dict(os.environ,{"ZPM_COLOUR_MAP":"*=grey:blink"}):
            a=zpm.parse(["--colour-map","*=default"])
            self.assertEqual(a.colour_map,{})
            self.assertEqual(a.blink_map,{})
        for value, expected in [("disablx*=grey","matches no recognised key"),("regex:^bogus$=grey","matches no recognised key"),("regex:(=grey","Invalid colour-map pattern"),("regex:=grey","Empty colour-map key or regex")]:
            with self.subTest(value=value),contextlib.redirect_stderr(io.StringIO()) as err,self.assertRaises(SystemExit):
                zpm.parse(["--colour-map",value])
            self.assertIn(expected,err.getvalue())
        with patch.dict(os.environ,{"ZPM_COLOUR_MAP":"disabled*=invalid"}):
            a=zpm.parse(["--colour-map","disabled*=grey"])
            self.assertEqual(len(a.colour_map),3)

    def test_colour_pattern_completion_and_rendering(self):
        self.assertEqual(zpm.completion_candidates(["--colour-map"],"disabled*"),["disabled*="])
        self.assertEqual(zpm.completion_candidates(["--colour-map"],"disabled*=gre"),["disabled*=green","disabled*=grey"])
        self.assertEqual(zpm.completion_candidates(["--colour-map"],"active=red,regex:disabled-.{4,7}=gre"),["active=red,regex:disabled-.{4,7}=green","active=red,regex:disabled-.{4,7}=grey"])
        self.assertEqual(zpm.completion_candidates(["--colour-map"],"reg"),["regex:"])
        self.assertEqual(zpm.completion_candidates(["--colour-map"],"disabled*=grey:bl"),["disabled*=grey:blink"])
        self.assertEqual(zpm.completion_candidates(["--colour-map"],"disabledxxx*=gre"),[])
        @contextlib.contextmanager
        def fake_colour(stream,enabled):
            yield enabled
        with patch.object(zpm,"report_colour",side_effect=fake_colour):
            code,out,err,_=self.capture(["--demo","--colour-map","disabled*=grey,regex:^disabled-host$=orange"])
            self.assertEqual(code,0)
            for status in ("disabled-trigger","disabled-item"):
                self.assertIn(zpm.label_style(0x808080)+status+zpm.SGR_RESET,out)
            self.assertIn(zpm.label_style(0xFFA500)+"disabled-host"+zpm.SGR_RESET,out)
            self.assertIn(zpm.label_style(zpm.STATUS_PALETTE["active"])+"active",out)

    def test_report_colour_keys_completion_env_and_defaults(self):
        keys=(*zpm.FIELD_COLOUR_KEYS.values(),*zpm.REPORT_COLOUR_KEYS)
        self.assertEqual(len(set(zpm.COLOUR_KEYS)),len(zpm.COLOUR_KEYS))
        self.assertEqual(zpm.completion_candidates(["--colour-map"],"time"),["time=","time-left=",*(k+"=" for k in zpm.TIME_LEFT_KEYS)])
        self.assertEqual(zpm.completion_candidates(["--colour-map"],"warning"),["warning=","warning-message="])
        assignment=",".join(f"{key}=cyan" for key in keys)
        with patch.dict(os.environ,{"ZPM_COLOUR_MAP":assignment}):
            a=zpm.parse(["--colour-map","host=red,problem=default,header=default:blink"])
            self.assertEqual(a.colour_map["host"],0xFF0000)
            self.assertNotIn("problem",a.colour_map)
            self.assertNotIn("header",a.colour_map)
            self.assertTrue(a.blink_map["header"])
            self.assertEqual(a.colour_map["time-left"],0x00FFFF)
        for key in keys:
            self.assertEqual(zpm.map_style(key),"")
        self.assertEqual(zpm.map_style("host",blink_overrides={"host":True}),"\x1b[5m")

    def test_time_left_colour_categories_and_exact_ranges(self):
        now=1800000000
        def style(seconds,args=(),theme="dark",stage=None,status="suppressed"):
            row={"status":status,"suppress_until":0 if seconds=="Permanent" else
                 None if seconds=="Unknown" else now+seconds}
            if stage:
                row.update(suppression_change_stage=stage,new_suppress_until=now+7200)
            a=zpm.parse(list(args))
            return zpm.time_left_style(row,now,theme,a.colour_map,a.blink_map,a.background_map,a.time_left_ranges)
        for theme in ("dark","light"):
            for seconds,category in ((86400,"days"),(86399,"hours"),(3600,"hours"),(3599,"minutes"),
                                     (1,"minutes"),(0,"expired"),(-1,"expired"),("Permanent","permanent"),("Unknown","unknown")):
                with self.subTest(theme=theme,seconds=seconds):
                    default=zpm.TIME_LEFT_PALETTES[theme].get("time-left-"+category)
                    self.assertEqual(style(seconds,theme=theme),zpm.label_style(default))
                    self.assertEqual(style(seconds,["--colour-map","time-left=cyan"]),zpm.label_style(0x00FFFF))
        args=["--colour-map","time-left=cyan/black:blink,time-left-hours=orange,"
              "time-left-minutes=yellow:steady,time-left[0..1h]=red/blue:blink,time-left[1h..1d]=green"]
        # 3599 seconds renders as 60m but uses the range below 1h, not hours.
        self.assertEqual(style(3599,args),zpm.label_style(0xFF0000,True,0x0000FF))
        self.assertEqual(style(3600,args),zpm.label_style(0x00FF00,True,0x000000))
        self.assertEqual(style(86399,args),zpm.label_style(0x00FF00,True,0x000000))
        self.assertEqual(style(86400,args),zpm.label_style(0x00FFFF,True,0x000000))
        for special in (0,-1,"Permanent","Unknown"):
            self.assertEqual(style(special,args),zpm.label_style(0x00FFFF,True,0x000000))
        self.assertEqual(style(60,args,status="active"),"")
        self.assertEqual(style(60,args,stage="verified"),zpm.label_style(0x00FF00,True,0x000000))
        self.assertEqual(style(60,args,stage="unsuppress_accepted"),zpm.label_style(0x00FFFF,True,0x000000))

    def test_time_left_range_precedence_reset_validation_and_completion(self):
        key="time-left[0..1h]"; other="time-left[30m..2h]"
        with patch.dict(os.environ,{"ZPM_COLOUR_MAP":key+"=red/blue:blink,"+other+"=green"}):
            a=zpm.parse(["--colour-map","time-left[0..60m]=-/yellow"])
            self.assertEqual([r[0] for r in a.time_left_ranges],[other,key])
            self.assertEqual(a.colour_map[key],0xFF0000)
            self.assertEqual(a.background_map[key],0xFFFF00)
            self.assertTrue(a.blink_map[key])
            row={"status":"suppressed","suppress_until":1800003599}
            self.assertEqual(zpm.time_left_style(row,1800000000,"dark",a.colour_map,a.blink_map,a.background_map,a.time_left_ranges),zpm.label_style(0xFF0000,True,0xFFFF00))
            a=zpm.parse(["--colour-map",key+"=default"])
            self.assertEqual([r[0] for r in a.time_left_ranges],[other])
            for reset in ("*=default","time-left*=default","time-left[*]=default","regex:^time-left=default"):
                a=zpm.parse(["--colour-map",reset]);self.assertFalse(a.time_left_ranges)
                self.assertNotIn(key,a.colour_map);self.assertNotIn(key,a.background_map);self.assertNotIn(key,a.blink_map)
            a=zpm.parse(["--colour-map","*=default,time-left[7d..]=orange"])
            self.assertEqual(a.time_left_ranges,(("time-left[7d..]",604800,None),))
        a=zpm.parse(["--colour-map","time-left[..1h]=red,time-left[30m..2h]=blue,time-left[0..60m]=yellow"])
        self.assertEqual([r[0] for r in a.time_left_ranges],[other,key]);self.assertEqual(a.colour_map[key],0xFFFF00)
        for invalid in ("time-left[1h..1h]","time-left[2h..1h]","time-left[..]","time-left[0..0]",
                        "time-left[bad..1h]","time-left[-1..1h]","time-left[0..1h","time-left[0..4000d]"):
            with self.subTest(invalid=invalid),contextlib.redirect_stderr(io.StringIO()),self.assertRaises(SystemExit):
                zpm.parse(["--demo","--colour-map",invalid+"=red"])
        self.assertEqual(zpm.completion_candidates(["--colour-map"],"time-left-min"),["time-left-minutes="])
        self.assertEqual(zpm.completion_candidates(["--colour-map"],key),[key+"="])
        self.assertEqual(zpm.completion_candidates(["--colour-map"],key+"=re"),[key+"=red"])
        self.assertEqual(zpm.completion_candidates(["--colour-map"],key+"=red:bl"),[key+"=red:blink"])

    def test_time_left_range_colours_in_report_and_pager(self):
        @contextlib.contextmanager
        def fake_colour(stream,enabled):
            yield enabled
        args=["--demo","--colour-map","time-left-days=cyan,time-left-hours=amber,time-left-minutes=green,"
              "time-left-permanent=grey,time-left[1d..7d]=white/blue,time-left[0..1h]=red:blink"]
        expected=[(zpm.label_style(0xFFFFFF,False,0x0000FF),"3d"),
                  (zpm.label_style(0xFFBF00),"7h"),(zpm.label_style(0xFF0000,True),"25m"),
                  (zpm.label_style(0x808080),"Permanent"),(zpm.label_style(0xFFBF00),"1h")]
        with patch.object(zpm,"report_colour",side_effect=fake_colour),patch.object(zpm.time,"time",return_value=1800000000):
            code,out,_,_=self.capture(args);self.assertEqual(code,0)
            for sgr,label in expected:self.assertIn(sgr+label+zpm.SGR_RESET,out)
            _,plain,_,_=self.capture([*args,"--no-colour"])
            self.assertEqual(zpm.SGR_PATTERN.sub("",out),plain)
            for flag in ("--raw","--json"):
                _,text,err,_=self.capture([*args,flag]);self.assertNotIn("\x1b",text+err)
            with patch.object(zpm,"console_columns",return_value=45):
                _,narrow,_,_=self.capture(args)
                for sgr,label in expected:self.assertIn(sgr+label+zpm.SGR_RESET,narrow)
            with patch.object(zpm,"interactive_terminal",return_value=True),patch("shutil.get_terminal_size",return_value=os.terminal_size((120,8))),patch.object(zpm,"interactive_pager") as pager:
                self.capture(args);pager.assert_called_once()
                for sgr,label in expected:self.assertIn(sgr+label+zpm.SGR_RESET,pager.call_args.args[0])

    def test_custom_blink_map_defaults_precedence_and_validation(self):
        self.assertEqual(zpm.parse([]).blink_map,{})
        with patch.dict(os.environ,{"ZPM_COLOUR_MAP":"active=red:blink,resolved=default:steady,high=orange:blink"}):
            a=zpm.parse(["--colour-map","active=default:steady,resolved=green:blink"])
            self.assertEqual(a.colour_map,{"resolved":0x00FF00,"high":0xFFA500})
            self.assertEqual(a.blink_map,{"active":False,"resolved":True,"high":True})
            a=zpm.parse(["--colour-map","active=blue,resolved=default"])
            self.assertEqual(a.blink_map,{"high":True})
        for value in ("red:","red:fast","red:blink:steady",":blink","default:bad"):
            with self.subTest(value=value),contextlib.redirect_stderr(io.StringIO()),self.assertRaises(SystemExit):
                zpm.parse(["--colour-map","active="+value])
        self.assertEqual(zpm.completion_candidates(["--colour-map"],"active=red:bl"),["active=red:blink"])
        self.assertEqual(zpm.completion_candidates(["--colour-map"],"active=red:"),["active=red:blink","active=red:steady","active=red:default","active=red:-"])
        self.assertEqual(zpm.completion_candidates(["--colour-map"],"resolved=default:st"),["resolved=default:steady"])

    def test_blink_overrides_in_report_and_pager(self):
        f=FakeRpc()
        f.add_resolved("20","1200","nas1",2,0,recent=True)
        @contextlib.contextmanager
        def fake_colour(stream,enabled):
            yield enabled
        args=["--status","active,suppressed,resolved","--colour-theme","dark","--colour-map","active=red:blink,resolved=default:steady,high=default:blink"]
        active=zpm.label_style(0xFF0000,True)+"active"+zpm.SGR_RESET
        resolved=zpm.label_style(zpm.STATUS_PALETTE["resolved"],False)+"resolved"+zpm.SGR_RESET
        high=zpm.label_style(zpm.SEVERITY_PALETTE["High"],True)+"High"+zpm.SGR_RESET
        with patch.object(zpm,"report_colour",side_effect=fake_colour):
            code,out,err,_=self.capture(args,f)
            self.assertEqual(code,0)
            for label in (active,resolved,high):
                self.assertIn(label,out)
            self.assertNotIn(zpm.label_style(zpm.STATUS_PALETTE["resolved"],True)+"resolved",out)
            code,plain,err,_=self.capture([*args,"--no-colour"],f)
            self.assertEqual(zpm.SGR_PATTERN.sub("",out),plain)
            for flag in ("--raw","--json"):
                code,out,err,_=self.capture([*args,flag],f)
                self.assertNotIn("\x1b",out+err)
            with patch.object(zpm,"interactive_terminal",return_value=True), \
                 patch("shutil.get_terminal_size",return_value=os.terminal_size((120,6))), \
                 patch.object(zpm,"interactive_pager") as pager:
                code,out,err,_=self.capture(args,f)
            pager.assert_called_once()
            for label in (active,resolved,high):
                self.assertIn(label,pager.call_args.args[0])

    def test_custom_foreground_map_includes_resolved_blink(self):
        f=FakeRpc()
        f.add_resolved("20","1200","nas1",2,0,recent=True)
        @contextlib.contextmanager
        def fake_colour(stream,enabled):
            yield enabled
        args=["--status","active,suppressed,resolved","--colour-theme","light","--colour-map","active=#ABCDEF,resolved=008800,high=000000"]
        with patch.object(zpm,"report_colour",side_effect=fake_colour),patch.dict(os.environ,{"ZPM_COLOUR_MAP":"warning=orange,active=red"}):
            code,out,err,_=self.capture(args,f)
            self.assertEqual(code,0)
            self.assertIn(zpm.label_style(0xABCDEF)+"active",out)
            self.assertIn(zpm.label_style(0x008800,True)+"resolved",out)
            self.assertIn(zpm.label_style(0)+"High",out)
            self.assertIn(zpm.label_style(0xFFA500)+"Warning",out)
            self.assertNotIn(";48;2;",out)
            code,plain,err,_=self.capture([*args,"--no-colour"],f)
        self.assertEqual(zpm.SGR_PATTERN.sub("",out),plain)

    def test_custom_report_fields_in_table_compact_records_and_pager(self):
        @contextlib.contextmanager
        def fake_colour(stream,enabled):
            yield enabled
        keys=["event-id","time","time-left","host","problem","header","separator","banner","scope","summary"]
        overrides={key:0x123400+i for i,key in enumerate(keys)}
        palette=",".join(f"{key}={rgb:06x}" for key,rgb in overrides.items())
        args=["--demo","--colour-map",palette]
        expected={"event-id":"97000001","time-left":"Permanent","host":"demo-web01",
                  "problem":"HTTP response time is too high","header":"Event ID","separator":"|",
                  "banner":"Zabbix Problem Manager CLI","scope":"Showing:","summary":"Matched: 13"}
        with patch.object(zpm,"report_colour",side_effect=fake_colour), patch.object(zpm.time,"time",return_value=1800000000):
            code,out,err,_=self.capture(args)
            self.assertEqual(code,0)
            for key,text in expected.items():
                self.assertIn(zpm.label_style(overrides[key])+text,out)
            self.assertRegex(out,re.escape(zpm.label_style(overrides["time"]))+r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}Z")
            _,plain,_,_=self.capture([*args,"--no-colour"])
            self.assertEqual(zpm.SGR_PATTERN.sub("",out),plain)
            for flag in ("--raw","--json"):
                _,output,errors,_=self.capture([*args,flag])
                self.assertNotIn("\x1b",output+errors)
            with patch.object(zpm,"console_columns",return_value=45):
                _,narrow,_,_=self.capture(args)
                _,narrow_plain,_,_=self.capture([*args,"--no-colour"])
                self.assertEqual(zpm.SGR_PATTERN.sub("",narrow),narrow_plain)
                self.assertIn(zpm.label_style(overrides["header"])+"Time (UTC)",narrow)
                self.assertIn(zpm.label_style(overrides["separator"])+":",narrow)
            with patch.object(zpm,"interactive_terminal",return_value=True), patch("shutil.get_terminal_size",return_value=os.terminal_size((120,8))), patch.object(zpm,"interactive_pager") as pager:
                self.capture(args)
                pager.assert_called_once()
                for key,text in expected.items():
                    # The narrower paged table can abbreviate descriptions;
                    # their custom style must survive the normal clipping.
                    self.assertIn(zpm.label_style(overrides[key])+(text[:10] if key=="problem" else text),pager.call_args.args[0])

    def test_custom_action_outcome_and_diagnostic_colours(self):
        @contextlib.contextmanager
        def fake_colour(stream,enabled):
            yield enabled
        palette="outcome=cyan,detail=purple,warning-message=yellow,error-message=red,summary=green"
        with patch.object(zpm,"report_colour",side_effect=fake_colour):
            args=["--demo","--problem","*DNSSEC*","--change-suppression-duration","--duration","1h","--dry-run","--colour-map",palette]
            code,out,err,_=self.capture(args)
            self.assertEqual(code,0)
            self.assertIn(zpm.label_style(0x00FFFF)+"planned",out)
            self.assertIn(zpm.label_style(0xFFFF00)+"WARNING: Demo:",out)
            self.assertIn(zpm.label_style(0x00FF00)+"Eligible:",out)
            _,out,_,_=self.capture(["--close","--event-id","19","--dry-run","--colour-map",palette])
            self.assertIn(zpm.label_style(0x800080)+"Event or trigger is inaccessible",out)
            args=["--close","--all","--max-actions","1","--yes","--colour-map",palette]
            out,err=io.StringIO(),io.StringIO()
            with contextlib.redirect_stdout(out),contextlib.redirect_stderr(err),patch.object(err,"isatty",return_value=True):
                code=zpm.main(args,rpc=FakeRpc())
            self.assertEqual(code,zpm.LIMIT_EXCEEDED)
            self.assertIn(zpm.label_style(0xFF0000)+"ERROR:",err.getvalue())
            _,_,redirected,_=self.capture(args)
            self.assertIn("ERROR:",redirected)
            self.assertNotIn("\x1b",redirected)

    def test_colour_theme_selection_and_completion(self):
        self.assertEqual(zpm.parse([]).colour_theme,"auto")
        self.assertEqual(zpm.resolve_colour_theme("auto"),"dark")
        for hint,expected in [("15;0","dark"),("0;15","light"),("15;default","dark"),
                              ("0;231","light"),("15;16","dark"),("0;255","light"),
                              ("15;232","dark"),("0;999","dark")]:
            with self.subTest(hint=hint),patch.dict(os.environ,{"COLORFGBG":hint}):
                self.assertEqual(zpm.resolve_colour_theme("auto"),expected)
                self.assertEqual(zpm.resolve_colour_theme("light"),"light")
                self.assertEqual(zpm.resolve_colour_theme("dark"),"dark")
        with patch.dict(os.environ,{"ZPM_COLOUR_THEME":"light"}):
            self.assertEqual(zpm.parse([]).colour_theme,"light")
            self.assertEqual(zpm.parse(["--colour-theme","dark"]).colour_theme,"dark")
        with patch.dict(os.environ,{"ZPM_COLOUR_THEME":"unknown"}),contextlib.redirect_stderr(io.StringIO()),self.assertRaises(SystemExit):
            zpm.parse([])
        self.assertEqual(zpm.completion_candidates(["--colour-theme"],"l"),["light"])

    def test_light_theme_text_only_and_resolved_blink(self):
        f=FakeRpc()
        f.add_resolved("20","1200","nas1",2,0,recent=True)
        @contextlib.contextmanager
        def fake_colour(stream,enabled):
            yield enabled
        with patch.object(zpm,"report_colour",side_effect=fake_colour),patch.dict(os.environ,{"COLORFGBG":"0;15"}):
            code,light,err,_=self.capture(["--status","active,suppressed,resolved"],f)
            code,dark,err,_=self.capture(["--status","active,suppressed,resolved","--colour-theme","dark"],f)
        self.assertEqual(zpm.SGR_PATTERN.sub("",light),zpm.SGR_PATTERN.sub("",dark))
        self.assertIn(zpm.label_style(zpm.LIGHT_SEVERITY_PALETTE["High"])+"High",light)
        self.assertIn(zpm.label_style(zpm.LIGHT_STATUS_PALETTE["resolved"],True)+"resolved",light)
        self.assertNotEqual(light,dark)
        self.assertNotIn(";48;2;",light+dark)
        # Every non-reset SGR is foreground-only, with optional slow blink.
        for code in zpm.SGR_PATTERN.findall(light+dark):
            self.assertTrue(code==zpm.SGR_RESET or re.fullmatch(r"\x1b\[(?:5;)?38;2;[0-9]+;[0-9]+;[0-9]+m",code))

    def test_report_base_colours_environment_validation_and_completion(self):
        a=zpm.parse([])
        self.assertIsNone(a.foreground)
        self.assertIsNone(a.background)
        with patch.dict(os.environ,{"ZPM_FOREGROUND":"red","ZPM_BACKGROUND":"#00FF00"}):
            a=zpm.parse([])
            self.assertEqual((a.foreground,a.background),(0xFF0000,0x00FF00))
            a=zpm.parse(["--background","black","--foreground","default"])
            self.assertEqual((a.foreground,a.background),(None,0))
        with patch.dict(os.environ,{"ZPM_BACKGROUND":"invalid"}):
            with contextlib.redirect_stderr(io.StringIO()) as err,self.assertRaises(SystemExit):
                zpm.parse([])
            self.assertIn("ZPM_BACKGROUND",err.getvalue())
            self.assertIsNone(zpm.parse(["--background","default"]).background)
        for flag,value in (("--foreground","red:blink"),("--background","#abc"),("--background","not-a-colour")):
            with self.subTest(flag=flag,value=value),contextlib.redirect_stderr(io.StringIO()),self.assertRaises(SystemExit):
                zpm.parse([flag,value])
        self.assertEqual(zpm.completion_candidates(["--background"],"gr"),["green","grey","gray"])
        self.assertEqual(zpm.completion_candidates([],"--foreground=def"),["--foreground=default"])
        self.assertEqual(zpm.resolve_colour_theme("auto",0xFFFFFF),"light")
        self.assertEqual(zpm.resolve_colour_theme("auto",0),"dark")
        self.assertEqual(zpm.resolve_colour_theme("dark",0xFFFFFF),"dark")

    def test_report_base_colours_preserve_cell_styles_and_reset(self):
        fg,bg=0xFF0000,0x00FF00
        base=zpm.report_base_style(fg,bg)
        self.assertEqual(base,"\x1b[38;2;255;0;0;48;2;0;255;0m")
        label=zpm.label_style(0x0000FF,True)
        line="A"+label+"B"+zpm.SGR_RESET+"C"
        painted=zpm.paint_report_line(line,8,fg,bg)
        self.assertEqual(painted,base+"A"+label+"B"+zpm.SGR_RESET+base+"C     "+zpm.SGR_RESET)
        self.assertEqual(zpm.terminal_width(painted),8)
        self.assertEqual(zpm.paint_report_line(line,8,None,None),line)
        self.assertEqual(zpm.terminal_width(zpm.paint_report_line(line,8,fg,None)),3)
        out=io.StringIO()
        zpm.write_report_text("A\nB\n",out,8,fg,bg)
        self.assertEqual(out.getvalue(),base+"A       "+zpm.SGR_RESET+"\n"+base+"B       "+zpm.SGR_RESET+"\n")

    def test_report_base_colours_output_and_plain_modes(self):
        @contextlib.contextmanager
        def fake_colour(stream,enabled):
            yield enabled
        args=["--demo","--no-pager","--background","00FF00","--foreground","FF0000","--colour-map","host=blue"]
        base=zpm.report_base_style(0xFF0000,0x00FF00)
        with patch.object(zpm,"report_colour",side_effect=fake_colour), \
             patch("shutil.get_terminal_size",return_value=os.terminal_size((121,40))), \
             patch.object(zpm,"console_columns",return_value=120), \
             patch.object(zpm.time,"time",return_value=1800000000):
            code,painted,err,_=self.capture(args)
            self.assertEqual(code,0)
            self.assertIn(zpm.label_style(0x0000FF)+"demo-web01"+zpm.SGR_RESET+base,painted)
            self.assertIn(zpm.label_style(zpm.LIGHT_SEVERITY_PALETTE["Warning"])+"Warning",painted)
            for line in painted.splitlines():
                self.assertTrue(line.startswith(base))
                self.assertTrue(line.endswith(zpm.SGR_RESET))
                self.assertLessEqual(zpm.terminal_width(line),120)
            code,plain,err,_=self.capture([*args,"--no-colour"])
            self.assertEqual([line.rstrip() for line in zpm.SGR_PATTERN.sub("",painted).splitlines()],plain.splitlines())
            for flag in ("--no-colour","--raw","--json"):
                code,out,err,_=self.capture([*args,flag])
                self.assertNotIn("\x1b",out+err)
        # A genuinely redirected stream must not get any escape sequences,
        # even when explicitly asked for report base colours.
        code,out,err,_=self.capture(args)
        self.assertEqual(code,0)
        self.assertNotIn("\x1b",out+err)

    def test_report_base_colours_confirmation_preview(self):
        @contextlib.contextmanager
        def fake_colour(stream,enabled):
            yield enabled
        base=zpm.report_base_style(0xFF0000,0x00FF00)
        seen=[]
        def cancel(prompt):
            seen.append(sys.stdout.getvalue())
            return "n"
        with patch.object(zpm,"report_colour",side_effect=fake_colour), \
             patch.object(zpm,"interactive_terminal",return_value=True), \
             patch("shutil.get_terminal_size",return_value=os.terminal_size((120,40))), \
             patch("builtins.input",side_effect=cancel) as requested:
            code,out,err,f=self.capture(["--close","--event-id","11","--foreground","red","--background","green"])
        requested.assert_called_once()
        self.assertFalse(f.writes)
        self.assertIn("PREVIEW",seen[0])
        self.assertTrue(seen[0].startswith(base))
        self.assertTrue(seen[0].endswith(zpm.SGR_RESET+"\n"))
        self.assertIn("Cancelled",out)

    def test_report_base_colours_pager_and_fallback(self):
        @contextlib.contextmanager
        def fake_colour(stream,enabled):
            yield enabled
        args=["--demo","--foreground","red","--background","green"]
        base=zpm.report_base_style(0xFF0000,0x00FF00)
        with patch.object(zpm,"report_colour",side_effect=fake_colour), \
             patch.object(zpm,"interactive_terminal",return_value=True), \
             patch("shutil.get_terminal_size",return_value=os.terminal_size((120,8))), \
             patch.object(zpm,"interactive_pager") as pager:
            code,out,err,_=self.capture(args)
            self.assertEqual(code,0)
            self.assertEqual(out,"")
            pager.assert_called_once()
            self.assertEqual(pager.call_args.kwargs,{"foreground":0xFF0000,"background":0x00FF00})
            self.assertNotIn(base,pager.call_args.args[0])
            pager.side_effect=OSError("VT unavailable")
            code,out,err,_=self.capture(args)
            self.assertTrue(out.startswith(base))
            self.assertTrue(out.endswith(zpm.SGR_RESET+"\n"))
        @contextlib.contextmanager
        def fake_terminal(*args):
            actions=iter(["down","quit"])
            yield lambda:next(actions)
        out=io.StringIO()
        with patch("zpm.help_terminal",side_effect=fake_terminal), \
             patch("shutil.get_terminal_size",return_value=os.terminal_size((25,5))):
            zpm.interactive_pager("header\n"+zpm.label_style(0xFFFFFF)+"X"*48+zpm.SGR_RESET,out,io.StringIO(),1,foreground=0xFF0000,background=0x00FF00)
        frames=out.getvalue().split("\x1b[2J\x1b[H")[1:]
        self.assertEqual(len(frames),2)
        for frame in frames:
            self.assertIn("\x1b[1;1H"+base+"header",frame)
            self.assertIn("\x1b[2;1H"+base+zpm.label_style(0xFFFFFF),frame)
        self.assertTrue(out.getvalue().endswith("\x1b[0m\x1b[?25h\x1b[?1049l"))

    def test_colour_map_preserve_component_precedence(self):
        def high(a):
            return a.colour_map.get("high"), a.background_map.get("high"), a.blink_map.get("high")
        with patch.dict(os.environ,{"ZPM_COLOUR_MAP":"high=white/blue:blink"}):
            for assignment,expected in (
                ("high=-/yellow",(0xFFFFFF,0xFFFF00,True)),
                ("high=red/-",(0xFF0000,0x0000FF,True)),
                ("high=-/-:steady",(0xFFFFFF,0x0000FF,False)),
                ("high=-/-:default",(0xFFFFFF,0x0000FF,None)),
                ("high=-/default",(0xFFFFFF,None,True)),
                ("high=default/-",(None,0x0000FF,True)),
                ("high=-",(0xFFFFFF,0x0000FF,True)),
                ("high=-:steady",(0xFFFFFF,0x0000FF,False)),
                ("high=black:-",(0,0x0000FF,True)),
                ("high=white/red:-",(0xFFFFFF,0xFF0000,True)),
                ("high=default",(None,None,None)),
                ("high=red",(0xFF0000,None,None)),
                ("high=white/red",(0xFFFFFF,0xFF0000,None)),
            ):
                with self.subTest(assignment=assignment):
                    self.assertEqual(high(zpm.parse(["--colour-map",assignment])),expected)
        self.assertEqual(high(zpm.parse(["--colour-map","high=-/yellow"])),(None,0xFFFF00,None))
        self.assertEqual(high(zpm.parse(["--colour-map","high=-/-:blink"])),(None,None,True))

    def test_colour_map_preserve_wildcards_repeated_switches_and_validation(self):
        with patch.dict(os.environ,{"ZPM_COLOUR_MAP":"*=white/blue:blink,disabled*=grey/black:steady,disabled-host=default/-,high=-/red"}):
            a=zpm.parse(["--colour-map","regex:^disabled-.*=-/yellow","high=default/-","--colour-map","disabled-trigger=black/-:blink","high=-/-:default"])
            self.assertEqual(a.background_map["disabled-host"],0xFFFF00)
            self.assertNotIn("disabled-host",a.colour_map)
            self.assertFalse(a.blink_map["disabled-host"])
            self.assertEqual(a.colour_map["disabled-trigger"],0)
            self.assertEqual(a.background_map["disabled-trigger"],0xFFFF00)
            self.assertTrue(a.blink_map["disabled-trigger"])
            self.assertNotIn("high",a.colour_map)
            self.assertEqual(a.background_map["high"],0xFF0000)
            self.assertNotIn("high",a.blink_map)
        a=zpm.parse(["--colour-map","*=white/blue:blink,*=default,high=-/yellow"])
        self.assertEqual(a.background_map,{"high":0xFFFF00})
        self.assertFalse(a.colour_map or a.blink_map)
        with patch.dict(os.environ,{"ZPM_COLOUR_MAP":"high=invalid/blue:blink"}):
            a=zpm.parse(["--colour-map","high=red/-"])
            self.assertEqual(a.colour_map["high"],0xFF0000)
            self.assertEqual(a.background_map["high"],0x0000FF)
            self.assertTrue(a.blink_map["high"])
            with contextlib.redirect_stderr(io.StringIO()) as err,self.assertRaises(SystemExit):
                zpm.parse(["--colour-map","high=-/yellow"])
            self.assertIn("ZPM_COLOUR_MAP: high",err.getvalue())
        for value in ("high=-/", "high=/-", "high=-/blue:-:blink", "high=--/red", "high=white/--"):
            with self.subTest(value=value),contextlib.redirect_stderr(io.StringIO()),self.assertRaises(SystemExit):
                zpm.parse(["--colour-map",value])
        self.assertEqual(zpm.completion_candidates(["--colour-map"],"high=-/ye"),["high=-/yellow"])
        self.assertEqual(zpm.completion_candidates(["--colour-map"],"high=white/-:def"),["high=white/-:default"])
        self.assertEqual(zpm.completion_candidates(["--colour-map"],"high=white/-:-"),["high=white/-:-"])
        self.assertEqual(zpm.completion_candidates(["--colour-map"],"high=white/-"),["high=white/-"])

    def test_individual_background_parse_precedence_and_completion(self):
        self.assertEqual(zpm.parse([]).background_map,{})
        a=zpm.parse(["--colour-map","*=default/123456,warning=black/yellow,disabled*=grey/black:blink,disaster=white/red:steady"])
        self.assertEqual(len(a.background_map),len(zpm.COLOUR_KEYS))
        self.assertEqual(a.background_map["warning"],0xFFFF00)
        self.assertEqual(a.colour_map["warning"],0)
        self.assertTrue(a.blink_map["disabled-host"])
        self.assertFalse(a.blink_map["disaster"])
        self.assertEqual(a.background_map["disabled-host"],0)
        with patch.dict(os.environ,{"ZPM_COLOUR_MAP":"*=white/red:blink,warning=black/FFD54F"}):
            a=zpm.parse(["--colour-map","warning=yellow,regex:^disabled-.*=default/black:steady"])
            self.assertNotIn("warning",a.background_map)
            self.assertNotIn("warning",a.blink_map)
            self.assertEqual(a.background_map["disabled-item"],0)
            self.assertNotIn("disabled-item",a.colour_map)
            self.assertFalse(a.blink_map["disabled-item"])
            a=zpm.parse(["--colour-map","*=default"])
            self.assertFalse(a.background_map or a.colour_map or a.blink_map)
        a=zpm.parse(["--colour-map","warning=black/default,high=default/red:steady"])
        self.assertEqual(a.background_map,{"high":0xFF0000})
        self.assertEqual(a.colour_map,{"warning":0})
        for value in ("warning=black/", "warning=/red", "warning=red/blue/green", "warning=red/invalid", "warning=red/blue:fast"):
            with self.subTest(value=value),contextlib.redirect_stderr(io.StringIO()),self.assertRaises(SystemExit):
                zpm.parse(["--colour-map",value])
        self.assertEqual(zpm.completion_candidates(["--colour-map"],"warning=black/ye"),["warning=black/yellow"])
        self.assertEqual(zpm.completion_candidates(["--colour-map"],"warning=black/yellow:bl"),["warning=black/yellow:blink"])
        self.assertEqual(zpm.completion_candidates(["--colour-map"],"warning=black/yellow,high=white/re"),["warning=black/yellow,high=white/red"])

    def test_individual_background_render_all_keys_and_write_diagnostics(self):
        @contextlib.contextmanager
        def fake_colour(stream,enabled):
            yield enabled
        palette="*=white/123456:steady"
        style=zpm.label_style(0xFFFFFF,False,0x123456)
        self.assertEqual(style,"\x1b[38;2;255;255;255;48;2;18;52;86m")
        with patch.object(zpm,"report_colour",side_effect=fake_colour),patch.object(zpm.time,"time",return_value=1800000000):
            args=["--demo","--colour-map",palette]
            code,out,err,_=self.capture(args)
            self.assertEqual(code,0)
            for text in (*zpm.STATUSES,*zpm.SEVERITIES,"97000001","Permanent","demo-web01","HTTP response time is too high","Event ID","|","Zabbix Problem Manager CLI","Showing:","Matched: 13"):
                self.assertIn(style+text,out)
            _,plain,_,_=self.capture([*args,"--no-colour"])
            self.assertEqual(zpm.SGR_PATTERN.sub("",out),plain)
            for flag in ("--raw","--json","--no-colour"):
                _,out,err,_=self.capture([*args,flag])
                self.assertNotIn("\x1b",out+err)
            _,out,_,_=self.capture(["--demo","--problem","*DNSSEC*","--change-suppression-duration","--duration","1h","--dry-run","--colour-map",palette])
            self.assertIn(style+"planned",out)
            self.assertIn(style+"WARNING: Demo:",out)
            _,out,_,_=self.capture(["--close","--event-id","19","--dry-run","--colour-map",palette])
            self.assertIn(style+"Event or trigger is inaccessible",out)
            out,err=io.StringIO(),io.StringIO()
            with contextlib.redirect_stdout(out),contextlib.redirect_stderr(err),patch.object(err,"isatty",return_value=True):
                code=zpm.main(["--close","--all","--max-actions","1","--yes","--colour-map",palette],rpc=FakeRpc())
            self.assertEqual(code,zpm.LIMIT_EXCEEDED)
            self.assertIn(style+"ERROR:",err.getvalue())
        _,out,err,_=self.capture(["--demo","--colour-map",palette])
        self.assertNotIn("\x1b",out+err)

    def test_individual_background_preserves_base_narrow_rows_and_pager(self):
        @contextlib.contextmanager
        def fake_colour(stream,enabled):
            yield enabled
        base=zpm.report_base_style(0xABCDEF,0x012456)
        style=zpm.label_style(0,False,0xFFFF00)
        bg_only=zpm.label_style(None,False,0)
        self.assertEqual(bg_only,"\x1b[48;2;0;0;0m")
        line=style+"ABCDEFG"+zpm.SGR_RESET+" xyz"
        for wrapped in zpm.pager_lines(line,4):
            painted=zpm.paint_report_line(wrapped,4,0xABCDEF,0x012456)
            self.assertTrue(painted.startswith(base))
            self.assertTrue(painted.endswith(zpm.SGR_RESET))
            self.assertEqual(zpm.terminal_width(painted),4)
        args=["--demo","--foreground","ABCDEF","--background","012456","--colour-map","warning=black/yellow,header=default/black:steady"]
        with patch.object(zpm,"report_colour",side_effect=fake_colour),patch("shutil.get_terminal_size",return_value=os.terminal_size((50,40))):
            _,out,_,_=self.capture([*args,"--no-pager"])
            self.assertIn(style+"Warning"+zpm.SGR_RESET+base,out)
            self.assertIn(bg_only+"Status",out)
        with patch.object(zpm,"report_colour",side_effect=fake_colour),patch.object(zpm,"interactive_terminal",return_value=True),patch("shutil.get_terminal_size",return_value=os.terminal_size((120,8))),patch.object(zpm,"interactive_pager") as pager:
            _,out,_,_=self.capture(args)
            self.assertEqual(out,"")
            self.assertIn(style+"Warning",pager.call_args.args[0])
            self.assertEqual(pager.call_args.kwargs,{"foreground":0xABCDEF,"background":0x012456})

    def test_new_default_palette_and_disaster_blink(self):
        expected = {"Warning":0xFFD54F, "Average":0xFF9838, "High":0xFF0000, "Disaster":0xFF0000}
        self.assertEqual({k:zpm.SEVERITY_PALETTE[k] for k in expected}, expected)
        for key in ("suppressed", "acknowledged"):
            self.assertEqual(zpm.STATUS_PALETTE[key], 0xA3B8CE)
        for key in ("disabled-trigger", "disabled-host", "disabled-item"):
            self.assertEqual(zpm.STATUS_PALETTE[key], 0x849BB5)
        self.assertEqual(zpm.STATUS_PALETTE["closed"], 0x71849C)
        self.assertEqual(zpm.STATUS_PALETTE["active"], 0xFF0000)
        headers=("Status", "Severity")
        row={"status":"resolved", "severity_name":"Disaster"}
        for theme,palette in (("dark",zpm.SEVERITY_PALETTE),("light",zpm.LIGHT_SEVERITY_PALETTE)):
            with self.subTest(theme=theme):
                default=zpm.cell_styles(row,headers,theme)
                self.assertTrue(default[0].startswith("\x1b[5;"))
                self.assertEqual(default[1],zpm.label_style(palette["Disaster"],True))
                steady=zpm.cell_styles(row,headers,theme,blink_overrides={"disaster":False})
                self.assertEqual(steady[1],zpm.label_style(palette["Disaster"],False))
                custom=zpm.cell_styles(row,headers,theme,overrides={"disaster":0x123456})
                self.assertEqual(custom[1],zpm.label_style(0x123456,True))

    def test_colour_picker_embedded_data_matches_cli(self):
        # The standalone page embeds its data for offline use. Detect drift
        # between the browser editor and future CLI releases in normal tests.
        html=Path(zpm.__file__).with_name("zpm-colour-picker.html").read_text(encoding="utf-8")
        data=json.loads(re.search(r'<script id="zpm-data" type="application/json">(.*?)</script>',html,re.S).group(1))
        self.assertEqual(data["version"],zpm.VERSION)
        self.assertEqual(data["keys"],list(zpm.COLOUR_KEYS))
        self.assertEqual([k for group in data["groups"].values() for k in group],list(zpm.COLOUR_KEYS))
        self.assertEqual(set(data["blink"]),zpm.DEFAULT_BLINK_KEYS)
        for theme,status,severity in (("dark",zpm.STATUS_PALETTE,zpm.SEVERITY_PALETTE),("light",zpm.LIGHT_STATUS_PALETTE,zpm.LIGHT_SEVERITY_PALETTE)):
            self.assertEqual(data["themes"][theme],{**{k:f"{v:06X}" for k,v in status.items()},**{zpm.colour_key(k):f"{v:06X}" for k,v in severity.items()}})
        self.assertEqual(data["named"],{k:f"{v:06X}" for k,v in zpm.NAMED_COLOURS.items()})
        self.assertEqual(data["timeLeftThemes"],{theme:{k:f"{v:06X}" for k,v in palette.items()}
                                                for theme,palette in zpm.TIME_LEFT_PALETTES.items()})
        self.assertEqual(len(data["rows"]),len(zpm.DemoRpc.FIXTURES))
        for i,(r,fixture) in enumerate(zip(data["rows"],zpm.DemoRpc.FIXTURES),1):
            host,description,severity,status,age,extra=fixture
            self.assertEqual((r["id"],r["host"],r["description"],r["severity"],r["severityKey"],r["status"],r["age"],r["extra"]),(str(97000000+i),host,description,zpm.SEVERITIES[severity],zpm.colour_key(zpm.SEVERITIES[severity]),status,age,extra))
        self.assertEqual({r["status"] for r in data["rows"]},set(zpm.STATUSES))
        self.assertEqual({r["severity"] for r in data["rows"]},set(zpm.SEVERITIES))

    def test_coloured_table_layout_and_blink(self):
        f=FakeRpc()
        f.add_resolved("20","1200","nas1",2,0,recent=True)
        args=["--status","active,suppressed,resolved"]
        @contextlib.contextmanager
        def fake_colour(stream,enabled):
            yield enabled
        with patch.object(zpm,"report_colour",side_effect=fake_colour):
            code,colour,err,_=self.capture(args,f)
            code,plain,err,_=self.capture([*args,"--no-colour"],f)
        self.assertEqual(code,0)
        self.assertEqual(zpm.SGR_PATTERN.sub("",colour),plain)
        resolved=zpm.label_style(zpm.STATUS_PALETTE["resolved"],True)
        self.assertIn(resolved+"resolved"+zpm.SGR_RESET,colour)
        self.assertTrue(resolved.startswith("\x1b[5;"))
        self.assertIn(zpm.label_style(zpm.STATUS_PALETTE["active"])+"active"+zpm.SGR_RESET,colour)
        self.assertIn(zpm.label_style(zpm.SEVERITY_PALETTE["High"])+"High"+zpm.SGR_RESET,colour)
        self.assertIn(zpm.label_style(zpm.SEVERITY_PALETTE["Warning"])+"Warning"+zpm.SGR_RESET,colour)
        for a,b in zip(colour.splitlines(),plain.splitlines()):
            self.assertEqual(zpm.terminal_width(a),zpm.terminal_width(b))
        self.assertEqual(colour.count("\x1b[5;"),1)

    def test_colour_never_leaks_into_machine_or_redirected_output(self):
        for args in (["--colour"],["--colour","--raw"],["--colour","--json"]):
            code,out,err,_=self.capture(args)
            self.assertEqual(code,0)
            self.assertNotIn("\x1b",out+err)
        @contextlib.contextmanager
        def fake_colour(stream,enabled):
            yield enabled
        with patch.object(zpm,"report_colour",side_effect=fake_colour):
            for args in (["--colour","--raw"],["--colour","--json"]):
                code,out,err,_=self.capture(args)
                self.assertEqual(code,0)
                self.assertNotIn("\x1b",out+err)

    def test_colour_wrapping_keeps_each_line_independently_styled(self):
        style=zpm.label_style(zpm.STATUS_PALETTE["resolved"],True)
        text="AB"+style+"resolved"+zpm.SGR_RESET+"漢X"
        lines=zpm.pager_lines(text,5)
        self.assertEqual("".join(zpm.SGR_PATTERN.sub("",line) for line in lines),"ABresolved漢X")
        self.assertTrue(all(zpm.terminal_width(line)<=5 for line in lines))
        self.assertTrue(lines[0].endswith(zpm.SGR_RESET))
        self.assertTrue(lines[1].startswith(style))
        self.assertTrue(lines[1].endswith(zpm.SGR_RESET))
        self.assertTrue(lines[2].startswith("漢"))
        self.assertEqual(zpm.pager_lines(text,80),[text])

    def test_coloured_pager_retains_fixed_headers_and_visible_width(self):
        f=FakeRpc()
        @contextlib.contextmanager
        def fake_colour(stream,enabled):
            yield enabled
        with patch.object(zpm,"report_colour",side_effect=fake_colour), \
             patch.object(zpm,"interactive_terminal",return_value=True), \
             patch("shutil.get_terminal_size",return_value=os.terminal_size((120,8))), \
             patch.object(zpm,"interactive_pager") as pager:
            code,out,err,_=self.capture([],f)
        self.assertEqual(code,0)
        self.assertEqual(out,"")
        pager.assert_called_once()
        text=pager.call_args.args[0]
        self.assertIn("\x1b[38;2;",text)
        fixed,lines=zpm.pager_sections(text,119,8,pager.call_args.args[3])
        self.assertEqual(len(fixed),4)
        self.assertTrue(all(zpm.terminal_width(line)<=119 for line in fixed+lines))
        self.assertTrue(any("\x1b[38;2;" in line for line in lines))

    def test_compact_coloured_record_and_unsupported_terminal(self):
        @contextlib.contextmanager
        def fake_colour(stream,enabled):
            yield enabled
        with patch.object(zpm,"report_colour",side_effect=fake_colour),patch.object(zpm,"console_columns",return_value=50):
            code,out,err,_=self.capture(["--event-id","11"])
        self.assertEqual(code,0)
        self.assertIn("Status: "+zpm.label_style(zpm.STATUS_PALETTE["active"])+"active"+zpm.SGR_RESET,out)
        self.assertIn("Severity: "+zpm.label_style(zpm.SEVERITY_PALETTE["High"])+"High"+zpm.SGR_RESET,out)
        class Terminal(io.StringIO):
            def isatty(self): return True
        with patch.dict(os.environ,{"TERM":"dumb"}),zpm.report_colour(Terminal(),True) as enabled:
            self.assertFalse(enabled)
        with zpm.report_colour(io.StringIO(),True) as enabled:
            self.assertFalse(enabled)
        with patch.object(zpm.os,"name","nt"),patch.dict(os.environ,{"TERM":"xterm"}), \
             patch.object(zpm,"windows_vt_output",side_effect=OSError("VT unsupported")), \
             zpm.report_colour(Terminal(),True) as enabled:
            self.assertFalse(enabled)

    def test_long_interactive_list_uses_pager_with_fixed_heading(self):
        f=FakeRpc()
        with patch.object(zpm,"interactive_terminal",return_value=True), \
             patch("shutil.get_terminal_size",return_value=os.terminal_size((120,8))), \
             patch.object(zpm,"interactive_pager") as pager:
            code,out,err,_=self.capture([],f)
        self.assertEqual(code,0)
        self.assertEqual(out,"")
        self.assertEqual(err,"")
        pager.assert_called_once()
        text,stream,input_stream,fixed_count=pager.call_args.args
        lines=text.splitlines()
        self.assertEqual(fixed_count,4)
        self.assertTrue(lines[fixed_count-2].startswith("Event ID"))
        self.assertTrue(lines[fixed_count-1].startswith("---"))
        self.assertIn("Matched: 9",text)
        self.assertFalse(f.writes)

    def test_pager_bypassed_for_short_lists_redirected_output_and_write_reports(self):
        with patch.object(zpm,"interactive_pager") as pager, \
             patch.object(zpm,"interactive_terminal",return_value=True), \
             patch("shutil.get_terminal_size",return_value=os.terminal_size((120,30))):
            code,out,err,_=self.capture(["--event-id","11"])
            self.assertEqual(code,0)
            self.assertIn("Matched: 1",out)
            pager.assert_not_called()
        with patch.object(zpm,"interactive_pager") as pager, \
             patch("shutil.get_terminal_size",return_value=os.terminal_size((120,5))):
            code,out,err,_=self.capture([])
            self.assertIn("Matched: 9",out)
            pager.assert_not_called()
        with patch.object(zpm,"interactive_pager") as pager, \
             patch.object(zpm,"interactive_terminal",return_value=True), \
             patch("shutil.get_terminal_size",return_value=os.terminal_size((120,5))):
            for args in (["--raw"],["--json"],["--close","--event-id","11","--dry-run"]):
                with self.subTest(args=args):
                    code,out,err,f=self.capture(args)
                    self.assertEqual(code,0)
                    self.assertFalse(f.writes)
            pager.assert_not_called()

    def test_pager_environment_precedence_and_unsupported_terminal_fallback(self):
        self.assertTrue(zpm.parse([]).pager)
        with patch.dict(os.environ,{"ZPM_PAGER":"0"}):
            self.assertFalse(zpm.parse([]).pager)
            self.assertTrue(zpm.parse(["--pager"]).pager)
        with patch.dict(os.environ,{"ZPM_PAGER":"1"}):
            self.assertFalse(zpm.parse(["--no-pager"]).pager)
        with patch.dict(os.environ,{"ZPM_PAGER":"invalid"}):
            with contextlib.redirect_stderr(io.StringIO()) as err,self.assertRaises(SystemExit):
                zpm.parse([])
            self.assertIn("ZPM_PAGER",err.getvalue())
            self.assertTrue(zpm.parse(["--pager"]).pager)
        with patch.object(zpm,"interactive_terminal",return_value=True), \
             patch("shutil.get_terminal_size",return_value=os.terminal_size((120,5))), \
             patch.object(zpm,"interactive_pager") as pager:
            with patch.dict(os.environ,{"ZPM_PAGER":"0"}):
                code,out,err,_=self.capture([])
                self.assertIn("Matched: 9",out)
                pager.assert_not_called()
                code,out,err,_=self.capture(["--pager"])
                self.assertEqual(out,"")
                pager.assert_called_once()
            pager.reset_mock()
            code,out,err,_=self.capture(["--no-pager"])
            self.assertIn("Matched: 9",out)
            pager.assert_not_called()
            pager.side_effect=OSError("VT unavailable")
            code,out,err,_=self.capture([])
            self.assertEqual(code,0)
            self.assertIn("Matched: 9",out)
            pager.assert_called_once()

    def test_pager_pins_report_context_and_column_headers_when_scrolling(self):
        text="ZPM\nShowing: Active problems\nEvent ID | Problem\n---------+--------\n"+ "\n".join(f"row-{i}" for i in range(1,11))
        @contextlib.contextmanager
        def fake_terminal(*args):
            actions=iter(["page_down","end","home","quit"])
            yield lambda:next(actions)
        out=io.StringIO()
        with patch("zpm.help_terminal",side_effect=fake_terminal), \
             patch("shutil.get_terminal_size",return_value=os.terminal_size((80,8))), \
             patch.object(zpm,"pager_sections",wraps=zpm.pager_sections) as sections:
            zpm.interactive_pager(text,out,io.StringIO(),4)
        sections.assert_called_once()
        frames=out.getvalue().split("\x1b[2J\x1b[H")[1:]
        self.assertEqual(len(frames),4)
        for frame,start in zip(frames,[1,4,8,1]):
            self.assertIn("\x1b[3;1HEvent ID | Problem",frame)
            self.assertIn("\x1b[4;1H---------+--------",frame)
            self.assertIn(f"\x1b[5;1Hrow-{start}",frame)
        self.assertTrue(out.getvalue().endswith("\x1b[0m\x1b[?25h\x1b[?1049l"))
        fixed,lines=zpm.pager_sections(text,79,4,4)
        self.assertEqual(fixed,[])
        self.assertIn("Event ID | Problem",lines)
        self.assertEqual(zpm.pager_lines("A漢B",3),["A漢","B"])

    def test_help_pager_honors_environment_and_explicit_overrides(self):
        class Terminal(io.StringIO):
            def isatty(self):
                return True
        for env,args,expected in [({"ZPM_PAGER":"0"},["--help"],False),
                                  ({"ZPM_PAGER":"0"},["--help","--pager"],True),
                                  ({"ZPM_PAGER":"1"},["--no-pager","--help"],False),
                                  ({},["--help","--no-pager"],False),
                                  ({"ZPM_PAGER":"0"},["--help-all"],False),
                                  ({"ZPM_PAGER":"0"},["--help-all","--pager"],True),
                                  ({},["--no-pager","--help-all"],False),
                                  ({"ZPM_PAGER":"0"},["--help-examples"],False),
                                  ({"ZPM_PAGER":"0"},["--help-examples","--pager"],True),
                                  ({},["--no-pager","--help-examples"],False)]:
            with self.subTest(env=env,args=args),patch.dict(os.environ,env), \
                 contextlib.redirect_stdout(Terminal()) as out,patch("sys.stdin",Terminal()), \
                 patch("shutil.get_terminal_size",return_value=os.terminal_size((80,5))), \
                 patch.object(zpm,"interactive_help_pager") as pager:
                with self.assertRaises(SystemExit) as exc:
                    zpm.main(args,rpc=FakeRpc())
                self.assertEqual(exc.exception.code,0)
                self.assertEqual(pager.called,expected)
                if not expected:
                    self.assertIn("Examples:",out.getvalue())

    def capture(self,args,f=None):
        f=FakeRpc() if f is None else f
        out,err=io.StringIO(),io.StringIO()
        with contextlib.redirect_stdout(out),contextlib.redirect_stderr(err):
            code=zpm.main(args,rpc=f)
        return code,out.getvalue(),err.getvalue(),f

    def test_suppression_summary_readable_in_all_report_modes(self):
        # Exercise the actual report rather than only testing the formatter.
        # Numeric duration_seconds remains stable for scripts using JSON.
        for action,event_id,rpc_type,label in (
                ("--suppress", "11", FakeRpc, "Suppression"),
                ("--change-suppression-duration", "16", SuppressionChangeRpc, "New suppression")):
            for duration,seconds,readable in (
                    ("90d",7776000,"90 days"), ("1d",86400,"1 day"),
                    ("2w",1209600,"14 days"), ("25h",90000,"1 day 1 hour"),
                    ("2h",7200,"2 hours"), ("90m",5400,"1 hour 30 minutes"),
                    ("1m",60,"1 minute"), ("61s",61,"1 minute 1 second"),
                    ("1s",1,"1 second"), ("0",0,"permanent"),
                    ("permanent",0,"permanent")):
                args=[action,"--event-id",event_id,"--duration",duration,"--dry-run"]
                with self.subTest(action=action,duration=duration):
                    expected=f"{label}: {readable}"
                    code,out,err,f=self.capture(args,rpc_type())
                    self.assertEqual(code,0)
                    self.assertIn(expected,out.splitlines())
                    self.assertFalse(f.writes)
                    code,out,err,f=self.capture([*args,"--raw"],rpc_type())
                    self.assertEqual(code,0)
                    self.assertIn(expected,err.splitlines())
                    self.assertNotIn(expected,out)
                    code,report,f=run(args,rpc_type())
                    self.assertEqual(code,0)
                    self.assertEqual(report["duration_seconds"],seconds)
                    self.assertFalse(f.writes)

    def test_suppression_summary_confirmation_and_final_report(self):
        f=FakeRpc()
        out,err=io.StringIO(),io.StringIO()
        def confirm(prompt):
            self.assertIn("--suppress",prompt)
            self.assertIn("Suppression: 90 days",out.getvalue().splitlines())
            self.assertFalse(f.writes)
            return "y"
        with patch.object(zpm,"interactive_terminal",return_value=True), \
             contextlib.redirect_stdout(out),contextlib.redirect_stderr(err),patch("builtins.input",side_effect=confirm):
            code=zpm.main(["--suppress","--event-id","11","--duration","90d"],rpc=f)
        self.assertEqual(code,0)
        self.assertEqual(out.getvalue().splitlines().count("Suppression: 90 days"),2)
        self.assertEqual(len(f.writes),1)

    def test_suppression_expiry_display_and_json(self):
        f=FakeRpc()
        f.problems["16"]["suppression_data"][0]["suppress_until"]="1893456000"
        f.problems["17"]["suppression_data"][0]["suppress_until"]="0"
        # A second has elapsed since a three-day suppression was applied.
        # The table and raw diagnostics should still say 3d; JSON is exact.
        with patch.object(zpm.time,"time",return_value=1893456000-3*86400+1):
            code,out,err,_=self.capture(["--status","suppressed"],f)
            self.assertEqual(code,0)
            self.assertEqual(err,"")
            self.assertFalse(f.writes)
            lines=out.splitlines()
            self.assertIn("Time Left",lines[2])
            self.assertEqual(len(lines),7)
            for eid,label in [("16","3d"),("17","Permanent")]:
                row=next(line for line in lines if line.split(" | ")[0].strip()==eid)
                self.assertEqual(row.split(" | ")[3].strip(),label)
            self.assertIn("Matched: 2",out)
            code,raw,err,_=self.capture(["--status","suppressed","--raw"],f)
            self.assertEqual(code,0)
            self.assertEqual(len(raw.splitlines()),2)
            self.assertTrue(all(len(line.split(" | "))==6 for line in raw.splitlines()))
            self.assertIn("16: Time Left: 3d",err)
            self.assertIn("17: Time Left: Permanent",err)
            code,out,err,_=self.capture(["--json"],f)
            self.assertEqual(code,0)
            self.assertEqual(err,"")
            rows={r["event_id"]:r for r in json.loads(out)["problems"]}
            self.assertEqual(rows["16"]["suppress_until"],1893456000)
            self.assertEqual(rows["16"]["suppress_until_utc"],"2030-01-01T00:00:00+00:00")
            self.assertEqual(rows["17"]["suppress_until"],0)
            self.assertIsNone(rows["17"]["suppress_until_utc"])
            self.assertNotIn("suppress_until",rows["11"])
            code,out,err,_=self.capture(["--status","active,suppressed"],f)
            active=next(line for line in out.splitlines() if line.split(" | ")[0].strip()=="11")
            self.assertEqual(active.split(" | ")[3].strip(),"")
            code,out,err,_=self.capture(["--status","active"],f)
            self.assertNotIn("Time Left",out)

    def test_suppression_time_left_unit_boundaries(self):
        now=1893456000
        for seconds,label in [(-1,"0m"),(0,"0m"),(1,"<1m"),(59,"<1m"),(60,"1m"),
                              (61,"2m"),(3599,"60m"),(3600,"1h"),(3601,"2h"),
                              (86399,"24h"),(86400,"1d"),(86401,"2d"),
                              (172799,"2d"),(172800,"2d"),
                              (89*86400,"89d"),(90*86400-1,"90d"),(90*86400,"90d"),
                              (365*86400-1,"365d")]:
            with self.subTest(seconds=seconds):
                self.assertEqual(zpm.suppression_time_left({"status":"suppressed","suppress_until":now+seconds},now),label)

    def test_suppression_expiry_multiple_and_missing_metadata(self):
        cases=[
            ([{"suppress_until":"1893456000"},{"suppress_until":"1893542400"}],1893542400,"2d"),
            ([{"suppress_until":"1893456000"},{"suppress_until":"0"}],0,"Permanent"),
            ([],None,"Unknown"),
            (None,None,"Unknown"),
            ([{}],None,"Unknown"),
            ([{"suppress_until":False}],None,"Unknown"),
            ([{"suppress_until":"-1"}],None,"Unknown"),
            ([{"suppress_until":"999999999999"}],None,"Unknown"),
            ([{"suppress_until":"1893456000"},{}],None,"Unknown"),
        ]
        for data,expiry,label in cases:
            with self.subTest(data=data),patch.object(zpm.time,"time",return_value=1893456000-86400):
                f=FakeRpc()
                f.problems["16"]["suppression_data"]=data
                code,out,err,_=self.capture(["--status","suppressed","--event-id","16"],f)
                self.assertEqual(code,0)
                row=next(line for line in out.splitlines() if line.split(" | ")[0].strip()=="16")
                self.assertEqual(row.split(" | ")[3].strip(),label)
                code,out,err,_=self.capture(["--status","suppressed","--event-id","16","--json"],f)
                self.assertEqual(code,0)
                self.assertEqual(json.loads(out)["problems"][0]["suppress_until"],expiry)
                self.assertFalse(f.writes)

    def test_suppression_expiry_is_in_paged_listing(self):
        f=FakeRpc()
        f.problems["16"]["suppression_data"][0]["suppress_until"]="1893456000"
        with patch.object(zpm.time,"time",return_value=1893456000-3*3600), \
             patch.object(zpm,"interactive_terminal",return_value=True), \
             patch("shutil.get_terminal_size",return_value=os.terminal_size((120,7))), \
             patch.object(zpm,"interactive_pager") as pager:
            code,out,err,_=self.capture(["--status","suppressed"],f)
        self.assertEqual(code,0)
        self.assertEqual(out,"")
        pager.assert_called_once()
        paged=pager.call_args.args[0]
        self.assertIn("Time Left",paged)
        row=next(line for line in paged.splitlines() if line.split(" | ")[0].strip()=="16")
        self.assertEqual(row.split(" | ")[3].strip(),"3h")

    def test_scope_uses_requested_status_even_without_matches(self):
        # With no recent recoveries in the fake server, the status scope
        # must still mention them. Never derive it from the returned rows.
        f=FakeRpc()
        cases=[
            ([], "Showing: Unresolved problems"),
            (["--status","active"], "Showing: Active problems"),
            (["--status","resolved"], "Showing: Recently resolved problems"),
            (["--status","active","--status","resolved"], "Showing: Active and recently resolved problems"),
            (["--status","acknowledged","--status","suppressed"], "Showing: Acknowledged and suppressed problems"),
            (["--status","disabled-host"], "Showing: Problems on disabled hosts"),
            (["--status","disabled-trigger"], "Showing: Problems with disabled triggers"),
            (["--status","disabled-item"], "Showing: Problems with disabled items"),
            (["--status","unavailable"], "Showing: Problems with unavailable metadata"),
        ]
        for args,expected in cases:
            with self.subTest(args=args):
                code,out,err,_=self.capture([*args,"--host","no-such-host"],f)
                self.assertEqual(code,0)
                self.assertIn(expected+"\n",out)
                self.assertIn("No matching problems.",out)
                self.assertNotIn("Event ID |",out)
                self.assertEqual('Recently resolved: Last 5 minutes (from Zabbix\'s "Display OK triggers for" setting).' in out,
                                 "resolved" in args)
                self.assertNotIn("Zabbix recent-problem display period",out)

    def test_scope_environment_precedence_and_implicit_cleanup(self):
        with patch.dict(os.environ,{"ZPM_STATUS":"active,resolved"}):
            _,out,_,_=self.capture([])
            self.assertIn("Showing: Active and recently resolved problems",out)
            _,out,_,_=self.capture(["--status","suppressed"])
            self.assertIn("Showing: Suppressed problems",out)
            self.assertNotIn("Recently resolved:",out)
            _,out,_,_=self.capture(["--all"])
            self.assertIn("Showing: Unresolved problems",out)
        _,out,_,_=self.capture(["--close-disabled-triggers","--dry-run"])
        self.assertIn("Showing: Problems with disabled triggers",out)
        _,out,_,_=self.capture(["--close-disabled-triggers","--status","active","--dry-run"])
        self.assertIn("Showing: No problems (the status filter excludes this cleanup category)",out)

    def test_scope_closed_history_reflects_actual_bounds(self):
        _,out,_,_=self.capture(["--status","closed"])
        self.assertIn("Showing: Historical closed problems (recovered in the last 30 days)",out)
        with patch.dict(os.environ,{"ZPM_STATUS":"closed","ZPM_HISTORY_DAYS":"90"}):
            _,out,_,_=self.capture([])
            self.assertIn("recovered in the last 90 days",out)
            _,out,_,_=self.capture(["--history-days","1"])
            self.assertIn("recovered in the last 1 day)",out)
            _,out,_,_=self.capture(["--from","2026-01-01"])
            self.assertIn("matching the start date range, regardless of recovery date",out)
            self.assertNotIn("last 90 days",out)
            _,out,_,_=self.capture(["--from","2026-01-01","--history-days","14"])
            self.assertIn("recovered in the last 14 days",out)
            self.assertIn("Start date (UTC, inclusive): 2026-01-01 to any",out)
            _,out,_,_=self.capture(["--event-id","11","--history-days","14"])
            self.assertIn("specified event IDs, regardless of recovery date",out)
            self.assertNotIn("last 14 days",out)
        _,out,_,_=self.capture(["--status","active","--status","resolved","--status","closed"])
        self.assertIn("Showing: Active, recently resolved, and historical closed problems",out)
        self.assertIn('Recently resolved: Last 5 minutes (from Zabbix\'s "Display OK triggers for" setting).',out)
        self.assertIn("Historical closed problems: recovered in the last 30 days.",out)

    def test_recent_period_is_read_from_zabbix(self):
        # Covers both documented string representations and integer seconds.
        for value, label in [("1h", "Last 1 hour"), ("5m", "Last 5 minutes"),
                             ("1d", "Last 1 day"), ("90", "Last 1 minute 30 seconds"),
                             (3601, "Last 1 hour 1 second"), ("1s", "Last 1 second"),
                             ("0", "is set to 0 seconds")]:
            with self.subTest(value=value):
                f=FakeRpc()
                f.settings={"ok_period":value}
                code,out,err,_=self.capture(["--status","resolved"],f)
                self.assertEqual(code,0)
                self.assertEqual(err,"")
                self.assertIn(label,out)
                self.assertIn('Zabbix\'s "Display OK triggers for" setting',out)
                self.assertIn("No matching problems.",out)
                self.assertEqual([p for m,p in f.calls if m=="settings.get"],
                                 [{"output":["ok_period"]}])
                self.assertFalse(f.writes)

    def test_recent_period_unavailable_does_not_break_listing(self):
        for settings,denied in [({"ok_period":"5m"},True), ({},False),
                                ([],False), ({"ok_period":"unknown"},False),
                                ({"ok_period":"2d"},False), ({"ok_period":True},False),
                                ({"ok_period":"-1"},False)]:
            with self.subTest(settings=settings,denied=denied):
                f=FakeRpc()
                f.settings=settings
                f.settings_denied=denied
                f.add_resolved("21","22","nas1",1,0,recent=True)
                code,out,err,_=self.capture(["--status","resolved"],f)
                self.assertEqual(code,0)
                self.assertEqual(err,"")
                self.assertIn('Recently resolved: Uses Zabbix\'s "Display OK triggers for" setting (value unavailable via API).',out)
                self.assertIn("Matched: 1",out)
                self.assertNotIn("Last 5 minutes",out)
                self.assertFalse(f.writes)

    def test_recent_period_read_is_only_for_normal_recent_text_listing(self):
        for args in [[], ["--status","closed"], ["--status","active"],
                     ["--status","resolved","--raw"], ["--status","resolved","--json"],
                     ["--close-disabled-triggers","--dry-run"]]:
            with self.subTest(args=args):
                code,out,err,f=self.capture(args)
                self.assertEqual(code,0)
                self.assertNotIn("settings.get",[m for m,p in f.calls])
                self.assertNotIn("Display OK triggers for",out)

    def test_default_table_has_aligned_headings_and_rows(self):
        f=FakeRpc()
        f.add_resolved("9100011","9100012","storage-02",1,0,recent=True)
        code,out,err,_=self.capture(["--status","active","--status","resolved"],f)
        self.assertEqual(code,0)
        self.assertEqual(err,"")
        lines=out.splitlines()
        heading=next(line for line in lines if line.startswith("Event ID"))
        self.assertIn("Time (UTC)",heading)
        self.assertIn("Status",heading)
        self.assertIn("Severity",heading)
        self.assertIn("Host",heading)
        self.assertTrue(heading.endswith("Problem"))
        expected=[m.start() for m in re.finditer(r" \| ",heading)]
        event_rows=[line for line in lines if line[0].isdigit()]
        self.assertEqual(len(event_rows),4)
        self.assertTrue(event_rows[0].startswith("9100011"))
        displayed_times=[line.split(" | ")[1].strip() for line in event_rows]
        self.assertEqual(displayed_times,sorted(displayed_times,reverse=True))
        for line in event_rows:
            self.assertEqual([m.start() for m in re.finditer(r" \| ",line)][:5],expected)
        self.assertNotIn(" -> ",out)
        # Every row displays one timestamp. Open rows show their start;
        # recovered rows show their actual recovery, not the start again.
        line=next(line for line in lines if line.startswith("9100011"))
        self.assertEqual(line.split(" | ")[1].strip(),zpm.display_timestamp(zpm.timestamp_utc(f.now),"",True))
        self.assertRegex(line,r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}Z")
        self.assertNotRegex(line,r"\d{2}:\d{2}:\d{2}Z")
        for line in event_rows:
            event_id, timestamp, status, *_ = (cell.strip() for cell in line.split(" | "))
            if status == "active":
                self.assertEqual(timestamp,zpm.display_timestamp(zpm.timestamp_utc(int(f.problems[event_id]["clock"])),"",True))
        self.assertEqual(len(lines[lines.index(heading)+2:-1]),len(event_rows))
        self.assertLessEqual(expected[1]-expected[0],20)
        self.assertIn("Matched: 4",out)
        self.assertFalse(f.writes)

    def test_compact_timestamp_display_retains_seconds_in_raw_and_json(self):
        f=FakeRpc()
        f.add_resolved("21","22","nas1",1,0,recent=True)
        code,out,err,_=self.capture(["--status","resolved"],f)
        self.assertEqual(code,0)
        self.assertRegex(out,r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}Z")
        self.assertNotRegex(out,r"\d{2}:\d{2}:\d{2}Z")
        code,raw,err,_=self.capture(["--status","resolved","--raw"],f)
        self.assertEqual(code,0)
        self.assertEqual(len(raw.splitlines()),1)
        self.assertRegex(raw,r"\d{2}:\d{2}:\d{2}Z -> \d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}Z")
        code,as_json,err,_=self.capture(["--status","resolved","--json"],f)
        self.assertEqual(code,0)
        row=json.loads(as_json)["problems"][0]
        self.assertRegex(row["started_utc"],r"T\d{2}:\d{2}:\d{2}\+00:00$")
        self.assertRegex(row["resolved_utc"],r"T\d{2}:\d{2}:\d{2}\+00:00$")

    def test_missing_recovery_in_table_and_compact_record_is_unknown(self):
        f=FakeRpc()
        f.add_resolved("21","22","nas1",1,0,recovery_visible=False,recent=True)
        for columns in (120,45):
            with self.subTest(columns=columns), patch.object(zpm,"console_columns",return_value=columns):
                code,out,err,_=self.capture(["--status","resolved"],f)
                self.assertEqual(code,0)
                self.assertIn("(Unknown)",out)
                self.assertNotIn(zpm.display_timestamp(zpm.timestamp_utc(f.now-86400),"",True),out)
                self.assertNotIn(" -> ",out)

    def test_console_width_limits_description_and_wraps_host_without_losing_text(self):
        f=FakeRpc()
        host="a-very-long-but-important-host-identifier.example.example.test"
        description="Beginning-" + "x"*100 + "-Ending"
        f.events["11"]["hosts"][0].update(host=host,name=host)
        f.problems["11"]["name"]=description
        with patch.object(zpm,"console_columns",return_value=100):
            code,out,err,_=self.capture(["--event-id","11"],f)
            self.assertEqual(code,0)
            lines=[line for line in out.splitlines() if " | " in line and not line.startswith(("Showing:","Zabbix Problem Manager"))]
            self.assertTrue(all(zpm.terminal_width(line)<=100 for line in lines))
            self.assertIn("...",lines[1])
            self.assertTrue(lines[1].endswith("-Ending"))
            self.assertEqual("".join(line.split(" | ")[4].strip() for line in lines[1:]),host)
            code,out,err,_=self.capture(["--event-id","11","--full-text"],f)
            self.assertEqual(code,0)
            lines=[line for line in out.splitlines() if " | " in line and not line.startswith(("Showing:","Zabbix Problem Manager"))]
            self.assertTrue(all(zpm.terminal_width(line)<=100 for line in lines))
            self.assertEqual("".join(line.split(" | ")[5] for line in lines[1:] if len(line.split(" | "))>5),description)
        with patch.object(zpm,"console_columns",return_value=50):
            code,out,err,_=self.capture(["--event-id","11","--full-text"],f)
            self.assertEqual(code,0)
            self.assertIn("Event ID: 11",out)
            self.assertIn("Time (UTC): ",out)
            self.assertIn("Problem: Beginning-",out)
            self.assertIn("-Ending",out)
            body=out.split("Event ID: 11",1)[1]
            self.assertTrue(all(zpm.terminal_width(line)<=50 for line in body.splitlines()))

    def test_empty_listing_is_readable_and_does_not_hide_errors_or_write_counts(self):
        args=["--list","--host","no-such-host"]
        code,out,err,f=self.capture(args)
        self.assertEqual(code,0);self.assertEqual(err,"");self.assertFalse(f.writes)
        self.assertTrue(out.endswith("\n\nNo matching problems.\n"))
        self.assertNotIn("Event ID",out);self.assertNotIn("Matched:",out)
        @contextlib.contextmanager
        def fake_colour(stream,enabled):
            yield enabled
        with patch.object(zpm,"report_colour",side_effect=fake_colour):
            for theme,palette in (("dark",zpm.STATUS_PALETTE),("light",zpm.LIGHT_STATUS_PALETTE)):
                _,colour,_,_=self.capture([*args,"--colour-theme",theme])
                self.assertIn(zpm.label_style(palette["resolved"])+"No matching problems."+zpm.SGR_RESET,colour)
                self.assertEqual(zpm.SGR_PATTERN.sub("",colour),out)
            _,custom,_,_=self.capture([*args,"--colour-map","summary=cyan/blue:blink"])
            self.assertIn(zpm.label_style(0x00FFFF,True,0x0000FF)+"No matching problems.",custom)
            _,plain,_,_=self.capture([*args,"--no-colour"]);self.assertEqual(plain,out)
        _,raw,err,_=self.capture([*args,"--raw"]);self.assertEqual((raw,err),("",""))
        _,data,err,_=self.capture([*args,"--json"]);self.assertEqual(json.loads(data)["matched"],0);self.assertEqual(err,"")
        _,out,_,_=self.capture(["--list","--event-id","99999999"])
        self.assertIn("No matching problems.",out);self.assertIn("Unmatched requested event IDs: 99999999",out)
        f=FakeRpc()
        with patch.object(f,"call",side_effect=zpm.ApiError("Simulated connection failure")):
            code,out,err,_=self.capture(args,f)
        self.assertEqual(code,zpm.API_FAILURE);self.assertIn("ERROR: Simulated connection failure",err)
        self.assertNotIn("No matching problems.",out);self.assertNotIn("Event ID |",out)
        _,out,_,f=self.capture(["--close","--host","no-such-host","--dry-run"])
        self.assertFalse(f.writes);self.assertIn("Matched: 0",out);self.assertIn("Eligible: 0",out)
        self.assertNotIn("Event ID |",out)

    def test_raw_rows_without_headers_or_padding(self):
        code,out,err,f=self.capture(["--list","--raw","--status","active"])
        self.assertEqual(code,0)
        self.assertEqual(err,"")
        lines=out.splitlines()
        self.assertEqual(len(lines),3)
        self.assertTrue(all(line.split(" | ")[0].isdigit() for line in lines))
        self.assertTrue(all(" | active | High | " in line for line in lines))
        self.assertNotIn("Event ID",out)
        self.assertNotIn("Matched:",out)
        self.assertNotIn("Zabbix Problem Manager",out)
        self.assertNotIn("Showing:",out)
        self.assertFalse(f.writes)

    def test_raw_diagnostics_and_write_summaries_on_stderr(self):
        code,out,err,f=self.capture(["--list","--raw","--event-id","19"])
        self.assertEqual(code,0)
        self.assertEqual(len(out.splitlines()),1)
        self.assertEqual(err, "")
        self.assertIn("unavailable",out)
        code,out,err,f=self.capture(["--close","--raw","--event-id","11","--dry-run"])
        self.assertEqual(code,0)
        self.assertTrue(out.startswith("[planned] 11 | "))
        self.assertEqual(len(out.splitlines()),1)
        self.assertIn("Matched: 1",err)
        self.assertIn("planned: 1",err)
        self.assertFalse(f.writes)
        code,out,err,_=self.capture(["--list","--raw","--host","no-such-host"])
        self.assertEqual(out,"")
        self.assertEqual(err,"")

    def test_raw_environment_override_and_json_contract(self):
        self.assertFalse(zpm.parse([]).raw)
        with patch.dict(os.environ,{"ZPM_RAW":"1"}):
            self.assertTrue(zpm.parse([]).raw)
            self.assertFalse(zpm.parse(["--no-raw"]).raw)
            code,out,err,_=self.capture(["--event-id","11","--no-raw"])
            self.assertIn("Event ID",out)
            code,out,err,_=self.capture(["--event-id","11","--json"])
            report=json.loads(out)
            self.assertEqual(report["matched"],1)
            self.assertEqual(report["problems"][0]["problem"],"Connection lost")
            self.assertEqual(err,"")
        with patch.dict(os.environ,{"ZPM_JSON":"1"}):
            a=zpm.parse(["--raw"])
            self.assertTrue(a.raw)
            self.assertFalse(a.json)
        code,out,err,_=self.capture(["--event-id","11","--raw","--json"])
        self.assertEqual(json.loads(out)["matched"],1)
        self.assertEqual(err,"")
        with patch.dict(os.environ,{"ZPM_RAW":"bad"}):
            self.assertFalse(zpm.parse(["--no-raw"]).raw)
            with contextlib.redirect_stderr(io.StringIO()) as err,self.assertRaises(SystemExit):
                zpm.parse([])
            self.assertIn("ZPM_RAW",err.getvalue())

    def test_table_width_for_ordinary_unicode(self):
        self.assertEqual(zpm.terminal_width("Aé"),2)
        self.assertEqual(zpm.terminal_width("e\u0301"),1)
        self.assertEqual(zpm.terminal_width("漢"),2)
        self.assertEqual(zpm.table_line(("漢","Problem"),[4]),"漢   | Problem")


# Transport tests inject controlled HTTP responses, using no live endpoint.
# This exercises credential handling, response validation, redirect refusal
# and the narrow certificate compatibility switch without real API tokens.
class DemoTests(IsolatedTest):
    """The demo exercises normal filtering and actions without live credentials."""

    def test_demo_covers_every_status_and_severity_ignoring_live_defaults(self):
        defaults = {"ZPM_STATUS": "active,resolved", "ZPM_HOST": "real-server",
                    "ZPM_ACTION": "close", "ZPM_ALL": "1", "ZPM_HISTORY_DAYS": "1",
                    "ZPM_URL": "not a URL", "ZPM_TOKEN_FILE": "nonexistent-token",
                    "ZPM_TIMEOUT": "not a number"}
        with patch.dict(os.environ, defaults), patch.object(zpm, "config", side_effect=AssertionError("live config called")):
            code, report, live = run(["--demo"])
            self.assertEqual(code, 0)
            self.assertTrue(report["demo"])
            self.assertEqual(report["action"], "list")
            rows = report["problems"]
            self.assertEqual(report["matched"], len(zpm.DemoRpc.FIXTURES))
            self.assertEqual({row["status"] for row in rows}, set(zpm.STATUSES))
            self.assertEqual({row["severity"] for row in rows}, set(range(6)))
            self.assertTrue(any(row.get("suppress_until") == 0 for row in rows if row["status"] == "suppressed"))
            self.assertTrue(any(row.get("suppress_until", 0) > 0 for row in rows if row["status"] == "suppressed"))
            self.assertFalse(live.calls)
            self.assertEqual(run(["--demo", "--all"])[1]["matched"], report["matched"])

    def test_demo_explicit_selectors_and_history(self):
        cases = [(["--status", "disab*"], {"disabled-trigger", "disabled-host", "disabled-item"}, 3),
                 (["--status", "suppressed", "--severity", "warning", "--problem", "*DNSSEC*"], {"suppressed"}, 2),
                 (["--status", "resolved"], {"resolved"}, 1),
                 (["--status", "closed", "--history-days", "3"], {"closed"}, 2),
                 (["--host", "demo-dns*"], {"suppressed"}, 2),
                 (["--regex", "--host", "demo-dns0[12]$"], {"suppressed"}, 2)]
        for args, statuses, count in cases:
            with self.subTest(args=args):
                code, report, live = run(["--demo", *args])
                self.assertEqual(code, 0)
                self.assertEqual(report["matched"], count)
                self.assertEqual({row["status"] for row in report["problems"]}, statuses)
                self.assertFalse(live.calls)

    def test_demo_environment_override_and_completion(self):
        with patch.dict(os.environ, {"ZPM_DEMO": "1"}):
            self.assertTrue(zpm.parse([]).demo)
            self.assertFalse(zpm.parse(["--no-demo"]).demo)
            code, report, live = run(["--no-demo"])
            self.assertNotIn("demo", report)
            self.assertTrue(live.calls)
        self.assertEqual(zpm.completion_candidates([], "--dem"), ["--demo"])
        self.assertEqual(zpm.completion_candidates([], "--no-dem"), ["--no-demo"])

    def test_demo_write_requires_scope_and_resets_each_invocation(self):
        with patch.dict(os.environ, {"ZPM_STATUS": "active", "ZPM_ALL": "1"}), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as exc:
                zpm.parse(["--demo", "--close", "--yes"])
            self.assertEqual(exc.exception.code, 2)
        for action in (["--close", "--yes"], ["--suppress", "--duration", "0", "--yes"],
                       ["--close", "--dry-run"]):
            code, report, live = run(["--demo", "--event-id", "97000001", *action])
            self.assertEqual(code, 0)
            self.assertTrue(report["demo"])
            outcome = "planned" if "--dry-run" in action else "confirmed"
            self.assertEqual(report["counts"][outcome], 1)
            self.assertFalse(live.calls)
            self.assertEqual(run(["--demo", "--event-id", "97000001"])[1]["problems"][0]["status"], "active")

    def test_demo_suppression_changes_are_simulated(self):
        for action in (["--change-suppression-duration", "--duration", "1h"], ["--unsuppress"]):
            code, report, live = run(["--demo", "--problem", "*DNSSEC*", *action, "--yes"])
            self.assertEqual(code, 0)
            self.assertTrue(report["demo"])
            self.assertEqual(report["counts"]["confirmed"], 2)
            self.assertFalse(live.calls)
            original = run(["--demo", "--problem", "*DNSSEC*"])[1]["problems"]
            self.assertEqual({row["status"] for row in original}, {"suppressed"})
            self.assertTrue(any(row.get("suppress_until") == 0 for row in original))

    def test_demo_fits_typical_terminal_but_pages_on_small_screens(self):
        for height in (24, 8):
            with self.subTest(height=height), patch.object(zpm,"interactive_terminal",return_value=True), patch("shutil.get_terminal_size",return_value=os.terminal_size((120,height))), patch.object(zpm,"interactive_pager") as pager, contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(zpm.main(["--demo", "--no-colour"]), 0)
                if height == 24:
                    pager.assert_not_called()
                    self.assertIn("Matched: 13",out.getvalue())
                else:
                    pager.assert_called_once()

    def test_demo_output_is_clearly_identified(self):
        for args in (["--demo"], ["--demo", "--raw"]):
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), patch.object(zpm, "config", side_effect=AssertionError("live config called")):
                code = zpm.main(args)
            self.assertEqual(code, 0)
            if "--raw" in args:
                self.assertIn("DEMO:", err.getvalue())
                self.assertEqual(len(out.getvalue().splitlines()), len(zpm.DemoRpc.FIXTURES))
            else:
                self.assertIn("DEMO (simulated data; no Zabbix connection)", out.getvalue())
                self.assertIn("All sample problem statuses", out.getvalue())
                self.assertIn("from the demo display period", out.getvalue())
                self.assertIn("Time Left", out.getvalue())
                self.assertIn("Permanent", out.getvalue())
            for reason in ("Trigger is explicitly disabled", "All associated hosts are explicitly disabled",
                           "associated trigger items explicitly disabled", "Event or trigger is inaccessible"):
                self.assertNotIn(reason, out.getvalue()+err.getvalue())


class TransportTests(IsolatedTest):
    def test_api_version_probe_does_not_send_token(self):
        sent = []
        class Response:
            status = 200
            def __enter__(self): return self
            def __exit__(self, *a): pass
            def read(self, n): return b'{"jsonrpc":"2.0","id":1,"result":"8.0.1"}'
        class Opener:
            def open(self, request, timeout):
                sent.append(request)
                return Response()
        with patch("zpm.build_opener", return_value=Opener()):
            rpc = zpm.Rpc("https://zabbix.example/api_jsonrpc.php", "token-secret", None, 17)
            self.assertEqual(rpc.call("apiinfo.version", []), "8.0.1")
            self.assertIsNone(sent[0].get_header("Authorization"))
            self.assertEqual(json.loads(sent[0].data)["params"], [])

    def test_token_bearer_and_no_redirect(self):
        sent = []
        class Response:
            status = 200
            def __enter__(self): return self
            def __exit__(self, *a): pass
            def read(self, n): return b'{"jsonrpc":"2.0","id":1,"result":[]}'
        class Opener:
            def open(self, request, timeout):
                sent.append((request, timeout))
                return Response()
        with patch("zpm.build_opener", return_value=Opener()) as build, patch("zpm.HTTPSHandler") as https:
            c = zpm.Rpc("https://zabbix.example/api_jsonrpc.php", "token-secret", None, 17)
            self.assertEqual(c.call("problem.get", {"output": ["eventid"]}), [])
            self.assertIsInstance(build.call_args.args[1], zpm.NoRedirect)
            ctx = https.call_args.kwargs["context"]
            self.assertTrue(ctx.check_hostname)
            self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
            request, timeout = sent[0]
            self.assertEqual(timeout, 17)
            self.assertEqual(request.get_header("Authorization"), "Bearer token-secret")
            self.assertNotIn(b"token-secret", request.data)
            self.assertIsNone(zpm.NoRedirect().redirect_request(request, None, 302, "Found", {}, "https://evil.example/"))

    def test_relaxed_ca_disables_only_x509_strict(self):
        for relaxed in (False, True):
            with self.subTest(relaxed=relaxed):
                context = ssl.create_default_context()
                # Enable explicitly for this test even on Python < 3.13.
                context.verify_flags |= ssl.VERIFY_X509_STRICT
                expected = context.verify_flags
                if relaxed:
                    expected &= ~ssl.VERIFY_X509_STRICT
                with patch("zpm.ssl.create_default_context", return_value=context), patch("zpm.build_opener"), patch("zpm.HTTPSHandler") as https:
                    zpm.Rpc("https://zabbix.example/api_jsonrpc.php", "test-token", None, 10, relaxed_ca=relaxed)
                    actual = https.call_args.kwargs["context"]
                    self.assertEqual(actual.verify_flags, expected)
                    self.assertEqual(actual.verify_mode, ssl.CERT_REQUIRED)
                    self.assertTrue(actual.check_hostname)

    def test_relaxed_ca_switch_reaches_connection(self):
        a = zpm.parse(["--relaxed-ca", "--ca", "legacy.pem"])
        with patch.dict(os.environ, {"ZABBIX_API_URL": "https://zabbix.example/path", "ZABBIX_API_TOKEN": "dummy-token"}, clear=True):
            with patch("zpm.Rpc") as rpc:
                zpm.config(a)
                rpc.assert_called_once_with("https://zabbix.example/path", "dummy-token", "legacy.pem", 30, relaxed_ca=True)

    def test_api_error_is_redacted(self):
        class Response:
            status = 200
            def __enter__(self): return self
            def __exit__(self, *a): pass
            def read(self, n):
                return b'{"jsonrpc":"2.0","id":1,"error":{"message":"Failure","data":"token-secret"}}'
        class Opener:
            def open(self, request, timeout): return Response()
        with patch("zpm.build_opener", return_value=Opener()):
            c = zpm.Rpc("https://zabbix.example/api_jsonrpc.php", "token-secret", None, 17)
            with self.assertRaises(zpm.ApiError) as exc:
                c.call("problem.get", {})
            self.assertIn("[redacted]", str(exc.exception))
            self.assertNotIn("token-secret", str(exc.exception))

    def test_invalid_url_and_ca_rejected_without_network(self):
        for url in ["http://zabbix.example/api_jsonrpc.php", "https://user:password@zabbix.example/api_jsonrpc.php",
                    "https://zabbix.example/api_jsonrpc.php?token=secret", "https://", "https://zabbix.example:99999/path"]:
            with self.subTest(url=url), self.assertRaises(zpm.ConfigError):
                zpm.Rpc(url, "test-token", None, 1)
        with self.assertRaises(zpm.ConfigError):
            zpm.Rpc("https://zabbix.example/path", "test-token", "does-not-exist.pem", 1)

    def test_token_environment_precedence(self):
        # Never use the real environment or network for credential tests.
        for variables, expected in (
            ({"ZPM_API_TOKEN": "new-token"}, "new-token"),
            ({"ZABBIX_API_TOKEN": "old-token"}, "old-token"),
            ({"ZPM_API_TOKEN": " new-token\n", "ZABBIX_API_TOKEN": "old-token"}, "new-token"),
            ({"ZPM_API_TOKEN": "", "ZABBIX_API_TOKEN": "old-token"}, "old-token"),
        ):
            with self.subTest(variables=variables), patch.dict(os.environ,
                    {"ZPM_URL": "https://zabbix.example/path", **variables}, clear=True), patch("zpm.Rpc") as rpc:
                zpm.config(zpm.parse([]))
                rpc.assert_called_once_with("https://zabbix.example/path", expected, None, 30, relaxed_ca=False)

    def test_missing_token_error_prefers_zpm_name(self):
        for variables in ({}, {"ZPM_API_TOKEN": ""},
                          {"ZPM_API_TOKEN": "  ", "ZABBIX_API_TOKEN": "old-token"}):
            with self.subTest(variables=variables), patch.dict(os.environ,
                    {"ZPM_URL": "https://zabbix.example/path", **variables}, clear=True), patch("zpm.Rpc") as rpc:
                with self.assertRaisesRegex(zpm.ConfigError, "Set ZPM_API_TOKEN or use --token-file"):
                    zpm.config(zpm.parse([]))
                rpc.assert_not_called()

    def test_token_file_priority(self):
        with tempfile.TemporaryDirectory() as directory:
            p = Path(directory) / "token.txt"
            p.write_text("file-token\n", encoding="utf-8")
            env = {"ZABBIX_API_URL": "https://zabbix.example/path",
                   "ZPM_API_TOKEN": "new-env-token", "ZABBIX_API_TOKEN": "old-env-token"}
            # Both file environment names and the explicit switch outrank
            # direct tokens. Preferred file names outrank legacy file names.
            other = Path(directory) / "other.txt"
            other.write_text("other-token", encoding="utf-8")
            for variables, args in (
                ({}, ["--token-file", str(p)]),
                ({"ZPM_TOKEN_FILE": str(p)}, []),
                ({"ZABBIX_API_TOKEN_FILE": str(p)}, []),
                ({"ZPM_TOKEN_FILE": str(p), "ZABBIX_API_TOKEN_FILE": str(other)}, []),
                ({"ZPM_TOKEN_FILE": str(other), "ZABBIX_API_TOKEN_FILE": str(other)}, ["--token-file", str(p)]),
            ):
                with self.subTest(variables=variables, args=args), patch.dict(os.environ, {**env, **variables}, clear=True):
                    client = zpm.config(zpm.parse(args))
                    self.assertEqual(client.token, "file-token")


class TriggerRpc(zpm.DemoRpc):
    """Independent in-memory transport for exercising trigger API boundaries."""
    def __init__(self):
        super().__init__()
        self.calls = []
        self.readonly_ids = set()
        self.before_read = None
        self.update_response = None
        self.ignore_update = False
        self.api_version = "8.0.1"
        self.ignore_tags = False

    def call(self, method, params):
        self.calls.append((method, params.copy()))
        if method == "apiinfo.version":
            return self.api_version
        if method == "trigger.get":
            if self.before_read:
                self.before_read(self, params)
            result = super().call(method, params)
            if params.get("editable"):
                result = [row for row in result if row["triggerid"] not in self.readonly_ids]
            return result
        if method == "trigger.update":
            if self.ignore_update:
                return {"triggerids": [params["triggerid"]]}
            if self.ignore_tags:
                params = {k: v for k, v in params.items() if k != "tags"}
            result = super().call(method, params)
            return self.update_response if self.update_response is not None else result
        raise AssertionError(f"Trigger actions must not call {method}")


class TriggerManagementTests(unittest.TestCase):
    def invoke(self, args, rpc=None, env=None, json_output=True):
        client = rpc or TriggerRpc()
        with patch.dict(os.environ, env or {}, clear=True), \
                contextlib.redirect_stdout(io.StringIO()) as out, \
                contextlib.redirect_stderr(io.StringIO()) as err:
            code = zpm.main([*args, *(["--json"] if json_output else ["--no-pager"])], rpc=client)
        return code, json.loads(out.getvalue()) if json_output else out.getvalue(), client, err.getvalue()

    def rejected(self, args, env=None):
        with patch.dict(os.environ, env or {}, clear=True), \
                contextlib.redirect_stderr(io.StringIO()) as err, \
                self.assertRaises(SystemExit) as exc:
            zpm.parse(args)
        self.assertEqual(exc.exception.code, zpm.USAGE)
        return err.getvalue()

    def test_inventory_lists_disabled_definitions_without_event(self):
        code, report, rpc, _ = self.invoke(["--list-disabled-triggers"],
            env={"ZPM_STATUS": "active,resolved", "ZPM_EVENT_ID": "999",
                 "ZPM_HISTORY_DAYS": "bad", "ZPM_OLDER_THAN": "bad",
                 "ZPM_DURATION": "bad", "ZPM_MESSAGE": "irrelevant", "ZPM_YES": "1"})
        self.assertEqual(code, zpm.OK)
        self.assertEqual({row["trigger_id"] for row in report["triggers"]}, {"96000008", "96000014"})
        self.assertNotIn("problems", report)
        self.assertNotIn("counts", report)
        self.assertEqual(len(rpc.calls), 1)
        method, params = rpc.calls[0]
        self.assertEqual(method, "trigger.get")
        self.assertIs(params["templated"], False)
        self.assertTrue(params["expandDescription"])
        self.assertEqual(params["filter"], {"status": "1"})
        self.assertNotIn("editable", params)
        self.assertFalse(any(e["objectid"] == "96000014" for e in rpc.events.values()))

    def test_filter_modes_and_ids(self):
        for args, expected in [
            (["--host", "demo-leg*"], ["96000014"]),
            (["--problem", "not running", "--partial"], ["96000014"]),
            (["--problem", "backup|legacy", "--regex"], ["96000008", "96000014"]),
            (["--severity", "W?"], []), # no recognized severity -> handled below
            (["--severity", "w*"], ["96000014"]),
            (["--trigger-id", "96000014,96000008"], ["96000008", "96000014"]),
        ]:
            with self.subTest(args=args):
                if not expected:
                    self.assertIn("Severity pattern", self.rejected(["--list-disabled-triggers", *args]))
                    continue
                code, report, _, _ = self.invoke(["--list-disabled-triggers", *args])
                self.assertEqual(code, zpm.OK)
                self.assertEqual(sorted(row["trigger_id"] for row in report["triggers"]), expected)

    def test_trigger_env_precedence_and_no_event_scope_accident(self):
        with patch.dict(os.environ, {"ZPM_ACTION": "enable-trigger", "ZPM_TRIGGER_ID": "96000008",
                                     "ZPM_DRY_RUN": "1", "ZPM_STATUS": "resolved"}, clear=True):
            a = zpm.parse([])
            self.assertEqual(a.action, "enable-trigger")
            self.assertEqual(a.trigger_id, ["96000008"])
            self.assertIsNone(a.status)
            a = zpm.parse(["--enable-trigger", "--trigger-id", "96000014"])
            self.assertEqual(a.trigger_id, ["96000014"])
            a = zpm.parse(["--enable-trigger", "--all"])
            self.assertIsNone(a.trigger_id)
            a = zpm.parse(["--list"])
            self.assertIsNone(a.trigger_id)
        self.assertIn("No trigger filters", self.rejected(["--disable-trigger", "--dry-run"],
                                                          {"ZPM_STATUS": "active,resolved"}))
        for action in ("--enable-trigger", "--enable-disabled-trigger", "--disable-trigger", "--list-disabled-triggers"):
            for flag, value in [("--status", "disabled-trigger"), ("--status", "any"), ("--event-id", "12"),
                                ("--older-than", "1d"), ("--newer-than", "1h"), ("--from", "2026-01-01"), ("--to", "2026-01-02"),
                                ("--history-days", "30"), ("--duration", "1d"), ("--message", "note")]:
                with self.subTest(action=action, flag=flag, value=value):
                    message = self.rejected([action, flag, value, "--dry-run"])
                    self.assertIn(f"{flag} cannot be used with {action}.", message)
                    self.assertIn(f"Remove {flag}", message)
        message = self.rejected(["--list", "--trigger-id", "123"])
        self.assertIn("--trigger-id cannot be used with --list", message)
        self.assertIn("actual problem event ID", message)
        self.assertIn("cannot be combined", self.rejected(["--disable-trigger", "--all", "--trigger-id", "123", "--dry-run"]))
        self.assertIn("write action", self.rejected(["--list-disabled-triggers", "--yes"]))

    def test_trigger_status_conflict_explains_the_corrected_command(self):
        args = ["--problem", "*SyncoveryCL*", "--status", "any", "--disable-trigger"]
        message = self.rejected(args)
        self.assertIn("--status cannot be used with --disable-trigger.", message)
        self.assertIn("disables matching enabled triggers", message)
        self.assertIn("even when they have no outstanding problems", message)
        self.assertIn("Remove --status.", message)
        # Removing the incompatible switch is sufficient; saved problem status
        # still does not override trigger selection or authorize an unscoped write.
        with patch.dict(os.environ, {"ZPM_STATUS": "active,resolved"}, clear=True):
            a = zpm.parse(["--problem", "*SyncoveryCL*", "--disable-trigger", "--dry-run"])
            self.assertEqual(a.action, "disable-trigger")
            self.assertEqual(a.problem, "*SyncoveryCL*")
            self.assertIsNone(a.status)
            self.assertTrue(a.dry_run)

    def test_dry_run_permission_limit_and_verified_mutation(self):
        rpc = TriggerRpc()
        rpc.readonly_ids.add("96000008")
        code, report, _, _ = self.invoke(["--enable-trigger", "--all", "--dry-run"], rpc)
        self.assertEqual(code, zpm.OK)
        self.assertEqual(report["matched"], 1)
        self.assertEqual(report["counts"]["planned"], 1)
        self.assertIs(rpc.calls[1][1]["editable"], True)
        self.assertFalse(any(m == "trigger.update" for m, _ in rpc.calls))
        code, report, rpc, _ = self.invoke(["--enable-trigger", "--all", "--max-actions", "1", "--yes"])
        self.assertEqual(code, zpm.LIMIT_EXCEEDED)
        self.assertTrue(report["limit_exceeded"])
        self.assertEqual(report["counts"]["not_attempted"], 2)
        self.assertEqual(len(rpc.calls), 2)
        code, report, rpc, _ = self.invoke(["--disable-trigger", "--trigger-id", "96000001", "--yes"])
        self.assertEqual(code, zpm.OK)
        self.assertEqual(report["counts"]["confirmed"], 1)
        self.assertEqual(report["triggers"][0]["status"], "disabled")
        self.assertEqual([m for m, _ in rpc.calls], ["apiinfo.version", "trigger.get", "trigger.get", "trigger.update", "trigger.get"])
        self.assertEqual(rpc.calls[3][1], {"triggerid": "96000001", "status": 1,
                                          "tags": [{"tag": "disabled-by", "value": "zpm"}]})
        code, report, rpc, _ = self.invoke(["--enable-trigger", "--trigger-id", "96000001", "--yes"], rpc)
        self.assertEqual(code, zpm.OK)
        self.assertEqual(report["triggers"][0]["status"], "enabled")
        self.assertEqual(rpc.triggers["96000001"]["status"], "0")

    def test_missing_and_changed_trigger_never_updated(self):
        code, report, rpc, _ = self.invoke(["--enable-trigger", "--trigger-id", "96000001", "--yes"])
        self.assertEqual(code, zpm.SKIPPED)
        self.assertEqual(report["unmatched_trigger_ids"], ["96000001"])
        self.assertEqual(len(rpc.calls), 2)
        rpc = TriggerRpc()
        def recheck(client, params):
            if len(client.calls) == 3:
                client.triggers["96000008"]["description"] = "Different trigger"
        rpc.before_read = recheck
        code, report, rpc, _ = self.invoke(["--enable-trigger", "--trigger-id", "96000008", "--yes"], rpc)
        self.assertEqual(code, zpm.SKIPPED)
        self.assertEqual(report["counts"]["skipped"], 1)
        self.assertFalse(any(m == "trigger.update" for m, _ in rpc.calls))

    def test_zpm_tag_round_trip_preserves_manual_and_automatic_tags(self):
        rpc = TriggerRpc()
        tid = "96000001"
        manual = {"tag": "purpose", "value": "monitoring", "automatic": "0"}
        rpc.triggers[tid]["tags"].append(manual)
        before = deepcopy(rpc.triggers[tid]["tags"])
        code, report, _, _ = self.invoke(["--disable-trigger", "--trigger-id", tid, "--yes"], rpc)
        self.assertEqual(code, zpm.OK)
        self.assertTrue(report["triggers"][0]["disabled_by_zpm"])
        marker = {"tag": "disabled-by", "value": "zpm", "automatic": "0"}
        self.assertCountEqual(rpc.triggers[tid]["tags"], before + [marker])
        update = next(p for m, p in rpc.calls if m == "trigger.update")
        self.assertCountEqual(update["tags"], [{"tag": "purpose", "value": "monitoring"},
                                               {"tag": "disabled-by", "value": "zpm"}])
        code, report, _, _ = self.invoke(["--enable-disabled-trigger", "--dry-run"], rpc)
        self.assertEqual(code, zpm.OK)
        self.assertEqual({row["trigger_id"] for row in report["triggers"]}, {tid, "96000008"})
        self.assertEqual(rpc.triggers[tid]["status"], "1")
        code, report, _, _ = self.invoke(["--enable-disabled-trigger", "--host", "demo-web01", "--yes"], rpc)
        self.assertEqual(code, zpm.OK)
        self.assertEqual(report["matched"], 1)
        self.assertFalse(report["triggers"][0]["disabled_by_zpm"])
        self.assertCountEqual(rpc.triggers[tid]["tags"], before)
        self.assertEqual(rpc.triggers[tid]["status"], "0")
        self.assertEqual(rpc.triggers["96000014"]["status"], "1")
        self.assertEqual(rpc.triggers["96000008"]["status"], "1")
        code, report, _, _ = self.invoke(["--enable-trigger", "--trigger-id", "96000008", "--yes"], rpc)
        self.assertEqual(code, zpm.OK)
        self.assertFalse(report["triggers"][0]["disabled_by_zpm"])
        self.assertNotIn(marker, rpc.triggers["96000008"]["tags"])

    def test_tagged_enable_intrinsic_scope_and_filter_precedence(self):
        rpc = TriggerRpc()
        code, report, _, _ = self.invoke(["--enable-disabled-trigger", "--dry-run"], rpc,
                                         {"ZPM_STATUS": "resolved", "ZPM_HOST": "demo-backup"})
        self.assertEqual(code, zpm.OK)
        self.assertEqual([r["trigger_id"] for r in report["triggers"]], ["96000008"])
        code, report, _, _ = self.invoke(["--enable-disabled-trigger", "--trigger-id", "96000014", "--yes"], rpc)
        self.assertEqual(code, zpm.SKIPPED)
        self.assertFalse(any(m == "trigger.update" for m, _ in rpc.calls))
        rpc.triggers["96000014"]["tags"].append({"tag": "disabled-by", "value": "zpm", "automatic": "0"})
        code, report, _, _ = self.invoke(["--enable-disabled-trigger", "--max-actions", "1", "--yes"], rpc)
        self.assertEqual(code, zpm.LIMIT_EXCEEDED)
        self.assertEqual(report["matched"], 2)
        self.assertFalse(any(m == "trigger.update" for m, _ in rpc.calls))
        with patch.dict(os.environ, {"ZPM_ENABLE_DISABLED_TRIGGER": "1", "ZPM_DRY_RUN": "1"}, clear=True):
            self.assertEqual(zpm.parse([]).action, zpm.ENABLE_ZPM_DISABLED)
        code, report, external, _ = self.invoke(["--demo", "--enable-disabled-trigger", "--yes"])
        self.assertEqual(code, zpm.OK)
        self.assertEqual(report["counts"]["confirmed"], 1)
        self.assertEqual(external.calls, [])

    def test_automatic_marker_does_not_authorize_enable_or_overwriting(self):
        rpc = TriggerRpc()
        auto_marker = {"tag": "disabled-by", "value": "zpm", "automatic": "1"}
        rpc.triggers["96000014"]["tags"].append(auto_marker)
        code, report, _, _ = self.invoke(["--enable-disabled-trigger", "--yes"], rpc)
        self.assertEqual(code, zpm.OK)
        self.assertEqual([r["trigger_id"] for r in report["triggers"]], ["96000008"])
        self.assertEqual(rpc.triggers["96000014"]["status"], "1")
        rpc = TriggerRpc()
        rpc.triggers["96000001"]["tags"].append(auto_marker)
        code, report, _, _ = self.invoke(["--disable-trigger", "--trigger-id", "96000001", "--yes"], rpc)
        self.assertEqual(code, zpm.API_FAILURE)
        self.assertIn("conflicts", report["error"])
        self.assertFalse(any(m == "trigger.update" for m, _ in rpc.calls))

    def test_tag_changes_and_incomplete_metadata_fail_closed(self):
        rpc = TriggerRpc()
        def recheck(client, params):
            if len(client.calls) == 3:
                client.triggers["96000008"]["tags"] = []
        rpc.before_read = recheck
        code, report, _, _ = self.invoke(["--enable-disabled-trigger", "--yes"], rpc)
        self.assertEqual(code, zpm.SKIPPED)
        self.assertEqual(report["counts"]["skipped"], 1)
        self.assertFalse(any(m == "trigger.update" for m, _ in rpc.calls))
        rpc = TriggerRpc()
        del rpc.triggers["96000008"]["tags"]
        code, report, _, _ = self.invoke(["--enable-disabled-trigger", "--yes"], rpc)
        self.assertEqual(code, zpm.API_FAILURE)
        self.assertIn("tags", report["error"])
        self.assertFalse(any(m == "trigger.update" for m, _ in rpc.calls))

    def test_missing_tag_readback_stops_remaining_trigger_writes(self):
        rpc = TriggerRpc()
        rpc.ignore_tags = True
        code, report, _, _ = self.invoke(["--disable-trigger", "--all", "--yes"], rpc)
        self.assertEqual(code, zpm.API_FAILURE)
        self.assertEqual(report["counts"]["unconfirmed"], 1)
        self.assertGreater(report["counts"]["not_attempted"], 0)
        self.assertEqual(sum(m == "trigger.update" for m, _ in rpc.calls), 1)

    def test_tagged_operations_require_zabbix_8_but_legacy_enable_works(self):
        for action in ("--disable-trigger", "--enable-disabled-trigger"):
            rpc = TriggerRpc()
            rpc.api_version = "7.4.0"
            code, report, _, _ = self.invoke([action, "--all", "--yes"], rpc)
            self.assertEqual(code, zpm.API_FAILURE)
            self.assertIn("requires Zabbix 8.0", report["error"])
            self.assertEqual(rpc.calls, [("apiinfo.version", [])])
        rpc = TriggerRpc()
        rpc.api_version = "7.4.0"
        code, report, _, _ = self.invoke(["--enable-trigger", "--trigger-id", "96000014", "--yes"], rpc)
        self.assertEqual(code, zpm.OK)
        self.assertEqual(next(p for m, p in rpc.calls if m == "trigger.update"),
                         {"triggerid": "96000014", "status": 0})

    def test_unconfirmed_write_and_readback_stop_batch(self):
        for mode in ("bad response", "no state change"):
            with self.subTest(mode=mode):
                rpc = TriggerRpc()
                if mode == "bad response":
                    rpc.update_response = {"triggerids": ["999"]}
                else:
                    rpc.ignore_update = True
                code, report, rpc, _ = self.invoke(["--enable-trigger", "--all", "--yes"], rpc)
                self.assertEqual(code, zpm.API_FAILURE)
                self.assertEqual(report["counts"]["unconfirmed"], 1)
                self.assertEqual(report["counts"]["not_attempted"], 1)
                self.assertEqual(sum(m == "trigger.update" for m, _ in rpc.calls), 1)

    def test_template_or_incomplete_host_metadata_fails_closed(self):
        for status in ("3", None):
            with self.subTest(status=status):
                rpc = TriggerRpc()
                rpc.triggers["96000008"]["hosts"][0]["status"] = status
                code, report, rpc, _ = self.invoke(["--enable-trigger", "--all", "--yes"], rpc)
                self.assertEqual(code, zpm.API_FAILURE)
                self.assertIn("host-level", report["error"])
                self.assertFalse(any(m == "trigger.update" for m, _ in rpc.calls))

    def test_text_raw_demo_and_completion(self):
        code, out, rpc, _ = self.invoke(["--list-disabled-triggers"], json_output=False)
        self.assertEqual(code, zpm.OK)
        self.assertIn("Trigger ID", out)
        self.assertIn("Legacy service is not running", out)
        self.assertNotIn("Event ID", out)
        code, out, _, _ = self.invoke(["--list-disabled-triggers", "--host", "missing"], json_output=False)
        self.assertIn("No matching triggers.", out)
        code, out, _, err = self.invoke(["--list-disabled-triggers", "--raw"], json_output=False)
        self.assertTrue(all(len(line.split(" | ")) == 5 for line in out.splitlines()))
        code, report, external, _ = self.invoke(["--demo", "--enable-trigger", "--trigger-id", "96000014", "--yes"])
        self.assertTrue(report["demo"])
        self.assertEqual(report["counts"]["confirmed"], 1)
        self.assertEqual(external.calls, [])
        for prefix, expected in [("--list-d", "--list-disabled-triggers"), ("--disable", "--disable-trigger"),
                                 ("--enable-t", "--enable-trigger"), ("--enable-d", "--enable-disabled-trigger"),
                                 ("--trigger", "--trigger-id")]:
            self.assertEqual(zpm.completion_candidates([], prefix), [expected])
        self.assertEqual(zpm.completion_candidates([], "--enable"),
                         ["--enable-disabled-trigger", "--enable-trigger"])

    def test_interactive_confirmation_previews_fixed_trigger_plan(self):
        rpc = TriggerRpc()
        with patch.dict(os.environ, {}, clear=True), patch("zpm.interactive_terminal", return_value=True), \
                patch("builtins.input", return_value="n") as prompt, \
                contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
            code = zpm.main(["--disable-trigger", "--trigger-id", "96000001"], rpc=rpc)
        self.assertEqual(code, zpm.SKIPPED)
        self.assertIn("PREVIEW", out.getvalue())
        self.assertIn("Cancelled; no triggers were changed.", out.getvalue())
        self.assertIn("1 trigger", prompt.call_args.args[0])
        self.assertFalse(any(m == "trigger.update" for m, _ in rpc.calls))


class CsvOutputTests(IsolatedTest):
    """CSV is a data stream, not a variation of the human-readable table."""
    def capture_csv(self, args, rpc=None):
        client = rpc if rpc is not None else FakeRpc()
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = zpm.main([*args, "--csv"], rpc=client)
        reader = csv.DictReader(io.StringIO(out.getvalue(), newline=""))
        records = list(reader)
        self.assertIsNotNone(reader.fieldnames)
        self.assertTrue(all(None not in row and None not in row.values() for row in records))
        return code, reader.fieldnames, records, out.getvalue(), err.getvalue()

    def test_complete_escaped_multiline_descriptions_and_no_ansi(self):
        f = FakeRpc()
        name = 'Long "quoted", description é with commas\r\n' + "X" * 250
        f.problems["11"]["name"] = name
        code, header, rows, out, err = self.capture_csv(
            ["--event-id", "11", "--description-length", "4", "--colour",
             "--background", "FF0000", "--foreground", "00FF00"], f)
        self.assertEqual(code, zpm.OK)
        self.assertEqual(err, "")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["Problem"], name.replace("\r\n", "\n"))
        self.assertEqual(rows[0]["Event ID"], "11")
        self.assertTrue(rows[0]["Trigger ID"])
        self.assertIn("Started (UTC)", header)
        self.assertIn("Resolved (UTC)", header)
        self.assertNotIn("Matched:", out)
        self.assertNotIn("Zabbix Problem Manager CLI", out)
        self.assertNotIn("\x1b", out)
        self.assertIn('""quoted""', out)

    def test_formula_like_text_and_controls_are_neutralised(self):
        f = FakeRpc()
        name = ' =SUM(1,2)'
        f.problems["11"]["name"] = name
        code, _, rows, _, _ = self.capture_csv(["--event-id", "11"], f)
        self.assertEqual(code, zpm.OK)
        self.assertEqual(rows[0]["Problem"], "'" + name)
        for value in ("=1+1", "+1", "-1", "@test", "  =1", "\ttext", "\ntext", "＝1"):
            self.assertTrue(zpm.csv_cell(value).startswith("'"))
        self.assertEqual(zpm.csv_cell("normal, \x1btext"), "normal,  text")
        self.assertEqual(zpm.csv_cell(None), "")
        # JSON continues to preserve original strings, unlike the safety
        # prefix added for CSV intended for spreadsheets.
        code, report, _ = run(["--event-id", "11"], f)
        self.assertEqual(report["problems"][0]["problem"], name)

    def test_all_statuses_dates_suppression_and_empty_headers(self):
        code, header, rows, _, err = self.capture_csv(["--demo", "--status", "any"])
        self.assertEqual(code, zpm.OK)
        self.assertEqual({row["Status"] for row in rows}, set(zpm.STATUSES))
        self.assertIn("DEMO", err)
        by_id = {row["Event ID"]: row for row in rows}
        self.assertTrue(by_id["97000012"]["Started (UTC)"])
        self.assertTrue(by_id["97000012"]["Resolved (UTC)"])
        self.assertEqual(by_id["97000004"]["Time Left"], "Permanent")
        self.assertEqual(by_id["97000004"]["Suppressed Until (UTC)"], "Permanent")
        self.assertTrue(by_id["97000003"]["Suppressed Until (UTC)"].endswith("+00:00"))
        self.assertEqual(by_id["97000001"]["Resolved (UTC)"], "")
        code, empty_header, rows, out, err = self.capture_csv(["--host", "no-host-matches"])
        self.assertEqual(code, zpm.OK)
        self.assertEqual(empty_header, header)
        self.assertEqual(rows, [])
        self.assertEqual(len(out.splitlines()), 1)
        self.assertEqual(err, "")

    def test_write_outcomes_trigger_schema_and_failure_diagnostics(self):
        f = FakeRpc()
        code, header, rows, _, err = self.capture_csv(["--close", "--event-id", "11", "--dry-run"], f)
        self.assertEqual(code, zpm.OK)
        self.assertEqual(header[:2], ["Outcome", "Eligible"])
        self.assertEqual(rows[0]["Outcome"], "planned")
        self.assertEqual(rows[0]["Eligible"], "True")
        self.assertIn("Detail", header)
        self.assertIn("DRY RUN", err)
        self.assertFalse(f.writes)
        code, header, rows, _, err = self.capture_csv(["--demo", "--list-disabled-triggers"])
        self.assertEqual(code, zpm.OK)
        self.assertEqual(header, ["Trigger ID", "Status", "Severity", "Host", "Technical Host", "Trigger"])
        self.assertEqual({r["Trigger ID"] for r in rows}, {"96000008", "96000014"})
        code, header, rows, _, err = self.capture_csv(
            ["--demo", "--enable-trigger", "--trigger-id", "96000014", "--yes"])
        self.assertEqual(code, zpm.OK)
        self.assertEqual(rows[0]["Outcome"], "confirmed")
        self.assertEqual(rows[0]["Status"], "enabled")
        self.assertIn("WARNING:", err)
        failing = TriggerRpc()
        failing.ignore_update = True
        code, header, rows, out, err = self.capture_csv(["--enable-trigger", "--all", "--yes"], failing)
        self.assertEqual(code, zpm.API_FAILURE)
        self.assertEqual({row["Outcome"] for row in rows}, {"unconfirmed", "not_attempted"})
        self.assertNotIn("ERROR:", out)
        self.assertIn("ERROR:", err)
        class BrokenRpc:
            def call(self, method, params):
                raise zpm.ApiError("read failed")
        code, header, rows, out, err = self.capture_csv(["--list"], BrokenRpc())
        self.assertEqual(code, zpm.API_FAILURE)
        self.assertEqual(rows, [])
        self.assertEqual(len(out.splitlines()), 1)
        self.assertIn("ERROR: read failed", err)

    def test_format_precedence_and_no_interactive_csv_write(self):
        self.assertFalse(zpm.parse([]).csv)
        with patch.dict(os.environ, {"ZPM_CSV": "1"}):
            self.assertTrue(zpm.parse([]).csv)
            self.assertFalse(zpm.parse(["--no-csv"]).csv)
            a = zpm.parse(["--json"])
            self.assertTrue(a.json)
            self.assertFalse(a.csv)
            a = zpm.parse(["--raw"])
            self.assertTrue(a.raw)
            self.assertFalse(a.csv)
        with patch.dict(os.environ, {"ZPM_JSON": "1", "ZPM_RAW": "1", "ZPM_CSV": "1"}):
            a = zpm.parse([])
            self.assertTrue(a.json)
            self.assertFalse(a.csv or a.raw)
            a = zpm.parse(["--no-json"])
            self.assertTrue(a.csv)
            self.assertFalse(a.raw)
            a = zpm.parse(["--csv"])
            self.assertTrue(a.csv)
            self.assertFalse(a.raw or a.json)
        with patch.dict(os.environ, {"ZPM_CSV": "bad"}):
            self.assertFalse(zpm.parse(["--no-csv"]).csv)
            with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):
                zpm.parse([])
            self.assertIn("ZPM_CSV", err.getvalue())
        for flag in ("--json", "--raw"):
            with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):
                zpm.parse(["--csv", flag])
            self.assertIn("Choose one output format", err.getvalue())
        with patch.object(zpm, "interactive_terminal", return_value=True), \
                contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):
            zpm.parse(["--close", "--event-id", "11", "--csv"])
        self.assertIn("requires --yes or --dry-run", err.getvalue())

    def test_csv_bypasses_pager_recent_setting_query_and_completion(self):
        f = FakeRpc()
        with patch.object(zpm, "interactive_terminal", return_value=True), \
                patch.object(zpm, "interactive_pager", side_effect=AssertionError("CSV paged")), \
                patch.object(zpm, "read_recent_period", side_effect=AssertionError("CSV requested display period")):
            code, header, rows, out, err = self.capture_csv(["--status", "resolved", "--pager"], f)
        self.assertEqual(code, zpm.OK)
        self.assertFalse(any(method == "settings.get" for method, params in f.calls))
        self.assertEqual(zpm.completion_candidates([], "--cs"), ["--csv"])
        self.assertEqual(zpm.completion_candidates([], "--no-cs"), ["--no-csv"])
        for flag in ("--help", "--help-all", "--help-examples"):
            with contextlib.redirect_stdout(io.StringIO()) as out, self.assertRaises(SystemExit):
                zpm.parse([flag])
            self.assertIn("--csv", out.getvalue())


class UnixPagerTests(IsolatedTest):
    """Simulate Unix paging decisions on every platform, with no live API."""
    def test_pager_setting_is_unix_only(self):
        for platform, value, expected in [
            ("posix", "less -R", "less -R"),
            ("posix", "   ", None),
            ("nt", "less -R", None),
        ]:
            with self.subTest(platform=platform, value=value), \
                    patch.object(zpm.os, "name", platform), patch.dict(os.environ, {"PAGER": value}):
                self.assertEqual(zpm.unix_pager_setting(), expected)
        with patch.object(zpm.os, "name", "posix"):
            self.assertIsNone(zpm.unix_pager_setting())

    def test_external_pager_argv_credentials_and_early_quit(self):
        text = "Report č\n"
        stream = io.StringIO()
        with patch.dict(os.environ, {"ZPM_API_TOKEN": "secret", "ZABBIX_API_TOKEN": "legacy",
                                     "ZPM_TOKEN_FILE": "/token", "ZABBIX_API_TOKEN_FILE": "/legacy-token",
                                     "LESS": "-R", "TERM": "xterm"}), \
                patch("zpm.subprocess.run", return_value=zpm.subprocess.CompletedProcess([], 0)) as run:
            self.assertTrue(zpm.external_pager(text, stream, '"my pager" -R --prompt "hello world"'))
            args, kwargs = run.call_args
            self.assertEqual(args[0], ["my pager", "-R", "--prompt", "hello world"])
            self.assertEqual(kwargs["input"], text.encode("utf-8"))
            self.assertIs(kwargs["stdout"], stream)
            self.assertFalse(kwargs["shell"])
            self.assertFalse(kwargs["check"])
            self.assertEqual(kwargs["env"]["LESS"], "-R")
            self.assertEqual(kwargs["env"]["TERM"], "xterm")
            for key in ("ZPM_API_TOKEN", "ZABBIX_API_TOKEN", "ZPM_TOKEN_FILE", "ZABBIX_API_TOKEN_FILE"):
                self.assertNotIn(key, kwargs["env"])
            # Shell metacharacters remain literal argv, not evaluated.
            zpm.external_pager(text, stream, "less -R ; echo test")
            self.assertEqual(run.call_args.args[0], ["less", "-R", ";", "echo", "test"])
        for returncode, handled in ((0, True), (-2, True), (130, True), (1, False)):
            with patch("zpm.subprocess.run", return_value=zpm.subprocess.CompletedProcess([], returncode)):
                self.assertEqual(zpm.external_pager(text, stream, "less -R"), handled)
        for error, handled in ((FileNotFoundError(), False), (KeyboardInterrupt(), True)):
            with patch("zpm.subprocess.run", side_effect=error):
                self.assertEqual(zpm.external_pager(text, stream, "less -R"), handled)
        with patch("zpm.subprocess.run") as run:
            for setting in ('"', " ", "''"):
                self.assertFalse(zpm.external_pager(text, stream, setting))
            run.assert_not_called()

    def test_real_external_pager_pipe(self):
        # Exercise the actual subprocess transport even on Windows, where
        # the policy deliberately never selects PAGER. The harmless child
        # acts as a pager that simply echoes what it receives on stdin.
        text = "first line č\nsecond line\n"
        command = shlex.join([sys.executable, "-c",
            "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())"])
        with tempfile.TemporaryFile(mode="w+b") as output:
            self.assertTrue(zpm.external_pager(text, output, command))
            output.seek(0)
            self.assertEqual(output.read(), text.encode("utf-8"))

    def test_long_list_prefers_external_pager_and_preserves_colour(self):
        @contextlib.contextmanager
        def fake_colour(stream, enabled):
            yield enabled
        with patch.object(zpm, "interactive_terminal", return_value=True), \
                patch("shutil.get_terminal_size", return_value=os.terminal_size((120, 5))), \
                patch.object(zpm, "unix_pager_setting", return_value="less -R"), \
                patch.object(zpm, "external_pager", return_value=True) as external, \
                patch.object(zpm, "interactive_pager") as internal, \
                patch.object(zpm, "report_colour", side_effect=fake_colour), \
                contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
            code = zpm.main(["--demo", "--background", "112233", "--foreground", "EEEEEE"])
        self.assertEqual(code, zpm.OK)
        self.assertEqual(out.getvalue(), "")
        external.assert_called_once()
        internal.assert_not_called()
        text, stream, setting = external.call_args.args
        self.assertIn("Matched: 13", text)
        self.assertIn("\x1b[", text)
        self.assertIn("48;2;17;34;51", text)
        self.assertEqual(setting, "less -R")

    def test_fallback_and_paging_overrides(self):
        with patch.object(zpm, "interactive_terminal", return_value=True), \
                patch("shutil.get_terminal_size", return_value=os.terminal_size((120, 5))), \
                patch.object(zpm, "unix_pager_setting", return_value="missing-pager"), \
                patch.object(zpm, "external_pager", return_value=False) as external, \
                patch.object(zpm, "interactive_pager") as internal, \
                contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(zpm.main(["--demo"]), zpm.OK)
            external.assert_called_once()
            internal.assert_called_once()
            self.assertEqual(out.getvalue(), "")
            for args in (["--no-pager"], ["--raw"], ["--json"], ["--csv"],
                         ["--close", "--event-id", "97000001", "--dry-run"]):
                with self.subTest(args=args):
                    external.reset_mock()
                    internal.reset_mock()
                    self.assertEqual(zpm.main(["--demo", *args]), zpm.OK)
                    external.assert_not_called()
                    internal.assert_not_called()
            with patch.dict(os.environ, {"ZPM_PAGER": "0"}):
                self.assertEqual(zpm.main(["--demo"]), zpm.OK)
                external.assert_not_called()
                internal.assert_not_called()
                self.assertEqual(zpm.main(["--demo", "--pager"]), zpm.OK)
                external.assert_called_once()
                internal.assert_called_once()
            external.reset_mock()
            internal.reset_mock()
            with patch("shutil.get_terminal_size", return_value=os.terminal_size((120, 200))):
                self.assertEqual(zpm.main(["--demo"]), zpm.OK)
                external.assert_not_called()
                internal.assert_not_called()
            with patch.object(zpm, "interactive_terminal", return_value=False):
                self.assertEqual(zpm.main(["--demo"]), zpm.OK)
                external.assert_not_called()
                internal.assert_not_called()

    def test_help_prefers_external_and_never_retries_configured_shell_command(self):
        class Terminal(io.StringIO):
            def isatty(self):
                return True
        with patch("sys.stdin", Terminal()), \
                patch("shutil.get_terminal_size", return_value=os.terminal_size((80, 8))), \
                patch.object(zpm, "unix_pager_setting", return_value="less -R"), \
                patch.object(zpm, "external_pager", return_value=True) as external, \
                patch.object(zpm, "interactive_help_pager") as internal, \
                contextlib.redirect_stdout(Terminal()) as out:
            for flag in ("-h", "--help-all", "--help-examples"):
                external.reset_mock()
                with self.assertRaises(SystemExit) as exc:
                    zpm.main([flag])
                self.assertEqual(exc.exception.code, 0)
                external.assert_called_once()
                self.assertIn("Examples:", external.call_args.args[0])
                internal.assert_not_called()
            external.reset_mock()
            with self.assertRaises(SystemExit):
                zpm.main(["--help", "--no-pager"])
            self.assertIn("Examples:", out.getvalue())
            external.assert_not_called()
            internal.assert_not_called()

        with patch("sys.stdin", Terminal()), \
                patch("shutil.get_terminal_size", return_value=os.terminal_size((80, 8))), \
                patch.object(zpm, "unix_pager_setting", return_value="bad command"), \
                patch.object(zpm, "external_pager", return_value=False) as external, \
                patch.object(zpm, "interactive_help_pager", side_effect=OSError("no VT")) as internal, \
                patch("pydoc.pager") as system_pager, contextlib.redirect_stdout(Terminal()) as out:
            zpm.parser().print_help()
            external.assert_called_once()
            internal.assert_called_once()
            system_pager.assert_not_called()
            self.assertIn("Examples:", out.getvalue())


class SortTests(IsolatedTest):
    """Sorting must never widen selection or alter the fixed action plan."""
    def test_sort_options_defaults_and_environment(self):
        a = zpm.parse(["--demo"])
        self.assertIsNone(a.sort_by)
        self.assertFalse(a.reverse)
        for field in zpm.SORT_FIELDS:
            self.assertEqual(zpm.parse(["--demo", "--sort-by", field.upper()]).sort_by, field)
        with patch.dict(os.environ, {"ZPM_SORT_BY": "host", "ZPM_REVERSE": "1"}):
            a = zpm.parse(["--demo"])
            self.assertEqual(a.sort_by, "host")
            self.assertTrue(a.reverse)
            a = zpm.parse(["--demo", "--sort-by", "severity", "--no-reverse"])
            self.assertEqual(a.sort_by, "severity")
            self.assertFalse(a.reverse)
        with contextlib.redirect_stderr(io.StringIO()) as err:
            with self.assertRaises(SystemExit):
                zpm.parse(["--demo", "--sort-by", "bogus"])
            self.assertIn("Sort field must be one of", err.getvalue())
        with patch.dict(os.environ, {"ZPM_SORT_BY": "bogus"}):
            with contextlib.redirect_stderr(io.StringIO()) as err:
                with self.assertRaises(SystemExit):
                    zpm.parse(["--demo"])
                self.assertIn("ZPM_SORT_BY", err.getvalue())
            self.assertEqual(zpm.parse(["--demo", "--sort-by", "date"]).sort_by, "date")

    def test_trigger_sort_scope_and_unfiltered_write_guard(self):
        for field in ("date", "time-left"):
            with patch.dict(os.environ, {"ZPM_SORT_BY": field}):
                self.assertIsNone(zpm.parse(["--demo", "--list-disabled-triggers"]).sort_by)
            with contextlib.redirect_stderr(io.StringIO()) as err:
                with self.assertRaises(SystemExit):
                    zpm.parse(["--demo", "--list-disabled-triggers", "--sort-by", field])
                self.assertIn("only available for problem reports", err.getvalue())
        with contextlib.redirect_stderr(io.StringIO()) as err:
            with self.assertRaises(SystemExit):
                zpm.parse(["--demo", "--close", "--sort-by", "severity", "--yes"])
            self.assertIn("unfiltered write", err.getvalue())

    def test_numeric_and_missing_values(self):
        rows = [
            {"id": "permanent", "status": "suppressed", "suppress_until": 0, "severity": 1},
            {"id": "long", "status": "suppressed", "suppress_until": 5000, "severity": 3},
            {"id": "unknown", "status": "suppressed", "severity": -1},
            {"id": "short", "status": "suppressed", "suppress_until": 1010, "severity": 5},
            {"id": "open", "status": "active", "severity": 0},
            {"id": "same", "status": "suppressed", "suppress_until": 1010, "severity": 5},
        ]
        def ids(field, reverse=False):
            return [r["id"] for r in zpm.sort_report_rows(rows, field, reverse, 1000)]
        self.assertEqual(ids("time-left"), ["short","same","long","permanent","unknown","open"])
        self.assertEqual(ids("time-left", True), ["permanent","long","short","same","unknown","open"])
        self.assertEqual(ids("severity"), ["short","same","long","permanent","open","unknown"])
        self.assertEqual(ids("severity", True), ["open","permanent","long","short","same","unknown"])
        self.assertEqual([r["id"] for r in rows], ["permanent","long","unknown","short","open","same"])

    def test_date_and_text_use_full_values_and_stable_ties(self):
        rows = [
            {"id": "first", "status": "active", "started_utc": "2026-01-03",
             "hosts": ["zHost"], "problem": "Long Z"},
            {"id": "second", "status": "closed", "started_utc": "2026-01-01",
             "resolved_utc": "2026-01-04", "hosts": ["Ahost"], "problem": "Long A"},
            {"id": "third", "status": "resolved", "started_utc": "2026-01-05",
             "technical_hosts": ["ahost"], "problem": "long a"},
            {"id": "missing", "status": "active"},
        ]
        def ids(field, reverse=False):
            return [r["id"] for r in zpm.sort_report_rows(rows, field, reverse, 0)]
        self.assertEqual(ids("date"), ["second","first","third","missing"])
        self.assertEqual(ids("date", True), ["first","second","third","missing"])
        self.assertEqual(ids("host"), ["second","third","first","missing"])
        self.assertEqual(ids("problem"), ["second","third","first","missing"])
        self.assertEqual(ids("problem", True), ["first","second","third","missing"])
        self.assertEqual(ids("status"), ["first","missing","second","third"])

    def capture(self, args):
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
            code = zpm.main(["--demo", "--no-pager", *args])
        self.assertEqual(code, zpm.OK)
        return out.getvalue()

    def test_all_output_formats_have_same_explicit_order(self):
        for field in zpm.SORT_FIELDS:
            for reverse in ([], ["--reverse"]):
                with self.subTest(field=field, reverse=reverse):
                    args = ["--sort-by", field, *reverse]
                    expected = [r["event_id"] for r in json.loads(self.capture([*args, "--json"]))["problems"]]
                    records = list(csv.DictReader(io.StringIO(self.capture([*args, "--csv"]))))
                    self.assertEqual([r["Event ID"] for r in records], expected)
                    for flags in ([], ["--raw"]):
                        ids = re.findall(r"^(\d+)\s*\|", self.capture([*args, *flags]), re.M)
                        self.assertEqual(ids, expected)
        expected = [r["event_id"] for r in json.loads(self.capture(["--sort-by", "date", "--reverse", "--json"]))["problems"]]
        self.assertEqual(re.findall(r"^(\d+)\s*\|", self.capture(["--reverse"]), re.M), expected)

    def test_trigger_problem_sort_and_reverse(self):
        args = ["--list-disabled-triggers", "--sort-by", "problem", "--reverse"]
        rows = json.loads(self.capture([*args, "--json"]))["triggers"]
        names = [row["trigger"].casefold() for row in rows]
        self.assertGreater(len(names), 1)
        self.assertEqual(names, sorted(names, reverse=True))
        self.assertEqual([r["Trigger ID"] for r in csv.DictReader(io.StringIO(self.capture([*args, "--csv"])))],
                         [r["trigger_id"] for r in rows])

    def test_write_order_is_identical_with_and_without_sort(self):
        args = ["--close", "--event-id", "11", "12", "--yes"]
        code, original, first = run(args)
        code2, sorted_report, second = run([*args, "--sort-by", "host", "--reverse"])
        self.assertEqual(code, zpm.OK)
        self.assertEqual(code2, code)
        self.assertEqual(len(first.writes), 2)
        self.assertEqual(first.writes, second.writes)
        self.assertEqual(original["counts"], sorted_report["counts"])
        self.assertEqual({r["event_id"] for r in original["problems"]},
                         {r["event_id"] for r in sorted_report["problems"]})
        hosts = [", ".join(r["hosts"]).casefold() for r in sorted_report["problems"]]
        self.assertEqual(hosts, sorted(hosts, reverse=True))

    def test_sorted_confirmation_preview_and_final_report(self):
        client = FakeRpc()
        with patch.object(zpm, "interactive_terminal", return_value=True), \
                contextlib.redirect_stdout(io.StringIO()) as out, \
                contextlib.redirect_stderr(io.StringIO()):
            def confirm(prompt):
                self.assertIn("2 eligible problems", prompt)
                self.assertFalse(client.writes)
                self.assertEqual(re.findall(r"^planned\s*\|\s*(\d+)\s*\|", out.getvalue(), re.M),
                                 ["12", "11"])
                return "yes"
            with patch("builtins.input", side_effect=confirm):
                code = zpm.main(["--close", "--event-id", "11", "12",
                                 "--sort-by", "host", "--reverse", "--no-colour"], rpc=client)
            self.assertEqual(code, zpm.OK)
            self.assertEqual(re.findall(r"^confirmed\s*\|\s*(\d+)\s*\|", out.getvalue(), re.M),
                             ["12", "11"])
            self.assertEqual({w["eventids"][0] for w in client.writes}, {"11", "12"})

    def test_completion_and_help(self):
        self.assertEqual(zpm.completion_candidates([], "--sort"), ["--sort-by"])
        self.assertEqual(zpm.completion_candidates(["--sort-by"], "se"), ["severity"])
        self.assertEqual(zpm.completion_candidates([], "--sort-by=ho"), ["--sort-by=host"])
        self.assertEqual(zpm.completion_candidates([], "--rev"), ["--reverse"])
        self.assertEqual(zpm.completion_candidates([], "--no-rev"), ["--no-reverse"])
        self.assertIn("--sort-by", zpm.parser().format_help())
        self.assertIn("ZPM_SORT_BY", zpm.parser().format_help_all())
        self.assertIn("ZPM_REVERSE", zpm.parser().format_help_all())
        self.assertIn("zpm --list --sort-by host", zpm.parser().format_help_examples())


if __name__ == "__main__":
    unittest.main(verbosity=2)
