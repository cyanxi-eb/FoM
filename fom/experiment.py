"""Optional offline Lab experiment: small-algorithm tool-choice ranking.

The experiment is fully synthetic and deterministic for a given seed.  It
compares simple baselines with small linear parameter models trained on CPU,
and reports accuracy / cost sample learning curves without assuming which
method should win.
"""

from __future__ import annotations

import json
import math
import random
import re
import time
import unicodedata
from pathlib import Path

DEFAULT_SEED = 20261224
REPORT_SCHEMA = "fom.experiment.report.v1"
LEARNING_FRACTIONS = (0.10, 0.25, 0.50, 0.75, 1.00)
EPOCHS = 220
LEARNING_RATE = 0.60
L2 = 0.002
INFERENCE_REPEATS = 3

# Fixed candidate set.  Order is the "original" candidate order.
TOOLS = [
    {
        "id": "file_search",
        "name": "file search",
        "name_zh": "文件搜索",
        "desc_en": "search local files by name or content",
        "desc_zh": "按名称或内容搜索本机文件",
        "hints": ["path", "pattern", "query", "directory", "root"],
        "aliases": ["file_search", "file search", "文件搜索"],
    },
    {
        "id": "read_file",
        "name": "read file",
        "name_zh": "读取文件",
        "desc_en": "read or show the contents of a text file",
        "desc_zh": "读取或显示文本文件的内容",
        "hints": ["path", "file", "offset", "limit"],
        "aliases": ["read_file", "read file", "读取文件"],
    },
    {
        "id": "write_file",
        "name": "write file",
        "name_zh": "写入文件",
        "desc_en": "create or overwrite a file with new text content",
        "desc_zh": "创建文件并把新的文本内容写入文件",
        "hints": ["path", "content", "text", "overwrite", "append"],
        "aliases": ["write_file", "write file", "写入文件"],
    },
    {
        "id": "run_command",
        "name": "run command",
        "name_zh": "运行命令",
        "desc_en": "execute a shell command or terminal script and capture output",
        "desc_zh": "执行终端命令或脚本并返回输出",
        "hints": ["command", "cwd", "timeout", "shell"],
        "aliases": ["run_command", "run command", "运行命令", "终端"],
    },
    {
        "id": "web_search",
        "name": "web search",
        "name_zh": "网页搜索",
        "desc_en": "search the internet for current information and web pages",
        "desc_zh": "在互联网上搜索最新信息与网页",
        "hints": ["query", "url", "domains", "recency"],
        "aliases": ["web_search", "web search", "网页搜索", "联网搜索"],
    },
    {
        "id": "calculator",
        "name": "calculator",
        "name_zh": "计算器",
        "desc_en": "evaluate arithmetic expressions and calculate numbers precisely",
        "desc_zh": "计算数学表达式并精确算出数值结果",
        "hints": ["expression", "numbers", "precision"],
        "aliases": ["calculator", "计算器", "算一下"],
    },
    {
        "id": "calendar",
        "name": "calendar",
        "name_zh": "日历日程",
        "desc_en": "create or list calendar events, meetings and reminders by date",
        "desc_zh": "按日期创建或查看日历日程、会议和提醒",
        "hints": ["title", "start", "end", "attendees", "date"],
        "aliases": ["calendar", "日历", "日程"],
    },
    {
        "id": "email",
        "name": "email",
        "name_zh": "电子邮件",
        "desc_en": "send or read email messages with recipients and attachments",
        "desc_zh": "发送或读取带有收件人和附件的电子邮件",
        "hints": ["to", "subject", "body", "cc", "attachment"],
        "aliases": ["email", "邮件", "发邮件"],
    },
    {
        "id": "database_query",
        "name": "database query",
        "name_zh": "数据库查询",
        "desc_en": "run SQL queries against a SQLite database table",
        "desc_zh": "对数据库表执行结构化查询语句",
        "hints": ["sql", "query", "database", "table", "params"],
        "aliases": ["database_query", "sql", "数据库查询", "sqlite"],
    },
    {
        "id": "memory_note",
        "name": "memory note",
        "name_zh": "记忆笔记",
        "desc_en": "save or recall personal notes, preferences and remembered facts",
        "desc_zh": "保存或回忆个人笔记、偏好和记住的信息",
        "hints": ["key", "value", "note", "scope", "tag"],
        "aliases": ["memory_note", "memory note", "记忆笔记", "备忘录"],
    },
]

CANDIDATE_IDS = [tool["id"] for tool in TOOLS]
TOOL_INDEX = {tool_id: i for i, tool_id in enumerate(CANDIDATE_IDS)}

