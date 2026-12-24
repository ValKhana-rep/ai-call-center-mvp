## Unreleased: The worker-stop test picks no health port in advance and prints why a worker ended

- `test_worker_stop.py`: the worker's health port is now chosen by the system at the bind. Before, the test picked a free
  port and released it, so another process could take it before the worker did; the worker then drained by itself and
  the first stop signal ended it at once. This is the likely cause of one red run in CI, not a proven one: that run
  printed neither the exit code nor the worker's log.
- When the worker without the drain limit exits too early, the failure now shows its exit code, its marks and its log.
