// Round 2 (F3/N4): sign extension.  Expected (by hand): q1_reg[7:4] and q3_reg[7:4] <- a[3];
// q2_reg[7:4], q4_reg[7:4], q5_reg[7:4] <- s[3]; q6_reg[7:4] <- a[3] ($signed); u_reg[7:4] constant 0 (unsigned).
module r2_cast (input logic clk, input logic [3:0] a, input logic signed [3:0] s,
                output logic [7:0] q1, q2, q3, q5, q6, u, output logic signed [7:0] q4);
  always_ff @(posedge clk) begin
    q1 <= 8'(signed'(a));
    q2 <= 8'(s);
    q3 <= signed'(a);
    q4 <= s;
    q5 <= {{4{s[3]}}, s};
    q6 <= $signed(a);
    u  <= 8'(a);
  end
endmodule
