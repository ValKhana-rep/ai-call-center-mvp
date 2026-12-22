## Unreleased: the server accepts the call end reason `provider_error`

- The `call.ended` lifecycle event accepts `provider_error` as a reason, so the worker can send it once it is released. Until then nothing sends it, and an unknown reason is still refused.
