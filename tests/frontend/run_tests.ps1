# Runs every test in this folder against the integration's cards file
# (custom_components/<domain>/frontend/<prefix>-cards.js) and prints a summary. pytest runs the same scripts
# (tests/test_frontend_js.py); this script is for a quick run on Windows without Node.
# Usage:  .\run_tests.ps1              all tests
#         .\run_tests.ps1 demo smoke   only the tests whose name contains one of the words
#         .\run_tests.ps1 -ShowOutput  also print each test's own output
#         .\run_tests.ps1 -Card <file>  test another cards file (e.g. a repository's frontend/<domain>-cards.js)
# Uses node when it is installed, otherwise VS Code's Electron as Node (ELECTRON_RUN_AS_NODE=1).
param([string[]]$Only, [switch]$ShowOutput, [string]$Card)

$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$card = if ($Card) { (Resolve-Path -LiteralPath $Card).ProviderPath } else { (Get-ChildItem -Path (Join-Path $here '..\..\custom_components\*\frontend\*-cards.js') | Select-Object -First 1).FullName }
$cards = (Resolve-Path -LiteralPath (Join-Path $here 'cards.json')).ProviderPath

$node = (Get-Command node -ErrorAction SilentlyContinue).Source
if (-not $node) {
    $node = Join-Path $env:LOCALAPPDATA 'Programs\Microsoft VS Code\Code.exe'
    if (-not (Test-Path -LiteralPath $node)) { throw 'Neither node nor VS Code (Code.exe) was found.' }
    $env:ELECTRON_RUN_AS_NODE = '1'
}

# output goes to files: calling Electron directly from PowerShell sometimes loses stdout
$work = Join-Path $env:TEMP 'em-chart-tests'
New-Item -ItemType Directory -Force -Path $work | Out-Null

# a test fails on a non-zero exit code or on one of these markers in its output
$failPattern = 'FAIL|PROBLEMS|STILL ON|UNKNOWN DEMO CARD|REMOVED EFFECT BACK|NaN/undefined: [1-9]|without the analysis flag: [1-9]|redraw differs: [1-9]|LEAK|THROW|Error:'

$tests = Get-ChildItem -LiteralPath $here -Filter '*_test.js' | Sort-Object Name
if ($Only) { $tests = $tests | Where-Object { $n = $_.Name; $Only | Where-Object { $n -like "*$_*" } } }

$failed = @()
foreach ($t in $tests) {
    $out = Join-Path $work ($t.BaseName + '.out.txt')
    $err = Join-Path $work ($t.BaseName + '.err.txt')
    $p = Start-Process -FilePath $node -ArgumentList "`"$($t.FullName)`"", "`"$card`"", "`"$cards`"" -WorkingDirectory $work `
        -NoNewWindow -Wait -PassThru -RedirectStandardOutput $out -RedirectStandardError $err
    $text = (Get-Content -LiteralPath $out -Encoding UTF8 -Raw) + (Get-Content -LiteralPath $err -Encoding UTF8 -Raw)
    $bad = $p.ExitCode -ne 0 -or ($text -match $failPattern)
    if ($bad) { $failed += $t.Name }
    '{0,-22} {1}' -f $t.Name, $(if ($bad) { 'FAIL' } else { 'ok' })
    if ($ShowOutput -or $bad) { Get-Content -LiteralPath $out, $err -Encoding UTF8 | ForEach-Object { "    $_" } }
}
''
if ($failed.Count) { "FAILED: $($failed -join ', ')"; exit 1 } else { "ALL $($tests.Count) TESTS OK" }
