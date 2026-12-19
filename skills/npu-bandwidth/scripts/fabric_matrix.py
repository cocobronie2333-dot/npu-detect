"""Offline checklist for cross-host UB and UBoE. No SSH or device operations."""
import argparse
import csv
import itertools
import math
from pathlib import Path

CARDS = tuple(map(str, range(8)))
ALL = " ".join(CARDS)
KEY = ("host_a", "host_b", "fabric", "card")
PING = ("probe_ab", "probe_ba")
BW = ("ab_GBs", "ba_GBs", "duplex_GBs")
FIELDS = KEY + PING + BW + ("participants", "reason")
STATES = {"pass", "partial", "fail", "untested", "unconfigured"}


def plan(hosts):
    for a, b in itertools.combinations(hosts, 2):
        for fabric in ("UB", "UBoE"):
            for card in (*CARDS, "parallel8"):
                yield a, b, fabric, card


def check(path, hosts):
    missing = set(plan(hosts))
    incomplete = measured = 0
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        if tuple(reader.fieldnames or ()) != FIELDS:
            raise ValueError("列名或顺序不匹配，请按生成的检查表填写")
        for row in reader:
            if None in row or None in row.values():
                raise ValueError(f"第 {reader.line_num} 行列数不匹配")
            row = {k: v.strip() for k, v in row.items()}
            key = tuple(row[k] for k in KEY)
            name = " / ".join(key)
            if key not in missing:
                raise ValueError(f"{name} 重复或不在指定范围")
            missing.remove(key)
            issues = []
            if row["card"] == "parallel8":
                if any(row[k] for k in PING):
                    raise ValueError(f"{name} 并发行不填探测结果")
                if (row["participants"] or any(row[k] for k in BW)) and sorted(row["participants"].split()) != list(CARDS):
                    raise ValueError(f"{name} 只有 8 对同窗实测才能填并发值")
            else:
                if row["participants"]:
                    raise ValueError(f"{name} 逐卡行不填并发卡号")
                for k in PING:
                    if row[k] not in STATES:
                        raise ValueError(f"{name} 缺少或无效的 {k}")
                    if row[k] != "pass":
                        issues.append(k)
            for k in BW:
                if not row[k]:
                    issues.append(k)
                    continue
                value = float(row[k])
                if not math.isfinite(value) or value < 0:
                    raise ValueError(f"{name} {k} 必须是非负有限数")
                if value == 0:
                    issues.append(k)
                measured += 1
            if issues:
                if not row["reason"]:
                    raise ValueError(f"{name} 需说明 {', '.join(issues)} 的原因")
                incomplete += 1
    if missing:
        raise ValueError(f"缺少 {len(missing)} 行，例如 {' / '.join(sorted(missing)[0])}")
    print(f"记录完整。已填带宽值 {measured} 个，有缺测或异常的行 {incomplete} 个。仅检查覆盖范围。")


def main():
    parser = argparse.ArgumentParser(
        description="生成或核对跨机 UB 与 UBoE 检查表，不运行压测。",
        epilog="按同一顺序给出不同机器代号。逐卡探测填 pass / partial / fail / "
        "untested / unconfigured。parallel8 行探测留空，有实测值时 participants "
        f"填 {ALL}。三种 GB/s 留空表示未测。非 pass、零值或缺测需填 reason。")
    parser.add_argument("hosts", nargs="+", help="两个或四个机器代号")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--out", type=Path, help="创建新 CSV，不覆盖已有文件")
    mode.add_argument("--check", type=Path, help="只读核对已填写的 CSV")
    args = parser.parse_args()
    hosts = [h.strip() for h in args.hosts]
    if (len(hosts) not in (2, 4) or len(set(hosts)) != len(hosts)
            or any(not h or h[0] in "=+-@" or not h.isprintable() for h in hosts)):
        parser.error("请提供两个或四个不同的有效机器代号")
    try:
        if args.check:
            check(args.check, hosts)
        else:
            with args.out.open("x", encoding="utf-8-sig", newline="") as stream:
                writer = csv.writer(stream)
                writer.writerow(FIELDS)
                for key in plan(hosts):
                    writer.writerow((*key, *([""] * (len(FIELDS) - len(KEY)))))
    except (ValueError, OSError, csv.Error) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
