// Round 2 (F2/N5): SV for loop in always_ff with a constant bound: exact shift chain r_reg[i]/D = r[i-1].
module r2_loop (input logic clk, input logic d, output logic q);
  localparam int N = 4;
  logic r [N];
  always_ff @(posedge clk) begin
    r[0] <= d;
    for (int i = 1; i < N; i++) r[i] <= r[i-1];
  end
  assign q = r[N-1];
endmodule
