-- Round 2 (N1): ieee.math_real realmax / realmin / ceil(log2()) in constants.
-- Expected: N = 3, M = ceil(log2(8)) = 3, K = 2 -> 3 + 3 + 2 = 8 flops, no warnings.
library ieee; use ieee.std_logic_1164.all; use ieee.math_real.all;
entity mr is generic (A : natural := 2; B : natural := 3);
  port (clk : in std_logic; d : in std_logic; q : out std_logic); end;
architecture rtl of mr is
  constant N : natural := integer(realmax(real(A), real(B)));
  constant M : natural := integer(ceil(log2(real(N + 5))));
  constant K : natural := integer(realmin(real(A), real(B)));
  signal s : std_logic_vector(N - 1 downto 0);
  signal t : std_logic_vector(M - 1 downto 0);
  signal u : std_logic_vector(K - 1 downto 0);
begin
  process (clk) begin if rising_edge(clk) then s <= s(N-2 downto 0) & d; t <= (others => d); u <= (others => d); end if; end process;
  q <= s(N-1) xor t(0) xor u(0);
end;
