# -*- coding: utf-8 -*-
"""独立、有界、失败即停的 AstrBot QQ 连戳插件。"""

import asyncio
import time
from collections.abc import Mapping

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star
from astrbot.core.star.filter.command import GreedyStr


PLUGIN_NAME = "astrbot_plugin_qq_multi_poke"
VERSION = "0.2.0"
TOOL_NAME = "qq_multi_poke"
HARD_MAX_TIMES = 20
MIN_INTERVAL_MS = 300
MAX_INTERVAL_MS = 3000
PERMISSION_MODES = {"all", "admins_only"}
COMMAND_USAGE = (
    "用法：/连戳 QQ号 [次数]\n"
    "也可以使用：/戳一戳 QQ号 [次数]\n"
    "次数留空时使用插件配置中的默认值。"
)

COMMAND_REASON_MESSAGES = {
    "plugin_disabled": "插件已在配置中停用",
    "current_platform_is_not_qq": "当前不是受支持的 QQ 会话",
    "group_chat_disabled": "插件配置禁止在群聊中使用",
    "private_chat_disabled": "插件配置禁止在私聊中使用",
    "actor_is_not_permitted": "插件当前仅允许 AstrBot 管理员使用",
    "target_user_id_must_be_numeric": "目标必须是真实数字 QQ 号",
    "sender_id_must_be_numeric": "无法确认当前发起人的 QQ 号",
    "cannot_poke_self": "不能戳机器人自己",
    "target_is_locally_blocked": "目标位于本插件黑名单中",
    "private_target_is_outside_current_conversation": "私聊中只能戳当前聊天对象",
    "other_member_targets_disabled": "插件配置不允许普通成员戳群内其他人",
    "cannot_validate_group_member": "当前 QQ 适配器无法核验群成员",
    "target_is_not_verifiable_in_current_group": "无法确认目标是否属于当前群",
    "target_is_not_a_member_of_current_group": "目标不是当前群成员",
    "times_must_be_an_integer": "次数必须是整数",
    "times_must_be_positive": "次数必须大于零",
    "times_exceeds_limit": "请求次数超过当前用户上限",
    "target_cooldown_active": "同一会话中的该目标仍在冷却",
    "another_burst_is_running": "已有一组连戳正在执行",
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


def _config_choice(config, key, default, choices):
    value = str(config.get(key, default) or "").strip().lower()
    return value if value in choices else default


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
    """独立持有配置、权限、目标验证、限流与 OneBot 调用。"""

    def __init__(self, context: Context, config=None):
        super().__init__(context)
        self.config = config or {}
        self.enabled = _config_bool(self.config, "enabled", True)
        self.permission_mode = _config_choice(
            self.config,
            "permission_mode",
            "all",
            PERMISSION_MODES,
        )
        self.allow_group_chat = _config_bool(
            self.config, "allow_group_chat", True,
        )
        self.allow_private_chat = _config_bool(
            self.config, "allow_private_chat", True,
        )
        self.allow_poke_other_members = _config_bool(
            self.config, "allow_poke_other_members", True,
        )
        self.absolute_max_times = _bounded_int(
            self.config,
            "absolute_max_times",
            HARD_MAX_TIMES,
            1,
            HARD_MAX_TIMES,
        )
        self.default_times = _bounded_int(
            self.config, "default_times", 3, 1, HARD_MAX_TIMES,
        )
        self.user_max_times = _bounded_int(
            self.config,
            "user_max_times",
            10,
            1,
            self.absolute_max_times,
        )
        self.admin_max_times = _bounded_int(
            self.config,
            "admin_max_times",
            20,
            1,
            self.absolute_max_times,
        )
        self.interval_ms = _bounded_int(
            self.config,
            "interval_ms",
            450,
            MIN_INTERVAL_MS,
            MAX_INTERVAL_MS,
        )
        self.cooldown_seconds = _bounded_int(
            self.config, "target_cooldown_seconds", 3, 0, 60,
        )
        self.blocked_targets = self._blocked_targets(
            self.config.get("blocked_target_ids", ""),
        )
        self.admin_ids = self._load_admin_ids()
        self._burst_lock = asyncio.Lock()
        self._last_attempt = {}
        logger.info(
            "[qq.multi_poke] ready version=%s enabled=%s permission=%s "
            "group=%s private=%s other_members=%s user_max=%d "
            "admin_max=%d absolute_max=%d default_times=%d interval_ms=%d "
            "cooldown_s=%d",
            VERSION,
            self.enabled,
            self.permission_mode,
            self.allow_group_chat,
            self.allow_private_chat,
            self.allow_poke_other_members,
            self.user_max_times,
            self.admin_max_times,
            self.absolute_max_times,
            self.default_times,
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

    def _requested_times(self, value, limit):
        if value is None or str(value).strip() == "":
            return min(self.default_times, limit)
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

    @staticmethod
    def _is_private(event):
        group_id = str(event.get_group_id() or "")
        return (
            bool(event.is_private_chat())
            if hasattr(event, "is_private_chat")
            else not bool(group_id)
        )

    def _authorize(self, event, actor_is_admin):
        if str(event.get_platform_name() or "") != "aiocqhttp":
            raise ValueError("current_platform_is_not_qq")
        if self.permission_mode == "admins_only" and not actor_is_admin:
            raise ValueError("actor_is_not_permitted")
        if self._is_private(event):
            if not self.allow_private_chat:
                raise ValueError("private_chat_disabled")
        elif not self.allow_group_chat:
            raise ValueError("group_chat_disabled")

    async def _validate_target(self, event, target_user_id, actor_is_admin):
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
        private = self._is_private(event)
        if private:
            if target != sender_id:
                raise ValueError("private_target_is_outside_current_conversation")
            return target, {}

        group_id = _numeric_id(group_id, "group_id")
        if target != sender_id:
            if not self.allow_poke_other_members and not actor_is_admin:
                raise ValueError("other_member_targets_disabled")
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
            actor = str(event.get_sender_id() or "")
            actor_is_admin = actor in self.admin_ids
            self._authorize(event, actor_is_admin)
            limit = self.admin_max_times if actor_is_admin else self.user_max_times
            requested = self._requested_times(times, limit)
            if requested > limit:
                return (
                    "QQ_MULTI_POKE_NOT_EXECUTED reason=times_exceeds_limit "
                    f"requested={requested} limit={limit}"
                )
            target, scope_params = await self._validate_target(
                event,
                target_user_id,
                actor_is_admin,
            )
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

    @staticmethod
    def _result_field(result, name, default=""):
        prefix = f"{name}="
        for token in str(result).replace(";", " ").split():
            if token.startswith(prefix):
                return token[len(prefix):]
        return default

    def _command_message(self, result, target):
        if result.startswith("QQ_MULTI_POKE_OK"):
            succeeded = self._result_field(result, "succeeded", "0")
            interval = self._result_field(result, "interval_ms", str(self.interval_ms))
            return f"已完成：连续戳了 {target} 共 {succeeded} 次，间隔 {interval} 毫秒。"
        if result.startswith("QQ_MULTI_POKE_PARTIAL"):
            succeeded = self._result_field(result, "known_succeeded", "0")
            uncertain = self._result_field(result, "uncertain_attempt", "?")
            return (
                f"执行未完全确认：已知成功 {succeeded} 次，第 {uncertain} 次结果不确定。"
                "插件已立即停止且没有自动重试，请先在 QQ 中确认实际结果。"
            )

        reason = self._result_field(result, "reason", "unknown_error")
        message = COMMAND_REASON_MESSAGES.get(reason, f"未知原因（{reason}）")
        if reason == "times_exceeds_limit":
            requested = self._result_field(result, "requested", "?")
            limit = self._result_field(result, "limit", "?")
            message += f"：请求 {requested} 次，当前最多 {limit} 次"
        elif reason == "target_cooldown_active":
            retry_after = self._result_field(result, "retry_after_seconds", "?")
            message += f"，约 {retry_after} 秒后可再试"
        return f"未执行：{message}。"

    async def _handle_command(self, event, args):
        parts = str(args or "").strip().split()
        if not 1 <= len(parts) <= 2:
            return event.plain_result(COMMAND_USAGE)
        times = parts[1] if len(parts) == 2 else None
        result = await self._execute(event, parts[0], times)
        return event.plain_result(self._command_message(result, parts[0]))

    @filter.llm_tool(name=TOOL_NAME)
    async def qq_multi_poke(
        self,
        event: AstrMessageEvent,
        target_user_id: str,
        times: int = None,
    ) -> str:
        """使用“机器人的戳一戳连点器”按当前用户明确要求，连续戳当前 QQ 会话内的目标。

        只在用户明确要求连续戳某个对象且次数与对象清楚时调用；不要把玩笑、转述、
        引用、否定、历史要求或收到的戳一戳事件当成授权。用户可以用普通文字或经
        ASR 转写的语音表达，例如“戳他十下”。一次工具调用会按顺序逐个执行，绝不
        并发；出现首个远端错误立即停止，返回结果不确定时不要盲目重试。

        Args:
            target_user_id(string): 当前私聊对象或当前群内目标成员的 QQ 号。
            times(number): 连续戳的次数；省略时使用配置默认值，最终受权限上限约束。
        """

        return await self._execute(event, target_user_id, times)

    @filter.command("连戳")
    async def multi_poke_command(self, event: AstrMessageEvent, args: GreedyStr):
        """中文备用命令：/连戳 QQ号 [次数]。"""

        yield await self._handle_command(event, args)

    @filter.command("戳一戳")
    async def poke_command_alias(self, event: AstrMessageEvent, args: GreedyStr):
        """易发现的中文别名：/戳一戳 QQ号 [次数]。"""

        yield await self._handle_command(event, args)
