# -*- coding: utf-8 -*-
"""只负责客观参数校验与 OneBot 顺序发送的 QQ 连戳插件。"""

import asyncio
import json

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star
from astrbot.core.star.filter.command import GreedyStr


PLUGIN_NAME = "astrbot_plugin_qq_multi_poke"
VERSION = "0.3.3"
TOOL_NAME = "qq_multi_poke"
RECEIPT_SCHEMA = "qq_multi_poke_receipt_v1"
MIN_INTERVAL_MS = 0
MAX_INTERVAL_MS = 3000
COMMAND_USAGE = (
    "用法：/连戳 QQ号 次数\n"
    "也可以使用：/戳一戳 QQ号 次数\n"
    "QQ 号和次数都必须明确填写。"
)

COMMAND_REASON_MESSAGES = {
    "plugin_disabled": "插件已在配置中停用",
    "current_platform_is_not_qq": "当前不是受支持的 QQ 会话",
    "qq_number_must_be_numeric": "QQ 号必须是数字",
    "group_id_must_be_numeric": "当前群号无效",
    "poke_count_must_be_an_integer": "戳的数量必须是整数",
    "poke_count_must_be_positive": "戳的数量必须大于零",
    "onebot_action_unavailable": "当前 QQ 适配器没有提供戳一戳动作",
}


def _config_bool(config, key, default):
    value = config.get(key, default)
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"true", "1", "yes", "on"}:
            return True
        if normalized in {"false", "0", "no", "off", ""}:
            return False
    if isinstance(value, (int, float)):
        return value != 0
    return bool(default)


def _bounded_int(config, key, default, minimum, maximum):
    try:
        value = int(config.get(key, default))
    except (TypeError, ValueError, OverflowError):
        value = default
    return max(minimum, min(value, maximum))


def _numeric_id(value, label):
    text = str(value or "").strip()
    if not text.isdigit() or len(text) > 20:
        raise ValueError(f"{label}_must_be_numeric")
    return text


def _positive_integer(value, label):
    if value is None or isinstance(value, bool):
        raise ValueError(f"{label}_must_be_an_integer")
    if isinstance(value, float) and not value.is_integer():
        raise ValueError(f"{label}_must_be_an_integer")
    text = str(value).strip()
    if not text:
        raise ValueError(f"{label}_must_be_an_integer")
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{label}_must_be_an_integer") from exc
    if number < 1:
        raise ValueError(f"{label}_must_be_positive")
    return number


def _receipt(status, **facts):
    """Build one objective execution receipt for tools, commands and tests."""
    return {
        "schema": RECEIPT_SCHEMA,
        "status": status,
        **facts,
    }


def _receipt_json(receipt):
    return json.dumps(
        receipt,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )


