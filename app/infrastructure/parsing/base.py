'''解析器基类：把各种格式的文件统一变成纯文本。

模板方法：parse() 固定"检查 - 解析 - 判空 - 包装异常"的流程，
子类只实现 _parse()。新增格式不必重写公共检查。
'''

from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path


class ParseError(Exception):
    '''解析失败：文件不存在、编码无法识别、抠不出文本。'''


class UnsupportedFormat(ParseError):
    '''扩展名不在白名单，属于使用错误而非数据问题。'''


class BaseParser(ABC):
    '''解析器的公共流程：检查文件、调 _parse、判空、包装异常。子类只实现 _parse。'''

    # 类属性而非方法：分发表要在 import 期就建好，那时还没有实例
    extensions: tuple[str, ...] = ()

    @abstractmethod
    def _parse(self, path: Path) -> str:
        '''子类唯一要实现的方法。抛任何异常都会被 parse() 包装。'''

    def parse(self, path: Path) -> str:
        '''公共入口，子类不要覆写。'''
        path = Path(path)
        if not path.is_file():
            raise ParseError(f"文件不存在或不是文件: {path}")

        try:
            text = self._parse(path)
        except ParseError:
            raise
        except Exception as exc:
            raise ParseError(f"解析失败 {path.name}: {exc}") from exc

        text = text.strip()
        if not text:
            raise ParseError(f"未提取到文本内容: {path.name}")
        return text
