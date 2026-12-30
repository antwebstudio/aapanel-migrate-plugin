# -*- coding: utf-8 -*-
"""Finds the websites of another server and migrates the chosen ones, with their databases.

The other server can run aaPanel, cPanel, or plain Nginx or Apache. It is only read, over SSH.
"""
import base64
import glob
import json
import os
import re
import shlex
import shutil
import subprocess
import time

import panel_api
import ssh_helper as core
from panel_api import PANEL_PATH, PanelError

REMOTE_PANEL = os.environ.get("MIGRATE_REMOTE_PANEL", "/www/server/panel")
SETUP = os.path.dirname(PANEL_PATH)
WEB_ROOT = os.environ.get("AAPANEL_WEB_ROOT", "/www/wwwroot")
DOMAIN = re.compile(r"(\*\.)?([a-z0-9]([a-z0-9-]*[a-z0-9])?\.)+[a-z][a-z0-9-]*[a-z0-9]")
KINDS = {"aapanel": "aaPanel", "cpanel": "cPanel", "server": "Web server", "folder": "Folder"}
# Names that cPanel adds to every website for its own services
SERVICE_NAMES = ("mail", "cpanel", "webmail", "webdisk", "whm", "cpcalendars", "cpcontacts", "autodiscover", "autoconfig")
REWRITES = {
    "laravel": "location / {\n    try_files $uri $uri/ /index.php$is_args$query_string;\n}\n",
    "wordpress": "location / {\n    try_files $uri $uri/ /index.php?$args;\n}\n\n"
                 "rewrite /wp-admin$ $scheme://$host$uri/ permanent;\n",
}

# Runs on the other server when that has aaPanel. It uses the panel's own code to read its database, because newer
# versions encrypt passwords and spread the tables over several files.
AAPANEL_SCRIPT = r'''
import glob, json, os, sys
P, WANT = json.loads(sys.argv[1])
os.chdir(P)
sys.path.insert(0, P + "/class")
def read(path):
    try:
        with open(path, errors="replace") as f:
            return f.read()
    except (OSError, IOError):
        return ""
def rows(table):
    try:
        import public
        found = public.M(table).select()
        if isinstance(found, list) and found:
            return found
    except BaseException:
        pass
    import sqlite3
    for path in [P + "/data/default.db"] + sorted(glob.glob(P + "/data/db/*.db")):
        try:
            db = sqlite3.connect(path)
            db.row_factory = sqlite3.Row
            found = [dict(row) for row in db.execute("SELECT * FROM " + table)]
        except sqlite3.Error:
            continue
        if found:
            return found
    return []
if not os.access(P + "/data/default.db", os.R_OK):
    print("@@denied")
    sys.exit()
nginx = os.path.exists(os.path.dirname(P) + "/nginx/sbin/nginx")
domains = rows("domain")
sites = []
for s in rows("sites"):
    name = s["name"]
    site = {k: s.get(k) for k in ("id", "name", "path", "status", "ps", "project_type")}
    site["domains"] = [[d["name"], d.get("port")] for d in domains if d.get("pid") == s["id"]]
    site["conf"] = read("%s/vhost/%s/%s.conf" % (P, "nginx" if nginx else "apache", name))
    if name in WANT:
        site["rewrite"] = read("%s/vhost/rewrite/%s.conf" % (P, name)) if nginx else ""
        site["cert"] = read("%s/vhost/cert/%s/fullchain.pem" % (P, name))
        site["key"] = read("%s/vhost/cert/%s/privkey.pem" % (P, name))
    sites.append(site)
databases = [{k: d.get(k) for k in ("name", "username", "password", "pid", "type")} for d in rows("databases")]
print("@@json" + json.dumps({"sites": sites, "databases": databases}))
'''

# Runs on any other server, also as a user that is not root
SERVER_SCRIPT = r'''
echo '@@cpanel'
command -v uapi >/dev/null 2>&1 && [ "$(id -u)" != 0 ] && uapi --output=json DomainInfo domains_data 2>/dev/null
echo '@@userdata'
cat /etc/userdatadomains 2>/dev/null
echo '@@nginx'
nginx -T 2>/dev/null || cat /etc/nginx/nginx.conf /etc/nginx/sites-enabled/* /etc/nginx/conf.d/*.conf 2>/dev/null
echo '@@apache'
cat /etc/apache2/sites-enabled/* /etc/httpd/conf/httpd.conf /etc/httpd/conf.d/*.conf /usr/local/apache2/conf/httpd.conf 2>/dev/null
true
'''

