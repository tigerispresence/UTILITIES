// R1 SystemVerilog feature test (hand-checked expectations in tests/run_tests.py, t_sv_r1)
package r1_pkg;
  typedef struct packed { logic [3:0] hi; logic [1:0] mid; logic lo; } fld_t;        // 7 bits: hi[6:3] mid[2:1] lo[0]
  typedef struct packed { fld_t a; logic [7:0] b; } nest_t;                             // 15 bits: a[14:8] b[7:0]
  localparam int unsigned NW = $bits(nest_t);                                           // 15
  function automatic int unsigned clog2x(input int unsigned n);
    int unsigned r = 0;
    while ((1 << r) < n) r++;
    return r;
  endfunction
endpackage

interface bus_if #(parameter int W = 8) (input logic clk);
  logic [W-1:0] data;
  logic         valid;
  modport master (output data, output valid, input clk);
  modport slave  (input data, input valid, input clk);
endinterface

module r1_src (bus_if.master m, input logic [7:0] d);
  always_ff @(posedge m.clk) begin
    m.data  <= d;                         // 8 flops: m.data_reg -> named after the interface net
    m.valid <= |d;
  end
endmodule

module r1_snk #(parameter type T = logic [3:0]) (bus_if.slave s, output T q);
  always_ff @(posedge s.clk) q <= T'(s.data);   // width = $bits(T)
endmodule

module r1_top
  import r1_pkg::*;
#(parameter string MODE = "fast") (
  input  logic        clk,
  input  logic [7:0]  d,
  input  nest_t       n_i,
  input  logic [1:0]  sel,
  input  logic        en,
  output logic [5:0]  q6,
  output logic [3:0]  hi_q,
  output logic [1:0]  mid_q,
  output logic [7:0]  b_q,
  output logic [2:0]  lat_q,
  output logic [NW-1:0] nw_q
);
  typedef enum logic [1:0] {S_IDLE, S_RUN, S_DONE} st_e;    // module-level enum
  st_e st_q;
  bus_if #(.W(8)) u_bus (.clk(clk));
  bus_if #(.W(8)) u_arr [2] (.clk(clk));                    // array of interfaces
  r1_src u_src (.m(u_bus), .d(d));
  r1_snk #(.T(logic [5:0])) u_snk (.s(u_bus), .q(q6));       // parameter type override -> 6 flops
  r1_src u_src1 (.m(u_arr[1]), .d(~d));
  logic [3:0] arr_q [4];                                     // unpacked array of registers: 16 flops
  always_ff @(posedge clk) begin
    hi_q  <= n_i.a.hi;                                       // nested struct field: n_i[14:11]
    mid_q <= n_i.a.mid;                                      // n_i[10:9]
    b_q   <= n_i.b;                                          // n_i[7:0]
    nw_q  <= 15'(n_i);
    arr_q[sel] <= d[3:0];
    unique case (st_q)
      S_IDLE: if (en) st_q <= S_RUN;
      S_RUN:  if (d inside {8'h00, [8'h10:8'h1f]}) st_q <= S_DONE;
      default: st_q <= S_IDLE;
    endcase
  end
  always_latch if (en) lat_q <= arr_q[2][2:0];               // 3 latches
  if (MODE == "fast") begin : g_fast                          // string parameter compare
    logic [clog2x(10)-1:0] w_q;                               // constant function: 4 bits
    always_ff @(posedge clk) w_q <= d[3:0];
  end else begin : g_slow
    logic w_q;
    always_ff @(posedge clk) w_q <= d[0];
  end
  case (MODE)                                                 // generate case
    "fast":  begin : g_c_fast logic [1:0] c_q; always_ff @(posedge clk) c_q <= d[1:0]; end
    default: begin : g_c_def  logic c_q;       always_ff @(posedge clk) c_q <= d[0];   end
  endcase
endmodule
