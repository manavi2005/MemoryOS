# Before a live demo

This is the checklist for showing the Console live. It takes about ten minutes,
most of it opening pages. The five-minute talk itself is in
[demo-script.md](demo-script.md).

The main step is `python manage.py prepare_demo`. It is safe to run more than
once and it never deletes anything. It does five things:

1. Creates (or reuses) the workspace **Lab (real Firecracker)** and moves the
   real Firecracker lab hosts into it (fc-c-\*, fc-d-\*, fc-e-\*, fc-f-\*,
   fc-lab, lab-agent-1). Their microVMs, samples, decisions, alerts, agent keys
   and certifications move with them. A policy that applies to only one of those
   hosts moves too. A workspace-wide policy certified on a lab host is copied
   into the lab workspace, and the lab records point at the copy. The original
   stays where it was.
2. Creates (or reuses) the workspace **Sandbox cloud (demo)** and builds the
   one-click demo fleet in it with the current controller: fc-a1, fc-a2 and fc-b1
   run 30 simulated minutes on static allocation, then the "Balanced default"
   policy is certified and activated, then they run an hour under it. Then they
   run forward under that policy to 24 simulated hours (`--history-hours`), so
   the capacity advisor has a day of history to backtest. On later runs it only
   checks that a policy is in force on each demo host, and certifies "Balanced
   default" again where none is.
3. Runs the two seed benchmarks in the demo workspace if it has none yet.
4. Resolves open alerts in the demo workspace that are older than a day, and
   twin alerts from before each twin's last two simulated hours (the window the
   charts show).
5. Makes the demo workspace the current one in every signed-in session of the
   demo user, and the one a fresh sign-in opens (the workspace used last).

All twin hosts and benchmarks are simulated. Only the lab hosts hold telemetry
recorded on real hardware.

## Workspaces after prepare_demo

| Workspace | What is in it | Use it for |
|---|---|---|
| Sandbox cloud (demo) | fc-a1, fc-a2, fc-b1 (digital twins, simulated), "Balanced default" in force on each, two benchmark runs | Almost the whole demo |
| Lab (real Firecracker) | The 10 lab hosts with their recorded telemetry (Runs C to F, plus fc-lab and lab-agent-1). No agent is reporting now. | The Real hardware page with its live-section charts |
| demo's fleet | The old twins from before the current controller, with no policy in force, and the old benchmark runs | Nothing. Do not open it on stage. |

## The day before

1. Stop the Console (Ctrl+C in the terminal that runs it).
2. Back up the database. Nothing is deleted, but hosts change workspace and a copy
   makes it easy to go back. The database runs in WAL mode, so use SQLite's own
   backup rather than `cp` (it is safe even while the Console runs):

   ```bash
   sqlite3 db.sqlite3 ".backup db.before-demo.sqlite3"
   ```

3. Apply any new migrations. The command reads the current models, so it fails
   on a database that is behind:

   ```bash
   .venv/bin/python manage.py migrate
   ```

4. If there is no `demo` user yet, create it first with
   `.venv/bin/python manage.py seed_demo_data` (it prints a generated password
   once, or uses `$DEMO_PASSWORD`). Do not run `seed_demo_data` after
   `prepare_demo`: it would add a second set of benchmarks to the demo workspace.
5. See what will change, then do it:

   ```bash
   .venv/bin/python manage.py prepare_demo --dry-run
   .venv/bin/python manage.py prepare_demo
   ```

   It takes about 40 seconds on a laptop, most of it running the twins forward.
   Read the output. Every demo host line must end
   with `policy in force: Balanced default`. If a line says `NO policy in force`,
   the policy failed certification on that host. Do not press any advance button
   there; show a host whose line names a policy instead.
6. Start the Console again:

   ```bash
   .venv/bin/python manage.py runserver 8000
   ```

7. Open http://127.0.0.1:8000/healthz/ and check that `forecaster` is `ready`.

Options: `--username` for another demo user, `--skip-benchmarks`,
`--history-hours N` (0 keeps the 90-minute fleet), and `--alert-age-hours N` to
change the one-day cutoff. About a dozen alerts from the last two simulated
hours stay open and show on the Overview: emergency deflates (guests pulling
memory back from a balloon to avoid an out-of-memory kill) and one note per host
summing the squeezes that stayed within the risk budget. Older ones are on the
Alerts page as resolved. Say so if anyone asks about alerts.

## An hour before

1. Sign in as `demo` at http://127.0.0.1:8000/accounts/login/.
2. Check the workspace chip at the top right. It must read
   **Sandbox cloud (demo) · Owner**. A fresh sign-in opens the workspace the user
   switched to last, and `prepare_demo` marks the demo workspace as that one. If
   it reads anything else, click the chip and press **Switch** next to Sandbox
   cloud (demo).
3. The Real hardware page works from the demo workspace: its summary box has an
   "open Run E" link that shows the Run E verdict card, and Runs A to D are always
   there. Only the recorded lab charts in its last section need the lab hosts; to
   show them, switch to Lab (real Firecracker) and back afterwards.
4. Open every page on the route below once. The first risk-dial call on a host
   page takes about 1.6 s; after that it is fast.
