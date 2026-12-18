#!/usr/bin/env bash
# Read-only checks for the Hub HTTPS path (D-01, W1). Run before and after the owner's Serve change.
#
#   bash deploy/hub-https/check.sh --phase before|after --env <file outside the repo> [--out <report.json>]
#
# Never modifies anything: no tailscale, nginx, Frappe, Docker or service change. The only write is the
# optional --out report file. The report contains booleans, numbers and fixed codes only. It never prints
# env values, hostnames, URLs, certificate contents or response bodies.
#
# The env file is parsed strictly (KEY=VALUE, unknown keys rejected, never sourced). See hub-https.env.example.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SECURE_CONTEXT_JS="${SCRIPT_DIR}/secure-context.mjs"

usage() {
  cat <<'USAGE'
Usage: check.sh --phase before|after --env <file> [--out <report.json>]
USAGE
}

PHASE=""
ENV_FILE=""
OUT=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --phase) PHASE="${2:-}"; shift 2 ;;
    --env) ENV_FILE="${2:-}"; shift 2 ;;
    --out) OUT="${2:-}"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "check.sh: unknown argument" >&2; usage >&2; exit 2 ;;
  esac
done

[[ "$PHASE" == "before" || "$PHASE" == "after" ]] || { echo "check.sh: --phase must be before or after" >&2; exit 2; }
[[ -n "$ENV_FILE" && -r "$ENV_FILE" ]] || { echo "check.sh: --env must name a readable file" >&2; exit 2; }

# ---- strict env reader (no sourcing, unknown keys rejected, values never echoed) -------------------
ALLOWED_KEYS=(
  HUB_TAILNET_NAME ACC_HTTPS_PORT ACC_HTTPS_ORIGIN T3_HTTPS_PORT PLAIN_HTTP_PORTS WORKER_LOOPBACK_PORTS
  HTTP_SERVICES SAME_ORIGIN_PATHS SECURE_CONTEXT_ORIGIN SERVE_BEFORE_JSON OFF_TAILNET_RESULT
  UNAUTH_TAILNET_RESULT SPOOF_FORWARD_RESULT CERT_MIN_DAYS
  SITE_NAME PREVIEW_DESK_TARGET AZURE_HAVEN_PATH AZURE_HAVEN_TARGET
  WORKER_HANDOFF_PATH WORKER_HANDOFF_TARGET WORKER_HOLD_PATH WORKER_HOLD_TARGET
  WORKER_TOKEN_PATH WORKER_TOKEN_TARGET
)

is_allowed_key() {
  local k="$1" a
  for a in "${ALLOWED_KEYS[@]}"; do [[ "$a" == "$k" ]] && return 0; done
  return 1
}

