<#
.SYNOPSIS
    One-time administrator setup for the OSCE AI Marker portable bundle.
.DESCRIPTION
    Does, in one run, every step of setting up this PC that needs
    administrator rights, then installs the app itself, so that ordinary
    (non-admin) accounts can start and use it from then on with Start.cmd.

    Run it from the bundle folder (it works on the folder it sits in). Every
    step checks first and only changes what is missing, so it is safe to run
    again. -CheckOnly changes nothing and needs no administrator rights: it
    prints what is in place and what is still missing.

    Always done (the app needs these):
      - Long file paths enabled (Python packages nest deeply)
      - Microsoft Visual C++ 2015-2022 runtime (x64), which PyTorch needs
      - NVIDIA driver checked, and installed if you pass -NvidiaDriverInstaller
      - The bundle folder made writable by every user of this PC
      - "Downloaded from the internet" marks removed from the bundle's files
      - The app's Python and packages installed (Install.cmd, no prompts)
      - Windows Firewall rule for the app's port (TCP 8787), so the app can
        later be shared with other PCs on the network without an admin

    Optional (pass the switch, or -Everything for all of them):
      -StartAtBoot        Start the app when Windows starts, before anyone signs in
      -KeepAwake          Never sleep or hibernate while plugged in
      -DefenderExclusion  Ask Microsoft Defender not to scan the bundle folder
      -ServerStack        PostgreSQL, WSL + Docker Desktop and cloudflared: only
                          for the larger server setup (docs/deployment-self-hosted-pc.md).
                          The portable app never uses them.
.PARAMETER CheckOnly
    Report only; change nothing. Needs no administrator rights.
.PARAMETER NvidiaDriverInstaller
    Path to an NVIDIA driver installer (.exe) downloaded from nvidia.com for
    this PC's card. Installed silently when the driver is missing or too old.
.PARAMETER Port
    The app's port (API_PORT). Default 8787.
.EXAMPLE
    .\Prepare-PC.ps1 -CheckOnly
.EXAMPLE
    .\Prepare-PC.ps1 -NvidiaDriverInstaller D:\drivers\572.83-desktop-win10-win11-64bit.exe -Everything
