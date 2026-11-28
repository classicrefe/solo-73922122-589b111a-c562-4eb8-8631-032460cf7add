from __future__ import annotations

import unittest

from fastapi.testclient import TestClient

from app.main import app


class MidiDrillApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.client = TestClient(app)
        self.client.post("/api/reset")

    def test_held_note_keeps_press_time_transpose(self) -> None:
        self.client.put("/api/keyboards/1/transpose", json={"transpose": 2})
        pressed = self.client.post("/api/keyboards/1/press", json={"note": 60}).json()
        self.assertEqual(pressed["mapped_pitch"], 62)
        self.assertEqual(pressed["command"]["status"], "effective")

        changed = self.client.post("/api/transpose", json={"keyboard": 1, "transpose": 12}).json()
        self.assertEqual(changed["held_keys_keep_press_pitch"][0]["pitch"], 62)
        self.assertEqual(self.client.get("/api/source/pitches").json()["pitches"], [62])

        released = self.client.post("/api/release", json={"keyboard": 1, "note": 60}).json()
        self.assertEqual(released["pitch"], 62)
        self.assertEqual(self.client.get("/api/source/pitches").json()["pitches"], [])

    def test_shared_pitch_reference_count_and_out_of_range_mute(self) -> None:
        self.client.post("/api/keyboards/2/transpose", json={"transpose": 12})
        first = self.client.post("/api/press", json={"keyboard": 1, "note": 60}).json()
        second = self.client.post("/api/press", json={"keyboard": 2, "note": 48}).json()
        self.assertTrue(first["note_on_created"])
        self.assertFalse(second["note_on_created"])
        self.assertEqual(self.client.get("/api/source/pitches").json()["pitches"], [60])

        self.assertFalse(
            self.client.post("/api/release", json={"keyboard": 1, "note": 60}).json()["note_off_created"]
        )
        self.assertEqual(self.client.get("/api/source/pitches").json()["pitches"], [60])
        self.assertTrue(
            self.client.post("/api/keyboards/2/release", json={"note": 48}).json()["note_off_created"]
        )
        self.assertEqual(self.client.get("/api/source/pitches").json()["pitches"], [])

        self.client.put("/api/keyboards/1/transpose", json={"transpose": 24})
        muted = self.client.post("/api/keyboards/1/press", json={"note": 120}).json()
        self.assertTrue(muted["muted"])
        self.assertIsNone(muted["command"])
        release = self.client.post("/api/keyboards/1/release", json={"note": 120}).json()
        self.assertFalse(release["note_off_created"])

        raw_out_of_range = self.client.post("/api/press", json={"keyboard": 1, "note": 128}).json()
        self.assertTrue(raw_out_of_range["muted"])
        self.assertIsNone(raw_out_of_range["command"])

    def test_held_commands_flush_in_original_order(self) -> None:
        self.client.post("/api/gate/hold-next")
        self.client.post("/api/keyboards/1/press", json={"note": 60})
        self.client.post("/api/keyboards/1/press", json={"note": 64})
        self.client.post("/api/keyboards/1/release", json={"note": 60})
        self.client.post("/api/keyboards/1/release", json={"note": 64})
        self.assertEqual(self.client.get("/api/gate").json()["pending_count"], 4)
        self.assertEqual(self.client.get("/api/source/pitches").json()["pitches"], [])

        released = self.client.post("/api/gate/release", json={}).json()
        self.assertEqual(
            [(c["seq"], c["type"], c["pitch"]) for c in released["delivered"]],
            [(1, "note_on", 60), (2, "note_on", 64), (3, "note_off", 60), (4, "note_off", 64)],
        )
        self.assertEqual(released["source_received_seq"], [1, 2, 3, 4])

    def test_reconnect_snapshot_restores_and_old_connection_is_fenced(self) -> None:
        self.client.post("/api/gate/hold-next")
        old = self.client.post("/api/keyboards/1/press", json={"note": 60}).json()
        self.assertEqual(old["command"]["connection_id"], "conn-1")
        self.client.post("/api/keyboards/2/transpose", json={"transpose": 12})
        overlap = self.client.post("/api/press", json={"keyboard": 2, "note": 48}).json()
        self.assertFalse(overlap["note_on_created"])

        self.client.post("/api/source/disconnect")
        reconnected = self.client.post("/api/source/reconnect").json()
        self.assertEqual(reconnected["connection_id"], "conn-2")
        self.assertEqual([c["pitch"] for c in reconnected["snapshot_note_on"]], [60])
        self.assertEqual(self.client.get("/api/source/pitches").json()["pitches"], [60])

        on64 = self.client.post("/api/keyboards/1/press", json={"note": 64}).json()
        off64 = self.client.post("/api/keyboards/1/release", json={"note": 64}).json()
        self.assertEqual(on64["command"]["connection_id"], "conn-2")
        self.assertEqual(off64["command"]["connection_id"], "conn-2")

        old_release = self.client.post("/api/gate/release", json={"connection_id": "conn-1"}).json()
        self.assertEqual(old_release["rejected_count"], 1)
        self.assertEqual(old_release["delivered_count"], 0)
        self.assertEqual(self.client.get("/api/source/pitches").json()["pitches"], [60])

        released = self.client.post("/api/gate/release", json={}).json()
        self.assertEqual(
            [(c["type"], c["pitch"], c["connection_id"]) for c in released["delivered"]],
            [("note_on", 64, "conn-2"), ("note_off", 64, "conn-2")],
        )
        self.assertEqual(self.client.get("/api/source/pitches").json()["pitches"], [60])

        self.client.post("/api/keyboards/1/release", json={"note": 60})
        self.client.post("/api/keyboards/2/release", json={"note": 48})
        effective = self.client.get("/api/source/commands").json()["commands"]
        self.assertEqual(
            [(c["connection_id"], c["type"], c["pitch"]) for c in effective],
            [
                ("conn-2", "note_on", 60),
                ("conn-2", "note_on", 64),
                ("conn-2", "note_off", 64),
                ("conn-2", "note_off", 60),
            ],
        )


if __name__ == "__main__":
    unittest.main()
