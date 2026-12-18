#!/usr/bin/env python3
"""Tes fitur Tahap 1 + Tahap 2: ambang dari config, banjir pc3/pc4 + protokol,
pemantauan jalur cadangan, hysteresis, cooldown anti-flap, rekonsiliasi aksi
setelah restart, lock single-instance, approval aman race, knowledge action
stats, ID unik lintas restart, dan validasi AI yang lebih ketat.

Tanpa Containerlab/Docker. Jalankan: python3 -m unittest test_agent_stage2 -v
"""
import copy
import json
import os
import tempfile
import time
import unittest

import agent

# Simpan fungsi asli pada saat import (sebelum modul tes lain men-stub).
REAL_HANDLE_APPROVALS = agent.handle_approvals
REAL_SET_COST = agent.set_cost
REAL_ACTION_EFFECT = agent.action_effect_active
REAL_UNDO_OLD_ACTIONS = agent.undo_old_actions
REAL_REMOVE_ACTION = agent.remove_action

CFG = {
    "interval_s": 2,
    "verify_cycles": 4,
    "max_attempts": 3,
    "approval_wait_s": 15,
    "restore_cycles": 15,
    "latency_threshold_ms": 100,
    "backup_latency_threshold_ms": 100,
    "pps_flood_threshold": 20,
    "hysteresis_pct": 20,
    "cooldown_cycles": 10,
    "action_ttl_cycles": 900,
    "auto": {"RAISE_COST", "RESTORE_COST", "RATE_LIMIT_IP", "RATE_LIMIT_SUBNET"},
    "manual": {"BLOCK_IP", "SET_OSPF_TIMER"},
    "gemini_model": "test",
}

NORMAL = {
    "link_latency_ms": 0.2,
    "link_loss_pct": 0,
    "e2e_latency_ms": 0.3,
    "e2e_loss_pct": 0,
    "backup1_latency_ms": 0.5,
    "backup1_loss_pct": 0,
    "backup2_latency_ms": 0.5,
    "backup2_loss_pct": 0,
    "pps_r1_eth1": 0.0,
    "pps_r1_eth4": 0.0,
    "pps_r1_eth5": 0.0,
    "pps_r1_icmp": 0.0,
    "pps_r1_tcp": 0.0,
    "pps_r1_udp": 0.0,
    "pps_r3_eth1": 0.0,
    "source_ips": ["10.0.1.2"],
}

ROUTERS_MAIN = {"r1": {"routes": {"10.0.2.2": {"nexthop": "10.0.13.2", "iface": "eth2"}}}}


def metrics(**overrides):
    m = copy.deepcopy(NORMAL)
    m.update(overrides)
    return m


