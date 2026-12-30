#!/usr/bin/env python
# -*- coding: utf-8 -*-
import sys
import os
import hashlib
import json
import subprocess
import time
import re
import secrets
import shlex
import socket
import traceback

# Try importing paramiko for SSH/SFTP testing and folder browsing
try:
    import paramiko
    HAS_PARAMIKO = True
except ImportError:
    HAS_PARAMIKO = False

def print_result(status, message, data=None):
    print(json.dumps({"status": status, "message": message, "msg": message, "data": data}))
    sys.exit(0)

def log_error(err_type, message):
    try:
        with open("/tmp/ssh_plugin_error.log", "a") as f:
            f.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] [{err_type}] {message}\n")
    except Exception:
        pass

def _get_ssh_host_admin():
    # aaPanel's Terminal module stores saved SSH hosts as AES-encrypted
    # info.json files under config/ssh_info/<host>_<port>/, not in any
    # sqlite table. Reuse the panel's own class so decryption (key from
    # data/a_pass.pl) matches exactly what aaPanel itself uses.
    panel_class = "/www/server/panel/class"
    panel_class_v2 = "/www/server/panel/class_v2"
    if panel_class not in sys.path:
        sys.path.append(panel_class)
    if panel_class_v2 not in sys.path:
        sys.path.append(panel_class_v2)
    import ssh_terminal_v2
    return ssh_terminal_v2.ssh_host_admin()

def load_node_credentials(node_id):
    try:
        ssh_admin = _get_ssh_host_admin()
        info = ssh_admin.get_ssh_info(node_id)
        if not info:
            return None

        host = info.get("host")
        port = info.get("port") or 22
        username = info.get("username") or "root"
        password = info.get("password") or ""
        key = info.get("pkey") or ""

        return {
            "host": host,
            "port": int(port),
            "username": username,
            "password": password,
            "key": key,
            "auth_type": "key" if key else "password"
        }
    except Exception as e:
        log_error("SSH_INFO_LOAD_ERROR", f"Failed to load credentials for node {node_id}: {str(e)}")
        return None

def get_hosts():
    hosts = []
    try:
        ssh_admin = _get_ssh_host_admin()
    except Exception as e:
        log_error("SSH_HOSTS_LOAD_ERROR", f"Failed to load aaPanel ssh_terminal_v2 module: {traceback.format_exc()}")
        print_result(False, f"Could not read aaPanel's saved SSH hosts: {str(e)}")
        return

    save_path = ssh_admin._save_path
    if not os.path.exists(save_path):
        print_result(True, "Success", hosts)
        return

    for name in sorted(os.listdir(save_path)):
        info_file = os.path.join(save_path, name, "info.json")
        if not os.path.exists(info_file):
            continue
        try:
            info = ssh_admin.get_ssh_info(name)
        except Exception as e:
            log_error("SSH_INFO_DECODE_ERROR", f"Failed to decrypt saved SSH host '{name}': {traceback.format_exc()}")
            continue
        if not info:
            continue

        host_ip = info.get("host")
        port = info.get("port") or 22
        user = info.get("username") or "root"
        remark = info.get("ps") or f"{user}@{host_ip}"

        hosts.append({
            "id": name,
            "host": host_ip,
            "port": int(port),
            "username": user,
            "remark": remark,
            "has_password": bool(info.get("password")),
            "has_key": bool(info.get("pkey"))
        })

    print_result(True, "Success", hosts)

def read_local_sites():
    db_paths = [
        "/www/server/panel/data/default.db",
        "/www/server/panel/data/db/panel.db",
        "/www/server/panel/data/panel.db"
    ]
    sites = []
    import sqlite3
    
    for path in db_paths:
        if os.path.exists(path):
            if not os.access(path, os.R_OK):
                continue
            try:
                conn = sqlite3.connect(path)
                cursor = conn.cursor()
                cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='sites'")
                if cursor.fetchone():
                    cursor.execute("PRAGMA table_info(sites)")
                    columns = [c[1] for c in cursor.fetchall()]
                    
                    cursor.execute("SELECT * FROM sites")
                    rows = cursor.fetchall()
                    for row in rows:
                        site = {}
                        for i, col in enumerate(columns):
                            site[col] = row[i]
                        
                        sites.append({
                            "id": site.get("id") or site.get("ID"),
                            "name": site.get("name"),
                            "path": site.get("path")
                        })
                    conn.close()
                    break
                conn.close()
            except Exception as e:
                log_error("SITES_READ_ERROR", f"Exception while reading websites from {path}: {str(e)}")

    return sites

def get_sites():
    print_result(True, "Success", read_local_sites())

def test_ssh(config):
    node_id = config.get("node_id")
    if node_id:
        creds = load_node_credentials(node_id)
        if not creds:
            print_result(False, f"Node ID {node_id} not found in hosts database.")
        config.update(creds)

    host = config.get("host")
    port = int(config.get("port", 22))
    username = config.get("username", "root")
    auth_type = config.get("auth_type", "password")
    password = config.get("password", "")
    key_content = config.get("key", "")

    # Quick socket check first
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(3)
        sock.connect((host, port))
        sock.close()
    except Exception as e:
        print_result(False, f"Port check failed: Host {host}:{port} is unreachable. Error: {str(e)}")

    if not HAS_PARAMIKO:
        return test_ssh_shell(host, port, username, auth_type, password, key_content)

    try:
        ssh = paramiko.SSHClient()
        ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        
        if auth_type == "key" and key_content:
            from io import StringIO
            key_file = StringIO(key_content)
            try:
                pkey = paramiko.RSAKey.from_private_key(key_file)
            except Exception:
                try:
                    key_file.seek(0)
                    pkey = paramiko.Ed25519Key.from_private_key(key_file)
                except Exception as e:
                    print_result(False, f"Failed to parse private key: {str(e)}")
            ssh.connect(host, port=port, username=username, pkey=pkey, timeout=5)
        else:
            ssh.connect(host, port=port, username=username, password=password, timeout=5)
        
        ssh.close()
        print_result(True, "SSH Connection Successful!")
    except Exception as e:
        print_result(False, f"SSH Authentication Failed: {str(e)}")

