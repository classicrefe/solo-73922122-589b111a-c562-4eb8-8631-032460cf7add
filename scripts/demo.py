#!/usr/bin/env python3
"""Standard-library API walkthrough and smoke test.

Examples:
    python scripts/demo.py
    python scripts/demo.py --base-url http://localhost:8000
    API_BASE_URL=http://localhost:8000 python scripts/demo.py
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from typing import Any


class Api:
    def __init__(self, base_url: str) -> None:
        self.base_url = base_url.rstrip("/")

    def request(self, method: str, path: str, body: Any = None) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            raise AssertionError(f"{method} {path} -> HTTP {exc.code}: {raw}") from exc

    def get(self, path: str) -> dict[str, Any]:
        return self.request("GET", path)

    def post(self, path: str, body: Any = None) -> dict[str, Any]:
        return self.request("POST", path, body if body is not None else {})

    def put(self, path: str, body: Any = None) -> dict[str, Any]:
        return self.request("PUT", path, body if body is not None else {})


def check(condition: bool, message: str, detail: Any = None) -> None:
    if not condition:
        raise AssertionError(f"断言失败：{message}; detail={json.dumps(detail, ensure_ascii=False)}")
    print(f"  ✅ {message}")


def section(title: str) -> None:
    print("\n" + "=" * 78)
    print(title)
    print("=" * 78)


def scenario_fixed_transpose(api: Api) -> None:
    section("场景 1：合奏换调时，已按住的音保留按下时映射的音高")
    api.post("/api/reset")
    api.put("/api/keyboards/1/transpose", {"transpose": 2})

    pressed = api.post("/api/keyboards/1/press", {"note": 60})
    print("  press 60 @ +2 ->", pressed["mapped_pitch"], pressed["command"]["status"])
    check(pressed["mapped_pitch"] == 62, "新按下的 C4 映射到 D4/MIDI 62", pressed)
    check(pressed["command"]["status"] == "effective", "直连模式下起音指令立即生效", pressed)

    changed = api.put("/api/keyboards/1/transpose", {"transpose": 12})
    held_pitch = changed["held_keys_keep_press_pitch"][0]["pitch"]
    check(held_pitch == 62, "移调改为 +12 后，已按住的音仍是 62", changed)

    state = api.get("/api/state")
    check(state["source"]["pitches"] == [62], "音源仍在响旧映射音高 62", state["source"])

    released = api.post("/api/keyboards/1/release", {"note": 60})
    check(released["pitch"] == 62, "松键仍按按下时的 62 发止音", released)
    check(api.get("/api/source/pitches")["pitches"] == [], "止音后音源为空")


def scenario_reference_count_and_range(api: Api) -> None:
    section("场景 2：多键同音高只起音一次，最后一键松开才止音；超范围静音")
    api.post("/api/reset")
    api.post("/api/transpose", {"keyboard": 1, "transpose": 0})
    api.post("/api/transpose", {"keyboard": 2, "transpose": 12})

    first = api.post("/api/press", {"keyboard": 1, "note": 60})
    second = api.post("/api/press", {"keyboard": 2, "note": 48})
    check(first["note_on_created"] is True, "键盘1 note60 首次占用 pitch60，生成一次 note_on", first)
    check(second["mapped_pitch"] == 60 and second["note_on_created"] is False,
          "键盘2 note48 +12 也到 pitch60，但不再起音", second)
    check(api.get("/api/source/pitches")["pitches"] == [60], "音源只有 pitch60 在响")

    release_first = api.post("/api/release", {"keyboard": 1, "note": 60})
    check(release_first["note_off_created"] is False, "松键盘1后仍有键盘2占用，不发 note_off", release_first)
    check(api.get("/api/source/pitches")["pitches"] == [60], "pitch60 继续响")

    release_second = api.post("/api/keyboards/2/release", {"note": 48})
    check(release_second["note_off_created"] is True, "最后一个占用键松开，才生成 note_off", release_second)
    check(api.get("/api/source/pitches")["pitches"] == [], "pitch60 已止音")

    api.post("/api/keyboards/1/transpose", {"transpose": 24})
    muted = api.post("/api/keyboards/1/press", {"note": 120})
    check(muted["mapped_pitch"] == 144 and muted["muted"] is True, "120+24=144 超出 MIDI 范围，静音", muted)
    check(muted["command"] is None, "超范围按键不产生音源起止音指令", muted)
    muted_release = api.post("/api/keyboards/1/release", {"note": 120})
    check(muted_release["note_off_created"] is False, "静音键松开也不产生 note_off", muted_release)


def scenario_hold_order(api: Api) -> None:
    section("场景 3：下一条指令暂扣；连接未断时手动放行并按原顺序收齐")
    api.post("/api/reset")
    armed = api.post("/api/gate/hold-next")
    check(armed["mode"] == "armed", "已武装 hold-next，等待第一条指令", armed)

    p1 = api.post("/api/keyboards/1/press", {"note": 60})
    check(p1["command"]["status"] == "held", "第一条 note_on 发出后被暂扣", p1)
    check(api.get("/api/gate")["mode"] == "holding", "暂扣后闸门保持关闭，后续弹奏也排队")

    api.post("/api/keyboards/1/press", {"note": 64})
    api.post("/api/keyboards/1/release", {"note": 60})
    api.post("/api/keyboards/1/release", {"note": 64})
    check(api.get("/api/source/pitches")["pitches"] == [], "放行前模拟音源没有收到指令")

    gate = api.get("/api/gate")
    check(gate["pending_count"] == 4, "共暂扣 4 条起止音指令", gate)

    released = api.post("/api/gate/release", {})
    expected_types = [
        (1, "note_on", 60),
        (2, "note_on", 64),
        (3, "note_off", 60),
        (4, "note_off", 64),
    ]
    actual = [(c["seq"], c["type"], c["pitch"]) for c in released["delivered"]]
    check(actual == expected_types, "放行内容严格保持弹奏原始顺序", actual)
    check(released["source_received_seq"] == [1, 2, 3, 4], "模拟音源按同一顺序收齐", released)
    check(api.get("/api/source/pitches")["pitches"] == [], "顺序执行 on/on/off/off 后最终为空")


def scenario_reconnect_fence(api: Api) -> None:
    section("场景 4：重连音源从静音快照恢复；旧连接暂扣指令放行也失效")
    api.post("/api/reset")
    api.post("/api/gate/hold-next")
    old = api.post("/api/keyboards/1/press", {"note": 60})
    api.post("/api/keyboards/2/transpose", {"transpose": 12})
    overlap = api.post("/api/keyboards/2/press", {"note": 48})
    check(old["command"]["connection_id"] == "conn-1", "暂扣指令属于初始 conn-1", old)
    check(overlap["note_on_created"] is False, "第二个键共享 pitch60，不生成第二条 on")

    api.post("/api/source/disconnect")
    reconnected = api.post("/api/source/reconnect")
    check(reconnected["connection_id"] == "conn-2", "重连后使用新的连接代际 conn-2", reconnected)
    check([c["pitch"] for c in reconnected["snapshot_note_on"]] == [60],
          "只补回重连当时仍应响的 pitch60", reconnected)
    check(api.get("/api/source/pitches")["pitches"] == [60], "新音源从静音开始并已补回 pitch60")

    on64 = api.post("/api/keyboards/1/press", {"note": 64})
    off64 = api.post("/api/keyboards/1/release", {"note": 64})
    check(on64["command"]["connection_id"] == "conn-2" and on64["command"]["status"] == "held",
          "重连后的新弹奏属于 conn-2 并继续暂扣", on64)
    check(off64["command"]["connection_id"] == "conn-2", "对应的新止音也属于 conn-2", off64)

    old_release = api.post("/api/gate/release", {"connection_id": "conn-1"})
    check(old_release["delivered_count"] == 0 and old_release["rejected_count"] == 1,
          "手动放行旧 conn-1 指令时被连接栅栏拒绝", old_release)
    old_command = api.get("/api/commands?all=true")["commands"][0]
    check(old_command["status"] == "rejected_stale", "旧指令状态为 rejected_stale", old_command)
    check(api.get("/api/source/pitches")["pitches"] == [60], "旧指令没有在 conn-2 上产生效果")

    released = api.post("/api/gate/release", {})
    actual = [(c["seq"], c["type"], c["pitch"], c["connection_id"]) for c in released["delivered"]]
    check(actual == [(3, "note_on", 64, "conn-2"), (4, "note_off", 64, "conn-2")],
          "总放行只按原顺序送达 conn-2 的新指令", actual)
    check(api.get("/api/source/pitches")["pitches"] == [60], "64 已按 on/off 顺序起落，仍保留快照恢复的 60")

    # Release the two keys represented by the reconnect snapshot.
    api.post("/api/gate/release", {})  # already open; harmless no-op
    api.post("/api/keyboards/1/release", {"note": 60})
    api.post("/api/keyboards/2/release", {"note": 48})
    check(api.get("/api/source/pitches")["pitches"] == [], "最后松开快照中的所有占用键后止音")

    effective = api.get("/api/source/commands")["commands"]
    summary = [(c["connection_id"], c["type"], c["pitch"]) for c in effective]
    check(
        summary == [
            ("conn-2", "note_on", 60),
            ("conn-2", "note_on", 64),
            ("conn-2", "note_off", 64),
            ("conn-2", "note_off", 60),
        ],
        "生效历史只包含快照和新连接指令，不含 conn-1 旧指令",
        summary,
    )


def scenario_accompaniment(api: Api) -> None:
    section("场景 5：循环伴奏按格推进，跨圈同音/同格交接不重复发令，与键盘共用音源")
    api.post("/api/reset")
    # 4 格一圈：60 响格 0-1；67 响格 1-2；64 响格 2-3（止格填圈长）。
    phrase = {
        "loop_length": 4,
        "notes": [
            {"pitch": 60, "start_cell": 0, "end_cell": 2},
            {"pitch": 67, "start_cell": 1, "end_cell": 3},
            {"pitch": 64, "start_cell": 2, "end_cell": 4},
        ],
    }
    loaded = api.post("/api/accompaniment/load", phrase)
    check(loaded["position"] == 0 and loaded["active_pitches"] == [60],
          "乐句载入后从第 0 格开练，第 0 格只有 60 响", loaded)
    check(api.get("/api/source/pitches")["pitches"] == [60], "模拟音源立即响起 60")

    step1 = api.post("/api/accompaniment/advance", {"steps": 1})
    check(step1["position"] == 1 and api.get("/api/source/pitches")["pitches"] == [60, 67],
          "推进到第 1 格：67 起音，60 保持", step1)

    # 键盘也占用 64：下一格伴奏需要 64 时不应再起一次音。
    api.post("/api/keyboards/2/press", {"note": 64})
    step2 = api.post("/api/accompaniment/advance", {"steps": 1})
    emitted = [(c["type"], c["pitch"]) for c in step2["commands"]]
    check(step2["position"] == 2, "推进到第 2 格", step2)
    check(("note_on", 64) not in emitted, "64 已由键盘占用，伴奏不重复起音", emitted)
    check(("note_off", 60) in emitted, "60 在第 2 格止音", emitted)
    check(sorted(api.get("/api/source/pitches")["pitches"]) == [64, 67], "音源为 64、67")

    # 一次推进整圈（单次最多一圈），跨圈回到第 0 格内容。
    full = api.post("/api/accompaniment/advance", {"steps": 4})
    check(full["position"] == 6 and full["cell_in_loop"] == 2 and full["loop"] == 1,
          "再推进 4 格后位于第 6 格（第 2 圈圈内第 2 格）", full)
    check(len(full["boundaries"]) == 4, "逐格返回 4 个边界的起止音变化", full["boundaries"])

    # 松开现场键，避免它的占用影响下面的交接观察。
    api.post("/api/keyboards/2/release", {"note": 64})

    # 同格交接：同音高一个音在格 2 结束、另一个在格 2 开始，全程不发令。
    handoff = api.post(
        "/api/accompaniment/load",
        {
            "loop_length": 4,
            "notes": [
                {"pitch": 72, "start_cell": 0, "end_cell": 2},
                {"pitch": 72, "start_cell": 2, "end_cell": 4},
            ],
        },
    )
    check(api.get("/api/source/pitches")["pitches"] == [72], "交接乐句第 0 格 72 响", handoff)
    cross = api.post("/api/accompaniment/advance", {"steps": 4})
    check(cross["commands"] == [], "跨过同格交接和跨圈边界，72 持续响、零指令", cross)
    check(api.get("/api/source/pitches")["pitches"] == [72], "72 始终在响")

    # 非法载入保留原乐句和拍格。
    before = api.get("/api/accompaniment")
    bad = api_raw_post(api, "/api/accompaniment/load",
                       {"loop_length": 4, "notes": [{"pitch": 60, "start_cell": 3, "end_cell": 1}]})
    check(bad["status"] == 422, "start>=end 的非法音返回 422", bad)
    after = api.get("/api/accompaniment")
    check(after["loop_length"] == before["loop_length"] and after["position"] == before["position"],
          "非法载入后原乐句和拍格位置保留", {"before": before["position"], "after": after["position"]})


def scenario_accompaniment_jump(api: Api) -> None:
    section("场景 6：跳到任意非负绝对拍格，只处理两位置音高差异，与跨越圈数无关")
    api.post("/api/reset")
    api.post(
        "/api/accompaniment/load",
        {
            "loop_length": 4,
            "notes": [
                {"pitch": 60, "start_cell": 0, "end_cell": 2},
                {"pitch": 67, "start_cell": 1, "end_cell": 3},
                {"pitch": 64, "start_cell": 2, "end_cell": 4},
            ],
        },
    )
    # 跳到 137：137 % 4 = 1 -> 应响 60、67；相对第 0 格只新增 67。
    jump = api.post("/api/accompaniment/jump", {"position": 137})
    check(jump["cell_in_loop"] == 1 and jump["loop"] == 34, "137 = 第 34 圈圈内第 1 格", jump)
    check([(c["type"], c["pitch"]) for c in jump["commands"]] == [("note_on", 67)],
          "跨 34 圈只发出 1 条差异指令（67 起音）", jump)
    check(api.get("/api/source/pitches")["pitches"] == [60, 67], "音源为 60、67")

    # 再跳十万格量级，指令数仍只取决于两位置音高集合。
    far = api.post("/api/accompaniment/jump", {"position": 100002})  # % 4 = 2 -> 64、67
    check(far["added_pitches"] == [64] and far["removed_pitches"] == [60],
          "远距离跳转只返回新增/消失音高", far)
    check(len(far["commands"]) == 2, "与跨越圈数无关，仅 2 条差异指令", far)
    check(api.get("/api/source/pitches")["pitches"] == [64, 67], "音源切到 64、67")

    same = api.post("/api/accompaniment/jump", {"position": 6})  # 同样是圈内第 2 格
    check(same["commands"] == [], "跳到等价格位：应响音高不变，零指令", same)
    check(api.get("/api/accompaniment/position")["position"] == 6, "可查当前绝对拍格 = 6")

    bad = api_raw_post(api, "/api/accompaniment/jump", {"position": -3})
    check(bad["status"] == 422, "负拍格返回 422", bad)


def scenario_accompaniment_stop_and_reconnect(api: Api) -> None:
    section("场景 7：停伴奏保留现场键；暂扣/放行与重连快照都把伴奏算上")
    api.post("/api/reset")
    api.post("/api/keyboards/1/press", {"note": 60})  # 现场键占用 60
    api.post(
        "/api/accompaniment/load",
        {
            "loop_length": 4,
            "notes": [
                {"pitch": 60, "start_cell": 0, "end_cell": 2},
                {"pitch": 67, "start_cell": 1, "end_cell": 3},
            ],
        },
    )
    api.post("/api/accompaniment/advance", {"steps": 1})  # 第 1 格：60、67
    check(api.get("/api/source/pitches")["pitches"] == [60, 67], "合练时音源为 60、67")

    stopped = api.post("/api/accompaniment/stop")
    check([(c["type"], c["pitch"]) for c in stopped["commands"]] == [("note_off", 67)],
          "停伴奏只撤伴奏独有的 67；60 由现场键保留", stopped)
    check(api.get("/api/source/pitches")["pitches"] == [60], "60 仍由键盘占用而响")

    restarted = api.post("/api/accompaniment/start")
    check([(c["type"], c["pitch"]) for c in restarted["commands"]] == [("note_on", 67)],
          "恢复伴奏只补键盘没占用的 67", restarted)

    # 重连快照同时包含现场键和伴奏。
    api.post("/api/source/disconnect")
    reconnected = api.post("/api/source/reconnect")
    check(sorted(c["pitch"] for c in reconnected["snapshot_note_on"]) == [60, 67],
          "重连补音同时算上现场键 60 与伴奏 67", reconnected)
    check(api.get("/api/source/pitches")["pitches"] == [60, 67], "新音源恢复 60、67")

    # 暂扣闸门对伴奏同样生效。
    api.post("/api/gate/hold")
    api.post("/api/accompaniment/advance", {"steps": 2})  # 第 3 格：伴奏 67 止（60 由键盘持有）
    held = api.get("/api/gate")
    check(held["pending_count"] >= 1, "伴奏起止音照常被暂扣排队", held)
    api.post("/api/gate/release", {})
    check(api.get("/api/source/pitches")["pitches"] == [60],
          "放行后伴奏音已止，仅剩现场键 60")
    api.post("/api/keyboards/1/release", {"note": 60})
    check(api.get("/api/source/pitches")["pitches"] == [], "松开现场键后音源为空")


def api_raw_post(api: Api, path: str, body: Any) -> dict[str, Any]:
    """POST that returns the parsed error body instead of raising on 4xx."""
    import urllib.error
    try:
        return {"status": 200, **api.post(path, body)}
    except AssertionError as exc:
        text = str(exc)
        if "HTTP 422" in text or "HTTP 409" in text:
            marker = "HTTP "
            status = int(text.split(marker, 1)[1].split(":", 1)[0])
            payload_text = text.split(": ", 1)[1]
            try:
                return {"status": status, **json.loads(payload_text)}
            except json.JSONDecodeError:
                return {"status": status, "raw": payload_text}
        raise


def main() -> int:
    parser = argparse.ArgumentParser(description="Run key API scenarios against the MIDI drill service.")
    parser.add_argument("--base-url", default=os.getenv("API_BASE_URL", "http://127.0.0.1:8000"))
    args = parser.parse_args()

    api = Api(args.base_url)
    try:
        health = api.get("/health")
        check(health.get("ok") is True, f"服务可访问：{args.base_url}/health", health)
        scenario_fixed_transpose(api)
        scenario_reference_count_and_range(api)
        scenario_hold_order(api)
        scenario_reconnect_fence(api)
        scenario_accompaniment(api)
        scenario_accompaniment_jump(api)
        scenario_accompaniment_stop_and_reconnect(api)
    except (AssertionError, urllib.error.URLError) as exc:
        print(f"\n❌ 演示/试跑失败：{exc}", file=sys.stderr)
        return 1

    print("\n" + "#" * 78)
    print("🎉 全部关键操作试跑通过：固定映射、引用计数、超范围静音、保序放行、重连快照、")
    print("   循环伴奏（跨圈/同格交接、整格推进、跳拍、停伴奏保留现场键、暂扣与重连补音）。")
    print("#" * 78)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
