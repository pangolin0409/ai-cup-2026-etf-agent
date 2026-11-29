"""
限制帳求解（ADR-0013）：每檔在有效區間內依偏好比例分錢；現金或檔數守不住，才依序讓步。

不做什麼：不決定限制（寫入點見 utils/rules/trade_limit_writers.py），不換算股數（orders.py）。
上游：AllocatorAgent.run() 給偏好、帳本、目標、讓步順序要用的信號。
下游：配置%、新增的帳本筆（讓步、檔數上限）、讓步後仍守不住的規則。
不變量：配置一律落在有效區間內；讓步只動 relaxable_for 含該規則的筆，依 RELAXATION_STEPS 順序。
"""

from dataclasses import dataclass, replace

from config import settings
from agents.allocator.snapshot import BUY, HOLD, SELL
from utils.rules.trade_limit_writers import BENCH, HALF_HOLD_NO_ADD, HOLD_NO_ADD
from utils.rules.trade_limits import (
    RULE_CASH_MAX,
    RULE_STOCK_COUNT_MIN,
    TIER_COST_NOISE,
    TIER_OFFICIAL,
    LimitBounds,
    active_limits,
    append_limits,
    effective_bounds,
    make_limit,
    make_relaxation,
)

BY_ALLOCATOR = "allocator"
STOCK_COUNT_MAX = "stock_count_max"
POSITIVE_ALLOCATION_EPSILON = 1e-9  # 小於此值視為沒配置，避免浮點雜訊算成一檔
BISECTION_ITERATIONS = 100  # 二分法找比例係數，100 次後誤差遠小於 1 股

RULE_LABELS = {RULE_CASH_MAX: f"現金 <{settings.CASH_RATIO_MAX:.0%}", RULE_STOCK_COUNT_MIN: f"持股 ≥{settings.SELECTOR_TARGET_MIN} 檔"}


@dataclass(frozen=True)
class SolveTargets:
    """求解目標：投資比例、讓步觸發線、檔數範圍。Risk／Compliance 退件時由 feedback.py 調整。"""

    investment_target: float = settings.TARGET_INVESTMENT_RATIO
    cash_relax_trigger: float = settings.CASH_RELAX_TRIGGER_RATIO
    stock_count_min: int = settings.SELECTOR_TARGET_MIN
    stock_count_max: int = settings.SELECTOR_TARGET_MAX


@dataclass(frozen=True)
class RelaxationContext:
    """讓步順序要看的事實：信號、誰有持股、誰是主名單、誰是候補。"""

    signal_analysis: dict
    held_codes: frozenset
    main_codes: tuple
    bench_codes: tuple

    @classmethod
    def from_state(cls, state: dict) -> "RelaxationContext":
        held = frozenset(code for code, holding in state["current_holdings"].items() if holding.get("shares", 0) > 0)
        return cls(state["signal_analysis"], held, tuple(state.get("selected_stocks", [])), tuple(state.get("bench_stocks", [])))

    def action_of(self, code: str) -> str | None:
        return self.signal_analysis.get(code, {}).get("action")


@dataclass(frozen=True)
class SolveResult:
    allocation: dict
    ledger: list
    feasibility: dict
    unresolved_rules: list


def _clamp(value: float, bounds: LimitBounds) -> float:
    return min(max(value, bounds.lower), bounds.upper)


def fill_within_bounds(preference: dict, bounds: dict, investment_target: float) -> dict:
    """配置 = clamp(λ × 偏好, 下限, 上限)，λ 用二分法找到使合計 = 投資目標。

    偏好為 0 的股票只拿下限。上限全部頂滿還不到目標，就停在頂滿（多的留現金，
    交給讓步處理）；下限合計已超過目標，就停在下限。
    """

    def allocation_at(scale: float) -> dict:
        return {code: _clamp(scale * preference[code], bounds[code]) if preference[code] > 0 else bounds[code].lower
                for code in preference}

    if sum(allocation_at(0.0).values()) >= investment_target:
        return allocation_at(0.0)
    saturated = {code: bounds[code].upper if preference[code] > 0 else bounds[code].lower for code in preference}
    if sum(saturated.values()) <= investment_target:
        return saturated

    low_scale, high_scale = 0.0, 1.0
    while sum(allocation_at(high_scale).values()) < investment_target:
        high_scale *= 2
    for _ in range(BISECTION_ITERATIONS):
        middle = (low_scale + high_scale) / 2
        if sum(allocation_at(middle).values()) < investment_target:
            low_scale = middle
        else:
            high_scale = middle
    return allocation_at(high_scale)


