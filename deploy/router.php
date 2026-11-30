<?php
// Router for the reference container (`php -S`). The API refuses non-HTTPS requests. This router marks a
// request as HTTPS only when the operator explicitly says TLS is handled in front of it:
//   HUB_ASSUME_HTTPS=1     loopback evaluation only (the port is published on 127.0.0.1 and nothing else)
//   HUB_TRUSTED_PROXY=1    honour X-Forwarded-Proto: https from a TLS proxy that overwrites the header
// With neither set the API answers 400 https_required. Never publish this server directly.
if (PHP_SAPI !== 'cli-server') { http_response_code(404); exit; }
$forwarded = ($_SERVER['HTTP_X_FORWARDED_PROTO'] ?? '') === 'https';
if (getenv('HUB_ASSUME_HTTPS') === '1' || (getenv('HUB_TRUSTED_PROXY') === '1' && $forwarded)) {
    $_SERVER['HTTPS'] = 'on';
}
require dirname(__DIR__) . '/api/public/index.php';