# Looks into the folders of the websites: look <number> <folder>
PROBE_SCRIPT = r'''
look() {
    [ -d "$2" ] || return 0
    printf '%s\tdir\t%s\n' "$1" "$2"
    [ -f "$2/artisan" ] && printf '%s\tartisan\t%s\n' "$1" "$2"
    for f in .env wp-config.php; do
        [ -f "$2/$f" ] && printf '%s\t%s\t%s\t%s\n' "$1" "$f" "$2/$f" "$(base64 < "$2/$f" | tr -d '\n')"
    done
    return 0
}
'''


# -- finding websites -----------------------------------------------------------

def sign_in(config):
    """Fills in the details of a saved node."""
    if config.get("node_id"):
        details = core.load_node_credentials(config["node_id"])
        if not details:
            raise PanelError("This saved server was not found. Refresh the list and choose it again.")
        config.update(details)
    if not config.get("host"):
        raise PanelError("Choose a server first.")


def remote(config, command):
    ok, out, err = core.run_remote_ssh_command(config, command)
    if not ok:
        raise PanelError("The other server did not answer as expected: %s" % (err.strip()[-300:] or "unknown error"))
    return out


def php_version(text):
    """'83' from the many ways to name a PHP version in a configuration, '00' for none, '' if unknown."""
    found = re.search(r"php[-/]?(?:cgi-|fpm-)?(\d)\.?(\d)(?!\d)", text or "")
    return found.group(1) + found.group(2) if found else ""


def _statements(text):
    """Nginx configuration as (words, body), where body is None or a list of the same."""
    tokens = iter(re.findall(r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|[{};]|(?:\$\{\w+\}|[^\s{};])+',
                             re.sub(r"(?m)(^|\s)#.*$", r"\1", text)))

    def read():
        found, words = [], []
        for token in tokens:
            if token == ";":
                found.append((words, None))
                words = []
            elif token == "{":
                found.append((words, read()))
                words = []
            elif token == "}":
                break
            else:
                words.append(token.strip("\"'"))
        return found
    result = []
    while True:  # An extra } must not hide what comes after it.
        part = read()
        if not part:
            return result
        result += part


def nginx_sites(text):
    found = []

    def words_in(body):
        return " ".join(" ".join(words) + " " + (words_in(inner) if inner else "") for words, inner in body)

    def walk(statements):
        for words, body in statements:
            if body is None:
                continue
            if words != ["server"]:
                walk(body)
                continue
            values = {}
            for inner, _ in body:
                if inner and inner[0] in ("server_name", "root"):
                    values.setdefault(inner[0], []).extend(inner[1:])
            if values.get("root"):
                found.append({"domains": values.get("server_name", []), "docroot": values["root"][0],
                              "php": php_version(words_in(body))})
    walk(_statements(text))
    return found


def apache_sites(text):
    found = []
    for block in re.findall(r"(?ims)^\s*<VirtualHost\b[^>]*>(.*?)^\s*</VirtualHost>", text):
        values = {}
        for name, value in re.findall(r"(?im)^\s*(ServerName|ServerAlias|DocumentRoot)\s+(.+?)\s*$", block):
            values.setdefault(name.lower(), []).extend(shlex.split(value))
        if values.get("documentroot"):
            names = [re.sub(r":\d+$", "", n) for n in values.get("servername", []) + values.get("serveralias", [])]
            found.append({"domains": names, "docroot": values["documentroot"][0], "php": php_version(block)})
    return found


def cpanel_sites(account, userdata):
    """account: what uapi shows to a cPanel user. userdata: /etc/userdatadomains, which only root can read."""
    found = []
    try:
        data = (json.loads(account).get("result") or {}).get("data") or {}
    except ValueError:
        data = {}
    for item in [data.get("main_domain") or {}] + (data.get("addon_domains") or []) + (data.get("sub_domains") or []):
        if item.get("documentroot"):
            found.append({"domains": [item.get("domain", "")] + str(item.get("serveralias") or "").split(),
                          "docroot": item["documentroot"], "php": php_version(item.get("phpversion"))})
    for line in userdata.splitlines():
        # example.com: user==owner==main==example.com==/home/user/public_html==1.2.3.4:80==...==ea-php81
        domain, _, rest = line.partition(": ")
        parts = rest.split("==")
        if len(parts) > 4 and parts[4].startswith("/") and parts[2] != "parked":
            found.append({"domains": [domain, parts[3]] if parts[2] == "addon" else [domain], "docroot": parts[4],
                          "php": php_version(parts[-1])})
        elif len(parts) > 4 and parts[4].startswith("/"):
            found.append({"domains": [parts[3], domain], "docroot": parts[4], "php": ""})
    return found


