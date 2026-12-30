# -*- coding: utf-8 -*-
"""Client for aaPanel's own API, used over the loopback interface only.

Websites are created through the API, so that they get aaPanel's validation, configuration files and operation log.
The same approach as in the Claude Connector plugin (aapanel-mcp).
"""
import hashlib
import html
import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

PANEL_PATH = os.environ.get("AAPANEL_PATH", "/www/server/panel")
UNDO_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "api_undo.json")
LOOPBACK = "127.0.0.1"


class PanelError(Exception):
    """A message that is safe and useful to show to the user."""


def _read_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = {}
    return data if isinstance(data, dict) else {}


def _write_json(path, data):
    tmp = path + ".antweb_ssh_migrate"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f)
    os.rename(tmp, path)


def _config_path():
    return os.path.join(PANEL_PATH, "config/api.json")


def _new_token():
    sys.path[:0] = [p for p in (PANEL_PATH + "/class",) if p not in sys.path]
    here = os.getcwd()
    os.chdir(PANEL_PATH)
    try:
        import public
        key = public.GetRandomString(32)
        token = public.md5(key)
        crypted = public.en_crypt(token, key)
    finally:
        os.chdir(here)
    return token, crypted.decode("utf-8") if isinstance(crypted, bytes) else crypted


class opened:
    """Lets this server, and nothing else new, call the panel API inside a `with` block."""

    def __enter__(self):
        restore()  # after a task that was killed
        config = _read_json(_config_path())
        limits = config.get("limit_addr") or []
        is_open = bool(config.get("open"))
        if is_open and config.get("token") and any(
                str(rule).strip() in (LOOPBACK, "*", "all", "0.0.0.0", "0.0.0.0/0") for rule in limits):
            return
        undo = {"open": is_open, "limit_addr": limits}
        if not config.get("token"):
            config["token"], config["token_crypt"] = _new_token()
        # When it was off, addresses left over from earlier must not come back to life.
        config["limit_addr"] = [rule for rule in limits if rule] + [LOOPBACK] if is_open else [LOOPBACK]
        config["open"] = True
        config.setdefault("binds", [])
        config.setdefault("apps", [])
        undo["set"] = config["limit_addr"]
        _write_json(UNDO_FILE, undo)
        _write_json(_config_path(), config)

    def __exit__(self, *error):
        restore()


def restore():
    undo = _read_json(UNDO_FILE)
    if not undo:
        return
    config = _read_json(_config_path())
    if config.get("limit_addr") == undo.get("set"):  # Otherwise someone has edited it since: leave it alone.
        config["open"] = undo["open"]
        config["limit_addr"] = undo["limit_addr"]
        _write_json(_config_path(), config)
    os.remove(UNDO_FILE)


def _endpoint():
    try:
        with open(os.path.join(PANEL_PATH, "data/port.pl")) as f:
            port = int(f.read().strip())
    except (OSError, ValueError):
        port = 7800
    scheme = "https" if os.path.exists(os.path.join(PANEL_PATH, "data/ssl.pl")) else "http"
    return "%s://%s:%d" % (scheme, LOOPBACK, port)


def call(module, action, **params):
    """POST to the panel API and return the decoded reply."""
    now = str(int(time.time()))
    params["request_time"] = now
    params["request_token"] = hashlib.md5((now + _read_json(_config_path()).get("token", "")).encode()).hexdigest()
    # The panel's certificate is usually self-signed. The connection never leaves this machine.
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=context))
    url = "%s/%s?action=%s" % (_endpoint(), module, action)
    try:
        with opener.open(url, urllib.parse.urlencode(params).encode(), timeout=200) as reply:
            return json.loads(reply.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        if e.code == 401:
            raise PanelError("aaPanel refused its own API (HTTP 401). Turn off BasicAuth in the panel settings while you "
                             "migrate websites.")
        raise PanelError("aaPanel could not run %s/%s (HTTP %d)." % (module, action, e.code))
    except OSError as e:
        raise PanelError("aaPanel did not answer: %s" % e)
    except ValueError:
        raise PanelError("aaPanel sent an unexpected reply to %s/%s." % (module, action))


def run(module, action, **params):
    """Like call(), for actions that answer {status, msg}. Raises if status is false."""
    reply = call(module, action, **params)
    if isinstance(reply, dict) and reply.get("status") is False:
        message = re.sub(r"<[^>]*>", " ", str(reply.get("msg") or ""))
        raise PanelError(" ".join(html.unescape(message).split()) or "aaPanel refused this action.")
    return reply