load_env() {
  local file="$1" line key val n=0
  while IFS= read -r line || [[ -n "$line" ]]; do
    n=$((n + 1))
    [[ -z "$line" || "$line" =~ ^[[:space:]]*# ]] && continue
    if [[ ! "$line" =~ ^([A-Za-z_][A-Za-z0-9_]*)=(.*)$ ]]; then
      echo "check.sh: env file line ${n} is not KEY=VALUE (value not shown)" >&2
      exit 2
    fi
    key="${BASH_REMATCH[1]}"
    val="${BASH_REMATCH[2]}"
    if ! is_allowed_key "$key"; then
      echo "check.sh: env file line ${n} has an unknown key (name not shown)" >&2
      exit 2
    fi
    printf -v "CFG_${key}" '%s' "$val"
  done < "$file"
}

load_env "$ENV_FILE"

cfg() { # cfg KEY default
  local var="CFG_$1"
  if [[ -n "${!var:-}" ]]; then printf '%s' "${!var}"; else printf '%s' "${2:-}"; fi
}

ACC_PORT="$(cfg ACC_HTTPS_PORT)"
ACC_ORIGIN="$(cfg ACC_HTTPS_ORIGIN)"
T3_PORT="$(cfg T3_HTTPS_PORT 443)"
PLAIN_PORTS="$(cfg PLAIN_HTTP_PORTS)"
WORKER_PORTS="$(cfg WORKER_LOOPBACK_PORTS)"
HTTP_SERVICES="$(cfg HTTP_SERVICES)"
SAME_PATHS="$(cfg SAME_ORIGIN_PATHS)"
SC_ORIGIN="$(cfg SECURE_CONTEXT_ORIGIN)"
SERVE_BEFORE="$(cfg SERVE_BEFORE_JSON)"
OFF_TAILNET="$(cfg OFF_TAILNET_RESULT not-run)"
UNAUTH_TAILNET="$(cfg UNAUTH_TAILNET_RESULT not-run)"
SPOOF="$(cfg SPOOF_FORWARD_RESULT not-run)"
CERT_MIN="$(cfg CERT_MIN_DAYS 14)"

# ---- report plumbing (every detail is a boolean, number or fixed code) ------------------------------
CHECKS=()
FAILED=0
add_check() { # add_check <name> <true|false> [details-json-object]
  local name="$1" ok="$2" details="${3:-}"
  [[ -n "$details" ]] || details='{}'
  CHECKS+=("\"${name}\":{\"ok\":${ok},\"details\":${details}}")
  [[ "$ok" == "true" ]] || FAILED=$((FAILED + 1))
}

is_port() { [[ "$1" =~ ^[0-9]{1,5}$ ]] && (( $1 >= 1 && $1 <= 65535 )); }
is_code() { [[ "$1" =~ ^[0-9]{3}$ ]]; }

# ---- listeners ------------------------------------------------------------------------------------------
listen_addrs_for_port() { # prints the local address part of every LISTEN socket on the port
  local port="$1"
  if command -v ss >/dev/null 2>&1; then
    ss -H -ltn 2>/dev/null | awk '{print $4}'
  else
    netstat -ltn 2>/dev/null | awk 'NR>2 {print $4}'
  fi | awk -F: -v p="$port" '{ if ($NF == p) { a=$0; sub(/:[^:]*$/, "", a); print a } }'
}

is_loopback_addr() {
  case "$1" in
    127.*|'[::1]'|'::1'|localhost) return 0 ;;
    *) return 1 ;;
  esac
}

# Listener checks
check_listeners() {
  local p ok=true details="{" first=1 port
  if [[ -z "$ACC_PORT" && "$PHASE" == "after" ]]; then ok=false; fi
  if [[ -n "$ACC_PORT" ]]; then
    is_port "$ACC_PORT" || { add_check listeners false '{"acc_port_valid":false}'; return; }
    if [[ -n "$(listen_addrs_for_port "$ACC_PORT")" ]]; then
      details+="\"acc_https_listening\":true"; first=0
    else
      details+="\"acc_https_listening\":false"; first=0
      [[ "$PHASE" == "before" ]] || ok=false
    fi
  fi
  if [[ -n "$PLAIN_PORTS" ]]; then
    IFS=',' read -r -a plist <<< "$PLAIN_PORTS"
    local i=0
    for port in "${plist[@]}"; do
      is_port "$port" || { ok=false; continue; }
      i=$((i + 1))
      if [[ -n "$(listen_addrs_for_port "$port")" ]]; then
        details+=",\"plain_http_${i}_listening\":true"
      else
        details+=",\"plain_http_${i}_listening\":false"; ok=false
      fi
    done
  fi
  if [[ -n "$WORKER_PORTS" ]]; then
    IFS=',' read -r -a wlist <<< "$WORKER_PORTS"
    local j=0 addr all_loop
    for port in "${wlist[@]}"; do
      is_port "$port" || { ok=false; continue; }
      j=$((j + 1))
      all_loop=true
      local any=false
      while IFS= read -r addr; do
        [[ -n "$addr" ]] || continue
        any=true
        is_loopback_addr "$addr" || all_loop=false
      done < <(listen_addrs_for_port "$port")
      details+=",\"worker_${j}_listening\":${any},\"worker_${j}_loopback_only\":$([[ "$any" == true && "$all_loop" == true ]] && echo true || echo false)"
      # A worker port must never be exposed beyond loopback.
      [[ "$all_loop" == true ]] || ok=false
    done
  fi
  details+="}"
  add_check listeners "$ok" "$details"
}

