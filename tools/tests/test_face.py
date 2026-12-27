"""Tests de `face`: transiciones, emisión de eventos y snapshot."""

import unittest

from buddy_bridge.events import EventLog
from buddy_bridge.face import IDLE_LABEL, Face, led_for, phase_for


def make(ttl=8.0):
    log = EventLog(16)
    return Face(log, done_ttl=ttl), log


class PhaseTest(unittest.TestCase):
    def test_mapa_de_phases(self):
        self.assertEqual(phase_for("thinking"), "busy")
        self.assertEqual(phase_for("tool"), "busy")
        self.assertEqual(phase_for("waiting"), "ask")
        self.assertEqual(phase_for("error"), "ask")
        self.assertEqual(phase_for("done"), "ok")
        self.assertEqual(phase_for("idle"), "idle")

    def test_estado_desconocido_cae_a_idle(self):
        self.assertEqual(phase_for("inventado"), "idle")
        self.assertEqual(led_for("inventado"), [0, 180, 255])


class FaceTest(unittest.TestCase):
    def test_arranca_idle(self):
        face, _ = make()
        snap = face.snapshot()
        self.assertEqual(snap["state"], "idle")
        self.assertEqual(snap["label"], IDLE_LABEL)
        self.assertEqual(snap["phase"], "idle")

    def test_cambio_de_estado_emite_evento(self):
        face, log = make()
        face.set_state("thinking", "pensando")
        events = log.pending(0)
        self.assertEqual([e["event"] for e in events], ["state"])
        self.assertEqual(events[0]["prev"], "idle")

    def test_mismo_estado_no_emite_state(self):
        face, log = make()
        face.set_state("thinking", "pensando")
        face.set_state("thinking", "pensando")
        self.assertEqual(len(log.pending(0)), 1)

    def test_label_distinto_emite_label(self):
        face, log = make()
        face.set_state("tool", "usando la terminal")
        face.set_state("tool", "corriendo código")
        self.assertEqual([e["event"] for e in log.pending(0)], ["state", "label"])

    def test_label_se_corta_a_40(self):
        face, _ = make()
        face.set_state("tool", "x" * 80)
        self.assertEqual(len(face.snapshot()["label"]), 40)

    def test_snapshot_trae_led_y_phase_resueltos(self):
        face, _ = make()
        face.set_state("waiting", "te necesita")
        snap = face.snapshot()
        self.assertEqual(snap["phase"], "ask")
        self.assertEqual(snap["led"], [255, 40, 40])
        self.assertEqual(snap["ev_seq"], 1)
        self.assertNotIn("last_busy", snap)

    def test_run_id_se_limpia_con_clear_run(self):
        face, _ = make()
        face.set_state("thinking", "pensando", run_id="r1")
        self.assertTrue(face.own_run())
        face.clear_run()
        self.assertFalse(face.own_run())

    def test_done_vence_por_ttl(self):
        face, _ = make(ttl=0.0)
        face.set_state("done", "listo")
        self.assertFalse(face.done_is_fresh())
        self.assertTrue(face.done_expired())

    def test_set_active_no_emite(self):
        face, log = make()
        face.set_active(3)
        self.assertEqual(face.snapshot()["active"], 3)
        self.assertEqual(log.pending(0), [])

    def test_sleep_hint_crece_con_la_inactividad(self):
        face, _ = make()
        face.set_state("thinking", "pensando")
        face.set_state("idle", IDLE_LABEL)
        hint = face.snapshot()["sleep_hint"]
        self.assertGreaterEqual(hint, 0.0)


