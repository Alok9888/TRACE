<#
.SYNOPSIS
  Syncs secret keys from backend-go/.env into Google Cloud Secret Manager
  and grants least-privilege secretAccessor to the Cloud Run runtime SA.
  Never echoes secret values to stdout.
#>
[CmdletBinding()]
param(
  [string]$EnvFile = ""
)

$ErrorActionPreference = "Stop"
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RepoRoot = Resolve-Path (Join-Path $ScriptDir "..\..")
$StatePath = Join-Path $ScriptDir ".gcp-state.json"

if (-not (Test-Path $StatePath)) {
  throw "State file not found at $StatePath. Run infra/gcp/bootstrap.ps1 first."
}
$state = Get-Content $StatePath -Raw | ConvertFrom-Json
$ProjectId = $state.ProjectId
$RunSaEmail = $state.RuntimeServiceAccount

if ([string]::IsNullOrWhiteSpace($EnvFile)) {
  $EnvFile = Join-Path $RepoRoot "backend-go\.env"
}
if (-not (Test-Path $EnvFile)) {
  throw "Env file not found: $EnvFile"
}

$SecretKeys = @(
  "DATABASE_URL",
  "CLOUDFLARE_API_TOKEN",
  "GROQ_API_KEY",
  "GOOGLE_GENAI_API_KEY",
  "GITHUB_TOKEN"
)

$params = @{}
foreach ($line in Get-Content $EnvFile) {
  $trimmed = $line.Trim()
  if ($trimmed -eq "" -or $trimmed.StartsWith("#")) { continue }
  $trimmed = $trimmed -replace '^export\s+', ''
  $eq = $trimmed.IndexOf('=')
  if ($eq -le 0) { continue }
  $k = $trimmed.Substring(0, $eq).Trim()
  $v = $trimmed.Substring($eq + 1).Trim()
  if ($v.Length -ge 2 -and (($v.StartsWith('"') -and $v.EndsWith('"')) -or ($v.StartsWith("'") -and $v.EndsWith("'")))) {
    $v = $v.Substring(1, $v.Length - 2)
  }
  if ($k -ne "" -and $v -ne "") {
    $params[$k] = $v
  }
}

if ($params.ContainsKey("DATABASE_URL") -and $params["DATABASE_URL"] -match "(localhost|127\.0\.0\.1|host\.docker\.internal)") {
  throw "DATABASE_URL in $EnvFile points to localhost! Set it to your Neon Postgres URL before syncing to GCP."
}

Write-Host "==> Syncing secrets to GCP Secret Manager ($ProjectId)..." -ForegroundColor Cyan
$syncedSecrets = @()
foreach ($key in $SecretKeys) {
  if (-not $params.ContainsKey($key)) { continue }
  $secretName = "trace-" + ($key.ToLowerInvariant() -replace "_", "-")

  & gcloud secrets describe $secretName --project=$ProjectId 2>$null | Out-Null
  if ($LASTEXITCODE -ne 0) {
    & gcloud secrets create $secretName --replication-policy="automatic" --project=$ProjectId | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "Failed creating secret $secretName" }
  }

  $tmpVal = [System.IO.Path]::GetTempFileName()
  try {
    [System.IO.File]::WriteAllText($tmpVal, $params[$key], (New-Object System.Text.UTF8Encoding($false)))
    & gcloud secrets versions add $secretName --data-file=$tmpVal --project=$ProjectId | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "Failed adding version to secret $secretName" }
  } finally {
    Remove-Item $tmpVal -Force -ErrorAction SilentlyContinue
  }

  & gcloud secrets add-iam-policy-binding $secretName `
    --member="serviceAccount:$RunSaEmail" `
    --role="roles/secretmanager.secretAccessor" `
    --project=$ProjectId `
    --quiet | Out-Null

  $syncedSecrets += "${key}=${secretName}:latest"
  Write-Host "    [OK] $secretName -> env:$key"
}

Write-Host "==> Secret Manager sync complete ($($syncedSecrets.Count) secrets)." -ForegroundColor Green