#>
[CmdletBinding()]
param(
    [switch]$CheckOnly,
    [string]$NvidiaDriverInstaller,
    [int]$Port = 8787,
    [switch]$StartAtBoot,
    [switch]$KeepAwake,
    [switch]$DefenderExclusion,
    [switch]$ServerStack,
    [switch]$Everything,
    [switch]$SkipAppInstall
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

if ($Everything) {
    $StartAtBoot = $true; $KeepAwake = $true; $DefenderExclusion = $true; $ServerStack = $true
}

$Bundle = $PSScriptRoot
$AppDir = Join-Path $Bundle 'app'
$EnvFile = Join-Path $AppDir '.env'
# BUILTIN\Users by its SID, so it works whatever language Windows is in.
$UsersSid = 'S-1-5-32-545'
$TaskName = 'OSCE AI Marker'
$FirewallRuleName = "OSCE AI Marker (TCP $Port)"
# CUDA 12.x (PyTorch's cu128 build) runs on 528.33 or newer on Windows;
# new cards (RTX 50xx) need 570 or newer.
$MinDriver = [version]'528.33'
$RecommendedDriver = [version]'570.0'
$MinFreeGB = 60

$script:Results = New-Object System.Collections.Generic.List[object]
$script:RebootNeeded = $false

function Add-Result {
    param(
        [Parameter(Mandatory)][string]$Step,
        [Parameter(Mandatory)][ValidateSet('OK', 'DONE', 'MISSING', 'WARN', 'FAILED', 'MANUAL', 'SKIPPED')][string]$Status,
        [string]$Detail = ''
    )
    $script:Results.Add([pscustomobject]@{ Step = $Step; Status = $Status; Detail = $Detail })
    $colour = switch ($Status) {
        'OK' { 'Green' } 'DONE' { 'Green' } 'SKIPPED' { 'Gray' }
        'WARN' { 'Yellow' } 'MISSING' { 'Yellow' } 'MANUAL' { 'Yellow' }
        default { 'Red' }
    }
    Write-Host ("[{0,-7}] {1}" -f $Status, $Step) -ForegroundColor $colour
    if ($Detail) { Write-Host "          $Detail" }
}

# Runs one step; an unexpected error fails that step only, never the rest.
function Invoke-Step {
    param([Parameter(Mandatory)][string]$Name, [Parameter(Mandatory)][scriptblock]$Body)
    try { & $Body } catch { Add-Result $Name 'FAILED' $_.Exception.Message }
}

function Test-IsAdmin {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    return (New-Object Security.Principal.WindowsPrincipal $identity).IsInRole(
        [Security.Principal.WindowsBuiltInRole]::Administrator)
}

function Get-Winget {
    $cmd = Get-Command winget.exe -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    return $null
}

# Native programs write progress to stderr; under 'Stop' Windows PowerShell
# would turn that into an error. The exit code is what counts.
function Invoke-Native {
    param([Parameter(Mandatory)][string]$FilePath, [string[]]$Arguments = @())
    $ErrorActionPreference = 'Continue'
    & $FilePath @Arguments 2>&1 | ForEach-Object { Write-Host "          $_" }
    return $LASTEXITCODE
}

function Install-WithWinget {
    param([Parameter(Mandatory)][string]$Id)
    $winget = Get-Winget
    if (-not $winget) { throw 'winget is not available on this PC' }
    $code = Invoke-Native $winget @('install', '--id', $Id, '--exact', '--silent',
        '--accept-package-agreements', '--accept-source-agreements', '--scope', 'machine')
    # -1978335189: already installed and no newer version.
    if ($code -ne 0 -and $code -ne -1978335189) { throw "winget install $Id exited with $code" }
}

function Set-EnvValue {
    param([Parameter(Mandatory)][string]$Key, [Parameter(Mandatory)][string]$Value)
    if (-not (Test-Path -LiteralPath $EnvFile)) {
        Copy-Item -LiteralPath (Join-Path $AppDir '.env.example') -Destination $EnvFile
    }
    $lines = @(Get-Content -LiteralPath $EnvFile)
    $found = $false
    $lines = foreach ($line in $lines) {
        if ($line -match "^\s*$([regex]::Escape($Key))\s*=") { $found = $true; "$Key=$Value" } else { $line }
    }
    if (-not $found) { $lines += "$Key=$Value" }
    Set-Content -LiteralPath $EnvFile -Value $lines -Encoding ASCII
}

# ---------------------------------------------------------------------------

Write-Host ''
Write-Host 'OSCE AI Marker - PC preparation' -ForegroundColor Cyan
Write-Host "Bundle folder: $Bundle"
if ($CheckOnly) { Write-Host 'Check only: nothing will be changed.' }
Write-Host ''

if (-not (Test-Path -LiteralPath (Join-Path $Bundle 'Install.cmd'))) {
    Write-Host 'This script must sit in the bundle folder, next to Install.cmd and Start.cmd.' -ForegroundColor Red
    exit 2
}
if (-not $CheckOnly -and -not (Test-IsAdmin)) {
    Write-Host 'Run this as an administrator (right-click Prepare-PC.cmd > Run as administrator),' -ForegroundColor Red
    Write-Host 'or add -CheckOnly to see what is missing without changing anything.' -ForegroundColor Red
    exit 2
}

$logPath = $null
if (-not $CheckOnly) {
    $logPath = Join-Path $Bundle 'prepare-pc.log'
    try { Start-Transcript -Path $logPath -Append | Out-Null } catch { $logPath = $null }
}

# --- Windows ---------------------------------------------------------------
Invoke-Step 'Windows 10/11, 64-bit' {
    $os = Get-CimInstance Win32_OperatingSystem
    if (-not [Environment]::Is64BitOperatingSystem) {
        Add-Result 'Windows 10/11, 64-bit' 'FAILED' "$($os.Caption) is 32-bit; the app needs 64-bit Windows"
    } elseif ([version]$os.Version -lt [version]'10.0.17763') {
        Add-Result 'Windows 10/11, 64-bit' 'WARN' "$($os.Caption) $($os.Version) is older than Windows 10 1809"
    } else {
        Add-Result 'Windows 10/11, 64-bit' 'OK' "$($os.Caption) $($os.Version)"
    }
}

# --- Where the bundle lives ------------------------------------------------
Invoke-Step 'Bundle folder location' {
    $problems = @()
    if ($Bundle -match 'Program Files') { $problems += 'is under Program Files (ordinary users cannot write there)' }
    if ($Bundle -match 'OneDrive') { $problems += 'is inside OneDrive (it would sync tens of GB of video)' }
    if ($Bundle.StartsWith('\\')) { $problems += 'is on a network share' }
    if ($Bundle -match '\s') { $problems += 'contains a space' }
    if ($Bundle -match '[^\x20-\x7E]') { $problems += 'contains non-English characters' }
    if ($Bundle.Length -gt 40) { $problems += "is long ($($Bundle.Length) characters)" }
    if ($problems) {
        Add-Result 'Bundle folder location' 'WARN' ("The path $($problems -join '; '). Recommended: C:\OSCE-Marker. Move the folder and run this again.")
    } else {
        Add-Result 'Bundle folder location' 'OK' $Bundle
    }
}

Invoke-Step 'Free disk space' {
    $drive = Get-PSDrive -Name ($Bundle.Substring(0, 1)) -ErrorAction Stop
    $freeGB = [math]::Round($drive.Free / 1GB)
    if ($freeGB -lt $MinFreeGB) {
        Add-Result 'Free disk space' 'WARN' "$freeGB GB free on $($drive.Name):. Allow at least $MinFreeGB GB: about 15 GB for the app and speech models, and recordings are large (joining five 3 GB videos needs about 45 GB while it runs)."
    } else {
        Add-Result 'Free disk space' 'OK' "$freeGB GB free on $($drive.Name):"
    }
}

# --- Long paths ------------------------------------------------------------
Invoke-Step 'Long file paths enabled' {
    $key = 'HKLM:\SYSTEM\CurrentControlSet\Control\FileSystem'
    $value = (Get-ItemProperty -Path $key -Name LongPathsEnabled -ErrorAction SilentlyContinue)
    if ($value -and $value.LongPathsEnabled -eq 1) {
        Add-Result 'Long file paths enabled' 'OK'
    } elseif ($CheckOnly) {
        Add-Result 'Long file paths enabled' 'MISSING' 'Some Python packages have paths longer than 260 characters'
    } else {
        Set-ItemProperty -Path $key -Name LongPathsEnabled -Value 1 -Type DWord
        Add-Result 'Long file paths enabled' 'DONE'
    }
}

# --- Visual C++ runtime ----------------------------------------------------
Invoke-Step 'Visual C++ 2015-2022 runtime (x64)' {
    $installed = $false
    foreach ($key in 'HKLM:\SOFTWARE\Microsoft\VisualStudio\14.0\VC\Runtimes\X64',
                     'HKLM:\SOFTWARE\WOW6432Node\Microsoft\VisualStudio\14.0\VC\Runtimes\X64') {
        $v = Get-ItemProperty -Path $key -ErrorAction SilentlyContinue
        if ($v -and $v.Installed -eq 1) { $installed = $true }
    }
    if ($installed) {
        Add-Result 'Visual C++ 2015-2022 runtime (x64)' 'OK'
    } elseif ($CheckOnly) {
        Add-Result 'Visual C++ 2015-2022 runtime (x64)' 'MISSING' 'PyTorch will not load without it'
    } else {
        $exe = Join-Path $env:TEMP 'vc_redist.x64.exe'
        Write-Host '          Downloading the Visual C++ runtime from Microsoft...'
        [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
        Invoke-WebRequest -Uri 'https://aka.ms/vs/17/release/vc_redist.x64.exe' -OutFile $exe -UseBasicParsing
        $p = Start-Process -FilePath $exe -ArgumentList '/install', '/quiet', '/norestart' -Wait -PassThru
        if ($p.ExitCode -eq 3010) { $script:RebootNeeded = $true }
        if ($p.ExitCode -in 0, 1638, 3010) {
            Add-Result 'Visual C++ 2015-2022 runtime (x64)' 'DONE'
        } else {
            Add-Result 'Visual C++ 2015-2022 runtime (x64)' 'FAILED' "installer exited with $($p.ExitCode)"
        }
    }
}

# --- NVIDIA GPU and driver -------------------------------------------------
Invoke-Step 'NVIDIA graphics driver' {
    $gpu = Get-CimInstance Win32_VideoController | Where-Object { $_.Name -match 'NVIDIA' } | Select-Object -First 1
    if (-not $gpu) {
        Add-Result 'NVIDIA graphics driver' 'WARN' 'No NVIDIA card found. The app still works, but transcription runs on the CPU and takes many times longer.'
        return
    }
    $smi = Get-Command nvidia-smi.exe -ErrorAction SilentlyContinue
    $smiPath = if ($smi) { $smi.Source } else { Join-Path $env:WINDIR 'System32\nvidia-smi.exe' }
    $driver = $null; $vramMB = 0
    if (Test-Path -LiteralPath $smiPath) {
        $ErrorActionPreference = 'Continue'
        $line = & $smiPath --query-gpu=driver_version,memory.total --format=csv,noheader,nounits 2>$null | Select-Object -First 1
        $ErrorActionPreference = 'Stop'
        if ($LASTEXITCODE -eq 0 -and $line) {
            $parts = $line -split ',\s*'
            $driver = [version]$parts[0]; $vramMB = [int]$parts[1]
        }
    }
    $ok = $driver -and $driver -ge $MinDriver
    if (-not $ok -and -not $CheckOnly -and $NvidiaDriverInstaller) {
        if (-not (Test-Path -LiteralPath $NvidiaDriverInstaller)) { throw "$NvidiaDriverInstaller not found" }
        Write-Host '          Installing the NVIDIA driver silently (the screen may flicker)...'
        $p = Start-Process -FilePath $NvidiaDriverInstaller -ArgumentList '-s', '-noreboot' -Wait -PassThru
        $script:RebootNeeded = $true
        if ($p.ExitCode -eq 0) {
            Add-Result 'NVIDIA graphics driver' 'DONE' "$($gpu.Name): driver installed; restart Windows before using the app"
        } else {
            Add-Result 'NVIDIA graphics driver' 'FAILED' "installer exited with $($p.ExitCode)"
        }
        return
    }
    if (-not $driver) {
        Add-Result 'NVIDIA graphics driver' 'MANUAL' "$($gpu.Name) found but its driver is not working. Download the driver for this card from https://www.nvidia.com/Download/index.aspx and run this script again with -NvidiaDriverInstaller <path to the .exe>."
    } elseif (-not $ok) {
        Add-Result 'NVIDIA graphics driver' 'MANUAL' "$($gpu.Name) driver $driver is too old (needs $MinDriver or newer). Get a current one from https://www.nvidia.com/Download/index.aspx and pass it with -NvidiaDriverInstaller."
    } else {
        $note = "$($gpu.Name), driver $driver, $([math]::Round($vramMB / 1024)) GB memory"
        if ($driver -lt $RecommendedDriver) { $note += ". Works; a driver of 570 or newer is recommended." }
        if ($vramMB -gt 0 -and $vramMB -le 4096) { $note += ' With 4 GB or less, set WHISPERX_COMPUTE_TYPE=int8 in app\.env.' }
        Add-Result 'NVIDIA graphics driver' 'OK' $note
    }
}

# --- Folder permissions ----------------------------------------------------
Invoke-Step 'Every user can write to the bundle folder' {
    $sid = New-Object Security.Principal.SecurityIdentifier $UsersSid
    $rights = [Security.AccessControl.FileSystemRights]::Modify
    $rules = (Get-Acl -LiteralPath $Bundle).GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier])
    $has = $rules | Where-Object {
        $_.AccessControlType -eq 'Allow' -and
        $_.IdentityReference -eq $sid -and
        ($_.FileSystemRights -band $rights) -eq $rights -and
        ($_.InheritanceFlags -band [Security.AccessControl.InheritanceFlags]::ContainerInherit)
    }
    if ($has) {
        Add-Result 'Every user can write to the bundle folder' 'OK'
    } elseif ($CheckOnly) {
        Add-Result 'Every user can write to the bundle folder' 'MISSING' 'Users could not save uploads, results or the database'
    } else {
        $ErrorActionPreference = 'Continue'
        $out = & icacls.exe $Bundle /grant "*${UsersSid}:(OI)(CI)M" /T /C /Q 2>&1
        $code = $LASTEXITCODE
        $ErrorActionPreference = 'Stop'
        if ($code -eq 0) {
            Add-Result 'Every user can write to the bundle folder' 'DONE' 'Users: Modify, inherited by everything inside'
        } else {
            Add-Result 'Every user can write to the bundle folder' 'FAILED' ($out -join ' ')
        }
    }
}

