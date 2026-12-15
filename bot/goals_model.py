"""
进球分布模型 —— 从盘口反推比分概率，供 edge 计算用

解决两个问题：
  1. 结算状态分布（审查第 11 项）：整数盘的走盘概率、四分之一盘的半赢/半输概率，
     二元式 `p×O−1` 算不出来，须先有比分分布。
  2. 净胜球分布（审查第 21 项）：-1/-1.5 等深盘要区分「赢1球」与「赢2球以上」，
     胜平负概率合并做不到。

方法：Dixon-Coles 修正的双泊松。
  · 从大小球盘口去抽水反推**全场期望总进球** λ_total
  · 从亚盘让球线把 λ_total 拆成主客两队期望 λ_home / λ_away
  · 假设两队进球各自服从泊松，联合分布 P(i,j) = Pois(i;λ_h) × Pois(j;λ_a) × τ(i,j)
  · τ 为 Dixon-Coles 低分修正，只作用于 0:0/0:1/1:0/1:1；rho<0 时提升 0:0 与 1:1、
    压低 0:1 与 1:0（τ(0,0)=1−λhλaρ，τ(0,1)=1+λhρ，τ(1,0)=1+λaρ，τ(1,1)=1−ρ）

⚠️ 模型局限（用前必读）：
  · 泊松假设「进球独立、强度恒定」，真实足球并非如此（红牌、战术变化、比赛状态）。
  · 结果完全依赖输入的 λ 估计；大小球盘口若本身被操盘扭曲，输出同样偏。
  · rho 取经验值 −0.05（业界常用区间 −0.03 ~ −0.15），未用本人战绩拟合。
  · 故输出属**模型估计**，不是观测频率。与 p_市场 冲突时以 p_市场 为准，
    本模型只用于 p_市场 无法给出的那部分（走盘/半赢概率、净胜球分布）。
"""

import math
from dataclasses import dataclass

# Dixon-Coles 低分修正强度。负值 = 提升 0:0 与 1:1、压低 0:1 与 1:0（见 _dc_tau）。
DC_RHO = -0.05
# 比分枚举上界（旧口径）：单队进球数算到 MAX_GOALS 后归一。λ 较高时尾部并不可忽略
# （λ=2.865 时超过 8 球约 0.28%），新口径用 goals_cutoff 按尾部概率自适应，至少仍为 8。
MAX_GOALS = 8
TAIL_EPS = 1e-8


@dataclass(frozen=True, slots=True)
class FitOptions:
    """泊松计算口径开关（docs/投注决策分层改造计划.md 5.1~5.3，每次只改一项做对照）。
    strict_ou：整数/四分之一大小球线只用单调的相邻半线市场价，非单调标 non_monotone 不裁剪；
    effective_fit：λ 拟合用 W/D（四分之一盘半赢/半输各扣一半本金）；
    tail：比分枚举的尾部阈值（None = 旧的固定 MAX_GOALS）。"""
    strict_ou: bool = False
    effective_fit: bool = False
    tail: float | None = None


LEGACY_FIT = FitOptions()
V2_FIT = FitOptions(strict_ou=True, effective_fit=True, tail=TAIL_EPS)


def _pois(k: int, lam: float) -> float:
    """泊松概率 P(X=k)。lam<=0 时退化为「必然 0 球」。"""
    if lam <= 0:
        return 1.0 if k == 0 else 0.0
    return math.exp(-lam) * lam ** k / math.factorial(k)


def _dc_tau(i: int, j: int, lam_h: float, lam_a: float, rho: float) -> float:
    """Dixon-Coles 修正因子，仅作用于 0-0/0-1/1-0/1-1 四个低分格。"""
    if i == 0 and j == 0:
        return 1.0 - lam_h * lam_a * rho
    if i == 0 and j == 1:
        return 1.0 + lam_h * rho
    if i == 1 and j == 0:
        return 1.0 + lam_a * rho
    if i == 1 and j == 1:
        return 1.0 - rho
    return 1.0


def _marginal(lam: float, n: int) -> list[float]:
    """Pois(0..n; λ)，递推一次，不在每格重算阶乘。"""
    if lam <= 0:
        return [1.0] + [0.0] * n
    out = [math.exp(-lam)]
    for k in range(1, n + 1):
        out.append(out[-1] * lam / k)
    return out


def goals_cutoff(lam_home: float, lam_away: float, tail: float = TAIL_EPS,
                 floor: int = MAX_GOALS) -> int:
    """两队各自尾和 P(X > n) < tail 所需的最小 n，取两者较大值，至少 floor。"""
    def need(lam: float) -> int:
        if lam <= 0:
            return 0
        p = cdf = math.exp(-lam)
        k = 0
        while 1.0 - cdf >= tail and k < 200:
            k += 1
            p *= lam / k
            cdf += p
        return k
    return max(floor, need(lam_home), need(lam_away))


