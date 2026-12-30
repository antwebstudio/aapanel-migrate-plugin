/**
 * Injects a "Migrate" tab into aaPanel's website Settings modal, letting the
 * user pull files into THIS site's web root from a remote server over SSH
 * (rsync), without having to leave the modal or pick a destination website
 * (the modal is already scoped to one site).
 *
 * Targets the modern aaPanel UI (Vue 3 + naive-ui, Vite build -- no jQuery
 * or layui available here), where the Settings modal looks like:
 *
 *   <div class="n-dialog">
 *     <div class="n-dialog__title">Site modification [example.com] -- ...</div>
 *     <div class="n-dialog__content">
 *       <div class="overflow-auto">
 *         <div class="h-full">
 *           <div class="n-tabs n-tabs--left bt-tabs-modal">   <- outerTabs
 *             <div class="n-tabs-nav">                        <- left-side tab menu
 *               <div class="n-tabs-wrapper">
 *                 <div class="n-tabs-tab-wrapper">
 *                   <div data-name="domain" class="n-tabs-tab">...
 *                 ... (directory, access, rewrite, document, config, ssl,
 *                      php, webserver, git, composer, redirect, proxy,
 *                      hotlink, maintenance, logs)
 *             <div class="n-tab-pane">                         <- active tab's content;
 *                                                                  a DIRECT CHILD of
 *                                                                  outerTabs, sibling
 *                                                                  of the nav div above
 *
 * We add our own tab item into the left-side menu, and our own pane as a
 * sibling of `.n-tab-pane` (both children of outerTabs), toggling visibility
 * between them on click. We never touch the real `.n-tab-pane` content itself
 * (Vue owns it), only its inline `display` style. Nested tab groups (e.g. the
 * Response log sub-tabs) have their own `.n-tab-pane` too, so lookups are
 * scoped to a direct child of outerTabs to avoid matching those instead.
 *
 * If a future aaPanel version changes this markup, the tab simply won't
 * appear (attach() bails out early when the expected nodes aren't found) --
 * the plugin's own admin page (index.html) still works regardless, since it
 * talks to the same backend without depending on this injection.
 */
