#!/usr/bin/env bash
# Read-only checks for the Hub HTTPS path (D-01, W1). Run before and after the owner's Serve change.
#
#   bash deploy/hub-https/check.sh --phase before|after --env <file outside the repo> [--out <report.json>]
#   bash deploy/hub-https/check.sh --env <file outside the repo> --print-key NAME
#
# Never modifies anything: no tailscale, nginx, Frappe, Docker or service change. The only write is the
# optional --out report file. The report contains booleans, numbers, fixed codes and ordinal keys only. It
# never prints env values, hostnames, URLs, certificate contents or response bodies.
#
# --print-key prints the value of ONE allowed key so the runbook can read config without sourcing the file.
#
# The env file is parsed strictly (KEY=VALUE, unknown keys rejected, never sourced). See hub-https.env.example.
# Invalid numeric or port configuration exits 2 before any check runs. Failed reads fail closed.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SECURE_CONTEXT_JS="${SCRIPT_DIR}/secure-context.mjs"

usage() {
  cat <<'USAGE'
Usage: check.sh --phase before|after --env <file> [--out <report.json>]
       check.sh --env <file> --print-key NAME
USAGE
}

die() { echo "check.sh: $1" >&2; exit 2; }

PHASE=""
ENV_FILE=""
OUT=""
PRINT_KEY=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --phase) PHASE="${2:-}"; shift 2 ;;
    --env) ENV_FILE="${2:-}"; shift 2 ;;
    --out) OUT="${2:-}"; shift 2 ;;
    --print-key) PRINT_KEY="${2:-}"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "check.sh: unknown argument" >&2; usage >&2; exit 2 ;;
  esac
done

if [[ -z "$PRINT_KEY" ]]; then
  [[ "$PHASE" == "before" || "$PHASE" == "after" ]] || { echo "check.sh: --phase must be before or after" >&2; exit 2; }
fi
[[ -n "$ENV_FILE" && -r "$ENV_FILE" ]] || { echo "check.sh: --env must name a readable file" >&2; exit 2; }

