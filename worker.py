# This module runs asynchronous video analysis jobs using SQLite as a persistent queue.

import json
import logging
import os
import time
from pathlib import Path

from job_store import JobStore
from quality_metrics import video_compare


########################################################################################################################
# CONFIGURATION
########################################################################################################################
POLL_INTERVAL_SECONDS = float(
    os.getenv("SHERBOA_WORKER_POLL_INTERVAL_SECONDS", "2")
)


########################################################################################################################
# LOGGING
########################################################################################################################
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)


########################################################################################################################
# JOB PROCESSING
########################################################################################################################
def process_job(job: dict, job_store: JobStore) -> None:
    """
    Execute a video analysis job and persist its JSON result.
    """
    job_id = job["job_id"]

    # Store the result alongside the uploaded video files.
    result_path = Path(job["reference_path"]).parent / "result.json"
    temporary_result_path = result_path.with_suffix(".json.tmp")

    logging.info("Starting job %s", job_id)

    try:
        result = video_compare(
            job["reference_path"],
            job["distorted_path"],
            offset=job["offset"],
        )

        # Write to a temporary file before replacing the final result.
        result_path.parent.mkdir(parents=True, exist_ok=True)

        with temporary_result_path.open("w", encoding="utf-8") as file:
            json.dump(result, file, ensure_ascii=False)

        os.replace(temporary_result_path, result_path)

        job_store.complete_job(job_id, str(result_path))

        logging.info("Job %s completed successfully", job_id)

    except Exception as error:
        logging.exception("Job %s failed", job_id)

        # Remove an incomplete temporary result, if present.
        temporary_result_path.unlink(missing_ok=True)

        try:
            job_store.fail_job(job_id, str(error))
        except Exception:
            logging.exception("Could not mark job %s as failed", job_id)


########################################################################################################################
# WORKER LOOP
########################################################################################################################
def run_worker() -> None:
    """
    Continuously poll SQLite and process queued jobs.
    """
    job_store = JobStore()

    recovered_count = job_store.recover_interrupted_jobs()

    logging.info(
        "Worker started. Recovered %s interrupted job(s).",
        recovered_count,
    )

    while True:
        try:
            job = job_store.claim_next_job()

            if job is None:
                time.sleep(POLL_INTERVAL_SECONDS)
                continue

            process_job(job, job_store)

        except KeyboardInterrupt:
            logging.info("Worker shutdown requested.")
            break

        except Exception:
            logging.exception("Unexpected worker error")
            time.sleep(POLL_INTERVAL_SECONDS)


if __name__ == "__main__":
    run_worker()
