"""Read InfiniBand and RoCE port state from node exporter, and compare nodes with their peers.

A port that is up says nothing about the far end. GPUpeek sends no traffic and runs nothing on a
node, so it cannot show that two nodes reach each other.
"""

import math
import re
from collections import Counter, defaultdict

PORT = 9100
NAME = "node-exporter"
# Ask node exporter for this collector alone. A full reply is many times larger.
QUERY = "?collect%5B%5D=infiniband"
# node exporter answers 400 to a filter that names a collector it has turned off.
REFUSALS = {"disabled collector": "The node exporter has its InfiniBand collector turned off."}
ABSENT = "The node exporter reports no InfiniBand or RoCE ports here."
PREFIX = "node_infiniband_"
FIELDS = {
    "state_id": "state",
    "physical_state_id": "physical",
    "rate_bytes_per_second": "rate",
    "link_downed_total": "downed",
    "link_error_recovery_total": "recoveries",
    "symbol_error_total": "symbolErrors",
    "port_errors_received_total": "receiveErrors",
}
ACTIVE, LINK_UP = 4, 5  # The kernel's numbers for a port that carries traffic
STATE = {1: "down", 2: "initializing", 3: "armed", 4: "active", 5: "active, deferred"}
PHYSICAL = {
    1: "sleep",
    2: "polling",
    3: "disabled",
    4: "training",
    5: "link up",
    6: "error recovery",
    7: "test",
}
MAX_PORTS = 64  # Anyone's pod can pose as a node exporter
MIN_PEERS = 2  # One other node cannot say which of the two is wrong
# Linear even on a long line with an open quote.
LABELS = re.compile(r'\b(\w+)="([^"\\]*(?:\\.[^"\\]*)*)"')
DEVICE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
NUMBER = re.compile("[0-9]{1,3}")
TEXT = re.compile(r"[\w .()/+-]{1,64}", re.ASCII)
ADAPTER = (("adapter", "hca_type"), ("firmware", "firmware_version"))


def order(place):
    """mlx5_10 comes after mlx5_2."""
    device, port = place
    return [int(p) if p.isdigit() else p for p in re.split(r"(\d+)", device)], port


def parse(raw):
    """Return the ports of one node. Readings that contradict each other count as unknown."""
    ports, adapters = {}, {}
    for line in raw.splitlines():
        if not line.startswith(PREFIX):
            continue
        key, _, part = line.partition("{")
        body, _, values = part.rpartition("}")
        metric = key[len(PREFIX) :]
        if (metric != "info" and metric not in FIELDS) or len(body) > 1024:
            continue
        tags = dict(LABELS.findall(body))
        device = tags.get("device", "")
        if not DEVICE.fullmatch(device):
            continue
        if metric == "info":
            known = {name: tags.get(label, "") for name, label in ADAPTER}
            adapters.setdefault(device, {k: v for k, v in known.items() if TEXT.fullmatch(v)})
            continue
        if not NUMBER.fullmatch(tags.get("port", "")):
            continue
        try:
            value = float(values.split(maxsplit=1)[0])
        except (ValueError, IndexError):
            continue
        if not math.isfinite(value) or value < 0 or value >= 1e18:
            continue
        place = device, int(tags["port"])
        port = ports.get(place)
        if port is None:
            if len(ports) >= MAX_PORTS:
                continue
            ports[place] = port = dict(device=device, port=place[1])
        if port.setdefault(FIELDS[metric], int(value)) != int(value):
            port["conflict"] = True
    result = []
    for place in sorted(ports, key=order):
        port = ports[place]
        if "conflict" in port:
            port = dict(device=place[0], port=place[1], conflict=True)
        else:
            port.update(adapters.get(place[0], {}))
            if "state" in port and "physical" in port:
                port["up"] = port["state"] == ACTIVE and port["physical"] == LINK_UP
        result.append(port)
    return result


def field(result=None, read_at=None):
    """What a node row says about its ports, before and after the node exporter answered."""
    if result is None:
        return dict(ports=[], pending=True)
    ports, note = result
    return dict(ports=ports, note=note, **({} if read_at is None else {"readAt": read_at}))


def speed(rate):
    """node exporter reports bytes per second. Links are sold in gigabits."""
    return f"{rate * 8 / 1e9:g} Gb/s"


def most(count, others):
    """Whether enough of the other nodes agree for an exception to be worth a look."""
    return count >= MIN_PEERS and 3 * count >= 2 * others


def differences(mine, others):
    """Yield what sets the ports of one node apart from the same ports on its peers."""
    for place in sorted({place for ports in others for place in ports}, key=order):
        peers = [ports[place] for ports in others if "up" in ports.get(place, ())]
        up = [p for p in peers if p["up"]]
        if not most(len(up), len(others)):
            continue  # Unused here and there. A dual-port adapter often has one cable.
        device, number = place
        where = f"{device} port {number}"
        agree = f"It is up on {len(up)} of {len(others)} other nodes with this GPU model."
        port = mine.get(place)
        if port is None:
            text = f"{where} is missing. {agree}"
            yield dict(device=device, port=number, problem="missing", text=text)
        elif "up" not in port:
            continue  # No verdict without a reading
        elif not port["up"]:
            state = STATE.get(port["state"], "state unknown")
            physical = PHYSICAL.get(port["physical"], "link unknown")
            text = f"{where} is not active ({state}, {physical}). {agree}"
            yield dict(device=device, port=number, problem="down", text=text)
        else:
            rates = Counter(p["rate"] for p in up if p.get("rate"))
            if not rates or not port.get("rate"):
                continue
            usual, count = rates.most_common(1)[0]
            if port["rate"] < usual and most(count, len(up)):
                text = (
                    f"{where} runs at {speed(port['rate'])}. "
                    f"{count} of {len(up)} other nodes run it at {speed(usual)}."
                )
                yield dict(device=device, port=number, problem="slow", text=text)


def compared(rows):
    """Return the rows, with the differences of each node from peers that have its GPU model.

    A row is never changed. One that gets a verdict is replaced by a copy.
    """
    rows = list(rows)
    groups = defaultdict(list)
    for i, row in enumerate(rows):
        link = row.get("links")
        if link and link["ports"] and not link.get("pending"):
            groups[row["model"]].append(i)
    for members in groups.values():
        if len(members) <= MIN_PEERS:
            continue
        ports = {
            i: {(p["device"], p["port"]): p for p in rows[i]["links"]["ports"]} for i in members
        }
        for i in members:
            others = [ports[j] for j in members if j != i]
            issues = list(differences(ports[i], others))
            rows[i] = dict(rows[i], links=dict(rows[i]["links"], peers=len(others), issues=issues))
    return rows
