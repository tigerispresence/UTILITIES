// Round 4 (F13, F14): blocking temporaries in always_ff and block-local declarations.
// m1_reg[i]/D = d[i]; m2_reg[i]/D = d[7-i]; t, u are not registers (nothing outside reads them): 16 + 4 + 4 = 24
// flops. tq is a blocking target read outside its block (assign tq_o = tq): it stays a register (8): 32 flops.
// yc = a ^ b through the local tmp (4 bits): y_reg[3]/D = a[3], b[3]. cnt local counter: cnt_reg[3]/D = d[0..7].
module r4_blk (input logic clk, input logic [7:0] d, input logic [3:0] a, b,
  output logic [7:0] m1, m2, tq_o, output logic [3:0] y, cnt);
  logic [7:0] t, u, tq; logic [3:0] yc, c_c;
  always_ff @(posedge clk) begin
    t = d;
    m1 <= t;
  end
  always_ff @(posedge clk) begin
    for (int i = 0; i < 8; i++) u[i] = d[7-i];
    m2 <= u;
  end
  always_ff @(posedge clk) tq = d;
  assign tq_o = tq;
  always_comb begin
    logic [3:0] tmp;
    tmp = a ^ b;
    yc = tmp;
  end
  always_comb begin : g_cnt
    automatic logic [3:0] c = '0;
    for (int i = 0; i < 8; i++) c = c + d[i];
    c_c = c;
  end
  always_ff @(posedge clk) begin y <= yc; cnt <= c_c; end
endmodule