def test_ssh_shell(host, port, username, auth_type, password, key_content):
    if auth_type == "key" and key_content:
        key_path = "/tmp/test_ssh_key_" + str(int(time.time()))
        with open(key_path, "w") as f:
            f.write(key_content)
        os.chmod(key_path, 0o600)
        cmd = f"ssh -i {key_path} -p {port} -o StrictHostKeyChecking=no -o ConnectTimeout=5 {username}@{host} 'echo success'"
    else:
        cmd = f"ssh -p {port} -o StrictHostKeyChecking=no -o ConnectTimeout=5 {username}@{host} 'echo success'"
        if subprocess.call("which sshpass", shell=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE) == 0:
            cmd = f"sshpass -p '{password}' " + cmd
        else:
            print_result(True, "Port is open, but authentication check requires sshpass or paramiko library.")
            return

    try:
        p = subprocess.Popen(cmd, shell=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        out, err = p.communicate()
        if auth_type == "key" and os.path.exists(key_path):
            os.remove(key_path)
        
        if p.returncode == 0:
            print_result(True, "SSH Connection Successful!")
        else:
            print_result(False, f"Connection failed: {err.decode('utf-8', 'ignore').strip()}")
    except Exception as e:
        print_result(False, f"Failed to test connection: {str(e)}")

def list_remote_dir(config):
    node_id = config.get("node_id")
    if node_id:
        creds = load_node_credentials(node_id)
        if not creds:
            print_result(False, f"Node ID {node_id} not found.")
        config.update(creds)

    host = config.get("host")
    port = int(config.get("port", 22))
    username = config.get("username", "root")
    auth_type = config.get("auth_type", "password")
    password = config.get("password", "")
    key_content = config.get("key", "")
    path = config.get("path", "/")

    if not HAS_PARAMIKO:
        return list_remote_dir_shell(host, port, username, auth_type, password, key_content, path)

    try:
        ssh = paramiko.SSHClient()
        ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        if auth_type == "key" and key_content:
            from io import StringIO
            key_file = StringIO(key_content)
            try:
                pkey = paramiko.RSAKey.from_private_key(key_file)
            except Exception:
                key_file.seek(0)
                pkey = paramiko.Ed25519Key.from_private_key(key_file)
            ssh.connect(host, port=port, username=username, pkey=pkey, timeout=5)
        else:
            ssh.connect(host, port=port, username=username, password=password, timeout=5)
        
        sftp = ssh.open_sftp()
        try:
            files = sftp.listdir_attr(path)
            result = []
            for f in files:
                is_dir = (f.st_mode & 0o170000) == 0o040000
                result.append({
                    "name": f.filename,
                    "is_dir": is_dir,
                    "size": f.st_size,
                    "mtime": f.st_mtime
                })
            sftp.close()
            ssh.close()
            print_result(True, "Success", result)
        except Exception as e:
            print_result(False, f"Failed to read directory {path}: {str(e)}")
    except Exception as e:
        print_result(False, f"SSH Connection Failed: {str(e)}")

def list_remote_dir_shell(host, port, username, auth_type, password, key_content, path):
    cmd = f"ls -p {path}"
    if auth_type == "key" and key_content:
        key_path = "/tmp/list_ssh_key_" + str(int(time.time()))
        with open(key_path, "w") as f:
            f.write(key_content)
        os.chmod(key_path, 0o600)
        ssh_cmd = f"ssh -i {key_path} -p {port} -o StrictHostKeyChecking=no {username}@{host} '{cmd}'"
    else:
        ssh_cmd = f"ssh -p {port} -o StrictHostKeyChecking=no {username}@{host} '{cmd}'"
        if subprocess.call("which sshpass", shell=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE) == 0:
            ssh_cmd = f"sshpass -p '{password}' " + ssh_cmd
        else:
            print_result(False, "Listing directories requires 'paramiko' or 'sshpass' installed.")
            return

    try:
        p = subprocess.Popen(ssh_cmd, shell=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        out, err = p.communicate()
        if auth_type == "key" and os.path.exists(key_path):
            os.remove(key_path)
        
        if p.returncode == 0:
            lines = out.decode("utf-8", "ignore").strip().split("\n")
            result = []
            for line in lines:
                if not line: continue
                is_dir = line.endswith("/")
                name = line[:-1] if is_dir else line
                result.append({
                    "name": name,
                    "is_dir": is_dir,
                    "size": 0,
                    "mtime": int(time.time())
                })
            print_result(True, "Success", result)
        else:
            print_result(False, f"Failed: {err.decode('utf-8', 'ignore').strip()}")
    except Exception as e:
        print_result(False, f"Failed to list directory: {str(e)}")

def find_env_files(config):
    node_id = config.get("node_id")
    if node_id:
        creds = load_node_credentials(node_id)
        if not creds:
            print_result(False, f"Node ID {node_id} not found.")
            return
        config.update(creds)

    path = config.get("path", "").strip()
    if not path:
        print_result(False, "Remote path is required.")
        return

    escaped_path = path.replace("'", "'\\''")
    cmd = f"find '{escaped_path}' -maxdepth 3 -iname '.env' -type f 2>/dev/null"
    status, out, err = run_remote_ssh_command(config, cmd)
    if not status:
        print_result(False, f"Failed to scan for .env files: {err or 'unknown error'}")
        return

    files = sorted(set(line.strip() for line in out.splitlines() if line.strip()))
    print_result(True, "Success", files)

def get_local_mysql_root():
    # 1. Try /www/server/panel/data/mysql-root.pl
    root_pl_path = "/www/server/panel/data/mysql-root.pl"
    if os.path.exists(root_pl_path):
        try:
            with open(root_pl_path, "r") as f:
                pwd = f.read().strip()
                if pwd:
                    return pwd
        except Exception:
            pass

    # 2. Try SQLite
    db_paths = [
        "/www/server/panel/data/default.db",
        "/www/server/panel/data/db/panel.db",
        "/www/server/panel/data/panel.db"
    ]
    for path in db_paths:
        if os.path.exists(path):
            try:
                import sqlite3
                conn = sqlite3.connect(path)
                cursor = conn.cursor()
                cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='config'")
                if cursor.fetchone():
                    cursor.execute("SELECT mysql_root FROM config LIMIT 1")
                    row = cursor.fetchone()
                    if row and row[0]:
                        pwd = row[0].strip()
                        conn.close()
                        return pwd
                conn.close()
            except Exception:
                pass
    
    # 3. Development / Laragon fallback (empty on Windows Laragon usually)
    return ""

def connect_ssh(config):
    # Raises when the server cannot be reached or refuses the sign-in.
    ssh = paramiko.SSHClient()
    ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    options = {"port": int(config.get("port") or 22), "username": config.get("username") or "root", "timeout": 10}
    key_content = config.get("key", "")
    if config.get("auth_type", "password") == "key" and key_content:
        from io import StringIO
        try:
            options["pkey"] = paramiko.RSAKey.from_private_key(StringIO(key_content))
        except Exception:
            options["pkey"] = paramiko.Ed25519Key.from_private_key(StringIO(key_content))
    else:
        options["password"] = config.get("password", "")
    ssh.connect(config.get("host"), **options)
    return ssh

def run_remote_ssh_command(config, command, output_path=None, script=None):
    # Returns (ok, output, error). With output_path the output goes to that
    # file instead, so that a large database never has to fit in memory.
    # script is the input of the command. Passwords belong there, because
    # every user of the other server can see the command itself.
    if HAS_PARAMIKO:
        try:
            ssh = connect_ssh(config)
            try:
                stdin, stdout, stderr = ssh.exec_command(command)
                # The error output is read at the same time: a full buffer
                # there would otherwise stop the command halfway.
                import threading
                errors = []
                reader = threading.Thread(target=lambda: errors.append(stderr.read()))
                reader.daemon = True
                reader.start()
                if script is not None:
                    stdin.write(script)
                    stdin.flush()
                stdin.channel.shutdown_write()
                out_val = ""
                if output_path:
                    with open_private(output_path) as f:
                        while True:
                            chunk = stdout.read(1024 * 1024)
                            if not chunk:
                                break
                            f.write(chunk)
                else:
                    out_val = stdout.read().decode('utf-8', 'ignore')
                exit_status = stdout.channel.recv_exit_status()
                reader.join(10)
                return exit_status == 0, out_val, b"".join(errors).decode('utf-8', 'ignore')
            finally:
                ssh.close()
        except Exception as e:
            return False, "", str(e)

    # Fallback to the ssh program
    key_path = None
    try:
        ssh_cmd, env, key_path = ssh_program(config)
        ssh_cmd = ssh_cmd + [f"{config.get('username') or 'root'}@{config.get('host')}", command]
        data = (script or "").encode('utf-8')
        if output_path:
            with open_private(output_path) as f:
                p = subprocess.run(ssh_cmd, env=env, input=data, stdout=f, stderr=subprocess.PIPE)
            return p.returncode == 0, "", p.stderr.decode('utf-8', 'ignore')
        p = subprocess.run(ssh_cmd, env=env, input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        return p.returncode == 0, p.stdout.decode('utf-8', 'ignore'), p.stderr.decode('utf-8', 'ignore')
    except Exception as e:
        return False, "", str(e)
    finally:
        if key_path and os.path.exists(key_path):
            os.remove(key_path)

def open_private(path):
    # Only root may read it: these files hold passwords, keys and databases.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(fd, 0o600)
    return os.fdopen(fd, "wb")

def ssh_program(config):
    # The ssh command without the host, its environment, and the key file to
    # delete afterwards. The password goes through the environment, because
    # every user of this server can see the arguments of a command.
    env = dict(os.environ)
    key_path = None
    command = []
    if config.get("auth_type", "password") == "key" and config.get("key"):
        key_path = os.path.join("/tmp", f"copy_key_{config.get('task_id') or 'x'}_{secrets.token_hex(8)}")
        with open_private(key_path) as f:
            f.write((config["key"].strip() + "\n").encode())
    elif has_sshpass():
        env["SSHPASS"] = config.get("password", "")
        command = ["sshpass", "-e"]
    command += ["ssh"] + (["-i", key_path] if key_path else [])
    command += ["-p", str(int(config.get("port") or 22)), "-o", "StrictHostKeyChecking=no"]
    return command, env, key_path

def has_sshpass(install=False):
    def found():
        return subprocess.call("which sshpass", shell=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE) == 0
    if not found() and install:
        subprocess.call("yum install -y sshpass || apt-get install -y sshpass", shell=True,
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return found()

def run_local_mysql_query(queries, root_password):
    if root_password:
        cmd = ["mysql", "-uroot", f"-p{root_password}", "-e", queries]
    else:
        cmd = ["mysql", "-uroot", "-e", queries]
    
    try:
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        out, err = p.communicate()
        return p.returncode == 0, out, err
    except Exception as e:
        return False, b"", str(e).encode('utf-8')

def import_local_sql_dump(db_name, root_password, dump_path):
    if root_password:
        cmd = ["mysql", "-uroot", f"-p{root_password}", db_name]
    else:
        cmd = ["mysql", "-uroot", db_name]

    def run():
        with open(dump_path, "rb", buffering=0) as f:
            # New MariaDB versions start a dump with a line that other
            # versions, and MySQL, refuse.
            first = f.read(200).split(b"\n", 1)[0]
            f.seek(len(first) + 1 if b"enable the sandbox mode" in first else 0)
            p = subprocess.Popen(cmd, stdin=f, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            out, err = p.communicate()
            return p.returncode == 0, out, err

    try:
        ok, out, err = run()
        if not ok and b"Unknown collation" in err and b"utf8mb4_0900_ai_ci" in err:
            # The default of MySQL 8, which MariaDB and MySQL 5.7 do not have.
            subprocess.check_call(["sed", "-i", "s/utf8mb4_0900_ai_ci/utf8mb4_unicode_ci/g", dump_path])
            ok, out, err = run()
        return ok, out, err
    except Exception as e:
        return False, b"", str(e).encode('utf-8')

def sql_text(value):
    return "'" + str(value).replace("\\", "\\\\").replace("'", "\\'") + "'"

def sql_name(value):
    return "`" + str(value).replace("`", "``") + "`"

def mysql_error(err):
    # Without the statement, which can have a password in it
    lines = err.decode('utf-8', 'ignore').strip().splitlines()
    return next((line for line in reversed(lines) if line.startswith("ERROR")), lines[-1] if lines else "unknown error")

def query_rows(query):
    ok, out, err = run_local_mysql_query(query, get_local_mysql_root())
    if not ok:
        raise RuntimeError("MySQL on this server did not answer: " + mysql_error(err))
    return out.decode('utf-8', 'ignore').splitlines()[1:]

def local_databases():
    # {name: whether it has tables}
    rows = query_rows("SELECT s.schema_name, COUNT(t.table_name) FROM information_schema.schemata s "
                      "LEFT JOIN information_schema.tables t ON t.table_schema = s.schema_name GROUP BY s.schema_name")
    return {row.rsplit("\t", 1)[0]: row.rsplit("\t", 1)[1] != "0" for row in rows}

# Accounts of MySQL itself. Giving one of them the password of the other
# server would lock aaPanel, and every website that uses it, out of MySQL.
RESERVED_DB_USERS = ("root", "mysql", "mariadb.sys", "mysql.sys", "mysql.session", "mysql.infoschema", "debian-sys-maint")

LOCAL_USER_SUFFIX = "_local"

def mysql_login_works(user, password):
    for host in ("localhost", "127.0.0.1"):
        p = subprocess.run(["mysql", "-h", host, "-u", user, "-e", "SELECT 1"], env=dict(os.environ, MYSQL_PWD=password),
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if p.returncode == 0:
            return True
    return False

def saved_db_password(db_user):
    # The password that aaPanel shows for a database user, or ""
    import sqlite3
    try:
        conn = sqlite3.connect("/www/server/panel/data/default.db")
        try:
            row = conn.execute("SELECT password FROM databases WHERE username = ?", (db_user,)).fetchone()
        finally:
            conn.close()
        return row[0] or "" if row else ""
    except sqlite3.Error:
        return ""

def existing_db_account(db_name):
    # The (user, password) that aaPanel has for a database on this server, or
    # None when it has none that works
    import sqlite3
    try:
        conn = sqlite3.connect("/www/server/panel/data/default.db")
        try:
            row = conn.execute("SELECT username, password FROM databases WHERE name = ?", (db_name,)).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return None
    return tuple(row) if row and row[0] and row[1] and mysql_login_works(row[0], row[1]) else None

def local_db_account(db_name, db_user, db_password):
    # The (user, password) for the copy of a database. It is the same as on
    # the other server, unless that would change an account that is in use.
    # Without a known user it gets one with the name of the database.
    if not db_user:
        db_user = re.sub(r"\W", "_", db_name)[:32]
        db_password = saved_db_password(db_user) or secrets.token_urlsafe(18)
    taken = db_user.lower() in RESERVED_DB_USERS
    if not taken and query_rows(f"SELECT User FROM mysql.user WHERE User = {sql_text(db_user)}"):
        taken = not mysql_login_works(db_user, db_password)
    if not taken:
        return db_user, db_password
    # Always the same account for a database: another website here can use it
    name = re.sub(r"\W", "_", db_name)[:20] + "_" + hashlib.md5(db_name.encode()).hexdigest()[:4] + LOCAL_USER_SUFFIX
    password = saved_db_password(name)
    if not password or not mysql_login_works(name, password):
        password = secrets.token_urlsafe(18)
    return name, password

def shell_script(body):
    # For the input of "sh". The commands in it must not read the script itself.
    return "main() {\n" + body + "\n}\nmain </dev/null\n"

def db_sign_in(db):
    # Shell code that sets the arguments and the password for mysql and mysqldump
    where = ["-S", db["socket"]] if db.get("socket") else ["-h", db["host"], "-P", str(db["port"])]
    return (f"MYSQL_PWD={shlex.quote(db['password'])}; export MYSQL_PWD\n"
            "set -- " + " ".join(shlex.quote(x) for x in where + ["-u", db["user"]]))

def copy_database(config, db, log, hosts=("localhost", "127.0.0.1"), site_id=0):
    # Copies one database from the other server. db has host, port, name, user
    # and password, and maybe socket. It can also have admin: shell code like
    # that of db_sign_in() for an account that can read every database, or
    # with is_admin False one that can read this database.
    # Returns the (user, password) that works here, and raises RuntimeError
    # with the reason when it fails.
    tag = secrets.token_hex(8)
    dump_path = os.path.join("/tmp", f"db_migrate_{config.get('task_id') or 'x'}_{tag}.sql")
    # Only an administrator can read the procedures and events
    ways = [(db["admin"], " --routines --events" if db.get("is_admin", True) else "")] if db.get("admin") else []
    if db.get("user"):
        ways.append((db_sign_in(db), ""))
    try:
        log(f"Reading database {db['name']} from the other server...")
        for sign_in, options in ways:
            script = (sign_in + "\nfor d in mysqldump mariadb-dump /www/server/mysql/bin/mysqldump /usr/local/mysql/bin/mysqldump; do\n"
                      '    if command -v "$d" >/dev/null 2>&1; then exec "$d" "$@" --single-transaction --quick --no-tablespaces'
                      f"{options} --loose-set-gtid-purged=OFF {shlex.quote(db['name'])}; fi\ndone\n"
                      "echo 'mysqldump is not installed on the other server' >&2; exit 1")
            ok, _, err = run_remote_ssh_command(config, "sh", output_path=dump_path, script=shell_script(script))
            if ok:
                break
        else:
            raise RuntimeError(f"The database {db['name']} could not be read: {err.strip() or 'unknown error'}")
        user, password = local_db_account(db["name"], db["user"], db["password"])
        if db["user"] and user != db["user"]:
            log(f"The MySQL user {db['user']} is already in use on this server, so the copy gets the user {user}.")
        queries = f"CREATE DATABASE IF NOT EXISTS {sql_name(db['name'])} CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;\n"
        for host in hosts:
            account = f"{sql_text(user)}@{sql_text(host)}"
            queries += (f"CREATE USER IF NOT EXISTS {account} IDENTIFIED BY {sql_text(password)};\n"
                        f"ALTER USER {account} IDENTIFIED BY {sql_text(password)};\n"
                        f"GRANT ALL PRIVILEGES ON {sql_name(db['name'])}.* TO {account};\n")
        root_password = get_local_mysql_root()
        ok, _, err = run_local_mysql_query(queries + "FLUSH PRIVILEGES;", root_password)
        if not ok:
            raise RuntimeError(f"The database {db['name']} could not be created: {mysql_error(err)}")
        log(f"Importing database {db['name']}...")
        ok, _, err = import_local_sql_dump(db["name"], root_password, dump_path)
        if not ok:
            raise RuntimeError(f"The database {db['name']} could not be imported: {mysql_error(err)}")
        register_database_in_aapanel(db["name"], user, password, site_id)
        log(f"Database {db['name']} is ready.")
        return user, password
    finally:
        if os.path.exists(dump_path):
            os.remove(dump_path)

ENV_KEYS = {
    "host": ("DB_HOST",), "port": ("DB_PORT",),
    "name": ("DB_DATABASE", "DB_NAME", "MYSQL_DATABASE"),
    "user": ("DB_USERNAME", "DB_USER", "MYSQL_USER"),
    "password": ("DB_PASSWORD", "DB_PASS", "MYSQL_PASSWORD"),
}
WP_KEYS = {"host": "DB_HOST", "name": "DB_NAME", "user": "DB_USER", "password": "DB_PASSWORD"}

def parse_env(text):
    values = {}
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("export "):
            line = line[7:].lstrip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        key, val = line.split('=', 1)
        val = val.strip()
        quoted = re.match(r"""(["'])(.*?)(?<!\\)\1""", val)
        if quoted:
            val = quoted.group(2)
            if quoted.group(1) == '"':
                val = re.sub(r'\\(["\\$])', r'\1', val)
        else:
            val = re.split(r"\s+#", val, maxsplit=1)[0]
        values[key.strip()] = val
    return values

def _split_db_host(raw, port):
    # "localhost:3307" and "localhost:/tmp/mysql.sock" are both valid
    host, _, extra = raw.partition(":") if raw.count(":") == 1 else (raw, "", "")
    return {"host": host or "localhost", "port": extra if extra.isdigit() else str(port or "3306"),
            "socket": extra if extra.startswith("/") else ""}

def db_from_env(text):
    values = parse_env(text)
    def first(field):
        return next((values[k] for k in ENV_KEYS[field] if values.get(k)), "")
    db = _split_db_host(first("host") or "127.0.0.1", first("port"))
    db.update(name=first("name"), user=first("user"), password=first("password"),
              driver=values.get("DB_CONNECTION") or "mysql")
    return db

def db_from_wp_config(text):
    db = _split_db_host(extract_wp_define(text, "DB_HOST") or "localhost", "3306")
    db.update(name=extract_wp_define(text, "DB_NAME"), user=extract_wp_define(text, "DB_USER"),
              password=extract_wp_define(text, "DB_PASSWORD"), driver="mysql")
    return db

def change_db_settings(path, kind, changes):
    # Changes host, port, user or password in the copied .env or wp-config.php
    with open(path, encoding="utf-8", errors="surrogateescape", newline="") as f:
        text = f.read()
    for field, value in changes.items():
        if kind == "env":
            quoted = '"' + re.sub(r'(["\\$])', r'\\\1', value) + '"' if re.search(r"[^\w.-]", value) else value
            pattern = r"(?m)^([ \t]*(?:export[ \t]+)?(?:%s)[ \t]*=)[^\r\n]*" % "|".join(ENV_KEYS[field])
            text, count = re.subn(pattern, lambda m: m.group(1) + quoted, text)
            if not count:
                text = text.rstrip("\r\n") + "\n%s=%s\n" % (ENV_KEYS[field][0], quoted)
        elif field in WP_KEYS:
            quoted = "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"
            pattern = r"(?s)(define\s*\(\s*['\"]%s['\"]\s*,\s*)(['\"]).*?\2(\s*\))" % WP_KEYS[field]
            text = re.sub(pattern, lambda m: m.group(1) + quoted + m.group(3), text)
    with open(path, "w", encoding="utf-8", errors="surrogateescape", newline="") as f:
        f.write(text)

def register_database_in_aapanel(db_name, db_user, db_password, site_id=0):
    db_paths = [
        "/www/server/panel/data/default.db",
        "/www/server/panel/data/db/panel.db",
        "/www/server/panel/data/panel.db"
    ]
    for path in db_paths:
        if os.path.exists(path):
            try:
                import sqlite3
                conn = sqlite3.connect(path)
                cursor = conn.cursor()
                cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='databases'")
                if cursor.fetchone():
                    cursor.execute("SELECT id FROM databases WHERE name = ?", (db_name,))
                    if not cursor.fetchone():
                        row = {"name": db_name, "username": db_user, "password": db_password, "accept": "127.0.0.1",
                               "ps": "Migrated via SSH Plugin", "addtime": time.strftime('%Y-%m-%d %H:%M:%S')}
                        cursor.execute("PRAGMA table_info(databases)")
                        if site_id and "pid" in [c[1] for c in cursor.fetchall()]:
                            row["pid"] = site_id
                        cursor.execute("INSERT INTO databases ({0}) VALUES ({1})".format(
                            ", ".join(row), ", ".join("?" * len(row))), list(row.values()))
                    elif db_user.endswith(LOCAL_USER_SUFFIX):
                        cursor.execute("UPDATE databases SET username = ?, password = ? WHERE name = ?",
                                       (db_user, db_password, db_name))
                    conn.commit()
                conn.close()
                return True
            except Exception as e:
                log_error("SQLITE_REGISTER_ERROR", f"Failed to register db {db_name} in {path}: {str(e)}")
    return False

def extract_wp_define(content, name):
    m = re.search(r"define\s*\(\s*['\"]" + re.escape(name) + r"['\"]\s*,\s*(['\"])(.*?)\1\s*\)", content, re.DOTALL)
    return re.sub(r"\\(['\"\\])", r"\1", m.group(2)) if m else ""

def chown_migrated_folder(local_dir):
    # aaPanel's nginx/php-fpm workers run as www:www; files pulled in via
    # rsync keep whatever uid/gid rsync ran as (usually root), so the site
    # can't read/write them until ownership is corrected.
    #
    # aaPanel protects each site's .user.ini with `chattr +i` (immutable) so
    # the site's own PHP process can't tamper with its ini overrides --
    # chown on it always fails with "Operation not permitted", so it's
    # skipped explicitly (find -prune) instead of letting the recursive
    # chown choke on it. Using subprocess.run (not check_call) also matters
    # here: check_call never reads the piped stdout/stderr, so once enough
    # per-file errors fill the OS pipe buffer the child blocks writing to
    # it and the call hangs forever -- silently stalling the whole task
    # (including ever reporting the Laravel artisan results that already
    # ran before this step). run()/communicate() drain both pipes as the
    # process runs. -h changes a symlink itself, never the file it points to,
    # which can be missing or outside the website. The timeout guarantees this can't hang indefinitely
    # even if something else unexpected goes wrong.
    try:
        proc = subprocess.run(
            ["find", local_dir, "-name", ".user.ini", "-prune", "-o", "-exec", "chown", "-h", "www:www", "{}", "+"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=300
        )
        if proc.returncode == 0:
            return True, ""
        return False, (proc.stderr or "").strip() or f"chown exited with status {proc.returncode}"
    except subprocess.TimeoutExpired:
        return False, "chown timed out after 300 seconds"
    except Exception as e:
        return False, str(e)

def find_broken_symlinks(base_dir):
    broken = []
    for root, dirs, files in os.walk(base_dir, followlinks=False):
        for name in dirs + files:
            full = os.path.join(root, name)
            if os.path.islink(full) and not os.path.exists(full):
                broken.append(os.path.relpath(full, base_dir))
    return sorted(broken)

def get_site_name_by_path(local_dir):
    norm_path = os.path.normpath(local_dir)
    db_paths = [
        "/www/server/panel/data/default.db",
        "/www/server/panel/data/db/panel.db",
        "/www/server/panel/data/panel.db"
    ]
    import sqlite3
    for path in db_paths:
        if os.path.exists(path):
            try:
                conn = sqlite3.connect(path)
                cursor = conn.cursor()
                cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='sites'")
                if cursor.fetchone():
                    cursor.execute("SELECT name, path FROM sites")
                    for name, site_path in cursor.fetchall():
                        if site_path and os.path.normpath(site_path) == norm_path:
                            conn.close()
                            return name
                conn.close()
            except Exception:
                pass
    return None

def get_site_php_version(site_name):
    # aaPanel vhost configs reference the FPM socket by PHP version, e.g.
    # "include enable-php-74.conf" for nginx and
    # "proxy:unix:/tmp/php-cgi-74.sock" for Apache.
    vhost_paths = [
        "/www/server/panel/vhost/nginx/{0}.conf".format(site_name),
        "/www/server/panel/vhost/apache/{0}.conf".format(site_name),
    ]
    for vp in vhost_paths:
        if os.path.exists(vp):
            try:
                with open(vp, "r") as f:
                    content = f.read()
                m = re.search(r'(?:enable-php-|php-?cgi-?)(\d{2,3})', content)
                if m:
                    return m.group(1)
            except Exception:
                pass
    return None

PHP_FOLDER = "/www/server/php"
# The setting with symlink in its list of functions. readlink is another one.
SYMLINK_OFF = re.compile(r"(?im)^([ \t]*disable_functions[ \t]*=[^;\n]*?)(?:,[ \t]*symlink(?!\w)|(?<!\w)symlink(?!\w)[ \t]*,?[ \t]*)")

def php_ini_files(php_version):
    # Commands such as artisan use php-cli.ini when it exists
    paths = [os.path.join(PHP_FOLDER, str(php_version), "etc", name) for name in ("php.ini", "php-cli.ini")]
    return [p for p in paths if os.path.isfile(p)]

def read_ini(path):
    # latin-1 keeps every byte as it is
    with open(path, "r", encoding="latin-1", newline="") as f:
        return f.read()

def symlink_is_off(php_version):
    try:
        return any(SYMLINK_OFF.search(read_ini(path)) for path in php_ini_files(php_version))
    except OSError:
        return False

def enable_php_symlink(php_version):
    # Takes symlink out of the disabled functions of this PHP version. Returns
    # (changed, warning). The other disabled functions stay disabled.
    changed = False
    for path in php_ini_files(php_version):
        try:
            text = read_ini(path)
            new_text = text
            while SYMLINK_OFF.search(new_text):
                new_text = SYMLINK_OFF.sub(r"\1", new_text)
            if new_text == text:
                continue
            # A half written php.ini would stop every website that uses it
            path = os.path.realpath(path)
            temporary = path + ".antweb_tmp"
            try:
                with open(temporary, "w", encoding="latin-1", newline="") as f:
                    f.write(new_text)
                info = os.stat(path)
                os.chmod(temporary, info.st_mode & 0o7777)
                os.chown(temporary, info.st_uid, info.st_gid)
                os.replace(temporary, path)
            finally:
                if os.path.exists(temporary):
                    os.remove(temporary)
            changed = True
        except OSError as e:
            return changed, f"{path} could not be changed: {e.strerror}"
    if not changed:
        return False, ""
    # A reload lets running requests finish. Other websites use this PHP too.
    service = f"php-fpm-{php_version}"
    for command in ([f"/etc/init.d/{service}", "reload"], ["systemctl", "reload", service],
                    [f"/etc/init.d/{service}", "restart"], ["systemctl", "restart", service]):
        try:
            if subprocess.call(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) == 0:
                return True, ""
        except OSError:
            continue
    return True, f"PHP {php_version} could not be reloaded. Restart it in aaPanel."

def find_php_versions_with_symlink_disabled():
    # Used when the migrated folder can't be matched to a registered
    # website (e.g. a plain folder-to-folder transfer), so we can't know
    # which PHP version actually serves it -- report every installed PHP
    # version that currently has symlink() disabled instead.
    result = []
    if os.path.isdir(PHP_FOLDER):
        for version in sorted(os.listdir(PHP_FOLDER)):
            if symlink_is_off(version):
                result.append({"version": version})
    return result

def get_php_symlink_issues(local_dir, php_version=None):
    if php_version is None:
        site_name = get_site_name_by_path(local_dir)
        php_version = get_site_php_version(site_name) if site_name else None
    if php_version:
        return [{"version": php_version}] if symlink_is_off(php_version) else []
    return find_php_versions_with_symlink_disabled()

def find_artisan_dir(base_dir):
    # Laravel's "artisan" CLI entrypoint lives at the application root,
    # alongside .env -- check there first, then a shallow scan in case the
    # app was deployed inside a nested subfolder (e.g. a repo-name folder,
    # or a release-based layout such as Deployer/Envoyer's
    # "current -> releases/<timestamp>" symlink convention). followlinks
    # must be True here, or "current" (a symlink) is never descended into
    # and the artisan file living inside it is never found -- the same
    # symlink-heavy layouts that trigger this are exactly the ones that
    # also leave a pile of broken symlinks behind after a raw rsync.
    direct = os.path.join(base_dir, "artisan")
    if os.path.isfile(direct):
        return base_dir

    # A symlink cycle (e.g. a release symlinking back into an ancestor)
    # can't loop forever here: depth is measured off the traversal path
    # itself, which strictly grows by one per subdirectory regardless of
    # what a symlink's target real path is, so the depth>=2 prune below
    # always halts recursion -- no separate cycle guard needed.
    for root, dirs, files in os.walk(base_dir, followlinks=True):
        depth = root[len(base_dir):].count(os.sep)
        if depth >= 2:
            dirs[:] = []
            continue
        if "artisan" in files:
            return root
    return None

def get_php_binary(php_version):
    path = "/www/server/php/{0}/bin/php".format(php_version)
    return path if os.path.exists(path) else None

def run_artisan_commands(artisan_dir, php_bin, log_file):
    # Every command below always runs, even if an earlier one failed or
    # timed out -- a broken config:cache shouldn't prevent storage:link,
    # up, or cache:clear from still being attempted.
    commands = ["config:cache", "fusion:sync", "storage:link", "up", "cache:clear"]
    results = []
    for cmd in commands:
        try:
            p = subprocess.Popen([php_bin, "artisan", cmd], cwd=artisan_dir,
                                  stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
            try:
                out, _ = p.communicate(timeout=120)
                ok = p.returncode == 0
            except subprocess.TimeoutExpired:
                p.kill()
                out, _ = p.communicate()
                out = (out or "") + "\nCommand timed out after 120 seconds and was killed."
                ok = False
        except Exception as e:
            out = str(e)
            ok = False
        output = out.strip()[:2000]
        results.append({"command": cmd, "ok": ok, "output": output})
        with open(log_file, "a") as lf:
            lf.write("php artisan {0}: {1}\n".format(cmd, "OK" if ok else "FAILED"))
            if output:
                lf.write(output + "\n")
    return results

def migrate_database(config, log_file, update_status):
    db_migrate = config.get("db_migrate")
    if not db_migrate or str(db_migrate) != "1":
        return True, "No database migration requested."

    with open(log_file, "a") as lf:
        lf.write("\n=========================================\n")
        lf.write("Starting Database Migration...\n")
        lf.flush()

    db_source_mode = config.get("db_source_mode", "env")

    if db_source_mode == "env":
        db_env_path = config.get("db_env_path", "")
        if not db_env_path:
            with open(log_file, "a") as lf:
                lf.write("Error: Remote .env file path is not specified.\n")
            return False, "Remote .env file path is not specified."
        
        with open(log_file, "a") as lf:
            lf.write(f"Reading remote .env file at: {db_env_path}\n")
            lf.flush()
        
        status, out, err = run_remote_ssh_command(config, f"cat {shlex.quote(db_env_path)}")
        if not status:
            with open(log_file, "a") as lf:
                lf.write(f"Error reading remote .env file: {err}\n")
            return False, f"Failed to read remote .env: {err}"
        
        db = db_from_env(out)
        if not db["name"] or not db["user"]:
            with open(log_file, "a") as lf:
                lf.write(f"Error parsing .env file. Environment variables: {list(parse_env(out))}\n")
            return False, "Failed to parse database name or user from remote .env file."

        with open(log_file, "a") as lf:
            lf.write(f"Parsed credentials for database: {db['name']}\n")
            lf.flush()
    elif db_source_mode == "wp_config":
        db_wp_config_path = config.get("db_wp_config_path", "")
        if not db_wp_config_path:
            with open(log_file, "a") as lf:
                lf.write("Error: Remote wp-config.php path is not specified.\n")
            return False, "Remote wp-config.php path is not specified."

        with open(log_file, "a") as lf:
            lf.write(f"Reading remote wp-config.php file at: {db_wp_config_path}\n")
            lf.flush()

        status, out, err = run_remote_ssh_command(config, f"cat {shlex.quote(db_wp_config_path)}")
        if not status:
            with open(log_file, "a") as lf:
                lf.write(f"Error reading remote wp-config.php file: {err}\n")
            return False, f"Failed to read remote wp-config.php: {err}"

        db = db_from_wp_config(out)
        if not db["name"] or not db["user"]:
            with open(log_file, "a") as lf:
                lf.write("Error parsing wp-config.php -- could not find DB_NAME/DB_USER constants. Is this a valid WordPress config file?\n")
            return False, "Could not find WordPress database constants (DB_NAME/DB_USER) in the remote wp-config.php."

        with open(log_file, "a") as lf:
            lf.write(f"Parsed WordPress database credentials for database: {db['name']}\n")
            lf.flush()
    else:
        db = {"host": config.get("db_host") or "127.0.0.1", "port": config.get("db_port") or "3306",
              "name": config.get("db_name", ""), "user": config.get("db_user", ""),
              "password": config.get("db_password", "")}

    def log(text):
        with open(log_file, "a") as lf:
            lf.write(text + "\n")

    log(f"Source Database Host: {db['host']}:{db['port']}")
    log(f"Source Database Name: {db['name']}")
    log(f"Source Database User: {db['user']}")
    try:
        user, password = copy_database(config, db, log, hosts=("localhost", "127.0.0.1", "%"))
    except RuntimeError as e:
        log(f"Error: {e}")
        return False, str(e)
    if user != db["user"]:
        # Applied after the files are copied, see run_copy()
        config["_db_changes"] = {"user": user, "password": password}
    log("Database Migration Completed Successfully!")
    log("=========================================\n")
    return True, "Database migrated successfully."

def apply_db_changes(config, local_dir, log):
    # Only when the copy of the database got another user than the original
    changes = config.get("_db_changes")
    if not changes:
        return
    mode = config.get("db_source_mode", "env")
    remote_file = {"env": config.get("db_env_path"), "wp_config": config.get("db_wp_config_path")}.get(mode) or ""
    remote_dir = (config.get("remote_dir") or "").rstrip("/") + "/"
    if local_dir and remote_file.startswith(remote_dir):
        local_file = os.path.join(local_dir, remote_file[len(remote_dir):])
        if os.path.isfile(local_file):
            change_db_settings(local_file, mode, changes)
            log(f"Changed the database user in {local_file} to {changes['user']}.")
            return
    log(f"Warning: change the database user of the website to {changes['user']}. "
        "Its password is in aaPanel under Databases.")

def finish_files(config, local_dir, log_out, log_file):
    # What copied files need before the website can run here: broken symlinks,
    # Laravel's maintenance commands and ownership.
    site_name = get_site_name_by_path(local_dir)
    php_version = get_site_php_version(site_name) if site_name else None

    # Before the Laravel commands: storage:link needs it
    symlink_enabled, symlink_warning = enable_php_symlink(php_version) if php_version else (False, "")
    if symlink_enabled:
        log_out.write(f"Turned on the PHP function symlink() for PHP {php_version}.\n")
    if symlink_warning:
        log_out.write(f"Warning: {symlink_warning}\n")
    log_out.flush()

    auto_delete_symlinks_cfg = config.get("auto_delete_symlinks")
    auto_delete_symlinks = bool(auto_delete_symlinks_cfg) and str(auto_delete_symlinks_cfg) in ("1", "True", "true")

    def run_laravel_commands():
        info = {"detected": False}
        artisan_dir = config.get("artisan_dir") or find_artisan_dir(local_dir)
        if artisan_dir:
            log_out.write(f"Detected Laravel application (artisan found at {artisan_dir}).\n")
            info = {"detected": True, "artisan_dir": artisan_dir, "php_version": php_version, "commands": []}
            if not php_version:
                log_out.write("Warning: could not determine the website's configured PHP version; skipping artisan commands.\n")
                info["error"] = "Could not determine the website's configured PHP version."
            else:
                php_bin = get_php_binary(php_version)
                if not php_bin:
                    log_out.write(f"Warning: PHP {php_version} binary not found; skipping artisan commands.\n")
                    info["error"] = f"PHP {php_version} binary not found."
                else:
                    log_out.write(f"Running Laravel maintenance commands using PHP {php_version} ({php_bin})...\n")
                    log_out.flush()
                    info["commands"] = run_artisan_commands(artisan_dir, php_bin, log_file)
            log_out.flush()
        return info

    symlinks_deleted = []
    symlink_delete_errors = []

    log_out.write("Scanning for broken symlinks in the migrated folder...\n")
    log_out.flush()
    broken_symlinks = find_broken_symlinks(local_dir)
    log_out.write(f"Found {len(broken_symlinks)} broken symlink(s).\n")

    if auto_delete_symlinks:
        # Delete broken symlinks (and only then run artisan) so
        # Laravel's own maintenance commands -- storage:link in
        # particular -- run against an already-cleaned tree
        # instead of racing a symlink checklist the user hasn't
        # reviewed yet.
        if broken_symlinks:
            log_out.write(f"Auto-deleting {len(broken_symlinks)} broken symlink(s)...\n")
            log_out.flush()
            symlinks_deleted, symlink_delete_errors = delete_symlinks_in_dir(local_dir, broken_symlinks)
            log_out.write(f"Deleted {len(symlinks_deleted)} broken symlink(s).\n")
            for err in symlink_delete_errors:
                log_out.write(f"Warning: {err}\n")
            broken_symlinks = [p for p in broken_symlinks if p not in symlinks_deleted]
        log_out.flush()
        laravel_info = run_laravel_commands()
    else:
        laravel_info = run_laravel_commands()

    log_out.write("Setting ownership of migrated files to www:www...\n")
    log_out.flush()
    chown_ok, chown_err = chown_migrated_folder(local_dir)
    if chown_ok:
        log_out.write("Ownership set to www:www successfully.\n")
    else:
        log_out.write(f"Warning: failed to set ownership to www:www: {chown_err}\n")

    php_symlink_issues = get_php_symlink_issues(local_dir, php_version)
    if php_symlink_issues:
        versions = ", ".join(i["version"] for i in php_symlink_issues)
        log_out.write(f"PHP symlink() function is disabled for PHP version(s): {versions}\n")
    log_out.flush()

    return {
        "chown_ok": chown_ok,
        "chown_error": chown_err,
        "broken_symlinks": broken_symlinks,
        "php_symlink_issues": php_symlink_issues,
        "php_symlink_enabled": php_version if symlink_enabled else "",
        "php_symlink_warning": symlink_warning,
        "auto_delete_symlinks": auto_delete_symlinks,
        "symlinks_deleted": symlinks_deleted,
        "symlink_delete_errors": symlink_delete_errors,
        "laravel": laravel_info
    }

def run_copy(config):
    node_id = config.get("node_id")
    if node_id:
        creds = load_node_credentials(node_id)
        if not creds:
            print_result(False, f"Node ID {node_id} not found.")
        config.update(creds)

    host = config.get("host")
    username = config.get("username", "root")
    auth_type = config.get("auth_type", "password")
    remote_dir = config.get("remote_dir", "")
    local_dir = config.get("local_dir", "")
    exclude_folders = config.get("exclude_folders", "")
    sync_mode = config.get("sync_mode", False)
    overwrite = config.get("overwrite", True)
    task_id = config.get("task_id", str(int(time.time())))
    
    tmp_base = "C:/Windows/Temp" if sys.platform.startswith('win') else "/tmp"
    if not os.path.exists(tmp_base):
        tmp_base = "."
        
    status_file = os.path.join(tmp_base, f"copy_status_{task_id}.json")
    log_file = os.path.join(tmp_base, f"copy_log_{task_id}.log")

    def update_status(progress=0, speed="", eta="", status="running", error="", extra=None):
        data = {
            "progress": progress,
            "speed": speed,
            "eta": eta,
            "status": status,
            "error": error,
            "updated_at": int(time.time())
        }
        if extra:
            data.update(extra)
        with open(status_file, "w") as sf:
            json.dump(data, sf)

    db_only = config.get("db_only")
    is_db_only = db_only and (str(db_only) == "1" or db_only is True)

    if not is_db_only:
        if not os.path.exists(local_dir):
            try:
                os.makedirs(local_dir, 0o755)
            except Exception as e:
                update_status(0, "", "", "error", f"Failed to create local directory: {str(e)}")
                with open(log_file, "a") as lf:
                    lf.write(f"Error: Failed to create local directory: {str(e)}\n")
                print_result(False, f"Failed to create local directory: {str(e)}")

    # Core database migration hook execution
    db_success, db_msg = migrate_database(config, log_file, update_status)
    if not db_success:
        update_status(0, "", "", "error", f"Database Migration Failed: {db_msg}")
        print_result(False, f"Database Migration Failed: {db_msg}")

    # If database only migration, finish the task cleanly here
    if is_db_only:
        update_status(100, "", "", "success")
        print_result(True, "Database Migration Completed Successfully!")

    rsync_cmd = ["rsync", "-avz", "--progress"]
    
    if sync_mode:
        rsync_cmd.append("--delete")
    
    if not overwrite:
        rsync_cmd.append("--ignore-existing")

    if exclude_folders:
        parts = [p.strip() for p in exclude_folders.split(",") if p.strip()]
        for p in parts:
            rsync_cmd.append(f"--exclude={p}")

    # Always exclude .user.ini to avoid unlinking errors due to chattr +i permissions on Linux
    rsync_cmd.append("--exclude=.user.ini")

    if auth_type == "password" and not has_sshpass():
        with open(log_file, "a") as lf:
            lf.write("sshpass not found, attempting auto-installation...\n")
            if not has_sshpass(install=True):
                lf.write("Auto-installation of sshpass failed. Retrying transfer without sshpass...\n")

    ssh_cmd, rsync_env, key_path = ssh_program(config)
    rsync_cmd.extend(["-e", " ".join(ssh_cmd), f"{username}@{host}:{remote_dir}/", local_dir])

    try:
        with open(log_file, "a") as log_out:
            log_out.write(f"Copy task started at {time.strftime('%Y-%m-%d %H:%M:%S')}\n")
            log_out.write(f"Command: {' '.join(rsync_cmd)}\n\n")
            log_out.flush()

            p = subprocess.Popen(rsync_cmd, env=rsync_env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, close_fds=True, bufsize=1, universal_newlines=True)

            current_progress = 0
            current_speed = ""
            current_eta = ""

            for line in p.stdout:
                log_out.write(line)
                log_out.flush()

                progress_match = re.search(r'(\d+)%\s+([\d\.]+[a-zA-Z]+/s)\s+(\d+:\d+:\d+)', line)
                if progress_match:
                    pct = int(progress_match.group(1))
                    speed = progress_match.group(2)
                    eta = progress_match.group(3)
                    
                    if pct > current_progress:
                        current_progress = pct
                    current_speed = speed
                    current_eta = eta
                    update_status(current_progress, current_speed, current_eta, "running")

            p.wait()

            if key_path and os.path.exists(key_path):
                os.remove(key_path)

            if p.returncode == 0:
                log_out.write(f"\nCopy task completed successfully at {time.strftime('%Y-%m-%d %H:%M:%S')}\n")

                apply_db_changes(config, local_dir, lambda text: log_out.write(text + "\n"))
                update_status(100, "", "", "success", "", extra=finish_files(config, local_dir, log_out, log_file))
                print_result(True, "Copy Completed Successfully!")
            else:
                log_out.write(f"\nCopy task failed with exit code {p.returncode}\n")
                update_status(current_progress, "", "", "error", f"Transfer failed with exit status {p.returncode}.")
                print_result(False, f"Copy process failed. Exit code: {p.returncode}")
                
    except Exception as e:
        if key_path and os.path.exists(key_path):
            os.remove(key_path)
        update_status(0, "", "", "error", str(e))
        with open(log_file, "a") as lf:
            lf.write(f"\nCritical Exception: {str(e)}\n")
        print_result(False, f"Error: {str(e)}")

def delete_symlinks_in_dir(local_dir, paths):
    base = os.path.normpath(local_dir)
    deleted = []
    errors = []
    for rel in paths:
        candidate = os.path.normpath(os.path.join(base, rel))
        if candidate != base and not candidate.startswith(base + os.sep):
            errors.append(f"{rel}: rejected (outside migrated folder)")
            continue
        if not os.path.islink(candidate):
            errors.append(f"{rel}: not a symlink, skipped")
            continue
        if os.path.exists(candidate):
            errors.append(f"{rel}: symlink target exists (not broken), skipped")
            continue
        try:
            os.unlink(candidate)
            deleted.append(rel)
        except Exception as e:
            errors.append(f"{rel}: {str(e)}")
    return deleted, errors

def delete_broken_symlinks(config):
    local_dir = config.get("local_dir", "")
    paths = config.get("paths", [])
    if isinstance(paths, str):
        try:
            paths = json.loads(paths)
        except Exception:
            paths = [p.strip() for p in paths.split(",") if p.strip()]

    if not local_dir or not os.path.isdir(local_dir):
        print_result(False, "Invalid or missing local directory.")
        return
    if not paths:
        print_result(False, "No symlink paths were specified.")
        return

    deleted, errors = delete_symlinks_in_dir(local_dir, paths)
    print_result(True, f"Deleted {len(deleted)} broken symlink(s).", {"deleted": deleted, "errors": errors})

def fix_php_symlink(config):
    version = config.get("version") or config.get("php_version")
    if not version:
        site_name = config.get("site_name")
        if site_name:
            version = get_site_php_version(site_name)
    if not version:
        print_result(False, "Could not determine which PHP version to fix.")
        return
    version = str(version)
    if not re.match(r'^\d{1,3}$', version):
        print_result(False, f"Invalid PHP version: {version}")
        return

    if not php_ini_files(version):
        print_result(False, f"php.ini was not found for PHP {version}.")
        return
    changed, warning = enable_php_symlink(version)
    if warning and not changed or symlink_is_off(version):
        print_result(False, warning or f"symlink() is still turned off for PHP {version}.")
        return
    print_result(True, f"symlink() is turned on for PHP {version}. {warning}".strip(), {"restarted": not warning})

if __name__ == "__main__":
    try:
        input_data = sys.stdin.read()
        config = json.loads(input_data)
    except Exception as e:
        print_result(False, f"Invalid JSON config input: {str(e)}")

    action = config.get("action", "test")
    if action == "hosts":
        get_hosts()
    elif action == "sites":
        get_sites()
    elif action == "test":
        test_ssh(config)
    elif action == "list":
        list_remote_dir(config)
    elif action == "find_env_files":
        find_env_files(config)
    elif action == "copy":
        run_copy(config)
    elif action in ("scan_websites", "copy_websites", "clean_up"):
        import migrate_websites
        getattr(migrate_websites, action)(config)
    elif action == "delete_symlinks":
        delete_broken_symlinks(config)
    elif action == "fix_php_symlink":
        fix_php_symlink(config)
    else:
        print_result(False, f"Unknown action: {action}")
