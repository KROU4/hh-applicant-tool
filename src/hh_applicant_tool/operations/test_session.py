# Этот модуль можно использовать как образец для других
from __future__ import annotations

import argparse
import logging
from typing import TYPE_CHECKING

from ..main import BaseNamespace, BaseOperation

if TYPE_CHECKING:
    from ..main import HHApplicantTool


logger = logging.getLogger(__package__)


class Namespace(BaseNamespace):
    pass


class Operation(BaseOperation):
    """Проверка браузерной сессии, полученной при авторизации"""

    __aliases__: list[str] = []

    def setup_parser(self, parser: argparse.ArgumentParser) -> None:
        # parser
        ...

    def run(self, tool: HHApplicantTool, args: BaseNamespace) -> None:
        state = tool.check_web_session()
        if state is True:
            print("✅ Сессия сайта hh.ru активна")
        elif state is False:
            logger.warning("Вы не авторизованы!")
        else:
            logger.warning("Не удалось проверить сессию сайта hh.ru")
