// CDC classification (hand-checked in tests/run_tests.py, t_cdc_sync_reset)
module cdc_syncrst (input logic clk_a, clk_b, srst_b, en_b, input logic [1:0] d_a, output logic o1, o2, o3, o4);
  logic [1:0] a_q;
  always_ff @(posedge clk_a) a_q <= d_a;
  // 1) 2-FF synchronizer with a synchronous reset from a port: SYNC-2FF, no comb-logic flag
  logic [1:0] s1;
  always_ff @(posedge clk_b) if (srst_b) s1 <= '0; else s1 <= {s1[0], a_q[0]};
  assign o1 = s1[1];
  // 2) two source bits combined in the capture flop: logic before sync + convergence
  logic x1, x2;
  always_ff @(posedge clk_b) x1 <= a_q[0] ^ a_q[1];
  always_ff @(posedge clk_b) x2 <= x1;
  assign o2 = x2;
  // 3) second stage also fed by another (metastable) capture flop: not a synchronizer
  logic y1, z1, y2;
  always_ff @(posedge clk_b) y1 <= a_q[1];
  always_ff @(posedge clk_b) z1 <= a_q[0];
  always_ff @(posedge clk_b) y2 <= y1 & z1;
  assign o3 = y2;
  // 4) enable from a clk_b register in the second stage: still SYNC-2FF
  logic e1, e2;
  always_ff @(posedge clk_b) e1 <= a_q[1];
  always_ff @(posedge clk_b) if (en_b) e2 <= e1;
  assign o4 = e2;
endmodule