# --- Mark of the Web -------------------------------------------------------
Invoke-Step 'Internet download marks removed' {
    # Checking every file of the package cache would take minutes; the
    # launchers and tools are what Windows blocks or asks about.
    $candidates = @(Get-ChildItem -LiteralPath $Bundle -File -ErrorAction SilentlyContinue)
    $tools = Join-Path $Bundle 'tools'
    if (Test-Path -LiteralPath $tools) { $candidates += @(Get-ChildItem -LiteralPath $tools -Recurse -File -ErrorAction SilentlyContinue) }
    $marked = @($candidates |
        Where-Object { Get-Item -LiteralPath $_.FullName -Stream Zone.Identifier -ErrorAction SilentlyContinue })
    if (-not $marked) {
        Add-Result 'Internet download marks removed' 'OK'
    } elseif ($CheckOnly) {
        Add-Result 'Internet download marks removed' 'MISSING' "$($marked.Count) files would ask 'Run anyway?' or be blocked"
    } else {
        Get-ChildItem -LiteralPath $Bundle -Recurse -File -ErrorAction SilentlyContinue | Unblock-File -ErrorAction SilentlyContinue
        Add-Result 'Internet download marks removed' 'DONE' "$($marked.Count) files unblocked"
    }
}

# --- The app itself --------------------------------------------------------
Invoke-Step 'App installed (Python and packages)' {
    $python = Join-Path $AppDir '.venv\Scripts\python.exe'
    if ($SkipAppInstall) {
        Add-Result 'App installed (Python and packages)' 'SKIPPED' 'Run Install.cmd as any user later'
    } elseif ($CheckOnly) {
        if (Test-Path -LiteralPath $python) { Add-Result 'App installed (Python and packages)' 'OK' }
        else { Add-Result 'App installed (Python and packages)' 'MISSING' 'Install.cmd has not been run' }
    } else {
        Write-Host '          Running Install.cmd (a few minutes; longer if it has to download)...'
        $code = Invoke-Native (Join-Path $Bundle 'Install.cmd') @('/quiet')
        if ($code -eq 0) {
            Add-Result 'App installed (Python and packages)' 'DONE' 'Fill in app\.env (WHISPERX_HF_TOKEN, NVIDIA_API_KEY) before the first start'
        } else {
            Add-Result 'App installed (Python and packages)' 'FAILED' "Install.cmd exited with $code; see the output above"
        }
        # Files the install just created inherit the folder's permissions, but
        # re-apply in case the bundle was unzipped with its own ACLs.
        $ErrorActionPreference = 'Continue'
        & icacls.exe $Bundle /grant "*${UsersSid}:(OI)(CI)M" /T /C /Q *> $null
        $ErrorActionPreference = 'Stop'
    }
}

