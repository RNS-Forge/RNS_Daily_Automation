param(
    [switch]$SkipTests,
    [switch]$TriggerRun
)

$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

$KEY = "C:\Temp Files\Daily Tasks Automation ( AWS Secret )\.Env\linked-in-posting.pem"
$EC2_HOST = "ubuntu@16.179.219.41"
$REMOTE_DIR = "/opt/ai-content-automation"
$SSH_OPTS = @("-o", "ConnectTimeout=15", "-o", "ServerAliveInterval=10", "-o", "ServerAliveCountMax=3")

if (-not (Test-Path -LiteralPath $KEY)) {
    throw "SSH key not found at: $KEY"
}

if (-not $SkipTests) {
    Write-Host "[1/5] Running unit tests..." -ForegroundColor Cyan
    & ".\.venv\Scripts\python.exe" -m pytest tests/test_aws_approval_and_minimal_calls.py -v
    if ($LASTEXITCODE -ne 0) {
        throw "Unit tests failed! Aborting EC2 deploy."
    }
}

Write-Host "[2/5] Stopping EC2 service & stale Chrome to free RAM/swap before upload..." -ForegroundColor Cyan
ssh @SSH_OPTS -i "$KEY" $EC2_HOST "cd $REMOTE_DIR && (sudo pkill -9 -f chrome || true) && (sudo pkill -9 -f playwright || true) && (docker compose down || true) && (sudo systemctl stop ai-automation-approval || true) && sudo chown -R ubuntu:ubuntu $REMOTE_DIR"

$bundle = Join-Path $env:TEMP "ai_automation_deploy.tar.gz"
try {
    Write-Host "[3/5] Packing clean source bundle & uploading to EC2..." -ForegroundColor Cyan
    tar.exe "--exclude=__pycache__" "--exclude=*.pyc" -czf "$bundle" `
        .env .env.example approval_server.py main.py README.md `
        tests/test_aws_approval_and_minimal_calls.py `
        config tools repositories agents publishers services graph aws
    if ($LASTEXITCODE -ne 0) {
        throw "Failed to create deployment tar bundle."
    }
    scp @SSH_OPTS -i "$KEY" "$bundle" "${EC2_HOST}:/tmp/ai_automation_deploy.tar.gz"
    if ($LASTEXITCODE -ne 0) {
        throw "SCP upload failed."
    }
}
finally {
    Remove-Item -LiteralPath $bundle -Force -ErrorAction SilentlyContinue
}

Write-Host "[4/5] Extracting bundle & restarting host systemd service..." -ForegroundColor Cyan
ssh @SSH_OPTS -i "$KEY" $EC2_HOST "tar -xzf /tmp/ai_automation_deploy.tar.gz -C $REMOTE_DIR && rm -f /tmp/ai_automation_deploy.tar.gz && sudo chown -R ubuntu:ubuntu $REMOTE_DIR && if [ -d /opt/tagui ]; then sudo chown -R ubuntu:ubuntu /opt/tagui; fi && sudo cp $REMOTE_DIR/aws/systemd-ai-automation.service /etc/systemd/system/ai-automation-approval.service && sudo systemctl daemon-reload && sudo systemctl enable ai-automation-approval && sudo systemctl restart ai-automation-approval && sudo systemctl status ai-automation-approval --no-pager -n 10"

Write-Host "[5/5] Waiting for live /health & /status..." -ForegroundColor Cyan
$healthOk = $false
for ($i = 1; $i -le 10; $i++) {
    Start-Sleep -Seconds 3
    try {
        $h = Invoke-RestMethod -Uri "http://16.179.219.41:8080/health" -TimeoutSec 5
        $h | Format-List
        $healthOk = $true
        break
    } catch {
        Write-Host "  Waiting for port 8080 startup ($i/10)..." -ForegroundColor DarkGray
    }
}
if (-not $healthOk) {
    Write-Host "Service did not respond on :8080 after 30s. Recent EC2 logs:" -ForegroundColor Red
    ssh @SSH_OPTS -i "$KEY" $EC2_HOST "sudo journalctl -u ai-automation-approval -n 35 --no-pager"
    throw "Health check failed on http://16.179.219.41:8080/health"
}
Invoke-RestMethod -Uri "http://16.179.219.41:8080/status" | ConvertTo-Json -Depth 4

if ($TriggerRun) {
    Write-Host "[RUN] Triggering /daily-run..." -ForegroundColor Green
    Invoke-RestMethod -Method Post -Uri "http://16.179.219.41:8080/daily-run" | Format-List
}
