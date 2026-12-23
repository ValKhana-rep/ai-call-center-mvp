## Unreleased: MCP tests switch enable_mcp in one place, never reading a stale copy

- The Frappe tests switch System Settings `enable_mcp` only through `set_enable_mcp`. It clears this
  process's copy of the settings after the commit, so a request sent right after a switch no longer
  sees the old value (one CI run got 404 instead of 403). A root test fails if a test switches the
  setting with a direct `set_single_value` call.