# --- Firewall --------------------------------------------------------------
Invoke-Step "Firewall allows TCP $Port" {
    $rule = Get-NetFirewallRule -DisplayName $FirewallRuleName -ErrorAction SilentlyContinue
    $programs = @(Get-ChildItem -LiteralPath $Bundle -Recurse -Filter python.exe -File -ErrorAction SilentlyContinue |
        Where-Object { $_.FullName -match '\\(python|app\\\.venv)\\' })
    if ($rule) {
        Add-Result "Firewall allows TCP $Port" 'OK' 'Other PCs can reach the app once API_HOST=0.0.0.0 is set in app\.env'
    } elseif ($CheckOnly) {
        Add-Result "Firewall allows TCP $Port" 'MISSING' 'Only needed to let other PCs use the app'
    } else {
        New-NetFirewallRule -DisplayName $FirewallRuleName -Direction Inbound -Protocol TCP -LocalPort $Port `
            -Action Allow -Profile Domain, Private | Out-Null
        # Windows also asks about the program the first time it listens; allow
        # the bundled Python up front so no user ever sees that admin prompt.
        foreach ($exe in $programs) {
            New-NetFirewallRule -DisplayName "OSCE AI Marker (Python)" -Direction Inbound -Program $exe.FullName `
                -Action Allow -Profile Domain, Private | Out-Null
        }
        Add-Result "Firewall allows TCP $Port" 'DONE' 'The app still listens on this PC only until API_HOST=0.0.0.0 is set in app\.env'
    }
}

