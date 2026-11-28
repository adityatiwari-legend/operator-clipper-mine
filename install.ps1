# Operator Clipper installer for Windows 10 / 11. No administrator rights needed.
# Installs Python 3.13 and ffmpeg with winget when missing, creates .venv, installs the packages, downloads the two
# MediaPipe models, creates config.toml, and runs the setup check. Safe to run again.
Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$Root = if ($PSScriptRoot) { $PSScriptRoot } else { (Get-Location).Path }
Set-Location -LiteralPath $Root

function Say([string]$Text) { Write-Host ""; Write-Host "==> $Text" -ForegroundColor Cyan }
function Fail([string]$Text) { Write-Host ""; Write-Host "ERROR: $Text" -ForegroundColor Red; exit 1 }

function Update-SessionPath {
    # pick up PATH changes made by winget in this same window
    $machine = [Environment]::GetEnvironmentVariable("Path", "Machine")
    $user = [Environment]::GetEnvironmentVariable("Path", "User")
    $env:Path = (@($machine, $user) | Where-Object { $_ }) -join ";"
}

function Invoke-Native([string]$Exe, [string[]]$Arguments) {
    # run a program, let it print, and return its exit code (native stderr must not raise in Windows PowerShell 5.1)
    $prev = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        & $Exe @Arguments | Out-Host
        return $LASTEXITCODE
    }
    finally {
        $ErrorActionPreference = $prev
    }
}

function Get-NativeOutput([string]$Exe, [string[]]$Arguments) {
    $prev = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $out = & $Exe @Arguments 2>$null
        if ($LASTEXITCODE -eq 0 -and $out) { return ([string]($out | Select-Object -First 1)).Trim() }
        return $null
    }
    catch { return $null }
    finally {
        $ErrorActionPreference = $prev
    }
}

function Find-Python313 {
    $probe = "import sys; print(sys.executable if sys.version_info[:2] == (3, 13) else '')"
    if (Get-Command py -ErrorAction SilentlyContinue) {
        $exe = Get-NativeOutput "py" @("-3.13", "-c", $probe)
        if ($exe -and (Test-Path -LiteralPath $exe)) { return $exe }
    }
    foreach ($name in @("python", "python3")) {
        $cmd = Get-Command $name -ErrorAction SilentlyContinue
        if ($cmd -and $cmd.Source -notlike "*\WindowsApps\*") {
            $exe = Get-NativeOutput $cmd.Source @("-c", $probe)
            if ($exe -and (Test-Path -LiteralPath $exe)) { return $exe }
        }
    }
    $candidates = @(
        (Join-Path $env:LOCALAPPDATA "Programs\Python\Python313\python.exe"),
        (Join-Path $env:ProgramFiles "Python313\python.exe")
    )
    foreach ($c in $candidates) {
        if ($c -and (Test-Path -LiteralPath $c)) { return $c }
    }
    return $null
}

function Test-Tool([string]$Name) { return [bool](Get-Command $Name -ErrorAction SilentlyContinue) }

function Find-WingetFfmpegBin {
    $pkgs = Join-Path $env:LOCALAPPDATA "Microsoft\WinGet\Packages"
    if (-not (Test-Path -LiteralPath $pkgs)) { return $null }
    $hit = Get-ChildItem -LiteralPath $pkgs -Recurse -Filter "ffmpeg.exe" -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($hit) { return $hit.DirectoryName }
    return $null
}

# ---------------------------------------------------------------- Python 3.13
$py = Find-Python313
if (-not $py) {
    if (-not (Test-Tool "winget")) {
        Write-Host ""
        Write-Host "Python 3.13 is missing and winget is not available on this PC." -ForegroundColor Yellow
        Write-Host "Install Python 3.13 from https://www.python.org/downloads/windows/ (tick 'Add python.exe to PATH'), then run install.bat again."
        exit 1
    }
    Say "Installing Python 3.13 with winget"
    $code = Invoke-Native "winget" @("install", "-e", "--id", "Python.Python.3.13", "--accept-source-agreements", "--accept-package-agreements")
    Update-SessionPath
    $py = Find-Python313
    if (-not $py) { Fail "Python 3.13 could not be installed (winget exit code $code). Install it from https://www.python.org/downloads/windows/ and run install.bat again." }
}
Say "Using Python at $py"

