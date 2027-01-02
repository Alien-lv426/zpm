# Offline PowerShell integration test. Run with:
#   pwsh -File ./test_completion.ps1
# or supply -Python /path/to/python.exe.
param([string]$Python = "python")
$ErrorActionPreference = 'Stop'
$zpmScript = Join-Path $PSScriptRoot 'zpm.py'
function zpm { & $Python $zpmScript @args }
. (Join-Path $PSScriptRoot 'zpm-completion.ps1')

function Assert-Completion {
    param([string]$Line, [string[]]$Expected)
    $global:LASTEXITCODE = 42
    $actual = @((TabExpansion2 -inputScript $Line -cursorColumn $Line.Length).CompletionMatches.CompletionText)
    if (($actual -join [Environment]::NewLine) -ne ($Expected -join [Environment]::NewLine)) {
        throw "Completion for '$Line': expected [$($Expected -join ', ')], got [$($actual -join ', ')]"
    }
    if ($LASTEXITCODE -ne 42) { throw 'Completion changed LASTEXITCODE.' }
}

$disabled = @('disabled-trigger','disabled-host','disabled-item')
Assert-Completion 'zpm --cl' @('--close','--close-disabled-hosts','--close-disabled-items','--close-disabled-triggers')
Assert-Completion 'zpm --status dis' $disabled
Assert-Completion 'zpm --status active,dis' $disabled
Assert-Completion 'zpm --status "active,dis"' @("'active,disabled-trigger'","'active,disabled-host'","'active,disabled-item'")
Assert-Completion 'zpm --severity hig' @('High')
Assert-Completion 'zpm --severity "Not c' @("'Not classified'")
Assert-Completion 'zpm --severity 4,dis' @('Disaster')
Assert-Completion 'zpm --status=dis' @('--status=disabled-trigger','--status=disabled-host','--status=disabled-item')
Assert-Completion 'zpm --problem disk --cl' @('--close','--close-disabled-hosts','--close-disabled-items','--close-disabled-triggers')
Assert-Completion 'zpm --duration per' @('permanent')
Assert-Completion 'zpm --duration 0' @('0')
Assert-Completion 'zpm --dem' @('--demo')
Assert-Completion 'zpm --no-dem' @('--no-demo')
Assert-Completion 'zpm --no-f' @('--no-full-text')
Assert-Completion 'zpm --ch' @('--change-suppression-duration')
Assert-Completion 'zpm --help' @('--help','--help-all','--help-examples')
Assert-Completion 'zpm --col' @('--colour','--colour-map','--colour-theme')
Assert-Completion 'zpm --colour-map act' @('active=')
Assert-Completion 'zpm --colour-map disabled*=gre' @('disabled*=green','disabled*=grey')
Assert-Completion 'zpm --colour-map reg' @('regex:')
Assert-Completion 'zpm --colour-map time' @('time=','time-left=','time-left-days=','time-left-hours=','time-left-minutes=','time-left-permanent=','time-left-unknown=','time-left-expired=')
Assert-Completion 'zpm --colour-map time-left-min' @('time-left-minutes=')
Assert-Completion 'zpm --colour-map hea' @('header=')
Assert-Completion 'zpm --colour-map warning-m' @('warning-message=')
Assert-Completion 'zpm --colour-map active=red:bl' @('active=red:blink')
Assert-Completion 'zpm --colour-theme l' @('light')
Assert-Completion 'zpm --back' @('--background')
Assert-Completion 'zpm --background gre' @('green','grey')
Assert-Completion 'zpm --foreground=def' @('--foreground=default')
Assert-Completion 'zpm --colour-map warning=black/ye' @('warning=black/yellow')
Assert-Completion 'zpm --colour-map disaster=white/red:bl' @('disaster=white/red:blink')
Assert-Completion 'zpm --colour-map high=-/ye' @('high=-/yellow')
Assert-Completion 'zpm --colour-map high=white/-:def' @('high=white/-:default')
Assert-Completion 'zpm --list-d' @('--list-disabled-triggers')
Assert-Completion 'zpm --disable' @('--disable-trigger')
Assert-Completion 'zpm --enable' @('--enable-disabled-trigger','--enable-trigger')
Assert-Completion 'zpm --trigger' @('--trigger-id')
Assert-Completion 'zpm --status an' @('any')
Assert-Completion 'zpm --status=an' @('--status=any')
Assert-Completion 'zpm --cs' @('--csv')
Assert-Completion 'zpm --no-cs' @('--no-csv')
Assert-Completion 'zpm --sort' @('--sort-by')
Assert-Completion 'zpm --sort-by se' @('severity')
Assert-Completion 'zpm --sort-by t' @('time-left')
Assert-Completion 'zpm --sort-by=ho' @('--sort-by=host')
Assert-Completion 'zpm --rev' @('--reverse')
Assert-Completion 'zpm --no-rev' @('--no-reverse')
Assert-Completion 'zpm --new' @('--newer-than')
Assert-Completion 'zpm --newer-than 2' @('2h')
Assert-Completion 'zpm --newer-than=30m' @('--newer-than=30m')
Write-Output 'PowerShell completion integration tests passed.'


# Assert-Completion deliberately sets LASTEXITCODE to a nonzero sentinel.
# Report success only after all assertions have passed; CI propagates this code.
exit 0
