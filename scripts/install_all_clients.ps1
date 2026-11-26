<#
.SYNOPSIS
    一键安装 universal-reader-mcp 虚拟环境，并自动接入 Antigravity / Cursor / Claude Code。
    执行前会自动备份原配置文件（.bak）。
#>
param(
    [switch]$SkipVenv,
    [switch]$SkipFfmpegCheck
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

# 1. 创建 .env（如果不存在）
if (-not (Test-Path $EnvFile)) {
    Copy-Item $EnvExample $EnvFile
    Write-Host "[OK] 已生成 .env 配置文件，请记得填入 GEMINI_API_KEY: $EnvFile" -ForegroundColor Yellow
}

# 2. 创建虚拟环境并安装依赖
if (-not $SkipVenv) {
    if (-not (Test-Path $VenvPython)) {
        Write-Host "[...] 正在创建独立 Python 虚拟环境 (.venv)..."
        python -m venv $VenvDir
    }
    Write-Host "[...] 正在安装项目依赖 (pip install -e .)..."
    & $VenvPython -m pip install --upgrade pip -q
    & $VenvPython -m pip install -e $ProjectRoot
}

# 3. 检查 ffmpeg
if (-not $SkipFfmpegCheck) {
    if (-not (Get-Command ffmpeg -ErrorAction SilentlyContinue)) {
        Write-Host "[WARN] 未检测到 ffmpeg（用于视频合并与关键帧抽帧），可运行: winget install Gyan.FFmpeg" -ForegroundColor Yellow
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

Write-Host "`n=== 全部完成！重启 Antigravity / Cursor / Claude Code 即可使用 ===" -ForegroundColor Green