def scale_soft_lowers(bounds: dict, investment_target: float) -> dict:
    """下限加總超過投資目標時，第 3 級（成本與雜訊，例：BUY 鎖）的下限依比例壓低，現金不被吃光。

    第 3 級是第一個讓的；第 0–2 級的下限不動。
    """

    total_lower = sum(item.lower for item in bounds.values())
    if total_lower <= investment_target:
        return bounds
    soft_codes = {
        code for code, item in bounds.items()
        if item.lower > 0 and item.lower_limit and item.lower_limit["tier"] >= TIER_COST_NOISE
    }
    soft_total = sum(bounds[code].lower for code in soft_codes)
    if soft_total <= 0:
        return bounds
    scale = max(investment_target - (total_lower - soft_total), 0.0) / soft_total
    return {code: replace(item, lower=item.lower * scale) if code in soft_codes else item for code, item in bounds.items()}


def check_feasibility(bounds: dict, targets: SolveTargets) -> dict:
    """ADR-0013 的可行性：上限加總 ≥ 1−25%、下限加總 ≤ 100%、上限 > 0 的檔數 ≥ 20。"""

    upper_total = sum(item.upper for item in bounds.values())
    lower_total = sum(item.lower for item in bounds.values())
    open_count = sum(1 for item in bounds.values() if item.upper > POSITIVE_ALLOCATION_EPSILON)
    return {
        "upper_total": round(upper_total, 4),
        "lower_total": round(lower_total, 4),
        "open_count": open_count,
        "feasible": upper_total >= 1 - settings.CASH_RATIO_MAX and lower_total <= 1 and open_count >= targets.stock_count_min,
    }


def positive_count(allocation: dict) -> int:
    return sum(1 for value in allocation.values() if value > POSITIVE_ALLOCATION_EPSILON)


def is_violated(rule: str, allocation: dict, targets: SolveTargets) -> bool:
    if rule == RULE_CASH_MAX:
        return 1 - sum(allocation.values()) > targets.cash_relax_trigger + POSITIVE_ALLOCATION_EPSILON
    return positive_count(allocation) < targets.stock_count_min


def _by_conviction(codes: list[str], context: RelaxationContext) -> list[str]:
    """信心度高的先讓，同信心度主名單先於候補。"""

    main = set(context.main_codes)
    return sorted(codes, key=lambda code: (-context.signal_analysis[code].get("confidence", 0.0), code not in main, code))


def _bench_buy(context: RelaxationContext) -> list[str]:
    return [code for code in context.bench_codes if code not in context.held_codes and context.action_of(code) == BUY]


def _held_hold(context: RelaxationContext) -> list[str]:
    return [code for code in context.signal_analysis if code in context.held_codes and context.action_of(code) == HOLD]


def _unheld_buy(context: RelaxationContext) -> list[str]:
    """空手 BUY 沒有限制可讓；列進來是為了補檔數時給偏好 0 的（沒 Layer2 分數）最低偏好。"""

    return [code for code in context.main_codes if code not in context.held_codes and context.action_of(code) == BUY]


def _unheld_hold(context: RelaxationContext) -> list[str]:
    ordered = list(dict.fromkeys(context.main_codes + context.bench_codes))
    return [code for code in ordered if code not in context.held_codes and context.action_of(code) == HOLD]


def _held_not_selling(context: RelaxationContext) -> list[str]:
    return [code for code in context.signal_analysis if code in context.held_codes and context.action_of(code) != SELL]


# 讓步順序（ADR-0013 決策 5）：(步驟名, 挑股票, 這一步可以讓掉的限制種類)
RELAXATION_STEPS = {
    RULE_STOCK_COUNT_MIN: (
        # 已持有不賣的先保住：不用新買，且沒分數（例：前一天續補進來）偏好是 0 時會被賣光
        ("held_not_selling", _held_not_selling, set()),
        ("bench_buy", _bench_buy, {BENCH}),
        ("unheld_buy", _unheld_buy, set()),
        ("unheld_hold", _unheld_hold, {HOLD_NO_ADD, BENCH}),
    ),
    RULE_CASH_MAX: (
        ("bench_buy", _bench_buy, {BENCH}),
        ("held_hold", _held_hold, {HOLD_NO_ADD}),
        ("half_hold", _held_not_selling, {HALF_HOLD_NO_ADD, HOLD_NO_ADD}),
    ),
}


def relaxations_for(ledger: list, code: str, rule: str, kinds: set[str]) -> list[dict]:
    """這檔在這一步可以讓掉的限制，各寫一筆 relax；relaxable_for 不含 rule 的不碰（不變量 L4）。"""

    return [
        make_relaxation(limit, rule, BY_ALLOCATOR, f"為守 {RULE_LABELS[rule]} 讓步：{limit['reason']}")
        for limit in active_limits(ledger, code)
        if limit["kind"] in kinds and rule in limit["relaxable_for"]
    ]


