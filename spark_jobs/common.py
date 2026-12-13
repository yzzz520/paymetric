"""Shared Spark plumbing for the Kafka -> Iceberg ingestion path.

Design notes that matter for correctness:

* **Exactly-once is a property of the sink, not of the source.** Kafka gives
  at-least-once; the idempotent ``MERGE INTO ... ON attempt_id`` makes a replayed
  micro-batch converge to the same table. The checkpoint only bounds re-reads —
  and, as measured on the Parquet sink, *without* a merge a fresh checkpoint
  duplicates every row (2,999 -> 5,998). See docs/realtime-e2e.md §4 and §9.
* **The business key is ``attempt_id``, not ``event_id``.** The gateway redelivers
  an attempt with a new event id; if ``event_id`` were the key, every redelivery
  would become a duplicate business row and the success rate would be wrong.
* **``ingest_time`` breaks ties.** When two copies of the same attempt disagree,
  the later arrival wins — that is the retry-with-fixed-status case.
* **Watermark is small on purpose.** Payment authorisations are bursty but the
  allowed lateness is minutes, not hours; late rows beyond the watermark still
  land (as separate rows) so the DWD layer, not the stream, decides their fate.

Two catalogs are supported, chosen by ``PAYMETRIC_ICEBERG_CATALOG``:

``rest`` (default)
    Iceberg REST catalog + MinIO/S3A. This is the ``docker compose --profile full``
    topology: catalog service ``iceberg-rest:8181``, warehouse ``s3a://warehouse/``.
``hadoop``
    Iceberg **Hadoop catalog** on a local filesystem: catalog ``local``, warehouse
    ``/data/warehouse``. No REST service, no object store, no bucket bootstrap —
    which is what makes the chain runnable where only ``apache/spark`` and the
    Iceberg runtime jar are available. Table names become ``local.db.*``.
"""

from __future__ import annotations

import os
from typing import Optional

from pyspark.sql import DataFrame, SparkSession
from pyspark.sql import functions as F
from pyspark.sql.window import Window
from pyspark.sql.types import (
    DoubleType,
    IntegerType,
    StringType,
    StructField,
    StructType,
)

#: Wire format of ``payment.attempt.v1``. Types are explicit so a malformed
#: payload becomes NULL + a rejected row instead of a silently coerced value.
PAYMENT_SCHEMA = StructType(
    [
        # nullable on purpose: a missing id must become a *flagged* dirty row, and a
        # non-nullable field makes the row construction itself throw a NullPointerException
        StructField("event_id", StringType(), True),
        StructField("attempt_id", StringType(), True),
        StructField("merchant_id", StringType(), True),
        StructField("country", StringType(), True),
        StructField("currency", StringType(), True),
        StructField("channel", StringType(), True),
        StructField("card_scheme", StringType(), True),
        StructField("amount", DoubleType(), True),
        StructField("fx_rate", DoubleType(), True),
        StructField("status", StringType(), True),
        StructField("fail_reason", StringType(), True),
        StructField("latency_ms", IntegerType(), True),
        StructField("event_time", StringType(), True),
        StructField("ingest_time", StringType(), True),
    ]
)

VALID_CURRENCIES = ("USD", "EUR", "JPY", "SGD", "BRL", "INR", "IDR", "MXN")
VALID_STATUSES = ("SUCCESS", "FAILED", "PENDING")


def env(name: str, default: str) -> str:
    value = os.environ.get(name)
    return value if value not in (None, "") else default


def catalog_kind() -> str:
    """``rest`` (compose, MinIO) or ``hadoop`` (local filesystem)."""
    kind = env("PAYMETRIC_ICEBERG_CATALOG", "rest").strip().lower()
    if kind not in ("rest", "hadoop"):
        raise ValueError(f"PAYMETRIC_ICEBERG_CATALOG must be rest|hadoop, got {kind!r}")
    return kind


def catalog_name() -> str:
    default = "local" if catalog_kind() == "hadoop" else "paymetric"
    return env("ICEBERG_CATALOG_NAME", default)


def default_table() -> str:
    return env("ICEBERG_ODS_TABLE", f"{catalog_name()}.db.payment_event")


def default_audit_table() -> str:
    return env("ICEBERG_AUDIT_TABLE", f"{catalog_name()}.ops.stream_batch_log")


