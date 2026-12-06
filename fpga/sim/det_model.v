`timescale 1ns / 1ps
// 探测器 + 电荷灵敏前放 + AD9280 行为模型（整链路仿真 tb_chain 用）
//
// 脉冲表由 sim/chain_sim.py 生成，每行三个整数：到达拍号 n、拍内相位 φ（×65536）、电荷幅度 A（×1e6，单位 LSB），
// 即脉冲在 (n + φ)·Ts 到达，按到达时间递增。
// 前放输出 v(t) = A·τf/(τf−τs)·(e^{−t/τf} − e^{−t/τs})：τs 是闪烁体衰减（决定上升沿），τf 是前放反馈衰减。
// 极零补偿后的阶跃高度就是 A。v 加上基线和高斯白噪声后按 AD9280 量化：四舍五入，超出 0..255 截断并置 OTR。
// 参数用 plusargs 传入（整数）：pulses=文件 tau_f_ns tau_s_ns base_mlsb noise_mlsb seed
module det_model (
    input            clk,
    input            rst,
    output reg [7:0] data = 8'd0,
    output reg       otr = 1'b0,
    output reg signed [31:0] vout_m = 0   // 不含噪声的前放输出 + 基线（mLSB），画波形用
);
    localparam real TS = 31.25;      // ns

    reg [1023:0] fname;
    integer fp, rc, seed;
    integer tau_f_ns, tau_s_ns, base_mlsb, noise_mlsb;
    real    af, as, base, sigma;
    real    qf, qs, v, d, k, vout;
    integer n;                       // 当前拍号（复位释放后从 0 起）
    integer p_n, p_ph, p_a;          // 下一个脉冲
    reg     have;
    integer code;

    initial begin
        tau_f_ns = 50000; tau_s_ns = 230; base_mlsb = 16000; noise_mlsb = 500; seed = 1;
        if (!$value$plusargs("pulses=%s", fname)) fname = "pulses.txt";
        if ($value$plusargs("tau_f_ns=%d", tau_f_ns)) ;
        if ($value$plusargs("tau_s_ns=%d", tau_s_ns)) ;
        if ($value$plusargs("base_mlsb=%d", base_mlsb)) ;
        if ($value$plusargs("noise_mlsb=%d", noise_mlsb)) ;
        if ($value$plusargs("seed=%d", seed)) ;
        af    = $exp(-TS / tau_f_ns);
        as    = $exp(-TS / tau_s_ns);
        k     = tau_f_ns * 1.0 / (tau_f_ns - tau_s_ns);
        base  = base_mlsb / 1000.0;
        sigma = noise_mlsb / 1000.0;
        qf = 0.0; qs = 0.0; n = -1;
        vout = base;
        fp = $fopen(fname, "r");
        if (fp == 0) begin
            $display("det_model: cannot open %0s", fname);
            $finish;
        end
        have = 1'b0;
        rc = $fscanf(fp, "%d %d %d\n", p_n, p_ph, p_a);
        have = (rc == 3);
    end

    always @(posedge clk) begin
        if (!rst) begin
            n  = n + 1;
            qf = qf * af;
            qs = qs * as;
            // 在 (n-1, n] 拍之间到达的脉冲：到第 n 拍采样时已经过 d = (n - p_n - φ)·Ts
            while (have && p_n < n) begin
                d  = (n - p_n - p_ph / 65536.0) * TS;
                qf = qf + k * (p_a / 1.0e6) * $exp(-d / tau_f_ns);
                qs = qs + k * (p_a / 1.0e6) * $exp(-d / tau_s_ns);
                rc = $fscanf(fp, "%d %d %d\n", p_n, p_ph, p_a);
                have = (rc == 3);
            end
            vout = base + qf - qs;
            v    = vout + (sigma > 0.0 ? $dist_normal(seed, 0, 1000000) / 1.0e6 * sigma : 0.0);
            code = $rtoi(v + 0.5 + 1000.0) - 1000;     // floor(v + 0.5)
            vout_m <= $rtoi(vout * 1000.0);
            otr  <= (code < 0) || (code > 255);
            data <= (code < 0) ? 8'd0 : (code > 255) ? 8'd255 : code[7:0];
        end
    end
endmodule
