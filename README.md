# Sherboa Engine

Backend API for **Sherboa**, a web-based tool for comparing video quality using objective quality metrics.

## Overview

Sherboa Engine provides the backend processing capabilities for Sherboa.

Sherboa Engine receives reference and distorted video files, validates their compatibility, and performs objective video quality analysis.

The engine supports both synchronous and asynchronous analysis workflows. The asynchronous workflow allows video quality analysis to run in the background through a dedicated worker, while clients track job status and retrieve results through a REST API.

The engine is built with FastAPI and uses FFmpeg and Netflix VMAF to calculate video quality metrics.

## Features

- Validate uploaded video files
- Generate video thumbnails for manual synchronization
- Apply user-defined synchronization offsets before analysis
- Calculate VMAF, PSNR, and SSIM metrics
- Provide per-frame quality measurements
- Export analysis results in JSON, CSV, and XML formats
- Generate metric visualization charts in PNG format
- Enforce request rate limits and daily usage quotas
- Docker-based deployment with independent API and worker services
- Asynchronous video quality analysis
- Background processing through a dedicated worker
- Persistent job tracking and result retrieval

## Tech Stack

- **Python 3.12** — backend application logic
- **FastAPI** — REST API framework
- **Uvicorn** — ASGI application server
- **FFmpeg 8.0** — video processing and quality metric calculations
- **Netflix libvmaf 3.2.1** — objective video quality assessment
- **Matplotlib** — metric chart generation
- **SQLite** — persistent job tracking and usage quota management
- **Docker** — application containerization

## Project Structure

```text
sherboa-engine/
├── .github/
│   └── workflows/
│       └── sherboa-ci-cd.yml     # CI/CD automation
├── infra/
│   └── caddy/
│       └── Caddyfile             # Reverse proxy configuration
├── tests/
│   ├── conftest.py               # Shared test configuration and fixtures
│   ├── test_api_jobs.py          # Asynchronous API endpoint tests
│   ├── test_job_store.py         # Persistent job management tests
│   ├── test_offset_contract.py    # Synchronization offset contract tests
│   ├── test_overlap_interval.py   # Video overlap interval tests
│   ├── test_quality_metrics_offset.py
│   │                             # Quality metric synchronization tests
│   ├── test_thumbnail_endpoint.py # Thumbnail API endpoint tests
│   ├── test_thumbnails.py         # Thumbnail generation tests
│   ├── test_usage_integration.py  # Usage quota integration tests
│   ├── test_usage_limiter.py      # Persistent usage quota tests
│   └── test_worker.py            # Background worker tests
├── exports.py                    # Analysis result exports
├── ffprobe.py                    # Video metadata and validation
├── graphs.py                     # Metric chart generation
├── job_store.py                  # Persistent analysis job management
├── main.py                       # API endpoints and application entry point
├── quality_metrics.py            # VMAF, PSNR, and SSIM calculations
├── rate_limiter.py               # Request rate limiting
├── thumbnails.py                 # Thumbnail generation and management
├── usage_limiter.py              # Persistent daily usage quotas
├── worker.py                     # Asynchronous analysis worker entry point
├── vmaf.json                     # VMAF configuration
├── .dockerignore                 # Docker build exclusions
├── .gitignore                    # Git exclusions
├── Dockerfile                    # Container image definition
├── requirements.txt              # Python dependencies
├── README.md
└── LICENSE
```

## API Endpoints

| Method | Endpoint | Description |
|---|---|---|
| GET | `/` | API health check |
| POST | `/prepare` | Validate videos and generate synchronization thumbnails |
| GET | `/thumbnails/{analysis_id}/{video_type}/{filename}` | Retrieve generated thumbnails |
| POST | `/vmaf` | Run synchronous video quality analysis |
| POST | `/jobs` | Submit an asynchronous video quality analysis job |
| GET | `/jobs/{job_id}` | Retrieve the status of an analysis job |
| GET | `/jobs/{job_id}/result` | Retrieve the results of a completed analysis job |

Sherboa Engine exposes two analysis workflows:

- **Synchronous:** the `/vmaf` endpoint performs video quality analysis within the request lifecycle.
- **Asynchronous:** the `/jobs` endpoint submits an analysis job for background processing. Clients can monitor its status and retrieve the results once processing is complete.

The synchronous `/vmaf` endpoint supports the following output formats:

- `json` — Complete analysis results (default)
- `csv` — Per-frame metric data
- `xml` — Analysis results in XML
- `png` — VMAF graph
- `psnr_png` — PSNR graph
- `ssim_png` — SSIM graph

## Asynchronous Analysis Workflow

Sherboa Engine supports asynchronous video quality analysis through a persistent job-based architecture.

Unlike the synchronous workflow, asynchronous analysis does not require the client to maintain an open HTTP connection while video quality metrics are being calculated.

The asynchronous workflow operates as follows:

1. The client submits the reference and distorted video files to the `/jobs` endpoint.
2. The API creates a persistent analysis job and stores the required processing data.
3. The API returns a unique job identifier to the client.
4. A dedicated background worker retrieves pending jobs from persistent storage.
5. The worker processes the videos using FFmpeg and calculates the quality metrics.
6. The worker persists the analysis results and updates the job status.
7. The client periodically queries the job status endpoint.
8. Once processing is complete, the client retrieves the results through the result endpoint.

