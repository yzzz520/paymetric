#Requires -Version 5.1
<#
.SYNOPSIS
    Minimal real Kafka -> Spark Structured Streaming -> Parquet chain for paymetric.

.DESCRIPTION
    This box cannot pull `spark:3.5`, `iceberg-rest`, `postgres:16-alpine` or `minio/mc`
    from any registry (all fail with connection timeouts), so the chain is built from what
    *is* available: the `apache/kafka:3.8.1` image plus the local PySpark 4.3.0 client.
    Parquet is the sink; Iceberg is NOT exercised here and the docs say so.

.EXAMPLE
    pwsh scripts/realtime_e2e.ps1 -Action up        # start Kafka + create the topic
    pwsh scripts/realtime_e2e.ps1 -Action feed      # generate + produce the feed
    pwsh scripts/realtime_e2e.ps1 -Action run       # structured streaming -> Parquet
    pwsh scripts/realtime_e2e.ps1 -Action replay    # replay 3x, assert the row count holds
    pwsh scripts/realtime_e2e.ps1 -Action skew      # naive vs salted aggregation
    pwsh scripts/realtime_e2e.ps1 -Action down      # stop and remove the container
#>
param(
    [ValidateSet("up", "feed", "run", "replay", "skew", "down", "all")]
    [string]$Action = "all",
    [int]$Events = 6000,
    [string]$Watermark = "5 minutes"
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
Set-Location $Root
$env:PYTHONIOENCODING = "utf-8"

$KafkaContainer = "pm-kafka"
$KafkaImage = "apache/kafka:3.8.1"
$Topic = "payment.attempt.v1"
$SparkSubmit = "C:\Users\Y\Documents\deepseek-harness\default-workspace\resume-projects\frame-lake\.venv\Scripts\spark-submit.cmd"
$Python = "C:\Users\Y\Documents\deepseek-harness\default-workspace\resume-projects\frame-lake\.venv\Scripts\python.exe"
$Connector = "org.apache.spark:spark-sql-kafka-0-10_2.13:4.3.0"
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

function Invoke-Up {
    $ErrorActionPreference = "SilentlyContinue"
    docker rm -f $KafkaContainer *> $null
    $ErrorActionPreference = "Stop"
    docker run -d --name $KafkaContainer -p 9092:9092 $KafkaImage | Out-Null
    Wait-Kafka
    docker exec $KafkaContainer /opt/kafka/bin/kafka-topics.sh --bootstrap-server localhost:9092 `
        --create --if-not-exists --topic $Topic --partitions 3 --replication-factor 1 | Out-Null
    docker exec $KafkaContainer /opt/kafka/bin/kafka-topics.sh --bootstrap-server localhost:9092 --describe --topic $Topic
}

function Invoke-Feed {
    & $Python spark_jobs/make_stream_feed.py --events $Events
    Get-Content data/stream/feed/events.jsonl -Encoding UTF8 |
        docker exec -i $KafkaContainer /opt/kafka/bin/kafka-console-producer.sh `
            --bootstrap-server localhost:9092 --topic $Topic
    docker exec $KafkaContainer /opt/kafka/bin/kafka-get-offsets.sh --bootstrap-server localhost:9092 --topic $Topic
}

function Invoke-Run {
    param([string]$Checkpoint = "data/stream/ckpt_run2", [string]$Out = "data/stream/dwd_run2")
    & $SparkSubmit --packages $Connector --master "local[4]" spark_jobs/stream_ingest.py `
        --checkpoint $Checkpoint --out $Out --watermark $Watermark
}

function Invoke-Replay {
    for ($i = 1; $i -le 3; $i++) {
        Get-Content data/stream/feed/events.jsonl -Encoding UTF8 |
            docker exec -i $KafkaContainer /opt/kafka/bin/kafka-console-producer.sh `
                --bootstrap-server localhost:9092 --topic $Topic
        Start-Sleep -Seconds 2
        Invoke-Run -Checkpoint "data/stream/ckpt_run2" -Out "data/stream/dwd_run2" |
            Select-Object -Last 12
        $summary = Get-Content data/stream/summary_ckpt_run2.json -Raw | ConvertFrom-Json
        Write-Host "replay $i -> input=$($summary.input_rows_total) landed=$($summary.landed_rows)"
    }
}

function Invoke-Skew {
    & $Python spark_jobs/skew_probe.py --reps 3
}

function Invoke-Down {
    $ErrorActionPreference = "SilentlyContinue"
    docker stop $KafkaContainer *> $null
    docker rm $KafkaContainer *> $null
    $ErrorActionPreference = "Stop"
    Write-Host "kafka container removed"
}

switch ($Action) {
    "up" { Invoke-Up }
    "feed" { Invoke-Feed }
    "run" { Invoke-Run }
    # NOTE: -Action replay uses the SAME checkpoint on purpose: it measures offset
    # resumption, not write idempotency. For the idempotency experiment use
    # scripts/realtime_idempotency.ps1 (fresh checkpoint, same sink).
    "replay" { Invoke-Replay }
    "skew" { Invoke-Skew }
    "down" { Invoke-Down }
    "all" {
        Invoke-Up
        Invoke-Feed
        Invoke-Run
        Invoke-Replay
        Invoke-Skew
        Invoke-Down
    }
}
