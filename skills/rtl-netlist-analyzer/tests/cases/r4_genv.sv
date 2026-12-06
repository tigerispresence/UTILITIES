// Round 4 (F12): SV genvar constants. gs[k].eq compares idx with k; y[i] = a[i] & (i + 1 == W) -> constant 0,0,0,1.
module r4_genv (input logic clk, input logic [1:0] idx, input logic [3:0] a, output logic [3:0] sel, output logic [3:0] y);
  localparam int W = 4;
  for (genvar i = 0; i < 4; i++) begin : gs
    always_ff @(posedge clk) sel[i] <= (idx == i) ? 1'b1 : 1'b0;
    assign y[i] = a[i] & (i + 1 == W);
  end
endmodule
