-- One-time demo data for e2e/local-mvp, applied by mvp.sh after New API has
-- created its tables. Adds a channel to the local mock upstream and prices for
-- its model. Creates no users or keys: the administrator is set up by the
-- user in the browser (/setup). Does nothing once the demo channel exists.
DO $$
DECLARE
  new_channel_id integer;
BEGIN
  IF EXISTS (SELECT 1 FROM channels WHERE name = 'mock-chat（本地模拟）') THEN
    RAISE NOTICE 'seed: already applied';
    RETURN;
  END IF;

  INSERT INTO channels (type, key, status, name, base_url, models, "group", created_time,
                        auto_ban, priority, weight, other, other_info, settings, channel_info)
  VALUES (1, 'mock-upstream-ignores-this-key', 1, 'mock-chat（本地模拟）', 'http://mock-upstream:8080',
          'mock-chat', 'default', extract(epoch FROM now())::bigint, 0, 0, 0, '', '', '', '{}')
  RETURNING id INTO new_channel_id;

  INSERT INTO abilities ("group", model, channel_id, enabled, priority, weight)
  VALUES ('default', 'mock-chat', new_channel_id, true, 0, 0);

  -- Only add prices if the user has not configured these options yet.
  -- Deliberately high demo prices ($1 per 1K input tokens, $2 per 1K output)
  -- so one mock reply (~$0.06) visibly moves the $200 starting balance.
  INSERT INTO options (key, value) VALUES ('ModelRatio', '{"mock-chat": 500}') ON CONFLICT (key) DO NOTHING;
  INSERT INTO options (key, value) VALUES ('CompletionRatio', '{"mock-chat": 2}') ON CONFLICT (key) DO NOTHING;

  RAISE NOTICE 'seed: applied (channel %)', new_channel_id;
END $$;
