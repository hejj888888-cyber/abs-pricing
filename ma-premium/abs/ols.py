"""最小二乘回归：纯 Python 标准库实现，零依赖。

实现范围
--------
1. 多元 OLS：β = (X'X)^-1 X'y，用带主元选取的高斯-约当消元求逆，
   比直接正规方程更稳（对共线性做主元交换，避免除以接近零的主元）。
2. 异方差稳健标准误（White/HC1）：Var(β) = (X'X)^-1 [Σ x_i x_i' e_i^2] (X'X)^-1。
3. 虚拟变量由调用方构造（本模块不碰字符串），支持任意 0/1 哑变量。
4. R² / 调整 R² / F 统计量 / t 值 / p 值（用正态近似，样本大时够用）。

为什么不引 numpy/statsmodels
----------------------------
第一题 abs-pricing 承诺零依赖纯标准库；第二题保持一致，
老师在任何机器上一键运行都能复现，不需要 pip install。

用法
----
    model = ols(y, X, names)
    print(model.summary())
"""

import math


def _mat_mul(A, B):
    n, k, m = len(A), len(B), len(B[0])
    return [[sum(A[i][t] * B[t][j] for t in range(k)) for j in range(m)]
            for i in range(n)]


def _transpose(A):
    return [list(col) for col in zip(*A)]


def _inverse(A, tol=1e-12):
    """带部分主元选取的高斯-约当求逆。奇异时抛 ValueError。"""
    n = len(A)
    M = [list(row) + [1.0 if i == j else 0.0 for j in range(n)]
         for i, row in enumerate(A)]
    for col in range(n):
        piv = max(range(col, n), key=lambda r: abs(M[r][col]))
        if abs(M[piv][col]) < tol:
            raise ValueError("设计矩阵接近奇异（完全共线性？）at column {}".format(col))
        M[col], M[piv] = M[piv], M[col]
        d = M[col][col]
        M[col] = [v / d for v in M[col]]
        for r in range(n):
            if r == col:
                continue
            f = M[r][col]
            if f:
                M[r] = [M[r][j] - f * M[col][j] for j in range(2 * n)]
    return [row[n:] for row in M]


def _normal_cdf(x):
    """标准正态 CDF，用 Abramowitz-Stegun 近似（|误差| < 7.5e-8）。"""
    sign = 1.0 if x >= 0 else -1.0
    x = abs(x) / math.sqrt(2.0)
    t = 1.0 / (1.0 + 0.3275911 * x)
    y = (0.254829592 * t - 0.284496736 * t ** 2 + 1.421413741 * t ** 3
         - 1.453152027 * t ** 4 + 1.061405429 * t ** 5)
    return 0.5 * (1.0 + sign * (1.0 - y * math.exp(-x * x)))


class OLSResult:
    def __init__(self, names, beta, se, tvals, pvals, n, k, r2, adj_r2,
                 fstat, resid, label="异方差稳健 HC1"):
        self.names, self.beta, self.se = names, beta, se
        self.tvals, self.pvals = tvals, pvals
        self.n, self.k = n, k
        self.r2, self.adj_r2, self.fstat = r2, adj_r2, fstat
        self.resid = resid
        self.label = label

    def summary(self, digits=4):
        f = "{{:{}.{}f}}".format(8, digits)
        # 集群稳健没有实现联合 F 检验，显示 N/A 而不是 0.00——后者会被误读成真实统计量。
        # R^2 用 ASCII，避免中文 Windows 控制台 GBK 编码下打印 ² 抛 UnicodeEncodeError。
        f_txt = "N/A" if self.fstat is None else "{:.2f}".format(self.fstat)
        lines = [
            "OLS 回归结果（{} 标准误）".format(self.label),
            "=" * 72,
            "N = {}    k = {}    R^2 = {:.4f}    adj R^2 = {:.4f}    F = {}".format(
                self.n, self.k, self.r2, self.adj_r2, f_txt),
            "-" * 72,
            "{:<24s} {:>12s} {:>12s} {:>10s} {:>10s}".format(
                "变量", "系数", "稳健SE", "t", "p"),
            "-" * 72,
        ]
        for nm, b, s, t, p in zip(self.names, self.beta, self.se,
                                  self.tvals, self.pvals):
            star = "***" if p < 0.01 else ("**" if p < 0.05 else
                                          ("*" if p < 0.1 else ""))
            lines.append("{:<24s} {:>12s} {:>12s} {:>10s} {:>10s} {}".format(
                nm[:24], f.format(b), f.format(s), f.format(t),
                f.format(p), star))
        lines.append("-" * 72)
        lines.append("*** p<0.01, ** p<0.05, * p<0.10（正态近似）")
        return "\n".join(lines)

    def as_rows(self):
        return [[nm, b, s, t, p] for nm, b, s, t, p in
                zip(self.names, self.beta, self.se, self.tvals, self.pvals)]


