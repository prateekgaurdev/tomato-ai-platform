-- Hold money before calling a provider. One script, so parallel requests cannot all spend the same rupee.
-- KEYS: budget hash, reservations hash, reservations by age
-- ARGV: budget_micro (-1 none), budget_tokens (-1 none), prompt, wanted output, smallest useful output,
--       in_milli, out_milli, id, now, payload, dry_run (1 = only check)
local bm, bt = tonumber(ARGV[1]), tonumber(ARGV[2])
local p, want, least = tonumber(ARGV[3]), tonumber(ARGV[4]), tonumber(ARGV[5])
local inp, outp = tonumber(ARGV[6]), tonumber(ARGV[7])
if redis.call('HEXISTS', KEYS[1], 'spent') == 0 then return {-1, 0, 0} end    -- counter lost: caller rebuilds it
local v = redis.call('HMGET', KEYS[1], 'spent', 'reserved', 'tokens', 'rtokens')
local out = want
if bm >= 0 then
  local left = bm - tonumber(v[1] or 0) - tonumber(v[2] or 0)
  out = math.min(out, math.floor((left * 1000 - p * inp) / math.max(outp, 1)))
  if out < least then return {0, 1, 0} end
end
if bt >= 0 then
  out = math.min(out, bt - tonumber(v[3] or 0) - tonumber(v[4] or 0) - p)
  if out < least then return {0, 2, 0} end
end
if ARGV[11] == '1' then return {1, out, 0} end
local cost = math.ceil((p * inp + out * outp) / 1000)
redis.call('HINCRBY', KEYS[1], 'reserved', cost)
redis.call('HINCRBY', KEYS[1], 'rtokens', p + out)
redis.call('HSET', KEYS[2], ARGV[8], ARGV[10] .. '|' .. p .. '|' .. out .. '|' .. cost)
redis.call('ZADD', KEYS[3], ARGV[9], ARGV[8])
return {1, out, cost}
