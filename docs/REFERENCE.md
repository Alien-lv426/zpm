# ZPM CLI - full reference (v1.1.0)

A standalone command-line utility for managing Zabbix
trigger problems and host trigger definitions. It connects directly to the Zabbix JSON-RPC API; no
Zabbix Problem Manager web server, desktop application or Docker container
is needed. Designed for scheduled housekeeping, administration scripts,
cron jobs and PowerShell automation.

## Requirements

- Python 3.10 or later (standard library only; no pip packages).
- **Live mode requires both:** a reachable HTTPS Zabbix API URL (environment
  variable `ZPM_URL` or switch `--url`, e.g. `https://zabbix.example/api_jsonrpc.php`)
  and a valid Zabbix API access token (environment variable `ZPM_API_TOKEN`, or a
  protected token file selected with environment variable `ZPM_TOKEN_FILE` or
  switch `--token-file`). Demo mode, help and version need neither.
- In live mode, an API user with appropriate access to the relevant hosts, triggers,
  events, and problem update operations. Trigger updates additionally require an
  Admin or Super admin API user, access to trigger.update, and write access
  to the relevant host triggers.
- If Zabbix uses a private CA, a PEM CA certificate file.

The API methods and bearer-token authentication target modern Zabbix
releases (7.x/8.x). Tagged disabling and enabling only ZPM-disabled triggers require Zabbix 8.0 or later, which supports manually editing tags on discovered triggers. The regression suite uses a simulated API; trigger-management operations have not yet been comprehensively validated against a live Zabbix server. The same source is intended for Windows, Linux x86-64 and
Linux ARM64 where Python is available.

## Install

Extract the archive. ZPM itself is zpm.py. The release includes two small
launchers, the offline command builder and colour picker, shell completion,
documentation and offline regression tests.

Linux or Raspberry Pi:

    bash ./zpm --help

To install under the command name zpm for your user account:

    mkdir -p "$HOME/.local/bin"
    install -m 0755 zpm "$HOME/.local/bin/zpm"
    install -m 0644 zpm.py "$HOME/.local/bin/zpm.py"
    cp zpm-completion.bash "$HOME/.local/bin/"
    export PATH="$HOME/.local/bin:$PATH"

Ensure that "$HOME/.local/bin" is in PATH. Keep the launcher beside zpm.py.
It calls python3 and preserves arguments and exit status. Without installation,
use bash ./zpm or python3 zpm.py. The old direct executable installation of
zpm.py as zpm remains supported.

Windows, using PowerShell 7 (7.3 or later recommended):

    .\zpm.ps1 --help

Copy zpm.ps1, zpm.py and optionally zpm-completion.ps1 into a directory on
your PATH. For example:

    $dir = 'C:\Tools\zpm'
    New-Item -ItemType Directory -Force $dir | Out-Null
    Copy-Item .\zpm.ps1, .\zpm.py, .\zpm-completion.ps1 $dir
    $env:PATH = "$dir;$env:PATH"
    zpm --version

Add the directory to your user PATH to make this permanent. The wrapper uses
python, then py -3, then python3, and forwards all arguments and the exit code.
It requires Python 3.10 or later. An existing zpm profile function or direct
invocation with py -3 .\zpm.py is still supported. Do not dot-source a launcher:
invoke it as a command. Review any downloaded script before unblocking it
or modifying your PowerShell execution policy.

## Help

    zpm -h
    zpm --help
    zpm --help-examples
    zpm --help-all

`-h` and `--help` are identical concise references to everyday commands,
filters, safety options and examples. `--help-examples` displays just the
practical examples, organized by task. `--help-all` shows the complete switch
reference, advanced configuration, environment defaults and the same detailed
examples. All switches remain available and can be completed with Tab; all
help modes work offline without credentials and use the same pager selection as listings.

## Offline command builder

Open `zpm-command-builder.html` in a modern browser. It works without a
web server, internet connection or Zabbix credentials. Choose what you
want to do, which problems or triggers to select, and how to display the
result. Only options relevant to your chosen operation are shown. Click
**Copy command** and paste the generated command into your terminal.

- PowerShell and Bash output quote spaces, wildcards, apostrophes and other
  shell punctuation. Select the installed `zpm` command or the direct
  Python launcher. PowerShell 7 is recommended for native argument handling,
  especially text containing embedded double quotes.
- Status and severity choices, event/trigger IDs, UTC date bounds, history
  and sorting are available. Choose **Any status** to include all statuses,
  including closed history. **Ignore saved filters — show all open problems**
  clears inherited filters but does not opt into historical recoveries in live
  mode. Demo mode ignores saved selection filters and includes all samples
  unless you select filters explicitly.
- Empty fields use the CLI's usual environment defaults. The browser cannot
  read these variables. The operation is always explicit so a saved write
  action cannot turn a listing into a mutation. Ordinary read-only commands
  stay short (e.g. zpm --list-disabled-triggers), inheriting ZPM_DEMO and
  ZPM_ALL when applicable. Select demo or use Force live mode under Connection
  overrides to explicitly override the demo setting. Writes retain explicit
  mode, confirmation and scope safeguards against inherited defaults.
- Changing operations defaults to preview for writes. You must select a
  narrowing filter or explicitly select all (the three disabled-problem
  cleanup operations already define a scope and explicitly select their
  disabled status to override ordinary listing defaults; enabling triggers
  disabled by ZPM also defines its own tag-based scope). Remove suppression
  automatically selects suppressed problems, overriding ordinary saved status
  defaults, but still requires a narrowing filter or explicit all-scope.
  Selecting every severity or every open status alone is not a narrowing
  filter. A no-prompt write requires an explicit acknowledgement directly
  above Copy command; editing the form clears it. Interactive confirmation
  temporarily uses table output, restoring the chosen format afterwards.
  JSON and CSV hide irrelevant description length, paging and colour options;
  raw keeps description controls but hides paging and colour. Switching between
  problem and trigger operations clears domain-specific text, IDs and dates.
- Required operation choices appear at the top. Missing or invalid fields
  are boxed in red until fixed, with the specific error directly beneath the
  relevant input inside its red box. The command preview stays disabled until
  the issues are corrected. Collapsed sections containing an invalid field
  are flagged on their headings. Any required write scope is highlighted around the entire filter section, including the select-all
  alternative. Only one narrowing filter or explicit all-scope is required.
- Suppression duration, IDs, numeric limits and dates are checked locally;
  Python regex and colour-map expressions are validated by ZPM itself.
  The command is not executed and no credentials are requested or stored.
- Connection overrides, display options and the separate colour picker are
  available in collapsible sections. Live mode still requires ZPM_URL and
  ZPM_API_TOKEN (or a configured/provided token file). Check the generated
  command and your environment before executing it.

The builder intentionally omits the more specialised switches (such as
foreground/background and detailed colour-range styling); use the colour
picker or `zpm --help-all` for these. This is a convenience layer, not a
replacement for CLI validation or live write-plan verification.

## Demo mode: experiment safely

    zpm --demo

Demo mode generates 13 realistic sample problems spanning all six Zabbix
severities and all nine ZPM statuses. It includes recent recoveries, historical
closures, disabled triggers/hosts/items, inaccessible metadata, acknowledgements,
and timed, permanent and maintenance suppressions. No API connection, token or
CA is required. Times are relative to the invocation, so the sample remains fresh.

The ordinary filters, formatting, colour map, pager and action workflows all use
the same code as live mode. For example:

    zpm --demo --status 'disab*'

    zpm --demo --colour-map "active=red:blink,disaster=default:blink"

    zpm --demo --problem "*DNSSEC*" --change-suppression-duration --duration 30d --dry-run

    zpm --demo --problem "*DNSSEC*" --change-suppression-duration --duration 30d --yes

Even with --yes, changes are simulated in memory. All sample problems reset on
each invocation. Demo mode starts with all statuses and ignores inherited live
connection, action and selection defaults (including ZPM_STATUS, ZPM_ALL and
ZPM_HISTORY_DAYS). Explicit command-line selectors still apply. Existing output,
matching and colour preferences are retained; explicit --all and matching-mode
flags have their usual precedence. Write options still require ordinary scope
and confirmation. Reports are labelled DEMO, including a demo flag in JSON and
a diagnostic notice on stderr for raw output.

Set ZPM_DEMO=1 to make demo mode the default; --no-demo overrides it and restores
normal live operation.

## Tab completion

The optional shell completion scripts suggest command-line switches, known
status and severity names (including numbers), and example durations.
They also support comma-separated status/severity lists. The suggestions
come from the installed ZPM version's argument definitions, so the shell
scripts do not need an updated list of switches for each release. Completion
does not contact Zabbix, load credentials, validate environment defaults or
execute the unfinished command. No Python packages or shell modules needed.

### PowerShell (Windows)

Copy zpm.py, zpm.ps1 and zpm-completion.ps1 into your ZPM directory on PATH,
or keep your existing zpm function or executable wrapper.
For example, if the files are in C:\Tools\zpm:

    . "C:\Tools\zpm\zpm-completion.ps1"

Add that same line to your PowerShell profile to enable completion in new
sessions (after defining a custom zpm function, if you use one). Reload with
`. $PROFILE` if desired. Type the beginning of a switch or known value, then
press Tab (or Ctrl+Space to display the menu, with the usual PSReadLine
bindings).

**Recommended optional setting:** if you use PSReadLine, bind Tab to its
interactive completion menu instead of cycling through the candidates:

    Set-PSReadLineKeyHandler -Key Tab -Function MenuComplete