Job tracking is managed through SQLite, allowing the API and worker to operate as independent services while sharing persistent job information.

The asynchronous architecture provides the following benefits:

- Decouples HTTP request handling from video quality processing.
- Avoids maintaining long-running client HTTP connections.
- Enables persistent job tracking.
- Supports background processing through a dedicated worker.
- Allows clients to monitor analysis progress.
- Enables independent API and worker service management.
- Provides a foundation for future scalability improvements.

The asynchronous implementation uses a lightweight architecture based on SQLite and persistent storage, without requiring an external message broker or task queue.

## Supported Video Formats

Sherboa Engine uses FFmpeg and FFprobe to inspect, validate, and process input video files.

The engine does not enforce a fixed whitelist of file extensions. Instead, input validation is based on the presence of a video stream that can be recognized by FFprobe.

The following are examples of commonly used video containers that FFmpeg can potentially support:

| Container | Common extensions |
|---|---|
| MPEG-4 | `.mp4`, `.m4v` |
| QuickTime | `.mov` |
| Matroska | `.mkv` |
| AVI | `.avi` |
| MPEG Transport Stream | `.ts`, `.mts`, `.m2ts` |
| MPEG Program Stream | `.mpg`, `.mpeg` |
| WebM | `.webm` |
| Flash Video | `.flv` |
| Windows Media Video | `.wmv` |
| 3GPP | `.3gp` |
| DVD Video | `.vob` |

### Input Validation

Sherboa validates input files using FFprobe rather than relying exclusively on their filename extensions.

The validation process checks whether FFprobe can identify the first video stream and subsequently extracts the metadata required for analysis, including:

- Video resolution
- Video duration
- Nominal frame rate

This approach allows Sherboa to remain flexible and potentially support additional FFmpeg-compatible video containers without requiring application-level changes.

### Container and Codec Compatibility

Container compatibility does not automatically guarantee successful video decoding or quality analysis.

Actual compatibility depends on:

- The demuxers available in the FFmpeg build.
- The video codecs used by the input files.
- The decoding capabilities available in the engine image.
- The ability to extract the metadata required for analysis.
- Compatibility with the FFmpeg processing pipeline used for quality metric calculations.

The formats listed above represent common candidate input containers rather than an exhaustive list of individually tested formats.

Files must be successfully processed by the engine's FFmpeg pipeline to complete a quality analysis.

## How It Works

Sherboa Engine processes video comparisons through the following workflow:

1. Receive reference and distorted video files.
2. Validate video formats, dimensions, and duration compatibility.
3. Generate thumbnails to assist manual synchronization.
4. Apply the synchronization offset selected by the user.
5. Process the videos using FFmpeg and calculate VMAF, PSNR, and SSIM.
6. Generate the requested analysis outputs.
7. Make the analysis results available to the client.

Video preparation and quality analysis are handled through separate API endpoints.

The `/prepare` endpoint generates thumbnails without running quality metrics or consuming the daily analysis quota.

Quality analysis can be performed through two independent workflows:

- **Synchronous analysis:** the `/vmaf` endpoint performs video quality analysis within the HTTP request lifecycle and returns the results directly to the client.
- **Asynchronous analysis:** the `/jobs` endpoint creates a persistent analysis job that is processed in the background by the Sherboa Worker. The client can query the job status and retrieve the results once processing is complete.

Both workflows apply the user-defined temporal offset before calculating the quality metrics.

The engine handles all video processing and metric calculations. The frontend is responsible for user interaction, job status monitoring, and result visualization.

## Configuration

The production API is available at:

```text
https://api.sherboa.com
```

The API accepts browser requests from the official Sherboa Web frontend.

## Development

Clone the repository:

```bash
git clone https://github.com/sherboa/sherboa-engine.git
cd sherboa-engine
```

Install the Python dependencies:

```bash
pip install -r requirements.txt
```

Sherboa Engine also requires FFmpeg compiled with libvmaf support.

For local development, ensure these native dependencies are available before starting the application:

```bash
uvicorn main:app --reload
```

Alternatively, build the Docker image to use the dependencies defined in the project Dockerfile:

```bash
docker build -t sherboa-engine .
```

The interactive API documentation is available at:

```text
http://localhost:8000/docs
```

## Deployment

Sherboa Engine runs as a containerized application on AWS infrastructure.

The production deployment consists of two independent services:

Sherboa Engine API: handles HTTP requests, video preparation, job submission, and result retrieval.

Sherboa Worker: processes asynchronous video quality analysis jobs in the background.

Both services share persistent storage for job management and analysis data.

The API is exposed through Caddy as a reverse proxy, with Cloudflare providing DNS and edge protection.

The production service is available at:

https://api.sherboa.com

## Related Repositories

- **Sherboa Web** — Frontend application for video uploads, analysis, and results visualization. [https://github.com/sherboa/sherboa-web](https://github.com/sherboa/sherboa-web)

## License

See the [LICENSE](LICENSE) file for licensing information.