def score_matrix(lam_home: float, lam_away: float,
                 rho: float = DC_RHO, *, max_goals: int | None = None,
                 tail: float | None = None) -> dict[tuple[int, int], float]:
    """比分联合概率 {(主进球, 客进球): 概率}，已归一。

    默认沿用旧口径（各算到 MAX_GOALS）；max_goals 指定固定上限；tail 给出时按
    goals_cutoff 自适应上限（新口径）。新口径下 DC 修正因子出现非正值时该输入不可用，
    抛 ValueError，不靠删掉格子掩盖。"""
    if tail is not None:
        n = goals_cutoff(lam_home, lam_away, tail)
        for i, j in ((0, 0), (0, 1), (1, 0), (1, 1)):
            if _dc_tau(i, j, lam_home, lam_away, rho) <= 0:
                raise ValueError("dc_tau_nonpositive")
    else:
        n = MAX_GOALS if max_goals is None else max_goals
    ph, pa = _marginal(lam_home, n), _marginal(lam_away, n)
    m: dict[tuple[int, int], float] = {}
    for i in range(n + 1):
        for j in range(n + 1):
            p = ph[i] * pa[j]
            if i <= 1 and j <= 1:
                p *= _dc_tau(i, j, lam_home, lam_away, rho)
            if p > 0:
                m[(i, j)] = p
    tot = sum(m.values())
    if tot > 0:
        m = {k: v / tot for k, v in m.items()}
    return m


def split_lambdas(total_goals: float, handicap: float) -> tuple[float, float]:
    """把期望总进球按让球线拆成主客两队期望进球（**粗略回退法**）。

    total_goals: 大小球盘口去抽水后的期望总进球（如 2.6）
    handicap:    内部口径让球（负=主队让出，见 parser.extract_asian_handicap）

    假设「让球线 ≈ 期望净胜球」，故 λ_h + λ_a = total、λ_h − λ_a = −handicap。

    ⚠️ 该假设在深盘处偏差很大：盘口深度还受抽水、资金分布、庄家风控影响，
    与期望净胜球并非线性对应。实测一场 λ_total=4.27 / 让 -1.25 的比赛，
    本法算出客胜 19.0%，而市场只给 6.3%（差 18.7 个百分点）。
    **有胜平负赔率时一律改用 `split_lambdas_from_1x2()`**，本函数仅作无欧赔时的回退。
    """
    exp_margin = -handicap                      # 主队期望净胜球
    lam_h = (total_goals + exp_margin) / 2
    lam_a = (total_goals - exp_margin) / 2
    # 期望进球不能为负（极深盘时可能算出负值）
    return max(lam_h, 0.05), max(lam_a, 0.05)


def split_lambdas_from_1x2(total_goals: float, p_home: float, p_draw: float,
                           p_away: float, rho: float = DC_RHO, *, tail: float | None = None,
                           ) -> tuple[float, float, float]:
    """按**去抽水胜平负**反标定 λ 拆分（首选方法）。

    固定 λ_total 不变（大小球盘口决定进球总量，较可靠），在所有满足
    λ_h + λ_a = total 的拆分中，搜索使模型胜平负最贴近市场的那一个。

    这样模型与市场在胜平负维度天然对齐，只用它补市场给不出的东西
    （走盘/半赢概率、净胜球分布），避免「让球线≈期望净胜」的线性假设带来的偏差。

    返回 (λ_home, λ_away, 残差)；残差 = 三项概率的绝对偏差之和，越小越贴合。
    """
    s = p_home + p_draw + p_away
    if s <= 0:
        return split_lambdas(total_goals, 0.0) + (1.0,)
    ph, pd, pa = p_home / s, p_draw / s, p_away / s   # 归一，防传入未归一的值

    def residual(lam_h: float) -> float:
        lam_a = total_goals - lam_h
        if lam_a <= 0.01:
            return 9.9
        o = outcome_probs(score_matrix(lam_h, lam_a, rho, tail=tail))
        return (abs(o["home"] - ph) + abs(o["draw"] - pd)
                + abs(o["away"] - pa))

    # λ_h 的可行区间：(0, total)。残差关于 λ_h 单峰（主队越强→主胜越高），
    # 用三分搜索找最小残差点，60 轮足以收敛到 1e-6 量级。
    lo, hi = 0.02, max(total_goals - 0.02, 0.03)
    for _ in range(60):
        m1 = lo + (hi - lo) / 3
        m2 = hi - (hi - lo) / 3
        if residual(m1) <= residual(m2):
            hi = m2
        else:
            lo = m1
    lam_h = (lo + hi) / 2
    return lam_h, max(total_goals - lam_h, 0.05), residual(lam_h)


