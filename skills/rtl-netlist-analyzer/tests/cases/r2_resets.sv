// Round 2: reset report.  Expected (by hand):
//   rst_ni : async, low, 6 flops (a_q[3:0], sync_q[1:0])
//   rst_q  : async, low, 3 flops (b_q[2:0]), driven by register sync_q_reg[1] (reset synchronizer)
//   srst   : sync, high, 2 flops (c_q[1:0])
//   arst   : async, high, 1 flop (d_q)
module r2_resets (input logic clk, rst_ni, srst, arst, input logic [3:0] x, output logic [9:0] o);
  logic [3:0] a_q; logic [1:0] sync_q; logic [2:0] b_q; logic [1:0] c_q; logic d_q; logic rst_q;
  always_ff @(posedge clk or negedge rst_ni) if (!rst_ni) begin a_q <= '0; sync_q <= '0; end
                                             else begin a_q <= x; sync_q <= {sync_q[0], 1'b1}; end
  assign rst_q = sync_q[1];
  always_ff @(posedge clk or negedge rst_q) if (1'b0 == rst_q) b_q <= '0; else b_q <= x[2:0];
  always_ff @(posedge clk) if (srst) c_q <= '0; else c_q <= x[1:0];
  always_ff @(posedge clk or posedge arst) if (arst) d_q <= 1'b0; else d_q <= x[0];
  assign o = {a_q, b_q, c_q, d_q};
endmodule
