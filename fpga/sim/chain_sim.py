"""整链路仿真：探测器输入脉冲 → AD9280 → FPGA 脉冲处理（RTL，xsim）→ UDP → 终端（mca_host）。

    python fpga/sim/chain_sim.py                 # 全部场景
    python fpga/sim/chain_sim.py wave lines      # 只跑指定场景
    python fpga/sim/chain_sim.py --report        # 不重新仿真，用已有结果重新出图和统计

场景
    wave      几个脉冲的全链路波形：前放输出、ADC 码、快滤波、梯形
    lines     多条单能线（不加探测器展宽）：能量线性、电子学分辨率
    rate      662 keV 单能线，计数率 2 k ~ 200 kcps：死时间校正，峰位、分辨率随计数率的变化
    spectrum  NaI 混合源（Cs-137 + Co-60 + K-40），RTL 输出的事件由假 FPGA 经 UDP 回放给 mca_host，
              终端寻峰、刻度、算计数率

探测器输入的假设见 DET，滤波参数见 FILT；FPGA 寄存器值由终端用的同一套换算（mcaproto.filter_params）得到。
要求：Vivado（xsim，路径同 run_sim.py）、numpy、matplotlib、scipy、Pillow；spectrum 场景要先编好宿主版 mca_host。
仿真产物在 fpga/sim/work/chain/<场景>/，数值结果在 fpga/sim/work/chain/results.json，图写到 docs/chain_sim/。
结果的说明见 docs/chain_sim.md。
"""
import argparse
import json
import os
import random
import shutil
import subprocess
import sys
import time
import types
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
RTL = ROOT / "fpga" / "rtl"
WORK = HERE / "work" / "chain"
DOCS = ROOT / "docs" / "chain_sim"
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(HERE))
import mcaproto as P  # noqa: E402
import mca_tool  # noqa: E402
import run_sim  # noqa: E402

FS = P.FS_HZ

# 探测器输入（假设）：3"×3" NaI(Tl) + 光电倍增管 + 电荷灵敏前放，正极性
DET = dict(
    tau_s_ns=230.0,     # NaI(Tl) 发光衰减时间，决定前放输出上升沿（10–90% ≈ 0.5 µs）
    tau_f_us=50.0,      # 前放反馈衰减时间常数
    gain=0.05,          # 电荷阶跃高度 LSB/keV：3 MeV = 150 LSB，留约 90 LSB 给基线和前面脉冲尾巴的堆叠
    base=16.0,          # 基线 LSB
    noise=0.5,          # 折算到 ADC 输入的白噪声 LSB rms（另有 ADC 量化）
    fwhm662=0.07,       # 探测器本征分辨率（662 keV 处），按 1/√E 变化
)
# 终端设置：τ 填前放的值，阈值 2 LSB（约 40 keV），其余为缺省值
FILT = dict(tau_us=DET["tau_f_us"], rise_us=2.0, flat_us=1.0, fast_us=0.25, fast_gap_us=0.25, thr_lsb=2.0)
REGS = P.filter_params(**FILT)
UNITS_PER_LSB = 65280 / 255                    # 能量单位 / LSB（ADC 满幅 255 LSB → 65280）
KEV_PER_UNIT = 1 / (UNITS_PER_LSB * DET["gain"])
SHIFT = 4                                      # 终端 4096 道：道址 = 能量 >> 4
T_START = 4600                                 # 第一个脉冲的拍号（复位释放后约 4340 拍开始采集）
WORKERS = min(12, os.cpu_count() or 4)


# =====================================================================
# 输入：脉冲表
# =====================================================================
def nai_sampler(fwhm662=DET["fwhm662"]):
    """NaI 混合源（mca_tool 假 FPGA 的同一个模型，去掉低于阈值的 Ba K X 射线），返回 keV。"""
    sp = mca_tool.Spectrum(fwhm662)
    sp.lines = [x for x in sp.lines if x[2] != "Ba-K"]
    return lambda rng, n: np.array([sp.sample_kev() for _ in range(n)])


def poisson(rate, run_n, sampler, seed):
    """泊松到达，脉冲落在 [T_START, T_START + run_n - 300)；返回到达拍（浮点）和能量 keV。"""
    rng = np.random.default_rng(seed)
    random.seed(seed)
    end = T_START + run_n - 300
    t = []
    cur = float(T_START)
    while cur < end:
        c = cur + np.cumsum(rng.exponential(FS / rate, 4096))
        t.append(c[c < end])
        cur = c[-1]
    t = np.concatenate(t)
    return t, np.maximum(sampler(rng, len(t)), 0.0)


def write_pulses(d, t, e):
    """写 pulses.txt（给 det_model）和 truth.npy。"""
    n = np.floor(t).astype(np.int64)
    ph = np.floor((t - n) * 65536).astype(np.int64)
    amp = np.round(e * DET["gain"] * 1e6).astype(np.int64)
    np.savetxt(d / "pulses.txt", np.column_stack([n, ph, amp]), fmt="%d")
    np.save(d / "truth.npy", np.column_stack([t, e]))
    return len(t)