# Tailscale serve summary: reads the JSON on stdin and prints fixed fields for one port.
serve_summary() { # serve_summary <t3 port> <acc port or ->
  node -e '
    let s = "";
    process.stdin.on("data", (d) => (s += d)).on("end", () => {
      const j = JSON.parse(s || "{}");
      const t3 = process.argv[1];
      const acc = process.argv[2];
      const af = Object.values(j.AllowFunnel || {});
      const tcp = j.TCP || {};
      const web = j.Web || {};
      const crypto = require("node:crypto");
      const t3Entries = Object.keys(web).filter((k) => k.endsWith(":" + t3)).sort().map((k) => [k.split(":").slice(-1)[0], web[k]]);
      const t3Digest = crypto.createHash("sha256").update(JSON.stringify({ tcp: tcp[t3] || null, web: t3Entries.map((e) => e[1]) })).digest("hex");
      const accHandlers = acc ? Object.keys(web).filter((k) => k.endsWith(":" + acc)).length : 0;
      process.stdout.write(JSON.stringify({
        funnelOn: af.filter(Boolean).length,
        t3Present: Boolean(tcp[t3]) || t3Entries.length > 0,
        t3Digest,
        accHandlers,
      }));
    });
  ' "$1" "$2"
}

serve_json_now() { tailscale serve status --json 2>/dev/null || printf '{}'; }

check_serve_and_funnel() {
  local now summary funnel_text funnel_off t3_match=false acc_handlers=0 funnel_on=0 t3_present=false
  now="$(serve_json_now)"
  if ! summary="$(printf '%s' "$now" | serve_summary "$T3_PORT" "${ACC_PORT:-}" 2>/dev/null)"; then
    add_check serve_status false '{"parsed":false}'
    return
  fi
  funnel_on="$(printf '%s' "$summary" | node -e 'let s="";process.stdin.on("data",d=>s+=d).on("end",()=>process.stdout.write(String(JSON.parse(s).funnelOn)))')"
  t3_present="$(printf '%s' "$summary" | node -e 'let s="";process.stdin.on("data",d=>s+=d).on("end",()=>process.stdout.write(String(JSON.parse(s).t3Present)))')"
  acc_handlers="$(printf '%s' "$summary" | node -e 'let s="";process.stdin.on("data",d=>s+=d).on("end",()=>process.stdout.write(String(JSON.parse(s).accHandlers)))')"
  local digest_now
  digest_now="$(printf '%s' "$summary" | node -e 'let s="";process.stdin.on("data",d=>s+=d).on("end",()=>process.stdout.write(JSON.parse(s).t3Digest))')"

  funnel_text="$(tailscale funnel status 2>/dev/null || true)"
  funnel_off=true
  if printf '%s' "$funnel_text" | grep -qi 'funnel on'; then funnel_off=false; fi
  [[ "$funnel_on" == "0" ]] || funnel_off=false
  local funnel_ok="$funnel_off"

  local t3_ok=true
  if [[ "$PHASE" == "after" && -n "$SERVE_BEFORE" ]]; then
    if [[ -r "$SERVE_BEFORE" ]]; then
      local before_summary before_digest
      before_summary="$(serve_summary "$T3_PORT" "" < "$SERVE_BEFORE" 2>/dev/null || true)"
      before_digest="$(printf '%s' "$before_summary" | node -e 'let s="";process.stdin.on("data",d=>s+=d).on("end",()=>{try{process.stdout.write(JSON.parse(s).t3Digest)}catch{process.stdout.write("")}})')"
      if [[ -n "$before_digest" && "$before_digest" == "$digest_now" ]]; then t3_match=true; else t3_ok=false; fi
    else
      t3_ok=false
    fi
  else
    t3_match="n/a-before"
  fi

  local acc_ok=true
  if [[ "$PHASE" == "after" && -n "$ACC_PORT" ]]; then
    [[ "$acc_handlers" -gt 0 ]] || acc_ok=false
  fi

  add_check funnel_off "$funnel_ok" "{\"funnel_off\":${funnel_off},\"funnel_enabled_handlers\":${funnel_on}}"
  add_check t3_443_unchanged "$t3_ok" "{\"t3_443_present\":${t3_present},\"matches_before_snapshot\":\"${t3_match}\"}"
  add_check acc_serve_handlers "$acc_ok" "{\"acc_port_handlers\":${acc_handlers}}"
}