def _clean_domains(names):
    result = []
    for name in names:
        name = str(name).strip().lower().rstrip(".")
        if DOMAIN.fullmatch(name) and name.split(".")[0] not in SERVICE_NAMES and name not in result:
            result.append(name)
    return result


def _merge(found):
    """One website per folder: servers often have a separate block for HTTP, HTTPS and www."""
    sites = {}
    for item in found:
        docroot = os.path.normpath(item["docroot"])
        if "$" in docroot or docroot == "/":
            continue
        site = sites.setdefault(docroot, {"domains": [], "docroot": docroot, "php": "", "path": docroot})
        site["domains"] += [d for d in _clean_domains(item["domains"]) if d not in site["domains"]]
        site["php"] = site["php"] or item["php"]
    for site in sites.values():
        plain = [d for d in site["domains"] if not d.startswith("*.")]
        # example.com is a better name for the website than www.example.com
        site["name"] = next((d for d in plain if "www." + d in plain), plain[0] if plain else "")
    return list(sites.values())


def _run_script(config, interpreter, script):
    return remote(config, "echo %s | base64 -d | %s" % (base64.b64encode(script.encode()).decode(), interpreter))


def _aapanel(config, want):
    python = shlex.quote(REMOTE_PANEL + "/pyenv/bin/python")
    argument = shlex.quote(json.dumps([REMOTE_PANEL, want]))
    out = _run_script(config, "$(command -v %s || command -v python3) - %s" % (python, argument), AAPANEL_SCRIPT)
    if "@@json" not in out:
        raise PanelError("Sign in to the other server as root. Only root can read the websites of aaPanel.")
    data = json.loads(out.rsplit("@@json", 1)[1])
    sites = []
    for row in data["sites"]:
        path = os.path.normpath(row.get("path") or "/")
        if os.path.basename(path) == "panel_ssl_site":  # aaPanel's own certificate
            continue
        conf = row.get("conf") or ""
        blocks = nginx_sites(conf) or apache_sites(conf)
        docroot = os.path.normpath(blocks[0]["docroot"]) if blocks else path
        site = {"name": row["name"], "path": path, "php": blocks[0]["php"] if blocks else "",
                "docroot": docroot if (docroot + "/").startswith(path.rstrip("/") + "/") else path,
                "domains": _clean_domains([row["name"]] + [d[0] for d in row["domains"]]),
                "ports": {str(d[0]).lower(): str(d[1]) for d in row["domains"] if str(d[1] or "80") != "80"},
                "running": str(row.get("status")) == "1", "note": row.get("ps") or "",
                "ssl": bool(re.search(r"(?mi)^\s*(ssl_certificate|SSLCertificateFile)\s", conf)),
                "force_https": "HTTP_TO_HTTPS_START" in conf}
        site.update({k: row.get(k) or "" for k in ("rewrite", "cert", "key")})
        if (row.get("project_type") or "PHP").lower() not in ("php", "html", "wp", "wp2"):
            site["problem"] = "%s projects are not supported" % row["project_type"]
        elif not re.fullmatch(r"\w[\w-]*(\.\w[\w-]*)*", row["name"]):  # It becomes the name of files here.
            site["problem"] = "The name of this website cannot be used here"
        site["linked"] = [{"host": "127.0.0.1", "port": "3306", "name": d["name"], "user": d["username"],
                           "password": d["password"] or "", "driver": "mysql"} for d in data["databases"]
                          if d.get("pid") == row["id"] and (d.get("type") or "MySQL").lower() == "mysql"
                          and not str(d["password"]).startswith("BT-0x:")]
        sites.append(site)
    return sites


