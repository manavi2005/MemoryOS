# Live demo script (5 minutes)

Run `prepare_demo` first and open every page once (see [demo-prep.md](demo-prep.md)).
Sign in as `demo`; the workspace chip must read **Sandbox cloud (demo)**. Browser at
about 1440 px, light mode. Read numbers off the screen on the day: the twins move
when anyone presses an advance button, and the figures below are from the
2 December build.

The centre of the demo is the capacity advisor. It changes nothing on a host, it
answers the question operators set by hand today, and its numbers come with their
own backtest. Everything else supports it.

| Time | Screen | Press | Say |
|---|---|---|---|
| 0:00 to 0:40 | /why/, the two incident cards | Nothing | "Every AI sandbox, CI job and serverless function on Firecracker gets a fixed slice of memory, and providers bill for that slice by the GiB-hour. Most guests touch only part of it, and memory, not CPU, decides how many fit on a server. How far to overcommit is still a number someone sets by hand. Too low and you buy servers you don't need. Too high and you get this: E2B wrote in June that some sandboxes might have been terminated due to memory pressure. Reclaim too hard and you get this: a Fly.io customer's 8 GB VM left with about 1.4 GB usable, thrashing." |
| 0:40 to 1:10 | Overview | Nothing | "This is the Console. These three hosts are digital twins, simulated, running 76 microVMs under a policy with a 2% risk budget. In the last hour VMs ran short in about 0.2% of checks, inside the budget. The amber number counts near misses, guests pulling memory back from a balloon, and we show them rather than hide them." |
| 1:10 to 2:30 | Advisor | The three risk buttons; then the pool menu, "Real Firecracker lab" | "The product starts here, and it changes nothing on your hosts. It replays a pool's own memory history and answers one question: how far can I overcommit at a risk I choose? At a 1-in-1,000 chance of a host running short in any 10-second interval, this pool fits about 56 VMs per host instead of 26. Can I trust that? The backtest picks the number on the first half of the history and checks it on the second: the target was 0.1%, it ran short 0.03% of the time. Tighten the risk and the number drops. That was simulated demand, so here is the real lab: measured Firecracker memory says 1.25 times, 8 VMs where static fits 6, on a small nested host. The economics panel turns the ratio into dollars from public prices, and it says it is arithmetic, not a measurement." |
| 2:30 to 3:30 | Real hardware | "open Run E" | "This is real Firecracker, and every run's rule was written before its data. Firecracker only backs memory a guest has touched, so our first controller saved nothing: Runs A and B failed. Runs C and D used 24.9% less host memory, but the managed guests did only about 29% of the work, so savings at equal work are not proven, and two guests were squeezed to 3 and 0 MiB free. So we added a free-memory floor. Run E is invalid as a memory test, because the groups differed before MemoryOS acted, but with the floor no managed guest fell below 122 MiB available and nothing was killed. One run, thin evidence, and the page says so." |
| 3:30 to 4:20 | /why/, the Scale and Beyond Firecracker cards | Nothing | "Does it scale? The engine decides for 50,000 simulated VMs in 0.39 seconds per 10-second interval on one CPU core. One Console process stores about 3,500 VM reports a second, so storage is the limit, not the algorithm. Beyond Firecracker: the agent contract is hypervisor-neutral. The same engine has set memory.high on real Docker containers in one short live run; on containers that is right-sizing, not freed host memory. Cloud Hypervisor and QEMU are next." |
| 4:20 to 5:00 | /why/, Next and Not proven | Nothing | "What I'm bringing: a working control plane, a host agent that ran on real Firecracker five times with zero guest OOM kills, a capacity advisor with its own backtest, and evidence that publishes its failures. What isn't proven: savings at equal work, bare metal, and a head-to-head with free page reporting. That is the next test. I'm looking for two operators to run the advisor in observe-only mode for two weeks and learn their own overcommit number." |

## If someone asks

- "Free page reporting does this for free." For freed pages, largely yes. MemoryOS
  has not been compared with it on hardware; that is the next run. MemoryOS decides
  how far to overcommit and when to reclaim, and should drive free page reporting,
  DAMON or virtio-mem rather than compete with them.
- "Your saving came from slowing the guests." True for Runs C and D. That is why the
  next controller reclaims only when the host is short of memory, and why the next
  test is work-normalised and on bare metal.
- "Balloons don't work with hugepages." Correct. The advisor sets admission (the
  overcommit ratio) and needs no balloon; reclaim on hugepage guests would use other
  mechanisms.
- "Why ML?" The forecaster barely beats last-value. The value is calibration, the
  replay and the guardrails, not the model.
- "Big operators build this in-house." They do. The target is the operators below
  them, and the open-source runtimes that expose the overcommit knob but not a policy
  for it.

## Do not

Press advance buttons outside Sandbox cloud (demo), edit "Balanced default", or type
a free-form policy (no language-model key is configured). The full list is in
[demo-prep.md](demo-prep.md).
