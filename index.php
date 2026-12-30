<?php
// aaPanel Linux Panel Plugin for PHP
// @author Ant Web Studio
// @homepage https://antwebstudio.com

// Ensure PLU_PATH is defined for local test environments (e.g. Laragon on Windows)
if (!defined('PLU_PATH')) {
    define('PLU_PATH', __DIR__);
}

class bt_main {
    
    // The posted values. The page can send passwords and keys as base64, so that aaPanel's filters do not change them.
    private function read_params() {
        $params = _post();
        foreach (['_b64' => ['password', 'key'], '_db_b64' => ['db_password']] as $flag => $names) {
            if (empty($params[$flag])) continue;
            foreach ($names as $name) {
                if (isset($params[$name])) $params[$name] = base64_decode($params[$name]);
            }
            unset($params[$flag]);
        }
        return $params;
    }

    // Internal helper to invoke the Python SSH script
    private function run_helper($action, $args = []) {
        $args['action'] = $action;
        $json_input = json_encode($args);
        
        $python_bin = "/www/server/panel/pyenv/bin/python";
        if (!file_exists($python_bin)) {
            $python_bin = "python"; // Fallback to system python
        }
        $script = PLU_PATH . "/ssh_helper.py";
        
        if (!file_exists($script)) {
            return [
                "status" => false,
                "message" => "SSH Helper script not found at " . $script,
                "msg" => "SSH Helper script not found at " . $script
            ];
        }
        
        $descriptors = [
            0 => ["pipe", "r"], // stdin
            1 => ["pipe", "w"], // stdout
            2 => ["pipe", "w"]  // stderr
        ];
        
        $process = proc_open("$python_bin " . escapeshellarg($script), $descriptors, $pipes);
        if (is_resource($process)) {
            fwrite($pipes[0], $json_input);
            fclose($pipes[0]);
            
            $stdout = stream_get_contents($pipes[1]);
            fclose($pipes[1]);
            
            $stderr = stream_get_contents($pipes[2]);
            fclose($pipes[2]);
            
            proc_close($process);
            
            $decoded = json_decode($stdout, true);
            if ($decoded === null) {
                $err_msg = "Failed to parse helper output: " . $stdout . ($stderr ? " Stderr: " . $stderr : "");
                return [
                    "status" => false,
                    "message" => $err_msg,
                    "msg" => $err_msg
                ];
            }
            return $decoded;
        }
        return [
            "status" => false,
            "message" => "Failed to execute helper process.",
            "msg" => "Failed to execute helper process."
        ];
    }

    // Retrieve saved SSH nodes from aaPanel databases (or mock nodes in dev environment)
    public function get_ssh_nodes() {
        return $this->run_helper("hosts");
    }

    // Retrieve saved Websites from aaPanel databases (or mock sites in dev environment)
    public function get_websites() {
        return $this->run_helper("sites");
    }

    // Test SSH connection (supports both saved Node IDs or custom detail parameters)
    public function test_connection() {
        $params = $this->read_params();
        return $this->run_helper("test", $params);
    }

    // List remote folders on the SSH target
    public function list_remote_dir() {
        $params = $this->read_params();
        if (empty($params['path'])) {
            $params['path'] = "/";
        }
        return $this->run_helper("list", $params);
    }

    // Search a remote path for .env files so the UI can auto-detect (or let
    // the user pick, if more than one is found) database credentials instead
    // of requiring a manually typed .env path
    public function find_env_files() {
        $params = $this->read_params();
        if (empty($params['path'])) {
            return [
                "status" => false,
                "message" => "Remote path is required.",
                "msg" => "Remote path is required."
            ];
        }
        return $this->run_helper("find_env_files", $params);
    }

    // Launch background file transfer using rsync in python helper
    public function start_copy() {
        $params = $this->read_params();
        
        // Basic validations
        $db_only = !empty($params['db_only']) ? true : false;
        if (!$db_only && (empty($params['remote_dir']) || empty($params['local_dir']))) {
            return [
                "status" => false,
                "message" => "Remote directory and local directory are both required.",
                "msg" => "Remote directory and local directory are both required."
            ];
        }

        if (empty($params['node_id']) && empty($params['host'])) {
            return [
                "status" => false,
                "message" => "You must select a saved node or enter custom server details.",
                "msg" => "You must select a saved node or enter custom server details."
            ];
        }

        $db_label = "[DB: " . (!empty($params['db_name']) ? $params['db_name'] : 'Env parsed') . "]";
        return $this->launch_task(
            "copy",
            $params,
            !empty($params['remote_dir']) ? $params['remote_dir'] : $db_label,
            !empty($params['local_dir']) ? $params['local_dir'] : $db_label
        );
    }