# ---- strict env reader (no sourcing, unknown keys rejected, values never echoed) -------------------
ALLOWED_KEYS=(
  HUB_TAILNET_NAME ACC_HTTPS_PORT ACC_HTTPS_ORIGIN T3_HTTPS_PORT PLAIN_HTTP_PORTS WORKER_LOOPBACK_PORTS
  HTTP_SERVICES SAME_ORIGIN_PATHS SECURE_CONTEXT_DESK_URL SECURE_CONTEXT_WEBSITE_URL SERVE_BEFORE_JSON
  OFF_TAILNET_RESULT UNAUTH_TAILNET_RESULT SPOOF_FORWARD_RESULT CERT_MIN_DAYS NGINX_LIVE_CONF_FILE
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

if [[ -n "$PRINT_KEY" ]]; then
  is_allowed_key "$PRINT_KEY" || die "--print-key names an unknown key"
  cfg "$PRINT_KEY"
  printf '\n'
  exit 0
fi

ACC_PORT="$(cfg ACC_HTTPS_PORT)"
ACC_ORIGIN="$(cfg ACC_HTTPS_ORIGIN)"
HUB_NAME="$(cfg HUB_TAILNET_NAME)"
T3_PORT="$(cfg T3_HTTPS_PORT 443)"
PLAIN_PORTS="$(cfg PLAIN_HTTP_PORTS)"
WORKER_PORTS="$(cfg WORKER_LOOPBACK_PORTS)"
HTTP_SERVICES="$(cfg HTTP_SERVICES)"
SAME_PATHS="$(cfg SAME_ORIGIN_PATHS)"
SC_DESK="$(cfg SECURE_CONTEXT_DESK_URL)"
SC_WEB="$(cfg SECURE_CONTEXT_WEBSITE_URL)"
SERVE_BEFORE="$(cfg SERVE_BEFORE_JSON)"
OFF_TAILNET="$(cfg OFF_TAILNET_RESULT not-run)"
UNAUTH_TAILNET="$(cfg UNAUTH_TAILNET_RESULT not-run)"
SPOOF="$(cfg SPOOF_FORWARD_RESULT not-run)"
CERT_MIN="$(cfg CERT_MIN_DAYS 14)"
NGINX_CONF="$(cfg NGINX_LIVE_CONF_FILE)"

# ---- configuration validation (exit 2, values never echoed) ----------------------------------------
is_port() { [[ "$1" =~ ^[0-9]{1,5}$ ]] && (( 10#$1 >= 1 && 10#$1 <= 65535 )); }
is_code() { [[ "$1" =~ ^[0-9]{3}$ ]]; }

is_port "$T3_PORT" || die "T3_HTTPS_PORT is not a valid port"
[[ "$CERT_MIN" =~ ^[0-9]{1,3}$ ]] || die "CERT_MIN_DAYS must be a whole number of days"
if [[ -n "$ACC_PORT" ]]; then
  is_port "$ACC_PORT" || die "ACC_HTTPS_PORT is not a valid port"
  if (( 10#$ACC_PORT == 443 || 10#$ACC_PORT == 10#$T3_PORT )); then
    die "ACC_HTTPS_PORT must not be 443 or the T3 port"
  fi
fi
validate_port_list() { # validate_port_list <name> <comma list>
  local name="$1" list="$2" p
  local -a ports=()
  [[ -n "$list" ]] || return 0
  IFS=',' read -r -a ports <<< "$list"
  for p in "${ports[@]}"; do is_port "$p" || die "${name} contains an invalid port"; done
  return 0
}
validate_port_list PLAIN_HTTP_PORTS "$PLAIN_PORTS"
validate_port_list WORKER_LOOPBACK_PORTS "$WORKER_PORTS"

# ---- report plumbing (every detail is a boolean, number, fixed code or ordinal key) ----------------
CHECKS=()
FAILED=0
add_check() { # add_check <name> <true|false> [details-json-object]
  local name="$1" ok="$2" details="${3:-}"
  [[ -n "$details" ]] || details='{}'
  CHECKS+=("\"${name}\":{\"ok\":${ok},\"details\":${details}}")
  [[ "$ok" == "true" ]] || FAILED=$((FAILED + 1))
}
b() { if [[ "$1" == true ]]; then printf 'true'; else printf 'false'; fi; }
join_fields() { local IFS=,; printf '%s' "$*"; }

# http_code <url>: prints the HTTP status, or 000 when unreachable or the URL is not http(s). Never fails.
http_code() {
  local url="$1" code=""
  if [[ "$url" != http://* && "$url" != https://* ]]; then printf '000'; return 0; fi
  code="$(curl -q -sS -o /dev/null -w '%{http_code}' --max-time 10 -- "$url" 2>/dev/null || true)"
  if is_code "$code"; then printf '%s' "$code"; else printf '000'; fi
}

# http_body <url>: prints the response body (socket.io handshake only), or nothing. Never fails.
http_body() {
  local url="$1"
  if [[ "$url" != http://* && "$url" != https://* ]]; then return 0; fi
  curl -q -sS --max-time 10 -- "$url" 2>/dev/null || true
}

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

# True when the ACC HTTPS port is configured and something is listening on it.
acc_origin_active() {
  [[ -n "$ACC_PORT" ]] && is_port "$ACC_PORT" && [[ -n "$(listen_addrs_for_port "$ACC_PORT")" ]]
}

# Before the change (and on rollback verification) the ACC origin is expected to be absent, so the
# origin-dependent checks are skipped there. The after phase always runs them.
skip_if_acc_inactive() { # skip_if_acc_inactive <check name>; returns 0 when the check was recorded as skipped
  local name="$1"
  if [[ "$PHASE" == "before" ]] && ! acc_origin_active; then
    add_check "$name" true '{"skipped":true,"phase":"before"}'
    return 0
  fi
  return 1
}

# san_has_dns <openssl SAN text> <host>: exact DNS entry match, so "DNS:host.evil" never matches "host".
san_has_dns() {
  printf '%s' "$1" | tr ', ' '\n\n' | grep -xF "DNS:$2" >/dev/null
}

# valid_mount_path <path>: "/" or /segment[/segment]*, no trailing slash, no empty or dot segments.
valid_mount_path() {
  local re='^/[A-Za-z0-9._~-]+(/[A-Za-z0-9._~-]+)*$'
  [[ "$1" == "/" ]] && return 0
  [[ "$1" =~ $re ]] || return 1
  [[ "/$1/" != *"/./"* && "/$1/" != *"/../"* ]]
}

check_listeners() {
  local ok=true port i=0 j=0 addr all_loop any loopback
  local -a fields=()
  local -a plist=() wlist=()
  if [[ -n "$ACC_PORT" ]]; then
    if [[ -n "$(listen_addrs_for_port "$ACC_PORT")" ]]; then
      fields+=('"acc_https_listening":true')
      [[ "$PHASE" == "after" ]] || ok=false
    else
      fields+=('"acc_https_listening":false')
      [[ "$PHASE" == "before" ]] || ok=false
    fi
  elif [[ "$PHASE" == "after" ]]; then
    ok=false
  fi
  if [[ -n "$PLAIN_PORTS" ]]; then
    IFS=',' read -r -a plist <<< "$PLAIN_PORTS"
    for port in "${plist[@]}"; do
      i=$((i + 1))
      if [[ -n "$(listen_addrs_for_port "$port")" ]]; then
        fields+=("\"plain_http_${i}_listening\":true")
      else
        fields+=("\"plain_http_${i}_listening\":false")
        ok=false
      fi
    done
  fi
  if [[ -n "$WORKER_PORTS" ]]; then
    IFS=',' read -r -a wlist <<< "$WORKER_PORTS"
    for port in "${wlist[@]}"; do
      j=$((j + 1))
      all_loop=true
      any=false
      while IFS= read -r addr; do
        [[ -n "$addr" ]] || continue
        any=true
        is_loopback_addr "$addr" || all_loop=false
      done < <(listen_addrs_for_port "$port")
      loopback=false
      if [[ "$any" == true && "$all_loop" == true ]]; then loopback=true; fi
      fields+=("\"worker_${j}_listening\":${any}" "\"worker_${j}_loopback_only\":${loopback}")
      # A worker port must never be exposed beyond loopback.
      [[ "$all_loop" == true ]] || ok=false
    done
  fi
  add_check listeners "$ok" "{$(join_fields "${fields[@]}")}"
}

# ---- ACC plan: the port, origin and mount paths the runbook is about to use -----------------------
check_acc_plan() {
  if [[ -z "$ACC_PORT" ]]; then
    local skipped=false
    if [[ "$PHASE" == "before" ]]; then skipped=true; fi
    add_check acc_plan "$skipped" '{"configured":false}'
    return 0
  fi
  local origin_ok=false paths_ok=true distinct_ok=true targets_ok=true t p
  local re_target='^http://(127\.0\.0\.1|localhost):[0-9]{1,5}/?$'
  if [[ -n "$HUB_NAME" && "$ACC_ORIGIN" == "https://${HUB_NAME}:${ACC_PORT}" ]]; then origin_ok=true; fi
  local -a paths=("/" "$(cfg AZURE_HAVEN_PATH)" "$(cfg WORKER_HANDOFF_PATH)" "$(cfg WORKER_HOLD_PATH)" "$(cfg WORKER_TOKEN_PATH)")
  for p in "${paths[@]}"; do
    valid_mount_path "$p" || paths_ok=false
  done
  if [[ -n "$(printf '%s\n' "${paths[@]}" | sort | uniq -d | tr -d '\n')" ]]; then distinct_ok=false; fi
  local -a targets=("$(cfg PREVIEW_DESK_TARGET)" "$(cfg AZURE_HAVEN_TARGET)" "$(cfg WORKER_HANDOFF_TARGET)" "$(cfg WORKER_HOLD_TARGET)" "$(cfg WORKER_TOKEN_TARGET)")
  for t in "${targets[@]}"; do
    [[ "$t" =~ $re_target ]] || targets_ok=false
  done
  local ok=true
  for t in "$origin_ok" "$paths_ok" "$distinct_ok" "$targets_ok"; do [[ "$t" == true ]] || ok=false; done
  add_check acc_plan "$ok" "{\"origin_matches_hub\":$(b "$origin_ok"),\"mount_paths_valid\":$(b "$paths_ok"),\"mount_paths_distinct\":$(b "$distinct_ok"),\"targets_loopback\":$(b "$targets_ok")}"
}

# ---- Serve and Funnel (fail closed: unreadable status means failed checks) -------------------------
# The node script reads the Serve status JSON on stdin. Keys include the hostname, so a handler under a
# different hostname changes the digest and the mount map. Arguments: <t3 port> <acc port or ""> <hub name> <expected mounts>.
SERVE_SUMMARY_JS='
let s = "";
process.stdin.on("data", (d) => (s += d)).on("end", () => {
  const j = JSON.parse(s);
  if (!j || typeof j !== "object" || Array.isArray(j)) throw new Error("serve status is not an object");
  const [t3, acc, hub, expectedText] = process.argv.slice(1);
  const web = j.Web || {};
  const tcp = j.TCP || {};
  const crypto = require("node:crypto");
  const t3Keys = Object.keys(web).filter((k) => k.endsWith(":" + t3)).sort();
  const t3Digest = crypto.createHash("sha256")
    .update(JSON.stringify({ tcp: tcp[t3] || null, web: t3Keys.map((k) => [k, web[k]]) }))
    .digest("hex");
  const accKeys = acc ? Object.keys(web).filter((k) => k.endsWith(":" + acc)) : [];
  const actual = [];
  for (const k of accKeys) {
    for (const [p, h] of Object.entries((web[k] && web[k].Handlers) || {})) actual.push(p + " " + (h && h.Proxy));
  }
  const expected = (expectedText || "").split("\n").filter(Boolean);
  const exactKeys = accKeys.every((k) => acc && hub && k === hub + ":" + acc);
  const sameMounts = JSON.stringify(actual.sort()) === JSON.stringify(expected.sort());
  const af = Object.values(j.AllowFunnel || {});
  const out = {
    funnelOn: af.filter(Boolean).length,
    t3Present: Boolean(tcp[t3]) || t3Keys.length > 0,
    t3Digest,
    accHandlers: accKeys.length,
    accMountsMatch: exactKeys && sameMounts,
  };
  process.stdout.write(Object.entries(out).map(([k, v]) => k + "=" + v).join("\n") + "\n");
});
'

# MSYS2_ARG_CONV_EXCL stops Git Bash from rewriting the expected "/path" arguments into Windows paths.
serve_summary() { MSYS2_ARG_CONV_EXCL='*' node -e "$SERVE_SUMMARY_JS" "$@"; }
field() { printf '%s\n' "$1" | sed -n "s/^$2=//p"; }

# Expected ACC mounts as "path target" lines, from the env. Used in the after phase only.
expected_acc_mounts() {
  printf '/ %s\n' "$(cfg PREVIEW_DESK_TARGET)"
  printf '%s %s\n' "$(cfg AZURE_HAVEN_PATH)" "$(cfg AZURE_HAVEN_TARGET)"
  printf '%s %s\n' "$(cfg WORKER_HANDOFF_PATH)" "$(cfg WORKER_HANDOFF_TARGET)"
  printf '%s %s\n' "$(cfg WORKER_HOLD_PATH)" "$(cfg WORKER_HOLD_TARGET)"
  printf '%s %s\n' "$(cfg WORKER_TOKEN_PATH)" "$(cfg WORKER_TOKEN_TARGET)"
}

check_serve_and_funnel() {
  local now="" summary="" serve_ok=false expected="" digest_now="" t3_present=false
  local acc_handlers=0 mounts_match=false funnel_text="" funnel_rc=0 funnel_on=-1 funnel_off=false
  local t3_ok=false t3_match="" mt="" before_summary="" before_digest="" acc_ok=false
  if [[ "$PHASE" == "after" ]]; then expected="$(expected_acc_mounts)"; fi

  if now="$(tailscale serve status --json 2>/dev/null)" \
     && summary="$(printf '%s' "$now" | serve_summary "$T3_PORT" "${ACC_PORT:-}" "$HUB_NAME" "$expected" 2>/dev/null)"; then
    serve_ok=true
  fi
  add_check serve_status "$serve_ok" "{\"parsed\":${serve_ok}}"
  if [[ "$serve_ok" == true ]]; then
    funnel_on="$(field "$summary" funnelOn)"
    digest_now="$(field "$summary" t3Digest)"
    t3_present="$(field "$summary" t3Present)"
    acc_handlers="$(field "$summary" accHandlers)"
    mounts_match="$(field "$summary" accMountsMatch)"
  fi

  # Funnel: only a successful status read with no funnel handler and no "funnel on" text counts as off.
  funnel_text="$(tailscale funnel status 2>/dev/null)" || funnel_rc=$?
  if [[ "$serve_ok" == true && "$funnel_rc" == 0 && "$funnel_on" == "0" ]] && ! grep -qi 'funnel on' <<< "$funnel_text"; then
    funnel_off=true
  fi
  add_check funnel_off "$funnel_off" "{\"funnel_off\":${funnel_off},\"funnel_enabled_handlers\":${funnel_on}}"

  # 443 (T3 Code): the full key, hostname included, and the handler must match the before snapshot.
  if [[ "$PHASE" == "before" ]]; then
    t3_ok="$serve_ok"
    t3_match="n/a-before"
  elif [[ -z "$SERVE_BEFORE" || ! -r "$SERVE_BEFORE" ]]; then
    t3_ok=false
    t3_match="missing-before-snapshot"
  elif [[ "$serve_ok" != true ]]; then
    t3_ok=false
    t3_match="serve-unreadable"
  else
    before_summary="$(serve_summary "$T3_PORT" "" "" "" < "$SERVE_BEFORE" 2>/dev/null)" || before_summary=""
    before_digest="$(field "$before_summary" t3Digest)"
    if [[ -n "$before_digest" && "$before_digest" == "$digest_now" ]]; then
      t3_ok=true
      t3_match=true
    else
      t3_ok=false
      t3_match=false
    fi
  fi
  case "$t3_match" in
    true|false) mt="$t3_match" ;;
    *) mt="\"${t3_match}\"" ;;
  esac
  add_check t3_443_unchanged "$t3_ok" "{\"t3_443_present\":${t3_present},\"matches_before_snapshot\":${mt}}"

  # ACC port: before the change it must have no Serve handler; after the change its mount map must equal the env.
  if [[ "$PHASE" == "before" ]]; then
    if [[ "$serve_ok" == true && "$acc_handlers" == "0" ]]; then acc_ok=true; fi
  else
    if [[ "$serve_ok" == true && -n "$ACC_PORT" && "$mounts_match" == true ]]; then acc_ok=true; fi
  fi
  add_check acc_serve_handlers "$acc_ok" "{\"acc_port_handlers\":${acc_handlers},\"mounts_match_env\":$(b "$mounts_match")}"
}

# ---- certificate ------------------------------------------------------------------------------------------
check_certificate() {
  skip_if_acc_inactive certificate && return 0
  if [[ -z "$ACC_ORIGIN" || -z "$ACC_PORT" ]]; then
    add_check certificate false '{"configured":false}'
    return 0
  fi
  local host="${ACC_ORIGIN#https://}"
  host="${host%%/*}"
  host="${host%%:*}"
  local cert="" end="" end_epoch=0 now="" days=-1 dns_count=0 covers=false meets=false single=false
  cert="$(echo | timeout 10 openssl s_client -connect "${host}:${ACC_PORT}" -servername "$host" 2>/dev/null | openssl x509 2>/dev/null || true)"
  if [[ -n "$cert" ]]; then
    end="$(printf '%s\n' "$cert" | openssl x509 -noout -enddate 2>/dev/null | cut -d= -f2- || true)"
    end_epoch="$(date -d "$end" +%s 2>/dev/null || echo 0)"
    now="$(date +%s)"
    if (( end_epoch > 0 )); then days=$(( (end_epoch - now) / 86400 )); fi
    local san=""
    san="$(printf '%s\n' "$cert" | openssl x509 -noout -ext subjectAltName 2>/dev/null || true)"
    dns_count="$(printf '%s' "$san" | grep -o 'DNS:' | wc -l | tr -d ' ' || true)"
    if san_has_dns "$san" "$host"; then covers=true; fi
    if [[ "$covers" == true && "$dns_count" == "1" ]]; then single=true; fi
  fi
  if (( days >= 10#$CERT_MIN )); then meets=true; fi
  local ok=false
  if [[ "$meets" == true && "$single" == true ]]; then ok=true; fi
  add_check certificate "$ok" "{\"days_remaining\":${days},\"meets_minimum_days\":$(b "$meets"),\"covers_hub_name_only\":$(b "$single")}"
}

# ---- service HTTP status (code only; a connection failure is a string code with reachable false) --
check_services() {
  if [[ -z "$HTTP_SERVICES" ]]; then
    add_check services false '{"configured":false}'
    return 0
  fi
  local -a entries=() fields=()
  local e name url code reach i=0 ok=true
  IFS=',' read -r -a entries <<< "$HTTP_SERVICES"
  for e in "${entries[@]}"; do
    i=$((i + 1))
    name="${e%%|*}"
    url="${e#*|}"
    if [[ "$e" != *"|"* || ! "$name" =~ ^[A-Za-z0-9_-]+$ ]]; then
      ok=false
      fields+=("\"service_${i}\":{\"valid\":false,\"http_code\":\"000\",\"reachable\":false}")
      continue
    fi
    code="$(http_code "$url")"
    reach=false
    if [[ "$code" != "000" ]]; then reach=true; fi
    # A service is healthy when it answers at all and does not return a server error.
    if [[ "$code" == "000" || "$code" =~ ^5 ]]; then ok=false; fi
    fields+=("\"service_${i}\":{\"http_code\":\"${code}\",\"reachable\":${reach}}")
  done
  add_check services "$ok" "{$(join_fields "${fields[@]}")}"
}

# ---- same-origin proxy paths: exact expected status per path (redirects and 401/403 are never accepted) --
check_same_origin_paths() {
  skip_if_acc_inactive same_origin_paths && return 0
  if [[ -z "$SAME_PATHS" || -z "$ACC_ORIGIN" ]]; then
    local cfg_ok=false
    if [[ "$PHASE" == "before" ]]; then cfg_ok=true; fi
    add_check same_origin_paths "$cfg_ok" '{"configured":false}'
    return 0
  fi
  local re_status='^(2[0-9]{2}|405)$'
  local -a entries=() fields=()
  local e p expect code match i=0 ok=true
  IFS=',' read -r -a entries <<< "$SAME_PATHS"
  for e in "${entries[@]}"; do
    i=$((i + 1))
    p="${e%%|*}"
    expect="${e#*|}"
    if [[ "$e" != *"|"* || "$p" != /* || ! "$expect" =~ $re_status ]]; then
      ok=false
      fields+=("\"path_${i}\":{\"valid\":false}")
      continue
    fi
    code="$(http_code "${ACC_ORIGIN}${p}")"
    match=false
    if [[ "$code" == "$expect" ]]; then match=true; else ok=false; fi
    fields+=("\"path_${i}\":{\"http_code\":\"${code}\",\"expected\":\"${expect}\",\"match\":${match}}")
  done
  add_check same_origin_paths "$ok" "{$(join_fields "${fields[@]}")}"
}

# ---- socket.io realtime handshake over the HTTPS origin (EIO=4 polling; body is never printed) -----
check_socketio() {
  skip_if_acc_inactive socketio_https && return 0
  if [[ -z "$ACC_ORIGIN" ]]; then
    add_check socketio_https false '{"configured":false}'
    return 0
  fi
  local body="" ok=false
  body="$(http_body "${ACC_ORIGIN}/socket.io/?EIO=4&transport=polling")"
  if [[ "$body" == 0\{* && "$body" == *'"sid"'* && "$body" == *'"pingInterval"'* ]]; then ok=true; fi
  add_check socketio_https "$ok" "{\"handshake_ok\":${ok}}"
}

# ---- secure context and microphone: both the Desk URL and the connected website URL, full paths ----
# secure_probe <url> prints a JSON object of booleans and returns 0 only when both checks pass.
secure_probe() {
  local url="$1" out="" rc=0 sec="" gum=""
  if [[ "$url" != https://* ]]; then
    printf '{"ran":false,"isSecureContext":false,"getUserMedia":false,"exit_code_zero":false}'
    return 1
  fi
  out="$(node "$SECURE_CONTEXT_JS" "$url" 2>/dev/null)" || rc=$?
  sec="$(printf '%s' "$out" | grep -o '"isSecureContext":[a-z]*' | cut -d: -f2 || true)"
  gum="$(printf '%s' "$out" | grep -o '"getUserMedia":[a-z]*' | cut -d: -f2 || true)"
  sec="${sec:-false}"
  gum="${gum:-false}"
  local zero=false
  if [[ "$rc" == "0" ]]; then zero=true; fi
  printf '{"ran":true,"isSecureContext":%s,"getUserMedia":%s,"exit_code_zero":%s}' "$sec" "$gum" "$zero"
  [[ "$zero" == true && "$sec" == true && "$gum" == true ]]
}

check_secure_context() {
  if [[ -z "$SC_DESK" || -z "$SC_WEB" ]]; then
    # Not configured: informational before the change, a failure after it (the browser check is required then).
    local skip_ok=false
    if [[ "$PHASE" == "before" ]]; then skip_ok=true; fi
    add_check secure_context_browser "$skip_ok" '{"ran":false}'
    return 0
  fi
  local desk_json="" web_json="" desk_ok=false web_ok=false ok=false
  if desk_json="$(secure_probe "$SC_DESK")"; then desk_ok=true; fi
  if web_json="$(secure_probe "$SC_WEB")"; then web_ok=true; fi
  if [[ "$desk_ok" == true && "$web_ok" == true ]]; then ok=true; fi
  # Before the change the origin is plain HTTP, so an insecure result is the expected baseline.
  if [[ "$PHASE" == "before" ]]; then ok=true; fi
  add_check secure_context_browser "$ok" "{\"desk\":${desk_json},\"website\":${web_json}}"
}

# ---- nginx: every proxy_pass location must overwrite X-Forwarded-For and strip the identity headers ----
# Static read of a live config dump (owner saves it with `nginx -T`, read-only). nginx replaces, not merges,
# proxy_set_header inherited from the outer block, so each proxying location must set all of its own headers.
NGINX_AWK='
BEGIN { depth = 0; inloc = 0; locs = 0; failing = 0 }
{
  line = $0
  sub(/#.*/, "", line)
  low = tolower(line)
  if (!inloc && low ~ /^[ \t]*location[ \t]/ && low ~ /[{]/) { inloc = 1; ldepth = depth; blk = "" }
  if (inloc) blk = blk "\n" low
  o = gsub(/[{]/, "{", line)
  c = gsub(/[}]/, "}", line)
  depth += o - c
  if (inloc && depth <= ldepth) {
    inloc = 0
    if (blk ~ /proxy_pass[ \t]/) {
      locs++
      bad = 0
      if (blk !~ /proxy_set_header[ \t]+x-forwarded-for[ \t]+\$remote_addr[ \t]*;/) bad = 1
      if (blk ~ /\$proxy_add_x_forwarded_for/) bad = 1
      if (blk !~ /proxy_set_header[ \t]+tailscale-user-login[ \t]+""[ \t]*;/) bad = 1
      if (blk !~ /proxy_set_header[ \t]+tailscale-user-name[ \t]+""[ \t]*;/) bad = 1
      if (blk !~ /proxy_set_header[ \t]+tailscale-user-profile-pic[ \t]+""[ \t]*;/) bad = 1
      failing += bad
    }
  }
}
END { print "proxy_locations=" locs; print "proxy_locations_failing=" failing }
'

check_nginx_forwarded_for() {
  if [[ -z "$NGINX_CONF" ]]; then
    # Not configured: informational before the change, a failure after it.
    local skip_ok=false
    if [[ "$PHASE" == "before" ]]; then skip_ok=true; fi
    add_check nginx_forwarded_for "$skip_ok" '{"configured":false}'
    return 0
  fi
  local readable=false locs=0 failing=0 logged=0 awk_out="" ok=false
  if [[ -r "$NGINX_CONF" ]]; then
    readable=true
    awk_out="$(awk "$NGINX_AWK" "$NGINX_CONF" 2>/dev/null)" || awk_out=""
    locs="$(field "$awk_out" proxy_locations)"
    failing="$(field "$awk_out" proxy_locations_failing)"
    locs="${locs:-0}"
    failing="${failing:-1}"
    logged="$(grep -Eci 'http_tailscale' "$NGINX_CONF" || true)"
    logged="${logged:-0}"
    if (( locs >= 1 && failing == 0 && logged == 0 )); then ok=true; fi
  fi
  # Before the change the live config is expected to still append, so the before phase only records the state.
  if [[ "$PHASE" == "before" ]]; then ok=true; fi
  local logged_bool=false
  if [[ "$logged" != "0" ]]; then logged_bool=true; fi
  add_check nginx_forwarded_for "$ok" "{\"readable\":$(b "$readable"),\"proxy_locations\":${locs},\"proxy_locations_failing\":${failing},\"identity_headers_logged\":${logged_bool}}"
}

# ---- owner-run probes: the script records them and fails the after phase unless they pass ------------
check_owner_probe() { # check_owner_probe <name> <value>
  local name="$1" value="$2" ok=false shown="invalid"
  case "$value" in
    pass) ok=true; shown="pass" ;;
    fail) shown="fail" ;;
    not-run) shown="not-run" ;;
  esac
  if [[ "$PHASE" == "before" ]]; then ok=true; fi
  add_check "$name" "$ok" "{\"result\":\"${shown}\"}"
}

# ---- run ------------------------------------------------------------------------------------------------
check_listeners
check_acc_plan
check_serve_and_funnel
check_certificate
check_services
check_same_origin_paths
check_socketio
check_secure_context
check_nginx_forwarded_for
check_owner_probe off_tailnet_probe "$OFF_TAILNET"
check_owner_probe unauthorised_tailnet_probe "$UNAUTH_TAILNET"
check_owner_probe spoofed_forwarding_probe "$SPOOF"

OVERALL=true
(( FAILED == 0 )) || OVERALL=false
GENERATED="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
JOINED="$(join_fields "${CHECKS[@]}")"
REPORT="{\"phase\":\"${PHASE}\",\"generated_at\":\"${GENERATED}\",\"overall_ok\":${OVERALL},\"failed_checks\":${FAILED},\"checks\":{${JOINED}}}"

if [[ -n "$OUT" ]]; then
  umask 077
  printf '%s\n' "$REPORT" > "$OUT"
else
  printf '%s\n' "$REPORT"
fi

[[ "$OVERALL" == "true" ]] || exit 1
