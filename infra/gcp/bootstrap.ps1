<#
.SYNOPSIS
  Idempotently bootstraps TRACE's Google Cloud Run stack in asia-southeast1 (Singapore):
    - Enables Cloud Run, Artifact Registry, Cloud Build, Secret Manager, and IAM APIs
    - Creates Artifact Registry Docker repository with 5-image cleanup policy (free-tier safe)
    - Creates least-privilege Cloud Run runtime service account
    - Creates Workload Identity Federation (keyless GitHub Actions OIDC) scoped to Alok9888/TRACE:main
#>
[CmdletBinding()]
param(
  [Parameter(Mandatory = $true)]
  [string]$ProjectId,
  [string]$Region = "asia-southeast1",
  [string]$ServiceName = "trace-backend",
  [string]$GitHubRepo = "Alok9888/TRACE"
)

$ErrorActionPreference = "Stop"
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$StatePath = Join-Path $ScriptDir ".gcp-state.json"

function Write-Utf8NoBom {
  param([string]$Path, [string]$Content)
  [System.IO.File]::WriteAllText($Path, $Content, (New-Object System.Text.UTF8Encoding($false)))
}

function Invoke-Gcloud {
  param([string[]]$ArgsList, [switch]$IgnoreError)
  if ($IgnoreError) {
    $out = & gcloud @ArgsList 2>$null
  } else {
    $out = & gcloud @ArgsList
  }
  if ($LASTEXITCODE -ne 0 -and -not $IgnoreError) {
    throw "gcloud $($ArgsList -join ' ') failed with exit code $LASTEXITCODE"
  }
  return $out
}

Write-Host "==> 1. Setting active GCP project ($ProjectId)..." -ForegroundColor Cyan
Invoke-Gcloud @("config", "set", "project", $ProjectId) | Out-Null
$ProjectNumber = (Invoke-Gcloud @("projects", "describe", $ProjectId, "--format=value(projectNumber)")).Trim()
Write-Host "    Project: $ProjectId | Number: $ProjectNumber | Region: $Region"

Write-Host "==> 2. Enabling required GCP APIs..." -ForegroundColor Cyan
Invoke-Gcloud @(
  "services", "enable",
  "run.googleapis.com",
  "artifactregistry.googleapis.com",
  "cloudbuild.googleapis.com",
  "secretmanager.googleapis.com",
  "iam.googleapis.com",
  "iamcredentials.googleapis.com",
  "--project=$ProjectId"
) | Out-Null

Write-Host "==> 3. Provisioning Artifact Registry ($ServiceName in $Region)..." -ForegroundColor Cyan
$repoCheck = Invoke-Gcloud @("artifacts", "repositories", "describe", $ServiceName, "--location=$Region", "--project=$ProjectId", "--format=value(name)") -IgnoreError
if (-not $repoCheck) {
  Invoke-Gcloud @(
    "artifacts", "repositories", "create", $ServiceName,
    "--repository-format=docker",
    "--location=$Region",
    "--description=TRACE Go backend container images",
    "--project=$ProjectId"
  ) | Out-Null
  Write-Host "    Created Artifact Registry repo: $Region-docker.pkg.dev/$ProjectId/$ServiceName"
} else {
  Write-Host "    Reusing Artifact Registry repo: $Region-docker.pkg.dev/$ProjectId/$ServiceName"
}

# Keep only the 5 most recent images to stay inside Artifact Registry's 500 MB free tier
$cleanupJson = @(
  @{
    name   = "keep-recent-5"
    action = @{ type = "Keep" }
    mostRecentVersions = @{ keepCount = 5 }
  },
  @{
    name   = "delete-older"
    action = @{ type = "Delete" }
    condition = @{ olderThan = "86400s" }
  }
) | ConvertTo-Json -Depth 5

$tmpPolicy = [System.IO.Path]::GetTempFileName()
Write-Utf8NoBom $tmpPolicy $cleanupJson
Invoke-Gcloud @(
  "artifacts", "repositories", "set-cleanup-policies", $ServiceName,
  "--location=$Region",
  "--policy=$tmpPolicy",
  "--project=$ProjectId",
  "--no-dry-run"
) -IgnoreError | Out-Null
Remove-Item $tmpPolicy -Force

Write-Host "==> 4. Provisioning least-privilege Cloud Run runtime Service Account..." -ForegroundColor Cyan
$RunSaName = "trace-backend-run"
$RunSaEmail = "$RunSaName@$ProjectId.iam.gserviceaccount.com"
$saCheck = Invoke-Gcloud @("iam", "service-accounts", "describe", $RunSaEmail, "--project=$ProjectId", "--format=value(email)") -IgnoreError
if (-not $saCheck) {
  Invoke-Gcloud @(
    "iam", "service-accounts", "create", $RunSaName,
    "--display-name=TRACE Cloud Run Runtime",
    "--project=$ProjectId"
  ) | Out-Null
  Write-Host "    Created runtime SA: $RunSaEmail"
} else {
  Write-Host "    Reusing runtime SA: $RunSaEmail"
}

