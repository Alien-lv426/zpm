# ZPM — Zabbix Problem Manager

A fast, standalone command-line utility for listing and managing Zabbix problems and trigger definitions. Built for administrators who want to work from a terminal, automate repetitive tasks, or avoid opening the Zabbix web interface for everyday problem management.

**Version 1.1.0 - reversible trigger disabling.** Python 3.10 or later; standard library only. No pip dependencies, web server or Docker required. Runs on Windows and Linux.

## Try it without connecting to Zabbix

Download this repository and open a terminal in its directory.

Linux / Bash:

    bash ./zpm --demo

Windows / PowerShell:

    .\zpm.ps1 --demo

Alternatively, run zpm.py directly with Python 3 (python3 on Linux).

Demo mode uses simulated problems, covers every severity and status, and never contacts Zabbix. Try the filters, output formats and colour settings before supplying credentials.

## Why ZPM?

- Find problems using host, description, status, severity and date filters; use wildcards or Python regular expressions.
- Close, suppress, unsuppress and change suppression duration directly from the command line.
- List, disable and enable trigger definitions, undo ZPM's own trigger disabling using native Zabbix tags (Zabbix 8+), and clean up problems associated with disabled hosts, triggers or items.
- Preview changes before applying them; explicit scope, confirmation, batch limits and action revalidation help prevent unintended writes.
- Export as CSV or JSON for scripts and automation; sort and format interactive output.
- Keep defaults in environment variables and override them on the command line.
- Get option and value completion in Bash and PowerShell, with concise help and a separate examples guide.
- Configure terminal colours using the included offline graphical colour picker.

## Quick start: connect to your server

Live mode requires just two settings:

1. Your Zabbix JSON-RPC API URL, such as `https://zabbix.example.test/api_jsonrpc.php`.
2. A Zabbix API access token with permission to read the monitored objects and perform any actions you intend to use.

Environment variables are a convenient way to avoid typing these on every invocation. Use a protected token file outside this repository; alternatively set the `ZPM_API_TOKEN` environment variable securely in your own shell. Never commit an actual API token.

**PowerShell** (replace paths and the example URL):

    $env:ZPM_URL = 'https://zabbix.example.test/api_jsonrpc.php'
    $env:ZPM_TOKEN_FILE = 'C:\Private\zabbix-token.txt'
    .\zpm.ps1

**Bash:**

    export ZPM_URL='https://zabbix.example.test/api_jsonrpc.php'
    export ZPM_TOKEN_FILE="$HOME/.config/zpm/token"
    bash ./zpm

Strict TLS certificate verification is the default. See the [full reference](docs/REFERENCE.md) for private CA configuration and legacy CA compatibility.

With no filters configured, ZPM lists active and recently resolved problems. The recent-resolution window comes from Zabbix’s own "Display OK triggers for" setting.

## Make `zpm` available from any directory

**Windows / PowerShell 7 (7.3 or later recommended):** copy the launcher and
Python script into a directory already on your PATH, or use a directory of your choice:

    $dir = 'C:\Tools\zpm'
    New-Item -ItemType Directory -Force $dir | Out-Null
    Copy-Item .\zpm.py, .\zpm.ps1, .\zpm-completion.ps1 $dir
    $env:PATH = "$dir;$env:PATH"
    zpm --version

The PATH setting shown lasts for the current session; add the directory to
your user PATH to make it permanent. No PowerShell profile function is required.
Keep zpm.ps1 beside zpm.py. Existing zpm functions and direct Python invocations
continue to work. Python must be available as python, py or python3 on PATH.
If PowerShell blocks a downloaded script, review the file and your execution
policy before running it.

**Linux / Bash:**

    mkdir -p "$HOME/.local/bin"
    install -m 755 zpm "$HOME/.local/bin/zpm"
    install -m 644 zpm.py "$HOME/.local/bin/zpm.py"
    cp zpm-completion.bash "$HOME/.local/bin/"
    export PATH="$HOME/.local/bin:$PATH"
    zpm --version

The PATH setting shown lasts for the current session; add it to your Bash profile to make it permanent. Keep zpm and zpm.py together.
The Bash launcher uses python3. Direct invocation with python3 zpm.py or an
executable copy of zpm.py named zpm still works.

