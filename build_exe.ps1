#requires -Version 5.1
<#
.SYNOPSIS
    一键打包 WeChatMDExporter.exe（单文件 Windows 可执行程序）
.DESCRIPTION
    自动创建干净的隔离构建虚拟环境（.venv-build），安装精简运行依赖与 PyInstaller，
    并生成 dist\WeChatMDExporter.exe。
#>
param(
    [string]$PythonExe = ""
)

$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $ProjectRoot

if (-not $PythonExe) {
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if ($cmd) {
        $PythonExe = $cmd.Source
    } elseif (Test-Path "$env:USERPROFILE\miniconda3\python.exe") {
        $PythonExe = "$env:USERPROFILE\miniconda3\python.exe"
    } else {
        throw "未找到 Python，请通过 -PythonExe 参数指定 64 位 Python 3.10+ 路径。"
    }
}

Write-Host "[1/4] 使用 Python: $PythonExe"
& $PythonExe --version

$VenvDir = Join-Path $ProjectRoot ".venv-build"
$VenvPy = Join-Path $VenvDir "Scripts\python.exe"

if (-not (Test-Path $VenvPy)) {
    Write-Host "[2/4] 创建隔离构建环境 .venv-build ..."
    & $PythonExe -m venv $VenvDir
    if ($LASTEXITCODE -ne 0) { throw "创建 venv 失败" }
}

Write-Host "[3/4] 安装精简依赖与 PyInstaller ..."
& $VenvPy -m pip install --upgrade pip --quiet
& $VenvPy -m pip install -r requirements.txt pyinstaller --quiet
if ($LASTEXITCODE -ne 0) { throw "安装依赖失败" }

Write-Host "[4/4] 打包 dist\WeChatMDExporter.exe ..."
# 若基座 Python 来自 Conda，将 Library\bin 加入 PATH 以便 PyInstaller 自动打包 sqlite3/ffi/expat/tk 等 DLL
$BasePrefix = (& $PythonExe -c "import sys; print(sys.base_prefix)").Trim()
$CondaLibBin = Join-Path $BasePrefix "Library\bin"
if (Test-Path $CondaLibBin) {
    $env:PATH = "$CondaLibBin;$env:PATH"
    Write-Host "      已附加 Conda DLL 目录: $CondaLibBin"
}

& $VenvPy -m PyInstaller `
    --noconfirm `
    --clean `
    --onefile `
    --console `
    --name "WeChatMDExporter" `
    --paths "src" `
    --add-data "src\wechat_md_exporter\web\index.html;wechat_md_exporter\web" `
    --collect-all "pysilk" `
    --hidden-import "tkinter" `
    --hidden-import "tkinter.filedialog" `
    --exclude-module "numpy" `
    --exclude-module "pandas" `
    --exclude-module "matplotlib" `
    --exclude-module "scipy" `
    --exclude-module "pytest" `
    run.py

if ($LASTEXITCODE -ne 0) { throw "PyInstaller 打包失败" }

$ExePath = Join-Path $ProjectRoot "dist\WeChatMDExporter.exe"
$Info = Get-Item $ExePath
Write-Host ""
Write-Host ("打包成功: {0} ({1:N2} MB)" -f $Info.FullName, ($Info.Length / 1MB))
