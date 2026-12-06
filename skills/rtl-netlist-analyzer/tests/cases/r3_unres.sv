// Round 3 (E, G): an unresolved width (UNDEF_N is declared nowhere) - every vector collapses to one node and
// the part-selects below then drive the same 1-bit net three times.  Expected: a "results may be wrong" line
// without -v, and a schematic that still has one driver per net bit.
module r3_unres (input logic [3:0] a, input logic s, output logic [UNDEF_N-1:0] icsr);
  always_comb begin icsr[0] = s ? a[0] : a[1]; end
  always_comb begin icsr[1] = s ? a[2] : a[3]; end
  assign icsr[3:2] = a[1:0];
endmodule