5. Rehearse "+10 min" once on fc-a1. The green message must start with
   `Simulated 10 min under policy Balanced default`. If it says
   `under static allocation`, stop and run `prepare_demo` again.
6. No internet is needed. Vega and the fonts are served by the Console itself
   (`static/vendor/`), so every page and chart renders with Wi-Fi off. Only the
   language-model features would call out, and with no key set they use their
   built-in fallbacks.
7. Browser at about 1440 px wide, light mode, bookmarks bar hidden.

## The route

| Where | What to show | What to press |
|---|---|---|
| Signed out: /why/ (the public story page) or the sign-in page | The problem in one sentence: hosts reserve RAM per VM that mostly sits idle, and nobody knows how far it is safe to overcommit. | Nothing |
| Overview (Sandbox cloud) | Three simulated hosts and memory over time. | Nothing |
| Hosts > fc-a1 | The Controller panel reads "Active policy: Balanced default". On the memory chart, committed limits fall at minute 30 when the certified policy takes over. Say "simulated". The risk dial. | **+10 min**, once. Read the green message aloud. |
| fc-a1 > vm-0001 | The limit follows the forecast bound while the sandbox idles and rises again with bursts. | Nothing |
| Policies > Describe a policy | Click the "Conservative" example, then Compile preview. Plain English becomes validated settings; nothing is saved. | Compile preview only |
| Benchmarks > "AI sandboxes, 32 VMs" | Which strategies meet the 5% p99 budget, and how much each reclaims. Say "simulated, upper bound". | Nothing |
| Capacity advisor (/fleet/advisor/, also a button on the Overview) | "Observe only: this changes nothing on your hosts." At 1 in 1,000 intervals the twin pool reads about 2.1x, 56 VMs per host against 26 static, and the backtest box says Met. Switch the pool to the real lab: 1.25x (8 VMs against 6) from measured RSS. Say "simulated" for the twins every time. | The three risk buttons; the pool menu |
| Real hardware | The summary box, then "open Run E": the verdict, work and safety together. Runs C and D, with their caveats (below). | "open Run E" |

The benchmark runs in the demo workspace are new, made by the current
controller, so their numbers differ from older screenshots. Read them off the
page on the day. On a copy of the database the fresh "AI sandboxes, 32 VMs" run
showed MemoryOS at a 59.2% density gain with p99 latency +1.8%, the reactive
balloon (+6.0%) and pressure feedback (+5.7%) over the 5% budget, and free page
reporting, which meets it, at 40.4%. Do not quote the older 75.9% figure; it came
from the earlier controller. In the "Web and API mix" run a simple baseline
reclaims more than MemoryOS and also meets the budget. Do not lead with it, and
say so plainly if asked.

What to say on Real hardware, with the caveats every time:

- Runs C and D combined: about 24.9% less host memory under a rule written before
  Run D, but the managed guests did only about 29% of the static guests' work,
  so a saving at equal work is unproven.
- Run E is INVALID under its rule: the two groups already differed before
  MemoryOS acted. What it does show is safety, as thin evidence (one 30-minute
  run with the controller, layout and phase length all changed at once): after
  the guest free-memory floor, no managed guest fell below 122 MiB available, and
  there were no OOM kills.
- The lesson: Firecracker backs only the pages a guest touches, so a balloon over
  memory the guest never touched saves nothing.


## What not to press

- **+10 min, +1 hour, +2 hours** on any host outside Sandbox cloud (demo). In
  demo's fleet no policy is in force, so they run static allocation and the
  balloons drain on screen. Lab hosts are real and have no advance buttons.
- **Edit** on "Balanced default". Any edit makes its certifications stale, so it
  stops being in force on every host, and the next "+10 min" runs static
  allocation. If it happens, run `prepare_demo` again; it certifies the policy
  again on each demo host.
- **Certify**, **Activate** and **Save** on policies. Not rehearsed for the stage.
- **Resolve** on alerts. It changes state and is not worth the time.
- **Explain this VM** and **Explain in plain English**. Not rehearsed; each call
  writes an audit row, and without an API key the app answers from templates.
- Free-form policy text. Without an API key the compiler answers "The language
  model is not configured on this server". Use the four examples.
- **Sign out**. A fresh sign-in reopens the workspace used last, but there is no
  reason to risk it on stage.

## Afterwards

- To go back to how things were, stop the Console, delete `db.sqlite3-wal` and
  `db.sqlite3-shm` if they exist, and restore the backup:
  `cp db.before-demo.sqlite3 db.sqlite3`.
- To rebuild the demo fleet with a newer controller, rename the old demo
  workspace and run `prepare_demo` again; it makes a new "Sandbox cloud (demo)"
  and reuses the lab workspace:

  ```bash
  .venv/bin/python manage.py shell -c "from accounts.models import Workspace; Workspace.objects.filter(owner__username='demo', name='Sandbox cloud (demo)').update(name='Sandbox cloud (demo, old)')"
  .venv/bin/python manage.py prepare_demo
  ```

- The lab agents' keys moved with their hosts, so a new lab run with the same
  host names reports into Lab (real Firecracker). Policies for it must be made and
  certified in that workspace.
