`timescale 1ns / 1ps
// 整链路仿真：探测器/前放/AD9280 模型（det_model）→ pulse_proc（RTL）→ 事件、计数器
// 由 sim/chain_sim.py 生成脉冲表、给出寄存器值（plusargs）并分析输出，单独运行没有意义。
//   输出（当前目录）：events.txt   每个事件一行：时间戳 能量 标志
//                     counters.txt 每 snap_n 拍一行：时间戳 total pileup dropped sat ticks busy
//                     wave.txt     采集开始后 wave_n 拍：时间戳 前放输出(mLSB) ADC码 快滤波 能量 触发
//                     summary.txt  采集开始时间戳和最终计数
module tb_chain;
    reg clk = 0;
    always #15.625 clk = ~clk;   // 32 MHz
    reg rst = 1;
    reg run = 0;

    // 寄存器（缺省与 FPGA 复位值一致，chain_sim.py 按终端的换算结果覆盖）
    integer fast_k = 8, fast_gap = 8, thr = 64, slow_k = 64, slow_m = 32, pz_m = 1023 * 256;
    integer peak_delay = 63, peak_win = 42, pu_win = 112, blr_hold = 184, blr_shift = 9;
    integer e_gain = 32768, e_shift = 17, tot_max = 0;
    integer run_n = 320000, snap_n = 32000, wave_n = 0;

    wire [7:0] smp;
    wire       otr;
    wire signed [31:0] vout_m;
    det_model u_det (.clk(clk), .rst(rst), .data(smp), .otr(otr), .vout_m(vout_m));

    wire        ev_valid;
    wire [47:0] ev_ts;
    wire [15:0] ev_energy;
    wire [7:0]  ev_flags;
    wire [47:0] ts;
    wire [63:0] total_events, total_ticks, busy_ticks;
    wire [31:0] pileup_events, dropped_events, sat_events;
    wire [15:0] bl_in;
    wire ovf_seen, sat_seen, bl_bad, inhibit, trig;
    wire [15:0] w_x, w_ff, w_e;

    pulse_proc u_pp (
        .clk(clk), .rst(rst),
        .smp(smp), .smp_otr(otr), .src_test(1'b0),
        .run(run), .pol_neg(1'b0), .peak_fixed(1'b0),
        .fast_k(fast_k[5:0]), .fast_gap(fast_gap[5:0]), .thr(thr[15:0]),
        .slow_k(slow_k[9:0]), .slow_m(slow_m[7:0]), .pz_m(pz_m[23:0]),
        .peak_delay(peak_delay[11:0]), .peak_win(peak_win[11:0]), .pu_win(pu_win[11:0]),
        .blr_shift(blr_shift[3:0]), .blr_hold(blr_hold[11:0]),
        .e_gain(e_gain[15:0]), .e_shift(e_shift[5:0]),
        .bl_min(8'd0), .bl_max(8'd255), .tot_max(tot_max[11:0]),
        .flush_req(1'b0), .clr_cnt(1'b0),
        .ev_valid(ev_valid), .ev_ts(ev_ts), .ev_energy(ev_energy), .ev_flags(ev_flags),
        .ev_full(1'b0), .pu_discard(1'b0),
        .ts(ts), .total_events(total_events), .pileup_events(pileup_events),
        .dropped_events(dropped_events), .sat_events(sat_events),
        .total_ticks(total_ticks), .busy_ticks(busy_ticks),
        .ovf_seen(ovf_seen), .sat_seen(sat_seen), .bl_in(bl_in), .bl_bad(bl_bad),
        .inhibit(inhibit), .trig_out(trig), .w_x(w_x), .w_ff(w_ff), .w_e(w_e)
    );

    integer fe, fc, fw, fs;
    reg [47:0] t_run = 0;
    initial begin
        if ($value$plusargs("fast_k=%d", fast_k)) ;
        if ($value$plusargs("fast_gap=%d", fast_gap)) ;
        if ($value$plusargs("thr=%d", thr)) ;
        if ($value$plusargs("slow_k=%d", slow_k)) ;
        if ($value$plusargs("slow_m=%d", slow_m)) ;
        if ($value$plusargs("pz_m=%d", pz_m)) ;
        if ($value$plusargs("peak_delay=%d", peak_delay)) ;
        if ($value$plusargs("peak_win=%d", peak_win)) ;
        if ($value$plusargs("pu_win=%d", pu_win)) ;
        if ($value$plusargs("blr_hold=%d", blr_hold)) ;
        if ($value$plusargs("blr_shift=%d", blr_shift)) ;
        if ($value$plusargs("e_gain=%d", e_gain)) ;
        if ($value$plusargs("e_shift=%d", e_shift)) ;
        if ($value$plusargs("tot_max=%d", tot_max)) ;
        if ($value$plusargs("run_n=%d", run_n)) ;
        if ($value$plusargs("snap_n=%d", snap_n)) ;
        if ($value$plusargs("wave_n=%d", wave_n)) ;
        fe = $fopen("events.txt", "w");
        fc = $fopen("counters.txt", "w");
        fw = $fopen("wave.txt", "w");
        fs = $fopen("summary.txt", "w");
        repeat (10) @(posedge clk);
        rst = 0;
        @(negedge inhibit);
        @(posedge clk);
        run   <= 1;
        t_run <= ts;
        repeat (run_n) @(posedge clk);
        run <= 0;
        repeat (600) @(posedge clk);
        $fwrite(fs, "t_run %0d\nts_end %0d\ntotal %0d\npileup %0d\ndropped %0d\nsat %0d\nticks %0d\nbusy %0d\nbl %0d\n",
                t_run, ts, total_events, pileup_events, dropped_events, sat_events, total_ticks, busy_ticks, bl_in);
        $display("t_run=%0d total=%0d pileup=%0d sat=%0d ticks=%0d busy=%0d bl=%0d/256",
                 t_run, total_events, pileup_events, sat_events, total_ticks, busy_ticks, bl_in);
        $fclose(fe); $fclose(fc); $fclose(fw); $fclose(fs);
        $finish;
    end

    always @(posedge clk) begin
        if (ev_valid) $fwrite(fe, "%0d %0d %0d\n", ev_ts, ev_energy, ev_flags);
        if (run && ((ts - t_run) % snap_n) == 0)
            $fwrite(fc, "%0d %0d %0d %0d %0d %0d %0d\n", ts, total_events, pileup_events, dropped_events,
                    sat_events, total_ticks, busy_ticks);
        if (run && (ts - t_run) < wave_n)
            $fwrite(fw, "%0d %0d %0d %0d %0d %0d\n", ts, vout_m, smp, $signed(w_ff), $signed(w_e), trig);
    end
endmodule
