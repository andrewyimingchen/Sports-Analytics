--------------------------- MODULE CacheSingleFlight ---------------------------
(***************************************************************************)
(* The locking in Cache.get_or_fetch (src/nba_insights/store/cache.py).    *)
(*                                                                         *)
(* Any number of processes, each with any number of threads, share one     *)
(* SQLite cache file. A cache miss must reach the network once: a per-key  *)
(* threading.Lock serialises threads inside one process (_key_lock), and a *)
(* one-byte POSIX lockf record lock on <db>.lock serialises processes      *)
(* (_process_lock). If the kernel answers the lockf with EDEADLK, the      *)
(* frame fetches without the process lock.                                 *)
(*                                                                         *)
(* One TLA+ step is one indivisible step in the code:                      *)
(*   Check      cache.py:237  first _get_valid, no locks held              *)
(*   TLock      cache.py:240  _key_lock(key) acquire (threading.Lock)      *)
(*   PLock*     cache.py:278  fcntl.lockf(LOCK_EX) at _lock_offset(key):   *)
(*              granted, blocked, or EDEADLK (cache.py:279-281)            *)
(*   Poll*      cache.py:289, _poll_lock (cache.py:102-115): after EDEADLK *)
(*              try LOCK_NB until granted; give up only at the deadline    *)
(*              (DEADLOCK_POLL_SECONDS), then fetch unlocked (290-292)     *)
(*   Recheck    cache.py:242  second _get_valid, under both locks          *)
(*   FetchBegin cache.py:246  fetcher() starts                             *)
(*   Nest       a fetcher that itself calls get_or_fetch (another key)     *)
(*   FetchOk    cache.py:253  fetcher() returned, self.put(key, df)        *)
(*   FetchFail  cache.py:247-252  fetcher raised: stale or re-raise,       *)
(*              no write either way                                        *)
(*   PUnlock    cache.py:296  fcntl.lockf(LOCK_UN); skipped on fallback    *)
(*   TUnlock    cache.py:240  exit of the _key_lock context manager        *)
(*   Expire     wall-clock time passes a TTL (or EMPTY_TTL)                *)
(*                                                                         *)
(* POSIX record locks belong to the process, not the thread: a process     *)
(* that already holds a byte is granted it again at once, and one unlock   *)
(* releases the byte for the whole process. The kernel builds its          *)
(* deadlock graph from processes too, so it can report EDEADLK when no     *)
(* real deadlock exists (false positive), and with KernelMayMiss it can    *)
(* also fail to report a real one (false negative; see fcntl(2)).          *)
(***************************************************************************)
EXTENDS Naturals, Sequences, FiniteSets

