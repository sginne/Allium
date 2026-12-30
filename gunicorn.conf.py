"""Local reverse-proxy target for HTTPS or a Tor onion service."""

from app.settings import ROOT, read_settings, site_file

port = read_settings(site_file()).get("PORT", read_settings(ROOT / "allium.cfg")["PORT"])
bind = f"127.0.0.1:{int(port)}"
workers = 2
worker_class = "gthread"
threads = 4
timeout = 60
graceful_timeout = 60
umask = 0o077
forwarded_allow_ips = "127.0.0.1"
forwarder_headers = ""
secure_scheme_headers = {"X-FORWARDED-PROTO": "https"}
accesslog = None