def _folder(config, folder):
    folder = "/" + folder.strip().strip("/")
    script = ("cd %s || exit 1; for d in */; do d=${d%%/}; [ -d \"$d\" ] || continue; r=$d; "
              "for s in public public_html httpdocs htdocs web; do if [ -f \"$d/$s/index.php\" ] || "
              "[ -f \"$d/$s/index.html\" ]; then r=$d/$s; break; fi; done; "
              "printf '%%s\\t%%s\\n' \"$d\" \"$r\"; done" % shlex.quote(folder))
    found = []
    for line in remote(config, script).splitlines():
        name, _, docroot = line.partition("\t")
        found.append({"domains": [name], "docroot": os.path.join(folder, docroot), "php": ""})
    return found


def discover(config, want=()):
    """(kind, websites) of the other server. Private details only come with the websites in `want`."""
    folder = (config.get("folder") or "").strip()
    if folder:
        kind, sites = "folder", _merge(_folder(config, folder))
    elif remote(config, "[ -d %s ] && echo yes || echo no" % shlex.quote(REMOTE_PANEL + "/class")).strip() == "yes":
        kind, sites = "aapanel", _aapanel(config, list(want))
    else:
        out = _run_script(config, "sh", SERVER_SCRIPT)
        parts = dict(re.findall(r"(?s)@@(\w+)\n(.*?)(?=@@(?:userdata|nginx|apache)\n|\Z)", out))
        found = cpanel_sites(parts.get("cpanel", ""), parts.get("userdata", ""))
        kind = "cpanel" if found else "server"
        sites = _merge(found or nginx_sites(parts.get("nginx", "")) + apache_sites(parts.get("apache", "")))
    _probe(config, kind, sites)
    # A website inside the folder of another one is not part of it.
    for site in sites:
        site["exclude"] = sorted("/" + os.path.relpath(o["path"], site["path"]) for o in sites
                                 if o["path"].startswith(site["path"].rstrip("/") + "/"))
    return kind, sorted(sites, key=lambda s: s["name"] or s["path"])


def _probe(config, kind, sites):
    calls = []
    for number, site in enumerate(sites):
        parent = os.path.dirname(site["docroot"])
        folders = [site["path"], parent, site["docroot"]]
        if kind == "aapanel" and not (parent + "/").startswith(site["path"].rstrip("/") + "/"):
            folders.remove(parent)
        for folder in dict.fromkeys(folders):
            calls.append("look %d %s" % (number, shlex.quote(folder)))
    out = _run_script(config, "sh", PROBE_SCRIPT + "\n".join(calls) + "\ntrue\n") if calls else ""
    seen = {}
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) > 2:
            seen.setdefault(int(parts[0]), []).append(parts[1:])

    for number, site in enumerate(sites):
        entries = seen.get(number, [])
        parent = os.path.dirname(site["docroot"])
        artisan = [e[1] for e in entries if e[0] == "artisan"]
        if kind != "aapanel" and parent in artisan:
            if re.fullmatch(r"/|/root|/(home\d*|var|srv|usr)/[^/]+", parent):
                # The folder also has mail and keys in it, so it must not become a website folder.
                site["problem"] = "The app is directly in %s. Use Folder Sync for it" % parent
            else:
                site["path"] = parent
        inside = site["path"].rstrip("/") + "/"
        site["run"] = "/" + os.path.relpath(site["docroot"], site["path"]) if site["docroot"] != site["path"] else "/"
        site["app"] = "laravel" if any((a + "/").startswith(inside) for a in artisan) else ""
        site["config"] = None
        for name, path, content in (e for e in entries if len(e) == 3 and e[1].startswith(inside)):
            text = base64.b64decode(content).decode("utf-8", "replace")
            kind_of_file = "env" if name == ".env" else "wp_config"
            db = (core.db_from_env if name == ".env" else core.db_from_wp_config)(text)
            if name == "wp-config.php":
                site["app"] = site["app"] or "wordpress"
            if name == ".env" and not site.get("name"):
                url = core.parse_env(text).get("APP_URL", "")
                site["domains"] = _clean_domains([re.sub(r"^https?://|[:/].*$", "", url)])
                site["name"] = site["domains"][0] if site["domains"] else ""
            if db["name"] and not site["config"]:
                site["config"] = {"kind": kind_of_file, "file": path[len(inside):], "db": db}
        if not any(e[0] == "dir" and e[1] == site["docroot"] for e in entries):
            site.setdefault("problem", "The folder %s cannot be read" % site["docroot"])
        elif not site["name"]:
            site.setdefault("problem", "No domain name was found for this folder")
        databases = list(site.pop("linked", []))
        db = (site["config"] or {}).get("db")
        if db and db["driver"] in ("mysql", "mariadb") and db["user"]:
            # The settings of the website itself are the best proof of which database it uses.
            databases = [db] + [d for d in databases if d["name"] != db["name"]]
        elif db and db["driver"] not in ("mysql", "mariadb", "sqlite"):
            site["other_db"] = db["driver"]
        site["databases"] = databases


