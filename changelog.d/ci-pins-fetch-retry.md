## Unreleased: Retry pinned-source fetches on network failures

- `deploy/lib/pins.py` retries a failed network `git fetch` of a pinned source up to 4 attempts,
  waiting 5, 15 and 45 seconds between attempts. Each failed attempt prints one line to stderr with
  the source name, the attempt number, the git exit code and the next wait. The last error is raised
  unchanged.
- A SHA or working-tree mismatch still fails at once with no retry, and the checkout and
  verification steps still run once after a successful fetch.