# =====================================================================
# RTL 仿真
# =====================================================================
def build():
    b = WORK / "build"
    srcs = [RTL / "common.v", RTL / "pulse_proc.v", HERE / "det_model.v", HERE / "tb_chain.v"]
    exe = b / "xsim.dir" / "tb_chain_sim" / "xsimk.exe"
    if exe.exists() and exe.stat().st_mtime > max(f.stat().st_mtime for f in srcs):
        return
    b.mkdir(parents=True, exist_ok=True)
    run_sim.run([run_sim.tool("xvlog"), "--nolog", "-i", str(RTL)] + [str(f) for f in srcs], b)
    run_sim.run([run_sim.tool("xelab"), "--nolog", "-debug", "off", "--timescale", "1ns/1ps",
                 "-s", "tb_chain_sim", "tb_chain"], b)


def plusargs(run_n, wave_n, seed):
    r = REGS
    return dict(
        pulses="pulses.txt", run_n=run_n, wave_n=wave_n, snap_n=32000, seed=seed,
        tau_f_ns=round(DET["tau_f_us"] * 1000), tau_s_ns=round(DET["tau_s_ns"]),
        base_mlsb=round(DET["base"] * 1000), noise_mlsb=round(DET["noise"] * 1000),
        fast_k=r["FAST_K"], fast_gap=r["FAST_GAP"], thr=r["THRESHOLD"], slow_k=r["SLOW_K"], slow_m=r["SLOW_M"],
        pz_m=r["PZ_M"], peak_delay=r["PEAK_DELAY"], peak_win=r["PEAK_WIN"], pu_win=r["PILEUP_WIN"],
        blr_hold=r["BLR_HOLD"], e_gain=r["ENERGY_GAIN"], e_shift=r["ENERGY_SHIFT"],
    )