class _Solver:
    """帶著帳本反覆求解：每讓一步就重算區間、重新分錢。"""

    def __init__(self, preference: dict, ledger: list, targets: SolveTargets) -> None:
        self.preference = preference
        self.ledger = list(ledger)
        self.targets = targets
        self.allocation = self.fill()

    def bounds(self) -> dict:
        bounds = {code: effective_bounds(self.ledger, code) for code in self.preference}
        return scale_soft_lowers(bounds, self.targets.investment_target)

    def fill(self) -> dict:
        return fill_within_bounds(self.preference, self.bounds(), self.targets.investment_target)

    def append(self, limits: list[dict]) -> None:
        self.ledger = append_limits(self.ledger, limits)
        self.allocation = self.fill()

    def relax_until_satisfied(self, rule: str, context: RelaxationContext) -> None:
        for _step_name, pick_codes, kinds in RELAXATION_STEPS[rule]:
            for code in _by_conviction([c for c in pick_codes(context) if c in self.preference], context):
                if not is_violated(rule, self.allocation, self.targets):
                    return
                relaxations = relaxations_for(self.ledger, code, rule, kinds)
                opens_room = bool(relaxations) and self._opens_room(code, relaxations)
                # 退件重算時，前一輪的讓步筆已在帳本（區間已開），但偏好每輪從頭算，仍要重給最低偏好
                already_open = effective_bounds(self.ledger, code).upper > POSITIVE_ALLOCATION_EPSILON
                floored = (rule == RULE_STOCK_COUNT_MIN and (opens_room or not kinds or already_open)
                           and self._give_floor_preference(code))
                if opens_room:
                    self.append(relaxations)
                elif floored:
                    self.allocation = self.fill()

    def _give_floor_preference(self, code: str) -> bool:
        """為檔數讓步的股票偏好是 0（空手又沒 Layer2 分數，例：大跌日官方名單續補，#41）時，給目前最低的正偏好。

        偏好 0 讓了也分不到錢，檔數照樣守不住；最低偏好則排在審核過的股票後面。
        只在補檔數時給：平常日沒分數的空手股偏好仍是 0，配置不變。回傳有沒有改。
        """

        if self.preference.get(code, 0.0) > 0:
            return False
        positive = [value for value in self.preference.values() if value > 0]
        if not positive:
            return False
        self.preference = {**self.preference, code: min(positive)}
        return True

    def _opens_room(self, code: str, relaxations: list[dict]) -> bool:
        """讓步後上限沒有變大（例：還有不可讓的防禦期、Half_Hold 限制）就不讓，帳本不留沒作用的讓步。"""

        trial_ledger = append_limits(self.ledger, relaxations)
        upper_before = effective_bounds(self.ledger, code).upper
        return effective_bounds(trial_ledger, code).upper > upper_before + POSITIVE_ALLOCATION_EPSILON

    def cap_stock_count(self) -> None:
        """檔數超過上限：配置最低、沒有下限的股票上限設 0（第 1 級，由 Allocator 寫）。"""

        excess = positive_count(self.allocation) - self.targets.stock_count_max
        if excess <= 0:
            return
        bounds = self.bounds()
        removable = [code for code, value in self.allocation.items()
                     if value > POSITIVE_ALLOCATION_EPSILON and bounds[code].lower <= POSITIVE_ALLOCATION_EPSILON]
        removed = sorted(removable, key=lambda code: (self.allocation[code], code))[:excess]
        self.append([
            make_limit(code, STOCK_COUNT_MAX, BY_ALLOCATOR, TIER_OFFICIAL,
                       f"持股超過 {self.targets.stock_count_max} 檔，配置最低的不配", max_weight=0.0)
            for code in removed
        ])


def solve_allocation(preference: dict, ledger: list, targets: SolveTargets, context: RelaxationContext) -> SolveResult:
    """算區間 → 可行性 → 依偏好分錢 → 檔數、現金守不住才讓步 → 檔數超過上限就砍最低的。

    檔數先讓：補進來的股票也會吃掉現金，常常現金一起解決。
    """

    solver = _Solver(preference, ledger, targets)
    feasibility = check_feasibility(solver.bounds(), targets)
    for rule in (RULE_STOCK_COUNT_MIN, RULE_CASH_MAX):
        solver.relax_until_satisfied(rule, context)
    solver.cap_stock_count()
    unresolved = [rule for rule in (RULE_STOCK_COUNT_MIN, RULE_CASH_MAX) if is_violated(rule, solver.allocation, targets)]
    return SolveResult(solver.allocation, solver.ledger, feasibility, unresolved)
