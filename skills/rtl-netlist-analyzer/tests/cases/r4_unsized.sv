// Round 4 (F16): unsized literals and narrower values are zero-extended to the target: no undriven bits.
module r4_unsized (input logic clk, input logic [3:0] n, output logic [63:0] q1, q2, q3, q4);
  logic [63:0] w1, w2, w3, w4;
  assign w1 = 'b0;
  assign w2 = 'h0;
  assign w3 = 0;
  assign w4 = n;
  always_ff @(posedge clk) begin q1 <= w1; q2 <= w2; q3 <= w3; q4 <= w4; end
endmodule
