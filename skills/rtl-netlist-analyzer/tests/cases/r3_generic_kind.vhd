-- Round 3 (D/F9): -G values are checked against the generic's type.  N (integer) sets the width of r
-- (default 4 flops); MODE (string) selects an extra flop when "slow".  Hand answers: default 4 flops;
-- -G N=6 -> 6; -G N=abc / N=true -> warning, default kept (4); -G MODE=slow -> 5 (bare word ok for a string).
library ieee; use ieee.std_logic_1164.all;
entity r3_generic_kind is generic (N : integer := 4; MODE : string := "fast");
  port (clk, d : in std_logic; q : out std_logic_vector(N-1 downto 0); e : out std_logic); end;
architecture rtl of r3_generic_kind is signal r : std_logic_vector(N-1 downto 0); begin
  process (clk) begin if rising_edge(clk) then r <= r(N-2 downto 0) & d; end if; end process;
  q <= r;
  g_slow: if MODE = "slow" generate
    process (clk) begin if rising_edge(clk) then e <= d; end if; end process;
  end generate;
  g_fast: if MODE /= "slow" generate e <= d; end generate;
end;
