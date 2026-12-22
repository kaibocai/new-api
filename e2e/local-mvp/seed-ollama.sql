-- Optional: add the native Ollama on this Mac as a channel of the local MVP,
-- applied by `mvp.sh ollama`. Keeps mock-chat, users, keys and any prices the
-- user already set; does nothing once the channel exists. Sends no requests.
DO $$
DECLARE
  new_channel_id integer;
BEGIN
  IF EXISTS (SELECT 1 FROM channels WHERE name = 'Ollama 本机 qwen3.5:9b') THEN
    RAISE NOTICE 'ollama seed: already applied';
    RETURN;
  END IF;

  -- Type 4 = Ollama (native /api/chat). host.docker.internal is Docker
  -- Desktop's path to the Mac's loopback, so Ollama stays bound to 127.0.0.1.
  -- The override makes think=false and num_ctx=8192 the default; a request
  -- that sets reasoning_effort (mapped to think) or num_ctx keeps its value.
  INSERT INTO channels (type, key, status, name, base_url, models, "group", created_time,
                        auto_ban, priority, weight, other, other_info, settings, channel_info, param_override)
  VALUES (4, 'ollama-local-needs-no-key', 1, 'Ollama 本机 qwen3.5:9b', 'http://host.docker.internal:11434',
          'qwen3.5:9b', 'default', extract(epoch FROM now())::bigint, 0, 0, 0, '', '', '', '{}',
          '{"operations":[{"path":"think","mode":"set","value":false,"keep_origin":true},'
          '{"path":"options.num_ctx","mode":"set","value":8192,"keep_origin":true}]}')
  RETURNING id INTO new_channel_id;

  INSERT INTO abilities ("group", model, channel_id, enabled, priority, weight)
  VALUES ('default', 'qwen3.5:9b', new_channel_id, true, 0, 0);

  -- Demo price: $10 per 1M input tokens, $20 per 1M output. Only added if the
  -- model has no price yet; other models' prices are left as they are.
  INSERT INTO options (key, value) VALUES ('ModelRatio', '{}') ON CONFLICT (key) DO NOTHING;
  INSERT INTO options (key, value) VALUES ('CompletionRatio', '{}') ON CONFLICT (key) DO NOTHING;
  UPDATE options SET value = ('{"qwen3.5:9b": 5}'::jsonb || value::jsonb)::text WHERE key = 'ModelRatio';
  UPDATE options SET value = ('{"qwen3.5:9b": 2}'::jsonb || value::jsonb)::text WHERE key = 'CompletionRatio';

  RAISE NOTICE 'ollama seed: applied (channel %)', new_channel_id;
END $$;
