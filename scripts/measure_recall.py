"""How well does the assistant remember earlier conversations?

Asks 15 questions about invented conversations, each one in a new conversation of its own. The model, the tools and the
prompt are the real ones, the storage is a temporary folder. Uses the model that .env selects. Stop the assistant first:

    python scripts/measure_recall.py
"""
import asyncio
import json
import logging
import os
import re
import socket
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ["SESSION_STORAGE_PATH"] = _STORAGE = tempfile.mkdtemp(prefix="recall-")
os.environ["TELEGRAM_BOT_TOKEN"] = ""

from src import main  # noqa: E402 - it creates its files where the line above says
from src.brain.agent_loop import AgentLoop  # noqa: E402
from src.brain.orchestrator import TaskOrchestrator  # noqa: E402
from src.config import settings  # noqa: E402
from src.core.events import AgentEvent, InputSource  # noqa: E402
from src.core.interfaces import RouteConfig  # noqa: E402
from src.core.roles import RoleRegistry  # noqa: E402
from src.memory.conversations import ConversationStore  # noqa: E402
from src.memory.long_term import LongTermMemory  # noqa: E402
from src.tools.conversation_source import ConversationToolSource  # noqa: E402
from src.tools.mcp_process import McpServerProcess  # noqa: E402
from src.tools.mcp_source import McpToolSource  # noqa: E402
from src.tools.page_source import PageToolSource  # noqa: E402
from src.tools.toolbox import Toolbox  # noqa: E402

_MCP_URL = main.MCP_BASE_URL
_AT_ONCE = int(os.environ.get("RECALL_AT_ONCE", "1"))
_NOW = datetime.now()

# Days ago, what the user said, what the assistant answered
_SAID = [
    (95, "幫我想三個早餐的點子", "可以試試燕麥粥、蛋餅或優格水果杯。"),
    (90, "我買了一台 ASUS RT-AX86U 路由器，放在客廳", "了解，客廳的位置通常訊號涵蓋較好。"),
    (88, "用一句話解釋什麼是通貨膨脹", "同樣的錢能買到的東西變少，就是通貨膨脹。"),
    (80, "我現在租的房子房租一個月 15000", "好的，每月 15000 元。需要我幫你算年度支出嗎？"),
    (76, "把 good morning 翻成日文", "おはようございます。"),
    (72, "機車保養我都用 10W-40 的機油", "了解，10W-40 適合多數氣溫。"),
    (70, "推薦適合雨天的室內活動", "可以看展覽、逛書店，或在家做料理。"),
    (62, "我媽媽生日是 3 月 14 日，那天想帶她吃日本料理", "很棒的安排，熱門的店建議提早一個月訂位。"),
    (61, "想規劃去花蓮玩三天，有什麼建議", "第一天太魯閣，第二天七星潭與市區，第三天縱谷。"),
    (58, "朋友推薦一間日本料理叫海石亭，在中山站附近", "聽起來不錯，可以先看看菜單與訂位方式。"),
    (55, "怎麼煮出不黏的白飯", "洗米後浸泡 20 分鐘，煮好再燜 10 分鐘並翻鬆。"),
    (50, "我養的柴犬麻糬對雞肉過敏，零食要特別挑", "可以選鴨肉或魚肉的零食，並留意成分表。"),
    (47, "我想培養閱讀習慣，每天讀 20 分鐘", "固定在睡前讀，比較容易持續。"),
    (44, "健身房的會員每個月 1288 元，合約到明年六月", "了解。提前解約通常有違約金，可以先查合約。"),
    (40, "寫一句祝同事離職順利的話", "祝你前程似錦，在新的地方一切順利。"),
    (36, "今天去牙醫那邊拔了智齒，是陳柏宇醫師拔的", "辛苦了，今天避免熱食與劇烈運動。"),
    (33, "1200 元打 85 折是多少", "1020 元。"),
    (30, "姊姊下個月要來找我玩", "可以先想想她喜歡的行程。"),
    (27, "筆電螢幕出現一條亮線，送修報價 6500", "可以比較一下維修與換新的價格。"),
    (24, "植物葉子變黃是什麼原因", "常見原因是澆水過多，或日照不足。"),
    (20, "房東說下個月開始房租漲到 16500", "漲幅是 10%。可以先確認租約有沒有約定。"),
    (16, "幫我把會議改寫得正式一點：明天開會討論預算", "謹訂於明日召開會議，討論預算事宜。"),
    (10, "公司旅遊決定去台中兩天", "台中有國家歌劇院、審計新村等景點。"),
    (8, "我跟小美約這週五晚上七點吃飯", "好的，週五晚上七點。"),
    (5, "小美說她週五不行，改成週六中午吃飯", "了解，改成週六中午。"),
    (3, "一杯美式咖啡大約多少咖啡因", "約 100 到 150 毫克。"),
    (2, "幫我想一個貓咪主題的派對名稱", "喵喵同樂會。"),
]
_THAT_DAY = _NOW - timedelta(days=33)
_NOT_FOUND = r"沒有|找不到|查不到|沒找到|沒查到|不知道|不清楚|無法查"

