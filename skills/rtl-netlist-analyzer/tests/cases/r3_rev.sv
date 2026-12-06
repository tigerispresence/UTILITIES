// Round 3 (I): constant-index bit loops.  Hand answers (schematic): r = bit-reverse of a -> one CONCAT + one BUF;
// y[i] = s ? a[i] : b[i] -> one 8-bit MUX (S = s, D1 = a, D0 = b); g_rev generate assigns -> one 8-bit BUF;
// z = '0 and k = 4'h5 -> CONST cells with values '0 and 4'h5.
module r3_rev #(parameter W = 8) (input logic [W-1:0] a, b, input logic s, output logic [W-1:0] r, y, g,
               output logic [3:0] z, k);
  assign z = '0;
  assign k = 4'h5;
  always_comb begin
    for (int i = 0; i < W; i++) r[i] = a[W-1-i];
  end
  always_comb begin
    for (int i = 0; i < W; i++) begin
      y[i] = s ? a[i] : b[i];
    end
  end
  for (genvar k = 0; k < W; k++) begin : g_rev
    assign g[k] = b[W-1-k];
  end
endmodule
