"""Run with: python3 -m unittest discover tests"""
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import migrate_websites as m  # noqa: E402
import panel_api  # noqa: E402
import ssh_helper as core  # noqa: E402

NGINX = """
http {  # a comment with a } in it
    server { listen 80; server_name shop.example www.shop.example; return 301 https://$host$request_uri; }
    server {
        listen 443 ssl;
        server_name www.shop.example shop.example;
        root "/var/www/shop/public";
        location ~ \\.(gif|jpg)$ { root /elsewhere; }
        location ~ \\.php$ { fastcgi_pass unix:/run/php/php8.2-fpm.sock; }
    }
    server { server_name _; root /var/www/html; }
}
"""
APACHE = """
<VirtualHost *:80>
    ServerName blog.example:80
    ServerAlias www.blog.example mail.blog.example
    DocumentRoot "/home/blog/public_html"
    # DocumentRoot /nowhere
    SetHandler "proxy:unix:/run/php/php7.4-fpm.sock|fcgi://localhost"
</VirtualHost>
"""


class FindingWebsites(unittest.TestCase):
    def test_nginx(self):
        sites = m._merge(m.nginx_sites(NGINX))
        self.assertEqual([(s["name"], s["docroot"], s["php"]) for s in sites],
                         [("shop.example", "/var/www/shop/public", "82"), ("", "/var/www/html", "")])
        self.assertEqual(sorted(sites[0]["domains"]), ["shop.example", "www.shop.example"])

    def test_apache(self):
        site, = m._merge(m.apache_sites(APACHE))
        self.assertEqual((site["name"], site["docroot"], site["php"]), ("blog.example", "/home/blog/public_html", "74"))
        self.assertEqual(site["domains"], ["blog.example", "www.blog.example"])

    def test_cpanel(self):
        account = json.dumps({"result": {"data": {
            "main_domain": {"domain": "main.example", "documentroot": "/home/u/public_html", "phpversion": "ea-php81",
                            "serveralias": "www.main.example mail.main.example"},
            "addon_domains": [{"domain": "add.example", "documentroot": "/home/u/add.example"}], "sub_domains": []}}})
        self.assertEqual([s["name"] for s in m._merge(m.cpanel_sites(account, ""))], ["main.example", "add.example"])
        userdata = ("main.example: u==root==main==main.example==/home/u/public_html==1.2.3.4:80====0==ea-php81\n"
                    "parked.example: u==root==parked==main.example==/home/u/public_html==1.2.3.4:80====0==\n")
        site, = m._merge(m.cpanel_sites("", userdata))
        self.assertEqual((site["domains"], site["php"]), (["main.example", "parked.example"], "81"))

    def test_php_version(self):
        for text, version in (("include enable-php-83.conf;", "83"), ("unix:/tmp/php-cgi-74.sock", "74"),
                              ("unix:/run/php/php8.1-fpm.sock", "81"), ("ea-php80", "80"), ("index.php", "")):
            self.assertEqual(m.php_version(text), version, text)

    def test_names_from_the_other_server_cannot_become_paths(self):
        rows = [{"id": i, "name": name, "path": "/www/wwwroot/x%d" % i, "status": "1", "ps": "", "project_type": "PHP",
                 "domains": [], "conf": ""} for i, name in enumerate(["../../etc/x", "a/b", "good.example", "..", "with-dash"])]
        with mock.patch.object(m, "remote", return_value="@@json" + json.dumps(
                {"sites": rows, "databases": [], "mysql_root": ""})):
            sites, _, _ = m._aapanel({}, [])
        self.assertEqual([bool(s.get("problem")) for s in sites], [True, True, False, True, False])


LARAVEL = "DB_CONNECTION=mysql\nDB_DATABASE=shop\nDB_USERNAME=shop\nDB_PASSWORD=pw\n"