def ah_states(matrix: dict, line: float) -> dict[str, float]:
    """亚盘某条线的结算状态概率（**上盘视角**，line 为内部口径让球）。

    返回 {"win","half_win","push","half_lose","lose"}，和为 1。
    四分之一盘拆成相邻两条线各半本金，两半结果组合成半赢/半输。
    """
    out = {k: 0.0 for k in
           ("win", "half_win", "push", "half_lose", "lose")}
    quarter = abs(line * 4) % 2 == 1             # .25 / .75 结尾
    lo, hi = line - 0.25, line + 0.25
    for (i, j), p in matrix.items():
        if not quarter:
            adj = (i - j) + line                 # line 负=主队让出，故相加
            key = ("win" if adj > 1e-9 else
                   "lose" if adj < -1e-9 else "push")
            out[key] += p
            continue
        # 四分之一盘：本金各半押相邻两线，**同一比分同时判两条线**
        # （两线结果由同一比分决定、完全相关，不可当独立事件做笛卡尔积）
        margin = i - j
        r_lo = margin + lo
        r_hi = margin + hi
        w = sum(1 for r in (r_lo, r_hi) if r > 1e-9)
        l = sum(1 for r in (r_lo, r_hi) if r < -1e-9)
        if w == 2:
            out["win"] += p
        elif l == 2:
            out["lose"] += p
        elif w == 1 and l == 0:
            out["half_win"] += p                 # 一半赢、一半走
        elif l == 1 and w == 0:
            out["half_lose"] += p                # 一半输、一半走
        else:
            out["push"] += p                     # 两线皆走（相邻线不会一赢一输）
    return out


def ou_states_from_market(ou_rows: list[tuple[float, float, float]],
                          line: float) -> dict[str, float] | None:
    """**优先用市场报价**直接算某条大小球线的状态，不依赖模型。

    原理：整数线的走盘概率可由相邻半线的市场价直接相减得到，无需泊松假设。
      P(总进球 = 3)  = P(>2.5) − P(>3.5)
      整数线 3.0：全赢 = P(>3.5)、走盘 = P(=3)、全输 = 1 − P(>2.5)
      四分之一线 2.75：拆 2.5 与 3.0 各半 → 由这两条线的状态组合
      半线 2.5：全赢 = P(>2.5)、全输 = 1 − P(>2.5)（无走盘）

    所需的相邻线若市场未挂出，返回 None（交由模型插值）。
    """
    mkt = {}
    for ln, over, under in ou_rows:
        p_over, _ = _devig_two(over, under)
        if 0.0 < p_over < 1.0:
            mkt[round(ln, 2)] = p_over           # P(总进球 > ln)

    def P(x):                                    # P(总进球 > x)
        return mkt.get(round(x, 2))

    q = abs(line * 4) % 2 == 1                   # .25 / .75 结尾
    if q:
        lo, hi = line - 0.25, line + 0.25
        a = ou_states_from_market(ou_rows, lo)
        b = ou_states_from_market(ou_rows, hi)
        if a is None or b is None:
            return None
        # 两条半本金各自结算；相邻线不会一赢一输，故只有 全赢/半赢/半输/全输
        out = {k: 0.0 for k in
               ("win", "half_win", "push", "half_lose", "lose")}
        out["win"] = min(a["win"], b["win"])
        out["lose"] = min(a["lose"], b["lose"])
        rest = 1.0 - out["win"] - out["lose"]
        # 剩余部分：一条赢一条走 → 半赢；一条输一条走 → 半输
        if a["win"] > b["win"]:
            out["half_win"] = rest
        else:
            out["half_lose"] = rest
        return out

    is_int = abs(line - round(line)) < 1e-9
    if is_int:
        p_hi, p_lo = P(line + 0.5), P(line - 0.5)
        if p_hi is None or p_lo is None:
            return None
        push = max(p_lo - p_hi, 0.0)             # P(总进球 == line)
        return {"win": p_hi, "half_win": 0.0, "push": push,
                "half_lose": 0.0, "lose": max(1.0 - p_lo, 0.0)}

    p = P(line)                                  # .5 结尾，无走盘
    if p is None:
        return None
    return {"win": p, "half_win": 0.0, "push": 0.0,
            "half_lose": 0.0, "lose": 1.0 - p}


def ou_market_states(ou_rows: list[tuple[float, float, float]],
                     line: float) -> tuple[dict[str, float] | None, str]:
    """新口径的市场大小球状态：半球线直接用同线价；整数线由相邻半线还原；四分之一线由两条
    相邻线组合。所需相邻半线 P(>低线) < P(>高线) 时返回 (None, "non_monotone")，不把负走盘
    裁成 0 后继续用；缺相邻线返回 (None, "missing_line")，由调用方改用矩阵并注明原因。"""
    mkt = {}
    for ln, over, under in ou_rows:
        p_over, _ = _devig_two(over, under)
        if 0.0 < p_over < 1.0:
            mkt[round(ln, 2)] = p_over

    def need(points: list[float]) -> str:
        values = [mkt.get(round(x, 2)) for x in points]
        if any(v is None for v in values):
            return "missing_line"
        return "ok" if all(a >= b - 1e-12 for a, b in zip(values, values[1:])) else "non_monotone"

    quarter = abs(line * 4) % 2 == 1
    if quarter:
        lo, hi = line - 0.25, line + 0.25
        halves = sorted({x for x in (lo, hi) if abs(x * 2) % 2 == 1}
                        | {x + d for x in (lo, hi) if abs(x - round(x)) < 1e-9 for d in (-0.5, 0.5)})
    elif abs(line - round(line)) < 1e-9:
        halves = [line - 0.5, line + 0.5]
    else:
        halves = [line]
    status = need(halves)
    if status != "ok":
        return None, status
    return ou_states_from_market(ou_rows, line), "ok"