(function () {
    'use strict';

    var PLUGIN_NAME = 'antweb_ssh_migrate';
    var CUSTOM_TAB_NAME = 'antweb_ssh_migrate_tab';
    var DEFAULT_EXCLUDES = ['.git', 'node_modules', 'vendor'];
    // Bump on every debug-relevant change so it's obvious from the console
    // whether a stale/cached copy of this script is actually running.
    var DEBUG_BUILD = 'debug-8';

    // Forces every sibling .n-tab-pane other than ours to stay hidden while
    // our tab is active, regardless of how many there are (a second plugin
    // can inject its own pane the same way we do, e.g. env_editor's
    // "env-editor-pane") or whether Vue re-asserts its own inline display
    // style on the real pane sometime after we set it -- !important beats
    // both a plain inline style set once and whatever specificity Vue uses.
    // Same look as the Claude Connector plugin (aapanel-mcp). Colours that
    // depend on the light/dark theme are set inline by applyTheme().
    var BUTTON_AND_FIELD_CSS =
        '.mig-btn:hover:not([disabled]){border-color:#20a53a !important}' +
        '.mig-btn:focus-visible{outline:2px solid #20a53a;outline-offset:2px}' +
        '.mig-btn-primary:hover:not([disabled]){background:#106a22 !important}' +
        '.mig-input:focus,.mig-select:focus{border-color:#20a53a !important;outline:2px solid rgba(32,165,58,0.3)}' +
        '.mig-chip:hover,.mig-chip-active{border-color:#15802b !important}' +
        '.migrate-pane input[type=checkbox]{accent-color:#15802b}';

    function ensureHideStyle() {
        if (document.getElementById('antweb-migrate-hide-style')) return;
        var style = document.createElement('style');
        style.id = 'antweb-migrate-hide-style';
        style.textContent = '.migrate-tab-active > .n-tab-pane:not(.migrate-pane) { display: none !important; }' +
            BUTTON_AND_FIELD_CSS;
        document.head.appendChild(style);
    }

    var DEBUG = true;
    function dlog() {
        // console.log, not console.debug -- Chrome DevTools hides
        // console.debug output under the "Verbose" level, which is off by
        // default, so it silently looks like nothing is running.
        if (!DEBUG || !window.console) return;
        var args = ['[antweb_ssh_migrate ' + DEBUG_BUILD + ']'].concat(Array.prototype.slice.call(arguments));
        console.log.apply(console, args);
    }

    dlog('site_tab.js loaded, MutationObserver supported =', !!window.MutationObserver);
    ensureHideStyle();

    function getCsrfToken() {
        var el = document.getElementById('request_token_head');
        return el ? el.getAttribute('token') : null;
    }

    function requestPlugin(method, args, callback) {
        var body = new URLSearchParams(args || {}).toString();
        var headers = { 'Content-Type': 'application/x-www-form-urlencoded' };
        var token = getCsrfToken();
        if (token) headers['X-Http-Token'] = token;

        fetch('/plugin?action=a&s=' + method + '&name=' + PLUGIN_NAME, {
            method: 'POST',
            headers: headers,
            body: body,
            credentials: 'same-origin'
        })
            // aaPanel doesn't answer an expired-session request with a JSON
            // error -- it silently redirects to the HTML login page instead
            // (still HTTP 200), so res.json() would just throw. Read as text
            // and parse by hand so that case can be told apart from a real
            // network failure below.
            .then(function (res) { return res.text(); })
            .then(function (text) {
                var data;
                try { data = JSON.parse(text); } catch (e) { data = null; }
                if (data === null) {
                    callback({ status: false, msg: 'Your aaPanel session has expired. Please log in again.', session_expired: true });
                    return;
                }
                if (typeof data === 'string') {
                    try { data = JSON.parse(data); } catch (e2) { /* leave as string */ }
                }
                callback(data);
            })
            .catch(function () { callback({ status: false, msg: 'Request failed' }); });
    }

    // The dialog title looks like "Site modification [example.com] -- Time added [...]"
    function extractSiteName(dialogEl) {
        var titleEl = dialogEl.querySelector('.n-dialog__title');
        var titleText = titleEl ? titleEl.textContent : '';
        var m = titleText.match(/\[([^\]]+)\]/);
        return m ? m[1] : null;
    }

    // Native <select>/<option> elements paint their own opaque background
    // regardless of the surrounding page, so we need a real (non-transparent)
    // background color to set explicitly rather than relying on inheritance.
    function getEffectiveBackground(el) {
        while (el) {
            var bg = window.getComputedStyle(el).backgroundColor;
            if (bg && bg !== 'rgba(0, 0, 0, 0)' && bg !== 'transparent') return bg;
            el = el.parentElement;
        }
        return '#fff';
    }

    // naive-ui bakes a literal "-dark-" substring into hashed component
    // classes when the dark theme is active, so we can detect the theme
    // without guessing at CSS variables, and pull real colors from the
    // dialog itself.
    function applyTheme(dialogEl, pane) {
        var dark = /-dark-/.test(dialogEl.className);
        var textColor = window.getComputedStyle(dialogEl).color;
        var bg = getEffectiveBackground(dialogEl);
        var borderColor = dark ? 'rgba(255,255,255,0.15)' : 'rgba(0,0,0,0.15)';
        var mutedBorder = dark ? 'rgba(255,255,255,0.3)' : 'rgba(0,0,0,0.3)';

        pane.style.color = textColor;

        var inputs = pane.querySelectorAll('.mig-input, .mig-select');
        for (var i = 0; i < inputs.length; i++) {
            inputs[i].style.color = textColor;
            inputs[i].style.background = bg;
            inputs[i].style.border = '1px solid ' + borderColor;
        }

        var secondaryBtns = pane.querySelectorAll('.mig-btn-secondary');
        for (var j = 0; j < secondaryBtns.length; j++) {
            secondaryBtns[j].style.color = textColor;
            secondaryBtns[j].style.border = '1px solid ' + mutedBorder;
        }

        var chips = pane.querySelectorAll('.mig-chip');
        for (var k = 0; k < chips.length; k++) {
            chips[k].style.color = textColor;
            chips[k].style.border = '1px solid ' + borderColor;
        }

        var box = pane.querySelector('.mig-custom-box');
        if (box) box.style.border = '1px dashed ' + borderColor;

        var telemetry = pane.querySelector('.mig-transfer-panel');
        if (telemetry) {
            telemetry.style.background = bg;
            telemetry.style.border = '1px solid ' + borderColor;
        }

        var console_ = pane.querySelector('.mig-console');
        if (console_) console_.style.border = '1px solid ' + borderColor;

        return {
            dark: dark, textColor: textColor, bg: bg, borderColor: borderColor,
            good: dark ? '#5cc97a' : '#15802b',
            warn: dark ? '#e5b45a' : '#6b4a00',
            bad: dark ? '#f0907f' : '#8c2415'
        };
    }

    function chipHtml(label, dataAttr, active) {
        return '<span class="mig-chip' + (active ? ' mig-chip-active' : '') + '" ' + dataAttr + ' ' +
            'style="cursor:pointer;font-size:11px;padding:3px 9px;border-radius:4px;opacity:' + (active ? '1' : '0.75') + ';">' +
            label + '</span>';
    }

    function buildPaneEl() {
        var pane = document.createElement('div');
        pane.className = 'n-tab-pane migrate-pane';
        pane.style.padding = '16px';
        pane.style.display = 'none';
        pane.style.position = 'relative';

        var excludeChips = DEFAULT_EXCLUDES.map(function (v) {
            return chipHtml(v, 'data-val="' + v + '"', false);
        }).join('');

        pane.innerHTML = '' +
            '<div class="mig-form" style="max-height:640px;overflow-y:auto;padding-right:6px;">' +
            '<p style="font-size:13px;opacity:0.75;margin:0 0 14px;">Pull files and/or a database for this website from a remote server over SSH. ' +
            'Files transfer via rsync into this site\'s own web root; the database is exported with mysqldump and imported into a matching local database.</p>' +

            '<div style="margin-bottom:14px;">' +
            '<label style="display:block;font-size:13px;font-weight:600;margin-bottom:5px;">SSH Source Node</label>' +
            '<div style="display:flex;gap:8px;align-items:center;">' +
            '<select class="mig-select mig-node-select" style="flex:1;height:36px;border-radius:4px;padding:0 10px;font-size:14px;">' +
            '<option value="">-- Loading nodes... --</option></select>' +
            '<button type="button" class="mig-btn mig-btn-secondary mig-refresh-nodes" title="Refresh nodes list" ' +
            'style="height:36px;padding:0 10px;border-radius:4px;background:transparent;cursor:pointer;">&#8635;</button>' +
            '</div>' +
            '<label style="display:flex;align-items:center;gap:8px;margin-top:8px;font-size:13px;opacity:0.75;cursor:pointer;">' +
            '<input type="checkbox" class="mig-custom-toggle"> Use custom SSH parameters' +
            '</label>' +
            '</div>' +

            '<div class="mig-custom-box" style="display:none;border-radius:4px;padding:14px;margin-bottom:14px;">' +
            '<div style="display:flex;gap:10px;margin-bottom:10px;">' +
            '<div style="flex:2;"><label style="display:block;font-size:13px;font-weight:600;margin-bottom:5px;">Host / IP</label>' +
            '<input type="text" class="mig-input mig-host" style="width:100%;height:36px;box-sizing:border-box;border-radius:4px;padding:0 10px;font-size:14px;" placeholder="192.168.1.10"></div>' +
            '<div style="flex:1;"><label style="display:block;font-size:13px;font-weight:600;margin-bottom:5px;">Port</label>' +
            '<input type="number" class="mig-input mig-port" style="width:100%;height:36px;box-sizing:border-box;border-radius:4px;padding:0 10px;font-size:14px;" value="22"></div>' +
            '<div style="flex:1;"><label style="display:block;font-size:13px;font-weight:600;margin-bottom:5px;">User</label>' +
            '<input type="text" class="mig-input mig-user" style="width:100%;height:36px;box-sizing:border-box;border-radius:4px;padding:0 10px;font-size:14px;" value="root"></div>' +
            '</div>' +
            '<div style="margin-bottom:10px;"><label style="display:block;font-size:13px;font-weight:600;margin-bottom:5px;">Auth Type</label>' +
            '<select class="mig-select mig-auth-type" style="width:100%;height:36px;border-radius:4px;padding:0 10px;font-size:14px;">' +
            '<option value="password">Password</option><option value="key">Private Key</option></select></div>' +
            '<div class="mig-password-group" style="margin-bottom:10px;">' +
            '<label style="display:block;font-size:13px;font-weight:600;margin-bottom:5px;">Password</label>' +
            '<input type="password" class="mig-input mig-password" style="width:100%;height:36px;box-sizing:border-box;border-radius:4px;padding:0 10px;font-size:14px;"></div>' +
            '<div class="mig-key-group" style="display:none;margin-bottom:10px;">' +
            '<label style="display:block;font-size:13px;font-weight:600;margin-bottom:5px;">Private Key</label>' +
            '<textarea class="mig-input mig-key" rows="4" style="width:100%;box-sizing:border-box;border-radius:4px;padding:8px;font-family:Menlo,Consolas,monospace;font-size:12px;" ' +
            'placeholder="-----BEGIN OPENSSH PRIVATE KEY-----"></textarea></div>' +
            '<div style="display:flex;align-items:center;gap:10px;">' +
            '<button type="button" class="mig-btn mig-btn-secondary mig-test-conn" ' +
            'style="padding:6px 12px;border-radius:4px;background:transparent;font-size:13px;line-height:1.4;cursor:pointer;">Test Connection</button>' +
            '<span class="mig-test-status" style="font-size:12px;"></span>' +
            '</div>' +
            '</div>' +

            '<div style="margin-bottom:14px;">' +
            '<label style="display:block;font-size:13px;font-weight:600;margin-bottom:5px;">What to migrate</label>' +
            '<div style="display:flex;gap:20px;flex-wrap:wrap;">' +
            '<label style="display:flex;align-items:center;gap:8px;font-size:13px;cursor:pointer;"><input type="checkbox" class="mig-files-toggle" checked> Files</label>' +
            '<label style="display:flex;align-items:center;gap:8px;font-size:13px;cursor:pointer;"><input type="checkbox" class="mig-db-toggle" checked> Database</label>' +
            '</div>' +
            '</div>' +

            '<div class="mig-remote-path-section" style="margin-bottom:14px;">' +
            '<label style="display:block;font-size:13px;font-weight:600;margin-bottom:5px;">Remote Source Path</label>' +
            '<input type="text" class="mig-input mig-remote-dir" style="width:100%;height:36px;box-sizing:border-box;border-radius:4px;padding:0 10px;font-size:14px;" placeholder="/www/wwwroot/my_site">' +
            '<div style="display:flex;gap:6px;margin-top:6px;flex-wrap:wrap;">' +
            chipHtml('/www/wwwroot/', 'data-fill="/www/wwwroot/"', false) +
            chipHtml('/root/', 'data-fill="/root/"', false) +
            chipHtml('/home/', 'data-fill="/home/"', false) +
            '</div>' +
            '</div>' +

            '<div class="mig-files-section">' +
            '<div style="margin-bottom:14px;">' +
            '<label style="display:block;font-size:13px;font-weight:600;margin-bottom:5px;">Destination (this website)</label>' +
            '<div class="mig-dest-hint" style="font-family:Menlo,Consolas,monospace;font-size:12px;opacity:0.75;">Resolving website path...</div>' +
            '</div>' +

            '<div style="margin-bottom:14px;">' +
            '<label style="display:block;font-size:13px;font-weight:600;margin-bottom:5px;">Exclude Folders</label>' +
            '<input type="text" class="mig-input mig-exclude" style="width:100%;height:36px;box-sizing:border-box;border-radius:4px;padding:0 10px;font-size:14px;" value="">' +
            '<div class="mig-exclude-chips" style="display:flex;gap:6px;margin-top:6px;flex-wrap:wrap;">' + excludeChips + '</div>' +
            '</div>' +

            '<div style="display:flex;gap:20px;margin-bottom:16px;flex-wrap:wrap;">' +
            '<label style="display:flex;align-items:center;gap:8px;font-size:13px;cursor:pointer;"><input type="checkbox" class="mig-sync-mode"> Sync Mode (delete local extras)</label>' +
            '<label style="display:flex;align-items:center;gap:8px;font-size:13px;cursor:pointer;"><input type="checkbox" class="mig-overwrite" checked> Overwrite existing</label>' +
            '<label style="display:flex;align-items:center;gap:8px;font-size:13px;cursor:pointer;"><input type="checkbox" class="mig-auto-delete-symlinks"> Auto-delete broken symlinks</label>' +
            '</div>' +
            '</div>' +

            '<div class="mig-db-section">' +
            '<div style="margin-bottom:14px;">' +
            '<label style="display:block;font-size:13px;font-weight:600;margin-bottom:5px;">Database Credentials Source</label>' +
            '<select class="mig-select mig-db-source-mode" style="width:100%;height:36px;border-radius:4px;padding:0 10px;font-size:14px;">' +
            '<option value="env">Read from remote .env file</option>' +
            '<option value="wp_config">Read from remote wp-config.php (WordPress)</option>' +
            '<option value="manual">Enter credentials manually</option>' +
            '</select>' +
            '</div>' +

            '<div class="mig-db-env-group" style="margin-bottom:14px;">' +
            '<label style="display:block;font-size:13px;font-weight:600;margin-bottom:5px;">Remote .env File</label>' +
            '<div class="mig-env-scan-status" style="font-size:12px;margin-bottom:6px;opacity:0.85;">Enter the remote source path above to search for a .env file.</div>' +
            '<select class="mig-select mig-db-env-select" style="display:none;width:100%;height:36px;border-radius:4px;padding:0 10px;font-size:14px;"></select>' +
            '</div>' +

            '<div class="mig-db-wpconfig-group" style="display:none;margin-bottom:14px;">' +
            '<label style="display:block;font-size:13px;font-weight:600;margin-bottom:5px;">Remote wp-config.php Path</label>' +
            '<input type="text" class="mig-input mig-db-wpconfig-path" style="width:100%;height:36px;box-sizing:border-box;border-radius:4px;padding:0 10px;font-size:14px;" placeholder="/www/wwwroot/my_site/wp-config.php">' +
            '<div style="font-size:13px;opacity:0.7;margin-top:4px;">DB_NAME/DB_USER/DB_PASSWORD/DB_HOST are read from this file on the remote server when migration starts.</div>' +
            '</div>' +

            '<div class="mig-db-manual-group" style="display:none;">' +
            '<div style="display:flex;gap:10px;margin-bottom:10px;">' +
            '<div style="flex:2;"><label style="display:block;font-size:13px;font-weight:600;margin-bottom:5px;">Remote DB Host</label>' +
            '<input type="text" class="mig-input mig-db-host" style="width:100%;height:36px;box-sizing:border-box;border-radius:4px;padding:0 10px;font-size:14px;" value="127.0.0.1"></div>' +
            '<div style="flex:1;"><label style="display:block;font-size:13px;font-weight:600;margin-bottom:5px;">Port</label>' +
            '<input type="number" class="mig-input mig-db-port" style="width:100%;height:36px;box-sizing:border-box;border-radius:4px;padding:0 10px;font-size:14px;" value="3306"></div>' +
            '</div>' +
            '<div style="display:flex;gap:10px;margin-bottom:10px;">' +
            '<div style="flex:1;"><label style="display:block;font-size:13px;font-weight:600;margin-bottom:5px;">Database Name</label>' +
            '<input type="text" class="mig-input mig-db-name" style="width:100%;height:36px;box-sizing:border-box;border-radius:4px;padding:0 10px;font-size:14px;"></div>' +
            '<div style="flex:1;"><label style="display:block;font-size:13px;font-weight:600;margin-bottom:5px;">Username</label>' +
            '<input type="text" class="mig-input mig-db-user" style="width:100%;height:36px;box-sizing:border-box;border-radius:4px;padding:0 10px;font-size:14px;"></div>' +
            '</div>' +
            '<div style="margin-bottom:14px;"><label style="display:block;font-size:13px;font-weight:600;margin-bottom:5px;">Password</label>' +
            '<input type="password" class="mig-input mig-db-password" style="width:100%;height:36px;box-sizing:border-box;border-radius:4px;padding:0 10px;font-size:14px;"></div>' +
            '</div>' +

            '<div style="font-size:13px;opacity:0.7;margin-bottom:16px;">A matching local database, user, and grants are created automatically; the dump is imported and registered in aaPanel.</div>' +
            '</div>' +

            '<div class="mig-form-status" style="font-size:12px;margin-bottom:8px;min-height:16px;"></div>' +
            '<button type="button" class="mig-btn mig-btn-primary mig-start-btn" ' +
            'style="padding:11px 24px;border:1px solid #15802b;border-radius:4px;background:#15802b;color:#fff;font-size:16px;line-height:1.4;font-weight:600;cursor:pointer;">Start Migration</button>' +
            '<button type="button" class="mig-btn mig-btn-secondary mig-history-btn" ' +
            'style="padding:6px 12px;margin-left:14px;border-radius:4px;background:transparent;font-size:13px;line-height:1.4;cursor:pointer;">View Transfer History</button>' +
            '</div>' +

            '<div class="mig-transfer-panel" style="display:none;position:absolute;top:0;left:0;right:0;bottom:0;border-radius:4px;padding:18px;box-sizing:border-box;flex-direction:column;justify-content:space-between;overflow-y:auto;">' +
            '<div>' +
            '<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:12px;">' +
            '<span style="font-weight:600;font-size:18px;">Migration Telemetry</span>' +
            '<span class="mig-status-badge" style="font-size:12px;padding:2px 8px;border-radius:4px;">RUNNING</span>' +
            '</div>' +
            '<div class="mig-reconnect-banner" style="display:none;margin-bottom:12px;padding:10px 14px;border-radius:4px;background:rgba(245,158,11,0.13);font-size:12px;">' +
            '<span class="mig-reconnect-msg"></span> ' +
            '<button type="button" class="mig-btn mig-btn-secondary mig-reconnect-btn" ' +
            'style="font-size:11px;padding:3px 10px;border-radius:4px;cursor:pointer;background:transparent;margin-left:6px;">Check Now</button>' +
            '</div>' +
            '<div style="height:8px;border-radius:4px;background:rgba(128,128,128,0.2);overflow:hidden;margin-bottom:12px;">' +
            '<div class="mig-progress-bar" style="height:100%;width:0%;background:#15802b;border-radius:4px;transition:width .4s ease;"></div>' +
            '</div>' +
            '<div style="display:grid;grid-template-columns:repeat(3,1fr);gap:10px;margin-bottom:12px;">' +
            '<div ><div style="font-size:13px;opacity:0.7;">Progress</div><div class="mig-metric-progress" style="font-size:16px;font-weight:600;">0%</div></div>' +
            '<div ><div style="font-size:13px;opacity:0.7;">Speed</div><div class="mig-metric-speed" style="font-size:16px;font-weight:600;">--</div></div>' +
            '<div ><div style="font-size:13px;opacity:0.7;">ETA</div><div class="mig-metric-eta" style="font-size:16px;font-weight:600;">--:--:--</div></div>' +
            '</div>' +
            '<label style="display:block;font-size:13px;opacity:0.7;margin-bottom:4px;">Console Log</label>' +
            '<div class="mig-console" style="background:rgba(128,128,128,0.08);border-radius:4px;padding:10px;height:220px;overflow-y:auto;font-family:Menlo,Consolas,monospace;font-size:11.5px;line-height:1.5;"></div>' +
            '<div class="mig-postmigrate" style="display:none;margin-top:14px;">' +
            '<div class="mig-chown-status" style="font-size:13px;margin-bottom:10px;"></div>' +
            '<div class="mig-laravel-box" style="display:none;margin-bottom:12px;padding:10px 14px;border-radius:4px;background:rgba(32,165,58,0.1);font-size:12px;">' +
            '<strong>Laravel application detected</strong>' +
            '<div class="mig-laravel-body" style="margin-top:6px;opacity:0.9;"></div>' +
            '</div>' +
            '<div class="mig-symlink-reminder" style="display:none;margin-bottom:12px;padding:10px 14px;border-radius:4px;background:rgba(245,158,11,0.13);font-size:12px;">' +
            '<strong>&#9888; PHP symlink() function is disabled</strong>' +
            '<div class="mig-symlink-reminder-body" style="margin-top:6px;opacity:0.9;"></div>' +
            '</div>' +
            '<div class="mig-symlink-autodelete-status" style="font-size:13px;margin-bottom:10px;"></div>' +
            '<div class="mig-broken-links-box" style="display:none;">' +
            '<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px;">' +
            '<label style="font-size:12px;font-weight:600;">Broken Symlinks Found In Migrated Folder</label>' +
            '<button type="button" class="mig-btn mig-btn-secondary mig-delete-symlinks-btn" ' +
            'style="font-size:11px;padding:4px 10px;border-radius:4px;cursor:pointer;background:transparent;">Delete Selected</button>' +
            '</div>' +
            '<div class="mig-broken-links-list" style="max-height:150px;overflow-y:auto;font-size:11.5px;font-family:Menlo,Consolas,monospace;"></div>' +
            '</div>' +
            '</div>' +
            '</div>' +
            '<div style="display:flex;gap:10px;justify-content:flex-end;margin-top:14px;">' +
            '<button type="button" class="mig-btn mig-btn-secondary mig-cancel-btn" style="padding:6px 12px;border-radius:4px;background:transparent;font-size:13px;line-height:1.4;cursor:pointer;">Abort</button>' +
            '<button type="button" class="mig-btn mig-btn-secondary mig-close-panel-btn" style="display:none;padding:6px 12px;border-radius:4px;background:transparent;font-size:13px;line-height:1.4;cursor:pointer;">Close</button>' +
            '</div>' +
            '</div>';
        return pane;
    }

    // Small self-contained overlay (no layer.js/jQuery available in this
    // context) used for the transfer history list and per-task log viewer.
    function openOverlay(theme, title) {
        var backdrop = document.createElement('div');
        backdrop.style.cssText = 'position:fixed;top:0;left:0;right:0;bottom:0;background:rgba(0,0,0,0.5);z-index:9999;display:flex;align-items:center;justify-content:center;';

        var box = document.createElement('div');
        box.style.cssText = 'width:640px;max-width:90vw;max-height:80vh;display:flex;flex-direction:column;' +
            'background:' + (theme.dark ? '#1e1e1e' : '#fff') + ';color:' + theme.textColor + ';' +
            'border-radius:4px;box-shadow:0 20px 50px rgba(0,0,0,0.4);overflow:hidden;';

        var header = document.createElement('div');
        header.style.cssText = 'display:flex;justify-content:space-between;align-items:center;padding:14px 18px;border-bottom:1px solid ' + theme.borderColor + ';flex-shrink:0;';
        header.innerHTML = '<span style="font-weight:600;font-size:16px;">' + title + '</span>' +
            '<span class="mig-overlay-close" style="cursor:pointer;font-size:16px;opacity:0.6;">&times;</span>';

        var body = document.createElement('div');
        body.style.cssText = 'padding:16px 18px;overflow-y:auto;flex-grow:1;';

        box.appendChild(header);
        box.appendChild(body);
        backdrop.appendChild(box);
        document.body.appendChild(backdrop);

        function close() { if (backdrop.parentNode) backdrop.parentNode.removeChild(backdrop); }
        header.querySelector('.mig-overlay-close').addEventListener('click', close);
        backdrop.addEventListener('click', function (e) { if (e.target === backdrop) close(); });

        return { body: body, close: close };
    }

    function attach(dialogEl) {
        if (dialogEl.dataset.migrateAttached) return;

        // "n-tabs--left.bt-tabs-modal" is a generic left-tabs modal layout
        // aaPanel reuses for several settings dialogs (FTP, database, cron,
        // ...), not just the website Settings modal, so it isn't a specific
        // enough signal on its own. The "domain" tab is unique to the site
        // config panel (nested sub-tabs like Response log use
        // "n-tabs--top"/"bt-tabs" instead, so this won't match those either).
        var outerTabs = dialogEl.querySelector('.n-tabs--left.bt-tabs-modal');
        if (!outerTabs) {
            dlog('bailed: no .n-tabs--left.bt-tabs-modal inside dialog', dialogEl);
            return; // not a left-tabs modal at all
        }
        if (!outerTabs.querySelector('[data-name="domain"]')) {
            dlog('bailed: outerTabs found but no domain tab -- not the website Settings modal', outerTabs);
            return;
        }

        var tabsWrapper = outerTabs.querySelector('.n-tabs-wrapper');
        var tabPane = null;
        for (var i = 0; i < outerTabs.children.length; i++) {
            if (outerTabs.children[i].classList.contains('n-tab-pane')) {
                tabPane = outerTabs.children[i];
                break;
            }
        }
        if (!tabsWrapper || !tabPane) {
            dlog('bailed: found outerTabs but missing', { tabsWrapper: !!tabsWrapper, tabPane: !!tabPane }, outerTabs);
            return;
        }

        var initialChildren = [];
        for (var ci = 0; ci < outerTabs.children.length; ci++) {
            var c = outerTabs.children[ci];
            initialChildren.push({ index: ci, tag: c.tagName, className: c.className, inlineDisplay: c.style.display, computedDisplay: window.getComputedStyle(c).display });
        }
        dlog('attaching Migrate tab. outerTabs.children at attach time = ' + JSON.stringify(initialChildren));
        dialogEl.dataset.migrateAttached = 'true';

        var siteName = extractSiteName(dialogEl);

        var tabItem = document.createElement('div');
        tabItem.className = 'n-tabs-tab-wrapper';
        tabItem.innerHTML = '<div class="n-tabs-tab-pad"></div>' +
            '<div data-name="' + CUSTOM_TAB_NAME + '" class="n-tabs-tab">' +
            '<span class="n-tabs-tab__label">Migrate</span>' +
            '</div>';

        var scrollPads = tabsWrapper.querySelectorAll('.n-tabs-scroll-padding');
        var lastScrollPad = scrollPads.length ? scrollPads[scrollPads.length - 1] : null;
        if (lastScrollPad) {
            tabsWrapper.insertBefore(tabItem, lastScrollPad);
        } else {
            tabsWrapper.appendChild(tabItem);
        }

        var ourPane = buildPaneEl();
        tabPane.parentNode.insertBefore(ourPane, tabPane.nextSibling);

        var theme = applyTheme(dialogEl, ourPane);

        var nodeSelect = ourPane.querySelector('.mig-node-select');
        var refreshNodesBtn = ourPane.querySelector('.mig-refresh-nodes');
        var customToggle = ourPane.querySelector('.mig-custom-toggle');
        var customBox = ourPane.querySelector('.mig-custom-box');
        var authType = ourPane.querySelector('.mig-auth-type');
        var passwordGroup = ourPane.querySelector('.mig-password-group');
        var keyGroup = ourPane.querySelector('.mig-key-group');
        var testBtn = ourPane.querySelector('.mig-test-conn');
        var testStatus = ourPane.querySelector('.mig-test-status');
        var filesToggle = ourPane.querySelector('.mig-files-toggle');
        var filesSection = ourPane.querySelector('.mig-files-section');
        var dbToggle = ourPane.querySelector('.mig-db-toggle');
        var dbSection = ourPane.querySelector('.mig-db-section');
        var remotePathSection = ourPane.querySelector('.mig-remote-path-section');
        var remoteDirInput = ourPane.querySelector('.mig-remote-dir');
        var destHint = ourPane.querySelector('.mig-dest-hint');
        var excludeInput = ourPane.querySelector('.mig-exclude');
        var syncMode = ourPane.querySelector('.mig-sync-mode');
        var overwrite = ourPane.querySelector('.mig-overwrite');
        var autoDeleteSymlinks = ourPane.querySelector('.mig-auto-delete-symlinks');
        var dbSourceMode = ourPane.querySelector('.mig-db-source-mode');
        var dbWpConfigGroup = ourPane.querySelector('.mig-db-wpconfig-group');
        var dbWpConfigPath = ourPane.querySelector('.mig-db-wpconfig-path');
        var dbEnvGroup = ourPane.querySelector('.mig-db-env-group');
        var envScanStatus = ourPane.querySelector('.mig-env-scan-status');
        var envSelect = ourPane.querySelector('.mig-db-env-select');
        var dbManualGroup = ourPane.querySelector('.mig-db-manual-group');
        var dbHost = ourPane.querySelector('.mig-db-host');
        var dbPort = ourPane.querySelector('.mig-db-port');
        var dbName = ourPane.querySelector('.mig-db-name');
        var dbUser = ourPane.querySelector('.mig-db-user');
        var dbPassword = ourPane.querySelector('.mig-db-password');
        var hostInput = ourPane.querySelector('.mig-host');
        var startBtn = ourPane.querySelector('.mig-start-btn');
        var formStatus = ourPane.querySelector('.mig-form-status');
        var historyBtn = ourPane.querySelector('.mig-history-btn');
        var form = ourPane.querySelector('.mig-form');
        var transferPanel = ourPane.querySelector('.mig-transfer-panel');
        var progressBar = ourPane.querySelector('.mig-progress-bar');
        var metricProgress = ourPane.querySelector('.mig-metric-progress');
        var metricSpeed = ourPane.querySelector('.mig-metric-speed');
        var metricEta = ourPane.querySelector('.mig-metric-eta');
        var statusBadge = ourPane.querySelector('.mig-status-badge');
        var reconnectBanner = ourPane.querySelector('.mig-reconnect-banner');
        var reconnectMsg = ourPane.querySelector('.mig-reconnect-msg');
        var reconnectBtn = ourPane.querySelector('.mig-reconnect-btn');
        var consoleEl = ourPane.querySelector('.mig-console');
        var cancelBtn = ourPane.querySelector('.mig-cancel-btn');
        var closePanelBtn = ourPane.querySelector('.mig-close-panel-btn');
        var postMigrateBox = ourPane.querySelector('.mig-postmigrate');
        var chownStatusEl = ourPane.querySelector('.mig-chown-status');
        var laravelBox = ourPane.querySelector('.mig-laravel-box');
        var laravelBody = ourPane.querySelector('.mig-laravel-body');
        var symlinkReminderBox = ourPane.querySelector('.mig-symlink-reminder');
        var symlinkReminderBody = ourPane.querySelector('.mig-symlink-reminder-body');
        var symlinkAutoDeleteStatus = ourPane.querySelector('.mig-symlink-autodelete-status');
        var brokenLinksBox = ourPane.querySelector('.mig-broken-links-box');
        var brokenLinksList = ourPane.querySelector('.mig-broken-links-list');
        var deleteSymlinksBtn = ourPane.querySelector('.mig-delete-symlinks-btn');

        var loaded = false;
        var resolvedLocalDir = null;
        var activeTaskId = null;
        var pollTimer = null;

        function activateOurs() {
            var tabs = tabsWrapper.querySelectorAll('.n-tabs-tab');
            for (var i = 0; i < tabs.length; i++) tabs[i].classList.remove('n-tabs-tab--active');
            tabItem.querySelector('.n-tabs-tab').classList.add('n-tabs-tab--active');

            // Force-hide every other .n-tab-pane sibling via the injected
            // !important stylesheet rule (see ensureHideStyle()) instead of
            // imperatively setting one specific node's inline style. This
            // covers cases an imperative "find the one active pane and hide
            // it" approach can't: more than one sibling pane simultaneously
            // present (e.g. another plugin's own injected tab, such as
            // env_editor's "env-editor-pane"), and Vue re-asserting its own
            // inline display style on the real pane after we set it.
            outerTabs.classList.add('migrate-tab-active');
            ourPane.style.display = '';

            if (!loaded) {
                loaded = true;
                loadNodes();
                resolveDestination();
            }
        }

        function deactivateOurs() {
            var activeTabEl = tabItem.querySelector('.n-tabs-tab');
            if (activeTabEl) activeTabEl.classList.remove('n-tabs-tab--active');
            ourPane.style.display = 'none';
            outerTabs.classList.remove('migrate-tab-active');
        }

        function loadNodes() {
            nodeSelect.innerHTML = '<option value="">-- Refreshing nodes... --</option>';
            requestPlugin('get_ssh_nodes', {}, function (data) {
                if (!data || !data.status) {
                    nodeSelect.innerHTML = '<option value="">Error: ' + ((data && (data.message || data.msg)) || 'failed to load nodes') + '</option>';
                    return;
                }
                var list = data.data || [];
                if (!list.length) {
                    nodeSelect.innerHTML = '<option value="">No saved SSH nodes found. Use custom parameters below.</option>';
                    return;
                }
                var opts = '<option value="">-- Choose a saved SSH node --</option>';
                list.forEach(function (n) {
                    opts += '<option value="' + n.id + '">' + n.remark + ' (' + n.host + ':' + n.port + ')</option>';
                });
                nodeSelect.innerHTML = opts;
            });
        }

        function resolveDestination() {
            if (!siteName) {
                destHint.textContent = 'Could not detect the site name from the dialog title.';
                refreshStartButtonState();
                return;
            }
            requestPlugin('get_websites', {}, function (data) {
                if (!data || !data.status) {
                    destHint.textContent = 'Failed to resolve this site\'s path: ' + ((data && (data.message || data.msg)) || 'unknown error');
                    refreshStartButtonState();
                    return;
                }
                var list = data.data || [];
                var match = null;
                for (var i = 0; i < list.length; i++) {
                    if (list[i].name === siteName) { match = list[i]; break; }
                }
                if (!match) {
                    destHint.textContent = 'Could not find a registered website matching "' + siteName + '".';
                    refreshStartButtonState();
                    return;
                }
                resolvedLocalDir = match.path;
                destHint.textContent = resolvedLocalDir;
                refreshStartButtonState();
            });
        }

        // Recompute whether everything required to start a migration is
        // filled in, and reflect it on the Start Migration button so it's
        // visibly disabled (instead of silently no-oping, or writing an
        // error into an element hidden inside the collapsed custom-SSH box)
        // whenever something is still missing.
        function refreshStartButtonState() {
            var ready = true;

            if (!resolvedLocalDir) {
                ready = false;
            } else {
                var filesEnabled = filesToggle.checked;
                var dbEnabled = dbToggle.checked;
                if (!filesEnabled && !dbEnabled) {
                    ready = false;
                } else {
                    if (customToggle.checked) {
                        if (!hostInput.value.trim()) ready = false;
                    } else if (!nodeSelect.value) {
                        ready = false;
                    }

                    if (ready) {
                        var envModeSelected = dbEnabled && dbSourceMode.value === 'env';
                        if ((filesEnabled || envModeSelected) && !remoteDirInput.value.trim()) ready = false;
                    }

                    if (ready && dbEnabled) {
                        var mode = dbSourceMode.value;
                        if (mode === 'wp_config' && !dbWpConfigPath.value.trim()) ready = false;
                        else if (mode === 'env' && !envSelect.value) ready = false;
                        else if (mode === 'manual' && (!dbName.value.trim() || !dbUser.value.trim())) ready = false;
                    }
                }
            }

            startBtn.disabled = !ready;
            startBtn.style.opacity = ready ? '1' : '0.55';
            startBtn.style.cursor = ready ? 'pointer' : 'default';
        }

        customToggle.addEventListener('change', function () {
            if (this.checked) {
                nodeSelect.disabled = true;
                customBox.style.display = '';
            } else {
                nodeSelect.disabled = false;
                customBox.style.display = 'none';
            }
            refreshStartButtonState();
            scanEnvFiles();
        });

        hostInput.addEventListener('input', function () {
            refreshStartButtonState();
            clearTimeout(envScanTimer);
            envScanTimer = setTimeout(scanEnvFiles, 700);
        });

        authType.addEventListener('change', function () {
            if (this.value === 'key') {
                passwordGroup.style.display = 'none';
                keyGroup.style.display = '';
            } else {
                passwordGroup.style.display = '';
                keyGroup.style.display = 'none';
            }
        });

        nodeSelect.addEventListener('change', function () {
            if (this.value) {
                customToggle.checked = false;
                customBox.style.display = 'none';
            }
            refreshStartButtonState();
            scanEnvFiles();
        });

        refreshNodesBtn.addEventListener('click', loadNodes);

        // The Remote Source Path field is shared by file transfer and by the
        // .env auto-detector below -- show it whenever either one needs it,
        // instead of tying its visibility to the Files toggle alone.
        function updateRemotePathVisibility() {
            var needed = filesToggle.checked || (dbToggle.checked && dbSourceMode.value === 'env');
            remotePathSection.style.display = needed ? '' : 'none';
        }

        var envScanTimer = null;
        function scanEnvFiles() {
            if (!dbToggle.checked || dbSourceMode.value !== 'env') return;

            var remotePath = remoteDirInput.value.trim();
            envSelect.style.display = 'none';
            envSelect.innerHTML = '';
            if (!remotePath) {
                envScanStatus.textContent = 'Enter the remote source path above to search for a .env file.';
                envScanStatus.style.color = theme.textColor;
                refreshStartButtonState();
                return;
            }

            var res = gatherSshArgs();
            if (res.error) {
                envScanStatus.textContent = res.error;
                envScanStatus.style.color = theme.bad;
                refreshStartButtonState();
                return;
            }

            var args = res.args;
            args.path = remotePath;
            envScanStatus.textContent = 'Scanning remote path for .env files...';
            envScanStatus.style.color = theme.textColor;
            refreshStartButtonState();

            requestPlugin('find_env_files', args, function (data) {
                // Bail out if the user changed mode/path again while this request was in flight.
                if (!dbToggle.checked || dbSourceMode.value !== 'env' || remoteDirInput.value.trim() !== remotePath) return;

                var list = (data && data.status && data.data) || [];
                if (!data || !data.status) {
                    envScanStatus.textContent = (data && (data.message || data.msg)) || 'Failed to scan for .env files.';
                    envScanStatus.style.color = theme.bad;
                    refreshStartButtonState();
                    return;
                }
                if (!list.length) {
                    envScanStatus.textContent = 'No .env file found under the remote source path.';
                    envScanStatus.style.color = theme.bad;
                    refreshStartButtonState();
                    return;
                }
                if (list.length === 1) {
                    envScanStatus.textContent = 'Detected .env file: ' + list[0];
                    envScanStatus.style.color = theme.good;
                    envSelect.innerHTML = '<option value="' + list[0] + '">' + list[0] + '</option>';
                } else {
                    envScanStatus.textContent = 'Multiple .env files found -- select one:';
                    envScanStatus.style.color = theme.textColor;
                    envSelect.innerHTML = list.map(function (p) {
                        return '<option value="' + p + '">' + p + '</option>';
                    }).join('');
                    envSelect.style.display = '';
                }
                refreshStartButtonState();
            });
        }

        envSelect.addEventListener('change', refreshStartButtonState);

        updateRemotePathVisibility();
        refreshStartButtonState();

        filesToggle.addEventListener('change', function () {
            filesSection.style.display = this.checked ? '' : 'none';
            updateRemotePathVisibility();
            refreshStartButtonState();
        });

        dbToggle.addEventListener('change', function () {
            dbSection.style.display = this.checked ? '' : 'none';
            updateRemotePathVisibility();
            if (this.checked) scanEnvFiles();
            refreshStartButtonState();
        });

        dbSourceMode.addEventListener('change', function () {
            dbWpConfigGroup.style.display = 'none';
            dbEnvGroup.style.display = 'none';
            dbManualGroup.style.display = 'none';
            if (this.value === 'wp_config') dbWpConfigGroup.style.display = '';
            else if (this.value === 'env') dbEnvGroup.style.display = '';
            else dbManualGroup.style.display = '';
            updateRemotePathVisibility();
            if (this.value === 'env') scanEnvFiles();
            refreshStartButtonState();
        });

        // Suggest a wp-config.php path alongside the remote source dir once
        // the user starts typing it (without clobbering anything they
        // already typed there themselves), and re-scan for .env files.
        remoteDirInput.addEventListener('input', function () {
            var dir = remoteDirInput.value.trim();
            if (dir) {
                var sep = (dir.charAt(dir.length - 1) === '/') ? '' : '/';
                if (!dbWpConfigPath.value.trim()) dbWpConfigPath.value = dir + sep + 'wp-config.php';
            }
            clearTimeout(envScanTimer);
            envScanTimer = setTimeout(scanEnvFiles, 700);
            refreshStartButtonState();
        });

        dbWpConfigPath.addEventListener('input', refreshStartButtonState);
        dbName.addEventListener('input', refreshStartButtonState);
        dbUser.addEventListener('input', refreshStartButtonState);

        ourPane.querySelectorAll('[data-fill]').forEach(function (chip) {
            chip.addEventListener('click', function () {
                var path = chip.getAttribute('data-fill');
                var current = remoteDirInput.value || '/';
                if (current === '/' || current.indexOf(path) !== 0) remoteDirInput.value = path;
                clearTimeout(envScanTimer);
                envScanTimer = setTimeout(scanEnvFiles, 200);
                refreshStartButtonState();
            });
        });

        ourPane.querySelectorAll('.mig-exclude-chips .mig-chip').forEach(function (chip) {
            chip.addEventListener('click', function () {
                var active = chip.classList.toggle('mig-chip-active');
                chip.style.opacity = active ? '1' : '0.75';
                var val = chip.getAttribute('data-val');
                var current = excludeInput.value.split(',').map(function (s) { return s.trim(); }).filter(function (s) { return s; });
                var idx = current.indexOf(val);
                if (active && idx === -1) current.push(val);
                else if (!active && idx > -1) current.splice(idx, 1);
                excludeInput.value = current.join(', ');
            });
        });

        function gatherSshArgs() {
            var args = {};
            if (customToggle.checked) {
                args.host = ourPane.querySelector('.mig-host').value.trim();
                args.port = ourPane.querySelector('.mig-port').value.trim();
                args.username = ourPane.querySelector('.mig-user').value.trim();
                args.auth_type = authType.value;
                args.password = ourPane.querySelector('.mig-password').value.trim();
                args.key = ourPane.querySelector('.mig-key').value.trim();
                if (!args.host) return { error: 'Host IP is required for custom connection.' };
            } else {
                var nodeId = nodeSelect.value;
                if (!nodeId) return { error: 'Please select a saved SSH node, or enable custom parameters.' };
                args.node_id = nodeId;
            }
            return { args: args };
        }

        testBtn.addEventListener('click', function () {
            var res = gatherSshArgs();
            if (res.error) {
                testStatus.textContent = res.error;
                testStatus.style.color = theme.bad;
                return;
            }
            testStatus.textContent = 'Testing...';
            testStatus.style.color = theme.textColor;
            requestPlugin('test_connection', res.args, function (data) {
                var msg = (data && (data.message || data.msg)) || 'Connection check completed.';
                testStatus.textContent = msg;
                testStatus.style.color = (data && data.status) ? theme.good : theme.bad;
            });
        });

        function setStatusBadge(label, bg, color) {
            statusBadge.textContent = label;
            statusBadge.style.background = bg;
            statusBadge.style.color = color;
        }

        function appendLogs(rawLogs) {
            if (!rawLogs) return;
            var lines = rawLogs.split('\n');
            var html = '';
            lines.forEach(function (line) {
                if (!line) return;
                var color = 'inherit';
                if (line.indexOf('Error') > -1 || line.indexOf('failed') > -1) color = theme.bad;
                else if (line.indexOf('completed successfully') > -1) color = theme.good;
                html += '<div style="margin-bottom:3px;white-space:pre-wrap;color:' + color + ';">' + line + '</div>';
            });
            consoleEl.innerHTML = html;
            consoleEl.scrollTop = consoleEl.scrollHeight;
        }

        function stopPolling() {
            if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
        }

        function resetPostMigrateBox() {
            postMigrateBox.style.display = 'none';
            chownStatusEl.textContent = '';
            laravelBox.style.display = 'none';
            laravelBody.innerHTML = '';
            symlinkReminderBox.style.display = 'none';
            symlinkReminderBody.innerHTML = '';
            symlinkAutoDeleteStatus.textContent = '';
            brokenLinksBox.style.display = 'none';
            brokenLinksList.innerHTML = '';
        }

        function escapeHtml(str) {
            return String(str).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
        }

        function renderPostMigrate(data) {
            postMigrateBox.style.display = '';

            if (data.chown_ok === false) {
                chownStatusEl.textContent = 'Warning: failed to set ownership to www:www -- ' + (data.chown_error || 'unknown error');
                chownStatusEl.style.color = theme.bad;
            } else if (data.chown_ok === true) {
                chownStatusEl.textContent = 'Ownership of all migrated folders and files set to www:www.';
                chownStatusEl.style.color = theme.good;
            } else {
                chownStatusEl.textContent = '';
            }

            var laravel = data.laravel;
            if (laravel && laravel.detected) {
                laravelBox.style.display = '';
                var lhtml = 'Found <code>artisan</code> at <code>' + escapeHtml(laravel.artisan_dir) + '</code>.';
                if (laravel.error) {
                    lhtml += '<div style="margin-top:6px;color:' + theme.bad + ';">' + escapeHtml(laravel.error) + ' Maintenance commands were skipped.</div>';
                } else if (laravel.commands && laravel.commands.length) {
                    lhtml += '<div style="margin-top:6px;">Ran maintenance commands using PHP ' + escapeHtml(laravel.php_version) + ':</div>';
                    lhtml += '<ul style="margin:6px 0 0;padding-left:18px;">';
                    laravel.commands.forEach(function (c) {
                        var color = c.ok ? theme.good : theme.bad;
                        lhtml += '<li style="margin-bottom:4px;"><code>php artisan ' + escapeHtml(c.command) + '</code> -- ' +
                            '<span style="color:' + color + ';font-weight:600;">' + (c.ok ? 'OK' : 'FAILED') + '</span></li>';
                    });
                    lhtml += '</ul>';
                }
                laravelBody.innerHTML = lhtml;
            } else {
                laravelBox.style.display = 'none';
            }

            var issues = data.php_symlink_issues || [];
            if (issues.length) {
                symlinkReminderBox.style.display = '';
                var html = 'This site may rely on symlinks, but PHP\'s <code>symlink()</code> function is currently disabled on this server. ' +
                    'Enable it so symlinks created by the migrated application work correctly:';
                html += '<ul style="margin:8px 0 0;padding-left:18px;">';
                issues.forEach(function (issue) {
                    html += '<li style="margin-bottom:6px;">PHP ' + escapeHtml(issue.version) + ' &mdash; ' +
                        '<button type="button" class="mig-btn mig-btn-secondary mig-fix-symlink-btn" data-version="' + escapeHtml(issue.version) + '" ' +
                        'style="font-size:12px;padding:3px 8px;border-radius:4px;cursor:pointer;background:transparent;border:1px solid ' + theme.borderColor + ';color:' + theme.textColor + ';">Enable symlink()</button> ' +
                        '<span class="mig-fix-symlink-status" data-version="' + escapeHtml(issue.version) + '" style="font-size:11px;"></span></li>';
                });
                html += '</ul>';
                symlinkReminderBody.innerHTML = html;

                symlinkReminderBody.querySelectorAll('.mig-fix-symlink-btn').forEach(function (btn) {
                    btn.addEventListener('click', function () {
                        var version = btn.getAttribute('data-version');
                        var statusEl = symlinkReminderBody.querySelector('.mig-fix-symlink-status[data-version="' + version + '"]');
                        btn.disabled = true;
                        statusEl.textContent = 'Applying...';
                        statusEl.style.color = theme.textColor;
                        requestPlugin('fix_php_symlink', { version: version }, function (res) {
                            var msg = (res && (res.message || res.msg)) || 'Done.';
                            statusEl.textContent = msg;
                            statusEl.style.color = (res && res.status) ? theme.good : theme.bad;
                            if (res && res.status) btn.style.display = 'none';
                            else btn.disabled = false;
                        });
                    });
                });
            } else {
                symlinkReminderBox.style.display = 'none';
            }

            if (data.auto_delete_symlinks) {
                var deletedList = data.symlinks_deleted || [];
                var deleteErrors = data.symlink_delete_errors || [];
                var summary = deletedList.length ? ('Auto-deleted ' + deletedList.length + ' broken symlink(s).') : 'No broken symlinks found to auto-delete.';
                if (deleteErrors.length) {
                    summary += ' ' + deleteErrors.length + ' could not be deleted -- see below.';
                }
                symlinkAutoDeleteStatus.textContent = summary;
                symlinkAutoDeleteStatus.style.color = deleteErrors.length ? theme.bad : theme.good;
            } else {
                symlinkAutoDeleteStatus.textContent = '';
            }

            var broken = data.broken_symlinks || [];
            if (broken.length) {
                brokenLinksBox.style.display = '';
                var listHtml = '';
                broken.forEach(function (relPath) {
                    listHtml += '<label style="display:flex;align-items:center;gap:8px;padding:4px 0;cursor:pointer;">' +
                        '<input type="checkbox" class="mig-symlink-check" data-path="' + escapeHtml(relPath) + '" checked> ' +
                        '<span style="word-break:break-all;">' + escapeHtml(relPath) + '</span></label>';
                });
                brokenLinksList.innerHTML = listHtml;
            } else {
                brokenLinksBox.style.display = 'none';
            }
        }

        deleteSymlinksBtn.addEventListener('click', function () {
            var checks = brokenLinksList.querySelectorAll('.mig-symlink-check:checked');
            var paths = [];
            checks.forEach(function (c) { paths.push(c.getAttribute('data-path')); });
            if (!paths.length) {
                window.alert('No broken symlinks selected.');
                return;
            }
            if (!window.confirm('Delete ' + paths.length + ' broken symlink(s)? This cannot be undone.')) return;

            deleteSymlinksBtn.disabled = true;
            requestPlugin('delete_symlinks', { local_dir: resolvedLocalDir, paths: JSON.stringify(paths) }, function (res) {
                deleteSymlinksBtn.disabled = false;
                if (!res || !res.status) {
                    window.alert((res && (res.message || res.msg)) || 'Failed to delete symlinks.');
                    return;
                }
                var deleted = (res.data && res.data.deleted) || [];
                deleted.forEach(function (p) {
                    var check = brokenLinksList.querySelector('.mig-symlink-check[data-path="' + p.replace(/"/g, '\\"') + '"]');
                    var label = check && check.closest('label');
                    if (label) label.remove();
                });
                if (!brokenLinksList.querySelectorAll('.mig-symlink-check').length) {
                    brokenLinksBox.style.display = 'none';
                }
                if (res.data && res.data.errors && res.data.errors.length) {
                    window.alert('Some symlinks could not be deleted:\n' + res.data.errors.join('\n'));
                }
            });
        });

        var pollFailures = 0;

        function showReconnectBanner(msg) {
            reconnectMsg.textContent = msg;
            reconnectBanner.style.display = '';
        }

        function hideReconnectBanner() {
            reconnectBanner.style.display = 'none';
        }

        function pollStatus() {
            stopPolling();
            pollFailures = 0;
            hideReconnectBanner();
            pollTimer = setInterval(function () {
                if (!activeTaskId) { stopPolling(); return; }
                requestPlugin('get_task_status', { task_id: activeTaskId }, function (data) {
                    if (!data || !data.status) {
                        // The migration itself runs detached on the server
                        // (nohup), so it keeps going even if polling can't
                        // reach it -- but silently doing nothing here makes
                        // the panel look frozen with no explanation, which is
                        // exactly what happens once the aaPanel session times
                        // out from inactivity. Surface it instead of hiding it.
                        if (data && data.session_expired) {
                            stopPolling();
                            showReconnectBanner(data.msg || 'Your aaPanel session has expired. Log in again in another tab, then click Check Now.');
                            return;
                        }
                        pollFailures++;
                        if (pollFailures >= 3) {
                            showReconnectBanner('Lost connection to the server -- retrying automatically. The migration itself is unaffected.');
                        }
                        return;
                    }
                    pollFailures = 0;
                    hideReconnectBanner();
                    var pct = data.progress + '%';
                    progressBar.style.width = pct;
                    metricProgress.textContent = pct;
                    metricSpeed.textContent = data.speed || '--';
                    metricEta.textContent = data.eta || '--:--:--';
                    appendLogs(data.logs);

                    if (data.task_status === 'success') {
                        stopPolling();
                        setStatusBadge('SUCCESS', 'rgba(32,165,58,0.12)', theme.good);
                        cancelBtn.style.display = 'none';
                        closePanelBtn.style.display = '';
                        renderPostMigrate(data);
                    } else if (data.task_status === 'error') {
                        stopPolling();
                        setStatusBadge('ERROR', 'rgba(220,70,40,0.12)', theme.bad);
                        cancelBtn.style.display = 'none';
                        closePanelBtn.style.display = '';
                        if (data.error) appendLogs('Process Aborted: ' + data.error);
                    }
                });
            }, 1500);
        }

        // Manual retry after a session expiry: pollStatus() was stopped, so
        // this fires a single one-off status check rather than reviving the
        // interval blind -- if the user has logged back in (in another tab)
        // it resumes normal polling, otherwise the banner just stays put.
        reconnectBtn.addEventListener('click', function () {
            if (!activeTaskId) return;
            reconnectBtn.disabled = true;
            requestPlugin('get_task_status', { task_id: activeTaskId }, function (data) {
                reconnectBtn.disabled = false;
                if (data && data.status) {
                    pollStatus();
                } else {
                    showReconnectBanner((data && data.msg) || 'Still unable to reach the server. Log in to aaPanel again, then retry.');
                }
            });
        });

        startBtn.addEventListener('click', function () {
            formStatus.textContent = '';

            if (!resolvedLocalDir) {
                formStatus.textContent = 'Destination path is not resolved yet.';
                formStatus.style.color = theme.bad;
                return;
            }

            var filesEnabled = filesToggle.checked;
            var dbEnabled = dbToggle.checked;
            if (!filesEnabled && !dbEnabled) {
                formStatus.textContent = 'Select at least one of Files or Database to migrate.';
                formStatus.style.color = theme.bad;
                return;
            }

            var envModeSelected = dbEnabled && dbSourceMode.value === 'env';
            var remoteDir = remoteDirInput.value.trim();
            if ((filesEnabled || envModeSelected) && !remoteDir) {
                formStatus.textContent = 'Remote source path is required.';
                formStatus.style.color = theme.bad;
                remoteDirInput.focus();
                return;
            }

            var res = gatherSshArgs();
            if (res.error) {
                formStatus.textContent = res.error;
                formStatus.style.color = theme.bad;
                return;
            }
            var args = res.args;
            var summary = [];

            if (filesEnabled) {
                args.remote_dir = remoteDir;
                args.local_dir = resolvedLocalDir;
                args.exclude_folders = excludeInput.value.trim();
                args.sync_mode = syncMode.checked ? 1 : 0;
                args.overwrite = overwrite.checked ? 1 : 0;
                args.auto_delete_symlinks = autoDeleteSymlinks.checked ? 1 : 0;
                summary.push('files into ' + resolvedLocalDir);
            } else {
                // No files requested -- tells the backend to skip the rsync
                // step entirely and only run the database migration below.
                args.db_only = 1;
            }

            if (dbEnabled) {
                args.db_migrate = 1;
                var mode = dbSourceMode.value;
                args.db_source_mode = mode;
                if (mode === 'wp_config') {
                    var wpPath = dbWpConfigPath.value.trim();
                    if (!wpPath) {
                        formStatus.textContent = 'Remote wp-config.php path is required.';
                        formStatus.style.color = theme.bad;
                        dbWpConfigPath.focus();
                        return;
                    }
                    args.db_wp_config_path = wpPath;
                    summary.push('the database (credentials from wp-config.php)');
                } else if (mode === 'env') {
                    var envPath = envSelect.value ? envSelect.value.trim() : '';
                    if (!envPath) {
                        formStatus.textContent = 'No .env file detected under the remote source path yet. Wait for the scan to finish, or choose another credentials source.';
                        formStatus.style.color = theme.bad;
                        return;
                    }
                    args.db_env_path = envPath;
                    summary.push('the database (credentials from .env)');
                } else {
                    var manualName = dbName.value.trim();
                    var manualUser = dbUser.value.trim();
                    if (!manualName || !manualUser) {
                        formStatus.textContent = 'Database name and username are required for manual mode.';
                        formStatus.style.color = theme.bad;
                        return;
                    }
                    args.db_host = dbHost.value.trim() || '127.0.0.1';
                    args.db_port = dbPort.value.trim() || '3306';
                    args.db_name = manualName;
                    args.db_user = manualUser;
                    args.db_password = dbPassword.value.trim();
                    summary.push('the database "' + manualName + '"');
                }
            }

            var confirmMsg = 'Migrate ' + summary.join(' and ') + ' from the remote server?';
            if (filesEnabled && syncMode.checked) {
                confirmMsg += ' Sync Mode will delete local files that do not exist remotely.';
            }
            if (!window.confirm(confirmMsg)) return;

            startBtn.disabled = true;
            requestPlugin('start_copy', args, function (data) {
                if (!data || !data.status) {
                    refreshStartButtonState();
                    formStatus.textContent = (data && (data.message || data.msg)) || 'Failed to start migration.';
                    formStatus.style.color = theme.bad;
                    return;
                }
                activeTaskId = data.data.task_id;
                form.style.display = 'none';
                transferPanel.style.display = 'flex';
                progressBar.style.width = '0%';
                metricProgress.textContent = '0%';
                metricSpeed.textContent = '--';
                metricEta.textContent = '--:--:--';
                setStatusBadge('RUNNING', 'rgba(245,158,11,0.13)', theme.warn);
                consoleEl.innerHTML = '';
                resetPostMigrateBox();
                cancelBtn.style.display = '';
                closePanelBtn.style.display = 'none';
                pollStatus();
            });
        });

        cancelBtn.addEventListener('click', function () {
            if (!activeTaskId) return;
            if (!window.confirm('Force terminate the current migration?')) return;
            requestPlugin('cancel_task', { task_id: activeTaskId }, function (data) {
                if (data && data.status) {
                    stopPolling();
                    setStatusBadge('CANCELLED', 'rgba(220,70,40,0.12)', theme.bad);
                    cancelBtn.style.display = 'none';
                    closePanelBtn.style.display = '';
                }
            });
        });

        closePanelBtn.addEventListener('click', function () {
            transferPanel.style.display = 'none';
            form.style.display = '';
            activeTaskId = null;
            formStatus.textContent = '';
            refreshStartButtonState();
        });

        historyBtn.addEventListener('click', function () {
            requestPlugin('get_history', {}, function (data) {
                var list = data || [];
                if (!Array.isArray(list)) list = [];
                if (resolvedLocalDir) {
                    list = list.filter(function (item) { return item.local_dir === resolvedLocalDir; });
                }

                var ov = openOverlay(theme, 'Transfer History' + (siteName ? ' -- ' + siteName : ''));
                if (!list.length) {
                    ov.body.innerHTML = '<p style="opacity:0.6;font-size:13px;">No migrations recorded for this website yet.</p>';
                    return;
                }

                var html = '<table style="width:100%;border-collapse:collapse;font-size:12.5px;">' +
                    '<thead><tr style="text-align:left;opacity:0.6;">' +
                    '<th style="padding:6px 4px;">Host</th><th style="padding:6px 4px;">Remote Dir</th>' +
                    '<th style="padding:6px 4px;">Status</th><th style="padding:6px 4px;">Started</th><th></th>' +
                    '</tr></thead><tbody>';
                list.forEach(function (item) {
                    var started = new Date(item.started_at * 1000).toLocaleString();
                    var statusColor = item.status === 'success' ? theme.good : (item.status === 'running' ? theme.warn : theme.bad);
                    html += '<tr style="border-top:1px solid ' + theme.borderColor + ';">' +
                        '<td style="padding:6px 4px;font-family:Menlo,Consolas,monospace;">' + item.host + '</td>' +
                        '<td style="padding:6px 4px;">' + item.remote_dir + '</td>' +
                        '<td style="padding:6px 4px;color:' + statusColor + ';font-weight:600;">' + item.status + '</td>' +
                        '<td style="padding:6px 4px;opacity:0.7;">' + started + '</td>' +
                        '<td style="padding:6px 4px;"><button type="button" class="mig-btn mig-view-log" data-task="' + item.task_id + '" ' +
                        'style="cursor:pointer;font-size:11px;padding:3px 8px;border-radius:4px;border:1px solid ' + theme.borderColor + ';background:transparent;color:' + theme.textColor + ';">Log</button></td>' +
                        '</tr>';
                });
                html += '</tbody></table>';
                ov.body.innerHTML = html;

                ov.body.querySelectorAll('.mig-view-log').forEach(function (btn) {
                    btn.addEventListener('click', function () {
                        var taskId = btn.getAttribute('data-task');
                        requestPlugin('get_task_status', { task_id: taskId }, function (logData) {
                            var logOv = openOverlay(theme, 'Log -- Task #' + taskId);
                            var logs = (logData && logData.logs) || 'No log records found for this task.';
                            logOv.body.innerHTML = '<div style="background:rgba(128,128,128,0.08);border-radius:4px;padding:10px;' +
                                'border:1px solid ' + theme.borderColor + ';height:320px;overflow-y:auto;font-family:Menlo,Consolas,monospace;font-size:11.5px;white-space:pre-wrap;">' +
                                logs.replace(/</g, '&lt;') + '</div>';
                        });
                    });
                });
            });
        });

        tabItem.addEventListener('click', activateOurs);

        // Clicking any real tab must restore the native pane and hide ours.
        tabsWrapper.addEventListener('click', function (e) {
            var tabEl = e.target.closest ? e.target.closest('.n-tabs-tab') : null;
            if (tabEl && tabEl.getAttribute('data-name') !== CUSTOM_TAB_NAME) deactivateOurs();
        });
    }

    function scan() {
        var dialogs = document.querySelectorAll('.n-dialog');
        var withTabsModal = 0;
        for (var i = 0; i < dialogs.length; i++) {
            var dialogEl = dialogs[i];
            if (dialogEl.querySelector('.bt-tabs-modal')) {
                withTabsModal++;
                attach(dialogEl);
            }
        }
        if (dialogs.length) {
            dlog('scan(): found', dialogs.length, '.n-dialog element(s),', withTabsModal, 'with .bt-tabs-modal inside');
        }
    }

    if (window.MutationObserver) {
        var observer = new MutationObserver(function () { scan(); });
        observer.observe(document.body, { childList: true, subtree: true });
    } else {
        setInterval(scan, 1000);
    }

    // Also scan once in case a modal is already open when this script loads.
    scan();
})();
