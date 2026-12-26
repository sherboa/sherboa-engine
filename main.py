# This is the main FastAPI application file for the VMAF, PSNR, and SSIM API. It defines the endpoints and handles video file uploads, validation, and quality metric computation.

from subprocess import CalledProcessError, TimeoutExpired
import tempfile
import shutil
import math
import re
import json
from pathlib import Path
from uuid import UUID, uuid4
from fastapi.responses import FileResponse, JSONResponse
from fastapi import FastAPI, UploadFile, File, HTTPException, Response, Depends, Request, Form
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from quality_metrics import (video_compare, UnsupportedFrameRateError)
from graphs import (generate_vmaf_graph, generate_psnr_graph, generate_ssim_graph)
from exports import (generate_csv, generate_xml)
from ffprobe import (is_valid_video, get_video_dimensions, get_video_duration, get_video_metadata, are_durations_compatible, get_overlap_interval)
from rate_limiter import RateLimitMiddleware, limit_analysis_concurrency
from usage_limiter import UsageLimiter, UsageLimitExceeded, USAGE_LIMIT_MAX_ANALYSES
from job_store import JobStore
import thumbnails

########################################################################################################################
# CONSTANTS
########################################################################################################################
MAX_FILE_SIZE = 250 * 1024 * 1024  # Maximum allowed size for each uploaded video, in bytes
FRONTEND_URL = "https://sherboa.com"  # Authorized frontend origin for cross-origin browser requests


########################################################################################################################
# APPLICATION INITIALIZATION
########################################################################################################################
app = FastAPI()  # Create a FastAPI application instance
app.add_middleware(RateLimitMiddleware)  # Add a custom middleware to limit concurrent video analyses to one at a time, returning HTTP 429 if another analysis is already in progress
usage_limiter = UsageLimiter()  # Persistent rolling-window quota shared across container recreations
job_store = JobStore(usage_limiter=usage_limiter)

# Store uploaded videos and job results alongside the persistent SQLite database.
JOBS_ROOT = Path(usage_limiter.db_path).parent / "jobs"

########################################################################################################################
# CORS CONFIGURATION
########################################################################################################################
app.add_middleware(  # Allow browser requests only from the official sherboa frontend; CORS is a browser access policy, not a substitute for authentication or rate limiting
    CORSMiddleware,
    allow_origins=[FRONTEND_URL],
    allow_credentials=False,
    allow_methods=["GET", "POST"],
    allow_headers=["*"],
)

########################################################################################################################
# HEALTH / ROOT ENDPOINT
########################################################################################################################
@app.get("/")  # Define a GET endpoint for the root URL
def home():  # Define the root endpoint function
    return {"message": "VMAF API is running"}  # Return a JSON response indicating that the API is running

########################################################################################################################
# THUMBNAIL ENDPOINT
########################################################################################################################
@app.get(  # Define a GET endpoint for serving generated thumbnails
    "/thumbnails/{analysis_id}/{video_type}/{filename}",
    include_in_schema=False,
)
def get_thumbnail(analysis_id: str, video_type: str, filename: str,):
    """
    Serve a generated thumbnail without exposing arbitrary filesystem paths.
    """

    not_found = HTTPException(
        status_code=404,
        detail="Thumbnail not found",
    )

    try:  # Accept only canonical UUIDs as analysis identifiers
        canonical_id = str(UUID(analysis_id))
    except (ValueError, AttributeError):
        raise not_found

    if canonical_id != analysis_id.lower():
        raise not_found

    if video_type not in {"reference", "distorted"}:  # Restrict access to the two expected video directories
        raise not_found

    if not re.fullmatch(r"thumbnail_\d{4,}\.jpg", filename):  # Only serve generated JPEG thumbnails
        raise not_found

    thumbnails.cleanup_expired_thumbnails(root=thumbnails.THUMBNAIL_ROOT,)  # Remove expired analyses before attempting to serve a file

    root = thumbnails.THUMBNAIL_ROOT.resolve()
    analysis_dir = (root / canonical_id).resolve()

    if analysis_dir.parent != root:  # Ensure the analysis directory is directly inside the thumbnail root
        raise not_found

    if (analysis_dir / ".generating").exists():  # Never serve files while an analysis is still generating thumbnails
        raise not_found

    video_dir = (analysis_dir / video_type).resolve()

    try:
        video_dir.relative_to(analysis_dir)
    except ValueError:
        raise not_found

    image_path = (video_dir / filename).resolve()

    try:  # Prevent symlinks or path manipulation from escaping the video directory
        image_path.relative_to(video_dir)
    except ValueError:
        raise not_found

    if not image_path.is_file():
        raise not_found

    return FileResponse(  # Serve the requested thumbnail image as a file response with appropriate headers
        path=image_path,
        media_type="image/jpeg",
        headers={"Cache-Control": "private, max-age=3600"},
    )