def build_session(app_name: str = "paymetric-ingest") -> SparkSession:
    """Session wired for the Iceberg catalog selected by ``PAYMETRIC_ICEBERG_CATALOG``."""
    kind = catalog_kind()
    name = catalog_name()
    builder = (
        SparkSession.builder.appName(app_name)
        .config(
            "spark.sql.extensions",
            "org.apache.iceberg.spark.extensions.IcebergSparkSessionExtensions",
        )
        .config(f"spark.sql.catalog.{name}", "org.apache.iceberg.spark.SparkCatalog")
        .config(f"spark.sql.catalog.{name}.type", kind)
        .config("spark.sql.defaultCatalog", name)
        .config("spark.sql.session.timeZone", "UTC")
        .config("spark.sql.shuffle.partitions", env("SPARK_SHUFFLE_PARTITIONS", "8"))
        .config("spark.serializer", "org.apache.spark.serializer.KryoSerializer")
    )

    if kind == "hadoop":
        builder = builder.config(
            f"spark.sql.catalog.{name}.warehouse",
            env("ICEBERG_WAREHOUSE", "/data/warehouse"),
        )
        return builder.getOrCreate()

    catalog_uri = env("ICEBERG_CATALOG_URI", "http://iceberg-rest:8181")
    warehouse = env("ICEBERG_WAREHOUSE", f"s3a://{env('MINIO_BUCKET', 'warehouse')}/")
    endpoint = env("S3_ENDPOINT", "http://minio:9000")
    access_key = env("AWS_ACCESS_KEY_ID", "paymetric")
    secret_key = env("AWS_SECRET_ACCESS_KEY", "paymetric123")
    builder = (
        builder.config(f"spark.sql.catalog.{name}.uri", catalog_uri)
        .config(f"spark.sql.catalog.{name}.warehouse", warehouse)
        .config(f"spark.sql.catalog.{name}.io-impl", "org.apache.iceberg.aws.s3.S3FileIO")
        .config(f"spark.sql.catalog.{name}.s3.endpoint", endpoint)
        .config(f"spark.sql.catalog.{name}.s3.path-style-access", "true")
        .config("spark.hadoop.fs.s3a.endpoint", endpoint)
        .config("spark.hadoop.fs.s3a.access.key", access_key)
        .config("spark.hadoop.fs.s3a.secret.key", secret_key)
        .config("spark.hadoop.fs.s3a.path.style.access", "true")
        .config("spark.hadoop.fs.s3a.impl", "org.apache.hadoop.fs.s3a.S3AFileSystem")
        .config(
            "spark.hadoop.fs.s3a.aws.credentials.provider",
            "org.apache.hadoop.fs.s3a.SimpleAWSCredentialsProvider",
        )
    )
    return builder.getOrCreate()


def read_payment_stream(
    spark: SparkSession,
    bootstrap: Optional[str] = None,
    topic: Optional[str] = None,
    starting_offsets: str = "latest",
) -> DataFrame:
    """Subscribe to the payment topic. Value is treated as UTF-8 JSON."""
    bootstrap = bootstrap or env("KAFKA_BOOTSTRAP_SERVERS", "kafka:9092")
    topic = topic or env("KAFKA_TOPIC_PAYMENT", "payment.attempt.v1")
    return (
        spark.readStream.format("kafka")
        .option("kafka.bootstrap.servers", bootstrap)
        .option("subscribe", topic)
        .option("startingOffsets", starting_offsets)
        .option("failOnDataLoss", "false")
        .option("maxOffsetsPerTrigger", env("KAFKA_MAX_OFFSETS_PER_TRIGGER", "20000"))
        .load()
    )


def parse_payment(raw: DataFrame) -> DataFrame:
    """Kafka envelope (or a bare text/JSON frame) -> typed columns + flags.

    Invalid rows are kept and flagged (``is_dirty``/``dirty_reason``) rather than
    dropped here: the ODS layer is the audit trail, and the DWD layer applies the
    business rules. Dropping in the stream would make an incident unreviewable.

    The broker columns are optional so the backfill job can reuse this parser on a
    plain JSONL frame — one definition of "what a valid payment row is" for both
    the streaming and the batch path.
    """
    has = set(raw.columns)
    broker_ts = F.col("timestamp").cast("timestamp") if "timestamp" in has else F.lit(None).cast("timestamp")
    partition = F.col("partition").cast("int") if "partition" in has else F.lit(None).cast("int")
    offset = F.col("offset").cast("long") if "offset" in has else F.lit(None).cast("long")

    decoded = raw.select(
        F.from_json(F.col("value").cast("string"), PAYMENT_SCHEMA).alias("p"),
        broker_ts.alias("broker_ts"),
        partition.alias("kafka_partition"),
        offset.alias("kafka_offset"),
    ).select("p.*", "broker_ts", "kafka_partition", "kafka_offset")

    currency_ok = F.col("currency").isin(list(VALID_CURRENCIES))
    status_ok = F.col("status").isin(list(VALID_STATUSES))
    amount_ok = (F.col("amount").isNotNull()) & (F.col("amount") > 0)
    country_ok = F.col("country").isNotNull() & (F.trim(F.col("country")) != "")
    fx_ok = (F.col("fx_rate").isNotNull()) & (F.col("fx_rate") > 0)

    reason = (
        F.when(F.col("event_id").isNull(), F.lit("missing_event_id"))
        .when(F.col("attempt_id").isNull(), F.lit("missing_attempt_id"))
        .when(~amount_ok, F.lit("negative_or_null_amount"))
        .when(~country_ok, F.lit("missing_country"))
        .when(~currency_ok, F.lit("invalid_currency"))
        .when(~fx_ok, F.lit("invalid_fx_rate"))
        .when(~status_ok, F.lit("unknown_status"))
    )

    return (
        decoded.withColumn("dirty_reason", reason)
        .withColumn("is_dirty", F.when(F.col("dirty_reason").isNull(), F.lit(0)).otherwise(F.lit(1)))
        .withColumn("event_time_ts", F.to_timestamp("event_time", "yyyy-MM-dd HH:mm:ss"))
        .withColumn("ingest_time_ts", F.to_timestamp("ingest_time", "yyyy-MM-dd HH:mm:ss"))
        .withColumn("event_date", F.to_date("event_time_ts"))
    )


