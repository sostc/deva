"""VirtualPortfolio - Bandit系统/虚拟持仓/持仓同步

别名/关键词: 虚拟持仓、持仓同步、virtual portfolio

管理虚拟股票的买入、卖出和持仓。
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from deva import NB
from deva.naja.register import SR
from deva.naja.bandit.positions_store import POSITIONS_WRITE_LOCK

log = logging.getLogger(__name__)

VIRTUAL_PORTFOLIO_TABLE = "naja_bandit_virtual_portfolio"
UNIFIED_POSITIONS_TABLE = "naja_bandit_positions"

_MARKET_TOKENS = {"US", "HK", "SH", "SZ", "CN"}


def normalize_code(code: str) -> str:
    """持仓/信号代码归一：剥市场前缀与后缀，统一小写。

    ❗``update_price`` 原来是 ``pos.stock_code == stock_code`` **严格等值**比较。
    而持仓里存的是 ``NVDA``（大写，历史写入），行情总线推的是 ``nvda``，
    于是一只票都匹配不上 —— 表现就是「NVDA 的成本价和现价永远是 450.0」，
    450 是当初按金额折算时用的占位价。价格不动 → 浮盈亏、止盈止损、
    「持仓价格陈旧」全部跟着失真，但界面上看不出任何异常。
    """
    text = str(code or "").strip()
    if not text:
        return ""
    if "." in text:
        head, _sep, tail = text.partition(".")
        t = tail if tail else head
        if t.upper() in _MARKET_TOKENS:
            t = head
        text = t
    low = text.lower()
    for prefix in ("sh", "sz", "us", "hk"):
        if low.startswith(prefix) and len(low) > len(prefix):
            return low[len(prefix):]
    return low


@dataclass
class VirtualPosition:
    """虚拟持仓"""
    position_id: str
    strategy_id: str
    strategy_name: str
    stock_code: str
    stock_name: str
    entry_price: float
    current_price: float
    quantity: float
    entry_time: float
    last_update_time: float
    status: str = "OPEN"
    stop_loss: float = 0.0
    take_profit: float = 0.0
    exit_price: float = 0.0
    exit_time: float = 0.0
    close_reason: str = ""  # 平仓原因: STOP_LOSS, TAKE_PROFIT, MANUAL, FORCE
    market_time: float = 0.0  # 行情数据时间（买入时的行情时间）
    signal_confidence: float = 0.5  # 开仓时信号的信心度

    @property
    def return_pct(self) -> float:
        if self.entry_price <= 0:
            return 0.0
        return (self.current_price - self.entry_price) / self.entry_price * 100
    
    @property
    def profit_loss(self) -> float:
        return (self.current_price - self.entry_price) * self.quantity
    
    @property
    def market_value(self) -> float:
        return self.current_price * self.quantity

    @property
    def price(self) -> float:
        """兼容旧接口：price 表示当前价格。"""
        return self.current_price

    @property
    def amount(self) -> float:
        """兼容旧接口：amount 表示当前市值。"""
        return self.market_value
    
    @property
    def holding_seconds(self) -> float:
        # dataclass 无法依赖注入，保留 SR() fallback
        from deva.naja.register import SR
        market_time = SR('market_time_service').get_market_time()
        return market_time - self.entry_time


class VirtualPortfolio:
    """虚拟持仓组合

    管理虚拟股票的买入和卖出：
    1. 创建虚拟买入持仓
    2. 更新持仓价格
    3. 检查止盈止损
    4. 平仓处理
    - 使用统一持仓表 naja_bandit_positions
    """

    def __init__(self, account_name: str = "虚拟测试"):
        self.account_name = account_name
        self._positions: Dict[str, VirtualPosition] = {}
        self._lock = threading.RLock()
        self._market_time_service = None  # 显式依赖注入

        self._db = NB(UNIFIED_POSITIONS_TABLE)

        self._total_capital = 1000000.0
        self._used_capital = 0.0
        self._max_position_pct = 0.2
        self._max_total_pct = 0.8

        self._position_callbacks: List[Callable[[str, VirtualPosition], None]] = []
        self._close_callbacks: List[Callable[[str, VirtualPosition, str], None]] = []

        self._load_positions()

    # ---- 仓位限额（只读）——给调用方做分批用 ------------------------
    # 底仓一次性买到位时最容易撞的就是这两个限额。以前调用方只能自己猜
    # 0.2 这个魔数，或者干脆 bypass_limits 绕过风控。这里显式暴露，
    # 让调用方能**分批**补齐，既不猜也不绕。
    @property
    def single_position_budget(self) -> float:
        """单笔开仓的金额上限（total_capital × max_position_pct）。"""
        return self._total_capital * self._max_position_pct

    @property
    def category_position_budget(self) -> float:
        """总持仓的金额上限（total_capital × max_total_pct）。"""
        return self._total_capital * self._max_total_pct

    def set_market_time_service(self, service) -> None:
        """显式设置 MarketTimeService（依赖注入）"""
        self._market_time_service = service
    
    @property
    def _mts(self):
        """获取 MarketTimeService（注入优先，SR fallback 仅开发用）

        ❗注入的对象必须真的是 MarketTimeService。TradingClock 不含
        get_market_time()，历史上被误注入过，结果每次开/平仓都抛
        AttributeError。这里做一次能力校验：注入物不具备该接口时自动
        退回 SR('market_time_service')，避免静默刷屏报错。
        """
        injected = self._market_time_service
        if injected is not None:
            if hasattr(injected, 'get_market_time'):
                return injected
            log.error(
                "[VirtualPortfolio] 注入的 market_time_service=%r 不含 "
                "get_market_time()，已回退到 SR('market_time_service')，请检查装配",
                type(injected).__name__,
            )
        from deva.naja.register import SR
        return SR('market_time_service')
    
    def _load_positions(self):
        """从统一数据库加载持仓"""
        try:
            from dataclasses import fields as dc_fields
            valid_fields = {f.name for f in dc_fields(VirtualPosition)}

            accounts_data = self._db.get("accounts", {})
            account_data = accounts_data.get(self.account_name, {})
            positions_data = account_data.get("positions", {})

            for pos_id, pos_data in positions_data.items():
                if isinstance(pos_data, dict):
                    filtered_data = {k: v for k, v in pos_data.items() if k in valid_fields}
                    self._positions[pos_id] = VirtualPosition(**filtered_data)

            self._used_capital = sum(
                pos.entry_price * pos.quantity
                for pos in self._positions.values()
                if pos.status == "OPEN"
            )
            self._total_capital = account_data.get("total_capital", 1000000.0)
            log.info(f"已加载 {len(self._positions)} 个虚拟持仓，已用资金: {self._used_capital:.2f}")
        except Exception as e:
            import traceback
            log.error(f"加载持仓失败: {e}\n{traceback.format_exc()}")

    def _save_positions(self):
        """保存持仓到统一数据库

        ❗整个「读 accounts → 改 → 写回」必须在 ``POSITIONS_WRITE_LOCK`` 内：
        ``PortfolioManager`` 的每个账户也在改同一个 ``accounts`` 键，不加锁会
        出现「我先读、它后读、我先写、它后写」—— 我的更新被它的旧快照覆盖，
        而且没有任何报错。
        """
        try:
            with POSITIONS_WRITE_LOCK:
                accounts_data = self._db.get("accounts", {})
                if self.account_name not in accounts_data:
                    accounts_data[self.account_name] = {"account_type": "virtual"}

                positions_data = {pos_id: vars(pos) for pos_id, pos in self._positions.items()}
                accounts_data[self.account_name]["positions"] = positions_data
                accounts_data[self.account_name]["total_capital"] = self._total_capital
                accounts_data[self.account_name]["used_capital"] = self._used_capital
                self._db["accounts"] = accounts_data
        except Exception as e:
            log.error(f"保存持仓失败: {e}")

    def flush(self) -> None:
        """把内存里的持仓状态落库。

        ``update_price()`` 只改内存（价格 tick 太频繁，每 tick 落库扛不住），
        所以需要一个显式出口。由 ``PortfolioPriceFeed`` 按秒级节流调用 ——
        否则重启之后现价又回到上一次落库的旧快照。
        """
        with self._lock:
            self._save_positions()
    
    def register_position_callback(self, callback: Callable[[str, VirtualPosition], None]):
        """注册持仓更新回调"""
        self._position_callbacks.append(callback)
    
    def register_close_callback(self, callback: Callable[[str, VirtualPosition, str], None]):
        """注册平仓回调"""
        self._close_callbacks.append(callback)
    
    def clear_all_positions(self) -> int:
        """清空所有持仓（平仓）"""
        with self._lock:
            open_positions = [p for p in self._positions.values() if p.status == "OPEN"]
            count = 0
            for pos in open_positions:
                self.close_position(pos.position_id, reason="手动清空")
                count += 1
            log.info(f"已手动清空 {count} 个持仓")
            return count
    
    def clear_history(self) -> int:
        """清空历史持仓记录"""
        with self._lock:
            count = len(self._positions)
            self._positions.clear()
            self._used_capital = 0.0
            self._save_positions()
            log.info(f"已清空 {count} 个历史持仓记录")
            return count
    
    def open_position(
        self,
        strategy_id: str,
        strategy_name: str,
        stock_code: str,
        stock_name: str,
        price: float,
        quantity: float = 0.0,
        amount: float = 0.0,
        stop_loss_pct: float = -5.0,
        take_profit_pct: float = 10.0,
        market_time: float = 0.0,
        signal_confidence: float = 0.5,
        bypass_limits: bool = False,
    ) -> Optional[VirtualPosition]:
        """开仓（虚拟买入）
        
        Args:
            strategy_id: 策略 ID
            strategy_name: 策略名称
            stock_code: 股票代码
            stock_name: 股票名称
            price: 买入价格
            quantity: 买入数量
            amount: 买入金额（如果 quantity=0，则使用 amount 计算）
            stop_loss_pct: 止损百分比
            take_profit_pct: 止盈百分比
            bypass_limits: 绕过仓位限额检查。

                **仅供"必须完成、不可失败"的回购义务使用**。
                做 T 卖出产生的份额是约定要买回的，若因为撞到仓位上限而买不回来，
                就等于侵蚀了长期持有的底仓 —— 这比超限本身严重得多。
                日常开仓必须保持 False。
            
        Returns:
            VirtualPosition: 持仓对象
        """
        with self._lock:
            if price <= 0:
                log.warning(f"开仓价格无效: {price}")
                return None
            
            if quantity <= 0 and amount <= 0:
                log.warning("数量和金额都无效")
                return None
            
            if quantity <= 0:
                quantity = amount / price
            
            position_value = quantity * price
            used = self._used_capital + position_value

            if not bypass_limits:
                if used > self._total_capital * self._max_total_pct:
                    log.warning(f"总持仓超限: {used} > {self._total_capital * self._max_total_pct}")
                    return None

                if position_value > self._total_capital * self._max_position_pct:
                    log.warning(f"单笔持仓超限: {position_value} > {self._total_capital * self._max_position_pct}")
                    return None
            else:
                log.warning(
                    f"[VirtualPortfolio] ⚠️ 本次开仓绕过仓位限额（回购义务专用）: "
                    f"{stock_code} qty={quantity:.2f}，已用 {used:.0f}/总额 {self._total_capital:.0f}"
                )
            
            base_id = f"VP_{stock_code}_{int(time.time() * 1000)}"
            # ★ 同一毫秒内对同一标的连开两笔时，毫秒时间戳会撞车：
            #   第二笔直接 ``_positions[id] = ...`` 覆盖第一笔，份额凭空蒸发，
            #   而调用方（包括份额守恒校验）完全看不到异常。
            #   真实场景里分批建仓、强制回购恰恰会在同一个 poll 里连续下单。
            position_id = base_id
            suffix = 0
            while position_id in self._positions:
                suffix += 1
                position_id = f"{base_id}_{suffix}"

            mts = self._mts
            entry_time = mts.get_market_time()
            current_market_time = mts.get_market_time()

            position = VirtualPosition(
                position_id=position_id,
                strategy_id=strategy_id,
                strategy_name=strategy_name,
                stock_code=stock_code,
                stock_name=stock_name,
                entry_price=price,
                current_price=price,
                quantity=quantity,
                entry_time=entry_time,
                last_update_time=entry_time,
                status="OPEN",
                stop_loss=price * (1 + stop_loss_pct / 100),
                take_profit=price * (1 + take_profit_pct / 100),
                market_time=market_time if market_time > 0 else current_market_time,
                signal_confidence=signal_confidence,
            )
            
            self._positions[position_id] = position
            self._used_capital += position_value
            
            self._save_positions()
            
            log.info(f"虚拟开仓: {stock_name}({stock_code}) 数量={quantity:.2f} 价格={price:.2f}")
            
            return position
    
    def update_price(self, stock_code: str, current_price: float) -> List[dict]:
        """更新持仓价格

        Args:
            stock_code: 股票代码
            current_price: 当前价格

        Returns:
            List[dict]: 触发止盈止损的平仓列表
        """
        log.debug(f"[VirtualPortfolio] 📈 update_price 被调用: {stock_code} @ {current_price}")

        with self._lock:
            closed = []
            want = normalize_code(stock_code)
            # ❗时间戳必须在动价格**之前**取好。
            #
            # 原实现把 ``self._mts.get_market_time()`` 写在循环体内、紧跟
            # ``position.current_price = current_price`` 之后。一旦时间服务没装配
            # （``SR('market_time_service')`` 抛 KeyError），异常就落在「价格已经
            # 改了、止损还没判」的中间态 —— 价格变新，止损失效，而且调用方只看到
            # 一个异常，完全不知道账本已经被改了一半。
            try:
                now_ts = self._mts.get_market_time()
            except Exception as e:  # noqa: BLE001
                log.warning(
                    "[VirtualPortfolio] 取市场时间失败（%s: %s），本次回退到本地时间；"
                    "价格与止损判定不受影响",
                    type(e).__name__, e,
                )
                now_ts = time.time()

            matching_positions = [
                (pos_id, pos) for pos_id, pos in self._positions.items()
                if normalize_code(pos.stock_code) == want and pos.status == "OPEN"
            ]

            log.debug(f"[VirtualPortfolio] 🔍 找到 {len(matching_positions)} 个匹配的持仓")

            for pos_id, position in matching_positions:
                old_price = position.current_price
                position.current_price = current_price
                position.last_update_time = now_ts

                log.debug(f"[VirtualPortfolio] 💰 更新持仓 {pos_id}: {stock_code} {old_price} -> {current_price}")
                
                for callback in self._position_callbacks:
                    try:
                        callback(pos_id, position)
                    except Exception as e:
                        log.error(f"持仓更新回调失败: {e}")
                
                close_reason = None
                if position.stop_loss > 0 and current_price <= position.stop_loss:
                    close_reason = "STOP_LOSS"
                elif position.take_profit > 0 and current_price >= position.take_profit:
                    close_reason = "TAKE_PROFIT"
                
                if close_reason:
                    closed_pos = self.close_position(pos_id, current_price, close_reason)
                    if closed_pos:
                        closed.append(closed_pos)
            
            self._save_positions()
            return closed
    
    def close_position(
        self,
        position_id: str,
        exit_price: float,
        reason: str = "MANUAL",
    ) -> Optional[VirtualPosition]:
        """平仓

        Args:
            position_id: 持仓 ID
            exit_price: 平仓价格
            reason: 平仓原因

        Returns:
            VirtualPosition: 平仓的持仓对象
        """
        with self._lock:
            position = self._positions.get(position_id)
            if not position or position.status != "OPEN":
                return None

            # ❗时间戳必须在**改状态之前**取。
            #
            # 原实现先写 ``status = "CLOSED"`` / ``exit_price``，然后才
            # ``exit_time = self._mts.get_market_time()``。只要时间服务不可用
            # （单例没注册、装配顺序错），异常就落在中间：
            #   内存里已经 CLOSED，但 exit_time / close_reason 是空、
            #   `_used_capital` 没减、`_save_positions()` 没跑、平仓回调没触发。
            # 结果是「关了但没结账」—— 幽灵持仓，账本与内存永久不一致，
            # 而且日志里只看得到一个异常，看不出账已经改了一半。
            try:
                exit_time = self._mts.get_market_time()
            except Exception as e:  # noqa: BLE001
                log.warning(
                    "[VirtualPortfolio] 平仓取市场时间失败（%s: %s），回退本地时间；"
                    "平仓本身照常完成",
                    type(e).__name__, e,
                )
                exit_time = time.time()

            position.exit_price = exit_price
            position.current_price = exit_price
            position.status = "CLOSED"

            if exit_time < position.entry_time:
                log.warning(f"[VirtualPortfolio] 平仓时间倒置检测: exit_time({exit_time:.0f}) < entry_time({position.entry_time:.0f})，使用 entry_time + 1")
                exit_time = position.entry_time + 1
            position.exit_time = exit_time

            position.close_reason = reason

            actual_pnl = (exit_price - position.entry_price) * position.quantity

            self._used_capital -= position.entry_price * position.quantity

            for callback in self._close_callbacks:
                try:
                    callback(position_id, position, reason)
                except Exception as e:
                    log.error(f"平仓回调失败: {e}")

            log.info(f"虚拟平仓: {position.stock_name}({position.stock_code}) "
                    f"收益率={position.return_pct:.2f}% 原因={reason}")

            self._save_positions()
            return position
    
    def reduce_position(
        self,
        position_id: str,
        quantity: float,
        exit_price: float,
        reason: str = "REDUCE",
    ) -> Optional[VirtualPosition]:
        """部分减仓（保留剩余份额）

        做 T 专用。为什么需要它而不是先用 ``close_position`` 再建仓：
        ``close_position`` 会把整条持仓关掉，要保留余数就得重新 ``open_position``，
        那样 ``entry_time`` 会变成今天，份额被判成"当日买入"，
        次日之前的 T+1 判断全部失真。这个方法原地减数量，
        ``entry_time`` / ``entry_price`` 保持原样。

        加权平均成本的处理上，调用方应当**按数量比例**在多条同标的持仓间分摊，
        这样剩余部分的加权平均成本不变 —— 与 A 股实际的
        加权平均成本法一致（卖出不指定批次）。

        Returns:
            减仓后的持仓对象（已全平则为 None 的兄弟值：返回对象但 status=CLOSED）
        """
        self._last_reduce_status = "failed"
        with self._lock:
            position = self._positions.get(position_id)
            if not position or position.status != "OPEN":
                return None
            if quantity <= 0:
                log.warning(f"减仓数量非法: {quantity}")
                return None

            qty = min(float(quantity), position.quantity)
            released = position.entry_price * qty

            position.current_price = exit_price
            position.last_update_time = self._mts.get_market_time()
            position.quantity = max(0.0, position.quantity - qty)
            self._used_capital = max(0.0, self._used_capital - released)

            if position.quantity <= 1e-9:
                position.quantity = 0.0
                position.status = "CLOSED"
                position.exit_price = exit_price
                exit_time = self._mts.get_market_time()
                position.exit_time = max(exit_time, position.entry_time + 1)
                position.close_reason = reason
                for callback in self._close_callbacks:
                    try:
                        callback(position_id, position, reason)
                    except Exception as e:
                        log.error(f"平仓回调失败: {e}")
            else:
                for callback in self._position_callbacks:
                    try:
                        callback(position_id, position)
                    except Exception as e:
                        log.error(f"持仓更新回调失败: {e}")

            log.info(
                f"虚拟减仓: {position.stock_name}({position.stock_code}) "
                f"减 {qty:.2f} @{exit_price:.3f} 余 {position.quantity:.2f} 原因={reason}"
            )
            self._save_positions()
            # 虚拟盘本地账本即时扣减，卖出即确认，不存在「在飞」
            self._last_reduce_status = "confirmed"
            return position

    @property
    def last_reduce_status(self) -> str:
        """最近一次 ``reduce_position`` 的结果。

        虚拟盘是本地账本，减仓即时生效，只可能 confirmed / failed，
        永远不会有券商那边才有的 pending。
        """
        return getattr(self, "_last_reduce_status", "failed")

    def close_all(self, reason: str = "FORCE") -> int:
        """平所有持仓"""
        with self._lock:
            count = 0
            for pos_id in list(self._positions.keys()):
                position = self._positions.get(pos_id)
                if position and position.status == "OPEN":
                    if self.close_position(pos_id, position.current_price, reason):
                        count += 1
            return count
    
    def get_position(self, position_id: str) -> Optional[VirtualPosition]:
        """获取持仓"""
        return self._positions.get(position_id)
    
    def get_positions_by_stock(self, stock_code: str) -> List[VirtualPosition]:
        """获取股票的持仓（代码已归一，``NVDA``/``nvda``/``US.NVDA`` 视为同一只）"""
        want = normalize_code(stock_code)
        return [p for p in self._positions.values()
                if normalize_code(p.stock_code) == want and p.status == "OPEN"]
    
    def get_positions_by_strategy(self, strategy_id: str) -> List[VirtualPosition]:
        """获取策略的持仓"""
        return [p for p in self._positions.values() 
                if p.strategy_id == strategy_id and p.status == "OPEN"]
    
    def get_all_positions(self, status: Optional[str] = None) -> List[VirtualPosition]:
        """获取所有持仓"""
        if status is None:
            return list(self._positions.values())
        return [p for p in self._positions.values() if p.status == status]
    
    def get_summary(self) -> dict:
        """获取组合摘要"""
        positions = self.get_all_positions(status="OPEN")
        
        if not positions:
            return {
                "total_value": 0.0,
                "total_capital": self._total_capital,
                "used_capital": 0.0,
                "available_capital": self._total_capital,
                "position_count": 0,
                "total_return": 0.0,
                "total_profit_loss": 0.0
            }
        
        total_value = sum(p.market_value for p in positions)
        total_cost = sum(p.entry_price * p.quantity for p in positions)
        total_profit_loss = sum(p.profit_loss for p in positions)
        
        return {
            "total_value": total_value,
            # total_capital 是 cash_ratio = available / total 的分母。此前缺失，
            # 三个消费点都写 `summary.get('total_capital', 1)` → 分母兜底成 1,
            # cash_ratio 变成「可用资金的数值本身」（如 590000），
            # 使 manas RiskEngine 的 base_T 变成大负数后撞下限 0.5。
            "total_capital": self._total_capital,
            "used_capital": self._used_capital,
            "available_capital": self._total_capital - self._used_capital,
            "position_count": len(positions),
            # 口径：**百分数**（3.5 表示 +3.5%）。与本模块 UI 以及
            # attention/kernel/state.py 的阈值（-5 / -2 / 10）一致。
            # manas 的阈值是小数口径，故消费侧自行 /100（见 manas_engine）。
            "total_return": (total_value - total_cost) / total_cost * 100 if total_cost > 0 else 0,
            "total_profit_loss": total_profit_loss
        }
    
    def set_capital(self, capital: float):
        """设置总资金"""
        self._total_capital = capital
    
    def set_max_position_pct(self, pct: float):
        """设置单笔持仓比例"""
        self._max_position_pct = max(0.01, min(1.0, pct))
    
    def set_max_total_pct(self, pct: float):
        """设置总持仓比例"""
        self._max_total_pct = max(0.01, min(1.0, pct))