## Examples

Once the `zpm` command is available, try:

| Task | Command |
| --- | --- |
| List current problems | `zpm` |
| Explore simulated disabled problems | `zpm --demo --status "disab*"` |
| Find warnings and high-severity problems | `zpm --severity "Warning,High"` |
| Find problems on matching hosts | `zpm --host "nas*"` |
| Search descriptions | `zpm --problem "*disk*"` |
| Use a regular expression | `zpm --problem "disk\|storage" --regex` |
| List problems that started within the last two hours | `zpm --newer-than 2h` |
| List problems between one and 24 hours old | `zpm --older-than 1h --newer-than 24h` |
| Include seven days of closed history | `zpm --status any --history-days 7` |
| Inspect suppressed problems and time remaining | `zpm --status suppressed` |
| Export open, active problems | `zpm --status active --csv` |
| Preview a close operation | `zpm --problem "*disk*" --status active --close --dry-run` |
| Preview suppression for seven days | `zpm --problem "*DNSSEC*" --status active --suppress --duration 7d --dry-run` |
| Preview a change to an existing suppression | `zpm --problem "*DNSSEC*" --change-suppression-duration --duration 30d --dry-run` |
| List disabled trigger definitions | `zpm --list-disabled-triggers` |
| Preview disabling matching triggers | `zpm --host "nas*" --problem "*archive_mounts*" --disable-trigger --dry-run` |
| Preview re-enabling only triggers disabled by ZPM | `zpm --enable-disabled-trigger --dry-run` |

For writes, start with `--dry-run`. Remove it when you are satisfied with the preview. Interactive writes normally require confirmation; `--yes` bypasses it and is intended for carefully tested automation. Use `--all` only when you really mean to act on all eligible objects. A problem is an event; a trigger is its definition. Trigger-definition actions do not accept problem-status filters.

## Two optional graphical tools

Open the following HTML files locally in a browser. Both work offline and do not request your Zabbix credentials.

- [ZPM Colour Picker](zpm-colour-picker.html) — experiment with severity and status colours, terminal backgrounds, and formatting in a live sample preview; copy the generated command or environment settings.
- [ZPM Command Builder](zpm-command-builder.html) — choose an operation, filters and display options; copy the generated command for your shell. Write actions can be previewed.

## Tab completion

**PowerShell:** add these lines to your profile, adjusting the path as necessary.

    . 'C:\Tools\zpm\zpm-completion.ps1'
    Set-PSReadLineKeyHandler -Key Tab -Function MenuComplete

Reload with `. $PROFILE`. Press Tab to choose from matching options.

**Bash:** add this to `~/.bashrc` after installing the completion file:

    source "$HOME/.local/bin/zpm-completion.bash"

Reload with `source ~/.bashrc`. Tab completion includes available option names and supported values.

## Help and documentation

Start with the short help. There is no need to learn every option.

    zpm -h
    zpm --help-examples
    zpm --help-all

- [Full reference](docs/REFERENCE.md): all options, environment variables, matching rules, output formats, usage examples, safety behaviour and API details.
- [Changelog](CHANGELOG.md): development history.
- [Security](SECURITY.md): credentials and reporting security issues.

## Tests

All tests use simulated data or a mocked API; none requires a live Zabbix connection.

    python -m unittest -v test_zpm test_command_builder test_launchers

Node.js is needed for the command-builder JavaScript tests. Bash and PowerShell completion tests can also be run in the corresponding shells:

    PYTHON=python3 bash test_completion.bash
    pwsh -NoProfile -File ./test_completion.ps1 -Python python

The CLI has been developed and used with Zabbix 8.x, including on Windows and Linux. This first public release is not a claim of exhaustive compatibility with every Zabbix release, configuration or permissions model. Trigger-definition writes have offline regression coverage but have not yet been comprehensively validated against a live server.

## Licence and disclaimer

[MIT License](LICENSE).

ZPM is an independent utility, not an official Zabbix product and not affiliated with Zabbix. Use it at your own risk. Test in a non-production environment, grant tokens only the permissions they need, and verify your selections before making changes. Closing problems, suppressing alerts or disabling triggers can affect monitoring and notifications. The software is provided as is, without warranty or any guarantee of support or continued maintenance.
