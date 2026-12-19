<?php
declare(strict_types=1);
// Syncs config/worker-grants.json (Git, owner-declared) into hub.worker_grant_sets/worker_grants.
// Usage: php sync-worker-grants.php <grants.json> [migration.php]. Idempotent; one transaction.
// Replaces the rows of every listed worker; workers absent from the file are left untouched.
// Emergency revocation: edit the file and push, or run this by hand on coordinator-host.
if (PHP_SAPI !== 'cli') { http_response_code(404); exit; }
$file = $argv[1] ?? null;
if (!$file || !is_file($file)) { fwrite(STDERR, "Usage: sync-worker-grants.php <grants.json> [migration.php]\n"); exit(2); }
$config = require ($argv[2] ?? dirname(__DIR__) . '/private/migration.php');
$data = json_decode(file_get_contents($file), true, 8, JSON_THROW_ON_ERROR);
$workers = $data['workers'] ?? null;
if (!is_array($workers)) { fwrite(STDERR, "grants file needs a `workers` object\n"); exit(2); }
foreach ($workers as $key => $spec) {
    if (!preg_match('/^[a-z0-9][a-z0-9-]{0,62}$/D', (string)$key) || !is_array($spec['grants'] ?? null) || !array_is_list($spec['grants'])) {
        fwrite(STDERR, "invalid entry for worker " . json_encode($key) . "\n"); exit(2);
    }
    foreach ($spec['grants'] as $label) {
        if (!is_string($label) || !preg_match('/^[a-z0-9][a-z0-9:._-]{0,79}$/D', $label)) {
            fwrite(STDERR, "invalid grant " . json_encode($label) . " for $key\n"); exit(2);
        }
    }
}
$pdo = new PDO($config['dsn'], $config['user'], $config['password'], [PDO::ATTR_ERRMODE => PDO::ERRMODE_EXCEPTION]);
$pdo->beginTransaction();
foreach ($workers as $key => $spec) {
    $pdo->prepare('INSERT INTO hub.worker_grant_sets (worker_key) VALUES (?)
        ON CONFLICT (worker_key) DO UPDATE SET synced_at=clock_timestamp()')
        ->execute([$key]);
    $labels = array_values(array_unique($spec['grants']));
    $pdo->prepare('DELETE FROM hub.worker_grants WHERE worker_key=? AND NOT (label = ANY(string_to_array(?, \',\')))')
        ->execute([$key, implode(',', $labels)]);
    $insert = $pdo->prepare('INSERT INTO hub.worker_grants (worker_key, label) VALUES (?, ?) ON CONFLICT DO NOTHING');
    foreach ($labels as $label) $insert->execute([$key, $label]);
    echo "$key: " . count($labels) . " grants\n";
}
$pdo->commit();
