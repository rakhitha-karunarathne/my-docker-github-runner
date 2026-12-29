# Sets up SSH key login from this machine to a Windows Docker host (such as the Dell), so it
# can be monitored and deployed to from here. Run it HERE, once the OpenSSH server is running
# on that host:
#
#   powershell -ExecutionPolicy Bypass -File scripts\setup-ssh-key.ps1 -User <account on the Dell>
#
# It asks for that account's Windows password once, to put this machine's public key on the
# host. Then "ssh dell" logs in with the key. Safe to run again.
# Use the account that runs Docker Desktop on the host.

param(
    [Parameter(Mandatory = $true)][string]$User,
    [string]$Address = '192.168.1.77',
    [string]$Alias = 'dell'
)
$ErrorActionPreference = 'Stop'

$sshDir = Join-Path $HOME '.ssh'
$key = Join-Path $sshDir 'id_ed25519'
if (-not (Test-Path $key)) {
    New-Item -ItemType Directory -Force $sshDir | Out-Null
    ssh-keygen -q -t ed25519 -f $key -N '""'
    if ($LASTEXITCODE) { throw 'Could not create an SSH key.' }
}
$type, $blob = (Get-Content "$key.pub" -TotalCount 1).Split(' ')[0, 1]

# Runs on the host. Windows reads administrators' keys from a separate file, and ignores
# that file unless only Administrators and SYSTEM can use it.
$remote = @'
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$me = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
$admin = $me.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if ($admin) { $file = "$env:ProgramData\ssh\administrators_authorized_keys" }
else { $file = "$env:USERPROFILE\.ssh\authorized_keys" }
New-Item -ItemType Directory -Force (Split-Path $file) | Out-Null
$lines = @()
if (Test-Path $file) { $lines = @(Get-Content $file | Where-Object { $_.Trim() }) }
if (-not ($lines -match '^[^#]*BLOB')) { $lines += 'TYPE BLOB' }
[IO.File]::WriteAllLines($file, [string[]]$lines)
if ($admin) {
    icacls $file /inheritance:r /grant '*S-1-5-32-544:F' '*S-1-5-18:F' | Out-Null
    if ($LASTEXITCODE) { throw "Could not set the permissions of $file" }
}
Write-Output "[ssh] Key is in $file on $env:COMPUTERNAME"
'@
$remote = $remote.Replace("'^[^#]*BLOB'", "'^[^#]*$([regex]::Escape($blob))'").Replace('TYPE BLOB', "$type $blob")
$encoded = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($remote))

Write-Host "[ssh] Connecting to $User@$Address. Enter that account's Windows password if asked."
ssh -l $User $Address "powershell -NoProfile -NonInteractive -EncodedCommand $encoded"
if ($LASTEXITCODE) { throw "Could not install the key on $Address. Is its OpenSSH server running, and port 22 open?" }

$config = Join-Path $sshDir 'config'
$text = ''
if (Test-Path $config) { $text = [IO.File]::ReadAllText($config) }
if ($text -match "(?m)^\s*Host\s+$([regex]::Escape($Alias))\s*$") {
    Write-Host "[ssh] $config already has '$Alias'; leaving it as it is."
} else {
    $entry = "`r`nHost $Alias`r`n  HostName $Address`r`n  User $User`r`n  IdentityFile ~/.ssh/id_ed25519`r`n"
    [IO.File]::AppendAllText($config, $entry)
}

ssh -o BatchMode=yes $Alias hostname
if ($LASTEXITCODE) { throw "The key is installed, but 'ssh $Alias' still doesn't log in with it." }
Write-Host "[ssh] Done: 'ssh $Alias' works without a password."
