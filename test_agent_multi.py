#!/usr/bin/env python3
"""Tes simulasi multi-insiden agent tanpa Containerlab/Docker.

Semua sentuhan ke dunia luar (docker, vtysh, file approval/event, thread AI)
diganti stub, jadi yang diuji murni logika keputusannya: masalah boleh datang
berapa pun, kapan pun, dan semuanya ditangani paralel.

Jalankan: python3 -m unittest test_agent_multi -v
"""
import copy
import unittest

import agent

CFG = {
    "interval_s": 2,
    "verify_cycles": 4,
    "max_attempts": 3,
    "approval_wait_s": 15,
    "restore_cycles": 15,
    "latency_threshold_ms": 100,
    "pps_flood_threshold": 20,
    "auto": {"RAISE_COST", "RESTORE_COST", "RATE_LIMIT_IP", "RATE_LIMIT_SUBNET"},
    "manual": {"BLOCK_IP", "SET_OSPF_TIMER"},
    "gemini_model": "test",
}

NORMAL = {
    "link_latency_ms": 0.2,
    "link_loss_pct": 0,
    "e2e_latency_ms": 0.3,
    "e2e_loss_pct": 0,
    "pps_r1_eth1": 0.0,
    "pps_r1_eth4": 0.0,
    "pps_r1_eth5": 0.0,
    "pps_r3_eth1": 0.0,
    "source_ips": ["10.0.1.2"],
}

ROUTERS_MAIN = {"r1": {"routes": {"10.0.2.2": {"nexthop": "10.0.13.2", "iface": "eth2"}}}}
ROUTERS_BACKUP = {"r1": {"routes": {"10.0.2.2": {"nexthop": "10.0.12.2", "iface": "eth3"}}}}
ROUTERS_NONE = {"r1": {"routes": {"10.0.2.2": None}}}


def metrics(**overrides):
    m = copy.deepcopy(NORMAL)
    m.update(overrides)
    return m


