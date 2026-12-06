// Preprocessor / item-skipping regression (hand-checked in tests/run_tests.py, t_preproc):
// attributes, multi-line macro arguments with a default parameter, `ifdef inside a macro body,
// labelled concurrent assertions whose action block has no semicolon.
`define DEF_CLK clk
`define FF(q, d, clk_ = `DEF_CLK) always_ff @(posedge clk_) q <= d;
`define CHK(name_, prop_) name_: assert property (@(posedge clk) (prop_)) else begin $error("x"); end
`define KNOWN(name_, sig_) \
`ifndef NO_SUCH_DEFINE \
  `CHK(name_, !$isunknown(sig_)) \
`endif

module pp_top (input logic clk, input logic [3:0] d, output logic [3:0] q, output logic [1:0] r);
  (* dont_touch = "true" *)
  (*async_reg*)
  logic [1:0] sync_q;                       // 2 flops (the attributes must not hide the declaration)
  `FF(sync_q,
      {sync_q[0],
       d[0]})                               // arguments over three lines; clock from the default
  `CHK(SyncKnown,
       sync_q != 2'bxx)
  `KNOWN(DKnown, d)
  if (1) begin : g_on                       // must stay a generate-if after the assertions
    logic [3:0] q_q;                        // 4 flops
    always_ff @(posedge clk) q_q <= d;
    assign q = q_q;
  end else begin : g_off
    assign q = '0;
  end
  assign r = sync_q;
endmodule
