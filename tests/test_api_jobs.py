# Integration tests for asynchronous analysis job API endpoints.
# Covers job creation, input validation, quota enforcement, persistence, status retrieval, and client IP ownership.

from pathlib import Path
from subprocess import TimeoutExpired
import main
import pytest

def mock_video_inspection(monkeypatch):
    """
    Replace FFprobe inspection with deterministic results.
    """
    monkeypatch.setattr(main, "is_valid_video", lambda path: True)
    monkeypatch.setattr(
        main,
        "get_video_dimensions",
        lambda path: (1920, 1080),
    )
    monkeypatch.setattr(
        main,
        "get_video_duration",
        lambda path: 10.0,
    )
    monkeypatch.setattr(
        main,
        "get_overlap_interval",
        lambda reference, distorted, offset: (0.0, 10.0),
    )


def post_job(client, data=None):
    """
    Submit two fake video files to the job creation endpoint.
    """
    return client.post(
        "/jobs",
        files={
            "reference": ("reference.mp4", b"reference video content", "video/mp4"),
            "distorted": ("distorted.mp4", b"distorted video content", "video/mp4"),
        },
        data=data or {},
    )


def test_create_job_returns_202_and_persists_uploads(client, monkeypatch, tmp_path):
    mock_video_inspection(monkeypatch)

    response = post_job(
        client,
        data={"format": "json", "offset": "0.5"},
    )

    assert response.status_code == 202

    payload = response.json()
    job_id = payload["job_id"]

    assert payload["status"] == "queued"
    assert response.headers["location"] == f"/jobs/{job_id}"

    job = main.job_store.get_job(job_id)

    assert job is not None
    assert job["client_ip"] == "testclient"
    assert job["status"] == "queued"
    assert job["format"] == "json"
    assert job["offset"] == 0.5

    reference_path = Path(job["reference_path"])
    distorted_path = Path(job["distorted_path"])

    assert reference_path.read_bytes() == b"reference video content"
    assert distorted_path.read_bytes() == b"distorted video content"


def test_invalid_format_returns_400_without_creating_job(client, tmp_path):
    response = post_job(
        client,
        data={"format": "invalid"},
    )

    assert response.status_code == 400
    assert response.json()["detail"].startswith("invalid format")
    assert not main.JOBS_ROOT.exists()


def test_invalid_video_returns_400_and_cleans_job_directory(client, monkeypatch):
    monkeypatch.setattr(main, "is_valid_video", lambda path: False)

    response = post_job(client)

    assert response.status_code == 400
    assert response.json()["detail"] == "invalid video file"
    assert not list(main.JOBS_ROOT.iterdir())


def test_mismatched_dimensions_return_400_and_clean_files(client, monkeypatch):
    monkeypatch.setattr(main, "is_valid_video", lambda path: True)

    monkeypatch.setattr(
        main,
        "get_video_dimensions",
        lambda path: (
            (1920, 1080)
            if Path(path).name == "reference.mp4"
            else (1280, 720)
        ),
    )

    response = post_job(client)

    assert response.status_code == 400
    assert response.json()["detail"] == "video dimensions must match"
    assert not list(main.JOBS_ROOT.iterdir())


def test_video_inspection_timeout_returns_504_and_cleans_files(client, monkeypatch):
    monkeypatch.setattr(main, "is_valid_video", lambda path: True)
    monkeypatch.setattr(
        main,
        "get_video_dimensions",
        lambda path: (1920, 1080),
    )
    monkeypatch.setattr(
        main,
        "get_video_duration",
        lambda path: (_ for _ in ()).throw(
            TimeoutExpired(cmd="ffprobe", timeout=30)
        ),
    )

    response = post_job(client)

    assert response.status_code == 504
    assert response.json()["detail"] == "video inspection timed out"
    assert not list(main.JOBS_ROOT.iterdir())


