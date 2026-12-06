// Verilog leaf used from VHDL (mixed_top.vhd).  N-stage synchronizer: N flops.
module Mix_Sync #(parameter N = 2) (input CLK, input RST_N, input D, output Q);
  reg [N-1:0] r;
  always @(posedge CLK or negedge RST_N)
    if (!RST_N) r <= {N{1'b0}};
    else r <= {r[N-2:0], D};
  assign Q = r[N-1];
endmodule

// Verilog top that instantiates the VHDL entity mix_vreg (named and positional ports).
module mix_vtop (input clk, input rst_n, input [7:0] d, output [7:0] q, output [7:0] q2);
  mix_vreg #(.W(8)) u_named (.clk(clk), .rst_n(rst_n), .d(d), .q(q));
  mix_vreg #(8) u_pos (clk, rst_n, q, q2);
endmodule
