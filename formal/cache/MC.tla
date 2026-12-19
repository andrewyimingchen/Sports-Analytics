---------------------------------- MODULE MC ----------------------------------
(* Bounded instances of CacheSingleFlight for TLC. Each .cfg picks one. *)
EXTENDS CacheSingleFlight, TLC

CONSTANTS p1, p2, t1, t2, a, b, o1, o2

\* every key on its own lock byte (blake2b offsets that do not collide)
OffDistinct == [k \in {a, b} |-> IF k = a THEN o1 ELSE o2]
\* two keys whose blake2b offsets collide (odds about 1 in 2^31 per pair)
OffCollide == [k \in {a, b} |-> o1]

\* a's fetcher consults b first, never the other way round
NestOneWay == {<<a, b>>}
\* fetchers that consult each other's keys, in both orders
NestBothWays == {<<a, b>>, <<b, a>>}
NestNone == {}

Sym == Permutations({p1, p2}) \cup Permutations({t1, t2})
=============================================================================
