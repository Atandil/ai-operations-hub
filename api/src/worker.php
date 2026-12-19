<?php
declare(strict_types=1);
// worker protocol. Requires database/migrations/006.
// Workers authenticate with their own token (config worker_tokens: key => sha256);
// HQ routes use the existing auth.php token. Neither credential reaches the other's routes.

const WORKER_PROVIDER_STATES = ['available', 'low_quota', 'rate_limited', 'auth_required', 'unknown'];
const WORKER_EVIDENCE = ['observed', 'estimated', 'unknown'];
const WORKER_OUTCOMES = ['completed', 'failed', 'cancelled', 'not_started', 'quota_exhausted'];

function hub_config(): array
{
    $file = getenv('HUB_CONFIG') ?: dirname(__DIR__) . '/private/config.json';
    return json_decode(file_get_contents($file), true, 16, JSON_THROW_ON_ERROR);
}

function hub_pdo(array $config): PDO
{
    $pdo = new PDO($config['dsn'], $config['user'], $config['password'], [
        PDO::ATTR_ERRMODE => PDO::ERRMODE_EXCEPTION,
        PDO::ATTR_EMULATE_PREPARES => false,
        PDO::ATTR_STRINGIFY_FETCHES => true,
    ]);
    $pdo->exec("SET default_transaction_read_only = off; SET statement_timeout = '15s'");
    return $pdo;
}

/** Strict JSON object body with an allowlist of top-level fields. */
function wbody(array $allowed, int $max = 16384): array
{
    if (strtolower(trim(explode(';', $_SERVER['CONTENT_TYPE'] ?? '')[0])) !== 'application/json') {
        respond(415, ['error' => 'json_required']);
    }
    $raw = file_get_contents('php://input', false, null, 0, $max + 1);
    if ($raw === false || strlen($raw) > $max) respond(413, ['error' => 'request_too_large']);
    try { $value = json_decode($raw, true, 32, JSON_THROW_ON_ERROR); }
    catch (JsonException) { respond(400, ['error' => 'invalid_json']); }
    if (!is_array($value) || ($value !== [] && array_is_list($value)) || array_diff(array_keys($value), $allowed)) {
        respond(400, ['error' => 'invalid_fields']);
    }
    return $value;
}

function wstr(array $a, string $key, int $max, bool $required = true): ?string
{
    $v = $a[$key] ?? null;
    if ($v === null && !$required) return null;
    if (!is_string($v) || trim($v) === '' || strlen($v) > $max) respond(400, ['error' => 'invalid_' . $key]);
    return $v;
}

function wlabels(array $a, string $key, int $maxItems): array
{
    $v = $a[$key] ?? [];
    if (!is_array($v) || !array_is_list($v)) respond(400, ['error' => 'invalid_' . $key, 'reason' => 'not_a_list']);
    if (count($v) > $maxItems) respond(400, ['error' => 'invalid_' . $key, 'reason' => 'too_many', 'count' => count($v), 'max' => $maxItems]);
    foreach ($v as $i => $label) {
        if (!is_string($label) || !preg_match('/^[a-z0-9][a-z0-9:._-]{0,79}$/D', $label)) {
            respond(400, ['error' => 'invalid_' . $key, 'reason' => 'bad_label', 'index' => $i,
                'label' => is_string($label) ? substr($label, 0, 80) : gettype($label)]);
        }
    }
    return array_values(array_unique($v));
}

// Capability model (docs/CAPABILITY_LABELS.md): facts are what the host observes and are accepted as reported;
// every other label is a grant, effective only when the owner's grants (hub.worker_grants, synced from Git) list it.
const WORKER_FACT_PREFIXES = ['os:', 'cli:', 'runtime:', 'executor:', 'job:'];

// Grant-class labels whose evidence is on the worker host itself (token file, push key, configured hook, web access):
// a worker must still report them for the grant to be effective; the other grants are owner-declared.
function wlabel_is_observed(string $label): bool
{
    return in_array($label, ['api:github', 'api:openrouter'], true)
        || str_starts_with($label, 'deploy:') || str_starts_with($label, 'git:') || str_starts_with($label, 'web:');
}

function wlabel_is_fact(string $label): bool
{
    if ($label === 'git-worktree') return true;
    foreach (WORKER_FACT_PREFIXES as $prefix) if (str_starts_with($label, $prefix)) return true;
    return false;
}

/** Optional best-effort health object: invalid input is dropped and reported, never an error. */
function whealth(mixed $h): array
{
    if ($h === null) return [null, null];
    if (!is_array($h) || ($h !== [] && array_is_list($h)) || count($h) > 40) return [null, 'not_an_object_or_too_large'];
    foreach ($h as $k => $v) {
        if (!is_string($k) || !preg_match('/^[a-z0-9_]{1,40}$/D', $k)
            || !(is_string($v) || is_int($v) || is_float($v) || is_bool($v) || $v === null)
            || (is_string($v) && strlen($v) > 120)) return [null, 'bad_entry:' . substr((string)$k, 0, 40)];
    }
    return [$h, null];
}

/**
 * The single place that turns what a worker reported into what it may claim. Called at registration, claim,
 * reroute and listing, so a grant edit takes effect without waiting for the worker's next registration.
 * $w: worker_key, reported, denied (JSON text). Returns [effective, ungranted].
 * A worker without a grant set is not seeded: it reports facts only and holds no grants.
 */
function worker_effective(PDO $pdo, array $w): array
{
    $reported = array_values(array_filter(json_decode($w['reported'], true) ?: [], fn($c) => !str_starts_with($c, 'worker:')));
    $denied = json_decode($w['denied'], true) ?: [];
    $q = $pdo->prepare('SELECT label FROM hub.worker_grants WHERE worker_key=? ORDER BY label');
    $q->execute([$w['worker_key']]);
    $granted = $q->fetchAll(PDO::FETCH_COLUMN);
    $facts = array_filter($reported, 'wlabel_is_fact');
    $claimed = array_diff($reported, $facts);
    // Grants the host cannot observe are effective unless a probe denied them; observed ones also have to be reported.
    $base = array_filter(array_diff($granted, $denied), fn($g) => !wlabel_is_observed($g) || in_array($g, $claimed, true));
    $effective = [...$facts, ...$base, 'worker:' . $w['worker_key']];
    return [array_values(array_unique($effective)), array_values(array_diff($claimed, $granted))];
}

