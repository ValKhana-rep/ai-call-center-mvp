## Unreleased: harness keeps the guest's final call state (P-308)

- The voice harness no longer loses a call panel's last state (for example the guest's "ended") when
  the run ends between two 50 ms samples. The end-of-run flush now takes one sample of the call
  panels and reads the recorded states in the same page call, so a change is logged even when the
  sampler has not reached it yet.
- Overlapping monitor polls and flushes run one after another, so an entry is logged once and none is
  skipped.
- New hermetic tests (test/panel-flush.test.mjs) cover the delayed-sampler case, the staff panel, the
  no-change and already-sampled cases, the recorder cap and overflow flag, and a page without the
  recorder. They run in plain node, without Chrome.
