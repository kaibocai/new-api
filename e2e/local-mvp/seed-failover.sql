-- Optional failover demo, applied by `mvp.sh failover` to a separate instance
-- (never the default local-mvp one). One demo model, mock-failover, served by
-- two channels: primary (priority 10) and backup (priority 0). Each maps the
-- model to its own upstream name so replies show who answered. auto_ban is 0
-- so an injected fault never disables the primary. Unlike the other seeds this
-- also sets the site-wide RetryTimes to 1: New API retries 500-503 on the next
-- priority only when RetryTimes >= 1. Does nothing once the channels exist.
DO $$
DECLARE
  primary_id integer;
  backup_id integer;
BEGIN
  IF EXISTS (SELECT 1 FROM channels WHERE name = '演示主渠道 mock-primary') THEN
    RAISE NOTICE 'failover seed: already applied';
    RETURN;
  END IF;

  INSERT INTO channels (type, key, status, name, base_url, models, "group", created_time,
                        auto_ban, priority, weight, other, other_info, settings, channel_info, model_mapping)
  VALUES (1, 'mock-ignores-this-key', 1, '演示主渠道 mock-primary', 'http://mock-primary:8080', 'mock-failover',
          'default', extract(epoch FROM now())::bigint, 0, 10, 0, '', '', '', '{}',
          '{"mock-failover": "demo-primary-v1"}')
  RETURNING id INTO primary_id;
  INSERT INTO channels (type, key, status, name, base_url, models, "group", created_time,
                        auto_ban, priority, weight, other, other_info, settings, channel_info, model_mapping)
  VALUES (1, 'mock-ignores-this-key', 1, '演示备用渠道 mock-backup', 'http://mock-backup:8080', 'mock-failover',
          'default', extract(epoch FROM now())::bigint, 0, 0, 0, '', '', '', '{}',
          '{"mock-failover": "demo-backup-v1"}')
  RETURNING id INTO backup_id;

  INSERT INTO abilities ("group", model, channel_id, enabled, priority, weight)
  VALUES ('default', 'mock-failover', primary_id, true, 10, 0),
         ('default', 'mock-failover', backup_id, true, 0, 0);

  INSERT INTO options (key, value) VALUES ('ModelRatio', '{}') ON CONFLICT (key) DO NOTHING;
  INSERT INTO options (key, value) VALUES ('CompletionRatio', '{}') ON CONFLICT (key) DO NOTHING;
  UPDATE options SET value = ('{"mock-failover": 500}'::jsonb || value::jsonb)::text WHERE key = 'ModelRatio';
  UPDATE options SET value = ('{"mock-failover": 2}'::jsonb || value::jsonb)::text WHERE key = 'CompletionRatio';
  INSERT INTO options (key, value) VALUES ('RetryTimes', '1') ON CONFLICT (key) DO UPDATE SET value = '1';

  RAISE NOTICE 'failover seed: applied (primary channel %, backup channel %)', primary_id, backup_id;
END $$;