# Hand-authored multilingual cue table for the handwritten scoring baseline.
HANDWRITTEN_CUES = {
    "file_search": [
        "找文件",
        "查找文件",
        "搜索文件",
        "文件在哪里",
        "哪个路径",
        "文件名",
        "包含",
        "关键词",
        "筛出来",
        "找一下",
        "内容里",
        "内容含有",
        "find file",
        "find files",
        "locate",
        "where is",
        "file named",
        "called",
        "containing",
        "search my documents",
        "which files",
        "mentions",
    ],
    "read_file": [
        "读取",
        "打开",
        "查看内容",
        "显示内容",
        "写了什么",
        "文本内容",
        "全文",
        "前几行",
        "文字",
        "看一下",
        "内容读",
        "看什么",
        "看看",
        "取出",
        "read the",
        "contents of",
        "show me what is inside",
        "display its text",
        "what does",
        "view the first",
        "print the text",
        "open",
        "lines of",
    ],
    "write_file": [
        "写入",
        "保存到",
        "新建一个",
        "创建文件",
        "覆盖",
        "追加",
        "改成",
        "写进",
        "创建",
        "替换",
        "旧文本",
        "新版本",
        "保存",
        "write the",
        "create a new file",
        "save this content",
        "overwrite",
        "append",
        "edit",
        "replace the old text",
        "updated configuration",
    ],
    "run_command": [
        "执行",
        "运行",
        "命令行",
        "终端",
        "子进程",
        "脚本",
        "命令",
        "编译",
        "跑",
        "launch",
        "execute",
        "shell",
        "terminal",
        "subprocess",
        "command",
        "build script",
        "invoke",
        "stdout",
        "script",
    ],
    "web_search": [
        "上网",
        "网上",
        "网页",
        "互联网",
        "联网",
        "最新消息",
        "搜一下",
        "查一下",
        "网站",
        "官方文档地址",
        "参考资料",
        "百度",
        "谷歌",
        "在线",
        "search the web",
        "online",
        "internet",
        "web pages",
        "website",
        "browse",
        "look up",
        "current information",
        "official website",
    ],
    "calculator": [
        "计算",
        "算一下",
        "等于多少",
        "算术",
        "乘以",
        "除以",
        "加上",
        "结果是多少",
        "数值",
        "保留两位小数",
        "算出",
        "求出",
        "结果",
        "compute",
        "calculate",
        "arithmetic",
        "plus",
        "times",
        "divided",
        "what is",
        "evaluate",
        "expression",
        "value of",
    ],
    "calendar": [
        "日程",
        "日历",
        "会议安排",
        "安排",
        "预约",
        "提醒",
        "会议",
        "几点",
        "schedule",
        "calendar",
        "event",
        "meeting",
        "reminder",
        "agenda",
        "what meetings",
        "on my calendar",
        "set a reminder",
        "appointment",
    ],
    "email": [
        "邮件",
        "邮箱",
        "收件箱",
        "信件",
        "发一封",
        "发到",
        "抄送",
        "回复",
        "主题",
        "附件",
        "写信",
        "那封信",
        "email",
        "mailbox",
        "inbox",
        "cc",
        "reply",
        "subject",
        "send an",
        "message",
        "attachment",
        "sent to my",
    ],
    "database_query": [
        "数据库",
        "SQL",
        "数据表",
        "表里",
        "表中",
        "字段",
        "记录",
        "查询",
        "筛选",
        "汇总",
        "分组",
        "统计",
        "行数",
        "订单",
        "客户",
        "金额",
        "sqlite",
        "database",
        "table",
        "select",
        "query",
        "rows",
        "records",
        "aggregate",
        "group the",
        "join tables",
        "summarize",
        "count rows",
        "revenue",
        "column",
        "where",
    ],
    "memory_note": [
        "记住",
        "记忆",
        "笔记",
        "备忘录",
        "偏好",
        "以后都按",
        "之前说过",
        "回忆",
        "保存的",
        "记一下",
        "按我",
        "我的",
        "习惯",
        "remember",
        "memory",
        "note",
        "preference",
        "prefer",
        "recall",
        "memorized",
        "saved note",
        "keep this",
        "what did i tell you",
    ],
}

