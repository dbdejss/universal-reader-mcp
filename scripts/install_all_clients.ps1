<#
.SYNOPSIS
    一键安装 universal-reader-mcp 虚拟环境，并自动接入 Antigravity / Cursor / Claude Code。
    执行前会自动备份原配置文件（.bak）。

.PARAMETER EnableBridge
    同时设置浏览器桥接服务开机自启并立即启动（读取抖音 / 小红书视频需要）。

.EXAMPLE
    .\scripts\install_all_clients.ps1
    .\scripts\install_all_clients.ps1 -EnableBridge
#>
param(
    [switch]$SkipVenv,
    [switch]$SkipFfmpegCheck,
    [switch]$EnableBridge
)

$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $PSScriptRoot
$VenvDir = Join-Path $ProjectRoot ".venv"
$VenvPython = Join-Path $VenvDir "Scripts\python.exe"
$SkillSource = Join-Path $ProjectRoot "skills\content-digest"
$EnvFile = Join-Path $ProjectRoot ".env"
$EnvExample = Join-Path $ProjectRoot ".env.example"

Write-Host "=== Universal Reader MCP 安装与三端接入脚本 ===" -ForegroundColor Cyan
Write-Host "项目目录: $ProjectRoot"

# 0. 检查 Python 版本（需要 3.10+）
if (-not $SkipVenv -and -not (Test-Path $VenvPython)) {
    $pyCmd = Get-Command python -ErrorAction SilentlyContinue
    if (-not $pyCmd) {
        throw "未找到 python，请先安装 Python 3.10 或更高版本（https://www.python.org/downloads/ ，安装时勾选 Add to PATH）。"
    }
    $pyVer = & python -c "import sys; print('%d.%d' % sys.version_info[:2])"
    if ([version]$pyVer -lt [version]"3.10") {
        throw "当前 Python 版本为 $pyVer，需要 3.10 或更高版本。"
    }
    Write-Host "[OK] 检测到 Python $pyVer" -ForegroundColor Green
}

# 1. 创建 .env（如果不存在），并自动生成浏览器桥接令牌
if (-not (Test-Path $EnvFile)) {
    Copy-Item $EnvExample $EnvFile
    Write-Host "[OK] 已生成 .env 配置文件: $EnvFile" -ForegroundColor Green
}
$envText = [IO.File]::ReadAllText($EnvFile)
if ($envText -match "(?m)^BRIDGE_TOKEN=\s*$") {
    $token = -join ((48..57) + (97..122) | Get-Random -Count 40 | ForEach-Object { [char]$_ })
    $envText = $envText -replace "(?m)^BRIDGE_TOKEN=\s*$", "BRIDGE_TOKEN=$token"
    [IO.File]::WriteAllText($EnvFile, $envText, (New-Object Text.UTF8Encoding $false))
    Write-Host "[OK] 已自动生成 BRIDGE_TOKEN（浏览器扩展设置页需要填入，见 .env）" -ForegroundColor Green
}
if ($envText -match "(?m)^GEMINI_API_KEY=\s*$") {
    Write-Host "[WARN] .env 中 GEMINI_API_KEY 为空：视频将使用降级模式。获取地址：https://aistudio.google.com/apikey" -ForegroundColor Yellow
}

# 2. 创建虚拟环境并安装依赖
if (-not $SkipVenv) {
    if (-not (Test-Path $VenvPython)) {
        Write-Host "[...] 正在创建独立 Python 虚拟环境 (.venv)..."
        python -m venv $VenvDir
    }
    Write-Host "[...] 正在安装项目依赖 (pip install -e .)，首次可能需要几分钟..."
    & $VenvPython -m pip install --upgrade pip -q
    & $VenvPython -m pip install -e $ProjectRoot -q
    if ($LASTEXITCODE -ne 0) { throw "依赖安装失败，请检查网络或 pip 输出。" }
    Write-Host "[OK] 依赖安装完成" -ForegroundColor Green
}

# 3. 检查 ffmpeg（项目已内置 imageio-ffmpeg，这里仅提示系统级 ffmpeg）
if (-not $SkipFfmpegCheck) {
    if (-not (Get-Command ffmpeg -ErrorAction SilentlyContinue)) {
        Write-Host "[INFO] 未检测到系统 ffmpeg，将使用内置版本；如需系统版可运行: winget install Gyan.FFmpeg" -ForegroundColor DarkGray
    } else {
        Write-Host "[OK] 已检测到 ffmpeg: $((Get-Command ffmpeg).Source)" -ForegroundColor Green
    }
}

# 4. 注入三端 MCP 配置（统一指向 .venv\Scripts\python.exe -m universal_reader.server）
$McpTargets = @(
    @{ Name = "Antigravity"; Path = "$env:USERPROFILE\.gemini\config\mcp_config.json" },
    @{ Name = "Cursor";      Path = "$env:USERPROFILE\.cursor\mcp.json" },
    @{ Name = "Claude Code"; Path = "$env:USERPROFILE\.claude.json" }
)

$RegisterPy = Join-Path $PSScriptRoot "register_mcp.py"
foreach ($t in $McpTargets) {
    Write-Host "[...] 正在写入 $($t.Name) MCP 配置: $($t.Path)"
    & $VenvPython $RegisterPy $t.Path $VenvPython
}

# 5. 创建三端 Skill 目录联接（Junction），改一份三端共享
$SkillTargets = @(
    @{ Name = "Antigravity"; Path = "$env:USERPROFILE\.agents\skills\content-digest" },
    @{ Name = "Cursor";      Path = "$env:USERPROFILE\.cursor\skills\content-digest" },
    @{ Name = "Claude Code"; Path = "$env:USERPROFILE\.claude\skills\content-digest" }
)

foreach ($s in $SkillTargets) {
    $parent = Split-Path -Parent $s.Path
    if (-not (Test-Path $parent)) {
        New-Item -ItemType Directory -Path $parent -Force | Out-Null
    }
    if (Test-Path $s.Path) {
        $item = Get-Item $s.Path -Force
        if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) {
            cmd /c rmdir "$($s.Path)" | Out-Null
        } else {
            Write-Host "[SKIP] $($s.Name) 已存在非联接目录，跳过覆盖: $($s.Path)" -ForegroundColor Yellow
            continue
        }
    }
    cmd /c mklink /J "$($s.Path)" "$SkillSource" | Out-Null
    Write-Host "[OK] 已挂载 $($s.Name) Skill -> $($s.Path)" -ForegroundColor Green
}

# 6. 可选：浏览器桥接服务开机自启
if ($EnableBridge) {
    & (Join-Path $PSScriptRoot "install_bridge_autostart.ps1")
}

Write-Host "`n=== 全部完成！重启 Antigravity / Cursor / Claude Code 即可使用 ===" -ForegroundColor Green
Write-Host ""
Write-Host "下一步：" -ForegroundColor Cyan
Write-Host "  1. 在 .env 中填入 GEMINI_API_KEY（开启看画面 + 听口播的增强模式）"
if (-not $EnableBridge) {
    Write-Host "  2. 如需读取抖音 / 小红书视频：运行 .\scripts\install_bridge_autostart.ps1 启动浏览器桥接"
} else {
    Write-Host "  2. 浏览器桥接服务已设置开机自启"
}
Write-Host "  3. Chrome 打开 chrome://extensions，开启开发者模式，加载 browser-extension 目录，"
Write-Host "     在扩展设置页填入 http://127.0.0.1:8765 和 .env 中的 BRIDGE_TOKEN"