########################################################################################################################
# VIDEO PREPARATION ENDPOINT
########################################################################################################################
@app.post("/prepare")  # Define a POST endpoint for preparing videos and generating thumbnails
def prepare_videos(reference: UploadFile = File(...), distorted: UploadFile = File(...),) -> dict:
    """
    Validate both videos and generate thumbnails without running quality metrics or consuming the daily analysis quota.
    """

    if not reference.filename or not distorted.filename:  # Error handling: check if both video files are provided
        raise HTTPException(
            status_code=400,
            detail="invalid input: both video files must be provided",
        )

    reference.file.seek(0, 2)
    reference_size = reference.file.tell()

    distorted.file.seek(0, 2)
    distorted_size = distorted.file.tell()

    if reference_size > MAX_FILE_SIZE or distorted_size > MAX_FILE_SIZE:  # Error handling: check if either video file exceeds the maximum allowed size
        raise HTTPException(
            status_code=413,
            detail=f"file size exceeds the limit of {MAX_FILE_SIZE / (1024 * 1024)} MB",
        )

    if reference_size == 0 or distorted_size == 0:  # Error handling: check if both video files contain data
        raise HTTPException(
            status_code=400,
            detail="both video files must contain data",
        )

    reference.file.seek(0)
    distorted.file.seek(0)

    analysis_dir = None

    try:
        with tempfile.NamedTemporaryFile(suffix=".mp4") as ref_file:  # Create a temporary file for the reference video
            shutil.copyfileobj(reference.file, ref_file)
            ref_file.flush()

            with tempfile.NamedTemporaryFile(suffix=".mp4") as dist_file:  # Create a temporary file for the distorted video
                shutil.copyfileobj(distorted.file, dist_file)
                dist_file.flush()

                try:
                    if not is_valid_video(ref_file.name) or not is_valid_video(dist_file.name):  # Error handling: check if both video files are valid video files
                        raise HTTPException(
                            status_code=400,
                            detail="invalid video file",
                        )

                    reference_width, reference_height = get_video_dimensions(ref_file.name)
                    distorted_width, distorted_height = get_video_dimensions(dist_file.name)

                    if (reference_width, reference_height) != (  #Error handling: check if both video files have matching dimensions
                        distorted_width,
                        distorted_height,
                    ):
                        raise HTTPException(
                            status_code=400,
                            detail="video dimensions must match",
                        )

                    reference_duration = get_video_duration(ref_file.name)
                    distorted_duration = get_video_duration(dist_file.name)

                    if not are_durations_compatible(reference_duration, distorted_duration,):  # Error handling: check if both video files have compatible durations
                        raise HTTPException(
                            status_code=400,
                            detail="video durations are not compatible",
                        )

                    video_metadata = get_video_metadata(ref_file.name)
                    distorted_video_metadata = get_video_metadata(dist_file.name)

                except TimeoutExpired:  # ffprobe did not finish within its configured timeout
                    raise HTTPException(
                        status_code=504,
                        detail="video inspection timed out",
                    )

                analysis_dir = thumbnails.create_analysis_thumbnail_dir()  # Create a unique directory for storing thumbnails for this analysis
                analysis_dir.mkdir(parents=False, exist_ok=False)

                generating_marker = analysis_dir / ".generating"  # Create a marker file to indicate that thumbnail generation is in progress
                generating_marker.touch()

                thumbnails.generate_thumbnails(  # Generate thumbnails for the reference video and store them in the "reference" subdirectory of the analysis directory
                    ref_file.name,
                    analysis_dir / "reference",
                )

                thumbnails.generate_thumbnails(  # Generate thumbnails for the distorted video and store them in the "distorted" subdirectory of the analysis directory
                    dist_file.name,
                    analysis_dir / "distorted",
                )

                generating_marker.unlink()  # Remove the marker file to indicate that thumbnail generation is complete

                return {  # Return a JSON response containing the video metadata, analysis ID, and a flag indicating that thumbnails are available
                    "video": video_metadata,
                    "distorted_video": distorted_video_metadata,
                    "analysis_id": analysis_dir.name,
                    "thumbnails_available": True,
                }

    except HTTPException:  # Reraise HTTP exceptions without cleanup, as they are handled by FastAPI
        if analysis_dir is not None:
            shutil.rmtree(analysis_dir, ignore_errors=True)
        raise

    except Exception as e:  # Catch any other exceptions that occur during video preparation and cleanup the analysis directory if it was created
        if analysis_dir is not None:
            shutil.rmtree(analysis_dir, ignore_errors=True)

        print(f"Video preparation failed: {e}", flush=True)

        raise HTTPException(  # Raise an HTTP 500 Internal Server Error with a generic error message indicating that video preparation failed
            status_code=500,
            detail="video preparation failed",
        )



