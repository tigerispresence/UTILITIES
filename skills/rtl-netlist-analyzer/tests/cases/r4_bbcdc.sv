// Round 4 (F10): crossings through black boxes. sync_cell (undefined, pin dst_clk_i named like a clock) is a
// clocked box: the crossing into it is INTO-BLACKBOX, the register after it is in clk_b (no crossing).
// mix_cell (undefined, no clock pin) is combinational: a_q -> u_mix -> m_reg crosses through it:
// THROUGH-BLACKBOX(u_mix), not NO-SYNC.
module r4_bbcdc (input logic clk_a, clk_b, input logic d, output logic s_q, output logic m_q);
  logic a_q, s, m;
  always_ff @(posedge clk_a) a_q <= d;
  sync_cell u_sync (.dst_clk_i(clk_b), .async_i(a_q), .sync_o(s));
  mix_cell u_mix (.i(a_q), .o(m));
  always_ff @(posedge clk_b) begin s_q <= s; m_q <= m; end
endmodule
