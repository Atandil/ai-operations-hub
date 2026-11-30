<?php
declare(strict_types=1);
// Authenticated native capture only. External task authority is never changed.
function input(array $allowed): array {
    if (strtolower(trim(explode(';', $_SERVER['CONTENT_TYPE'] ?? '')[0])) !== 'application/json') respond(415, ['error'=>'json_required']);
    $raw = file_get_contents('php://input', false, null, 0, 16385);
    if ($raw === false || strlen($raw)>16384) respond(413, ['error'=>'request_too_large']);
    try { $object = json_decode($raw, false, 32, JSON_THROW_ON_ERROR); }
    catch (JsonException) { respond(400, ['error'=>'invalid_json']); }
    if (!$object instanceof stdClass || array_diff(array_keys(get_object_vars($object)), $allowed)) respond(400, ['error'=>'invalid_fields']);
    return get_object_vars($object);
}
function field(array $a, string $key, int $max, bool $required=true): ?string {
    $v=$a[$key] ?? null;
    if ($v===null && !$required) return null;
    if (!is_string($v) || trim($v)==='' || strlen($v)>$max) respond(400, ['error'=>'invalid_'.$key]);
    return $v;
}
if ($method==='POST' && $path==='/v1/tasks') {
    $a=input(['capture_key','title','description']);
    $key=field($a,'capture_key',200); $title=field($a,'title',1000); $description=field($a,'description',4000,false);
    $q=$pdo->prepare("INSERT INTO hub.tasks (capture_key,project_id,title,description)
        SELECT ?, p.id, ?, ? FROM hub.projects p JOIN hub.project_groups g ON g.id=p.group_id WHERE g.key='hub' AND p.key='inbox'
        ON CONFLICT (capture_key) DO NOTHING RETURNING id");
    $q->execute([$key,$title,$description]); $id=$q->fetchColumn();
    if ($id===false) {
        $q=$pdo->prepare('SELECT id,title,description,authority FROM hub.tasks WHERE capture_key=?'); $q->execute([$key]); $old=$q->fetch(PDO::FETCH_ASSOC);
        if (!$old || $old['authority']!=='hub' || $old['title']!==$title || $old['description']!==$description) respond(409,['error'=>'capture_key_conflict']);
        respond(200,['task_id'=>$old['id'],'replayed'=>true]);
    }
    respond(201,['task_id'=>$id,'replayed'=>false]);
}
if ($method==='PATCH' && preg_match('~^/v1/tasks/([0-9]+)$~D',$path,$m)) {
    $id=number($m[1]); $a=input(['status','next_action','waiting_reason']);
    $status=field($a,'status',40);
    if (!in_array($status,['inbox','ready','in_progress','waiting','done','cancelled'],true)) respond(400,['error'=>'invalid_status']);
    $next=field($a,'next_action',4000,false); $waiting=field($a,'waiting_reason',4000,false);
    if ((in_array($status,['ready','in_progress'],true) && !$next) || ($status==='waiting' && !$waiting)) respond(400,['error'=>'status_context_required']);
    $q=$pdo->prepare("UPDATE hub.tasks SET status=?,next_action=?,waiting_reason=?,closed_at=CASE WHEN ? IN ('done','cancelled') THEN coalesce(closed_at,clock_timestamp()) ELSE NULL END WHERE id=? AND authority='hub' RETURNING id,status");
    $q->execute([$status,$next,$waiting,$status,$id]); $row=$q->fetch(PDO::FETCH_ASSOC);
    if (!$row) { $q=$pdo->prepare('SELECT authority FROM hub.tasks WHERE id=?'); $q->execute([$id]); respond($q->fetchColumn()===false?404:409,['error'=>'not_found_or_external_authority']); }
    respond(200,['task'=>$row]);
}
if ($method==='POST' && preg_match('~^/v1/tasks/([0-9]+)/reports$~D',$path,$m)) {
    $task=number($m[1]); $a=input(['submission_key','summary','status']);
    $key=field($a,'submission_key',200); $summary=field($a,'summary',4000); $status=field($a,'status',40);
    if (!in_array($status,['completed','failed','unknown'],true)) respond(400,['error'=>'invalid_status']);
    $pdo->beginTransaction();
    // Serialize equal submission keys so an uncertain retry cannot create another attempt.
    $q=$pdo->prepare('SELECT pg_advisory_xact_lock(hashtextextended(?,0))'); $q->execute([$key]);
    $q=$pdo->prepare('SELECT a.task_id,a.status,a.result_summary,r.report_id FROM hub.task_attempts a JOIN hub.reports r ON r.attempt_id=a.id AND r.task_id=a.task_id WHERE a.submission_key=?'); $q->execute([$key]); $old=$q->fetch(PDO::FETCH_ASSOC);
    if ($old) {
        $pdo->rollBack();
        if ($old['task_id']!==$task || $old['status']!==$status || $old['result_summary']!==$summary) respond(409,['error'=>'submission_key_conflict']);
        respond(200,['report_id'=>$old['report_id'],'replayed'=>true]);
    }
    $q=$pdo->prepare("SELECT id FROM hub.tasks WHERE id=? AND authority='hub' FOR UPDATE"); $q->execute([$task]);
    if (!$q->fetchColumn()) { $pdo->rollBack(); respond(404,['error'=>'native_task_not_found']); }
    $digest=hash('sha256',json_encode([$task,$key,$summary,$status],JSON_THROW_ON_ERROR|JSON_UNESCAPED_SLASHES));
    $q=$pdo->prepare("INSERT INTO hub.task_attempts (task_id,provider_id,workspace,access,status,prompt_digest,started_at,finished_at,exit_code,result_summary,submission_key)
        SELECT ?,id,'chatgpt-hq-submission','workspace-write',?,?,statement_timestamp(),statement_timestamp(),?,?,? FROM hub.agent_providers WHERE key='chatgpt' RETURNING id,started_at,finished_at");
    $q->execute([$task,$status,$digest,$status==='completed'?0:null,$summary,$key]); $attempt=$q->fetch(PDO::FETCH_ASSOC);
    foreach (['started_at','finished_at'] as $timeKey) $attempt[$timeKey]=(new DateTimeImmutable($attempt[$timeKey]))->format('Y-m-d\\TH:i:s.uP');
    $rid='HUB-T'.$task.'-A'.$attempt['id'];
    // A submitted report is operator evidence, never proof of autonomous execution or acceptance.
    $report=['schema_version'=>1,'task_id'=>(int)$task,'attempt_id'=>(int)$attempt['id'],'status'=>$status,
        'worker'=>['provider'=>'chatgpt','reference'=>null],
        'provenance'=>['source'=>'hq-report-submission','source_reference'=>null,'prompt_sha256'=>$digest,'claim_origin'=>'operator-reported'],
        'started_at'=>$attempt['started_at'],'finished_at'=>$attempt['finished_at'],'reported_at'=>$attempt['finished_at'],
        'summary'=>$summary,'artifacts'=>[],'errors'=>[], 'verification'=>['state'=>'not_verified','checks'=>[]],
        'acceptance'=>['state'=>'not_reviewed','evidence'=>[]],'data_classification'=>'private'];
    $canonical = function (mixed $value) use (&$canonical): mixed {
        if (!is_array($value)) return $value;
        if (!array_is_list($value)) ksort($value,SORT_STRING);
        return array_map($canonical,$value);
    };
    $body=json_encode($canonical($report),JSON_THROW_ON_ERROR|JSON_UNESCAPED_SLASHES|JSON_UNESCAPED_UNICODE|JSON_UNESCAPED_LINE_TERMINATORS);
    $q=$pdo->prepare('INSERT INTO hub.reports (report_id,task_id,attempt_id,payload_sha256,report) VALUES (?,?,?,?,?::jsonb)');
    $q->execute([$rid,$task,$attempt['id'],hash('sha256',$body),$body]); $pdo->commit();
    respond(201,['report_id'=>$rid,'replayed'=>false]);
}
