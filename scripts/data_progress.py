"""
三项数据收集进度汇总：盘路假设、模型置信度（A）、正式选项可靠性（B）。TG 命令 /progress 用它出正文。

  python scripts/data_progress.py --db live_copy.db [--store data/confidence] [--scores 比分缓存目录] [--cache 缓存文件]

· 不写登记表、不建盘点目录、不登记、不揭晓，也不联网（补取比分由 /progress 先做）；
  只有给了 cache 时会更新市场事实缓存。
· A、B 只报收了多少场，不报命中率与盈亏：检验收满之前看结果会影响判断（预登记纪律）。
· 三项各算各的，其中一项读取失败只影响自己那一段。
· 「还差多少」是每条最突出的内容：最上面先汇总三项，再逐条加粗写在第一行并配进度条。
"""

from __future__ import annotations

import argparse
import hashlib
import html
import logging
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import backtest_hypotheses as bt  # noqa: E402
import build_hypothesis_stats as stats  # noqa: E402
from bot import confidence, config, hypotheses  # noqa: E402
from scripts import confidence_audit as audit  # noqa: E402

log = logging.getLogger("odds_bot.data_progress")

CST = timezone(timedelta(hours=8))
STAKING_RULES = "rules/风控验证/reference_staking_kelly.md"
MARKET_ZH = {**audit.bt._MARKET_NAME, "h2h": "胜平负", "ou_home": "主队大小球", "ou_away": "客队大小球"}
REASON_ZH = {
    "kickoff_before_lock": "登记前已开球", "time_late": "开球后才出稿", "time_conflict": "时间对不上",
    "time_legacy_unknown": "没有出稿时间", "no_fixture_id": "缺比赛编号", "later_rerun": "同场重跑",
    "pricing_not_recorded": "缺新版定价", "group_mismatch": "版本或设置不同", "no_a": "没写影子倾向",
    "main_line_unverified": "影子倾向与主线对不上", "a_no_pricing_v2": "缺新版定价",
    "a_unmatched_line": "与新版定价的盘口对不上", "a_ambiguous_key": "与新版定价的盘口对不上",
    "a_table_excluded": "该盘口报价被排除", "a_v2_excluded": "该盘口报价被排除",
    "a_pricing_conflict": "定价互相冲突", "a_eligibility_unknown": "缺资格字段", "no_s_base": "缺市场概率",
    "b_no_final": "没有定稿", "b_pass": "空仓", "b_explore": "探索注", "b_not_rated": "不评级",
    "b_insufficient": "资料不足", "b_not_supported": "新版定价不支持", "b_restricted": "未进观察池",
    "other_market": "其他玩法"}
# 每条走势的白话含义，按 bot/hypotheses.py 的实际判断和 bot/hypothesis_settle.py 的结算写；改了触发条件要同步改这里
MEANING = {
    "H-S2": "初盘让球超过一球，赛前让球变少过，看好让球方赢盘",
    "H-S3": "初盘让球不超过一球，最后 6 小时让球变少，看好让球方赢盘",
    "H-P-A1": "开球 6 小时前让球变多，全程没变少过，欧赔算出的让球方胜率也升了至少 1.5 个百分点，看好让球方赢盘",
    "H-P-C3": "开球 6 小时前让球变少，全程没变多过，让球方胜赔也比初盘高，看好让球方赢盘",
    "H-M06": "初盘让球比欧赔换算的多至少 0.25 球，开球 6 小时前又变多，让球方胜率升了至少 3 个百分点，看好受让方赢盘",
    "H-M10": "初盘让球和欧赔换算的差不多，最后 6 小时让球变少，让球方水位没跟着升，全程没升过盘，看好让球方赢盘",
    "H-M11": "初盘让球和欧赔换算的差不多，之后让球变多，让球方胜率升了至少 1.5 个百分点，看好受让方赢盘",
    "H-R3a": "让球变多时，让球方水位也升，但每次都不到 0.10，看好让球方赢盘",
    "H-R4": "让球变少的同时，让球方水位反而升，看好让球方赢盘",
    "H-D13": "让球方胜赔比初盘高出 0.30 以上，让球也变少、没变多过，看好让球方赢盘",
    "H-K02": "开球前 Bet365 有一项赔率比市场平均高 3% 以上，认为这一项打不出",
    "H-K03": "开球前 Pinnacle 的主胜、平、客胜里，有一项赔率比市场平均低 4% 以上，看好这一项打出",
    "H-K20": "从初盘到开球，庄家的返还率升了至少 1.5 个百分点（抽水变少），看好胜平负里赔率最低的那一项打出",
    "H-K-D2": "开球前最后一段，至少 3 家把让球方胜赔压低 0.05 以上，同时 Pinnacle 给受让方的胜赔比市场平均高 5% 以上，"
              "看好受让方直接赢球",
    "H-N1": "最后 6 小时让球变多过，看好受让方赢盘",
    "H-N3": "开球前的大小球盘口比初盘高，看好大球",
    "H-N4": "让球只变少、没变多过，最后一次变少后让球方水位又升了至少 0.05，看好让球方赢盘",
    "H-OU09": "让球没变过，大小球盘口首尾相同，让球方水位和大球水位都升了至少 0.05，看好小球",
}
GLOSSARY = ["上盘 = 让球方，下盘 = 受让方", "升盘 = 让球变多，降盘 = 让球变少",
            "赢盘 = 算上让球后赢；每注 = 每下 1 元平均赚或亏多少"]
