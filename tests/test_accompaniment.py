from __future__ import annotations

import time
import unittest

from fastapi.testclient import TestClient

from app.engine import DrillEngine
from app.main import app

# A 4-cell loop:
#   pitch 60 active cells [0, 1)   -> sounds at cells 0,1
#   pitch 64 active cells [2, 4)   -> sounds at cells 2,3 (end cell == loop length)
#   pitch 67 active cells [1, 3)   -> sounds at cells 1,2
LOOP = 4
NOTES = [
    {"pitch": 60, "start_cell": 0, "end_cell": 2},
    {"pitch": 64, "start_cell": 2, "end_cell": 4},
    {"pitch": 67, "start_cell": 1, "end_cell": 3},
]


def pitches(client: TestClient) -> list[int]:
    return client.get("/api/source/pitches").json()["pitches"]


def load(client: TestClient, loop_length: int = LOOP, notes: list[dict] | None = None) -> dict:
    return client.post(
        "/api/accompaniment/load",
        json={"loop_length": loop_length, "notes": notes if notes is not None else NOTES},
    ).json()


class AccompanimentApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.client = TestClient(app)
        self.client.post("/api/reset")

    def test_load_starts_practice_at_cell_zero(self) -> None:
        result = load(self.client)
        self.assertTrue(result["loaded"])
        self.assertEqual(result["position"], 0)
        self.assertEqual(result["cell_in_loop"], 0)
        self.assertEqual(result["loop"], 0)
        self.assertTrue(result["running"])
        # Cell 0: only pitch 60 sounds.
        self.assertEqual(pitches(self.client), [60])
        self.assertEqual(result["active_pitches"], [60])
        on = result["commands"][0]
        self.assertEqual((on["type"], on["pitch"], on["owner"], on["reason"]),
                         ("note_on", 60, "accompaniment", "accomp_load_on"))
        self.assertEqual((on["cell"], on["loop"]), (0, 0))
        # Status and dedicated position endpoint agree.
        status = self.client.get("/api/accompaniment").json()
        self.assertEqual(status["absolute_cell"], 0)
        position = self.client.get("/api/accompaniment/position").json()
        self.assertEqual(position["position"], 0)

    def test_advance_whole_cells_with_boundary_commands_and_wrap(self) -> None:
        load(self.client)
        # 0 -> 1 : 67 starts; 60 keeps sounding.
        r1 = self.client.post("/api/accompaniment/advance", json={"steps": 1}).json()
        self.assertEqual(r1["position"], 1)
        self.assertEqual(pitches(self.client), [60, 67])
        self.assertEqual([(c["type"], c["pitch"]) for c in r1["commands"]], [("note_on", 67)])

        # 1 -> 2 : 60 stops, 64 starts; 67 keeps sounding.
        r2 = self.client.post("/api/accompaniment/advance").json()  # default steps = 1
        self.assertEqual(r2["position"], 2)
        self.assertEqual(pitches(self.client), [64, 67])
        self.assertEqual(
            sorted((c["type"], c["pitch"]) for c in r2["commands"]),
            [("note_off", 60), ("note_on", 64)],
        )
        # Stops are emitted before starts within the same cell.
        self.assertEqual([c["type"] for c in r2["commands"]], ["note_off", "note_on"])

        # 2 -> 3 : 67 stops.
        r3 = self.client.post("/api/accompaniment/advance?steps=1").json()
        self.assertEqual(r3["position"], 3)
        self.assertEqual(pitches(self.client), [64])
        self.assertEqual([(c["type"], c["pitch"]) for c in r3["commands"]], [("note_off", 67)])

        # 3 -> 4 (wraps into loop 1, cell 0): 64 stops, 60 starts again.
        r4 = self.client.post("/api/accompaniment/advance", json={"steps": 1}).json()
        self.assertEqual(r4["position"], 4)
        self.assertEqual((r4["cell_in_loop"], r4["loop"]), (0, 1))
        self.assertEqual(pitches(self.client), [60])
        self.assertEqual(
            sorted((c["type"], c["pitch"]) for c in r4["commands"]),
            [("note_off", 64), ("note_on", 60)],
        )
        wrap_on = [c for c in r4["commands"] if c["pitch"] == 60][0]
        self.assertEqual((wrap_on["cell"], wrap_on["loop"]), (4, 1))

    def test_advance_multi_cell_full_loop_limits_and_boundaries(self) -> None:
        load(self.client)
        # A full loop in one request is allowed (single request max one loop).
        full = self.client.post("/api/accompaniment/advance", json={"steps": LOOP}).json()
        self.assertEqual(full["position"], LOOP)
        self.assertEqual(pitches(self.client), [60])  # back at cell 0 content
        self.assertEqual(len(full["boundaries"]), LOOP)
        # Every boundary reports its own start/stop pitch changes.
        self.assertEqual(
            [(b["cell_in_loop"], b["note_on_pitches"], b["note_off_pitches"]) for b in full["boundaries"]],
            [
                (1, [67], []),
                (2, [64], [60]),
                (3, [], [67]),
                (0, [60], [64]),
            ],
        )
        # More than one loop in a request is rejected.
        bad = self.client.post("/api/accompaniment/advance", json={"steps": LOOP + 1})
        self.assertEqual(bad.status_code, 422)
        self.assertEqual(bad.json()["error"], "accomp_steps_invalid")
        zero = self.client.post("/api/accompaniment/advance", json={"steps": 0})
        self.assertEqual(zero.status_code, 422)
        # Failed advance leaves position untouched.
        self.assertEqual(self.client.get("/api/accompaniment/position").json()["position"], LOOP)

    def test_jump_cost_independent_of_loops_crossed(self) -> None:
        load(self.client)  # cell 0 sounding {60}
        # Jump 137 -> loop 34, cell 1 -> sounding {60, 67}. Only 67 starts.
        jump = self.client.post("/api/accompaniment/jump", json={"position": 137}).json()
        self.assertTrue(jump["jumped"])
        self.assertEqual((jump["position"], jump["cell_in_loop"], jump["loop"]), (137, 1, 34))
        self.assertEqual(pitches(self.client), [60, 67])
        self.assertEqual([(c["type"], c["pitch"]) for c in jump["commands"]], [("note_on", 67)])
        self.assertEqual(jump["added_pitches"], [67])
        self.assertEqual(jump["removed_pitches"], [])

        # A far jump across thousands of loops still yields a constant-size diff.
        far = self.client.post("/api/accompaniment/jump", json={"position": 100_002}).json()
        # 100002 % 4 = 2 -> sounding {64, 67}.
        self.assertEqual(far["cell_in_loop"], 2)
        self.assertEqual(pitches(self.client), [64, 67])
        self.assertEqual(len(far["commands"]), 2)  # 60 off, 64 on; 67 stays
        self.assertEqual(far["removed_pitches"], [60])
        self.assertEqual(far["added_pitches"], [64])

        # Jump to an equivalent cell in another loop: position changes but the
        # sounding pitch set is identical, so no commands are produced.
        same = self.client.post("/api/accompaniment/jump", json={"position": 6}).json()
        self.assertEqual(same["cell_in_loop"], 2)
        self.assertTrue(same["jumped"])
        self.assertEqual(same["position"], 6)
        self.assertEqual(same["commands"], [])
        self.assertEqual(pitches(self.client), [64, 67])

    def test_jump_rejects_negative_position(self) -> None:
        load(self.client)
        resp = self.client.post("/api/accompaniment/jump", json={"position": -1})
        self.assertEqual(resp.status_code, 422)
        self.assertEqual(resp.json()["error"], "accomp_position_invalid")
        self.assertEqual(self.client.get("/api/accompaniment/position").json()["position"], 0)

    def test_invalid_load_keeps_original_phrase_and_cell(self) -> None:
        load(self.client)
        self.client.post("/api/accompaniment/advance", json={"steps": 2})  # position 2
        before_commands = len(self.client.get("/api/source/commands?all=true").json()["commands"])

        bad_cases = [
            {"loop_length": 0, "notes": NOTES},                       # non-positive length
            {"loop_length": 4, "notes": []},                         # empty notes
            {"loop_length": 4, "notes": "not-a-list"},               # wrong notes type
            {"loop_length": 4, "notes": [{"pitch": 60}]},            # missing cells
            {"loop_length": 4, "notes": [{"pitch": 60, "start_cell": 2, "end_cell": 1}]},  # start >= end
            {"loop_length": 4, "notes": [{"pitch": 60, "start_cell": 0, "end_cell": 5}]},  # end > length
            {"loop_length": 4, "notes": [{"pitch": 128, "start_cell": 0, "end_cell": 1}]},  # pitch out of MIDI
            {"loop_length": 4, "notes": [{"pitch": 60, "start_cell": -1, "end_cell": 1}]},  # negative cell
        ]
        for body in bad_cases:
            resp = self.client.post("/api/accompaniment/load", json=body)
            self.assertEqual(resp.status_code, 422, body)

        # Original phrase and position survive every rejected load.
        status = self.client.get("/api/accompaniment").json()
        self.assertEqual(status["loop_length"], LOOP)
        self.assertEqual(status["position"], 2)
        self.assertEqual(len(status["notes"]), 3)
        after_commands = len(self.client.get("/api/source/commands?all=true").json()["commands"])
        self.assertEqual(after_commands, before_commands)

    def test_note_names_and_field_aliases_accepted(self) -> None:
        resp = self.client.post(
            "/api/accompaniment/load",
            json={
                "loopLength": 2,
                "notes": [
                    {"pitch": "C4", "startCell": 0, "endCell": 1},       # C4 == 60
                    {"midi": 67, "start": 1, "to": 2},                    # G4 == 67
                ],
            },
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()["active_pitches"], [60])

    def test_keyboard_and_accompaniment_share_voices(self) -> None:
        # Keyboard holds pitch 60 first.
        pressed = self.client.post("/api/keyboards/1/press", json={"note": 60}).json()
        self.assertTrue(pressed["note_on_created"])
        # Loading an accompaniment that also needs 60 at cell 0 must not send
        # a second note_on for 60.
        loaded = load(self.client)
        self.assertEqual([c["pitch"] for c in loaded["commands"]], [])  # 60 already sounding
        self.assertEqual(pitches(self.client), [60])
        state = self.client.get("/api/state").json()
        owners = state["pitch_owner_count"]["60"]
        self.assertEqual(owners, {"total": 2, "keyboard": 1, "accompaniment": 1})

        # Advance to cell 2: accompaniment drops 60, but the keyboard still
        # holds it, so no note_off is emitted and 60 keeps sounding.
        advanced = self.client.post("/api/accompaniment/advance", json={"steps": 2}).json()
        self.assertEqual([c["pitch"] for c in advanced["commands"]], [67, 64])
        self.assertIn(60, pitches(self.client))
        # Releasing the keyboard key now finally stops 60.
        released = self.client.post("/api/keyboards/1/release", json={"note": 60}).json()
        self.assertTrue(released["note_off_created"])
        self.assertNotIn(60, pitches(self.client))

    def test_same_cell_handoff_same_pitch_keeps_sounding(self) -> None:
        # Two notes on the same pitch: one ends where the next begins at cell 2.
        handoff_notes = [
            {"pitch": 72, "start_cell": 0, "end_cell": 2},
            {"pitch": 72, "start_cell": 2, "end_cell": 4},
        ]
        loaded = load(self.client, notes=handoff_notes)
        self.assertEqual(pitches(self.client), [72])
        # Crossing the handoff boundary emits no command at all.
        advanced = self.client.post("/api/accompaniment/advance", json={"steps": 2}).json()
        self.assertEqual(advanced["commands"], [])
        self.assertEqual(pitches(self.client), [72])
        # The owner identity was rotated but the voice is continuous.
        status = self.client.get("/api/accompaniment").json()
        self.assertEqual(status["position"], 2)
        # Loop wrap of the same sustained pitch is likewise silent.
        wrapped = self.client.post("/api/accompaniment/advance", json={"steps": 2}).json()
        self.assertEqual(wrapped["commands"], [])
        self.assertEqual(pitches(self.client), [72])

    def test_stop_preserves_live_key_voices(self) -> None:
        self.client.post("/api/keyboards/1/press", json={"note": 60})
        load(self.client)  # accomp also sounds 60 (+ owns it) at cell 0
        self.client.post("/api/accompaniment/advance", json={"steps": 1})  # cell 1: 60 + 67
        self.assertEqual(pitches(self.client), [60, 67])

        stopped = self.client.post("/api/accompaniment/stop").json()
        self.assertFalse(stopped["running"])
        # 67 (accompaniment only) is stopped; 60 keeps sounding because the
        # live keyboard key still owns it -> no note_off for 60.
        self.assertEqual([(c["type"], c["pitch"]) for c in stopped["commands"]],
                         [("note_off", 67)])
        self.assertEqual(pitches(self.client), [60])

        # Advancing while stopped is refused.
        refused = self.client.post("/api/accompaniment/advance", json={"steps": 1})
        self.assertEqual(refused.status_code, 409)
        self.assertEqual(refused.json()["error"], "accomp_stopped")

        # Restart re-sounds accompaniment pitches that are not already held.
        restarted = self.client.post("/api/accompaniment/start").json()
        self.assertTrue(restarted["running"])
        self.assertEqual([c["pitch"] for c in restarted["commands"]], [67])  # 60 still held
        self.assertEqual(pitches(self.client), [60, 67])

    def test_gate_withholds_and_releases_accompaniment_commands(self) -> None:
        self.client.post("/api/gate/hold")
        loaded = load(self.client)
        self.assertEqual(loaded["commands"][0]["status"], "held")
        self.assertEqual(pitches(self.client), [])  # withheld from the source

        advanced = self.client.post("/api/accompaniment/advance", json={"steps": 2}).json()
        self.assertTrue(all(c["status"] == "held" for c in advanced["commands"]))
        held = self.client.get("/api/gate").json()
        # load on60, cell1 on67, cell2 off60+on64 -> 4 held commands
        self.assertEqual(held["pending_count"], 4)

        released = self.client.post("/api/gate/release", json={}).json()
        self.assertEqual(
            [(c["seq"], c["type"], c["pitch"]) for c in released["delivered"]],
            [(1, "note_on", 60), (2, "note_on", 67), (3, "note_off", 60), (4, "note_on", 64)],
        )
        self.assertEqual(pitches(self.client), [64, 67])

    def test_reconnect_snapshot_includes_accompaniment(self) -> None:
        load(self.client)  # 60 sounds via accompaniment
        self.client.post("/api/keyboards/1/press", json={"note": 67})  # live key 67
        self.client.post("/api/source/disconnect")
        reconnected = self.client.post("/api/source/reconnect").json()
        restored = sorted(c["pitch"] for c in reconnected["snapshot_note_on"])
        self.assertEqual(restored, [60, 67])  # both keyboard and accompaniment
        self.assertEqual(pitches(self.client), [60, 67])

        # After stopping the accompaniment and reconnecting, only the live key
        # pitch is restored.
        self.client.post("/api/accompaniment/stop")  # 60 removed (gate open, effective)
        self.client.post("/api/source/disconnect")
        again = self.client.post("/api/source/reconnect").json()
        self.assertEqual([c["pitch"] for c in again["snapshot_note_on"]], [67])
        self.assertEqual(pitches(self.client), [67])

    def test_unload_removes_accompaniment_keeps_keyboard(self) -> None:
        self.client.post("/api/keyboards/1/press", json={"note": 60})
        load(self.client)
        self.client.post("/api/accompaniment/advance", json={"steps": 1})  # 60,67
        unloaded = self.client.post("/api/accompaniment/unload").json()
        self.assertFalse(unloaded["loaded"])
        # 67 fully removed; 60 stays because the keyboard owns it.
        self.assertEqual(pitches(self.client), [60])
        # Operations on the unloaded accompaniment are refused.
        self.assertEqual(self.client.post("/api/accompaniment/advance").status_code, 409)
        # A fresh load starts again from cell 0.
        reloaded = load(self.client)
        self.assertEqual(reloaded["position"], 0)

    def test_reset_clears_accompaniment(self) -> None:
        load(self.client)
        self.client.post("/api/accompaniment/advance", json={"steps": 3})
        self.client.post("/api/reset")
        status = self.client.get("/api/accompaniment").json()
        self.assertFalse(status["loaded"])
        self.assertEqual(status["position"], 0)
        self.assertEqual(pitches(self.client), [])


class AccompanimentEngineTests(unittest.TestCase):
    def test_jump_scaling_is_linear_in_note_count_not_cells(self) -> None:
        engine = DrillEngine()
        loop_length = 1_000
        notes = [
            {"pitch": 30 + i, "start_cell": i * 10, "end_cell": i * 10 + 10}
            for i in range(50)
        ]
        engine.load_accompaniment(loop_length, notes)
        start = time.perf_counter()
        # Cross 100,000 cells (100 loops) in one jump.
        result = engine.jump_accompaniment(100_000 + 37)
        elapsed_ms = (time.perf_counter() - start) * 1000
        self.assertEqual(result["position"], 100_037)
        # The diff touches at most the notes at two cells, never 100k cells.
        self.assertLessEqual(len(result["commands"]), 2 * 2)
        self.assertLess(elapsed_ms, 100)


if __name__ == "__main__":
    unittest.main()
