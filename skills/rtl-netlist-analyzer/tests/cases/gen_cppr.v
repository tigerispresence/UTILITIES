// Generated clock defined at the output of a clock buffer (b1/Y) that is itself in the master tree.
//   clk -b0-> n1 -b1-> n2 -+-b2-> c1 -> ra/CK
//                          +-b3-> c2 -b4-> c3 -> rb/CK
//   n1 -> rc/CK
module gen_top (clk, d, q);
  input clk, d; output q;
  wire n1, n2, c1, c2, c3, q1, q2;
  CKBUFX2 b0 (.A(clk), .Y(n1));
  CKBUFX2 b1 (.A(n1), .Y(n2));
  CKBUFX2 b2 (.A(n2), .Y(c1));
  CKBUFX2 b3 (.A(n2), .Y(c2));
  CKBUFX2 b4 (.A(c2), .Y(c3));
  DFFQX1 ra (.D(d),  .CK(c1), .Q(q1));
  DFFQX1 rb (.D(q1), .CK(c3), .Q(q2));
  DFFQX1 rc (.D(q2), .CK(n1), .Q(q));
endmodule
