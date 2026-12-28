"""Read-only link telemetry for the Atlas 850E (main board 0x27)."""
import json
import re
from datetime import datetime, timezone
from pathlib import Path


def read(client, command, timeout=12):
    stdin, stdout, _ = client.exec_command(command, timeout=timeout)
    stdin.channel.shutdown_write()
    return stdout.read(32768).decode("utf-8", "replace")


def parse_ports(output, ids):
    # Flat order for the diagram and the table: 0/0..0/8, then 1/0..1/8.
    ports = {i: ["UNKNOWN"] * 18 for i in ids}
    for line in output.splitlines():
        match = re.fullmatch(r"PORT (\d+) ([01]) ([0-8]) (UP|DOWN)", line.strip())
        if match:
            i, die, p = map(int, match.groups()[:3])
            if i in ports:
                ports[i][9 * die + p] = match[4]
    return ports


SUPPORTED = ("Ascend950DT", "Ascend950PR")


def cpu_ranges(values):
    runs = []
    for cpu in sorted(values):
        if runs and cpu == runs[-1][1] + 1:
            runs[-1][1] = cpu
        else:
            runs.append([cpu, cpu])
    return ",".join(str(a) if a == b else f"{a}-{b}" for a, b in runs)


def cpu_topology(raw):
    """Map logical CPUs independently to sockets and Linux NUMA nodes."""
    sockets, nodes = {}, {}
    for cpu, socket, node in re.findall(r"^(\d+),(\d+)(?:,(\d*|-))?$", raw, re.M):
        sockets[int(cpu)] = int(socket)
        if node.isdigit():
            nodes[int(cpu)] = int(node)
    distances = {int(i): list(map(int, row.split())) for i, row in
                 re.findall(r"^DIST (\d+) ([0-9 ]+)$", raw, re.M)}
    rows = []
    for node in sorted(set(nodes.values())):
        cpus = {c for c, n in nodes.items() if n == node}
        row = dict(id=node, cpus=cpu_ranges(cpus), sockets=sorted({sockets[c] for c in cpus}))
        rows.append(row)
    # Only label distance columns when every online node is accounted for.
    ids = [row["id"] for row in rows]
    if sorted(distances) == ids and all(len(v) == len(ids) for v in distances.values()):
        for row in rows:
            row["distance"] = distances[row["id"]]
    return sockets, nodes, rows


def affinity_ids(value, mapping):
    if not re.fullmatch(r"\d+(?:-\d+)?(?:,\d+(?:-\d+)?)*", value):
        return []
    result = set()
    for first, last in re.findall(r"(\d+)(?:-(\d+))?", value):
        a, b = int(first), int(last or first)
        if a > b or b - a >= len(mapping):
            return []
        for cpu in range(a, b + 1):
            if cpu not in mapping:
                return []
            result.add(mapping[cpu])
    return sorted(result)