NEAR_LEFT = 25            # 还差不超过这么多场归入「快满了」
_B0, _B1 = "\x02", "\x03"  # 加粗标记：正文带 <、& 等字符，最后统一转义后再换成 <b>


def _bold(text: str) -> str:
    return f"{_B0}{text}{_B1}"


def _render(text: str, as_html: bool) -> str:
    if not as_html:
        return text.replace(_B0, "").replace(_B1, "")
    return html.escape(text, quote=False).replace(_B0, "<b>").replace(_B1, "</b>")


def _size(text: str) -> int:
    """Telegram 按 UTF-16 计长，🟦 这类图标一个算两个；标签也算进来，只会偏保守。"""
    return len(text.encode("utf-16-le")) // 2


def split_messages(text: str, limit: int) -> list[str]:
    """一条发得下就不拆；太长时先把【一】与【二】【三】分成两条，仍太长的再按空行（一条假设一段）拆。"""
    if _size(text) <= limit:
        return [text]
    head, sep, tail = text.partition(f"\n\n{_render(_bold('【二】'), True)[:-len('</b>')]}")
    parts = []
    for section in ([head, sep.lstrip("\n") + tail] if sep else [text]):
        part = ""
        for block in section.split("\n\n"):
            joined = f"{part}\n\n{block}" if part else block
            if part and _size(joined) > limit:
                parts.append(part)
                joined = block
            part = joined
        parts.append(part)
    return parts