class ChoosingTheFolder(unittest.TestCase):
    """Runs the real shell script on real folders and links."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = os.path.realpath(folder.name)
        for name in ("HOMES", "SHARED_FOLDERS"):
            rule = "%s(%s)|/|%s" % (re.escape(self.root), getattr(m, name), re.escape(self.root))
            self.enterContext(mock.patch.object(m, name, rule))

    def make(self, *files):
        for name in files:
            name, _, text = name.partition(":")
            os.makedirs(os.path.dirname(self.root + name), exist_ok=True)
            with open(self.root + name, "w") as f:
                f.write(text)

    def link(self, name, target):
        os.makedirs(os.path.dirname(self.root + name), exist_ok=True)
        os.symlink(target.replace("ROOT", self.root), self.root + name)

    def look(self, *docroots, kind="server", path=None):
        sites = [{"domains": ["s%d.example" % i], "name": "s%d.example" % i, "docroot": self.root + d, "php": "",
                  "path": self.root + (path or d)} for i, d in enumerate(docroots)]

        def remote(config, command, script=None):
            return subprocess.run(command, shell=True, input=script, stdout=subprocess.PIPE, universal_newlines=True).stdout
        with mock.patch.object(m, "remote", remote):
            return m._look_inside({}, kind, sites)

    def check(self, site, path, run, config="", database="shop"):
        self.assertEqual(site.get("problem"), None)
        self.assertEqual((site["path"][len(self.root):], site["run"]), (path, run))
        self.assertEqual((site["config"] or {}).get("file", ""), config)
        self.assertEqual([d["name"] for d in site["databases"]], [database] if database else [])

    def deployer(self, base, env="../../shared/.env"):
        self.make(base + "/releases/12/artisan", base + "/releases/12/public/index.php", base + "/shared/.env:" + LARAVEL,
                  base + "/shared/storage/app/x")
        self.link(base + "/releases/12/.env", env)
        self.link(base + "/releases/12/storage", "../../shared/storage")
        self.link(base + "/current", "releases/12")

    def test_directadmin_with_deployer(self):
        base = "/home/u/domains/shop.example"
        self.deployer(base)
        self.link(base + "/public_html", "./current/public")
        self.link(base + "/private_html", "./public_html")
        site, = self.look(base + "/public_html", base + "/private_html")
        self.check(site, base, "/public_html", "releases/12/.env")
        self.assertEqual((site["app"], site["domains"]), ("laravel", ["s0.example", "s1.example"]))

    def test_deployer_with_full_paths(self):
        self.deployer("/var/www/shop", "ROOT/var/www/shop/shared/.env")
        site, = self.look("/var/www/shop/current/public")
        self.check(site, "/var/www/shop", "/current/public", "current/.env")

    def test_cpanel_home_with_a_link_to_the_app(self):
        self.deployer("/home/u/shop")
        self.link("/home/u/public_html", "shop/current/public")
        site, = self.look("/home/u/public_html")
        self.check(site, "/home/u/shop", "/current/public", "releases/12/.env")

    def test_link_to_a_folder_somewhere_else(self):
        self.make("/srv/shop/artisan", "/srv/shop/.env:" + LARAVEL, "/srv/shop/public/index.php")
        self.link("/var/www/html/shop", "ROOT/srv/shop/public")
        self.check(self.look("/var/www/html/shop")[0], "/srv/shop", "/public", ".env")

    def test_other_programs_above_the_web_root(self):
        self.make("/var/www/api/composer.json", "/var/www/api/.env:" + LARAVEL, "/var/www/api/web/index.php")
        self.check(self.look("/var/www/api/web")[0], "/var/www/api", "/web", ".env")

    def test_aapanel_website_folder_is_the_public_folder(self):
        base = "/www/wwwroot/shop.example"
        self.make(base + "/artisan", base + "/.env:" + LARAVEL, base + "/public/index.php")
        self.check(self.look(base + "/public", kind="aapanel")[0], base, "/public", ".env")

    def test_aapanel_website_with_releases(self):
        base = "/www/wwwroot/shop.example"
        self.deployer(base)
        self.check(self.look(base + "/current/public", kind="aapanel", path=base)[0], base, "/current/public", "current/.env")

    def test_plain_websites_stay_as_they_are(self):
        wordpress = ":define('DB_NAME', 'shop'); define('DB_USER', 'shop');"
        self.make("/home/u/public_html/wp-config.php" + wordpress, "/home/u/public_html/index.php", "/home/u/.env:X=1",
                  "/var/www/html/index.php", "/var/www/composer.json", "/home/u/domains/a.example/public_html/index.html")
        blog, page, static = self.look("/home/u/public_html", "/var/www/html", "/home/u/domains/a.example/public_html")
        self.check(blog, "/home/u/public_html", "/", "wp-config.php")
        self.check(page, "/var/www/html", "/", database="")
        self.check(static, "/home/u/domains/a.example/public_html", "/", database="")
        self.assertEqual([s["no_database"] for s in (blog, page, static)], [False, True, False])

    def test_an_app_directly_in_a_home_folder_is_refused(self):
        self.make("/home/u/artisan", "/home/u/public_html/index.php")
        self.assertIn("Use Folder Sync", self.look("/home/u/public_html")[0]["problem"])

    def test_other_websites_inside_are_left_out_unless_needed(self):
        base = "/home/u/domains/shop.example"
        self.deployer(base + "/v2")
        self.link(base + "/public_html", "v2/current/public")
        self.make(base + "/old/index.php", base + "/v2/releases/12/public/blog/index.php")
        shop, old, blog = self.look(base + "/public_html", base + "/old", base + "/public_html/blog")
        self.check(shop, base, "/public_html", "v2/releases/12/.env")
        self.assertEqual(shop["exclude"], ["/old", "/public_html/blog"])

    def test_links_are_repaired(self):
        self.deployer("/new", "/var/www/shop/shared/.env")
        self.link("/new/outside", "/etc/hosts")
        m._repair_links(mock.Mock(), {"path": "/var/www/shop"}, self.root + "/new")
        self.assertEqual(os.readlink(self.root + "/new/releases/12/.env"), "../../shared/.env")
        self.assertEqual(os.readlink(self.root + "/new/outside"), "/etc/hosts")

    def test_settings_are_never_written_outside_the_website(self):
        self.make("/victim:keep", "/new/index.php")
        self.link("/new/.env", "ROOT/victim")
        site = {"config": {"file": ".env", "name": ".env", "kind": "env", "text": LARAVEL}}
        m._apply_changes(mock.Mock(), {}, site, self.root + "/new", {"password": "changed"})
        with open(self.root + "/victim") as f:
            self.assertEqual(f.read(), "keep")
        with open(self.root + "/new/.env") as f:
            self.assertEqual(core.db_from_env(f.read())["password"], "changed")


class DatabaseSettings(unittest.TestCase):
    def test_env(self):
        db = core.db_from_env('#DB_HOST=x\nexport DB_HOST=db.example:3307\nDB_DATABASE=shop # main\nDB_USERNAME=u\nDB_PASSWORD="a\\"b #c"\n')
        self.assertEqual((db["host"], db["port"], db["name"], db["user"], db["password"]),
                         ("db.example", "3307", "shop", "u", 'a"b #c'))

    def test_changes_can_be_read_back(self):
        env = "APP=1\nDB_HOST=old\nDB_DATABASE=shop\nDB_USERNAME=u\nDB_PASSWORD='p'\nMAIL=2\n"
        wp = "<?php\ndefine( 'DB_NAME', 'shop' );\ndefine(\"DB_USER\", \"u\");\ndefine('DB_PASSWORD', 'it\\'s');\ndefine('DB_HOST', 'old');\n$x = 1;\n"
        for kind, text, read in (("env", env, core.db_from_env), ("wp_config", wp, core.db_from_wp_config)):
            for password in ("simple", "q'uo\"te \\ $x #1"):
                with tempfile.NamedTemporaryFile("w+", suffix=".txt") as f:
                    f.write(text)
                    f.flush()
                    core.change_db_settings(f.name, kind, {"host": "127.0.0.1", "port": "3306", "user": "n", "password": password})
                    with open(f.name) as changed:
                        result = changed.read()
                db = read(result)
                self.assertEqual((db["host"], db["name"], db["user"], db["password"]), ("127.0.0.1", "shop", "n", password))
                self.assertIn("MAIL=2" if kind == "env" else "$x = 1;", result)

    def test_accounts_in_use_are_never_changed(self):
        with mock.patch.object(core, "query_rows", return_value=["app"]), \
                mock.patch.object(core, "saved_db_password", return_value=""):
            for user, works, same in (("root", True, False), ("app", False, False), ("app", True, True)):
                with mock.patch.object(core, "mysql_login_works", return_value=works):
                    self.assertEqual(core.local_db_account("shop", user, "pw") == (user, "pw"), same)

    def test_half_a_database_is_removed_but_not_one_that_was_here(self):
        db = {"name": "shop", "user": "u", "password": "p", "host": "localhost", "port": "3306"}
        site = {"databases": [db], "config": None}
        for before, removed in (({}, True), ({"shop": False}, False), ({"shop": True}, False)):
            with mock.patch.object(core, "copy_database", side_effect=RuntimeError("stopped")), \
                    mock.patch.object(core, "read_local_sites", return_value=[]), \
                    mock.patch.object(core, "get_local_mysql_root", return_value=""), \
                    mock.patch.object(core, "run_local_mysql_query") as query:
                site["name"] = "shop.example"
                with self.assertRaisesRegex(panel_api.PanelError, "stopped"):
                    m._migrate({"databases": 1, "replace_databases": 1}, mock.Mock(), {}, site,
                               {"kind": "server", "copied": {}, "tried": set(), "before": before}, 0)
                self.assertEqual(query.called, removed)

    def test_a_database_that_stays_keeps_its_own_account(self):
        db = {"name": "shop", "user": "u", "password": "p", "host": "localhost", "port": "3306"}
        site = {"name": "shop.example", "databases": [db], "config": {"db": db}, "path": "/x"}
        for account, changes in ((("shop_local", "q"), {"user": "shop_local", "password": "q"}), (("u", "p"), {}), (None, {})):
            with mock.patch.object(core, "existing_db_account", return_value=account), \
                    mock.patch.object(core, "read_local_sites", return_value=[{"name": "shop.example", "path": "/x", "id": 1}]), \
                    mock.patch.multiple(m, _copy_files=mock.DEFAULT, _rewrite=mock.DEFAULT, _finish=mock.DEFAULT,
                                        _repair_links=mock.DEFAULT, _apply_changes=mock.DEFAULT) as calls:
                m._migrate({"databases": 1, "files": 1}, mock.Mock(), {}, site,
                           {"kind": "server", "copied": {}, "tried": set(), "before": {"shop": True}}, 0)
                self.assertEqual(calls["_apply_changes"].call_args[0][-1], changes)


class PhpExtensions(unittest.TestCase):
    LIBS = {"libs": [{"name": "imagemagick", "check": "imagick.so", "versions": ["83", "84"], "task": "1"},
                     {"name": "opcache", "check": "opcache.so", "versions": ["83"], "task": "1"},
                     {"name": "redis", "check": "redis.so", "versions": ["74"], "task": "1"}]}

    def setUp(self):
        self.calls, self.busy, self.installed = [], [], {"core", "curl"}
        self.enterContext(mock.patch.object(panel_api, "opened"))
        self.enterContext(mock.patch.object(panel_api, "call", self.panel))
        self.enterContext(mock.patch.object(panel_api, "run", self.panel))
        self.enterContext(mock.patch.object(m, "_local_extensions", lambda version: set(self.installed)))
        self.clock = 1000.0
        self.enterContext(mock.patch.object(m.time, "time", lambda: self.clock))
        self.enterContext(mock.patch.object(m.time, "sleep", self.sleep))
        self.job, self.item = mock.Mock(saved=0), {}

    def sleep(self, seconds):
        self.clock += seconds

    def panel(self, module, action, **params):
        if action == "GetPHPConfig":
            busy = self.busy.pop(0) if self.busy else "1"
            if busy == "ready":
                self.installed.add("imagick")
            return {"libs": [dict(lib, task=busy) for lib in self.LIBS["libs"]]}
        self.calls.append(params)
        return {"status": True}

    def test_names(self):
        self.assertEqual(m._extensions(["Core", "", "[Zend Modules]", "Zend OPcache", "the ionCube PHP Loader", "readline"]),
                         {"core", "opcache", "ioncube"})

    def test_installs_and_waits(self):
        self.busy = ["1", "-1", "-1", "ready"]
        m._install_extensions(self.job, self.item, {"83": {"imagick"}})
        self.assertEqual(self.calls, [{"name": "imagemagick", "version": "83", "type": "1"}])
        self.job.note.assert_not_called()

    def test_says_what_was_not_installed(self):
        self.busy = ["1", "-1", "1"]
        with self.assertRaisesRegex(panel_api.PanelError, r"^imagick \(PHP 8.3\): The installation failed"):
            m._install_extensions(self.job, self.item, {"83": {"imagick", "redis"}})
        self.assertIn("redis (PHP 8.3)", self.job.note.call_args[0][1])
        self.assertEqual(len(self.calls), 1)

    def test_gives_up_when_nothing_happens(self):
        with self.assertRaisesRegex(panel_api.PanelError, "failed"):
            m._install_extensions(self.job, self.item, {"83": {"imagick"}})
        self.assertGreater(self.clock, 1000 + m.EXTENSION_START)
        self.busy = ["1"] + ["-1"] * 1000
        with self.assertRaisesRegex(panel_api.PanelError, "too long"):
            m._install_extensions(self.job, self.item, {"83": {"imagick"}})

    def test_compares_with_the_php_that_the_website_gets(self):
        def remote(config, command, script=None):
            self.assertIn("(modules 74)", script)
            return "74\t[PHP Modules]\n74\tCore\n74\tRedis\n74\tgd\n\t\n"
        sites = [{"name": n, "php": p} for n, p in (("a", "74"), ("b", "74"), ("c", "00"), ("d", "81"))]
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(core, "PHP_FOLDER", folder), \
                mock.patch.object(m, "remote", remote), mock.patch.object(core, "read_local_sites", return_value=[{"name": "b"}]), \
                mock.patch.object(core, "get_site_php_version", return_value="84"):
            os.makedirs(folder + "/83/bin")
            open(folder + "/83/bin/php", "w").close()
            self.assertEqual(m._missing_extensions({}, sites), {
                "a": ("83", ["gd", "redis"]), "b": ("84", ["gd", "redis"]), "d": ("83", None)})


class WholeTask(unittest.TestCase):
    def test_order_and_result(self):
        steps = []
        sites = [{"name": n, "php": "83"} for n in ("a.example", "b.example")]
        missing = {"a.example": ("83", ["redis"]), "b.example": ("83", None)}
        with tempfile.TemporaryDirectory() as folder, mock.patch.multiple(
                m, sign_in=mock.DEFAULT, discover=mock.Mock(return_value=("server", sites, [])),
                _missing_extensions=mock.Mock(return_value=missing),
                _install_extensions=lambda job, item, needed: steps.append((item["name"], needed)),
                _migrate=lambda config, job, item, site, state, number: steps.append((item["name"], site["name"])),
                _migrate_databases=lambda config, job, item, *rest: steps.append((item["name"], rest[1]))), \
                mock.patch.object(core, "local_databases", return_value={}), \
                mock.patch.object(core, "print_result") as result, mock.patch.object(m.Job, "__init__", self.job(folder)):
            m.copy_websites({"host": "h", "sites": "a.example,b.example", "extensions": 1, "files": 1,
                             "other_databases": '["x"]'})
            with open(folder + "/status") as f:
                status = json.load(f)
        self.assertEqual(steps, [("PHP extensions", {"83": {"redis"}}), ("a.example", "a.example"),
                                 ("b.example", "b.example"), ("Databases", ["x"])])
        self.assertEqual([s["state"] for s in status["sites"]], ["done", "done", "warning", "done"])
        self.assertEqual((status["status"], result.call_args[0][0]), ("success", True))

    @staticmethod
    def job(folder):
        def start(self, config, names):
            self.log_file, self.status_file = folder + "/log", folder + "/status"
            self.sites = [{"name": n, "state": "waiting", "step": "", "notes": []} for n in names]
            self.progress, self.speed, self.eta, self.saved = 0, "", "", 0
        return start


class PhpSymlink(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.enterContext(mock.patch.object(core, "PHP_FOLDER", folder.name))
        self.call = self.enterContext(mock.patch.object(core.subprocess, "call", return_value=0))
        self.etc = folder.name + "/83/etc"
        os.makedirs(self.etc)

    def write(self, line, name="php.ini"):
        with open(self.etc + "/" + name, "wb") as f:
            f.write(b"; caf\xe9, symlink\r\n;disable_functions = symlink\n" + line.encode() + b"\nmemory_limit = 128M\n")

    def read(self, name="php.ini"):
        with open(self.etc + "/" + name, "rb") as f:
            text = f.read()
        self.assertTrue(text.startswith(b"; caf\xe9, symlink\r\n;disable_functions = symlink\n"))
        return text.decode("latin-1").splitlines()[2:]

    def test_only_symlink_is_taken_out(self):
        for before, after in (("exec,symlink,system", "exec,system"), ("symlink,exec", "exec"), ("exec, symlink", "exec"),
                              ("symlink", ""), ("symlink,exec,symlink", "exec"), ('"exec,symlink"', '"exec"'),
                              ("exec,SYMLINK ; symlink stays", "exec ; symlink stays")):
            self.write("disable_functions = " + before)
            os.chmod(self.etc + "/php.ini", 0o640)
            self.assertTrue(core.symlink_is_off("83"))
            self.assertEqual(core.enable_php_symlink("83"), (True, ""))
            self.assertEqual(self.read(), ["disable_functions = " + after, "memory_limit = 128M"])
            self.assertFalse(core.symlink_is_off("83"))
            self.assertEqual(os.stat(self.etc + "/php.ini").st_mode & 0o777, 0o640)
        self.assertEqual(os.listdir(self.etc), ["php.ini"])

    def test_nothing_happens_when_it_is_on(self):
        for line in ("disable_functions = exec,readlink,my_symlink", "disable_functions =", "x = symlink"):
            self.write(line)
            self.assertEqual(core.enable_php_symlink("83"), (False, ""))
            self.assertEqual(self.read()[0], line)
        self.assertEqual(core.enable_php_symlink("00"), (False, ""))
        self.call.assert_not_called()

    def test_the_command_line_has_its_own_file(self):
        self.write("disable_functions = exec")
        self.write("disable_functions = exec,symlink", "php-cli.ini")
        self.assertEqual(core.enable_php_symlink("83"), (True, ""))
        self.assertEqual(self.read("php-cli.ini")[0], "disable_functions = exec")
        self.assertEqual(self.call.call_args_list, [mock.call(["/etc/init.d/php-fpm-83", "reload"], stdin=mock.ANY,
                                                              stdout=mock.ANY, stderr=mock.ANY)])

    def test_says_when_php_was_not_reloaded(self):
        self.write("disable_functions = symlink")
        self.call.return_value = 1
        self.assertIn("could not be reloaded", core.enable_php_symlink("83")[1])


class PanelApi(unittest.TestCase):
    def test_is_only_open_while_needed(self):
        for config in ({"open": False, "token": "t", "limit_addr": ["8.8.8.8"]},
                       {"open": True, "token": "t", "limit_addr": ["8.8.8.8"]},
                       {"open": True, "token": "t", "limit_addr": ["*"]}):
            with tempfile.TemporaryDirectory() as folder:
                os.mkdir(folder + "/config")
                panel_api._write_json(folder + "/config/api.json", config)
                with mock.patch.object(panel_api, "PANEL_PATH", folder), \
                        mock.patch.object(panel_api, "UNDO_FILE", folder + "/undo.json"):
                    with panel_api.opened():
                        inside = panel_api._read_json(folder + "/config/api.json")
                        self.assertTrue(inside["open"])
                        self.assertEqual("8.8.8.8" in inside["limit_addr"], config["open"] and "*" not in config["limit_addr"])
                    after = panel_api._read_json(folder + "/config/api.json")
                self.assertEqual({k: after[k] for k in config}, config)


if __name__ == "__main__":
    unittest.main()
