# This module manages asynchronous analysis jobs using persistent SQLite storage.

import os
import sqlite3
import time
from pathlib import Path
from uuid import uuid4
from usage_limiter import UsageLimiter


########################################################################################################################
# CONSTANTS
########################################################################################################################
USAGE_DB_PATH = os.getenv("SHERBOA_USAGE_DB_PATH", "/data/usage.db")
SQLITE_BUSY_TIMEOUT_SECONDS = 5

JOB_STATUSES = ("queued", "processing", "completed", "failed")


########################################################################################################################
# JOB STORE
########################################################################################################################
class JobStore:
    """
    Persist and manage asynchronous analysis jobs using SQLite.
    """

    def __init__(
        self,
        db_path: str = USAGE_DB_PATH,
        usage_limiter: UsageLimiter | None = None,
    ):
        self.db_path = str(db_path)
        self.usage_limiter = usage_limiter

        # Both components must use the same SQLite database for atomic transactions.
        if (
            self.usage_limiter is not None
            and Path(self.usage_limiter.db_path).resolve()
            != Path(self.db_path).resolve()
        ):
            raise ValueError("JobStore and UsageLimiter must use the same database")

        # Create the parent directory if it does not exist.
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)

        self._initialize_database()

    def _connect(self) -> sqlite3.Connection:
        """
        Open a database connection with a bounded lock wait.
        """
        connection = sqlite3.connect(
            self.db_path,
            timeout=SQLITE_BUSY_TIMEOUT_SECONDS,
        )
        connection.row_factory = sqlite3.Row
        return connection

    def _initialize_database(self) -> None:
        """
        Create the jobs table and its indexes if they do not exist.
        """
        with self._connect() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS analysis_jobs (
                    job_id TEXT PRIMARY KEY,
                    client_ip TEXT NOT NULL,
                    status TEXT NOT NULL
                        CHECK (status IN (
                            'queued',
                            'processing',
                            'completed',
                            'failed'
                        )),
                    reference_path TEXT NOT NULL,
                    distorted_path TEXT NOT NULL,
                    offset REAL NOT NULL DEFAULT 0,
                    format TEXT NOT NULL DEFAULT 'json',
                    result_path TEXT,
                    error TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    started_at REAL,
                    completed_at REAL,
                    attempts INTEGER NOT NULL DEFAULT 0
                )
                """
            )

            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_analysis_jobs_status_created
                ON analysis_jobs (status, created_at)
                """
            )

    def create_job(self, client_ip: str, reference_path: str, distorted_path: str, offset: float = 0.0, output_format: str = "json", job_id: str | None = None,) -> str:
        """
        Atomically reserve analysis quota and create a queued job.
        """
        job_id = job_id or str(uuid4())
        now = time.time()

        with self._connect() as connection:
            # Acquire the write reservation before checking quota or creating the job.
            connection.execute("BEGIN IMMEDIATE")

            try:
                # Reserve daily quota within this transaction when a limiter is provided.
                if self.usage_limiter is not None:
                    self.usage_limiter._reserve_analysis(
                        connection,
                        client_ip,
                    )

                connection.execute(
                    """
                    INSERT INTO analysis_jobs (
                        job_id,
                        client_ip,
                        status,
                        reference_path,
                        distorted_path,
                        offset,
                        format,
                        created_at,
                        updated_at
                    )
                    VALUES (?, ?, 'queued', ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        job_id,
                        client_ip,
                        reference_path,
                        distorted_path,
                        offset,
                        output_format,
                        now,
                        now,
                    ),
                )

                connection.commit()

            except Exception:
                connection.rollback()
                raise

        return job_id


    def get_job(self, job_id: str) -> dict | None:
        """
        Retrieve a job by UUID.
        """
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT *
                FROM analysis_jobs
                WHERE job_id = ?
                """,
                (job_id,),
            ).fetchone()

        return dict(row) if row else None

    def claim_next_job(self) -> dict | None:
        """
        Atomically claim the oldest queued job.
        """
        now = time.time()

        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")

            row = connection.execute(
                """
                SELECT job_id
                FROM analysis_jobs
                WHERE status = 'queued'
                ORDER BY created_at ASC
                LIMIT 1
                """
            ).fetchone()

            if row is None:
                connection.commit()
                return None

            job_id = row["job_id"]

            connection.execute(
                """
                UPDATE analysis_jobs
                SET status = 'processing',
                    started_at = ?,
                    updated_at = ?,
                    attempts = attempts + 1
                WHERE job_id = ?
                  AND status = 'queued'
                """,
                (now, now, job_id),
            )

            claimed_job = connection.execute(
                """
                SELECT *
                FROM analysis_jobs
                WHERE job_id = ?
                """,
                (job_id,),
            ).fetchone()

            connection.commit()

        return dict(claimed_job)

    def complete_job(self, job_id: str, result_path: str) -> None:
        """
        Mark a processing job as completed.
        """
        now = time.time()

        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE analysis_jobs
                SET status = 'completed',
                    result_path = ?,
                    error = NULL,
                    completed_at = ?,
                    updated_at = ?
                WHERE job_id = ?
                  AND status = 'processing'
                """,
                (result_path, now, now, job_id),
            )

            if cursor.rowcount != 1:
                raise ValueError(
                    f"job {job_id} does not exist or is not processing"
                )

    def fail_job(self, job_id: str, error: str) -> None:
        """
        Mark a processing job as failed.
        """
        now = time.time()

        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE analysis_jobs
                SET status = 'failed',
                    error = ?,
                    completed_at = ?,
                    updated_at = ?
                WHERE job_id = ?
                  AND status = 'processing'
                """,
                (error, now, now, job_id),
            )

            if cursor.rowcount != 1:
                raise ValueError(
                    f"job {job_id} does not exist or is not processing"
                )

    def recover_interrupted_jobs(self) -> int:
        """
        Requeue jobs left in processing after a worker interruption.

        Intended for startup recovery when only one worker instance is running.
        """
        now = time.time()

        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE analysis_jobs
                SET status = 'queued',
                    started_at = NULL,
                    updated_at = ?
                WHERE status = 'processing'
                """,
                (now,),
            )

        return cursor.rowcount
