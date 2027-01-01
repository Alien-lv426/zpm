# Zabbix Problem Manager CLI: PowerShell tab completion.
# Dot-source this file after installing zpm on PATH (or defining an existing zpm function).
# Requires ZPM v0.28 or later. No modules or Zabbix access are needed.

Register-ArgumentCompleter -Native -CommandName zpm,zpm.ps1,zpm.py -ScriptBlock {
    param($wordToComplete, $commandAst, $cursorPosition)

    # Collect tokens before the word being edited. PowerShell represents
    # an unquoted comma list as an ArrayLiteralAst; flatten just its
    # completed members, just as a simple zpm function forwards them.
    $prior = @()
    $cutoff = $cursorPosition - $wordToComplete.Length
    foreach ($element in ($commandAst.CommandElements | Select-Object -Skip 1)) {
        $pieces = if ($element -is [System.Management.Automation.Language.ArrayLiteralAst]) {
            $element.Elements
        } else {
            ,$element
        }
        foreach ($piece in $pieces) {
            if ($piece.Extent.EndOffset -le $cutoff) {
                if ($piece -is [System.Management.Automation.Language.StringConstantExpressionAst]) {
                    $prior += [string]$piece.Value
                } else {
                    $prior += $piece.Extent.Text
                }
            }
        }
    }

    # Call the installed command itself so completions always come from
    # the current zpm.py rather than a stale list of switches. This private
    # mode never parses an operation, reads credentials or contacts Zabbix.
    # Save LASTEXITCODE: tabbing should not change the last command's status.
    $oldExitCode = Get-Variable -Name LASTEXITCODE -Scope Global -ErrorAction SilentlyContinue
    $hadExitCode = $null -ne $oldExitCode
    $savedExitCode = if ($hadExitCode) { $oldExitCode.Value } else { $null }
    try {
        $command = $commandAst.GetCommandName()
        if (-not $command) { return }
        $suggestions = @(& $command --_complete ("word=" + $wordToComplete) @prior 2>$null)
        if ($LASTEXITCODE -ne 0) { return }
        foreach ($candidate in $suggestions) {
            if (-not $candidate) { continue }
            # A completion containing a space or comma must remain a single
            # argument. Single quotes are safe for these literal suggestions.
            $insert = [string]$candidate
            if ($insert -match "[\s,']") {
                $insert = "'" + $insert.Replace("'", "''") + "'"
            }
            $kind = if ($candidate.StartsWith('-') -and -not $candidate.Contains('=')) {
                'ParameterName'
            } else {
                'ParameterValue'
            }
            [System.Management.Automation.CompletionResult]::new(
                $insert, [string]$candidate, $kind, [string]$candidate)
        }
    } catch {
        # A missing/older ZPM or failed completion must not disrupt the shell.
        return
    } finally {
        if ($hadExitCode) {
            $global:LASTEXITCODE = $savedExitCode
        } else {
            Remove-Variable -Name LASTEXITCODE -Scope Global -ErrorAction SilentlyContinue
        }
    }
}