########################################################################################################################
# ASYNCHRONOUS ANALYSIS JOB CREATION ENDPOINT
########################################################################################################################
@app.post("/jobs", status_code=202)
def create_analysis_job(request: Request, reference: UploadFile = File(...), distorted: UploadFile = File(...), format: str = Form("json"), offset: float = Form(0.0), ) -> JSONResponse:
    """
    Validate uploaded videos, persist them, reserve analysis quota,
    and enqueue an asynchronous analysis job.
    """

    # Validate the requested output format
    if format not in {"json", "csv", "xml", "png", "psnr_png", "ssim_png"}:
        raise HTTPException(
            status_code=400,
            detail="invalid format. Supported formats: json, csv, xml, png, psnr_png, ssim_png",
        )

    # Validate the synchronization offset
    if not math.isfinite(offset):
        raise HTTPException(
            status_code=400,
            detail="offset must be a finite number",
        )

    # Ensure both uploads include filenames
    if not reference.filename or not distorted.filename:
        raise HTTPException(
            status_code=400,
            detail="invalid input: both video files must be provided",
        )

    # Determine upload sizes without loading the entire files into memory
    reference.file.seek(0, 2)
    reference_size = reference.file.tell()

    distorted.file.seek(0, 2)
    distorted_size = distorted.file.tell()

    if reference_size > MAX_FILE_SIZE or distorted_size > MAX_FILE_SIZE:
        raise HTTPException(
            status_code=413,
            detail=f"file size exceeds the limit of {MAX_FILE_SIZE / (1024 * 1024)} MB",
        )

    if reference_size == 0 or distorted_size == 0:
        raise HTTPException(
            status_code=400,
            detail="both video files must contain data",
        )

    # Identify the client before creating persistent files
    if not request.client or not request.client.host:
        raise HTTPException(
            status_code=500,
            detail="unable to identify client IP",
        )

    client_ip = request.client.host

    # Generate the ID before saving the files
    job_id = str(uuid4())
    job_dir = JOBS_ROOT / job_id

    reference_path = job_dir / "reference.mp4"
    distorted_path = job_dir / "distorted.mp4"

    try:
        job_dir.mkdir(parents=True, exist_ok=False)

        # Persist both uploads so the worker can access them after this request ends
        reference.file.seek(0)
        with reference_path.open("wb") as output_file:
            shutil.copyfileobj(reference.file, output_file)

        distorted.file.seek(0)
        with distorted_path.open("wb") as output_file:
            shutil.copyfileobj(distorted.file, output_file)

        # Inspect and validate both persisted videos
        try:
            if not is_valid_video(str(reference_path)) or not is_valid_video(str(distorted_path)):
                raise HTTPException(
                    status_code=400,
                    detail="invalid video file",
                )

            reference_width, reference_height = get_video_dimensions(str(reference_path))
            distorted_width, distorted_height = get_video_dimensions(str(distorted_path))

            if (reference_width, reference_height) != (distorted_width, distorted_height):
                raise HTTPException(
                    status_code=400,
                    detail="video dimensions must match",
                )

            reference_duration = get_video_duration(str(reference_path))
            distorted_duration = get_video_duration(str(distorted_path))

            try:
                get_overlap_interval(
                    reference_duration,
                    distorted_duration,
                    offset,
                )
            except ValueError as error:
                raise HTTPException(
                    status_code=400,
                    detail=str(error),
                )

        except TimeoutExpired:
            raise HTTPException(
                status_code=504,
                detail="video inspection timed out",
            )

        except CalledProcessError:
            raise HTTPException(
                status_code=400,
                detail="invalid video file",
            )

        # Atomically reserve the daily quota and create the queued job
        try:
            job_store.create_job(
                client_ip=client_ip,
                reference_path=str(reference_path),
                distorted_path=str(distorted_path),
                offset=offset,
                output_format=format,
                job_id=job_id,
            )

        except UsageLimitExceeded as error:
            raise HTTPException(
                status_code=429,
                detail=(
                    f"analysis limit reached: maximum "
                    f"{USAGE_LIMIT_MAX_ANALYSES} analyses per IP "
                    f"in a rolling 24-hour window; please try again later."
                ),
                headers={"Retry-After": str(error.retry_after)},
            )

        return JSONResponse(
            status_code=202,
            content={
                "job_id": job_id,
                "status": "queued",
            },
            headers={
                "Location": f"/jobs/{job_id}",
            },
        )

    except HTTPException:
        shutil.rmtree(job_dir, ignore_errors=True)
        raise

    except Exception as error:
        shutil.rmtree(job_dir, ignore_errors=True)

        print(f"Job creation failed: {error}", flush=True)

        raise HTTPException(
            status_code=500,
            detail="job creation failed",
        )