/** A full sudo facility includes narrower operations on the same host and target. */
function wcapability_satisfied(string $required, array $offered): bool
{
    if (in_array($required, $offered, true)) return true;
    $parts = explode(':', $required);
    return count($parts) === 4 && $parts[0] === 'sudo'
        && in_array(implode(':', array_slice($parts, 0, 3)), $offered, true);
}

function wtime(?string $value, string $key): ?string
{
    if ($value === null) return null;
    try { $t = new DateTimeImmutable($value); } catch (Exception) { respond(400, ['error' => 'invalid_' . $key]); }
    if (!preg_match('/(Z|[+-][0-9]{2}:[0-9]{2})$/D', $value)) respond(400, ['error' => 'invalid_' . $key]);
    return $t->format('Y-m-d\TH:i:s.uP');
}

function utc(string $time): string
{
    return (new DateTimeImmutable($time))->setTimezone(new DateTimeZone('UTC'))->format('Y-m-d\TH:i:s.u');
}

function pgbool(mixed $v): bool
{
    return in_array($v, [true, 1, '1', 't', 'true'], true);
}

function iso(string $pgTime): string
{
    return (new DateTimeImmutable($pgTime))->format('Y-m-d\TH:i:s.uP');
}

/** Expired leases become unknown. Never requeued automatically. */
function sweep_leases(PDO $pdo): void
{
    $pdo->exec("WITH expired AS (
        UPDATE hub.assignments SET state='unknown', lease_expires_at=NULL, updated_at=clock_timestamp(),
            state_reason='Lease expired without completion; outcome unknown until reconciled.'
        WHERE state='leased' AND lease_expires_at < clock_timestamp() RETURNING task_id, attempt_id)
        UPDATE hub.task_attempts a SET status='unknown', finished_at=clock_timestamp(),
            error_summary='Lease expired without completion; outcome unknown until reconciled.'
        FROM expired e WHERE a.task_id=e.task_id AND a.id=e.attempt_id AND a.status='running'");
}

function provider_ids(PDO $pdo): array
{
    return array_column($pdo->query('SELECT key, id FROM hub.agent_providers')->fetchAll(PDO::FETCH_ASSOC), 'id', 'key');
}

function store_provider_status(PDO $pdo, string $workerId, array $items): void
{
    $ids = provider_ids($pdo);
    $q = $pdo->prepare('INSERT INTO hub.worker_provider_status
        (worker_id, provider_id, state, evidence, source, observed_at, reset_at) VALUES (?,?,?,?,?,?,?)
        ON CONFLICT (worker_id, provider_id) DO UPDATE SET state=EXCLUDED.state, evidence=EXCLUDED.evidence,
        source=EXCLUDED.source, observed_at=EXCLUDED.observed_at, reset_at=EXCLUDED.reset_at,
        received_at=clock_timestamp()
        WHERE hub.worker_provider_status.observed_at <= EXCLUDED.observed_at
           OR hub.worker_provider_status.observed_at > clock_timestamp() + interval \'5 minutes\'');
    foreach ($items as $item) {
        if (!is_array($item) || array_diff(array_keys($item), ['provider','state','evidence','source','observed_at','reset_at'])) {
            respond(400, ['error' => 'invalid_providers']);
        }
        $provider = wstr($item, 'provider', 80);
        if (!isset($ids[$provider])) respond(400, ['error' => 'unknown_provider']);
        $state = wstr($item, 'state', 40);
        $evidence = wstr($item, 'evidence', 40);
        if (!in_array($state, WORKER_PROVIDER_STATES, true) || !in_array($evidence, WORKER_EVIDENCE, true)) {
            respond(400, ['error' => 'invalid_provider_state']);
        }
        $observed = wtime(wstr($item, 'observed_at', 64), 'observed_at');
        // A worker clock ahead of Coordinator must not pin this state (newer reports would be ignored and it would look fresh).
        if ((new DateTimeImmutable($observed))->getTimestamp() > time() + 300) $observed = (new DateTimeImmutable())->format('Y-m-d\TH:i:s.uP');
        $q->execute([$workerId, $ids[$provider], $state, $evidence, wstr($item, 'source', 200),
            $observed, wtime(wstr($item, 'reset_at', 64, false), 'reset_at')]);
    }
}