# Deterministic synthetic query families.  Each tool has one dev family and
# one holdout family; every paraphrase of a family stays in the same split.
FAMILIES = [
    {
        "id": "fs_name_lookup",
        "tool": "file_search",
        "split": "dev",
        "slots": {
            "file": ["quarterly_report.xlsx", "budget_2026.csv", "会议纪要.md"],
            "dir": ["Downloads", "Documents", "项目文件夹"],
        },
        "zh": [
            "帮我找一下名为{file}的文件在哪里",
            "在{dir}目录下搜索名字叫{file}的文件",
            "哪个路径下有{file}这个文件",
        ],
        "en": [
            "find the file named {file}",
            "where is {file} located under {dir}",
            "locate a file called {file} on my computer",
        ],
    },
    {
        "id": "fs_content_lookup",
        "tool": "file_search",
        "split": "holdout",
        "slots": {"term": ["缓存命中率", "合同编号 A-102", "季度营收", "retry policy"]},
        "zh": [
            "哪些文件的内容里提到了{term}",
            "在本机文档中搜索包含{term}这个关键词的段落",
            "把内容含有{term}的文件筛出来",
        ],
        "en": [
            "find local files whose content mentions {term}",
            "search my documents for files containing the phrase {term}",
            "which files talk about {term}",
        ],
    },
    {
        "id": "rf_show_contents",
        "tool": "read_file",
        "split": "dev",
        "slots": {"file": ["README.md", "config.json", "notes.txt"]},
        "zh": [
            "打开{file}并把里面的内容读给我看",
            "显示{file}的全文内容",
            "看看{file}里写了什么",
        ],
        "en": [
            "read the contents of {file}",
            "show me what is inside {file}",
            "open {file} and display its text",
        ],
    },
    {
        "id": "rf_extract_lines",
        "tool": "read_file",
        "split": "holdout",
        "slots": {
            "file": ["server.log", "settings.ini", "draft.md"],
            "n": ["20", "50", "100"],
        },
        "zh": [
            "从{file}中取出前{n}行文本",
            "读取{file}这段配置并告诉我具体写了什么",
            "帮我看一下{file}里的文字",
        ],
        "en": [
            "print the text stored in {file}",
            "what does {file} contain",
            "view the first {n} lines of {file}",
        ],
    },
    {
        "id": "wf_save_new",
        "tool": "write_file",
        "split": "dev",
        "slots": {
            "file": ["summary.md", "output.txt", "plan.md"],
            "text": ["实验结论", "hello world", "TODO list"],
        },
        "zh": [
            "把这段文字写进{file}里：{text}",
            "新建一个叫{file}的文件并写入内容",
            "将{text}保存到{file}",
        ],
        "en": [
            "write the text {text} into {file}",
            "create a new file {file} containing {text}",
            "save this content to {file}: {text}",
        ],
    },
    {
        "id": "wf_overwrite",
        "tool": "write_file",
        "split": "holdout",
        "slots": {"file": ["app.ini", "changelog.md", "data.txt"]},
        "zh": [
            "用最新的配置覆盖{file}的全部内容",
            "往{file}末尾追加一行新的记录",
            "把{file}里的旧文本改成新的版本",
        ],
        "en": [
            "overwrite {file} with the updated configuration",
            "append a new line to {file}",
            "edit {file} and replace the old text",
        ],
    },
    {
        "id": "rc_execute",
        "tool": "run_command",
        "split": "dev",
        "slots": {"cmd": ["git status", "pytest -q", "python --version"]},
        "zh": [
            "在终端里执行{cmd}这个命令",
            "帮我运行一下{cmd}",
            "用命令行跑{cmd}并返回结果",
        ],
        "en": [
            "run the shell command {cmd}",
            "execute {cmd} in the terminal",
            "please run {cmd} and show the output",
        ],
    },
    {
        "id": "rc_build_script",
        "tool": "run_command",
        "split": "holdout",
        "slots": {"build": ["make build", "npm run build", "scripts/clean.sh"]},
        "zh": [
            "执行脚本{build}来编译项目",
            "启动一个子进程跑完{build}，把日志给我",
            "用命令行工具{build}处理这批文件",
        ],
        "en": [
            "launch the build script {build}",
            "invoke {build} as a subprocess and capture stdout",
            "run {build} through the shell",
        ],
    },
    {
        "id": "ws_current_info",
        "tool": "web_search",
        "split": "dev",
        "slots": {
            "query": ["2026 年诺奖", "latest Python release", "明天的汇率", "best laptop reviews"]
        },
        "zh": [
            "上网搜一下{query}的最新消息",
            "帮我在网上查{query}",
            "搜索网页看看{query}是什么",
        ],
        "en": [
            "search the web for {query}",
            "look up {query} online",
            "find current information about {query} on the internet",
        ],
    },
    {
        "id": "ws_reference",
        "tool": "web_search",
        "split": "holdout",
        "slots": {"thing": ["SQLite WAL mode", "Freehand CLI", "Windows ARM", "jsonlines format"]},
        "zh": [
            "联网查一下{thing}的官方文档地址",
            "去互联网上找{thing}的参考资料",
            "哪家网站介绍过{thing}，帮我搜出来",
        ],
        "en": [
            "browse the internet for references about {thing}",
            "find the official website of {thing} online",
            "what do web pages say about {thing}",
        ],
    },
    {
        "id": "calc_expression",
        "tool": "calculator",
        "split": "dev",
        "slots": {"expr": ["12.5 * 4 + 3", "(18 + 6) / 3", "2 ** 16", "15% of 240"]},
        "zh": [
            "帮我算一下{expr}等于多少",
            "计算{expr}的结果",
            "用计算器算出{expr}",
        ],
        "en": [
            "calculate {expr}",
            "what is {expr}",
            "compute the value of {expr}",
        ],
    },
    {
        "id": "calc_precise",
        "tool": "calculator",
        "split": "holdout",
        "slots": {
            "a": ["128", "73.5", "2048"],
            "b": ["16", "0.25", "9"],
            "c": ["4", "12", "100"],
        },
        "zh": [
            "精确求出{a}乘以{b}再加上{c}的数值",
            "这个算术式{a}+{b}*{c}的结果是多少",
            "把{a}除以{b}保留两位小数",
        ],
        "en": [
            "what is {a} plus {b} times {c}",
            "evaluate the arithmetic expression {a} * ({b} + {c})",
            "compute {a} divided by {b} to two decimal places",
        ],
    },
    {
        "id": "cal_schedule",
        "tool": "calendar",
        "split": "dev",
        "slots": {
            "date": ["周五下午三点", "2026-12-31 上午十点", "下周一"],
            "event": ["项目评审", "牙医预约", "team sync"],
        },
        "zh": [
            "帮我安排一个{date}的日程：{event}",
            "在日历上创建{date}的会议{event}",
            "记一下{date}要参加的{event}",
        ],
        "en": [
            "schedule {event} on my calendar for {date}",
            "create a calendar event for {event} on {date}",
            "add {event} to my calendar next {date}",
        ],
    },
    {
        "id": "cal_agenda",
        "tool": "calendar",
        "split": "holdout",
        "slots": {
            "date": ["下周三", "2027-01-05", "这个月底"],
            "event": ["季度复盘", "客户拜访", "产品例会"],
        },
        "zh": [
            "看看我{date}有什么会议安排",
            "列出{date}当天的所有日程",
            "提醒我在{date}参加{event}",
        ],
        "en": [
            "what meetings do I have on {date}",
            "list my agenda for {date}",
            "set a reminder for {event} on {date}",
        ],
    },
    {
        "id": "mail_send",
        "tool": "email",
        "split": "dev",
        "slots": {
            "person": ["王经理", "alice@example.com", "张老师"],
            "subject": ["周报", "会议改期", "合同确认"],
        },
        "zh": [
            "给{person}发一封邮件，主题是{subject}",
            "写邮件告诉{person}{subject}",
            "把这份附件发到{person}的邮箱",
        ],
        "en": [
            "send an email to {person} about {subject}",
            "email {person} with the subject {subject}",
            "write a message to {person}'s mailbox",
        ],
    },
    {
        "id": "mail_inbox",
        "tool": "email",
        "split": "holdout",
        "slots": {
            "person": ["陈总监", "bob@example.com", "采购部"],
            "boss": ["李总", "ops@example.com", "产品组"],
        },
        "zh": [
            "看看收件箱里{person}发来的那封信",
            "读取{person}昨天发来的邮件内容",
            "回复{person}的邮件，抄送{boss}",
        ],
        "en": [
            "check the email from {person}",
            "read the message {person} sent to my inbox yesterday",
            "reply to {person}'s email and cc {boss}",
        ],
    },
    {
        "id": "db_sql",
        "tool": "database_query",
        "split": "dev",
        "slots": {
            "table": ["orders", "users", "invoices"],
            "col": ["amount", "age", "total"],
            "val": ["100", "30", "500"],
            "db": ["sales.db", "app.sqlite", "report.db"],
        },
        "zh": [
            "帮我查询数据库里{table}表中{col}大于{val}的记录",
            "写一条SQL统计{table}表的行数",
            "从{db}的{col}字段筛选出{val}",
        ],
        "en": [
            "query the SQLite database table {table} where {col} > {val}",
            "run a SQL query to count rows in {table}",
            "select records from {table} filtered by {col}",
        ],
    },
    {
        "id": "db_aggregate",
        "tool": "database_query",
        "split": "holdout",
        "slots": {"schema": ["sales.db", "orders.sqlite", "analytics"]},
        "zh": [
            "按月份汇总{schema}里订单的总金额",
            "统计{schema}中每个客户的消费次数",
            "把{schema}的明细记录按状态分组计数",
        ],
        "en": [
            "aggregate total revenue by month from the {schema} database",
            "group the records in {schema} by status and count them",
            "join tables in {schema} to summarize customer spending",
        ],
    },
    {
        "id": "mem_pref",
        "tool": "memory_note",
        "split": "dev",
        "slots": {
            "key": ["编辑器", "会议时间", "语气"],
            "val": ["vim", "周三上午", "简洁"],
            "pref": ["用深色主题写代码", "周五不安排会议", "回答尽量简短"],
        },
        "zh": [
            "记住我的偏好：{pref}",
            "帮我记一条笔记，我的{key}是{val}",
            "以后都按{pref}来",
        ],
        "en": [
            "remember that my preferred {key} is {val}",
            "save a note that I prefer {pref}",
            "keep this preference in memory: {pref}",
        ],
    },
    {
        "id": "mem_recall",
        "tool": "memory_note",
        "split": "holdout",
        "slots": {
            "key": ["编辑器", "咖啡口味", "汇报格式"],
            "val": ["会议", "客户", "周报"],
        },
        "zh": [
            "我之前说过的{key}偏好是什么",
            "回忆一下我保存的关于{key}的笔记",
            "翻一下备忘录里关于{val}的记录",
        ],
        "en": [
            "what did I tell you to remember about my {key}",
            "recall the saved note about {key}",
            "look up my memorized preference for {key}",
        ],
    },
]

