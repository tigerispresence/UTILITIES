// Case analysis through 1-bit ternary clock muxes with every select spelling.
// SDC: test_mode = 0, scan_en = 1.  Expected clock per register is in the comment.
module tern_polarity #(parameter logic ACT = 1'b0) (
  input  logic clk_a, clk_b, test_mode, scan_en, d,
  input  logic [1:0] sel,
  output logic [12:0] q
);
  logic [12:0] ck;
  assign ck[0]  = test_mode ? clk_b : clk_a;             // CLKA
  assign ck[1]  = !test_mode ? clk_a : clk_b;            // CLKA
  assign ck[2]  = ~test_mode ? clk_a : clk_b;            // CLKA
  assign ck[3]  = (test_mode == 1'b0) ? clk_a : clk_b;   // CLKA
  assign ck[4]  = (test_mode == 0) ? clk_a : clk_b;      // CLKA
  assign ck[5]  = (1'b0 == test_mode) ? clk_a : clk_b;   // CLKA
  assign ck[6]  = (test_mode != 1'b1) ? clk_a : clk_b;   // CLKA
  assign ck[7]  = !(!test_mode) ? clk_b : clk_a;         // CLKA
  assign ck[8]  = (test_mode == ACT) ? clk_a : clk_b;    // CLKA (ACT = 0)
  assign ck[9]  = scan_en ? clk_b : clk_a;               // CLKB (scan_en = 1)
  assign ck[10] = (scan_en == 1'b0) ? clk_a : clk_b;     // CLKB
  assign ck[11] = (test_mode == 1'bx) ? clk_a : clk_b;   // not a mux: both clocks (no guess)
  assign ck[12] = (sel > 2'd1) ? clk_b : clk_a;          // not a mux: both clocks (no guess)
  for (genvar i = 0; i < 13; i++) begin : g
    always_ff @(posedge ck[i]) q[i] <= d;
  end
endmodule