function worker_entry(string $method, string $path): never
{
    $config = hub_config();
    if (($_SERVER['HTTPS'] ?? '') !== 'on') respond(400, ['error' => 'https_required']);
    $key = null;
    if (preg_match('/^Bearer ([A-Za-z0-9_-]{43,128})$/D', $_SERVER['HTTP_AUTHORIZATION'] ?? '', $m)) {
        $digest = hash('sha256', $m[1]);
        foreach (($config['worker_tokens'] ?? []) as $candidate => $hash) {
            if (hash_equals($hash, $digest)) $key = $candidate;
        }
    }
    if ($key === null) {
        header('WWW-Authenticate: Bearer realm="ai-ops-hub-worker"');
        respond(401, ['error' => 'unauthorized']);
    }
    $pdo = hub_pdo($config);
    if ($method === 'GET' && preg_match('~^/v1/worker/(artifacts/[0-9]+|assignments(/[0-9]+)?)$~D', $path, $m)) {
        // Trusted workers may read history (artifacts, assignments, attempts) with their own token.
        assignment_routes($pdo, 'GET', '/v1/' . $m[1]);
        respond(404, ['error' => 'not_found']);
    }
    if ($method !== 'POST') { header('Allow: POST'); respond(405, ['error' => 'method_not_allowed']); }
    $lease = max(10, (int)($config['worker_lease_seconds'] ?? 120));
    $maxAge = max(60, (int)($config['provider_evidence_max_age_seconds'] ?? 900));

    if ($path === '/v1/worker/register') {
        $a = wbody(['facts', 'denied', 'health', 'providers'], 65536);
        $reported = array_values(array_filter(wlabels($a, 'facts', 300), fn($c) => !str_starts_with($c, 'worker:')));
        $denied = wlabels($a, 'denied', 300);
        [$health, $healthRejected] = whealth($a['health'] ?? null);
        $pdo->beginTransaction();
        $q = $pdo->prepare("INSERT INTO hub.workers (worker_key, reported, denied, health)
            VALUES (?, ?::jsonb, ?::jsonb, ?::jsonb)
            ON CONFLICT (worker_key) DO UPDATE SET reported=EXCLUDED.reported, denied=EXCLUDED.denied,
                health=EXCLUDED.health, last_seen_at=clock_timestamp()
            RETURNING id");
        $q->execute([$key, json_encode($reported), json_encode($denied), $health === null ? null : json_encode($health)]);
        $workerId = (string)$q->fetchColumn();
        // `worker:<key>` is the host identity behind `HQ-Worker`; it comes from the token, never from the worker's claim.
        [$caps, $ungranted] = worker_effective($pdo, ['worker_key' => $key, 'reported' => json_encode($reported), 'denied' => json_encode($denied)]);
        if (isset($a['providers'])) {
            if (!is_array($a['providers']) || !array_is_list($a['providers'])) respond(400, ['error' => 'invalid_providers']);
            store_provider_status($pdo, $workerId, $a['providers']);
        }
        $pdo->commit();
        respond(200, ['worker' => $key, 'worker_id' => $workerId, 'capabilities' => $caps,
            'ungranted' => $ungranted, 'health_rejected' => $healthRejected]);
    }

    $q = $pdo->prepare('UPDATE hub.workers SET last_seen_at=clock_timestamp() WHERE worker_key=?
        RETURNING id, worker_key, reported, denied');
    $q->execute([$key]);
    $worker = $q->fetch(PDO::FETCH_ASSOC);
    if (!$worker) respond(409, ['error' => 'worker_not_registered']);
    $workerId = $worker['id'];
    $caps = worker_effective($pdo, $worker)[0];

    if ($path === '/v1/worker/providers') {
        $a = wbody(['providers']);
        if (!is_array($a['providers'] ?? null) || !array_is_list($a['providers'])) respond(400, ['error' => 'invalid_providers']);
        store_provider_status($pdo, $workerId, $a['providers']);
        respond(200, ['stored' => count($a['providers'])]);
    }

    if ($path === '/v1/worker/claim') {
        $a = wbody(['request_id']);
        $requestId = wstr($a, 'request_id', 100);
        $pdo->beginTransaction();
        sweep_leases($pdo);
        // Lost-response replay: the same request returns the same live lease.
        $q = $pdo->prepare("SELECT a.*, p.key AS provider FROM hub.assignments a
            JOIN hub.task_attempts t ON t.task_id=a.task_id AND t.id=a.attempt_id
            JOIN hub.agent_providers p ON p.id=t.provider_id
            WHERE a.worker_id=? AND a.claim_request_id=? AND a.state='leased'");
        $q->execute([$workerId, $requestId]);
        if ($row = $q->fetch(PDO::FETCH_ASSOC)) {
            if (in_array('executor:local-only', json_decode($row['requirements'], true), true)) {
                $pdo->rollBack(); respond(409, ['error' => 'local_execution_retired']);
            }
            $pdo->commit();
            respond(200, claim_response($row, $row['provider'], true));
        }
        $q = $pdo->prepare("SELECT p.key, s.state FROM hub.worker_provider_status s
            JOIN hub.agent_providers p ON p.id=s.provider_id
            WHERE s.worker_id=? AND s.observed_at > clock_timestamp() - make_interval(secs => ?)");
        $q->execute([$workerId, $maxAge]);
        $usable = [];
        foreach ($q->fetchAll(PDO::FETCH_ASSOC) as $s) {
            if (in_array($s['state'], ['available', 'low_quota'], true)) $usable[$s['key']] = $s['state'];
        }
        // A worker that reported a conclusive pre-start denial for an assignment is never offered it again.
        $q = $pdo->prepare("SELECT * FROM hub.assignments
            WHERE NOT cancel_requested
              AND NOT EXISTS (SELECT 1 FROM hub.assignment_attempts x JOIN hub.progress_events e
                  ON e.attempt_id=x.attempt_id AND e.kind='reroute' WHERE x.assignment_id=assignments.id AND x.worker_id=?)
              AND (not_before IS NULL OR not_before <= clock_timestamp())
              AND (state='queued' OR (state='deferred' AND (recheck_after IS NULL OR recheck_after <= clock_timestamp())))
            ORDER BY id LIMIT 50 FOR UPDATE SKIP LOCKED");
        $q->execute([$workerId]);
        $rows = $q->fetchAll(PDO::FETCH_ASSOC);
        $reasons = [];
        $ids = provider_ids($pdo);
        foreach ($rows as $row) {
            $required = json_decode($row['requirements'], true);
            if (in_array('executor:local-only', $required, true)) {
                $reasons[] = ['assignment_id' => $row['id'], 'reason' => 'local_execution_retired']; continue;
            }
            $missing = array_filter($required,
                fn($required) => !wcapability_satisfied($required, $caps));
            if ($missing) { $reasons[] = ['assignment_id' => $row['id'], 'reason' => 'missing_capabilities']; continue; }
            $choice = null;
            foreach (['available', 'low_quota'] as $wanted) {
                foreach (json_decode($row['providers'], true) as $provider) {
                    if (($usable[$provider] ?? null) === $wanted) { $choice = $provider; break 2; }
                }
            }
            if ($choice === null) { $reasons[] = ['assignment_id' => $row['id'], 'reason' => 'no_available_provider']; continue; }
            try {
                $pdo->exec('SAVEPOINT claim_attempt');
                $q = $pdo->prepare('INSERT INTO hub.task_attempts (task_id, provider_id, workspace, access, prompt_digest)
                    VALUES (?,?,?,?,?) RETURNING id');
                $q->execute([$row['task_id'], $ids[$choice], 'worker:' . $key, $row['access'], $row['brief_sha256']]);
            } catch (PDOException $e) {
                $pdo->exec('ROLLBACK TO SAVEPOINT claim_attempt');
                if ($e->getCode() === '23505') { $pdo->rollBack(); respond(409, ['error' => 'worker_busy']); }
                throw $e;
            }
            $attempt = $q->fetchColumn();
            $token = bin2hex(random_bytes(24));
            $q = $pdo->prepare("UPDATE hub.assignments SET state='leased', worker_id=?, attempt_id=?, claim_request_id=?,
                fencing_token=?, lease_expires_at=clock_timestamp() + make_interval(secs => ?), state_reason=NULL,
                recheck_after=NULL, updated_at=clock_timestamp() WHERE id=? RETURNING *");
            $q->execute([$workerId, $attempt, $requestId, $token, $lease, $row['id']]);
            $leased = $q->fetch(PDO::FETCH_ASSOC);
            $pdo->prepare('INSERT INTO hub.assignment_attempts (attempt_id, assignment_id, task_id, worker_id) VALUES (?,?,?,?)')
                ->execute([$attempt, $row['id'], $row['task_id'], $workerId]);
            $pdo->commit();
            respond(200, claim_response($leased, $choice, false));
        }
        $pdo->commit();
        respond(200, ['assignment' => null, 'skipped' => $reasons]);
    }

    if (!preg_match('~^/v1/worker/attempts/([0-9]+)/(heartbeat|artifacts|complete)$~D', $path, $m)) {
        respond(404, ['error' => 'not_found']);
    }
    $attemptId = number($m[1]);
    $action = $m[2];
    $limit = $action === 'artifacts' ? 6 * 1024 * 1024 : 65536;
    $a = wbody($action === 'heartbeat' ? ['fencing_token', 'event_key', 'message']
        : ($action === 'artifacts' ? ['fencing_token', 'name', 'media_type', 'sha256', 'content_base64']
        : ['fencing_token', 'submission_key', 'outcome', 'exit_code', 'summary', 'error', 'artifacts', 'provider_state', 'access_denied']), $limit);
    $token = wstr($a, 'fencing_token', 48);

    if ($action === 'complete') worker_complete($pdo, $key, $workerId, $attemptId, $token, $a);

    $pdo->beginTransaction();
    sweep_leases($pdo);
    $q = $pdo->prepare('SELECT * FROM hub.assignments WHERE attempt_id=? AND worker_id=? FOR UPDATE');
    $q->execute([$attemptId, $workerId]);
    $row = $q->fetch(PDO::FETCH_ASSOC);
    if (!$row || $row['fencing_token'] === null || !hash_equals($row['fencing_token'], $token)) {
        $pdo->rollBack();
        respond(409, ['error' => 'stale_fencing_token']);
    }

    if ($action === 'heartbeat') {
        if (isset($a['event_key']) || isset($a['message'])) {
            $pdo->prepare('INSERT INTO hub.progress_events (event_key, task_id, attempt_id, kind, message, occurred_at)
                VALUES (?,?,?,?,?,clock_timestamp()) ON CONFLICT (event_key) DO NOTHING')
                ->execute([wstr($a, 'event_key', 200), $row['task_id'], $attemptId, 'heartbeat', wstr($a, 'message', 4000)]);
        }
        if ($row['state'] !== 'leased') {
            $pdo->commit();
            // Not fatal: the worker may still finish and report; nothing will be re-run.
            respond(409, ['error' => 'lease_lost', 'state' => $row['state'], 'cancel_requested' => pgbool($row['cancel_requested'])]);
        }
        $q = $pdo->prepare("UPDATE hub.assignments SET lease_expires_at=clock_timestamp() + make_interval(secs => ?),
            updated_at=clock_timestamp() WHERE id=? RETURNING lease_expires_at, cancel_requested");
        $q->execute([$lease, $row['id']]);
        $r = $q->fetch(PDO::FETCH_ASSOC);
        $pdo->commit();
        respond(200, ['state' => 'leased', 'lease_expires_at' => iso($r['lease_expires_at']),
            'cancel_requested' => pgbool($r['cancel_requested'])]);
    }

    // artifacts
    if (!in_array($row['state'], ['leased', 'unknown'], true)) { $pdo->rollBack(); respond(409, ['error' => 'attempt_finalised']); }
    $name = wstr($a, 'name', 100);
    $media = wstr($a, 'media_type', 100);
    $sha = wstr($a, 'sha256', 64);
    $content = base64_decode(wstr($a, 'content_base64', 6 * 1024 * 1024), true);
    if ($content === false || !hash_equals($sha, hash('sha256', $content))) { $pdo->rollBack(); respond(400, ['error' => 'digest_mismatch']); }
    if (!preg_match('/^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$/D', $name) || strlen($content) > 4194304) {
        $pdo->rollBack();
        respond(400, ['error' => 'invalid_artifact']);
    }
    $q = $pdo->prepare('SELECT id, sha256 FROM hub.artifacts WHERE attempt_id=? AND name=?');
    $q->execute([$attemptId, $name]);
    if ($old = $q->fetch(PDO::FETCH_ASSOC)) {
        $pdo->rollBack();
        if ($old['sha256'] !== $sha) respond(409, ['error' => 'artifact_conflict']);
        respond(200, ['artifact_id' => $old['id'], 'replayed' => true]);
    }
    $q = $pdo->prepare('INSERT INTO hub.artifacts (task_id, attempt_id, name, media_type, sha256, bytes, content)
        VALUES (?,?,?,?,?,?,?) RETURNING id');
    $q->bindValue(1, $row['task_id']);
    $q->bindValue(2, $attemptId);
    $q->bindValue(3, $name);
    $q->bindValue(4, $media);
    $q->bindValue(5, $sha);
    $q->bindValue(6, strlen($content), PDO::PARAM_INT);
    $q->bindValue(7, $content, PDO::PARAM_LOB);
    $q->execute();
    $id = $q->fetchColumn();
    $pdo->commit();
    respond(201, ['artifact_id' => $id, 'replayed' => false]);
}

function claim_response(array $row, string $provider, bool $replayed): array
{
    return ['assignment' => [
            'id' => $row['id'], 'task_id' => $row['task_id'], 'brief' => $row['brief'],
            'request_key' => $row['request_key'], 'previous_assignment_id' => $row['previous_assignment_id'],
            'brief_sha256' => $row['brief_sha256'], 'access' => $row['access'],
            'timeout_seconds' => (int)$row['timeout_seconds'],
            'requirements' => json_decode($row['requirements'], true)],
        'attempt_id' => $row['attempt_id'], 'provider' => $provider,
        'fencing_token' => $row['fencing_token'], 'lease_expires_at' => iso($row['lease_expires_at']),
        'replayed' => $replayed];
}

/** Why a pre-start denial cannot be rerouted, or null when exactly one atomic reroute is allowed. */
function prestart_reroute_blocker(PDO $pdo, array $row, string $attemptId, string $workerId, string $denied): ?string
{
    if (pgbool($row['cancel_requested'])) return 'cancellation was requested';
    $required = json_decode($row['requirements'], true);
    if (!in_array($denied, $required, true)) return 'the denied capability is not a requirement of this assignment';
    foreach ($required as $cap) {
        if (str_starts_with($cap, 'worker:') || $cap === 'executor:local-only') return 'the assignment is pinned to a host or local-only';
    }
    // Started or possibly effectful: any heartbeat note or artifact from this attempt means work may have begun.
    $q = $pdo->prepare("SELECT (SELECT count(*) FROM hub.progress_events WHERE attempt_id=?)
        + (SELECT count(*) FROM hub.artifacts WHERE attempt_id=?)");
    $q->execute([$attemptId, $attemptId]);
    if ((int)$q->fetchColumn() > 0) return 'the attempt already recorded progress';
    $q = $pdo->prepare("SELECT count(*) FROM hub.progress_events e JOIN hub.assignment_attempts x ON x.attempt_id=e.attempt_id
        WHERE x.assignment_id=? AND e.kind='reroute'");
    $q->execute([$row['id']]);
    if ((int)$q->fetchColumn() > 0) return 'the single reroute was already used';
    $maxAge = max(60, (int)(hub_config()['provider_evidence_max_age_seconds'] ?? 900));
    $q = $pdo->prepare("SELECT w.id, w.worker_key, w.reported, w.denied FROM hub.workers w WHERE w.id<>?");
    $q->execute([$workerId]);
    foreach ($q->fetchAll(PDO::FETCH_ASSOC) as $other) {
        $caps = worker_effective($pdo, $other)[0];
        if (array_filter($required, fn($r) => !wcapability_satisfied($r, $caps))) continue;
        $s = $pdo->prepare("SELECT p.key FROM hub.worker_provider_status s JOIN hub.agent_providers p ON p.id=s.provider_id
            WHERE s.worker_id=? AND s.state IN ('available','low_quota')
              AND s.observed_at > clock_timestamp() - make_interval(secs => ?)");
        $s->execute([$other['id'], $maxAge]);
        if (array_intersect($s->fetchAll(PDO::FETCH_COLUMN), json_decode($row['providers'], true))) return null;
    }
    return 'no eligible substitute worker';
}

function worker_complete(PDO $pdo, string $key, string $workerId, string $attemptId, string $token, array $a): never
{
    $submission = wstr($a, 'submission_key', 200);
    $outcome = wstr($a, 'outcome', 40);
    if (!in_array($outcome, WORKER_OUTCOMES, true)) respond(400, ['error' => 'invalid_outcome']);
    $summary = wstr($a, 'summary', 4000, false);
    $error = wstr($a, 'error', 1000, false);
    $exit = $a['exit_code'] ?? null;
    if ($exit !== null && !is_int($exit)) respond(400, ['error' => 'invalid_exit_code']);
    if ($outcome === 'completed' && $exit !== 0) respond(400, ['error' => 'completed_requires_exit_0']);
    $names = $a['artifacts'] ?? [];
    if (!is_array($names) || !array_is_list($names) || count($names) > 20) respond(400, ['error' => 'invalid_artifacts']);
    $denied = $a['access_denied'] ?? null;
    if ($denied !== null && (!is_string($denied) || $outcome !== 'not_started' || !preg_match('/^ssh:[a-z0-9][a-z0-9._-]*:[a-z0-9][a-z0-9._-]*$/D', $denied))) {
        respond(400, ['error' => 'invalid_access_denied']);
    }
    $canonical = $a;
    unset($canonical['fencing_token']);
    ksort($canonical);
    $bodySha = hash('sha256', json_encode($canonical, JSON_THROW_ON_ERROR | JSON_UNESCAPED_SLASHES | JSON_UNESCAPED_UNICODE));

    $pdo->beginTransaction();
    $pdo->prepare('SELECT pg_advisory_xact_lock(hashtextextended(?, 0))')->execute(['worker-submission:' . $submission]);
    $q = $pdo->prepare('SELECT * FROM hub.worker_submissions WHERE submission_key=?');
    $q->execute([$submission]);
    if ($old = $q->fetch(PDO::FETCH_ASSOC)) {
        $pdo->rollBack();
        if ($old['attempt_id'] !== $attemptId || $old['body_sha256'] !== $bodySha) respond(409, ['error' => 'submission_key_conflict']);
        respond(200, ['report_id' => $old['report_id'], 'assignment_state' => $old['assignment_state'], 'replayed' => true]);
    }
    sweep_leases($pdo);
    $q = $pdo->prepare('SELECT * FROM hub.assignments WHERE attempt_id=? AND worker_id=? FOR UPDATE');
    $q->execute([$attemptId, $workerId]);
    $row = $q->fetch(PDO::FETCH_ASSOC);
    if (!$row || $row['fencing_token'] === null || !hash_equals($row['fencing_token'], $token)) {
        $pdo->rollBack();
        respond(409, ['error' => 'stale_fencing_token']);
    }
    if (!in_array($row['state'], ['leased', 'unknown'], true)) { $pdo->rollBack(); respond(409, ['error' => 'attempt_finalised']); }
    if ($denied !== null && $row['state'] === 'unknown') {
        $pdo->commit();
        respond(409, ['error' => 'lease_lost', 'state' => 'unknown']);
    }


    $artifacts = [];
    $q = $pdo->prepare('SELECT id, name, sha256, bytes, media_type FROM hub.artifacts WHERE attempt_id=? AND name=?');
    foreach ($names as $name) {
        if (!is_string($name)) { $pdo->rollBack(); respond(400, ['error' => 'invalid_artifacts']); }
        $q->execute([$attemptId, $name]);
        $art = $q->fetch(PDO::FETCH_ASSOC);
        if (!$art) { $pdo->rollBack(); respond(409, ['error' => 'artifact_missing', 'name' => $name]); }
        $artifacts[] = ['reference' => 'local://hub/artifacts/' . $art['id'], 'sha256' => $art['sha256'],
            'description' => substr($art['name'] . ' (' . $art['media_type'] . ', ' . $art['bytes'] . ' bytes, complete)', 0, 300)];
    }

    $resetAt = null;
    if (isset($a['provider_state'])) {
        if (!is_array($a['provider_state'])) { $pdo->rollBack(); respond(400, ['error' => 'invalid_providers']); }
        store_provider_status($pdo, $workerId, [$a['provider_state']]);
        $resetAt = wtime($a['provider_state']['reset_at'] ?? null, 'reset_at');
    }
    $attemptStatus = $outcome === 'completed' ? 'completed' : 'failed';
    $rerouted = false;
    if ($denied !== null) {
        $why = prestart_reroute_blocker($pdo, $row, $attemptId, $workerId, $denied);
        if ($why === null) {
            $rerouted = true;
            $error = 'Pre-start access denied for ' . $denied . '; rerouted once to another eligible worker.';
        } else {
            // Existing failure path (Review): nothing ran, but the owner decides what happens next.
            $outcome = 'failed';
            $error = substr('Pre-start access denied for ' . $denied . '; not rerouted: ' . $why . '.', 0, 1000);
        }
    }
    [$next, $reason, $recheck] = match ($outcome) {
        'completed' => ['completed', null, null],
        'failed' => ['failed', $error, null],
        'cancelled' => ['cancelled', 'Cancelled at owner request; process stopped by worker.', null],
        'not_started' => $rerouted ? ['queued', $error, null] : ['deferred', 'Not started: ' . ($error ?? 'provider unavailable'), $resetAt],
        // a launched attempt spends the authorization; never re-arm it automatically.
        'quota_exhausted' => $row['access'] === 'read-only'
            ? ['failed', 'Quota exhausted after launch; another attempt needs a new Ready authorization.', null]
            : ['unknown', 'Quota interruption during a write-capable run; reconcile workspace before any new attempt.', null],
    };
    if ($outcome === 'cancelled') $error = $error ?? 'Cancelled at owner request.';
    // A stop outranks a finishing run: the report and artifacts below are kept (partial effects stay readable), but the
    // assignment ends `cancelled`, so nothing continues, recovers, integrates or completes it. Unknown effects stay unknown.
    $stopped = pgbool($row['cancel_requested']) && $next !== 'cancelled' && $next !== 'unknown';
    if ($stopped) {
        $next = 'cancelled';
        $reason = 'Stopped at owner request; the attempt ended ' . $outcome . ' after the stop and its report is kept.';
        $recheck = null;
    }
    $summary = $summary ?? ($error ?? $outcome);

    $q = $pdo->prepare("UPDATE hub.task_attempts SET status=?, finished_at=clock_timestamp(), exit_code=?,
        result_summary=?, error_summary=?, submission_key=? WHERE task_id=? AND id=? RETURNING started_at, finished_at");
    $q->execute([$attemptStatus, $exit, substr($summary, 0, 4000), $error === null ? null : substr($error, 0, 1000),
        $submission, $row['task_id'], $attemptId]);
    $times = $q->fetch(PDO::FETCH_ASSOC);
    $q = $pdo->prepare("SELECT p.key FROM hub.task_attempts t JOIN hub.agent_providers p ON p.id=t.provider_id WHERE t.id=?");
    $q->execute([$attemptId]);
    $provider = $q->fetchColumn();

    $report = ['schema_version' => 1, 'task_id' => (int)$row['task_id'], 'attempt_id' => (int)$attemptId,
        'status' => $attemptStatus,
        'worker' => ['provider' => $provider, 'reference' => 'local://worker/' . $key],
        'provenance' => ['source' => 'worker-protocol', 'source_reference' => 'local://assignment/' . $row['id'],
            'prompt_sha256' => $row['brief_sha256'], 'claim_origin' => 'worker-reported'],
        'started_at' => iso($times['started_at']), 'finished_at' => iso($times['finished_at']),
        'reported_at' => iso($times['finished_at']), 'summary' => substr($summary, 0, 4000),
        'artifacts' => $artifacts, 'errors' => $error === null ? [] : [substr($error, 0, 1000)],
        'verification' => ['state' => 'not_verified', 'checks' => []],
        'acceptance' => ['state' => 'not_reviewed', 'evidence' => []], 'data_classification' => 'private'];
    $sort = function (mixed $value) use (&$sort): mixed {
        if (!is_array($value)) return $value;
        if (!array_is_list($value)) ksort($value, SORT_STRING);
        return array_map($sort, $value);
    };
    $body = json_encode($sort($report), JSON_THROW_ON_ERROR | JSON_UNESCAPED_SLASHES | JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_LINE_TERMINATORS);
    $reportId = 'HUB-T' . $row['task_id'] . '-A' . $attemptId;
    $pdo->prepare('INSERT INTO hub.reports (report_id, task_id, attempt_id, payload_sha256, report) VALUES (?,?,?,?,?::jsonb)')
        ->execute([$reportId, $row['task_id'], $attemptId, hash('sha256', $body), $body]);
    if ($rerouted) {
        // Same task, same assignment, same immutable scope: the lease ends and the row is claimable by others only.
        $pdo->prepare('INSERT INTO hub.progress_events (event_key, task_id, attempt_id, kind, message, occurred_at)
            VALUES (?,?,?,?,?,clock_timestamp())')
            ->execute(['reroute:' . $row['id'], $row['task_id'], $attemptId, 'reroute',
                substr('Pre-start access denied for ' . $denied . ' on worker ' . $key . '; requeued once, worker excluded.', 0, 4000)]);
    }
    $pdo->prepare("UPDATE hub.assignments SET state=?, state_reason=?, recheck_after=?, fencing_token=NULL,
        lease_expires_at=NULL, worker_id=" . ($rerouted ? 'NULL, claim_request_id=NULL' : 'worker_id') . ",
        cancel_requested=" . ($stopped ? 'true' : 'false') . ", updated_at=clock_timestamp() WHERE id=?")
        ->execute([$next, $reason, $recheck, $row['id']]);
    $pdo->prepare('INSERT INTO hub.worker_submissions (submission_key, attempt_id, body_sha256, report_id, assignment_state)
        VALUES (?,?,?,?,?)')->execute([$submission, $attemptId, $bodySha, $reportId, $next]);
    $pdo->commit();
    respond(201, ['report_id' => $reportId, 'assignment_state' => $next, 'replayed' => false]);
}

/** HQ-token routes: create/read/cancel/reconcile assignments, read artifacts and workers. */
function assignment_routes(PDO $pdo, string $method, string $path): void
{
    if ($method === 'POST' && $path === '/v1/assignments') {
        $a = wbody(['request_key', 'task_id', 'brief', 'providers', 'requirements', 'access', 'timeout_seconds',
            'not_before', 'previous_assignment_id', 'reconcile_previous'], 65536);
        $requestKey = wstr($a, 'request_key', 200);
        $taskId = $a['task_id'] ?? null;
        if (!is_int($taskId) || $taskId < 1) respond(400, ['error' => 'invalid_task_id']);
        $brief = wstr($a, 'brief', 32000);
        $providers = wlabels($a, 'providers', 5);
        $requirements = wlabels($a, 'requirements', 20);
        $access = $a['access'] ?? 'read-only';
        $timeout = $a['timeout_seconds'] ?? 900;
        if (!$providers || array_diff($providers, array_keys(provider_ids($pdo)))) respond(400, ['error' => 'invalid_providers']);
        if (!in_array($access, ['read-only', 'workspace-write'], true)) respond(400, ['error' => 'invalid_access']);
        if (!is_int($timeout) || $timeout < 60 || $timeout > 86400) respond(400, ['error' => 'invalid_timeout_seconds']);
        $notBefore = wtime(wstr($a, 'not_before', 64, false), 'not_before');
        $previous = $a['previous_assignment_id'] ?? null;
        if ($previous !== null && (!is_int($previous) || $previous < 1)) respond(400, ['error' => 'invalid_previous_assignment_id']);
        // A non-mutating reconciliation attempt may close an `unknown` predecessor atomically (see below).
        $reconcilePrevious = ($a['reconcile_previous'] ?? false) === true;
        $sha = hash('sha256', $brief);
        $pdo->beginTransaction();
        $q = $pdo->prepare("SELECT id FROM hub.tasks WHERE id=? AND status NOT IN ('done','cancelled') AND merged_into_task_id IS NULL");
        $q->execute([$taskId]);
        if (!$q->fetchColumn()) { $pdo->rollBack(); respond(404, ['error' => 'open_task_not_found']); }
        $q = $pdo->prepare('SELECT id FROM hub.assignments WHERE request_key=?');
        $q->execute([$requestKey]);
        if ($previous !== null && $q->fetchColumn() === false) {
            // a new attempt is a new authorization linked to the prior one, which
            // must be finished; unknown outcomes are reconciled first.
            sweep_leases($pdo);
            $q = $pdo->prepare('SELECT task_id, state FROM hub.assignments WHERE id=? FOR UPDATE');
            $q->execute([$previous]);
            $prior = $q->fetch(PDO::FETCH_ASSOC);
            if (!$prior || (int)$prior['task_id'] !== $taskId) { $pdo->rollBack(); respond(404, ['error' => 'previous_assignment_not_found']); }
            if ($prior['state'] === 'unknown' && $reconcilePrevious) {
                // The reconciliation attempt is the evidence-gathering step: it closes the unknown predecessor as failed
                // and fences out its token in the same transaction, so there is never a second live writer. The successor
                // verifies with readbacks only and replays nothing.
                $pdo->prepare("UPDATE hub.assignments SET state='failed', state_reason=?, fencing_token=NULL, lease_expires_at=NULL,
                    claim_request_id=NULL, cancel_requested=false, updated_at=clock_timestamp() WHERE id=? AND state='unknown'")
                    ->execute(['Closed by a non-mutating reconciliation attempt; effects verified by readback, never replayed.', $previous]);
            } elseif ($prior['state'] === 'unknown') { $pdo->rollBack(); respond(409, ['error' => 'reconcile_required']); }
            if (in_array($prior['state'], ['queued', 'deferred', 'leased'], true)) { $pdo->rollBack(); respond(409, ['error' => 'previous_assignment_active']); }
        }
        $q = $pdo->prepare('SELECT 1 FROM hub.assignments WHERE request_key=?');
        $q->execute([$requestKey]);
        if ($q->fetchColumn() === false) {
            // Stop pending: an older attempt of this task was told to stop and has not ended yet; no new work is queued.
            sweep_leases($pdo);
            $q = $pdo->prepare("SELECT 1 FROM hub.assignments WHERE task_id=? AND state='leased' AND cancel_requested");
            $q->execute([$taskId]);
            if ($q->fetchColumn()) { $pdo->rollBack(); respond(409, ['error' => 'stop_pending']); }
        }
        $q = $pdo->prepare("INSERT INTO hub.assignments (request_key, task_id, brief, brief_sha256, providers, requirements,
            access, timeout_seconds, not_before, previous_assignment_id)
            VALUES (?,?,?,?,?::jsonb,?::jsonb,?,?,?,?) ON CONFLICT (request_key) DO NOTHING RETURNING id");
        $q->execute([$requestKey, $taskId, $brief, $sha, json_encode($providers), json_encode($requirements), $access,
            $timeout, $notBefore, $previous]);
        $id = $q->fetchColumn();
        if ($id === false) {
            $q = $pdo->prepare('SELECT id, task_id, brief_sha256, providers, requirements, access, timeout_seconds,
                not_before, previous_assignment_id FROM hub.assignments WHERE request_key=?');
            $q->execute([$requestKey]);
            $old = $q->fetch(PDO::FETCH_ASSOC);
            $pdo->rollBack();
            if ((int)$old['task_id'] !== $taskId || $old['brief_sha256'] !== $sha || json_decode($old['providers'], true) !== $providers
                || json_decode($old['requirements'], true) !== $requirements || $old['access'] !== $access || (int)$old['timeout_seconds'] !== $timeout
                || ($old['not_before'] === null ? null : utc($old['not_before'])) !== ($notBefore === null ? null : utc($notBefore))
                || ($old['previous_assignment_id'] === null ? null : (int)$old['previous_assignment_id']) !== $previous) {
                respond(409, ['error' => 'request_key_conflict']);
            }
            respond(200, ['assignment_id' => $old['id'], 'replayed' => true]);
        }
        $pdo->commit();
        respond(201, ['assignment_id' => $id, 'replayed' => false]);
    }
    if ($method === 'GET' && $path === '/v1/assignments') {
        // Lookup by request-key prefix (e.g. "asana:<task_gid>:"), newest first. Lets an
        // adapter find the authorization it already recorded without re-sending the brief.
        $prefix = $_GET['request_key_prefix'] ?? null;
        if (!is_string($prefix) || strlen($prefix) < 3 || strlen($prefix) > 200) respond(400, ['error' => 'invalid_request_key_prefix']);
        $pdo->beginTransaction();
        sweep_leases($pdo);
        $pdo->commit();
        $q = $pdo->prepare("SELECT id, request_key, task_id, previous_assignment_id, state, state_reason, not_before,
            recheck_after, attempt_id, created_at, updated_at FROM hub.assignments
            WHERE starts_with(request_key, ?) ORDER BY id DESC LIMIT 50");
        $q->execute([$prefix]);
        respond(200, ['assignments' => $q->fetchAll(PDO::FETCH_ASSOC)]);
    }
    if ($method === 'GET' && preg_match('~^/v1/assignments/([0-9]+)$~D', $path, $m)) {
        $id = number($m[1]);
        $pdo->beginTransaction();
        sweep_leases($pdo);
        $pdo->commit();
        $q = $pdo->prepare('SELECT a.id, a.request_key, a.previous_assignment_id, a.task_id, a.brief, a.brief_sha256, a.providers,
            a.requirements, a.access, a.timeout_seconds, a.not_before, a.state, a.state_reason, a.recheck_after, a.cancel_requested, w.worker_key AS worker,
            a.attempt_id, a.lease_expires_at, a.created_at, a.updated_at
            FROM hub.assignments a LEFT JOIN hub.workers w ON w.id=a.worker_id WHERE a.id=?');
        $q->execute([$id]);
        $row = $q->fetch(PDO::FETCH_ASSOC);
        if (!$row) respond(404, ['error' => 'not_found']);
        $row['providers'] = json_decode($row['providers'], true);
        $row['requirements'] = json_decode($row['requirements'], true);
        $row['cancel_requested'] = pgbool($row['cancel_requested']);
        $q = $pdo->prepare("SELECT t.id AS attempt_id, w.worker_key AS worker, p.key AS provider, t.status, t.started_at,
            t.finished_at, t.exit_code, t.result_summary, t.error_summary, r.report_id
            FROM hub.assignment_attempts x JOIN hub.task_attempts t ON t.id=x.attempt_id AND t.task_id=x.task_id
            JOIN hub.workers w ON w.id=x.worker_id JOIN hub.agent_providers p ON p.id=t.provider_id
            LEFT JOIN hub.reports r ON r.task_id=t.task_id AND r.attempt_id=t.id
            WHERE x.assignment_id=? ORDER BY t.id");
        $q->execute([$id]);
        $attempts = $q->fetchAll(PDO::FETCH_ASSOC);
        $q = $pdo->prepare('SELECT id, attempt_id, name, media_type, sha256, bytes FROM hub.artifacts
            WHERE attempt_id IN (SELECT attempt_id FROM hub.assignment_attempts WHERE assignment_id=?) ORDER BY id');
        $q->execute([$id]);
        respond(200, ['assignment' => $row, 'attempts' => $attempts, 'artifacts' => $q->fetchAll(PDO::FETCH_ASSOC)]);
    }
    if ($method === 'POST' && preg_match('~^/v1/assignments/([0-9]+)/(cancel|reconcile)$~D', $path, $m)) {
        $id = number($m[1]);
        $a = $m[2] === 'reconcile' ? wbody(['decision', 'note']) : wbody([]);
        $pdo->beginTransaction();
        sweep_leases($pdo);
        $q = $pdo->prepare('SELECT state FROM hub.assignments WHERE id=? FOR UPDATE');
        $q->execute([$id]);
        $state = $q->fetchColumn();
        if ($state === false) { $pdo->rollBack(); respond(404, ['error' => 'not_found']); }
        if ($m[2] === 'cancel') {
            if (in_array($state, ['queued', 'deferred'], true)) {
                $pdo->prepare("UPDATE hub.assignments SET state='cancelled', state_reason='Cancelled before execution.',
                    updated_at=clock_timestamp() WHERE id=?")->execute([$id]);
                $state = 'cancelled';
            } elseif ($state === 'leased') {
                $pdo->prepare('UPDATE hub.assignments SET cancel_requested=true, updated_at=clock_timestamp() WHERE id=?')->execute([$id]);
            } elseif ($state === 'cancelled') {
                // Idempotent: a repeated stop is a no-op.
            } else {
                $pdo->rollBack();
                respond(409, ['error' => $state === 'unknown' ? 'reconcile_required' : 'assignment_finalised']);
            }
            $pdo->commit();
            respond(200, ['state' => $state, 'cancel_requested' => $state === 'leased']);
        }
        // Reconcile: only an explicit owner/operator decision moves an unknown assignment.
        $decision = wstr($a, 'decision', 20);
        $note = wstr($a, 'note', 1000);
        if ($state !== 'unknown') { $pdo->rollBack(); respond(409, ['error' => 'not_unknown']); }
        // reconciliation closes the authorization; another attempt is a new
        // linked assignment (previous_assignment_id), never a silent requeue.
        if (!in_array($decision, ['failed', 'cancelled'], true)) { $pdo->rollBack(); respond(400, ['error' => 'invalid_decision']); }
        $next = $decision;
        $pdo->prepare("UPDATE hub.assignments SET state=?, state_reason=?, fencing_token=NULL, lease_expires_at=NULL,
            claim_request_id=NULL, cancel_requested=false, updated_at=clock_timestamp() WHERE id=?")
            ->execute([$next, 'Reconciled by operator: ' . $note, $id]);
        $pdo->commit();
        respond(200, ['state' => $next]);
    }
    if ($method === 'GET' && preg_match('~^/v1/artifacts/([0-9]+)$~D', $path, $m)) {
        $q = $pdo->prepare('SELECT id, task_id, attempt_id, name, media_type, sha256, bytes, content FROM hub.artifacts WHERE id=?');
        $q->execute([number($m[1])]);
        $row = $q->fetch(PDO::FETCH_ASSOC);
        if (!$row) respond(404, ['error' => 'not_found']);
        $content = is_resource($row['content']) ? stream_get_contents($row['content']) : $row['content'];
        unset($row['content']);
        $row['content_base64'] = base64_encode($content);
        respond(200, $row);
    }
    if ($method === 'GET' && $path === '/v1/workers') {
        $workers = $pdo->query('SELECT id, worker_key, reported, denied, health, registered_at, last_seen_at FROM hub.workers ORDER BY id')->fetchAll(PDO::FETCH_ASSOC);
        $status = $pdo->query('SELECT s.worker_id, p.key AS provider, s.state, s.evidence, s.source, s.observed_at, s.reset_at
            FROM hub.worker_provider_status s JOIN hub.agent_providers p ON p.id=s.provider_id ORDER BY s.worker_id, p.key')->fetchAll(PDO::FETCH_ASSOC);
        foreach ($workers as &$w) {
            [$w['capabilities'], $w['ungranted']] = worker_effective($pdo, $w);
            $w['health'] = $w['health'] === null ? null : json_decode($w['health'], true);
            unset($w['reported'], $w['denied']);
            $w['providers'] = array_values(array_filter($status, fn($s) => $s['worker_id'] === $w['id']));
        }
        respond(200, ['workers' => $workers]);
    }
}
