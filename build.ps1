param(
    # 基础镜像国内加速前缀，例如 docker.m.daocloud.io/library/
    [string]$Mirror = "",
    # Debian apt 镜像站（默认 mirrors.aliyun.com）
    [string]$AptMirror = ""
)

$BuildArgs = @()
if ($Mirror) {
    Write-Host "使用基础镜像镜像源：$Mirror" -ForegroundColor Cyan
    $BuildArgs += @("--build-arg", "NODE_IMAGE=$($Mirror)node:22-alpine")
    $BuildArgs += @("--build-arg", "PYTHON_IMAGE=$($Mirror)python:3.11-slim")
}
if ($AptMirror) {
    Write-Host "使用 apt 镜像源：$AptMirror" -ForegroundColor Cyan
    $BuildArgs += @("--build-arg", "APT_MIRROR=$AptMirror")
}

docker build -f dockerfile -t milo-graph @BuildArgs .
