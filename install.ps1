# muse-sdk installer: the SDK + CLI, via uv. Installs uv if missing,
# then muse-sdk, verifies it runs, and offers the guided login.
# Windows PowerShell:
#   irm https://raw.githubusercontent.com/blhsing/muse-sdk/main/install.ps1 | iex
# If execution policy blocks it:
#   powershell -ExecutionPolicy ByPass -c "irm https://raw.githubusercontent.com/blhsing/muse-sdk/main/install.ps1 | iex"
# Set $env:MUSE_SDK_NO_LOGIN = '1' first to skip the login step.
$ErrorActionPreference = 'Stop'

$RepoUrl = if ($env:MUSE_SDK_REPO) { $env:MUSE_SDK_REPO } else { 'https://github.com/blhsing/muse-sdk.git' }
$Package = if ($env:MUSE_SDK_PACKAGE) { $env:MUSE_SDK_PACKAGE } else { "git+$RepoUrl" }
$BinName = 'muse-sdk'

function Fail($msg) { Write-Host "install failed: $msg" -ForegroundColor Red; exit 1 }

$uv = Get-Command uv -ErrorAction SilentlyContinue
if (-not $uv -and (Test-Path "$env:USERPROFILE\.local\bin\uv.exe")) {
    $env:PATH = "$env:USERPROFILE\.local\bin;$env:PATH"
    $uv = Get-Command uv -ErrorAction SilentlyContinue
}
if (-not $uv) {
    Write-Host 'installing uv...'
    try {
        Invoke-RestMethod https://astral.sh/uv/install.ps1 | Invoke-Expression
    } catch { Fail "uv install failed: $_" }
    $env:PATH = "$env:USERPROFILE\.local\bin;$env:PATH"
    $uv = Get-Command uv -ErrorAction SilentlyContinue
    if (-not $uv) { Fail 'uv not found after install; open a new terminal and rerun' }
}
Write-Host "uv: $(uv --version)"

Write-Host "installing $BinName..."
uv tool install --upgrade $Package
if ($LASTEXITCODE -ne 0) { Fail 'uv tool install failed' }

$binDir = (uv tool dir --bin 2>$null)
if (-not $binDir) { $binDir = "$env:USERPROFILE\.local\bin" }
$muse = Join-Path $binDir "$BinName.exe"
if (-not (Test-Path $muse)) { $muse = Join-Path $binDir $BinName }
$version = & $muse --version 2>$null
if ($LASTEXITCODE -ne 0) { Fail "$muse does not run" }
Write-Host "${BinName}: $version"

if (($env:PATH -split ';') -notcontains $binDir) {
    Write-Host "note: $binDir is not on your PATH; add it or run $muse directly"
}

if ($env:MUSE_SDK_NO_LOGIN -eq '1') {
    Write-Host "done. Next: $BinName auth login"
    exit 0
}

Write-Host ''
Write-Host "Now let's log in to muse.ai (a dedicated Chrome window will open;"
Write-Host 'if Firefox already has your muse.ai login, that is used instead).'
& $muse auth login
if ($LASTEXITCODE -ne 0) { Fail "login did not complete; rerun: $BinName auth login" }
Write-Host ''
Write-Host "done. Try: $BinName status"