class Stage2Test(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._orig_paths = {
            "RUNTIME_FILE": agent.RUNTIME_FILE,
            "APPROVALS_FILE": agent.APPROVALS_FILE,
            "LOCK_FILE": agent.LOCK_FILE,
            "KNOWLEDGE_DB": agent.KNOWLEDGE_DB,
            "EVENTS_FILE": agent.EVENTS_FILE,
        }
        for name, path in (
            ("RUNTIME_FILE", "agent_runtime.json"),
            ("APPROVALS_FILE", "approvals.json"),
            ("EVENTS_FILE", "agent_events.jsonl"),
        ):
            setattr(agent, name, os.path.join(self._tmp.name, path))
        self.addCleanup(self._restore_globals)

        agent.ACTIVE_INCIDENTS.clear()
        agent.ACTIVE_ACTIONS.clear()
        agent.INCIDENTS.clear()
        agent.INCIDENT_SEQ = 0
        agent.LINK_DOWN_STREAK = 0
        agent.LINK_LATENCY_HISTORY.clear()
        agent.ACTION_COOLDOWN.clear()
        agent.RULE_IP_CACHE.pop("cost_action", None)
        agent.KNOWLEDGE_ENABLED = False
        agent._knowledge_ready = False
        for base in agent.BASELINES.values():
            base.mean, base.var, base.samples = None, 0.0, 0

        self.events = []
        self.executed = []
        agent.append_event = lambda event, message, severity="info", action=None, incident_id=None: (
            self.events.append((event, message, incident_id))
        )
        agent.ai_worker = lambda *a, **k: None
        agent.ospf_timers = lambda r, i: (1, 4)
        agent.neighbor_full = lambda r, a: True
        agent.handle_approvals = lambda cfg: None
        agent.undo_old_actions = lambda m, cfg=None: None
        agent.pending_approval_for = lambda inc: None
        agent.ensure_approval = lambda inc, action, params, wait_s: {"id": inc["id"]}
        agent._iface_exists = lambda router, iface: True
        agent.set_cost = REAL_SET_COST
        agent.action_effect_active = REAL_ACTION_EFFECT

        def fake_execute(action, params, incident=None, source="rule"):
            self.executed.append((action, params, incident["id"] if incident else None))
            if incident is not None:
                incident["aksi"] = action
                incident["params"] = params
                incident["action_applied"] = True
                incident["verify_cycles"] = 0
                agent.ACTIVE_ACTIONS.append({
                    "action": action,
                    "params": params,
                    "incident_id": incident["id"],
                    "incident_key": incident.get("key"),
                    "persistent": action == "SET_OSPF_TIMER",
                    "normal_cycles": 0,
                    "installed_at": time.time(),
                })
            return True

        agent.execute_action = fake_execute

    def _restore_globals(self):
        for name, value in self._orig_paths.items():
            setattr(agent, name, value)
        agent.KNOWLEDGE_ENABLED = False
        agent._knowledge_ready = False
        agent.ACTIVE_INCIDENTS.clear()
        agent.ACTIVE_ACTIONS.clear()
        agent.INCIDENTS.clear()
        agent.ACTION_COOLDOWN.clear()
        agent.RULE_IP_CACHE.pop("cost_action", None)
        agent.handle_approvals = REAL_HANDLE_APPROVALS
        agent.set_cost = REAL_SET_COST
        agent.action_effect_active = REAL_ACTION_EFFECT
        agent.undo_old_actions = REAL_UNDO_OLD_ACTIONS
        agent.remove_action = REAL_REMOVE_ACTION

    def cycle(self, m, routers=ROUTERS_MAIN, path="utama (r1-r3)", cfg=CFG):
        return agent.handle_cycle(m, routers, path, cfg)

    # ------------------------------------------------------------ Tahap 1
    def test_ambang_dari_config_dipakai_bukan_konstanta(self):
        m = metrics(link_latency_ms=80.0, e2e_latency_ms=80.0)
        self.assertEqual(agent.detect_issues(m, ROUTERS_MAIN, CFG), [])
        issues = {k for k, _ in agent.detect_issues(m, ROUTERS_MAIN, dict(CFG, latency_threshold_ms=50))}
        self.assertIn("SLOW_LINK", issues)

        flooded = metrics(pps_r1_eth1=50.0, pps_r3_eth1=50.0)
        self.assertIn("FLOOD_IP", {k for k, _ in agent.detect_issues(flooded, ROUTERS_MAIN, CFG)})
        self.assertNotIn(
            "FLOOD_IP",
            {k for k, _ in agent.detect_issues(flooded, ROUTERS_MAIN, dict(CFG, pps_flood_threshold=100))},
        )

    def test_raise_cost_transaksional_tidak_setengah_jadi(self):
        calls = []

        def fake_set(router, cost, iface="eth2"):
            calls.append((router, cost))
            return not (router == "r3" and cost == agent.COST_HIGH)

        agent.set_cost = fake_set
        ok = agent.raise_cost({"routers": ["r1", "r3"], "interface": "eth2", "cost": 100})
        self.assertFalse(ok)
        self.assertEqual(calls, [("r1", 100), ("r3", 100), ("r1", 1)])
        self.assertNotIn("cost_action", agent.RULE_IP_CACHE)

    def test_approval_untuk_saran_ai_manual_dieksekusi(self):
        now = time.time()
        inc = {
            "id": "INC-0001", "key": "FLOOD_IP", "jenis": "FLOOD_IP", "penyebab": "banjir",
            "aksi": "RATE_LIMIT_IP", "params": {"ip": "10.0.1.2", "protocol": "icmp"},
            "manual": False, "approved_by": None, "status": "MENUNGGU_APPROVAL",
            "created_ts": now, "waktu": agent.iso(now), "mttr": None,
            "verify_cycles": 0, "attempts": 0, "action_applied": True,
            "ai_recommendation": {"action": "BLOCK_IP", "params": {"ip": "10.0.1.2"}},
            "ai_source": "llm", "baseline_e2e_ms": 0.3, "baseline_pps": 0,
            "verify_failed_reported": False, "attack_pps": 50, "active_path": "utama",
        }
        agent.INCIDENTS.append(inc)
        agent.ACTIVE_INCIDENTS["FLOOD_IP"] = inc
        with open(agent.APPROVALS_FILE, "w") as f:
            json.dump({"approvals": [{
                "id": "INC-0001", "incident_id": "INC-0001", "action": "BLOCK_IP",
                "params": {"ip": "10.0.1.2"}, "status": "approved", "executed": False,
                "created_at": now, "expires_at": now + 30,
            }]}, f)
        agent.handle_approvals = REAL_HANDLE_APPROVALS
        agent.handle_approvals(CFG)
        self.assertEqual([e[0] for e in self.executed], ["BLOCK_IP"])
        with open(agent.APPROVALS_FILE) as f:
            item = json.load(f)["approvals"][0]
        self.assertTrue(item["executed"])
        self.assertEqual(inc["approved_by"], "dashboard")
        self.assertEqual(inc["status"], "MEMINDAH")
        self.assertFalse(os.path.exists(agent.APPROVALS_FILE + ".lock"))

    def test_approval_kedaluwarsa_tidak_dieksekusi(self):
        now = time.time()
        inc = {
            "id": "INC-0002", "key": "TIMER_MISMATCH", "jenis": "TIMER_MISMATCH",
            "penyebab": "timer", "aksi": "SET_OSPF_TIMER", "params": {},
            "manual": True, "approved_by": None, "status": "MENUNGGU_APPROVAL",
            "created_ts": now, "waktu": agent.iso(now), "mttr": None,
            "verify_cycles": 0, "attempts": 0, "action_applied": False,
            "ai_recommendation": None,
        }
        agent.INCIDENTS.append(inc)
        agent.ACTIVE_INCIDENTS["TIMER_MISMATCH"] = inc
        with open(agent.APPROVALS_FILE, "w") as f:
            json.dump({"approvals": [{
                "id": "INC-0002", "incident_id": "INC-0002", "action": "SET_OSPF_TIMER",
                "params": {}, "status": "approved", "executed": False,
                "created_at": now - 60, "expires_at": now - 1,
            }]}, f)
        agent.handle_approvals = REAL_HANDLE_APPROVALS
        agent.handle_approvals(CFG)
        self.assertEqual(self.executed, [])
        self.assertEqual(inc["status"], "EXPIRED")
        with open(agent.APPROVALS_FILE) as f:
            self.assertEqual(json.load(f)["approvals"][0]["status"], "expired")

    def test_validasi_ai_lebih_ketat(self):
        ok, reason = agent.validate_ai_action(
            "RAISE_COST", {"routers": ["r9"], "interface": "eth2", "cost": 100}, ["10.0.1.2"])
        self.assertFalse(ok)
        self.assertIn("router", reason)
        ok, _ = agent.validate_ai_action("RATE_LIMIT_SUBNET", {"cidr": "10.0.0.0/8"}, ["10.0.1.2"])
        self.assertFalse(ok)
        ok, _ = agent.validate_ai_action(
            "RATE_LIMIT_IP", {"ip": "10.0.1.2", "protocol": "gre"}, ["10.0.1.2"])
        self.assertFalse(ok)
        ok, params = agent.validate_ai_action(
            "RATE_LIMIT_IP", {"ip": "10.0.1.2", "protocol": "UDP"}, ["10.0.1.2"])
        self.assertTrue(ok)
        self.assertEqual(params, {"ip": "10.0.1.2", "protocol": "udp"})
        ok, _ = agent.validate_ai_action(
            "SET_OSPF_TIMER", {"router": "r9", "interface": "eth3", "hello": 1, "dead": 4}, ["10.0.1.2"])
        self.assertFalse(ok)

    def test_id_insiden_tidak_bentrok_setelah_restart(self):
        agent.KNOWLEDGE_DB = os.path.join(self._tmp.name, "k.db")
        agent.KNOWLEDGE_ENABLED = True
        agent._knowledge_ready = False
        agent.knowledge_record_incident({
            "id": "INC-0007", "jenis": "SLOW_LINK", "penyebab": "x", "aksi": "RAISE_COST",
            "status": "TERPULIH", "mttr": 5.0, "created_ts": time.time() - 20,
        })
        agent.INCIDENTS.clear()
        agent.INCIDENT_SEQ = 0
        self.assertEqual(agent.new_incident_id(), "INC-0008")
        agent.knowledge_load_incidents()
        self.assertEqual([i["id"] for i in agent.INCIDENTS], ["INC-0007"])
        self.assertEqual(agent.INCIDENTS[0]["status"], "TERPULIH")

    # ------------------------------------------------------------ Tahap 2
    def test_banjir_pc3_protokol_udp(self):
        m = metrics(pps_r1_eth4=60.0, pps_r3_eth1=60.0, pps_r1_udp=55.0,
                    source_ips=["10.0.4.2"])
        issues = dict(agent.detect_issues(m, ROUTERS_MAIN, CFG))
        info = issues["FLOOD_IP"]
        self.assertEqual(info["params"]["ip"], "10.0.4.2")
        self.assertEqual(info["params"]["protocol"], "udp")
        self.assertEqual(info["params"]["host"], "pc3")
        self.assertEqual(info["params"]["iface"], "eth4")
        self.assertIn("pc3", info["penyebab"])
        spec = agent.ip_rule_spec("10.0.4.2", "udp")
        self.assertIn("udp", spec)
        self.assertIn("ddos-10-0-4-2-udp", spec)
        self.assertIn("--syn", agent.ip_rule_spec("10.0.4.2", "tcp"))
        accept, drop = agent.subnet_rules("10.0.5.0/24", "udp")
        self.assertIn("udp", accept)
        self.assertIn("udp", drop)

    def test_banjir_subnet_pc4_pakai_subnet_host_terdeteksi(self):
        m = metrics(pps_r1_eth5=80.0, pps_r3_eth1=80.0,
                    source_ips=["10.0.5.2", "10.0.5.10", "10.0.5.11"])
        issues = dict(agent.detect_issues(m, ROUTERS_MAIN, CFG))
        info = issues["FLOOD_SUBNET"]
        self.assertEqual(info["params"]["cidr"], "10.0.5.0/24")
        self.assertEqual(info["params"]["host"], "pc4")
        self.assertEqual(info["params"]["iface"], "eth5")

    def test_jalur_cadangan_terganggu_terdeteksi_dan_pulih(self):
        self.cycle(metrics())
        self.assertNotIn("BACKUP_DEGRADED", agent.ACTIVE_INCIDENTS)
        self.cycle(metrics(backup1_latency_ms=300.0))
        self.assertIn("BACKUP_DEGRADED", agent.ACTIVE_INCIDENTS)
        inc = agent.ACTIVE_INCIDENTS["BACKUP_DEGRADED"]
        self.assertEqual(inc["aksi"], "NONE")
        self.assertEqual(self.executed, [])
        for _ in range(4):
            self.cycle(metrics())
        self.assertEqual(inc["status"], "TERPULIH")
        self.assertIsNotNone(inc["mttr"])
        self.assertNotIn("BACKUP_DEGRADED", agent.ACTIVE_INCIDENTS)

    def test_backup_path_ok_memperhitungkan_loss(self):
        self.assertFalse(agent.backup_path_ok(metrics(backup1_loss_pct=20), CFG))
        self.assertTrue(agent.backup_path_ok(metrics(), CFG))

    def test_cooldown_menahan_aksi_berulang(self):
        m = metrics(pps_r1_eth1=55.0, pps_r3_eth1=55.0)
        sig = agent.action_signature(
            "RATE_LIMIT_IP",
            {"ip": "10.0.1.2", "protocol": "icmp", "host": "pc1", "iface": "eth1"},
        )
        agent.ACTION_COOLDOWN[sig] = time.time() + 100
        self.cycle(m)
        inc = agent.ACTIVE_INCIDENTS["FLOOD_IP"]
        self.assertEqual(inc["status"], "MENUNGGU_COOLDOWN")
        self.assertEqual(self.executed, [])
        agent.ACTION_COOLDOWN[sig] = time.time() - 1
        self.cycle(m)
        self.assertEqual(inc["status"], "MEMINDAH")
        self.assertEqual([e[0] for e in self.executed], ["RATE_LIMIT_IP"])

    def test_aksi_dicabut_memicu_cooldown_untuk_insiden_baru(self):
        flood = metrics(pps_r1_eth1=55.0, pps_r3_eth1=55.0)
        self.cycle(flood)
        self.assertEqual(len(self.executed), 1)
        # Flood berhenti: undo_old_actions asli mencabut aksi setelah restore_cycles.
        agent.undo_old_actions = REAL_UNDO_OLD_ACTIONS
        device = {"installed": True}
        agent.action_effect_active = lambda a: device["installed"]
        removed = []

        def fake_remove(a):
            removed.append(a)
            device["installed"] = False
            return True

        agent.remove_action = fake_remove
        for _ in range(CFG["restore_cycles"]):
            self.cycle(metrics())
        self.assertEqual(len(removed), 1)
        self.assertIn("ACTION_REMOVED", [e[0] for e in self.events])
        self.assertNotIn("FLOOD_IP", agent.ACTIVE_INCIDENTS)
        self.assertTrue(agent.ACTION_COOLDOWN)
        # Flood datang lagi sebelum cooldown habis: tidak langsung dieksekusi.
        self.cycle(flood)
        inc = agent.ACTIVE_INCIDENTS["FLOOD_IP"]
        self.assertEqual(inc["status"], "MENUNGGU_COOLDOWN")
        self.assertEqual(len(self.executed), 1)

    def test_hysteresis_dan_ambang_pulih(self):
        self.assertAlmostEqual(agent.recovery_threshold(CFG), 80.0)
        self.assertFalse(agent.primary_link_ok(metrics(link_latency_ms=90.0), CFG))
        self.assertTrue(agent.primary_link_ok(metrics(link_latency_ms=70.0), CFG))
        self.assertFalse(agent.e2e_probes_ok(
            metrics(e2e_latency_ms=90.0), CFG, agent.recovery_threshold(CFG)))
        self.assertTrue(agent.e2e_probes_ok(
            metrics(e2e_latency_ms=70.0), CFG, agent.recovery_threshold(CFG)))
        # Semua probe pc1/pc3/pc4 harus sehat.
        self.assertFalse(agent.e2e_probes_ok(
            metrics(e2e_pc3_latency_ms=500.0, e2e_pc3_loss_pct=0), CFG, 80.0))

    def test_undo_condition_pakai_ambang_config(self):
        action = {"action": "RATE_LIMIT_IP", "params": {"ip": "10.0.1.2", "protocol": "icmp"}}
        inc = {"params": {"iface": "eth1", "host": "pc1"}, "attack_pps": 55}
        m = metrics(pps_r1_eth1=50.0, pps_r3_eth1=0.0)
        self.assertFalse(agent.undo_condition(action, m, inc, CFG))
        self.assertTrue(agent.undo_condition(action, m, inc, dict(CFG, pps_flood_threshold=100)))

    def test_rekonsiliasi_aksi_saat_restart(self):
        now = time.time()
        runtime = {"actions": [
            {"action": "RAISE_COST", "params": {"interface": "eth2", "routers": ["r1", "r3"], "cost": 100},
             "incident_id": "INC-0001", "installed_at": now, "normal_cycles": 0},
            {"action": "RATE_LIMIT_IP", "params": {"ip": "10.0.1.2", "protocol": "icmp"},
             "incident_id": "INC-0002", "installed_at": now, "normal_cycles": 0},
        ]}
        with open(agent.RUNTIME_FILE, "w") as f:
            json.dump(runtime, f)
        agent.action_effect_active = lambda a: a["action"] == "RAISE_COST"
        adopted = agent.reconcile_startup_actions()
        self.assertEqual(adopted, 1)
        self.assertEqual([a["action"] for a in agent.ACTIVE_ACTIONS], ["RAISE_COST"])
        self.assertTrue(any(e[0] == "ACTION_RECONCILED" for e in self.events))
        with open(agent.RUNTIME_FILE) as f:
            self.assertEqual([a["action"] for a in json.load(f)["actions"]], ["RAISE_COST"])

    def test_knowledge_belajar_aksi_terbaik(self):
        agent.KNOWLEDGE_DB = os.path.join(self._tmp.name, "k.db")
        agent.KNOWLEDGE_ENABLED = True
        agent._knowledge_ready = False
        agent.knowledge_record_action("FLOOD_IP", "RATE_LIMIT_IP", False)
        agent.knowledge_record_action("FLOOD_IP", "RATE_LIMIT_IP", False)
        agent.knowledge_record_action("FLOOD_IP", "BLOCK_IP", True)
        # BLOCK_IP manual -> tidak dipilih otomatis; default tetap.
        self.assertEqual(
            agent.knowledge_preferred_action("FLOOD_IP", "RATE_LIMIT_IP", CFG), "RATE_LIMIT_IP")
        # Bila diizinkan auto, aksi dengan riwayat sukses lebih baik dipilih.
        self.assertEqual(
            agent.knowledge_preferred_action("FLOOD_IP", "RATE_LIMIT_IP", dict(CFG, manual=set())),
            "BLOCK_IP",
        )
        summary = agent.knowledge_summary()
        self.assertTrue(any(
            s["action"] == "BLOCK_IP" and s["success"] == 1 for s in summary["action_stats"]))

    def test_knowledge_dipakai_saat_membuat_insiden(self):
        agent.KNOWLEDGE_DB = os.path.join(self._tmp.name, "k.db")
        agent.KNOWLEDGE_ENABLED = True
        agent._knowledge_ready = False
        agent.knowledge_record_action("FLOOD_IP", "RATE_LIMIT_IP", False)
        agent.knowledge_record_action("FLOOD_IP", "RATE_LIMIT_IP", False)
        agent.knowledge_record_action("FLOOD_IP", "BLOCK_IP", True)
        cfg_open = dict(CFG, manual=set())
        self.cycle(metrics(pps_r1_eth1=55.0, pps_r3_eth1=55.0), cfg=cfg_open)
        inc = agent.ACTIVE_INCIDENTS["FLOOD_IP"]
        self.assertEqual(inc["aksi"], "BLOCK_IP")
        self.assertEqual(self.executed[0][0], "BLOCK_IP")

    def test_single_instance_lock(self):
        agent.LOCK_FILE = os.path.join(self._tmp.name, "agent.lock")
        self.assertTrue(agent.acquire_instance_lock())
        with open(agent.LOCK_FILE) as f:
            self.assertEqual(int(f.read().strip()), os.getpid())
        self.assertFalse(agent.acquire_instance_lock())
        agent.release_instance_lock()
        self.assertFalse(os.path.exists(agent.LOCK_FILE))
        self.assertTrue(agent.acquire_instance_lock())
        agent.release_instance_lock()

    def test_gejala_hilang_sebelum_approval_menutup_insiden_dan_approval(self):
        now = time.time()
        inc = {
            "id": "INC-0009", "key": "TIMER_MISMATCH", "jenis": "TIMER_MISMATCH",
            "penyebab": "timer", "aksi": "SET_OSPF_TIMER", "params": {},
            "manual": True, "approved_by": None, "status": "MENUNGGU_APPROVAL",
            "created_ts": now, "waktu": agent.iso(now), "mttr": None,
            "verify_cycles": 0, "attempts": 0, "action_applied": False,
            "ai_recommendation": None,
        }
        agent.INCIDENTS.append(inc)
        agent.ACTIVE_INCIDENTS["TIMER_MISMATCH"] = inc
        with open(agent.APPROVALS_FILE, "w") as f:
            json.dump({"approvals": [{
                "id": "INC-0009", "incident_id": "INC-0009", "action": "SET_OSPF_TIMER",
                "params": {}, "status": "pending", "executed": False,
                "created_at": now, "expires_at": now + 30,
            }]}, f)
        agent.reconcile_incidents(set())
        self.assertNotIn("TIMER_MISMATCH", agent.ACTIVE_INCIDENTS)
        with open(agent.APPROVALS_FILE) as f:
            self.assertEqual(json.load(f)["approvals"][0]["status"], "expired")
        self.assertIn("INCIDENT_CLOSED", [e[0] for e in self.events])

    def test_approval_disetujui_tapi_insiden_sudah_pulih_tidak_dieksekusi(self):
        now = time.time()
        inc = {
            "id": "INC-0010", "key": "FLOOD_IP", "jenis": "FLOOD_IP", "penyebab": "banjir",
            "aksi": "RATE_LIMIT_IP", "params": {"ip": "10.0.1.2", "protocol": "icmp"},
            "manual": False, "approved_by": None, "status": "TERPULIH",
            "created_ts": now, "waktu": agent.iso(now), "mttr": 4.0,
            "verify_cycles": 4, "attempts": 1, "action_applied": True,
            "ai_recommendation": None,
        }
        agent.INCIDENTS.append(inc)
        agent.ACTIVE_INCIDENTS["FLOOD_IP"] = inc
        with open(agent.APPROVALS_FILE, "w") as f:
            json.dump({"approvals": [{
                "id": "INC-0010", "incident_id": "INC-0010", "action": "BLOCK_IP",
                "params": {"ip": "10.0.1.2"}, "status": "approved", "executed": False,
                "created_at": now, "expires_at": now + 30,
            }]}, f)
        agent.handle_approvals = REAL_HANDLE_APPROVALS
        agent.handle_approvals(CFG)
        self.assertEqual(self.executed, [])
        with open(agent.APPROVALS_FILE) as f:
            self.assertEqual(json.load(f)["approvals"][0]["status"], "expired")
        self.assertEqual(inc["status"], "TERPULIH")

    def test_status_link_memakai_ambang_dari_config(self):
        orig_ping, orig_cost = agent.ping_stats, agent.ospf_cost
        agent.ping_stats = lambda container, target, count, wait: (80.0, 0.0)
        agent.ospf_cost = lambda router, iface="eth2": 1
        try:
            link = agent.build_link_status(ROUTERS_MAIN, metrics(), "utama (r1-r3)",
                                           dict(CFG, latency_threshold_ms=50))
            self.assertEqual(link["r1-eth2"]["status"], "bermasalah")
            link = agent.build_link_status(ROUTERS_MAIN, metrics(), "utama (r1-r3)", CFG)
            self.assertEqual(link["r1-eth2"]["status"], "aktif")
            self.assertEqual(link["r1-eth4"]["status"], "normal")
            # Tanpa cfg: pakai default 100 ms.
            link = agent.build_link_status(ROUTERS_MAIN, metrics(), "utama (r1-r3)")
            self.assertEqual(link["r1-eth2"]["status"], "aktif")
        finally:
            agent.ping_stats, agent.ospf_cost = orig_ping, orig_cost

    def test_recent_events_ikut_di_state(self):
        now = time.time()
        with open(agent.EVENTS_FILE, "w") as f:
            for i in range(3):
                f.write(json.dumps({
                    "ts": now, "time": agent.iso(now), "event": f"E{i}",
                    "message": f"pesan {i}", "severity": "info",
                }) + "\n")
        events = agent.recent_events(2)
        self.assertEqual([e["event"] for e in events], ["E1", "E2"])
        state = agent.build_state(metrics(), ROUTERS_MAIN, {})
        self.assertEqual(len(state["events"]), 3)


if __name__ == "__main__":
    unittest.main()
