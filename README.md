# SSH Folder Sync for aaPanel

Migrate websites with their databases from another server to an aaPanel server. The other server can run aaPanel, cPanel, or
plain Nginx or Apache. You can also copy a single folder or database.

A website is copied with its whole app, not only the public folder, also when the public folder is a link into a release
(`public_html` → `current/public`). Its database comes from the settings of the website: `.env`, `wp-config.php` or aaPanel.
The plugin also turns on the PHP function `symlink()`, for the PHP version of the website only, because apps such as Laravel
need it. The other disabled functions stay disabled.

PHP extensions that a website had on the other server and that are missing here are installed first, through aaPanel's own
installers. The result names the ones that aaPanel cannot install.

Turn on **All MySQL databases on that server** to copy the other databases too. Sign in as root to see all of them.

## Install

1. Download [`dist/antweb_ssh_migrate.zip`](dist/antweb_ssh_migrate.zip). Do not unpack it.
2. In aaPanel, open **App Store**, then **Third-party Plug-ins**, press **Import plugins** and choose the ZIP file.
3. Open **SSH Folder Sync** in the App Store.

To update, import the newer ZIP file in the same way.

## Development

Run `python3 build.py` after every change, and commit the new ZIP file with it. `python3 -m unittest discover tests` checks
that the ZIP file is up to date.
