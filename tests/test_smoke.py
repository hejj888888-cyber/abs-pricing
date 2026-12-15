"""冒烟测试：模型里最容易错的四件事——换算口径、现金流守恒、反解收敛、结构单调性。

运行：
    python -m unittest discover -s tests -v
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from abs import Pool, Tranche, build_schedule, run_waterfall, solve_coupons, tranche_metrics
from abs.structure import min_subordination


def sample_pool(**kw):
    base = dict(balance=1.5e9, annual_yield=0.2115, monthly_repayment_rate=0.1987,
                charge_off_rate=0.0314, recovery_rate=0.10, recovery_lag_months=6,
                servicing_fee_rate=0.005, revolving_months=6, amort_months=12)
    base.update(kw)
    return Pool(**base)


def sample_tranches():
    return [
        Tranche("优先A", 0.7444, "AAA", "solve", 0.0205, reference_yield=0.015),
        Tranche("优先B", 0.0579, "AA+", "solve", 0.0230, reference_yield=0.015),
        Tranche("优先C", 0.1031, "A+", "solve", 0.0450, reference_yield=0.015),
        Tranche("次级", 0.0925, "未评级", "residual", reference_yield=0.015, income_rate=0.03),
    ]


class TestPool(unittest.TestCase):
    def test_charge_off_is_lifetime_cumulative(self):
        """核销率是**累计终身**口径，不是年化率。

        联合资信评级方法 p.5：核销率 = 正常还款周期 90 天后仍逾期的未偿本金余额 /
        静态资产池初始放款金额。分子是最终核销掉的本金，故累计核销量应等于
        「核销率 × 初始放款金额」。第一版按年化率拆月，累计损失只有这个数的一半。
        """
        p = sample_pool(charge_off_rate=0.1727, monthly_repayment_rate=0.0994,
                        revolving_months=0, recovery_rate=0.0)
        rows = build_schedule(p)
        total_co = sum(r["charge_off"] for r in rows)
        self.assertAlmostEqual(total_co, 0.1727 * p.balance,
                               delta=0.01 * 0.1727 * p.balance)

    def test_zero_charge_off(self):
        p = sample_pool(charge_off_rate=0.0)
        rows = build_schedule(p)
        self.assertAlmostEqual(sum(r["charge_off"] for r in rows), 0.0, delta=1e-6)


class TestCashflow(unittest.TestCase):
    def test_full_reinvest_keeps_balance_when_no_loss(self):
        """购买率 100% 且无损失时，循环期内资产池余额保持不变、不向证券端过手本金。"""
        p = sample_pool(revolving_months=6, charge_off_rate=0.0, recovery_rate=0.0)
        rows = build_schedule(p)
        rev = [r for r in rows if r["phase"] == "revolving"]
        self.assertEqual(len(rev), 6)
        for r in rev:
            self.assertAlmostEqual(r["bal_end"], p.balance, delta=1.0)
            self.assertAlmostEqual(r["principal"], 0.0, delta=1.0)

    def test_reinvest_replaces_repaid_principal_only(self):
        """持续购买只替换已偿还本金，不补足核销掉的本金——余额按累计核销递减。"""
        p = sample_pool(revolving_months=6, charge_off_rate=0.10, recovery_rate=0.0)
        rows = build_schedule(p)
        rev = [r for r in rows if r["phase"] == "revolving"]
        last = rev[-1]
        cum_co = sum(r["charge_off"] for r in rev)
        self.assertAlmostEqual(last["bal_end"], p.balance - cum_co, delta=1.0)

    def test_amortization_drains_balance(self):
        p = sample_pool()
        rows = build_schedule(p)
        self.assertLess(rows[-1]["bal_end"], 1.0)

    def test_no_revolving_flag(self):
        p = sample_pool(revolving_months=0)
        rows = build_schedule(p)
        self.assertTrue(all(r["phase"] != "revolving" for r in rows))

    def test_balance_monotonic_after_revolving(self):
        rows = build_schedule(sample_pool())
        amort = [r for r in rows if r["phase"] == "amortizing"]
        for prev, cur in zip(amort, amort[1:]):
            self.assertLessEqual(cur["bal_begin"], prev["bal_begin"] + 1e-6)

    def test_repayment_rate_is_on_initial_not_current_balance(self):
        """月还款率的分母是静态池初始放款金额，不是当期余额。

        联合资信评级方法 p.5：月还款率 = 静态池当月收到的本金 / 静态池初始放款金额。
        所以每月本金回款额近似常数（水平偿还），不是几何衰减。这个区别决定了
        优先档清偿月对不对得上披露的预期到期日。
        """
        p = sample_pool(revolving_months=0, charge_off_rate=0.0, recovery_rate=0.0)
        rows = build_schedule(p)
        amort = [r["principal"] for r in rows if r["phase"] == "amortizing"]
        self.assertAlmostEqual(amort[0] / p.balance, p.monthly_repayment_rate, places=9)
        # 水平偿还：只要余额还够，后续月份回款额与首月相同（几何衰减会逐月变小）
        for v in amort[:-1]:
            self.assertAlmostEqual(v, amort[0], delta=1.0)
        # 池子应在约 1/月还款率 个月内摊完，而不是永远摊不完
        self.assertLessEqual(len(amort), int(1.0 / p.monthly_repayment_rate) + 2)

    def test_cum_default_rate_denominator_includes_purchases(self):
        """合同口径的累计违约率分母 = 初始余额 + 累计持续购买本金（累加不扣减）。"""
        p = sample_pool(revolving_months=6)
        rows = build_schedule(p)
        rev = [r for r in rows if r["phase"] == "revolving"]
        last = rev[-1]
        self.assertGreater(last["cum_purchased"], p.balance * 0.5)
        # 分母膨胀 → 合同口径显著低于"占初始余额"口径
        self.assertLess(last["cum_default_rate"], last["cum_charge_off_rate"] * 0.7)


class TestWaterfall(unittest.TestCase):
    def test_conservation(self):
        pool = sample_pool()
        rows = build_schedule(pool)
        res = run_waterfall(rows, pool.balance, sample_tranches())
        inflow = sum(r["total_collection"] for r in rows)
        fee = sum(r["servicing_fee"] for r in rows)
        paid = sum(sum(v) for v in res.cashflow.values())
        self.assertAlmostEqual(inflow - fee, paid, delta=max(1.0, inflow * 1e-8))

    def test_senior_gets_principal_first(self):
        pool = sample_pool()
        rows = build_schedule(pool)
        res = run_waterfall(rows, pool.balance, sample_tranches(), pay_mode="sequential")
        self.assertAlmostEqual(res.unpaid_principal["优先A"], 0.0, delta=1.0)

    def test_notional_sums_to_pool(self):
        pool = sample_pool()
        trs = sample_tranches()
        res = run_waterfall(build_schedule(pool), pool.balance, trs)
        self.assertAlmostEqual(sum(res.notional.values()), pool.balance * sum(t.share for t in trs), delta=1.0)

    def test_residual_income_capped(self):
        """次级期间收益封顶：income_rate>0 时存续期内有利息性现金流；=0 时利息性现金流全部留到最后释放。"""
        pool = sample_pool()
        rows = build_schedule(pool)

        trs_cap = sample_tranches()
        res_cap = run_waterfall(rows, pool.balance, trs_cap)
        interim_cap = sum(res_cap.cashflow["次级"][:-1]) - sum(res_cap.principal["次级"][:-1])

        trs_no = sample_tranches()
        trs_no[-1].income_rate = 0.0
        res_no = run_waterfall(rows, pool.balance, trs_no)
        interim_no = sum(res_no.cashflow["次级"][:-1]) - sum(res_no.principal["次级"][:-1])

        self.assertGreater(interim_cap, 0)
        self.assertAlmostEqual(interim_no, 0.0, delta=1.0)


class TestPricing(unittest.TestCase):
    def test_coupon_solve_hits_target(self):
        pool = sample_pool()
        trs = sample_tranches()
        rows = build_schedule(pool)
        solve_coupons(rows, pool.balance, trs)
        res = run_waterfall(rows, pool.balance, trs)
        for t in trs:
            if t.mode != "solve":
                continue
            m = tranche_metrics(res, t)
            self.assertAlmostEqual(m["实现收益率"], t.target_yield, places=3,
                                   msg=f"{t.name} 反解未命中目标收益率")

    def test_principal_is_fully_distributed_when_no_loss(self):
        """无核销、无回收时，各档本金合计应等于资产池本金。"""
        pool = sample_pool(charge_off_rate=0.0, recovery_rate=0.0)
        trs = sample_tranches()
        rows = build_schedule(pool)
        res = run_waterfall(rows, pool.balance, trs)
        total_principal = sum(sum(v) for v in res.principal.values())
        expected = pool.balance * sum(t.share for t in trs)
        self.assertAlmostEqual(total_principal, expected, delta=1.0)


class TestStructure(unittest.TestCase):
    def test_min_subordination_feasible(self):
        pool = sample_pool(charge_off_rate=0.10, recovery_rate=0.05)
        rows = build_schedule(pool)
        trs = sample_tranches()
        s, _ = min_subordination(rows, pool.balance, trs)
        self.assertIsNotNone(s)
        self.assertGreater(s, 0.0)
        self.assertLess(s, 0.45)

        # 报告结论文案必须随「实际厚度 − 反解下限」的正负自动切换。
        # 反超后若仍写"市场更保守、多出的部分"，就是事实错误。
        from scripts.run_case import thickness_gap_sentence
        below = thickness_gap_sentence(0.158, 0.093)
        self.assertIn("低于不违约下限", below)
        self.assertIn("超额利差是第二道防线", below)
        self.assertNotIn("说明市场厚度比", below)
        above = thickness_gap_sentence(0.050, 0.093)
        self.assertIn("说明市场厚度比", above)
        self.assertNotIn("低于不违约下限", above)

        # 反向验证：反解值代回**完整压力情景**后，所有优先档本金必须足额偿付。
        # 早期版本在固定现金流上反解，代回后出现优先C/优先B本金损失，
        # 属于自证失败。这里用真实案例 + evaluator 路径把该性质钉死。
        import json
        from abs.structure import _build as rebuild
        from abs.trigger import TriggerTerms
        from abs.vintage import from_dict as vintage_from_dict
        from scripts.run_case import run_scenario

        cases_dir = os.path.join(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__))), "cases")
        for fname in ("dingyou_2025_3.json", "gouhua_2025_2.json"):
            with open(os.path.join(cases_dir, fname), encoding="utf-8") as f:
                c = json.load(f)
            p = Pool.from_dict(c["pool"])
            tr = [Tranche.from_dict(t) for t in c["tranches"]]
            st = c.get("structure", {})
            v = vintage_from_dict(c.get("vintage"))
            tm = TriggerTerms.from_dict(c.get("triggers"))
            sc = c["scenarios"][-1]
            total = sum(t.share for t in tr)
            rows, _, _ = run_scenario(p, tr, st, sc, v, tm)

            def ev(sh):
                return run_scenario(p, rebuild(tr, sh, total), st, sc, v, tm)[1]

            ms, _ = min_subordination(rows, p.balance, tr,
                                      st.get("pay_mode", "sequential"),
                                      st.get("trigger_cdr", 0.06),
                                      terms=tm, evaluator=ev)
            self.assertIsNotNone(ms, fname + " 反解不应无解")
            w = ev(ms)
            for t in tr[:-1]:
                self.assertLessEqual(w.unpaid_principal[t.name], 1.0,
                                     "{} 代回后 {} 仍受损".format(fname, t.name))
            # 低 0.1pp 必须重新出现优先档损失，确认下限不是保守过头
            w_low = ev(ms - 0.001)
            self.assertTrue(any(w_low.unpaid_principal[t.name] > 1.0
                                for t in tr[:-1]), fname + " 下限应具临界性")

    def test_accel_stops_sub_income_in_real_cases(self):
        """加速清偿后不得再向次级支付期间收益（发行说明书条款）。

        第二遍重跑截断循环期时用 pre_fired 抑制事件重复记录，但早期版本没有
        把第一遍确认的触发时点传给瀑布执行状态，导致 accel_month 全程为 0、
        次级期间收益一直付到期末。这里用真实案例的两遍完整流程钉死该性质。
        """
        import json
        from abs.trigger import TriggerTerms
        from abs.vintage import from_dict as vintage_from_dict
        from scripts.run_case import run_scenario

        cases_dir = os.path.join(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__))), "cases")
        for fname in ("dingyou_2025_3.json", "gouhua_2025_2.json"):
            with open(os.path.join(cases_dir, fname), encoding="utf-8") as f:
                c = json.load(f)
            p = Pool.from_dict(c["pool"])
            tr = [Tranche.from_dict(t) for t in c["tranches"]]
            st = c.get("structure", {})
            v = vintage_from_dict(c.get("vintage"))
            tm = TriggerTerms.from_dict(c.get("triggers"))
            triggered = 0
            for sc in c["scenarios"]:
                rows, res, _ = run_scenario(p, tr, st, sc, v, tm)
                m = res.accel_month
                if not m:
                    continue   # 基准情景未触发，次级期间收益正常支付
                triggered += 1
                after = [x for i, x in enumerate(res.sub_income)
                         if rows[i]["month"] > m and x > 1e-9]
                self.assertEqual(after, [],
                                 "{} {} 第{}月加速后仍支付次级期间收益".format(
                                     fname, sc["id"], m))
            # 防「全部情景都没触发 → 循环体空转 → 测试假通过」
            self.assertGreater(triggered, 0, fname + " 压力情景应至少触发一次加速清偿")

    def test_second_pass_records_overdue_after_trigger(self):
        """第二遍重跑不得屏蔽触发月之后才出现的加速清偿事件（2026-12-13 终检 P0）。

        第一遍是未截断循环期的反事实轨迹：优先A 在第 12 月出现本金逾期；
        第二遍截断后才是优先C 在第 14 月出现本金逾期。两个事件共用
        SENIOR_PRINCIPAL_OVERDUE 代号，早期版本把第一遍全部 accel 代号塞进
        pre_fired，而第一遍较早的事件又因 `e.month <= m` 不被 first_keep
        保留：两遍都不记录最终轨迹真正成立的那一条。
        """
        import json
        from abs.trigger import TriggerTerms
        from abs.vintage import from_dict as vintage_from_dict
        from scripts.run_case import run_scenario

        cases_dir = os.path.join(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__))), "cases")
        expect = {"dingyou_2025_3.json": 2, "gouhua_2025_2.json": 0}
        for fname, n_expected in expect.items():
            with open(os.path.join(cases_dir, fname), encoding="utf-8") as f:
                c = json.load(f)
            p = Pool.from_dict(c["pool"])
            tr = [Tranche.from_dict(t) for t in c["tranches"]]
            st = c.get("structure", {})
            v = vintage_from_dict(c.get("vintage"))
            tm = TriggerTerms.from_dict(c.get("triggers"))
            found = 0
            for sc in c["scenarios"]:
                rows, res, _ = run_scenario(p, tr, st, sc, v, tm)
                final_month = max(r["month"] for r in rows)
                for e in res.trigger_events:
                    self.assertLessEqual(e.month, final_month,
                                         "{} 事件月超出最终存续期".format(fname))
                found += sum(1 for e in res.trigger_events
                             if e.code == "SENIOR_PRINCIPAL_OVERDUE")
            self.assertEqual(found, n_expected,
                             "{} 触发后本金逾期事件记录数不符（应为 {}）".format(
                                 fname, n_expected))

    def test_more_subordination_never_hurts(self):
        pool = sample_pool(charge_off_rate=0.12, recovery_rate=0.05)
        rows = build_schedule(pool)
        losses = []
        for sub_share in (0.04, 0.10, 0.20):
            trs = sample_tranches()
            mid = sum(t.share for t in trs[1:-1])
            trs[0].share = 1 - sub_share - mid
            trs[-1].share = sub_share
            solve_coupons(rows, pool.balance, trs)
            res = run_waterfall(rows, pool.balance, trs)
            losses.append(res.unpaid_principal["优先A"] / res.notional["优先A"])
        self.assertGreaterEqual(losses[0] + 1e-9, losses[1])
        self.assertGreaterEqual(losses[1] + 1e-9, losses[2])


if __name__ == "__main__":
    unittest.main()