def simulate(d, pulses, run_n, seed, wave_n=0):
    """一段仿真：写脉冲表 → xsim → d/ 下的 events.txt、counters.txt、summary.txt。"""
    if d.exists():
        shutil.rmtree(d)
    d.mkdir(parents=True)
    n = write_pulses(d, *pulses)
    shutil.copytree(WORK / "build" / "xsim.dir", d / "xsim.dir")
    cmd = [run_sim.tool("xsim"), "--nolog", "tb_chain_sim", "-R"]
    for k, v in plusargs(run_n, wave_n, seed).items():
        cmd += ["-testplusarg", f"{k}={v}"]
    t0 = time.time()
    p = subprocess.run(" ".join(f'"{c}"' if ("=" in c or " " in c) else c for c in cmd) if os.name == "nt" else cmd,
                       cwd=d, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    out = p.stdout.decode("utf-8", errors="replace")
    (d / "xsim.out").write_text(out, encoding="utf-8")
    shutil.rmtree(d / "xsim.dir", ignore_errors=True)
    if p.returncode != 0 or not (d / "summary.txt").exists():
        sys.exit(f"xsim 失败：{d}\n{out[-2000:]}")
    dt = time.time() - t0
    print(f"  {d.relative_to(WORK)}：{n} 个脉冲，{run_n / FS * 1e3:.0f} ms 仿真时间，用时 {dt:.0f} s")
    return dt


def run_all(jobs):
    """jobs: [(目录, (到达拍, 能量), 拍数, 种子[, wave_n])]，并行跑。"""
    build()
    with ThreadPoolExecutor(WORKERS) as ex:
        list(ex.map(lambda j: simulate(*j), jobs))


# =====================================================================
# 读结果
# =====================================================================
class Seg:
    """一段仿真的输入和输出。"""

    def __init__(self, d):
        self.d = d
        s = dict(ln.split() for ln in (d / "summary.txt").read_text().splitlines() if ln.strip())
        self.s = {k: int(v) for k, v in s.items()}
        ev = np.loadtxt(d / "events.txt", dtype=np.int64, ndmin=2)
        self.ev = ev if ev.size else np.zeros((0, 3), np.int64)
        tr = np.load(d / "truth.npy")
        self.t, self.e = tr[:, 0], tr[:, 1]
        self.real_s = self.s["ticks"] / FS
        self.live_s = (self.s["ticks"] - self.s["busy"]) / FS

    @property
    def pileup(self):
        return (self.ev[:, 2] & P.EV_PILEUP) != 0

    def match(self, max_dt=64):
        """事件 → 产生它的脉冲（触发前最近的一个），返回 (脉冲下标, 是否匹配上)。"""
        ts = self.ev[:, 0]
        # det_model 的拍号与 pulse_proc 的时间戳都从复位释放起计
        idx = np.searchsorted(self.t, ts, side="right") - 1
        ok = idx >= 0
        dt = np.where(ok, ts - self.t[np.maximum(idx, 0)], 1e9)
        return np.maximum(idx, 0), ok & (dt >= 0) & (dt < max_dt)


def segs(name):
    return [Seg(d) for d in sorted((WORK / name).glob("s*"))]


def robust(x, k=4.0):
    """去掉 ±kσ 以外的离群点（快滤波分不开的堆积等）后的均值、标准差和个数。"""
    x = np.asarray(x, float)
    if len(x) < 3:
        return (float(x.mean()) if len(x) else float("nan")), float("nan"), len(x)
    m = np.median(x)
    s = 1.4826 * np.median(np.abs(x - m)) or x.std() or 1e-9
    for _ in range(4):
        sel = np.abs(x - m) < k * s
        m, s = x[sel].mean(), x[sel].std()
    return float(m), float(s), int(sel.sum())


C_DARK, C_GRAY, C_LIGHT = "#171717", "#626262", "#a8a8a8"


def plt_setup():
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    plt.rcParams.update({
        "font.sans-serif": ["Microsoft YaHei", "DengXian", "SimHei", "Noto Sans CJK SC", "DejaVu Sans"],
        "axes.unicode_minus": False, "font.size": 10, "axes.spines.top": False, "axes.spines.right": False,
        "axes.edgecolor": C_GRAY, "axes.labelcolor": C_DARK, "xtick.color": C_DARK, "ytick.color": C_DARK,
        "axes.grid": True, "grid.color": "#e5e5e5", "grid.linewidth": 0.6, "legend.frameon": False,
        "savefig.dpi": 150, "savefig.bbox": "tight"})
    return plt


# =====================================================================
# 场景 wave：几个脉冲的全链路波形
# =====================================================================
WAVE_P = [(320, 661.7), (3200, 1332.5), (3264, 661.7)]   # 相对 T_START 的拍号、keV；后两个相距 2 µs
WAVE_N = 6400                                            # 200 µs


def jobs_wave():
    t = np.array([T_START + n + 0.37 for n, _ in WAVE_P])
    e = np.array([x for _, x in WAVE_P])
    return [(WORK / "wave", (t, e), WAVE_N, 1, WAVE_N)]


def rep_wave():
    plt = plt_setup()
    s = Seg(WORK / "wave")
    w = np.loadtxt(WORK / "wave" / "wave.txt", dtype=np.int64)
    t0 = s.s["t_run"]
    us = (w[:, 0] - t0) / FS * 1e6
    v, code, ff, tz = w[:, 1] / 1000, w[:, 2], w[:, 3] / REGS["FAST_K"], w[:, 4] / UNITS_PER_LSB
    thr = REGS["THRESHOLD"] / REGS["FAST_K"]
    evs = [((ts - t0) / FS * 1e6, en * KEV_PER_UNIT, int(fl)) for ts, en, fl in s.ev]

    fig, ax = plt.subplots(3, 1, figsize=(8, 5.6), sharex=True, gridspec_kw=dict(height_ratios=[1.3, 1, 1]))
    ax[0].step(us, code, where="post", color=C_LIGHT, lw=0.8, label="ADC 码（含噪声、量化）")
    ax[0].plot(us, v, color=C_DARK, lw=1.0, label="前放输出（不含噪声）")
    ax[0].set_ylabel("LSB")
    ax[0].legend(loc="upper right", ncol=2)
    ax[1].plot(us, ff, color=C_DARK, lw=1.0, label="快滤波（÷kf）")
    ax[1].axhline(thr, color=C_GRAY, ls="--", lw=0.8, label="触发阈值")
    ax[1].set_ylabel("LSB")
    ax[1].legend(loc="upper right", ncol=2)
    ax[2].plot(us, tz, color=C_DARK, lw=1.0, label="梯形（慢滤波，基线已扣除）")
    prev, dy = -1e9, 0
    for t, en, fl in evs:
        dy = dy - 13 if t - prev < 10 else 0
        prev = t
        top = tz[(us >= t) & (us < t + 5)].max()
        lab = f"事件 {en:.1f} keV" + ("（堆积）" if fl & P.EV_PILEUP else "")
        ax[2].annotate(lab, (t + 4, top), xytext=(6, dy - 4), textcoords="offset points", color=C_DARK, fontsize=9)
    ax[2].set_ylabel("LSB")
    ax[2].set_xlabel("时间（µs）")
    ax[2].legend(loc="upper left")
    fig.savefig(DOCS / "wave.png")
    plt.close(fig)

    # 第一个脉冲放大：每个 ADC 采样一个点
    tp = (T_START + WAVE_P[0][0] - t0) / FS * 1e6
    sel = (us > tp - 1) & (us < tp + 5)
    fig, ax = plt.subplots(figsize=(8, 3.4))
    ax.plot(us[sel], code[sel], ".", ms=3, color=C_GRAY, label="ADC 采样")
    ax.plot(us[sel], v[sel], color=C_DARK, lw=1.0, label="前放输出")
    ax.plot(us[sel], ff[sel] + DET["base"], color=C_GRAY, ls="--", lw=1.0, label="快滤波（÷kf，加基线）")
    ax.plot(us[sel], tz[sel] + DET["base"], color=C_DARK, ls="-.", lw=1.2, label="梯形（加基线）")
    ax.set_xlabel("时间（µs）")
    ax.set_ylabel("LSB")
    ax.legend(loc="lower right")
    fig.savefig(DOCS / "wave_zoom.png")
    plt.close(fig)
    for t, en, fl in evs:
        print(f"  事件 {t:7.2f} µs  {en:7.1f} keV  flags {fl}")
    return dict(events=[dict(t_us=round(t, 3), kev=round(en, 2), flags=fl) for t, en, fl in evs])


# =====================================================================
# 场景 lines：单能线，能量线性和电子学分辨率
# =====================================================================
LINES = [100, 200, 400, 661.7, 1000, 1332.5, 1800, 2400, 2900]
LINES_RATE, LINES_N, LINES_SEG = 2000, 9_600_000, 12          # 2 kcps，12 段 × 0.3 s


def jobs_lines():
    return [(WORK / "lines" / f"s{i:02d}", poisson(LINES_RATE, LINES_N, lambda rng, n: rng.choice(LINES, n), 100 + i),
             LINES_N, 100 + i) for i in range(LINES_SEG)]


def rep_lines():
    plt = plt_setup()
    ein, eout, nall = [], [], 0
    for s in segs("lines"):
        idx, ok = s.match()
        ok &= ~s.pileup & ((s.ev[:, 2] & P.EV_SAT) == 0)
        ein.append(s.e[idx[ok]])
        eout.append(s.ev[ok, 1] / UNITS_PER_LSB)
        nall += len(s.t)
    ein, eout = np.concatenate(ein), np.concatenate(eout)
    rows = [(E, *robust(eout[np.isclose(ein, E)])) for E in LINES]
    E = np.array([r[0] for r in rows])
    m = np.array([r[1] for r in rows])
    sd = np.array([r[2] for r in rows])
    n = np.array([r[3] for r in rows])
    b, a = np.polyfit(E, m, 1, w=np.sqrt(n) / sd)
    resid = (m - (a + b * E)) / b                     # keV
    fwhm = 2.3548 * sd / b                            # keV
    fwhm_err = fwhm / np.sqrt(2 * n)

    fig, ax = plt.subplots(1, 2, figsize=(9, 3.4))
    ax[0].axhline(0, color=C_GRAY, lw=0.8)
    ax[0].errorbar(E, resid, yerr=sd / b / np.sqrt(n), fmt="o", ms=4, color=C_DARK, capsize=2)
    ax[0].set_xlabel("能量（keV）")
    ax[0].set_ylabel("线性拟合残差（keV）")
    ax[1].errorbar(E, fwhm, yerr=fwhm_err, fmt="o", ms=4, color=C_DARK, capsize=2)
    ax[1].set_ylim(0, max(fwhm + fwhm_err) * 1.3)
    ax[1].set_xlabel("能量（keV）")
    ax[1].set_ylabel("电子学 FWHM（keV）")
    fig.tight_layout()
    fig.savefig(DOCS / "lines.png")
    plt.close(fig)

    print(f"  增益 {b:.5f} LSB/keV（设定 {DET['gain']}），截距 {a / b:+.2f} keV，"
          f"最大残差 {np.abs(resid).max():.2f} keV = 满量程 3 MeV 的 {100 * np.abs(resid).max() / 3000:.3f}%")
    for r, rs, fw in zip(rows, resid, fwhm):
        print(f"  {r[0]:7.1f} keV  N {r[3]:4d}  残差 {rs:+6.2f} keV  电子学 FWHM {fw:5.2f} keV ({100 * fw / r[0]:.2f}%)")
    return dict(gain=b, offset_kev=a / b, inl_pct=100 * np.abs(resid).max() / 3000, pulses=nall,
                lines=[dict(kev=r[0], n=r[3], resid_kev=rs, fwhm_kev=fw, fwhm_pct=100 * fw / r[0])
                       for r, rs, fw in zip(rows, resid, fwhm)])


# =====================================================================
# 场景 rate：计数率扫描（662 keV 单能线）
# =====================================================================
RATES = [(2e3, 0.3), (5e3, 0.3), (1e4, 0.3), (2e4, 0.2), (5e4, 0.1), (1e5, 0.1), (2e5, 0.05)]   # cps, 秒


def jobs_rate():
    return [(WORK / "rate" / f"s{int(r):06d}", poisson(r, int(T * FS), lambda rng, n: np.full(n, 661.7), 200 + i),
             int(T * FS), 200 + i) for i, (r, T) in enumerate(RATES)]


def rep_rate():
    plt = plt_setup()
    rows = []
    for s in segs("rate"):
        tot, pu, sat = s.s["total"], s.s["pileup"], s.s["sat"]
        clean = tot - pu
        idx, ok = s.match()
        good = ok & ~s.pileup & ((s.ev[:, 2] & P.EV_SAT) == 0)
        pk, sd, _ = robust(s.ev[good, 1] * KEV_PER_UNIT)
        true = len(s.t) / s.real_s
        # 无堆积事件里，±W 内其实还有别的脉冲（间隔太近，快滤波没分开，没有第二次触发）
        i = idx[ok & ~s.pileup]
        gap = np.minimum(np.where(i > 0, s.t[i] - s.t[np.maximum(i - 1, 0)], 1e9),
                         np.where(i < len(s.t) - 1, s.t[np.minimum(i + 1, len(s.t) - 1)] - s.t[i], 1e9))
        hidden = 100 * np.mean(gap < REGS["PILEUP_WIN"]) if len(i) else 0.0
        rows.append(dict(rate=true, icr=tot / s.real_s, ocr=clean / s.real_s, dead_pct=100 * s.s["busy"] / s.s["ticks"],
                         corr=clean / s.live_s, err_pct=100 * (clean / s.live_s / true - 1),
                         stat_pct=100 / np.sqrt(max(clean, 1)), pu_pct=100 * pu / max(tot, 1),
                         sat_pct=100 * sat / max(tot, 1), hidden_pct=hidden, peak_kev=pk, fwhm_kev=2.3548 * sd,
                         events=tot))
    rows.sort(key=lambda r: r["rate"])
    R = np.array([r["rate"] for r in rows])

    fig, ax = plt.subplots(1, 2, figsize=(9, 3.6))
    ax[0].plot(R, R, color=C_GRAY, lw=0.8, ls=":", label="真实计数率")
    ax[0].plot(R, [r["icr"] for r in rows], "o--", ms=4, color=C_GRAY, label="触发（ICR）")
    ax[0].plot(R, [r["ocr"] for r in rows], "s-", ms=4, color=C_DARK, label="无堆积事件（OCR）")
    ax[0].plot(R, [r["corr"] for r in rows], "D-.", ms=4, color=C_DARK, label="死时间校正后")
    ax[0].set_xscale("log")
    ax[0].set_yscale("log")
    ax[0].set_xlabel("输入计数率（cps）")
    ax[0].set_ylabel("计数率（cps）")
    ax[0].legend(loc="upper left", fontsize=9)
    ok = R < 1.5e5                                   # 200 kcps 时已完全饱和，放在图外用文字说明
    ax[1].axhline(0, color=C_GRAY, lw=0.8)
    ax[1].errorbar(R[ok], [r["err_pct"] for r, k in zip(rows, ok) if k],
                   yerr=[r["stat_pct"] for r, k in zip(rows, ok) if k], fmt="D-", ms=4, color=C_DARK, capsize=2,
                   label="校正后计数率偏差（误差棒 1/√N）")
    ax[1].plot(R[ok], [r["hidden_pct"] for r, k in zip(rows, ok) if k], "o--", ms=4, color=C_GRAY,
               label="无堆积事件中漏判的堆积")
    ax[1].plot(R[ok], [r["sat_pct"] for r, k in zip(rows, ok) if k], "^-.", ms=4, color=C_GRAY, label="ADC 饱和事件")
    if not ok.all():
        r = rows[-1]
        note = [f"{r['rate'] / 1e3:.0f} kcps：{r['sat_pct']:.0f}% 事件饱和，", f"校正后偏差 {r['err_pct']:.0f}%（图外）"]
        ax[1].text(0.98, 0.04, "\n".join(note),
                   transform=ax[1].transAxes, ha="right", va="bottom", fontsize=9, color=C_DARK)
    ax[1].set_xscale("log")
    ax[1].set_xlabel("输入计数率（cps）")
    ax[1].set_ylabel("%")
    ax[1].legend(loc="upper left", fontsize=9)
    fig.tight_layout()
    fig.savefig(DOCS / "rate.png")
    plt.close(fig)

    print("  输入cps   ICR      OCR      死时间%  校正后    偏差%   统计%  堆积%  饱和%  漏判%  峰位keV  FWHM keV")
    for r in rows:
        print(f"  {r['rate']:7.0f} {r['icr']:8.0f} {r['ocr']:8.0f} {r['dead_pct']:7.2f} {r['corr']:8.0f} "
              f"{r['err_pct']:+7.2f} {r['stat_pct']:6.2f} {r['pu_pct']:6.2f} {r['sat_pct']:6.2f} "
              f"{r['hidden_pct']:6.2f} {r['peak_kev']:8.2f} {r['fwhm_kev']:8.2f}")
    return rows


# =====================================================================
# 场景 spectrum：NaI 混合源，事件经 UDP 回放给终端
# =====================================================================
SPEC_RATE, SPEC_N, SPEC_SEG = 5000, 19_200_000, 12            # 5 kcps，12 段 × 0.6 s


def jobs_spectrum():
    return [(WORK / "spectrum" / f"s{i:02d}", poisson(SPEC_RATE, SPEC_N, nai_sampler(), 300 + i), SPEC_N, 300 + i)
            for i in range(SPEC_SEG)]


def merge(ss, out):
    """几段仿真首尾相接，写成一个回放目录（时间戳平移，计数器累加）。"""
    out.mkdir(parents=True, exist_ok=True)
    keys = ("total", "pileup", "dropped", "sat", "ticks", "busy")
    base = np.zeros(6, np.int64)
    cur = ss[0].s["t_run"]
    ev_all, cnt_all = [], []
    for s in ss:
        sh = cur - s.s["t_run"]
        ev = s.ev.copy()
        ev[:, 0] += sh
        c = np.loadtxt(s.d / "counters.txt", dtype=np.int64, ndmin=2)
        c[:, 0] += sh
        c[:, 1:] += base
        ev_all.append(ev)
        cnt_all.append(c)
        base += [s.s[k] for k in keys]
        cur += s.s["ticks"]
    np.savetxt(out / "events.txt", np.concatenate(ev_all), fmt="%d")
    np.savetxt(out / "counters.txt", np.concatenate(cnt_all), fmt="%d")
    summ = dict(t_run=ss[0].s["t_run"], ts_end=cur, **dict(zip(keys, base.tolist())))
    (out / "summary.txt").write_text("".join(f"{k} {v}\n" for k, v in summ.items()))


def console(line, timeout=3.0):
    return mca_tool.mcu_call(types.SimpleNamespace(mcu="127.0.0.1", local="127.0.0.1"), line, timeout)


def kv(lines):
    return {ln.split()[0]: ln.split()[1] for ln in lines if len(ln.split()) == 2}


def peaks():
    out = []
    for ln in console("peaks")[1:-1]:
        f = ln.split()
        out.append(dict(c=float(f[1]), fwhm=float(f[3]), area=float(f[4]), area_err=float(f[5]), kev=float(f[7]),
                        fwhm_kev=float(f[8]), res_pct=float(f[9])))
    return out


def ch_of(kev):
    return kev * DET["gain"] * UNITS_PER_LSB / (1 << SHIFT)


def host_exe():
    sub = ("mingw", "mca_host.exe") if sys.platform == "win32" else ("linux", "mca_host")
    return ROOT / "mcu" / "build" / sub[0] / "x86_64" / "release" / sub[1]


def post_spectrum():
    """回放：假 FPGA 按实际时间把 RTL 事件经 UDP 发给 mca_host，终端寻峰、两点刻度、导出能谱和截图。"""
    ss = segs("spectrum")
    rp = WORK / "spectrum" / "replay"
    merge(ss, rp)
    real_s = sum(s.real_s for s in ss)
    out = WORK / "spectrum" / "host"
    shutil.rmtree(out, ignore_errors=True)
    (out / "nv").mkdir(parents=True)
    exe = host_exe()
    if not exe.exists():
        sys.exit(f"找不到 {exe}，先在 mcu/ 下 xmake 编宿主版")
    print(f"  回放 {real_s:.1f} s 的 RTL 事件给 mca_host …")
    flog = open(out / "fake.log", "w", encoding="utf-8")
    hlog = open(out / "host.log", "w", encoding="utf-8")
    fake = subprocess.Popen([sys.executable, str(ROOT / "tools" / "mca_tool.py"), "fake-fpga", "--ip", "127.0.0.2",
                             "--replay", str(rp)], stdout=flog, stderr=subprocess.STDOUT)
    time.sleep(0.5)
    host_s = real_s + 20
    host = subprocess.Popen([str(exe), "--fpga", "127.0.0.2", "--local", "127.0.0.1", "--seconds", f"{host_s:.0f}",
                             "--bmp", str(out / "shot"), "--nv", str(out / "nv"), "--no-window"],
                            stdout=hlog, stderr=subprocess.STDOUT)
    t0 = time.time()
    res = {}
    try:
        time.sleep(2)
        for k, v in (("test_src", 0), ("tau_us", FILT["tau_us"]), ("thr_lsb", FILT["thr_lsb"])):
            if console(f"set {k} {v}")[-1] != "OK":
                sys.exit(f"终端 set {k} 失败")
        time.sleep(0.5)
        console("clear")                              # 清计数器：回放从头开始
        time.sleep(real_s + 4)
        res["status"] = kv(console("status"))
        res["peaks_ch"] = peaks()
        cs = min(res["peaks_ch"], key=lambda p: abs(p["c"] - ch_of(661.657)))
        co = min(res["peaks_ch"], key=lambda p: abs(p["c"] - ch_of(1332.492)))
        res["cal"] = console(f"cal {cs['c']:.3f} 661.657 {co['c']:.3f} 1332.492")[0]
        time.sleep(0.5)
        res["peaks"] = peaks()
        mca_tool.cmd_mcu_spec(types.SimpleNamespace(mcu="127.0.0.1", local="127.0.0.1", out=str(out / "spec.csv")))
    finally:
        try:
            host.wait(timeout=max(1, host_s + 5 - (time.time() - t0)))
        except subprocess.TimeoutExpired:
            host.kill()
        fake.kill()
        flog.close()
        hlog.close()
    (out / "host.json").write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")


def trigger_eff(ss, emax=150, step=5):
    """孤立脉冲（前后 400 拍内没有别的脉冲）的触发效率随能量的变化，返回 (能量, 效率, 50% 点)。"""
    bins = np.arange(0, emax + step, step)
    hit_n, all_n = np.zeros(len(bins) - 1), np.zeros(len(bins) - 1)
    for s in ss:
        t, ts = s.t, s.ev[:, 0]
        g = np.diff(t)
        iso = np.ones(len(t), bool)
        iso[1:] &= g > 400
        iso[:-1] &= g > 400
        j = np.minimum(np.searchsorted(ts, t + 3), len(ts) - 1)
        hit = (ts[j] >= t + 3) & (ts[j] < t + 40)
        sel = iso & (s.e < emax)
        all_n += np.histogram(s.e[sel], bins)[0]
        hit_n += np.histogram(s.e[sel & hit], bins)[0]
    eff = hit_n / np.maximum(all_n, 1)
    c = (bins[:-1] + bins[1:]) / 2
    k = np.argmax(eff >= 0.5)
    e50 = float(np.interp(0.5, [eff[k - 1], eff[k]], [c[k - 1], c[k]])) if k > 0 else float(c[0])
    return c, eff, e50


def rep_spectrum():
    from PIL import Image
    plt = plt_setup()
    ss = segs("spectrum")
    out = WORK / "spectrum" / "host"
    h = json.loads((out / "host.json").read_text(encoding="utf-8"))
    st = h["status"]
    _, _, e50 = trigger_eff(ss)
    truth = np.concatenate([s.e for s in ss])
    real_s = sum(s.real_s for s in ss)
    true_rate = (truth > e50).sum() / real_s

    csv = np.loadtxt(out / "spec.csv", delimiter=",", skiprows=1)
    bins = np.arange(0, 2000 + 5, 5)
    ht = np.histogram(truth, bins)[0]
    hm = np.histogram(csv[:, 2], bins, weights=csv[:, 1])[0]
    fig, ax = plt.subplots(figsize=(8, 3.8))
    ax.step(bins[:-1], np.maximum(ht, 0.5), where="post", color=C_LIGHT, lw=1.2, label="输入：探测器给出的能量")
    ax.step(bins[:-1], np.maximum(hm, 0.5), where="post", color=C_DARK, lw=1.0, label="输出：终端能谱（刻度后）")
    names = {661.657: "Cs-137", 1173.228: "Co-60", 1332.492: "Co-60", 1460.82: "K-40"}
    dx = {1173.228: -28, 1332.492: 28}
    for E0, nm in names.items():
        p = min(h["peaks"], key=lambda q: abs(q["kev"] - E0))
        if abs(p["kev"] - E0) < 30:
            y = hm[int(p["kev"] // 5)]
            ax.annotate(f"{nm}\n{p['kev']:.1f} keV\n{p['res_pct']:.2f}%", (p["kev"], y), xytext=(dx.get(E0, 0), 12),
                        textcoords="offset points", ha="center", fontsize=8.5, color=C_DARK)
    ax.set_yscale("log")
    ax.set_ylim(0.8, ht.max() * 8)
    ax.set_xlabel("能量（keV）")
    ax.set_ylabel("计数 / 5 keV")
    ax.legend(loc="upper right")
    fig.savefig(DOCS / "spectrum.png")
    plt.close(fig)
    for nm in ("spectrum", "stats"):
        f = out / f"shot_{nm}.bmp"
        if f.exists():
            with Image.open(f) as shot:
                shot.convert("L").save(DOCS / f"host_{nm}.png")

    pk = []
    for E0, nm in names.items():
        p = min(h["peaks"], key=lambda q: abs(q["kev"] - E0))
        if abs(p["kev"] - E0) > 30:
            print(f"  {nm:7s} {E0:8.2f} keV → 终端没有找到")
            pk.append(dict(name=nm, ref_kev=E0, kev=None))
            continue
        pk.append(dict(name=nm, ref_kev=E0, kev=p["kev"], err_kev=p["kev"] - E0, res_pct=p["res_pct"],
                       fwhm_kev=p["fwhm_kev"], area=p["area"]))
        print(f"  {nm:7s} {E0:8.2f} keV → {p['kev']:8.2f} keV（{p['kev'] - E0:+.2f}）分辨率 {p['res_pct']:.2f}%  "
              f"净面积 {p['area']:.0f}")
    print("  终端找到的峰：" + "、".join(f"{q['kev']:.1f} keV" for q in sorted(h["peaks"], key=lambda q: q["kev"])))

    # 输入和输出用同一方法拟合（高斯 + 线性本底；Co-60 两峰一起拟合），看链路本身让峰展宽了多少
    from scipy.optimize import curve_fit
    w = csv[1, 2] - csv[0, 2]
    cb = np.append(csv[:, 2] - w / 2, csv[-1, 2] + w / 2)
    same = {}
    for tag, cnt in (("in", np.histogram(truth, cb)[0].astype(float)), ("out", csv[:, 1])):
        x = csv[:, 2]
        g1 = lambda x, a, m, s, b0, b1: a * np.exp(-0.5 * ((x - m) / s) ** 2) + b0 + b1 * (x - 662)
        g2 = lambda x, a1, m1, s1, a2, m2, s2, b0, b1: (a1 * np.exp(-0.5 * ((x - m1) / s1) ** 2) +
                                                       a2 * np.exp(-0.5 * ((x - m2) / s2) ** 2) + b0 + b1 * (x - 1250))
        sel = (x > 560) & (x < 780)
        p1, _ = curve_fit(g1, x[sel], cnt[sel], p0=[60, 662, 20, 5, 0], sigma=np.sqrt(np.maximum(cnt[sel], 1)))
        sel = (x > 1030) & (x < 1480)
        p2, _ = curve_fit(g2, x[sel], cnt[sel], p0=[20, 1173, 26, 20, 1332, 28, 3, 0],
                          sigma=np.sqrt(np.maximum(cnt[sel], 1)))
        same[tag] = [100 * 2.3548 * p1[2] / p1[1], 100 * 2.3548 * p2[2] / p2[1], 100 * 2.3548 * p2[5] / p2[4]]
    print("  同一方法拟合的分辨率（Cs-137 / Co-60 1173 / 1332）：输入 " + " / ".join(f"{v:.2f}%" for v in same["in"]) +
          "，输出 " + " / ".join(f"{v:.2f}%" for v in same["out"]))
    rate = float(st["rate"])
    print(f"  触发阈值（50% 效率）{e50:.0f} keV；阈值以上真实计数率 {true_rate:.0f} cps，终端校正后 {rate:.0f} cps"
          f"（{100 * (rate / true_rate - 1):+.2f}%）；死时间 {float(st['dead_pct']):.2f}%，"
          f"丢包补偿系数 {st['loss_factor']}，进谱 {st['counts']}")
    return dict(e50_kev=e50, true_rate=true_rate, host_rate=rate, rate_err_pct=100 * (rate / true_rate - 1),
                dead_pct=float(st["dead_pct"]), counts=int(st["counts"]), real_s=float(st["real_s"]),
                loss_factor=float(st["loss_factor"]), pulses=len(truth), peaks=pk, cal=h["cal"],
                res_same_fit=same)


SCENES = {
    "wave": (jobs_wave, None, rep_wave),
    "lines": (jobs_lines, None, rep_lines),
    "rate": (jobs_rate, None, rep_rate),
    "spectrum": (jobs_spectrum, post_spectrum, rep_spectrum),
}


def main():
    sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("scenes", nargs="*", default=list(SCENES), help=" / ".join(SCENES))
    ap.add_argument("--report", action="store_true", help="不仿真，只用已有结果重新出图和统计")
    a = ap.parse_args()
    WORK.mkdir(parents=True, exist_ok=True)
    DOCS.mkdir(parents=True, exist_ok=True)
    if not a.report:
        jobs = [j for name in a.scenes for j in SCENES[name][0]()]
        print(f"RTL 仿真 {len(jobs)} 段，{WORKERS} 个并行 …")
        t0 = time.time()
        run_all(jobs)
        print(f"RTL 仿真用时 {time.time() - t0:.0f} s")
        for name in a.scenes:
            if SCENES[name][1]:
                SCENES[name][1]()
    res_file = WORK / "results.json"
    res = json.loads(res_file.read_text(encoding="utf-8")) if res_file.exists() else {}
    for name in a.scenes:
        print(f"== {name}")
        res[name] = SCENES[name][2]()
        res_file.write_text(json.dumps(res, ensure_ascii=False, indent=1, default=float), encoding="utf-8")

if __name__ == "__main__":
    main()