########################################################################################################################
# ASYNCHRONOUS ANALYSIS JOB STATUS ENDPOINT
########################################################################################################################
@app.get("/jobs/{job_id}")
def get_analysis_job(job_id: str, request: Request) -> dict:
    """
    Return the status of an asynchronous analysis job.

    Only the client IP that created the job can retrieve its status.
    """

    # Accept only canonical UUIDs
    try:
        canonical_id = str(UUID(job_id))
    except (ValueError, AttributeError):
        raise HTTPException(
            status_code=404,
            detail="job not found",
        )

    if canonical_id != job_id:
        raise HTTPException(
            status_code=404,
            detail="job not found",
        )

    # Identify the requesting client
    if not request.client or not request.client.host:
        raise HTTPException(
            status_code=500,
            detail="unable to identify client IP",
        )

    client_ip = request.client.host

    # Retrieve the job from persistent storage
    job = job_store.get_job(job_id)

    # Do not disclose whether a job exists if it belongs to another IP.
    if job is None or job["client_ip"] != client_ip:
        raise HTTPException(
            status_code=404,
            detail="job not found",
        )

    # Avoid exposing internal exception details or filesystem paths
    error = "analysis failed" if job["status"] == "failed" else None

    return {
        "job_id": job["job_id"],
        "status": job["status"],
        "format": job["format"],
        "created_at": job["created_at"],
        "updated_at": job["updated_at"],
        "started_at": job["started_at"],
        "completed_at": job["completed_at"],
        "result_available": job["status"] == "completed",
        "error": error,
    }



