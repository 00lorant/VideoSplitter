
import os
import uuid
import shutil
import zipfile
import logging
import subprocess
import math
import yt_dlp

from pathlib import Path

from fastapi import FastAPI, UploadFile, File, Form, HTTPException
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask
from fastapi.middleware.cors import CORSMiddleware


# --------------------------------------------------
# CONFIGURATION
# --------------------------------------------------

APP_DIR = Path(__file__).resolve().parent
INDEX_FILE = APP_DIR / "index.html"

BASE_DIR = Path("/tmp/videosplitter")
BASE_DIR.mkdir(parents=True, exist_ok=True)

MAX_UPLOAD_SIZE = 2 * 1024 * 1024 * 1024
MAX_CLIP_DURATION = 3600

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("videosplitter")

app = FastAPI(title="VideoSplitter")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


# --------------------------------------------------
# WEBSITE
# --------------------------------------------------

@app.get("/")
def home():
    if not INDEX_FILE.exists():
        raise HTTPException(
            500,
            "Website file index.html was not found."
        )

    return FileResponse(
        path=str(INDEX_FILE),
        media_type="text/html"
    )


# --------------------------------------------------
# HEALTH CHECK
# --------------------------------------------------

@app.get("/health")
def health():
    return {
        "status": "healthy",
        "app": "VideoSplitter"
    }
def download_twitch_vod(url, output_dir):
    from urllib.parse import urlparse
    import re

    parsed = urlparse(url)

    if parsed.scheme != "https" or parsed.hostname not in {
        "twitch.tv",
        "www.twitch.tv",
        "m.twitch.tv"
    }:
        raise ValueError("Please enter a valid Twitch VOD link.")

    if not re.fullmatch(r"/videos/\d+/?", parsed.path):
        raise ValueError("Please use a Twitch VOD link, not a channel link.")

    output_template = str(output_dir / "twitch_source.%(ext)s")

    options = {
        "format": "best[ext=mp4]/best",
        "outtmpl": output_template,
        "merge_output_format": "mp4",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True
    }

    with yt_dlp.YoutubeDL(options) as downloader:
        downloader.download([url])

    downloaded_files = [
        path for path in output_dir.glob("twitch_source.*")
        if path.suffix.lower() in {
            ".mp4", ".mkv", ".webm", ".mov"
        }
    ]

    if not downloaded_files:
        raise ValueError("Twitch VOD could not be downloaded.")

    return downloaded_files[0]
def add_branding(clip_path, output_path, watermark_enabled, intro_enabled):
    probe = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-select_streams", "v:0",
            "-show_entries", "stream=width,height",
            "-of", "csv=s=x:p=0",
            str(clip_path)
        ],
        capture_output=True,
        text=True,
        check=True
    )

    width, height = map(int, probe.stdout.strip().split("x"))

    font = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"

    command = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-i", str(clip_path)
    ]

    filters = []

    if intro_enabled:
        command += [
            "-f", "lavfi",
            "-i", f"color=c=black:s={width}x{height}:r=30:d=3"
        ]

        filters.append(
            f"[1:v]drawbox=x=0:y=ih*0.72:w=iw:h=8:color=red:t=fill,"
            f"drawtext=fontfile={font}:text='RANDOMCLIPS.50':"
            f"fontcolor=white:fontsize=h/14:"
            f"x=(w-text_w)/2:y=(h-text_h)/2,"
            f"format=yuv420p[intro]"
        )

        filters.append(
            "[0:v]fps=30,format=yuv420p[body]"
        )

        filters.append(
            "[intro][body]concat=n=2:v=1:a=0[base]"
        )

    else:
        filters.append("[0:v]fps=30,format=yuv420p[base]")

    if watermark_enabled:
        filters.append(
            f"[base]drawtext=fontfile={font}:text='@randomclips.50':"
            f"fontcolor=white:fontsize=h/28:"
            f"borderw=2:bordercolor=red:"
            f"x=w-text_w-30:y=h-text_h-30[out]"
        )
    else:
        filters.append("[base]null[out]")

    command += [
        "-filter_complex", ";".join(filters),
        "-map", "[out]",
        "-map", "0:a?",
    ]

    if intro_enabled:
        command += ["-af", "adelay=3000|3000"]

    command += [
        "-c:v", "libx264",
        "-preset", "veryfast",
        "-crf", "20",
        "-c:a", "aac",
        "-b:a", "192k",
        "-movflags", "+faststart",
        str(output_path)
    ]

    subprocess.run(
        command,
        capture_output=True,
        text=True,
        check=True,
        timeout=1800
    )