def _bar(n: float, need: int) -> str:
    """10 格进度条，向下取整：没收满就不会显示成全满。只表示收了多少，不代表好坏。"""
    full = max(0, min(10, int(n * 10 // need)))
    return f"{'🟦' * full}{'⬜' * (10 - full)} {n:g}/{need}"


# ─── 盘路假设 ────────────────────────────────────────────────────────────────

def _registry_labels(text: str) -> dict[str, str]:
    """编号 → 「触发摘要 → 预测」。合并行按「 / 」分段取自己那一段，段数对不上就用整格。"""
    def piece(cell: str, i: int, n: int) -> str:
        parts = [p.strip() for p in cell.split(" / ")]
        return parts[i] if len(parts) == n else cell

    out: dict[str, str] = {}
    for line in text.splitlines():
        if not line.startswith("| H-"):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) < 8:
            continue
        codes = hypotheses._expand_codes(cells[0])
        trigger = re.sub(r"（\d{4}-\d{2}-\d{2} (?:起计|登记)）", "", cells[1])
        for i, code in enumerate(codes):
            out.setdefault(code, f"{piece(trigger, i, len(codes))} → {piece(cells[2], i, len(codes))}")
    return out


def _explain(code: str, labels: dict[str, str]) -> list[str]:
    out = [labels.get(code, "登记表没有说明")]
    return out + [f"含义：{MEANING[code]}"] if code in MEANING else out


def hypothesis_section(post: "stats.PostStats") -> tuple[str, list[str]]:
    """返回（顶部汇总用的一句话，正文各行）。"""
    need = stats.PRICED_THRESHOLD
    labels = _registry_labels(post.text)
    status = {code: s for code, (s, _prior) in post.registry.items()}
    counted, direction_only = [], []
    for code, t in post.tallies.items():
        if not t.n:
            continue
        (counted if t.stake else direction_only).append((code, t))
    counted.sort(key=lambda x: (-x[1].stake, x[0]))              # 收得多的在前 = 还差得少的在前
    full = sum(t.stake >= need for _c, t in counted)
    groups: dict[str, list[str]] = {k: [] for k in ("🔥 快满了", "🐢 还早", f"🏁 已满 {need} 场", "📌 已定状态")}
    near, early, done, fixed = groups.values()
    nearest, ready = None, 0
    for code, t in counted:
        advice = stats.recommend(t, post.counts[code], status.get(code, "—"))
        left = need - t.stake
        poor = advice.startswith("达到建议门槛（命中率否决提示")
        hit = "—" if t.hit_rate is None else f"{t.hit_rate * 100:.1f}%"
        detail = [*_explain(code, labels), f"命中 {hit}，每注 {t.roi * 100:+.1f}%"]
        if advice == "已人工登记":
            fixed += [f"{_bold(status[code])}　{code}　{t.stake:g} 场", *detail, ""]
        elif left > 0:
            nearest = left if nearest is None else min(nearest, left)
            if poor:
                detail.append("⚠️ 命中率明显偏低，建议考虑否决")
            (near if left <= NEAR_LEFT else early).extend(
                [f"{_bold(f'⏳ 还差 {left:g} 场')}　{code}", _bar(t.stake, need), *detail, ""])
        elif advice == "达到建议门槛（已验证）":
            ready += 1
            done[:0] = [f"{_bold('✅ 等你确认')}　{code}　{t.stake:g} 场，达到门槛", *detail, ""]
        else:
            why = "命中率明显偏低，建议考虑否决" if poor else "盈利不达标"
            done += [f"{_bold('不用再等')}　{code}　{t.stake:g} 场，{why}", *detail, ""]
    head = "没有正在收集的" if nearest is None else f"最近一条 {_bold(f'还差 {nearest:g} 场')}"
    if ready:
        head += f"｜{_bold(f'✅ {ready} 条等你确认')}"
    out = [_bold("【一】盘路假设"),
           f"{post.since} 起已有比分的比赛 {post.n_scored} 场，每条只数触发它的比赛。",
           f"满 {need} 场且盈利稳定，才会建议升为「已验证」。",
           f"已验证 {sum(s.startswith('已验证') for s in status.values())} 条｜满 {need} 场 {full} 条"
           f"｜收集中 {len(counted) - full} 条",
           "蓝条只表示收集了多少，不代表这条好不好。", "", *GLOSSARY, ""]
    for title, lines in groups.items():
        if lines:
            out += [_bold(title), *lines]
    waiting: dict[str, list[str]] = defaultdict(list)
    for code, day in stats.code_start_dates(post.text).items():
        if not status.get(code, "").startswith(hypotheses.RETIRED) and code not in post.tallies:
            waiting[day].append(code)
    for day, codes in sorted(waiting.items()):
        out.append(_bold(f"📅 还没有样本（{day} 起计）"))
        for code in codes:
            out += [_bold(code), *_explain(code, labels), ""]
    if direction_only:
        out.append(_bold("👀 只看方向，没有对应赔率，不能升级"))
        for code, t in sorted(direction_only, key=lambda x: x[0]):
            out += [f"{_bold(code)}　{t.n} 场", *_explain(code, labels), ""]
    while out and not out[-1]:
        out.pop()
    return head, out


# ─── 模型置信度（A）与正式选项可靠性（B）──────────────────────────────────────

def _file_sha(rel: str) -> str | None:
    """与 bot/analyzer.rules_manifest 同一算法。"""
    try:
        return hashlib.sha256((ROOT / rel).read_text(encoding="utf-8").encode("utf-8")).hexdigest()[:8]
    except OSError:
        return None


def current_versions() -> dict:
    """现在出一份报告会带上的版本字段，用来判断存档或已登记的研究是不是当前版本。"""
    return {"rules_sha": _file_sha("CLAUDE.md"), "staking_sha": _file_sha(STAKING_RULES),
            "decision_mode": config.decision_v2_mode(), "input_version": confidence.INPUT_VERSION}


def _switch_warnings() -> list[str]:
    out = []
    if config.CONFIDENCE_MODE == "off":
        out.append("⚠️ 记录开关没开（CONFIDENCE_MODE），新报告不会存档")
    if config.decision_v2_mode() == "off":
        out.append("⚠️ 新版定价没生效（DECISION_V2_MODE），新报告进不了 A 和 B")
    return out


def _reasons(counts) -> str:
    merged: Counter = Counter()
    for key, n in counts.items():
        merged[REASON_ZH.get(key, key)] += n
    return "、".join(f"{k} {n}" for k, n in merged.most_common())


def _current_rows(rows: list[dict], now: dict) -> list[dict]:
    """当前版本下、管理员不加侧重的普通精算（A、B 登记用的就是这一类）。"""
    return [r for r in rows if r["origin"] == "live" and r["kind"] == "analyze" and r["audience"] == "admin"
            and r["is_custom"] is False and all(r.get(k) == v for k, v in now.items())]


def _games(rows: list[dict]) -> int:
    return len({r["fixture_id"] for r in rows if r["fixture_id"] is not None})


def _unmet(prog: dict, track: str) -> list[str]:
    """场数以外还没满足的登记条件（口径同 audit.study_window）。"""
    per, need = prog["per_group"], prog["min_per_group"]
    out = []
    if prog["days"] < prog["min_days"]:
        out.append(f"{prog['min_days'] - prog['days']} 个比赛日")
    if track == "A":
        full = sum(v >= need for v in per.values())
        if full < 2:
            out.append(f"{2 - full} 个分值各满 {need} 场")
    else:
        out += [f"{zh} {need - per.get(k, 0)} 场" for k, zh in (("robust", "稳健"), ("sensitive", "敏感"))
                if per.get(k, 0) < need]
    return out


def _locked_lines(store: Path, rows: list[dict], sources: "audit.Sources", lock: dict, now: dict,
                  at: datetime | None) -> tuple[str, list[str]]:
    study = audit.study_window(audit.recheck_void(rows, sources), lock, at)
    prog, track = study["progress"], lock["track"]
    fields = lock["group"]["fields"]
    left, unmet = prog["target_n"] - prog["entrants"], _unmet(prog, track)
    revealed = (store / "evaluations" / lock["study_id"] / "evaluation.json").is_file()
    if revealed:
        head = "🏁 已揭晓结果"
    elif study["complete"]:
        head = "✅ 已收满，可以找 Claude 揭晓结果"
    elif left > 0:
        head = f"还差 {left} 场"
    elif unmet:
        head = f"场数已满，还差 {'、'.join(unmet)}"
    else:
        head = "场数已满，等当天比赛结束"
    waiting = not revealed and not study["complete"]
    started = audit._utc(lock["created_utc"]).astimezone(CST).strftime("%Y-%m-%d")
    market = f"，玩法 {MARKET_ZH.get(fields.get('market'), fields.get('market'))}" if track == "B" else ""
    out = [_bold(f"⏳ {head}" if waiting else head), _bar(prog["entrants"], prog["target_n"]),
           f"比赛日 {prog['days']}/{prog['min_days']}",
           f"登记：{lock['study_id']}（{started} 起，模型 {fields.get('writer_model')}{market}）"]
    per, need = prog["per_group"], prog["min_per_group"]
    if track == "A":
        spread = "、".join(f"{k} 分 {per[k]} 场" for k in sorted(per)) or "暂无"
        out.append(f"分值分布：{spread}（至少两个分值各满 {need} 场）")
    else:
        out.append(f"稳健 {per.get('robust', 0)}/{need}、敏感 {per.get('sensitive', 0)}/{need}")
    skipped = {k: n for k, n in prog["excluded"].items() if k != "before_lock_or_legacy"}
    if skipped:
        out.append(f"没计入的报告：{_reasons(skipped)}")
    if prog["void"]:
        out.append(f"比赛取消 {prog['void']} 场，不计入")
    if waiting:
        if any(fields.get(k) != v for k, v in now.items()):
            out.append("⚠️ 规则或设置已换版本，新报告不再计入这次登记，需要重新登记")
            head += "（⚠️ 需要重新登记）"
        else:
            out.append("状态：收集中，正常跑普通精算就会自动计入")
    return _bold(head), out


def _open_lines() -> list[str]:
    n = audit.DEFAULTS["target_n"]
    return [_bold(f"⏳ 还差 {n} 场"), _bar(0, n), "还没登记，登记后才开始数。"]


def _open_a(rows: list[dict], current: list[dict]) -> list[str]:
    out = _open_lines()
    reasons = Counter()
    ready = []
    for r in current:
        why = "" if r["time_status"] == "verified_prematch" else f"time_{r['time_status']}"
        why = why or audit._eligible(r, {"track": "A"})
        if why:
            reasons[why] += 1
        else:
            ready.append(r)
    out.append(f"现有存档：{sum(r['origin'] == 'live' for r in rows)} 份，"
               f"其中当前规则版本的普通精算 {_games(current)} 场，合格 {_games(ready)} 场")
    if reasons:
        out.append(f"不合格原因：{_reasons(reasons)}")
    if ready:
        by_model = Counter({m: _games([r for r in ready if r["writer_model"] == m])
                            for m in {r["writer_model"] for r in ready}})
        out.append("合格的出稿模型：" + "、".join(f"{m} {n} 场" for m, n in by_model.most_common()))
        out.append("下一步：可以登记了，找 Claude 出登记草案，由你确认")
    else:
        out.append("下一步：开球前用 /analyze 跑一场不加侧重的普通精算，再登记")
    return out


def _open_b(current: list[dict]) -> list[str]:
    out = _open_lines()
    if not current:
        return out + ["现有存档：当前规则版本的普通精算 0 场", "下一步：同 A，先跑一场普通精算"]
    rated: dict[str, Counter] = defaultdict(Counter)
    others: Counter = Counter()
    for r in current:
        if r["b"]["status"] in ("robust", "sensitive"):
            rated[r["b_market"]][r["b"]["status"]] += 1
        else:
            others[f"b_{r['b']['status']}"] += 1
    if rated:
        out.append("现有存档里能评级的价值注：" + "、".join(
            f"{MARKET_ZH.get(m, m)} {sum(c.values())}（稳健 {c['robust']}、敏感 {c['sensitive']}）"
            for m, c in sorted(rated.items(), key=lambda kv: (-sum(kv[1].values()), str(kv[0])))))
    else:
        out.append("现有存档里能评级的价值注：0 场")
    if others:
        out.append(f"不能评级的：{_reasons(others)}")
    out.append("下一步：找 Claude 选一个玩法登记" if rated else "下一步：等出现能评级的价值注再登记")
    return out


def confidence_sections(store: Path, db: Path | None, scores_dir: Path | None,
                        at: datetime | None = None) -> tuple[dict[str, str], list[str]]:
    """返回（顶部汇总用的一句话，按 A、B），正文各行）。同一项有多次登记时，汇总看最近一次。"""
    scores = scores_dir if scores_dir and scores_dir.is_dir() else None
    sources = audit.Sources(store, db, None, scores)
    rows, _gaps, issues = audit.collect_rows(store, sources, db)
    now = current_versions()
    current = _current_rows(rows, now)
    locks: dict[str, list[dict]] = {"A": [], "B": []}
    broken = []
    for path in sorted((store / "locks").glob("*.json")):
        lock, err = audit.load_lock(store, path.stem)
        if lock is None:
            broken.append(f"⚠️ 登记文件 {path.name} 读不了：{err}")
        else:
            locks[lock["track"]].append(lock)
    intro = {"A": [_bold("【二】模型置信度（A）"), "看报告里「影子倾向」的 50~100 分，分数越高是不是真的越准。"],
             "B": [_bold("【三】正式选项可靠性（B）"),
                   f"看价值注的「稳健 / 敏感」分级有没有用。同一玩法要 {audit.DEFAULTS['target_n']} 场，"
                   f"稳健、敏感各满 {audit.MIN_PER_GROUP['B']} 场。",
                   "只数价值注，空仓和探索注不算，所以会比 A 慢很多。"]}
    out: list[str] = []
    heads = {k: _bold(f"还差 {audit.DEFAULTS['target_n']} 场") + "（还没登记）" for k in locks}
    for track in ("A", "B"):
        out += ([""] if out else []) + intro[track]
        for lock in sorted(locks[track], key=lambda x: audit._utc(x["created_utc"])):
            heads[track], lines = _locked_lines(store, rows, sources, lock, now, at)
            out += lines
        if not locks[track]:
            out += _open_a(rows, current) if track == "A" else _open_b(current)
    notes = broken + _switch_warnings()
    if issues:
        notes.append(f"⚠️ 有 {sum(issues.values())} 份存档校验不通过，没有计入")
    return heads, out + ([""] + notes if notes else [])


# ─── 汇总 ────────────────────────────────────────────────────────────────────

def build_progress(db: Path, store: Path | None = None, scores_dir: Path | None = None,
                   table: str = "odds_history", cache: Path | None = None,
                   at: datetime | None = None, as_html: bool = False) -> str:
    """三项进度说明；as_html=True 时重点加粗（Telegram HTML，其余字符已转义），否则纯文本。
    任何一段出错只在该段写明，不影响其余。"""
    store = store or Path(config.CONFIDENCE_STORE)
    if not store.is_absolute():
        store = ROOT / store
    scores_dir = scores_dir or bt.SCORES
    stamp = (at or datetime.now(timezone.utc)).astimezone(CST).strftime("%Y-%m-%d %H:%M")
    failed = "统计失败"
    heads = {"A": failed, "B": failed}
    hyp_head = failed
    try:
        hyp_head, hyp = hypothesis_section(stats.collect_post(
            [(Path(db), table)], scores_dir, cache, started_only=True))
    except ValueError as exc:
        hyp = [_bold("【一】盘路假设"), f"❌ {exc}"]
    except Exception as exc:  # noqa: BLE001 — 一段失败不影响其余
        log.exception("盘路假设进度统计失败")
        hyp = [_bold("【一】盘路假设"), f"❌ 统计失败：{type(exc).__name__}"]
    try:
        heads, conf = confidence_sections(store, Path(db), scores_dir, at)
    except Exception as exc:  # noqa: BLE001
        log.exception("置信度进度统计失败")
        conf = [_bold("【二】模型置信度（A）、【三】正式选项可靠性（B）"), f"❌ 统计失败：{type(exc).__name__}"]
    out = ["📊 盘路假设 · 模型置信度 · 正式选项可靠性", "收集进度（Beta）", f"统计时间 {stamp}（北京时间）", "",
           _bold("⏳ 还差多少"), f"盘路假设：{hyp_head}", f"模型置信度（A）：{heads['A']}",
           f"正式选项可靠性（B）：{heads['B']}", "", *hyp, "", *conf,
           "", "A、B 收满之前只显示场数，不显示命中率和盈亏，避免提前看结果影响判断。"]
    return _render("\n".join(out), as_html)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.strip().split("\n")[0])
    ap.add_argument("--db", type=Path, required=True, help="只读库路径")
    ap.add_argument("--table", default="odds_history", choices=sorted(stats.SOURCE_TABLES))
    ap.add_argument("--store", type=Path, help=f"研究目录（默认 {config.CONFIDENCE_STORE}）")
    ap.add_argument("--scores", type=Path, help="比分缓存目录（默认 scripts/output/hypotheses/scores_by_date）")
    ap.add_argument("--cache", type=Path, help="市场事实缓存文件（不给则逐场重读盘口，不写文件）")
    args = ap.parse_args()
    print(build_progress(args.db, args.store, args.scores, args.table, args.cache))


if __name__ == "__main__":
    main()
