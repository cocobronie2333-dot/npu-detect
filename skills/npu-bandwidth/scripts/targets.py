"""Shared SSH and topology helpers for the npu-detect project."""

from contextlib import contextmanager
from ipaddress import IPv4Address
import json
import socket

import paramiko
import ub_links


def configured_hosts(monitor, offline=False):
    # Older npu-detect versions do not keep SSH port, source_ip or host alias.
    payload = json.loads(monitor.CONFIG_FILE.read_text(encoding="utf-8-sig"))
    if offline:
        # Historical reports only need the target identity, not a private key.
        hosts = [
            {"ip": str(IPv4Address(raw["ip"].strip()))} for raw in payload["hosts"]
        ]
    else:
        hosts = monitor.validate_hosts(payload)
    for host, raw in zip(hosts, payload["hosts"], strict=True):
        port = raw.get("port", 22)
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError("无效的 SSH 端口。")
        source = raw.get("source_ip", "").strip()
        host.update(
            port=port,
            name=raw.get("name", "").strip(),
            source_ip=str(IPv4Address(source)) if source else "",
        )
    return hosts


def label(host):
    return {k: host[k] for k in ("ip", "name", "category", "port")}


@contextmanager
def connection(monitor, host):
    timeout = monitor.SSH_CONNECT_TIMEOUT_SECONDS
    source = (host["source_ip"], 0) if host.get("source_ip") else None
    addr = (host["ip"], host.get("port", 22))
    with (
        socket.create_connection(addr, timeout, source) as sock,
        paramiko.SSHClient() as client,
    ):
        client.load_system_host_keys()
        client.connect(
            host["ip"],
            port=addr[1],
            sock=sock,
            username=host["username"],
            password=host.get("password") or None,
            key_filename=str(monitor.resolve_key_path(host["key_path"]))
            if host.get("key_path")
            else None,
            allow_agent=False,
            look_for_keys=False,
            timeout=timeout,
            auth_timeout=15,
            banner_timeout=15,
        )
        yield client


def scan_host(monitor, host):
    with connection(monitor, host) as client:
        output = ub_links.read(client, "npu-smi info", 15)
        cards = monitor.parse_npu_smi(output)
        if not cards:
            raise RuntimeError("npu-smi 未返回设备信息，请检查登录账号的查询权限。")
        processes = monitor.parse_npu_processes(output)
        return ub_links.collect_links(client, cards, processes, host)
