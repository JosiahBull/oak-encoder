# Oak Encoder

A single CPU worker runs through a fixed local video manifest. A separate read-only web service shows the current file, elapsed work and estimated remaining time. There is no automatic discovery or downloading.

The worker requires Linux and a filesystem supporting hard links, extended attributes and atomic rename. It runs unprivileged and offline. The status service listens on port 8080 on an isolated reverse-proxy network. Keep it private. It displays the active filename and does not implement its own authentication.

## Deployment

1. Build the Dockerfile. The final stage requires the Linux unit and FFmpeg tests to pass. The GitHub workflow publishes commit-tagged amd64 images from main. Import the tested image to the host before deploying the compose template, which disables registry pulls.
2. Set REVISION, BASE, MEDIA, SUBS and WEB_IP in compose.yaml. Adapt the UID and GID to your host. BASE needs private state and status directories owned by the app user. MEDIA has tv and movies folders. SUBS is a read-only folder for a separate optional subtitle job; provide an empty directory if none is running. Provision the internal proxy-encoder network and route web-encoder:8080 through a trusted proxy.
3. Place a JSON array in state/manifest.json. Each object needs an absolute container path, downscale boolean, seconds of media and source size in bytes. Optional inode and pending_subs fields allow identity checking and coordination with the subtitle job. Example item:

       {"path":"/mnt/PlexMedia/tv/Example/Example WEBDL-2160p.mkv","downscale":true,"size":5368709120,"seconds":2400,"pending_subs":false}

4. Keep a verified filesystem snapshot before starting. The first launch imports the manifest into state/queue.sqlite. A restart keeps the queue and redoes only unfinished work. It cannot resume a partial FFmpeg bitstream. The worker checks for state/pause during processing. Create the file to pause and remove it to resume. Use the container stop command before moving state or replacing the manifest. Archive the database first if starting another queue.

## Safeguards

The encoder uses 10-bit libx265, CRF 18 for HD and 20 for the approved UHD-to-HD path. UHD conversion reduces resolution and tone maps supported HDR sources to SDR. Dolby Vision requires a compatible HDR10 base. All encoding is lossy. SSIM compares three intervals to the filtered reference; it cannot certify subjective quality or recover discarded dynamic range.

The app retains originals on insufficient savings (under 10%), unhandled tracks or verification errors. It checks stream-copy audio and subtitle hashes, chapter and stream metadata, and a complete decode. Changed source files, collisions and already small HD sources are skipped. The queue records each outcome. A journal protects renames of related sidecars. Do not have two jobs modifying the same media concurrently. Files in the subtitle queue wait until processed or that queue ends. Nothing in this app removes subtitles.

Hardlinked sources are read into an independent staging file. Publication replaces only the manifest's library entry. Other links keep the original bytes and metadata. The worker records no immediate savings for shared sources, since both versions occupy space until the original loses its last link. On startup the worker retries jobs previously skipped for the exact reason `Hardlinked file` and leaves other skips alone.

Oak's Compose configuration fixes the worker to 20 of 28 logical CPUs with one thread per physical core. Check CPU numbering before deploying to another host. The x265 pool size follows the container CPU set. CPU weight and nice level 12 still yield to foreground work.

With `THERMAL_CONTROL=off`, CPU and disk sensors provide telemetry only. The worker never resizes the CPU set or pauses for temperature, hardware throttle events or missing sensors. Manual pauses and storage limits remain active.

With thermal control enabled (the default when the variable is omitted), coretemp and drivetemp sensors are required. At 79°C the worker halves its CPU allowance, preferring lower-frequency cores and spreading work across L2 cache groups. After each four seconds below 76°C it expands the allowance again. At 84°C or on a new package throttle event it drops to at most two CPUs and pauses until below 75°C, with a 90-second minimum cooldown after throttling. Drive temperatures of 60°C pause work until below 57°C.

Free-space checks retain 20% of filesystem capacity plus a safety margin and the outstanding subtitle allocation. Snapshots can prevent physical savings until retired separately. The app never deletes snapshots.

Remaining time is estimated from media duration and observed wall-clock throughput, with separate recent timings for UHD and HD. During startup the current speed is provisional. Files skipped later can shorten the estimate. The status endpoint only serves a progress summary. It cannot start work or modify files.

Run the test suite with docker build --target test . on Linux. Tests create synthetic clips locally and need FFmpeg with libx265, zscale, tonemap and streamhash.
