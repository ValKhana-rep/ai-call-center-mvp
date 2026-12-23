## Unreleased: the hold keep-alive reaches the voice provider on every push

- While a caller is on hold, the worker sends a 50 ms silent frame every 20 seconds instead of a
  10 ms one. The Google plugin sends audio in full 50 ms chunks only, so just one push in five
  reached the provider, up to 100 seconds apart, close to its 120-second limit.
