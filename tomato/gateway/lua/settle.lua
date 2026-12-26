-- Turn a reservation into a real charge. The counter and the ledger entry change in the same step.
-- KEYS: budget hash, reservations hash, reservations by age, charges stream
-- ARGV: id, cost, tokens, charge json ('' = release without charging)
local held = redis.call('HGET', KEYS[2], ARGV[1])
if not held then return 0 end                                   -- already settled: never charge twice
local parts = {}
for s in string.gmatch(held, '[^|]+') do parts[#parts + 1] = s end
local n = #parts
redis.call('HDEL', KEYS[2], ARGV[1])
redis.call('ZREM', KEYS[3], ARGV[1])
redis.call('HINCRBY', KEYS[1], 'reserved', -tonumber(parts[n]))
redis.call('HINCRBY', KEYS[1], 'rtokens', -(tonumber(parts[n - 1]) + tonumber(parts[n - 2])))
if ARGV[4] ~= '' then
  redis.call('HINCRBY', KEYS[1], 'spent', ARGV[2])
  redis.call('HINCRBY', KEYS[1], 'tokens', ARGV[3])
  redis.call('XADD', KEYS[4], '*', 'd', ARGV[4])
end
return 1
