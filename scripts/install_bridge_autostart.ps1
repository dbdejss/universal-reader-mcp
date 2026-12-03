<#
.SYNOPSIS
    设置浏览器桥接服务开机（登录）自动在后台启动。

.DESCRIPTION
    在当前用户的「启动」文件夹中创建快捷方式，登录 Windows 后用 pythonw 无窗口运行桥接服务，
    日志写入项目根目录的 bridge.log。无需管理员权限。

.EXAMPLE
    .\scripts\install_bridge_autostart.ps1            # 安装并立即启动
    .\scripts\install_bridge_autostart.ps1 -Uninstall # 取消开机自启并停止服务
#>
param(
    [switch]$Uninstall
)

$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $PSScriptRoot
$Pythonw = Join-Path $ProjectRoot ".venv\Scripts\pythonw.exe"
$LogFile = Join-Path $ProjectRoot "bridge.log"
$StartupDir = [Environment]::GetFolderPath("Startup")
$ShortcutPath = Join-Path $StartupDir "UniversalReaderBridge.lnk"

function Stop-Bridge {
    Get-CimInstance Win32_Process -Filter "Name='pythonw.exe' OR Name='python.exe'" |
        Where-Object { $_.CommandLine -match "universal_reader\.bridge\.server" } |
        ForEach-Object {
            Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
            Write-Host "已停止桥接服务进程 PID $($_.ProcessId)"
        }
}

if ($Uninstall) {
    if (Test-Path $ShortcutPath) {
        Remove-Item $ShortcutPath -Force
        Write-Host "已移除开机自启快捷方式。" -ForegroundColor Green
    }
    Stop-Bridge
    return
}

if (-not (Test-Path $Pythonw)) {
    throw "找不到 $Pythonw，请先在项目目录创建虚拟环境并安装依赖。"
}

$Arguments = "-m universal_reader.bridge.server --log-file `"$LogFile`""

$shell = New-Object -ComObject WScript.Shell
$shortcut = $shell.CreateShortcut($ShortcutPath)
$shortcut.TargetPath = $Pythonw
$shortcut.Arguments = $Arguments
$shortcut.WorkingDirectory = $ProjectRoot
$shortcut.Description = "Universal Reader 浏览器桥接服务"
$shortcut.WindowStyle = 7
$shortcut.Save()
Write-Host "已创建开机自启快捷方式：$ShortcutPath" -ForegroundColor Green

# 立即（重新）启动一次；用 WMI 创建独立进程，关闭当前终端也不会被带走
Stop-Bridge
$cmdLine = "`"$Pythonw`" $Arguments"
Invoke-CimMethod -ClassName Win32_Process -MethodName Create `
    -Arguments @{ CommandLine = $cmdLine; CurrentDirectory = $ProjectRoot } | Out-Null
Start-Sleep -Seconds 4

$running = Get-CimInstance Win32_Process -Filter "Name='pythonw.exe'" |
    Where-Object { $_.CommandLine -match "universal_reader\.bridge\.server" }
if ($running) {
    Write-Host "桥接服务已在后台运行（PID $($running.ProcessId -join ', ')），日志：$LogFile" -ForegroundColor Green
} else {
    Write-Host "桥接服务启动失败，请查看日志：$LogFile" -ForegroundColor Yellow
}
