"""Reads and sets real cgroup v2 memory controls for the lab's containers.

Runs inside a privileged helper container that shares the host cgroup
namespace, so it can see /sys/fs/cgroup/docker/<container id>/. Standard
library only. Line protocol on stdin and stdout, one JSON line per reply:

    READ <id> [<id> ...]    -> {"<id>": {stats}, "_host": {"some_avg10": ...}}
    SET <id> <bytes|max>    -> {"ok": true}
"""

import json
import sys

ROOT = "/sys/fs/cgroup"


def cgroup(container_id):
    return f"{ROOT}/docker/{container_id}"


def read_text(path):
    with open(path) as handle:
        return handle.read().strip()


def read_keyed(path):
    values = {}
    for line in read_text(path).splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1].lstrip("-").isdigit():
            values[parts[0]] = int(parts[1])
    return values


def read_pressure(path):
    """{'some_avg10': float, 'some_total_us': int, 'full_total_us': int}"""
    result = {"some_avg10": 0.0, "some_total_us": 0, "full_total_us": 0}
    for line in read_text(path).splitlines():
        kind, *fields = line.split()
        parsed = dict(field.split("=") for field in fields)
        result[f"{kind}_total_us"] = int(parsed["total"])
        if kind == "some":
            result["some_avg10"] = float(parsed["avg10"])
    return result


def limit_value(text):
    return None if text == "max" else int(text)


def stats(container_id):
    base = cgroup(container_id)
    memory_stat = read_keyed(f"{base}/memory.stat")
    events = read_keyed(f"{base}/memory.events")
    pressure = read_pressure(f"{base}/memory.pressure")
    return {
        "current": int(read_text(f"{base}/memory.current")),
        "high": limit_value(read_text(f"{base}/memory.high")),
        "max": limit_value(read_text(f"{base}/memory.max")),
        "anon": memory_stat.get("anon", 0),
        "file": memory_stat.get("file", 0),
        "active_file": memory_stat.get("active_file", 0),
        "inactive_file": memory_stat.get("inactive_file", 0),
        "some_total_us": pressure["some_total_us"],
        "full_total_us": pressure["full_total_us"],
        # Evicted page cache that was needed again: harm that pressure-stall time misses.
        "refault_file": memory_stat.get("workingset_refault_file", memory_stat.get("workingset_refault", 0)),
        "events_high": events.get("high", 0),
        "oom_kill": events.get("oom_kill", 0),
    }


def handle(line):
    parts = line.split()
    if not parts:
        return {"error": "empty"}
    if parts[0] == "READ":
        reply = {}
        for container_id in parts[1:]:
            try:
                reply[container_id] = stats(container_id)
            except OSError as exc:
                reply[container_id] = {"error": str(exc)}
        reply["_host"] = read_pressure(f"{ROOT}/memory.pressure")
        return reply
    if parts[0] == "SET" and len(parts) == 3:
        value = parts[2]
        if value != "max" and not value.isdigit():
            return {"error": "bad value"}
        with open(f"{cgroup(parts[1])}/memory.high", "w") as handle:
            handle.write(value)
        return {"ok": True}
    return {"error": f"unknown command {parts[0]!r}"}


def main():
    for line in sys.stdin:
        try:
            reply = handle(line.strip())
        except Exception as exc:  # noqa: BLE001 - report every failure back over the protocol
            reply = {"error": f"{type(exc).__name__}: {exc}"}
        sys.stdout.write(json.dumps(reply) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
