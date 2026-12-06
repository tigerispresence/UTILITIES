// Round 3 (E): widths from $unit parameters.  Hand count: s1 16 + s2 16 + idx 5 + t 4 = 41 flops, all on rst_n;
// with -G CU_N=8: 8 + 8 + 4 + 4 = 24.
`include "r3_cu_hdr.svh"
module r3_cu_top (input logic clk, rst_n, input logic [CU_N-1:0] irq, output logic [CU_W-1:0] idx,
                  output cu_vec_t q2);
  logic [CU_N-1:0] s1, s2;
  logic [cu_twice(2)-1:0] t;
  always_ff @(posedge clk or negedge rst_n)
    if (!rst_n) begin s1 <= '0; s2 <= '0; idx <= CU_VOID; t <= '0; end
    else begin s1 <= irq; s2 <= s1; idx <= s2[CU_W-1:0]; t <= t + 1; end
  assign q2 = s2;
endmodule
