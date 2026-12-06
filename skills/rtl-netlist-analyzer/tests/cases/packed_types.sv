// Packed widths: multi-dim arrays, typedefs (module, package, pkg::, imported, chained),
// packed struct/union, enums, typed ports (ANSI and non-ANSI), and one unresolvable type.
package pt_pkg;
  localparam int W = 6;
  typedef logic [7:0] byte_t;
  typedef struct packed { logic v; logic [W-1:0] data; byte_t tag; } pkt_t;   // 1+6+8 = 15
  typedef union packed { logic [11:0] a; struct packed { logic [3:0] x, y; } b; } u_t;  // max(12, 8) = 12
  typedef enum logic [2:0] { S0, S1, S2 } st_e;                                   // 3
endpackage

module leaf_na (clk, din, dout);           // non-ANSI ports with a package type
  input clk;
  input pt_pkg::byte_t din;
  output pt_pkg::byte_t dout;
  reg [7:0] dout;
  always @(posedge clk) dout <= din;
endmodule

module packed_types import pt_pkg::*; #(parameter int N = 3) (
  input  logic        clk,
  input  byte_t       b_i,
  input  pkt_t        p_i,
  output pt_pkg::st_e st_o,
  output byte_t       nb_o
);
  typedef logic [N-1:0][1:0] pair_t;       // 3 x 2 = 6, width from a module parameter
  typedef pair_t pair2_t;                  // chained typedef
  logic [3:0][7:0] arr_q;                  // 32
  byte_t [1:0]     bytes_q;                // 2 x 8 = 16
  pkt_t            pkt_q;                  // 15
  u_t              u_q;                    // 12
  pair2_t          pr_q;                   // 6
  st_e             st_q;                   // 3
  enum { A, B, C, D, E } fsm_q;            // anonymous unsized enum: 3 bits (largest value 4)
  no_such_t        bad_q;                  // unresolvable -> warning, 1 node
  byte             raw_q;                  // 8
  always_ff @(posedge clk) begin
    arr_q[0] <= b_i;
    arr_q[3:1] <= arr_q[2:0];
    bytes_q <= {b_i, arr_q[3]};
    pkt_q <= p_i;
    u_q <= {p_i[11:0]};
    pr_q <= b_i[5:0];
    st_q <= st_e'(b_i[2:0]);
    fsm_q <= B;
    bad_q <= b_i[0];
    raw_q <= b_i;
  end
  assign st_o = st_q;
  leaf_na u_leaf (.clk(clk), .din(bytes_q[1]), .dout(nb_o));
endmodule
