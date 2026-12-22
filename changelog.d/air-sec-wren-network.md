## Unreleased: deploy: Wren sidecar on its own network

- The Demo Wren sidecar joins only a dedicated `wren_edge` network (`acc_wren_demo_edge`), no longer the Frappe default network. The network is not internal, so the sidecar keeps outbound access to the Anthropic API.
- A new overlay, `deploy/compose/compose.wren-frontend.yaml`, creates that network and attaches only the Frappe frontend to it, so nginx reaches the sidecar by service name. No other Frappe service shares it.
- `deploy/refresh.sh` includes the overlay in every compose call when the file is present. `deploy/README.md` section 13 gives the start order, the frontend recreate and a verify step.
- `tests/test_wren_sidecar_deploy.py` and `tests/test_deploy_refresh.py` assert the new network layout.
