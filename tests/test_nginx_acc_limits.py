"""The shipped ingress carries request limits (dry run by default) and extra response headers.

Static check of deploy/compose/nginx-acc-limits.conf: its maps are evaluated here the way nginx does
(exact strings first, then regexes in file order). The runtime proof belongs to a running stack.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
COMPOSE = ROOT / "deploy" / "compose"
CONF = COMPOSE / "nginx-acc-limits.conf"
CONTAINERFILE = COMPOSE / "Containerfile.ai-call-center"
WRAPPER = COMPOSE / "acc-nginx-entrypoint.sh"
CLIENT = "$binary_remote_addr"
MAP = re.compile(r'^map ("[^"]*"|\S+) (\$\w+) \{\n(.*?)^\}', re.M | re.S)
ENTRY = re.compile(r'^\s*("[^"]*"|\S+)\s+("[^"]*"|[^\s;]+);$', re.M)


def _text() -> str:
    lines = CONF.read_text(encoding="utf-8").splitlines()
    return "\n".join(line for line in lines if not line.lstrip().startswith("#"))


def _map(variable: str, source: str) -> str:
    body = {m.group(2): m.group(3) for m in MAP.finditer(_text())}[variable]
    entries: list[tuple[str, str]] = [(k.strip('"'), v.strip('"')) for k, v in ENTRY.findall(body)]
    default = dict(entries)["default"]
    for key, value in entries:
        if key != "default" and not key.startswith("~") and key.lower() == source.lower():
            return value
    for key, value in entries:
        if key.startswith("~"):
            flags = re.IGNORECASE if key.startswith("~*") else 0
            if re.search(key.removeprefix("~").removeprefix("*"), source, flags):
                return value
    return default


@pytest.mark.parametrize(
    "request_line",
    [
        "POST /",
        "POST /api/method/login",
        "POST /api/v1/method/login",
        "POST /api/v2/method/login",
        "POST /api/method/frappe.core.doctype.user.user.reset_password",
        "POST /api/v2/method/frappe.core.doctype.user.user.update_password",
    ],
)
def test_sign_in_requests_use_the_login_zone(request_line: str) -> None:
    assert _map("$acc_login_key", request_line) == CLIENT


def test_other_requests_are_outside_the_login_and_chat_zones() -> None:
    for request_line in ("GET /", "GET /api/method/login", "POST /api/method/ping", "POST /app"):
        assert _map("$acc_login_key", request_line) == "", request_line
    assert _map("$acc_wren_key", "POST /azure-haven/api/wren") == CLIENT
    assert _map("$acc_wren_key", "GET /azure-haven/api/wren") == ""
    assert _map("$acc_api_key", "/api/resource/User") == CLIENT
    assert _map("$acc_api_key", "/assets/app.js") == ""


def test_zones_status_and_log_level() -> None:
    text = _text()
    for name, rate, burst in (("login", "10r/m", 10), ("api", "20r/s", 100), ("wren", "10r/m", 5)):
        assert f"limit_req_zone $acc_{name}_key zone=acc_{name}:10m rate={rate};" in text
        assert f"limit_req zone=acc_{name} burst={burst} nodelay;" in text
    assert "limit_req_status 429;" in text
    # The default level (error) would log full request lines, query strings included.
    assert "limit_req_log_level info;" in text
    assert "include /etc/nginx/snippets/acc_limits_mode.conf;" in text


# (request path as sent, $uri nginx routes on: decoded, slashes merged, dot segments resolved, or
# the path try_files rewrites a found file to)
WEBSITE = [
    ("/azure-haven", "/azure-haven"),
    ("/azure-haven/", "/azure-haven/"),
    ("/azure-haven?x=1", "/azure-haven"),
    ("/azure%2Dhaven/", "/azure-haven/"),
    ("//azure-haven//rooms", "/azure-haven/rooms"),
    ("/x/../azure-haven/", "/azure-haven/"),
    ("/azure-haven/", "/site.example/public//azure-haven/index.html"),
]


@pytest.mark.parametrize(("sent", "uri"), WEBSITE)
def test_website_headers_apply_under_azure_haven_only(sent: str, uri: str) -> None:
    assert "frame-ancestors 'self'" in _map("$acc_csp", uri), sent
    assert _map("$acc_permissions", uri) == "microphone=(self), camera=()", sent
    for other in (
        "/",
        "/app",
        "/azure-havenx",
        "/foo-azure-haven",
        "/x/azure-haven/",
        "/site.example/public//files/azure-haven.png",
    ):
        assert _map("$acc_csp", other) == "", other
        assert _map("$acc_permissions", other) == "", other


def test_website_header_maps_use_the_normalised_path() -> None:
    sources = {m.group(2): m.group(1) for m in MAP.finditer(_text())}
    assert sources["$acc_csp"] == "$uri"
    assert sources["$acc_permissions"] == "$uri"


def test_uploaded_active_content_is_an_attachment() -> None:
    public = "/site.example/public//files/"
    # Upper and mixed case fall through the server template's case-sensitive location.
    for name in ("a.SVG", "a.Html", "a.XHTML", "a.xht", "a.SvgZ", "a.xsl", "a.MHT", "a.MHTML"):
        assert _map("$acc_disposition", public + name) == "attachment", name
    for name in ("a.pdf", "a.png", "a.txt"):
        assert _map("$acc_disposition", public + name) == "", name


def test_attachment_header_is_not_duplicated() -> None:
    # Already set by the template location, or by the backend for private files.
    # The template pattern is unanchored, so lower-case .mhtml is one of its matches ("mhtm").
    public = "/site.example/public//files/"
    for uri in (public + "a.svg", public + "a.mhtml", "/protected/private/files/a.SVG"):
        assert _map("$acc_disposition", uri) == "", uri


def test_containerfile_installs_limits_and_headers() -> None:
    text = CONTAINERFILE.read_text(encoding="utf-8")
    assert "COPY deploy/compose/nginx-acc-limits.conf /etc/nginx/conf.d/00-acc-limits.conf" in text
    assert "printf 'limit_req_dry_run on;\\n' > /etc/nginx/snippets/acc_limits_mode.conf" in text
    for header, variable in (
        ("Content-Security-Policy", "$acc_csp"),
        ("Permissions-Policy", "$acc_permissions"),
        ("Content-Disposition", "$acc_disposition"),
    ):
        assert f"'add_header {header} {variable} always;'" in text
    assert "    nginx -t; \\\n" in text
    dockerignore = COMPOSE / "Containerfile.ai-call-center.dockerignore"
    lines = dockerignore.read_text(encoding="utf-8").splitlines()
    assert "!deploy/compose/nginx-acc-limits.conf" in lines
    overlay = (COMPOSE / "compose.noproxy-local.yaml").read_text(encoding="utf-8")
    assert 'ACC_NGINX_LIMIT_DRY_RUN: "${ACC_NGINX_LIMIT_DRY_RUN:-on}"' in overlay


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash is required")
@pytest.mark.parametrize(
    ("value", "mode"), [(None, "on"), ("", "on"), ("on", "on"), ("0", "on"), ("off", "off")]
)
def test_entrypoint_enforces_only_on_off(tmp_path: Path, value: str | None, mode: str) -> None:
    upstream = tmp_path / "upstream.sh"
    upstream.write_text("#!/bin/bash\nexit 0\n", encoding="utf-8", newline="\n")
    upstream.chmod(0o755)
    mode_file = tmp_path / "acc_limits_mode.conf"
    mode_file.write_text("stale\n", encoding="utf-8")
    env = {
        "PATH": os.environ.get("PATH", ""),
        "ACC_NGINX_UPSTREAM_ENTRYPOINT": str(upstream),
        "ACC_NGINX_LIMIT_MODE_FILE": str(mode_file),
    }
    if value is not None:
        env["ACC_NGINX_LIMIT_DRY_RUN"] = value
    bash = shutil.which("bash") or "/bin/bash"
    subprocess.run([bash, str(WRAPPER)], env=env, check=True, timeout=60)  # noqa: S603
    assert mode_file.read_text(encoding="utf-8") == f"limit_req_dry_run {mode};\n"


def _include_check() -> str:
    """The awk program the image build runs on the rendered server template."""
    text = CONTAINERFILE.read_text(encoding="utf-8").replace("\\\n", "")
    return text.split("awk '", 1)[1].split("' /etc/nginx/conf.d/zz-acc-check.conf;", 1)[0]


def test_containerfile_checks_the_rendered_server_template() -> None:
    text = CONTAINERFILE.read_text(encoding="utf-8")
    render = text.index("< /templates/nginx/frappe.conf.template > /etc/nginx/conf.d/zz-acc-check")
    test = text.index("    nginx -t; \\\n")
    check = text.index("END { exit bad }' /etc/nginx/conf.d/zz-acc-check.conf;")
    assert render < test < check < text.index("rm /etc/nginx/conf.d/zz-acc-check.conf;")
    # The check is not vacuous: the template's /files/ location (own add_header) has to be there.
    assert "grep -c '^[[:space:]]*location ~ \\^/files/' /etc/nginx/conf.d/zz-acc-check" in text


SNIPPET = "include /etc/nginx/snippets/security_headers.conf;"
# The shape of the pinned frappe_docker server template: inherited headers at server level and one
# nested /files/ location with its own add_header.
SERVER = """server {{
    {server}
    location @webserver {{
        proxy_pass http://backend-server;
    }}
    location / {{
        location ~ ^/files/.*.(htm|html|svg|xml) {{
            {files}
            add_header Content-disposition "attachment";
        }}
    }}
    {extra}
}}
"""


@pytest.mark.skipif(shutil.which("awk") is None, reason="awk is required")
@pytest.mark.parametrize(
    ("server", "files", "extra", "passes"),
    [
        (SNIPPET, SNIPPET, "", True),
        ("", SNIPPET, "", False),
        (SNIPPET, "", "", False),
        (SNIPPET, SNIPPET, "location ^~ /azure-haven/ {\n add_header Cache-Control x;\n }", False),
    ],
)
def test_include_check_rejects_dropped_headers(
    tmp_path: Path, server: str, files: str, extra: str, passes: bool
) -> None:
    conf = tmp_path / "rendered.conf"
    conf.write_text(SERVER.format(server=server, files=files, extra=extra), encoding="utf-8")
    awk = shutil.which("awk") or "/usr/bin/awk"
    result = subprocess.run(  # noqa: S603
        [awk, _include_check(), str(conf)], check=False, capture_output=True, timeout=60
    )
    assert (result.returncode == 0) is passes, result.stdout
