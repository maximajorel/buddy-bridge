"""La cara: estado actual, `phase` y color de LED.

Este módulo es el ÚNICO que escribe el estado desde lógica de cara, y
`set_state` es el único método que emite eventos. Si otro sitio toca el dict a
mano, el cambio no se emite y la placa en long-poll se queda dormida (ese fue el
bug del 2026-11-18). `touch`/`set_active` existen para actualizar campos que NO
son la cara sin pasar por la transición.

`phase` y `led` salen pre-digeridos a propósito: agregar un estado o cambiar un
color se hace acá y el firmware no toca una línea.
"""

from __future__ import annotations

import threading
import time

from .events import EventLog
from .labels import IDLE_LABEL, clip, signal_label

# state -> phase (indicador de esquina, independiente de la emoción de la cara).
# `bored` mapea a idle porque el bridge no manda `bored` (dormirse es del firmware).
PHASE = {
    "thinking": "busy",
    "tool": "busy",
    "waiting": "ask",
    "error": "ask",
    "done": "ok",
    "idle": "idle",
    "bored": "idle",
    # El calendario tiene fase propia: ni "necesito algo tuyo" (rojo) ni
    # "trabajando" (ámbar). Violeta, que no se confunde con nada de la tabla.
    "upcoming": "event",
}

# phase -> color RGB ya resuelto. El firmware no traduce nada.
LED = {
    "busy": (255, 190, 0),   # amarillo - trabajando
    "ok": (0, 255, 80),      # verde    - te contesté
    "ask": (255, 40, 40),    # rojo     - necesito algo tuyo
    "idle": (0, 180, 255),   # celeste  - standby
    "event": (170, 80, 255), # violeta  - se te viene un evento
}

BUSY_STATES = ("thinking", "tool", "waiting")


def phase_for(state: str) -> str:
    """`state` desconocido cae a idle: la placa nunca ve un phase inventado."""
    return PHASE.get(state, "idle")


def led_for(phase: str) -> list[int]:
    return list(LED.get(phase, LED["idle"]))


