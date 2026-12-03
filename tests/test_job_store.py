# This module tests SQLite job storage, including job creation, state transitions, and recovery.
import pytest
from job_store import JobStore
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor

from usage_limiter import (UsageLimiter, UsageLimitExceeded,USAGE_LIMIT_MAX_ANALYSES,)


@pytest.fixture
def job_store(tmp_path):
    db_path = tmp_path / "test.db"
    return JobStore(str(db_path))


def create_test_job(store, client_ip="127.0.0.1"):
    return store.create_job(
        client_ip=client_ip,
        reference_path="/tmp/reference.mp4",
        distorted_path="/tmp/distorted.mp4",
    )


def test_create_and_get_job(job_store):
    job_id = create_test_job(job_store)

    job = job_store.get_job(job_id)

    assert job is not None
    assert job["job_id"] == job_id
    assert job["client_ip"] == "127.0.0.1"
    assert job["status"] == "queued"
    assert job["attempts"] == 0
    assert job["result_path"] is None
    assert job["error"] is None


def test_get_nonexistent_job_returns_none(job_store):
    assert job_store.get_job("nonexistent") is None


def test_claim_next_job(job_store):
    first_job = create_test_job(job_store)
    second_job = create_test_job(job_store)

    claimed = job_store.claim_next_job()

    assert claimed is not None
    assert claimed["job_id"] == first_job
    assert claimed["status"] == "processing"
    assert claimed["attempts"] == 1

    next_claimed = job_store.claim_next_job()

    assert next_claimed is not None
    assert next_claimed["job_id"] == second_job


def test_claim_next_job_returns_none_when_queue_is_empty(job_store):
    assert job_store.claim_next_job() is None


def test_complete_job(job_store):
    job_id = create_test_job(job_store)
    job_store.claim_next_job()

    job_store.complete_job(job_id, "/tmp/result.json")

    job = job_store.get_job(job_id)

    assert job["status"] == "completed"
    assert job["result_path"] == "/tmp/result.json"
    assert job["error"] is None
    assert job["completed_at"] is not None


def test_fail_job(job_store):
    job_id = create_test_job(job_store)
    job_store.claim_next_job()

    job_store.fail_job(job_id, "FFmpeg execution failed")

    job = job_store.get_job(job_id)

    assert job["status"] == "failed"
    assert job["error"] == "FFmpeg execution failed"
    assert job["completed_at"] is not None


def test_recover_interrupted_jobs(job_store):
    job_id = create_test_job(job_store)
    job_store.claim_next_job()

    recovered_count = job_store.recover_interrupted_jobs()

    job = job_store.get_job(job_id)

    assert recovered_count == 1
    assert job["status"] == "queued"
    assert job["started_at"] is None
    assert job["attempts"] == 1

    claimed_again = job_store.claim_next_job()

    assert claimed_again["job_id"] == job_id
    assert claimed_again["status"] == "processing"
    assert claimed_again["attempts"] == 2


@pytest.mark.parametrize("operation", ["complete", "fail"])
def test_terminal_transition_requires_processing_job(job_store, operation):
    job_id = create_test_job(job_store)

    with pytest.raises(ValueError):
        if operation == "complete":
            job_store.complete_job(job_id, "/tmp/result.json")
        else:
            job_store.fail_job(job_id, "test error")



def test_create_job_and_reserve_quota_atomically(tmp_path):
    """
    Creating a job also reserves exactly one daily quota slot.
    """
    db_path = tmp_path / "test.db"
    limiter = UsageLimiter(str(db_path))
    store = JobStore(str(db_path), usage_limiter=limiter)

    job_id = create_test_job(store)

    job = store.get_job(job_id)

    assert job is not None
    assert job["status"] == "queued"

    with store._connect() as connection:
        usage_count = connection.execute(
            "SELECT COUNT(*) FROM analysis_usage"
        ).fetchone()[0]

    assert usage_count == 1


def test_exhausted_quota_does_not_create_job(tmp_path):
    """
    An exhausted quota prevents job creation.
    """
    db_path = tmp_path / "test.db"
    limiter = UsageLimiter(str(db_path))
    store = JobStore(str(db_path), usage_limiter=limiter)

    client_ip = "192.0.2.10"

    for _ in range(USAGE_LIMIT_MAX_ANALYSES):
        limiter.register_analysis(client_ip)

    with pytest.raises(UsageLimitExceeded):
        store.create_job(
            client_ip=client_ip,
            reference_path="/tmp/reference.mp4",
            distorted_path="/tmp/distorted.mp4",
        )

    with store._connect() as connection:
        job_count = connection.execute(
            "SELECT COUNT(*) FROM analysis_jobs"
        ).fetchone()[0]

        usage_count = connection.execute(
            "SELECT COUNT(*) FROM analysis_usage WHERE client_ip = ?",
            (client_ip,),
        ).fetchone()[0]

    assert job_count == 0
    assert usage_count == USAGE_LIMIT_MAX_ANALYSES


def test_failed_job_insert_rolls_back_quota_reservation(tmp_path):
    """
    A failed job insert must roll back the quota reservation.
    """
    db_path = tmp_path / "test.db"
    limiter = UsageLimiter(str(db_path))
    store = JobStore(str(db_path), usage_limiter=limiter)

    with store._connect() as connection:
        connection.execute(
            """
            CREATE TRIGGER reject_job_insert
            BEFORE INSERT ON analysis_jobs
            BEGIN
                SELECT RAISE(ABORT, 'simulated insert failure');
            END
            """
        )

    with pytest.raises(sqlite3.IntegrityError):
        create_test_job(store)

    with store._connect() as connection:
        job_count = connection.execute(
            "SELECT COUNT(*) FROM analysis_jobs"
        ).fetchone()[0]

        usage_count = connection.execute(
            "SELECT COUNT(*) FROM analysis_usage"
        ).fetchone()[0]

    assert job_count == 0
    assert usage_count == 0


def test_concurrent_job_creation_cannot_exceed_daily_quota(tmp_path):
    """
    Concurrent job creation cannot exceed the per-IP daily quota.
    """
    db_path = tmp_path / "test.db"
    limiter = UsageLimiter(str(db_path))
    store = JobStore(str(db_path), usage_limiter=limiter)

    client_ip = "192.0.2.10"
    barrier = threading.Barrier(25)

    def attempt_job():
        barrier.wait()

        try:
            store.create_job(
                client_ip=client_ip,
                reference_path="/tmp/reference.mp4",
                distorted_path="/tmp/distorted.mp4",
            )
            return True
        except UsageLimitExceeded:
            return False

    with ThreadPoolExecutor(max_workers=25) as executor:
        results = list(executor.map(lambda _: attempt_job(), range(25)))

    assert sum(results) == USAGE_LIMIT_MAX_ANALYSES

    with store._connect() as connection:
        job_count = connection.execute(
            "SELECT COUNT(*) FROM analysis_jobs"
        ).fetchone()[0]

        usage_count = connection.execute(
            "SELECT COUNT(*) FROM analysis_usage WHERE client_ip = ?",
            (client_ip,),
        ).fetchone()[0]

    assert job_count == USAGE_LIMIT_MAX_ANALYSES
    assert usage_count == USAGE_LIMIT_MAX_ANALYSES


def test_job_store_rejects_different_usage_database(tmp_path):
    """
    JobStore and UsageLimiter must share the same SQLite database.
    """
    job_db = tmp_path / "jobs.db"
    usage_db = tmp_path / "usage.db"

    limiter = UsageLimiter(str(usage_db))

    with pytest.raises(ValueError):
        JobStore(str(job_db), usage_limiter=limiter)