@app.get("/jobs/{job_id}/result")
def get_job_result(job_id: str, request: Request):
    # Validate UUID format and canonical representation
    try:
        parsed_job_id = UUID(job_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="invalid job ID")

    if str(parsed_job_id) != job_id:
        raise HTTPException(status_code=400, detail="invalid job ID")

    if not request.client or not request.client.host:
        raise HTTPException(
            status_code=500,
            detail="unable to identify client IP",
        )

    if not request.client or not request.client.host:
        raise HTTPException(
            status_code=500,
            detail="unable to identify client IP",
        )

    # Retrieve the job and enforce IP ownership
    client_ip = request.client.host
    job = job_store.get_job(job_id)

    if job is None or job["client_ip"] != client_ip:
        raise HTTPException(status_code=404, detail="job not found")

    # Results are only available after successful processing
    if job["status"] in ("queued", "processing"):
        raise HTTPException(
            status_code=409,
            detail="analysis is not completed yet"
        )

    if job["status"] == "failed":
        raise HTTPException(
            status_code=409,
            detail="analysis failed"
        )

    if job["status"] != "completed":
        raise HTTPException(
            status_code=500,
            detail="unexpected job status"
        )

    # Validate the persisted result path before reading it
    if not job["result_path"]:
        raise HTTPException(
            status_code=500,
            detail="analysis result is unavailable"
        )

    expected_job_dir = (JOBS_ROOT / job_id).resolve()
    result_path = Path(job["result_path"]).resolve()

    if result_path.parent != expected_job_dir:
        raise HTTPException(
            status_code=500,
            detail="analysis result is unavailable"
        )

    # Load the result generated by the worker
    try:
        with result_path.open("r", encoding="utf-8") as file:
            result = json.load(file)
    except (OSError, json.JSONDecodeError):
        raise HTTPException(
            status_code=500,
            detail="analysis result is unavailable"
        )

    if not isinstance(result, dict):
        raise HTTPException(
            status_code=500,
            detail="invalid analysis result"
        )

    # Return the requested output format
    output_format = job["format"]

    if output_format == "csv":
        return Response(
            content=generate_csv(result),
            media_type="text/csv",
            headers={
                "Content-Disposition": "attachment; filename=results.csv"
            }
        )

    if output_format == "xml":
        return Response(
            content=generate_xml(result),
            media_type="application/xml",
            headers={
                "Content-Disposition": "attachment; filename=results.xml"
            }
        )

    if output_format == "png":
        return Response(
            content=generate_vmaf_graph(result),
            media_type="image/png",
            headers={
                "Content-Disposition": "attachment; filename=vmaf-graph.png"
            }
        )

    if output_format == "psnr_png":
        return Response(
            content=generate_psnr_graph(result),
            media_type="image/png",
            headers={
                "Content-Disposition": "attachment; filename=psnr-graph.png"
            }
        )

    if output_format == "ssim_png":
        return Response(
            content=generate_ssim_graph(result),
            media_type="image/png",
            headers={
                "Content-Disposition": "attachment; filename=ssim-graph.png"
            }
        )

    # Default format: JSON
    return result



########################################################################################################################
# VIDEO QUALITY ANALYSIS ENDPOINT
########################################################################################################################
@app.post("/vmaf")  # Define a POST endpoint for computing VMAF

