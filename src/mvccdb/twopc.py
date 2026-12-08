"""负责人：组员2。真实多进程、TCP JSON 消息的两阶段提交。

参与者只有在 PREPARE 记录 fsync 后才投票 YES；协调者只有 GLOBAL_COMMIT
记录 fsync 后才进入提交阶段。崩溃后依据日志重发决定。该实现保留并展示
2PC 的固有阻塞窗口，不声称能在节点长期不可用时继续提供服务。
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import socketserver
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from .wal import WAL, read_records


def rpc(port: int, request: dict[str, Any], timeout: float = 3.0) -> dict[str, Any]:
    with socket.create_connection(("127.0.0.1", port), timeout=timeout) as sock:
        sock.settimeout(timeout)
        sock.sendall((json.dumps(request, ensure_ascii=False) + "\n").encode("utf-8"))
        file = sock.makefile("rb")
        line = file.readline()
        if not line:
            raise ConnectionError("empty node response")
        return json.loads(line.decode("utf-8"))


class ParticipantNode:
    """一个参与者账户分片；状态仅从自己的 WAL 恢复。"""

    def __init__(self, node_id: str, wal_path: str | Path):
        self.node_id = node_id
        self.wal_path = Path(wal_path)
        self.balances: dict[str, int] = {}
        self.tx_updates: dict[str, list[dict[str, Any]]] = {}
        self.prepared: set[str] = set()
        self.committed: set[str] = set()
        self.aborted: set[str] = set()
        self._lock = threading.RLock()
        self._replay()
        self.wal = WAL(self.wal_path)

    def _replay(self) -> None:
        records, _, _ = read_records(self.wal_path)
        for record in records:
            txid = record.get("txid")
            kind = record["type"]
            if kind == "UPDATE":
                self.tx_updates.setdefault(txid, []).append({
                    "key": record["key"], "after": record["value"],
                    "before": record.get("data", {}).get("before"),
                })
            elif kind == "PREPARE":
                self.prepared.add(txid)
            elif kind == "COMMIT" and txid in self.prepared:
                for update in self.tx_updates.get(txid, []):
                    self.balances[update["key"]] = int(update["after"])
                self.prepared.discard(txid)
                self.committed.add(txid)
            elif kind == "ABORT":
                self.prepared.discard(txid)
                self.aborted.add(txid)

    def seed(self, balances: dict[str, int]) -> None:
        if self.balances or not balances:
            return
        txid = f"seed-{self.node_id}"
        self.prepare(txid, balances)
        self.commit(txid)

    def prepare(self, txid: str, deltas: dict[str, int]) -> bool:
        with self._lock:
            if txid in self.committed or txid in self.prepared:
                return True
            if txid in self.aborted:
                return False
            proposed = {key: self.balances.get(key, 0) + int(delta)
                        for key, delta in deltas.items()}
            if any(value < 0 for value in proposed.values()):
                self.wal.append(txid, "ABORT", sync=True,
                                data={"reason": "negative balance"})
                self.aborted.add(txid)
                return False
            self.wal.append(txid, "BEGIN", data={"deltas": deltas})
            for key, delta in deltas.items():
                self.wal.append(
                    txid, "UPDATE", key=key, value=proposed[key],
                    data={"before": self.balances.get(key, 0),
                          "delta": int(delta)})
            self.wal.append(txid, "PREPARE", sync=True,
                            data={"deltas": deltas})
            self.tx_updates[txid] = [
                {"key": key, "after": proposed[key],
                 "before": self.balances.get(key, 0)} for key in deltas]
            self.prepared.add(txid)
            return True

    def commit(self, txid: str) -> None:
        with self._lock:
            if txid in self.committed:
                return
            if txid not in self.prepared:
                raise TransactionLookupError(f"{txid} is not prepared")
            # COMMIT 先 durable，再修改可见余额；崩溃后由重放补做后者。
            self.wal.append(txid, "COMMIT", sync=True)
            for update in self.tx_updates.get(txid, []):
                self.balances[update["key"]] = int(update["after"])
            self.prepared.discard(txid)
            self.committed.add(txid)

    def abort(self, txid: str) -> None:
        with self._lock:
            if txid in self.committed:
                raise TransactionLookupError("cannot abort committed transaction")
            if txid not in self.aborted:
                self.wal.append(txid, "ABORT", sync=True)
                self.aborted.add(txid)
            self.prepared.discard(txid)

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {"node": self.node_id, "balances": dict(self.balances),
                    "prepared": sorted(self.prepared),
                    "committed_count": len(self.committed)}


class TransactionLookupError(RuntimeError):
    pass


class ParticipantHandler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        line = self.rfile.readline()
        if not line:
            return
        request = json.loads(line.decode("utf-8"))
        node: ParticipantNode = self.server.node  # type: ignore[attr-defined]
        op = request.get("op")
        try:
            if op == "ping":
                response = {"ok": True, "node": node.node_id}
            elif op == "prepare":
                vote = node.prepare(request["txid"], request["deltas"])
                response = {"ok": True, "vote": "YES" if vote else "NO"}
            elif op == "commit":
                node.commit(request["txid"])
                response = {"ok": True, "state": "COMMITTED"}
            elif op == "abort":
                node.abort(request["txid"])
                response = {"ok": True, "state": "ABORTED"}
            elif op == "status":
                response = {"ok": True, **node.status()}
            else:
                raise ValueError(f"unknown op: {op}")
        except Exception as exc:
            response = {"ok": False, "error": str(exc)}
        self.wfile.write((json.dumps(response, ensure_ascii=False) + "\n").encode("utf-8"))
        self.wfile.flush()
        marker = self.server.crash_after_prepare  # type: ignore[attr-defined]
        if (marker and op == "prepare" and response.get("vote") == "YES"):
            Path(marker).write_text(f"YES sent and PREPARE durable: {request['txid']}\n",
                                    encoding="utf-8")
            # 等父进程执行硬终止；不是优雅 shutdown。
            while True:
                time.sleep(60)


class ParticipantServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, port: int, node: ParticipantNode,
                 crash_after_prepare: str | None = None):
        super().__init__(("127.0.0.1", port), ParticipantHandler)
        self.node = node
        self.crash_after_prepare = crash_after_prepare


class NodeProcess:
    """实验用节点进程控制；kill() 在 POSIX 为 SIGKILL，Windows 为硬终止。"""

    def __init__(self, node_id: str, wal_path: str | Path,
                 initial: dict[str, int], *, crash_after_prepare: str | None = None):
        self.node_id = node_id
        self.wal_path = Path(wal_path)
        self.initial = initial
        self.crash_after_prepare = crash_after_prepare
        self.port = 0
        self.process: subprocess.Popen | None = None

    def start(self) -> None:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.port = int(sock.getsockname()[1])
        root = Path(__file__).resolve().parents[2]
        command = [sys.executable, "-m", "mvccdb.twopc", "--serve",
                   "--node", self.node_id, "--port", str(self.port),
                   "--wal", str(self.wal_path),
                   "--initial", json.dumps(self.initial)]
        if self.crash_after_prepare:
            command += ["--crash-after-prepare", self.crash_after_prepare]
        env = os.environ.copy()
        env["PYTHONPATH"] = str(root / "src") + os.pathsep + env.get("PYTHONPATH", "")
        log_path = self.wal_path.parent / f"{self.node_id}.stdout.log"
        self.wal_path.parent.mkdir(parents=True, exist_ok=True)
        self._log_handle = log_path.open("a", encoding="utf-8")
        self.process = subprocess.Popen(command, cwd=root, env=env,
                                        stdout=self._log_handle,
                                        stderr=subprocess.STDOUT)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                raise RuntimeError(f"node exited: {self.process.returncode}; see {log_path}")
            try:
                if rpc(self.port, {"op": "ping"}, timeout=0.2).get("ok"):
                    return
            except OSError:
                time.sleep(0.05)
        raise TimeoutError(f"node {self.node_id} did not start")

    def status(self) -> dict[str, Any]:
        return rpc(self.port, {"op": "status"})

    def kill(self) -> None:
        if self.process is not None and self.process.poll() is None:
            self.process.kill()
            self.process.wait(timeout=5)
        if hasattr(self, "_log_handle"):
            self._log_handle.close()

    def restart(self) -> None:
        self.crash_after_prepare = None
        self.start()


class Coordinator:
    def __init__(self, wal_path: str | Path, participants: dict[str, int]):
        self.wal_path = Path(wal_path)
        self.wal_path.parent.mkdir(parents=True, exist_ok=True)
        self.participants = participants
        self.wal = WAL(self.wal_path)

    @staticmethod
    def _wait_at_marker(marker: str | None, text: str) -> None:
        if marker is None:
            return
        Path(marker).write_text(text + "\n", encoding="utf-8")
        while True:
            time.sleep(60)

    def execute(self, plan: dict[str, dict[str, int]], *,
                txid: str | None = None, crash_point: str | None = None,
                marker: str | None = None) -> dict[str, Any]:
        txid = txid or f"2pc-{uuid.uuid4().hex[:10]}"
        self.wal.append(txid, "BEGIN", sync=True, data={"plan": plan})
        votes: dict[str, str] = {}
        for node, deltas in plan.items():
            try:
                reply = rpc(self.participants[node], {
                    "op": "prepare", "txid": txid, "deltas": deltas})
                votes[node] = reply.get("vote", "NO") if reply.get("ok") else "NO"
            except OSError:
                votes[node] = "NO"
        if crash_point == "before_decision":
            self._wait_at_marker(marker, f"all votes={votes}; no global decision")
        decision = "GLOBAL_COMMIT" if all(v == "YES" for v in votes.values()) else "GLOBAL_ABORT"
        self.wal.append(txid, decision, sync=True, data={"votes": votes})
        if crash_point == "after_decision" and decision == "GLOBAL_COMMIT":
            self._wait_at_marker(marker, "GLOBAL_COMMIT durable; no participant COMMIT sent")
        outcome = self._broadcast_decision(txid, plan, decision)
        return {"txid": txid, "decision": decision, "votes": votes,
                "delivery": outcome}

    def _broadcast_decision(self, txid: str, plan: dict[str, dict[str, int]],
                            decision: str) -> dict[str, str]:
        op = "commit" if decision == "GLOBAL_COMMIT" else "abort"
        outcome: dict[str, str] = {}
        for node in plan:
            try:
                reply = rpc(self.participants[node], {"op": op, "txid": txid})
                outcome[node] = "ACK" if reply.get("ok") else reply.get("error", "ERROR")
            except OSError as exc:
                outcome[node] = f"UNREACHABLE: {type(exc).__name__}"
        return outcome

    def recover(self) -> list[dict[str, Any]]:
        records, _, _ = read_records(self.wal_path)
        plans: dict[str, dict[str, dict[str, int]]] = {}
        decisions: dict[str, str] = {}
        for record in records:
            if record["type"] == "BEGIN" and "plan" in record.get("data", {}):
                plans[record["txid"]] = record["data"]["plan"]
            elif record["type"] in {"GLOBAL_COMMIT", "GLOBAL_ABORT"}:
                decisions[record["txid"]] = record["type"]
        recovered = []
        for txid, plan in plans.items():
            decision = decisions.get(txid)
            if decision is None:
                # 未写全局决定意味着没有任何参与者收到 COMMIT，可安全中止。
                decision = "GLOBAL_ABORT"
                self.wal.append(txid, decision, sync=True,
                                data={"reason": "coordinator recovery"})
            delivery = self._broadcast_decision(txid, plan, decision)
            recovered.append({"txid": txid, "decision": decision,
                              "delivery": delivery})
        return recovered

    def close(self) -> None:
        self.wal.close()


def serve(args: argparse.Namespace) -> None:
    node = ParticipantNode(args.node, args.wal)
    node.seed(json.loads(args.initial))
    with ParticipantServer(args.port, node, args.crash_after_prepare) as server:
        server.serve_forever()


def main() -> None:
    parser = argparse.ArgumentParser(description="2PC participant/coordinator worker")
    parser.add_argument("--serve", action="store_true")
    parser.add_argument("--node", default="N")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--wal", required=True)
    parser.add_argument("--initial", default="{}")
    parser.add_argument("--crash-after-prepare")
    parser.add_argument("--participants", help="JSON node->port map")
    parser.add_argument("--plan", help="JSON node->account->delta map")
    parser.add_argument("--txid")
    parser.add_argument("--crash-point", choices=["before_decision", "after_decision"])
    parser.add_argument("--marker")
    args = parser.parse_args()
    if args.serve:
        serve(args)
        return
    if not args.participants or not args.plan:
        parser.error("coordinator worker needs --participants and --plan")
    coordinator = Coordinator(args.wal, json.loads(args.participants))
    result = coordinator.execute(json.loads(args.plan), txid=args.txid,
                                 crash_point=args.crash_point, marker=args.marker)
    print(json.dumps(result, ensure_ascii=False))
    coordinator.close()


if __name__ == "__main__":
    main()