def scan_websites(config):
    try:
        sign_in(config)
        kind, sites = discover(config)
        here = {s["name"]: s["path"] for s in core.read_local_sites()}
        try:
            local_dbs = core.local_databases()
        except RuntimeError as e:
            local_dbs = {}
            core.log_error("LOCAL_MYSQL", str(e))
    except (PanelError, ValueError) as e:
        core.print_result(False, str(e))
    core.print_result(True, "Success", {"kind": kind, "websites": [{
        "name": s["name"], "domains": s["domains"], "path": s["path"], "app": s["app"], "php": s["php"],
        "running": s.get("running", True), "ssl": s.get("ssl", False), "problem": s.get("problem", ""),
        "here": s["name"] in here, "other_db": s.get("other_db", ""),
        "databases": [{"name": d["name"], "here": bool(local_dbs.get(d["name"]))} for d in s["databases"]],
    } for s in sites]})


# -- migrating ------------------------------------------------------------------

class Job:
    """Progress of the whole task. The plugin page reads it from the status file."""

    def __init__(self, config, names):
        self.log_file = "/tmp/copy_log_%s.log" % config["task_id"]
        self.status_file = "/tmp/copy_status_%s.json" % config["task_id"]
        self.sites = [{"name": n, "state": "waiting", "step": "", "notes": []} for n in names]
        self.progress, self.speed, self.eta = 0, "", ""
        self.saved = 0

    def log(self, text):
        with open(self.log_file, "a") as f:
            f.write(text + "\n")

    def save(self, status="running", error=""):
        data = {"progress": self.progress, "speed": self.speed, "eta": self.eta, "status": status, "error": error,
                "sites": self.sites, "updated_at": int(time.time())}
        with open(self.status_file + ".tmp", "w") as f:
            json.dump(data, f)
        os.rename(self.status_file + ".tmp", self.status_file)
        self.saved = time.time()

    def step(self, item, text):
        item["step"] = text
        self.speed = self.eta = ""
        self.log(text + "...")
        self.save()

    def note(self, item, text):
        item["notes"].append(text)
        self.log("Note: " + text)
        self.save()


def copy_websites(config):
    names = [n for n in str(config.get("sites") or "").split(",") if n]
    job = Job(config, names)
    job.log("Migration of %d website(s) started at %s" % (len(names), time.strftime("%Y-%m-%d %H:%M:%S")))
    job.save()
    try:
        sign_in(config)
        kind, found = discover(config, want=names)
        job.log("The other server: %s, %s" % (config["host"], KINDS[kind]))
        found = {s["name"]: s for s in found}
        state = {"kind": kind, "copied": {}, "before": core.local_databases() if _on(config, "databases") else {}}
    except (PanelError, RuntimeError, ValueError) as e:
        job.log("Error: %s" % e)
        for item in job.sites:
            item["state"] = "failed"
        job.save("error", str(e))
        core.print_result(False, str(e))

    for number, item in enumerate(job.sites):
        job.log("\n========== %s ==========" % item["name"])
        item["state"] = "running"
        job.progress = int(100.0 * number / len(names))
        try:
            site = found.get(item["name"])
            if not site:
                raise PanelError("The website is no longer on the other server.")
            if site.get("problem"):
                raise PanelError(site["problem"] + ".")
            _migrate(config, job, item, site, state, number)
            item["state"] = "warning" if item["notes"] else "done"
        except (PanelError, RuntimeError, OSError, ValueError, subprocess.SubprocessError) as e:
            item["state"] = "failed"
            item["notes"].append(str(e))
            job.log("Error: %s" % e)
        except Exception:
            import traceback
            item["state"] = "failed"
            item["notes"].append("Something unexpected went wrong. See the log.")
            job.log("Error: " + traceback.format_exc())
        item["step"] = ""
        job.save()

    failed = sum(1 for item in job.sites if item["state"] == "failed")
    job.progress, job.speed, job.eta = 100, "", ""
    message = "%d of %d websites could not be migrated." % (failed, len(names)) if failed else ""
    job.log("\n" + (message or "All websites are migrated."))
    job.save("error" if failed else "success", message)
    core.print_result(not failed, message or "Websites migrated.")


