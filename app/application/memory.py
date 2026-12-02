'''短期记忆：记住每个会话最近几轮的问题和 SQL，供追问时做增量改写。'''

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import Deque

DEFAULT_SESSION = "default"
DEFAULT_TURNS = 3

MEMORY_HINT = (
    "\n如果用户这次的话是在追问上一轮（例如只说「再按渠道拆」「换成按月看」），"
    "就在上一轮 SQL 上做最小改动，只改维度或筛选条件，不要从头重写。"
)


@dataclass(frozen=True)
class Turn:
    '''一轮问答的骨架：问的是什么，最后真正跑的是哪条 SQL。'''

    question: str
    sql: str
    channel: str = "ask"


class ConversationMemory:
    '''按会话存最近 N 轮，超出自动丢最老的；纯内存，进程重启即失效。'''

    def __init__(self, max_turns: int = DEFAULT_TURNS) -> None:
        '''窗口至少为 1，否则刚记下的一轮会被 deque 立刻挤掉。'''

        self._max_turns = max(1, max_turns)
        self._sessions: dict[str, Deque[Turn]] = {}

    def remember(self, session_id: str, question: str, sql: str,channel="ask") -> None:
        '''记一轮；SQL 为空说明这轮没跑通，不记，免得下一轮照着错的改。'''

        if not sql:
            return
        self._box(session_id).append(Turn(question=question, sql=sql,channel=channel))

    def history(self, session_id: str) -> tuple[Turn, ...]:
        '''按时间顺序取出这个会话还记得的轮次。'''

        return tuple(self._box(session_id))

    def messages(self, session_id: str) -> list[dict[str, str]]:
        '''摊成 chat 消息：用户问一句、助手答一条 SQL，正好接在本次提问前面。'''

        pairs: list[dict[str, str]] = []
        for turn in self._box(session_id):
            pairs.append({"role": "user", "content": turn.question})
            pairs.append({"role": "assistant", "content": turn.sql})
        return pairs

    def last_sql(self, session_id: str) -> str:
        '''上一轮真正跑通的 SQL，没有就返回空串。'''

        box = self._box(session_id)
        return box[-1].sql if box else ""

    def last_channel(self, session_id: str) -> str:
        '''上一轮走的哪条通道；没有历史就返回空串。'''

        box = self._box(session_id)
        return box[-1].channel if box else ""

    def forget(self, session_id: str) -> None:
        '''用户点「新对话」时清空这个会话。'''

        self._sessions.pop(_key(session_id), None)

    def size(self, session_id: str) -> int:
        '''这个会话现在还记得几轮，调试和测试用。'''

        return len(self._box(session_id))

    def _box(self, session_id: str) -> Deque[Turn]:
        '''取这个会话的窗口，没有就现建；maxlen 负责自动丢最老的。'''

        return self._sessions.setdefault(_key(session_id), deque(maxlen=self._max_turns))


def _key(session_id: str) -> str:
    '''空会话名统一落到默认桶，免得 None 和空串各存一份。'''

    return session_id or DEFAULT_SESSION