class SignalCarrilTest(unittest.TestCase):
    """Carril `signal`: entrada emite, refresco no duplica, manda el más viejo."""

    def setUp(self):
        self.log = EventLog(32)
        self.face = Face(self.log, done_ttl=8.0, signal_ttl=90.0)

    def test_set_signal_muestra_waiting_y_emite(self):
        self.face.set_signal("r1", "approval", "telegram")
        snap = self.face.snapshot()
        self.assertEqual(snap["state"], "waiting")
        self.assertEqual(snap["label"], "te necesita por Telegram")
        self.assertEqual(snap["phase"], "ask")
        self.assertEqual(snap["led"], [255, 40, 40])
        events = self.log.pending(0)
        self.assertEqual(events[-1]["event"], "state")
        self.assertEqual(events[-1]["state"], "waiting")

    def test_refresco_del_mismo_id_no_duplica(self):
        self.face.set_signal("r1", "approval", "telegram")
        self.assertEqual(self.face.set_signal("r1", "approval", "telegram"), 1)
        self.assertEqual(self.face.signal_count(), 1)
        self.assertEqual(len(self.log.pending(0)), 1)  # no volvió a emitir

    def test_dos_ids_manda_el_mas_viejo_con_contador(self):
        self.face.set_signal("r1", "approval", "telegram")
        self.assertEqual(self.face.set_signal("r2", "clarify", "desktop"), 2)
        snap = self.face.snapshot()
        self.assertEqual(snap["label"], "te necesita por Telegram ×2")
        self.assertEqual(snap["state"], "waiting")
        # el segundo emitió `label`, no un `state` nuevo
        events = self.log.pending(0)
        self.assertEqual(events[-1]["event"], "label")

    def test_clear_del_ultimo_vuelve_a_idle(self):
        self.face.set_signal("r1", "approval")
        self.assertTrue(self.face.clear_signal("r1"))
        snap = self.face.snapshot()
        self.assertEqual(snap["state"], "idle")
        self.assertEqual(snap["label"], IDLE_LABEL)
        self.assertEqual(self.face.signal_count(), 0)

    def test_clear_de_uno_de_dos_recalcula_el_contador(self):
        self.face.set_signal("r1", "approval")
        self.face.set_signal("r2", "clarify")
        self.assertTrue(self.face.clear_signal("r2"))
        snap = self.face.snapshot()
        self.assertEqual(snap["state"], "waiting")
        self.assertEqual(snap["label"], "te necesita")
        self.assertEqual(self.face.signal_count(), 1)

    def test_clear_desconocido_no_emite(self):
        self.assertFalse(self.face.clear_signal("no-existe"))
        self.assertEqual(self.log.pending(0), [])
        self.assertEqual(self.face.snapshot()["state"], "idle")

    def test_ttl_vencen_solas(self):
        import time
        now = time.time()
        self.face.set_signal("r1", "approval", now=now)
        self.assertTrue(self.face.signal_active(now=now + 89))
        self.assertFalse(self.face.signal_active(now=now + 91))
        self.assertEqual(self.face.signal_count(now=now + 91), 0)

    def test_guard_unless_signal_no_pisa_la_senal(self):
        self.face.set_signal("r1", "approval")
        # El poll intenta mandar su cara; la señal manda.
        self.assertFalse(self.face.set_state("thinking", "pensando", unless_signal=True))
        self.assertEqual(self.face.snapshot()["state"], "waiting")
        self.assertEqual(self.face.snapshot()["label"], "te necesita")

    def test_guard_unless_signal_sin_senal_aplica(self):
        self.assertTrue(self.face.set_state("thinking", "pensando", unless_signal=True))
        self.assertEqual(self.face.snapshot()["state"], "thinking")

    def test_run_propio_no_se_pisa_al_senalar(self):
        self.face.set_state("thinking", "pensando", run_id="run-1")
        self.face.set_signal("r1", "approval")
        snap = self.face.snapshot()
        self.assertEqual(snap["run_id"], "run-1")
        self.assertEqual(snap["state"], "thinking")
        self.assertEqual(self.face.signal_count(), 1)  # la señal quedó guardada

    def test_la_senal_le_gana_al_calendario(self):
        from types import SimpleNamespace
        import time
        self.face.set_calendar(SimpleNamespace(summary="reunión", start=time.time() + 600))
        self.face.claim_calendar(time.time() + 900)
        self.assertEqual(self.face.snapshot()["state"], "upcoming")
        self.face.set_signal("r1", "approval")
        snap = self.face.snapshot()
        self.assertEqual(snap["state"], "waiting")
        self.assertEqual(snap["phase"], "ask")

    def test_snapshot_no_expone_el_mapa_de_senales(self):
        self.face.set_signal("r1", "approval")
        self.assertNotIn("signals", self.face.snapshot())


if __name__ == "__main__":
    unittest.main()