def ou_gaps(matrix: dict, ou_rows: list[tuple[float, float, float]]) -> dict | None:
    """模型与市场的大小球偏差：每条线用矩阵状态的 W/D 对照该线去抽水大球价（不再拿市场状态
    与市场自身比较）。返回最大偏差及其线、模型值与市场值。"""
    best = None
    for line, over, under in ou_rows:
        p_mkt, _ = _devig_two(over, under)
        if p_mkt <= 0:
            continue
        p_mod = pricing_terms(ou_states(matrix, line)).p_eff
        if p_mod is None:
            continue
        gap = abs(p_mod - p_mkt)
        if best is None or gap > best["gap"]:
            best = {"gap": gap, "line": line, "model": p_mod, "market": p_mkt}
    return best


def ou_states(matrix: dict, line: float) -> dict[str, float]:
    """大小球某条线的状态概率（**大球视角**）。整数线（2.0/3.0）有走盘。"""
    out = {k: 0.0 for k in
           ("win", "half_win", "push", "half_lose", "lose")}
    quarter = abs(line * 4) % 2 == 1             # 2.25 / 2.75 等
    lo, hi = line - 0.25, line + 0.25
    for (i, j), p in matrix.items():
        tot = i + j
        if not quarter:
            key = ("win" if tot > line + 1e-9 else
                   "lose" if tot < line - 1e-9 else "push")
            out[key] += p
            continue
        # 同一比分同时判相邻两线（与亚盘同理，两线完全相关）
        w = sum(1 for ln in (lo, hi) if tot > ln + 1e-9)
        l = sum(1 for ln in (lo, hi) if tot < ln - 1e-9)
        if w == 2:
            out["win"] += p
        elif l == 2:
            out["lose"] += p
        elif w == 1 and l == 0:
            out["half_win"] += p
        elif l == 1 and w == 0:
            out["half_lose"] += p
        else:
            out["push"] += p
    return out


def margin_dist(matrix: dict) -> dict[int, float]:
    """净胜球分布 {净胜球: 概率}（主队视角，负=主队净负）。第 21 项要的就是这个。"""
    out: dict[int, float] = {}
    for (i, j), p in matrix.items():
        out[i - j] = out.get(i - j, 0.0) + p
    return out


def outcome_probs(matrix: dict) -> dict[str, float]:
    """胜平负 + 双进概率，供与 p_市场 交叉校验（模型是否离市场太远）。"""
    home = draw = away = btts = 0.0
    for (i, j), p in matrix.items():
        if i > j:
            home += p
        elif i == j:
            draw += p
        else:
            away += p
        if i > 0 and j > 0:
            btts += p
    return {"home": home, "draw": draw, "away": away,
            "btts_yes": btts, "btts_no": 1.0 - btts}


def edge_from_states(states: dict[str, float], odds: float) -> float:
    """按五态算 edge（审查第 11 项的状态式）。

    单位净收益：全赢 +(O−1)、半赢 +0.5(O−1)、走盘 0、半输 −0.5、全输 −1。
    """
    return (states.get("win", 0.0) * (odds - 1)
            + states.get("half_win", 0.0) * 0.5 * (odds - 1)
            + states.get("push", 0.0) * 0.0
            - states.get("half_lose", 0.0) * 0.5
            - states.get("lose", 0.0) * 1.0)


# ─── 五态定价契约（docs/投注决策分层改造计划.md 3.2）────────────────────────────
STATES = ("win", "half_win", "push", "half_lose", "lose")
MIRROR = {"win": "lose", "half_win": "half_lose", "push": "push",
          "half_lose": "half_win", "lose": "win"}


def complete_states(states: dict[str, float]) -> dict[str, float]:
    """稀疏五态补全为五个键（进入定价对象时补一次）。"""
    return {k: float(states.get(k, 0.0)) for k in STATES}


def binary_states(p: float) -> dict[str, float]:
    """二元玩法：win=p、lose=1−p，其余三态为 0。"""
    return {"win": p, "half_win": 0.0, "push": 0.0, "half_lose": 0.0, "lose": 1.0 - p}


def mirror_states(states: dict[str, float]) -> dict[str, float]:
    """对侧视角（主 −1 ↔ 客 +1、大 ↔ 小）。"""
    return {MIRROR[k]: v for k, v in complete_states(states).items()}


@dataclass(frozen=True, slots=True)
class PricingTerms:
    """W = 全赢 + ½半赢；L = 全输 + ½半输；D = W + L（扣掉走盘的有效本金）；
    p_eff = W/D；fair_odds = D/W；edge(O) = W(O−1) − L = D(p_eff·O − 1)。
    D=0（全走盘）无有效价格；W=0 时没有有限破本价，均为 None。
    D<1 时不能用 p_eff·O − 1 直接当单位收益。"""

    W: float
    L: float
    D: float
    p_eff: float | None
    fair_odds: float | None

    def edge(self, odds: float) -> float:
        return self.W * (odds - 1.0) - self.L

    def price_room(self, odds: float) -> float | None:
        """参考赔率可下调的相对幅度：1 − 破本价 / 参考价。"""
        return None if self.fair_odds is None else 1.0 - self.fair_odds / odds


