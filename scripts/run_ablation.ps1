# =============================================================================
# paymetric · 三臂消融（A 纯 schema / B +校验自纠 / C 语义层 grounding）
# -----------------------------------------------------------------------------
# 前置：.venv 已就绪、.env 里有 PAYMETRIC_OPENAI_API_KEY；仓库里已有 data/paymetric.db
#      （没有就先跑一次 `python -m paymetric.cli build`）
#
# 用法：
#   powershell -ExecutionPolicy Bypass -File scripts\run_ablation.ps1 -Limit 5        # 冒烟
#   powershell -ExecutionPolicy Bypass -File scripts\run_ablation.ps1                 # 全量 58 题
#   powershell -ExecutionPolicy Bypass -File scripts\run_ablation.ps1 -Sample 20 -Tag rerun
#
# 输出：evals/results/ablation[-tag].json 与 .md（该目录已 gitignore，只提交汇总表）
# =============================================================================
[CmdletBinding()]
param(
    [int]$Limit = 0,
    [int]$Sample = 0,
    [string]$Arms = "A,B,C",
    [int]$Interval = 0.2,
    [string]$Tag = "",
    [string]$Anchor = "",
    [switch]$SkipCheck
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

try { chcp 65001 | Out-Null } catch { }
try { [Console]::OutputEncoding = [Text.Encoding]::UTF8 } catch { }
$env:PYTHONIOENCODING = "utf-8"
# the package is importable in editable installs; this keeps it working when the
# environment only allows a path-based import
$env:PYTHONPATH = (Join-Path $root "src")

$py = Join-Path $root ".venv\Scripts\python.exe"
if (-not (Test-Path $py)) { throw "venv not found: run scripts\demo.ps1 or create .venv first" }

if (-not (Test-Path (Join-Path $root "data\paymetric.db"))) {
    Write-Host "== warehouse missing, building it first ==" -ForegroundColor Cyan
    & $py -m paymetric.cli build
    if ($LASTEXITCODE -ne 0) { throw "build failed" }
}

if (-not $SkipCheck) {
    Write-Host "== checking LLM endpoint ==" -ForegroundColor Cyan
    & $py -c @"
import sys
from paymetric.config import get_settings
from paymetric.nl2sql.llm import build_client
c = build_client(get_settings(), min_interval_s=0)
print('available:', c.available, '| model:', c.model, '| base_url:', c.base_url)
sys.exit(0 if c.available else 1)
"@
    if ($LASTEXITCODE -ne 0) { throw "no API key configured (PAYMETRIC_OPENAI_API_KEY)" }
}

$suffix = if ($Tag) { "-$Tag" } else { "" }
$args = @("-m", "paymetric.cli", "ablation", "--arms", $Arms, "--interval", "$Interval",
          "--out", "evals/results/ablation$suffix.json",
          "--markdown", "evals/results/ablation$suffix.md")
if ($Limit -gt 0) { $args += @("--limit", "$Limit") }
if ($Sample -gt 0) { $args += @("--sample", "$Sample") }
if ($Anchor) { $args += @("--anchor", $Anchor) }

Write-Host "== running ablation ==" -ForegroundColor Cyan
& $py @args
if ($LASTEXITCODE -ne 0) { throw "ablation failed" }

Write-Host "== done: evals/results/ablation$suffix.md ==" -ForegroundColor Green
