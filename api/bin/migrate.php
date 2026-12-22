<?php
declare(strict_types=1);
if (PHP_SAPI !== 'cli') { http_response_code(404); exit; }
// Credentials are supplied by an operator-owned file outside the public root.
// `--check`: read-only ledger verification (every file has a ledger row with the same checksum); exit 1 otherwise.
$check = in_array('--check', $argv, true);
$args = array_values(array_diff(array_slice($argv, 1), ['--check']));
$config = require ($args[0] ?? dirname(__DIR__) . '/private/migration.php');
$pdo = new PDO($config['dsn'], $config['user'], $config['password'], [
    PDO::ATTR_ERRMODE => PDO::ERRMODE_EXCEPTION,
    PDO::ATTR_EMULATE_PREPARES => false,
]);
try {
    $pdo->beginTransaction();
    $pdo->exec('SELECT pg_advisory_xact_lock(77101)');
    if (!$check) $pdo->exec('CREATE TABLE IF NOT EXISTS public.hub_schema_migrations (
        version text PRIMARY KEY, checksum text NOT NULL,
        applied_at timestamptz NOT NULL DEFAULT clock_timestamp())');
    $paths = glob(dirname(__DIR__, 2) . '/database/migrations/*.sql');
    sort($paths);
    foreach ($paths as $path) {
        $content = file_get_contents($path);
        $checksum = hash('sha256', $content);
        $name = basename($path);
        $query = $pdo->prepare('SELECT checksum FROM public.hub_schema_migrations WHERE version=?');
        $query->execute([$name]);
        $previous = $query->fetchColumn();
        if ($check) {
            if ($previous === false || !hash_equals($previous, $checksum)) throw new RuntimeException("Ledger mismatch: $name");
            continue;
        }
        if ($previous !== false) {
            if (!hash_equals($previous, $checksum)) throw new RuntimeException('Migration checksum mismatch');
            echo "Unchanged: $name\n";
            continue;
        }
        $pdo->exec($content);
        $pdo->prepare('INSERT INTO public.hub_schema_migrations (version,checksum) VALUES (?,?)')
            ->execute([$name, $checksum]);
        echo "Applied: $name\n";
    }
    $pdo->commit();
    if ($check) echo 'Ledger consistent: ' . count($paths) . " migrations\n";
} catch (Throwable $error) {
    if ($pdo->inTransaction()) $pdo->rollBack();
    fwrite(STDERR, 'Migration ' . ($check ? 'check' : 'failed; transaction rolled back') . ': ' . $error->getMessage() . "\n");
    exit(1);
}
