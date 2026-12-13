# =============================================================================
# paymetric · demo (PowerShell)
# -----------------------------------------------------------------------------
# 一条命令跑完：建虚拟环境 -> 依赖 -> 生成事件 -> 建仓 -> 指标 -> 血缘
#               -> Text-to-SQL 评测 -> 归因验证
#
# 用法（在仓库根目录）：
#   powershell -ExecutionPolicy Bypass -File scripts\demo.ps1
#   powershell -ExecutionPolicy Bypass -File scripts\demo.ps1 -Events 40000 -Days 21
#   powershell -ExecutionPolicy Bypass -File scripts\demo.ps1 -SkipInstall
# =============================================================================
[CmdletBinding()]
param(
    [int]$Events = 20000,
    [int]$Days = 14,
    [int]$Seed = 20261211,
    [switch]$SkipInstall,
    [switch]$TestOnly
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

# UTF-8 console: the CLI prints Chinese, and Windows defaults to a legacy code page
try { chcp 65001 | Out-Null } catch { }
try { [Console]::OutputEncoding = [Text.Encoding]::UTF8 } catch { }
$env:PYTHONIOENCODING = "utf-8"

$py = Join-Path $root ".venv\Scripts\python.exe"

if (-not (Test-Path $py)) {
    Write-Host "== creating venv (.venv, python 3.12) ==" -ForegroundColor Cyan
    uv venv --python 3.12 .venv
}

if (-not $SkipInstall) {
    Write-Host "== installing dependencies ==" -ForegroundColor Cyan
    uv pip install -i https://pypi.tuna.tsinghua.edu.cn/simple `
        "sqlglot>=25.0" "sqlalchemy>=2.0" "pydantic>=2.6" "pydantic-settings>=2.2" `
        "fastapi>=0.110" "uvicorn>=0.29" "pyyaml>=6.0" "httpx>=0.27" "pytest>=8.0" "numpy>=1.26"
    # editable install (falls back to a .pth shim where the build backend is locked down)
    uv pip install -i https://pypi.tuna.tsinghua.edu.cn/simple -e . --no-deps
}

Write-Host "== pytest ==" -ForegroundColor Cyan
& $py -m pytest -q
if ($LASTEXITCODE -ne 0) { throw "tests failed" }
if ($TestOnly) { return }

Write-Host "== demo ==" -ForegroundColor Cyan
& $py -m paymetric.cli demo --events $Events --days $Days --seed $Seed --out data/demo_report.json

Write-Host "== eval (two-path comparison) ==" -ForegroundColor Cyan
& $py -m paymetric.cli eval

Write-Host "== done. report: data/demo_report.json ==" -ForegroundColor Green
