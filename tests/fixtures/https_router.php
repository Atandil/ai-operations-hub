<?php
// Local test router for `php -S`: the built-in server has no TLS, so mark the request
// as HTTPS and hand it to the real front controller. Never deploy this file (deploy/router.php is the deployable one).
if (PHP_SAPI !== 'cli-server') { http_response_code(404); exit; }
$_SERVER['HTTPS'] = 'on';
require dirname(__DIR__, 2) . '/api/public/index.php';
