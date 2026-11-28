"""Thread-safe domain engine for the two-keyboard MIDI drill.

The engine owns the *musical* truth (held physical keys, fixed pitch mapping and
reference counts).  A separate simulated source owns the *audible* truth.  An
outbound gate and connection generations make it possible to withhold commands
and fence commands that belong to a replaced connection.
"""

from __future__ import annotations

import itertools
import threading
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Optional

MIN_MIDI_PITCH = 0
MAX_MIDI_PITCH = 127

_KEYBOARD_ALIASES = {
    "1": "kb1",
    "kb1": "kb1",
    "keyboard1": "kb1",
    "keyboard-1": "kb1",
    "key_1": "kb1",
    "left": "kb1",
    "a": "kb1",
    "2": "kb2",
    "kb2": "kb2",
    "keyboard2": "kb2",
    "keyboard-2": "kb2",
    "key_2": "kb2",
    "right": "kb2",
    "b": "kb2",
}

_NOTE_BASE = {"c": 0, "d": 2, "e": 4, "f": 5, "g": 7, "a": 9, "b": 11}


class EngineError(Exception):
    """An error that should be translated to an HTTP response."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        details: Optional[dict[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details or {}


def canonical_keyboard(value: Any) -> str:
    if value is None:
        raise EngineError(422, "keyboard_required", "缺少 keyboard / keyboard_id（可为 1/2、left/right）")
    if isinstance(value, int) and not isinstance(value, bool):
        value = str(value)
    key = str(value).strip().lower()
    canonical = _KEYBOARD_ALIASES.get(key)
    if canonical is None:
        raise EngineError(
            422,
            "unknown_keyboard",
            "只支持两把键盘：1/left/a 或 2/right/b",
            {"received": value},
        )
    return canonical


def parse_note(value: Any) -> int:
    """Parse a key/MIDI note number or note name such as C4 / F#3 / Db5.

    Numeric key numbers are not rejected here: the press mapping decides whether
    the resulting pitch is inside MIDI range and must be muted.  Malformed note
    values still raise a 422.
    """

    if value is None or isinstance(value, bool):
        raise EngineError(422, "note_required", "缺少 note/key（通常为 MIDI 音符 0-127）")

    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)

    text = str(value).strip()
    if not text:
        raise EngineError(422, "note_required", "缺少 note/key（通常为 MIDI 音符 0-127）")
    try:
        return int(text)
    except ValueError:
        parsed = _parse_note_name(text)
        if parsed is None:
            raise EngineError(
                422,
                "invalid_note",
                "note 必须是整数或类似 C4、F#3、Db5 的音名；映射后超出 0-127 会静音",
                {"received": value},
            )
        return parsed


def _parse_note_name(text: str) -> Optional[int]:
    import re

    match = re.fullmatch(r"([A-Ga-g])([#＃bB♯♭]?)(-?\d{1,2})", text.replace(" ", ""))
    if not match:
        return None
    letter, accidental, octave_text = match.groups()
    base = _NOTE_BASE[letter.lower()]
    accidental = accidental.replace("＃", "#").replace("♯", "#").replace("Ｂ", "b").replace("♭", "b")
    if accidental == "#":
        base += 1
    elif accidental == "b":
        base -= 1
    try:
        octave = int(octave_text)
    except ValueError:
        return None
    # Scientific pitch convention: C4 is MIDI 60.
    midi = 12 * (octave + 1) + base
    return midi if MIN_MIDI_PITCH <= midi <= MAX_MIDI_PITCH else None


def now_ts() -> float:
    return round(time.time(), 6)


@dataclass
class HeldKey:
    uid: str
    keyboard_id: str
    note: int
    transpose_at_press: int
    pitch: Optional[int]
    muted: bool
    velocity: int
    pressed_at: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class AccompNote:
    """One looping-accompaniment note.

    Cells are zero-based within a loop of ``loop_length`` cells.  The note
    sounds at every cell ``c`` with ``start_cell <= c < end_cell`` and is
    re-entered every loop, so an end cell equal to the loop length reaches the
    final cell of the circle.
    """

    note_id: str
    pitch: int
    start_cell: int
    end_cell: int

    def active_at(self, cell_in_loop: int) -> bool:
        return self.start_cell <= cell_in_loop < self.end_cell

    def to_dict(self) -> dict[str, Any]:
        return {
            "note_id": self.note_id,
            "id": self.note_id,
            "pitch": self.pitch,
            "midi_pitch": self.pitch,
            "start_cell": self.start_cell,
            "end_cell": self.end_cell,
        }


@dataclass
class Command:
    seq: int
    type: str
    pitch: Optional[int]
    keyboard_id: Optional[str]
    note: Optional[int]
    velocity: Optional[int]
    connection_id: Optional[str]
    connection_no: Optional[int]
    status: str
    reason: str
    source_note: Optional[int] = None
    created_at: float = field(default_factory=now_ts)
    delivered_at: Optional[float] = None
    effective_seq: Optional[int] = None
    source_received_seq: Optional[int] = None
    detail: Optional[str] = None
    # Who logically owns the voice: "keyboard" | "accompaniment" | "snapshot".
    owner: Optional[str] = None
    # Accompaniment bookkeeping: the absolute cell and loop at which the
    # start/stop boundary that produced this command occurs.
    cell: Optional[int] = None
    loop: Optional[int] = None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        # Convenience aliases for clients expecting event-style fields.
        data["event"] = self.type
        data["command"] = self.type
        data["kind"] = self.type
        data["midi_note"] = self.pitch
        data["midi"] = self.pitch
        data["source_key"] = self.source_note
        data["effective"] = self.status == "effective"
        data["origin"] = self.owner
        return data


class SimulatedSynth:
    """A tiny in-process sound source.

    It intentionally records receive order and active pitches.  Replacing an
    instance is equivalent to reconnecting a source that starts muted.
    """

    def __init__(self, connection_id: str, connection_no: int) -> None:
        self.connection_id = connection_id
        self.connection_no = connection_no
        self.active_pitches: set[int] = set()
        self.received_seq: list[int] = []
        self.received_commands: list[int] = []
        self.started_at = now_ts()

    def apply(self, command: Command) -> None:
        if command.pitch is None:
            return
        if command.type == "note_on":
            self.active_pitches.add(command.pitch)
        elif command.type == "note_off":
            self.active_pitches.discard(command.pitch)
        self.received_seq.append(command.seq)
        self.received_commands.append(command.seq)

    def pitches(self) -> list[int]:
        return sorted(self.active_pitches)

    def to_dict(self) -> dict[str, Any]:
        return {
            "connection_id": self.connection_id,
            "connection_no": self.connection_no,
            "pitches": self.pitches(),
            "active_pitches": self.pitches(),
            "received_seq": list(self.received_seq),
            "received_command_seqs": list(self.received_commands),
            "started_at": self.started_at,
        }


class DrillEngine:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self._initialize_state()

    def _initialize_state(self) -> None:
        self._seq = itertools.count(1)
        self._effective_seq = itertools.count(1)
        self.transpose = {"kb1": 0, "kb2": 0}
        self.held: dict[str, HeldKey] = {}
        self.pitch_owners: dict[int, set[str]] = {}
        self.commands: list[Command] = []
        self.events: list[dict[str, Any]] = []
        self.connections: list[dict[str, Any]] = []
        self.connection_no = 0
        self.current_connection_id: Optional[str] = None
        self.connected = False
        self.synth: Optional[SimulatedSynth] = None
        self.gate_mode = "direct"  # direct | armed | holding
        # Looping accompaniment state.
        self.accomp_loaded = False
        self.accomp_running = False
        self.accomp_loop_length: Optional[int] = None
        self.accomp_notes: list[AccompNote] = []
        self.accomp_position = 0  # absolute cell since the phrase was loaded
        self.accomp_generation = 0  # bumped on every load/unload to retire owners
        self._open_connection(initial=True)
        self._event("reset", "演练状态已重置，并建立初始音源连接")

    def reset(self) -> dict[str, Any]:
        with self.lock:
            self._initialize_state()
            return self.state()

    # ------------------------------------------------------------------
    # Connection and audit helpers
    # ------------------------------------------------------------------
    def _event(self, kind: str, message: str, **fields: Any) -> dict[str, Any]:
        event = {
            "seq": len(self.events) + 1,
            "kind": kind,
            "message": message,
            "at": now_ts(),
            **fields,
        }
        self.events.append(event)
        return event

    def _connection_id(self, no: int) -> str:
        return f"conn-{no}"

    def _open_connection(self, initial: bool = False, restore: bool = True) -> list[Command]:
        self.connection_no += 1
        connection_id = self._connection_id(self.connection_no)
        self.current_connection_id = connection_id
        self.connected = True
        self.synth = SimulatedSynth(connection_id, self.connection_no)
        self.connections.append(
            {
                "connection_id": connection_id,
                "connection_no": self.connection_no,
                "connected": True,
                "initial": initial,
                "started_at": self.synth.started_at,
                "ended_at": None,
            }
        )
        self._event(
            "source_connected",
            "音源已接入；新音源从静音开始" + ("，随后补回当前应响音高" if restore and not initial else ""),
            connection_id=connection_id,
            initial=initial,
        )

        snapshot: list[Command] = []
        if not initial and restore:
            # A fresh source is muted.  Restore exactly the pitches owned by
            # still-held physical keys *and* the looping accompaniment at the
            # instant of reconnection.
            for pitch in sorted(self.pitch_owners):
                command = self._new_command(
                    "note_on",
                    pitch=pitch,
                    keyboard_id=None,
                    note=None,
                    velocity=None,
                    reason="reconnect_snapshot",
                    owner="snapshot",
                )
                command.detail = "接入时仍应响，由重连快照补回（含现场键与伴奏）"
                self._deliver(command)
                snapshot.append(command)
        return snapshot

    def _close_current_connection_record(self) -> None:
        for conn in reversed(self.connections):
            if conn["connection_id"] == self.current_connection_id and conn["connected"]:
                conn["connected"] = False
                conn["ended_at"] = now_ts()
                break

    def _new_command(
        self,
        command_type: str,
        *,
        pitch: Optional[int],
        keyboard_id: Optional[str],
        note: Optional[int],
        velocity: Optional[int],
        reason: str,
        owner: Optional[str] = None,
        cell: Optional[int] = None,
        loop: Optional[int] = None,
    ) -> Command:
        command = Command(
            seq=next(self._seq),
            type=command_type,
            pitch=pitch,
            keyboard_id=keyboard_id,
            # The MIDI instruction carries the mapped/audible pitch.  The
            # physical key before transposition is retained as source_note.
            note=pitch,
            source_note=note,
            velocity=velocity,
            connection_id=self.current_connection_id,
            connection_no=self.connection_no,
            status="created",
            reason=reason,
            owner=owner,
            cell=cell,
            loop=loop,
        )
        self.commands.append(command)
        return command

    def _deliver(self, command: Command) -> Command:
        if not self.connected or self.synth is None:
            command.status = "disconnected"
            command.detail = "音源未连接，指令未生效"
            return command
        if command.connection_no != self.connection_no:
            command.status = "rejected_stale"
            command.detail = "指令属于已断开的旧连接，不能在新连接生效"
            return command

        self.synth.apply(command)
        command.status = "effective"
        command.delivered_at = now_ts()
        command.effective_seq = next(self._effective_seq)
        command.source_received_seq = len(self.synth.received_seq)
        return command

    def _emit_performance_command(
        self,
        command_type: str,
        *,
        pitch: int,
        keyboard_id: Optional[str],
        note: Optional[int],
        velocity: int,
        reason: str,
        owner: str = "keyboard",
        cell: Optional[int] = None,
        loop: Optional[int] = None,
    ) -> Command:
        command = self._new_command(
            command_type,
            pitch=pitch,
            keyboard_id=keyboard_id,
            note=note,
            velocity=velocity,
            reason=reason,
            owner=owner,
            cell=cell,
            loop=loop,
        )

        if self.gate_mode == "armed":
            # The first command after arming is captured, and the drill stays
            # in holding mode so further playing can be queued too.
            self.gate_mode = "holding"
            command.status = "held"
            command.detail = "下一条指令已暂扣；后续指令继续排队，等待手动放行"
        elif self.gate_mode == "holding":
            command.status = "held"
            command.detail = "已暂扣，等待手动放行"
        elif not self.connected:
            command.status = "disconnected"
            command.detail = "音源已断开；重连会用快照决定应响音，不重放旧连接指令"
        else:
            self._deliver(command)
        return command

    # ------------------------------------------------------------------
    # Keyboard operations
    # ------------------------------------------------------------------
    def list_keyboards(self) -> list[dict[str, Any]]:
        with self.lock:
            return [self._keyboard_state("kb1"), self._keyboard_state("kb2")]

    def _keyboard_state(self, kb: str) -> dict[str, Any]:
        held = [h.to_dict() for h in self.held.values() if h.keyboard_id == kb]
        held.sort(key=lambda h: h["note"])
        return {
            "keyboard_id": kb,
            "name": "键盘1（left/a/1）" if kb == "kb1" else "键盘2（right/b/2）",
            "transpose": self.transpose[kb],
            "held_count": len(held),
            "held_keys": held,
        }

    def get_keyboard(self, keyboard: Any) -> dict[str, Any]:
        with self.lock:
            kb = canonical_keyboard(keyboard)
            return self._keyboard_state(kb)

    def set_transpose(self, keyboard: Any, semitones: Any) -> dict[str, Any]:
        with self.lock:
            kb = canonical_keyboard(keyboard)
            if semitones is None:
                raise EngineError(422, "transpose_required", "缺少 transpose/semitones 移调半音数")
            try:
                value = int(semitones)
            except (TypeError, ValueError):
                raise EngineError(422, "invalid_transpose", "移调值必须是整数半音数", {"received": semitones})
            if not -128 <= value <= 127:
                raise EngineError(422, "invalid_transpose", "移调值需在 -128 到 127 半音之间", {"received": value})

            old = self.transpose[kb]
            self.transpose[kb] = value
            unchanged_held = [h.to_dict() for h in self.held.values() if h.keyboard_id == kb]
            self._event(
                "transpose",
                f"{kb} 移调从 {old} 改为 {value}；已按住的音保留按下时音高",
                keyboard_id=kb,
                old_transpose=old,
                transpose=value,
                held_keys=unchanged_held,
            )
            return {
                "ok": True,
                "keyboard_id": kb,
                "old_transpose": old,
                "transpose": value,
                "held_keys_keep_press_pitch": unchanged_held,
            }

    def press_key(
        self,
        keyboard: Any,
        note_value: Any,
        velocity: int = 100,
        transpose: Any = None,
    ) -> dict[str, Any]:
        with self.lock:
            kb = canonical_keyboard(keyboard)
            note = parse_note(note_value)
            if transpose is not None:
                self.set_transpose(kb, transpose)

            uid = f"{kb}:{note}"
            existing = self.held.get(uid)
            if existing is not None:
                return {
                    "ok": True,
                    "duplicate": True,
                    "keyboard_id": kb,
                    "note": note,
                    "pitch": existing.pitch,
                    "mapped_pitch": existing.pitch,
                    "in_midi_range": not existing.muted,
                    "muted": existing.muted,
                    "note_on_created": False,
                    "voice_started": False,
                    "command": None,
                    "message": "该键已按住；重复按下按幂等处理，不增加引用计数",
                }

            shift = self.transpose[kb]
            pitch = note + shift
            in_range = MIN_MIDI_PITCH <= pitch <= MAX_MIDI_PITCH
            held = HeldKey(
                uid=uid,
                keyboard_id=kb,
                note=note,
                transpose_at_press=shift,
                pitch=pitch if in_range else None,
                muted=not in_range,
                velocity=velocity,
                pressed_at=now_ts(),
            )
            self.held[uid] = held

            command: Optional[Command] = None
            note_on_created = False
            owner_count = 0
            if in_range:
                owners = self.pitch_owners.setdefault(pitch, set())
                owners.add(uid)
                owner_count = len(owners)
                if owner_count == 1:
                    note_on_created = True
                    command = self._emit_performance_command(
                        "note_on",
                        pitch=pitch,
                        keyboard_id=kb,
                        note=note,
                        velocity=velocity,
                        reason="press",
                    )
            else:
                self._event(
                    "muted_press",
                    f"{kb} 键 {note} 移调 {shift} 后为 {pitch}，超出 MIDI 范围，静音",
                    keyboard_id=kb,
                    note=note,
                    mapped_pitch=pitch,
                )

            source_pitches = self.synth.pitches() if self.connected and self.synth else []
            return {
                "ok": True,
                "duplicate": False,
                "keyboard_id": kb,
                "note": note,
                "transpose_at_press": shift,
                "mapped_pitch": pitch,
                "pitch": pitch if in_range else None,
                "in_midi_range": in_range,
                "muted": not in_range,
                "owner_count": owner_count,
                "note_on_created": note_on_created,
                "voice_started": note_on_created and command is not None and command.status == "effective",
                "source_audible_now": in_range and pitch in source_pitches,
                "command": command.to_dict() if command else None,
                "held_key": held.to_dict(),
            }

    def release_key(self, keyboard: Any, note_value: Any) -> dict[str, Any]:
        with self.lock:
            kb = canonical_keyboard(keyboard)
            note = parse_note(note_value)
            uid = f"{kb}:{note}"
            held = self.held.pop(uid, None)
            if held is None:
                return {
                    "ok": True,
                    "ignored": True,
                    "keyboard_id": kb,
                    "note": note,
                    "note_off_created": False,
                    "voice_stopped": False,
                    "command": None,
                    "message": "该键当前未按住；松键按幂等忽略",
                }

            command: Optional[Command] = None
            note_off_created = False
            remaining_owners = 0
            if not held.muted and held.pitch is not None:
                owners = self.pitch_owners.get(held.pitch, set())
                owners.discard(uid)
                remaining_owners = len(owners)
                if not owners:
                    self.pitch_owners.pop(held.pitch, None)
                    note_off_created = True
                    command = self._emit_performance_command(
                        "note_off",
                        pitch=held.pitch,
                        keyboard_id=kb,
                        note=note,
                        velocity=0,
                        reason="release",
                    )

            source_pitches = self.synth.pitches() if self.connected and self.synth else []
            return {
                "ok": True,
                "ignored": False,
                "keyboard_id": kb,
                "note": note,
                "pitch": held.pitch,
                "mapped_pitch": held.pitch,
                "muted": held.muted,
                "remaining_owner_count": remaining_owners,
                "note_off_created": note_off_created,
                "voice_stopped": note_off_created
                and command is not None
                and command.status == "effective"
                and held.pitch not in source_pitches,
                "source_audible_now": held.pitch in source_pitches if held.pitch is not None else False,
                "command": command.to_dict() if command else None,
            }

    # ------------------------------------------------------------------
    # Gate and connection operations
    # ------------------------------------------------------------------
    def arm_next(self) -> dict[str, Any]:
        with self.lock:
            self.gate_mode = "armed"
            self._event("gate_arm_next", "已武装：下一条音源指令发出后暂扣")
            return self.gate_state()

    def hold(self) -> dict[str, Any]:
        with self.lock:
            self.gate_mode = "holding"
            self._event("gate_hold", "闸门关闭：后续音源指令全部暂扣")
            return self.gate_state()

    def gate_state(self) -> dict[str, Any]:
        held = [c.to_dict() for c in self.commands if c.status == "held"]
        return {
            "mode": self.gate_mode,
            "holding": self.gate_mode != "direct",
            "armed_for_next": self.gate_mode == "armed",
            "actively_holding": self.gate_mode == "holding",
            "pending_count": len(held),
            "held_count": len(held),
            "pending_commands": held,
            "held_commands": held,
        }

    def release_gate(
        self,
        connection_id: Optional[str] = None,
        keep_holding: Optional[bool] = None,
        limit: Optional[int] = None,
    ) -> dict[str, Any]:
        with self.lock:
            requested_no: Optional[int] = None
            if connection_id is not None:
                text = str(connection_id).strip().lower()
                if text.startswith("conn-"):
                    try:
                        requested_no = int(text.split("-", 1)[1])
                    except ValueError:
                        requested_no = None
                elif text.isdigit():
                    requested_no = int(text)
                if requested_no is None:
                    raise EngineError(422, "invalid_connection_id", "connection_id 应为 conn-1 形式")

            release_limit: Optional[int] = None
            if limit is not None:
                try:
                    release_limit = int(limit)
                    if release_limit <= 0:
                        raise ValueError
                except (TypeError, ValueError):
                    raise EngineError(422, "invalid_limit", "limit 必须是正整数")

            candidates = [
                command
                for command in self.commands
                if command.status == "held"
                and (requested_no is None or command.connection_no == requested_no)
            ]
            # Commands are appended in emission order, so this is original order.
            candidates.sort(key=lambda c: c.seq)
            selected = candidates if release_limit is None else candidates[:release_limit]

            delivered: list[dict[str, Any]] = []
            rejected: list[dict[str, Any]] = []
            for command in selected:
                before_status = command.status
                self._deliver(command)
                record = command.to_dict()
                if command.status == "effective":
                    delivered.append(record)
                else:
                    if command.status == before_status:
                        command.status = "rejected_stale"
                        command.detail = "放行时连接已不是该指令的原始连接"
                    rejected.append(command.to_dict())

            if keep_holding is False:
                self.gate_mode = "direct"
            elif keep_holding is True:
                pass
            elif connection_id is None and release_limit is None:
                # Main manual release of the whole queue opens the gate.  An
                # explicit connection filter or batch limit is treated as a
                # surgical/step operation and preserves the gate mode.
                self.gate_mode = "direct"

            self._event(
                "gate_release",
                f"放行 {len(delivered)} 条，拒绝旧连接 {len(rejected)} 条",
                delivered_seqs=[c["seq"] for c in delivered],
                rejected_seqs=[c["seq"] for c in rejected],
                connection_id=connection_id,
                limit=release_limit,
            )
            return {
                "ok": True,
                "released_count": len(delivered) + len(rejected),
                "delivered_count": len(delivered),
                "rejected_count": len(rejected),
                "limit": release_limit,
                "delivered": delivered,
                "rejected": rejected,
                "original_order_seqs": [c.seq for c in selected],
                "queued_order_seqs": [c.seq for c in candidates],
                "delivered_order_seqs": [c["seq"] for c in delivered],
                "source_received_seq": self.synth.received_seq if self.synth else [],
                "gate": self.gate_state(),
            }

    def disconnect(self) -> dict[str, Any]:
        with self.lock:
            if self.connected:
                self._close_current_connection_record()
                self.connected = False
                self._event("source_disconnect", "音源已断开；弹奏状态和暂扣指令保留")
            return self.source_state()

    def reconnect(self, restore: bool = True) -> dict[str, Any]:
        with self.lock:
            old_id = self.current_connection_id
            if self.connected:
                self._close_current_connection_record()
            self.connected = False
            snapshot = self._open_connection(initial=False, restore=restore)
            # Commands that failed immediately while disconnected are superseded
            # by the snapshot.  Explicitly held old commands remain releasable so
            # callers can prove the connection fence rejects them.
            for command in self.commands:
                if command.status == "disconnected" and command.connection_no != self.connection_no:
                    command.status = "superseded_reconnect"
                    command.detail = "断开期间未暂扣的即时指令已被重连快照取代"
            return {
                "ok": True,
                "old_connection_id": old_id,
                "connection_id": self.current_connection_id,
                "snapshot_note_on": [c.to_dict() for c in snapshot],
                "source": self.source_state(),
            }

    # ------------------------------------------------------------------
    # Looping accompaniment
    # ------------------------------------------------------------------
    # Accompaniment notes join the same pitch_owners reference-counting model as
    # physical keys.  Each sounding note contributes an owner id of the form
    # ``accomp:g<generation>:<note_id>``.  A pitch therefore only produces a
    # note_on/note_off when the *union* of keyboard and accompaniment owners
    # changes, which gives shared-voice merging, same-cell handoffs and
    # stop-keeps-live-keys for free.
    ACCOMP_VELOCITY = 100

    @staticmethod
    def _pick(item: dict[str, Any], *names: str) -> Any:
        for name in names:
            if name in item and item[name] is not None:
                return item[name]
        return None

    def _parse_bounded_int(
        self,
        value: Any,
        *,
        code: str,
        message: str,
        minimum: Optional[int] = None,
        maximum: Optional[int] = None,
        details: Optional[dict[str, Any]] = None,
    ) -> int:
        if value is None or isinstance(value, bool):
            raise EngineError(422, code, message, details)
        if isinstance(value, int):
            parsed = value
        elif isinstance(value, float):
            if not value.is_integer():
                raise EngineError(422, code, message, details)
            parsed = int(value)
        else:
            try:
                parsed = int(str(value).strip())
            except (TypeError, ValueError):
                raise EngineError(422, code, message, details)
        if minimum is not None and parsed < minimum:
            raise EngineError(
                422, code, f"{message}；需 >= {minimum}", {**(details or {}), "received": parsed}
            )
        if maximum is not None and parsed > maximum:
            raise EngineError(
                422, code, f"{message}；需 <= {maximum}", {**(details or {}), "received": parsed}
            )
        return parsed

    def _parse_loop_length(self, value: Any) -> int:
        return self._parse_bounded_int(
            value,
            code="accomp_loop_length_required",
            message="缺少合法的 loop_length（一圈的拍格数，正整数）",
            minimum=1,
            maximum=100_000,
        )

    def _parse_accomp_notes(self, raw: Any, loop_length: int) -> list[AccompNote]:
        if not isinstance(raw, list) or not raw:
            raise EngineError(
                422,
                "accomp_notes_required",
                "notes 必须是非空数组；每项包含 pitch、start_cell、end_cell",
            )
        notes: list[AccompNote] = []
        for index, item in enumerate(raw):
            detail = {"index": index}
            if not isinstance(item, dict):
                raise EngineError(
                    422, "accomp_note_invalid", "每个音必须是对象", detail
                )
            pitch_value = self._pick(item, "pitch", "midi_pitch", "midi", "midi_note", "note")
            try:
                pitch = parse_note(pitch_value)
            except EngineError:
                raise EngineError(
                    422,
                    "accomp_pitch_invalid",
                    "伴奏音高必须是 0-127 的 MIDI 整数或 C4/F#3 形式音名",
                    detail,
                )
            if not MIN_MIDI_PITCH <= pitch <= MAX_MIDI_PITCH:
                raise EngineError(
                    422,
                    "accomp_pitch_out_of_range",
                    "伴奏 MIDI 音高必须在 0-127 之间",
                    {**detail, "pitch": pitch},
                )
            start_cell = self._parse_bounded_int(
                self._pick(item, "start_cell", "startCell", "start", "from", "begin"),
                code="accomp_cell_invalid",
                message="start_cell 必须是整数拍格",
                minimum=0,
                maximum=loop_length,
                details=detail,
            )
            end_cell = self._parse_bounded_int(
                self._pick(item, "end_cell", "endCell", "end", "to", "stop"),
                code="accomp_cell_invalid",
                message="end_cell 必须是整数拍格",
                minimum=0,
                maximum=loop_length,
                details=detail,
            )
            if not start_cell < end_cell:
                raise EngineError(
                    422,
                    "accomp_cell_range",
                    "需满足 0 <= start_cell < end_cell <= loop_length（止格可填圈长）",
                    {**detail, "start_cell": start_cell, "end_cell": end_cell, "loop_length": loop_length},
                )
            notes.append(
                AccompNote(
                    note_id=f"n{index}",
                    pitch=pitch,
                    start_cell=start_cell,
                    end_cell=end_cell,
                )
            )
        return notes

    def _require_loaded_running(self) -> None:
        if not self.accomp_loaded:
            raise EngineError(
                409,
                "accomp_not_loaded",
                "尚未载入伴奏乐句；请先 POST /api/accompaniment/load",
            )
        if not self.accomp_running:
            raise EngineError(
                409,
                "accomp_stopped",
                "伴奏已停止；请先 POST /api/accompaniment/start 再推进或跳拍",
            )

    def _accomp_owner_id(self, note_id: str) -> str:
        return f"accomp:g{self.accomp_generation}:{note_id}"

    def _accomp_target_map(self, position: int) -> dict[int, set[str]]:
        """Pitch -> sounding note ids at an absolute position."""
        cell = position % self.accomp_loop_length  # type: ignore[operator]
        mapping: dict[int, set[str]] = {}
        for accomp_note in self.accomp_notes:
            if accomp_note.active_at(cell):
                mapping.setdefault(accomp_note.pitch, set()).add(accomp_note.note_id)
        return mapping

    def _current_accomp_map(self) -> dict[int, set[str]]:
        result: dict[int, set[str]] = {}
        for pitch, owners in self.pitch_owners.items():
            accomp_owners = {o for o in owners if o.startswith("accomp:")}
            if accomp_owners:
                result[pitch] = {o.rsplit(":", 1)[-1] for o in accomp_owners}
        return result

    def _emit_accomp_command(
        self, command_type: str, pitch: int, position: int, reason: str
    ) -> Command:
        loop_no = position // (self.accomp_loop_length or 1)
        return self._emit_performance_command(
            command_type,
            pitch=pitch,
            keyboard_id=None,
            note=None,
            velocity=self.ACCOMP_VELOCITY if command_type == "note_on" else 0,
            reason=reason,
            owner="accompaniment",
            cell=position,
            loop=loop_no,
        )

    def _reconcile_accomp(
        self,
        target_map: dict[int, set[str]],
        position: int,
        *,
        reason_on: str,
        reason_off: str,
    ) -> list[Command]:
        """Move accompaniment owners to the target map; emit only pitch diffs.

        Pitches present before and after keep sounding even if the owning note
        identity changes (same-cell handoff / loop wrap).  Keyboard owners are
        never touched, so a pitch held by a live key never emits a note_off.
        """
        current_map = self._current_accomp_map()
        target_pitches = set(target_map)
        current_pitches = set(current_map)
        stopping = sorted(current_pitches - target_pitches)
        starting = sorted(target_pitches - current_pitches)
        staying = current_pitches & target_pitches
        commands: list[Command] = []

        # Boundary order inside one cell: stops before starts.
        for pitch in stopping:
            owners = self.pitch_owners.get(pitch)
            if owners is None:
                continue
            accomp_owners = {o for o in owners if o.startswith("accomp:")}
            owners.difference_update(accomp_owners)
            if not owners:
                self.pitch_owners.pop(pitch, None)
                commands.append(self._emit_accomp_command("note_off", pitch, position, reason_off))

        for pitch in starting:
            owners = self.pitch_owners.setdefault(pitch, set())
            was_empty = not owners
            owners.update(self._accomp_owner_id(note_id) for note_id in target_map[pitch])
            if was_empty:
                commands.append(self._emit_accomp_command("note_on", pitch, position, reason_on))

        for pitch in staying:
            owners = self.pitch_owners.setdefault(pitch, set())
            old_owners = {o for o in owners if o.startswith("accomp:")}
            new_owners = {self._accomp_owner_id(note_id) for note_id in target_map[pitch]}
            if old_owners != new_owners:
                # Note identity changes (e.g. loop wrap) but the pitch keeps
                # sounding, so no command is emitted.
                owners.difference_update(old_owners)
                owners.update(new_owners)
        return commands

    def _accomp_snapshot(self) -> dict[str, Any]:
        if self.accomp_loop_length:
            cell = self.accomp_position % self.accomp_loop_length
            loop_no = self.accomp_position // self.accomp_loop_length
        else:
            cell = 0
            loop_no = 0
        current_map = self._current_accomp_map() if self.accomp_loaded else {}
        return {
            "loaded": self.accomp_loaded,
            "running": self.accomp_running,
            "loop_length": self.accomp_loop_length,
            "position": self.accomp_position,
            "absolute_cell": self.accomp_position,
            "cell": cell,
            "cell_in_loop": cell,
            "loop": loop_no,
            "notes": [accomp_note.to_dict() for accomp_note in self.accomp_notes],
            "active_pitches": sorted(current_map),
            "active_note_ids": sorted({nid for ids in current_map.values() for nid in ids}),
        }

    def _accomp_response(self, commands: list[Command], **extra: Any) -> dict[str, Any]:
        response = {"ok": True, **self._accomp_snapshot(), **extra}
        response["commands"] = [command.to_dict() for command in commands]
        response["command_count"] = len(commands)
        response["source"] = self.source_state()
        return response

    def load_accompaniment(self, loop_length: Any, notes: Any) -> dict[str, Any]:
        with self.lock:
            # Validate everything first; a bad load leaves the old phrase and
            # position untouched.
            parsed_length = self._parse_loop_length(loop_length)
            parsed_notes = self._parse_accomp_notes(notes, parsed_length)

            self.accomp_generation += 1
            self.accomp_loop_length = parsed_length
            self.accomp_notes = parsed_notes
            self.accomp_position = 0
            self.accomp_loaded = True
            self.accomp_running = True
            commands = self._reconcile_accomp(
                self._accomp_target_map(0),
                0,
                reason_on="accomp_load_on",
                reason_off="accomp_load_off",
            )
            self._event(
                "accomp_loaded",
                f"伴奏乐句已载入：{parsed_length} 格/圈，{len(parsed_notes)} 个音；从第 0 格开练",
                loop_length=parsed_length,
                note_count=len(parsed_notes),
                command_seqs=[c.seq for c in commands],
            )
            return self._accomp_response(commands, loaded=True, changed=True)

    def advance_accompaniment(self, steps: Any = 1) -> dict[str, Any]:
        with self.lock:
            self._require_loaded_running()
            step_count = self._parse_bounded_int(
                1 if steps is None else steps,
                code="accomp_steps_invalid",
                message="steps 必须是正整数拍格",
                minimum=1,
                maximum=self.accomp_loop_length,
                details={"loop_length": self.accomp_loop_length},
            )
            boundaries: list[dict[str, Any]] = []
            commands: list[Command] = []
            start_position = self.accomp_position
            for _ in range(step_count):
                next_position = self.accomp_position + 1
                self.accomp_position = next_position
                before = set(self._current_accomp_map())
                cell_commands = self._reconcile_accomp(
                    self._accomp_target_map(next_position),
                    next_position,
                    reason_on="accomp_note_on",
                    reason_off="accomp_note_off",
                )
                after = set(self._current_accomp_map())
                commands.extend(cell_commands)
                boundaries.append(
                    {
                        "cell": next_position,
                        "cell_in_loop": next_position % self.accomp_loop_length,
                        "loop": next_position // self.accomp_loop_length,  # type: ignore[operator]
                        "note_on_pitches": sorted(after - before),
                        "note_off_pitches": sorted(before - after),
                        "command_seqs": [c.seq for c in cell_commands],
                    }
                )
            self._event(
                "accomp_advance",
                f"伴奏推进 {step_count} 格：{start_position} -> {self.accomp_position}",
                steps=step_count,
                start_position=start_position,
                position=self.accomp_position,
                command_seqs=[c.seq for c in commands],
            )
            return self._accomp_response(
                commands,
                steps=step_count,
                start_position=start_position,
                boundaries=boundaries,
            )

    def jump_accompaniment(self, position: Any) -> dict[str, Any]:
        with self.lock:
            self._require_loaded_running()
            target_position = self._parse_bounded_int(
                position,
                code="accomp_position_invalid",
                message="position 必须是非负整数绝对拍格",
                minimum=0,
            )
            old_position = self.accomp_position
            if target_position == old_position:
                return self._accomp_response(
                    [],
                    jumped=False,
                    old_position=old_position,
                    added_pitches=[],
                    removed_pitches=[],
                    message="目标拍格与当前相同，无需变化",
                )

            before_pitches = set(self._current_accomp_map())
            self.accomp_position = target_position
            commands = self._reconcile_accomp(
                self._accomp_target_map(target_position),
                target_position,
                reason_on="accomp_jump_on",
                reason_off="accomp_jump_off",
            )
            after_pitches = set(self._current_accomp_map())
            self._event(
                "accomp_jump",
                f"伴奏跳拍：{old_position} -> {target_position}（只按两位置音高差异处理）",
                old_position=old_position,
                position=target_position,
                added_pitches=sorted(after_pitches - before_pitches),
                removed_pitches=sorted(before_pitches - after_pitches),
                command_seqs=[c.seq for c in commands],
            )
            return self._accomp_response(
                commands,
                jumped=True,
                old_position=old_position,
                added_pitches=sorted(after_pitches - before_pitches),
                removed_pitches=sorted(before_pitches - after_pitches),
            )

    def stop_accompaniment(self) -> dict[str, Any]:
        with self.lock:
            if not self.accomp_loaded:
                raise EngineError(409, "accomp_not_loaded", "尚未载入伴奏乐句，无法停止")
            commands: list[Command] = []
            if self.accomp_running:
                commands = self._reconcile_accomp(
                    {},
                    self.accomp_position,
                    reason_on="accomp_note_on",
                    reason_off="accomp_stop_off",
                )
                self.accomp_running = False
                self._event(
                    "accomp_stopped",
                    "伴奏已停止；现场键仍占用的音高保留",
                    position=self.accomp_position,
                    command_seqs=[c.seq for c in commands],
                )
            return self._accomp_response(commands, stopped=True)

    def start_accompaniment(self) -> dict[str, Any]:
        with self.lock:
            if not self.accomp_loaded:
                raise EngineError(409, "accomp_not_loaded", "尚未载入伴奏乐句，无法启动")
            commands: list[Command] = []
            if not self.accomp_running:
                self.accomp_running = True
                commands = self._reconcile_accomp(
                    self._accomp_target_map(self.accomp_position),
                    self.accomp_position,
                    reason_on="accomp_start_on",
                    reason_off="accomp_note_off",
                )
                self._event(
                    "accomp_started",
                    f"伴奏已从第 {self.accomp_position} 格恢复",
                    position=self.accomp_position,
                    command_seqs=[c.seq for c in commands],
                )
            return self._accomp_response(commands, started=True)

    def unload_accompaniment(self) -> dict[str, Any]:
        with self.lock:
            if not self.accomp_loaded:
                raise EngineError(409, "accomp_not_loaded", "尚未载入伴奏乐句，无法卸载")
            commands = self._reconcile_accomp(
                {},
                self.accomp_position,
                reason_on="accomp_note_on",
                reason_off="accomp_unload_off",
            )
            self.accomp_generation += 1
            self.accomp_loaded = False
            self.accomp_running = False
            self.accomp_loop_length = None
            self.accomp_notes = []
            self.accomp_position = 0
            self._event("accomp_unloaded", "伴奏乐句已卸载；现场键占用的音高保留")
            return self._accomp_response(commands, unloaded=True)

    def accompaniment_state(self) -> dict[str, Any]:
        with self.lock:
            return {"ok": True, **self._accomp_snapshot()}

    # ------------------------------------------------------------------
    # Queries and full state
    # ------------------------------------------------------------------
    def source_state(self) -> dict[str, Any]:
        with self.lock:
            pitches = self.synth.pitches() if self.synth else []
            current = next(
                (c for c in self.connections if c["connection_id"] == self.current_connection_id),
                None,
            )
            return {
                "connected": self.connected,
                "connection_id": self.current_connection_id,
                "connection_no": self.connection_no,
                "current_connection": current,
                "pitches": pitches,
                "sounding_pitches": pitches,
                "active_pitches": pitches,
                "source": self.synth.to_dict() if self.synth else None,
            }

    def pitches(self) -> dict[str, Any]:
        with self.lock:
            state = self.source_state()
            state["ok"] = True
            # A bare list is also useful to some clients under /pitches.
            state["data"] = list(state["pitches"])
            return state

    def list_commands(
        self,
        *,
        effective_only: bool = True,
        connection_id: Optional[str] = None,
        current_connection: bool = False,
    ) -> dict[str, Any]:
        with self.lock:
            commands = list(self.commands)
            if effective_only:
                commands = [c for c in commands if c.status == "effective"]
            if current_connection:
                commands = [c for c in commands if c.connection_id == self.current_connection_id]
            elif connection_id is not None:
                commands = [c for c in commands if c.connection_id == connection_id]

            if effective_only:
                commands.sort(key=lambda c: (c.effective_seq or 10**12, c.seq))
            else:
                commands.sort(key=lambda c: c.seq)

            items = [c.to_dict() for c in commands]
            effective_all = [c for c in self.commands if c.status == "effective"]
            return {
                "ok": True,
                "count": len(items),
                "commands": items,
                "items": items,
                "effective_count_all_connections": len(effective_all),
                "current_connection_id": self.current_connection_id,
            }

    def list_events(self) -> dict[str, Any]:
        with self.lock:
            return {"ok": True, "count": len(self.events), "events": list(self.events)}

    def state(self) -> dict[str, Any]:
        with self.lock:
            held = [h.to_dict() for h in sorted(self.held.values(), key=lambda h: h.uid)]
            desired = sorted(pitch for pitch, owners in self.pitch_owners.items() if owners)
            owner_counts: dict[str, dict[str, int]] = {}
            for pitch, owners in sorted(self.pitch_owners.items()):
                owner_counts[str(pitch)] = {
                    "total": len(owners),
                    "keyboard": sum(1 for o in owners if not o.startswith("accomp:")),
                    "accompaniment": sum(1 for o in owners if o.startswith("accomp:")),
                }
            return {
                "ok": True,
                "keyboards": self.list_keyboards(),
                "transpose": dict(self.transpose),
                "held_keys": held,
                "desired_pitches": desired,
                "logical_pitches": desired,
                "pitch_owner_count": owner_counts,
                "gate": self.gate_state(),
                "accompaniment": self._accomp_snapshot(),
                "source": self.source_state(),
                "counts": {
                    "commands_total": len(self.commands),
                    "effective_commands": sum(c.status == "effective" for c in self.commands),
                    "held_commands": sum(c.status == "held" for c in self.commands),
                    "rejected_stale_commands": sum(c.status == "rejected_stale" for c in self.commands),
                },
            }


engine = DrillEngine()
