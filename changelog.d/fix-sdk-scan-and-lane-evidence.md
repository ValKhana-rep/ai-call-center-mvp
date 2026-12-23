## Unreleased: test(agent): a faster SDK scan

- **Tests.** `tests/sdk_surface.py` reads the pinned SDK's classes and emitter modules once per process, walks each scope of our own modules once and looks each name up once. One scan takes about 2 s instead of 13 s, with the same result.
- **Tests.** The scan accepts `@room.on("event")` on a function, checked as that function, and a `functools.partial` of a callback it can tell, checked by the SDK's own registration code. Other forms stay refused: an unknown event, an async function, a wrong argument count, a partial the SDK refuses (a shutdown callback needs `__code__`), and a call with star arguments.
- **Tests.** `tests/test_real_job_shutdown.py` proves that an entrypoint which raises after the shutdown callback is registered still runs that shutdown once, with every cleanup step.