def pool_distribution(base: dict[str, float], fund: dict[str, float],
                      weight: float) -> dict[str, float] | None:
    """同一组互斥结果的几何加权融合（计划 8.1）：r_i = base_i^(1−w) · fund_i^w，再归一。

    w=0 原样返回 base。两边同为 0 的结构性状态保留 0；一边有概率、另一边为 0 时返回 None
    （support_mismatch：调用方保留基线，不靠加任意小数制造可融合结果）。二元场景等价于加权
    log-odds；三路保持互斥归一。"""
    if weight <= 0:
        return dict(base)
    raw = {}
    for k, b in base.items():
        f = fund.get(k, 0.0)
        if b <= 0 and f <= 0:
            raw[k] = 0.0
        elif b <= 0 or f <= 0:
            return None
        else:
            raw[k] = b ** (1.0 - weight) * f ** weight
    total = sum(raw.values())
    return {k: v / total for k, v in raw.items()} if total > 0 else None


def pricing_terms(states: dict[str, float]) -> PricingTerms:
    s = complete_states(states)
    w, l = s["win"] + 0.5 * s["half_win"], s["lose"] + 0.5 * s["half_lose"]
    d = w + l
    return PricingTerms(w, l, d, w / d if d > 0 else None, d / w if w > 0 else None)


# ─── CSV → 状态分布：供 /analyze 注入 prompt ─────────────────────────────────
def _devig_two(a: float, b: float) -> tuple[float, float]:
    """两出口按隐含概率比例去抽水。"""
    if not a or not b or a <= 1 or b <= 1:
        return 0.0, 0.0
    ia, ib = 1 / a, 1 / b
    s = ia + ib
    return ia / s, ib / s


def implied_total_goals(ou_rows: list[tuple[float, float, float]],
                        rho: float = DC_RHO, *, effective: bool = False,
                        tail: float | None = None) -> float | None:
    """从大小球各线反推期望总进球 λ_total。

    ou_rows: [(盘口线, 大球赔率, 小球赔率), ...]（同一节点、多庄可先取均值）

    做法：**最小化所有线的总偏差**，而不是逐线各拟合一个再取中位——
    不同线要求的 λ 常不一致（实测一场：2.5 线要 3.607、3.0 线要 4.272，差 0.67），
    逐线拟合再挑一个会让其余线全偏。故改为在 λ 上搜索使
    Σ|P_模型(>line) − P_市场(>line)| 最小的那个值。

    另：拟合用的 P(>line) 与最终状态求值**同口径**（都走 DC 修正矩阵），
    避免「拟合用纯泊松、求值用 DC」造成的系统性错位。

    effective=True（新口径）：模型侧取 W/D——四分之一盘半赢/半输各有一半本金走盘，分母
    还要扣掉它们的一半；旧口径分母只扣走盘（例：全赢 .40、半赢 .20、全输 .40 → 旧 .50，新 .5556）。
    """
    obs = []
    for line, over, under in ou_rows:
        p_over, _ = _devig_two(over, under)
        if p_over <= 0.02 or p_over >= 0.98:
            continue                             # 极端值不可靠，跳过
        obs.append((line, p_over))
    if not obs:
        return None

    def total_err(lam: float) -> float:
        # 与求值同口径：用 DC 矩阵。λ 未拆分时按均势对半拆（总进球分布对拆分不敏感）
        m = score_matrix(lam / 2, lam / 2, rho, tail=tail)
        err = 0.0
        for line, p_mkt in obs:
            s = ou_states(m, line)
            if effective:
                p_mod = pricing_terms(s).p_eff
                p_mod = 0.0 if p_mod is None else p_mod
            else:
                p_mod = s["win"] + 0.5 * s.get("half_win", 0.0)
                denom = 1.0 - s.get("push", 0.0)
                if denom > 0.01:
                    p_mod /= denom               # 排除走盘，与市场两出口同口径
            err += abs(p_mod - p_mkt)
        return err

    # 三分搜索（total_err 关于 λ 单峰）
    lo, hi = 0.3, 6.0
    for _ in range(80):
        m1 = lo + (hi - lo) / 3
        m2 = hi - (hi - lo) / 3
        if total_err(m1) <= total_err(m2):
            hi = m2
        else:
            lo = m1
    return (lo + hi) / 2


