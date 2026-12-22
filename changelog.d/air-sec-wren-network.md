## Unreleased: deploy: Wren sidecar on its own network

- The Demo Wren sidecar joins only a dedicated `wren_edge` network, no longer the Frappe default network. The network is not internal, so the sidecar keeps outbound access to the Anthropic API.
- A new overlay, `deploy/compose/compose.wren-frontend.yaml`, creates that network and attaches only the Frappe frontend to it, so nginx reaches the sidecar by service name. No other Frappe service shares it.
- The overlay belongs to the Demo `dc.sh` file list only; no script adds it because the file exists. `create-site.sh` builds its own list and takes it only with `WREN_FRONTEND_OVERLAY=1`. `WREN_DEMO_EDGE_NETWORK` is required and has no default. `deploy/README.md` section 13 gives the wrapper change, the start order, the frontend recreate and a verify step.
- `tests/test_wren_sidecar_deploy.py`, `tests/test_deploy_refresh.py` and `tests/test_flow_cutover_script.py` assert the new layout.
