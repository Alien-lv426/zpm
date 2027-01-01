# ZPM PowerShell launcher. Keep this file and zpm.py in the same directory.
# No profile function or third-party modules are required.
# PowerShell 7.3+ is recommended for precise native argument forwarding.

$script = Join-Path $PSScriptRoot 'zpm.py'
if (-not (Test-Path -LiteralPath $script -PathType Leaf)) {
    [Console]::Error.WriteLine("ZPM: zpm.py was not found beside zpm.ps1 ($PSScriptRoot).")
    exit 1
}

# Prefer the current PATH interpreter (including a virtual environment).
# Fall back to the Windows Python launcher or a python3 command.
$python = Get-Command python -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
$pythonArgs = @()
if (-not $python) {
    $python = Get-Command py -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($python) { $pythonArgs = @('-3') }
}
if (-not $python) {
    $python = Get-Command python3 -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
}
if (-not $python) {
    [Console]::Error.WriteLine('ZPM: Python 3.10 or later is required. Install Python and make it available on PATH.')
    exit 127
}

# A local setting prevents an inherited legacy argument-passing preference
# from stripping embedded quotes or empty arguments on modern PowerShell.
if ($PSVersionTable.PSVersion -ge [version]'7.3') {
    $PSNativeCommandArgumentPassing = if ($IsWindows) { 'Windows' } else { 'Standard' }
    $PSNativeCommandUseErrorActionPreference = $false
}
& $python.Source @pythonArgs $script @args
exit $LASTEXITCODE
