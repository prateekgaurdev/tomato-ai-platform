-- Circuit breaker for one provider. All decisions happen here, so two gateway processes always agree.
-- KEYS[1] = brk:<scope>:<provider>   ARGV: op (allow | force | ok | fail | free), now (seconds)
local WINDOW, BUCKET, MIN_FAILS, RATE = 30, 5, 5, 0.5
local FIRST_WAIT, MAX_WAIT, LEASE, PROBES = 15, 120, 45, 2
local k, op, now = KEYS[1], ARGV[1], tonumber(ARGV[2])
local h = redis.call('HMGET', k, 'state', 'opened', 'wait', 'lease', 'good')
local state, opened, wait = h[1] or 'closed', tonumber(h[2] or 0), tonumber(h[3] or FIRST_WAIT)
local lease, good = tonumber(h[4] or 0), tonumber(h[5] or 0)

local function set(...) redis.call('HSET', k, ...) redis.call('EXPIRE', k, 900) end
local function trip(w) redis.call('DEL', k) set('state', 'open', 'opened', now, 'wait', w) end

if op == 'allow' or op == 'force' then
  if state == 'closed' then return {'yes', state} end
  if state == 'open' and now < opened + wait and op == 'allow' then return {'no', state} end
  if lease > now then return {'no', state} end                 -- someone else is already testing it
  set('state', 'half_open', 'lease', now + LEASE, 'good', good, 'wait', wait, 'opened', opened)
  return {'probe', 'half_open'}
end

if op == 'free' then
  if state == 'half_open' then set('lease', 0) end
  return {'', state}
end

if state == 'half_open' then
  if op == 'fail' then trip(math.min(wait * 2, MAX_WAIT)) return {'opened', 'open'} end
  if good + 1 >= PROBES then redis.call('DEL', k) return {'closed', 'closed'} end
  set('good', good + 1, 'lease', 0)
  return {'', state}
end
if state == 'open' then return {'', state} end                 -- a request that started before it opened

local b = math.floor(now / BUCKET)
redis.call('HINCRBY', k, (op == 'ok' and 's' or 'f') .. b, 1)
redis.call('EXPIRE', k, 900)
local f, s = 0, 0
for i = 0, WINDOW / BUCKET - 1 do
  local v = redis.call('HMGET', k, 'f' .. (b - i), 's' .. (b - i))
  f, s = f + tonumber(v[1] or 0), s + tonumber(v[2] or 0)
end
for i = 6, 12 do redis.call('HDEL', k, 'f' .. (b - i), 's' .. (b - i)) end
if op == 'fail' and f >= MIN_FAILS and f / (f + s) >= RATE then trip(FIRST_WAIT) return {'opened', 'open'} end
return {'', state}
