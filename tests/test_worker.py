# This module tests asynchronous job processing without executing FFmpeg.
import json
from job_store import JobStore
import worker


def create_test_job(store, tmp_path):
    job_dir = tmp_path / "jobs" / "test-job"
    job_dir.mkdir(parents=True)

    reference_path = job_dir / "reference.mp4"
    distorted_path = job_dir / "distorted.mp4"

    reference_path.touch()
    distorted_path.touch()

    job_id = store.create_job(
        client_ip="127.0.0.1",
        reference_path=str(reference_path),
        distorted_path=str(distorted_path),
        offset=1.5,
    )

    return job_id, job_dir


def test_process_job_successfully(tmp_path, monkeypatch):
    store = JobStore(str(tmp_path / "test.db"))
    job_id, job_dir = create_test_job(store, tmp_path)

    job = store.claim_next_job()

    expected_result = {
        "sherboa-engine": {"version": "1.5.0"},
        "vmaf": {"mean": 95.0},
        "psnr": {"mean": 40.0},
        "ssim": {"global (all)": 0.99},
    }

    def fake_video_compare(reference, distorted, offset):
        assert reference.endswith("reference.mp4")
        assert distorted.endswith("distorted.mp4")
        assert offset == 1.5
        return expected_result

    monkeypatch.setattr(worker, "video_compare", fake_video_compare)

    worker.process_job(job, store)

    updated_job = store.get_job(job_id)
    result_path = job_dir / "result.json"

    assert updated_job["status"] == "completed"
    assert updated_job["result_path"] == str(result_path)
    assert result_path.exists()

    with result_path.open(encoding="utf-8") as file:
        assert json.load(file) == expected_result


def test_process_job_marks_failure_when_analysis_fails(
    tmp_path,
    monkeypatch,
):
    store = JobStore(str(tmp_path / "test.db"))
    job_id, job_dir = create_test_job(store, tmp_path)

    job = store.claim_next_job()

    def fake_video_compare(*args, **kwargs):
        raise RuntimeError("FFmpeg execution failed")

    monkeypatch.setattr(worker, "video_compare", fake_video_compare)

    worker.process_job(job, store)

    updated_job = store.get_job(job_id)

    assert updated_job["status"] == "failed"
    assert updated_job["error"] == "FFmpeg execution failed"
    assert not (job_dir / "result.json").exists()


def test_process_job_removes_temporary_result_after_write_failure(
    tmp_path,
    monkeypatch,
):
    store = JobStore(str(tmp_path / "test.db"))
    job_id, job_dir = create_test_job(store, tmp_path)

    job = store.claim_next_job()

    monkeypatch.setattr(
        worker,
        "video_compare",
        lambda *args, **kwargs: {"vmaf": {"mean": 95.0}},
    )

    def fail_replace(source, destination):
        raise OSError("result persistence failed")

    monkeypatch.setattr(worker.os, "replace", fail_replace)

    worker.process_job(job, store)

    updated_job = store.get_job(job_id)

    assert updated_job["status"] == "failed"
    assert updated_job["error"] == "result persistence failed"
    assert not (job_dir / "result.json.tmp").exists()


def test_process_job_handles_completion_update_failure(
    tmp_path,
    monkeypatch,
):
    store = JobStore(str(tmp_path / "test.db"))
    job_id, job_dir = create_test_job(store, tmp_path)

    job = store.claim_next_job()

    monkeypatch.setattr(
        worker,
        "video_compare",
        lambda *args, **kwargs: {"vmaf": {"mean": 95.0}},
    )

    original_complete_job = store.complete_job

    def fail_complete_job(*args, **kwargs):
        raise RuntimeError("database completion update failed")

    monkeypatch.setattr(store, "complete_job", fail_complete_job)

    worker.process_job(job, store)

    updated_job = store.get_job(job_id)

    assert updated_job["status"] == "failed"
    assert updated_job["error"] == "database completion update failed"
    assert (job_dir / "result.json").exists()

    monkeypatch.setattr(store, "complete_job", original_complete_job)


def test_worker_recovers_interrupted_job_after_restart(
    tmp_path,
    monkeypatch,
):
    db_path = tmp_path / "test.db"

    # First worker instance: create and claim a job.
    first_store = JobStore(str(db_path))
    job_id, job_dir = create_test_job(first_store, tmp_path)

    interrupted_job = first_store.claim_next_job()

    assert interrupted_job["status"] == "processing"

    # Simulate a worker restart using the same persistent database.
    restarted_store = JobStore(str(db_path))

    recovered_count = restarted_store.recover_interrupted_jobs()

    assert recovered_count == 1

    recovered_job = restarted_store.get_job(job_id)

    assert recovered_job["status"] == "queued"
    assert recovered_job["started_at"] is None

    # The restarted worker claims and processes the recovered job.
    monkeypatch.setattr(
        worker,
        "video_compare",
        lambda *args, **kwargs: {"vmaf": {"mean": 95.0}},
    )

    job_to_process = restarted_store.claim_next_job()

    assert job_to_process["job_id"] == job_id
    assert job_to_process["status"] == "processing"
    assert job_to_process["attempts"] == 2

    worker.process_job(job_to_process, restarted_store)

    completed_job = restarted_store.get_job(job_id)

    assert completed_job["status"] == "completed"
    assert (job_dir / "result.json").exists()
