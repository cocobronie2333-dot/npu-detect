"""No SSH and no NPU needed. Run with python -B -m unittest discover -s tests."""

import copy
import io
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import pair
import pair_probe
import report
import targets


def host(n):
    return {"ip": f"192.0.2.{n + 1}", "port": 22, "name": f"server{n}", "category": "test"}


def snapshot(n, measured=False):
    cards = []
    for i in range(8):
        links = {}
        for die in (0, 1):
            for port in range(9 + die):
                eth = die == 1 and port >= 8
                up = port == 0 or die == 1 and port != 8
                speed = 200 if eth else 400
                link = dict(kind="ETH" if eth else "UB", capacity=speed, status="UP" if up else "DOWN")
                if up:
                    link.update(
                        speed=speed, width="X2" if eth else "X4", maxWidth="X2" if eth else "X4"
                    )
                links[f"{die}/{port}"] = link
        cards.append(
            dict(
                id=i,
                occupied=False,
                health="OK",
                util=0,
                free=95,
                state="idle",
                affinity="0-7",
                sockets=[0],
                hostLink="UB",
                errors=[],
                links=links,
                ports=[v["status"] for v in links.values()][:18],
                peers={f"1/{i ^ j}": [j, f"1/{i ^ j}"] for j in range(8) if j != i},
            )
        )
    data = dict(
        host=host(n),
        model="Atlas 850E",
        chip="Ascend950DT",
        board="0x27",
        cards=cards,
        finished="2025-01-01T00:00:00+00:00",
    )
    if measured:
        measure(data)
    return data


def measure(data, *args, **kwargs):
    data["bench"] = {
        k: dict(averages=[40] * 8, totals=[320] * 3, at=data["finished"]) for k in report.MODES
    }
    data.update(hostPeakTime=data["finished"], meshPeakTime=data["finished"])
    runs = []
    for c in data["cards"]:
        c["links"]["0/0"].update(peakTX=41000, peakRX=41000)
        for p, (other, q) in c["peers"].items():
            c["links"][p].update(peakTX=45000, peakRX=45000)
            runs.append(
                dict(
                    t=1700000000,
                    flows=[[c["id"], other]],
                    readings=[{f"{c['id']}:{p}": {"TX": 45000}, f"{other}:{q}": {"RX": 45000}}] * 2,
                )
            )
    return runs


def raw(mode, *args):
    if mode == "inventory":
        return [
            dict(
                ips=[["data0", f"198.51.100.{n + 1}", 24]],
                cards=[
                    dict(addr=f"203.0.113.{n * 8 + i + 1}", device="udmac0d1e3", port="1/9", active=[9])
                    for i in range(8)
                ],
            )
            for n in range(2)
        ]
    if mode == "ping":
        return [dict(host=True, cards=[True] * 8) for _ in range(2)]
    if mode == "urma":
        return [[40.0] * 8 for _ in range(2)]
    size = (1 if mode == "reduce" else 64) * 1024**2
    rows = [
        dict(
            rank=k,
            ok=True,
            first=136 if mode == "reduce" else (k + 8) % 16 + 1,
            elements=size // 4,
            bytes=size,
            iterations=1 if mode == "reduce" else 12,
            seconds=[0.035, 0.036],
        )
        for k in range(16)
    ]
    return [rows[:8], rows[8:]]


