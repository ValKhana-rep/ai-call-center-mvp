## Unreleased: Acceptance tests use a placeholder tailnet address

- One real Hub address is replaced with a placeholder (`100.64.0.1`) in the acceptance tests (`tests/test_acceptance_gate_a.py`). Range test values are kept, including those in `tests/test_acceptance_config.py`. Test behaviour is unchanged.