# --------------------------------------------------
# BEST MOMENTS AUDIO ANALYSIS
# --------------------------------------------------

def get_audio_score(clip_path):
    try:
        result = subprocess.run(
            [
                "ffmpeg",
                "-hide_banner",
                "-i", str(clip_path),
                "-t", "10",
                "-af", "volumedetect",
                "-f", "null",
                "-"
            ],
            capture_output=True,
            text=True,
            timeout=30
        )

        for line in result.stderr.splitlines():
            if "mean_volume:" in line:
                score = float(
                    line.split("mean_volume:")[1]
                    .split("dB")[0]
                    .strip()
                )

                if math.isfinite(score):
                    return score

    except Exception:
        logger.exception(
            "Audio analysis failed for %s",
            clip_path
        )

    return -100.0

# --------------------------------------------------
# CLEANUP
# --------------------------------------------------

def cleanup_job(job_dir):
    try:
        if job_dir.exists():
            shutil.rmtree(job_dir)
            logger.info("Cleaned job: %s", job_dir.name)
    except Exception:
        logger.exception("Cleanup failed")
     

# --------------------------------------------------
# VIDEO SPLITTING
# --------------------------------------------------

@app.post("/split")
async def split_video(
    video: UploadFile = File(None),
    twitch_url: str = Form(""),
    clip_duration: int = Form(60),
    watermark_enabled: bool = Form(True),
    intro_enabled: bool = Form(True),
    best_moments: bool = Form(False)
):

    allowed_extensions = {
        ".mp4",
        ".mov",
        ".mkv",
        ".avi",
        ".webm",
        ".m4v"
    }

    has_upload = video is not None and bool(video.filename)
    has_twitch = bool(twitch_url.strip())

    if has_upload == has_twitch:
        raise HTTPException(
            400,
            "Please upload a video OR enter a Twitch VOD link."
        )

    if has_upload:
        extension = Path(video.filename).suffix.lower()

        if extension not in allowed_extensions:
            raise HTTPException(400, "Unsupported video format.")

    if clip_duration < 1 or clip_duration > MAX_CLIP_DURATION:
        raise HTTPException(
            400,
            "Clip duration must be between 1 and 3600 seconds."
        )
    job_id = uuid.uuid4().hex
    job_dir = BASE_DIR / job_id

    output_dir = job_dir / "clips"
    zip_path = job_dir / "VideoSplitter_Clips.zip"

    job_dir.mkdir(parents=True, exist_ok=True)
    output_dir.mkdir()

    try:

        if has_upload:

            input_path = job_dir / f"original{extension}"

            total_size = 0

            with input_path.open("wb") as output_file:

                while True:

                    chunk = await video.read(1024 * 1024)

                    if not chunk:
                        break

                    total_size += len(chunk)

                    if total_size > MAX_UPLOAD_SIZE:
                        raise HTTPException(
                            413,
                            "Maximum upload size is 2 GB."
                        )

                    output_file.write(chunk)

            if total_size == 0:
                raise HTTPException(
                    400,
                    "Uploaded video is empty."
                )

            logger.info(
                "Upload complete: %s bytes | Job: %s",
                total_size,
                job_id
            )

        else:

            try:
                input_path = download_twitch_vod(
                    twitch_url,
                    job_dir
                )

            except Exception as error:
                raise HTTPException(
                    400,
                    f"Twitch download failed: {str(error)[:300]}"
                )

            logger.info(
                "Twitch VOD downloaded | Job: %s",
                job_id
            )
        # GET VIDEO DURATION

        probe = subprocess.run(
            [
                "ffprobe",
                "-v", "error",
                "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1",
                str(input_path)
            ],
            capture_output=True,
            text=True,
            check=True,
            timeout=60
        )

        duration = float(probe.stdout.strip())

        if not math.isfinite(duration) or duration <= 0:
            raise HTTPException(
                400,
                "Could not determine video duration."
            )

        expected_clips = math.ceil(
            duration / clip_duration
        )

        logger.info(
            "Starting single-pass processing: "
            "%.2f seconds | Clip length: %s | "
            "Expected clips: %s",
            duration,
            clip_duration,
            expected_clips
        )

        # CREATE ALL CLIPS IN ONE FFMPEG PASS

        output_pattern = str(
            output_dir / "clip_%03d.mp4"
        )

        subprocess.run(
            [
                "ffmpeg",
                "-hide_banner",
                "-loglevel", "error",
                "-y",
                "-i", str(input_path),

                "-map", "0:v:0",
                "-map", "0:a?",

                "-c", "copy",

                "-f", "segment",
                "-segment_time", str(clip_duration),
                "-segment_start_number", "1",
                "-reset_timestamps", "1",
                "-segment_format", "mp4",
                "-segment_format_options", "movflags=+faststart",

                output_pattern
            ],
            capture_output=True,
            text=True,
            check=True,
            timeout=1800
        )
        raw_clips = sorted(output_dir.glob("*.mp4"))

        if not raw_clips:
            raise HTTPException(
                500,
                "No clips were created."
            )

        
        # SELECT THE BEST AUDIO HIGHLIGHTS
        if best_moments:
            logger.info("Best Moments mode enabled. Scoring clips...")

            scored_clips = [
                (clip, get_audio_score(clip))
                for clip in raw_clips
            ]

            scored_clips.sort(
                key=lambda item: item[1],
                reverse=True
            )

            # Keep approximately the top 20% of clips.
            keep_count = max(
                1,
                (len(scored_clips) + 4) // 5
            )

            raw_clips = [
                clip
                for clip, score in scored_clips[:keep_count]
            ]

            logger.info(
                "Best Moments selected %s of %s clips.",
                len(raw_clips),
                len(scored_clips)
            )

        if watermark_enabled or intro_enabled:
            branded_dir = job_dir / "branded"
            branded_dir.mkdir()

            clips = []

            for index, clip in enumerate(raw_clips, start=1):
                branded_path = branded_dir / f"clip_{index:03d}.mp4"

                add_branding(
                    clip,
                    branded_path,
                    watermark_enabled,
                    intro_enabled
                )

                clips.append(branded_path)

        else:
            clips = raw_clips

        logger.info(
            "Created %s clips for job %s",
            len(clips),
            job_id
        )

        logger.info(
            "Created %s branded clips for job %s",
            len(clips),
            job_id
        )
        # CREATE ZIP WITHOUT COMPRESSION

        with zipfile.ZipFile(
            zip_path,
            "w",
            compression=zipfile.ZIP_STORED
        ) as archive:

            for clip in clips:

                archive.write(
                    clip,
                    arcname=clip.name
                )

        logger.info(
            "Job completed: %s",
            job_id
        )

        # RETURN DOWNLOAD

        return FileResponse(
            path=str(zip_path),
            media_type="application/zip",
            filename="VideoSplitter_Clips.zip",
            background=BackgroundTask(
                cleanup_job,
                job_dir
            )
        )

    except HTTPException:
        cleanup_job(job_dir)
        raise

    except subprocess.TimeoutExpired:
        cleanup_job(job_dir)

        raise HTTPException(
            408,
            "Processing timed out. Try a shorter video."
        )

    except subprocess.CalledProcessError as error:
        logger.error("FFmpeg command failed with exit code: %s", error.returncode)
        logger.error("FFmpeg stderr:\n%s", error.stderr or "(no stderr output)")
        logger.error("FFmpeg stdout:\n%s", error.stdout or "(no stdout output)")
        cleanup_job(job_dir)

        raise HTTPException(
            500,
            "Video processing failed. Check Render logs for the FFmpeg error."
        )

    except Exception:
        logger.exception("Unexpected processing error")
        cleanup_job(job_dir)

        raise HTTPException(
            500,
            "Something went wrong while processing your video."
        )

    finally:
        if video is not None:
            await video.close()

# --------------------------------------------------
# START SERVER
# --------------------------------------------------

if __name__ == "__main__":

    import uvicorn

    uvicorn.run(
        app,
        host="0.0.0.0",
        port=int(os.environ.get("PORT", 10000))
    )

        