    // Find the websites of another server (aaPanel, cPanel, Nginx or Apache)
    public function scan_websites() {
        return $this->run_helper("scan_websites", $this->read_params());
    }

    // Migrate the chosen websites and their databases, one after the other
    public function start_websites() {
        $params = $this->read_params();
        $sites = array_filter(explode(",", isset($params['sites']) ? $params['sites'] : ""));
        $databases = isset($params['other_databases']) ? json_decode($params['other_databases'], true) : [];
        $message = "";
        if (!$sites && !$databases) {
            $message = "Choose at least one website or database.";
        } elseif ($sites && empty($params['files']) && empty($params['databases'])) {
            $message = "Choose files, databases or both.";
        } elseif (empty($params['node_id']) && empty($params['host'])) {
            $message = "Choose a server first.";
        } elseif ($this->running_websites()) {
            // Two of these at the same time would get in each other's way in aaPanel
            $message = "Another website migration is still running. Wait until it is finished.";
        }
        if ($message) {
            return ["status" => false, "message" => $message, "msg" => $message];
        }
        $label = count($sites) === 1 ? reset($sites) : count($sites) . " websites";
        if ($databases) {
            $label = ($sites ? $label . " and " : "") . count($databases) . (count($databases) === 1 ? " database" : " databases");
        }
        return $this->launch_task("copy_websites", $params, $label, "/www/wwwroot", ["kind" => "websites"]);
    }

    // The website migration that is still running, so that the page can show it again
    public function get_running_websites() {
        return ["status" => true, "data" => ["task_id" => $this->running_websites()]];
    }

    private function running_websites() {
        $history_file = PLU_PATH . DIRECTORY_SEPARATOR . "history.json";
        $history = file_exists($history_file) ? json_decode(file_get_contents($history_file), true) : [];
        foreach ($history ?: [] as $item) {
            if (isset($item['kind']) && $item['kind'] === "websites" && $item['status'] === "running"
                    && $this->is_running($item['pid'])) {
                return $item['task_id'];
            }
        }
        return "";
    }

    private function is_running($pid) {
        // By its command line, because after a restart another program can have the same number
        return strpos((string) shell_exec("ps -o args= -p " . intval($pid) . " 2>/dev/null"), "ssh_helper.py") !== false;
    }

    // Run the helper in the background and add the task to the history
    private function launch_task($action, $params, $remote_path, $local_path, $extra = []) {
        $task_id = time() . "_" . rand(1000, 9999);
        $params['task_id'] = $task_id;
        $params['action'] = $action;
        
        // Save copy arguments to a temporary config file (cross-platform temp folder)
        $config_dir = sys_get_temp_dir();
        $config_file = $config_dir . DIRECTORY_SEPARATOR . "copy_config_" . $task_id . ".json";
        // It holds passwords, so only root may read it
        $umask = umask(0077);
        file_put_contents($config_file, json_encode($params));
        umask($umask);
        
        // Call helper in background
        $python_bin = "/www/server/panel/pyenv/bin/python";
        if (!file_exists($python_bin)) {
            $python_bin = "python";
        }
        $script = PLU_PATH . "/ssh_helper.py";
        
        // Windows/Linux cross-platform background execution
        if (strncasecmp(PHP_OS, 'WIN', 3) === 0) {
            // On Windows, run using start command (non-blocking)
            $cmd = 'start /B "" ' . escapeshellarg($python_bin) . ' ' . escapeshellarg($script) . ' < ' . escapeshellarg($config_file);
            pclose(popen($cmd, "r"));
            $pid = "1234"; // mock windows pid
        } else {
            // On Linux, run using nohup in the background, in its own process group so that cancel_task can stop all of it
            $cmd = "setsid nohup $python_bin " . escapeshellarg($script) . " < " . escapeshellarg($config_file) . " > /dev/null 2>&1 & echo \$!";
            $pid = trim(shell_exec($cmd));
        }
        
        // Log task in history database
        $history_file = PLU_PATH . DIRECTORY_SEPARATOR . "history.json";
        $history = [];
        if (file_exists($history_file)) {
            $history = json_decode(file_get_contents($history_file), true) ?: [];
        }
        
        $host_label = !empty($params['node_id']) ? "Saved Node #" . $params['node_id'] : $params['host'];
        
        $history[] = [
            "task_id" => $task_id,
            "pid" => $pid,
            "host" => $host_label,
            "remote_dir" => $remote_path,
            "local_dir" => $local_path,
            "status" => "running",
            "started_at" => time(),
            "completed_at" => null,
            "error" => ""
        ] + $extra;
        
        file_put_contents($history_file, json_encode($history));
        
        return [
            "status" => true,
            "message" => "Copy process initiated in the background.",
            "msg" => "Copy process initiated in the background.",
            "data" => [
                "task_id" => $task_id,
                "pid" => $pid
            ]
        ];
    }