class TestWorkflow(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cache = Path(tmp.name)
        self.out = self.cache / "result.html"
        self.scan = self.enter(
            patch.object(
                report, "scan", side_effect=lambda h, m: snapshot(int(h["ip"].split(".")[-1]) - 1)
            )
        )
        self.measure = self.enter(patch.object(report, "measure", side_effect=measure))
        self.run_stage = self.enter(patch.object(pair, "execute", side_effect=raw))
        self.enter(patch.object(report, "CACHE", self.cache))
        self.enter(patch.object(pair.time, "sleep"))
        self.enter(patch.dict(sys.modules, {"npu_card_monitor": object()}))
        self.enter(patch.object(targets, "configured_hosts", return_value=[host(0), host(1)]))
        self.enter(redirect_stdout(io.StringIO()))

    def enter(self, ctx):
        result = ctx.__enter__()
        self.addCleanup(ctx.__exit__, None, None, None)
        return result

    def cli(self, *extra):
        with patch.object(sys, "argv", ["report", "--target", "1", "--out", str(self.out), *extra]):
            report.cli()
        return self.out.read_text(encoding="utf8")

    def test_physical_peaks_are_independent_of_device_rate(self):
        data = snapshot(0, measured=True)
        data["cards"][0]["links"]["0/0"].update(speed=200, width="X2")
        data["cards"][0]["links"]["1/1"]["capacity"] = 200
        rows = report.report_rows(data)
        self.assertEqual([r["cap"] for r in rows], [56, 56, 448, 448, 56, 3136])
        for i in (0, 1, 4):
            self.assertEqual(rows[i]["caps"], [56] * 8)
        self.assertEqual(rows[0]["per"][0], 41)
        self.assertEqual(rows[3]["value"], 320)
        self.assertEqual(data["cards"][0]["links"]["0/0"]["capacity"], 400)
        self.assertEqual(data["cards"][0]["links"]["0/0"]["speed"], 200)

    def test_default_and_explicit_read_modes(self):
        self.cli()
        self.assertEqual(self.measure.call_args.args[3], True)
        self.assertEqual(
            len(self.out.with_suffix(".csv").read_text(encoding="utf-8-sig").splitlines()), 57
        )
        self.cli("--offline")
        self.cli("--topology-only")
        self.cli("--resume")
        self.assertEqual(self.measure.call_count, 1)
        self.cli()
        self.assertEqual(self.measure.call_count, 2)

    def test_missing_and_changed(self):
        def one_bad(data, *args, **kwargs):
            result = measure(data)
            if self.measure.call_count == 1:
                data["cards"][1]["links"]["0/0"]["peakRX"] = 0
            return result

        self.measure.side_effect = one_bad
        self.cli()
        self.assertEqual(self.measure.call_count, 2)
        self.assertFalse(self.measure.call_args.args[3])
        cached = snapshot(0, True)
        cached["cards"][3]["links"]["1/9"]["speed"] = 100
        report.atomic_json(self.cache / (report.key(host(0)) + ".json"), cached)
        self.cli("--resume")
        self.assertEqual(self.measure.call_count, 3)

    def test_pair_and_offline(self):
        html = self.cli("--target", "2")
        self.assertEqual(self.measure.call_count, 2)
        self.assertEqual(
            [c.args[0] for c in self.run_stage.call_args_list],
            ["inventory", "ping", "reduce", "hccl", "urma"],
        )
        self.assertIn("16/16", html)
        self.assertNotIn("pairAudit", html)
        self.run_stage.reset_mock()
        self.scan.reset_mock()
        self.cli("--target", "2", "--offline")
        self.run_stage.assert_not_called()
        self.scan.assert_not_called()
        self.cli("--target", "2", "--resume")
        self.assertEqual([c.args[0] for c in self.run_stage.call_args_list], ["inventory", "ping"])

    def test_busy(self):
        busy = snapshot(1)
        busy["cards"][4]["occupied"] = True
        self.scan.side_effect = [snapshot(0), busy]
        with self.assertRaisesRegex(ValueError, "有进程"):
            self.cli("--target", "2")
        self.measure.assert_not_called()
        self.run_stage.assert_not_called()
        self.assertIn("未测试", self.out.read_text(encoding="utf8"))

    def test_duplicate(self):
        with (
            redirect_stdout(io.StringIO()),
            patch("sys.stderr", io.StringIO()),
            self.assertRaises(SystemExit),
        ):
            self.cli("--target", "server0")
        self.scan.assert_not_called()

    def test_wrong_result_is_not_success(self):
        def wrong(mode, *args):
            r = raw(mode)
            if mode == "reduce":
                r[1][4]["first"] = 135
            return r

        self.run_stage.side_effect = wrong
        with self.assertRaisesRegex(ValueError, "校验失败"):
            self.cli("--target", "2")
        self.assertIn("计算结果错误", self.out.read_text(encoding="utf8"))
        self.assertIsNone(
            pair.verified({"reduce": {"raw": raw("ping"), "at": "2025-01-01T00:00:00+00:00"}}, "reduce")
        )

    def test_network_ambiguity(self):
        nodes = raw("inventory")
        for n, node in enumerate(nodes):
            node["ips"].append(["data1", f"192.0.2.{10 + n}", 24])
        with self.assertRaises(ValueError):
            pair.select_network(copy.deepcopy(nodes), [host(0), host(1)], None)
        pair.select_network(nodes, [host(0), host(1)], ["198.51.100.1", "198.51.100.2"])
        self.assertEqual(nodes[1]["interface"], "data0")

    def test_partial_stage_retried_once(self):
        def bad(mode, *args):
            rows = raw(mode)
            if mode == "urma":
                rows[1].pop()
            return rows

        self.run_stage.side_effect = bad
        with self.assertRaisesRegex(ValueError, "未收齐"):
            self.cli("--target", "2")
        modes = [c.args[0] for c in self.run_stage.call_args_list]
        self.assertEqual(modes.count("urma"), 2)
        self.assertEqual(modes.count("reduce"), 1)
        self.run_stage.reset_mock()
        self.run_stage.side_effect = raw
        self.cli("--target", "2", "--resume")
        self.assertEqual(
            [c.args[0] for c in self.run_stage.call_args_list], ["inventory", "ping", "urma"]
        )

    def test_urma_sum_is_not_doubled(self):
        row = "BW average[MiB/s]\n  65536 10547 0.00 44000.00 0.71\n"
        node, other = raw("inventory")
        with patch.object(pair_probe, "run", return_value=row):
            vals = pair_probe.urma(dict(node=0, cards=node["cards"], other=other["cards"]))
        self.assertAlmostEqual(pair.validate("urma", [vals, vals])[0], 44000 * 2**20 / 1e9)

    def test_inventory(self):
        with patch.object(
            pair_probe,
            "run",
            return_value=(
                "| 1 | 8 | 200 | ETH | UP | Optical |\n"
                "| bond4 | 203.0.113.5 | 255.255.255.0 | 802.3ad | ethc0d1e3 |"
            ),
        ):
            self.assertEqual(pair_probe.inventory(4)["port"], "1/8")

    def test_missing_peer_and_bad_rate(self):
        self.assertIsNone(
            pair.verified(
                {"reduce": {"raw": [raw("reduce")[0]], "at": "2025-01-01T00:00:00+00:00"}}, "reduce"
            )
        )
        result = raw("urma")
        result[0][7] = float("nan")
        self.assertIsNone(
            pair.verified({"urma": {"raw": result, "at": "2025-01-01T00:00:00+00:00"}}, "urma")
        )



class NumaTests(unittest.TestCase):
    def test_two_nodes_on_same_socket(self):
        raw = ("0,1,2\n1,1,2\n2,1,3\n3,1,3\nDIST 2 10 15\nDIST 3 15 10\n"
               "NPU0 X UB UB UB UB UB UB UB 2-3\nNPU1 UB X UB UB UB UB UB UB 0,2-3\n")
        info = {}
        with patch.object(targets.ub_links, "read", return_value=raw):
            cards = targets.ub_links.host_topology(None, [0, 1], "Ascend950PR", numa=info)
        self.assertEqual(cards[0]["sockets"], [1])
        self.assertEqual(cards[0]["numaNodes"], [3])
        self.assertEqual(cards[1]["numaNodes"], [2, 3])
        self.assertEqual(info["nodes"][1], dict(id=3, cpus="2-3", sockets=[1], distance=[15, 10]))

    def test_partial_or_legacy_cpu_map(self):
        for raw in ("0,1\n1,1\n", "0,1,3\n1,1,\n", "0,1,3\n1,1,-\n"):
            with patch.object(targets.ub_links, "read", return_value=raw + "NPU0 X UB UB UB UB UB UB UB 0-1\n"):
                card = targets.ub_links.host_topology(None, [0], "Ascend950PR")[0]
            self.assertEqual(card["sockets"], [1])
            self.assertEqual(card["numaNodes"], [])

    def test_incomplete_distances(self):
        _, _, rows = targets.ub_links.cpu_topology("0,0,1\n2,0,1\nDIST 1 15 10\n")
        self.assertEqual(rows, [dict(id=1, cpus="0,2", sockets=[0])])



class BoardTests(unittest.TestCase):
    def test_oem_requires_opt_in_and_per_card_verification(self):
        u = targets.ub_links
        source = snapshot(0)
        cards = [dict(id=i, name=source["chip"], is_idle=True, health="OK",
                      util_percent=0, hbm_free_percent=96) for i in range(8)]
        header = "To Be Filled By O.E.M.\nChip Name : Ascend950DT\nMain Board ID : 0x27\n"
        board = "Board ID : 0x31\n" + header
        selected = dict(host(0), verify_oem=True)
        with patch.object(u, "read", return_value=header):
            self.assertIn("error", u.collect_links(None, cards, {}, host(0)))
        with patch.object(u, "read", side_effect=[header] + [board]*7 + [header]):
            self.assertIn("error", u.collect_links(None, cards, {}, selected))

        def topo(client, ids, chip, *, numa):
            numa["nodes"] = [{"id": 3}]
            return {c["id"]: dict(hostLink="UB", peers=c["peers"]) for c in source["cards"]}

        with (patch.object(u, "read", side_effect=[header] + [board]*8),
              patch.object(u, "link_readings", return_value=([[]]*8, [{}]*8)),
              patch.object(u, "host_topology", side_effect=topo),
              patch.object(u, "attach_peaks")):
            data = u.collect_links(None, cards, {}, selected)
        self.assertEqual(data["numa"]["nodes"], [{"id": 3}])
        self.assertEqual(data["model"], u.OEM_MODEL)
        data["host"] = host(0)
        report.check(data, selected)
        with self.assertRaises(ValueError):
            report.check(data, host(0))
        data["cards"][0]["peers"].clear()
        with self.assertRaises(ValueError):
            report.check(data, selected)

    def test_lowest_single_and_missing_sample(self):
        d = snapshot(0, True)
        d["cards"][4]["links"]["0/0"]["peakTX"] = 39000
        self.assertEqual(report.report_rows(d)[1]["value"], 39)
        del d["cards"][4]["links"]["0/0"]["peakTX"]
        self.assertIsNone(report.report_rows(d)[1]["value"])

    def test_critical_blocks_full_load(self):
        data = snapshot(0)
        data["chip"] = "Ascend950PR"
        data["cards"][0].update(health="Critical", errors=["80E3A201", "8F180215"])
        with self.assertRaises(ValueError):
            report.diagnostic_warnings(data, True)


if __name__ == "__main__":
    unittest.main()
