$ImageName = "milo-graph"
$ContainerName = "milo-graph-container"
$Port = 7888
$CurrentPath = (Get-Location).Path -replace '\\', '/'

# 删除已有容器
if (docker ps -a --format "{{.Names}}" | Select-String -Pattern $ContainerName) {
    Write-Host "移除已有容器 $ContainerName" -ForegroundColor Yellow
    docker rm -f $ContainerName | Out-Null
}

# 创建挂载目录（SQLite 数据库与配置）
New-Item -ItemType Directory -Force -Path "$CurrentPath/backend/data" | Out-Null

# 可选：存在 backend/.env 时注入环境变量（CORS_ORIGINS / DEFAULT_SYSTEM_PROMPT 等）
$EnvArgs = @()
if (Test-Path "$CurrentPath/backend/.env") {
    $EnvArgs = @("--env-file", "$CurrentPath/backend/.env")
}

# 可选：把项目根目录的 config.json 挂载为容器内 /app/config.json（登录账号密码）
# 注意必须以单文件方式挂载：若宿主机文件不存在，Docker 会创建成目录，程序将读不到配置。
$MountArgs = @("-v", "$CurrentPath/backend/data:/app/backend/data")
$ConfigPath = "$CurrentPath/config.json"
$AuthEnabled = $false
if (Test-Path -LiteralPath $ConfigPath -PathType Leaf) {
    $MountArgs += @("-v", "${ConfigPath}:/app/config.json:ro")
    $AuthEnabled = $true
} elseif (Test-Path -LiteralPath $ConfigPath -PathType Container) {
    Write-Host "警告：$ConfigPath 是目录而不是文件，已跳过挂载；请确认 config.json 存在。" -ForegroundColor Yellow
} else {
    Write-Host "提示：未找到 $ConfigPath，登录鉴权将不会启用。" -ForegroundColor Yellow
}

# 启动容器
Write-Host "启动容器 $ContainerName..." -ForegroundColor Cyan
docker run -d `
  --name $ContainerName `
  -p "$($Port):$Port" `
  @MountArgs `
  @EnvArgs `
  $ImageName

Write-Host "Folders:"
Write-Host "  $CurrentPath/backend/data  (SQLite 数据库 app.db)"
if ($AuthEnabled) {
    Write-Host "  $CurrentPath/config.json  -> /app/config.json  (登录鉴权已启用)"
} else {
    Write-Host "  $CurrentPath/config.json  (未找到，登录鉴权未启用)" -ForegroundColor Yellow
}
Write-Host "容器已启动，访问地址：http://localhost:$Port" -ForegroundColor Green
