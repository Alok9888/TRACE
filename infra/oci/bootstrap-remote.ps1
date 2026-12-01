<#
.SYNOPSIS
  One-command Oracle Cloud (OCI) Always Free bootstrap & deploy over SSH:
    - Installs Docker + Caddy (free automatic Let's Encrypt HTTPS via <ip>.sslip.io)
    - Opens OCI Ubuntu iptables ports 80/443
    - Syncs backend-go/.env safely to /etc/trace/backend.env (chmod 600)
    - Uploads backend-go source, builds on the OCI VM (zero local Docker needed),
      and performs an atomic blue/green deploy with live HTTPS /health verification.
#>
[CmdletBinding()]
param(
  [Parameter(Mandatory = $true)]
  [string]$HostIp,
  [Parameter(Mandatory = $true)]
  [string]$KeyPath,
  [string]$SshUser = "ubuntu",
  [string]$CustomDomain = ""
)

$ErrorActionPreference = "Stop"
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RepoRoot = Resolve-Path (Join-Path $ScriptDir "..\..")
$EnvFile = Join-Path $RepoRoot "backend-go\.env"

if (-not (Test-Path $KeyPath)) { throw "SSH key not found: $KeyPath" }
if (-not (Test-Path $EnvFile)) { throw "Env file not found: $EnvFile" }

# Guard against accidentally shipping localhost Postgres URL
$dbLine = (Get-Content $EnvFile | Where-Object { $_ -match '^DATABASE_URL=' } | Select-Object -First 1)
if ($dbLine -match '(localhost|127\.0\.0\.1|host\.docker\.internal)') {
  throw "DATABASE_URL in $EnvFile points to localhost! Set it to your Neon Postgres URL first."
}

$Domain = if ([string]::IsNullOrWhiteSpace($CustomDomain)) {
  ($HostIp -replace '\.', '-') + ".sslip.io"
} else {
  $CustomDomain
}

$sshOpts = @("-i", $KeyPath, "-o", "StrictHostKeyChecking=accept-new", "-o", "ConnectTimeout=15")
$remote = "${SshUser}@${HostIp}"

Write-Host "==> 1. Uploading setup scripts & backend-go/.env to $remote..." -ForegroundColor Cyan
$tmpSetup = [System.IO.Path]::GetTempFileName()
$tmpDeploy = [System.IO.Path]::GetTempFileName()
$tmpEnv = [System.IO.Path]::GetTempFileName()
try {
  # Normalize LF line endings for Linux
  [System.IO.File]::WriteAllText($tmpSetup, ((Get-Content (Join-Path $ScriptDir "setup-vm.sh") -Raw) -replace "`r`n", "`n"), (New-Object System.Text.UTF8Encoding($false)))
  [System.IO.File]::WriteAllText($tmpDeploy, ((Get-Content (Join-Path $ScriptDir "deploy-trace.sh") -Raw) -replace "`r`n", "`n"), (New-Object System.Text.UTF8Encoding($false)))
  [System.IO.File]::WriteAllText($tmpEnv, ((Get-Content $EnvFile -Raw) -replace "`r`n", "`n"), (New-Object System.Text.UTF8Encoding($false)))

  & scp @sshOpts $tmpSetup "${remote}:/tmp/setup-vm.sh"
  if ($LASTEXITCODE -ne 0) { throw "scp setup-vm.sh failed" }
  & scp @sshOpts $tmpDeploy "${remote}:/tmp/deploy-trace.sh"
  if ($LASTEXITCODE -ne 0) { throw "scp deploy-trace.sh failed" }
  & scp @sshOpts $tmpEnv "${remote}:/tmp/backend.env"
  if ($LASTEXITCODE -ne 0) { throw "scp backend.env failed" }
} finally {
  Remove-Item $tmpSetup, $tmpDeploy, $tmpEnv -Force -ErrorAction SilentlyContinue
}

Write-Host "==> 2. Bootstrapping Docker, Caddy HTTPS ($Domain), and iptables on OCI VM..." -ForegroundColor Cyan
$setupCmd = "chmod +x /tmp/setup-vm.sh /tmp/deploy-trace.sh && sudo mv -f /tmp/deploy-trace.sh /usr/local/bin/deploy-trace.sh && sudo /tmp/setup-vm.sh '$Domain' && sudo mv -f /tmp/backend.env /etc/trace/backend.env && sudo chmod 600 /etc/trace/backend.env && rm -f /tmp/setup-vm.sh"
& ssh @sshOpts $remote $setupCmd
if ($LASTEXITCODE -ne 0) { throw "Remote VM bootstrap failed" }

Write-Host "==> 3. Packing & uploading backend-go source (excluding .env)..." -ForegroundColor Cyan
$tarFile = Join-Path ([System.IO.Path]::GetTempPath()) "trace-backend-go.tar.gz"
if (Test-Path $tarFile) { Remove-Item $tarFile -Force }
& tar -czf $tarFile --exclude=".env" -C $RepoRoot "backend-go"
if ($LASTEXITCODE -ne 0) { throw "tar backend-go failed" }

try {
  & scp @sshOpts $tarFile "${remote}:/tmp/trace-backend-go.tar.gz"
  if ($LASTEXITCODE -ne 0) { throw "scp source tarball failed" }
} finally {
  Remove-Item $tarFile -Force -ErrorAction SilentlyContinue
}

Write-Host "==> 4. Building Docker image on OCI VM & running blue/green deploy..." -ForegroundColor Cyan
$buildCmd = "sudo rm -rf /opt/trace/backend-go && sudo tar -xzf /tmp/trace-backend-go.tar.gz -C /opt/trace && rm -f /tmp/trace-backend-go.tar.gz && sudo /usr/local/bin/deploy-trace.sh --local-src /opt/trace/backend-go"
& ssh @sshOpts $remote $buildCmd
if ($LASTEXITCODE -ne 0) { throw "Remote build/deploy failed" }

Write-Host "`n==> 5. Verifying live HTTPS endpoint (waiting up to 30s for Let's Encrypt cert)..." -ForegroundColor Cyan
$ok = $false
for ($i = 1; $i -le 10; $i++) {
  try {
    $res = Invoke-RestMethod -Uri "https://$Domain/health" -TimeoutSec 10
    Write-Host "    [OK] https://$Domain/health -> $($res | ConvertTo-Json -Compress)" -ForegroundColor Green
    $ok = $true
    break
  } catch {
    Write-Host "    [$i/10] Waiting for TLS cert / health..."
    Start-Sleep -Seconds 3
  }
}

Write-Host "`n================ TRACE OCI DEPLOY COMPLETE ================" -ForegroundColor Green
Write-Host "Live HTTPS Endpoint : https://$Domain"
Write-Host "Health Check        : https://$Domain/health"
Write-Host "===========================================================" -ForegroundColor Green
if (-not $ok) {
  Write-Warning "HTTPS health check did not respond yet. Ensure TCP ports 80 and 443 are open in your OCI VCN Security List (Ingress Rules)."
}