ZH_PREFIXES = ("", "", "请", "麻烦")
ZH_SUFFIXES = ("", "", "，谢谢", "。")
EN_PREFIXES = ("", "", "please ", "can you ")
EN_SUFFIXES = ("", "", " please", " for me")

_WORD_RE = re.compile(r"[a-z0-9]+")
_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]+")
_EN_STOP = frozenset(
    "a an the to of in on for and or please can you me my i is it with this "
    "that from at as be do does into about by".split()
)

# Features used by the small linear model (shared weights) plus a per-tool bias.
FEATURE_NAMES = (
    "name_token_overlap",
    "desc_token_overlap",
    "desc_idf_coverage",
    "name_char_cosine",
    "desc_char_cosine",
    "hint_token_overlap",
    "alias_phrase_match",
)
FEATURE_DIM = len(FEATURE_NAMES)
TOOL_COUNT = len(TOOLS)
PARAMETER_COUNT = FEATURE_DIM + TOOL_COUNT

# Weights specified directly (not fitted on dev).  fit_prior fine-tunes from here.
PRIOR_WEIGHTS = (1.0, 0.6, 1.0, 0.6, 0.8, 0.5, 1.5)
PRIOR_BIASES = tuple(0.0 for _ in TOOLS)


def _normalize(text: str) -> str:
    return unicodedata.normalize("NFKC", str(text)).lower()


def _stem(word: str) -> str:
    """Small deterministic English suffix normalizer (not a full stemmer)."""
    if len(word) > 4 and word.endswith("ies"):
        word = word[:-3] + "y"
    elif len(word) > 5 and word.endswith("ing"):
        word = word[:-3]
    elif len(word) > 4 and word.endswith("ed"):
        word = word[:-2]
    elif len(word) > 4 and word.endswith("es"):
        word = word[:-2]
    elif len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
        word = word[:-1]
    if len(word) > 4 and word.endswith("e"):
        word = word[:-1]
    return word


def _tokenize(text: str) -> set[str]:
    norm = _normalize(text)
    tokens: set[str] = set()
    for word in _WORD_RE.findall(norm):
        if word in _EN_STOP:
            continue
        if len(word) == 1 and word.isalpha():
            continue
        tokens.add(_stem(word))
    for run in _CJK_RE.findall(norm):
        if len(run) == 1:
            tokens.add(run)
        else:
            for i in range(len(run) - 1):
                tokens.add(run[i : i + 2])
    return tokens