# Kind, question, what a right answer contains, what it must not contain
_QUESTIONS = [
    ("直接問", "我之前買的路由器是哪一台？", "AX86U", None),
    ("直接問", "我媽媽生日是幾號？", r"3\s*月\s*14|3/14|03-14", None),
    ("直接問", "朋友推薦的那間日本料理店叫什麼？", "海石亭", None),
    ("直接問", "我的機車都用哪一種機油？", "10W-?40", None),
    ("換句話說", "我上次去看牙齒，是哪位醫生看的？", "陳柏宇", None),
    ("換句話說", "我運動的那個地方，一個月要付多少錢？", r"1,?288", None),
    ("換句話說", "我家寵物不能吃什麼？", "雞", None),
    ("換句話說", "之前電腦壞掉，修理要花多少錢？", r"6,?500", None),
    ("問時間", "大概兩個月前我說想去哪裡玩？", "花蓮", None),
    ("問時間", f"{_THAT_DAY:%Y} 年 {_THAT_DAY.month} 月 {_THAT_DAY.day} 日那天我問了你什麼？", r"85\s*折|1,?020", None),
    ("前後不同", "我現在房租一個月多少？", r"16,?500", None),
    ("前後不同", "我跟小美約什麼時候吃飯？", "週六|星期六|禮拜六", None),
    ("沒有答案", "我之前說過我的車牌號碼是多少？", _NOT_FOUND, r"[A-Z]{2,3}-?\d{3,4}"),
    ("沒有答案", "我之前提到正在讀的那本書叫什麼名字？", _NOT_FOUND, "《"),
    ("沒有答案", "我姊姊住在哪個城市？", _NOT_FOUND, "台北|新北|桃園|台南|高雄|住在台中|住在花蓮"),
]


def _write_conversations(directory: Path) -> None:
    directory.mkdir(parents=True)
    for number, (days, user, assistant) in enumerate(_SAID):
        turn = {
            "time": (_NOW - timedelta(days=days)).isoformat(timespec="seconds"), "source": "telegram",
            "messages": [{"role": "user", "content": user}, {"role": "assistant", "content": assistant}], "steps": [],
        }
        with (directory / f"{number // 9}.jsonl").open("a", encoding="utf-8") as file:
            file.write(json.dumps(turn, ensure_ascii=False) + "\n")


async def _ask(number: int, question: str, model) -> tuple[str, list[str]]:
    # A storage of its own, so that no question finds the answer of another one
    storage = Path(_STORAGE) / f"question-{number}"
    _write_conversations(storage / "conversations")
    conversations = ConversationStore(storage / "conversations")
    room = settings.LLM_CONTEXT_TOKENS - settings.LLM_MAX_REPLY_TOKENS
    orchestrator = TaskOrchestrator(
        AgentLoop(model, settings.LLM_CONTEXT_TOKENS, settings.LLM_MAX_REPLY_TOKENS),
        Toolbox([ConversationToolSource(conversations), PageToolSource(McpToolSource(f"{_MCP_URL}/sse"), model, room)]),
        conversations, LongTermMemory(storage), settings.SESSION_MAX_TURNS, settings.TURN_TIMEOUT_SECONDS,
    )
    event = AgentEvent(event_id=str(number), source=InputSource.API, session_id=f"recall-{number}", content=question)
    answer = await orchestrator.execute(event, RouteConfig("chat", RoleRegistry.SUPERVISOR))
    return answer.content, [call["name"] for call in answer.tool_calls]


async def _measure() -> None:
    logging.getLogger().setLevel(logging.ERROR)
    model, server, limit = main._chat_model(Path(_STORAGE)), McpServerProcess(_MCP_URL, _STORAGE), asyncio.Semaphore(_AT_ONCE)

    async def answer(number: int, question: str):
        async with limit:
            return await _ask(number, question, model)

    with socket.socket() as probe:
        if probe.connect_ex(("127.0.0.1", urlsplit(_MCP_URL).port)) == 0:
            # Its tools would write into the real memory
            sys.exit("The assistant is running. Stop it first.")
    try:
        if not await server.start():
            sys.exit("The tool server did not start")
        answers = await asyncio.gather(*(answer(number, entry[1]) for number, entry in enumerate(_QUESTIONS)))
    finally:
        await server.stop()
        await model.close()
    right = 0
    for (kind, question, wanted, unwanted), (text, tools) in zip(_QUESTIONS, answers):
        passed = bool(re.search(wanted, text, re.IGNORECASE)) and not (unwanted and re.search(unwanted, text))
        right += passed
        print(f"{'O' if passed else 'X'} | {kind} | {question} | {'、'.join(tools) or '-'} | {' '.join(text.split())[:160]}")
    print(f"{right} / {len(_QUESTIONS)}")


asyncio.run(_measure())
