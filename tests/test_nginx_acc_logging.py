"""The shipped ingress must log requests without query strings (HANDOFF-01, docs/04, docs/15).

Static check of the image nginx logging override. ``handoff_token`` is body-only, but a misdirected
client can still put it in the URL, and the stock Debian ``access_log`` (default ``combined``)
records the full request line, query string included, before Frappe answers. The runtime proof (a
synthetic marker absent from ``docker logs``) is the scripted host acceptance check in docs/15.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SNIPPET = ROOT / "deploy" / "compose" / "nginx-acc-logging.conf"
CONTAINERFILE = ROOT / "deploy" / "compose" / "Containerfile.ai-call-center"
DOCKERIGNORE = ROOT / "deploy" / "compose" / "Containerfile.ai-call-center.dockerignore"
FORMAT_NAME = "acc_noquery"
# Variables that carry the query string (or a URL that can): never allowed in the format.
FORBIDDEN = re.compile(
    r"\$\{?(request|request_uri|args|query_string|is_args|http_referer|request_body|arg_\w+)\}?(?!\w)"
)


def _directives() -> list[str]:
    """The snippet's directives, comments removed, one string per ``;``-terminated statement."""
    text = "\n".join(
        line.split("#", 1)[0] for line in SNIPPET.read_text(encoding="utf-8").splitlines()
    )
    return [d.strip() for d in text.split(";") if d.strip()]


def _log_format() -> str:
    formats = [d for d in _directives() if d.startswith("log_format")]
    assert len(formats) == 1, "exactly one log_format"
    assert formats[0].split()[1] == FORMAT_NAME
    return formats[0]


def test_log_format_has_no_query_string_variable() -> None:
    fmt = _log_format()
    assert FORBIDDEN.search(fmt) is None, fmt
    # The path is logged through $uri (normalized, no arguments), so the log stays useful.
    assert "$uri" in fmt
    assert "$status" in fmt


def test_log_format_records_the_limit_status() -> None:
    # Dry-run limit hits leave no other per-request trace (limit messages sit below error level), so
    # the status (PASSED, DELAYED, REJECTED, *_DRY_RUN) is logged. It carries no query string.
    fmt = _log_format()
    assert "$limit_req_status" in fmt
    assert FORBIDDEN.search("$limit_req_status") is None


def test_forbidden_pattern_catches_the_stock_combined_format() -> None:
    combined = (
        '$remote_addr "$request" $status "$http_referer" "$request_uri" $args ${query_string}'
    )
    assert {m.group(1) for m in FORBIDDEN.finditer(combined)} == {
        "request",
        "http_referer",
        "request_uri",
        "args",
        "query_string",
    }
    assert FORBIDDEN.search('"$request_method $uri $server_protocol" $request_time') is None


def test_access_log_uses_the_format_and_is_the_only_one() -> None:
    logs = [d for d in _directives() if d.startswith("access_log")]
    assert len(logs) == 1
    assert logs[0].split()[-1] == FORMAT_NAME
    assert "off" not in logs[0].split()  # logging stays on; only the format changes


def test_containerfile_installs_the_override_in_place_of_the_stock_access_log() -> None:
    text = CONTAINERFILE.read_text(encoding="utf-8")
    assert "COPY deploy/compose/nginx-acc-logging.conf /etc/nginx/snippets/acc_logging.conf" in text
    # The stock http-level access_log line is replaced by the include (an extra access_log adds a
    # second, unredacted log), guarded so the build fails unless that line is found exactly once.
    assert (
        "access_log /var/log/nginx/access.log;$|\\1include /etc/nginx/snippets/acc_logging.conf;"
        in text
    )
    assert "grep -c 'access_log' /etc/nginx/nginx.conf)\" = 0" in text
    # Error log at an explicit level (the default); see docs/15 for the residual request-line risk.
    assert "error_log /var/log/nginx/error.log error;" in text
    assert "ln -sf /dev/stdout /var/log/nginx/access.log" in text  # still the container log


def test_build_context_allowlist_includes_the_override() -> None:
    lines = DOCKERIGNORE.read_text(encoding="utf-8").splitlines()
    assert "!deploy/compose/nginx-acc-logging.conf" in lines