def _on(config, name):
    return str(config.get(name, "")) in ("1", "true", "True")


def _migrate(config, job, item, site, state, number):
    local = next((s for s in core.read_local_sites() if s["name"] == site["name"]), None)
    if _on(config, "files"):
        if local:
            job.log("The website already exists here, in %s." % local["path"])
        else:
            path = _local_path(site, state["kind"])
            if os.path.lexists(path) and (not os.path.isdir(path) or os.listdir(path)):
                raise PanelError("The folder %s already has files in it, but no website uses it. Move them away first."
                                 % path)
            _check_space(config, site)
            job.step(item, "Creating the website")
            local = _create(job, item, site, path, state["kind"])
        job.step(item, "Copying files")
        _copy_files(config, job, item, site, local["path"], number)

    changes, errors = {}, []
    if _on(config, "databases"):
        if site.get("other_db"):
            job.note(item, "The %s database was not copied. Only MySQL and MariaDB are supported." % site["other_db"])
        for db in site["databases"]:
            account = state["copied"].get(db["name"])
            if account is None:
                if state["before"].get(db["name"]) and not _on(config, "replace_databases"):
                    job.note(item, "The database %s was not copied, because it already exists here." % db["name"])
                    continue
                job.step(item, "Copying database %s" % db["name"])
                try:
                    account = core.copy_database(config, db, job.log, site_id=(local or {}).get("id") or 0)
                except RuntimeError as e:
                    if db["name"] not in state["before"]:  # Half a database would be in the way of the next try.
                        core.run_local_mysql_query("DROP DATABASE IF EXISTS " + core.sql_name(db["name"]),
                                                   core.get_local_mysql_root())
                    # The files still have to be finished, and the other databases can be fine.
                    errors.append(str(e))
                    job.log("Error: %s" % e)
                    continue
                state["copied"][db["name"]] = account
            if site["config"] and db is site["config"]["db"]:
                changes = _db_changes(db, account)

    if local and _on(config, "files"):
        if changes:
            _apply_changes(job, item, site, local["path"], changes)
        job.step(item, "Finishing")
        _finish(config, job, item, site, local)
    elif changes:
        job.note(item, "Check the database settings of the website here. The database now uses the MySQL user %s on "
                       "127.0.0.1. Its password is in aaPanel under Databases." % state["copied"][site["config"]["db"]["name"]][0])
    if errors:
        raise PanelError(" ".join(errors))


def _local_path(site, kind):
    """Websites from aaPanel keep their folder, because links inside them often have the full path."""
    path = site["path"]
    if kind == "aapanel" and os.path.dirname(path) == WEB_ROOT:
        return path
    return os.path.join(WEB_ROOT, site["name"])


def _check_space(config, site):
    options = "".join(" --exclude=" + shlex.quote(name) for name in _excluded_names(config))
    ok, out, _ = core.run_remote_ssh_command(config, "du -sk%s %s 2>/dev/null" % (options, shlex.quote(site["path"])))
    needed = re.match(r"(\d+)", out)
    free = shutil.disk_usage(WEB_ROOT if os.path.isdir(WEB_ROOT) else "/").free
    # A full disk stops MySQL, and with it every website of this server.
    if needed and int(needed.group(1)) * 1024 > free - 1024 ** 3:
        raise PanelError("There is not enough disk space here. The files need %.1f GB, and %.1f GB is free."
                         % (int(needed.group(1)) / 1024.0 ** 2, free / 1024.0 ** 3))


def _choose_php(wanted, app):
    installed = [str(v.get("version")) for v in panel_api.call("site", "GetPHPVersion") or [] if isinstance(v, dict)]
    versions = sorted((v for v in installed if v.isdigit() and v != "00"), key=int)
    if wanted == "00" or not versions or wanted in versions:
        return wanted if wanted in versions else "00"
    newer = [v for v in versions if wanted and int(v) > int(wanted)]
    return newer[0] if newer else versions[-1]


def _php_name(version):
    return "%s.%s" % (version[0], version[1:])