def states_for_csv(ah_lines: list[float], ou_rows: list[tuple[float, float, float]],
                   main_handicap: float | None,
                   h2h: tuple[float, float, float] | None = None) -> dict | None:
    """给一场比赛算出各盘口的状态分布，供 prompt 注入。

    ah_lines:       要评估的让球线列表（内部口径，负=主队让出）
    ou_rows:        [(总进球线, 大球赔率, 小球赔率), ...]
    main_handicap:  主盘口让球线（仅在无 h2h 时用于粗略拆分 λ）
    h2h:            (主胜赔率, 平局赔率, 客胜赔率)——有则按胜平负反标定 λ 拆分（首选）
    返回 None 表示数据不足（无大小球盘口 → 估不出 λ）。
    """
    lam_total = implied_total_goals(ou_rows)
    if lam_total is None:
        return None

    fit_note, residual = "", None
    if h2h and all(x and x > 1 for x in h2h):
        ih = [1 / x for x in h2h]
        s = sum(ih)
        ph, pd, pa = (v / s for v in ih)         # 去抽水胜平负
        lam_h, lam_a, residual = split_lambdas_from_1x2(
            lam_total, ph, pd, pa)
        fit_note = "按去抽水胜平负反标定"
    elif main_handicap is not None:
        lam_h, lam_a = split_lambdas(lam_total, main_handicap)
        fit_note = "按让球线粗略拆分（无欧赔，偏差可能较大）"
    else:
        return None

    m = score_matrix(lam_h, lam_a)
    out = {
        "lambda_total": round(lam_total, 3),
        "lambda_home": round(lam_h, 3),
        "lambda_away": round(lam_a, 3),
        "fit": fit_note,
        "residual": None if residual is None else round(residual, 4),
        "market_1x2": None,
        "outcome": {k: round(v, 4) for k, v in outcome_probs(m).items()},
        "margin": {k: round(v, 4) for k, v in sorted(margin_dist(m).items())
                   if v >= 0.001},
        "ah": {}, "ou": {},
    }
    if h2h and all(x and x > 1 for x in h2h):
        out["market_1x2"] = {"home": round(ph, 4), "draw": round(pd, 4),
                             "away": round(pa, 4)}
    for ln in ah_lines:
        out["ah"][ln] = {k: round(v, 4)
                         for k, v in ah_states(m, ln).items() if v > 0}
    for line, _o, _u in ou_rows:
        # 大小球优先用市场报价直接算（不依赖泊松假设）；相邻线缺失才退回模型
        s_mkt = ou_states_from_market(ou_rows, line)
        out["ou"][line] = ({k: round(v, 4) for k, v in s_mkt.items() if v > 0}
                           if s_mkt else
                           {k: round(v, 4) for k, v in ou_states(m, line).items()
                            if v > 0})
        out.setdefault("ou_source", {})[line] = "市场" if s_mkt else "模型"
    # 大小球一致性：λ_total 由大小球反推、λ 拆分由胜平负反标定，
    # 两个约束不必然兼容（市场可同时认为「主队大胜」且「总进球不多」）。
    # 记下模型与市场 P(大球) 的最大偏差，供 prompt 显式提示。
    gaps = []
    for line, over, under in ou_rows:
        p_mkt, _ = _devig_two(over, under)
        if p_mkt <= 0:
            continue
        s_mod = out["ou"].get(line, {})
        p_mod = s_mod.get("win", 0.0) + 0.5 * s_mod.get("half_win", 0.0)
        denom = 1.0 - s_mod.get("push", 0.0)
        if denom > 0.01:
            p_mod = p_mod / denom          # 排除走盘后的条件概率，与市场同口径
        gaps.append(abs(p_mod - p_mkt))
    out["ou_gap"] = round(max(gaps), 4) if gaps else None
    return out


