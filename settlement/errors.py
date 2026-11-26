"""业务异常。"""

from __future__ import annotations


class SettlementError(Exception):
    """本服务抛出的异常基类。"""


class InputError(SettlementError):
    """交换材料本身格式或引用不成立。"""


class BusinessError(SettlementError):
    """交易状态不允许该操作（超量、重复确认、已封账改写等）。"""

    def __init__(self, code: str, message: str, **details):
        super().__init__(message)
        self.code = code
        self.details = details