# ---------------------------------------------------------------- ffmpeg
if (-not ((Test-Tool "ffmpeg") -and (Test-Tool "ffprobe"))) {
    $bin = Find-WingetFfmpegBin
    if ($bin) {
        $env:Path = "$bin;$env:Path"
    }
}
if (-not ((Test-Tool "ffmpeg") -and (Test-Tool "ffprobe"))) {
    if (-not (Test-Tool "winget")) {
        Fail "ffmpeg is missing and winget is not available. Install ffmpeg from https://www.gyan.dev/ffmpeg/builds/ and run install.bat again."
    }
    Say "Installing ffmpeg with winget"
    $code = Invoke-Native "winget" @("install", "-e", "--id", "Gyan.FFmpeg", "--accept-source-agreements", "--accept-package-agreements")
    Update-SessionPath
    $bin = Find-WingetFfmpegBin
    if ($bin) { $env:Path = "$bin;$env:Path" }
    if (-not (Test-Tool "ffmpeg")) {
        Write-Host "ffmpeg was installed but is not on PATH in this window yet (winget exit code $code). The clipper looks in the winget folder by itself; if the check below says ffmpeg is missing, open a new window and run install.bat again." -ForegroundColor Yellow
    }
}

# ---------------------------------------------------------------- virtual environment and packages
$venvPy = Join-Path $Root ".venv\Scripts\python.exe"
if (Test-Path -LiteralPath $venvPy) {
    $okVer = Get-NativeOutput $venvPy @("-c", "import sys; print('ok' if sys.version_info[:2] >= (3, 12) else '')")
    if ($okVer -ne "ok") {
        Say "Existing .venv uses an old Python: recreating it"
        Remove-Item -LiteralPath (Join-Path $Root ".venv") -Recurse -Force
    }
}
if (-not (Test-Path -LiteralPath $venvPy)) {
    Say "Creating the virtual environment (.venv)"
    $code = Invoke-Native $py @("-m", "venv", (Join-Path $Root ".venv"))
    if ($code -ne 0 -or -not (Test-Path -LiteralPath $venvPy)) { Fail "Could not create .venv (exit code $code)." }
}

Say "Installing the Python packages (a few minutes the first time)"
$code = Invoke-Native $venvPy @("-m", "pip", "install", "--quiet", "--upgrade", "pip")
$code = Invoke-Native $venvPy @("-m", "pip", "install", "--quiet", "-r", (Join-Path $Root "requirements.txt"))
if ($code -ne 0) { Fail "pip could not install the packages (exit code $code). Check your internet connection and run install.bat again." }

$cfg = Join-Path $Root "config.toml"
if (-not (Test-Path -LiteralPath $cfg)) {
    Copy-Item -LiteralPath (Join-Path $Root "config.example.toml") -Destination $cfg
    Write-Host "Created config.toml from config.example.toml"
}

Say "Downloading the MediaPipe models"
$code = Invoke-Native $venvPy @("-m", "clipper", "models")
if ($code -ne 0) {
    Write-Host "WARNING: the models could not be downloaded (offline?). Run: .venv\Scripts\python -m clipper models" -ForegroundColor Yellow
}

Say "Checking the setup"
$code = Invoke-Native $venvPy @("-m", "clipper", "doctor")
if ($code -ne 0) {
    Write-Host ""
    Write-Host "Some checks FAILED (see the FAIL lines above). Fix them, then run install.bat again." -ForegroundColor Yellow
    exit $code
}

Write-Host ""
Write-Host "Installed. Next step: double-click start.bat" -ForegroundColor Green
Write-Host "(or run: .venv\Scripts\python -m clipper start). Then add your AI, an account and a stream in the browser."
Write-Host "If Windows SmartScreen warns about start.bat, choose More info, then Run anyway."
