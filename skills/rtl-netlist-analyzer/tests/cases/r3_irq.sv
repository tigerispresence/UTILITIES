// Round 3 (H): asynchronous input ports with a 2-flop synchronizer.  With r3_irq.sdc (irq_i on a virtual
// clock) cdc lists s1_reg[0..3] as SYNC-2FF from irq_vclk; d (input delay on clk) is not a crossing.
module r3_irq (input logic clk, rst_n, input logic [3:0] irq_i, input logic d, output logic [3:0] lvl,
               output logic q);
  logic [3:0] s1, s2, dly;
  always_ff @(posedge clk or negedge rst_n)
    if (!rst_n) begin s1 <= '0; s2 <= '0; dly <= '0; q <= 1'b0; end
    else begin s1 <= irq_i; s2 <= s1; dly <= s2; q <= d; end
  assign lvl = s2 ^ dly;
endmodule