def _create(job, item, site, path, kind):
    with panel_api.opened():
        php = _choose_php(site["php"], site["app"])
        if site["php"] not in ("", "00", php):
            job.note(item, "PHP %s is not installed here, so the website uses %s." % (
                _php_name(site["php"]), "PHP " + _php_name(php) if php != "00" else "no PHP"))
        reply = panel_api.run("site", "AddSite", webname=json.dumps({"domain": site["name"], "domainlist": [], "count": 0}),
                              path=path, type_id=0, type="PHP", version=php, port=80,
                              ps=site.get("note") or site["name"], ftp="false", sql="false", set_ssl=0, force_ssl=0)
        if not isinstance(reply, dict) or not reply.get("siteStatus"):
            raise PanelError("aaPanel did not create the website.")
        for name in ("index.html", "404.html", "502.html", ".htaccess"):  # aaPanel's own pages: the folder was empty.
            if os.path.isfile(os.path.join(path, name)):
                os.remove(os.path.join(path, name))
        local = {"id": reply.get("siteId"), "name": site["name"], "path": path}
        if not local["id"]:
            local["id"] = next((s["id"] for s in core.read_local_sites() if s["name"] == site["name"]), 0)
        for domain in site["domains"]:
            if domain == site["name"]:
                continue
            port = site.get("ports", {}).get(domain)
            try:
                panel_api.run("site", "AddDomain", id=local["id"], webname=site["name"],
                              domain=domain + (":" + port if port else ""))
            except PanelError as e:
                job.note(item, "The domain %s was not added: %s" % (domain, e))
        _rewrite(job, item, site, kind)
        if site.get("ssl"):
            _certificate(job, item, site)
        else:
            job.log("There is no SSL certificate to copy.")
    return local


