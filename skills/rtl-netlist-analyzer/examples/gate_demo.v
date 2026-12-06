// Gate-level demo netlist (uses demo.lib cells).  Imbalanced clock tree:
// launch bank sees 2 buffers, capture bank sees buffer+ICG+2 buffers.
module adder4 ( a, b, s, co );
  input [3:0] a; input [3:0] b; output [3:0] s; output co;
  wire c0, c1, c2, zero;
  TIELO tie0 ( .Y(zero) );
  FAX1 fa0 ( .A(a[0]), .B(b[0]), .CI(zero), .S(s[0]), .CO(c0) );
  FAX1 fa1 ( .A(a[1]), .B(b[1]), .CI(c0),   .S(s[1]), .CO(c1) );
  FAX1 fa2 ( .A(a[2]), .B(b[2]), .CI(c1),   .S(s[2]), .CO(c2) );
  FAX1 fa3 ( .A(a[3]), .B(b[3]), .CI(c2),   .S(s[3]), .CO(co) );
endmodule

module core ( clk, gate_en, scan_en, din, dout );
  input clk, gate_en, scan_en;
  input [3:0] din;
  output [3:0] dout;
  wire clk_l1, clk_br1, clk_br2, gclk, gclk_b1, gclk_b2;
  wire [3:0] lq, sum, cq;
  wire co;
  CKBUFX2 ck_root ( .A(clk), .Y(clk_l1) );
  CKBUFX2 ck_b1   ( .A(clk_l1), .Y(clk_br1) );
  CKBUFX2 ck_b2   ( .A(clk_l1), .Y(clk_br2) );
  ICGX1   icg0    ( .CK(clk_br2), .E(gate_en), .SE(scan_en), .GCLK(gclk) );
  CKBUFX2 ck_g1   ( .A(gclk), .Y(gclk_b1) );
  CKBUFX2 ck_g2   ( .A(gclk_b1), .Y(gclk_b2) );
  DFFQX1 \launch_reg[0]  ( .D(din[0]), .CK(clk_br1), .Q(lq[0]) );
  DFFQX1 \launch_reg[1]  ( .D(din[1]), .CK(clk_br1), .Q(lq[1]) );
  DFFQX1 \launch_reg[2]  ( .D(din[2]), .CK(clk_br1), .Q(lq[2]) );
  DFFQX1 \launch_reg[3]  ( .D(din[3]), .CK(clk_br1), .Q(lq[3]) );
  adder4 u_add ( .a(lq), .b({cq[2:0], 1'b0}), .s(sum), .co(co) );
  DFFQX1 \capture_reg[0] ( .D(sum[0]), .CK(gclk_b2), .Q(cq[0]) );
  DFFQX1 \capture_reg[1] ( .D(sum[1]), .CK(gclk_b2), .Q(cq[1]) );
  DFFQX1 \capture_reg[2] ( .D(sum[2]), .CK(gclk_b2), .Q(cq[2]) );
  DFFQX1 \capture_reg[3] ( .D(lq[3]),  .CK(gclk_b2), .Q(cq[3]) );   // direct short path
  assign dout = cq;
endmodule

module gate_top ( clk_a, clk_b, clk_sel, rst_n, gate_en, scan_en, din, dout, flag_o, mux_o, neg_o );
  input clk_a, clk_b, clk_sel, rst_n, gate_en, scan_en;
  input [3:0] din;
  output [3:0] dout;
  output flag_o, mux_o, neg_o;
  wire clk_m, clk_a_n, b_meta, b_sync, mq, x1;
  core u_core ( .clk(clk_a), .gate_en(gate_en), .scan_en(scan_en), .din(din), .dout(dout) );
  // clock mux between clk_a and clk_b
  MUX2X1 ck_mux ( .A(clk_a), .B(clk_b), .S(clk_sel), .Y(clk_m) );
  XOR2X1 x0 ( .A(dout[0]), .B(dout[1]), .Y(x1) );
  DFFRQX1 mux_reg ( .D(x1), .CK(clk_m), .RN(rst_n), .Q(mq) );
  assign mux_o = mq;
  // clk_b domain synchronizer of a clk_a-domain bit
  DFFQX1 sync0_reg ( .D(dout[3]), .CK(clk_b), .Q(b_meta) );
  DFFQX1 sync1_reg ( .D(b_meta),  .CK(clk_b), .Q(b_sync) );
  BUFX1  ob ( .A(b_sync), .Y(flag_o) );
  // negative-edge capture via inverted clock
  CKINVX1 ckinv ( .A(clk_a), .Y(clk_a_n) );
  DFFQX1 neg_reg ( .D(dout[2]), .CK(clk_a_n), .Q(neg_o) );
endmodule