def calculate_vmaf(request: Request, reference: UploadFile = File(...), distorted: UploadFile = File(...), format: str = "json", offset: float = Form(0.0), _: None = Depends(limit_analysis_concurrency)) -> dict:  # Define the endpoint function to compute VMAF
    """
    Compare a reference video against a distorted video.

    Processing stages:
    1. Validate the requested output format and uploaded files.
    2. Enforce individual file-size limits and reject empty uploads.
    3. Copy uploads into temporary files for external media tools.
    4. Inspect video validity, dimensions, duration, and metadata with ffprobe.
    5. Calculate VMAF, PSNR, and SSIM using video_compare().
    6. Return JSON results or generate a downloadable CSV, XML, or PNG graph.

    The concurrency dependency allows only one active analysis per process.
    
    Parameters:
    - reference: The reference video file uploaded by the user.
    - distorted: The distorted video file uploaded by the user.
    - format: The requested output format (json, csv, xml, png, psnr_png, or ssim_png). Defaults to "json".
    - offset: Temporal synchronization offset in seconds applied to the distorted video relative to the reference video. Defaults to 0.0 (no offset).
    - _:  A dependency that limits concurrent video analyses to one at a time, returning HTTP 429 if another analysis is already in progress.
    Returns:
    - A dictionary with quality metrics and video metadata for JSON output, or a response containing the requested downloadable file.
    Raises:
    - HTTPException: For invalid input, incompatible videos, unsupported formats, FFmpeg/ffprobe failures, or processing timeouts.
    """

    # Validate the requested output format before starting media processing
    if format not in {"json", "csv", "xml", "png", "psnr_png", "ssim_png"}:  # Error handling #6: check if the requested output format is valid
        raise HTTPException(
            status_code=400,
            detail="invalid format. Supported formats: json, csv, xml, png, psnr_png, ssim_png"
        )

    # Validate the synchronization offset before processing uploaded videos
    if not math.isfinite(offset):
        raise HTTPException(
            status_code=400,
            detail="offset must be a finite number"
        )

    print(">>> FUNCTION 'calculate_vmaf' EXECUTED <<<", flush=True)  # Print a message indicating that the VMAF calculation has started

    # Ensure both uploads include filenames
    if not reference.filename or not distorted.filename:  # Error handling #1: check if both video files are provided
        raise HTTPException(
            status_code=400,
            detail="invalid input: both video files must be provided"
        )

    # Determine the size of each upload without loading the whole file into memory
    reference.file.seek(0, 2)  # Move the file pointer to the end of the reference video file to determine its size
    reference_size = reference.file.tell()  # Get the size of the reference video file

    distorted.file.seek(0, 2)  # Move the file pointer to the end of the distorted video file to determine its size
    distorted_size = distorted.file.tell()  # Get the size of the distorted video file


    # Enforce the maximum size independently for each video
    if reference_size > MAX_FILE_SIZE or distorted_size > MAX_FILE_SIZE:  # Error handling #3: check if either video file exceeds the maximum allowed size
        raise HTTPException(
            status_code=413,
            detail=f"file size exceeds the limit of {MAX_FILE_SIZE / (1024 * 1024)} MB"
        )


    print("REFERENCE SIZE:", reference_size, flush=True)  # Print the size of the reference video file for debugging purposes
    print("DISTORTED SIZE:", distorted_size, flush=True)  # Print the size of the distorted video file for debugging purposes

    # Reject empty files and reset both file pointers before copying
    reference.file.seek(0)  # Move the file pointer back to the beginning of the reference video file for reading
    distorted.file.seek(0)  # Move the file pointer back to the beginning of the distorted video file for reading

    if reference_size == 0 or distorted_size == 0:  # Error handling #2: check if both video files contain data
        raise HTTPException(
            status_code=400,
            detail="both video files must contain data"
        )

    analysis_id = None
    thumbnails_available = False


    with tempfile.NamedTemporaryFile(suffix=".mp4") as ref_file:
        shutil.copyfileobj(reference.file, ref_file)
        ref_file.flush()  # Flush the temporary file to ensure all data is written before proceeding

        with tempfile.NamedTemporaryFile(suffix=".mp4") as dist_file:
            shutil.copyfileobj(distorted.file, dist_file)
            dist_file.flush()  # Flush the temporary file to ensure all data is written before proceeding

            ############################################################################################################
            # VIDEO INSPECTION AND VALIDATION
            ############################################################################################################
            try:
                if not is_valid_video(ref_file.name) or not is_valid_video(dist_file.name):  # Error handling #4: check if both video files are valid video files
                    raise HTTPException(
                        status_code=400,
                        detail="invalid video file"
                    )

                reference_width, reference_height = get_video_dimensions(ref_file.name)
                distorted_width, distorted_height = get_video_dimensions(dist_file.name)

                if (reference_width, reference_height) != (distorted_width, distorted_height):  # Error handling #5: check if both video files have matching dimensions
                    raise HTTPException(
                        status_code=400,
                        detail="video dimensions must match"
                    )

                reference_duration = get_video_duration(ref_file.name)
                distorted_duration = get_video_duration(dist_file.name)

                try:
                    get_overlap_interval(  # Error handling #6: check if both video files have compatible durations, considering the specified offset
                        reference_duration,
                        distorted_duration,
                        offset,
                    )
                except ValueError as e:  # Error handling: if the overlap interval cannot be determined due to incompatible durations, raise an HTTP 400 error with the exception message
                    raise HTTPException(
                        status_code=400,
                        detail=str(e),
                    )

                video_metadata = get_video_metadata(ref_file.name)
                distorted_video_metadata = get_video_metadata(dist_file.name)

            except TimeoutExpired:  # ffprobe did not finish within its configured timeout
                raise HTTPException(
                    status_code=504,
                    detail="video inspection timed out"
                )

            ###########################################################################################
            # QUALITY METRIC COMPUTATION
            ###########################################################################################
            if not request.client or not request.client.host:
                raise HTTPException(
                    status_code=500,
                    detail="unable to identify client IP"
                )

            client_ip = request.client.host

            try:
                usage_limiter.register_analysis(client_ip)
            except UsageLimitExceeded as e:
                raise HTTPException(
                    status_code=429,
                    detail=(
                        f"analysis limit reached: maximum "
                        f"{USAGE_LIMIT_MAX_ANALYSES} analyses per IP "
                        f"in a rolling 24-hour window; please try again later."
                    ),
                    headers={"Retry-After": str(e.retry_after)}
                )

            try:  # From this point onward, the analysis counts even if processing fails
                result = video_compare(ref_file.name, dist_file.name, offset=offset)
            except CalledProcessError:
                raise HTTPException(status_code=400, detail="invalid video file")
            except UnsupportedFrameRateError as e:
                raise HTTPException(status_code=400, detail=str(e))
            except RuntimeError as e:
                raise HTTPException(status_code=504, detail=str(e))


    ###################################################################################################
    # CSV FILE: return tabular per-frame metric data as a downloadable file
    ###################################################################################################
    if format == "csv":  # Generate a CSV file containing per-frame VMAF and PSNR values
        csv_data = generate_csv(result)  # Generate a CSV string containing per-frame VMAF and PSNR values using the generate_csv() function

        return Response(
            content=csv_data,  # Return the generated CSV data as the response content
            media_type="text/csv",  # Set the media type of the response to "text/csv" to indicate that the response contains CSV data
            headers={
                "Content-Disposition": "attachment; filename=results.csv"  # Set the Content-Disposition header to specify the filename for the downloaded CSV file
            }
        )


    ###################################################################################################
    # XML FILE: return the analysis results in XML format
    ##################################################################################################
    if format == "xml":  # Generate an XML file containing the complete analysis results
        xml_data = generate_xml(result)  # Generate an XML string containing the complete analysis results using the generate_xml() function

        return Response(
            content=xml_data,  # Return the generated XML data as the response content
            media_type="application/xml",  # Set the media type of the response to "application/xml" to indicate that the response contains XML data
            headers={
                "Content-Disposition": "attachment; filename=results.xml"  # Set the Content-Disposition header to specify the filename for the downloaded XML file
            }
        )


    ##################################################################################################
    # DELIVERY OF VMAF GRAPH IN PNG FORMAT
    ##################################################################################################
    if format == "png":  # Generate a PNG graph containing per-frame VMAF values
        png_data = generate_vmaf_graph(result)

        return Response(
            content=png_data,  # Return the generated PNG graph data as the response content
            media_type="image/png",  # Set the media type of the response to "image/png" to indicate that the response contains a PNG image
            headers={
                "Content-Disposition": "attachment; filename=vmaf-graph.png"  # Set the Content-Disposition header to specify the filename for the downloaded PNG graph
            }
        )


    ##################################################################################################
    # DELIVERY OF PSNR GRAPH IN PNG FORMAT
    #################################################################################################
    if format == "psnr_png":  # Generate a PNG graph containing per-frame PSNR values
        png_data = generate_psnr_graph(result)

        return Response(
            content=png_data,  # Return the generated PNG graph data as the response content
            media_type="image/png",  # Set the media type of the response to "image/png" to indicate that the response contains a PNG image
            headers={
                "Content-Disposition": "attachment; filename=psnr-graph.png"  # Set the Content-Disposition header to specify the filename for the downloaded PNG graph
            }
        )


    ##################################################################################################
    # DELIVERY OF SSIM GRAPH IN PNG FORMAT
    #################################################################################################
    if format == "ssim_png":  # Generate a PNG graph containing per-frame SSIM values
        png_data = generate_ssim_graph(result)

        return Response(
            content=png_data,  # Return the generated PNG graph data as the response content
            media_type="image/png",  # Set the media type of the response to "image/png" to indicate that the response contains a PNG image
            headers={
                "Content-Disposition": "attachment; filename=ssim-graph.png"  # Set the Content-Disposition header to specify the filename for the downloaded PNG graph
            }
        )

    return {
        **result,  # Merge the computed VMAF, PSNR, and SSIM results with the video metadata into a single dictionary to be returned as the API response
        "video": video_metadata,  # Include the video metadata in the response under the "video" key
        "distorted_video": distorted_video_metadata,  # Include the distorted video metadata in the response under the "distorted_video" key
        "analysis_id": analysis_id,  # Include the unique analysis identifier in the response under the "analysis_id" key
        "thumbnails_available": thumbnails_available,  # Include a flag indicating whether thumbnails are available for this analysis in the response under the "thumbnails_available" key
    }
