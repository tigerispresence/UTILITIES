// RTL demo: pipelined datapath, generate lanes, clock divider, clock gate,
// negedge capture, 2FF synchronizer and an unsynchronized crossing.
`define WIDTH 8
module mac_lane #(parameter W = 8) (
  input  wire           clk,
  input  wire           rst_n,
  input  wire [W-1:0]   a, b,
  output reg  [2*W-1:0] acc
);
  reg [W-1:0] a_q, b_q;
  wire [2*W-1:0] prod = a_q * b_q;
  always @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin a_q <= 0; b_q <= 0; acc <= 0; end
    else begin
      a_q <= a;
      b_q <= b;
      acc <= acc + prod;
    end
  end
endmodule

module clk_gate (input wire clk, input wire en, output wire gclk);
  reg en_l;
  always @(clk or en) if (!clk) en_l = en;   // latch-based gate (modelled as comb)
  assign gclk = clk & en_l;
endmodule

module rtl_top #(parameter LANES = 2) (
  input  wire                 clk_a,
  input  wire                 clk_b,
  input  wire                 rst_n,
  input  wire                 gate_en,
  input  wire [`WIDTH-1:0]    din_a [0:0],
  input  wire [`WIDTH-1:0]    x, y,
  input  wire                 async_req,
  output wire [2*`WIDTH-1:0]  sum_out,
  output reg                  req_sync_o,
  output reg                  bad_cdc_o,
  output reg                  half_o
);
  wire [2*`WIDTH-1:0] acc [0:LANES-1];
  genvar i;
  generate for (i = 0; i < LANES; i = i + 1) begin : g_lane
    mac_lane #(.W(`WIDTH)) u_lane (.clk(clk_a), .rst_n(rst_n), .a(x + i), .b(y), .acc(acc[i]));
  end endgenerate

  assign sum_out = acc[0] ^ acc[1];

  // clock divider: clk_div = clk_a / 2
  reg clk_div;
  always @(posedge clk_a or negedge rst_n)
    if (!rst_n) clk_div <= 1'b0; else clk_div <= ~clk_div;

  reg [3:0] slow_cnt;
  always @(posedge clk_div) slow_cnt <= slow_cnt + 1'b1;

  // gated clock domain
  wire gclk;
  clk_gate u_cg (.clk(clk_a), .en(gate_en), .gclk(gclk));
  reg [3:0] gated_q;
  always @(posedge gclk) gated_q <= slow_cnt;

  // clk_b domain: 2FF synchronizer of async_req, and a bad crossing from clk_a logic
  reg req_meta, req_sync;
  always @(posedge clk_b) begin
    req_meta <= async_req;
    req_sync <= req_meta;
  end
  always @(posedge clk_b) req_sync_o <= req_sync;

  reg [3:0] b_cap;
  always @(posedge clk_b) b_cap <= gated_q ^ slow_cnt;    // unsynchronized multi-bit CDC
  always @(posedge clk_b) bad_cdc_o <= ^b_cap;

  reg a2b_flag_meta, a2b_flag_sync;
  reg a_flag;
  always @(posedge clk_a) a_flag <= x[0];
  always @(posedge clk_b) begin a2b_flag_meta <= a_flag; a2b_flag_sync <= a2b_flag_meta; end

  // negedge capture -> half-cycle path
  always @(negedge clk_a) half_o <= acc[0][0];
endmodule