Write-Host "==> 5. Provisioning GitHub Actions Workload Identity Federation (keyless OIDC)..." -ForegroundColor Cyan
$DeploySaName = "trace-github-deploy"
$DeploySaEmail = "$DeploySaName@$ProjectId.iam.gserviceaccount.com"
$depSaCheck = Invoke-Gcloud @("iam", "service-accounts", "describe", $DeploySaEmail, "--project=$ProjectId", "--format=value(email)") -IgnoreError
if (-not $depSaCheck) {
  Invoke-Gcloud @(
    "iam", "service-accounts", "create", $DeploySaName,
    "--display-name=TRACE GitHub Actions Deployer",
    "--project=$ProjectId"
  ) | Out-Null
  Write-Host "    Created deploy SA: $DeploySaEmail"
} else {
  Write-Host "    Reusing deploy SA: $DeploySaEmail"
}

foreach ($role in @("roles/run.admin", "roles/artifactregistry.writer")) {
  Invoke-Gcloud @(
    "projects", "add-iam-policy-binding", $ProjectId,
    "--member=serviceAccount:$DeploySaEmail",
    "--role=$role",
    "--quiet"
  ) | Out-Null
}

# Allow deploy SA to actAs ONLY the Cloud Run runtime SA
Invoke-Gcloud @(
  "iam", "service-accounts", "add-iam-policy-binding", $RunSaEmail,
  "--member=serviceAccount:$DeploySaEmail",
  "--role=roles/iam.serviceAccountUser",
  "--project=$ProjectId",
  "--quiet"
) | Out-Null

$PoolId = "github-actions-pool"
$ProviderId = "github-oidc"

$poolCheck = Invoke-Gcloud @("iam", "workload-identity-pools", "describe", $PoolId, "--location=global", "--project=$ProjectId", "--format=value(name)") -IgnoreError
if (-not $poolCheck) {
  Invoke-Gcloud @(
    "iam", "workload-identity-pools", "create", $PoolId,
    "--location=global",
    "--display-name=GitHub Actions Pool",
    "--project=$ProjectId"
  ) | Out-Null
}

$provCheck = Invoke-Gcloud @("iam", "workload-identity-pools", "providers", "describe", $ProviderId, "--location=global", "--workload-identity-pool=$PoolId", "--project=$ProjectId", "--format=value(name)") -IgnoreError
if (-not $provCheck) {
  Invoke-Gcloud @(
    "iam", "workload-identity-pools", "providers", "create-oidc", $ProviderId,
    "--location=global",
    "--workload-identity-pool=$PoolId",
    "--display-name=GitHub OIDC",
    "--issuer-uri=https://token.actions.githubusercontent.com",
    "--attribute-mapping=google.subject=assertion.sub,attribute.repository=assertion.repository,attribute.ref=assertion.ref",
    "--attribute-condition=assertion.repository=='$GitHubRepo' && assertion.ref=='refs/heads/main'",
    "--project=$ProjectId"
  ) | Out-Null
}

$WifProvider = "projects/$ProjectNumber/locations/global/workloadIdentityPools/$PoolId/providers/$ProviderId"
$WifMember = "principalSet://iam.googleapis.com/projects/$ProjectNumber/locations/global/workloadIdentityPools/$PoolId/attribute.repository/$GitHubRepo"

Invoke-Gcloud @(
  "iam", "service-accounts", "add-iam-policy-binding", $DeploySaEmail,
  "--role=roles/iam.workloadIdentityUser",
  "--member=$WifMember",
  "--project=$ProjectId",
  "--quiet"
) | Out-Null

$state = [ordered]@{
  ProjectId                  = $ProjectId
  ProjectNumber              = $ProjectNumber
  Region                     = $Region
  ServiceName                = $ServiceName
  ArtifactRegistryRepo       = "$Region-docker.pkg.dev/$ProjectId/$ServiceName"
  RuntimeServiceAccount      = $RunSaEmail
  DeployServiceAccount       = $DeploySaEmail
  WorkloadIdentityProvider   = $WifProvider
  GitHubRepo                 = $GitHubRepo
}
Write-Utf8NoBom $StatePath ($state | ConvertTo-Json -Depth 4)

Write-Host "`n================ TRACE GCP BOOTSTRAP COMPLETE ================" -ForegroundColor Green
Write-Host "Project ID                 : $ProjectId"
Write-Host "Artifact Registry          : $($state.ArtifactRegistryRepo)"
Write-Host "Runtime Service Account    : $RunSaEmail"
Write-Host "GitHub Actions WIF Provider: $WifProvider"
Write-Host "GitHub Actions Deploy SA   : $DeploySaEmail"
Write-Host "State Saved To             : $StatePath (gitignored)"
Write-Host "==============================================================" -ForegroundColor Green
