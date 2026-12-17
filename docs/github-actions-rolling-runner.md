# GitHub Actions rolling runner

The existing direct Ubuntu runner is now configured to rotate and queue its next run. A separate watchdog checks every 15 minutes and starts it if no queued or active run exists.

## Start

Open **Actions → Direct Bot Runner → Run workflow** on the `main` branch. After the first start, the runner queues its next cycle automatically.

## GitHub Actions secrets

Required:
- `BOT_TOKEN`
- `FILONE_ACCESS_KEY`
- `FILONE_SECRET_KEY`
- `FILONE_BUCKET`
- `FILONE_ENDPOINT`

Optional, depending on your YouTube access configuration:
- `YOUTUBE_COOKIES_B64`
- `YOUTUBE_POT_PROVIDER_URL`
- `FILONE_URL_EXPIRES`

## Rotation and limitations

The bot process is given a 330-minute rotation window inside a 350-minute job limit. The next run is queued using the workflow-scoped `GITHUB_TOKEN`; the watchdog is a recovery path if a run fails before it can queue its successor.

Do not start a second polling instance with the same bot token outside this workflow. The concurrency group prevents overlapping direct-runner instances.

A rotation can interrupt a video download or upload that is still in progress at the time the runner is stopped. This design improves recovery but is not a guaranteed 24/7 service; scheduled starts can be delayed and GitHub-hosted jobs have hard time limits. YouTube and storage provider rate limits still apply.
