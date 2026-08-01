# -*- coding: utf-8 -*-
"""Independent, bounded QQ multi-poke tool for AstrBot 4.26.7."""

import asyncio
import time
from collections.abc import Mapping

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star
from astrbot.core.star.filter.command import GreedyStr


PLUGIN_NAME = "astrbot_plugin_qq_multi_poke"
VERSION = "0.1.0"
TOOL_NAME = "qq_multi_poke"
HARD_MAX_TIMES = 20
MIN_INTERVAL_MS = 300
MAX_INTERVAL_MS = 3000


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


def _unwrap_data(value):
    if not isinstance(value, Mapping):
        return {}
    data = value.get("data")
    return dict(data) if isinstance(data, Mapping) else dict(value)


class QQMultiPoke(Star):
    """Owns its configuration, validation, rate limits, and OneBot calls."""

    def __init__(self, context: Context, config=None):
        super().__init__(context)
        self.config = config or {}
        self.enabled = _config_bool(self.config, "enabled", True)
        self.default_times = _bounded_int(
            self.config,
            "default_times",
            3,
            1,
            10,
        )
        self.user_max_times = _bounded_int(
            self.config,
            "user_max_times",
            10,
            1,
            HARD_MAX_TIMES,
        )
        self.admin_max_times = _bounded_int(
            self.config,
            "admin_max_times",
            20,
            1,
            HARD_MAX_TIMES,
        )
        self.interval_ms = _bounded_int(
            self.config,
            "interval_ms",
            450,
            MIN_INTERVAL_MS,
            MAX_INTERVAL_MS,
        )
        self.cooldown_seconds = _bounded_int(
            self.config,
            "target_cooldown_seconds",
            3,
            0,
            60,
        )
        self.blocked_targets = self._blocked_targets(
            self.config.get("blocked_target_ids", ""),
        )
        self.admin_ids = self._load_admin_ids()
        self._burst_lock = asyncio.Lock()
        self._last_attempt = {}
        logger.info(
            "[qq.multi_poke] ready version=%s enabled=%s user_max=%d "
            "admin_max=%d interval_ms=%d cooldown_s=%d",
            VERSION,
            self.enabled,
            self.user_max_times,
            self.admin_max_times,
            self.interval_ms,
            self.cooldown_seconds,
        )

    @staticmethod
    def _blocked_targets(value):
        if isinstance(value, str):
            items = value.replace("，", ",").split(",")
        elif isinstance(value, (list, tuple, set)):
            items = value
        else:
            items = ()
        return {
            str(item).strip()
            for item in items
            if str(item).strip().isdigit() and len(str(item).strip()) <= 20
        }

    def _load_admin_ids(self):
        try:
            global_config = self.context.get_config()
            values = global_config.get("admins_id", []) if global_config else []
            return {str(value).strip() for value in values if str(value).strip()}
        except Exception as exc:
            logger.error("[qq.multi_poke] admin config unavailable err=%r", exc)
            return set()

    @staticmethod
    def _scope(event):
        group_id = str(event.get_group_id() or "")
        private = (
            bool(event.is_private_chat())
            if hasattr(event, "is_private_chat")
            else not bool(group_id)
        )
        if private:
            session = str(event.get_session_id() or event.get_sender_id() or "")
            return f"private:{session}"
        return f"group:{group_id}"

    def _requested_times(self, value):
        if value is None or str(value).strip() == "":
            return self.default_times
        if isinstance(value, bool):
            raise ValueError("times_must_be_an_integer")
        if isinstance(value, float) and not value.is_integer():
            raise ValueError("times_must_be_an_integer")
        try:
            number = int(value)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("times_must_be_an_integer") from exc
        if number < 1:
            raise ValueError("times_must_be_positive")
        return number

    async def _validate_target(self, event, target_user_id):
        if str(event.get_platform_name() or "") != "aiocqhttp":
            raise ValueError("current_platform_is_not_qq")
        target = _numeric_id(target_user_id, "target_user_id")
        self_id = str(event.get_self_id() or "")
        if target == self_id:
            raise ValueError("cannot_poke_self")
        if target in self.blocked_targets:
            raise ValueError("target_is_locally_blocked")

        sender_id = _numeric_id(event.get_sender_id(), "sender_id")
        group_id = str(event.get_group_id() or "")
        private = (
            bool(event.is_private_chat())
            if hasattr(event, "is_private_chat")
            else not bool(group_id)
        )
        if private:
            if target != sender_id:
                raise ValueError("private_target_is_outside_current_conversation")
            return target, {}

        group_id = _numeric_id(group_id, "group_id")
        if target != sender_id:
            bot = getattr(event, "bot", None)
            if not callable(getattr(bot, "call_action", None)):
                raise ValueError("cannot_validate_group_member")
            try:
                response = await bot.call_action(
                    "get_group_member_info",
                    group_id=int(group_id),
                    user_id=int(target),
                    no_cache=False,
                )
            except Exception as exc:
                raise ValueError("target_is_not_verifiable_in_current_group") from exc
            member = _unwrap_data(response)
            if str(member.get("user_id") or "") != target:
                raise ValueError("target_is_not_a_member_of_current_group")
        return target, {"group_id": int(group_id)}

    def _cooldown_remaining(self, key):
        previous = self._last_attempt.get(key)
        if previous is None or self.cooldown_seconds <= 0:
            return 0.0
        return max(0.0, self.cooldown_seconds - (time.monotonic() - previous))

    def _remember_attempt(self, key):
        self._last_attempt[key] = time.monotonic()
        if len(self._last_attempt) > 512:
            oldest = sorted(self._last_attempt, key=self._last_attempt.get)[:128]
            for item in oldest:
                self._last_attempt.pop(item, None)

    async def _execute(self, event, target_user_id, times=None):
        if not self.enabled:
            return "QQ_MULTI_POKE_NOT_EXECUTED reason=plugin_disabled"
        try:
            requested = self._requested_times(times)
            actor = str(event.get_sender_id() or "")
            limit = (
                self.admin_max_times if actor in self.admin_ids else self.user_max_times
            )
            if requested > limit:
                return (
                    "QQ_MULTI_POKE_NOT_EXECUTED reason=times_exceeds_limit "
                    f"requested={requested} limit={limit}"
                )
            target, scope_params = await self._validate_target(event, target_user_id)
        except (TypeError, ValueError) as exc:
            return f"QQ_MULTI_POKE_NOT_EXECUTED reason={exc}"

        key = f"{self._scope(event)}:{target}"
        remaining = self._cooldown_remaining(key)
        if remaining > 0:
            return (
                "QQ_MULTI_POKE_NOT_EXECUTED reason=target_cooldown_active "
                f"retry_after_seconds={remaining:.1f}"
            )
        if self._burst_lock.locked():
            return "QQ_MULTI_POKE_NOT_EXECUTED reason=another_burst_is_running"

        bot = getattr(event, "bot", None)
        if not callable(getattr(bot, "call_action", None)):
            return "QQ_MULTI_POKE_NOT_EXECUTED reason=onebot_action_unavailable"

        succeeded = 0
        async with self._burst_lock:
            try:
                for index in range(requested):
                    params = {"user_id": int(target), **scope_params}
                    try:
                        await bot.call_action("send_poke", **params)
                    except Exception as exc:
                        self._remember_attempt(key)
                        logger.error(
                            "[qq.multi_poke] remote uncertain scope=%s target=%s "
                            "known_succeeded=%d uncertain_attempt=%d err=%r",
                            self._scope(event),
                            target,
                            succeeded,
                            succeeded + 1,
                            exc,
                        )
                        return (
                            "QQ_MULTI_POKE_PARTIAL remote_result_uncertain=true "
                            f"requested={requested} known_succeeded={succeeded} "
                            f"uncertain_attempt={succeeded + 1}; stopped; "
                            "do_not_retry_blindly"
                        )
                    succeeded += 1
                    if index + 1 < requested:
                        await asyncio.sleep(self.interval_ms / 1000.0)
            finally:
                if succeeded:
                    self._remember_attempt(key)

        logger.info(
            "[qq.multi_poke] ok scope=%s target=%s requested=%d succeeded=%d",
            self._scope(event),
            target,
            requested,
            succeeded,
        )
        return (
            "QQ_MULTI_POKE_OK "
            f"requested={requested} succeeded={succeeded} interval_ms={self.interval_ms}"
        )

    @filter.llm_tool(name=TOOL_NAME)
    async def qq_multi_poke(
        self,
        event: AstrMessageEvent,
        target_user_id: str,
        times: int = None,
    ) -> str:
        """按用户当前仍然有效的明确要求，连续戳一戳当前 QQ 会话内的目标。

        只在用户明确要求连续戳某个对象且次数与对象清楚时调用；不要把玩笑、转述、
        引用、否定、历史要求或收到的戳一戳事件当成授权。用户可以用普通文字或经
        ASR 转写的语音表达，例如“戳他十下”。一次工具调用会按顺序逐个执行，绝不
        并发；出现首个远端错误立即停止，返回结果不确定时不要盲目重试。

        Args:
            target_user_id(string): 当前私聊对象或当前群内目标成员的 QQ 号。
            times(number): 连续戳的次数；普通用户默认最多 10 次。
        """

        return await self._execute(event, target_user_id, times)

    @filter.command("连戳")
    async def multi_poke_command(self, event: AstrMessageEvent, args: GreedyStr):
        """备用格式：/连戳 QQ号 [次数]。"""

        parts = str(args or "").strip().split()
        if not 1 <= len(parts) <= 2:
            yield event.plain_result("用法：/连戳 QQ号 [次数]")
            return
        times = parts[1] if len(parts) == 2 else None
        result = await self._execute(event, parts[0], times)
        yield event.plain_result(result)
