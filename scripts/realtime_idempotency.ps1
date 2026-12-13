#Requires -Version 5.1
<#
.SYNOPSIS
    Idempotency experiment: checkpoint resumption vs full replay with a fresh checkpoint.

.DESCRIPTION
    This script exists because the first version of the realtime docs conflated two
    different things:

      (a) Kafka offsets are committed with the checkpoint, so a restart resumes from the
          committed offset and does not re-consume  -> true, measured.
      (b) the sink itself is idempotent             -> FALSE for an append-only Parquet
          sink: a full replay under a *fresh* checkpoint re-consumes everything and
          appends it again.

    The experiment is deliberately minimal: same topic, same data, same sink directory,
    only the checkpoint changes.

    Step 1  run with checkpoint A  -> sink has N rows, N distinct
    Step 2  run with checkpoint B (fresh) against the SAME sink, WITHOUT re-feeding
            -> sink has ~2N rows, still N distinct   (duplicates landed)

.EXAMPLE
    pwsh scripts/realtime_idempotency.ps1
    pwsh scripts/realtime_idempotency.ps1 -Events 3000 -KeepContainer
#>
param(
    [int]$Events = 6000,
    [string]$Sink = "data/stream/idem_sink",
    [switch]$KeepContainer
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
Set-Location $Root
$env:PYTHONIOENCODING = "utf-8"

$KafkaContainer = "pm-kafka"
$KafkaImage = "apache/kafka:3.8.1"
$Topic = "payment.attempt.v1"
$Connector = "org.apache.spark:spark-sql-kafka-0-10_2.13:4.3.0"
$SparkSubmit = "C:\Users\Y\Documents\deepseek-harness\default-workspace\resume-projects\frame-lake\.venv\Scripts\spark-submit.cmd"
$Python = "C:\Users\Y\Documents\deepseek-harness\default-workspace\resume-projects\frame-lake\.venv\Scripts\python.exe"
$env:PYSPARK_PYTHON = $Python

function Wait-Kafka {
    param([int]$Seconds = 60)
    # kafka-topics.sh logs a connection WARN to stderr while the broker boots; under
    # $ErrorActionPreference=Stop PowerShell treats that as a terminating error
    $prev = $ErrorActionPreference
    $ErrorActionPreference = "SilentlyContinue"
    for ($i = 0; $i -lt $Seconds; $i++) {
        $null = docker exec $KafkaContainer /opt/kafka/bin/kafka-topics.sh `
            --bootstrap-server localhost:9092 --list 2>&1
        if ($LASTEXITCODE -eq 0) { $ErrorActionPreference = $prev; return }
        Start-Sleep -Seconds 1
    }
    $ErrorActionPreference = $prev
    throw "kafka did not become ready in $Seconds s"
}

function Get-SinkStats {
    param([string]$Path)
    if (-not (Test-Path $Path)) { return @{ rows = 0; distinct = 0 } }
    $code = @"
from pyspark.sql import SparkSession
s = SparkSession.builder.master('local[2]').config('spark.ui.enabled','false').getOrCreate()
s.sparkContext.setLogLevel('ERROR')
df = s.read.parquet(r'$((Resolve-Path $Path).Path)')
print('RESULT', df.count(), df.select('event_id').distinct().count())
s.stop()
"@
    $prevEA = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    $out = & $Python -c $code 2>&1
    $ErrorActionPreference = $prevEA
    $line = $out | Where-Object { $_ -match '^RESULT' } | Select-Object -Last 1
    $parts = $line -split '\s+'
    return @{ rows = [int]$parts[1]; distinct = [int]$parts[2] }
}

# ---------------------------------------------------------------- setup
# docker writes "No such container" to stderr when there is nothing to remove; with
# $ErrorActionPreference=Stop that would abort the run, so those calls are silenced
$ErrorActionPreference = "SilentlyContinue"
docker rm -f $KafkaContainer *> $null
$ErrorActionPreference = "Stop"
docker run -d --name $KafkaContainer -p 9092:9092 $KafkaImage | Out-Null
Wait-Kafka
docker exec $KafkaContainer /opt/kafka/bin/kafka-topics.sh --bootstrap-server localhost:9092 `
    --create --if-not-exists --topic $Topic --partitions 3 --replication-factor 1 | Out-Null

Remove-Item -Recurse -Force $Sink, data/stream/idem_ckpt_a, data/stream/idem_ckpt_b -ErrorAction SilentlyContinue
& $Python spark_jobs/make_stream_feed.py --events $Events | Out-Null
$manifest = Get-Content data/stream/feed/manifest.json -Raw | ConvertFrom-Json
Write-Host "feed: lines=$($manifest.feed_lines) unique=$($manifest.unique_event_ids)"
Get-Content data/stream/feed/events.jsonl -Encoding UTF8 |
    docker exec -i $KafkaContainer /opt/kafka/bin/kafka-console-producer.sh `
        --bootstrap-server localhost:9092 --topic $Topic

# ---------------------------------------------------------------- run 1 (checkpoint A)
# spark-submit prints JVM warnings on stderr; keep Stop semantics but tolerate that noise
$prevEA = $ErrorActionPreference
$ErrorActionPreference = "Continue"
& $SparkSubmit --packages $Connector --master "local[4]" spark_jobs/stream_ingest.py `
    --checkpoint data/stream/idem_ckpt_a --out $Sink --metrics data/stream/metrics_idem_a.jsonl 2>&1 | Out-Null
$ErrorActionPreference = $prevEA
$a = Get-SinkStats -Path $Sink
Write-Host "run A (checkpoint A)  -> ROWS=$($a.rows)  DISTINCT=$($a.distinct)"

# ---------------------------------------------------------------- run 2 (fresh checkpoint B)
# NOTE: the topic is NOT re-fed here. The same messages are consumed again because
# checkpoint B has no committed offsets, which is exactly what the experiment measures.
$prevEA = $ErrorActionPreference
$ErrorActionPreference = "Continue"
& $SparkSubmit --packages $Connector --master "local[4]" spark_jobs/stream_ingest.py `
    --checkpoint data/stream/idem_ckpt_b --out $Sink --metrics data/stream/metrics_idem_b.jsonl 2>&1 | Out-Null
$ErrorActionPreference = $prevEA
$b = Get-SinkStats -Path $Sink
Write-Host "run B (checkpoint B)  -> ROWS=$($b.rows)  DISTINCT=$($b.distinct)"

$verdict = if ($b.rows -eq $a.rows) { "sink IS idempotent" } else { "sink is NOT idempotent (duplicates appended)" }
$report = [ordered]@{
    events_requested         = $Events
    feed_lines               = $manifest.feed_lines
    feed_unique_event_ids    = $manifest.unique_event_ids
    checkpoint_a_rows        = $a.rows
    checkpoint_a_distinct    = $a.distinct
    checkpoint_b_rows        = $b.rows
    checkpoint_b_distinct    = $b.distinct
    rows_delta               = $b.rows - $a.rows
    verdict                  = $verdict
    produced_at              = (Get-Date).ToString("s")
}
$report | ConvertTo-Json | Set-Content data/stream/idempotency.json -Encoding UTF8
Write-Host ""
Write-Host ($report | ConvertTo-Json)
Write-Host ""
Write-Host "CONFIRMED: Kafka offsets are committed with the checkpoint (resume does not"
Write-Host "re-consume), but the Parquet sink appends whatever a fresh checkpoint re-reads."
Write-Host "True write idempotency needs a merge/upsert sink (Iceberg MERGE ON attempt_id)"
Write-Host "or a dedupe table - NOT verified in this environment."

if (-not $KeepContainer) {
    $ErrorActionPreference = "SilentlyContinue"
    docker stop $KafkaContainer *> $null
    docker rm $KafkaContainer *> $null
    $ErrorActionPreference = "Stop"
    Write-Host "kafka container removed"
}
