param(
    [ValidateSet("qa", "prod")]
    [string]$Environment
)

if (-not $Environment) {
    $Environment = Read-Host "Environment (qa/prod)"
    if ($Environment -notin @("qa", "prod")) {
        Write-Error "Environment must be 'qa' or 'prod'."
        exit 1
    }
}

Write-Host "Verifying AWS identity for profile '$Environment'..."
$identity = aws sts get-caller-identity --profile $Environment --output json | ConvertFrom-Json
if (-not $?) {
    Write-Error "Failed to get caller identity. Check that the '$Environment' AWS profile is configured."
    exit 1
}

Write-Host ""
Write-Host "Account : $($identity.Account)"
Write-Host "UserId  : $($identity.UserId)"
Write-Host "ARN     : $($identity.Arn)"
Write-Host ""

$confirm = Read-Host "Deploy to this account? (yes/no)"
if ($confirm -ne "yes") {
    Write-Host "Aborted."
    exit 0
}

$Region = "us-east-1"
$AgentRepoName = "claim-flow-agentcore-agent-$Environment"
$AgentRepoUri = "$($identity.Account).dkr.ecr.$Region.amazonaws.com/$AgentRepoName"
$AgentImageTag = Get-Date -Format "yyyyMMddHHmmss"

Write-Host ""
Write-Host "Ensuring ECR repo '$AgentRepoName' exists for the AgentCore Runtime image..."
aws ecr describe-repositories --repository-names $AgentRepoName --profile $Environment --region $Region *> $null
if (-not $?) {
    aws ecr create-repository --repository-name $AgentRepoName --profile $Environment --region $Region --image-scanning-configuration scanOnPush=true | Out-Null
    if (-not $?) { exit 1 }
}

# AgentCore Runtime (bedrock-agentcore.amazonaws.com) needs pull access to this
# repo. This can't be a CloudFormation-managed policy since the repo itself
# isn't CFN-managed (see infrastructure/template.yaml for why).
# Written to a temp file and passed via file:// — passing a multi-line JSON
# string directly as a native-CLI argument doesn't survive PowerShell's
# argument marshalling reliably.
$AgentRepoPolicyPath = Join-Path $env:TEMP "claim-flow-agentcore-ecr-policy-$Environment.json"
@'
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Principal": { "Service": "bedrock-agentcore.amazonaws.com" },
      "Action": ["ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"]
    }
  ]
}
'@ | Out-File -FilePath $AgentRepoPolicyPath -Encoding ascii -NoNewline
aws ecr set-repository-policy --repository-name $AgentRepoName --policy-text "file://$AgentRepoPolicyPath" --profile $Environment --region $Region | Out-Null
if (-not $?) { exit 1 }
Remove-Item -Path $AgentRepoPolicyPath -ErrorAction SilentlyContinue

Write-Host ""
Write-Host "Building and pushing the AgentCore Runtime image ($AgentRepoUri`:$AgentImageTag)..."
aws ecr get-login-password --profile $Environment --region $Region | docker login --username AWS --password-stdin "$($identity.Account).dkr.ecr.$Region.amazonaws.com"
if (-not $?) { exit 1 }
docker build --platform linux/arm64 -f ../backend/agentcore_agent/Dockerfile -t "$AgentRepoUri`:$AgentImageTag" ../backend
if (-not $?) { exit 1 }
docker push "$AgentRepoUri`:$AgentImageTag"
if (-not $?) { exit 1 }
Write-Host "Agent image pushed."

Write-Host ""
Write-Host "Building inside container (first run pulls the Lambda build image, which can take a few minutes and shows sparse output)..."
sam build --use-container
if (-not $?) { exit 1 }
Write-Host "Build complete."

Write-Host ""
Write-Host "Deploying ($Environment)... this can take several minutes for CloudFormation to finish."
sam deploy --config-env $Environment --profile $Environment --parameter-overrides "EnvironmentName=$Environment AgentImageTag=$AgentImageTag"
if (-not $?) { exit 1 }
Write-Host "Deploy complete."
