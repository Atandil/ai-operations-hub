<?php
declare(strict_types=1);
// Idempotent coordinator bootstrap: runtime role, migrations, grants, config and tokens.
// Environment: HUB_DB_HOST, HUB_DB_PORT, HUB_DB_NAME, HUB_DB_ADMIN_USER, HUB_DB_ADMIN_PASSWORD,
//              HUB_WORKER_GRANTS (optional grants file), HUB_SECRETS_DIR, HUB_WORKERS (comma-separated worker ids, default "worker-1").
// Re-running keeps existing passwords and tokens. Token values are written to files, never printed.
if (PHP_SAPI !== 'cli') { http_response_code(404); exit; }
umask(0077);
$env = static fn(string $k, string $d = ''): string => (getenv($k) !== false && getenv($k) !== '') ? (string)getenv($k) : $d;
$host = $env('HUB_DB_HOST', 'db'); $port = $env('HUB_DB_PORT', '5432'); $name = $env('HUB_DB_NAME', 'hub');
$dir = rtrim($env('HUB_SECRETS_DIR', '/secrets'), '/');
$workers = array_values(array_filter(array_map('trim', explode(',', $env('HUB_WORKERS', 'worker-1')))));
foreach ($workers as $w) if (!preg_match('/^[a-z0-9][a-z0-9._-]{0,31}$/', $w)) { fwrite(STDERR, "Invalid worker id\n"); exit(1); }
if (!is_dir($dir) && !mkdir($dir, 0700, true)) { fwrite(STDERR, "Cannot create secrets directory\n"); exit(1); }
chmod($dir, 0700);
$dsn = "pgsql:host=$host;port=$port;dbname=$name";
$admin = ['dsn' => $dsn, 'user' => $env('HUB_DB_ADMIN_USER', 'hub_admin'), 'password' => $env('HUB_DB_ADMIN_PASSWORD')];
$pdo = new PDO($admin['dsn'], $admin['user'], $admin['password'], [PDO::ATTR_ERRMODE => PDO::ERRMODE_EXCEPTION]);
$token = static fn(): string => rtrim(strtr(base64_encode(random_bytes(48)), '+/', '-_'), '=');
$secret = static function (string $file, callable $make) use ($dir): array {
    $path = "$dir/$file";
    if (is_file($path)) return [trim((string)file_get_contents($path)), false];
    $value = $make();
    file_put_contents($path, $value . "\n", LOCK_EX); chmod($path, 0600);
    return [$value, true];
};

// 1. Runtime role (no superuser, no DDL); password generated once.
[$runtimePassword, $created] = $secret('db-runtime-password', static fn() => bin2hex(random_bytes(24)));
$exists = (bool)$pdo->query("SELECT 1 FROM pg_roles WHERE rolname='hub_runtime'")->fetchColumn();
$quoted = $pdo->quote($runtimePassword);
$pdo->exec(($exists ? 'ALTER' : 'CREATE') . " ROLE hub_runtime LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD $quoted");
$pdo->exec('GRANT CONNECT ON DATABASE "' . str_replace('"', '""', $name) . '" TO hub_runtime');
echo $exists ? "Runtime role: kept.\n" : "Runtime role: created.\n";

// 2. Migrations (checksum ledger, one transaction) as the administrator.
$tmp = "$dir/.migration-" . bin2hex(random_bytes(4)) . '.php';
file_put_contents($tmp, '<?php return ' . var_export($admin, true) . ';');
passthru(escapeshellarg(PHP_BINARY) . ' ' . escapeshellarg(dirname(__DIR__) . '/api/bin/migrate.php') . ' ' . escapeshellarg($tmp), $code);
if ($code !== 0) { unlink($tmp); exit(1); }

// 3. Database grants, then the owner's worker grants (config/worker-grants.json, see the .example file) when present.
$pdo->exec((string)file_get_contents(dirname(__DIR__) . '/database/grants.sql'));
echo "Grants applied.\n";
$workerGrants = $env('HUB_WORKER_GRANTS', dirname(__DIR__) . '/config/worker-grants.json');
if (is_file($workerGrants)) {
    passthru(escapeshellarg(PHP_BINARY) . ' ' . escapeshellarg(dirname(__DIR__) . '/api/bin/sync-worker-grants.php') . ' '
        . escapeshellarg($workerGrants) . ' ' . escapeshellarg($tmp), $code);
    if ($code !== 0) { unlink($tmp); exit(1); }
}
unlink($tmp);

// 4. API configuration and tokens (only hashes in config.json).
$configPath = "$dir/config.json";
$config = is_file($configPath) ? json_decode((string)file_get_contents($configPath), true, 16, JSON_THROW_ON_ERROR) : [];
$config['dsn'] = $dsn; $config['user'] = 'hub_runtime'; $config['password'] = $runtimePassword;
$config += ['worker_lease_seconds' => 120, 'provider_evidence_max_age_seconds' => 900, 'token_sha256' => [], 'worker_tokens' => []];
[$hq, $new] = $secret('hq-token', $token);
if ($new || !$config['token_sha256']) $config['token_sha256'] = [hash('sha256', $hq)];
echo $new ? "Coordinator API token written to $dir/hq-token (not printed).\n" : "Coordinator API token: kept.\n";
foreach ($workers as $w) {
    [$value, $new] = $secret("worker-token-$w", $token);
    if ($new || !isset($config['worker_tokens'][$w])) $config['worker_tokens'][$w] = hash('sha256', $value);
    echo $new ? "Worker token for $w written to $dir/worker-token-$w (not printed).\n" : "Worker token for $w: kept.\n";
}
file_put_contents("$configPath.new", json_encode($config, JSON_PRETTY_PRINT | JSON_UNESCAPED_SLASHES | JSON_THROW_ON_ERROR) . "\n", LOCK_EX);
chmod("$configPath.new", 0600);
rename("$configPath.new", $configPath);
echo "Configuration written to $configPath.\n";
