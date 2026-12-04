"""Speech normalization: what a listener hears from agent Markdown."""

import pytest

from claude_hub.services.voice.speech_text import DirectStreamNarrator, speakable

ANSWER_ZH = """## 结果

已修复 `calc.py` 里的 bug：

- **问题：** `/home/tiger/proj/sandbox/calc.py:2` 原来是 `return a - b`
- **修复：** 改成 `return a + b`，提交 `3e2f2a5c`
- 验证 → 通过 ✅

```python
def add(a, b):
    return a + b
```

| 测试 | 结果 |
|---|---|
| add | pass |

详情见 [PR #12](https://github.com/x/y/pull/12)。"""


def test_chinese_answer_summarizes_code_tables_paths_and_links():
    spoken = speakable(ANSWER_ZH)
    for absent in ("def add", "|", "/home/", "https://", "```", "**", "3e2f2a5c", "✅", ":2"):
        assert absent not in spoken
    for present in ("calc.py", "代码见聊天记录", "表格见聊天记录", "PR", "到 通过", "提交"):
        assert present in spoken
    assert "提交 提交号" not in spoken
    assert spoken.index("问题：") < spoken.index("修复：") < spoken.index("代码见聊天记录")


@pytest.mark.parametrize(
    "text, expected",
    [
        ("see `backend/tests/test_voice_mode.py:120-140`", "see test voice mode.py."),
        ("Fix -> await the task", "Fix to await the task."),
        ("commit d783a2a pushed", "the commit pushed."),
        ("Commit: abc1234", "The commit."),
        ("SHA: d783a2a", "The commit."),
        ("hash 0123abcd changed", "hash a commit changed."),
        ("tab 457b59a5-24b3-4161-b887-6307087f2c67 closed", "tab an ID closed."),
        ("_really_ **done**", "really done."),
        ("area is 3*4*5 and *really* big", "area is 3 x 4 x 5 and really big."),
        ("open https://example.com/x now", "open a link now."),
        ("See (https://example.com/x), then continue.", "See (a link), then continue."),
        ("|a|b|", "a or b."),
        ("`|a|b|`", "a or b."),
        ("VOICE_DEVICE=auto|cuda|cpu", "VOICE DEVICE=auto or cuda or cpu."),
        ("--engine onnx|qwen", "engine onnx or qwen."),
        ("Name | Value\n--- | ---\na | 1", "(table is in the chat)."),
        ("```python\nx = 1\n```", "(code is in the chat)."),
        ("Here:\n```py\nx=1\n```\nDone.", "Here: (code is in the chat). Done."),
        ("calc.py:12:5", "calc.py."),
        ("~/Makefile and ./Dockerfile", "Makefile and Dockerfile."),
        ("POST /v1/audio/speech", "POST v1 audio speech."),
        ("95% pass in 1.2–1.8 s", "95 percent pass in 1.2 to 1.8 seconds."),
        (
            "v2.10.0-rc1 with --max-tokens=800 or -n 4",
            "version 2.10.0 rc1 with max tokens 800 or dash n 4.",
        ),
        (
            "All passed ✅ when x >= 10 and 100_000 items in 2020s",
            "All passed when x at least 10 and 100000 items in 2020s.",
        ),
    ],
)
def test_english_fragments(text, expected):
    assert speakable(text) == expected


@pytest.mark.parametrize(
    "text, expected",
    [
        ("提交号：3e2f2a5c", "该提交。"),
        ("已提交 3e2f2a5c", "已提交。"),
        ("详情见 https://example.com/x，请查看。", "详情见 链接，请查看。"),
        (
            "CPU 占用 95.5%，耗时 350ms，总计 2m30s",
            "CPU 占用 百分之95.5，耗时 350毫秒，总计 2分30秒。",
        ),
    ],
)
def test_chinese_fragments(text, expected):
    assert speakable(text) == expected


def test_plain_sentences_are_unchanged_except_terminal_punctuation():
    assert speakable("后端测试已经通过。") == "后端测试已经通过。"
    assert speakable("All 5,298 tests passed") == "All 5,298 tests passed."


def test_chinese_multiplication_is_read_as_times():
    assert speakable("面积是 3*4*5") == "面积是 3乘4乘5。"


def test_speakable_strips_goal_checkpoint_and_status_blocks():
    raw = (
        "修复已经全部完成并通过验证。\n"
        '<goal-checkpoint>\n{"verified_progress": ["unit tests"], "remaining": []}\n'
        "</goal-checkpoint>\n"
        '<goal-status state="complete">All checks passed</goal-status>'
    )
    assert speakable(raw) == "修复已经全部完成并通过验证。"
    only_goal = (
        '<goal-checkpoint>{"remaining": []}</goal-checkpoint>'
        '<goal-status state="continue">next</goal-status>'
    )
    assert speakable(only_goal) == ""
    truncated = 'Visible conclusion.\n<goal-checkpoint>{"verified_progress": ["half'
    assert speakable(truncated) == "Visible conclusion."
    assert speakable("Updated `<goal-checkpoint>` handling.") == "Updated goal checkpoint handling."


def test_direct_stream_narrator_splits_prose_incrementally_with_first_clause_budget():
    narrator = DirectStreamNarrator()
    # 21 chars with comma > first_limit=20 emits immediately before sentence end.
    first = narrator.feed("我已经检查了后端语音模块的流式逻辑，正在继")
    assert first == ["我已经检查了后端语音模块的流式逻辑，"]
    second = narrator.feed("续验证跨句衔接。接下来看流式合成")
    assert second == ["正在继续验证跨句衔接。"]
    assert narrator.finish() == ["接下来看流式合成。"]


def test_direct_stream_narrator_summarizes_fences_and_tables_once_and_strips_goal_tags():
    narrator = DirectStreamNarrator()
    deltas = [
        "修改结果如下：\n``",
        "`python\ndef compute(x):\n",
        "    return x + 1\n``",
        "`\n",
        "| 指标 | 延迟 |\n",
        "|---|---|\n",
        "| 首包 | 239ms |\n",
        "\n1. 第一项检查通过\n",
        "最终结论正常。<goal-",
        'checkpoint>{"verified_progress": ["ok"], "remaining": []}</goal-check',
        'point>\n<goal-status state="complete">Done</goal-status>',
    ]
    emitted = []
    for delta in deltas:
        emitted.extend(narrator.feed(delta))
    emitted.extend(narrator.finish())
    assert emitted == [
        "修改结果如下：",
        "（代码见聊天记录）。",
        "（表格见聊天记录）。",
        "第一项检查通过。",
        "最终结论正常。",
    ]
    joined = " ".join(emitted)
    for forbidden in ("def compute", "239毫秒", "goal", "verified", "Done"):
        assert forbidden not in joined


def test_direct_stream_narrator_tilde_fence_and_non_speakable_chunks():
    narrator = DirectStreamNarrator()
    out = []
    for part in ["~~~bash\n", "echo secret_token\n", "~~~\n", "---\n", "   ...\n", "All set"]:
        out.extend(narrator.feed(part))
    out.extend(narrator.finish())
    assert out == ["(code is in the chat).", "All set."]
