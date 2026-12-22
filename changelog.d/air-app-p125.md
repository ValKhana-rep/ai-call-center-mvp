## Unreleased: Flow audit runs after the pilot step (P-125)

- The Flow controls audit (`assert_flow_controls`) runs after the pilot step (`ensure_pilot_config`) and before the
  Insights check. A migrate no longer logs "ACC Flow controls: review required after migrate" for the built-in Flow
  Assistant that the pilot step switches off. A real finding (an enabled agent outside the allowed set) is still logged.
