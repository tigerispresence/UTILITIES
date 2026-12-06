// Round 3 (A): a value assigned in an always_comb and read later in the same block (ibex_counter style).
// Hand answers: cnt_q_reg D <- mux(we = we_a | we_b ? load : (inc ? cnt_q + 1 : cnt_q)); `we` and `load` are
// driven nets with loads; no undriven net in the schematic.
module r3_comb_we (input logic clk, rst_n, we_a, we_b, inc, input logic [7:0] val, output logic [7:0] q);
  logic we; logic [7:0] load, nxt, cnt_q;
  always_comb begin
    we = we_a | we_b;
    load = val;
    if (we_b) load = ~val;
    if (we) nxt = load;
    else if (inc) nxt = cnt_q + 8'd1;
    else nxt = cnt_q;
  end
  always_ff @(posedge clk or negedge rst_n) if (!rst_n) cnt_q <= '0; else cnt_q <= nxt;
  assign q = cnt_q;
endmodule