def ols(y, X, names, robust=True):
    """跑一个 OLS。X 不含常数项，本函数自动加截距。"""
    n = len(y)
    if len(X) != n:
        raise ValueError("X/y 长度不一致")
    k = len(X[0]) + 1
    X1 = [[1.0] + list(row) for row in X]
    y = [float(v) for v in y]

    Xt = _transpose(X1)
    XtX = _mat_mul(Xt, X1)
    inv = _inverse(XtX)
    Xty = [sum(Xt[i][t] * y[t] for t in range(n)) for i in range(k)]
    beta = [sum(inv[i][j] * Xty[j] for j in range(k)) for i in range(k)]

    fitted = [sum(X1[i][j] * beta[j] for j in range(k)) for i in range(n)]
    resid = [y[i] - fitted[i] for i in range(n)]
    ybar = sum(y) / n
    sst = sum((v - ybar) ** 2 for v in y)
    sse = sum(e * e for e in resid)
    r2 = 1 - sse / sst if sst > 0 else 0.0
    adj_r2 = 1 - (1 - r2) * (n - 1) / (n - k) if n > k else float("nan")

    if robust:
        # HC1：meat = Σ x_i x_i' e_i^2，再乘 n/(n-k)
        meat = [[0.0] * k for _ in range(k)]
        for i in range(n):
            e2 = resid[i] ** 2
            xi = X1[i]
            for a in range(k):
                for b in range(a, k):
                    meat[a][b] += xi[a] * xi[b] * e2
        for a in range(k):
            for b in range(a, k):
                meat[b][a] = meat[a][b]
        scale = n / float(n - k)
        # 三明治：Var(β) = inv · meat · inv，两侧都要乘 (X'X)^-1。
        # 少乘右侧 inv 会把 SE 放大约 1/inv 量级（本项目实测放大 ~200 倍）。
        mid = _mat_mul(inv, meat)
        sandwich = _mat_mul(mid, inv)
        varcov = [[sandwich[i][j] * scale for j in range(k)] for i in range(k)]
    else:
        sigma2 = sse / (n - k)
        varcov = [[inv[i][j] * sigma2 for j in range(k)] for i in range(k)]

    se = [math.sqrt(max(varcov[j][j], 0.0)) for j in range(k)]
    tvals = [beta[j] / se[j] if se[j] > 0 else float("nan") for j in range(k)]
    pvals = [2 * (1 - _normal_cdf(abs(t))) if not math.isnan(t) else float("nan")
             for t in tvals]

    ssr = sst - sse
    fstat = (ssr / (k - 1)) / (sse / (n - k)) if (k > 1 and sse > 0) else 0.0
    return OLSResult(["intercept"] + list(names), beta, se, tvals, pvals,
                     n, k, r2, adj_r2, fstat, resid)


def cluster_robust(y, X, names, groups):
    """按组聚类的稳健标准误（如按年聚类）。返回 OLSResult（仅 SE/t/p 不同）。"""
    n = len(y); k = len(X[0]) + 1
    X1 = [[1.0] + list(row) for row in X]
    y = [float(v) for v in y]
    Xt = _transpose(X1); XtX = _mat_mul(Xt, X1); inv = _inverse(XtX)
    Xty = [sum(Xt[i][t] * y[t] for t in range(n)) for i in range(k)]
    beta = [sum(inv[i][j] * Xty[j] for j in range(k)) for i in range(k)]
    fitted = [sum(X1[i][j] * beta[j] for j in range(k)) for i in range(n)]
    resid = [y[i] - fitted[i] for i in range(n)]
    ybar = sum(y) / n
    sst = sum((v - ybar) ** 2 for v in y); sse = sum(e * e for e in resid)
    r2 = 1 - sse / sst if sst else 0.0
    adj_r2 = 1 - (1 - r2) * (n - 1) / (n - k)

    gmap = {}
    for i, g in enumerate(groups):
        gmap.setdefault(g, []).append(i)
    G = len(gmap)
    meat = [[0.0] * k for _ in range(k)]
    for idxs in gmap.values():
        s = [sum(X1[i][a] * resid[i] for i in idxs) for a in range(k)]
        for a in range(k):
            for b in range(a, k):
                meat[a][b] += s[a] * s[b]
    for a in range(k):
        for b in range(a, k):
            meat[b][a] = meat[a][b]
    corr = G / float(G - 1) * (n - 1) / float(n - k)
    # 与 HC1 同理，聚类稳健也是三明治 inv · meat · inv。
    mid = _mat_mul(inv, meat)
    sandwich = _mat_mul(mid, inv)
    varcov = [[sandwich[i][j] * corr for j in range(k)] for i in range(k)]
    se = [math.sqrt(max(varcov[j][j], 0.0)) for j in range(k)]
    tv = [beta[j] / se[j] if se[j] > 0 else float("nan") for j in range(k)]
    pv = [2 * (1 - _normal_cdf(abs(t))) if not math.isnan(t) else float("nan")
          for t in tv]
    return OLSResult(["intercept"] + list(names), beta, se, tv, pv,
                     n, k, r2, adj_r2, None, resid,
                     label="按组聚类稳健")