def format_states_block(st: dict | None) -> str:
    """把 states_for_csv 的结果渲染成 prompt 里的一段文本。"""
    if not st:
        return ("### 进球分布模型\n"
                "（大小球盘口缺失或不可用，无法估 λ）\n"
                "- **仅 |让球| ≥0.75 的深盘**本场标注「无法估 edge」，"
                "只用 p_市场 参考、不下注。\n"
                "- **|让球| ≤0.5（含平手、±0.25、±0.5）不受影响**：其五态由胜平负概率"
                "完全确定，不需要 λ。必须照常算出数字 edge——\n"
                "  受让 +0.25：`edge = p_胜×(O−1) + p_平×0.5×(O−1) − p_负`；"
                "让 −0.25：`edge = p_胜×(O−1) − p_平×0.5 − p_负`。\n"
                "- edge 列**不得**写「无法确认/需精确核价/数据口径不足」等文字替代数字。\n")
    lines = [
        "### 进球分布模型（Dixon-Coles 修正双泊松，由盘口反推）",
        "",
        f"- 期望总进球 λ = {st['lambda_total']}"
        f"（主 {st['lambda_home']} / 客 {st['lambda_away']}）",
        f"- λ 拆分方式：{st.get('fit') or '未知'}",
    ]
    mk = st.get("market_1x2")
    if mk:
        o = st["outcome"]
        gap = max(abs(o["home"] - mk["home"]), abs(o["draw"] - mk["draw"]),
                  abs(o["away"] - mk["away"])) * 100
        lines += [
            f"- 市场去抽水胜平负：主 {mk['home']:.1%} / 平 {mk['draw']:.1%}"
            f" / 客 {mk['away']:.1%}",
            f"- 模型胜平负：主 {o['home']:.1%} / 平 {o['draw']:.1%}"
            f" / 客 {o['away']:.1%}"
            f"　（最大偏差 {gap:.1f} 个百分点"
            + ("，**已对齐**）" if gap <= 3 else
               ("，尚可）" if gap <= 10 else
                "，⚠️ **偏差过大，λ 估计不可靠，请以 p_市场 为准**）")),
        ]
    else:
        o = st["outcome"]
        lines.append(
            "- 模型胜平负：" + "、".join(
                f"{k} {v:.1%}" for k, v in
                (("主胜", o['home']), ("平", o['draw']), ("客胜", o['away'])))
            + "　（**无欧赔可对齐，仅供参考**）")
    lines += [
        f"- 模型双进 Yes {st['outcome']['btts_yes']:.1%}",
    ]
    ou_gap = st.get("ou_gap")
    detail = st.get("ou_gap_detail")
    if ou_gap is not None:
        where = (f"（{detail['line']:g} 球线：模型大球 {detail['model']:.1%}，市场 {detail['market']:.1%}）"
                 if detail else "")
        lines.append(
            f"- 大小球一致性：模型 vs 市场最大偏差 {ou_gap * 100:.1f} 个百分点{where}"
            + ("（已对齐）" if ou_gap <= 0.03 else
               ("（尚可）" if ou_gap <= 0.10 else
                "，⚠️ **大小球方向请以 p_市场 为准**"
                "（λ_total 由大小球反推、λ 拆分由胜平负反标定，"
                "两约束在本场不完全兼容）")))
    lines += [
        "",
        "**净胜球分布**（主队视角）：",
        "  " + "、".join(f"{k:+d}球 {v:.1%}" for k, v in st['margin'].items()),
        "",
        "**各让球线结算状态**（上盘视角）：",
        "",
        "| 让球线 | 全赢 | 半赢 | 走盘 | 半输 | 全输 |",
        "|--------|------|------|------|------|------|",
    ]
    for ln, s in sorted(st["ah"].items()):
        lines.append(
            f"| {ln:+g} | {s.get('win',0):.1%} | {s.get('half_win',0):.1%} "
            f"| {s.get('push',0):.1%} | {s.get('half_lose',0):.1%} "
            f"| {s.get('lose',0):.1%} |")
    lines += ["", "**各大小球线结算状态**（大球视角）：", "",
              "| 总进球线 | 全赢 | 半赢 | 走盘 | 半输 | 全输 | 来源 |",
              "|----------|------|------|------|------|------|------|"]
    src = st.get("ou_source", {})
    for ln, s in sorted(st["ou"].items()):
        lines.append(
            f"| {ln:g} | {s.get('win',0):.1%} | {s.get('half_win',0):.1%} "
            f"| {s.get('push',0):.1%} | {s.get('half_lose',0):.1%} "
            f"| {s.get('lose',0):.1%} | {src.get(ln, '模型')} |")
    lines.append("")
    lines.append("> 「来源=市场」的行由相邻半线报价直接去抽水相减得到"
                 "（`P(=3) = P(>2.5) − P(>3.5)`），**不依赖泊松假设，可直接采信**；"
                 "「来源=模型」的行是相邻线缺失时的插值，按下方警告审慎使用。")
    lines += [
        "",
        "> ⚠️ 这是**模型估计**，非观测频率：泊松假设进球独立且强度恒定，",
        "> 且结果完全依赖上面 λ 的估计（由大小球盘口去抽水反推）。",
        "> **算 edge 时用本表的状态概率代入五态式**（reference_staking_kelly 1.2b），",
        "> 但 **p 仍以 p_市场 为主锚**——若模型胜平负与 p_市场 差 >10 个百分点，",
        "> 说明 λ 估偏，应以 p_市场 为准并在报告中说明。",
        "",
    ]
    return "\n".join(lines)


def _focus_matrix(st: dict | None) -> dict[tuple[int, int], float] | None:
    """侧重注入段共用：按 states_for_csv 已拆好的 λ 重建比分矩阵。"""
    if not st:
        return None
    try:
        lam_h, lam_a = float(st["lambda_home"]), float(st["lambda_away"])
    except (KeyError, TypeError, ValueError):
        return None
    return score_matrix(lam_h, lam_a)