# Certificate expiry on the HTTPS origin (name only, never the certificate text)
check_certificate() {
  [[ -n "$ACC_ORIGIN" && -n "$ACC_PORT" ]] || { add_check certificate false '{"configured":false}'; return; }
  local host="${ACC_ORIGIN#https://}"
  host="${host%%/*}"
  host="${host%%:*}"
  local cert="" end_epoch=0 now days=-1 dns_count=0 covers=false
  cert="$(echo | timeout 10 openssl s_client -connect "${host}:${ACC_PORT}" -servername "$host" 2>/dev/null | openssl x509 2>/dev/null || true)"
  if [[ -n "$cert" ]]; then
    local end
    end="$(printf '%s\n' "$cert" | openssl x509 -noout -enddate 2>/dev/null | cut -d= -f2-)"
    end_epoch="$(date -d "$end" +%s 2>/dev/null || echo 0)"
    now="$(date +%s)"
    (( end_epoch > 0 )) && days=$(( (end_epoch - now) / 86400 ))
    local san
    san="$(printf '%s\n' "$cert" | openssl x509 -noout -ext subjectAltName 2>/dev/null || true)"
    dns_count="$(printf '%s' "$san" | grep -o 'DNS:' | wc -l | tr -d ' ')"
    if printf '%s' "$san" | grep -qF "DNS:${host}"; then covers=true; fi
  fi
  local ok=false
  if (( days >= CERT_MIN )) && [[ "$covers" == true && "$dns_count" == "1" ]]; then ok=true; fi
  add_check certificate "$ok" "{\"days_remaining\":${days},\"minimum_days\":${CERT_MIN},\"covers_hub_name_only\":$([[ "$covers" == true && "$dns_count" == "1" ]] && echo true || echo false)}"
}

# Service HTTP status (code only)
check_services() {
  local entry name url code details="{" first=1 ok=true
  [[ -n "$HTTP_SERVICES" ]] || { add_check services false '{"configured":false}'; return; }
  IFS=',' read -r -a entries <<< "$HTTP_SERVICES"
  for entry in "${entries[@]}"; do
    name="${entry%%|*}"
    url="${entry#*|}"
    if [[ ! "$name" =~ ^[A-Za-z0-9_-]+$ || "$url" == "$entry" ]]; then ok=false; continue; fi
    code="$(curl -sS -o /dev/null -w '%{http_code}' --max-time 10 "$url" 2>/dev/null)" || code="000"
    is_code "$code" || code="000"
    (( first )) || details+=","
    first=0
    details+="\"${name}\":${code}"
    # A service is healthy when it answers at all and does not return a server error.
    if [[ "$code" == "000" || "$code" =~ ^5 ]]; then ok=false; fi
  done
  details+="}"
  add_check services "$ok" "$details"
}

# Same-origin proxy paths reach the worker, not 404 or gateway errors
check_same_origin_paths() {
  [[ -n "$SAME_PATHS" && -n "$ACC_ORIGIN" ]] || { [[ "$PHASE" == "before" ]] && add_check same_origin_paths true '{"configured":false}' || add_check same_origin_paths false '{"configured":false}'; return; }
  IFS=',' read -r -a paths <<< "$SAME_PATHS"
  local p code ok=true details="{" first=1 i=0
  for p in "${paths[@]}"; do
    i=$((i + 1))
    code="$(curl -sS -o /dev/null -w '%{http_code}' --max-time 10 "${ACC_ORIGIN}${p}" 2>/dev/null)" || code="000"
    is_code "$code" || code="000"
    (( first )) || details+=","
    first=0
    details+="\"path_${i}\":${code}"
    case "$code" in
      000|404|502|503|504) ok=false ;;
    esac
  done
  details+="}"
  add_check same_origin_paths "$ok" "$details"
}

