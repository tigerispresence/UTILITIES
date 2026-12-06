// Equivalence pair, SystemVerilog side of eq_pair.vhd: same structure, same names (lower case).
package eq_pkg;
  localparam int DW = 8;
  typedef enum logic [1:0] {S_IDLE, S_LOAD, S_RUN} st_t;
  typedef struct packed { logic valid; logic [DW-1:0] data; } pkt_t;
endpackage

module eq_stage #(parameter int W = 4) (input logic clk, input logic rst_n, input logic [W-1:0] d,
                                        output logic [W-1:0] q);
  always @(posedge clk or negedge rst_n)
    if (rst_n == 1'b0) q <= '0;
    else q <= d;
endmodule

module eq_top import eq_pkg::*; #(parameter int LANES = 2) (
  input  logic clk, rst_n,
  input  logic clk_b,
  input  logic en, sel,
  input  logic [1:0] mode,
  input  logic [DW-1:0] a, b,
  input  pkt_t pkt_i,
  output logic [DW-1:0] sum_o,
  output logic [DW-1:0] y_o,
  output logic [3:0] cnt_o,
  output logic busy_o,
  output logic sync_o,
  output logic [LANES*4-1:0] lane_o
);
  logic [DW-1:0] a_q, b_q, sum_q;
  logic [DW-1:0] mux_s;
  logic [DW-1:0] sel_s;
  logic [3:0] cnt;
  st_t st;
  logic [DW-1:0] data_q;
  logic [DW-1:0] acc_q;
  logic meta, sync;
  logic neg_q;
  logic busy_s;
  logic [3:0] lane_d [0:LANES-1];

  always @(posedge clk or negedge rst_n)
    if (rst_n == 1'b0) begin a_q <= '0; b_q <= '0; end
    else begin a_q <= a; b_q <= b; end

  always @(posedge clk)
    if (rst_n == 1'b0) sum_q <= '0;
    else sum_q <= a_q + b_q;
  assign sum_o = sum_q;

  assign mux_s = (sel == 1'b1) ? a_q : b_q;
  assign sel_s = (mode == 2'b00) ? a_q : (mode == 2'b01) ? b_q : (mode == 2'b10) ? (a_q ^ b_q) : '0;
  assign y_o = mux_s | sel_s;

  always @(posedge clk or negedge rst_n)
    if (rst_n == 1'b0) begin st <= S_IDLE; cnt <= 0; end
    else begin
      case (st)
        S_IDLE: if (en == 1'b1) st <= S_LOAD;
        S_LOAD: begin st <= S_RUN; cnt <= 0; end
        S_RUN:  if (cnt == 15) st <= S_IDLE; else cnt <= cnt + 1;
        default: st <= S_IDLE;
      endcase
    end
  assign cnt_o = cnt;
  assign busy_s = (st != S_IDLE) ? 1'b1 : 1'b0;
  assign busy_o = busy_s;

  always @(posedge clk) begin
    if (pkt_i.valid == 1'b1) data_q <= pkt_i.data;
    acc_q <= acc_q + pkt_i.data;
  end

  always @(posedge clk_b) begin
    meta <= busy_s;
    sync <= meta;
  end
  assign sync_o = sync;
  always @(negedge clk) neg_q <= sync;

  for (genvar i = 0; i < LANES; i++) begin : g_lane
    assign lane_d[i] = (i == 0) ? a_q[3:0] : data_q[3:0];
    eq_stage #(.W(4)) u_st (.clk(clk), .rst_n(rst_n), .d(lane_d[i]), .q(lane_o[i*4+3:i*4]));
  end
endmodule