CONSTANTS
    Procs,         \* OS processes sharing the cache file (uvicorn workers, Streamlit, timers)
    Threads,       \* threads per process (FastAPI's sync threadpool, Streamlit sessions)
    Keys,          \* cache keys
    Offsets,       \* lock bytes in <db>.lock
    Off,           \* [Keys -> Offsets]: _lock_offset (blake2b of the key)
    Nest,          \* set of <<outer, inner>>: outer's fetcher may call get_or_fetch(inner)
    MaxDepth,      \* deepest get_or_fetch call stack explored
    CallsPerThread,\* top-level get_or_fetch calls each thread makes
    KernelMayMiss, \* TRUE: the kernel may block instead of reporting a real deadlock
    None

Thr == Procs \X Threads

VARIABLES
    stack,   \* [Thr -> Seq(Frame)]: the get_or_fetch calls each thread is inside
    calls,   \* [Thr -> Nat]: top-level calls left
    valid,   \* [Keys -> BOOLEAN]: _get_valid would return a frame now
    unlockedWrite, \* [Keys -> BOOLEAN]: ghost -- the entry was put by an EDEADLK fallback frame
    tholder, \* [Procs -> [Keys -> Thr \cup {None}]]: owner of each _key_locks[key]
    owner    \* [Offsets -> Procs \cup {None}]: process holding each lock byte

vars == <<stack, calls, valid, unlockedWrite, tholder, owner>>

(* locked: the frame holds (or will hold) the process lock; FALSE after EDEADLK.
   nested: the fetcher already made its nested call.
   sawValid: a valid entry, put under the process lock, existed when this
   frame's fetcher started. *)
Frame == [key: Keys, pc: {"check", "tlock", "plock", "pwait", "poll", "recheck", "fetch",
                          "infetch", "punlock", "tunlock"},
          locked: BOOLEAN, nested: BOOLEAN, sawValid: BOOLEAN]

TypeOK ==
    /\ stack \in [Thr -> Seq(Frame)]
    /\ calls \in [Thr -> 0..CallsPerThread]
    /\ valid \in [Keys -> BOOLEAN]
    /\ unlockedWrite \in [Keys -> BOOLEAN]
    /\ tholder \in [Procs -> [Keys -> Thr \cup {None}]]
    /\ owner \in [Offsets -> Procs \cup {None}]

Init ==
    /\ stack = [th \in Thr |-> <<>>]
    /\ calls = [th \in Thr |-> CallsPerThread]
    /\ valid = [k \in Keys |-> FALSE]
    /\ unlockedWrite = [k \in Keys |-> FALSE]
    /\ tholder = [p \in Procs |-> [k \in Keys |-> None]]
    /\ owner = [o \in Offsets |-> None]

Busy(th) == Len(stack[th]) > 0
Top(th) == stack[th][Len(stack[th])]
SetTop(th, f) == stack' = [stack EXCEPT ![th][Len(stack[th])] = f]
Pop(th) == stack' = [stack EXCEPT ![th] = SubSeq(stack[th], 1, Len(stack[th]) - 1)]
NewFrame(k) == [key |-> k, pc |-> "check", locked |-> FALSE, nested |-> FALSE,
                sawValid |-> FALSE]
At(th, pc) == Busy(th) /\ Top(th).pc = pc

(* The kernel's process-level waits-for graph. *)
WaitsFor(p, q) ==
    /\ p # q
    /\ \E t \in Threads :
         /\ At(<<p, t>>, "pwait")
         /\ owner[Off[Top(<<p, t>>).key]] = q
RECURSIVE Reaches(_, _, _)
Reaches(x, y, n) ==
    /\ n > 0
    /\ \/ WaitsFor(x, y)
       \/ \E z \in Procs : WaitsFor(x, z) /\ Reaches(z, y, n - 1)
(* Blocking p on a byte owned by q would close a cycle. *)
Cycle(p, q) == Reaches(q, p, Cardinality(Procs))

-----------------------------------------------------------------------------
(* A thread makes a top-level call. *)
Start(th) ==
    /\ ~Busy(th) /\ calls[th] > 0
    /\ \E k \in Keys : stack' = [stack EXCEPT ![th] = <<NewFrame(k)>>]
    /\ calls' = [calls EXCEPT ![th] = @ - 1]
    /\ UNCHANGED <<valid, unlockedWrite, tholder, owner>>

(* cache.py:237 -- a hit returns before taking any lock. *)
Check(th) ==
    /\ At(th, "check")
    /\ IF valid[Top(th).key]
         THEN Pop(th)
         ELSE SetTop(th, [Top(th) EXCEPT !.pc = "tlock"])
    /\ UNCHANGED <<calls, valid, unlockedWrite, tholder, owner>>

(* cache.py:240 -- threading.Lock is not reentrant: even its holder blocks. *)
TLock(th) ==
    LET p == th[1] k == Top(th).key IN
    /\ At(th, "tlock")
    /\ tholder[p][k] = None
    /\ tholder' = [tholder EXCEPT ![p][k] = th]
    /\ SetTop(th, [Top(th) EXCEPT !.pc = "plock"])
    /\ UNCHANGED <<calls, valid, unlockedWrite, owner>>

(* cache.py:278 (and _poll_lock's LOCK_NB, cache.py:108) -- free, or already
   this process's: granted at once. *)
PLockGrant(th) ==
    LET p == th[1] o == Off[Top(th).key] IN
    /\ At(th, "plock") \/ At(th, "pwait") \/ At(th, "poll")
    /\ owner[o] \in {None, p}
    /\ owner' = [owner EXCEPT ![o] = p]
    /\ SetTop(th, [Top(th) EXCEPT !.pc = "recheck", !.locked = TRUE])
    /\ UNCHANGED <<calls, valid, unlockedWrite, tholder>>

(* cache.py:278 -- held by another process: the caller sleeps, unless the
   kernel sees a cycle (and, with KernelMayMiss, sometimes even then). *)
PLockBlock(th) ==
    LET p == th[1] q == owner[Off[Top(th).key]] IN
    /\ At(th, "plock")
    /\ q \notin {None, p}
    /\ ~Cycle(p, q) \/ KernelMayMiss
    /\ SetTop(th, [Top(th) EXCEPT !.pc = "pwait"])
    /\ UNCHANGED <<calls, valid, unlockedWrite, tholder, owner>>

(* cache.py:279-289 -- EDEADLK: poll with LOCK_NB, outside the kernel's graph. *)
PLockDeadlock(th) ==
    LET p == th[1] q == owner[Off[Top(th).key]] IN
    /\ At(th, "plock")
    /\ q \notin {None, p}
    /\ Cycle(p, q)
    /\ SetTop(th, [Top(th) EXCEPT !.pc = "poll"])
    /\ UNCHANGED <<calls, valid, unlockedWrite, tholder, owner>>

(* cache.py:242 -- another thread or process may have fetched meanwhile. *)
Recheck(th) ==
    /\ At(th, "recheck")
    /\ SetTop(th, [Top(th) EXCEPT !.pc = IF valid[Top(th).key] THEN "punlock" ELSE "fetch"])
    /\ UNCHANGED <<calls, valid, unlockedWrite, tholder, owner>>

(* cache.py:246 -- the network request starts. *)
FetchBegin(th) ==
    /\ At(th, "fetch")
    /\ SetTop(th, [Top(th) EXCEPT !.pc = "infetch",
                                   !.sawValid = valid[Top(th).key] /\ ~unlockedWrite[Top(th).key]])
    /\ UNCHANGED <<calls, valid, unlockedWrite, tholder, owner>>

(* A fetcher that consults another cached frame first (the Nest step). *)
NestCall(th) ==
    /\ At(th, "infetch")
    /\ ~Top(th).nested
    /\ Len(stack[th]) < MaxDepth
    /\ \E j \in Keys :
         /\ <<Top(th).key, j>> \in Nest
         /\ stack' = [stack EXCEPT ![th] =
                        Append([@ EXCEPT ![Len(@)].nested = TRUE], NewFrame(j))]
    /\ UNCHANGED <<calls, valid, unlockedWrite, tholder, owner>>

(* cache.py:253 -- self.put(key, df). *)
FetchOk(th) ==
    /\ At(th, "infetch")
    /\ valid' = [valid EXCEPT ![Top(th).key] = TRUE]
    /\ unlockedWrite' = [unlockedWrite EXCEPT ![Top(th).key] = ~Top(th).locked]
    /\ SetTop(th, [Top(th) EXCEPT !.pc = "punlock"])
    /\ UNCHANGED <<calls, tholder, owner>>

(* cache.py:247-252 -- stale copy or re-raise; nothing is written. *)
FetchFail(th) ==
    /\ At(th, "infetch")
    /\ SetTop(th, [Top(th) EXCEPT !.pc = "punlock"])
    /\ UNCHANGED <<calls, valid, unlockedWrite, tholder, owner>>

(* cache.py:296 -- LOCK_UN releases the byte for the whole process. *)
PUnlock(th) ==
    /\ At(th, "punlock")
    /\ owner' = IF Top(th).locked
                  THEN [owner EXCEPT ![Off[Top(th).key]] = None]
                  ELSE owner
    /\ SetTop(th, [Top(th) EXCEPT !.pc = "tunlock"])
    /\ UNCHANGED <<calls, valid, unlockedWrite, tholder>>

(* cache.py:240 -- the _key_lock context exits last; the call returns. *)
TUnlock(th) ==
    /\ At(th, "tunlock")
    /\ tholder' = [tholder EXCEPT ![th[1]][Top(th).key] = None]
    /\ Pop(th)
    /\ UNCHANGED <<calls, valid, unlockedWrite, owner>>

(* A TTL or EMPTY_TTL runs out. *)
Expire ==
    /\ \E k \in Keys : valid[k] /\ valid' = [valid EXCEPT ![k] = FALSE]
    /\ UNCHANGED <<stack, calls, unlockedWrite, tholder, owner>>

AllDone == \A th \in Thr : ~Busy(th) /\ calls[th] = 0

(* Every thread has returned from every call: a valid end, not a hang. *)
Finished == AllDone /\ UNCHANGED vars

ThreadStep(th) ==
    \/ Start(th) \/ Check(th) \/ TLock(th)
    \/ PLockGrant(th) \/ PLockBlock(th) \/ PLockDeadlock(th)
    \/ Recheck(th) \/ FetchBegin(th) \/ NestCall(th) \/ FetchOk(th) \/ FetchFail(th)
    \/ PUnlock(th) \/ TUnlock(th)

(* cache.py:289-292 -- the poll deadline passes: fetch without the process
   lock. Timing assumption: DEADLOCK_POLL_SECONDS outlasts any fetch that can
   still finish, so the deadline passes only when no thread can move at all
   (a real deadlock). A fetch slower than the deadline (upstream timeouts
   plus retries) can still cause one duplicate request; that is not modeled. *)
PollGiveUp(th) ==
    /\ At(th, "poll")
    /\ ~ENABLED (\E t \in Thr : ThreadStep(t))
    /\ SetTop(th, [Top(th) EXCEPT !.pc = "recheck", !.locked = FALSE])
    /\ UNCHANGED <<calls, valid, unlockedWrite, tholder, owner>>

Next ==
    \/ \E th \in Thr : ThreadStep(th) \/ PollGiveUp(th)
    \/ Expire
    \/ Finished

Spec == Init /\ [][Next]_vars

-----------------------------------------------------------------------------
(* Properties *)

Fetching(th, i) == stack[th][i].pc = "infetch"
Frames == UNION {{<<th, i>> : i \in 1..Len(stack[th])} : th \in Thr}

(* SingleFlight: two network fetches of one key never overlap unless one of
   them is an EDEADLK fallback (the documented "one duplicate request"). *)
SingleFlight ==
    \A f, g \in Frames :
        ( /\ f # g
          /\ Fetching(f[1], f[2]) /\ Fetching(g[1], g[2])
          /\ stack[f[1]][f[2]].key = stack[g[1]][g[2]].key )
        => ~(stack[f[1]][f[2]].locked /\ stack[g[1]][g[2]].locked)

(* NoRedundantFetch: a locked fetch never starts while a valid entry put
   under the lock exists: a waiter that slept on the lock reuses the
   winner's put. (An EDEADLK fallback's put can race a locked frame's
   recheck; that duplicate is the same one SingleFlight allows.) *)
NoRedundantFetch ==
    \A f \in Frames :
        LET fr == stack[f[1]][f[2]] IN
        (fr.pc = "infetch" /\ fr.locked) => ~fr.sawValid

(* NoFallback: no frame ever fetches without the process lock. Not a
   requirement -- check it only to see when EDEADLK fallback happens. *)
NoFallback ==
    \A f \in Frames : stack[f[1]][f[2]].pc = "infetch" => stack[f[1]][f[2]].locked

(* No hang: checked by TLC's deadlock check -- every reachable state other
   than Finished has a step out. *)
=============================================================================
