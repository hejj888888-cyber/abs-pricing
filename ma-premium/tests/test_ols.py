"""OLS 引擎正确性测试：与解析解/手算结果对照。"""

import math
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from abs.ols import ols, cluster_robust, _normal_cdf  # noqa: E402


class TestOLS(unittest.TestCase):

    def test_perfect_linear_fit(self):
        """y = 2 + 3x 精确拟合：系数 2/3，R²=1，残差 0。"""
        xs = list(range(1, 11))
        y = [2 + 3 * x for x in xs]
        m = ols(y, [[x] for x in xs], ["x"])
        self.assertAlmostEqual(m.beta[0], 2.0, places=8)
        self.assertAlmostEqual(m.beta[1], 3.0, places=8)
        self.assertAlmostEqual(m.r2, 1.0, places=10)
        self.assertTrue(all(abs(e) < 1e-8 for e in m.resid))

    def test_orthogonal_design(self):
        """正交设计 x1=[1,-1,...]、x2=[1,1,-1,-1,...]，β 应等于协方差比。"""
        X = [[1, 1], [-1, 1], [1, -1], [-1, -1]]
        y = [5, 3, 2, 0]
        m = ols(y, X, ["x1", "x2"], robust=False)
        # 截距=2.5, x1=(5-3+2-0)/4=1, x2=(5+3-2-0)/4=1.5
        self.assertAlmostEqual(m.beta[0], 2.5, places=8)
        self.assertAlmostEqual(m.beta[1], 1.0, places=8)
        self.assertAlmostEqual(m.beta[2], 1.5, places=8)

    def test_robust_se_positive(self):
        m = ols([3, 1, 4, 1, 5, 9, 2, 6],
                [[i, i % 3] for i in range(8)], ["x1", "x2"])
        self.assertTrue(all(s > 0 for s in m.se))
        self.assertEqual(len(m.beta), 3)
        self.assertIn("稳健SE", m.summary())

    def test_cluster_robust_runs(self):
        m = cluster_robust([3, 1, 4, 1, 5, 9, 2, 6],
                           [[i, i % 3] for i in range(8)],
                           ["x1", "x2"], [2019, 2019, 2020, 2020,
                                          2021, 2021, 2022, 2022])
        self.assertEqual(m.n, 8)
        self.assertTrue(all(s > 0 for s in m.se))

    def test_hc1_se_matches_hand_calculation(self):
        """HC1 SE 必须等于手算三明治 inv·meat·inv·n/(n-k)。

        回归测试：曾因漏乘右侧 inv 使 SE 放大 ~200 倍且全不显著，
        仅断言 SE>0 无法发现。这里用独立的逐元素手算钉死数值。
        """
        y = [3, 1, 4, 1, 5, 9, 2, 6, 7, 2]
        X = [[i, i % 3] for i in range(10)]
        m = ols(y, X, ["x1", "x2"], robust=True)
        n, k = len(y), len(X[0]) + 1
        X1 = [[1.0] + list(r) for r in X]
        # 用引擎自己的求逆求 beta（这里只验证 SE，beta 用返回值的即可）
        b = m.beta
        e = [y[i] - sum(X1[i][j] * b[j] for j in range(k)) for i in range(n)]
        # 组装 meat
        meat = [[0.0] * k for _ in range(k)]
        for i in range(n):
            for a in range(k):
                for c in range(k):
                    meat[a][c] += X1[i][a] * X1[i][c] * e[i] ** 2
        # 手算 inv(X'X)：用高斯-约当（独立于被测函数的 SE 路径）
        Xt = [[X1[r][a] for r in range(n)] for a in range(k)]
        XtX = [[sum(Xt[a][r] * X1[r][c] for r in range(n)) for c in range(k)]
               for a in range(k)]
        aug = [row[:] + [1.0 if i == j else 0.0 for j in range(k)]
               for i, row in enumerate(XtX)]
        for col in range(k):
            p = max(range(col, k), key=lambda r: abs(aug[r][col]))
            aug[col], aug[p] = aug[p], aug[col]
            d = aug[col][col]
            aug[col] = [v / d for v in aug[col]]
            for r in range(k):
                if r != col:
                    fac = aug[r][col]
                    aug[r] = [aug[r][j] - fac * aug[col][j]
                              for j in range(2 * k)]
        inv = [row[k:] for row in aug]
        tmp = [[sum(inv[a][t] * meat[t][c] for t in range(k)) for c in range(k)]
               for a in range(k)]
        cov = [[sum(tmp[a][t] * inv[t][c] for t in range(k)) * n / (n - k)
                for c in range(k)] for a in range(k)]
        for j in range(k):
            self.assertAlmostEqual(m.se[j], math.sqrt(max(cov[j][j], 0.0)),
                                   places=8, msg="HC1 SE 第{}项不符手算".format(j))

    def test_collinear_raises(self):
        """完全共线应抛错，而不是悄悄给出电梯度。"""
        with self.assertRaises(ValueError):
            ols([1, 2, 3, 4], [[i, 2 * i] for i in range(4)], ["x", "2x"])

    def test_normal_cdf(self):
        self.assertAlmostEqual(_normal_cdf(0), 0.5, places=6)
        self.assertAlmostEqual(_normal_cdf(1.96), 0.975, places=3)
        self.assertAlmostEqual(_normal_cdf(-1.96), 0.025, places=3)


if __name__ == "__main__":
    unittest.main()