Type `zpm --` and press Tab to see the available switches. Type a prefix
such as `zpm --cl` to narrow the menu, or `zpm --status dis` to see matching
status values. Add the key binding to `$PROFILE` if you want it in every
PowerShell session (after PSReadLine is available). This is a shell-wide
preference, not a ZPM requirement; the completion script does not change it.
See also [PowerShell tab completion](https://learn.microsoft.com/en-us/powershell/scripting/learn/shell/tab-completion).

### Bash (Linux/Raspberry Pi)

With the zpm command already installed on PATH, copy
zpm-completion.bash to a persistent location, for example
$HOME/.local/bin/zpm-completion.bash. Enable it in the current shell:

    source "$HOME/.local/bin/zpm-completion.bash"

Add that line to ~/.bashrc for future interactive shells. It registers
completion for zpm and zpm.py (when invoked as commands); it does not change
the completion configuration for unrelated Python commands.

**Recommended optional setting:** Bash uses GNU Readline. With its usual
`complete` binding, you can have Tab list ambiguous matches immediately,
rather than needing to press it a second time:

    bind 'set show-all-if-ambiguous on'

If you have previously rebound Tab, restore the standard completion binding:

    bind '"\t": complete'

Alternatively, to cycle through candidates on successive Tab presses, use:

    bind '"\t": menu-complete'

Readline's `menu-complete` cycles through possible matches in the command line;
it does not provide the same interactive menu picker as PowerShell's
`MenuComplete`. Choose the behavior you prefer and put the corresponding
`bind` line(s) in `~/.bashrc` for a persistent setting. These settings apply to
all interactive Bash completions, not just ZPM. The completion script leaves
existing Readline preferences alone.
See [Bash's Readline documentation](https://www.gnu.org/software/bash/manual/html_node/Command-Line-Editing.html).

Try typing these and pressing Tab at the end:

    zpm --cl
    zpm --status dis
    zpm --severity hig
    zpm --status active,dis
    zpm --duration per

The last unfinished word is completed; option values such as host names and
problem descriptions remain free-form, with no live Zabbix lookups.
For paths, the shell's ordinary fallback completion applies. Shell
completion is optional and has no effect on existing command syntax,
matching, write confirmation or automation.

Run the optional offline integration tests using PowerShell or Bash:

    pwsh -File ./test_completion.ps1
    bash ./test_completion.bash

The Python regression suite also tests completion without an API client,
including invalid environment settings and write options.

## Connection and credentials

Supply the full API endpoint and a token. ZPM does not store credentials
or print the token. It accepts the token via a protected file or an
environment variable, rather than a command-line token argument that would
normally be recorded in shell history or observable in process listings.

Recommended for automation: a file containing only the API token.
Protect that file so only the appropriate service account can read it.

Linux:

    export ZPM_URL='https://zabbix.example/api_jsonrpc.php'
    export ZPM_TOKEN_FILE="$HOME/.config/zpm/api-token"
    chmod 600 "$ZPM_TOKEN_FILE"
    zpm --list

PowerShell:

    $env:ZPM_URL = 'https://zabbix.example/api_jsonrpc.php'
    $env:ZPM_TOKEN_FILE = 'C:\Secure\zpm-token.txt'
    py -3 .\zpm.py --list

The token file must already exist; create it securely using your normal secret
management process. On Windows secure its NTFS permissions for the running
account. Alternatively have your scheduler or secret manager inject
ZPM_API_TOKEN into the process environment. The legacy name ZABBIX_API_TOKEN
is still accepted if ZPM_API_TOKEN is unset or empty. The command does not prompt
for a password or token and never requires a GUI.

Override the API URL, token-file location or CA independently on a command:

    zpm --url https://zabbix.example/api_jsonrpc.php \
        --token-file /etc/zpm/api-token --ca /etc/zpm/local-ca.pem --list

Precedence:

- --url, then ZPM_URL, then ZABBIX_API_URL.
- --ca, then ZPM_CA, then ZABBIX_CA_FILE, then the normal certificate trust store.
- --token-file, then ZPM_TOKEN_FILE, then ZABBIX_API_TOKEN_FILE, then
  ZPM_API_TOKEN, then ZABBIX_API_TOKEN. A selected token file takes
  priority over either direct token environment variable. A nonempty
  ZPM_API_TOKEN takes precedence over the legacy token.

## Environment-variable defaults

Every operational command-line option has an equivalent ZPM_* environment
variable. Explicit command-line arguments override environment values;
if neither is set, the built-in default applies. Existing ZABBIX_*
connection variables continue to work.

For example, set connection defaults once in your PowerShell session:

    $env:ZPM_URL = 'https://zabbix.example/api_jsonrpc.php'
    $env:ZPM_CA = 'C:\Secure\local-ca.pem'
    $env:ZPM_RELAXED_CA = '1'
    $env:ZPM_TOKEN_FILE = 'C:\Secure\zpm-token.txt'
    py -3 .\zpm.py --list

Or on Linux:

    export ZPM_URL='https://zabbix.example/api_jsonrpc.php'
    export ZPM_CA='/etc/zpm/local-ca.pem'
    export ZPM_RELAXED_CA=1
    export ZPM_TOKEN_FILE='/etc/zpm/api-token'
    zpm --list

These environment settings are optional. Set only those required by your
environment. The CA compatibility option is opt-in; its default continues
to use the normal Python validation settings.

| Command-line switch | Environment variable | Example value |
| --- | --- | --- |
| --demo / --no-demo | ZPM_DEMO | 1 |
| --list | ZPM_LIST | 1 |
| --close | ZPM_CLOSE | 1 |
| --close-disabled-triggers | ZPM_CLOSE_DISABLED_TRIGGERS | 1 |
| --close-disabled-hosts | ZPM_CLOSE_DISABLED_HOSTS | 1 |
| --close-disabled-items | ZPM_CLOSE_DISABLED_ITEMS | 1 |
| --suppress | ZPM_SUPPRESS | 1 |
| --unsuppress | ZPM_UNSUPPRESS | 1 |
| --change-suppression-duration | ZPM_CHANGE_SUPPRESSION_DURATION | 1 |
| --list-disabled-triggers | ZPM_LIST_DISABLED_TRIGGERS | 1 |
| --disable-trigger | ZPM_DISABLE_TRIGGER | 1 |
| --enable-trigger | ZPM_ENABLE_TRIGGER | 1 |
| --enable-disabled-trigger | ZPM_ENABLE_DISABLED_TRIGGER | 1 |
| any operation | ZPM_ACTION | close-disabled-hosts |
| --url | ZPM_URL | https://zabbix.example/api_jsonrpc.php |
| --ca | ZPM_CA | /etc/zpm/local-ca.pem |
| --relaxed-ca / --no-relaxed-ca | ZPM_RELAXED_CA | 1 |
| --token-file | ZPM_TOKEN_FILE | /etc/zpm/api-token |
| (environment only) | ZPM_API_TOKEN | API token (secret) |
| --timeout | ZPM_TIMEOUT | 30 |
| --host | ZPM_HOST | nas1 |
| --problem | ZPM_PROBLEM | Connection lost |
| --severity (repeatable) | ZPM_SEVERITY | high,disaster |
| --status (repeatable) | ZPM_STATUS | active,resolved or any |
| --history-days | ZPM_HISTORY_DAYS | 30 |
| --event-id (repeatable) | ZPM_EVENT_ID | 123456,123457 |
| --trigger-id (repeatable) | ZPM_TRIGGER_ID | 12345,12346 |
| --older-than | ZPM_OLDER_THAN | 7d |
| --newer-than | ZPM_NEWER_THAN | 2h |
| --from | ZPM_FROM | 2026-11-01 |
| --to | ZPM_TO | 2026-11-30 |
| --regex / --no-regex | ZPM_REGEX | 1 |
| --partial / --no-partial | ZPM_PARTIAL | 1 |
| --all / --no-all | ZPM_ALL | 1 |
| --dry-run / --no-dry-run | ZPM_DRY_RUN | 1 |
| --yes / --no-yes | ZPM_YES | 1 |
| --max-actions | ZPM_MAX_ACTIONS | 100 |
| --duration | ZPM_DURATION | 2h |
| --message | ZPM_MESSAGE | Reviewed by housekeeping |
| --full-text / --no-full-text | ZPM_FULL_TEXT | 1 |
| --description-length | ZPM_DESCRIPTION_LENGTH | 120 |
| --raw / --no-raw | ZPM_RAW | 1 |
| --json / --no-json | ZPM_JSON | 1 |
| --csv / --no-csv | ZPM_CSV | 1 |
| --sort-by | ZPM_SORT_BY | date, host, severity, problem, status, time-left |
| --reverse / --no-reverse | ZPM_REVERSE | 1 (reverse the sort order) |
| --pager / --no-pager | ZPM_PAGER | 0 (disable automatic paging; default is 1) |
| (Unix environment only) | PAGER | less -R (optional preferred pager) |
| --colour / --no-colour | ZPM_COLOUR | 0 (disable terminal colours and blink; default is 1) |
| --colour-theme | ZPM_COLOUR_THEME | auto, dark, light |
| --foreground | ZPM_FOREGROUND | C0D0E0 or default |
| --background | ZPM_BACKGROUND | 012456 or default |
| --colour-map (repeatable) | ZPM_COLOUR_MAP | active=red,resolved=00FF00 |

ZPM_API_TOKEN holds the API token directly; it deliberately has no
command-line equivalent. The legacy ZABBIX_API_TOKEN name remains supported
for compatibility, but prefer ZPM_API_TOKEN for new configurations.
There are intentionally no persistent environment switches for --help,
--help-examples, --help-all or --version; invoke those explicitly.

Values use the same syntax and validators as command-line switches.
Boolean values accept 1/0, true/false, yes/no or on/off (case-insensitive).
The corresponding --no-* switch overrides a true environment default.
Repeatable settings use comma-separated values, both on the command line
and in environment variables. The command line also accepts separate values
and repeated switches. Explicit command-line values replace the entire
inherited list rather than append to it.
An empty variable is treated as unset. To remove an inherited individual
scalar filter, unset its environment variable or use --all to deliberately
discard all inherited selection filters.

Precedence and safety details:

- An explicit command-line operation ignores all environment operation
  flags and ZPM_ACTION. Otherwise choose just one action; conflicting
  action defaults are rejected. No action defaults to --list.
- --yes or --dry-run (including their --no-* forms) overrides the entire
  inherited confirmation group. A listing never inherits ZPM_YES.
- Explicit --partial, --regex, --no-partial or --no-regex overrides the
  entire inherited matching mode. ZPM_REGEX and ZPM_PARTIAL cannot both
  be enabled; either negative flag restores default wildcard mode. A mode
  has no effect when there are no host, problem, status or severity-name filters.
- Explicit --all discards inherited selection filters and matching modes;
  it is still an error to combine --all with an explicit selector.
  An explicit selection filter also overrides ZPM_ALL=1.
  Other independent filters combine with AND as before.
- For write actions, only the recovered categories (resolved and closed)
  inherited from ZPM_STATUS are excluded. Other inherited categories remain
  in force. If no open category remains, the command is rejected rather
  than expanding to an unfiltered write. Explicit --status values containing
  a recovered category are always rejected for writes.
- `--change-suppression-duration` intrinsically selects suppressed problems
  and ignores inherited `ZPM_STATUS`, so a usual `active,resolved` listing
  default cannot hide them. Explicit `--status` still restricts the selection.
  Supply a filter (e.g. `--problem`, `--host` or `--event-id`) or `--all`.
- ZPM_DURATION applies to suppression and changing suppression duration;
  ZPM_MESSAGE applies only to write operations. Irrelevant inherited defaults are ignored, while
  invalid explicit command-line combinations remain errors.
- Malformed active environment defaults are reported with the variable
  name and rejected before any API operation. A valid explicit override
  can replace a malformed value.

**Safety:** an environment-only command can perform a write if you explicitly
configure a write action, selection scope and ZPM_YES=1. This is intentionally
supported for scheduling. Do not set broad write actions and ZPM_YES in a
permanent interactive shell profile unless you deliberately want that
behaviour. Connection defaults are convenient and generally appropriate
for a profile; write consent should normally be specific to the invocation
or scheduled job.

Example of previewing a scheduled cleanup with environment defaults:

    export ZPM_ACTION=close-disabled-hosts
    export ZPM_HOST=retired-host
    export ZPM_DRY_RUN=1
    zpm

An explicit zpm --list safely lists matching events rather than executing the
inherited cleanup. To authorize the scheduled cleanup explicitly, zpm --yes
overrides ZPM_DRY_RUN; unset the operation defaults after the job as appropriate.

HTTPS, certificate verification and hostname verification are mandatory.
A supplied PEM CA adds trust to the normal Python/system trust store.
Redirects are rejected and writes are not automatically retried.
There is no insecure mode or automatic online revocation checking.

### Older private CA certificates

Python 3.13 and later enable strict X.509 certificate-extension checks in
their default TLS context. If your trusted private CA's certificate is
rejected because it lacks the key-usage extension, opt into compatibility:

    zpm --ca /etc/zpm/local-ca.pem --relaxed-ca --list

The --relaxed-ca switch removes only the OpenSSL strict X.509 verification
flag. It does NOT disable certificate verification, trust-chain validation,
hostname checks, certificate validity dates or TLS encryption. It can allow
other nonconforming legacy X.509 extensions too; use it only for a trusted
certificate infrastructure. Default Python verification settings are
unchanged when the switch is omitted. Reissuing the CA with appropriate
extensions is the long-term solution.

## Read-only examples

List all visible, currently unresolved trigger problems:

    zpm --list

List all nine supported problem statuses, including recent recoveries and
historical closed problems (the normal history window applies):

    zpm --status any

    zpm --status any --host 'nas*' --history-days 90

Use ZPM_STATUS=any for the same default selection. Other filters still
apply; unlike --all, any does not clear inherited host, problem, severity
or date filters. Explicit --status any is for listing because recovered
problems are read-only. When inherited from the environment, recovered
statuses are excluded for writes; a selection of every open status or every
severity does not itself authorize an unfiltered write. Use another narrowing
filter or --all.

### Sorting reports

    zpm --sort-by host
    zpm --sort-by severity
    zpm --sort-by severity --reverse
    zpm --status suppressed --sort-by time-left
    zpm --status any --sort-by date --reverse --csv

| Sort field | Default direction |
| --- | --- |
| date | Newest first (start time for open problems, recovery time for resolved/closed problems) |
| host | A-Z by displayed host name(s) |
| severity | Highest Zabbix severity first (numeric priority, not the label) |
| problem | A-Z by complete problem description |
| status | A-Z by status name |
| time-left | Shortest suppression time first; permanent suppression after all finite durations |

Text comparisons ignore case. Missing/unknown values, including problems
without a suppression time, remain at the end in either direction. Equal
keys retain their previous ordering. Sorting uses complete values rather
than truncated descriptions or rounded display times.

Use --reverse to flip the direction (e.g. lowest severity first).
Without --sort-by, --reverse selects date (or host for trigger reports).
To set a persistent preference, set ZPM_SORT_BY=host and optionally
ZPM_REVERSE=1. Use --no-reverse to override an inherited reverse setting.
When neither sort nor reverse is requested, report ordering is unchanged:
the normal problem table uses newest displayed time first; raw, CSV,
JSON and write reports keep their original selection order.

Explicit sorting applies to text, raw, JSON, CSV and write previews.
It changes presentation only: never the match set, confirmation scope
or order of actual API updates. It is not a selection filter and does
not authorize an unfiltered write.

Trigger reports support host, severity, status and problem (the full trigger
name). Date and time-left do not apply to trigger definitions; an explicit
request for either is rejected, while an inherited problem-only sort is
ignored so trigger management continues to work.

List problems belonging to the exact host nas1:

    zpm --list --host nas1

Match hosts beginning with nas1 using the default wildcard mode:

    zpm --list --host 'nas1*'

Match any host containing nas without learning pattern syntax:

    zpm --list --host nas --partial

Match any numbered NAS host and either of two problem description terms:

    zpm --list --regex --host '^nas[0-9]+$' --problem 'disk|capacity'

Matches are case-insensitive in all three modes. With ZPM_REGEX=1 or
ZPM_PARTIAL=1 set, the corresponding switch can be omitted. Specify
--no-regex or --no-partial to restore default wildcard matching.

Match a problem description substring, ignoring case:

    zpm --list --problem "Connection lost" --partial

Or use a conventional wildcard pattern:

    zpm --list --problem "*Connection lost*"

Match either of two severities:

    zpm --list --severity high,disaster

List old high-severity problems on one host:

    zpm --list --host nas1 --severity high --older-than 7d

List problems created during an inclusive date range:

    zpm --list --from 2026-11-01 --to 2026-11-30

Use either boundary independently, or specify both for a range. Dates are
calendar dates in UTC and refer to when the problem started, not when it
was last updated or closed. The full final day is included.

List suppressed problems:

    zpm --list --status suppressed

List outstanding problems associated with disabled components:

    zpm --list --status disabled-trigger
    zpm --list --status disabled-host
    zpm --list --status disabled-item

Select the specific disabled category, or use comma-separated statuses to
select several. To list all three disabled categories:

    zpm --status 'disab*'

The bare status disabled is ambiguous in default whole-string matching;
use disabled* instead, or explicitly select substring mode with
--status disabled --partial.
Text listings show the classification in the Status column without extra diagnostic
lines. Use --json to see detailed classification reasons. Write reports retain
explanations and safety diagnostics.
The human-readable report begins with a Showing line describing the
effective status selection after command-line options and environment
defaults have been applied. For example, ZPM_STATUS=active,resolved produces:

    Showing: Active and recently resolved problems
    Recently resolved: Last 5 minutes (from Zabbix's "Display OK triggers for" setting).

The duration above is an example. The CLI reads the actual Zabbix setting
from `settings.get` (`ok_period`), configured in the Zabbix frontend under
Administration > General > Trigger displaying options > Display OK triggers for.
If the setting cannot be read, for example due to an API role restriction,
the listing still succeeds and explicitly reports that the value is
unavailable via API. No default value is assumed.

For closed history, the line identifies the selected recovery window, or
explains when start dates or specific event IDs override the usual window.
The selection is described even if there are zero matches. Other selectors
still restrict the results. Raw and JSON output do not include this wording.

The default text display uses aligned column headings: Event ID, Started
(and Resolved, when relevant), Status, Severity, Host and Problem.
By default Status and Severity use foreground-only colours adapted from the ZPM GUI
palette in ANSI-capable terminals. By default ZPM uses the terminal background and normal text colour; optional report-only base colours are described below. Resolved and Disaster request slow blinking
(SGR 5); terminals that do not support blink display them steadily.
Raw, JSON and redirected output always remain plain text; the built-in pager
preserves colours and column widths when scrolling or wrapping. Use
`--no-colour` or `ZPM_COLOUR=0` to disable both colours and blinking. A nonempty
`NO_COLOR` disables colours by default unless overridden with `--colour` or
`ZPM_COLOUR=1`. Legacy Windows consoles without VT support fall back to plain text.

Colour theme `auto` (default) uses an explicit ZPM background colour if set,
otherwise interprets the `COLORFGBG` background hint if provided by the
terminal, and otherwise assumes a dark terminal. On a white
or light background, use `--colour-theme light` or `ZPM_COLOUR_THEME=light`
for darker, more legible severity/status foregrounds (Warning becomes dark
gold). `--colour-theme dark` explicitly selects the brighter palette: gold Warning,
orange Average, solid red High, blinking red Disaster, solid red active,
blinking green resolved, and subdued blue-grey acknowledged, suppressed,
disabled and closed statuses. A terminal
can have custom colours and may not advertise its background; no automatic
method can guarantee contrast on every arbitrary colour. This setting does
not change the terminal's background or preferences.

### Report foreground and background

`--foreground` / `ZPM_FOREGROUND` sets the normal text colour of ZPM's report;
`--background` / `ZPM_BACKGROUND` sets the background of that report. Both
accept a named colour, six-digit RGB (with or without `#`), or `default` to
restore the terminal's own colour and override an inherited setting.

    zpm --demo --background 012456 --foreground C0D0E0

    zpm --demo --background 00FF00 --foreground FF0000 --colour-theme light

    zpm --background default --foreground default

PowerShell persistent/session defaults:

    $env:ZPM_BACKGROUND = '012456'
    $env:ZPM_FOREGROUND = 'C0D0E0'

Bash:

    export ZPM_BACKGROUND=012456
    export ZPM_FOREGROUND=C0D0E0

The foreground is a base colour: theme status/severity colours and individual
colour-map overrides take precedence. A `default` report-field override uses
this base foreground. The background applies to the report lines (including
padding to the usable terminal width), not the entire terminal or the shell
prompt. ZPM resets ANSI attributes at the end of each printed line; it never
changes the terminal's colour scheme. The pager paints its visible report
area and restores the original screen on exit. Unsupported terminals, raw,
JSON, redirected output and `--no-colour` continue to receive plain text.

Customize any status, severity or report field foreground and background without editing the source. For
example, in PowerShell:

    $env:ZPM_COLOUR_MAP = "active=red,resolved=00FF00,warning=#FFEB3B"

    zpm --colour-map "active=#FF454D,high=orange"

    zpm --demo --colour-map "host=cyan,time=grey,header=white,separator=grey,summary=green"

In addition to the existing status and severity names, the following keys
configure the rest of the human-readable report. They default to the terminal's
normal foreground and background (no blink), so the appearance is unchanged unless customized.

| Colour key | Element |
| --- | --- |
| `event-id` | Event ID column |
| `time` | Time (UTC) column |
| `time-left` | All suppression Time Left values (common fallback) |
| `time-left-days` | Finite suppressions with at least one day left |
| `time-left-hours` | At least one hour but less than one day |
| `time-left-minutes` | Positive remaining time under one hour, including `<1m` |
| `time-left-permanent` | Permanent suppression |
| `time-left-unknown` | Unknown or unverified suppression expiry |
| `time-left-expired` | Suppression deadline already elapsed |
| `time-left[START..END]` | Custom numeric range (see below) |
| `host` | Host column |
| `problem` | Description column |
| `outcome` | Write action outcome column |
| `header` | Column headings or labels in narrow mode |
| `separator` | Table dividers and narrow-mode label colons |
| `banner` | Application/version/action line |
| `scope` | Showing, history and date-range lines |
| `summary` | Matched, eligible, action counts and duration summaries |
| `detail` | Write action explanation lines |
| `warning-message` | Report warnings (separate from the `warning` severity) |
| `error-message` | Report error diagnostics on interactive stderr |

All keys support the same foreground/background, RGB, named colour, default and blink syntax, plus tab
completion. Raw, JSON and redirected output never receive colour escape codes.
Help/usage errors from the argument parser are not report fields.

Colour-map keys accept the same familiar `*` (zero or more characters) and `?`
(exactly one character) wildcards as whole-string filters. They expand against
all supported status, severity and report-field keys, case-insensitively:

    zpm --demo --colour-map 'suppressed=grey,disabled*=grey'

    zpm --demo --colour-map 'disabled*=grey,disabled-host=orange'

    zpm --demo --colour-map 'disabled-????=grey,time*=cyan'

Use `regex:` before an individual key for case-insensitive regular-expression
search on canonical key names (for instance `disabled-host`, not `disabled host`).
Wildcards, regex and exact keys can be mixed in the same palette:

    zpm --demo --colour-map 'regex:^disabled-(host|item)$=grey,disabled-trigger=orange'

    zpm --demo --colour-map 'regex:disabled-.{4,7}=grey,active=red:blink'

Unlike problem selectors, palette matching is independent of `--regex`, `--partial`
and their environment equivalents. This ensures your saved palette is not
reinterpreted whenever you use a different problem filtering mode. Regex commas
inside groups, classes and quantifiers are preserved. Quote patterns for the shell.
An empty or unmatched pattern is an error. Assignments are processed in order,
first the environment then the command line. The last assignment wins for
each matched key unless it uses `-` to preserve an earlier property. `*=default`
resets every custom foreground, background and blink preference to its built-in default.
The same syntax works in `ZPM_COLOUR_MAP` and the colour-value tab completer.

Use a comma-separated list, multiple separate assignments, or repeated
`--colour-map` switches. Names are case-insensitive; use `not-classified`
for the Not classified severity and the usual hyphenated status names such
as `disabled-trigger`. Specify six-digit hexadecimal RGB (with or without
`#`) or a named colour: black, white, red, green, dark-green, yellow,
orange, amber, blue, cyan, magenta, purple, pink, grey or gray. Named `green`
is bright green (`00FF00`). Command-line values override only the matching
keys in `ZPM_COLOUR_MAP`; unspecified colours survive unchanged. Use
`active=default` (or any other key with `default`) to remove an inherited
custom override and use the selected theme's colour for that status or severity,
or the terminal's normal foreground for other report fields. Custom
colours apply in either theme, so choose colours suitable for your terminal
background. All colour-map keys also accept `FOREGROUND/BACKGROUND`:

    zpm --demo --colour-map 'warning=black/FFD54F,average=black/FF9838,high=white/red'

    zpm --demo --colour-map 'disaster=white/red:blink,header=white/123456'

    zpm --demo --colour-map 'disabled*=default/303030'

The slash is optional: existing foreground-only assignments remain valid and
use the report background. Each side accepts the same names, hex RGB or
`default`. For example, `warning=default/black` retains the theme foreground
while setting a black label background, and `warning=black/default` restores
the report background while using black text. An assignment without a dash replaces the
entire previous assignment for that key, so `warning=yellow` clears any
inherited per-key background. `warning=default` resets foreground, background
and blink together. The global `--background` / `ZPM_BACKGROUND` is the base
behind unstyled cells and gaps, not a per-label override. Individual backgrounds
paint only the label's text, never the rest of the console. The pager preserves
both colours when wrapping and scrolling. Tab completion completes colour
names on either side of the slash and blink modifiers after either form.

Use a dash (`-`) for **preserve**, and `default` for **reset**. This is useful
when changing only one property of a colour map loaded from the environment:

    $env:ZPM_COLOUR_MAP = 'high=white/blue:blink'
    zpm --demo --colour-map 'high=-/yellow'
    zpm --demo --colour-map 'high=red/-'
    zpm --demo --colour-map 'high=-/-:steady'
    zpm --demo --colour-map 'high=-/default'

In the first command High stays white and blinking, but changes to yellow
background. The second keeps the blue background and blink policy; the third
changes only blinking. The fourth resets only the background. A dash in any
property makes other omitted properties preserve their inherited values as
well. Without a dash, omitted properties still reset to their existing
built-in defaults, maintaining compatibility with older maps.

| Assignment | Effect on inherited properties |
| --- | --- |
| `high=-/yellow` | Background only; preserves foreground and blink |
| `high=white/-` | Foreground only; preserves background and blink |
| `high=-/-:blink` | Blink only; preserves both colours |
| `high=-/-:default` | Restore theme blink policy only |
| `high=default/-` | Restore theme foreground only |
| `high=-/default` | Restore report background only |
| `high=-` | Preserve all three properties |
| `high=default` | Reset all three properties |

Dash preservation also works in wildcard and regex assignments, and across
repeated `--colour-map` switches. It preserves the last effective assignment
for each matching key, including an earlier reset to default. `:-` explicitly
preserves the blink setting. If no earlier assignment exists, the property
uses its normal default.

By default resolved and Disaster blink, and other status/severity labels are steady.
Append `:blink` or `:steady` to any colour value to override this per label,
`:default` to restore the built-in blink policy or `:-` to preserve the earlier
blink policy:

    $env:ZPM_COLOUR_MAP = "active=FF0000:blink,resolved=00FF00:blink,disaster=default:blink"

    zpm --colour-map "active=default:steady,resolved=default:steady"

`default:blink` and `default:steady` use the selected theme or normal terminal
foreground and base background with the specified blink policy. `default` alone restores theme foreground, base background and blink
policy. A plain custom colour (no suffix) retains the built-in blink policy,
so changing the resolved or Disaster colour alone still blinks. A command-line assignment
without a dash replaces the full inherited assignment for that key. Flashing uses the terminal's
slow-blink SGR attribute; unsupported terminals display the colour steadily.


### Offline colour picker

Open `zpm-colour-picker.html` from the extracted ZIP in a modern browser. It is
self-contained: no server, Python installation, credentials, internet access or
third-party dependencies are needed. It starts with ZPM's built-in dark palette.

- Choose a PowerShell-blue, black, light or custom preview background and text
  colour, and switch between the ZPM dark and light themes. The PowerShell,
  Bash and demo-command exports always include the selected foreground and
  background, applied to ZPM's own report only.
- Edit any of the status, severity, report-field and Time Left keys using the native
  foreground and background colour pickers or six-digit RGB hex inputs. Enter
  `default` to reset either colour independently. Use Default, Steady or Blink
  for each key. Reset restores both colours and the theme's blink policy.
- Inspect all 13 demo problems in the live terminal preview. Blinking labels
  animate automatically, unless the browser requests reduced motion. Optionally
  show sample write/diagnostic output.
- Copy the generated colour-map value for `ZPM_COLOUR_MAP`, PowerShell settings,
  Bash exports (including the report foreground and background), or a
  `zpm --demo` command that resets inherited colour-map
  overrides for that one invocation so the preview is reproducible.
- Import the value of an existing `ZPM_COLOUR_MAP`. The editor understands
  exact keys, `*` and `?` wildcards, foreground/background pairs, named colours,
  RGB, blink modifiers and dash preservation,
  expanding them in order. Preserve applies to earlier assignments within the
  pasted map; the offline editor cannot read your shell environment. The
  generated map is expanded to explicit values so it reproduces the preview. Python `regex:`
  keys remain supported by the CLI but are deliberately rejected by the editor
  rather than silently interpreted using JavaScript's different regex rules.

The **Time left** tab includes the common column colour, six duration
categories and an Add duration range form. Ranges can be configured with
foreground, background and blinking, imported from an existing map, removed,
and exported in all four formats. The preview colours the matching demo rows;
not every possible range has a corresponding demo row.

The Colour map tab exports only the per-field map. PowerShell, Bash and Demo
command include the selected foreground and background settings as well.
These colours are applied only to ZPM's output.
The picker never accesses real Zabbix data or changes environment variables
itself. Copy the generated settings to apply them. Reloading the page restores
the defaults. Actual blinking depends on the terminal; the browser also honours
reduced-motion preferences.

The Time (UTC) column shows a single timestamp to the minute (Z suffix):
start time for open problems, recovery time for resolved and closed problems.
If recovery time could not be retrieved, it shows (Unknown), not the start time.
There are no recovery continuation lines. Normal listings sort by this displayed
time, newest first; missing times sort last. Write reports also have a labelled
Outcome column. Raw and JSON retain their original order and seconds, and raw retains its original
single-line combined timestamp for compatibility with existing scripts.
A successful listing with no matches shows `No matching problems.` instead of
an empty table, in green when colours are enabled (the existing `summary`
colour-map key can override it). Scope, errors and unmatched-ID warnings remain
visible; raw and JSON output are unchanged.

### Colouring remaining suppression time

    zpm --demo --colour-map 'time-left-days=cyan,time-left-hours=amber,time-left-minutes=red,time-left-permanent=grey'

    zpm --demo --colour-map 'time-left[1d..7d]=orange,time-left[0..1h]=red:blink'

The built-in dark and light themes use normal text for days, amber for hours,
red for minutes/expired, and muted colours for permanent/unknown. A common
`time-left` override is inherited by all categories unless that category has
its own override. Each foreground, background and blink attribute is inherited
independently; `default` removes the specific override and restores inheritance.

Custom range keys use `time-left[START..END]` with a **start-inclusive,
end-exclusive** interval. Bounds use the same s/m/h/d/w duration syntax as
`--duration`, or zero. Leave the start empty for zero or the end empty for
no upper limit (e.g. `time-left[7d..]=cyan`). Only positive finite remaining
time matches ranges; permanent, unknown and elapsed expiries have their
own categories. Matching uses exact remaining seconds, not the rounded
Time Left value, so 59m59s matches `[0..1h]` and 1h matches `[1h..1d]`.

If ranges overlap, the last matching configured rule wins. Its unspecified
attributes inherit the category, then the common key, then the theme.
Equivalent bounds normalize to the same rule (60m = 1h); `-` preserves an
individual attribute of that rule. Reset a range with `=default`, or reset
all duration overrides with `time-left*=default`. Wildcards and `regex:`
keys can target declared ranges, and `*=default` clears inherited ranges too.
Quote maps containing brackets or wildcards in PowerShell and Bash. Save
persistent rules in `ZPM_COLOUR_MAP`; command-line rules overlay them.

When at least one event is suppressed, a compact `Time Left` column appears
next to Status. It shows days (e.g. `3d`), hours if less than a day (`7h`),
or minutes if less than an hour (`15m`), rounded up to the displayed unit.
For example, 89 days and 23 hours displays as `90d`, 23 hours and 59 minutes
as `24h`, and 59 minutes and 30 seconds as `60m`. An imminent expiry shows
`<1m`; an elapsed expiry shows `0m`. Permanent and unknown durations
show `Permanent` and `Unknown`; other events leave the column blank.
If multiple suppressions exist, the latest reported expiry is used (or
permanent if any suppression has no expiry). Raw mode sends the event ID
and time left to stderr, preserving its existing stdout row format. Suppressed JSON rows include `suppress_until`
(Unix timestamp, zero for permanent, null for unknown) and `suppress_until_utc`
(an ISO timestamp for a finite expiry, otherwise null).

In an interactive terminal, the table adapts to console width. Long host
names wrap within their column; descriptions may be shortened further to
fit the remaining space. --full-text wraps the complete description instead
of truncating it. In an especially narrow terminal where the full table
cannot fit, ZPM displays labelled event records. Redirected ordinary text
does not depend on terminal width.

For header-free pipe-separated rows without column padding, banners or totals:

    zpm --raw

Set ZPM_RAW=1 to make this the default; --no-raw overrides it for a single
invocation. In raw mode stdout contains only event rows. Write diagnostics, unmatched IDs, write summaries, safety notices and errors are sent to
stderr so they are not mistaken for rows. Write outcomes retain the
traditional [outcome] prefix. Raw descriptions still obey --description-length
or --full-text; fields are not delimiter-escaped, so use --json when a
machine-readable format with complete, unambiguous data is required.
An explicit positive format switch overrides all inherited output formats.
Explicit --json still takes precedence over explicit --raw; --csv cannot
be combined with explicit --json or --raw. Without a positive CLI format,
inherited formats are considered in the order JSON, CSV, then raw.
JSON retains its existing schema, with additional expiry fields for suppressed events.

### CSV export

Export problem or trigger listings to spreadsheet-friendly UTF-8 CSV:

    zpm --status any --history-days 90 --csv > problems.csv

    zpm --list-disabled-triggers --csv > disabled-triggers.csv

    zpm --demo --csv > demo-problems.csv

CSV uses comma-separated fields, column headings, complete descriptions,
standard CSV quoting (including commas, double quotes and multiline
descriptions), and separate start/recovery UTC timestamps at full precision.
Problem rows also include Trigger ID, suppression Time Left/expiry,
severity, visible and technical host names, and classification reason.
The column layout is consistent even when a particular field is blank or
there are no matching rows (the header is always present). Trigger rows use
their own stable schema without event dates. Write reports include Outcome,
Eligible and Detail. For example, preview a batch without writing:

    zpm --close --host nas1 --dry-run --csv > preview.csv

CSV emits only headers and data rows on stdout: no colour, pager, banner,
prompt or summary. Warnings, demo notices, errors, unmatched IDs and write
summaries go to stderr. CSV writes, like JSON/raw writes, require --dry-run
or --yes even in an interactive terminal. Check the process exit code;
a failed query can produce a header-only CSV.

As a spreadsheet safety measure, leading formula-like cells (for example
those beginning with =, +, - or @ after whitespace) are prefixed with an
apostrophe. Nonprinting control characters other than line breaks and
tabs are replaced with spaces; line endings inside text fields are
normalised. Use JSON for exact unmodified strings. When importing into
Excel, import IDs as text to avoid automatic numeric rounding; do not
enable formula evaluation for untrusted data.

Set ZPM_CSV=1 to choose CSV by default; --no-csv disables it, while
--json or --raw explicitly overrides it. CSV always includes complete
descriptions regardless of --description-length or --full-text.

PowerShell can also parse the output directly:

    zpm --status any --csv | ConvertFrom-Csv

For older Windows PowerShell, use Set-Content -Encoding utf8 to save UTF-8
instead of relying on the shell's redirection encoding:

    zpm --status any --csv | Set-Content -Encoding utf8 problems.csv

Select exact event IDs:

    zpm --list --event-id 123456,123457

Text results limit problem descriptions to 80 characters by default. Long
ones retain their beginning and end, separated by `...`, so a final status
such as "is not running (startup type automatic)" stays visible. To show the
complete text or customize the limit:

    zpm --list --full-text
    zpm --list --no-full-text
    zpm --list --description-length 120

Set ZPM_FULL_TEXT=1 or ZPM_DESCRIPTION_LENGTH=120 for a persistent preference.
An explicit --description-length overrides inherited full-text mode; an
explicit --full-text takes precedence over any length. To restore compact
output for one invocation, use --no-full-text, which uses the configured
ZPM_DESCRIPTION_LENGTH (80 by default) without requiring another option.
Alternatively specify a different --description-length or set ZPM_FULL_TEXT=0.
All boolean preferences support corresponding --no-* overrides. Operations
are mutually exclusive choices; use --list to override an inherited action.
Lengths must be integers of at least four characters.
The normal console table can shorten descriptions further to fit the
available width. --full-text preserves the complete description and wraps
it inside the description column. Raw text output is unaffected by the
console width; JSON and CSV are always untruncated.

This is display-only, for text listings and write reports. Filters, write
selection and JSON use the original complete description; CSV does not truncate descriptions. Use --full-text
on dry runs whenever you need to inspect complete descriptions before a write.

Return JSON suitable for scripts:

    zpm --list --host nas1 --json

The list action is the default, so zpm --host nas1 is equivalent to
zpm --list --host nas1. Listing is always read-only. You may also supply
--list --all --dry-run; all and dry-run are optional for a full listing.
Run zpm --help for a quick reference, zpm --help-examples for practical examples,
or zpm --help-all for the complete reference.
In an interactive terminal, long listings and help are automatically paged.
On Linux, macOS and other Unix-like systems, ZPM respects the conventional
PAGER environment variable, including quoted paths and arguments:

    export PAGER="less -R"
    zpm --help-all
    zpm --status any

Use an ANSI-aware pager (e.g. less -R) to retain ZPM's report colours,
or use --no-colour with a pager that does not support ANSI sequences.
The external command receives the report on standard input and controls
its own navigation, wrapping and header handling. It is run directly
without shell evaluation; ZPM does not pass its token or token-file
environment settings to the child. No external pager is required.

Unset PAGER or use an empty value to select ZPM's own bidirectional pager.
An invalid/unavailable pager or a failed pager invocation falls back to
the built-in pager; if the terminal cannot support it, output is printed
normally (the existing unconfigured help fallback is unchanged).
On Windows, the built-in pager remains the first choice, with the
existing fallback behaviour.

The built-in pager uses an alternate screen that is restored on exit.
Use Up/Down for one line, PgUp/PgDn for a page, Home/End for the beginning/end,
Space for a page down, B for a page up, and Q or Esc to quit. The status line
shows the visible line range. Modern Windows and Unix terminals support the
pager; legacy or non-VT terminals fall back to plain text (or the system pager for help).
Piped or redirected help remains complete plain text. Example groups are
separated by blank lines.

Listings that fit on one screen print normally. For longer listings the report
context and column headings stay visible while the rows scroll, provided the
terminal is tall enough. Raw, JSON, CSV, piped and redirected output, and all write
previews and results are never paged. Use `--no-pager` to disable paging for
one invocation, or set `ZPM_PAGER=0` to disable it by default. `--pager`
overrides that preference and restores automatic paging (not forced paging). PAGER never overrides an explicit --no-pager or a disabled ZPM_PAGER setting.
The default list continues to query **open problems only**. Both recently
resolved problems and historical closed problems are explicitly opt-in and
read-only.

## Recently resolved problems and closed history

v0.17 separates the two recovery views, matching the GUI editions' concept:

| Status | Scope |
| --- | --- |
| resolved | Recently recovered problems retained by Zabbix's OK-display period (problem.get with recent=true). |
| closed | Retained recovered problem history (event.get), with the recovery-time lookback or explicit start-date range. |

To show active and recently resolved problems together:

    zpm --list --status active,resolved

Or set the default for PowerShell:

    $env:ZPM_STATUS = "active,resolved"

On POSIX shells:

    export ZPM_STATUS=active,resolved

No separate recent-days option is needed. This listing uses a single
problem.get query and does not scan historical events. An inherited
ZPM_HISTORY_DAYS does not affect it. Normal text output makes one additional
read-only settings.get call to report Zabbix's actual OK-display period.
This does not modify or enforce that setting: Zabbix still determines which
recent recoveries are returned. Raw and JSON output skip the additional call.

**Migration from v0.13–v0.16:** the former broad resolved history is now
called closed. Both manual and automatic recoveries remain included in this
historical category, preserving the CLI's existing archive contents. (The
GUI editions offer a separate preference to exclude automatic recoveries.)

List problems recovered within the last 30 days:

    zpm --list --status closed

Extend the recovery-time lookback, optionally filtering by host or severity:

    zpm --list --status closed --history-days 90 --host 'nas*'

Or request a particular retained historical problem event ID regardless of
its resolution date:

    zpm --list --status closed --event-id 123456

Set ZPM_HISTORY_DAYS=90 to change the default history window. Valid values
are 1-3650 days. Explicit --history-days requires --status closed; the
environment variable is ignored on other listings. The history window is
based on recovery time; --from/--to, --older-than and --newer-than refer to when the
original problem STARTED.

An explicit start-date boundary (--from and/or --to) or --newer-than, including inherited
settings, overrides the built-in or environment recovery lookback. For example:

    zpm --status closed --from 2026-01-01 --to 2026-01-02

This searches retained events beginning in that date range, regardless of
when they recovered; the 30-day default does not restrict it. If you also
explicitly supply --history-days on the command line, both filters apply.
Explicit event IDs bypass the recovery window; other selectors still apply.
These rules avoid silently losing older recovered events. Zabbix retention,
token permissions and the response-size safety limit constrain availability.

Closed can include recent recoveries within its history window. If both
resolved and closed are requested, each original problem ID appears once;
a recent recovery is labelled resolved. Date filters on resolved alone
restrict only the recent set and never silently expand it to the archive.

Historical trigger/host configuration may be unavailable or have changed;
the original problem name and severity are used, with visible associated
host names if available. Both text categories display start and resolution
times in UTC. JSON recovered rows add recovery_event_id, resolved_utc, and
duration_seconds. Missing recovery times remain null. JSON report metadata
uses recent_resolved for the recent view, and closed_history (formerly
resolved_history) for the historical window.

Neither resolved nor closed can be explicitly requested for a write
operation, even a dry-run. A mixed ZPM_STATUS listing default such as
active,resolved automatically narrows to active for writes. A recovered-only
default must be overridden with an appropriate open status. Default
listings remain unresolved-only.

## Closing problems

Use the same filters as an ordinary listing, adding --close:

    zpm --problem server --partial
    zpm --problem server --partial --close

In an interactive terminal (normal text output), the close command displays
the eligible plan, then asks whether to proceed. Only y or yes authorises
the write; Enter, no, other responses, EOF or Ctrl+C cancel without changes.
The same interactive confirmation applies to suppression, unsuppression
and disabled-component cleanup. A fixed set of candidates is confirmed:
new events appearing while the prompt is open cannot join the batch.
All existing eligibility checks, batch limits and per-event revalidation apply.

Always preview a new command with --dry-run:

    zpm --close --host nas1 --severity high --dry-run

Then run the same operation without user interaction:

    zpm --close --host nas1 --severity high --yes

Close problems whose descriptions contain Connection lost and are at least
seven days old (preview before applying):

    zpm --close --problem "*Connection lost*" --older-than 7d --dry-run
    zpm --close --problem "*Connection lost*" --older-than 7d --yes

Close a specific event and add an optional comment in the Zabbix action log:

    zpm --close --event-id 123456 --message "Reviewed by housekeeping" --yes

Clean up outstanding problems whose triggers are explicitly disabled:

    zpm --close-disabled-triggers --dry-run
    zpm --close-disabled-triggers --yes

Clean up outstanding problems associated with explicitly disabled hosts:

    zpm --close-disabled-hosts --host retired-host --dry-run
    zpm --close-disabled-hosts --host retired-host --yes

Clean up outstanding problems associated with explicitly disabled items:

    zpm --close-disabled-items --dry-run
    zpm --close-disabled-items --yes

Each disabled-component action defines its own explicit selection scope,
so --all is not required. Ordinary --close excludes all disabled-component
categories. Host cleanup requires every associated host to be explicitly
disabled, with matching host metadata from both the event and trigger.
A mixed enabled/disabled multi-host trigger cannot qualify for host cleanup.
Item cleanup requires explicit disabled item metadata, complete item states,
and consistent associated host metadata. Missing or contradictory metadata
does not qualify as disabled. Each action requires the trigger to permit
manual closure; the program cannot override Zabbix permissions or configuration.
Actions close eligible outstanding event problems only; they do not enable,
disable or otherwise edit the associated host, item or trigger.

Closing a problem does not fix its underlying condition or modify the
trigger. Zabbix may subsequently raise a new problem.

## Suppression

Suppress matching problems for two hours (duration is mandatory):

    zpm --suppress --host nas1 --duration 2h --dry-run
    zpm --suppress --host nas1 --duration 2h --yes

Suppress an exact event indefinitely:

    zpm --suppress --event-id 123456 --duration permanent --yes

Or use the equivalent shorthand:

    zpm --suppress --event-id 123456 --duration 0 --yes

`ZPM_DURATION=0` is also accepted as a default for permanent suppression.

Remove manual suppression:

    zpm --unsuppress --host nas1 --status suppressed --dry-run
    zpm --unsuppress --host nas1 --status suppressed --yes

Change existing manual suppression durations (preview, then confirm):

    zpm --problem "*DNSSEC*" --change-suppression-duration --duration 30d --dry-run

    zpm --problem "*DNSSEC*" --change-suppression-duration --duration 30d

Use `--duration 0` or `--duration permanent` to make timed suppression indefinite.
As with other actions, `--yes` bypasses confirmation for deliberate automation.
The new action ignores inherited `ZPM_STATUS`, but honors explicit status filters
and all other selection criteria. It needs a scope filter or `--all`; the
`--max-actions` limit counts events, not API requests. Each eligible event
must have exactly one verified manual suppression with a known expiry.
Maintenance-only, overlapping manual/maintenance, or ambiguous suppressions
are reported ineligible and are not changed. An already permanent event
requested to remain permanent is skipped without removing its suppression.
Ordinary `--suppress` refuses already suppressed events rather than silently
submitting an API operation that may be skipped.

**Important limitation:** the Zabbix API documents suppressing an already
suppressed event as a skipped operation. Changing the duration is not atomic.
ZPM processes one exact event at a time: confirm removal of the old manual
suppression, wait until the server actually reports it unsuppressed, apply
one new suppression with the requested duration, and verify the resulting
expiry. Each finite expiry is calculated when that event is re-suppressed.
Read-only polling allows up to 15 seconds per transition (individual API
request timeouts also apply); no mutation is retried automatically. During
the gap Zabbix may send notifications. If interrupted or a request fails,
the event may remain unsuppressed; check its current state before retrying.
The remaining batch is stopped rather than risking more partial changes.
An optional message is added once, to the new suppression request.

In JSON, `suppression_change_warning` describes this risk;
`suppression_change_stage` records how far each attempted event progressed.
The original `suppress_until` stays unchanged for audit purposes, and
`new_suppress_until` / `new_suppress_until_utc` identify the replacement
expiry once calculated (confirmation requires stage `verified`). The text
Time Left column shows the new duration after verification, or Unknown if
an attempted change could not be verified.

API reference: https://www.zabbix.com/documentation/8.0/en/manual/api/reference/event/acknowledge


Manual unsuppression requires evidence of manual suppression; it does not
remove host maintenance. If both maintenance and manual suppression apply,
the maintenance can continue to keep the event suppressed.

An optional --message can be added to any write operation. The message is
sent as an event comment in the same API request.

## Managing trigger definitions

These operations change the Zabbix trigger itself, not individual problem
events. A disabled trigger is no longer evaluated until enabled again.
Permanent suppression is different: it silences the current problem while
monitoring continues. Prefer suppression when the issue is still relevant.

List all accessible disabled host triggers, including triggers that have
never generated a problem or have no outstanding problems:

    zpm --list-disabled-triggers

    zpm --list-disabled-triggers --host 'nas*'

    zpm --list-disabled-triggers --problem 'disk|capacity' --regex

The report includes Trigger ID, Status, Severity, Host and Trigger. The
status means whether the trigger definition is enabled, not the state of
any problem event, host or item. Disabled hosts are included. Actual
template definitions are excluded; their host-level inherited triggers
can be selected if the API allows the update. A trigger can reference
multiple hosts: matching any associated technical or visible host name
selects the whole trigger, and the report shows its associated hosts.

Preview disabling matching **enabled** triggers, then run the same command
without --dry-run for interactive confirmation:

    zpm --disable-trigger --host storage-03 --problem '*archive_mounts*' --dry-run

    zpm --disable-trigger --host storage-03 --problem '*archive_mounts*'

Use an exact trigger ID from the preview to target only a single trigger
definition. An event ID is not a trigger ID.

    zpm --disable-trigger --trigger-id 12345 --dry-run

    zpm --disable-trigger --trigger-id 12345 --yes

On Zabbix 8 or later, disabling a trigger adds the manual trigger tag
`disabled-by=zpm` in the same API update as the status change. All other
manual and automatic tags are preserved. No local journal is required.
ZPM never adds its marker to triggers already disabled.

To undo ZPM's own disabling, use:

    zpm --enable-disabled-trigger --dry-run

    zpm --enable-disabled-trigger

    zpm --enable-disabled-trigger --host 'nas*'

The exact, manually assigned trigger-local tag defines the operation's
scope; no additional filter or --all is necessary. Host, description,
severity and trigger ID filters can narrow it further. --all clears
inherited filters but still selects only disabled triggers with the marker.
The tag is removed on re-enabling through ZPM. If you re-enable a trigger
outside ZPM, remove the reserved tag yourself to avoid leaving a stale
ownership marker. An arbitrary user-created tag of the same name and value
is indistinguishable from the marker, so reserve that pair for ZPM.

On Zabbix versions older than 8, tagged disabling and the tag-based undo
operation are rejected before writes; ordinary --enable-trigger still
works using the original status-only update.

Re-enable matching **disabled** triggers:

    zpm --enable-trigger --trigger-id 12345 --dry-run

    zpm --enable-trigger --trigger-id 12345 --yes

    zpm --enable-trigger --host storage-03 --problem '*archive_mounts*' --dry-run

Trigger actions share the host, problem (expanded trigger description),
severity and exact ID filters. The matching rules, including literal,
wildcards, --partial and --regex, are unchanged. --trigger-id accepts
multiple IDs, either comma separated, space separated or repeated.

The four actions have ZPM_ environment equivalents in the defaults table.
ZPM_TRIGGER_ID applies only to trigger actions. Common selection filters
(ZPM_HOST, ZPM_PROBLEM, ZPM_SEVERITY) still apply. Inherited event-only
settings (such as ZPM_STATUS=active,resolved, ZPM_EVENT_ID, ZPM_FROM,
ZPM_TO, ZPM_OLDER_THAN, ZPM_NEWER_THAN, ZPM_HISTORY_DAYS, ZPM_DURATION and ZPM_MESSAGE)
are ignored for trigger actions. Explicit event-only options are rejected
with the conflicting action and an explanation of how to correct the command.
In particular, remove --status (including --status any) when disabling or
re-enabling triggers. For example:

    zpm --problem '*SyncoveryCL*' --disable-trigger --dry-run

This targets matching enabled triggers, even those with no outstanding
problems. To select problem events instead, use --list and --status.
Use --all on a listing to clear
inherited filters, or on a write to explicitly select every eligible
trigger; use --dry-run to review that scope first.

The ordinary enable and disable write actions require a filter or --all.
The tag-based enable action has an intrinsic scope. All three require
preview/confirmation or --yes and respect --max-actions (default 100). Only editable host-level
triggers in the required starting state are selected. Each exact trigger
ID and its selection metadata is revalidated immediately before writing;
ZPM sends the ID, new enabled/disabled status, and complete manual tag set
when a tag needs changing. Automatically discovered tags are protected by
Zabbix 8 and are not written back as manual tags. ZPM reads the resulting
status and tags back before reporting confirmed. JSON reports on Zabbix 8
trigger writes include disabled_by_zpm (the observed manual marker).
Any
unconfirmed update stops the batch without automatic retries. This is not
an atomic multi-trigger transaction, and simultaneous external edits may
race the pre-write validation. Re-enabling a trigger can generate fresh problems
and notifications. Preview is not a substitute for appropriate permissions.

These commands do not acknowledge, suppress or close any existing problem.
Zabbix itself may react to trigger state changes. To list outstanding
problems whose triggers are disabled, the existing
`zpm --status disabled-trigger` remains available; to close eligible
outstanding problems on disabled triggers, use --close-disabled-triggers.
Neither of those existing commands changes a trigger definition.

Try the new operations entirely offline:

    zpm --demo --list-disabled-triggers

    zpm --demo --disable-trigger --host demo-web01 --dry-run

    zpm --demo --enable-trigger --trigger-id 96000014 --yes

    zpm --demo --enable-disabled-trigger --dry-run

The demo includes a disabled trigger that has never produced a sample
problem. Changes are simulated and discarded on exit. Trigger reports
support --full-text, --description-length, --raw, --json, --csv, --sort-by, --reverse, paging for
read-only listings, and existing colour settings. Trigger ID and Trigger
use the event-id and problem colour keys; disabled uses disabled-trigger,
and enabled uses the resolved foreground/background colours without blinking.
JSON trigger reports contain a triggers array and unmatched_trigger_ids
instead of problems and unmatched_event_ids. Raw trigger rows contain
Trigger ID | Status | Severity | Host | Trigger (write outcomes are
prefixed as in problem reports).

## Selecting problems

Different types of filter are combined with AND. Repeated severities,
statuses and event IDs within the same filter type are combined with OR.

The three list filters accept each of these equivalent forms, including
when invoked through a PowerShell wrapper:

    zpm --status active,suppressed
    zpm --status "active,suppressed"
    zpm --status active suppressed
    zpm --status active --status suppressed

For comma-separated values containing spaces, quote the complete list.
For individual names containing spaces, quote the individual name.
Every member is validated; an empty or invalid member rejects the command.
Host names and problem descriptions remain scalar text filters, so commas
in those strings are not split. Status and severity patterns can also be combined with
commas; in regex mode only top-level, unescaped commas separate patterns
(commas within groups, character classes and quantifiers are preserved).

| Switch | Meaning |
| --- | --- |
| --host NAME | Case-insensitive whole host name by default; `*` and `?` are wildcards. nas1 does not match nas10. Enabled problems are matched against monitored hosts. |
| --problem TEXT | Case-insensitive whole problem description by default; `*` and `?` are wildcards. |
| --partial | Match plain text as a substring in host, description, status and severity-name filters. Explicit `*` and `?` still use whole-value wildcard matching. |
| --regex | Search anywhere in the host name, description, status name and severity name using Python regular expressions; use anchors for exact or prefix matches. |
| --severity VALUE | Exact number 0-5 or name/pattern; accepts wildcards, substring or regex matching against severity names. Multiple values separated by commas or spaces, or repeated switches. |
| --status VALUE | any (all statuses), active, acknowledged, suppressed, disabled-trigger, disabled-host, disabled-item, unavailable, resolved, closed; accepts wildcards, substring or regex patterns. Multiple values separated by commas or spaces, or repeated switches. Resolved is recent, closed is historical. Both are opt-in and read-only. |
| --history-days DAYS | Closed-history recovery-time lookback (default 30; 1-3650 days). Start dates or --newer-than override the default; explicit --history-days intersects both. Event IDs bypass it. |
| --event-id ID | Exact event ID; multiple IDs separated by commas or spaces, or repeated switches. |
| --trigger-id ID | Exact trigger ID (only trigger actions); same multiple-ID syntax. |
| --older-than DURATION | At least this much time since the problem started (inclusive). |
| --newer-than DURATION | At most this much time since the problem started (inclusive). |
| --from YYYY-MM-DD | Problem start on or after this UTC date (inclusive). |
| --to YYYY-MM-DD | Problem start on or before this UTC date (inclusive). |
| --all | Explicit unfiltered scope for write actions; cannot be combined with selection filters. |

Relative age filters use the original problem start time, not recovery time.
They accept positive durations in s, m, h, d or w, up to 3650 days.
Use both for an inclusive range; the minimum must not exceed the maximum.
Unknown start times cannot match an age filter. Explicit age switches override
their matching environment variables. Demo ignores inherited selectors.

    zpm --list --newer-than 2h
    zpm --list --older-than 1h --newer-than 24h
    zpm --close --host 'nas*' --newer-than 30m --dry-run

Age filters can combine with absolute UTC dates and other problem filters.
They are not valid for trigger-definition actions. Explicit --all clears
inherited age filters but cannot be combined with explicit age filters.
--newer-than bounds closed history by start time; explicit --history-days
also constrains recovery time. --older-than alone retains the normal closed
history lookback. JSON includes age_range with inclusive minimum_seconds and
maximum_seconds (null for an omitted bound).

Example: zpm --list --host 'nas*' --severity high

### Three matching modes

The selected mode applies to --host, --problem, --status and severity names. All modes ignore
case; different filter types must all match. Host filters match
technical or visible names, subject to the existing monitored-host checks.

| Input | Mode | Meaning |
| --- | --- | --- |
| `--host nas1` | Default | Matches nas1 only, not nas10. |
| `--host 'nas1*'` | Default | Matches any name beginning with nas1. |
| `--host 'nas?'` | Default | Matches nas followed by exactly one character. |
| `--host nas1 --partial` | Partial | Matches any name containing nas1. |
| `--host 'nas1*' --partial` | Partial with wildcard | Matches names beginning with nas1. |
| `--host '^nas[12]'` with --regex | Regex | Matches names beginning with nas1 or nas2. |
| `--host '^nas1$' --regex` | Regex | Matches only nas1. |
| `--host nas1 --regex` | Regex | Matches any host name containing nas1, including nas10. |
| `--problem '*disk*'` | Default | Matches descriptions containing disk. |
| `--problem disk --partial` | Partial | Matches descriptions containing the literal text disk. |
| `--problem 'disk\|capacity' --regex` | Regex | Matches descriptions containing either pattern. |
| `--status 'disab*'` | Default | Matches disabled-trigger, disabled-host, disabled-item only. |
| `--status disabled --partial` | Partial | Matches all three disabled statuses. |
| `--status 'disabled-(host|item)' --regex` | Regex | Matches disabled-host and disabled-item only. |
| `--status 'disab*,active'` | Default | Matches disabled categories and active problems. |
| `--severity 'h*,dis*'` | Default | Matches High and Disaster. |
| `--severity 'High*' --partial` | Partial with wildcard | Matches High. |
| `--severity warn --partial` | Partial | Matches Warning. |
| `--severity 'high\|disaster' --regex` | Regex | Matches High and Disaster. |
| `--severity '2,h*'` | Default | Matches Warning and High. |

Each status pattern is matched against the fixed list of recognised status
names before any API call, not against host names or problem descriptions.
The union of the matching statuses is used, with duplicates removed.
Every pattern must match at least one recognised status or the command
fails with a usage error. ZPM_STATUS accepts the same patterns and respects
the effective matching mode. For example, in PowerShell:

    $env:ZPM_STATUS = "active,disab*"

Quote wildcards to prevent shell expansion. A status pattern such as '*'
also includes resolved and closed, so it can request historical queries.
Write actions reject any explicitly requested expansion containing a
read-only recovered status. A mixed expansion inherited from ZPM_STATUS
excludes recovered statuses, but rejects a recovered-only selection.
All existing action-specific eligibility and confirmation checks remain in force.

Default mode treats everything other than `*` (zero or more characters)
and `?` (exactly one character) literally. For example `nas1.example.test` has
literal dots, and an item name with square brackets needs no escaping.
Partial mode matches plain text as a literal substring. Explicit `*` and
`?` work exactly as they do in default wildcard mode, regardless of
whether --partial was supplied or inherited through ZPM_PARTIAL=1.
This is decided independently for each filter expression: plain text
`--problem disk` can search anywhere while `--host 'nas1*'` still
restricts matches to host names beginning with nas1. A wildcard pattern
does not acquire extra implicit leading or trailing wildcards in partial
mode. To match an actual asterisk or question mark in text, use escaped
regex expressions `\*` or `\?` with --regex.
Regex mode uses Python regular-expression search rather than whole-string
matching. No leading or trailing `.*` is required: `disk` matches anywhere
in a description, including the beginning or middle. Use `^disk` for the
beginning, or `^disk$` for the entire description. Similarly, regex
`nas1` matches names containing nas1 (including nas10); `^nas1$` matches
only nas1. Regex `nas1*` repeats the preceding `1` and is not equivalent
to a wildcard. A standalone `*` is invalid in regex mode. To match a
literal dot with regex, use `\.`.

Quote expressions in the shell, especially wildcard and regex patterns.
Invalid regex syntax is rejected before contacting Zabbix. Switches that
are not text selectors (URL, token file, comments, numeric severity, event
ID, dates and durations) retain their existing formats. Always preview a
new or migrated write command with --dry-run.

Date bounds accept real dates only, with exact YYYY-MM-DD syntax. Reversed
ranges are rejected before contacting Zabbix. The filters can be combined
with host, severity, status, age and other selectors; a date range itself
is a selection scope for a write, so --all is neither required nor allowed.
For example: zpm --close --to 2026-11-30 --dry-run

The normal Time (UTC) column shows the start of open problems and the recovery
of resolved/closed problems. JSON includes started_utc and, for recovered rows,
resolved_utc and recovery_event_id. Date filters still use the start time, not
the displayed recovery time. When date
filters are used the report also contains the requested inclusive UTC start
date range.

If a trigger involves multiple hosts, an event matches when at least one
appropriate host matches. Case-insensitive matching means differently cased
names are equivalent. Broad wildcard, partial or regular expression filters can match many hosts. Always preview broad write selections with --dry-run.

Severities: 0 Not classified, 1 Information, 2 Warning, 3 Average,
4 High, 5 Disaster. Quote multiword severity names if using names.
The same matching rules as statuses apply to severity names, including
ZPM_SEVERITY; unmatched patterns or empty list members are errors before
any API call. Numeric values 0-5 remain exact in every mode, and patterns
match names rather than numeric representations. The legacy not-classified
and not_classified spellings also work. In wildcard and partial modes,
hyphens and underscores in severity-name patterns stand for spaces.
For example:

    zpm --severity 'h*,dis*'
    zpm --severity 'warning|average' --regex
    zpm --severity 4,5

In PowerShell, set a default using the same syntax:

    $env:ZPM_SEVERITY = "h*,dis*"

Event IDs remain exact numeric identifiers in all matching modes.

Duration syntax: positive integer followed by s (seconds), m (minutes),
h (hours), d (days), or w (weeks). Age may be up to 3650 days; suppression
may be at most 365 days, or `0` or `permanent` for indefinite suppression.
Zero with a unit (such as `0m`) is invalid, and age still requires a positive duration.

Categories use the following precedence:

- disabled-trigger: trigger is explicitly disabled.
- disabled-host: all associated hosts are explicitly disabled, with
  consistent host metadata from the event and trigger.
- disabled-item: at least one associated item is explicitly disabled;
  item status is complete and host metadata is consistent.
- suppressed, acknowledged, active: ordinary monitored problems.
- resolved: read-only recent recoveries, using the server-configured OK-display period.
- closed: read-only historical recoveries, using the selected history or date window.
  Both recovery categories require a positive recovery event ID and are opt-in.
- unavailable: sufficient metadata could not be established; these events
  cannot be mutated by any action.

An event has a single category, with disabled-trigger taking precedence
over disabled-host, and disabled-host over disabled-item. For example, a
disabled trigger on a disabled host is handled by disabled-trigger cleanup.
The CLI never infers disabled status solely from absent metadata. Events
the API user cannot see cannot be reliably listed or modified.

## Safety features

- Writes require confirmation. In an interactive terminal with normal text
  output, omitting --dry-run and --yes previews the fixed candidate plan and
  prompts for explicit confirmation (default No).
  Use --dry-run to preview without prompting, or --yes to perform the
  operation without prompting. They are mutually exclusive. Redirected
  stdin/stdout, --json, --csv and --raw require one of these explicit flags.
- Unfiltered regular writes additionally require --all. Each disabled-component
  cleanup command and --enable-disabled-trigger already define an explicit scope.
- A maximum of 100 eligible events or triggers per write batch by default.
  --max-actions N changes the limit explicitly. The entire write batch
  is refused if the eligible count exceeds it; no partial first-N write.

      zpm --close --all --max-actions 250 --dry-run

  A dry run shows the real candidate count and whether the limit would
  block the write. It never sends an event or trigger update.
- For problem operations, only unresolved, verifiably accessible trigger events can be changed.
  Normal operations require an enabled trigger, enabled items and monitored
  host metadata. Disabled-component cleanup requires the same explicit
  disabled category at the initial snapshot and recheck; host cleanup also
  requires every associated host to be disabled and item cleanup requires
  explicitly disabled item metadata.
- Immediately before each write, exact event ID, trigger identity, relevant
  trigger/host/item metadata and all selection filters are checked again.
  Recovered, changed or no-longer-eligible events are skipped. Newly appearing
  problems are never added to a running batch. As with any API client, the
  remote state can still change between verification and the actual write.
- Trigger-definition writes use a separate editable host-trigger inventory,
  revalidate the fixed IDs and selection metadata, confirm the exact ID in
  the update response and read back the requested status.
- The CLI requires confirmation of the exact event/trigger ID in the API response.
  On a failed read during revalidation or an unconfirmed write, the remaining
  batch is not attempted. Writes are never automatically retried.
- Duration changes additionally verify both the unsuppression and the new
  suppression expiry with read-only snapshots, stopping on any uncertain
  or unexpected state. They remain a non-atomic sequence, not a transaction.
- For ordinary operations, a confirmed request means Zabbix accepted the update, not that an
  asynchronous server-side recovery has already completed. Verify real
  problem state with --list or the native Zabbix interface. A timeout or
  interruption might leave the final request already applied.
- API token rights remain authoritative; no role or permission escalation.
  Dry-run eligibility is based on visible event and trigger metadata and
  cannot guarantee that the server will accept an eventual write.

## Exit codes and output for automation

| Exit code | Meaning |
| --- | --- |
| 0 | Successful; also no matching problems or triggers for a normal filter (nothing to do), a successful listing, or successful dry run. |
| 2 | Invalid arguments or local connection/credential configuration. |
| 3 | Interactive confirmation was declined (no writes), or a requested event/trigger was unmatched or one or more matched objects were ineligible/skipped during a real batch (other eligible events may have been confirmed). |
| 4 | API, network, TLS, revalidation or unconfirmed-write failure. A batch stops at the failure; earlier requests may already have succeeded. |
| 5 | Eligible write count exceeded --max-actions; no writes performed. |
| 130 | Interrupted with Ctrl+C. Cancellation at the confirmation prompt changes nothing; otherwise verify whether an in-flight write completed. |

Use --json for the complete machine-readable report or --csv for flat rows (rather than parsing the human-readable table or raw pipe-separated text). It prints one JSON object to stdout
with the version, selected action, dry-run status, matched and eligible
counts, safety-limit information, unmatched explicit IDs and detailed event
outcomes (trigger actions instead contain trigger details and outcomes). JSON strings are escaped; text output strips terminal control
characters. Output uses UTF-8. Argument syntax errors are reported by
argparse on stderr; otherwise errors are included in JSON when requested.

Write outcomes:

- planned: eligible in a dry run, not sent;
- confirmed: Zabbix acknowledged the exact event ID, or returned the exact trigger ID and the trigger status was verified;
- ineligible: ruled out in the initial snapshot;
- skipped: recheck no longer permitted the action;
- unconfirmed: a write was attempted but acceptance could not be confirmed;
- not_attempted: no request was sent after a safety stop or failed precheck.

A no-match scheduled housekeeping run normally exits successfully. To detect
matches without parsing text, inspect matched and eligible in JSON. A missing
explicitly requested event or trigger ID exits 3 for a real write.

Example scheduled housekeeping command:

    zpm --close --host nas1 --problem "Connection lost" \
        --older-than 7d --max-actions 25 --yes --json

The scheduler must supply the environment variables or explicit configuration.
Use a minimally privileged token, protect JSON logs (they contain problem and
host names), and review the exit code as well as the report before retrying.

## Source code and maintenance

The standalone `zpm.py` is thoroughly documented for people extending or
reviewing the tool. Its opening module documentation gives a pseudocode
walkthrough, followed by 15 clearly labelled sections. Start with `main()`,
`parse()` and `execute()` to understand the high-level execution flow; refer
to `snapshot()` and `classify()` for the metadata joins and classification
policy, `selected()` and `ineligible()` for scope and safety decisions, and
`action_params()` for write request construction. The comments explain the
reasons for design choices, error handling, API semantics, revalidation,
matching modes and environmental precedence, including the limits of what a
successful API acknowledgement proves. `test_zpm.py` documents the mock
server and regression cases. Its tests never issue real Zabbix API requests.


## Tests and version

See the [changelog](../CHANGELOG.md) for version history.

    zpm --version
    python3 -m unittest -v test_zpm test_command_builder test_launchers

On Windows:

    py -3 -m unittest -v test_zpm test_command_builder test_launchers

The included offline tests cover safe selection, action eligibility,
timed/permanent suppression, disabled triggers/hosts/items, read-only and dry-run
behavior, revalidation, the batch safety cap, stop-on-failure, JSON exit
reports and TLS/token handling. They do not make actual Zabbix requests.

API reference (Zabbix documentation):

- https://www.zabbix.com/documentation/current/en/manual/api
- https://www.zabbix.com/documentation/current/en/manual/api/reference/problem/get
- https://www.zabbix.com/documentation/current/en/manual/api/reference/event/get
- https://www.zabbix.com/documentation/current/en/manual/api/reference/event/object
- https://www.zabbix.com/documentation/current/en/manual/api/reference/trigger/get
- https://www.zabbix.com/documentation/current/en/manual/api/reference/trigger/update
- https://www.zabbix.com/documentation/current/en/manual/api/reference/event/acknowledge

## Disclaimer

This is an independent utility, not an official Zabbix product.
Use it at your own risk. Test thoroughly in a non-production environment
before authorizing any scheduled or production write. You are responsible
for validating the selected events and triggers, token permissions and the
consequences of closing/suppressing problems or disabling/enabling triggers. This early release makes no
guarantee of accuracy, reliability or ongoing maintenance.
