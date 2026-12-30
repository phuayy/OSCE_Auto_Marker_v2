<#
.SYNOPSIS
    Backs up the OSCE AI Marker database and storage tree.
.DESCRIPTION
    Two things make up this deployment's state (see docs/deployment-vm.md
    "Backup and data retention"), and a backup is only consistent if both are
    captured close together: the database (scripts/backup_database.py --dest)
    and storageRoot (a robocopy mirror). A file that is gone from storageRoot
    is moved out of the mirror to storage-removed\<date>\, not deleted. DB
    backups and those folders are pruned after backupRetentionDays. Intended to run nightly via a Scheduled Task
    (Install-OsceService.ps1 -RegisterBackupTask).

    NOT covered by this script, on purpose: AUTH_SECRET and
    CREDENTIAL_ENCRYPTION_KEY. Both live in .env, not in the database or
    storageRoot. Keep them in a password manager  --  restoring the database
    without the matching key material makes every operator-saved LLM
    provider key unreadable (see docs/deployment-vm.md "Backup and data
    retention").
.PARAMETER HostConfig
    Path to a host.config.json (see host.config.example.json).
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$HostConfig
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

Import-Module (Join-Path $PSScriptRoot 'OsceDeploy.psm1') -Force

$config = Get-OsceHostConfig -Path $HostConfig
$dbBackupDir = Join-Path $config.backupsDir 'db'
$storageBackupDir = Join-Path $config.backupsDir 'storage'
$removedDir = Join-Path $config.backupsDir 'storage-removed'
$robocopyLog = Join-Path $config.backupsDir 'robocopy.log'

$result = @{ event = 'backup'; result = 'success' }

try {
    Write-OsceLog "Backing up database to $dbBackupDir and pruning backups older than $($config.backupRetentionDays) days" -Level 'STEP'
    $backup = Invoke-OsceBackupDatabase -RepoDir $config.repoDir -Dest $dbBackupDir -PruneDays $config.backupRetentionDays
    Write-OsceLog "Database backup written: $($backup.path) ($($backup.sizeBytes) bytes)"
    $result['dbBackupPath'] = $backup.path
    $result['dbBackupSizeBytes'] = $backup.sizeBytes
    $result['dbBackupCreatedAt'] = $backup.createdAt

    Write-OsceLog "Mirroring $($config.storageRoot) to $storageBackupDir" -Level 'STEP'
    if (-not (Test-Path -LiteralPath $storageBackupDir)) {
        New-Item -ItemType Directory -Path $storageBackupDir -Force | Out-Null
    }
    # An empty storageRoot is an unmounted disk or a wrong path, not a night's
    # work, and must not start the clock on the whole mirror.
    # Test-Path first: -File does not even bind for a drive that is not there.
    $sourceFile = if (Test-Path -LiteralPath $config.storageRoot) {
        Get-ChildItem -LiteralPath $config.storageRoot -Recurse -File -Force -ErrorAction SilentlyContinue | Select-Object -First 1
    }
    if (-not $sourceFile -and (Get-ChildItem -LiteralPath $storageBackupDir -Recurse -File -Force | Select-Object -First 1)) {
        throw "storageRoot $($config.storageRoot) is missing or has no files, but the mirror $storageBackupDir does. Refusing to mirror."
    }
    $cleanupErrors = @($backup.pruneErrors)
    $cleanupErrors += @(Move-OsceRemovedFiles -StorageRoot $config.storageRoot -MirrorDir $storageBackupDir -RemovedDir $removedDir)
    # /E, never /MIR: robocopy must not delete from the mirror. The top-level run
    # folder holds only api.lock, which nobody can read while the API runs.
    $runDir = [System.IO.Path]::GetFullPath((Join-Path $config.storageRoot 'run'))
    & robocopy $config.storageRoot $storageBackupDir /E /XD $runDir /R:2 /W:5 /NP "/LOG+:$robocopyLog"
    $robocopyExit = $LASTEXITCODE
    # After the mirror, so a folder that will not go never costs a night of videos;
    # before its verdict, so a file that never copies does not keep deleted videos for ever.
    $cleanupErrors += @(Remove-OsceExpiredFolders -RemovedDir $removedDir -Days $config.backupRetentionDays)
    # Robocopy exit codes are a bitmask, not a plain 0/nonzero convention:
    # 0 = nothing to copy, 1 = files copied, 2 = extra files present at the
    # destination; 4 = a file that was not copied because the mirror has a
    # folder of that name; 8+ = a real failure (e.g. 16 = fatal error).
    if ($robocopyExit -ge 4) {
        throw "robocopy exited $robocopyExit (4 or more means files were not copied). See $robocopyLog. $(($cleanupErrors | Select-Object -First 5) -join '; ')"
    }
    Write-OsceLog "Storage mirror complete (robocopy exit $robocopyExit)."
    $result['storageMirrorExitCode'] = $robocopyExit

    if ($cleanupErrors) {
        throw "The database and storage were backed up, but old or removed files could not be cleared: $($cleanupErrors -join '; ')"
    }

    Add-OsceDeployLogEntry -DeployLogPath $config.deployLog -Entry $result
    Write-OsceLog 'Backup complete. Note: AUTH_SECRET and CREDENTIAL_ENCRYPTION_KEY are NOT included  --  keep them in a password manager (see docs/deployment-vm.md).' -Level 'STEP'
} catch {
    Add-OsceDeployLogEntry -DeployLogPath $config.deployLog -Entry @{
        event  = 'backup'
        result = 'failed'
        error  = $_.Exception.Message
    }
    Write-OsceLog "Backup failed: $($_.Exception.Message)" -Level 'ERROR'
    throw
}
