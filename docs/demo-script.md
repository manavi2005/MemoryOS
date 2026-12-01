# Demo video script (3 minutes)

Record the live app, not slides. Start signed in to the demo account with the
demo fleet already created (`python manage.py seed_demo_data`).

| Time | Section | On screen | Say |
|---|---|---|---|
| 0:00 to 0:30 | Startup overview | Sign-in page pitch, then the Overview dashboard | "MemoryOS is a memory control plane for Firecracker microVM hosts. AI sandbox platforms reserve RAM for every VM, but most VMs touch a fraction of it, and memory decides how many VMs fit on a server. Operators either waste that memory or overcommit by hand and get latency spikes. MemoryOS lets them pick a risk level and reclaims memory inside it." |
| 0:30 to 1:45 | Product demo | Overview KPIs and reclaimed-memory chart; open host fc-a1; point at the moment reclaim starts after the policy activates; open one VM and show working set, limit, and forecast bound; open Policies, type a sentence into Describe a policy, show the diff and warnings, save it, certify it on a host, show the gates, activate it | "These hosts ran static allocation for half an hour, then a certified policy took over and reclaim started. On this sandbox VM the limit tracks the forecast bound, not the raw usage. Policies are written in plain English, compiled into validated settings, and cannot go live until they pass a replay of this host's own history plus burst and drift stress tests." |
| 1:45 to 2:30 | AI integration | VM page: Explain this VM; Benchmarks: a finished run, the results table, the committed-memory chart, the AI summary with its "numbers verified" badge; mention the forecaster on the host page | "Two kinds of AI. A small gradient-boosted forecaster runs every 10 seconds per VM, wrapped in adaptive conformal calibration, so the miss rate holds the operator's budget: we measure 2.00% against a 2% target. Claude handles language: compiling policies and explaining results. Every number in an explanation is checked against the data, and if one does not match, the user sees a deterministic summary instead." |
| 2:30 to 3:00 | Final status | Benchmark frontier chart or the evaluation README; `/healthz/` | "On bursty AI-sandbox fleets, no setting of the reactive balloon or pressure feedback stays inside a 5% p99 budget; MemoryOS reclaims inside it. On calm web fleets the advantage is small. Everything here runs on a digital twin; the Linux agent is built but has not run on a live Firecracker host yet. Next: a pilot on real hosts and conversations with sandbox operators." |

Tips: keep the browser at 1440 px wide, hide bookmarks, and rehearse once so each
section lands on time.
