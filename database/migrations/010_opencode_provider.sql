-- OpenCode (OpenRouter, shared capped key) as a third non-interactive agent provider; offered only by workers that
-- report cli:opencode. It is billed to the capped OpenRouter key, not a subscription, so the billing check is widened.
ALTER TABLE hub.agent_providers DROP CONSTRAINT IF EXISTS agent_providers_billing_mode_check;
ALTER TABLE hub.agent_providers ADD CONSTRAINT agent_providers_billing_mode_check
    CHECK (billing_mode IN ('subscription', 'capped_api'));
INSERT INTO hub.agent_providers (key, name, billing_mode) VALUES ('opencode', 'OpenCode CLI (OpenRouter)', 'capped_api')
    ON CONFLICT (key) DO NOTHING;
