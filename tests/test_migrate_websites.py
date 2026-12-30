"""Run with: python3 -m unittest discover tests"""
import json
import os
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
        with mock.patch.object(m, "_run_script", return_value="@@json" + json.dumps({"sites": rows, "databases": []})):
            sites = m._aapanel({}, [])
        self.assertEqual([bool(s.get("problem")) for s in sites], [True, True, False, True, False])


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
                               {"kind": "server", "copied": {}, "before": before}, 0)
                self.assertEqual(query.called, removed)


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
