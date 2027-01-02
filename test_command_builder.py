#!/usr/bin/env python3
"""Optional offline checks for the standalone HTML command builder.

Node is used only to execute the embedded, DOM-independent JavaScript. No
browser, npm package, Zabbix connection or actual write is required. If a
PowerShell 7 executable is available, also exercise real native argument
passing through a harmless wrapper which prints argv instead of running ZPM.
"""
import contextlib
from html.parser import HTMLParser
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import unittest
from unittest.mock import patch

import zpm

HERE = Path(__file__).resolve().parent
NODE = shutil.which("node")
POWERSHELL = shutil.which("pwsh")
NODE_DRIVER = r"""
const fs = require("fs"), vm = require("vm");
const html = fs.readFileSync(process.argv[1], "utf8");
const core = html.match(/<script id="builder-core">([\s\S]*?)<\/script>/)[1];
// Compile both scripts, including the browser-only UI, to catch syntax errors.
for (const match of html.matchAll(/<script[^>]*>([\s\S]*?)<\/script>/g)) {
    new vm.Script(match[1]);
}
const B = vm.runInThisContext(core + ";ZPMBuilder");
const cases = JSON.parse(fs.readFileSync(0, "utf8"));
console.log(JSON.stringify({version:B.VERSION,
    actions:Object.keys(B.ACTIONS),statuses:B.STATUSES,
    severities:B.SEVERITIES,results:cases.map(x=>B.build(x)),
    domainChanges:[B.domainChangeFields("list","disable-trigger"),B.domainChangeFields("enable-trigger","close"),B.domainChangeFields("list","suppress"),B.domainChangeFields("enable-trigger","disable-trigger")]}));
"""