def _char_ngrams(text: str) -> set[str]:
    norm = _normalize(text)
    grams: set[str] = set()
    for word in _WORD_RE.findall(norm):
        if word in _EN_STOP:
            continue
        if len(word) < 3:
            if len(word) >= 2:
                grams.add(word)
        else:
            for i in range(len(word) - 2):
                grams.add(word[i : i + 3])
    for run in _CJK_RE.findall(norm):
        for i in range(len(run) - 1):
            grams.add(run[i : i + 2])
    return grams


def _cosine(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / math.sqrt(len(a) * len(b))


def _query_info(text: str) -> dict:
    return {
        "text": text,
        "norm": _normalize(text),
        "tokens": _tokenize(text),
        "grams": _char_ngrams(text),
    }


def _build_profiles() -> tuple[list[dict], dict[str, float]]:
    profiles: list[dict] = []
    df: dict[str, int] = {}
    for tool in TOOLS:
        name_text = f"{tool['name']} {tool['name_zh']}"
        desc_text = f"{tool['desc_en']} {tool['desc_zh']}"
        hint_text = " ".join(tool["hints"])
        doc_tokens = _tokenize(" ".join((name_text, desc_text, hint_text)))
        lexical_tokens = _tokenize(" ".join((name_text, desc_text)))
        for tok in doc_tokens:
            df[tok] = df.get(tok, 0) + 1
        profiles.append(
            {
                "id": tool["id"],
                "name_tokens": _tokenize(name_text),
                "desc_tokens": _tokenize(desc_text),
                "hint_tokens": _tokenize(hint_text),
                "name_grams": _char_ngrams(name_text),
                "desc_grams": _char_ngrams(desc_text),
                "aliases": tuple(_normalize(a) for a in tool["aliases"]),
                "lexical_tokens": lexical_tokens,
            }
        )
    n_docs = len(TOOLS)
    idf = {tok: math.log((n_docs + 1) / (count + 1)) + 1.0 for tok, count in df.items()}
    return profiles, idf


PROFILES, TOKEN_IDF = _build_profiles()

# Pre-compute handwritten cue token sets.
_CUE_INDEX: dict[str, list[tuple[str, set[str]]]] = {}
for _tool_id, _cues in HANDWRITTEN_CUES.items():
    _CUE_INDEX[_tool_id] = [(_normalize(cue), _tokenize(cue)) for cue in _cues]


def _format_slots(template: str, slots: dict, rng: random.Random) -> str:
    chosen = {key: rng.choice(values) for key, values in slots.items()}
    return template.format(**chosen)


def generate_queries(seed: int = DEFAULT_SEED) -> list[dict]:
    """Generate deterministic bilingual synthetic queries, grouped by family."""
    rng = random.Random(int(seed))
    queries: list[dict] = []
    for family in FAMILIES:
        slots = family.get("slots", {})
        for i in range(3):
            for lang in ("zh", "en"):
                template = family[lang][i]
                text = _format_slots(template, slots, rng)
                if rng.random() < 0.30:
                    prefix = rng.choice(ZH_PREFIXES if lang == "zh" else EN_PREFIXES)
                    text = prefix + text
                if rng.random() < 0.20:
                    suffix = rng.choice(ZH_SUFFIXES if lang == "zh" else EN_SUFFIXES)
                    text = text + suffix
                queries.append(
                    {
                        "id": f"{family['id']}-{lang}-{i + 1}",
                        "family": family["id"],
                        "tool": family["tool"],
                        "lang": lang,
                        "split": family["split"],
                        "text": text,
                    }
                )
    return queries


def _feature_rows(info: dict, profiles: list[dict]) -> list[list[float]]:
    q_tokens = info["tokens"]
    q_grams = info["grams"]
    q_norm = info["norm"]
    n_tokens = max(1, len(q_tokens))
    q_idf_total = sum(TOKEN_IDF.get(tok, 1.0) for tok in q_tokens)
    rows: list[list[float]] = []
    for profile in profiles:
        desc_shared = q_tokens & profile["desc_tokens"]
        desc_idf_cov = (
            sum(TOKEN_IDF.get(tok, 1.0) for tok in desc_shared) / q_idf_total
            if q_idf_total > 0
            else 0.0
        )
        alias_match = 1.0 if any(a in q_norm for a in profile["aliases"]) else 0.0
        rows.append(
            [
                len(q_tokens & profile["name_tokens"]) / n_tokens,
                len(desc_shared) / n_tokens,
                desc_idf_cov,
                _cosine(q_grams, profile["name_grams"]),
                _cosine(q_grams, profile["desc_grams"]),
                len(q_tokens & profile["hint_tokens"]) / n_tokens,
                alias_match,
            ]
        )
    return rows


def _order_from_scores(scores: list[float]) -> list[str]:
    order = sorted(range(len(scores)), key=lambda i: (-scores[i], i))
    return [CANDIDATE_IDS[i] for i in order]


class LexicalRanker:
    """Simple TF-IDF cosine baseline over fixed tool descriptions."""

    kind = "lexical_baseline"

    def __init__(self) -> None:
        self.doc_vectors: list[dict[str, float]] = []
        self.doc_norms: list[float] = []
        for profile in PROFILES:
            vec = {tok: TOKEN_IDF.get(tok, 1.0) for tok in profile["lexical_tokens"]}
            self.doc_vectors.append(vec)
            self.doc_norms.append(math.sqrt(sum(v * v for v in vec.values())) or 1.0)

    def __call__(self, text: str) -> list[str]:
        q_tokens = _tokenize(text)
        q_vec = {tok: TOKEN_IDF.get(tok, 1.0) for tok in q_tokens}
        q_norm = math.sqrt(sum(v * v for v in q_vec.values())) or 1.0
        scores = []
        for vec, dnorm in zip(self.doc_vectors, self.doc_norms):
            dot = sum(weight * vec.get(tok, 0.0) for tok, weight in q_vec.items())
            denom = q_norm * dnorm
            scores.append(dot / denom if denom else 0.0)
        return _order_from_scores(scores)


class HandwrittenRanker:
    """Hand-authored multilingual cue scoring baseline."""

    kind = "handwritten_scoring"

    @staticmethod
    def _cue_hit(cue: str, cue_tokens: set[str], info: dict) -> float:
        if cue and cue in info["norm"]:
            return 1.0
        if not cue_tokens:
            return 0.0
        coverage = len(cue_tokens & info["tokens"]) / len(cue_tokens)
        return coverage if coverage >= 0.5 else 0.0

    def __call__(self, text: str) -> list[str]:
        info = _query_info(text)
        scores = []
        for tool_id in CANDIDATE_IDS:
            hits = sorted(
                (
                    hit
                    for cue, cue_tokens in _CUE_INDEX[tool_id]
                    if (hit := self._cue_hit(cue, cue_tokens, info)) > 0.0
                ),
                reverse=True,
            )
            score = hits[0] * 3.0 + sum(h * 0.5 for h in hits[1:3]) if hits else 0.0
            scores.append(score)
        return _order_from_scores(scores)


class LinearRanker:
    """Small linear softmax model: shared feature weights plus per-tool bias."""

    def __init__(self, weights, biases, kind: str = "fit_zero") -> None:
        self.weights = list(weights)
        self.biases = list(biases)
        self.kind = kind

    def __call__(self, text: str) -> list[str]:
        rows = _feature_rows(_query_info(text), PROFILES)
        scores = []
        w = self.weights
        for i, row in enumerate(rows):
            total = self.biases[i]
            for k in range(FEATURE_DIM):
                total += w[k] * row[k]
            scores.append(total)
        return _order_from_scores(scores)


def _fit_linear(
    samples: list[dict],
    initial_weights,
    initial_biases,
    epochs: int = EPOCHS,
    learning_rate: float = LEARNING_RATE,
    l2: float = L2,
) -> tuple[tuple[float, ...], tuple[float, ...]]:
    """Full-batch deterministic gradient descent on CPU for softmax ranking."""
    data = [
        (_feature_rows(_query_info(sample["text"]), PROFILES), TOOL_INDEX[sample["tool"]])
        for sample in samples
    ]
    w = [float(v) for v in initial_weights]
    b = [float(v) for v in initial_biases]
    n = len(data)
    if n == 0:
        return tuple(w), tuple(b)
    for _ in range(epochs):
        grad_w = [0.0] * FEATURE_DIM
        grad_b = [0.0] * TOOL_COUNT
        for rows, label in data:
            logits = []
            for t, row in enumerate(rows):
                total = b[t]
                for k in range(FEATURE_DIM):
                    total += w[k] * row[k]
                logits.append(total)
            peak = max(logits)
            exps = [math.exp(v - peak) for v in logits]
            denom = sum(exps)
            for t in range(TOOL_COUNT):
                prob = exps[t] / denom
                delta = prob - (1.0 if t == label else 0.0)
                if delta == 0.0:
                    continue
                grad_b[t] += delta
                row = rows[t]
                for k in range(FEATURE_DIM):
                    grad_w[k] += delta * row[k]
        inv_n = 1.0 / n
        for k in range(FEATURE_DIM):
            w[k] -= learning_rate * (grad_w[k] * inv_n + l2 * w[k])
        for t in range(TOOL_COUNT):
            b[t] -= learning_rate * grad_b[t] * inv_n
    return tuple(w), tuple(b)


def _direct_ranker() -> LinearRanker:
    return LinearRanker(PRIOR_WEIGHTS, PRIOR_BIASES, kind="direct_params")


def _evaluate(ranker, queries: list[dict]) -> dict:
    top1 = 0
    top3 = 0
    mrr_sum = 0.0
    by_lang: dict[str, list[int]] = {}
    for query in queries:
        ranking = ranker(query["text"])
        rank = ranking.index(query["tool"]) + 1 if query["tool"] in ranking else len(ranking) + 1
        if rank == 1:
            top1 += 1
        if rank <= 3:
            top3 += 1
        mrr_sum += 1.0 / rank if rank <= len(ranking) else 0.0
        lang_stats = by_lang.setdefault(query["lang"], [0, 0])
        lang_stats[0] += 1
        if rank == 1:
            lang_stats[1] += 1
    n = len(queries)
    lang_metrics = {
        lang: {
            "n": stats[0],
            "top1_accuracy": round(stats[1] / stats[0], 6) if stats[0] else 0.0,
        }
        for lang, stats in sorted(by_lang.items())
    }
    return {
        "n": n,
        "top1_accuracy": round(top1 / n, 6) if n else 0.0,
        "top3_hit_rate": round(top3 / n, 6) if n else 0.0,
        "mrr": round(mrr_sum / n, 6) if n else 0.0,
        "by_language": lang_metrics,
    }


def _time_inference(ranker, texts: list[str]) -> float:
    if not texts:
        return 0.0
    ranker(texts[0])  # warm-up
    start = time.perf_counter()
    for _ in range(INFERENCE_REPEATS):
        for text in texts:
            ranker(text)
    elapsed = time.perf_counter() - start
    return round(elapsed / (INFERENCE_REPEATS * len(texts)) * 1000.0, 6)


def _ordered_dev_queries(dev_queries: list[dict], seed: int) -> list[dict]:
    """Nested ordering: families round-robin, languages interleaved."""
    rng = random.Random(int(seed) ^ 0x5EED5EED)
    families = sorted({q["family"] for q in dev_queries})
    rng.shuffle(families)
    queues = {
        lang: [
            [q for q in dev_queries if q["family"] == family and q["lang"] == lang]
            for family in families
        ]
        for lang in ("zh", "en")
    }
    flat: dict[str, list[dict]] = {}
    for lang in ("zh", "en"):
        ordered: list[dict] = []
        index = 0
        while True:
            added = False
            for family_queue in queues[lang]:
                if index < len(family_queue):
                    ordered.append(family_queue[index])
                    added = True
            if not added:
                break
            index += 1
        flat[lang] = ordered
    result: list[dict] = []
    index = 0
    while len(result) < len(dev_queries):
        for lang in ("zh", "en"):
            if index < len(flat[lang]):
                result.append(flat[lang][index])
        index += 1
    return result


def _method_entry(kind: str, dev_metrics: dict, holdout_metrics: dict, cost: dict) -> dict:
    return {
        "kind": kind,
        "metrics": {"dev": dev_metrics, "holdout": holdout_metrics},
        "cost": cost,
    }


def _base_cost(
    train_samples: int, training_ms: float, inference_ms: float, parameter_count: int, epochs: int
) -> dict:
    return {
        "training_samples": train_samples,
        "training_ms": round(training_ms, 6),
        "inference_ms_per_query": round(inference_ms, 6),
        "parameter_count": parameter_count,
        "parameter_bytes": parameter_count * 8,
        "epochs": epochs,
    }


def _learners_for_subset(
    train_queries: list[dict], holdout_texts: list[str]
) -> tuple[dict[str, dict], dict[str, dict]]:
    """Fit both CPU learners on one subset; return (models, measurements)."""
    models: dict[str, dict] = {}
    measurements: dict[str, dict] = {}
    specs = (
        ("fit_zero", (0.0,) * FEATURE_DIM, (0.0,) * TOOL_COUNT),
        ("fit_prior", PRIOR_WEIGHTS, PRIOR_BIASES),
    )
    for name, init_w, init_b in specs:
        start = time.perf_counter()
        weights, biases = _fit_linear(train_queries, init_w, init_b)
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        ranker = LinearRanker(weights, biases, kind=name)
        models[name] = {"weights": weights, "biases": biases, "ranker": ranker}
        measurements[name] = {
            "training_ms": elapsed_ms,
            "inference_ms": _time_inference(ranker, holdout_texts),
        }
    return models, measurements


def run_experiment(seed: int = DEFAULT_SEED) -> dict:
    """Run the deterministic synthetic ranking experiment; return plain data."""
    seed = int(seed)
    queries = generate_queries(seed)
    dev_queries = [q for q in queries if q["split"] == "dev"]
    holdout_queries = [q for q in queries if q["split"] == "holdout"]
    holdout_texts = [q["text"] for q in holdout_queries]

    # Non-learned methods.
    lexical = LexicalRanker()
    handwritten = HandwrittenRanker()
    direct = _direct_ranker()
    fixed_order = lambda _text: list(CANDIDATE_IDS)  # noqa: E731

    methods: dict[str, dict] = {}
    cue_total = sum(len(cues) for cues in HANDWRITTEN_CUES.values())
    for name, ranker, kind, params in (
        ("fixed_order", fixed_order, "fixed_candidate_order", 0),
        ("lexical_tfidf", lexical, "lexical_baseline", 0),
        ("handwritten_scoring", handwritten, "handwritten_scoring", 0),
        ("direct_params", direct, "direct_small_params", PARAMETER_COUNT),
    ):
        dev_metrics = _evaluate(ranker, dev_queries)
        holdout_metrics = _evaluate(ranker, holdout_queries)
        cost = _base_cost(
            0,
            0.0,
            _time_inference(ranker, holdout_texts),
            params,
            0,
        )
        if name == "handwritten_scoring":
            cost["cue_count"] = cue_total
        methods[name] = _method_entry(kind, dev_metrics, holdout_metrics, cost)

    # Learning curve.  The full-size point also provides fit_zero / fit_prior.
    ordered_dev = _ordered_dev_queries(dev_queries, seed)
    curve: dict[str, list[dict]] = {"fit_zero": [], "fit_prior": []}
    full_models: dict[str, dict] = {}
    full_measurements: dict[str, dict] = {}
    seen_sizes: set[int] = set()
    for fraction in LEARNING_FRACTIONS:
        n = max(1, min(len(ordered_dev), round(len(ordered_dev) * fraction)))
        if n in seen_sizes:
            continue
        seen_sizes.add(n)
        subset = ordered_dev[:n]
        models, measurements = _learners_for_subset(subset, holdout_texts)
        for name in ("fit_zero", "fit_prior"):
            ranker = models[name]["ranker"]
            holdout_metrics = _evaluate(ranker, holdout_queries)
            train_metrics = _evaluate(ranker, subset)
            curve[name].append(
                {
                    "fraction": fraction,
                    "samples": n,
                    "train_top1": train_metrics["top1_accuracy"],
                    "holdout_top1": holdout_metrics["top1_accuracy"],
                    "holdout_top3": holdout_metrics["top3_hit_rate"],
                    "holdout_mrr": holdout_metrics["mrr"],
                    "holdout_by_language": holdout_metrics["by_language"],
                    "training_ms": round(measurements[name]["training_ms"], 6),
                    "inference_ms_per_query": round(measurements[name]["inference_ms"], 6),
                    "parameter_count": PARAMETER_COUNT,
                    "parameter_bytes": PARAMETER_COUNT * 8,
                    "epochs": EPOCHS,
                }
            )
        if n == len(ordered_dev):
            full_models = models
            full_measurements = measurements

    for name in ("fit_zero", "fit_prior"):
        ranker = full_models[name]["ranker"]
        dev_metrics = _evaluate(ranker, dev_queries)
        holdout_metrics = _evaluate(ranker, holdout_queries)
        cost = _base_cost(
            len(dev_queries),
            full_measurements[name]["training_ms"],
            full_measurements[name]["inference_ms"],
            PARAMETER_COUNT,
            EPOCHS,
        )
        cost.update({"learning_rate": LEARNING_RATE, "l2": L2})
        methods[name] = _method_entry(
            "cpu_fit_from_zero" if name == "fit_zero" else "cpu_finetune_prior",
            dev_metrics,
            holdout_metrics,
            cost,
        )

    # Summary is computed from this run's measured results; no method is predeclared.
    holdout_scores = {
        name: entry["metrics"]["holdout"]["top1_accuracy"] for name, entry in methods.items()
    }
    best_top1 = max(holdout_scores.values())
    best_names = sorted(name for name, score in holdout_scores.items() if score == best_top1)
    mrr_scores = {name: entry["metrics"]["holdout"]["mrr"] for name, entry in methods.items()}
    best_mrr = max(mrr_scores.values())
    best_mrr_names = sorted(name for name, score in mrr_scores.items() if score == best_mrr)

    dev_families = sorted({q["family"] for q in dev_queries})
    holdout_families = sorted({q["family"] for q in holdout_queries})
    dataset = {
        "synthetic": True,
        "seed": seed,
        "candidates": list(CANDIDATE_IDS),
        "candidate_count": len(CANDIDATE_IDS),
        "task_family_count": len(FAMILIES),
        "dev_family_count": len(dev_families),
        "holdout_family_count": len(holdout_families),
        "dev_families": dev_families,
        "holdout_families": holdout_families,
        "dev_query_count": len(dev_queries),
        "holdout_query_count": len(holdout_queries),
        "languages": sorted({q["lang"] for q in queries}),
        "split_rule": "whole task families are assigned to dev or holdout; paraphrases stay together",
    }

    return {
        "command": "experiment rank",
        "synthetic": True,
        "seed": seed,
        "dataset": dataset,
        "feature_names": list(FEATURE_NAMES),
        "model": {
            "type": "linear softmax ranking model",
            "parameter_count": PARAMETER_COUNT,
            "feature_count": FEATURE_DIM,
            "tool_bias_count": TOOL_COUNT,
            "prior_weights": list(PRIOR_WEIGHTS),
            "prior_biases": list(PRIOR_BIASES),
            "epochs": EPOCHS,
            "learning_rate": LEARNING_RATE,
            "l2": L2,
            "optimizer": "full-batch gradient descent on CPU",
        },
        "methods": methods,
        "learning_curve": {
            "fractions": list(LEARNING_FRACTIONS),
            "learners": curve,
            "non_learned_holdout_top1": {
                name: methods[name]["metrics"]["holdout"]["top1_accuracy"]
                for name in ("fixed_order", "lexical_tfidf", "handwritten_scoring", "direct_params")
            },
        },
        "summary": {
            "best_holdout_top1": best_names,
            "best_holdout_top1_accuracy": best_top1,
            "best_holdout_mrr": best_mrr_names,
            "best_holdout_mrr_value": best_mrr,
            "holdout_top1_by_method": holdout_scores,
            "note": "排名由本次合成数据实测结果计算，不预设任何方法胜出；不能外推到真实任务。",
        },
    }


def _export_report(root: Path, payload: dict) -> Path:
    report_dir = Path(root) / ".fom"
    report_dir.mkdir(parents=True, exist_ok=True)
    path = report_dir / "experiment-report.json"
    tmp_path = report_dir / "experiment-report.json.tmp"
    tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp_path.replace(path)
    return path


def rank_command(args) -> dict:
    """argparse callback: run the experiment and optionally export a report."""
    root = Path(args.root)
    seed = int(getattr(args, "seed", DEFAULT_SEED))
    result = run_experiment(seed)
    if bool(getattr(args, "no_report", False)):
        result["report"] = {"written": False, "path": None}
    else:
        payload = {"schema": REPORT_SCHEMA, **result}
        path = _export_report(root, payload)
        result["report"] = {"written": True, "path": str(path)}
    return result


def register(subparsers) -> None:
    """Register the optional `experiment rank` command."""
    experiment = subparsers.add_parser(
        "experiment", help="Offline Lab experiments on synthetic tool-choice ranking"
    )
    commands = experiment.add_subparsers(dest="experiment_command", required=True)
    rank = commands.add_parser(
        "rank", help="Compare lexical, handwritten, direct-parameter and CPU-fitted rankers"
    )
    rank.add_argument(
        "--seed",
        type=int,
        default=DEFAULT_SEED,
        help=f"deterministic synthetic data seed (default: {DEFAULT_SEED})",
    )
    report_group = rank.add_mutually_exclusive_group()
    report_group.add_argument(
        "--report",
        dest="no_report",
        action="store_false",
        help="write .fom/experiment-report.json (default)",
    )
    report_group.add_argument(
        "--no-report",
        dest="no_report",
        action="store_true",
        help="do not write .fom/experiment-report.json",
    )
    rank.set_defaults(func=rank_command, no_report=False)