# socket.io realtime handshake over the HTTPS origin (EIO=4 polling; body is never printed)
check_socketio() {
  [[ -n "$ACC_ORIGIN" ]] || { add_check socketio_https false '{"configured":false}'; return; }
  local body ok=false
  body="$(curl -sS --max-time 10 "${ACC_ORIGIN}/socket.io/?EIO=4&transport=polling" 2>/dev/null || true)"
  if [[ "$body" == 0\{* && "$body" == *'"sid"'* && "$body" == *'"pingInterval"'* ]]; then ok=true; fi
  add_check socketio_https "$ok" "{\"handshake_ok\":${ok}}"
}

# Secure context and microphone in Chromium, through secure-context.mjs (booleans only)
check_secure_context() {
  if [[ -z "$SC_ORIGIN" ]]; then
    # Not configured: informational before the change, a failure after it (the browser check is required then).
    local skip_ok=false
    [[ "$PHASE" == "before" ]] && skip_ok=true
    add_check secure_context_browser "$skip_ok" '{"ran":false}'
    return
  fi
  local out="" rc=0
  out="$(node "$SECURE_CONTEXT_JS" "$SC_ORIGIN" 2>/dev/null)" || rc=$?
  local sec gum
  sec="$(printf '%s' "$out" | grep -o '"isSecureContext":[a-z]*' | cut -d: -f2 || true)"
  gum="$(printf '%s' "$out" | grep -o '"getUserMedia":[a-z]*' | cut -d: -f2 || true)"
  sec="${sec:-false}"; gum="${gum:-false}"
  local ok=false
  if [[ "$rc" == "0" && "$sec" == "true" && "$gum" == "true" ]]; then ok=true; fi
  # Before the change the origin is plain HTTP, so an insecure result is the expected baseline.
  if [[ "$PHASE" == "before" ]]; then ok=true; fi
  add_check secure_context_browser "$ok" "{\"ran\":true,\"isSecureContext\":${sec},\"getUserMedia\":${gum},\"exit_code_zero\":$([[ "$rc" == "0" ]] && echo true || echo false)}"
}

# Owner-run probes: the script records them and fails the after phase unless they pass.
check_owner_probe() { # check_owner_probe <name> <value>
  local name="$1" value="$2" ok=false
  case "$value" in
    pass) ok=true ;;
    fail|not-run) ok=false ;;
    *) ok=false ;;
  esac
  if [[ "$PHASE" == "before" ]]; then ok=true; fi
  add_check "$name" "$ok" "{\"result\":\"$( [[ "$value" == pass || "$value" == fail || "$value" == not-run ]] && echo "$value" || echo invalid )\"}"
}

# ---- run ------------------------------------------------------------------------------------------------
if [[ -n "$ACC_PORT" ]] && ! is_port "$ACC_PORT"; then
  echo "check.sh: ACC_HTTPS_PORT is not a valid port" >&2
  exit 2
fi

check_listeners
check_serve_and_funnel
check_certificate
check_services
check_same_origin_paths
check_socketio
check_secure_context
check_owner_probe off_tailnet_probe "$OFF_TAILNET"
check_owner_probe unauthorised_tailnet_probe "$UNAUTH_TAILNET"
check_owner_probe spoofed_forwarding_probe "$SPOOF"

OVERALL=true
(( FAILED == 0 )) || OVERALL=false
GENERATED="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
JOINED="$(IFS=,; printf '%s' "${CHECKS[*]}")"
REPORT="{\"phase\":\"${PHASE}\",\"generated_at\":\"${GENERATED}\",\"overall_ok\":${OVERALL},\"failed_checks\":${FAILED},\"checks\":{${JOINED}}}"

if [[ -n "$OUT" ]]; then
  umask 077
  printf '%s\n' "$REPORT" > "$OUT"
else
  printf '%s\n' "$REPORT"
fi

[[ "$OVERALL" == "true" ]] || exit 1
