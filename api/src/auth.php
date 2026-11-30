<?php
declare(strict_types=1);
// Shared REST/MCP authentication; configuration is reloaded on every request.
    if (($_SERVER['HTTPS'] ?? '') !== 'on') {
        respond(400, ['error' => 'https_required']);
    }
    // HUB_CONFIG lets local tests use a disposable config; production leaves it unset.
    $config = json_decode(file_get_contents(getenv('HUB_CONFIG') ?: dirname(__DIR__) . '/private/config.json'), true, 16, JSON_THROW_ON_ERROR);
    $authorization = $_SERVER['HTTP_AUTHORIZATION'] ?? '';
    $valid = false;
    if (preg_match('/^Bearer ([A-Za-z0-9_-]{43,128})$/D', $authorization, $match)) {
        foreach ($config['token_sha256'] as $hash) {
            $valid = hash_equals($hash, hash('sha256', $match[1])) || $valid;
        }
    }
    if (!$valid) {
        header('WWW-Authenticate: Bearer realm="ai-ops-hub"');
        respond(401, ['error' => 'unauthorized']);
    }
