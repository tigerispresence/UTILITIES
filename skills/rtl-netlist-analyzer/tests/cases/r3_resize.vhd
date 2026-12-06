-- Round 3 (C/F7): resize / sxt of signed values sign-extend; of unsigned values zero-extend.
-- Hand answers: q1..q4 bits 7..4 = sign bit (s(3) / sv(3)); u1, u2 bits 7..4 constant 0.
library ieee; use ieee.std_logic_1164.all; use ieee.numeric_std.all;
entity r3_resize is port (clk : in std_logic; s : in signed(3 downto 0); sv : in std_logic_vector(3 downto 0);
   u : in unsigned(3 downto 0);
   q1, q2 : out signed(7 downto 0); q4 : out std_logic_vector(7 downto 0); u1, u2 : out unsigned(7 downto 0));
end;
architecture rtl of r3_resize is begin
  process (clk) begin
    if rising_edge(clk) then
      q1 <= resize(s, q1'length);
      q2 <= resize(signed(sv), 8);
      q4 <= std_logic_vector(resize(signed(sv), 8));
      u1 <= resize(u, 8);
      u2 <= resize(unsigned(sv), 8);
    end if;
  end process;
end;