    // Query active task copy progress & live terminal logs
    public function get_task_status() {
        $task_id = _post('task_id');
        if (!$task_id) {
            return [
                "status" => false,
                "message" => "Task ID is required.",
                "msg" => "Task ID is required."
            ];
        }
        
        $status_file = sys_get_temp_dir() . DIRECTORY_SEPARATOR . "copy_status_" . $task_id . ".json";
        $log_file = sys_get_temp_dir() . DIRECTORY_SEPARATOR . "copy_log_" . $task_id . ".log";
        
        $progress = 0;
        $speed = "";
        $eta = "";
        $task_status = "running";
        $error = "";
        $chown_ok = null;
        $chown_error = "";
        $broken_symlinks = [];
        $php_symlink_issues = [];
        $php_symlink_enabled = "";
        $php_symlink_warning = "";
        $laravel = null;
        $auto_delete_symlinks = false;
        $symlinks_deleted = [];
        $symlink_delete_errors = [];
        $sites = [];

        if (file_exists($status_file)) {
            $data = json_decode(file_get_contents($status_file), true);
            if ($data) {
                $progress = isset($data['progress']) ? $data['progress'] : 0;
                $speed = isset($data['speed']) ? $data['speed'] : "";
                $eta = isset($data['eta']) ? $data['eta'] : "";
                $task_status = isset($data['status']) ? $data['status'] : "running";
                $error = isset($data['error']) ? $data['error'] : "";
                $chown_ok = isset($data['chown_ok']) ? $data['chown_ok'] : null;
                $chown_error = isset($data['chown_error']) ? $data['chown_error'] : "";
                $broken_symlinks = isset($data['broken_symlinks']) ? $data['broken_symlinks'] : [];
                $php_symlink_issues = isset($data['php_symlink_issues']) ? $data['php_symlink_issues'] : [];
                $php_symlink_enabled = isset($data['php_symlink_enabled']) ? $data['php_symlink_enabled'] : "";
                $php_symlink_warning = isset($data['php_symlink_warning']) ? $data['php_symlink_warning'] : "";
                $laravel = isset($data['laravel']) ? $data['laravel'] : null;
                $auto_delete_symlinks = isset($data['auto_delete_symlinks']) ? $data['auto_delete_symlinks'] : false;
                $symlinks_deleted = isset($data['symlinks_deleted']) ? $data['symlinks_deleted'] : [];
                $symlink_delete_errors = isset($data['symlink_delete_errors']) ? $data['symlink_delete_errors'] : [];
                $sites = isset($data['sites']) ? $data['sites'] : [];
            }
        }
        
        $logs = "";
        if (file_exists($log_file)) {
            $lines = array_slice(file($log_file), -40); // fetch last 40 lines
            $logs = implode("", $lines);
        }
        
        // The process can be gone without a result, for example after a restart of the server
        if ($sites && $task_status === "running" && $this->running_websites() !== $task_id) {
            clearstatcache();
            $data = json_decode(file_get_contents($status_file), true);
            if ($data && $data['status'] === "running") {
                $task_status = $data['status'] = "error";
                $error = $data['error'] = "The migration stopped before it was finished.";
                file_put_contents($status_file, json_encode($data));
            }
        }

        // Handle post-completion metadata updates in history
        if ($task_status === "success" || $task_status === "error") {
            $history_file = PLU_PATH . DIRECTORY_SEPARATOR . "history.json";
            if (file_exists($history_file)) {
                $history = json_decode(file_get_contents($history_file), true) ?: [];
                $updated = false;
                foreach ($history as &$item) {
                    if ($item['task_id'] === $task_id && $item['status'] === "running") {
                        $item['status'] = $task_status;
                        $item['completed_at'] = time();
                        $item['error'] = $error;
                        $updated = true;
                    }
                }
                if ($updated) {
                    file_put_contents($history_file, json_encode($history));
                }
            }
            
            // Clean up config file
            $config_file = sys_get_temp_dir() . DIRECTORY_SEPARATOR . "copy_config_" . $task_id . ".json";
            if (file_exists($config_file)) {
                unlink($config_file);
            }
        }
        
        return [
            "status" => true,
            "progress" => $progress,
            "speed" => $speed,
            "eta" => $eta,
            "task_status" => $task_status,
            "error" => $error,
            "logs" => $logs,
            "chown_ok" => $chown_ok,
            "chown_error" => $chown_error,
            "broken_symlinks" => $broken_symlinks,
            "php_symlink_issues" => $php_symlink_issues,
            "php_symlink_enabled" => $php_symlink_enabled,
            "php_symlink_warning" => $php_symlink_warning,
            "laravel" => $laravel,
            "auto_delete_symlinks" => $auto_delete_symlinks,
            "symlinks_deleted" => $symlinks_deleted,
            "symlink_delete_errors" => $symlink_delete_errors,
            "sites" => $sites
        ];
    }

