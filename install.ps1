[CmdletBinding()]
param(
    [string]$InstallDir = (Join-Path $env:USERPROFILE '.config\agx'),
    [switch]$SkipAgxDownload,
    [switch]$SkipBuild
)

$ErrorActionPreference = 'Stop'
$ScriptPath = $MyInvocation.MyCommand.Path
$RepoRoot = if ($ScriptPath) { Split-Path -Parent $ScriptPath } else { '' }
$TempStage = $null
$ZipUrl = 'https://github.com/a209m/agx-pool/archive/refs/heads/main.zip'
$ExtId = 'hgaodgbplicohehgndmnhcophgdemkbj'
$HostName = 'com.agx.cookie_sync'
$ExtDst = Join-Path $InstallDir 'chrome-extension'
$PoolDir = Join-Path $env:USERPROFILE '.config\agx-pool'
$BridgePath = Join-Path $InstallDir 'agx-bridge.exe'
$AgxUrl = 'https://raw.githubusercontent.com/xsser/agx/main/bin/agx'

try {
    if (-not $RepoRoot -or -not (Test-Path (Join-Path $RepoRoot 'daemon\agx_pool_daemon.py'))) {
        $TempStage = Join-Path ([System.IO.Path]::GetTempPath()) ("agx-pool-" + [guid]::NewGuid().ToString('N'))
        New-Item -ItemType Directory -Force -Path $TempStage | Out-Null
        $zipPath = Join-Path $TempStage 'agx-pool.zip'
        Write-Host "Downloading agx-pool bundle..." -ForegroundColor Cyan
        [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
        Invoke-WebRequest -Uri $ZipUrl -OutFile $zipPath -UseBasicParsing
        Expand-Archive -Path $zipPath -DestinationPath $TempStage -Force
        $RepoRoot = (Get-ChildItem $TempStage -Directory | Select-Object -First 1).FullName
        if (-not $RepoRoot -or -not (Test-Path (Join-Path $RepoRoot 'daemon\agx_pool_daemon.py'))) {
            throw "Downloaded archive missing daemon/agx_pool_daemon.py"
        }
    }

Write-Host "Installing agx-pool to $InstallDir ..." -ForegroundColor Cyan

New-Item -ItemType Directory -Force -Path $InstallDir, $ExtDst, $PoolDir | Out-Null

# Harden ~/.config/agx-pool ACL to current user only
try {
    $acl = Get-Acl -Path $PoolDir
    $acl.SetAccessRuleProtection($true, $false)
    $me = [System.Security.Principal.WindowsIdentity]::GetCurrent().User
    $rule = New-Object System.Security.AccessControl.FileSystemAccessRule(
        $me,
        [System.Security.AccessControl.FileSystemRights]::FullControl,
        ([System.Security.AccessControl.InheritanceFlags]'ContainerInherit,ObjectInherit'),
        [System.Security.AccessControl.PropagationFlags]::None,
        [System.Security.AccessControl.AccessControlType]::Allow
    )
    $acl.ResetAccessRule($rule)
    Set-Acl -Path $PoolDir -AclObject $acl
} catch {
    Write-Warning "Could not tighten ACL on ${PoolDir}: $_"
}

# Copy daemon, desktop UI, and Chromium extension files
Copy-Item (Join-Path $RepoRoot 'daemon\*') $InstallDir -Force
Copy-Item (Join-Path $RepoRoot 'desktop\*') $InstallDir -Force
Copy-Item (Join-Path $RepoRoot 'extension\*') $ExtDst -Force

# Download unmodified upstream xsser/agx zipapp
$AgxBundle = Join-Path $InstallDir 'agx.pyz'
if (-not $SkipAgxDownload) {
    Write-Host "Downloading upstream xsser/agx zipapp -> $AgxBundle ..."
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
    Invoke-WebRequest -Uri $AgxUrl -OutFile $AgxBundle -UseBasicParsing
} elseif (-not (Test-Path $AgxBundle)) {
    Write-Warning "Skipped download and $AgxBundle does not exist yet."
}

# Build Go stdio / native-messaging bridge
if (-not $SkipBuild) {
    $goCmd = Get-Command go -ErrorAction SilentlyContinue
    if (-not $goCmd) {
        throw "Go compiler not found on PATH. Install Go 1.22+ (https://go.dev/dl/) or re-run with -SkipBuild."
    }
    Write-Host "Building agx-bridge.exe ..."
    Push-Location (Join-Path $RepoRoot 'bridge')
    try {
        & go build -ldflags="-s -w -H=windowsgui" -o $BridgePath .
        if ($LASTEXITCODE -ne 0) {
            throw "go build failed with exit code $LASTEXITCODE"
        }
    } finally {
        Pop-Location
    }
}

# Write Native Messaging manifest (UTF-8 without BOM)
$manifestPath = Join-Path $InstallDir "$HostName.json"
$manifestObj = [ordered]@{
    name            = $HostName
    description     = 'AGX Pool Cookie Sync Native Messaging Host'
    path            = $BridgePath
    type            = 'stdio'
    allowed_origins = @("chrome-extension://$ExtId/")
}
$manifestJson = ($manifestObj | ConvertTo-Json -Depth 4) + "`n"
[System.IO.File]::WriteAllText($manifestPath, $manifestJson, [System.Text.UTF8Encoding]::new($false))

# Register HKCU NativeMessagingHosts for Chrome, Brave, and Edge
$regPaths = @(
    "HKCU:\Software\Google\Chrome\NativeMessagingHosts\$HostName",
    "HKCU:\Software\BraveSoftware\Brave-Browser\NativeMessagingHosts\$HostName",
    "HKCU:\Software\Microsoft\Edge\NativeMessagingHosts\$HostName"
)
foreach ($rp in $regPaths) {
    New-Item -Path $rp -Force | Out-Null
    Set-ItemProperty -Path $rp -Name '(default)' -Value $manifestPath
}

Write-Host ""
Write-Host "Installed successfully!" -ForegroundColor Green
Write-Host "1. Load unpacked Chrome/Brave/Edge extension from:"
Write-Host "   $ExtDst"
Write-Host "2. Add this MCP server to Antigravity / OpenCode / Codex / Claude:"
Write-Host @"
   {
     "mcpServers": {
       "agx": {
         "command": "$($BridgePath -replace '\\', '\\')",
         "args": ["mcp"]
       }
     }
   }
"@
Write-Host "3. (Optional) Launch desktop fallback UI:"
Write-Host "   powershell -NoProfile -ExecutionPolicy Bypass -File `"$InstallDir\agx-accounts-ui.ps1`""
} finally {
    if ($TempStage -and (Test-Path $TempStage)) {
        Remove-Item -Recurse -Force $TempStage -ErrorAction SilentlyContinue
    }
}
