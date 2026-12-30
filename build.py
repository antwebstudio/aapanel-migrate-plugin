#!/usr/bin/env python3
# coding: utf-8
"""Builds dist/antweb_ssh_migrate.zip, the file to import in aaPanel. Run it after every change to the plugin."""
import glob
import os
import zipfile

ROOT = os.path.dirname(os.path.abspath(__file__))
TARGET = os.path.join(ROOT, 'dist/antweb_ssh_migrate.zip')
FILES = ['info.json', 'install.sh', 'index.html', 'index.php', 'icon.png', 'ssh_helper.py', 'migrate_websites.py',
         'panel_api.py', 'static/js/site_tab.js']


def contents():
    """{name in the ZIP: bytes}"""
    found = {}
    for pattern in FILES:
        for path in sorted(glob.glob(os.path.join(ROOT, pattern))):
            with open(path, 'rb') as f:
                found['antweb_ssh_migrate/' + os.path.relpath(path, ROOT)] = f.read()
    return found


def build():
    if not os.path.isdir(os.path.dirname(TARGET)):
        os.makedirs(os.path.dirname(TARGET))
    with zipfile.ZipFile(TARGET, 'w', zipfile.ZIP_DEFLATED) as z:
        for name, data in contents().items():
            # A fixed date, so that the same source always gives the same file.
            entry = zipfile.ZipInfo(name, (2026, 1, 1, 0, 0, 0))
            entry.compress_type = zipfile.ZIP_DEFLATED
            entry.external_attr = 0o100644 << 16
            z.writestr(entry, data)


if __name__ == '__main__':
    build()
    print(TARGET)