    // Delete broken symlinks left over inside a migrated folder
    public function delete_symlinks() {
        $params = $this->read_params();
        if (empty($params['local_dir'])) {
            return [
                "status" => false,
                "message" => "Local directory is required.",
                "msg" => "Local directory is required."
            ];
        }
        if (empty($params['paths'])) {
            return [
                "status" => false,
                "message" => "No symlink paths were specified.",
                "msg" => "No symlink paths were specified."
            ];
        }
        return $this->run_helper("delete_symlinks", $params);
    }

    // Remove 'symlink' from a PHP version's disable_functions and reload PHP-FPM
    public function fix_php_symlink() {
        $params = $this->read_params();
        return $this->run_helper("fix_php_symlink", $params);
    }

    // Cancel running copy background task
    public function cancel_task() {
        $task_id = _post('task_id');
        if (!$task_id) {
            return [
                "status" => false,
                "message" => "Task ID is required.",
                "msg" => "Task ID is required."
            ];
        }
        
        $history_file = PLU_PATH . DIRECTORY_SEPARATOR . "history.json";
        $pid = null;
        if (file_exists($history_file)) {
            $history = json_decode(file_get_contents($history_file), true) ?: [];
            foreach ($history as &$item) {
                if ($item['task_id'] === $task_id && $item['status'] === "running") {
                    $pid = $item['pid'];
                    $item['status'] = "cancelled";
                    $item['completed_at'] = time();
                }
            }
            file_put_contents($history_file, json_encode($history));
        }
        
        if ($pid && strncasecmp(PHP_OS, 'WIN', 3) !== 0) {
            $pid = intval($pid);
            // The whole group. Tasks that an older version started have no group of their own.
            shell_exec("kill -9 -- -$pid 2>/dev/null || { pkill -9 -P $pid; kill -9 $pid; } 2>/dev/null");
            $this->run_helper("clean_up", ["task_id" => $task_id]);
        }
        @unlink(sys_get_temp_dir() . DIRECTORY_SEPARATOR . "copy_config_" . $task_id . ".json");
        
        $status_file = sys_get_temp_dir() . DIRECTORY_SEPARATOR . "copy_status_" . $task_id . ".json";
        $data = file_exists($status_file) ? json_decode(file_get_contents($status_file), true) : [];
        $sites = isset($data['sites']) ? $data['sites'] : [];
        foreach ($sites as &$site) {
            if ($site['state'] === "running" || $site['state'] === "waiting") {
                if ($site['state'] === "running") $site['notes'][] = "Only a part was copied.";
                $site['state'] = "cancelled";
                $site['step'] = "";
            }
        }
        unset($site);
        file_put_contents($status_file, json_encode([
            "sites" => $sites,
            "progress" => 0,
            "speed" => "",
            "eta" => "",
            "status" => "error",
            "error" => "Copy cancelled by user.",
            "updated_at" => time()
        ]));
        
        return [
            "status" => true,
            "message" => "Background transfer process terminated.",
            "msg" => "Background transfer process terminated."
        ];
    }

    // Get historical records of folders transfer
    public function get_history() {
        $history_file = PLU_PATH . DIRECTORY_SEPARATOR . "history.json";
        if (file_exists($history_file)) {
            $history = json_decode(file_get_contents($history_file), true) ?: [];
            return array_reverse($history);
        }
        return [];
    }

    // Clear all transfer history
    public function clear_history() {
        $history_file = PLU_PATH . DIRECTORY_SEPARATOR . "history.json";
        if (file_exists($history_file)) {
            unlink($history_file);
        }
        return [
            "status" => true,
            "message" => "Transfer history database cleared.",
            "msg" => "Transfer history database cleared."
        ];
    }

    // Keeps default demo function for backwards compatibility checks
    public function phpinfo() {
        return phpinfo();
    }
}
?>