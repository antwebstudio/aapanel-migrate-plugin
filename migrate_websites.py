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
LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")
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
root = (rows("config") or [{}])[0].get("mysql_root") or ""
print("@@json" + json.dumps({"sites": sites, "databases": databases, "mysql_root": root}))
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
cat /etc/apache2/sites-enabled/* /etc/httpd/conf/httpd.conf /etc/httpd/conf.d/*.conf /usr/local/apache2/conf/httpd.conf \
    /usr/local/directadmin/data/users/*/httpd.conf 2>/dev/null
true
'''

# Looks into the folders of a website: look <number> <web root> <folder>
# The web root is often a link, such as public_html -> current/public with current -> releases/12. So this follows the
# links one by one, and looks in the folder where they end and in the one above that.
PROBE_SCRIPT = r'''
say() { printf '%s\t' "$n" "$@"; echo; }
real() {
    p=$1
    while [ -n "$p" ] && [ "$p" != / ] && [ "$p" != . ]; do say real "$p" "$(readlink -f "$p")"; p=$(dirname "$p"); done
}
inside() {
    [ -d "$1" ] || return 0
    for f in artisan spark bin/console composer.json index.php; do [ -f "$1/$f" ] && say has "$1" "$f"; done
    for f in .env wp-config.php; do
        [ -r "$1/$f" ] && [ -f "$1/$f" ] && say file "$1" "$f" "$(readlink -f "$1/$f")" "$(base64 < "$1/$f" | tr -d '\n')"
    done
    for f in "$1"/* "$1"/.[!.]*; do [ -L "$f" ] && [ -e "$f" ] && say link "$1" "$(readlink -f "$f")"; done
    return 0
}
look() {
    n=$1
    real "$2"; [ "$2" = "$3" ] || real "$3"
    end=$(readlink -f "$2")
    [ -d "$end" ] && [ -x "$end" ] || return 0
    say end "$end"
    l=$2; i=0
    while [ -L "$l" ] && [ $i -lt 8 ]; do
        t=$(readlink "$l"); i=$((i+1))
        case $t in /*) l=$t ;; *) l=$(dirname "$l")/$t ;; esac
        case $l in *..*) l=$(readlink -f "$(dirname "$l")")/$(basename "$l") ;; esac
        say step "$l"; real "$l"
    done
    inside "$end"; inside "$(dirname "$end")"
}
'''

# Lists the PHP extensions of the other server: modules <version such as 83, or nothing for the usual PHP>
MODULES_SCRIPT = r'''
try() {
    command -v "$1" >/dev/null 2>&1 || return 1
    found=$("$@" -m 2>/dev/null) || return 1
    case $found in *'[PHP Modules]'*) ;; *) return 1 ;; esac
    printf '%s\n' "$found" | while IFS= read -r name; do printf '%s\t%s\n' "$v" "$name"; done
}
modules() {
    v=$1; d=${v%?}.${v#?}
    [ -n "$v" ] || { try php; return 0; }
    for scan in /etc/php/$d/fpm/conf.d /etc/php/$d/apache2/conf.d /etc/php/$d/cgi/conf.d; do
        [ -d "$scan" ] && PHP_INI_SCAN_DIR=$scan && export PHP_INI_SCAN_DIR && try "php$d" && return 0
        unset PHP_INI_SCAN_DIR
    done
    [ -f "/www/server/php/$v/etc/php.ini" ] && try "/www/server/php/$v/bin/php" -c "/www/server/php/$v/etc/php.ini" && return 0
    for php in "/opt/cpanel/ea-php$v/root/usr/bin/php" "/usr/local/php$v/bin/php" "/opt/plesk/php/$d/bin/php" \
        "/opt/alt/php$v/usr/bin/php" "/opt/remi/php$v/root/usr/bin/php" "/usr/local/lsws/lsphp$v/bin/php" "php$d" "php$v"; do
        try "$php" && return 0
    done
    [ "$(php -r 'echo PHP_MAJOR_VERSION, PHP_MINOR_VERSION;' 2>/dev/null)" = "$v" ] && try php
    return 0
}
'''
# Parts of the way PHP is started or of a hosting panel, not extensions that a website can use
NOT_EXTENSIONS = ("cgi-fcgi", "litespeed", "apache2handler", "fpm-fcgi", "i360", "readline")
EXTENSION_WAIT = 1800  # aaPanel compiles most extensions, one at a time
EXTENSION_POLL = 5
EXTENSION_START = 300  # Without a sign of the installation after this time, it is not going on

# Shell code to sign in to MySQL as an administrator, as the usual servers allow it for root
ADMIN_SIGN_INS = [
    "set --",  # ~/.my.cnf, or the root user of the system itself
    "f=/etc/mysql/debian.cnf; [ -r $f ] || exit 1; set -- --defaults-file=$f",
    "f=/usr/local/directadmin/conf/my.cnf; [ -r $f ] || exit 1; set -- --defaults-file=$f",
    "f=/usr/local/directadmin/conf/mysql.conf; [ -r $f ] || exit 1; MYSQL_PWD=$(sed -n 's/^passwd=//p' $f); "
    "export MYSQL_PWD; set -- -u \"$(sed -n 's/^user=//p' $f)\"",
    "f=/etc/psa/.psa.shadow; [ -r $f ] || exit 1; MYSQL_PWD=$(cat $f); export MYSQL_PWD; set -- -u admin",
]
DATABASES_SCRIPT = r'''
for client in mysql mariadb /www/server/mysql/bin/mysql /usr/local/mysql/bin/mysql none; do
    command -v "$client" >/dev/null 2>&1 && break
done
list() {
    n=$1; shift
    admin=$("$client" "$@" --connect-timeout=10 -N -B -e "SELECT 'admin' FROM mysql.user LIMIT 1" 2>/dev/null)
    "$client" "$@" --connect-timeout=10 -N -B -e "SHOW DATABASES" 2>/dev/null |
        while IFS= read -r name; do printf '%s\t%s\t%s\n' "$n" "$admin" "$name"; done
}
'''
SYSTEM_DATABASES = ("information_schema", "performance_schema", "mysql", "sys")

# Folders with much more in them than one website, such as mail and keys, and folders for several websites
HOMES = r"/|/(root|home\d*|www|var|srv|usr|opt|data|mnt|media|etc|tmp)|/home\d*/[^/]+|/www/wwwroot"
SHARED_FOLDERS = HOMES + (r"|/home\d*/[^/]+/(domains|web|www|sites|apps|webapps|htdocs)|/usr/(local|share)"
                          r"|/var/www(/(vhosts|html|sites|clients))?|/(srv|opt|data|mnt)/(www|wwwroot|http|sites|web|apps)")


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


def remote(config, command, script=None):
    ok, out, err = core.run_remote_ssh_command(config, command, script=script)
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
        site["name"] = _site_name(site["domains"])
    return list(sites.values())


def _site_name(domains):
    plain = [d for d in domains if not d.startswith("*.")]
    # example.com is a better name for the website than www.example.com
    return next((d for d in plain if "www." + d in plain), plain[0] if plain else "")


def _run_shell(config, script):
    return remote(config, "sh", core.shell_script(script))


def _aapanel(config, want):
    python = shlex.quote(REMOTE_PANEL + "/pyenv/bin/python")
    argument = shlex.quote(json.dumps([REMOTE_PANEL, want]))
    out = remote(config, "$(command -v %s || command -v python3) - %s" % (python, argument), AAPANEL_SCRIPT)
    if "@@json" not in out:
        raise PanelError("Sign in to the other server as root. Only root can read the websites of aaPanel.")
    data = json.loads(out.rsplit("@@json", 1)[1])
    databases = [{"host": "127.0.0.1", "port": "3306", "name": d["name"], "user": d["username"], "password": d["password"],
                  "driver": "mysql", "pid": d.get("pid")} for d in data["databases"]
                 if (d.get("type") or "MySQL").lower() == "mysql" and d["password"]
                 and not str(d["password"]).startswith("BT-0x:")]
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
        site["linked"] = [d for d in databases if d["pid"] == row["id"]]
        sites.append(site)
    admin = "MYSQL_PWD=%s; export MYSQL_PWD; set -- -u root" % shlex.quote(data["mysql_root"]) if data["mysql_root"] else ""
    return sites, databases, admin


def _folder(config, folder):
    folder = "/" + folder.strip().strip("/")
    script = ("cd %s || exit 1; for d in */; do d=${d%%/}; [ -d \"$d\" ] || continue; r=$d; "
              "for s in public_html current/public public httpdocs htdocs web; do if [ -f \"$d/$s/index.php\" ] || "
              "[ -f \"$d/$s/index.html\" ]; then r=$d/$s; break; fi; done; "
              "printf '%%s\\t%%s\\n' \"$d\" \"$r\"; done" % shlex.quote(folder))
    found = []
    for line in _run_shell(config, script).splitlines():
        name, _, docroot = line.partition("\t")
        found.append({"domains": [name], "docroot": os.path.join(folder, docroot), "php": ""})
    return found


def discover(config, want=()):
    """(kind, websites, databases) of the other server. Private details only come with the websites in `want`."""
    folder = (config.get("folder") or "").strip()
    known, admin = [], ""
    aapanel = remote(config, "[ -d %s ] && echo yes || echo no" % shlex.quote(REMOTE_PANEL + "/class")).strip() == "yes"
    if folder:
        kind, sites = "folder", _merge(_folder(config, folder))
        if aapanel:
            try:
                _, known, admin = _aapanel(config, [])
            except PanelError:
                pass  # Not signed in as root. The websites in the folder can still be migrated.
    elif aapanel:
        kind = "aapanel"
        sites, known, admin = _aapanel(config, list(want))
    else:
        out = _run_shell(config, SERVER_SCRIPT)
        parts = dict(re.findall(r"(?s)@@(\w+)\n(.*?)(?=@@(?:userdata|nginx|apache)\n|\Z)", out))
        found = cpanel_sites(parts.get("cpanel", ""), parts.get("userdata", ""))
        kind = "cpanel" if found else "server"
        sites = _merge(found or nginx_sites(parts.get("nginx", "")) + apache_sites(parts.get("apache", "")))
    sites = _look_inside(config, kind, sites)
    databases = _databases(config, sites, known, admin)
    return kind, sorted(sites, key=lambda s: s["name"] or s["path"]), databases


def _databases(config, sites, known, admin):
    """Every MySQL database of the other server that we can read, with the best way to sign in."""
    known = [d for s in sites for d in s["databases"]] + known
    users = {(d["user"], d["password"]): d for d in known if d["user"] and d["host"] in LOCAL_HOSTS}
    sign_ins = ([admin] if admin else []) + ADMIN_SIGN_INS + [core.db_sign_in(d) for d in users.values()]
    script = DATABASES_SCRIPT + "\n".join("try%d() {\n%s\nlist %d \"$@\"\n}\n(try%d)" % (i, code, i, i)
                                         for i, code in enumerate(sign_ins))
    found = {}
    for line in _run_shell(config, script + "\ntrue\n").splitlines():
        number, is_admin, name = (line.split("\t") + ["", ""])[:3]
        if number.isdigit() and name and name.lower() not in SYSTEM_DATABASES:
            if name not in found or is_admin and not found[name]["is_admin"]:
                found[name] = {"name": name, "admin": sign_ins[int(number)], "is_admin": bool(is_admin)}
    for name, item in found.items():
        account = next((d for d in known if d["name"] == name and d["host"] in LOCAL_HOSTS), {})
        item.update(host="127.0.0.1", port="3306", user=account.get("user", ""), password=account.get("password", ""),
                    site=next((s["name"] for s in sites if any(d["name"] == name for d in s["databases"])), ""))
    for db in known:
        if db["host"] in LOCAL_HOSTS and found.get(db["name"], {}).get("is_admin"):
            db["admin"] = found[db["name"]]["admin"]
    return sorted(found.values(), key=lambda d: d["name"])


def _look_inside(config, kind, sites):
    """Finds out which folder has the whole website in it, and which database it uses."""
    calls = ["look %d %s %s" % (i, shlex.quote(s["docroot"]), shlex.quote(s["path"])) for i, s in enumerate(sites)]
    out = _run_shell(config, PROBE_SCRIPT + "\n".join(calls) + "\ntrue\n") if calls else ""
    facts = [{"real": {}, "end": "", "step": [], "has": set(), "file": [], "link": []} for _ in sites]
    for line in out.splitlines():
        parts = line.rstrip("\t").split("\t")
        if len(parts) < 3 or not parts[0].isdigit() or int(parts[0]) >= len(sites):
            continue
        fact, what, rest = facts[int(parts[0])], parts[1], parts[2:]
        if what == "real" and len(rest) == 2:
            fact["real"][rest[0]] = rest[1]
        elif what == "has" and len(rest) == 2:
            fact["has"].add((rest[0], rest[1]))
        elif what == "file" and len(rest) == 4:
            fact["file"].append(rest)
        elif what == "end":
            fact["end"] = rest[0]
        elif what == "step":
            fact["step"].append(rest[0])
        elif what == "link" and len(rest) == 2:
            fact["link"].append(rest)

    result, by_end = [], {}
    for site, fact in zip(sites, facts):
        same = by_end.get(fact["end"]) if fact["end"] and kind != "aapanel" else None
        if same:  # Two names for one folder, such as private_html -> public_html
            same["domains"] += [d for d in site["domains"] if d not in same["domains"]]
            same["name"] = _site_name(same["domains"])
            same["php"] = same["php"] or site["php"]
            continue
        site["fact"] = fact
        by_end[fact["end"]] = site
        result.append(site)
    names = {}
    for site in result:
        _read_settings(site)
        _choose_folder(site, kind, result)
        names.setdefault(site["name"], []).append(site)
    if kind != "aapanel":  # The same name for HTTP and HTTPS with different folders: the one that works
        result = [s for s in result if not s["name"] or s is next((x for x in names[s["name"]] if not x.get("problem")),
                                                                 names[s["name"]][0])]
    for site in result:
        _exclude_others(site, result)
    for site in result:
        site.pop("fact")
    return result


def _inside(path, folder):
    return (path + "/").startswith(folder.rstrip("/") + "/")


def _logical(site, path):
    """The path as the website itself would name it, when a folder above it is a link."""
    real = site["fact"]["real"]
    for start in [site["docroot"]] + [os.path.normpath(s) for s in site["fact"]["step"]]:
        folder = os.path.dirname(start)
        while folder not in ("/", ""):
            if real.get(folder) and _inside(path, real[folder]):
                return os.path.normpath(folder + path[len(real[folder].rstrip("/")):])
            folder = os.path.dirname(folder)
    return path


def _choose_folder(site, kind, sites):
    """Sets path, the folder to copy, and run, the web root inside it."""
    fact = site["fact"]
    docroot, end = site["docroot"], fact["end"]
    site["run"], site["app_run"], site["needs"] = "/", "", [docroot]
    if not end:
        site.setdefault("problem", "The folder %s cannot be read" % docroot)
        return
    if not site["name"]:
        site.setdefault("problem", "No domain name was found for this folder")
    above = os.path.dirname(end)

    def has(folder, *names):
        return any((folder, n) in fact["has"] or any(f[0] == folder and f[1] == n for f in fact["file"]) for n in names)
    # The program is often one folder above the web root.
    app = end
    certain = has(above, "artisan", "spark", "bin/console")
    likely = has(above, ".env", "composer.json", "wp-config.php") and not has(end, ".env", "wp-config.php", "artisan") and (
        not any(above in (s["fact"]["end"], os.path.dirname(s["fact"]["end"])) for s in sites if s is not site))
    names = (above, _logical(site, above))
    if (certain or likely) and any(re.fullmatch(HOMES, n) for n in names):
        if certain or has(above, ".env"):
            # That folder also has mail and keys in it, so it must not become a website folder.
            site.setdefault("problem", "The app is directly in %s. Use Folder Sync for it" % above)
    elif certain or likely and not any(re.fullmatch(SHARED_FOLDERS, n) for n in names):
        app = above

    app_path, end_path = _logical(site, app), _logical(site, end)
    needs = [app_path, end_path] + ([site["path"]] if kind == "aapanel" else [])

    def fits(folder):
        others = {s["docroot"] for s in sites if s is not site and _inside(s["docroot"], folder)
                  and not _inside(s["docroot"], app_path) and not _inside(s["docroot"], docroot)}
        return folder == app_path or folder == site["path"] and kind == "aapanel" or (
            not re.fullmatch(SHARED_FOLDERS, folder) and len(others) < 3)
    for start in [docroot] + [os.path.normpath(s) for s in fact["step"]] + [end_path]:
        path = os.path.commonpath([start] + needs)
        if fits(path):
            break
    else:
        start, path = end_path, app_path
    # Links to settings and uploads, such as .env -> ../../shared/.env, only work when their target comes along.
    for target in (_logical(site, link[1]) for link in fact["link"] if link[0] in (app, end)):
        wider = os.path.commonpath([path, target])
        if fits(wider):
            path = wider
            needs.append(target)
    site["path"], site["needs"] = path, needs + [start]
    site["real_path"] = next((real for logical, real in fact["real"].items() if logical == path), path)
    site["run"] = "/" + os.path.relpath(start, path) if start != path else "/"
    if site["app"] == "laravel" and _inside(app_path, path):
        site["app_run"] = os.path.relpath(app_path, path)
    if site["config"]:
        config = site["config"]
        place = os.path.join(_logical(site, config["folder"]), config["name"])
        config["file"] = os.path.relpath(place, path) if _inside(place, path) else ""


def _exclude_others(site, sites):
    """A website inside the folder of another one is not part of it."""
    site["exclude"] = sorted({"/" + os.path.relpath(o["path"], site["path"]) for o in sites
                              if o["path"] != site["path"] and _inside(o["path"], site["path"])
                              and not any(_inside(need, o["path"]) for need in site["needs"])})


def _read_settings(site):
    fact = site["fact"]
    end, above = fact["end"], os.path.dirname(fact["end"])
    site["app"] = "laravel" if (above, "artisan") in fact["has"] or (end, "artisan") in fact["has"] else ""
    site["config"] = None
    order = [(above, ".env"), (end, ".env"), (end, "wp-config.php"), (above, "wp-config.php")]
    for folder, name, real, content in sorted((f for f in fact["file"] if (f[0], f[1]) in order),
                                              key=lambda f: order.index((f[0], f[1]))):
        text = base64.b64decode(content).decode("utf-8", "surrogateescape")
        if name == "wp-config.php":
            site["app"] = site["app"] or "wordpress"
        elif not site.get("name"):
            url = core.parse_env(text).get("APP_URL", "")
            site["domains"] = _clean_domains([re.sub(r"^https?://|[:/].*$", "", url)])
            site["name"] = site["domains"][0] if site["domains"] else ""
        db = (core.db_from_env if name == ".env" else core.db_from_wp_config)(text)
        if db["name"] and not site["config"]:
            site["config"] = {"kind": "env" if name == ".env" else "wp_config", "folder": folder, "name": name,
                              "real": real, "text": text, "db": db}
    databases = list(site.pop("linked", []))
    db = (site["config"] or {}).get("db")
    if db and db["driver"] in ("mysql", "mariadb") and db["user"]:
        # The settings of the website itself are the best proof of which database it uses.
        databases = [db] + [d for d in databases if d["name"] != db["name"]]
    elif db and db["driver"] not in ("mysql", "mariadb", "sqlite"):
        site["other_db"] = db["driver"]
    site["databases"] = databases
    site["no_database"] = not databases and not (db and db["driver"] == "sqlite") and not site.get("other_db") and (
        (end, "index.php") in fact["has"])


def scan_websites(config):
    try:
        sign_in(config)
        kind, sites, databases = discover(config)
        here = {s["name"]: s["path"] for s in core.read_local_sites()}
        try:
            local_dbs = core.local_databases()
        except RuntimeError as e:
            local_dbs = {}
            core.log_error("LOCAL_MYSQL", str(e))
        extensions = _missing_extensions(config, sites)
    except (PanelError, ValueError) as e:
        core.print_result(False, str(e))
    core.print_result(True, "Success", {"kind": kind, "websites": [{
        "name": s["name"], "domains": s["domains"], "path": s["path"], "app": s["app"], "php": s["php"],
        "running": s.get("running", True), "ssl": s.get("ssl", False), "problem": s.get("problem", ""),
        "here": s["name"] in here, "other_db": s.get("other_db", ""),
        "no_database": s["no_database"], "php_here": extensions.get(s["name"], ("", []))[0],
        "missing_extensions": extensions.get(s["name"], ("", []))[1],
        "databases": [{"name": d["name"], "here": bool(local_dbs.get(d["name"]))} for d in s["databases"]],
    } for s in sites], "databases": [{"name": d["name"], "site": d["site"], "here": bool(local_dbs.get(d["name"]))}
                                     for d in databases], "all_databases": any(d["is_admin"] for d in databases)})


# -- PHP extensions --------------------------------------------------------------

def _extension(name):
    """One name for an extension, from the output of "php -m", a file name or the list of aaPanel."""
    name = re.sub(r"\.so$", "", name.strip().lower().rsplit("/", 1)[-1])
    return "ioncube" if "ioncube" in name else re.sub(r"^zend (?=opcache)", "", name)


def _extensions(lines):
    return {_extension(line) for line in lines if line.strip() and not line.startswith("[")} - set(NOT_EXTENSIONS)


def _local_extensions(version):
    folder = os.path.join(core.PHP_FOLDER, version)
    try:
        result = subprocess.run([folder + "/bin/php", "-c", folder + "/etc/php.ini", "-m"], stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, universal_newlines=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    # Before the first heading there can be warnings about extensions that do not load.
    return _extensions(result.stdout.partition("[PHP Modules]")[2].splitlines()) or None


def _missing_extensions(config, sites):
    """{website: (PHP version here, extensions that only the other server has)}. None when that cannot be found out."""
    sites = [s for s in sites if not s.get("problem") and s["php"] != "00"]
    versions = sorted({s["php"] for s in sites})
    there = {v: [] for v in versions}
    if versions:
        script = MODULES_SCRIPT + "".join("(modules %s)\n" % shlex.quote(v) for v in versions) + "true\n"
        for line in _run_shell(config, script).splitlines():
            version, tab, name = line.partition("\t")
            if tab and version in there:
                there[version].append(name)
    installed = [v for v in (os.listdir(core.PHP_FOLDER) if os.path.isdir(core.PHP_FOLDER) else [])
                 if v.isdigit() and os.path.exists(os.path.join(core.PHP_FOLDER, v, "bin/php"))]
    local_sites = {s["name"] for s in core.read_local_sites()}
    here, result = {}, {}
    for site in sites:
        version = core.get_site_php_version(site["name"]) if site["name"] in local_sites else None
        version = version or _pick_php(site["php"], installed)
        if version == "00":
            continue
        if version not in here:
            here[version] = _local_extensions(version)
        known = there[site["php"]] and here[version] is not None
        result[site["name"]] = (version, sorted(_extensions(there[site["php"]]) - here[version]) if known else None)
    return result


def _installers(version):
    """What aaPanel can install for a PHP version: {extension: (name in aaPanel, still busy with it)}"""
    with panel_api.opened():
        reply = panel_api.call("ajax", "GetPHPConfig", version=version)
    found = {}
    for lib in (reply.get("libs") if isinstance(reply, dict) else None) or []:
        if version in re.findall(r"\d+", str(lib.get("versions") or version)):
            for name in (lib.get("name"), lib.get("check")):
                if name:
                    # task: -1 is running, 0 is waiting, 1 is nothing to do
                    found[_extension(str(name))] = (str(lib.get("name")), str(lib.get("task", "")) in ("-1", "0"))
    if not found:
        raise PanelError("aaPanel did not give its list of PHP extensions.")
    return found


def _install_extensions(job, item, needed):
    """needed: {PHP version here: extensions}"""
    todo = [(version, name) for version in sorted(needed) for name in sorted(needed[version])]
    failed, unavailable = [], []
    for number, (version, name) in enumerate(todo):
        label = "%s (PHP %s)" % (name, _php_name(version))
        try:
            installer = _installers(version).get(name)
            if not installer:
                unavailable.append(label)
                continue
            step = "Installing %s, %d of %d" % (label, number + 1, len(todo))
            job.step(item, step)
            if not installer[1]:
                with panel_api.opened():
                    panel_api.run("files", "InstallSoft", name=installer[0], version=version, type="1")
            _wait_for_extension(job, item, version, name, step)
            job.log("%s is installed." % label)
        except PanelError as e:
            job.log("Error: %s: %s" % (label, e))
            failed.append("%s: %s" % (label, e))
    if unavailable:
        job.note(item, "aaPanel cannot install these, so check if a website needs them: %s." % ", ".join(unavailable))
    if failed:
        raise PanelError(" ".join(failed))


def _wait_for_extension(job, item, version, name, step):
    start = checked = time.time()
    seen = False
    while name not in (_local_extensions(version) or ()):
        now = time.time()
        if now - start > EXTENSION_WAIT:
            raise PanelError("The installation takes too long. See the task list in aaPanel.")
        if now - checked >= 4 * EXTENSION_POLL:
            checked = now
            busy = _installers(version).get(name, ("", False))[1]
            if not busy and (seen or now - start > EXTENSION_START) and name not in (_local_extensions(version) or ()):
                raise PanelError("The installation failed. See the task list in aaPanel.")
            seen = seen or busy
        if now - job.saved > 30:
            item["step"] = "%s, %d min" % (step, (now - start) // 60)
            job.save()
        time.sleep(EXTENSION_POLL)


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
    others = config.get("other_databases") or []
    others = [str(n) for n in (json.loads(others) if isinstance(others, str) else others)]
    job = Job(config, names + (["Databases"] if others else []))
    job.log("Migration of %d website(s)%s started at %s" % (
        len(names), " and %d database(s)" % len(others) if others else "", time.strftime("%Y-%m-%d %H:%M:%S")))
    job.save()
    try:
        sign_in(config)
        kind, found, databases = discover(config, want=names)
        job.log("The other server: %s, %s" % (config["host"], KINDS[kind]))
        found = {s["name"]: s for s in found}
        state = {"kind": kind, "copied": {}, "tried": set(),
                 "before": core.local_databases() if _on(config, "databases") or others else {}}
        needed = {}
        if _on(config, "extensions"):
            for name, (version, missing) in _missing_extensions(config, [found[n] for n in names if n in found]).items():
                if missing is None:
                    job.note(next(i for i in job.sites if i["name"] == name),
                             "The PHP extensions could not be compared with those of the other server.")
                needed.setdefault(version, set()).update(missing or [])
            job.log("Missing PHP extensions: %s" % (", ".join(
                "%s (PHP %s)" % (n, _php_name(v)) for v in sorted(needed) for n in sorted(needed[v])) or "none"))
    except (PanelError, RuntimeError, ValueError) as e:
        job.log("Error: %s" % e)
        for item in job.sites:
            item["state"] = "failed"
        job.save("error", str(e))
        core.print_result(False, str(e))

    # The extensions come first, because the commands of Laravel need them too.
    if any(needed.values()):
        job.sites.insert(0, {"name": "PHP extensions", "state": "waiting", "step": "", "notes": []})
    first = len(job.sites) - len(names) - bool(others)
    for number, item in enumerate(job.sites):
        job.log("\n========== %s ==========" % item["name"])
        item["state"] = "running"
        job.progress = int(100.0 * number / len(job.sites))
        try:
            if number < first:
                _install_extensions(job, item, needed)
            elif number == first + len(names):
                _migrate_databases(config, job, item, databases, others, state)
            else:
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

    failed = sum(1 for item in job.sites[first:first + len(names)] if item["state"] == "failed")
    job.progress, job.speed, job.eta = 100, "", ""
    message = "%d of %d websites could not be migrated." % (failed, len(names)) if failed else ""
    if others and job.sites[-1]["state"] == "failed":
        message = (message + " Some databases could not be copied.").strip()
    if first and job.sites[0]["state"] == "failed":
        message = (message + " Some PHP extensions could not be installed.").strip()
    job.log("\n" + (message or "Finished."))
    job.save("error" if message else "success", message)
    core.print_result(not message, message or "Finished.")


def _migrate_databases(config, job, item, databases, names, state):
    """The databases that did not come with one of the websites."""
    found = {d["name"]: d for d in databases}
    todo = [n for n in names if n not in state["tried"]]
    skipped, errors = [], []
    for number, name in enumerate(todo):
        if name not in found:
            errors.append("The database %s was not found on the other server." % name)
        elif state["before"].get(name) and not _on(config, "replace_databases"):
            skipped.append(name)
        else:
            job.step(item, "Copying database %s (%d of %d)" % (name, number + 1, len(todo)))
            _copy_database(config, job, found[name], state, errors)
    if skipped:
        job.note(item, "Not copied, because they already exist here: %s." % ", ".join(skipped))
    if errors:
        raise PanelError(" ".join(errors))


def _copy_database(config, job, db, state, errors, site_id=0):
    """The (user, password) for the copy, or None after adding the reason to errors."""
    state["tried"].add(db["name"])
    try:
        state["copied"][db["name"]] = core.copy_database(config, db, job.log, site_id=site_id)
        return state["copied"][db["name"]]
    except RuntimeError as e:
        if db["name"] not in state["before"]:  # Half a database would be in the way of the next try.
            core.run_local_mysql_query("DROP DATABASE IF EXISTS " + core.sql_name(db["name"]), core.get_local_mysql_root())
        errors.append(str(e))
        job.log("Error: %s" % e)
        return None


def _on(config, name):
    return str(config.get(name, "")) in ("1", "true", "True")


def _migrate(config, job, item, site, state, number):
    local = next((s for s in core.read_local_sites() if s["name"] == site["name"]), None)
    if _on(config, "files"):
        if local:
            job.log("The website already exists here, in %s." % local["path"])
            if not _rewrite_rules(site["name"]).strip():
                _rewrite(job, item, site)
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
        _repair_links(job, site, os.path.normpath(local["path"]))

    changes, errors = {}, []
    if _on(config, "databases"):
        if site.get("other_db"):
            job.note(item, "The %s database was not copied. Only MySQL and MariaDB are supported." % site["other_db"])
        elif site.get("no_database"):
            job.note(item, "No database was copied, because no database settings were found for this website.")
        for db in site["databases"]:
            account = state["copied"].get(db["name"])
            if account is None:
                if state["before"].get(db["name"]) and not _on(config, "replace_databases"):
                    job.note(item, "The database %s was not copied, because it already exists here." % db["name"])
                    state["tried"].add(db["name"])
                    # The settings that came with the files have the user and password of the other server.
                    account = core.existing_db_account(db["name"]) if _on(config, "files") else None
                else:
                    job.step(item, "Copying database %s" % db["name"])
                    # The files still have to be finished, and the other databases can be fine.
                    account = _copy_database(config, job, db, state, errors, (local or {}).get("id") or 0)
                if account is None:
                    continue
            if site["config"] and db is site["config"]["db"]:
                changes = _db_changes(db, account)

    if local and _on(config, "files"):
        if site["config"]:
            _apply_changes(job, item, site, os.path.normpath(local["path"]), changes)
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
    taken = any(os.path.normpath(s["path"] or "/") == path for s in core.read_local_sites())
    if kind == "aapanel" and os.path.dirname(path) == WEB_ROOT and not taken:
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


def _choose_php(wanted):
    return _pick_php(wanted, [str(v.get("version")) for v in panel_api.call("site", "GetPHPVersion") or []
                              if isinstance(v, dict)])


def _pick_php(wanted, installed):
    versions = sorted((v for v in installed if v.isdigit() and v != "00"), key=int)
    if wanted == "00" or not versions or wanted in versions:
        return wanted if wanted in versions else "00"
    newer = [v for v in versions if wanted and int(v) > int(wanted)]
    return newer[0] if newer else versions[-1]


def _php_name(version):
    return "%s.%s" % (version[0], version[1:])


def _create(job, item, site, path, kind):
    with panel_api.opened():
        php = _choose_php(site["php"])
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
        _rewrite(job, item, site)
        if site.get("ssl"):
            _certificate(job, item, site)
        else:
            job.log("There is no SSL certificate to copy.")
    return local


def _rewrite_rules(name):
    try:
        with open(os.path.join(PANEL_PATH, "vhost/rewrite/%s.conf" % name)) as f:
            return f.read()
    except OSError:
        return ""


def _rewrite(job, item, site):
    nginx = os.path.join(SETUP, "nginx/sbin/nginx")
    # Rules for Apache are in .htaccess files, which are copied with the website.
    choices = [text for text in (site.get("rewrite", "").strip(), REWRITES.get(site["app"], "")) if text]
    if not choices or not os.path.exists(nginx):
        return
    path = os.path.join(PANEL_PATH, "vhost/rewrite/%s.conf" % site["name"])
    before = _rewrite_rules(site["name"])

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


def _repair_links(job, site, path):
    """Links with the full path of the other server get the same place here."""
    sources = [s for s in {site["path"], site.get("real_path") or site["path"]} if s != path]
    count = 0
    for folder, folders, files in os.walk(path) if sources else ():
        for name in folders + files:
            link = os.path.join(folder, name)
            target = os.readlink(link) if os.path.islink(link) else ""
            source = next((s for s in sources if target.startswith("/") and _inside(target, s)), None)
            if source:
                os.remove(link)
                os.symlink(os.path.relpath(path + target[len(source):], folder), link)
                count += 1
    if count:
        job.log("Links changed to the folder on this server: %d" % count)


def _apply_changes(job, item, site, path, changes):
    config = site["config"]
    name = os.path.join(path, config["file"] or config["name"])
    try:
        if not config["file"]:
            if changes:
                raise OSError(0, "the file is outside the website")
            return
        if not os.path.exists(name) or not _inside(os.path.realpath(name), os.path.realpath(path)):
            # It was a link to a file outside the folder that was copied.
            if not _inside(os.path.realpath(os.path.dirname(name)), os.path.realpath(path)):
                raise OSError(0, "it is outside the website")
            if os.path.lexists(name):
                os.remove(name)
            with open(name, "w", encoding="utf-8", errors="surrogateescape", newline="") as f:
                f.write(config["text"])
            os.chmod(name, 0o640)
            job.log("Copied %s from outside the website folder." % config["name"])
        if changes:
            core.change_db_settings(name, config["kind"], changes)
            job.log("Changed the database %s in %s." % (", ".join(sorted(changes)), name))
    except OSError as e:
        job.note(item, "The database settings in %s could not be changed (%s). The password of the database is in aaPanel "
                       "under Databases." % (name, e.strerror))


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
    if not os.path.isdir(path + site["run"]):
        raise PanelError("The folder %s is not in the copy, so the website cannot work. See the log." % (path + site["run"]))
    # The panel wants the folder to exist, so this has to wait for the files.
    if site["run"] != "/" and _docroot(site["name"]) in ("", path):
        try:
            with panel_api.opened():
                panel_api.run("site", "SetSiteRunPath", id=local["id"], runPath=site["run"])
            job.log("Running directory set to %s." % site["run"])
        except PanelError as e:
            job.note(item, "Set the running directory of the website to %s yourself. aaPanel said: %s" % (site["run"], e))
    with open(job.log_file, "a") as log:
        artisan = os.path.join(path, site["app_run"]) if site["app_run"] else ""
        result = core.finish_files(dict(config, artisan_dir=os.path.normpath(artisan) if artisan else ""), path, log,
                                   job.log_file)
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
    if result["php_symlink_warning"] or result["php_symlink_issues"]:
        job.note(item, "The PHP function symlink() was not turned on. %s" % (
            result["php_symlink_warning"] or "Take it out of the disabled functions of this PHP version in aaPanel."))


def clean_up(config):
    """After a task was cancelled in the middle of something."""
    panel_api.restore()
    if re.fullmatch(r"\d+_\d+", str(config.get("task_id") or "")):
        for path in glob.glob("/tmp/copy_key_%s_*" % config["task_id"]) + glob.glob(
                "/tmp/db_migrate_%s_*" % config["task_id"]):
            os.remove(path)
    core.print_result(True, "Success")
