<?php
declare(strict_types=1);

header('Content-Type: application/json; charset=utf-8');
header('Cache-Control: no-store');
header('X-Content-Type-Options: nosniff');

function respond(int $status, mixed $body): never
{
    http_response_code($status);
    echo json_encode($body, JSON_THROW_ON_ERROR | JSON_UNESCAPED_SLASHES);
    exit;
}

function number(string $value, bool $zero = false): string
{
    if (!preg_match('/^(0|[1-9][0-9]{0,18})$/D', $value)
        || (!$zero && $value === '0')
        || (strlen($value) === 19 && strcmp($value, '9223372036854775807') > 0)) {
        respond(400, ['error' => 'invalid_parameter']);
    }
    return $value;
}

try {
    $path = parse_url($_SERVER['REQUEST_URI'] ?? '/', PHP_URL_PATH);
    $method = $_SERVER['REQUEST_METHOD'] ?? '';
    if (!in_array($method, ['GET','POST','PATCH'], true)) {
        header('Allow: GET, POST, PATCH');
        respond(405, ['error' => 'method_not_allowed']);
    }
    if ($path === '/health') {
        if ($method !== 'GET') { header('Allow: GET'); respond(405, ['error'=>'method_not_allowed']); }
        respond(200, ['status' => 'ok']);
    }
    if (!is_string($path) || !str_starts_with($path, '/v1/')) {
        respond(404, ['error' => 'not_found']);
    }
    if (str_starts_with($path, '/v1/worker/')) {
        // Worker routes use separate worker credentials.
        require dirname(__DIR__) . '/src/worker.php';
        worker_entry($method, $path);
    }
    require dirname(__DIR__) . '/src/auth.php';
    $pdo = new PDO($config['dsn'], $config['user'], $config['password'], [
        PDO::ATTR_ERRMODE => PDO::ERRMODE_EXCEPTION,
        PDO::ATTR_EMULATE_PREPARES => false,
        PDO::ATTR_STRINGIFY_FETCHES => true,
    ]);
    $pdo->exec("SET default_transaction_read_only = off; SET statement_timeout = '5s'");
    require dirname(__DIR__) . '/src/write.php';
    if (str_starts_with($path, '/v1/assignments') || str_starts_with($path, '/v1/artifacts/') || $path === '/v1/workers') {
        require dirname(__DIR__) . '/src/worker.php';
        assignment_routes($pdo, $method, $path);
    }
    if ($method !== 'GET') respond(405, ['error'=>'method_not_allowed']);
    if ($path === '/v1/tasks') {
        $after = number(is_string($_GET['after_id'] ?? '0') ? ($_GET['after_id'] ?? '0') : '', true);
        $limit = number(is_string($_GET['limit'] ?? '50') ? ($_GET['limit'] ?? '50') : '');
        if ((int)$limit > 100) {
            respond(400, ['error' => 'invalid_parameter']);
        }
        $stmt = $pdo->prepare('SELECT id, capture_key, title, status, authority, priority,
            horizon, next_action, waiting_reason, updated_at FROM hub.tasks
            WHERE id > :after ORDER BY id LIMIT :limit');
        $stmt->bindValue(':after', $after);
        $stmt->bindValue(':limit', (int)$limit, PDO::PARAM_INT);
        $stmt->execute();
        $rows = $stmt->fetchAll(PDO::FETCH_ASSOC);
        respond(200, ['tasks' => $rows, 'next_after_id' => $rows ? end($rows)['id'] : null]);
    }
    if (preg_match('~^/v1/tasks/([0-9]+)$~D', $path, $match)) {
        $id = number($match[1]);
        $stmt = $pdo->prepare('SELECT id, capture_key, project_id, title, description, authority,
            status, priority, horizon, next_action, waiting_reason, due_on, closed_at,
            merged_into_task_id, created_at, updated_at FROM hub.tasks WHERE id = ?');
        $stmt->execute([$id]);
        $task = $stmt->fetch(PDO::FETCH_ASSOC);
        if (!$task) respond(404, ['error' => 'not_found']);
        $stmt = $pdo->prepare('SELECT a.id, a.task_id, p.key AS provider, a.status,
            a.started_at, a.finished_at, a.exit_code, a.result_summary, a.error_summary
            FROM hub.task_attempts a JOIN hub.agent_providers p ON p.id=a.provider_id
            WHERE a.task_id=? ORDER BY a.id DESC LIMIT 100');
        $stmt->execute([$id]);
        respond(200, ['task' => $task, 'attempts' => $stmt->fetchAll(PDO::FETCH_ASSOC)]);
    }
    if (preg_match('~^/v1/tasks/([0-9]+)/reports$~D', $path, $match)) {
        $id = number($match[1]);
        $stmt = $pdo->prepare('SELECT report_id, task_id, attempt_id, payload_sha256,
            stored_at FROM hub.reports WHERE task_id=? ORDER BY attempt_id DESC LIMIT 100');
        $stmt->execute([$id]);
        respond(200, ['reports' => $stmt->fetchAll(PDO::FETCH_ASSOC)]);
    }
    if (preg_match('~^/v1/reports/(HUB-T([0-9]+)-A([0-9]+))$~D', $path, $match)) {
        number($match[2]);
        number($match[3]);
        $stmt = $pdo->prepare('SELECT report_id, payload_sha256, report FROM hub.reports WHERE report_id=?');
        $stmt->execute([$match[1]]);
        $row = $stmt->fetch(PDO::FETCH_ASSOC);
        if (!$row) respond(404, ['error' => 'not_found']);
        $row['report'] = json_decode($row['report'], true, 64, JSON_THROW_ON_ERROR);
        respond(200, $row);
    }
    respond(404, ['error' => 'not_found']);
} catch (Throwable $error) {
    // Never echo exception details, connection strings, headers or report bodies.
    error_log('Personal AI Hub request failed: ' . get_class($error));
    respond(503, ['error' => 'service_unavailable']);
}