def _rewrite(job, item, site, kind):
    nginx = os.path.join(SETUP, "nginx/sbin/nginx")
    # Rules for Apache are in .htaccess files, which are copied with the website.
    choices = [text for text in (site.get("rewrite", "").strip(), REWRITES.get(site["app"], "")) if text]
    if not choices or not os.path.exists(nginx):
        return
    path = os.path.join(PANEL_PATH, "vhost/rewrite/%s.conf" % site["name"])
    try:
        with open(path) as f:
            before = f.read()
    except OSError:
        before = ""

    def write(content):
        with open(path, "w") as f:
            f.write(content)
    for text in choices:
        write(text + "\n")
        test = subprocess.run([nginx, "-t"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
        if test.returncode == 0:
            break
        job.log(test.stdout)
    else:
        write(before)
        job.note(item, "The rewrite rules do not work here, so they were left out. Add them in the website settings.")
        return
    if site.get("rewrite", "").strip() and text != choices[0]:
        job.note(item, "The rewrite rules of the other server do not work here, so the website got the usual ones for %s."
                       % ("Laravel" if site["app"] == "laravel" else "WordPress"))
    subprocess.call([nginx, "-s", "reload"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    job.log("Rewrite rules added.")


def _certificate(job, item, site):
    later = " Request a new one in the website settings when the domain points to this server."
    if not site.get("cert") or not site.get("key"):
        job.note(item, "The SSL certificate could not be read." + later)
        return
    check = subprocess.run(["openssl", "x509", "-noout", "-checkend", "0"], input=site["cert"].encode(),
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if check.returncode != 0:
        job.note(item, "The SSL certificate has expired, so it was not copied." + later)
        return
    try:
        panel_api.run("site", "SetSSL", type=1, siteName=site["name"], key=site["key"], csr=site["cert"])
        if site.get("force_https"):
            panel_api.run("site", "HttpToHttps", siteName=site["name"])
        job.log("SSL certificate copied.")
    except PanelError as e:
        job.note(item, "The SSL certificate was not installed: %s" % e)


def _excluded_names(config):
    return [p.strip() for p in str(config.get("exclude_folders") or "").split(",") if p.strip()]


def _copy_files(config, job, item, site, path, number):
    os.makedirs(path, 0o755, exist_ok=True)
    if config.get("auth_type", "password") == "password" and not core.has_sshpass(install=True):
        raise PanelError("The program sshpass is missing and could not be installed. Install it, or sign in with a key.")
    ssh, env, key_path = core.ssh_program(config)
    command = ["rsync", "-az", "--info=progress2", "--no-inc-recursive", "--exclude=.user.ini"]
    command += ["--exclude=" + name for name in site["exclude"] + _excluded_names(config)]
    command += ["-e", " ".join(ssh), "%s@%s:%s/" % (config.get("username") or "root", config["host"],
                                                   site["path"].rstrip("/")), path + "/"]
    job.log("From %s to %s" % (site["path"], path))
    share = 100.0 / len(job.sites)
    try:
        process = subprocess.Popen(command, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, universal_newlines=True, errors="replace")
        for line in process.stdout:
            found = re.search(r"(\d+)%\s+([\d.]+\w+/s)\s+(\d+:\d+:\d+)", line)
            if not found:
                if line.strip():
                    job.log(line.rstrip())
            elif time.time() - job.saved > 1:
                job.speed, job.eta = found.group(2), found.group(3)
                item["step"] = "Copying files, %s%%" % found.group(1)
                job.progress = int(share * (number + 0.8 * int(found.group(1)) / 100))
                job.save()
        code = process.wait()
    finally:
        if key_path and os.path.exists(key_path):
            os.remove(key_path)
    if code in (23, 24):  # 24: files disappeared while copying, which is normal for a website in use.
        if code == 23:
            job.note(item, "Some files could not be copied. See the log.")
    elif code != 0:
        raise PanelError("Copying the files failed (rsync error %d). See the log." % code)


def _db_changes(db, account):
    """What has to change in the settings of the website, because its database is on this server now."""
    changes = {}
    if db["host"] not in ("localhost", "127.0.0.1", "::1") or str(db["port"]) != "3306" or db.get("socket"):
        changes.update(host="127.0.0.1", port="3306")
    if account != (db["user"], db["password"]):
        changes.update(user=account[0], password=account[1])
    return changes


def _apply_changes(job, item, site, path, changes):
    name = os.path.join(path, site["config"]["file"])
    try:
        core.change_db_settings(name, site["config"]["kind"], changes)
        job.log("Changed the database %s in %s." % (", ".join(sorted(changes)), name))
    except OSError as e:
        job.note(item, "The database settings in %s could not be changed (%s). Its new password is in aaPanel under "
                       "Databases." % (name, e.strerror))


def _docroot(name):
    for server in ("nginx", "apache"):
        try:
            with open(os.path.join(PANEL_PATH, "vhost/%s/%s.conf" % (server, name))) as f:
                text = f.read()
        except OSError:
            continue
        blocks = (nginx_sites if server == "nginx" else apache_sites)(text)
        if blocks:
            return os.path.normpath(blocks[0]["docroot"])
    return ""


def _finish(config, job, item, site, local):
    path = os.path.normpath(local["path"])
    # The panel wants the folder to exist, so this has to wait for the files.
    if site["run"] != "/" and _docroot(site["name"]) in ("", path):
        try:
            with panel_api.opened():
                panel_api.run("site", "SetSiteRunPath", id=local["id"], runPath=site["run"])
            job.log("Running directory set to %s." % site["run"])
        except PanelError as e:
            job.note(item, "Set the running directory of the website to %s yourself. aaPanel said: %s" % (site["run"], e))
    with open(job.log_file, "a") as log:
        result = core.finish_files(config, path, log, job.log_file)
    if not result["chown_ok"]:
        job.note(item, "The owner of some files could not be changed to www.")
    if result["broken_symlinks"]:
        job.note(item, "Links to files that are not here: %d (%s)." % (
            len(result["broken_symlinks"]), ", ".join(result["broken_symlinks"][:3])))
    laravel = result["laravel"]
    # fusion:sync only exists in some apps, and storage:link fails when the link is already there.
    failed = [c["command"] for c in laravel.get("commands", []) if not c["ok"]
              and c["command"] not in ("fusion:sync", "storage:link")]
    if laravel.get("error") or failed:
        job.note(item, "Laravel: %s" % (laravel.get("error") or "%s failed. See the log." % ", ".join(failed)))
    if site["app"] == "laravel" and result["php_symlink_issues"]:
        job.note(item, "The PHP function symlink() is turned off here. Laravel needs it for storage:link.")


def clean_up(config):
    """After a task was cancelled in the middle of something."""
    panel_api.restore()
    if re.fullmatch(r"\d+_\d+", str(config.get("task_id") or "")):
        for path in glob.glob("/tmp/copy_key_%s_*" % config["task_id"]) + glob.glob(
                "/tmp/db_migrate_%s_*" % config["task_id"]):
            os.remove(path)
    core.print_result(True, "Success")
