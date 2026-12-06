// Round 3: a loop that is not unrolled (bound n is a signal) is drawn as one generic iteration; its index i
// gets a LOGIC loop_index driver (no undriven net), and the bound n is in the D cone (N15).
// Struct assignment-pattern keys ('{a: .., b: ..}) are labels, not nets: no undriven net named a/b.
module loopvar (input logic clk, input logic [3:0] d, input logic [1:0] n, output logic [3:0] r, output logic [3:0] p);
  typedef struct packed { logic [1:0] a; logic [1:0] b; } ab_t;
  ab_t s;
  always_ff @(posedge clk)
    for (int i = 0; i < n; i++) r[i] <= d[i];
  assign s = '{a: d[3:2], b: d[1:0]};
  assign p = s;
endmodule