def host_topology(client, ids, chip, *, numa=None):
    # Affinity and the host interconnect are distinct from the port-to-peer map.
    command = r"""export LC_ALL=C
npu-smi info -m 2>/dev/null
npu-smi info -t topo 2>/dev/null
lscpu -p=cpu,socket,node 2>/dev/null || lscpu -p=cpu,socket 2>/dev/null
for d in /sys/devices/system/node/node[0-9]*; do
    if [ -r "$d/distance" ]; then echo "DIST ${d##*node} $(cat "$d/distance")"; fi
done
export LD_LIBRARY_PATH=/usr/local/Ascend/cann/lib64:/usr/local/Ascend/driver/lib64/common:/usr/local/Ascend/driver/lib64/driver:$LD_LIBRARY_PATH
export ASCEND_SLOG_PRINT_TO_STDOUT=1 ASCEND_GLOBAL_LOG_LEVEL=3
timeout 6s python3 -B - 2>/dev/null <<'PY' | grep '^HOSTLINK '
import ctypes as c
info = c.CDLL('/usr/local/Ascend/cann/lib64/libascendcl.so').aclrtGetDeviceInfo
info.argtypes = [c.c_uint32, c.c_int, c.POINTER(c.c_int64)]
for i in range(8):
    value = c.c_int64(-1)
    if info(i, 408, c.byref(value)) == 0:
        print('HOSTLINK', i, value.value)
PY"""
    raw = read(client, command, 18)
    meta = {i: {} for i in ids}
    sockets, nodes, rows = cpu_topology(raw)
    if numa is not None and rows:
        numa.update(nodes=rows, at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
    identity = set()
    for line in raw.splitlines():
        fields = line.split()
        if len(fields) == 5 and fields[-1] == chip and fields[0] == fields[1] == fields[3]:
            if fields[0].isdigit():
                identity.add(int(fields[0]))
        if match := re.fullmatch(r"HOSTLINK ([0-7]) ([012])", line):
            i = int(match[1])
            if i in meta:
                meta[i]["hostLink"] = ["PCIe", "HCCS", "UB"][int(match[2])]
        if not fields or not re.fullmatch(r"NPU[0-7]", fields[0]):
            continue
        i = int(fields[0][-1])
        if i not in meta or len(fields) != 10 or not re.fullmatch(r"[\d,-]+", fields[9]):
            continue
        meta[i]["affinity"] = fields[9]
        meta[i]["sockets"] = affinity_ids(fields[9], sockets)
        meta[i]["numaNodes"] = affinity_ids(fields[9], nodes)
        meta[i]["ubPeers"] = [j for j, link in enumerate(fields[1:9]) if link == "UB"]
    if identity == set(range(8)):
        raw = read(client, "head -c 32000 /usr/local/Ascend/driver/topo/950/atlas_850_1.json 2>/dev/null")
        for (i, p), (j, q) in mesh_map(raw).items():
            if i in meta and j in meta[i].get("ubPeers", []) and i in meta.get(j, {}).get("ubPeers", []):
                meta[i].setdefault("peers", {})[p] = [j, q]
    return meta


def mesh_map(raw):
    """Only accept a complete, unambiguous 8-device driver template."""
    try:
        layout = json.loads(raw)
        if layout["peer_count"] != 8:
            return {}
        pairs, ports = set(), {}
        for e in layout["edge_list"]:
            if e["link_type"] != "PEER2PEER" or e["net_layer"] != 0:
                continue
            a, b = e["local_a"], e["local_b"]
            pa, = e["local_a_ports"]
            pb, = e["local_b_ports"]
            if not (0 <= a < 8 and 0 <= b < 8 and a != b and
                    re.fullmatch("1/[1-7]", pa) and re.fullmatch("1/[1-7]", pb)):
                return {}
            ports[a, pa], ports[b, pb] = (b, pb), (a, pa)
            pairs.add(tuple(sorted((a, b))))
        if len(pairs) == 28 and len(ports) == 56 and all(ports[v] == k for k, v in ports.items()):
            return ports
    except (ValueError, KeyError, TypeError):
        pass
    return {}


def link_readings(client, ids):
    # dev_info includes network addresses below the table. Forward only port columns.
    cmd = "for i in " + " ".join(map(str, ids)) + r"""; do (
        table=$(timeout 5s hccn_tool -g -dev_info -i "$i" 2>/dev/null |
            awk -F'|' '$2 ~ /^ *[01] *$/ && $3 ~ /^ *[0-9] *$/ {
                gsub(/ /,""); if ($6=="UP" || $6=="DOWN") print $2,$3,$6,$4,$5,$7
            }')
        for d in 0 1; do for p in 0 1 2 3 4 5 6 7 8 9; do
            row=$(printf '%s\n' "$table" | awk -v d="$d" -v p="$p" '$1==d && $2==p && NF>=3 {print;exit}')
            if [ -n "$row" ]; then
                printf 'INFO %s %s\n' "$i" "$row"
                set -- $row
                val=$3
            elif [ "$p" = 9 ]; then continue
            elif out=$(timeout 2s hccn_tool -g -link -i "$i" -u "$d" -p "$p" 2>/dev/null); then
                case "$out" in
                    *"link status: UP") val=UP ;;
                    *"link status: DOWN") val=DOWN ;;
                    *) continue ;;
                esac
            else continue
            fi
            printf 'PORT %s %s %s %s\n' "$i" "$d" "$p" "$val"
            if [ "$val" = UP ] && [ -n "$row" ]; then
                timeout 2s hccn_tool -g -speed -i "$i" -u "$d" -p "$p" 2>/dev/null |
                    awk -F'|' '$2 ~ /^ *[0-7] *$/ {
                        gsub(/ /,""); print "SPEED",$2,$3,$4,$5,$7,$6
                    }'
            fi
        done; done
    ) & done; wait"""
    raw = read(client, cmd, 50)
    info = {i: {} for i in ids}
    for line in raw.splitlines():
        m = re.fullmatch(r"INFO ([0-7]) ([01]) (\d) (UP|DOWN) (\d+) (UB|ETH) (Electrical|Optical)", line)
        if m and int(m[1]) in info:
            info[int(m[1])][m[2]+"/"+m[3]] = dict(status=m[4], capacity=int(m[5]), kind=m[6], media=m[7])
        m = re.fullmatch(r"SPEED ([0-7]) ([01]) (\d) (\d+)G (X\d+)(?: (X\d+))?", line)
        if m and int(m[1]) in info:
            info[int(m[1])].setdefault(m[2]+"/"+m[3], {}).update(speed=int(m[4]), width=m[5], maxWidth=m[6])
    return parse_ports(raw, ids), info


def attach_peaks(data, host):
    """Merge saved load-test maxima only for matching UB links. Never start traffic."""
    key = f"{host['ip']}_{host.get('port') or 22}"
    if not re.fullmatch(r"[0-9.]+_[0-9]+", key):
        return
    path = Path.home() / ".npu-detect" / "ub-peaks" / (key + ".json")
    try:
        record = json.loads(path.read_text(encoding="utf-8-sig"))
        if (record["host"] != key or record["method"] != "peak_bw_200ms"
                or any(record[k] != data[k] for k in ("model", "chip", "board"))
                or (data["model"] == OEM_MODEL and record.get("boardIds") != [c["boardId"] for c in data["cards"]])
                or not isinstance(record["ports"], dict)):
            return
        stamp = datetime.fromisoformat(record["finished"])
        if stamp.tzinfo is None:
            return
    except (OSError, ValueError, KeyError, TypeError):
        return
    for card in data["cards"]:
        for name, link in card["links"].items():
            saved = record["ports"].get(f"{card['id']}:{name}")
            if (not isinstance(saved, dict) or link.get("status") != "UP" or link.get("kind") != "UB"
                    or not link.get("speed") or link["speed"] != saved.get("speed")):
                continue
            if name in ("0/0", "1/0"):
                if card.get("hostLink") != "UB":
                    continue
            elif (not re.fullmatch(r"1/[1-7]", name) or not saved.get("peer")
                  or saved["peer"] != card.get("peers", {}).get(name)):
                continue
            for direction in ("TX", "RX"):
                value = saved.get(direction)
                if type(value) in (float, int) and 0 <= value < 1e6:
                    link["peak" + direction] = value
                    data["peakTime"] = stamp.isoformat(timespec="seconds")


OEM_MODEL = "OEM（整机型号未填）"


def verified_boards(client, chip):
    # Check each card, not just board 0. Never infer the chassis model.
    expected = {"Ascend950DT": {"0x31"}, "Ascend950PR": {"0x0a", "0x0d"}}.get(chip)
    ids = []
    if not expected:
        return False
    for i in range(8):
        raw = read(client, f"npu-smi info -t board -i {i} 2>/dev/null | "
                   "grep -E 'Chip Name|Board ID'")
        values = dict(re.findall(r"(?m)^[ \t]*(Main Board ID|Board ID|Chip Name)\s*:\s*(\S+)", raw))
        if (values.get("Chip Name") != chip or values.get("Board ID", "").lower() not in expected
                or values.get("Main Board ID", "").lower() != "0x27"):
            return False
        ids.append(values["Board ID"].lower())
    return ids


def collect_links(client, cards, processes, host=None):
    ids = sorted({int(c["id"]) for c in cards})
    if not ids or len(ids) > 8 or ids[-1] > 7 or ids[0] < 0:
        return {"error": "当前组件支持 Atlas 850E 的 NPU 0–7。"}
    board = read(client, "cat /sys/class/dmi/id/product_name 2>/dev/null; "
                 f"npu-smi info -t board -i {ids[0]} 2>/dev/null | grep -E 'Chip Name|Main Board ID'")
    product = board.splitlines()[0].strip() if board else ""
    chip = re.search(r"Chip Name\s*:\s*(\S+)", board)
    main = re.search(r"Main Board ID\s*:\s*(\S+)", board)
    oem = bool(host and host.get("verify_oem") and product == "To Be Filled By O.E.M.")
    if not ((product == "Atlas 850E" or oem) and main and main[1].lower() == "0x27"
            and chip and chip[1] in SUPPORTED
            and len(cards) == 8 and all(c.get("name") == chip[1] for c in cards)):
        return {"error": "无法匹配 Atlas 850E / 950DT 或 950PR / 0x27 端口布局。请核对机型及 npu-smi 查询权限。"}
    if oem:
        board_ids = verified_boards(client, chip[1])
        if ids != list(range(8)) or not board_ids:
            return {"error": "OEM 逐卡核验失败，未确认八卡主板、板卡和芯片。"}
        product = OEM_MODEL
    ports, readings = link_readings(client, ids)
    numa = {}
    try:
        topology = host_topology(client, ids, chip[1], numa=numa)
    except (OSError, TimeoutError):
        topology = {}
    if oem and any(topology.get(i, {}).get("hostLink") != "UB"
                   or len(topology[i].get("peers", {})) != 7 for i in ids):
        return {"error": "OEM 主机 UB 或 28 对双向 Mesh 映射不完整。"}
    rows = []
    for card in sorted(cards, key=lambda item: item["id"]):
        i = card["id"]
        idle = card["is_idle"] and not processes.get(i)
        state = "idle" if idle else "busy" if processes.get(i) else "other"
        codes = []
        if card["health"] in ("Warning", "Critical"):
            report = read(client, f"npu-smi info -t health -i {i}")
            codes = re.findall(r"(?m)^\s*Error Code\s*:\s*([^\r\n]+)", report)
            codes = " ".join(codes).split()
        rows.append({"id": i, "errors": codes, "occupied": bool(processes.get(i)), "ports": ports[i], "links": readings[i], **topology.get(i, {}),
                     "state": state, "util": card["util_percent"],
                     "free": card["hbm_free_percent"], "health": card["health"]})
    data = {"model": product, "chip": chip[1], "board": main[1], "cards": rows,
            "finished": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    if oem:
        for card in rows:
            card["boardId"] = board_ids[card["id"]]
    if numa:
        data["numa"] = numa
    if host:
        attach_peaks(data, host)
    return data
