<#
.SYNOPSIS
  Builds backend-go remotely via Google Cloud Build (zero local Docker needed)
  and deploys a new Cloud Run revision in asia-southeast1 (Singapore, co-located with Neon).
#>
[CmdletBinding()]
param(
  [string]$Tag = "",
  [int]$MinInstances = 0
)

$ErrorActionPreference = "Stop"
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RepoRoot = Resolve-Path (Join-Path $ScriptDir "..\..")
$StatePath = Join-Path $ScriptDir ".gcp-state.json"
$EnvFile = Join-Path $RepoRoot "backend-go\.env"

if (-not (Test-Path $StatePath)) {
  throw "State file not found at $StatePath. Run infra/gcp/bootstrap.ps1 first."
}
$state = Get-Content $StatePath -Raw | ConvertFrom-Json
$ProjectId = $state.ProjectId
$Region = $state.Region
$ServiceName = $state.ServiceName
$RunSaEmail = $state.RuntimeServiceAccount

if ([string]::IsNullOrWhiteSpace($Tag)) {
  $sha = (& git -C $RepoRoot rev-parse --short HEAD 2>$null)
  if (-not $sha) { $sha = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds().ToString() }
  $Tag = $sha.Trim()
}

$ImageUri = "$($state.ArtifactRegistryRepo)/server:$Tag"

# Parse non-secret config from backend-go/.env
$envMap = @{}
if (Test-Path $EnvFile) {
  foreach ($line in Get-Content $EnvFile) {
    $t = $line.Trim()
    if ($t -eq "" -or $t.StartsWith("#")) { continue }
    $eq = $t.IndexOf('=')
    if ($eq -le 0) { continue }
    $k = $t.Substring(0, $eq).Trim()
    $v = $t.Substring($eq + 1).Trim().Trim('"').Trim("'")
    if ($k -ne "" -and $v -ne "") { $envMap[$k] = $v }
  }
}

$secretCandidates = @("DATABASE_URL", "CLOUDFLARE_API_TOKEN", "GROQ_API_KEY", "GOOGLE_GENAI_API_KEY", "GITHUB_TOKEN")
$secretBindings = @()
foreach ($k in $secretCandidates) {
  $sName = "trace-" + ($k.ToLowerInvariant() -replace "_", "-")
  & gcloud secrets describe $sName --project=$ProjectId 2>$null | Out-Null
  if ($LASTEXITCODE -eq 0) {
    $secretBindings += "${k}=${sName}:latest"
  }
}

$nonSecretKeys = @(
  "APP_CORS_ALLOWED_ORIGINS",
  "CLOUDFLARE_ACCOUNT_ID",
  "PGVECTOR_TABLE",
  "GROQ_FAST_MODEL",
  "GROQ_CHAT_MODELS",
  "GROQ_REASONING_EFFORT",
  "GROQ_MAX_TOKENS",
  "GEMINI_CHAT_MODEL"
)
# Use custom delimiter ^|^ because GROQ_CHAT_MODELS contains commas
$envPairs = @()
foreach ($k in $nonSecretKeys) {
  if ($envMap.ContainsKey($k)) {
    $envPairs += "${k}=$($envMap[$k])"
  }
}
$envArg = "^|^" + ($envPairs -join "|")
$secretArg = $secretBindings -join ","

Write-Host "==> 1. Building backend-go remotely via Cloud Build ($ImageUri)..." -ForegroundColor Cyan
& gcloud builds submit (Join-Path $RepoRoot "backend-go") `
  --tag=$ImageUri `
  --region=$Region `
  --project=$ProjectId
if ($LASTEXITCODE -ne 0) { throw "Cloud Build failed." }

Write-Host "==> 2. Deploying Cloud Run service ($ServiceName in $Region)..." -ForegroundColor Cyan
$deployArgs = @(
  "run", "deploy", $ServiceName,
  "--image=$ImageUri",
  "--region=$Region",
  "--project=$ProjectId",
  "--platform=managed",
  "--allow-unauthenticated",
  "--port=8080",
  "--cpu=1",
  "--memory=512Mi",
  "--min-instances=$MinInstances",
  "--max-instances=2",
  "--no-cpu-throttling",
  "--timeout=300",
  "--concurrency=80",
  "--execution-environment=gen2",
  "--service-account=$RunSaEmail",
  "--set-env-vars=$envArg"
)
if ($secretArg -ne "") {
  $deployArgs += "--set-secrets=$secretArg"
}

& gcloud @deployArgs
if ($LASTEXITCODE -ne 0) { throw "Cloud Run deploy failed." }

$ServiceUrl = (& gcloud run services describe $ServiceName --region=$Region --project=$ProjectId --format="value(status.url)").Trim()
Write-Host "`n================ TRACE CLOUD RUN DEPLOYED ================" -ForegroundColor Green
Write-Host "Live HTTPS URL : $ServiceUrl"
Write-Host "Health Check   : $ServiceUrl/health"
Write-Host "==========================================================" -ForegroundColor Green

Write-Host "==> 3. Verifying live /health endpoint..." -ForegroundColor Cyan
$health = Invoke-RestMethod -Uri "$ServiceUrl/health" -TimeoutSec 15
Write-Host "    Response: $($health | ConvertTo-Json -Compress)" -ForegroundColor Green
