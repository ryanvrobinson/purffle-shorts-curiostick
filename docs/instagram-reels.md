# Instagram Reels publishing

The three GitHub Actions slot workflows can optionally publish each generated
video to Instagram Reels as well as schedule it on YouTube. Instagram is
disabled by default. No real Reel has been published as part of development;
do not enable the workflow variable until a separate test account and a manual
test have been verified.

## Requirements

- An Instagram professional (Business or Creator) account linked to a Facebook
  Page, with the required publishing access and Page task.
- A Meta app configured for the Instagram Graph API with Facebook Login, and
  an access token that grants `instagram_basic`,
  `instagram_content_publish`, `pages_read_engagement`, and `pages_show_list`.
  Meta may require app review, business verification, or Page Publishing
  Authorization (PPA), depending on the app and account.
- A public HTTPS video host reachable by Meta. Cloudinary is the default and
  avoids requiring a Cloudflare account or payment method. Its signed Upload
  API uses the standard endpoint, which accepts files up to 100 MB. Larger
  videos need R2 or a reduced video size.

The publisher validates the account, permissions, Page access, token expiry,
publishing quota, video dimensions and duration, and hosted URL. It creates a
Reel container, polls processing status, then calls `media_publish`.

## Configuration

### Cloudinary (default; no R2 required)

Create a Cloudinary account and set these environment variables locally, or
add them as GitHub Actions repository **secrets**:

- `CLOUDINARY_CLOUD_NAME`
- `CLOUDINARY_API_KEY`
- `CLOUDINARY_API_SECRET`

Cloudinary free-plan quotas and terms can change; confirm the current limits in
the Cloudinary dashboard. Uploads are signed server-side; never put the API
secret in source code or a workflow variable.

### Meta

Set these as environment variables locally, or GitHub Actions repository
**secrets**:

- `INSTAGRAM_APP_ID`
- `INSTAGRAM_APP_SECRET`
- `INSTAGRAM_ACCESS_TOKEN`
- `INSTAGRAM_USER_ID` (optional account-ID pin)

Set the GitHub Actions repository **variable**
`INSTAGRAM_EXPECTED_USERNAME` to the exact professional account username
(default: `curiostickfacts`). Optionally set `INSTAGRAM_VIDEO_HOST` to `r2` only
if the existing R2 bucket, credentials, and public HTTPS URL are configured.
The default is `cloudinary`.

Before any publishing, use `python -m purffle_shorts instagram doctor` to run
read-only readiness checks. A successful readiness check cannot confirm
PPA; check Meta Business Suite directly if Meta requires it.

## Scheduling, retries, and safe testing

Meta does not offer a `publish_at` field for Reels through this API. The
automation therefore waits until the intended slot before `media_publish`;
it never intentionally publishes early. If the target is more than 45 minutes
away once the container is ready, the run stops with the ready container saved
for recovery rather than occupying a GitHub runner indefinitely. A GitHub
Actions retry resumes the saved container and does not re-upload or re-schedule
the YouTube video. If retrying on a later day, manually dispatch the matching
slot workflow with the original IST `date`. The Reel may be late if GitHub
starts or retries after the target; exact-time delivery cannot be guaranteed.

For a safe first Reel:

1. Use a dedicated test Instagram professional account linked to a test
   Facebook Page, and verify its Meta app access and permissions. Do not use
   the production account for the first post.
2. Add the Meta and Cloudinary values above to GitHub Actions secrets and set
   `INSTAGRAM_EXPECTED_USERNAME` to the test account. Leave
   `INSTAGRAM_ENABLED` unset or `false`.
3. After reviewing the workflow diff and confirming the workflow uses test
   YouTube credentials (or approving the existing YouTube channel being
   scheduled), manually dispatch exactly one matching slot workflow with
   `publish: true`, `instagram: true`, and the chosen IST `date`. This performs
   real publication; a dry run will not publish either platform.
4. Verify the Reel in the test account and the run summary. Keep Instagram
   disabled if the test fails; inspect the saved slot state and retry the same
   workflow with the original date only after fixing the reported blocker.
5. Only after a successful test Reel, decide whether to set the repository
   variable `INSTAGRAM_ENABLED=true` for the daily slot workflows.

YouTube retains its existing private-upload/future-`publishAt` schedule.
Instagram publication is a separate API operation and may be late if the
workflow or retry starts after the target slot.

Official references:

- [Cloudinary signed uploads](https://cloudinary.com/documentation/upload_images#authenticated_requests)
- [Cloudinary upload size limits](https://cloudinary.com/documentation/upload_images#file_size_limits)
- [Cloudinary pricing](https://cloudinary.com/pricing)
- [Meta Instagram content publishing](https://developers.facebook.com/docs/instagram-platform/instagram-graph-api/content-publishing/)