class MultiIncidentTest(unittest.TestCase):
    def setUp(self):
        agent.ACTIVE_INCIDENTS.clear()
        agent.ACTIVE_ACTIONS.clear()
        agent.INCIDENTS.clear()
        agent.INCIDENT_SEQ = 0
        agent.LINK_DOWN_STREAK = 0
        agent.LINK_LATENCY_HISTORY.clear()
        agent.KNOWLEDGE_ENABLED = False
        self.events = []
        self.executed = []
        self.timers = {("r1", "eth3"): (1, 4), ("r2", "eth1"): (1, 4)}
        self.neighbor_ok = True

        agent.append_event = lambda event, message, severity="info", action=None, incident_id=None: (
            self.events.append((event, incident_id))
        )
        agent.ai_worker = lambda *a, **k: None
        agent.ospf_timers = lambda router, iface: self.timers.get((router, iface))
        agent.neighbor_full = lambda router, addr: self.neighbor_ok
        agent.handle_approvals = lambda cfg: None
        agent.undo_old_actions = lambda m, cfg=None: None
        agent.pending_approval_for = lambda inc: (
            {"id": inc["id"], "action": inc["aksi"], "params": inc["params"], "expires_at": 0}
            if inc["status"] == "MENUNGGU_APPROVAL" else None
        )

        def fake_execute(action, params, incident=None, source="rule"):
            self.executed.append((action, incident["id"] if incident else None))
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
                })
            return True

        agent.execute_action = fake_execute
        # ensure_approval menyentuh file; ganti dengan no-op.
        agent.ensure_approval = lambda incident, action, params, wait_s: {"id": incident["id"]}

    def cycle(self, m, routers=ROUTERS_MAIN, path="utama (r1-r3)"):
        return agent.handle_cycle(m, routers, path, CFG)

    def test_combo_slow_flood_timer_sekaligus(self):
        """Tiga masalah datang barengan: dua auto jalan, satu menunggu approval."""
        self.timers[("r1", "eth3")] = (10, 40)
        self.neighbor_ok = False
        m = metrics(link_latency_ms=500.0, e2e_latency_ms=500.0,
                    pps_r1_eth1=55.0, pps_r3_eth1=55.0)
        issues = self.cycle(m)

        self.assertEqual({k for k, _ in issues},
                         {"TIMER_MISMATCH", "FLOOD_IP", "SLOW_LINK"})
        self.assertEqual(set(agent.ACTIVE_INCIDENTS),
                         {"TIMER_MISMATCH", "FLOOD_IP", "SLOW_LINK"})
        # Aksi auto dua-duanya dieksekusi di siklus yang sama, tidak antre.
        self.assertEqual({a for a, _ in self.executed},
                         {"RATE_LIMIT_IP", "RAISE_COST"})
        self.assertEqual(agent.ACTIVE_INCIDENTS["TIMER_MISMATCH"]["status"],
                         "MENUNGGU_APPROVAL")

        # Siklus berikutnya gejala sama: tidak ada insiden/aksi dobel.
        self.cycle(m)
        self.assertEqual(len(agent.INCIDENTS), 3)
        self.assertEqual(len(self.executed), 2)

    def test_timer_expired_tidak_memblokir_flood(self):
        """Regresi kejadian nyata: sisa case 6 membekukan penanganan lain."""
        self.timers[("r1", "eth3")] = (10, 40)
        self.neighbor_ok = False
        self.cycle(metrics())
        timer = agent.ACTIVE_INCIDENTS["TIMER_MISMATCH"]
        timer["status"] = "EXPIRED"  # approval tidak diklik 15 detik

        # Flood datang setelahnya: tetap terdeteksi dan ditangani.
        self.cycle(metrics(pps_r1_eth1=55.0, pps_r3_eth1=55.0))
        self.assertIn("FLOOD_IP", agent.ACTIVE_INCIDENTS)
        self.assertIn("RATE_LIMIT_IP", {a for a, _ in self.executed})
        # Timer yang expired tidak dibuat ulang tiap siklus (anti spam approval).
        self.assertEqual(
            len([i for i in agent.INCIDENTS if i["jenis"] == "TIMER_MISMATCH"]), 1)

    def test_link_down_dan_flood_paralel_lalu_sembuh_sendiri_sendiri(self):
        down_flood = metrics(link_latency_ms=None, link_loss_pct=100,
                             e2e_latency_ms=0.4,
                             pps_r1_eth1=55.0, pps_r3_eth1=55.0)
        self.cycle(down_flood, ROUTERS_BACKUP, "cadangan (r1-r2-r3)")
        self.cycle(down_flood, ROUTERS_BACKUP, "cadangan (r1-r2-r3)")
        self.assertEqual(set(agent.ACTIVE_INCIDENTS), {"LINK_DOWN", "FLOOD_IP"})

        # Rate-limit bekerja (pps ke server turun), flood di ingress masih ada.
        mitigated = metrics(link_latency_ms=None, link_loss_pct=100,
                            e2e_latency_ms=0.4,
                            pps_r1_eth1=55.0, pps_r3_eth1=5.0)
        for _ in range(5):
            self.cycle(mitigated, ROUTERS_BACKUP, "cadangan (r1-r2-r3)")
        self.assertEqual(agent.ACTIVE_INCIDENTS["FLOOD_IP"]["status"], "TERPULIH")
        self.assertEqual(agent.ACTIVE_INCIDENTS["LINK_DOWN"]["status"], "TERPULIH")
        self.assertIsNotNone(agent.ACTIVE_INCIDENTS["LINK_DOWN"]["mttr"])

        # Semua gejala hilang + aksi dicabut -> insiden ditutup, daftar bersih.
        agent.ACTIVE_ACTIONS.clear()
        self.cycle(metrics())
        self.assertEqual(agent.ACTIVE_INCIDENTS, {})

    def test_masalah_menyusul_di_tengah_penanganan(self):
        self.cycle(metrics(link_latency_ms=500.0, e2e_latency_ms=500.0),
                   ROUTERS_BACKUP, "cadangan (r1-r2-r3)")
        self.assertEqual(set(agent.ACTIVE_INCIDENTS), {"SLOW_LINK"})

        # Flood menyusul selagi slow-link masih ditangani.
        self.cycle(metrics(link_latency_ms=500.0, e2e_latency_ms=0.4,
                           pps_r1_eth1=55.0, pps_r3_eth1=55.0),
                   ROUTERS_BACKUP, "cadangan (r1-r2-r3)")
        self.assertEqual(set(agent.ACTIVE_INCIDENTS), {"SLOW_LINK", "FLOOD_IP"})
        self.assertEqual({a for a, _ in self.executed},
                         {"RAISE_COST", "RATE_LIMIT_IP"})

    def test_link_down_tanpa_route_tetap_tercatat(self):
        """Link utama mati + cadangan juga mati: dulu tidak ada insiden sama sekali."""
        m = metrics(link_latency_ms=None, link_loss_pct=100,
                    e2e_latency_ms=None, e2e_loss_pct=100)
        self.cycle(m, ROUTERS_NONE, "terputus")
        self.cycle(m, ROUTERS_NONE, "terputus")
        self.assertIn("LINK_DOWN", agent.ACTIVE_INCIDENTS)
        self.assertIn("belum ada route",
                      agent.ACTIVE_INCIDENTS["LINK_DOWN"]["penyebab"])

    def test_state_agregat_semua_insiden_aktif(self):
        self.timers[("r1", "eth3")] = (10, 40)
        self.neighbor_ok = False
        self.cycle(metrics(pps_r1_eth1=55.0, pps_r3_eth1=55.0))
        state = agent.build_state(metrics(), ROUTERS_MAIN, {})
        self.assertEqual(state["active_incident_count"], 2)
        self.assertEqual(state["status"], "MENUNGGU_APPROVAL")
        self.assertIn("RATE_LIMIT_IP", state["recommended_action"])
        self.assertIn("SET_OSPF_TIMER", state["recommended_action"])
        self.assertEqual(len(state["pending_approvals"]), 1)
        self.assertEqual(state["pending_approval"]["action"], "SET_OSPF_TIMER")


if __name__ == "__main__":
    unittest.main()