def test_daily_quota_exceeded_returns_429_without_creating_job(client, monkeypatch):
    mock_video_inspection(monkeypatch)

    # Exhaust the daily quota for the TestClient IP
    for _ in range(main.USAGE_LIMIT_MAX_ANALYSES):
        main.usage_limiter.register_analysis("testclient")

    response = post_job(client)

    assert response.status_code == 429
    assert "Retry-After" in response.headers
    assert response.json()["detail"].startswith("analysis limit reached")
    assert not list(main.JOBS_ROOT.iterdir())


def test_get_job_returns_status_for_owning_client(client, monkeypatch):
    mock_video_inspection(monkeypatch)

    creation_response = post_job(client)
    job_id = creation_response.json()["job_id"]

    response = client.get(f"/jobs/{job_id}")

    assert response.status_code == 200

    payload = response.json()

    assert payload["job_id"] == job_id
    assert payload["status"] == "queued"
    assert payload["format"] == "json"
    assert payload["result_available"] is False
    assert payload["error"] is None
    assert payload["created_at"] is not None
    assert payload["updated_at"] is not None


def test_get_job_hides_jobs_owned_by_another_ip(client, monkeypatch):
    mock_video_inspection(monkeypatch)

    creation_response = post_job(client)
    job_id = creation_response.json()["job_id"]

    # Simulate a job belonging to a different client
    with main.job_store._connect() as connection:
        connection.execute(
            """
            UPDATE analysis_jobs
            SET client_ip = ?
            WHERE job_id = ?
            """,
            ("203.0.113.10", job_id),
        )

    response = client.get(f"/jobs/{job_id}")

    assert response.status_code == 404
    assert response.json()["detail"] == "job not found"


def test_get_job_rejects_invalid_uuid(client):
    response = client.get("/jobs/not-a-uuid")

    assert response.status_code == 404
    assert response.json()["detail"] == "job not found"


def test_completed_job_reports_result_available(client, monkeypatch):
    mock_video_inspection(monkeypatch)

    creation_response = post_job(client)
    job_id = creation_response.json()["job_id"]

    claimed_job = main.job_store.claim_next_job()

    assert claimed_job is not None
    assert claimed_job["job_id"] == job_id
    assert claimed_job["status"] == "processing"

    main.job_store.complete_job(
        job_id,
        "/tmp/result.json",
    )

    response = client.get(f"/jobs/{job_id}")

    assert response.status_code == 200
    assert response.json()["status"] == "completed"
    assert response.json()["result_available"] is True
    assert response.json()["completed_at"] is not None


def test_failed_job_hides_internal_error(client, monkeypatch):
    mock_video_inspection(monkeypatch)

    creation_response = post_job(client)
    job_id = creation_response.json()["job_id"]

    # Claim the queued job before marking it as failed
    claimed_job = main.job_store.claim_next_job()

    assert claimed_job is not None
    assert claimed_job["job_id"] == job_id
    assert claimed_job["status"] == "processing"

    main.job_store.fail_job(
        job_id,
        "internal FFmpeg failure with sensitive details",
    )

    response = client.get(f"/jobs/{job_id}")

    assert response.status_code == 200
    assert response.json()["status"] == "failed"
    assert response.json()["result_available"] is False
    assert response.json()["error"] == "analysis failed"
    assert "FFmpeg" not in response.text


