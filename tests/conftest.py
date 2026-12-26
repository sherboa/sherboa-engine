# This module defines shared pytest fixtures for API tests, including an isolated FastAPI test client, a temporary usage database, and rate limiter state cleanup.

import os
import tempfile
import pytest
from fastapi.testclient import TestClient
import rate_limiter

os.environ["SHERBOA_USAGE_DB_PATH"] = os.path.join(
    tempfile.gettempdir(),
    "sherboa-usage-test.db",
)


@pytest.fixture
def client(tmp_path):
    """
    Provide an isolated API client, job store, usage database, and rate limiter state.
    """
    import main

    original_limiter = main.usage_limiter
    original_job_store = main.job_store
    original_jobs_root = main.JOBS_ROOT

    # Share one isolated database between the usage limiter and job store.
    db_path = tmp_path / "usage.db"
    main.usage_limiter = main.UsageLimiter(db_path)
    main.job_store = main.JobStore(
        db_path,
        usage_limiter=main.usage_limiter,
    )
    main.JOBS_ROOT = tmp_path / "jobs"

    with rate_limiter.rate_limit_lock:
        rate_limiter.request_timestamps.clear()
        rate_limiter.analysis_timestamps.clear()
        rate_limiter.last_rate_limit_cleanup = 0.0

    try:
        with TestClient(main.app) as test_client:
            yield test_client
    finally:
        main.usage_limiter = original_limiter
        main.job_store = original_job_store
        main.JOBS_ROOT = original_jobs_root

        with rate_limiter.rate_limit_lock:
            rate_limiter.request_timestamps.clear()
            rate_limiter.analysis_timestamps.clear()
            rate_limiter.last_rate_limit_cleanup = 0.0