def ensure_namespaces(spark: SparkSession) -> None:
    """Create the two namespaces the sink needs (hadoop catalog has no auto-create)."""
    for ns in ("db", "ops"):
        try:
            spark.sql(f"CREATE NAMESPACE IF NOT EXISTS {catalog_name()}.{ns}")
        except Exception:  # noqa: BLE001 - REST catalogs may pre-create them
            pass


def ensure_payment_table(spark: SparkSession, table: Optional[str] = None) -> None:
    """Create the Iceberg sink with day partitioning and a sort-friendly layout."""
    table = table or default_table()
    ensure_namespaces(spark)
    spark.sql(
        f"""
        CREATE TABLE IF NOT EXISTS {table} (
            event_id      STRING NOT NULL,
            attempt_id    STRING NOT NULL,
            merchant_id   STRING,
            country       STRING,
            currency      STRING,
            channel       STRING,
            card_scheme   STRING,
            amount        DOUBLE,
            fx_rate       DOUBLE,
            status        STRING,
            fail_reason   STRING,
            latency_ms    INT,
            event_time    STRING,
            ingest_time   STRING,
            is_dirty      INT,
            dirty_reason  STRING,
            event_time_ts TIMESTAMP,
            ingest_time_ts TIMESTAMP,
            kafka_partition INT,
            kafka_offset  BIGINT,
            ingested_at   TIMESTAMP
        )
        USING iceberg
        PARTITIONED BY (days(event_time_ts))
        TBLPROPERTIES (
            'write.target-file-size-bytes' = '134217728',
            'write.distribution-mode' = 'hash',
            'format-version' = '2'
        )
        """
    )


def merge_upsert(
    spark: SparkSession,
    batch_df: DataFrame,
    table: Optional[str] = None,
    key: str = "attempt_id",
) -> int:
    """Idempotent MERGE for one micro-batch. Returns the row count staged.

    Inside one batch the same attempt can appear twice (two events, or a retry
    with a corrected status); ``row_number()`` collapses it before the MERGE so
    the statement never tries to match one target row twice.

    This is the operation that makes a full replay converge: on the second run
    every key already exists, so ``WHEN MATCHED`` updates in place instead of
    appending. The Parquet sink has no such path — that is why it doubles.
    """
    table = table or default_table()
    if batch_df.rdd.isEmpty():
        return 0

    staged = (
        batch_df.withColumn("ingested_at", F.current_timestamp())
        .withColumn(
            "_rn",
            F.row_number().over(
                Window.partitionBy(key).orderBy(
                    F.col("ingest_time_ts").desc_nulls_last(), F.col("event_id").desc()
                )
            ),
        )
        .filter(F.col("_rn") == 1)
        .drop("_rn")
    )

    # A session temp view cannot be used as the MERGE source when the target lives in a
    # non-default Iceberg catalog: the analyzer resolves the USING clause against the
    # target catalog and fails with TABLE_OR_VIEW_NOT_FOUND (measured, twice — switching
    # spark.sql.defaultCatalog does not help). The portable fix is a staging table that
    # lives in the *same* catalog as the target, overwritten on every batch.
    stage = env("ICEBERG_STAGE_TABLE", f"{catalog_name()}.db.payment_stage")
    staged.writeTo(stage).createOrReplace()
    spark.sql(
        f"""
        MERGE INTO {table} AS t
        USING {stage} AS s
        ON t.{key} = s.{key}
        WHEN MATCHED AND s.ingest_time_ts > t.ingest_time_ts THEN UPDATE SET *
        WHEN NOT MATCHED THEN INSERT *
        """
    )
    return staged.count()