# --- Optional: start at boot -----------------------------------------------
Invoke-Step 'Start the app when Windows starts' {
    $task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if (-not $StartAtBoot) {
        if ($task) { Add-Result 'Start the app when Windows starts' 'OK' 'already registered' }
        else { Add-Result 'Start the app when Windows starts' 'SKIPPED' 'pass -StartAtBoot; until then a user double-clicks Start.cmd' }
    } elseif ($task) {
        Add-Result 'Start the app when Windows starts' 'OK'
    } elseif ($CheckOnly) {
        Add-Result 'Start the app when Windows starts' 'MISSING'
    } else {
        $action = New-ScheduledTaskAction -Execute 'cmd.exe' -Argument "/c `"`"$(Join-Path $Bundle 'Start.cmd')`" /server`"" -WorkingDirectory $Bundle
        $trigger = New-ScheduledTaskTrigger -AtStartup
        $trigger.Delay = 'PT1M'
        $principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
        $settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 3 `
            -RestartInterval (New-TimeSpan -Minutes 1) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew
        Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Principal $principal -Settings $settings | Out-Null
        Add-Result 'Start the app when Windows starts' 'DONE' 'Users then just open http://127.0.0.1:8787 (Start.cmd is not needed)'
    }
}

# --- Optional: keep awake --------------------------------------------------
Invoke-Step 'No sleep while plugged in' {
    if (-not $KeepAwake) { Add-Result 'No sleep while plugged in' 'SKIPPED' 'pass -KeepAwake if the PC hosts the app for others'; return }
    if ($CheckOnly) { Add-Result 'No sleep while plugged in' 'MISSING'; return }
    foreach ($setting in 'standby-timeout-ac', 'hibernate-timeout-ac') {
        $null = Invoke-Native 'powercfg.exe' @('/change', $setting, '0')
    }
    Add-Result 'No sleep while plugged in' 'DONE' 'A school power policy (GPO) can still override this'
}

# --- Optional: Defender ----------------------------------------------------
Invoke-Step 'Defender skips the bundle folder' {
    if (-not $DefenderExclusion) { Add-Result 'Defender skips the bundle folder' 'SKIPPED' 'pass -DefenderExclusion to make installs and starts faster'; return }
    $prefs = Get-MpPreference -ErrorAction SilentlyContinue
    if ($prefs -and $prefs.ExclusionPath -contains $Bundle) { Add-Result 'Defender skips the bundle folder' 'OK'; return }
    if ($CheckOnly) { Add-Result 'Defender skips the bundle folder' 'MISSING'; return }
    Add-MpPreference -ExclusionPath $Bundle
    Add-Result 'Defender skips the bundle folder' 'DONE' 'School-managed Defender policy may ignore or remove this'
}

# --- Optional: server stack ------------------------------------------------
if ($ServerStack) {
    foreach ($pkg in @(
            @{ Name = 'PostgreSQL 17'; Id = 'PostgreSQL.PostgreSQL.17'; Probe = { Get-Service -Name 'postgresql*' -ErrorAction SilentlyContinue } },
            @{ Name = 'Docker Desktop'; Id = 'Docker.DockerDesktop'; Probe = { Test-Path "$env:ProgramFiles\Docker\Docker\Docker Desktop.exe" } },
            @{ Name = 'cloudflared'; Id = 'Cloudflare.cloudflared'; Probe = { Get-Command cloudflared.exe -ErrorAction SilentlyContinue } })) {
        Invoke-Step $pkg.Name {
            if (& $pkg.Probe) { Add-Result $pkg.Name 'OK'; return }
            if ($CheckOnly) { Add-Result $pkg.Name 'MISSING'; return }
            Install-WithWinget -Id $pkg.Id
            Add-Result $pkg.Name 'DONE'
        }
    }
    Invoke-Step 'WSL (for Docker)' {
        $ErrorActionPreference = 'Continue'
        $null = & wsl.exe --status 2>&1
        $has = $LASTEXITCODE -eq 0
        $ErrorActionPreference = 'Stop'
        if ($has) { Add-Result 'WSL (for Docker)' 'OK'; return }
        if ($CheckOnly) { Add-Result 'WSL (for Docker)' 'MISSING'; return }
        $code = Invoke-Native 'wsl.exe' @('--install', '--no-distribution')
        $script:RebootNeeded = $true
        if ($code -eq 0) { Add-Result 'WSL (for Docker)' 'DONE' 'restart Windows to finish' }
        else { Add-Result 'WSL (for Docker)' 'FAILED' "wsl --install exited with $code (virtualisation may be off in the BIOS)" }
    }
} else {
    Add-Result 'Server stack (PostgreSQL, Docker, cloudflared)' 'SKIPPED' 'pass -ServerStack; the portable app does not use it'
}

# --- Summary ---------------------------------------------------------------
Write-Host ''
$script:Results | Format-Table -AutoSize -Wrap | Out-String -Width 160 | Write-Host
$failed = @($script:Results | Where-Object { $_.Status -in 'FAILED' })
$todo = @($script:Results | Where-Object { $_.Status -in 'MISSING', 'MANUAL' })
if ($failed) {
    Write-Host "$($failed.Count) step(s) failed. Fix them and run this again; steps already done are skipped." -ForegroundColor Red
} elseif ($todo) {
    if ($CheckOnly) { Write-Host 'Run Prepare-PC.cmd as an administrator to do the missing steps.' -ForegroundColor Yellow }
    else { Write-Host 'Almost done: do the MANUAL step(s) above, then run this again.' -ForegroundColor Yellow }
} else {
    Write-Host 'Done. Any user of this PC can now double-click Start.cmd.' -ForegroundColor Green
}
if ($script:RebootNeeded) { Write-Host 'Restart Windows before the first start.' -ForegroundColor Yellow }
if ($logPath) { try { Stop-Transcript | Out-Null } catch { } ; Write-Host "Log: $logPath" }
if ($failed) { exit 1 }
exit 0