def format_score_block(st: dict | None, top_n: int, margin: float) -> str:
    """「波胆重点」注入段：概率最高的 top_n 个比分，附公平赔率与有价值的报价下限。

    公平赔率 = 1/概率；下限 = 公平赔率 × (1+margin)。库里没有波胆报价，不算 edge。"""
    title = "### 比分概率表（代码计算）"
    m = _focus_matrix(st)
    if m is None:
        return f"{title}\n（大小球盘口缺失，无法计算）\n"
    top = sorted(m.items(), key=lambda kv: (-kv[1], kv[0]))[:max(int(top_n), 0)]
    lines = [
        title,
        "",
        f"- 依据：λ 主 {st['lambda_home']} / 客 {st['lambda_away']}"
        "（Dixon-Coles 修正双泊松，与「进球分布模型」同一组 λ）",
        "",
        "| 比分 | 概率 | 公平赔率 | 有价值的报价下限 |",
        "|------|------|----------|------------------|",
    ]
    for (i, j), p in top:
        fair = 1.0 / p
        lines.append(f"| {i}:{j} | {p:.1%} | {fair:.2f} | {fair * (1 + margin):.2f} |")
    lines += [
        "",
        f"- 以上 {len(top)} 个比分合计概率 {sum(p for _, p in top):.1%}",
        "> 模型估计，非观测频率；无市场报价，不计 edge。",
        "",
    ]
    return "\n".join(lines)


def format_total_goals_block(st: dict | None) -> str:
    """「大小球重点」注入段：总进球数 0~4 与 5+ 的概率，及 P(≤2)、P(≥3)。"""
    title = "### 总进球分布（代码计算）"
    m = _focus_matrix(st)
    if m is None:
        return f"{title}\n（大小球盘口缺失，无法计算）\n"
    dist = [0.0] * 6                              # 0,1,2,3,4,5+
    for (i, j), p in m.items():
        dist[min(i + j, 5)] += p
    names = ("0球", "1球", "2球", "3球", "4球", "5球+")
    lines = [
        title,
        "",
        f"- 依据：λ_total = {st['lambda_total']}"
        f"（主 {st['lambda_home']} / 客 {st['lambda_away']}）",
        "- " + " / ".join(f"{n} {p:.1%}" for n, p in zip(names, dist)),
        f"- P(≤2) = {sum(dist[:3]):.1%}，P(≥3) = {sum(dist[3:]):.1%}",
        "> 模型估计；大小球方向仍以市场去抽水概率为准。",
        "",
    ]
    return "\n".join(lines)


def parse_csv_lines(csv_text: str) -> tuple[list[float], list[tuple],
                                            float | None,
                                            tuple[float, float, float] | None]:
    """从 /export 的 CSV 文本里取出评估所需的盘口线。

    返回 (让球线列表, [(总进球线, 大球赔率, 小球赔率)...], 主盘口让球线,
          (主胜, 平局, 客胜) 欧赔中位数或 None)。
    取**最新节点**的数据；同一线多庄时取赔率中位数（抗单庄挂错）。
    主盘口 = 挂出庄家数最多的那条让球线（并列时取绝对值最小的）。
    """
    import csv as _csv
    import io as _io
    from statistics import median

    try:
        rows = list(_csv.DictReader(_io.StringIO(csv_text)))
    except Exception:
        return [], [], None, None
    if not rows:
        return [], [], None, None

    def _f(v):
        try:
            return float(str(v).strip())
        except (TypeError, ValueError):
            return None

    # 按「快照时间」取最新一批（该列形如 "2026-09-05 12:00（临场②）"）
    times = sorted({r.get("快照时间(CST)", "") for r in rows
                    if r.get("快照时间(CST)")})
    latest = times[-1] if times else None
    cur = [r for r in rows if r.get("快照时间(CST)") == latest] or rows

    ah: dict[float, list[tuple[float, float]]] = {}
    ou: dict[float, list[tuple[float, float]]] = {}
    h2h_h: list[float] = []
    h2h_d: list[float] = []
    h2h_a: list[float] = []
    for r in cur:
        kind = (r.get("盘口类型") or "").strip()
        if kind == "欧指":
            ho, do, ao = (_f(r.get("主胜赔率")), _f(r.get("平局赔率")),
                          _f(r.get("客胜赔率")))
            if ho and do and ao:
                h2h_h.append(ho)
                h2h_d.append(do)
                h2h_a.append(ao)
            continue
        line = _f(r.get("让球"))
        hw, aw = _f(r.get("主队水位")), _f(r.get("客队水位"))
        if line is None or hw is None or aw is None:
            continue
        if kind == "亚盘":
            ah.setdefault(line, []).append((hw, aw))
        elif kind == "大小球":
            ou.setdefault(line, []).append((hw, aw))

    ah_lines = sorted(ah)
    ou_rows = [(ln, median([o for o, _ in v]), median([u for _, u in v]))
               for ln, v in sorted(ou.items())]
    main_hc = None
    if ah:
        top = max(len(v) for v in ah.values())
        main_hc = min((ln for ln, v in ah.items() if len(v) == top), key=abs)
    h2h = ((median(h2h_h), median(h2h_d), median(h2h_a))
           if h2h_h and h2h_d and h2h_a else None)
    return ah_lines, ou_rows, main_hc, h2h


def states_from_csv(csv_text: str) -> dict | None:
    """一步到位：CSV 文本 → 状态分布（供 /analyze 注入）。数据不足返回 None。"""
    ah_lines, ou_rows, main_hc, h2h = parse_csv_lines(csv_text)
    if not ou_rows:
        return None
    return states_for_csv(ah_lines, ou_rows, main_hc, h2h)