@unittest.skipUnless(NODE, "Node.js is optional (only needed to test the HTML builder)")
class CommandBuilderTests(unittest.TestCase):
    def compose(self, cases):
        invoke = subprocess.run(
            [NODE, "-e", NODE_DRIVER, str(HERE / "zpm-command-builder.html")],
            input=json.dumps(cases), encoding="utf-8", capture_output=True,
            check=True, timeout=20,
        )
        data = json.loads(invoke.stdout)
        self.assertEqual(data["version"], zpm.VERSION)
        self.assertEqual(set(data["actions"]), set(zpm.ACTIONS))
        self.assertEqual(data["statuses"], list(zpm.STATUSES))
        self.assertEqual(data["severities"], list(zpm.SEVERITIES))
        expected=["ids","problem","from","to","age","newerAge","history"]
        self.assertEqual(data["domainChanges"],[expected,expected,[],[]])
        return data["results"]

    def parsed(self, result, env=None, interactive=False):
        self.assertEqual(result["errors"], [], result)
        with patch.dict(os.environ, env or {}, clear=True), \
                patch.object(zpm, "interactive_terminal", return_value=interactive), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            try:
                return zpm.parse(result["args"])
            except SystemExit as exc:
                self.fail(f"Generated invalid command {result['command']}: {err.getvalue()} ({exc.code})")

    def test_every_operation_default_safe_and_valid(self):
        cases = []
        for op in zpm.ACTIONS:
            case = {"operation": op, "demo": True, "host": "nas*", "shell": "bash"}
            if op in zpm.DURATION_ACTIONS:
                case["duration"] = "90d"
            cases.append(case)
        for case, result in zip(cases, self.compose(cases)):
            with self.subTest(operation=case["operation"]):
                a = self.parsed(result)
                self.assertEqual(a.action, case["operation"])
                self.assertTrue(a.demo)
                self.assertEqual(a.host, "nas*")
                self.assertEqual(a.dry_run, a.action not in zpm.READ_ACTIONS)
                self.assertFalse(a.yes)
                self.assertEqual(shlex.split(result["command"]), ["zpm", *result["args"]])

    def test_read_only_default_and_no_implicit_env_write(self):
        result, demo, triggers, force_live, filtered = self.compose([
            {}, {"demo": True}, {"operation":"list-disabled-triggers"},
            {"forceLive":True}, {"host":"nas1"},
        ])
        self.assertEqual(result["command"], "zpm --list")
        self.assertEqual(triggers["command"], "zpm --list-disabled-triggers")
        self.assertEqual(demo["command"], "zpm --list --demo")
        self.assertEqual(force_live["command"], "zpm --list --no-demo")
        self.assertEqual(filtered["command"], "zpm --list --host nas1")
        a = self.parsed(result, {"ZPM_ACTION": "close", "ZPM_YES": "1", "ZPM_DEMO": "1", "ZPM_ALL": "1"})
        self.assertEqual(a.action, "list")
        self.assertTrue(a.demo)
        self.assertFalse(a.all)
        self.assertFalse(a.yes)
        a = self.parsed(result, {"ZPM_ALL":"1","ZPM_ACTION":"close","ZPM_YES":"1"})
        self.assertTrue(a.all)
        self.assertEqual(a.action,"list")
        self.assertFalse(a.yes)
        self.assertFalse(self.parsed(filtered, {"ZPM_ALL":"1"}).all)
        self.assertFalse(self.parsed(force_live, {"ZPM_DEMO":"1"}).demo)
        self.assertTrue(self.parsed(demo, {"ZPM_ACTION":"close","ZPM_YES":"1"}).demo)

    def test_selection_formats_and_options(self):
        args = {
            "operation":"list","host":"nas*","problem":"disk","matching":"partial",
            "statuses":["active","resolved","closed"],"severities":["Warning","High"],
            "ids":"9100013, 9100014","from":"2026-01-01","to":"2026-12-28",
            "age":"1h","newerAge":"24h","history":"90","sort":"severity","direction":"reverse",
            "format":"csv","description":"width","length":"120",
            "pager":"off","colour":"off","theme":"dark","colourMap":"active=red,disabled*=grey",
            "url":"https://example.test:12443/api_jsonrpc.php","tokenFile":"C:\\some folder\\token.txt",
            "ca":"ca.pem","tls":"relaxed","timeout":"40","shell":"bash",
        }
        result = self.compose([args])[0]
        a = self.parsed(result)
        self.assertEqual(a.status, ["active", "resolved", "closed"])
        self.assertEqual(a.severity, [2, 4])
        self.assertEqual(a.event_id, ["9100013","9100014"])
        self.assertEqual(a.host,"nas*")
        self.assertTrue(a.partial)
        self.assertEqual(a.older_than,3600)
        self.assertEqual(a.newer_than,86400)
        self.assertEqual(a.history_days,90)
        self.assertEqual(a.sort_by,"severity")
        self.assertTrue(a.reverse)
        self.assertTrue(a.csv)
        for omitted in ("--no-pager","--no-colour","--description-length","--colour-theme","--colour-map"):
            self.assertNotIn(omitted,result["args"])
        self.assertEqual(a.timeout,40)
        self.assertTrue(a.relaxed_ca)
        self.assertEqual(a.token_file,args["tokenFile"])
        self.assertEqual(shlex.split(result["command"]),["zpm",*result["args"]])

    def test_newer_than_scopes_writes_and_all_clears_the_filter(self):
        scoped, cleared, trigger = self.compose([
            {"operation":"close","newerAge":"2h"},
            {"all":True,"newerAge":"2h"},
            {"operation":"list-disabled-triggers","newerAge":"2h"},
        ])
        self.assertEqual(self.parsed(scoped).newer_than,7200)
        self.assertTrue(self.parsed(scoped).dry_run)
        self.assertIsNone(self.parsed(cleared,{"ZPM_NEWER_THAN":"1h"}).newer_than)
        self.assertIsNone(self.parsed(trigger,{"ZPM_NEWER_THAN":"1h"}).newer_than)

    def test_status_any_and_all_are_distinct(self):
        any_result, all_result = self.compose([
            {"statuses":list(zpm.STATUSES),"history":"90"},
            {"all":True,"host":"stale","problem":"stale","statuses":list(zpm.STATUSES),"history":"90","ids":"123"},
        ])
        self.assertIn("any",any_result["args"])
        a=self.parsed(any_result)
        self.assertEqual(set(a.status),set(zpm.STATUSES))
        self.assertEqual(a.history_days,90)
        a=self.parsed(all_result,{"ZPM_HOST":"nas1","ZPM_STATUS":"active,resolved"})
        self.assertTrue(a.all)
        self.assertIsNone(a.host)
        self.assertIsNone(a.problem)
        self.assertIsNone(a.status)
        self.assertIsNone(a.event_id)
        self.assertNotIn("--history-days",all_result["args"])

    def test_trigger_actions_omit_problem_only_fields(self):
        case={"operation":"disable-trigger","ids":"123, 456","statuses":["active","resolved"],
              "from":"2026-01-01","to":"2026-01-02","history":"30","age":"7d","newerAge":"2d",
              "message":"stale","duration":"90d","sort":"time-left","maxActions":"5"}
        a=self.parsed(self.compose([case])[0])
        self.assertEqual(a.trigger_id,["123","456"])
        self.assertIsNone(a.event_id)
        self.assertIsNone(a.status)
        self.assertIsNone(a.date_from)
        self.assertIsNone(a.newer_than)
        self.assertIsNone(a.duration)
        self.assertIsNone(a.message)
        self.assertIsNone(a.sort_by)
        self.assertEqual(a.max_actions,5)

    def test_enable_zpm_disabled_trigger_scope(self):
        op = {"operation": "enable-disabled-trigger"}
        unrestricted, filtered, all_result = self.compose([op, {**op, "host": "nas*"},
                                                               {**op, "all": True}])
        self.assertEqual(unrestricted["command"], "zpm --enable-disabled-trigger --no-demo --dry-run")
        a = self.parsed(unrestricted, {"ZPM_STATUS": "resolved"})
        self.assertEqual(a.action, zpm.ENABLE_ZPM_DISABLED)
        self.assertIsNone(a.status)
        self.assertTrue(a.dry_run)
        self.assertEqual(self.parsed(filtered).host, "nas*")
        self.assertIsNone(self.parsed(all_result, {"ZPM_HOST": "nas1"}).host)
        self.assertIn("disabled by ZPM", all_result["selected"][0])

    def test_write_guard_and_invalid_inputs(self):
        cases = [
            {"operation":"close"},
            {"operation":"close","statuses":list(zpm.STATUSES[:7])},
            {"operation":"close","statuses":["resolved","closed"]},
            {"operation":"disable-trigger","sort":"host"},
            {"operation":"change-suppression-duration","duration":"90d"},
            {"operation":"suppress","host":"nas1","duration":"366d"},
            {"operation":"suppress","host":"nas1","duration":"0m"},
            {"operation":"suppress","host":"nas1"},
            {"ids":"-1"},{"ids":"1,,2"},{"ids":"18446744073709551616"},
            {"from":"2026-02-30"},{"from":"2026-12-28","to":"2026-12-27"},
            {"age":"0d"},{"newerAge":"0d"},{"newerAge":"bad"},{"age":"2d","newerAge":"1d"},{"statuses":["closed"],"history":"3651"},
            {"description":"width","length":"3"},
            {"operation":"close","host":"nas1","maxActions":"0"},
            {"host":"one\ntwo"},{"url":"http://example.test/api_jsonrpc.php"},
            {"url":"https://user:secret@example.test/api_jsonrpc.php"},
            {"operation":"close","host":"nas1","consent":"apply","ack":False},
        ]
        for case,result in zip(cases,self.compose(cases)):
            with self.subTest(case=case):
                self.assertTrue(result["errors"],result)

    def test_consent_and_environment_override(self):
        cases=[
            {"operation":"close","host":"nas1","consent":"preview"},
            {"operation":"close","host":"nas1","consent":"prompt","format":"json"},
            {"operation":"close","host":"nas1","consent":"apply","ack":True,"format":"csv"},
            {"operation":"suppress","all":True,"duration":"permanent"},
            {"operation":"close-disabled-hosts"},
        ]
        results=self.compose(cases)
        env={"ZPM_YES":"1","ZPM_DRY_RUN":"1","ZPM_JSON":"1","ZPM_ALL":"1"}
        a=self.parsed(results[0],env)
        self.assertIn("--no-demo",results[0]["args"])
        self.assertTrue(a.dry_run)
        self.assertFalse(a.yes)
        self.assertFalse(a.all)
        a=self.parsed(results[1],env,interactive=True)
        self.assertTrue(a.interactive)
        self.assertFalse(a.yes or a.dry_run or a.json or a.csv or a.raw)
        a=self.parsed(results[2],env)
        self.assertTrue(a.yes and a.csv)
        self.assertFalse(a.dry_run or a.json)
        a=self.parsed(results[3])
        self.assertTrue(a.all)
        self.assertEqual(a.duration,0)
        a=self.parsed(results[4],{"ZPM_STATUS":"active,resolved","ZPM_ALL":"1"})
        self.assertTrue(a.dry_run)
        self.assertEqual(a.status,["disabled-host"])
        self.assertFalse(a.all)

    def test_validation_targets_and_required_field_order(self):
        cases = [
            {"operation":"suppress"},
            {"operation":"suppress","consent":"apply"},
            {"operation":"suppress","duration":"90d","all":True},
            {"operation":"close","host":"nas1","consent":"apply"},
            {"operation":"list","description":"width"},
            {"operation":"list","from":"2026-12-28","to":"2026-12-27"},
            {"operation":"close","host":"nas1","maxActions":"0","url":"http://example.test/api_jsonrpc.php"},
            {"badInputs":[{"field":"from","message":"Complete the from field or clear it."}]},
            {"operation":"list-disabled-triggers"},
            {"operation":"close-disabled-hosts"},
        ]
        results=self.compose(cases)
        expected=[
            ["duration","scope-required"],
            ["duration","scope-required","ack"],
            [],
            ["ack"],
            ["length"],
            ["to"],
            ["url","max-actions"],
            ["from"],
            [],
            [],
        ]
        # Every error points to a real, unique HTML element. The required
        # operation fields must be laid out before optional scope filters.
        class Elements(HTMLParser):
            def __init__(self):
                super().__init__()
                self.ids=[]
                self.scope_ids=[]
                self.in_scope=False
            def handle_starttag(self,tag,attrs):
                field=dict(attrs).get("id")
                if tag=="section" and field=="scope-required":
                    self.in_scope=True
                if field:
                    self.ids.append(field)
                    if self.in_scope:
                        self.scope_ids.append(field)
            def handle_endtag(self,tag):
                if tag=="section" and self.in_scope:
                    self.in_scope=False
        elements=Elements()
        elements.feed((HERE/"zpm-command-builder.html").read_text(encoding="utf-8"))
        self.assertEqual(len(elements.ids),len(set(elements.ids)))
        self.assertLess(elements.ids.index("duration"),elements.ids.index("host"))
        self.assertLess(elements.ids.index("host"),elements.ids.index("ack"))
        self.assertLess(elements.ids.index("ack"),elements.ids.index("copy"))
        self.assertIn("scope-text",elements.ids)
        # A required scope is an OR among selectors. The visual group
        # must contain BOTH the select-all checkbox and every filter.
        self.assertTrue({"all","filters","host","problem","statuses","severities",
                         "ids","from","to","age"}.issubset(elements.scope_ids))
        self.assertNotIn("duration",elements.scope_ids)
        # The preview must not contain a second, remote error list.
        self.assertNotIn("validation",elements.ids)
        self.assertNotIn("issues",elements.ids)
        for case,result,fields in zip(cases,results,expected):
            with self.subTest(case=case):
                self.assertEqual([x["field"] for x in result["issues"]],fields)
                self.assertEqual([x["message"] for x in result["issues"]],result["errors"])
                self.assertTrue(all(x in elements.ids for x in fields))
                if not fields:
                    self.parsed(result)

    def test_scope_accepts_each_alternative_independently(self):
        cases=[{"operation":"suppress","duration":"7d",**choice}
               for choice in ({"host":"nas1"},{"problem":"*disk*"},
                              {"statuses":["active"]},{"severities":["High"]},
                              {"ids":"123"},{"from":"2026-01-01"},
                              {"to":"2026-01-31"},{"age":"7d"},{"all":True})]
        for case,result in zip(cases,self.compose(cases)):
            with self.subTest(case=case):
                self.assertEqual(result["issues"],[])
                self.parsed(result)

    def test_machine_formats_and_prompt_preserve_relevant_values(self):
        settings={"description":"width","length":"","colour":"on","pager":"on",
                  "theme":"dark","colourMap":"active=red"}
        csv_report,json_report,raw_report,table_report,prompt,restored = self.compose([
            {**settings,"format":"csv"}, {**settings,"format":"json"},
            {**settings,"format":"raw","length":"80"},
            {**settings,"format":"table"},
            {**settings,"length":"80","format":"csv","operation":"close","host":"nas1","consent":"prompt"},
            {**settings,"format":"csv","operation":"close","host":"nas1","consent":"preview"},
        ])
        for result in (csv_report,json_report,restored):
            self.parsed(result)
            for flag in ("--description-length","--colour","--pager","--colour-theme","--colour-map"):
                self.assertNotIn(flag,result["args"])
        raw=self.parsed(raw_report)
        self.assertTrue(raw.raw)
        self.assertEqual(raw.description_length,80)
        self.assertNotIn("--colour",raw_report["args"])
        self.assertNotIn("--pager",raw_report["args"])
        self.assertEqual([x["field"] for x in table_report["issues"]],["length"])
        a=self.parsed(prompt,{"ZPM_CSV":"1"},interactive=True)
        self.assertTrue(a.interactive and not a.csv)
        self.assertEqual(prompt["format"],"table")
        self.assertEqual(restored["format"],"csv")
        self.assertNotIn("--pager",prompt["args"])
        # Even a native HTML badInput must not block an irrelevant field.
        ignored=self.compose([{"format":"json","badInputs":[{"field":"length","message":"Bad length"}]}])[0]
        self.parsed(ignored)

    def test_unsuppress_overrides_saved_status_without_bypassing_scope(self):
        base={"operation":"unsuppress"}
        valid,invalid,all_result = self.compose([
            {**base,"host":"nas1","statuses":["active"]},base,{**base,"all":True}
        ])
        a=self.parsed(valid,{"ZPM_STATUS":"active,resolved"})
        self.assertEqual(a.status,["suppressed"])
        self.assertEqual(a.host,"nas1")
        self.assertEqual(invalid["issues"][0]["field"],"scope-required")
        self.assertTrue(self.parsed(all_result,{"ZPM_STATUS":"active,resolved"}).all)

    def test_all_severities_do_not_narrow_writes(self):
        severities=list(zpm.SEVERITIES)
        base={"operation":"close","severities":severities}
        cases=[base,{**base,"statuses":list(zpm.STATUSES[:7])},
               {**base,"operation":"disable-trigger"},{**base,"host":"nas1"},
               {**base,"all":True},{**base,"statuses":["active"]}]
        results=self.compose(cases)
        for result in results[:3]:
            self.assertEqual(result["issues"][0]["field"],"scope-required")
            self.assertIn("all severities",result["errors"][0])
        for result in results[3:]:
            self.parsed(result)

    def test_all_scope_summary_matches_operation(self):
        live,demo,triggers=self.compose([{"all":True},{"all":True,"demo":True},
                                          {"all":True,"operation":"list-disabled-triggers"}])
        self.assertIn("all open problems",live["selected"][0])
        self.assertIn("all sample problem statuses",demo["selected"][0])
        self.assertIn("all disabled triggers",triggers["selected"][0])
        self.assertIsNone(self.parsed(live).status)
        self.assertEqual(set(self.parsed(demo).status),set(zpm.STATUSES))

    def test_duration_errors_explain_the_specific_problem(self):
        cases=[{"operation":"suppress","all":True,"duration":duration}
               for duration in ("","7","366d","7d","permanent","0")]
        results=self.compose(cases)
        self.assertIn("Enter a suppression duration",results[0]["errors"][0])
        self.assertIn("Include a time unit",results[1]["errors"][0])
        self.assertIn("must not exceed 365 days",results[2]["errors"][0])
        for result in results[3:]:
            self.parsed(result)

    def test_direct_launcher_and_demo_connection_omission(self):
        cases=[{"launcher":"script","shell":"powershell","demo":True,
                "url":"not a URL","tokenFile":"stale","ca":"stale"},
               {"launcher":"script","shell":"bash"}]
        ps,bash=self.compose(cases)
        self.assertTrue(ps["command"].startswith("py -3 .\\zpm.py "))
        self.assertTrue(bash["command"].startswith("python3 zpm.py "))
        self.assertEqual(shlex.split(bash["command"]),["python3","zpm.py",*bash["args"]])
        a=self.parsed(ps)
        self.assertTrue(a.demo)
        self.assertIsNone(a.url)
        self.assertIsNone(a.token_file)
        self.assertIsNone(a.ca)

    def test_bash_quoting_and_special_values(self):
        values=["O'Brien", 'Service "Dropbox" (test)', "‘smart’ quotes", "a; $(echo TEST) & * ?",
                "-starts-with-dash", "00123", "C:\\folder with space\\", "literal $HOME and `tick`"]
        cases=[{"problem":x,"shell":"bash"} for x in values]
        for value,result in zip(values,self.compose(cases)):
            self.assertEqual(shlex.split(result["command"]),["zpm",*result["args"]])
            self.assertEqual(self.parsed(result).problem,value)

    @unittest.skipUnless(POWERSHELL,"PowerShell 7 not installed")
    def test_real_powershell_wrapper_preserves_native_argv(self):
        values=["O'Brien", 'Service "Dropbox" (test)', "‘smart’ quotes", "a; $(Write-Output TEST) & * ?",
                "-starts-with-dash", "00123", "1e3", "C:\\folder with space\\", "literal $HOME and `tick`"]
        results=self.compose([{"problem":x,"shell":"powershell"} for x in values])
        script=r"""
$ErrorActionPreference = 'Stop'
$payload = [Console]::In.ReadToEnd() | ConvertFrom-Json
$python = $payload.python
function zpm { & $python -c 'import json,sys; print(json.dumps(sys.argv[1:]))' @args }
foreach($command in $payload.commands) {
    & ([scriptblock]::Create($command))
    if ($LASTEXITCODE -ne 0) { throw 'argv collector failed' }
}
"""
        output=subprocess.run([POWERSHELL,"-NoLogo","-NoProfile","-NonInteractive","-Command",script],
                              input=json.dumps({"python":sys.executable,"commands":[r["command"] for r in results]}),
                              encoding="utf-8",capture_output=True,check=True,timeout=30)
        got=[json.loads(line) for line in output.stdout.splitlines() if line.strip()]
        self.assertEqual(got,[r["args"] for r in results],output.stderr)


if __name__=="__main__":
    unittest.main(verbosity=2)