def complete_test_job(client, monkeypatch, output_format="json"):
    import json
    import main

    # Mock video inspection, just like the existing API tests
    mock_video_inspection(monkeypatch)

    response = post_job(
        client,
        data={"format": output_format}
    )
    assert response.status_code == 202, response.text

    job_id = response.json()["job_id"]

    job = main.job_store.claim_next_job()
    assert job["job_id"] == job_id

    result = {
        "sherboa-engine": {"version": "1.5.0"},
        "vmaf": {
            "mean": 95.0,
            "min": 90.0,
            "max": 99.0,
            "per_frame": [95.0, 96.0]
        },
        "psnr": {
            "mean": 40.0,
            "min": 38.0,
            "max": 42.0,
            "per_frame": [40.0, 41.0]
        },
        "ssim": {
            "global (all)": 0.99,
            "y": 0.99,
            "u": 0.98,
            "v": 0.98,
            "per_frame": [0.99, 0.98]
        },
        "video": {
            "duration": 2.0,
            "width": 1920,
            "height": 1080,
            "fps": 30
        }
    }

    result_path = main.JOBS_ROOT / job_id / "result.json"
    result_path.parent.mkdir(parents=True, exist_ok=True)

    with result_path.open("w", encoding="utf-8") as file:
        json.dump(result, file)

    main.job_store.complete_job(job_id, str(result_path))

    return job_id, result


@pytest.mark.parametrize(
    "output_format,expected_media_type,expected_filename",
    [
        ("json", "application/json", None),
        ("csv", "text/csv", "results.csv"),
        ("xml", "application/xml", "results.xml"),
        ("png", "image/png", "vmaf-graph.png"),
        ("psnr_png", "image/png", "psnr-graph.png"),
        ("ssim_png", "image/png", "ssim-graph.png"),
    ]
)
def test_get_job_result_returns_requested_format(
    client,
    monkeypatch,
    output_format,
    expected_media_type,
    expected_filename
):
    import main

    job_id, result = complete_test_job(client, monkeypatch, output_format)

    monkeypatch.setattr(
        main,
        "generate_csv",
        lambda result: "frame,vmaf,psnr\n1,95,40"
    )
    monkeypatch.setattr(
        main,
        "generate_xml",
        lambda result: "<results/>"
    )
    monkeypatch.setattr(
        main,
        "generate_vmaf_graph",
        lambda result: b"vmaf-png"
    )
    monkeypatch.setattr(
        main,
        "generate_psnr_graph",
        lambda result: b"psnr-png"
    )
    monkeypatch.setattr(
        main,
        "generate_ssim_graph",
        lambda result: b"ssim-png"
    )

    response = client.get(f"/jobs/{job_id}/result")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith(expected_media_type)

    if expected_filename:
        assert expected_filename in response.headers["content-disposition"]
    else:
        assert response.json() == result


def test_get_job_result_rejects_foreign_ip(client, monkeypatch):
    import main

    job_id, _ = complete_test_job(client, monkeypatch)

    original_get_job = main.job_store.get_job

    def get_job_with_foreign_owner(job_id):
        job = original_get_job(job_id)
        job["client_ip"] = "203.0.113.10"
        return job

    monkeypatch.setattr(
        main.job_store,
        "get_job",
        get_job_with_foreign_owner
    )

    response = client.get(f"/jobs/{job_id}/result")

    assert response.status_code == 404


def test_get_job_result_rejects_incomplete_job(client, monkeypatch):
    mock_video_inspection(monkeypatch)

    response = post_job(client)
    assert response.status_code == 202, response.text

    job_id = response.json()["job_id"]

    result = client.get(f"/jobs/{job_id}/result")

    assert result.status_code == 409


def test_get_job_result_rejects_failed_job(client, monkeypatch):
    import main

    mock_video_inspection(monkeypatch)

    response = post_job(client)
    assert response.status_code == 202, response.text

    job_id = response.json()["job_id"]

    job = main.job_store.claim_next_job()
    assert job["job_id"] == job_id

    main.job_store.fail_job(job_id, "internal test error")

    result = client.get(f"/jobs/{job_id}/result")

    assert result.status_code == 409
    assert "internal test error" not in result.text


def test_get_job_result_handles_missing_file(client, monkeypatch):
    job_id, _ = complete_test_job(client, monkeypatch)

    import main
    (main.JOBS_ROOT / job_id / "result.json").unlink()

    response = client.get(f"/jobs/{job_id}/result")

    assert response.status_code == 500