class QQMultiPoke(Star):
    """持有客观执行边界与 OneBot 调用，不解释对话或判断行为意义。"""

    def __init__(self, context: Context, config=None):
        super().__init__(context)
        self.config = config or {}
        self.enabled = _config_bool(self.config, "enabled", True)
        self.interval_ms = _bounded_int(
            self.config,
            "interval_ms",
            450,
            MIN_INTERVAL_MS,
            MAX_INTERVAL_MS,
        )
        logger.info(
            "[qq.multi_poke] ready version=%s enabled=%s interval_ms=%d "
            "semantic_policy=prompt_context platform_limits=remote_authority",
            VERSION,
            self.enabled,
            self.interval_ms,
        )

    async def initialize(self):
        """把 AstrBot 旧式 docstring 词格加固为两个必填业务参数。"""

        manager_getter = getattr(self.context, "get_llm_tool_manager", None)
        if not callable(manager_getter):
            raise RuntimeError("qq_multi_poke_tool_manager_unavailable")
        manager = manager_getter()
        tool_getter = getattr(manager, "get_tool", None) or getattr(
            manager, "get_func", None
        )
        tool = tool_getter(TOOL_NAME) if callable(tool_getter) else None
        if tool is None:
            raise RuntimeError("qq_multi_poke_tool_registration_missing")
        tool.parameters = {
            "type": "object",
            "properties": {
                "qq_number": {
                    "type": "string",
                    "description": "要接收戳一戳动作的数字 QQ 号。",
                },
                "poke_count": {
                    "type": "integer",
                    "description": "要顺序发送的戳一戳动作数量。",
                },
            },
            "required": ["qq_number", "poke_count"],
            "additionalProperties": False,
        }
        logger.info(
            "[qq.multi_poke] tool schema hardened required=qq_number,poke_count "
            "additional_properties=false"
        )

    @staticmethod
    def _scope(event):
        group_id = str(event.get_group_id() or "")
        if group_id:
            return f"group:{group_id}"
        session = str(event.get_session_id() or "")
        return f"private:{session}"

    @staticmethod
    def _send_params(event, qq_number):
        if str(event.get_platform_name() or "") != "aiocqhttp":
            raise ValueError("current_platform_is_not_qq")
        target = _numeric_id(qq_number, "qq_number")
        params = {"user_id": int(target)}
        group_id = str(event.get_group_id() or "").strip()
        if group_id:
            params["group_id"] = int(_numeric_id(group_id, "group_id"))
        return target, params

    async def _execute(self, event, qq_number, poke_count):
        if not self.enabled:
            return _receipt(
                "not_executed",
                effect_applied=False,
                reason="plugin_disabled",
            )
        try:
            target, params = self._send_params(event, qq_number)
            requested = _positive_integer(poke_count, "poke_count")
        except (TypeError, ValueError) as exc:
            return _receipt(
                "not_executed",
                effect_applied=False,
                reason=str(exc),
            )

        bot = getattr(event, "bot", None)
        if not callable(getattr(bot, "call_action", None)):
            return _receipt(
                "not_executed",
                effect_applied=False,
                reason="onebot_action_unavailable",
                requested=requested,
            )

        succeeded = 0
        for index in range(requested):
            try:
                await bot.call_action("send_poke", **params)
            except Exception as exc:
                logger.error(
                    "[qq.multi_poke] remote uncertain scope=%s target=%s "
                    "known_succeeded=%d uncertain_attempt=%d err=%r",
                    self._scope(event),
                    target,
                    succeeded,
                    succeeded + 1,
                    exc,
                )
                return _receipt(
                    "partial",
                    effect_applied=None,
                    effect_state="uncertain",
                    known_effect_applied=succeeded > 0,
                    known_succeeded=succeeded,
                    remote_result_uncertain=True,
                    requested=requested,
                    stopped=True,
                    uncertain_attempt=succeeded + 1,
                )
            succeeded += 1
            if index + 1 < requested and self.interval_ms > 0:
                await asyncio.sleep(self.interval_ms / 1000.0)

        logger.info(
            "[qq.multi_poke] ok scope=%s target=%s requested=%d succeeded=%d",
            self._scope(event),
            target,
            requested,
            succeeded,
        )
        return _receipt(
            "ok",
            effect_applied=succeeded > 0,
            interval_ms=self.interval_ms,
            requested=requested,
            succeeded=succeeded,
        )

    def _command_message(self, result, target):
        status = str(result.get("status") or "")
        if status == "ok":
            succeeded = result.get("succeeded", 0)
            interval = result.get("interval_ms", self.interval_ms)
            return f"已完成：连续戳了 {target} 共 {succeeded} 次，间隔 {interval} 毫秒。"
        if status == "partial":
            succeeded = result.get("known_succeeded", 0)
            uncertain = result.get("uncertain_attempt", "?")
            return (
                f"执行已停止：已知成功 {succeeded} 次，"
                f"第 {uncertain} 次远端结果不确定。"
            )

        reason = str(result.get("reason") or "unknown_error")
        message = COMMAND_REASON_MESSAGES.get(reason, f"未知原因（{reason}）")
        return f"未执行：{message}。"

    async def _handle_command(self, event, args):
        parts = str(args or "").strip().split()
        if len(parts) != 2:
            return event.plain_result(COMMAND_USAGE)
        result = await self._execute(event, parts[0], parts[1])
        return event.plain_result(self._command_message(result, parts[0]))

    @filter.llm_tool(name=TOOL_NAME)
    async def qq_multi_poke(
        self,
        event: AstrMessageEvent,
        qq_number: str,
        poke_count: int,
    ) -> str:
        """向指定 QQ 号顺序发送指定次数的 OneBot 戳一戳动作。

        Args:
            qq_number(string): 要接收戳一戳动作的数字 QQ 号。
            poke_count(number): 要顺序发送的戳一戳动作数量。
        """

        receipt = await self._execute(event, qq_number, poke_count)
        return _receipt_json(receipt)

    @filter.command("连戳")
    async def multi_poke_command(self, event: AstrMessageEvent, args: GreedyStr):
        """中文备用命令：/连戳 QQ号 次数。"""

        yield await self._handle_command(event, args)

    @filter.command("戳一戳")
    async def poke_command_alias(self, event: AstrMessageEvent, args: GreedyStr):
        """易发现的中文别名：/戳一戳 QQ号 次数。"""

        yield await self._handle_command(event, args)
