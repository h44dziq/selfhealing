#!/usr/bin/env python3
"""Tes fitur intermediate: baseline adaptif, anomali tak dikenal, prediksi
tren, knowledge SQLite, dan rencana chaos. Tanpa Containerlab/Docker.

Jalankan: python3 -m unittest test_agent_intermediate -v
"""
import copy
import os
import tempfile
import unittest

import agent
import chaos

CFG = {
    "interval_s": 2, "verify_cycles": 4, "max_attempts": 3,
    "approval_wait_s": 15, "restore_cycles": 15,
    "latency_threshold_ms": 100, "pps_flood_threshold": 20,
    "auto": {"RAISE_COST", "RESTORE_COST", "RATE_LIMIT_IP", "RATE_LIMIT_SUBNET"},
    "manual": {"BLOCK_IP", "SET_OSPF_TIMER"},
    "gemini_model": "test",
}
NORMAL = {
    "link_latency_ms": 0.2, "link_loss_pct": 0,
    "e2e_latency_ms": 0.3, "e2e_loss_pct": 0,
    "pps_r1_eth1": 0.0, "pps_r1_eth4": 0.0, "pps_r1_eth5": 0.0,
    "pps_r3_eth1": 0.0, "source_ips": ["10.0.1.2"],
}
ROUTERS = {"r1": {"routes": {"10.0.2.2": {"nexthop": "10.0.13.2", "iface": "eth2"}}}}


def metrics(**overrides):
    m = copy.deepcopy(NORMAL)
    m.update(overrides)
    return m


class IntermediateTest(unittest.TestCase):
    def setUp(self):
        agent.ACTIVE_INCIDENTS.clear()
        agent.ACTIVE_ACTIONS.clear()
        agent.INCIDENTS.clear()
        agent.INCIDENT_SEQ = 0
        agent.LINK_DOWN_STREAK = 0
        agent.LINK_LATENCY_HISTORY.clear()
        for base in agent.BASELINES.values():
            base.mean, base.var, base.samples = None, 0.0, 0
        self.executed = []
        agent.append_event = lambda *a, **k: None
        agent.ai_worker = lambda *a, **k: None
        agent.ospf_timers = lambda r, i: (1, 4)
        agent.neighbor_full = lambda r, a: True
        agent.handle_approvals = lambda cfg: None
        agent.undo_old_actions = lambda m, cfg=None: None
        agent.ensure_approval = lambda *a, **k: {}
        agent.KNOWLEDGE_ENABLED = False

        def fake_execute(action, params, incident=None, source="rule"):
            self.executed.append(action)
            incident["aksi"] = action
            incident["params"] = params
            incident["action_applied"] = True
            incident["verify_cycles"] = 0
            agent.ACTIVE_ACTIONS.append({
                "action": action, "params": params,
                "incident_id": incident["id"], "persistent": False,
            })
            return True

        agent.execute_action = fake_execute

    def cycle(self, m, path="utama (r1-r3)"):
        return agent.handle_cycle(m, ROUTERS, path, CFG)

    def learn_baseline(self, cycles=15):
        for _ in range(cycles):
            self.cycle(metrics())
        self.assertEqual(agent.ACTIVE_INCIDENTS, {})

    def test_baseline_belajar_dan_tidak_alarm_palsu(self):
        self.learn_baseline()
        base = agent.BASELINES["e2e_latency_ms"]
        self.assertGreaterEqual(base.samples, 10)
        self.assertAlmostEqual(base.mean, 0.3, places=1)
        # Ramai wajar sedikit di atas baseline: bukan anomali.
        self.cycle(metrics(e2e_latency_ms=2.0, pps_r3_eth1=3.0))
        self.assertEqual(agent.ACTIVE_INCIDENTS, {})

    def test_anomali_tak_dikenal_minta_approval_bukan_nekat(self):
        self.learn_baseline()
        # Loss besar padahal link hidup dan tidak ada flood: pola tak dikenal.
        self.cycle(metrics(e2e_loss_pct=40, e2e_latency_ms=80.0))
        self.assertIn("UNKNOWN_ANOMALY", agent.ACTIVE_INCIDENTS)
        inc = agent.ACTIVE_INCIDENTS["UNKNOWN_ANOMALY"]
        self.assertEqual(inc["status"], "MENUNGGU_APPROVAL")
        self.assertEqual(self.executed, [])  # tidak ada aksi nekat

    def test_anomali_yang_sudah_dijelaskan_tidak_dobel(self):
        self.learn_baseline()
        # Latensi e2e tinggi karena link lambat: cukup satu insiden SLOW_LINK.
        self.cycle(metrics(link_latency_ms=500.0, e2e_latency_ms=500.0))
        self.assertEqual(set(agent.ACTIVE_INCIDENTS), {"SLOW_LINK"})

    def test_prediksi_tren_aksi_sebelum_ambang(self):
        self.learn_baseline()
        for latency in (40, 55, 70, 85):
            self.cycle(metrics(link_latency_ms=float(latency),
                               e2e_latency_ms=float(latency)))
            if "SLOW_LINK" in agent.ACTIVE_INCIDENTS:
                break
        self.assertIn("SLOW_LINK", agent.ACTIVE_INCIDENTS)
        inc = agent.ACTIVE_INCIDENTS["SLOW_LINK"]
        self.assertIn("prediksi", inc["penyebab"])
        self.assertIn("RAISE_COST", self.executed)
        # Aksi diambil sebelum latensi menembus 100ms.
        self.assertLess(agent.LINK_LATENCY_HISTORY[-1], 100)

    def test_knowledge_sqlite_menyimpan_histori(self):
        with tempfile.TemporaryDirectory() as tmp:
            agent.KNOWLEDGE_DB = os.path.join(tmp, "knowledge.db")
            agent.KNOWLEDGE_ENABLED = True
            agent._knowledge_ready = False
            self.cycle(metrics(link_latency_ms=500.0, e2e_latency_ms=500.0))
            summary = agent.knowledge_summary()
            self.assertTrue(summary["enabled"])
            self.assertGreaterEqual(summary["metric_samples"], 1)
            self.assertEqual(summary["incidents_total"], 1)
            agent.KNOWLEDGE_ENABLED = False
            agent._knowledge_ready = False

    def test_rencana_chaos_deterministik_dan_bebas_konflik(self):
        first = chaos.plan(42, 3)
        self.assertEqual(first, chaos.plan(42, 3))
        chosen = [fault for fault, _ in first]
        self.assertEqual(len(chosen), 3)
        for fault in chosen:
            for other in chosen:
                if fault != other:
                    self.assertNotIn(other, chaos.CONFLICTS[fault])


if __name__ == "__main__":
    unittest.main()