class Face:
    """Estado compartido de la cara. Thread-safe; de él leen el poll, el SSE y HTTP."""

    def __init__(self, events: EventLog, done_ttl: float = 8.0,
                 sleep_hint_since: float = 0.0, signal_ttl: float = 90.0):
        self.events = events
        self.done_ttl = done_ttl
        self.sleep_hint_since = sleep_hint_since
        self.signal_ttl = signal_ttl
        now = time.time()
        self._lock = threading.Lock()
        self._state = {
            "state": "idle",
            "label": IDLE_LABEL,
            "run_id": None,
            "active": 0,
            "ts": now,
            "since": now,
            "last_busy": now,
            # Carril del calendario. `calendar_until` es la reserva: mientras el
            # reloj no la pase, el poll no puede pisar la cara.
            "calendar_until": 0.0,
            "calendar_event": None,
            # Carril de la señal humana (plugin buddy-signal): request_id ->
            # {kind, platform, ts, since}. El TTL es de seguridad: si el gateway
            # muere esperando, el `resolved` no llega nunca y la cara no puede
            # quedarse en "te necesita" para siempre.
            "signals": {},
        }

    # ------------------------------------------------------------------ calendario
    def set_calendar(self, event) -> None:
        """Marca (o desmarca) el evento que la cara debe mostrar.

        Guarda el evento entero y no un booleano porque `snapshot()` necesita el
        `remaining_ms` de CADA vuelta: la escalera del firmware se mueve sola
        mientras el poll manda el mismo estado cada 3 s.

        No llama a `set_state`: el calendario no crea la cara, la reclama en
        `poll_once`. Si el bridge se cae justo acá, el próximo poll la levanta.
        """
        with self._lock:
            self._state["calendar_event"] = event

    def calendar_event(self):
        with self._lock:
            return self._state.get("calendar_event")

    def calendar_active(self) -> bool:
        """True si hay un evento vigente. Carril propio: manda mientras dure."""
        with self._lock:
            ev = self._state.get("calendar_event")
            return ev is not None and self._state.get("calendar_until", 0) > time.time()

    def claim_calendar(self, until: float) -> None:
        """Reserva el carril hasta `until` (epoch). El poll lo respeta."""
        with self._lock:
            self._state["calendar_until"] = until

    def release_calendar(self) -> None:
        with self._lock:
            self._state["calendar_until"] = 0.0
            self._state["calendar_event"] = None

    # ------------------------------------------------------------------ señal
    # La señal es una espera humana avisada por un plugin de Hermes (approval,
    # clarify, sudo, elicitation) en CUALQUIER sesión. A diferencia del
    # calendario, acá se EMITE por set_state al entrar y al salir: la placa
    # escucha por long-poll /events y un cambio mudo en el dict la deja dormida
    # (ver el bug del 2026-11-18 en el docstring del módulo).
    #
    # Por request_id: si el mismo id vuelve (re-posteo), se refresca el ts y no
    # se duplica. Manda la señal MÁS VIEJA (por `since`) y el contador `×N`
    # cuenta ids vigentes, no eventos.

    def _prune_signals_locked(self, now: float) -> None:
        signals = self._state["signals"]
        for rid in [k for k, v in signals.items() if now - float(v.get("ts", 0)) > self.signal_ttl]:
            signals.pop(rid, None)

    @staticmethod
    def _oldest_signal_locked(signals: dict):
        if not signals:
            return None
        return min(signals.values(), key=lambda s: (s.get("since", 0), s.get("ts", 0)))

    def signal_active(self, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        with self._lock:
            self._prune_signals_locked(now)
            return bool(self._state["signals"])

    def signal_count(self, now: float | None = None) -> int:
        now = time.time() if now is None else now
        with self._lock:
            self._prune_signals_locked(now)
            return len(self._state["signals"])

    def oldest_signal(self, now: float | None = None):
        now = time.time() if now is None else now
        with self._lock:
            self._prune_signals_locked(now)
            oldest = self._oldest_signal_locked(self._state["signals"])
            return dict(oldest) if oldest else None

    def set_signal(self, request_id: str, kind: str = "", platform: str = "",
                   now: float | None = None) -> int:
        """Suma o refresca una espera humana. Devuelve cuántas hay vigentes."""
        rid = str(request_id or "").strip()
        if not rid:
            return self.signal_count(now)
        now = time.time() if now is None else now
        with self._lock:
            self._prune_signals_locked(now)
            signals = self._state["signals"]
            entry = signals.get(rid)
            if entry is None:
                signals[rid] = {"kind": (kind or "").strip().lower(),
                                "platform": (platform or "").strip().lower(),
                                "ts": now, "since": now}
            else:
                # Mismo request_id: refresco del re-posteo. No duplica y no
                # mueve `since` (el orden de llegada no cambia).
                entry["ts"] = now
                if kind:
                    entry["kind"] = str(kind).strip().lower()
                if platform:
                    entry["platform"] = str(platform).strip().lower()
            count = len(signals)
            oldest = self._oldest_signal_locked(signals)
            label = signal_label(oldest.get("kind", ""), oldest.get("platform", ""), count)
            applied = (None, None)
            if self._state["run_id"] is None:
                # Con run propio la cara la manda el run: la señal se guarda
                # igual y se verá cuando el run suelte la cara.
                applied = self._apply_locked("waiting", label, now=now)
        if applied[0]:
            self._emit_transition("waiting", label, applied[1], applied[2])
        return count

    def clear_signal(self, request_id: str, now: float | None = None) -> bool:
        """Saca una espera humana. False si el id no estaba (no emite nada).

        No se muestra "listo" al limpiar: el `resolved` llega con outcome
        `"error"` cuando nadie lo setea (human_input_hooks.py:72), y celebrar
        una espera que salió mal sería mentir en la cara.
        """
        rid = str(request_id or "").strip()
        now = time.time() if now is None else now
        label = IDLE_LABEL
        with self._lock:
            self._prune_signals_locked(now)
            if rid not in self._state["signals"]:
                return False
            del self._state["signals"][rid]
            count = len(self._state["signals"])
            applied = (None, None)
            if self._state["run_id"] is None:
                if count > 0:
                    oldest = self._oldest_signal_locked(self._state["signals"])
                    label = signal_label(oldest.get("kind", ""), oldest.get("platform", ""), count)
                    applied = self._apply_locked("waiting", label, now=now)
                else:
                    applied = self._apply_locked("idle", IDLE_LABEL, now=now)
        if applied[0]:
            state = "waiting" if count > 0 else "idle"
            self._emit_transition(state, label, applied[1], applied[2])
        return True

    # ------------------------------------------------------------------ lectura
    def state(self) -> str:
        with self._lock:
            return self._state["state"]

    def own_run(self) -> bool:
        """True si un `/buddy/ask` está mandando la cara (el poll no la pisa)."""
        with self._lock:
            return self._state["run_id"] is not None

    def done_is_fresh(self) -> bool:
        """`done` reciente: manda sobre la actividad nueva (los ~8 s del tilde)."""
        with self._lock:
            return (self._state["state"] == "done"
                    and time.time() - self._state["ts"] <= self.done_ttl)

    def in_transient_busy(self) -> bool:
        """En uno de los estados que el fin de turno debe bajar a idle."""
        with self._lock:
            return self._state["state"] in BUSY_STATES

    def drop_run(self) -> None:
        """Suelta el run propio (lectura sin lock reentrante)."""
        self.clear_run()

    def done_expired(self) -> bool:
        with self._lock:
            return (self._state["state"] == "done"
                    and time.time() - self._state["since"] > self.done_ttl)

    # ----------------------------------------------------------------- escritura
    def _apply_locked(self, state: str, label: str, run_id=None, active=None,
                      clear_run: bool = False, unless_signal: bool = False,
                      now: float | None = None):
        """Cambia el dict con el lock ya tomado. Devuelve (aplicado, prev, prev_label).

        `unless_signal` es el guard contra el TOCTOU del poll: consultar
        `signal_active()` afuera y después llamar a `set_state` deja una ventana
        donde entra el POST /signal. Acá la decisión y la escritura son el mismo
        paso atómico, así que el poll no puede pisar una señal recién llegada.
        """
        if unless_signal:
            self._prune_signals_locked(time.time() if now is None else now)
            if self._state["signals"]:
                return False, None, None
        label = clip(label)
        prev = self._state["state"]
        prev_label = self._state["label"]
        now = time.time() if now is None else now
        if state != prev:
            self._state["since"] = now
        self._state["state"] = state
        self._state["label"] = label
        self._state["ts"] = now
        if state != "idle":
            self._state["last_busy"] = now
        if clear_run:
            self._state["run_id"] = None
        elif run_id is not None:
            self._state["run_id"] = run_id
        if active is not None:
            self._state["active"] = active
        return True, prev, prev_label

    def _emit_transition(self, state: str, label: str, prev, prev_label) -> None:
        if prev is None:
            return
        if state != prev:
            self.events.emit("state", state=state, label=label, prev=prev)
        elif label != prev_label:
            self.events.emit("label", state=state, label=label)

    def set_state(self, state: str, label: str = "", run_id=None,
                  active=None, clear_run: bool = False,
                  unless_signal: bool = False) -> bool:
        """Cambia la cara y emite evento SOLO si cambió de verdad."""
        with self._lock:
            ok, prev, prev_label = self._apply_locked(
                state, label, run_id=run_id, active=active,
                clear_run=clear_run, unless_signal=unless_signal)
        if ok:
            self._emit_transition(state, clip(label), prev, prev_label)
        return ok

    def set_active(self, active: int) -> None:
        """Actualiza el contador de actividad sin disparar transición de cara."""
        with self._lock:
            self._state["active"] = active

    def clear_run(self) -> None:
        with self._lock:
            self._state["run_id"] = None

    # ------------------------------------------------------------------ snapshot
    def snapshot(self) -> dict:
        """Lo que devuelve `GET /state`, listo para que la placa lo dibuje."""
        now = time.time()
        with self._lock:
            self._prune_signals_locked(now)
            snap = dict(self._state)
            signals = dict(self._state["signals"])
        snap.pop("signals", None)  # el mapa interno no sale por HTTP
        base = snap.get("since") or snap.get("ts") or now
        snap["elapsed"] = round(max(0.0, now - base), 1)
        snap["phase"] = phase_for(snap.get("state"))
        snap["led"] = led_for(snap["phase"])
        # Carriles que reescriben la cara al leer. El orden es la prioridad:
        # run propio (lo maneja el SSE) > señal humana > calendario.
        #
        # La señal se reescribe acá ADEMÁS de emitirse en set_signal: así un
        # GET /state justo después de un POST /signal ya muestra waiting aunque
        # el evento todavía no haya llegado por el long-poll.
        event = snap.get("calendar_event")
        if snap.get("run_id") is None and signals:
            oldest = Face._oldest_signal_locked(signals)
            snap["state"] = "waiting"
            snap["label"] = signal_label(oldest.get("kind", ""),
                                         oldest.get("platform", ""), len(signals))
            snap["phase"] = "ask"
            snap["led"] = led_for("ask")
        elif (event is not None and snap.get("calendar_until", 0) > now
                and snap.get("run_id") is None):
            snap["state"] = "upcoming"
            snap["label"] = event.summary
            snap["phase"] = "event"
            snap["led"] = led_for("event")
            # `elapsed` con otro significado a propósito: en `upcoming` el
            # firmware lo lee como tiempo RESTANTE al evento (ver buddy_anim.h).
            snap["elapsed"] = round(max(0.0, event.start - now), 1)
        # sleep_hint: segundos de inactividad de Hermes. Insumo, NO orden de dormir:
        # el firmware suma su propio timer de IMU (docs/buddy-08).
        idle_since = snap.get("last_busy") or snap.get("since") or now
        snap["sleep_hint"] = round(max(0.0, now - idle_since), 1)
        snap["ev_seq"] = self.events.seq
        snap.pop("last_busy", None)
        snap.pop("calendar_event", None)  # objeto Event: interno, no serializable a JSON
        return snap
