"""Render sample reply cards with a given core's renderer (old and new), to look at nested lists. Temporary."""
import json
import sys
from pathlib import Path

core, out = sys.argv[1], Path(sys.argv[2])
sys.path.insert(0, core)
from openmate_core import cards, markup  # noqa: E402

out.mkdir(parents=True, exist_ok=True)
cache = out / "cache"
cache.mkdir(mode=0o700, exist_ok=True)
SAMPLES = {
    "nested": ("## 团本攻略（示例）\n\n"
               "**先说结论**：按下面三步打，注意事项看最后。\n\n"
               "1. 开荒前准备\n"
               "   - 装等 620 以上\n"
               "   - 带好药水：\n"
               "     - 力量药水 ×5\n"
               "     - 治疗药水 ×10\n"
               "2. 一阶段\n"
               "   - 坦克把首领拉到墙角\n"
               "   - 输出先打小怪，再打首领\n"
               "3. 二阶段\n"
               "   1. 先打断读条\n"
               "   2. 再集火，血量低于 30% 开爆发\n\n"
               "- 注意事项\n"
               "  - 不要站在火圈里\n"
               "  - 有人倒地先拉人"),
    "flat": ("## 周报（示例）\n\n"
             "- 完成接口文档\n- 修复登录问题\n- 准备下周评审\n\n"
             "1. 周一：联调\n2. 周三：提测\n3. 周五：上线"),
}
for name, text in SAMPLES.items():
    doc = cards.to_document(text, markup.blocks(text), "🤖 AI 回复 · claude code · Opus 5.5")
    (out / (name + ".json")).write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
    try:
        cards.render(doc, out / (name + ".png"), cache)
        print(name, "rendered")
    except Exception as e:  # noqa: BLE001
        print(name, "failed:", e)
